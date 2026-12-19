#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The whole-tree replay: one SolidWorks part per turn, nothing in place.

Why this module exists
----------------------
``sw_session`` decides WHAT the part is (the tree) and what its volume may
measure (the gate).  This module is the only place that turns a tree into a
solid on this machine:

    new part  ->  emit the ENTIRE tree as ONE chunk (cad_features.emit)
              ->  measure bodies / volume / bbox
              ->  if more than one body, try the union, re-measure
              ->  gate: one body + the turn's point/interval volume band
              ->  save .SLDPRT and .STEP next to the session
              ->  write turn<N>.json evidence

Every turn replays from the root of the tree.  That is the agreed semantic
("每轮重放整棵树"): "move the boss 5 mm" never calls an in-place edit API
inside SolidWorks; it edits the tree's numbers and builds a brand-new part.
The cost is one chunk per turn (seconds), and the return is that the build
can never be off by one stale feature, because there is no stale state to be
off from.

What is REUSED from ``cad_stage`` on purpose: the same MCP contract
(``_call`` / ``execute_python`` sets ``result`` to a JSON string), the same
prelude (connect, millimetres, new part), the same export chunk shape and
the same ``step_counts`` content gate (a STEP without
``MANIFOLD_SOLID_BREP`` is not a solid -- that file is what broke Abaqus'
matrix).  What is NOT reused: the fixed-recipe plan/gate of ``run_stage``.
A session tree has no recipe, so its gate is the one ``sw_session`` computed
for the turn.

The session directory is one part's whole life:

    sessions/<id>/session.json       the tree + every turn (sw_session)
    sessions/<id>/turn<N>/solid.SLDPRT / solid.step / replay.json

