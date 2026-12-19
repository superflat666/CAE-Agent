#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Multi-turn SolidWorks modelling: the feature tree is the only source of truth.

Why this module exists
----------------------
The user says one sentence at a time: "build the big-end sleeve, OD 70, ID 50,
length 90" -- then "the small-end sleeve, OD 50, ID 32, length 60" -- then
"a boss at the apex, dia 45".  Each sentence is NOT a new model; it is the
next *edit* of ONE model.  This module holds that model as data (the
``cad_features`` tree, which ``cad_features.emit`` already knows how to turn
into a self-contained kernel chunk) and applies the LLM's incremental ops to it
as a PURE FUNCTION -- no COM, no files, no network.  The rebuild side
(``sw_rebuild``) re-plays the whole tree from scratch, every turn: create a
new part, emit the whole tree in one chunk, measure, gate, export.  In-place
edit APIs inside SolidWorks are never called -- the numbers in the tree are
the model, and the replay is the build.

That replay is what makes the hard gate possible: after every turn the new
part must be ONE solid (``bodies == 1``, trying the SWBODYADD union first when
the features left disconnected lumps), because a disconnected STEP is what
breaks Abaqus' stiffness matrix.  And because overlapping prisms do not add
their swept volumes, the volume gate is an INTERVAL, not a point:

* first turn of a session -- no measured predecessor.  The gate is whatever
  the planner declared: a point (exact analytic volume when every dimension
  is known, e.g. a 100 mm cube or a single sleeve) or the whole
  ``[0, sum-of-swept]`` band when overlaps are undecided.
* **add** turns -- material only goes in, so the measured volume can only
  grow, and it can grow by AT MOST the summed swept volume of the new
  features (overlap with what is already there eats the rest).  Band
  ``[v_prev, v_prev + swept_added]``.
