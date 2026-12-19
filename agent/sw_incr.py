# -*- coding: utf-8 -*-
"""Incremental SolidWorks executor — the fast path, with `sw_rebuild.replay`
as its fallback.

Why this file exists
--------------------
``sw_rebuild.replay`` mints a FRESH part every turn and replays the whole
step table.  That is bullet-proof (a failed turn can never poison the next
one) but its cost grows with the table: turn N rebuilds N steps to add one.

This module executes only the DELTA on the document the previous turn left
behind.  Everything it does is a spelling measured on this machine
(``runs/probe_incr/PROBE.md``, probes P1 / P2 / P3e / P45):

    added     a delta-only ``sw_script.run_steps`` call lands on the
              document that is already open         (P1: 320000 -> 307433.629)
    dropped   select the LAST REAL feature (folders/planes/sketches filtered
              out -- ``GetFeatures(False)`` returns the whole tree, in TREE
              order on this build) then ``Select2`` + ``EditDelete``
                                                     (P2: 307433.629 -> 320000)
    replaced  ``doc.EditSketch()`` (a METHOD) -> delete the sketch's segments
              -> redraw -> ``InsertSketch(True)`` -> read ``EditRebuild3``
              (a PROPERTY) and the DOWNSTREAM feature recomputes untouched
                                            (P3e: D20 -> D30 = 291725.666)
    gate      still measured on the WHOLE part, still refuses a wrong
              expectation                       (P45 T5: 3.81% > 0.5% -> refused)

Five rules this module obeys, each one learned from a failed probe
--------------------------------------------------------------------
1. **Never call ``create_new_part``.**  ``run_steps`` deliberately does not
   (``sw_script.py``: "The caller owns the part"); the document is opened with
   ``open_document`` on the session's own ``part.SLDPRT``.
2. **Never save until the gate has passed.**  The delta is applied IN MEMORY.
   A failure closes the document without saving, so the file on disk is still
   the previous good part and the full replay can safely take over.
3. **Any doubt means fallback.**  An unsupported change shape, a missing
   ``part.SLDPRT``, a COM error, a gate miss -- all of them return
   ``sw_rebuild.replay(...)`` unchanged.  The slow path is the contract; this
   module only ever replaces it with something it can prove.
4. **Reuse, do not reimplement.**  ``REMEASURE``, ``UNION_CODE``,
   ``_export_chunk`` and ``sw_session.check_gate`` are imported from the
   shipping modules, so the number the gate judges and the number the STEP is
   verified against are produced by exactly the same code as before.
5. **Say which path ran.**  ``evidence["exec"]`` is "incr" or "replay" and
   ``evidence["incr_fallback"]`` carries the reason, so the page and the
   post-mortem never have to guess.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import cad_stage as CAD
import sw_rebuild as SWRB
import sw_script as SWSC
import sw_session as SWS
import step_handover as HO

#: Evidence file name, identical to sw_rebuild's so every reader (the runner's
#: history, the failure archive) keeps working with no change.
EVIDENCE_NAME = SWRB.EVIDENCE_NAME

#: Feature type fragments that are NOT deletable features.  Measured by P2a on
#: this build: GetFeatures(False) returns the whole tree and index 0 is 收藏
#: (FavoriteFolder), so a "delete the newest feature" that trusts the order
#: silently deletes a folder and changes nothing.
_NOT_FEATURES = ("Folder", "RefPlane", "Origin", "Light", "Annotation",
                 "Table", "Notes", "Detail", "Ink", "Sensor", "Material",
                 "Eqn", "History", "Favorite", "SelectionSet", "Comments",
                 "Docs", "Config")


# --------------------------------------------------------------------------
# pure planning (offline-testable: no COM, no SolidWorks)
# --------------------------------------------------------------------------
def plan_delta(changes, tree, part_exists, prev_steps=None) -> dict | None:
    """What (if anything) can this turn do incrementally?

    ``None`` means "use the full replay".  Anything this function does not
    positively recognise returns ``None`` -- an unknown shape must never be
    executed on a live document.
    """
    if not isinstance(changes, dict) or not part_exists:
        return None
    if changes.get("rewrote"):
        return None
    steps = (tree or {}).get("script_steps") or []
    added = [int(n) for n in (changes.get("added") or [])]
    replaced = changes.get("replaced")
    dropped = bool(changes.get("dropped"))
    shapes = sum([bool(added), replaced is not None, bool(dropped)])
    if shapes != 1:
        # a turn that adds AND drops, or an empty change, is not a tested
        # shape; the replay path handles all of them.
        return None
    if added:
        wanted = set(added)
        picked = [s for s in steps if int(s.get("n") or 0) in wanted]
        if len(picked) != len(wanted):
            return None
        return {"kind": "added", "steps": picked}
    if dropped:
        return {"kind": "dropped"}
    target = [s for s in steps if int(s.get("n") or 0) == int(replaced)]
    if len(target) != 1:
        return None
    # Only the SKETCH may have changed.  P11 measured what happens otherwise:
    # the redraw reproduces the old geometry, the gate refuses, and the turn
    # costs 10-12 s against a 6.8 s full replay.  Refuse up front instead.
    if prev_steps is not None:
        old_step = None
        for s in prev_steps or []:
            if int(s.get("n") or 0) == int(replaced):
                old_step = s
                break
        if old_step is None or not sketch_only_change(old_step, target[0]):
            return None
    ordinal = sketch_ordinal(steps, int(replaced))
    if not ordinal:
        return None
    return {"kind": "replaced", "step": target[0],
            "sketch_ordinal": ordinal,
            "expected_sketches": table_sketch_count(steps)}


def _no_delta_reason(changes, prt, tree=None, prev_steps=None) -> str:
    """Why plan_delta() refused -- in words a person reading the page can use."""
    if not isinstance(changes, dict):
        return "no change set for this turn"
    if changes.get("rewrote"):
        return "the whole step table was rewritten"
    if not prt.is_file():
        return "no previous part on disk (first turn)"
    shapes = sum([bool(changes.get("added") or []),
                  changes.get("replaced") is not None,
                  bool(changes.get("dropped"))])
    if shapes == 0:
        return "the plan repeats the previous table (no change)"
    if shapes > 1:
        return "the turn changes the table in more than one way at once"
    if changes.get("replaced") is not None:
        n_rep = changes.get("replaced")
        if prev_steps is not None and tree is not None:
            new_step = None
            for s in (tree or {}).get("script_steps") or []:
                if int(s.get("n") or 0) == int(n_rep):
                    new_step = s
                    break
            old_step = None
            for s in prev_steps or []:
                if int(s.get("n") or 0) == int(n_rep):
                    old_step = s
                    break
            if new_step is not None and old_step is not None \
                    and not sketch_only_change(old_step, new_step):
                # P11: this is the common, understandable case.  "把底板改成
                # 50 厚" changes the EXTRUSION, not the sketch.
                return ("step %s changes the feature parameters (depth / "
                        "through_all), not the sketch: the in-place redraw "
                        "cannot reach that" % n_rep)
            if new_step is not None and old_step is not None:
                # The sketch changed and nothing else did -- but one of the
                # drawing calls is one this module cannot re-issue.  Say THAT,
                # not "the feature parameters changed" (the old, wrong reason).
                unsupported = _unsupported_redraw(old_step, new_step)
                if unsupported:
                    return ("step %s only redraws its sketch, but %s cannot be "
                            "re-issued in place yet: falling back to a full "
                            "replay" % (n_rep, unsupported))
        return "step %s cannot be located in the tree by counting sketches" \
               % n_rep
    return "the changed steps are not in the table"


def sketch_ordinal(steps, n) -> int:
    """Which ProfileFeature (1-based, TREE order) does step ``n`` own?

    Measured 2026-11-17 on a real 4-turn run: the replaced path used to edit
    "the last sketch in the tree", which is step ``n``'s sketch ONLY when
    step ``n`` is the last step.  Editing the centre hole of a three-step part
    therefore cleared the SIDE hole's sketch and the gate caught a part that
    was 1.09% wrong.  The safety net worked; the fast path lied.

    Counting the sketch calls in the TABLE (steps are ordered, and every step
    this module supports creates exactly one sketch) gives the sketch's
    position among the tree's ProfileFeatures.  Returns 0 when the count
    cannot be established, which makes the caller fall back.
    """
    count = 0
    for step in sorted((steps or []), key=lambda s: int(s.get("n") or 0)):
        n_step = int(step.get("n") or 0)
        if step.get("kind") != "mcp":
            # A COM step's code is free-form: it can open any number of
            # sketches without the calls list saying so, which makes the tree
            # position of every LATER sketch unknowable from the table.
            # Never guess -- the caller falls back to the full replay.
            if n_step <= int(n):
                return 0
            continue
        names = [c[0] if isinstance(c, (list, tuple)) else (c or {}).get("tool")
                 for c in (step.get("calls") or [])]
        made = sum(1 for name in names
                   if name in ("create_sketch", "create_sketch_on_face"))
        count += made
        if n_step == int(n):
            return count if made == 1 else 0
    return 0


def table_sketch_count(steps) -> int:
    """How many sketches the WHOLE step table creates; 0 when unknowable.

    A COM step's code is free-form, so one COM step anywhere makes the count
    unknowable and the caller falls back (the same rule as sketch_ordinal).
    """
    total = 0
    for step in steps or []:
        if step.get("kind") != "mcp":
            return 0
        names = [c[0] if isinstance(c, (list, tuple)) else (c or {}).get("tool")
                 for c in (step.get("calls") or [])]
        total += sum(1 for name in names
                     if name in ("create_sketch", "create_sketch_on_face"))
    return total


#: The MCP calls that draw INSIDE the sketch.  These are the only ones
#: `_replace_code` can commit: it opens the existing sketch, clears it and
#: re-issues these calls.  Everything else in a step is a FEATURE parameter
#: (extrusion depth, through_all, the plane) and is out of reach -- measured
#: in P11, where a depth change produced the old volume and the gate refused.
#:
#: ``draw_polygon`` was missing until 2026-11-23, which made a turn that only
#: changed a polygon's vertices read as "step N changes the feature parameters"
#: -- the right DECISION (``_replace_code`` has no polygon branch, so the redraw
#: would not apply it) with a WRONG reason, which misleads whoever reads the
#: fallback line.  It is in the list now; ``_replace_code`` still refuses it by
#: name, see `_REDRAW_UNSUPPORTED`.
_SKETCH_TOOLS = ("create_sketch", "create_sketch_on_face", "draw_circle",
                 "draw_rectangle", "draw_line", "draw_arc", "draw_polygon")

#: Sketch calls this module can list but cannot re-issue in place.  Adding a
#: polygon branch means re-deriving sides/radius/phase from the args, which is
#: a different change with its own probe; until then the reason must say so
#: instead of blaming the feature parameters.
_REDRAW_UNSUPPORTED = ("draw_polygon",)


def _call_parts(step):
    """(sketch calls, everything else) as sorted, comparable tuples."""
    sketch, rest = [], []
    for c in (step or {}).get("calls") or []:
        if isinstance(c, (list, tuple)) and len(c) >= 2:
            tool, args = str(c[0]), (c[1] or {})
        elif isinstance(c, dict):
            tool, args = str(c.get("tool")), (c.get("args") or {})
        else:
            continue
        # sorted key=value so two spellings of the same call compare equal
        item = (tool, tuple(sorted((str(k), repr(v)) for k, v in args.items())))
        (sketch if tool in _SKETCH_TOOLS else rest).append(item)
    return tuple(sorted(sketch)), tuple(sorted(rest))


def sketch_only_change(old_step, new_step) -> bool:
    """True when ONLY the sketch-drawing calls differ between the two versions.

    False means the in-place redraw would reproduce the old geometry and leave
    the change unapplied -- which the gate then refuses, at the price of a
    wasted build.  measured in P11 (cases B, C, D).
    """
    if not isinstance(old_step, dict) or not isinstance(new_step, dict):
        return False
    old_sk, old_rest = _call_parts(old_step)
    new_sk, new_rest = _call_parts(new_step)
    if old_rest != new_rest:
        # the feature parameters changed.  Redrawing the sketch cannot apply
        # them, whether or not the sketch ALSO changed (case C).
        return False
    return old_sk != new_sk


def can_replace_in_place(step) -> bool:
    """Is this step's geometry editable by redrawing its sketch?

    Only ``mcp`` steps whose calls build EXACTLY ONE sketch and consume it
    with an extrusion/cut are supported.  The redraw is done by replaying the
    step's drawing calls inside an open sketch (measured in P3e with
    CreateCircleByRadius), so:

    * a pure COM step is refused -- its code is not transcribed here;
    * a step with TWO sketches is refused -- ``_replace_code`` opens the LAST
      sketch only, so redrawing both calls into it would silently put the
      second profile in the wrong sketch.  Measured 2026-11-17 on such a
      step: the generated code drew both circles into the last sketch, which
      is wrong geometry rather than a failure.  Refusing costs one full
      replay; being wrong costs a bad part.
    * a step drawing a polygon is refused -- ``_replace_code`` has no branch
      for it.  Adding ``draw_polygon`` to ``_SKETCH_TOOLS`` fixed the REASON
      (it used to blame the feature parameters); the capability is still
      absent, see ``_REDRAW_UNSUPPORTED``.
    """
    if not isinstance(step, dict) or step.get("kind") != "mcp":
        return False
    calls = step.get("calls") or []
    names = [c[0] if isinstance(c, (list, tuple)) else (c or {}).get("tool")
             for c in calls]
    if not names:
        return False
    if any(n in _REDRAW_UNSUPPORTED for n in names):
        return False
    sketches = sum(1 for n in names
                   if n in ("create_sketch", "create_sketch_on_face"))
    if sketches != 1:
        return False
    has_sketch = sketches == 1
    has_op = any(n in ("extrude_sketch", "cut_extrude") for n in names)
    return bool(has_sketch and has_op)


def _unsupported_redraw(old_step, new_step):
    """The first drawing call in ``new_step`` this module cannot re-issue, or "".

    Used only to NAME the reason when the sketch changed and nothing else did.
    A tool whose args the caller changed but whose DRAWING this module has a
    branch for is fine; the polygon is the one it does not.
    """
    for c in (new_step or {}).get("calls") or []:
        tool = c[0] if isinstance(c, (list, tuple)) else (c or {}).get("tool")
        if tool in _REDRAW_UNSUPPORTED:
            return str(tool)
    for c in (old_step or {}).get("calls") or []:
        tool = c[0] if isinstance(c, (list, tuple)) else (c or {}).get("tool")
        if tool in _REDRAW_UNSUPPORTED:
            return str(tool)
    return ""


# --------------------------------------------------------------------------
# small COM helpers shared by the delta kernels
# --------------------------------------------------------------------------
_PRELUDE_TEMPLATE = r"""
import json as _j
import win32com.client as _wc
import pythoncom as _pc
_M = 0.001
_E = _wc.VARIANT(_pc.VT_DISPATCH, None)
_NOT_FEATURES = __NOT_FEATURES__
_out = {"err": None}

