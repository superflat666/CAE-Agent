"""Feature trees: a part is data, not a recipe.

Why this module exists
----------------------
Every part so far needed its own building code inside ``cad_stage``: a run of
``CreateLine`` calls with the numbers baked in, sized for a 300x200 plate.  The
next part therefore costs a week, and the week is spent re-deriving the same
six SolidWorks calls.  A *feature tree* replaces the recipe with a list of
dicts:

    {"name": "shell_3a",
     "features": [
        {"op": "extrude", "shape": "ring", "plane": "front",
         "r_outer": 500.0, "r_inner": 497.5, "depth": 500.0, "as": "skin"},
        {"op": "extrude", "shape": "ring", "plane": "front",
         "r_outer": 500.0, "r_inner": 450.0, "depth": 12.0, "as": "flange_a"},
        {"op": "plane", "base": "front", "offset": 488.0, "as": "p488"},
        {"op": "extrude", "shape": "ring", "plane": "p488",
         "r_outer": 500.0, "r_inner": 450.0, "depth": 12.0, "as": "flange_b"}],
     "expect": {"volume_mm3": 7310564.6, "volume_tol_pct": 0.5,
                "bbox_mm": [-500, -500, 0, 500, 500, 500]}}

The numbers are millimetres because that is how the drawing is written.  The
conversion to metres happens here, once, because the SolidWorks API is always
in metres and a stray factor of 1000 is invisible until the mesh is wrong.

Only verified primitives
------------------------
``extrude`` (ring, rect, polygon and disc profiles) and ``plane``.  That is the
whole list, and it is short on purpose:

* ``FeatureRevolve2`` takes 20 parameters here (21..25 raise "invalid number of
  parameters") and returns ``None`` -- a silent failure -- on a sketch that
  extrudes correctly.  Three argument shapes, five attempts, no feature.  It is
  not used.  Ring extrudes plus one reference plane express every axisymmetric
  feature this project needs, and both are measured working.
* ``polygon`` and ``disc`` (knife 19) are the SAME two calls as ``rect`` and
  ``ring`` -- a ``CreateLine`` loop and a ``CreateCircle`` -- with a different
  number of points.  They add no new API surface, which is why they could be
  added without a fresh kernel probe.  What they add is reach: any prismatic
  part (L bracket, hexagon, a plate with a stepped outline) is now a data entry
  in ``recipes.json`` instead of a new builder function.
* ``cut`` is not needed yet in the tree path: a hollow tube is a ring profile,
  not a disc minus a disc.  The MCP tool path does cut holes (``plate_quarter``
  in ``recipes.json``); the tree path will need it for pockets, and it will be
  added with a kernel probe first.
* ``loft`` is not verified at all, so it is declared ``verified: false`` in
  ``recipes.json`` and no recipe may use it.  A frustum needs it (or a draft
  angle on the extrude); until somebody measures one of those, "can we build a
  frustum" answers itself from the library instead of from memory.
* ``pattern`` is not verified at all.  Ribs will need it.

Rule 6 says API names must be verified in the kernel before they are trusted.
Leaving them out is what that rule looks like when it is followed.

The expected volume is mandatory
--------------------------------
While probing, a flange was moved to z=488 with ``T0=2`` (start offset).  The
call was accepted, the feature appeared in the tree with a name, nothing
raised -- and the flange was built at z=0, on top of the first one.  The part
was wrong by exactly one flange's net volume (1,696,691 mm^3 of 7,310,564.6).

Nothing in the per-feature return value reported this.  The volume did.  So a
tree without ``expect.volume_mm3`` is refused, and ``verify`` is the function
the CAD stage must call before it exports anything.  A build that cannot say
what it expected to produce has no way to notice that it produced something
else.

Measured API facts (2026-11-06, SW 33.0.0, this machine) live in
``runs/2026-11-06_knife15/_probe/PROBE_API.md`` -- including the two that cost
the most time: ``doc.GetBodies2(0, True)`` is the only body query that returns
anything (1/2/3 return 0), and ``SelectByID2`` needs
``VARIANT(VT_DISPATCH, None)`` as its Callout argument or it raises
``com_error: 类型不匹配``.
"""