One session = one part = one solid, which is the hard gate this whole path
exists for.
"""

from __future__ import annotations

import json
import hashlib
import os
import math
import time
from pathlib import Path

import cad_features as CADF
import sw_script as SWSC
import sw_session as SS
import step_handover as HO

PRT_NAME = "solid.SLDPRT"
STEP_NAME = "solid.step"
EVIDENCE_NAME = "replay.json"

# The session-level part file (2026-11-11 file model): every turn of a session
# overwrites the SAME part.SLDPRT / part.step at the session root, so the
# "current part" the user sees in SolidWorks is always the last turn's.
# turnN/ dirs hold evidence only.  PRT_NAME/STEP_NAME survive for older
# sessions whose turn records point at turnN/solid.step (the gallery falls
# back to that, _sw_find_step).
PART_NAME = "part.SLDPRT"
PART_STEP_NAME = "part.step"


def native_part_path(base):
    """Stable, session-specific native filename; existing sessions stay readable."""
    base = Path(base).resolve()
    key = hashlib.sha256(os.path.normcase(str(base)).encode("utf-8")).hexdigest()[:16]
    unique = base / ("part_" + key + ".SLDPRT")
    legacy = base / PART_NAME
    if legacy.is_file() and not unique.is_file():
        return legacy
    return unique

#: Archive name for an attempt that lost its folder to a later attempt.
ARCHIVE_PREFIX = "replay_failed_"


def archive_name(old, new_turn):
    """The archive file name for ``old``, or None if it needs no archive.

    A turn's evidence lives at ``turnN/replay.json`` and turnN is
    ``session["turn"] + 1`` -- a counter that only advances on a RECORDED turn.
    So a failed attempt and the next attempt of the same case turn share one
    folder, and the second write destroys the first scene.

    Before 2026-11-24 the rename only happened when the SECOND write also
    failed, so a retry that succeeded silently buried the failure that made the
    retry necessary: measured 2026-11-24, 27 of 1532 turn records ended up
    pointing at another turn's replay.json, and one of them (C307) sent a whole
    investigation down the wrong axis.

    The rule is about what is being OVERWRITTEN, not about the new rc:

    * ``old`` is not a dict          -> no archive (nothing readable to keep);
    * ``old`` belongs to another turn -> no archive.  The folder rule above put
      it here; renaming it would file turn N-1's scene under turn N's name,
      which is the confusion this function exists to prevent;
    * ``old`` is a FAILED attempt of this same turn -> archive it, whatever the
      new attempt's rc is (a success no longer buries its own prehistory);
    * ``old`` is a SUCCESSFUL attempt of this same turn -> no archive.  It is
      superseded, and the new write describes the same turn completely.

    Kept as a module-level pure function so the truth table is unit-testable --
    it lives inside a closure in ``replay()``, where nothing can reach it.
    """
    if not isinstance(old, dict):
        return None
    try:
        if int(old.get("turn")) != int(new_turn):
            return None
    except (TypeError, ValueError):
        return None
    if str(old.get("status") or "") == "failed":
        return time.strftime(ARCHIVE_PREFIX + "%Y%m%d_%H%M%S.json")
    return None



def _fmt_bb(bb):
    return "[%g, %g, %g .. %g, %g, %g]" % tuple(float(v) for v in bb[:6])


_NUM = r"[-+]?[0-9.]+(?:[Ee][-+]?[0-9]+)?"
_TRI = (r"\(\s*(" + _NUM + r")\s*,\s*(" + _NUM + r")\s*,\s*(" + _NUM
        + r")\s*\)")
_STEP_POINT = None
_STEP_CIRCLE = None
_STEP_AXIS = None
_STEP_DIR = None
_STEP_VERTEX = None


def _step_extent(step_path):
    """The STEP's own bounding box, circles included, or ``None``.

    Points alone are not enough: SolidWorks writes a full circle as ONE closed
    edge whose endpoints sit on the same radial line, plus
    ``CIRCLE('NONE', #axis, r)``.  Measured 2026-11-10: reading only points
    called a correct phi-70 tube ``70x0y0x90`` -- zero extent where the circle
    is.  Each circle is therefore expanded by r*sqrt(1 - d_i^2) per axis
    (d = its unit axis), which is exact for a circle.

    GEOMETRY points only, not every point in the file.  A STEP part file also
    carries ``ADVANCED_BREP_SHAPE_REPRESENTATION('part', (#body, #placement),
    ...)``, whose placement origin is the MODEL ORIGIN -- a point that belongs
    to the file, not to the solid.  Measured 2026-11-11 (case 5, a phi-300 tube
    with its axis at x=-200): counting every point put the extent at
    -350..**0** because of that origin, while the build measured -350..-50 --
    a correct part failed the content gate as "another document owns the file
    name".  So the extent is taken over points a VERTEX_POINT actually uses,
    plus circle centres, which is what step_wire.py already walks.  If a file
    has no vertex points at all, fall back to every point: an empty answer is
    worse than a generous one.
    """
    global _STEP_POINT, _STEP_CIRCLE, _STEP_AXIS, _STEP_DIR, _STEP_VERTEX
    import re
    if _STEP_POINT is None:
        _STEP_POINT = re.compile(
            r"#(\d+)\s*=\s*CARTESIAN_POINT\s*\(\s*'[^']*'\s*,\s*" + _TRI
            + r"\s*\)", re.IGNORECASE)
        _STEP_CIRCLE = re.compile(
            r"#(\d+)\s*=\s*CIRCLE\s*\(\s*'[^']*'\s*,\s*#(\d+)\s*,\s*("
            + _NUM + r")\s*\)", re.IGNORECASE)
        _STEP_AXIS = re.compile(
            r"#(\d+)\s*=\s*AXIS2_PLACEMENT_3D\s*\(\s*'[^']*'\s*,\s*#(\d+)"
            r"\s*,\s*#(\d+)\s*,\s*#(\d+)\s*\)", re.IGNORECASE)
        _STEP_DIR = re.compile(
            r"#(\d+)\s*=\s*DIRECTION\s*\(\s*'[^']*'\s*,\s*" + _TRI + r"\s*\)",
            re.IGNORECASE)
        _STEP_VERTEX = re.compile(
            r"#(\d+)\s*=\s*VERTEX_POINT\s*\(\s*'[^']*'\s*,\s*#(\d+)\s*\)",
            re.IGNORECASE)
    try:
        text = Path(step_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    pts = {}
    for m in _STEP_POINT.finditer(text):
        pts[m.group(1)] = (float(m.group(2)), float(m.group(3)),
                           float(m.group(4)))
    if not pts:
        return None
    dirs = {m.group(1): (float(m.group(2)), float(m.group(3)),
                         float(m.group(4))) for m in _STEP_DIR.finditer(text)}
    axes = {m.group(1): (m.group(2), m.group(3)) for m in _STEP_AXIS.finditer(text)}
    circles = []
    for m in _STEP_CIRCLE.finditer(text):
        place = axes.get(m.group(2))
        if not place:
            continue
        centre = pts.get(place[0])
        if centre is None:
            continue
        circles.append((centre, dirs.get(place[1]) or (0.0, 0.0, 1.0),
                        float(m.group(3))))
    vertex_pts = [pts[m.group(2)] for m in _STEP_VERTEX.finditer(text)
                  if m.group(2) in pts]
    # A circle centre is geometry whether or not a vertex sits there (the
    # tube above has its axis point shared by every circle and no vertex).
    geo = list(vertex_pts) + [c[0] for c in circles]
    if not geo:
        geo = list(pts.values())
    lo = [min(p[i] for p in geo) for i in range(3)]
    hi = [max(p[i] for p in geo) for i in range(3)]
    # Arc-aware since 2026-11-18.  This used to expand every circle by its FULL
    # radius, which is exact for a closed circular edge (a tube rim) and wrong
    # for a partial one: a correctly built hemisphere D100 measured z in [0,50]
    # here while SolidWorks measured the same, and the old expansion reported
    # z in [-50,50] -- so the export guard refused a part that was right
    # (batch case C007, run 20261117_172522).  STEP says how much of the circle
    # an edge uses through EDGE_CURVE's two vertex points, and `circle_points`
    # is the single implementation of that rule -- shared with agent/_step_bbox
    # so the two copies cannot drift apart again.
    import _step_bbox as _SBB
    _axes3 = {m.group(1): (m.group(2), m.group(3), m.group(4))
              for m in _STEP_AXIS.finditer(text)}
    for point in _SBB.circle_points(text, pts, dirs, _axes3):
        for i in range(3):
            lo[i] = min(lo[i], point[i])
            hi[i] = max(hi[i], point[i])
    return (lo[0], lo[1], lo[2], hi[0], hi[1], hi[2])

#: Same budget as cad_stage: the FIRST call may have to start SolidWorks.
TIMEOUT_CONNECT = 300
TIMEOUT_TOOL = 180

#: What one replay needs before the chunk can run -- the cad_stage prelude.
TREE_PRELUDE = (("connect_solidworks", {}),
                ("set_units", {"unit": "mm"}),
                ("create_new_part", {}))


class ReplayRefusal(Exception):
    """The replay reached a point where the part cannot be trusted."""


class _QuietBus:
    """The minimal object ``cad_stage._close_quiet`` needs: ``emit``.

    ``_close_quiet`` is reused on purpose -- closing the part it created is
    housekeeping with a measured reason (every abandoned document makes the
    NEXT SaveAs3 land on a path a live document owns).  It wants a bus only to
    warn; this replay has no event stream of its own, so the warning has
    nothing to reach and must not turn into an AttributeError.
    """

    def emit(self, *args, **kwargs):
        return None


# --------------------------------------------------------------------------
# the in-SolidWorks chunks.  Measured API facts (2026-11-06, SW 33.0.0) are
# in runs/2026-11-06_knife15/_probe/PROBE_API.md and knowledge/facts.json:
# GetBodies2(0, True) is the only body query that returns anything, and
# SelectByID2 needs the VARIANT(VT_DISPATCH, None) Callout -- both already
# live in the chunk cad_features.emit writes.
# --------------------------------------------------------------------------
UNION_CODE = r"""
import json as _j
_out = {"bodies_before": 0, "tries": [], "bodies_after": 0}
def _all():
    _b = doc.GetBodies2(0, True)
    return [] if _b is None else [_b[i] for i in range(len(_b))]
_out["bodies_before"] = len(_all())
_guard = 0
while len(_all()) > 1 and _guard < 8:
    _guard += 1
    _bs = _all()
    try:
        _f = doc.FeatureManager.InsertCombineFeature(15903, _bs[0], _bs[1])
        _out["tries"].append({"ret": "none" if _f is None else "feature",
                               "bodies_after": len(_all())})
    except Exception as _e:
        _out["tries"].append({"ret": "exc:" + type(_e).__name__,
                              "bodies_after": len(_all())})
    if _out["tries"][-1]["bodies_after"] > 1 and _out["tries"][-1]["ret"] == "none":
        break
_out["bodies_after"] = len(_all())
result = _j.dumps(_out)
"""

#: Re-measure AFTER the union attempt -- the union's return value is not
#: trusted, only the body count is (the fact cad_stage was written around).
REMEASURE = r"""
import json as _j
_out = {"bodies": 0, "volume_mm3": None, "bbox_mm": None,
        "faces": None, "edges": None, "circles": None}
_bs = doc.GetBodies2(0, True) or []
_out["bodies"] = len(_bs)
_v = 0.0
_boxes = []
_nf = 0
_ne = 0
_nc = 0
_two_pi = 6.283185307179586
for _b in _bs:
    try:
        _v += float(_b.GetMassProperties(1.0)[3]) * 1.0e9
        _bx = _b.GetBodyBox()
        _boxes.append([float(_bx[i]) * 1000.0 for i in range(6)])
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
_out["volume_mm3"] = round(_v, 3)
_out["faces"] = _nf
_out["edges"] = _ne
_out["circles"] = _nc
if _boxes:
    _out["bbox_mm"] = [round(min(v[0] for v in _boxes), 3),
                       round(min(v[1] for v in _boxes), 3),
                       round(min(v[2] for v in _boxes), 3),
                       round(max(v[3] for v in _boxes), 3),
                       round(max(v[4] for v in _boxes), 3),
                       round(max(v[5] for v in _boxes), 3)]
result = _j.dumps(_out)
"""


def _export_chunk(prt_path, step_path, owned_roots=None,
                  prt_name=PART_NAME, measured=None) -> str:
    """Export a fresh STEP; the host verifies it before a separate native save.

    Only an exact target-path document may be closed, and only when known saved.
    Same-name documents in other sessions are left untouched. STEP staging uses
    a unique filename before the native SaveAs3 can rename the active document.
    """
    if not owned_roots:
        owned_roots = (str(Path(__file__).resolve().parent.parent),)
    return r"""
import json as _j
import os as _o
__IDENTITY__
_out = {"save": {}, "activate": None, "closed": [], "guard": {},
        "open_docs": [], "kept_foreign": [], "evict_failed": [],
        "open_modified": [], "owner_lock_cleared": [], "owner_lock_kept": []}
def _prop(_obj, _name):
    try:
        return _id_prop(_obj, _name)
    except Exception:
        return None
def _vol(_d):
    try:
        return round(sum(float(_b.GetMassProperties(1.0)[3])
                         for _b in (_d.GetBodies2(0, True) or [])) * 1.0e9, 3)
    except Exception:
        return None
def _snap(_d=None):
    _d = doc if _d is None else _d
    _s = {"title": _prop(_d, "GetTitle"), "path": _prop(_d, "GetPathName"),
          "bodies": None, "volume_mm3": None}
    try:
        _bs = _d.GetBodies2(0, True) or []
        _s["bodies"] = len(_bs)
        _s["volume_mm3"] = _vol(_d)
    except Exception as _e:
        _s["err"] = type(_e).__name__
    return _s
def _modified(_d):
    _v = _prop(_d, "GetSaveFlag")
    return bool(_v) if isinstance(_v, (bool, int)) else None
# 1. the object this turn built.  Taken FIRST: closing documents changes what
#    is active, and ``doc`` is a snapshot of "active" from when the chunk began.
_built = doc
_out["guard"]["before"] = _snap(_built)
_out["built_is_active"] = None
try:
    _out["built_is_active"] = _is_active_document(sw, _built)
except Exception as _e:
    _out["identity_probe_error"] = str(_e)
_out["active_before_inventory"] = _active_snapshot(sw)

# 2. Inventory all open documents. Only an exact target-path document may
#    be closed, with positive evidence that it is saved and unambiguous.
_base = __BASE__
_inventory_safe = False
try:
    _require_unique(sw, _built)
    _inventory_safe = True
except Exception as _e:
    _out["identity_probe_error"] = str(_e)
_roots = [str(_r).replace("\\", "/").lower() for _r in __ROOTS__]
for _d in list(_prop(sw, "GetDocuments") or []):
    try:
        _t = str(_prop(_d, "GetTitle"))
        _p = str(_prop(_d, "GetPathName") or "").replace("\\", "/")
        _name = _o.path.basename(_p) if _p else _t
        _row = {"title": _t, "path": _p, "is_built": _same_document(_d, _built),
                "volume_mm3": _vol(_d)}
        _out["open_docs"].append(_row)
        if _same_document(_d, _built):
            continue
        if _name.lower() != _base.lower():
            continue
        # A same-basename document in a different session is NOT ours to close.
        _ours = bool(_p) and _o.path.normcase(_o.path.abspath(_p)) == _o.path.normcase(_o.path.abspath(__PRT__))
        if not _ours:
            _row["kept_foreign"] = True
            _out["kept_foreign"].append(_row)
            continue
        if not _inventory_safe:
            _out["evict_failed"].append({"title": _t, "err": "source identity unverified; no eviction"})
            continue
        if _modified(_d) is not False:
            _row["modified"] = True
            _out["open_modified"].append(_row)
            continue
        try:
            _require_unique(sw, _built)
            _closing_key = _require_unique(sw, _d)
            _before_close = set(_doc_inventory(sw))
            sw.CloseDoc(_t)
            if set(_doc_inventory(sw)) != _before_close - {_closing_key}:
                raise RuntimeError("document did not close or other inventory changed")
            _row["close_ret"] = True
            _out["closed"].append(_t)
        except Exception as _e:
            _out["evict_failed"].append({"title": _t,
                                         "err": type(_e).__name__ + ":" + str(_e)[:120]})
    except Exception as _e:
        # a doc whose inventory itself blew up (GetTitle/GetPathName/_vol)
        # still owns the basename and cannot be closed -- hard marker.
        _out["evict_failed"].append({"title": str(_d),
                                     "err": "inventory:" + type(_e).__name__
                                            + ":" + str(_e)[:120]})

# 3. Activate by a verified, unique logical identity; record live ActiveDoc.
_out["activate"] = {}
try:
    _activate_document(sw, _built, _out["activate"])
except Exception:
    import traceback as _tb
    _out["activate"]["traceback"] = _tb.format_exc()
_out["guard"]["after_activate"] = _snap(_built)

# 4. Export a uniquely named STEP. No import, no native save in this chunk.
__EXPORT__
if not (_out["open_modified"] or _out["evict_failed"]) and _out["activate"].get("ok") is True:
    _proof = _stage_export(_built, __STEP__, __MEASURED__)
    _out["handover"] = _proof
    _out["save"]["step"] = {"path": __STEP__, "ret": _proof.get("save_ret"),
                             "bytes": _o.path.getsize(__STEP__) if _o.path.isfile(__STEP__) else None}
if not _out.get("handover") and _out["activate"].get("ok") is not True:
    _out["handover"] = {"ok": False, "restored": False, "error": _out["activate"].get("failed", "source activation failed"), "traceback": _out["activate"].get("traceback")}
_out["guard"]["after"] = _snap(_built)
_out["active_after_export"] = _active_snapshot(sw)
result = _j.dumps(_out)
""".replace("__IDENTITY__", HO.DOCUMENT_IDENTITY_CODE) \
     .replace("__EXPORT__", HO.export_source()) \
     .replace("__MEASURED__", repr({k: (measured or {}).get(k) for k in ("bodies", "volume_mm3", "bbox_mm")})) \
     .replace("__BASE__", json.dumps(prt_name)) \
     .replace("__ROOTS__", json.dumps([str(r) for r in owned_roots])) \
     .replace("__PRT__", json.dumps(prt_path.as_posix())
              .replace("\\", "\\\\")) \
     .replace("__STEP__", json.dumps(step_path.as_posix())
              .replace("\\", "\\\\"))



# --------------------------------------------------------------------------
# the replay
# --------------------------------------------------------------------------
async def replay(session, tree, out_dir, turn=1, gate=None, session_dir=None,
                 part_dir=None, keep_open=True, on_progress=None,
                 prompt=None) -> dict:
    """Build ``tree`` into a fresh part and export it to ``out_dir``.

    ``session`` is an OPEN MCP session to the SolidWorks server (the caller
    owns it, exactly as ``cad_stage.run_stage`` documents the contract).
    Returns ``{"rc": 0, "step", "prt", "measured", "evidence"}`` on success;
    ``{"rc": <n>, "reason", "evidence"}`` otherwise -- never raises, so a
    turn can end in a card instead of a crash.

    ``gate`` is the turn's gate from ``sw_session.apply``.  ``None`` means
    "gate only on what the tree itself declares" (the cad_features contract:
    a tree without a volume expectation is already refused at validate()).

    File model (2026-11-11): evidence goes to ``out_dir`` (the turn dir),
    but the PRT/STEP are saved at ``part_dir`` (the session root) under
    ``part.SLDPRT`` / ``part.step`` when ``part_dir`` is given -- one file
    pair per session, overwritten every turn, so the document the user has
    open in SolidWorks IS the current part.  Without ``part_dir`` the old
    layout (turnN/solid.*) is used.  With ``keep_open`` (the default) the
    freshly built document stays open and active after a successful turn --
    "自动导入到 SW 里，打开就能看到";  the user sees the part without
    touching anything.  ``keep_open=False`` restores the old close-down.

    ``on_progress(phase, text, detail)`` is optional (default ``None``): the
    web runner passes one so the page can say WHY it is waiting (opening the
    part, replaying step k, measuring, merging, exporting).  Offline callers
    pass nothing and see no change; a callback that raises is swallowed.
    """
    def _p(phase, text, detail=None):
        if on_progress is None:
            return
        try:
            on_progress(phase, text, detail)
        except Exception:                   # noqa: BLE001 -- reporting only
            pass

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if part_dir is not None:
        part_dir = Path(part_dir).resolve()
        part_dir.mkdir(parents=True, exist_ok=True)
    base = part_dir if part_dir is not None else out_dir
    prt = native_part_path(base) if part_dir is not None else base / PRT_NAME
    prt_name = prt.name
    step_name = PART_STEP_NAME if part_dir is not None else STEP_NAME
    step = base / step_name
    evidence = {"turn": int(turn), "out_dir": out_dir.as_posix(),
                "status": "started"}

    def finish(rc, reason=None, **extra):
        evidence.update({"status": "done" if rc == 0 else "failed", "rc": rc})
        if reason:
            evidence["reason"] = reason
        evidence.update(extra)
        try:
            ev_path = out_dir / EVIDENCE_NAME
            # Keep the scene that is about to be overwritten (2026-11-12, rule
            # widened 2026-11-24).  ``archive_name`` owns the decision and says
            # why: a failed attempt used to survive only when the NEXT write
            # also failed, so a successful retry buried the failure that
            # motivated it.  Readers keep reading replay.json; the archived
            # attempt sits beside it as replay_failed_<stamp>.json.
            if ev_path.is_file():
                try:
                    old = json.loads(ev_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    old = None
                name = archive_name(old, int(turn))
                if name:
                    try:
                        ev_path.rename(out_dir / name)
                    except OSError:
                        pass
            ev_path.write_text(
                json.dumps(evidence, ensure_ascii=False, indent=2, default=str)
                + "\n", encoding="utf-8")
        except OSError:
            pass
        return {"rc": rc, "reason": reason, "evidence": evidence,
                "step": None if rc else step.as_posix(),
                "prt": prt.as_posix(),
                "measured": evidence.get("measured")}

    # pre-flight BEFORE SolidWorks spends a single second on this tree.
    # Two trunks live behind this seam (2026-11-11):
    #   * script tree -> the script trunk: MCP tool calls and raw COM steps,
    #     driven one at a time by ``sw_script.run_steps``;
    #   * otherwise -> the primitives trunk, unchanged: ONE chunk from
    #     ``cad_features.emit``.
    # The DISPATCH is on the tree's MODE, not on the table being non-empty:
    # a script tree whose table is empty is a legal outcome (the person deleted
    # the last step -- "代码一律不删" is about our code, not their part).  Such
    # a tree must NOT fall through to the primitives trunk, where
    # ``cad_features.emit`` refuses an empty feature list.
    script_steps = list((tree or {}).get("script_steps") or [])
    is_script = (str((tree or {}).get("mode") or "") == "script"
                 or "script_steps" in (tree or {}))
    chunk = None
    if is_script:
        try:
            chunk = SWSC.compose_chunk([s for s in script_steps
                                        if s.get("kind") == "com"])
        except SWSC.ScriptRefusal as exc:
            return finish(8, "script refused: %s" % exc)
        evidence["script"] = {"n_steps": len(script_steps),
                              "n_mcp": sum(1 for s in script_steps
                                           if s.get("kind") == "mcp"),
                              "source": "script_steps",
                              "empty": not script_steps,
                              # The source is kept IN the evidence: nothing
                              # else writes a chunk to disk, so without this a
                              # failed turn has no record of what it ran.
                              "steps": script_steps}
    else:
        try:
            chunk = CADF.emit(tree)
        except CADF.TreeRefusal as exc:
            return finish(8, "tree refused: %s" % exc)
    # The features themselves, not just their count: when a turn fails the
    # session file is never written, so this evidence is the ONLY place the
    # attempted geometry survives.  A post-mortem that has to re-run the model
    # to learn what it planned is not a post-mortem.
    evidence["tree"] = {"n_features": len(tree.get("features", [])),
                        "features": tree.get("features"),
                        "expect": (tree or {}).get("expect"),
                        "gate_mode": (gate or {}).get("mode"),
                        "n_script_steps": len(script_steps)}
    if prompt:
        # What the planner actually injected for this turn (manual sections,
        # samples picked vs compacted, char counts).  Kept in the evidence so
        # "how big was this turn's prompt" is a fact on disk, not a
        # re-derivation -- and so a slow turn can be told apart from a big one.
        evidence["tree"]["prompt"] = prompt

    import cad_stage as CAD     # MCP plumbing lives with the older stage
    created = False
    # import_step (2026-11-12): the tree carries the file it was imported
    # from.  The prelude then opens THAT file instead of minting an empty
    # part -- a STEP opened by SolidWorks IS the imported part.  The build
    # body is measurement only: an import turn adds no features of its own.
    import_from = str((tree or {}).get("import_from") or "").strip()
    prelude = TREE_PRELUDE
    if import_from:
        prelude = (("connect_solidworks", {}),
                   ("set_units", {"unit": "mm"}),
                   ("open_document", {"filepath": import_from}))
        evidence["import_from"] = import_from
    try:
        _p("open", "正在打开 SolidWorks 零件（新建 part）"
           if not import_from else "正在导入 STEP：%s" % import_from)
        for step_no, (tool, args) in enumerate(prelude):
            out = await CAD._call(session, tool, args,
                                  timeout=TIMEOUT_CONNECT if tool == "connect_solidworks"
                                  else TIMEOUT_TOOL)
            if not out["ok"]:
                return finish(8, "SolidWorks step %d %s failed: %s"
                              % (step_no + 1, tool, out["error"]),
                              failed_step=tool)
            if tool == "create_new_part":
                created = True

        if is_script:
            # ---- the script trunk: steps in strict n order ----------------
            if script_steps:
                _p("replay", "开始重放 %d 步（MCP %d 步 / COM %d 步）"
                   % (len(script_steps),
                      sum(1 for s in script_steps if s.get("kind") == "mcp"),
                      sum(1 for s in script_steps if s.get("kind") == "com")))
            else:
                _p("measure", "步骤表是空的：这一轮只测量"
                   + ("导入的零件" if import_from else "空零件"))
            sr = await SWSC.run_steps(session, script_steps,
                                      on_progress=on_progress)
            data = dict(sr)
            evidence["build"] = {"ok": bool(sr.get("ok")),
                                 "ops": sr.get("ops"),
                                 "calls": sr.get("calls"),
                                 "chunks": sr.get("chunks"),
                                 "error": sr.get("error")}
            if not sr.get("ok"):
                return finish(8, "script build failed: %s" % sr.get("error"))
        else:
            # ONE chunk builds every feature and measures the result
            m = await CAD._kernel(session, chunk)
            data = dict(m.get("data") or {})
            evidence["build"] = {"ok": bool(m.get("ok")) and bool(data.get("ok")),
                                 "ops": data.get("ops"), "error": data.get("error")}
            if not m.get("ok") or not data.get("ok"):
                return finish(8, "feature build failed: %s"
                              % (data.get("error") or m.get("error")))

        # -------- the single-solid hard gate ------------------------------
        measured = dict(data)
        if int(measured.get("bodies") or 0) > 1:
            _p("union", "有 %s 个实体，正在合并成一个"
               % measured.get("bodies"))
            u = await CAD._kernel(session, UNION_CODE)
            union = dict(u.get("data") or {})
            measured["union"] = union
            # ALWAYS re-measure after the union attempt -- whether it claims
            # success or not.  The return value of InsertCombineFeature is not
            # trusted anywhere in this repo (None is also what a silent
            # failure gives); the body count AFTER the call is the fact.
            rm = await CAD._kernel(session, REMEASURE)
            rem = dict(rm.get("data") or {})
            if rem.get("bodies") is not None:
                measured["bodies"] = int(rem["bodies"])
            if rem.get("volume_mm3") is not None:
                measured["volume_mm3"] = rem["volume_mm3"]
                measured["bbox_mm"] = rem.get("bbox_mm")
            # shape counts re-measured too: the gate's hole rule compares the
            # POST-union body against the gate, not the pre-union fragment.
            for k in ("faces", "edges", "circles"):
                if rem.get(k) is not None:
                    measured[k] = rem[k]
        evidence["measured"] = measured

        measured_for_gate = {"bodies": measured.get("bodies"),
                             "volume_mm3": measured.get("volume_mm3"),
                             # the bbox is only USED by a gate that asks for
                             # it (script trunk); carrying it costs nothing and
                             # makes "right volume, wrong shape" catchable.
                             "bbox_mm": measured.get("bbox_mm"),
                             # shape counts (2026-11-25): the gate's hole rule
                             # stands down on missing keys, so an executor
                             # that did not measure them (incr drop/replace
                             # paths) simply skips the rule -- old behaviour.
                             "faces": measured.get("faces"),
                             "edges": measured.get("edges"),
                             "circles": measured.get("circles")}
        if gate is not None:
            verdict = SS.check_gate(measured_for_gate, gate)
            evidence["gate"] = dict(gate)
        else:
            verdict = CADF.verify(
                measured_for_gate, (tree or {}).get("expect") or {})
        evidence["gate_verdict"] = dict(verdict)
        if not verdict["ok"]:
            reason = "gate failed: %s" % "; ".join(verdict.get("reasons") or [])
            if int(measured.get("bodies") or 0) > 1:
                reason += " -- the part is %s bodies: the features left " \
                          "disconnected lumps and Abaqus would assemble a " \
                          "rigid-body mode.  The turn's placement must make " \
                          "every feature touch what is already there." \
                          % measured.get("bodies")
            return finish(8, reason)

        # -------- export: the gate passed, now the files ------------------
        # An EMPTY part has nothing to export.  Running the export would fail
        # the STEP content gate ("no solid geometry") -- correct for a part
        # that should have had geometry, wrong for a deliberately cleared one.
        # So an empty gate ends here, and the turn is recorded with no step.
        if str((gate or {}).get("mode") or "") == "empty":
            _p("done", "步骤表是空的：没有几何可导出，这一轮到此结束")
            evidence["empty"] = True
            return finish(0, step=None,
                          note="step table is empty: nothing was exported")
        # Keep the previous native bytes for manual recovery if a later disk
        # operation fails. The published STEP is not replaced until proof.
        if prt.is_file():
            evidence["previous_native_backup"] = HO.backup_native(prt, out_dir)
        # One bounded retry of the whole export: SolidWorks occasionally
        # writes an EMPTY step (ret 0, real bytes, MANIFOLD_SOLID_BREP=0)
        # that re-capturing the document and re-saving fixes.  Measured
        # 2026-11-10: an edit turn exported 4464 B with no solid in it; the
        # retry of the same sentence wrote 17345 B carrying the part.  The
        # retry re-runs the export chunk end to end (eviction, activation,
        # SaveAs3, snapshot) and re-checks every gate below it.
        counts = None
        _p("export", "正在导出 STEP 和 SLDPRT")
        for attempt in range(2):
            staged = HO.new_stage(out_dir)
            ex = await HO.execute_export(session, prt, staged, measured, CAD._kernel, _export_chunk, CAD.step_counts)
            exd = ex.get("data") or {}
            save = exd.get("save") or {}
            guard = exd.get("guard") or {}
            # ``export``/``step_geometry`` are the FIRST attempt's records; the
            # second attempt takes the ``_2`` suffix.  ``export_retry`` is
            # reserved for the reason the retry happened, so the suffix must
            # not collide with it.
            sfx = "" if attempt == 0 else "_2"
            evidence["export" + sfx] = save
            evidence["export_guard" + sfx] = guard
            evidence["export_activate" + sfx] = exd.get("activate")
            evidence["export_closed" + sfx] = exd.get("closed")
            for key in ("open_docs", "kept_foreign", "evict_failed",
                        "open_modified", "owner_lock_kept", "active_before_inventory", "active_after_export", "identity_probe_error"):
                if exd.get(key):
                    evidence["export_%s%s" % (key, sfx)] = exd[key]
            # The user has this part open and edited it: closing it would
            # discard their work, saving over it would overwrite it.  This is
            # the 2026-11-11 move-turn failure class (a modified open copy
            # owning the basename at save time) -- refuse with something the
            # user can act on, do not retry: the retry hits the same doc.
            if exd.get("open_modified"):
                titles = ", ".join(str((m or {}).get("title"))
                                   for m in exd["open_modified"])
                return finish(8,
                              "%s 在 SolidWorks 里被打开并改过（%s）：请先保存或"
                              "关闭它，再重新建这一轮。 本轮没有覆盖你的改动。"
                              % (prt_name, titles),
                              open_modified=exd["open_modified"])
            if exd.get("evict_failed"):
                # a doc that owns the basename and will not close can write
                # ITS geometry into the STEP (the 2026-11-10/11 failure
                # class); a silent pass is exactly the bug, so fail-fast.
                return finish(8,
                              "evict_failed: 关不掉持有同名文件 %s 的文档 %s，"
                              "本轮不导出。请手动关闭后重试。"
                              % (prt_name,
                                 "; ".join(str(e) for e in exd["evict_failed"])),
                              evict_failed=exd["evict_failed"])
            # The chunk saves the document OBJECT it captured at its own start.
            # Measured 2026-11-10 18:20 (probe_basename.py): a document object
            # can hold the right geometry and still write ANOTHER document's
            # geometry into a STEP whose basename an open document already
            # owns.  This compares the snapshot taken just before the save
            # against the number the gate passed on, and refuses rather than
            # hand over the wrong part.
            saved_vol = (guard.get("after_activate") or {}).get("volume_mm3")
            built_vol = measured.get("volume_mm3")
            if saved_vol is not None and built_vol is not None:
                rel = abs(float(saved_vol) - float(built_vol)) \
                    / max(abs(float(built_vol)), 1.0) * 100.0
                if rel > 0.5:
                    return finish(8,
                                  "refusing to export: the active document holds "
                                  "%.1f mm3 but this turn built %.1f mm3 -- the save "
                                  "would have written another part's geometry into "
                                  "%s" % (float(saved_vol), float(built_vol),
                                          prt.parent.as_posix()),
                                  export_activate=(ex.get("data") or {}).get("activate"))
            counts = CAD.step_counts(staged) if staged.is_file() else {"solids": 0, "manifold_solid_brep": 0}
            evidence["step_geometry" + sfx] = counts
            proof = dict(exd.get("handover") or {}, stage=staged.as_posix())
            evidence["handover" + sfx] = proof
            if counts.get("solids") == 0:
                if proof.get("error") and proof.get("save_ret") is None:
                    return finish(8, "STEP handover refused before export: " + str(proof["error"]))
                if attempt == 0 and proof.get("restored") is True:
                    evidence["export_retry"] = {"reason": "STEP wrote no solid geometry; re-running the export once"}
                    continue
                return finish(8, "STEP carries no solid geometry (MANIFOLD_SOLID_BREP=0) or export unavailable", step_geometry=counts)
            error = HO.verify_export(staged, measured, exd, counts)
            if error or not ex.get("ok"):
                return finish(8, "STEP handover refused: " + str(error or ex.get("error")))
            bad = []
            for key in ("prt", "step"):
                info = save.get(key) or {}
                # ``ret`` 0 is SUCCESS, and 0 is falsy -- ``info.get("ret") or -1``
                # would turn every successful save into a failure.  Written out.
                ret = info.get("ret")
                ret_ok = (isinstance(ret, int) and ret == 0)
                if not ret_ok or not info.get("bytes"):
                    bad.append(key)
            if bad:
                if attempt == 0:
                    retr = {"reason": "save failed for %s; re-running the export"
                            % "/".join(bad)}
                    # Preserve diagnostic lock information; never delete a
                    # lock on the assumption that it belongs to this process.
                    for lk in ("owner_lock_cleared", "owner_lock_kept"):
                        if exd.get(lk):
                            retr[lk] = exd[lk]
                    evidence["export_retry"] = retr
                    continue
                return finish(8, "export failed for %s: %s"
                              % ("/".join(bad), save))

            break

        bb = _step_extent(staged)
        evidence["step_bbox"] = None if bb is None else [round(v, 3) for v in bb]
        HO.publish(staged, step, proof)
        evidence["handover"] = proof
        evidence["step"] = {"path": step.as_posix(),
                            "bytes": int((save.get("step") or {}).get("bytes") or 0)}
        evidence["prt"] = {"path": prt.as_posix(),
                           "bytes": int((save.get("prt") or {}).get("bytes") or 0)}
        # The export chunk ended with this turn's document ACTIVATED and its
        # path set to the session part file.  With keep_open the document
        # simply stays that way: the part the user just requested is the one
        # open in their SolidWorks.  If activation failed (the doc somehow
        # closed between build and save), open it so the handover is visible.
        # The old close-down is opt-in now (keep_open=False).
        if keep_open:
            evidence["keep_open"] = True
        else:
            await CAD._close_quiet(session, _QuietBus())
            evidence["keep_open"] = False
        return finish(0, step=step.as_posix())

    except Exception as exc:
        import events as EV
        return finish(9, "replay crashed: %s" % EV.describe_exception(exc))


def session_root(default_root=None) -> Path:
    """Where modelling sessions live: CAE_AGENT_SW_SESSIONS, else <repo>/sessions.

    The literal used to be the author's drive path.  A
    clone keeps its sessions next to its own code instead (``sessions/`` is
    gitignored: they hold the person's part files and turn evidence).
    """
    import os
    if default_root is None:
        default_root = Path(__file__).resolve().parent.parent / "sessions"
    return Path(os.environ.get("CAE_AGENT_SW_SESSIONS", default_root)).resolve()


def attempt_stamp() -> str:
    """A collision-proof folder suffix: seconds + 5 sub-second digits.

    Two attempts in the same second (a refusal then a re-ask) must not share
    a folder, and %f-free 100 ms would still collide on a fast refusal path.
    """
    t = time.time()
    return "%s_%05d" % (time.strftime("%Y%m%d_%H%M%S"),
                        int((t - int(t)) * 100000))


def attempt_out_dir(session_id, turn, stamp=None, root=None) -> Path:
    """Where a NEW attempt writes its evidence: ``turn<N>_<stamp>/``.

    2026-11-25: every attempt (a failed one, a re-ask, a retry) gets its own
    folder, so an attempt can never overwrite or read another attempt's
    evidence.  ``stamp=None`` keeps the legacy ``turn<N>/`` -- that is how
    old sessions are read, and "missing stamp = old behaviour" is the same
    missing-key contract the whole session layout runs on.
    """
    if stamp is None:
        return plan_out_dir(session_id, turn, root)
    return session_dir_for(session_id, root) / ("turn%d_%s"
                                                 % (int(turn), str(stamp)))


def session_dir_for(sid, root=None) -> Path:
    if not SS._ID_RE.match(str(sid or "")):
        raise ReplayRefusal("bad session id %r" % (sid,))
    return (root or session_root()) / str(sid)


def plan_out_dir(session_id, turn, root=None) -> Path:
    """Where turn N's solid lands: sessions/<id>/turn<N>/."""
    return session_dir_for(session_id, root) / ("turn%d" % int(turn))


def record(session_id, verdict, measured, gate, replay_result,
           user_text, ops, root=None, timing=None) -> dict:
    """Fold a PASSED replay into the session on disk (atomic, sw_session).

    The measured numbers are what the next turn's gate starts from -- the
    predecessor the interval band is built against, never an expectation.
    """
    if int(replay_result.get("rc") or 0) != 0:
        raise ReplayRefusal("cannot record a turn the replay refused: %s"
                            % replay_result.get("reason"))
    d = session_dir_for(session_id, root)
    sess = SS.load_session(d)
    n = int(sess.get("turn", 0)) + 1
    entry = SS.record_turn(d, sess, n, user_text, ops, verdict,
                           measured=measured, gate=gate,
                           step=replay_result.get("step"),
                           timing=timing,
                           # The replay's evidence (script table, build calls,
                           # gate verdict, measurements, prompt size) must be
                           # IN this call.  It used to be set on the returned
                           # entry AFTER record_turn had already saved the
                           # session, so `evidence` never reached disk -- every
                           # turn on file had evidence: null (found 2026-11-17,
                           # recorded as a "lost field" todo).  record_turn
                           # writes whatever it is given in the same atomic save.
                           evidence=replay_result.get("evidence"),
                           # "Model in the current file" is defined by the
                           # session-level part pair this replay wrote: the
                           # NEXT turn's SaveAs3 target is exactly these two
                           # paths, and the card shows them.
                           current_file={"prt": replay_result.get("prt"),
                                         "step": replay_result.get("step")})
    return entry