def _prop(_obj, _name):
    # SolidWorks exposes some members as PROPERTIES and others as METHODS on
    # the same build; calling a property raises 找不到成员 / "'bool' object is
    # not callable".  Measured in P3a/P3c.
    _v = getattr(_obj, _name)
    return _v() if callable(_v) else _v

def _vol():
    _bs = doc.GetBodies2(0, True) or []
    _v = 0.0
    for _b in _bs:
        try:
            _v += float(_b.GetMassProperties(1.0)[3]) * 1.0e9
        except Exception:
            pass
    return round(_v, 3), len(_bs)

def _real_features():
    # TREE ORDER on this build (P2a), folders and datums filtered out.
    # A sketch (ProfileFeature) is skipped: it is consumed by its feature.
    _out = []
    for _f in (doc.FeatureManager.GetFeatures(False) or []):
        try:
            _t = str(_f.GetTypeName2)
            _n = str(_f.Name)
        except Exception:
            continue
        if any(_s in _t for _s in _NOT_FEATURES) or _t == "ProfileFeature":
            continue
        _out.append((_f, _n, _t))
    return _out
"""


def _prelude() -> str:
    """The shared COM preamble, with the feature-type filter filled in.

    A FUNCTION, not a module constant: concatenating a name with a raw
    string literal at module level is a syntax error in Python, and the
    selftest compiles every generated kernel so that class of bug cannot
    reach SolidWorks.
    """
    return _PRELUDE_TEMPLATE.replace("__NOT_FEATURES__",
                                     repr(_NOT_FEATURES))


def _drop_code(expected_path=None) -> str:
    # The live path binds this destructive operation to the approved source.
    return HO.DOCUMENT_IDENTITY_CODE + _prelude() + "\n_expected_path = " + repr(expected_path) + r"""