from __future__ import annotations

# Planes that always exist in a new part.  The names are localized on this
# install, so the emitted code carries \u escapes and stays pure ASCII (the
# chunk travels as JSON to a different interpreter -- rule 1).
BUILTIN_PLANES = ("front", "top", "right")

#: op name -> the keys it must carry
REQUIRED_KEYS = {
    "extrude": ("plane", "depth"),
    "plane": ("base", "offset", "as"),
}

#: mm per metre, applied once, at emit time
MM = 1000.0


class TreeRefusal(Exception):
    """A tree that cannot be built.  The message names the offending feature."""


# --------------------------------------------------------------------------
# validation -- pure, no COM, no files
# --------------------------------------------------------------------------
def validate(tree) -> list:
    """Return a list of problems.  Empty means the tree can be emitted."""
    problems = []
    if not isinstance(tree, dict):
        return ["tree must be a dict"]

    feats = tree.get("features")
    if not isinstance(feats, list) or not feats:
        return ["features must be a non-empty list"]

    defined = set(BUILTIN_PLANES)
    seen_out = {}
    for i, f in enumerate(feats):
        where = "feature %d (%s)" % (i, (f or {}).get("op") if isinstance(f, dict) else "?")
        if not isinstance(f, dict):
            problems.append("%s: not a dict" % where)
            continue
        op = f.get("op")
        if op not in REQUIRED_KEYS:
            problems.append("%s: unknown op %r (known: %s)"
                            % (where, op, ", ".join(sorted(REQUIRED_KEYS))))
            continue
        for key in REQUIRED_KEYS[op]:
            if key not in f:
                problems.append("%s: missing %r" % (where, key))
        if problems:
            continue

        if op == "plane":
            base = f["base"]
            if base not in defined:
                problems.append("%s: base plane %r is not defined yet (have: %s)"
                                % (where, base, ", ".join(sorted(defined))))
            alias = f["as"]
            if alias in defined:
                problems.append("%s: alias %r already taken" % (where, alias))
            if not _positive(f.get("offset")):
                problems.append("%s: offset must be a positive number, got %r"
                                % (where, f.get("offset")))
            defined.add(alias)
            continue

        # extrude
        if f["plane"] not in defined:
            problems.append("%s: plane %r is not defined yet (have: %s)"
                            % (where, f["plane"], ", ".join(sorted(defined))))
        if not _positive(f.get("depth")):
            problems.append("%s: depth must be a positive number, got %r"
                            % (where, f.get("depth")))
        shape = f.get("shape", "ring")
        if shape == "ring":
            ro, ri = f.get("r_outer"), f.get("r_inner")
            if not _positive(ro):
                problems.append("%s: r_outer must be positive, got %r" % (where, ro))
            elif not _positive(ri):
                problems.append("%s: r_inner must be positive, got %r" % (where, ri))
            elif not float(ro) > float(ri):
                problems.append("%s: r_outer (%s) must exceed r_inner (%s)"
                                % (where, ro, ri))
        elif shape == "rect":
            for key in ("w", "h"):
                if not _positive(f.get(key)):
                    problems.append("%s: %s must be positive, got %r"
                                    % (where, key, f.get(key)))
        elif shape == "polygon":
            pts = f.get("points")
            if not isinstance(pts, (list, tuple)) or len(pts) < 3:
                problems.append("%s: points must be at least 3 [x, y] pairs" % where)
            else:
                for j, one in enumerate(pts):
                    if (not isinstance(one, (list, tuple)) or len(one) != 2
                            or not _number(one[0]) or not _number(one[1])):
                        problems.append("%s: point %d must be [x, y], got %r"
                                        % (where, j, one))
                        break
                else:
                    if abs(_area(pts)) < 1.0e-9:
                        problems.append("%s: the polygon has zero area" % where)
        elif shape == "disc":
            if not _positive(f.get("r")):
                problems.append("%s: r must be positive, got %r" % (where, f.get("r")))
        else:
            problems.append("%s: unknown shape %r (known: ring, rect, polygon, disc)"
                            % (where, shape))
        # Optional placement: x/y move the profile inside its sketch plane
        # (knife 20).  Semantics per shape -- one sentence, checked here so a
        # move that lands the profile where nobody meant to is caught BEFORE
        # SolidWorks ever sees it:
        #   ring / disc  -- (x, y) is the circle centre, sketch-local mm
        #   rect         -- (x, y) is the centre of the w x h box
        #   polygon      -- points are RELATIVE to (x, y)
        # Absent means 0.0, which is exactly the pre-knife-20 behaviour, so
        # every golden plan byte is unchanged.
        for key in ("x", "y"):
            if key in f and not _number(f[key]):
                problems.append("%s: %s must be a number, got %r" % (where, key, f[key]))

        alias = f.get("as")
        if alias:
            if alias in seen_out:
                problems.append("%s: name %r used twice" % (where, alias))
            seen_out[alias] = i

    # A tree that ends on a reference plane built nothing.  This is the
    # "forgot the last step" case, and it is cheap to catch here.
    if feats and isinstance(feats[-1], dict) and feats[-1].get("op") == "plane":
        problems.append("the tree ends on a reference plane: the last feature "
                        "must build geometry")

    exp = tree.get("expect") or {}
    if not _positive(exp.get("volume_mm3")):
        problems.append("expect.volume_mm3 is required and must be positive: "
                        "without it a silently misplaced feature is invisible")
    tol = exp.get("volume_tol_pct", 0.5)
    if not _positive(tol):
        problems.append("expect.volume_tol_pct must be positive, got %r" % (tol,))
    box = exp.get("bbox_mm")
    if box is not None and (not isinstance(box, (list, tuple)) or len(box) != 6):
        problems.append("expect.bbox_mm must be 6 numbers (xmin,ymin,zmin,xmax,ymax,zmax)")

    return problems