* **delete** turns -- material only goes out: ``[v_prev - swept_del, v_prev]``.
* **move / edit** turns (feature F replaced by F') -- the predecessor bound
  moves by the old feature's sweep at worst, the upper bound gains the new
  one: ``[lo - swept(F), hi - swept(F) + swept(F')]`` clamped to >= 0.  A
  move that lands far from where the planner said can therefore still be
  caught by the interval when the band is tight, and is ALWAYS caught by the
  single-body gate or by the optional bounding-box check below.

The planner (``sw_planner``) may override the default band with a confident
point when the manual's template leaves no open dimension -- that is the
"cube" acceptance case, where the interval degenerates to the exact value and
the gate is as strict as the pre-knife-20 point gate.

Everything in here is testable offline: apply() is a dict in / dict out,
the volume math is closed-form, and the only import from the rest of the
agent is ``cad_features`` for pre-flight validation.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path

import cad_features as CADF


class SessionRefusal(Exception):
    """The turn cannot be applied to this session.  The message names why."""


# --------------------------------------------------------------------------
# swept volume -- closed form, per verified primitive
# --------------------------------------------------------------------------
def swept_volume(feature) -> float:
    """Analytic sweep of one extrude in mm^3.  Reference planes sweep nothing."""
    if (feature or {}).get("op") == "plane":
        return 0.0
    d = float(feature["depth"])
    shape = feature.get("shape", "ring")
    if shape == "ring":
        return math.pi * (float(feature["r_outer"]) ** 2
                          - float(feature["r_inner"]) ** 2) * d
    if shape == "disc":
        return math.pi * float(feature["r"]) ** 2 * d
    if shape == "rect":
        return float(feature["w"]) * float(feature["h"]) * d
    if shape == "polygon":
        return abs(CADF._area(feature["points"])) * d
    raise SessionRefusal("swept_volume: unknown shape %r" % (shape,))


def tree_swept_volume(tree) -> float:
    """Sum of the feature sweeps -- the OVERLAP-FREE upper bound of the part."""
    total = 0.0
    for f in (tree or {}).get("features", []):
        if f.get("op") == "extrude":
            total += swept_volume(f)
    return total


def feature_by_alias(tree, alias):
    for f in (tree or {}).get("features", []):
        if isinstance(f, dict) and f.get("as") == alias:
            return f
    return None


# --------------------------------------------------------------------------
# ops -- the LLM's incremental edits, applied one at a time
# --------------------------------------------------------------------------
#: op name -> the keys it must carry.  Deliberately small: add / edit / move /
#: delete.  Anything richer is spelled out of these -- a "rebuild this end"
#: is a delete plus two adds, and the interval gate composes.
OP_REQUIRED = {
    "add": ("feature",),
    "edit": ("as", "changes"),
    "move": ("as", "where"),
    "delete": ("as",),
}


def _aliases(tree):
    return [f.get("as") for f in tree.get("features", [])
            if isinstance(f, dict) and f.get("as")]


def _check_op_shape(ops) -> list:
    problems = []
    if not isinstance(ops, list) or not ops:
        return ["ops must be a non-empty list"]
    for i, one in enumerate(ops):
        where = "op %d" % i
        if not isinstance(one, dict):
            problems.append("%s: not a dict" % where)
            continue
        kind = one.get("op")
        if kind not in OP_REQUIRED:
            problems.append("%s: unknown op %r (known: %s)"
                            % (where, kind, ", ".join(sorted(OP_REQUIRED))))
            continue
        for key in OP_REQUIRED[kind]:
            if key not in one:
                problems.append("%s: missing %r" % (where, key))
    return problems


def _apply_one(tree, op):
    """Apply ONE op to ``tree`` in place, or raise SessionRefusal (typed).

    Every refusal names the offending alias and the reason, so the planner's
    error card is copy-pasteable.  No COM is touched anywhere in here.
    """
    kind = op["op"]
    feats = tree["features"]

    if kind == "add":
        feat = op["feature"]
        if not isinstance(feat, dict):
            raise SessionRefusal("add: 'feature' must be a dict")
        if feat.get("op") not in CADF.REQUIRED_KEYS:
            raise SessionRefusal("add: feature op %r is not a known primitive "
                                 "(known: %s)"
                                 % (feat.get("op"), ", ".join(sorted(CADF.REQUIRED_KEYS))))
        alias = feat.get("as")
        if not alias:
            raise SessionRefusal("add: the feature needs an 'as' alias so later "
                                 "sentences can move or delete it")
        if alias in CADF.BUILTIN_PLANES:
            raise SessionRefusal("add: alias %r collides with a built-in plane" % alias)
        if feature_by_alias(tree, alias) is not None:
            raise SessionRefusal("add: alias %r already exists (use 'edit' or "
                                 "'delete' first)" % alias)
        feats.append(dict(feat))
        return

    # from here on the op targets an existing alias
    target = feature_by_alias(tree, op["as"])
    if target is None:
        raise SessionRefusal("%s: no feature named %r in the tree (have: %s)"
                             % (kind, op["as"], ", ".join(_aliases(tree)) or "-"))

    if kind == "edit":
        changes = op["changes"]
        if not isinstance(changes, dict) or not changes:
            raise SessionRefusal("edit: 'changes' must be a non-empty dict")
        for bad in ("op", "as"):
            if bad in changes:
                raise SessionRefusal("edit: key %r cannot be changed (delete + add "
                                     "instead)" % bad)
        if changes.get("shape") and changes["shape"] != target.get("shape", "ring"):
            raise SessionRefusal("edit: changing the profile shape (%r -> %r) is a "
                                 "delete + add, not an edit"
                                 % (target.get("shape", "ring"), changes["shape"]))
        for key, value in changes.items():
            target[key] = value
        return

    if kind == "move":
        where = op["where"]
        if not isinstance(where, dict):
            raise SessionRefusal("move: 'where' must be a dict")
        if target.get("op") == "plane":
            # a reference plane moves through base/offset only; everything that
            # sketches on it moves with it -- which is the whole point.
            if "base" in where:
                # A built-in plane is a legal base name, so this is a plain
                # assignment: the tree still carries the key, validate() sees
                # "front" in its builtin set and passes.
                target["base"] = where["base"]
            if "offset" in where:
                target["offset"] = where["offset"]
            return
        # extrude: position is (plane, sketch-local x/y).  'plane' may be a
        # built-in plane, an existing reference plane, or a plane added EARLIER
        # in the same ops list (CADF.validate checks the forward reference).
        if "plane" in where:
            target["plane"] = where["plane"]
        for key in ("x", "y"):
            if key in where:
                target[key] = where[key]
        return

    if kind == "delete":
        idx = feats.index(target)
        del feats[idx]
        return


def _find_cycle(features) -> str:
    """A reference plane must be based on something defined EARLIER than it.

    CADF.validate only checks forward references, so a move that repoints a
    plane's base can create a p2->p3->p2 loop that no single op noticed.  A
    walk along each plane's base chain, remembering the path, finds it.
    """
    pos = {}
    bases = {}
    for f in features:
        if not isinstance(f, dict) or f.get("op") != "plane":
            continue
        alias = f.get("as")
        pos[alias] = f
        bases[alias] = f.get("base")
    for start in bases:
        path = [start]
        seen = {start}
        cur = start
        while True:
            nxt = bases.get(cur)
            if nxt in CADF.BUILTIN_PLANES or nxt not in bases:
                break
            if nxt in seen:
                path.append(nxt)
                return " -> ".join(path)
            seen.add(nxt)
            path.append(nxt)
            cur = nxt
    return ""


def apply(tree, ops, prev_measurement=None) -> dict:
    """Apply a whole turn's ops to ``tree``; return the turn's verdict.

    ``tree`` is NOT mutated when the turn is refused (each op is replayed onto
    a copy).  Returns::

        {"status": "ok" | "refused",
         "problems": [...],            # typed, for the error card
         "tree": new tree dict or None,
         "gate": gate spec or None,    # see plan_gate / the module docstring
         "turn_lines": [...],          # one sentence per op, for the plan card
         "inferred": [...],            # op[i]['inferred'] items that were carried
        }

    ``prev_measurement`` (the last turn's ``{"volume_mm3": v}`` or None for the
    first turn) is what the interval gate starts from; without it, an
    add-only turn's band is ``[0, swept]`` and the single-body gate is the
    only real check -- the planner should prefer a point there.
    """
    problems = _check_op_shape(ops)
    if problems:
        return {"status": "refused", "problems": problems, "tree": None,
                "gate": None, "turn_lines": [], "inferred": []}

    try:
        work = json.loads(json.dumps(tree))     # deep copy, refs intact
        for i, one in enumerate(ops):
            try:
                _apply_one(work, one)
            except SessionRefusal as exc:
                return {"status": "refused", "problems": ["op %d: %s" % (i, exc)],
                        "tree": None, "gate": None, "turn_lines": [], "inferred": []}
    except (TypeError, ValueError):
        return {"status": "refused", "problems": ["the tree does not deep-copy "
                                                  "cleanly: %r" % tree],
                "tree": None, "gate": None, "turn_lines": [], "inferred": []}

    # a moved plane base can loop; CADF.validate cannot see cycles
    cyc = _find_cycle(work["features"])
    if cyc:
        return {"status": "refused",
                "problems": ["a reference-plane base chain loops: %s" % cyc],
                "tree": None, "gate": None, "turn_lines": [], "inferred": []}

    # pre-flight: the WHOLE tree must pass the translator's own validation,
    # because the next step is 'emit the whole tree into SolidWorks'.  The
    # validation requires expect.volume_mm3, which for a session tree is the
    # GATE'S job -- fill it from the gate below, never from a guess.
    try:
        _fill_expect(work, _gate_for_turn(ops, prev_measurement, draft=True))
    except SessionRefusal as exc:
        return {"status": "refused", "problems": [str(exc)], "tree": None,
                "gate": None, "turn_lines": [], "inferred": []}

    problems = CADF.validate(work)
    if problems:
        return {"status": "refused", "problems": problems, "tree": None,
                "gate": None, "turn_lines": [], "inferred": []}

    lines = []
    inferred = []
    for i, one in enumerate(ops):
        alias = one.get("as") or (one.get("feature") or {}).get("as")
        lines.append("op%d %s %s" % (i, one["op"], alias or ""))
        for note in (one.get("inferred") or []):
            inferred.append("op%d: %s" % (i, note))

    try:
        gate = _gate_for_turn(ops, prev_measurement)
    except SessionRefusal as exc:
        return {"status": "refused", "problems": [str(exc)], "tree": None,
                "gate": None, "turn_lines": [], "inferred": []}
    _fill_expect(work, gate)
    return {"status": "ok", "problems": [], "tree": work, "gate": gate,
            "turn_lines": lines, "inferred": inferred}


def _fill_expect(tree, gate):
    """expect.volume_mm3 as the translator demands; the gate does the checking.

    Point gate -- the point.  Interval gate -- the band's upper edge with a
    tolerance wide enough that the translator's own point check is a no-op
    (1e9 %): the interval is what ``check_gate`` actually enforces, and the
    number in ``expect`` must be one the build CANNOT fail on by being a
    reasonable part.  A tree that reaches emit() is already CADF-validated.
    """
    gate = gate or {"mode": "interval", "lo_mm3": 0.0, "hi_mm3": 0.0}
    exp = tree.setdefault("expect", {})
    if gate["mode"] == "point":
        exp["volume_mm3"] = round(float(gate["expect_mm3"]), 6)
        exp["volume_tol_pct"] = float(gate.get("tol_pct", 0.5))
    else:
        exp["volume_mm3"] = round(max(float(gate.get("hi_mm3") or 1.0), 1.0), 6)
        exp["volume_tol_pct"] = 1.0e9


# --------------------------------------------------------------------------
# the volume gate of a turn -- point when the planner is confident, interval
# otherwise (the interval math is in the module docstring)
# --------------------------------------------------------------------------
def plan_gate(ops, new_tree, prev_measurement):
    """Back-compatibility alias; the band only ever needed the ops list."""
    return _gate_for_turn(ops, prev_measurement)


def _gate_for_turn(ops, prev_measurement, draft=False) -> dict:
    """The volume gate this turn's replay must pass.

    A point gate (exact analytic value, default tolerance 0.5 %) when the
    FIRST op carries ``expect_mm3`` -- the planner only sets it when the
    manual's template closed every open dimension, so the value is
    trustworthy (a 100 mm cube, a single sleeve).  Otherwise the interval
    band, updated op by op over the session's last measured volume:

      add     hi += swept(new)
      delete  lo -= swept         (hi stays: [v_prev - swept, v_prev])
      edit    lo -= swept(old),  hi += swept(new) - swept(old)
      move    lo -= swept,  hi += swept   # overlap with the existing body
                                                    changes, by at most this
                                                    much; the single-body gate
                                                    still catches a move that
                                                    breaks contact
    """
    lo = hi = 0.0
    if prev_measurement and prev_measurement.get("volume_mm3") is not None:
        lo = hi = float(prev_measurement["volume_mm3"])

    # Point gate: decided up front, by the FIRST op's confident expectation.
    if isinstance(ops, list) and ops and "expect_mm3" in ops[0]:
        exp = float(ops[0]["expect_mm3"])
        if exp <= 0:
            raise SessionRefusal("op 0: expect_mm3 must be positive")
        return {"mode": "point", "expect_mm3": exp,
                "tol_pct": float(ops[0].get("expect_tol_pct", 0.5))}

    # Walk the ops against the pre-turn tree: the band only needs the OLD
    # feature of the op being applied, and the pre-turn tree gives exactly
    # that.  prev_measurement carries it under "_tree" (record_turn keeps
    # it); without it an edit/delete op has no old feature to bound with,
    # and the band must not pretend.
    pre_tree = None
    if prev_measurement and isinstance(prev_measurement.get("_tree"), dict):
        pre_tree = json.loads(json.dumps(prev_measurement["_tree"]))
        lo = hi = float(prev_measurement["volume_mm3"])

    for i, one in enumerate(ops):
        kind = one["op"]
        if kind == "add":
            hi += swept_volume(one["feature"])
            continue
        old = feature_by_alias(pre_tree, one["as"]) if pre_tree else None
        if old is None:
            # no pre-turn tree to look up against: bound with this op's own
            # swept volume on both sides -- never narrower than true.
            if kind == "move":
                s = 0.0
                lo, hi = lo - s, hi + s
            else:
                new = one.get("feature") or {}
                raise SessionRefusal(
                    "op %d: %s needs the pre-turn tree to bound the volume; "
                    "record_turn() keeps it, so this can only happen to a "
                    "session that was not written by this module" % (i, kind))
            continue
        s_old = swept_volume(old)
        if kind == "delete":
            # Material only goes out: the lower edge drops by the sweep, the
            # upper edge stays at the previous volume.  A deleted feature can
            # be partly buried in another one (a boss with most of its height
            # inside the disc), so the true drop is <= swept and the band must
            # stay [v_prev - swept, v_prev] -- shrink hi too and the band
            # degenerates to a point that no real part can land in.
            lo -= s_old
        elif kind == "edit":
            new = dict(old)
            for key, value in (one.get("changes") or {}).items():
                new[key] = value
            s_new = swept_volume(new)
            lo -= s_old
            hi += s_new - s_old
        elif kind == "move":
            # position changed, not geometry: the overlap with the existing
            # body can change by at most the sweep itself -- widen both ends
            # by it.  A move that broke contact still fails the single-body
            # gate, so widening is bounded by the check that really matters.
            lo -= s_old
            hi += s_old
        else:  # pragma: no cover -- _check_op_shape already refused it
            raise SessionRefusal("_gate_for_turn: unknown op %r" % kind)

    lo = max(0.0, lo)
    if hi <= lo:
        hi = lo + 1.0e-6
    return {"mode": "interval", "lo_mm3": lo, "hi_mm3": hi,
            "band_note": "add/delete/move bounds only; overlap with the "
                         "existing body can shave the upper bound"}


def _validate_gate_numbers(measured, gate):
    """Validate numeric evidence before comparison; fail closed on invalid data."""
    errors = []

    def number(value, label, *, minimum=None, positive=False, integer=False):
        try:
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError()
            n = float(value)
            if (not math.isfinite(n) or (minimum is not None and n < minimum)
                    or (positive and n <= 0) or (integer and not n.is_integer())):
                raise ValueError()
            return n
        except (ValueError, TypeError, OverflowError):
            errors.append("invalid numeric evidence: " + label)
            return None

    def box(value, label):
        if not isinstance(value, (list, tuple)) or len(value) != 6:
            errors.append("invalid numeric evidence: " + label + " (expected six coordinates)")
            return
        coords = [number(v, label + "[%d]" % i) for i, v in enumerate(value)]
        if all(v is not None for v in coords) and any(coords[i] > coords[i + 3] for i in range(3)):
            errors.append("invalid numeric evidence: " + label + " (min > max)")

    if measured.get("bodies") is not None:
        number(measured["bodies"], "measured.bodies", minimum=0, integer=True)
    if measured.get("volume_mm3") is not None:
        number(measured["volume_mm3"], "measured.volume_mm3", minimum=0,
               positive=bool(measured.get("bodies") == 1))
    for k in ("faces", "edges", "circles"):
        if measured.get(k) is not None:
            number(measured[k], "measured." + k, minimum=0, integer=True)
    if measured.get("bbox_mm") is not None:
        box(measured["bbox_mm"], "measured.bbox_mm")
    if gate is None:
        return errors
    mode = gate.get("mode")
    if mode not in ("point", "interval", "empty", "import_baseline"):
        errors.append("invalid gate mode: %r" % mode)
    if mode == "point":
        number(gate.get("expect_mm3"), "gate.expect_mm3", positive=True)
    if mode == "interval":
        lo = number(gate.get("lo_mm3"), "gate.lo_mm3", minimum=0)
        hi = number(gate.get("hi_mm3"), "gate.hi_mm3", minimum=0)
        if lo is not None and hi is not None and lo > hi:
            errors.append("invalid numeric evidence: gate interval reversed")
    for k in ("tol_pct", "bbox_tol_mm", "prev_mm3", "prev_mm3_for_cut", "cut_miss_eps"):
        if gate.get(k) is not None:
            number(gate[k], "gate." + k, minimum=0)
    for k in ("expect_face_delta", "prev_faces", "claimed_holes", "prev_holes"):
        if gate.get(k) is not None:
            number(gate[k], "gate." + k, minimum=0, integer=True)
    if gate.get("expect_bbox_mm") is not None:
        box(gate["expect_bbox_mm"], "gate.expect_bbox_mm")
    return errors


def check_gate(measured, gate) -> dict:
    """Measured build result vs the turn's gate.  Pure, offline.

    ``measured`` is the replay's output: ``{"bodies": int, "volume_mm3": f,
    "bbox_mm": [6] | None, "union": {...} | None}``.  Returns
    ``{"ok": bool, "reasons": [...], "warnings": [...]}`` -- reasons are
    written for the card, with the numbers.

    Two OPTIONAL gate keys, added for the script trunk (2026-11-11).  Their
    absence is the old behaviour, so the primitives trunk is unaffected:

    * ``single_solid: False`` -- a body count above 1 becomes a WARNING, not a
      refusal.  The user asked to be able to look at a multi-body part while
      modelling; the single-solid requirement then moves to the Abaqus handoff
      (``last_measured.abaqus_ready``).  SW-009 says SolidWorks cannot merge
      disjoint lumps later either, so this is "inspect now", not "fix later".
    * ``expect_bbox_mm`` + ``bbox_tol_mm`` (default 1.0) -- catches the part
      that has the right VOLUME in the wrong place (40x20x10 vs 20x40x10).
    """
    reasons = _validate_gate_numbers(measured or {}, gate)
    warnings = []
    if reasons:
        return {"ok": False, "reasons": reasons, "warnings": warnings}
    bodies = int((measured or {}).get("bodies") or 0)
    # An EMPTY table is a legal outcome (the person deleted the last step, or
    # asked for the part to be cleared).  It is not Abaqus-ready and it must be
    # said out loud, but refusing it made "把最后一步删掉" impossible.  The
    # gate says so by mode ("empty") and/or allow_empty.
    empty_ok = bool((gate or {}).get("allow_empty")) or \
        str((gate or {}).get("mode") or "") == "empty"
    if bodies != 1:
        text = ("the part is %d solid bodies, not ONE: a disconnected STEP "
                "would split Abaqus' stiffness matrix" % bodies)
        if bodies == 0 and empty_ok:
            warnings.append("the part has no bodies: the step table is empty, "
                            "so there is nothing to export to Abaqus yet")
        elif (gate or {}).get("single_solid", True):
            reasons.append(text)
        else:
            warnings.append(text + " (allowed this turn, not Abaqus-ready)")

    vol = (measured or {}).get("volume_mm3")
    if gate is not None:
        # import_baseline (2026-11-12): an import turn measured THE FILE.
        # There is no expectation to miss -- what the STEP contains IS the
        # baseline the next turn's gate starts from.  So no volume or bbox
        # check: the single-solid red line still applies (an imported STEP
        # that is not one body must say so, not build on it silently),
        # and the measured numbers ride on the turn for the next round.
        if gate.get("mode") == "import_baseline":
            pass
        elif gate.get("mode") == "empty":
            if bodies != 0:
                reasons.append("this turn empties the step table, but the part "
                               "is %d bodies: the document was not cleared"
                               % bodies)
        elif gate["mode"] == "point":
            exp = float(gate["expect_mm3"])
            tol = float(gate.get("tol_pct", 0.5))
            if vol is None:
                reasons.append("no volume was measured; a point gate cannot pass")
            elif exp > 0:
                rel = abs(float(vol) - exp) / exp * 100.0
                if rel > tol:
                    reasons.append("volume %.1f mm3 vs expected %.1f mm3 "
                                   "(%.2f%%, tolerance %.2f%%)"
                                   % (float(vol), exp, rel, tol))
            # A cut-only turn must have removed material.  The two keys are
            # optional: absent everywhere in the primitives trunk and in old
            # script sessions, so this branch is a no-op for them (same
            # "missing key = old behaviour" contract as single_solid / bbox).
            # Measured 2026-11-19 (C441/C446): a cut whose tool travelled into
            # air removed exactly 0.0, SolidWorks reported no error, and the
            # point gate above PASSED the part at its expected volume -- so a
            # wrong part stayed on disk.  The reason must start with "cut
            # miss:", not "volume": webui/runner._gate_reaskable auto re-asks
            # ONLY a lone "volume..." reason, and re-asking a cut-miss would
            # let the model rewrite the expectation to match the air and smuggle
            # the bad part through.
            prev = gate.get("prev_mm3")
            if gate.get("must_shrink") and prev:
                eps = float(gate.get("cut_miss_eps") or 1.0e-6)
                if vol is not None and prev > 0 and \
                        float(vol) >= prev * (1.0 - eps):
                    reasons.append(
                        "cut miss: this turn only removes material, but the "
                        "measured volume %.1f mm3 is not smaller than the "
                        "previous %.1f mm3 -- the cut travelled into air and "
                        "removed nothing" % (float(vol), float(prev)))

            # ---- the NET CHANGE is its own number (2026-11-23) -------------
            # A cut whose size is wrong by an order of magnitude can still pass
            # the point gate above, because that gate divides by the WHOLE
            # part: C004's turn 5 drilled through two plates at once, removed
            # 48 255 mm3 where it said 30 127, and the total was off by only
            # 0.46%.  Comparing the net change against the change the plan
            # stated sees it (60.2% here) because both numbers are small.
            #
            # WARNING, never a refusal, and that distinction is measured: over
            # the 249 recorded cut turns (runs/_cut_turns.json) the only rule
            # that catches C004 also fails a CORRECT part -- C305's countersink
            # turn removed 523.6 where its own formula said 130.9 (300% off)
            # and the part was right.  The absolute floor below puts that false
            # positive 12x under the trigger; the price is that tiny defects
            # like C003 (48.8 mm3, 0.23% of its part) stay invisible -- no
            # volume rule sees those without reporting rounding noise.
            #
            # KNOWN BLIND SPOT (measured 2026-11-23, run 20261123_160449):
            # the rule needs the plan's NET change to be a removal.  A turn
            # that adds a plate AND cuts holes in it nets out POSITIVE, so
            # removed_expected <= 0 and nothing is said -- even though the
            # holes could have cut through the wrong material.  Decomposing
            # the model's formula (which does contain the `- 8*pi*8**2*15`
            # term) is not something a volume check can do, so this stays a
            # documented limit rather than a guess.
            prev_any = gate.get("prev_mm3_for_cut") or prev
            if prev_any and vol is not None and exp > 0:
                removed_expected = float(prev_any) - exp
                removed_actual = float(prev_any) - float(vol)
                if removed_expected > 0:
                    delta = removed_actual - removed_expected
                    rel = abs(delta) / removed_expected * 100.0
                    if rel > 50.0 and abs(delta) > 5000.0:
                        # "lost -6299.8" is what a raw subtraction prints, and
                        # it is unreadable.  Measured 2026-11-23 on
                        # 20261112_162304 T6: a fillet on a CONCAVE edge ADDS
                        # material, so the turn gained where the formula said
                        # it would remove -- say "gained", with the sign folded
                        # into the verb.
                        if removed_actual >= 0:
                            move = "the part lost %.1f mm3" % removed_actual
                        else:
                            move = "the part GAINED %.1f mm3" % (-removed_actual)
                        warnings.append(
                            "net change: this turn was planned to remove "
                            "%.1f mm3 but %s (%.0f%% off) -- check that the "
                            "cut went where the plan said, through the "
                            "material it named, and in the direction it "
                            "named" % (removed_expected, move, rel))
        else:
            lo, hi = float(gate["lo_mm3"]), float(gate["hi_mm3"])
            # The band's edges are computed by the same closed form the builder
            # uses, so a volume sitting EXACTLY on an edge is the expected
            # answer, not a near-miss -- but the two arrive through different
            # arithmetic (analytic swept volumes here, a SolidWorks mass
            # property there) and differ in the last bits.  Measured
            # 2026-11-10: "把大端套筒的长度改成100mm" built exactly
            # 188495.5758 and was refused against an upper edge of
            # 188495.57585.  The epsilon below is float representation, not a
            # geometry tolerance: it is 1 mm3 in absolute terms, which cannot
            # hide a feature that landed somewhere else.
            eps = max(1.0e-6 * max(abs(lo), abs(hi)), 1.0e-6)
            if vol is None:
                reasons.append("no volume was measured; the interval gate cannot pass")
            elif not (lo - eps <= float(vol) <= hi + eps):
                reasons.append("volume %.1f mm3 is outside this turn's band "
                              "[%.1f, %.1f] mm3: a feature landed somewhere the "
                              "plan did not say" % (float(vol), lo, hi))

        # ---- the hole check (2026-11-25) --------------------------------
        # The volume gate cannot see a part whose VOLUME is right and whose
        # interior is not (a step that cut one hole where the plan said six,
        # with a coincidental volume).  The probe (runs/probe_feature_count,
        # 2026-11-24) measured what the gate CAN assert on this machine:
        # faces/edges scale exactly with hole count, and a circular edge is
        # recognised by 2*pi at element 7 of Edge.GetCurveParams2 -- but the
        # radius is NOT readable.  So:
        #   * REFUSAL, "face growth: ..." -- the plan's own cut step(s)
        #     declare at least N new faces (expect_face_delta), the measured
        #     faces - prev_faces says less.  This is INTERNAL inconsistency
        #     (the model wrote the sketch AND the part SolidWorks built);
        #     the prefix is deliberately not "volume" so the runner's
        #     auto re-ask (_gate_reaskable) never rewrites its way through
        #     this one, exactly as "cut miss:" above.
        #   * WARNING, "holes: ..." -- the claimed circle count vs the
        #     measured circular-edge growth.  A warning, not a refusal:
        #     fillets and chamfers also create circular edges, so the count
        #     can legitimately disagree without the part being wrong.
        # Every key is optional; with none present this block is a no-op,
        # and an executor that did not measure faces (the incr drop/replace
        # paths leave them None) simply stands down -- the missing-key
        # contract, one key at a time.
        want_growth = gate.get("expect_face_delta")
        got_faces = (measured or {}).get("faces")
        prev_faces = gate.get("prev_faces")
        if want_growth and got_faces is not None and prev_faces is not None:
            growth = int(got_faces) - int(prev_faces)
            if growth < int(want_growth):
                reasons.append(
                    "face growth: this turn's cut(s) claim at least %d new "
                    "face(s), but the body gained only %d (%d -> %d) -- a "
                    "cut that added no faces removed nothing, or the wrong "
                    "body was cut" % (int(want_growth), growth,
                                      int(prev_faces), int(got_faces)))
        claimed = gate.get("claimed_holes")
        got_circles = (measured or {}).get("circles")
        prev_holes = gate.get("prev_holes")
        if claimed and prev_holes is not None and got_circles is not None:
            grew = int(got_circles) - int(prev_holes)
            if grew < int(claimed):
                warnings.append(
                    "holes: this step claims %d hole(s), but circular edges "
                    "grew only %d (%d -> %d) -- the circles are in one "
                    "sketch per feature, so a missing hole shows up here "
                    "before the volume does"
                    % (int(claimed), grew, int(prev_holes),
                       int(got_circles)))

        # optional bbox gate (script trunk only: the key is absent everywhere
        # else, so nothing changes for the primitives path)
        want_box = gate.get("expect_bbox_mm")
        got_box = (measured or {}).get("bbox_mm")
        if want_box:
            tol = float(gate.get("bbox_tol_mm", 1.0))
            if not got_box or len(got_box) != 6:
                reasons.append("no bounding box was measured; the bbox gate "
                               "cannot pass")
            else:
                diff = [abs(float(got_box[i]) - float(want_box[i]))
                        for i in range(6)]
                if max(diff) > tol:
                    reasons.append("bounding box %s vs expected %s (off by "
                                   "%.2f mm, tolerance %.2f mm): right volume, "
                                   "wrong shape or place"
                                   % ([round(float(v), 3) for v in got_box],
                                      [round(float(v), 3) for v in want_box],
                                      max(diff), tol))
    return {"ok": not reasons, "reasons": reasons, "warnings": warnings}


# --------------------------------------------------------------------------
# sessions on disk
# --------------------------------------------------------------------------
SESSION_FILE = "session.json"
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def new_session(session_root, title=None) -> dict:
    """Create an empty session (no features yet) and persist it atomically.

    A fresh session's tree is ``{"name": ..., "features": [], "expect": {}}``;
    the first turn's ops fill it, and ``apply`` refuses an empty-feature tree
    that ends on nothing -- so the first turn MUST contain at least one add.
    The on-disk shape is what the planner reads back at the next sentence.
    """
    stamp = time.strftime("%Y%m%d_%H%M%S")
    seed = ("%06x" % int(os.urandom(3).hex(), 16))[:6]
    sid = "%s_%s" % (stamp, seed)
    session = {
        "id": sid,
        "title": str(title or "sw session"),
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "turn": 0,
        "tree": {"name": sid, "features": [], "expect": {}},
        "turns": [],
        "last_measured": None,
    }
    save_session(Path(session_root) / sid, session)
    return dict(session)


def save_session(session_dir, session):
    """Atomic write: session.json.next -> os.replace, no half file on crash."""
    session_dir = Path(session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    target = session_dir / SESSION_FILE
    tmp = target.with_suffix(".json.next")
    tmp.write_text(json.dumps(session, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(str(tmp), str(target))


def load_session(session_dir) -> dict:
    data = json.loads((Path(session_dir) / SESSION_FILE)
                      .read_text(encoding="utf-8"))
    _check_session_shape(data)
    return data


def _check_session_shape(data):
    for key in ("id", "tree", "turns", "turn"):
        if key not in data:
            raise SessionRefusal("session missing %r" % key)
    if not isinstance(data["tree"], dict) or \
            not isinstance(data["tree"].get("features"), list):
        raise SessionRefusal("session tree is not a feature tree")


def record_turn(session_dir, session, turn, user_text, ops, verdict,
                measured=None, gate=None, evidence=None, step=None,
                current_file=None, timing=None):
    """Fold one finished turn into the session and persist it atomically.

    Only called for turns the replay ACCEPTED (gate passed, solid exported):
    a refused turn leaves the tree untouched, which is the invariant that
    makes the next sentence see the same model the last one built.

    ``step`` is the exported file's absolute path.  It is stored WITH the
    turn -- a path added to the dict after ``save_session`` never reaches the
    file, which is how every recorded turn ended up with ``step: null`` and
    the web panel had nothing to draw.

    ``current_file`` (2026-11-11 file model) is the session-level
    {"prt", "step"} the NEXT turn overwrites -- "model in the current file"
    is defined by this key, so it is written on every built turn.
    """
    entry = {"n": int(session.get("turn", 0)) + 1,
             "user": str(user_text or ""),
             "ops": ops,
             "status": "built"}
    if step:
        entry["step"] = step
    if verdict.get("inferred"):
        entry["inferred"] = verdict["inferred"]
    # The requirement (what the card showed, annotation already folded in) is
    # persisted WITH the turn: the next sentence is read "相对这个需求", and
    # an annotation that rewrote the need must not vanish when the page is
    # reloaded.  Optional -- old sessions simply have no key.
    if verdict.get("requirement"):
        entry["requirement"] = str(verdict["requirement"])
    if gate is not None:
        entry["gate"] = gate
    if measured is not None:
        entry["measured"] = measured
    if evidence is not None:
        entry["evidence"] = evidence
    if timing:
        # Where the wall clock went: the runner's stopwatch plus the size of
        # the prompt actually injected.  PURELY ADDITIVE -- old sessions have
        # no key; nothing gates on it.  Time sits in GENERATION, not prompt
        # size (30k chars -> 0.1 s, 53k -> 300 s), so this is what tells a
        # slow turn apart from a big prompt.
        entry["timing"] = {k: v for k, v in timing.items() if v is not None}
    old_tree = session.get("tree")
    session["turns"].append(entry)
    session["turn"] = entry["n"]
    session["tree"] = verdict["tree"]
    if current_file:
        session["current_file"] = {"prt": current_file.get("prt"),
                                   "step": current_file.get("step")}
    # The model's own name for the part (2026-11-23).  Written ONCE, on the
    # first built turn: the list must not rename itself on every sentence, and
    # a person who set a title at creation keeps it.  `title_auto` records that
    # this name came from the model rather than the page, so the UI can tell.
    new_title = " ".join(str(verdict.get("title") or "").split())
    if (new_title and not session.get("title_auto")
            and str(session.get("title") or "").startswith("新零件")):
        session["title"] = new_title[:40]
        session["title_auto"] = True
    if measured and measured.get("volume_mm3") is not None:
        session["last_measured"] = {"volume_mm3": float(measured["volume_mm3"]),
                                    "bbox_mm": measured.get("bbox_mm"),
                                    "bodies": measured.get("bodies"),
                                    # Shape counts (2026-11-25): the NEXT
                                    # turn's gate compares its own cut's face
                                    # and circular-edge growth against THESE
                                    # numbers.  Absent (None) on executors
                                    # that did not measure them -- the rule
                                    # stands down on a missing key.
                                    "faces": measured.get("faces"),
                                    "edges": measured.get("edges"),
                                    "circles": measured.get("circles"),
                                    # ONE body is the precondition for handing
                                    # the part to Abaqus (the user's red line).
                                    # Recorded per turn so the handoff can check
                                    # it instead of assuming it.
                                    "abaqus_ready": int(measured.get("bodies") or 0) == 1,
                                    "turn": entry["n"],
                                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                    # The tree AFTER this turn: the NEXT turn's
                                    # interval gate bounds its edit/delete ops
                                    # against this turn's features, which is
                                    # exactly what the replay just measured.
                                    "_tree": verdict["tree"]}
    save_session(session_dir, session)
    return entry


def prev_measurement(session) -> dict:
    """What the next turn's gate starts from, or an empty dict (first turn).

    A session without a measured turn has no predecessor: the band then
    starts at 0, which is exactly right for 'build the whole part from this
    sentence onward'.
    """
    lm = (session or {}).get("last_measured")
    if not lm:
        return {}
    return {"volume_mm3": lm.get("volume_mm3"),
            "bbox_mm": lm.get("bbox_mm"),
            "_tree": lm.get("_tree")}