try:
    if _expected_path is not None:
        if (not _is_active_document(sw, doc) or
                _doc_key(doc)[1] != _id_os.path.normcase(_id_os.path.abspath(_expected_path))):
            raise RuntimeError("drop source document identity mismatch")
    _rf = _real_features()
    _out["features"] = [(_n, _t) for (_f, _n, _t) in _rf]
    if not _rf:
        _out["err"] = "no deletable feature in the tree"
    else:
        _obj, _name, _type = _rf[-1]
        _out["target"] = _name
        _out["target_type"] = _type
        doc.ClearSelection2(True)
        _out["selected"] = bool(_obj.Select2(False, 0))
        if not _out["selected"]:
            raise RuntimeError("could not select last real feature; nothing deleted")
        _out["deleted"] = bool(doc.EditDelete())
        _out["vol"], _out["bodies"] = _vol()
except Exception as _e:
    _out["err"] = type(_e).__name__ + ": " + str(_e)[:250]
result = _j.dumps(_out)
"""


def _replace_code(step, sketch_ordinal=0,
                  expected_sketches=0) -> str:
    """Redraw one step's sketch in place, then let the feature recompute.

    The MCP calls of the step are transcribed into sketch-manager calls:
    ``create_sketch`` / ``create_sketch_on_face`` become the selection that
    opens the sketch (the sketch already exists -- it is the one we are
    editing), and the drawing calls are replayed verbatim.  Measured in P3e
    for a circle; rectangle / line / arc use the same manager calls the MCP
    tools do.
    """
    calls = step.get("calls") or []
    draw = []
    for c in calls:
        if isinstance(c, (list, tuple)) and len(c) >= 2:
            tool, args = c[0], c[1] or {}
        else:
            continue
        if tool == "draw_circle":
            draw.append("doc.SketchManager.CreateCircleByRadius("
                        "%s * _M, %s * _M, 0.0, %s * _M)"
                        % (float(args.get("x") or 0),
                           float(args.get("y") or 0),
                           float(args.get("radius") or 0)))
        elif tool == "draw_rectangle":
            draw.append("doc.SketchManager.CreateCornerRectangle("
                        "%s * _M, %s * _M, 0, %s * _M, %s * _M, 0)"
                        % (float(args.get("x1") or 0),
                           float(args.get("y1") or 0),
                           float(args.get("x2") or 0),
                           float(args.get("y2") or 0)))
        elif tool == "draw_line":
            draw.append("doc.SketchManager.CreateLine("
                        "%s * _M, %s * _M, 0, %s * _M, %s * _M, 0)"
                        % (float(args.get("x1") or 0),
                           float(args.get("y1") or 0),
                           float(args.get("x2") or 0),
                           float(args.get("y2") or 0)))
        elif tool == "draw_arc":
            draw.append("doc.SketchManager.CreateArc("
                        "%s * _M, %s * _M, 0, %s * _M, 0, 0,"
                        " %s * _M, 0, 0, 1)"
                        % (float(args.get("cx") or 0),
                           float(args.get("cy") or 0),
                           float(args.get("radius") or 0),
                           float(args.get("radius") or 0)))
    body = "\n        ".join(draw) if draw else "pass"
    picked = _prelude() + r"""