def _positive(v) -> bool:
    try:
        return float(v) > 0.0
    except (TypeError, ValueError):
        return False


def _number(v) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _area(points) -> float:
    """Signed shoelace area, mm^2.  Zero means the outline is a line, not a face."""
    total = 0.0
    n = len(points)
    for i in range(n):
        x1, y1 = float(points[i][0]), float(points[i][1])
        x2, y2 = float(points[(i + 1) % n][0]), float(points[(i + 1) % n][1])
        total += x1 * y2 - x2 * y1
    return total / 2.0


# --------------------------------------------------------------------------
# emit -- tree -> ASCII python for the SolidWorks kernel
# --------------------------------------------------------------------------
_PREAMBLE = r"""import json as _j
import win32com.client as _wc
import pythoncom as _pc

_M = 0.001                      # tree is in mm, the API is in metres
_PL = {"front": "\u524d\u89c6\u57fa\u51c6\u9762",
       "top": "\u4e0a\u89c6\u57fa\u51c6\u9762",
       "right": "\u53f3\u89c6\u57fa\u51c6\u9762"}
_EMPTY = _wc.VARIANT(_pc.VT_DISPATCH, None)
_OUT = {"ops": [], "bodies": 0, "volume_mm3": None, "bbox_mm": None,
        "faces": None, "edges": None, "circles": None, "ok": False}


def _name(_o):
    try:
        _v = getattr(_o, 'Name')
        return str(_v() if callable(_v) else _v)
    except Exception:
        return ''


def _profiles():
    _r = []
    for _f in (doc.FeatureManager.GetFeatures(False) or []):
        try:
            if str(_f.GetTypeName2) == 'ProfileFeature':
                _r.append(str(_f.Name))
        except Exception:
            pass
    return _r


def _pick(_what, _kind):
    doc.ClearSelection2(True)
    if not doc.Extension.SelectByID2(_what, _kind, 0, 0, 0, False, 0, _EMPTY, 0):
        raise RuntimeError('cannot select %s %r' % (_kind.lower(), _what))


def _sketch(_alias, _draw):
    _before = _profiles()
    _pick(_PL[_alias], 'PLANE')
    _sk = doc.SketchManager
    _sk.InsertSketch(True)
    _draw(_sk)
    _sk.InsertSketch(True)
    _new = [x for x in _profiles() if x not in _before]
    if not _new:
        raise RuntimeError('no sketch was created on plane %r' % _alias)
    return _new[-1]


def _extrude(_sketch_name, _depth_m):
    _pick(_sketch_name, 'SKETCH')
    # 23 params, measured working (runs/2026-11-06_knife15/_probe/PROBE_API.md).
    # T0 is deliberately fixed at 0 = start at the sketch plane: the start
    # OFFSET was accepted and silently ignored (a flange landed on top of
    # another instead of at z=488), so offsets are expressed as their own
    # reference plane, which is measured working.
    _f = doc.FeatureManager.FeatureExtrusion2(
        True, False, False, 0, 0,
        float(_depth_m), 0.0,
        False, False, False, False,
        0.0, 0.0,
        False, False, False, False,
        True, True, True,
        0, 0.0, False)
    if _f is None:
        raise RuntimeError('extrusion returned nothing')
    return _f


def _record(_op, _alias, _feat):
    _OUT["ops"].append({"op": _op, "name": _alias, "feature": _name(_feat)})


def _measure():
    _bs = doc.GetBodies2(0, True) or []
    _OUT["bodies"] = len(_bs)
    _vol = 0.0
    _boxes = []
    for _b in _bs:
        try:
            _vol += float(_b.GetMassProperties(1.0)[3]) * 1.0e9
            _bx = _b.GetBodyBox()
            _boxes.append([float(_bx[i]) * 1000.0 for i in range(6)])
        except Exception:
            pass
    _OUT["volume_mm3"] = round(_vol, 3)
    if _boxes:
        _OUT["bbox_mm"] = [round(min(v[0] for v in _boxes), 3),
                           round(min(v[1] for v in _boxes), 3),
                           round(min(v[2] for v in _boxes), 3),
                           round(max(v[3] for v in _boxes), 3),
                           round(max(v[4] for v in _boxes), 3),
                           round(max(v[5] for v in _boxes), 3)]
    # 2026-11-25: face / edge / circular-edge counts, for the gate's hole
    # check.  GetFaces()/GetEdges() and the GetCurveParams2 PROPERTY are the
    # only COM routes measured alive on this SW 2025 machine (probe_feature_count
    # rounds 2-4); a circular edge carries 2*pi at element 7 of the 11-tuple,
    # a straight one a direction cosine; the radius is NOT readable, so the
    # gate counts holes but cannot verify their size.  Any COM hiccup leaves
    # the keys at their None initial value and the gate rule stands down.
    _nf = 0
    _ne = 0
    _nc = 0
    _two_pi = 6.283185307179586
    for _b in _bs:
        try:
            _nf += len(_b.GetFaces() or [])
            _es = _b.GetEdges() or []
            _ne += len(_es)
            for _e in _es:
                try:
                    _cp = _e.GetCurveParams2          # a PROPERTY, not a call
                    if abs(float(_cp[7]) - _two_pi) < 0.01:
                        _nc += 1
                except Exception:
                    pass
        except Exception:
            pass
    _OUT["faces"] = _nf
    _OUT["edges"] = _ne
    _OUT["circles"] = _nc
"""