try:
    _ordinal = __ORDINAL__
    _names = []
    for _f in (doc.FeatureManager.GetFeatures(False) or []):
        try:
            if str(_f.GetTypeName2) == "ProfileFeature":
                _names.append(str(_f.Name))     # TREE ORDER (measured, P2a)
        except Exception:
            pass
    _out["sketches"] = _names
    _expect = __EXPECTED__
    # The document MUST match the step table before a positional reference is
    # safe.  Measured 2026-11-17: a reused working directory left six sketches
    # in the part while the table had three, so the ordinal pointed at a stale
    # sketch and the redraw silently changed nothing.  Refuse instead.
    if _expect and len(_names) != _expect:
        _out["err"] = ("document has %d sketches, the step table expects %d: "
                       "not editing a sketch I cannot prove is the right one"
                       % (len(_names), _expect))
    # the sketch THIS step owns -- never "the last one" (that bug made a real
    # turn edit the side hole instead of the centre hole, 2026-11-17)
    _sk = (_names[_ordinal - 1]
           if not _out["err"] and 0 < _ordinal <= len(_names) else None)
    _out["sketch"] = _sk
    if not _sk:
        _out["err"] = "no sketch in the tree"
    else:
        doc.ClearSelection2(True)
        _out["selected"] = bool(doc.Extension.SelectByID2(
            _sk, "SKETCH", 0, 0, 0, False, 0, _E, 0))
        doc.EditSketch()                 # METHOD on this build
        _act = doc.SketchManager.ActiveSketch      # PROPERTY
        _segs = list((_act.GetSketchSegments or ()) if _act is not None else ())
        _out["segments_before"] = len(_segs)
        for _sg in _segs:
            _sg.Select(True)
        _out["cleared"] = bool(doc.EditDelete())
        _out["segments_after_delete"] = len(
            list(_act.GetSketchSegments or ()))
        """ + body + r"""
        doc.SketchManager.InsertSketch(True)
        _out["rebuilt"] = bool(doc.EditRebuild3)   # PROPERTY
        _out["vol"], _out["bodies"] = _vol()
except Exception as _e:
    _out["err"] = type(_e).__name__ + ": " + str(_e)[:250]
result = _j.dumps(_out)
"""
    return (picked.replace("__ORDINAL__", str(int(sketch_ordinal or 0)))
                  .replace("__EXPECTED__", str(int(expected_sketches or 0))))


# --------------------------------------------------------------------------
# the station
# --------------------------------------------------------------------------
async def _passthrough(session, tree, out_dir, turn, gate, session_dir,
                       part_dir, keep_open, on_progress, prompt, why) -> dict:
    """Run the SHIPPING replay and still say so.

    This is the branch for "there is no delta to apply at all" -- the first
    turn, a rewritten table, a step that cannot be redrawn.  Calling
    ``sw_rebuild.replay`` directly left ``exec`` unset, and the page then said
    nothing about the executor (measured on the user's run, 2026-11-17).
    """
    res = await SWRB.replay(session, tree, out_dir, turn=turn, gate=gate,
                            session_dir=session_dir, part_dir=part_dir,
                            keep_open=keep_open, on_progress=on_progress,
                            prompt=prompt)
    ev = res.get("evidence")
    if isinstance(ev, dict):
        ev["exec"] = ev.get("exec") or "replay"
        ev["incr_skip"] = str(why)[:300]
        try:
            (Path(out_dir) / EVIDENCE_NAME).write_text(
                json.dumps(ev, ensure_ascii=False, indent=2, default=str)
                + "\n", encoding="utf-8")
        except OSError:
            pass
    return res


async def replay(session, tree, out_dir, turn=1, gate=None, session_dir=None,
                 part_dir=None, keep_open=True, on_progress=None,
                 prompt=None, changes=None, prev_steps=None) -> dict:
    """Incremental counterpart of ``sw_rebuild.replay`` -- same signature,
    same return contract, same evidence keys.

    Returns ``sw_rebuild.replay``'s result verbatim whenever it decides the
    delta cannot be trusted, so a caller can switch this on with no other
    change and still be running the old code on every unsupported turn.
    """
    def _p(phase, text, detail=None):
        if on_progress is None:
            return
        try:
            on_progress(phase, text, detail)
        except Exception:               # noqa: BLE001 -- reporting only
            pass

    out_dir = Path(out_dir).resolve()
    part_dir = Path(part_dir).resolve() if part_dir is not None else None
    base = part_dir if part_dir is not None else out_dir
    prt = SWRB.native_part_path(base) if part_dir is not None else base / SWRB.PRT_NAME
    step_path = base / (SWRB.PART_STEP_NAME if part_dir is not None
                        else SWRB.STEP_NAME)
    prt_name = prt.name

    def refuse(reason, **details):
        out_dir.mkdir(parents=True, exist_ok=True)
        ev = {"turn": int(turn), "out_dir": out_dir.as_posix(), "status": "failed",
              "rc": 8, "exec": "incr", "reason": reason, **details}
        ep = out_dir / EVIDENCE_NAME
        if ep.is_file():
            try:
                archived = SWRB.archive_name(json.loads(ep.read_text(encoding="utf-8")), turn)
                if archived:
                    ep.rename(out_dir / archived)
            except (OSError, ValueError):
                pass
        ep.write_text(json.dumps(ev, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return {"rc": 8, "reason": reason, "evidence": ev, "step": None,
                "prt": prt.as_posix(), "measured": details.get("measured")}

    prev = (prev_steps or {}).get("script_steps") \
        if isinstance(prev_steps, dict) else prev_steps
    plan = plan_delta(changes, tree, prt.is_file(), prev_steps=prev)
    if plan is None:
        return await _passthrough(
            session, tree, out_dir, turn, gate, session_dir, part_dir,
            keep_open, on_progress, prompt,
            _no_delta_reason(changes, prt, tree=tree, prev_steps=prev))
    if plan["kind"] == "replaced" and not can_replace_in_place(plan["step"]):
        return await _passthrough(
            session, tree, out_dir, turn, gate, session_dir, part_dir,
            keep_open, on_progress, prompt,
            "step %s is not redrawable in place (kind=%s)"
            % ((plan["step"] or {}).get("n"), (plan["step"] or {}).get("kind")))

    _p("open", "增量：打开上一轮的零件")
    opened = await CAD._call(session, "connect_solidworks", {}, timeout=300)
    ok = opened.get("ok")
    if not ok:
        return await _fallback(session, tree, out_dir, turn, gate, session_dir,
                               part_dir, keep_open, on_progress, prompt,
                               "connect failed")
    await CAD._call(session, "set_units", {"unit": "mm"}, timeout=180)
    opened = await CAD._call(session, "open_document",
                             {"filepath": prt.as_posix()}, timeout=300)
    if not opened.get("ok"):
        return await _fallback(session, tree, out_dir, turn, gate, session_dir,
                               part_dir, keep_open, on_progress, prompt,
                               "open_document: %s" % opened.get("error"))

    identity = await CAD._kernel(session, HO.identity_source(), timeout=180)
    ident = identity.get("data") or {}
    if not identity.get("ok") or not HO.same_path(ident.get("path"), prt):
        return refuse("incremental source document identity mismatch", identity=ident)

    # A drop fallback may discard only the verified session document. If the
    # transport raised mid-call, completion is unknown: refuse, do not send
    # another mutation into an uncertain session.
    async def recover_drop(why):
        try:
            current = await CAD._kernel(session, HO.identity_source(), timeout=180)
            if (not current.get("ok") or not HO.same_path(
                    (current.get("data") or {}).get("path"), prt)):
                return refuse("drop fallback refused: source identity uncertain",
                              drop_reason=why, identity=current)
            closed = await CAD._call(session, "close_document", {"save": False})
            if not closed.get("ok"):
                return refuse("drop fallback refused: could not discard delta",
                              drop_reason=why, close=closed)
        except Exception as exc:
            return refuse("drop fallback refused: " + type(exc).__name__ + ": " + str(exc),
                          drop_reason=why)
        return await _fallback(session, tree, out_dir, turn, gate, session_dir,
                               part_dir, keep_open, on_progress, prompt, why,
                               close=False)

    # The drop/replace branches retain their kernel reports for the gate.
    replace_report = None

    # ---- apply the delta, in memory, never saving yet --------------------
    if plan["kind"] == "added":
        _p("replay", "增量：追加 %d 步" % len(plan["steps"]))
        res = await SWSC.run_steps(session, plan["steps"],
                                   on_progress=on_progress)
        if not res.get("ok"):
            return await _fallback(session, tree, out_dir, turn, gate,
                                   session_dir, part_dir, keep_open,
                                   on_progress, prompt,
                                   "run_steps: %s" % res.get("error"))
        # The shape counts ride run_steps' post-measure (2026-11-25).  The
        # gate's hole rule stands down on a missing key, so the drop/replace
        # paths below leave them None until the REMEASURE at the end of the
        # branch fills them -- its snippet now carries the three counts.
        measured = {k: res.get(k) for k in
                    ("bodies", "volume_mm3", "bbox_mm",
                     "faces", "edges", "circles")}
        delta_note = {"kind": "added", "steps": len(plan["steps"])}
    elif plan["kind"] == "dropped":
        _p("replay", "增量：删除最后一步的特征")
        try:
            code = _drop_code(prt.as_posix())
        except Exception as exc:
            return await recover_drop("drop code: " + type(exc).__name__ + ": " + str(exc))
        try:
            k = await CAD._kernel(session, code, timeout=300)
        except Exception as exc:
            return refuse("drop kernel completion uncertain: " + type(exc).__name__ + ": " + str(exc))
        data = (k.get("data") or {}) if k.get("ok") else {}
        if not isinstance(data, dict):
            return refuse("drop kernel returned malformed evidence")
        if not k.get("ok") or data.get("err") or not data.get("deleted"):
            return await recover_drop("drop: %s" % (data.get("err")
                                                    or k.get("error")
                                                    or "EditDelete returned False"))
        replace_report = data
        measured = {"bodies": data.get("bodies"),
                    "volume_mm3": data.get("vol"), "bbox_mm": None}
        delta_note = {"kind": "dropped", "target": data.get("target")}
    else:                                          # replaced
        _p("replay", "增量：原地修改第 %s 步的草图" % plan["step"].get("n"))
        k = await CAD._kernel(
            session,
            _replace_code(plan["step"], plan["sketch_ordinal"],
                          plan.get("expected_sketches") or 0),
            timeout=300)
        data = (k.get("data") or {}) if k.get("ok") else {}
        if not k.get("ok") or data.get("err"):
            return await _fallback(session, tree, out_dir, turn, gate,
                                   session_dir, part_dir, keep_open,
                                   on_progress, prompt,
                                   "replace: %s | %s"
                                   % (data.get("err") or k.get("error"),
                                      json.dumps(data, ensure_ascii=False,
                                                 default=str)[:700]))
        # "no error but the volume did not move" is a DIFFERENT failure from
        # an exception, and it is silent unless it is said out loud: keep the
        # kernel's own report on the evidence even on the happy path.
        replace_report = data
        measured = {"bodies": data.get("bodies"),
                    "volume_mm3": data.get("vol"), "bbox_mm": None}
        delta_note = {"kind": "replaced", "n": plan["step"].get("n")}

    # bbox for the gate: the delta paths that do not measure it get a
    # REMEASURE rather than a guessed box.
    if measured.get("bbox_mm") is None:
        try:
            m = await CAD._kernel(session, SWRB.REMEASURE, timeout=300)
        except Exception as exc:
            if plan["kind"] == "dropped":
                return refuse("drop remeasure completion uncertain: " + type(exc).__name__ + ": " + str(exc))
            raise
        if m.get("ok") and (m.get("data") or {}).get("volume_mm3"):
            measured.update(m["data"])
        else:
            if plan["kind"] == "dropped":
                return await recover_drop("drop remeasure failed")
            return await _fallback(session, tree, out_dir, turn, gate,
                                   session_dir, part_dir, keep_open,
                                   on_progress, prompt, "remeasure failed")

    # ---- the gate: unchanged semantics, whole part ----------------------
    gv = SWS.check_gate(measured, gate)
    if not gv.get("ok"):
        if plan["kind"] == "dropped":
            return await recover_drop("drop gate: %s | %s" % (
                "; ".join(gv.get("reasons") or []),
                json.dumps(replace_report, ensure_ascii=False, default=str)[:700]))
        # The kernel's own report rides the reason: without it, "the volume
        # did not move" is indistinguishable from "the wrong sketch was
        # edited" once the fallback overwrites the evidence (P7 turn 3).
        return await _fallback(session, tree, out_dir, turn, gate, session_dir,
                               part_dir, keep_open, on_progress, prompt,
                               "gate: %s | %s"
                               % ("; ".join(gv.get("reasons") or []),
                                  json.dumps(replace_report,
                                             ensure_ascii=False,
                                             default=str)[:700]))

    # ---- export -----------------------------------------------------------
    # A part that is ALREADY saved as part.SLDPRT refuses SaveAs3 onto its own
    # path (ret 1, bytes unchanged -- measured in P8), which is why the first
    # version of this module always handed back to the full replay.  The
    # measured workaround (P9): write the PRT under a TEMP name, write the
    # STEP from that document, close it, swap the temp file in, reopen.
    _p("export", "增量：导出 SLDPRT 和 STEP")
    out_dir.mkdir(parents=True, exist_ok=True)
    previous_native = HO.backup_native(prt, out_dir)
    staged = HO.new_stage(out_dir)
    tmp_prt = prt.with_name(staged.stem + prt.suffix)
    ex = await HO.execute_export(session, tmp_prt, staged, measured, CAD._kernel, SWRB._export_chunk, CAD.step_counts)
    exd = (ex.get("data") or {}) if ex.get("ok") else {}
    save = exd.get("save") or {}
    counts = CAD.step_counts(staged) if staged.is_file() else {"solids": 0}
    proof = dict(exd.get("handover") or {}, stage=staged.as_posix())
    error = HO.verify_export(staged, measured, exd, counts)
    bad = [k for k in ("prt", "step")
           if not ((save.get(k) or {}).get("ret") == 0
                   and (save.get(k) or {}).get("bytes"))]
    if (not ex.get("ok") or error or bad or exd.get("open_modified")
            or exd.get("evict_failed")):
        # Do not close the active document or start a fallback when document
        # identity/inspection cleanup is uncertain. Preserve the prior STEP.
        return refuse("STEP handover refused: " + str(error or ex.get("error") or bad),
                      measured=measured, gate=gate, gate_verdict=gv, export=save,
                      export_details=exd, step_geometry=counts, handover=proof,
                      previous_native_backup=previous_native)

    # ---- swap the temp PRT in, then verify by reopening -------------------
    try:
        closed = await CAD._call(session, "close_document", {"save": False})
        if not closed.get("ok"):
            raise RuntimeError("could not close staged native part")
    except Exception as exc:
        return refuse(str(exc), measured=measured, handover=proof,
                      previous_native_backup=previous_native)
    try:
        os.replace(str(tmp_prt), str(prt))
    except OSError as exc:
        return refuse("native swap failed: " + str(exc), measured=measured,
                      handover=proof, previous_native_backup=previous_native)
    if keep_open:
        # reopen so the person's SolidWorks shows THIS turn's part, exactly as
        # the replay path leaves it.  The volume check below is the proof that
        # what was swapped in is this turn's geometry.
        reopened = await CAD._call(session, "open_document",
                                   {"filepath": prt.as_posix()}, timeout=300)
        if not reopened.get("ok"):
            return await _fallback(session, tree, out_dir, turn, gate,
                                   session_dir, part_dir, keep_open,
                                   on_progress, prompt,
                                   "reopen: %s" % reopened.get("error"))
        chk = await CAD._kernel(session, SWRB.REMEASURE, timeout=300)
        ident = await CAD._kernel(session, HO.identity_source(), timeout=180)
        reopen_error = HO.compare_geometry(measured, chk.get("data") or {})
        if (not chk.get("ok") or reopen_error or not ident.get("ok")
                or not HO.same_path((ident.get("data") or {}).get("path"), prt)):
            return refuse("reopened native part not verified: " + str(reopen_error or "identity mismatch"),
                          measured=measured, handover=proof,
                          previous_native_backup=previous_native)

    try:
        HO.publish(staged, step_path, proof)
    except (OSError, ValueError) as exc:
        return refuse("STEP publication failed: " + str(exc), measured=measured,
                      handover=proof, previous_native_backup=previous_native)
    evidence = {"turn": int(turn), "out_dir": out_dir.as_posix(),
                "handover": proof, "step_geometry": counts,
                "previous_native_backup": previous_native,
                "export_details": exd, "status": "done", "rc": 0, "exec": "incr",
                "incr_delta": delta_note,
                "incr_kernel": replace_report,
                "script": {"n_steps": len((tree or {}).get("script_steps") or []),
                           "source": "script_steps",
                           "steps": (tree or {}).get("script_steps") or []},
                "tree": {"n_script_steps": len((tree or {}).get("script_steps")
                                               or []),
                         "prompt": prompt},
                "measured": measured, "gate": gate, "gate_verdict": gv,
                "export": save, "keep_open": bool(keep_open),
                "step": {"path": step_path.as_posix()},
                "prt": {"path": prt.as_posix()}}
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / EVIDENCE_NAME).write_text(
            json.dumps(evidence, ensure_ascii=False, indent=2, default=str)
            + "\n", encoding="utf-8")
    except OSError:
        pass
    # Staged native document was already closed before swapping. With
    # keep_open=False do not close whichever unrelated document is now active.
    _p("done", "增量完成：%s 实体 · %.1f mm³"
       % (measured.get("bodies"), float(measured.get("volume_mm3") or 0)))
    return {"rc": 0, "reason": None, "evidence": evidence,
            "step": step_path.as_posix(), "prt": prt.as_posix(),
            "measured": measured}


async def _fallback(session, tree, out_dir, turn, gate, session_dir, part_dir,
                    keep_open, on_progress, prompt, why, *, close=True) -> dict:
    """Discard the in-memory delta and run the SHIPPING replay unchanged.

    ``close_document(save=False)`` is the whole safety mechanism: the file on
    disk is still the previous good part, so the replay starts from a clean
    slate exactly as it does today.
    """
    if close:
        try:
            await CAD._call(session, "close_document", {"save": False})
        except Exception:                   # noqa: BLE001
            pass
    res = await SWRB.replay(session, tree, out_dir, turn=turn, gate=gate,
                            session_dir=session_dir, part_dir=part_dir,
                            keep_open=keep_open, on_progress=on_progress,
                            prompt=prompt)
    ev = res.get("evidence")
    if isinstance(ev, dict):
        ev["exec"] = ev.get("exec") or "replay"
        ev["incr_fallback"] = str(why)[:300]
        try:
            (Path(out_dir) / EVIDENCE_NAME).write_text(
                json.dumps(ev, ensure_ascii=False, indent=2, default=str)
                + "\n", encoding="utf-8")
        except OSError:
            pass
    return res