_POSTAMBLE = r"""
_measure()
_OUT["ok"] = True
result = _j.dumps(_OUT)
"""


def emit(tree) -> str:
    """Translate ``tree`` into a self-contained chunk for ``execute_python``.

    The chunk sets ``result`` to a JSON string, which is the contract
    ``cad_stage._kernel`` expects.  Any refusal is raised here, before a single
    SolidWorks call is made: a bad tree must not half-build a part.
    """
    problems = validate(tree)
    if problems:
        raise TreeRefusal("tree refused: " + "; ".join(problems))

    lines = []
    for f in tree["features"]:
        alias = f.get("as") or ("f%d" % len(lines))
        if f["op"] == "plane":
            # InsertRefPlane: first constraint 8 = distance, value in metres.
            # Measured working -- created 基准面1 at z=488.
            lines.append("_pick(_PL[%r], 'PLANE')" % f["base"])
            lines.append("_f = doc.FeatureManager.InsertRefPlane(8, %r, 0, 0.0, 0, 0.0)"
                         % (float(f["offset"]) / MM,))
            lines.append("if _f is None:\n"
                         "    raise RuntimeError('reference plane at %s mm returned nothing')"
                         % f["offset"])
            lines.append("_PL[%r] = _name(_f)" % alias)
            lines.append("_record('plane', %r, _f)" % alias)
            continue

        depth_m = float(f["depth"]) / MM
        # Optional profile placement (knife 20): x/y in sketch-local mm,
        # 0.0 when absent -- the pre-knife-20 code path, byte for byte.
        x = float(f.get("x", 0.0)) / MM
        y = float(f.get("y", 0.0)) / MM
        shape = f.get("shape", "ring")
        if shape == "ring":
            radii = "[%r, %r]" % (float(f["r_inner"]) / MM, float(f["r_outer"]) / MM)
            # CreateCircle(Xc, Yc, Zc, Xp, Yp, Zp) -- the last three are a POINT
            # ON the circle, not a radius.  So the point has to move with the
            # centre: emitting ``(x, y, 0, r, 0, 0)`` draws a circle whose
            # radius is the DISTANCE from the centre to (r, 0) -- a ring placed
            # at x=-160 comes out with r~160, invisible at the origin and fatal
            # anywhere else (measured 2026-11-10: a 50 mm sleeve at x=-160
            # measured 866969 mm3 instead of 346720).
            lines.append(
                "_sk = _sketch(%r, lambda _s: [_s.CreateCircle(%r, %r, 0.0, %r + _r, %r, 0.0)"
                " for _r in %s])" % (f["plane"], x, y, x, y, radii))
        elif shape == "disc":
            r = float(f["r"]) / MM
            # Same centre/point rule as the ring above.
            lines.append(
                "_sk = _sketch(%r, lambda _s: _s.CreateCircle(%r, %r, 0.0, %r, %r, 0.0))"
                % (f["plane"], x, y, x + r, y))
        elif shape == "polygon":
            pts = [[float(p[0]) / MM + x, float(p[1]) / MM + y] for p in f["points"]]
            calls = []
            for i in range(len(pts)):
                x1, y1 = pts[i]
                x2, y2 = pts[(i + 1) % len(pts)]
                calls.append("_s.CreateLine(%r, %r, 0.0, %r, %r, 0.0)"
                             % (x1, y1, x2, y2))
            lines.append("_sk = _sketch(%r, lambda _s: (%s))"
                         % (f["plane"], ", ".join(calls)))
        else:
            w = float(f["w"]) / MM
            h = float(f["h"]) / MM
            lines.append(
                "_sk = _sketch(%r, lambda _s: (_s.CreateLine(%r, %r, 0.0, %r, %r, 0.0),"
                " _s.CreateLine(%r, %r, 0.0, %r, %r, 0.0),"
                " _s.CreateLine(%r, %r, 0.0, %r, %r, 0.0),"
                " _s.CreateLine(%r, %r, 0.0, %r, %r, 0.0)))"
                % (f["plane"],
                   x - w / 2, y - h / 2, x + w / 2, y - h / 2,
                   x + w / 2, y - h / 2, x + w / 2, y + h / 2,
                   x + w / 2, y + h / 2, x - w / 2, y + h / 2,
                   x - w / 2, y + h / 2, x - w / 2, y - h / 2))
        lines.append("_record('extrude', %r, _extrude(_sk, %r))" % (alias, depth_m))

    body = "\n".join(lines)
    chunk = "%s\n\ntry:\n" % _PREAMBLE
    chunk += "".join("    %s\n" % ln if ln else "\n" for ln in body.splitlines())
    chunk += "except Exception as _e:\n"
    chunk += "    _OUT['error'] = type(_e).__name__ + ': ' + str(_e)[:300]\n"
    chunk += _POSTAMBLE
    return chunk


# --------------------------------------------------------------------------
# verify -- measured geometry against the declared expectation
# --------------------------------------------------------------------------
def verify(measured, expect) -> dict:
    """Compare a build's measurement with what the tree promised.

    Returns ``{"ok": bool, "reasons": [...], "volume_rel_pct": float|None}``.
    ``reasons`` are written to be pasted into a failure message as they are:
    they name the number, the expectation and the gap.
    """
    reasons = []
    expect = expect or {}
    measured = measured or {}

    bodies = measured.get("bodies")
    if bodies != 1:
        reasons.append("the part must be ONE solid, it is %s: Abaqus would "
                       "assemble the stiffness matrix from disconnected lumps"
                       % (bodies,))

    got = measured.get("volume_mm3")
    exp = expect.get("volume_mm3")
    rel = None
    if got is None:
        reasons.append("no volume was measured, so the build cannot be checked")
    elif _positive(exp):
        exp = float(exp)
        neg = (float(got) - exp) / exp * 100.0
        rel = round(neg, 4)
        tol = float(expect.get("volume_tol_pct", 0.5) or 0.5)
        if abs(neg) > tol:
            reasons.append(
                "volume is %.1f mm3 but the tree expects %.1f mm3 (%.4f%%, "
                "tolerance %.2f%%): a feature did not land where the tree said"
                % (float(got), exp, neg, tol))

    box = expect.get("bbox_mm")
    if box:
        got_box = measured.get("bbox_mm")
        btol = float(expect.get("bbox_tol_mm", 0.5) or 0.5)
        if not got_box:
            reasons.append("no bounding box was measured")
        else:
            bad = [i for i in range(6) if abs(float(got_box[i]) - float(box[i])) > btol]
            if bad:
                reasons.append("bounding box is %s mm, expected %s mm (tolerance %s mm)"
                               % ([round(float(v), 2) for v in got_box], list(box), btol))

    return {"ok": not reasons, "reasons": reasons, "volume_rel_pct": rel}


# --------------------------------------------------------------------------
# describe -- one line for cards and reports
# --------------------------------------------------------------------------
def describe(tree) -> str:
    """Human-readable summary of what the tree claims to build."""
    feats = (tree or {}).get("features") or []
    parts = []
    for f in feats:
        shape = f.get("shape", "ring")
        if f.get("op") == "plane":
            parts.append("plane %s at %s mm" % (f.get("as"), f.get("offset")))
        elif shape == "ring":
            parts.append("ring %s/%s x %s mm on %s"
                         % (f.get("r_outer"), f.get("r_inner"), f.get("depth"), f.get("plane")))
        elif shape == "disc":
            parts.append("disc R%s x %s mm on %s"
                         % (f.get("r"), f.get("depth"), f.get("plane")))
        elif shape == "polygon":
            parts.append("polygon %d pts x %s mm on %s"
                         % (len(f.get("points") or []), f.get("depth"), f.get("plane")))
        else:
            parts.append("rect %sx%s x %s mm on %s"
                         % (f.get("w"), f.get("h"), f.get("depth"), f.get("plane")))
    exp = (tree or {}).get("expect") or {}
    tail = ""
    if exp.get("volume_mm3"):
        tail = ", expect %s mm3" % exp["volume_mm3"]
    return "%d features: %s%s" % (len(feats), "; ".join(parts), tail)
