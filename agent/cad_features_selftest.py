#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/cad_features.py -- no SolidWorks, no MCP, no bridge.

Run:  <venv python> agent/cad_features_selftest.py
Exit: 0 all checks pass, 1 otherwise.

The numbers in ``SHELL_3A`` are the ones the kernel probe measured on
2026-11-06: volume 7310564.6 mm3 (analytic and measured agreed to 0.0000%),
bbox -500,-500,0 .. 500,500,500 mm.  ``SILENT_OFFSET`` is the failure the same
probe produced when the start offset was accepted and ignored -- short by
exactly one flange, 5613869.0 mm3.  Both are real readings, so ``verify`` is
tested against a real pass and a real near-miss rather than invented numbers.
"""

from __future__ import annotations

import sys

import cad_features as F

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


#: thin-wall tube + two flanges: r500/497.5 x 500, two rings r500/450 x 12,
#: the second one on a reference plane at z=488.
SHELL_3A = {
    "name": "shell_3a",
    "features": [
        {"op": "extrude", "shape": "ring", "plane": "front",
         "r_outer": 500.0, "r_inner": 497.5, "depth": 500.0, "as": "skin"},
        {"op": "extrude", "shape": "ring", "plane": "front",
         "r_outer": 500.0, "r_inner": 450.0, "depth": 12.0, "as": "flange_a"},
        {"op": "plane", "base": "front", "offset": 488.0, "as": "p488"},
        {"op": "extrude", "shape": "ring", "plane": "p488",
         "r_outer": 500.0, "r_inner": 450.0, "depth": 12.0, "as": "flange_b"},
    ],
    "expect": {"volume_mm3": 7310564.6, "volume_tol_pct": 0.5,
               "bbox_mm": [-500.0, -500.0, 0.0, 500.0, 500.0, 500.0]},
}

#: what the kernel measured for exactly this tree, 2026-11-06
MEASURED_OK = {"bodies": 1, "volume_mm3": 7310564.6,
               "bbox_mm": [-500.0, -500.0, 0.0, 500.0, 500.0, 500.0]}

#: the same build with the second flange silently placed at z=0
MEASURED_SILENT_OFFSET = {"bodies": 1, "volume_mm3": 5613869.0,
                          "bbox_mm": [-500.0, -500.0, 0.0, 500.0, 500.0, 500.0]}


def clone(mutate):
    import copy
    t = copy.deepcopy(SHELL_3A)
    mutate(t)
    return t


def _raises_refusal(fn):
    try:
        fn()
        return False
    except F.TreeRefusal:
        return True
    except Exception:
        return False


def _msg(fn):
    try:
        fn()
        return ""
    except F.TreeRefusal as exc:
        return str(exc)
    except Exception as exc:
        return "WRONG-EXC " + type(exc).__name__ + ": " + str(exc)


print("== tree validation ==")

check("a complete tree validates", F.validate(SHELL_3A) == [], F.validate(SHELL_3A))

check("a tree with no features is refused",
      any("non-empty" in p for p in F.validate({"features": [], "expect": {"volume_mm3": 1}})),
      F.validate({"features": [], "expect": {"volume_mm3": 1}}))

check("an unknown op is refused by name",
      any("unknown op" in p for p in F.validate(clone(
          lambda t: t["features"].append({"op": "sweep", "plane": "front"})))),
      F.validate(clone(lambda t: t["features"].append({"op": "sweep", "plane": "front"}))))

check("a plane alias used before it is defined is refused",
      any("not defined yet" in p for p in F.validate(clone(
          lambda t: t["features"].insert(0, t["features"].pop(3))))),
      F.validate(clone(lambda t: t["features"].insert(0, t["features"].pop(3)))))

check("a plane offset of zero is refused (it would sit on the base plane)",
      any("offset must be a positive number" in p for p in F.validate(clone(
          lambda t: t["features"][2].update({"offset": 0.0})))),
      F.validate(clone(lambda t: t["features"][2].update({"offset": 0.0}))))

check("r_outer not exceeding r_inner is refused",
      any("must exceed" in p for p in F.validate(clone(
          lambda t: t["features"][0].update({"r_inner": 520.0})))),
      F.validate(clone(lambda t: t["features"][0].update({"r_inner": 520.0}))))

check("a tree that ends on a reference plane is refused",
      any("ends on a reference plane" in p for p in F.validate(clone(
          lambda t: t["features"].append({"op": "plane", "base": "front",
                                          "offset": 250.0, "as": "mid"})))),
      F.validate(clone(lambda t: t["features"].append(
          {"op": "plane", "base": "front", "offset": 250.0, "as": "mid"}))))

check("the same alias twice is refused",
      any("used twice" in p for p in F.validate(clone(
          lambda t: t["features"][1].update({"as": "skin"})))),
      F.validate(clone(lambda t: t["features"][1].update({"as": "skin"}))))

check("a build with no expected volume is refused, and says why",
      any("without it a silently misplaced feature is invisible" in p
          for p in F.validate({"features": SHELL_3A["features"], "expect": {}})),
      F.validate({"features": SHELL_3A["features"], "expect": {}}))

check("a bad bbox length is refused",
      any("6 numbers" in p for p in F.validate(clone(
          lambda t: t["expect"].update({"bbox_mm": [0, 0, 0]})))),
      F.validate(clone(lambda t: t["expect"].update({"bbox_mm": [0, 0, 0]}))))


print("== emit ==")

chunk = F.emit(SHELL_3A)

check("the emitted chunk is pure ASCII (it travels as JSON to py2-free kernel)",
      chunk.encode("ascii", "strict") is not None)

try:
    compile(chunk, "cad_features_emit", "exec")
    check("the emitted chunk compiles", True)
except SyntaxError as exc:
    check("the emitted chunk compiles", False, exc)

check("the chunk honours the _kernel contract (result = json.dumps)",
      "result = _j.dumps(_OUT)" in chunk)

check("every dimension is converted mm -> m (r_inner 497.5 mm -> 0.4975 m)",
      "0.4975" in chunk and "497.5" not in chunk)

check("the extrusion is the 23-parameter call that was measured working",
      "FeatureExtrusion2(" in chunk and chunk.count("True, True, True,") == 1)

check("the reference plane is a distance constraint (8), not an ignored offset",
      "InsertRefPlane(8, 0.488, 0, 0.0, 0, 0.0)" in chunk)

check("no extrusion is emitted with a non-zero start condition",
      "1, 0.488, False" not in chunk and "2, 0.488, False" not in chunk)

check("the body query is the only one that returns anything (type 0)",
      "GetBodies2(0, True)" in chunk)

check("the chunk records per-op results, so a silent no-op is visible",
      "_record('extrude'" in chunk and "_record('plane'" in chunk)

check("the chunk cannot be built without a try/except (one bad feature must "
      "come back with its name, not as a dead kernel)",
      "except Exception as _e:" in chunk and "_OUT['error']" in chunk)

check("a refused tree never produces a chunk at all",
      _raises_refusal(lambda: F.emit(clone(lambda t: t["expect"].update({"volume_mm3": 0})))))

check("emit names every problem it found, not just the first",
      _msg(lambda: F.emit(clone(lambda t: (t["features"][0].update({"depth": -1}),
                                           t["expect"].update({"volume_mm3": None})))))
      .count(";") >= 1)

# ---- placement: the circle's point must move with its centre -------------
# CreateCircle(Xc, Yc, Zc, Xp, Yp, Zp) takes a POINT ON THE CIRCLE, not a
# radius.  Emitting ``(x, y, 0, r, 0, 0)`` therefore draws a circle whose
# radius is distance((x, y), (r, 0)) -- invisible at the origin, fatal
# anywhere else (measured live 2026-11-10: a phi-50 sleeve at x=-160 built as
# a phi-330 lump).  Pinned here so it cannot be reintroduced quietly.
PLACED = {
    "name": "placed",
    "features": [
        {"op": "extrude", "shape": "ring", "plane": "front",
         "r_outer": 35.0, "r_inner": 25.0, "depth": 90.0, "as": "a"},
        {"op": "extrude", "shape": "ring", "plane": "front",
         "r_outer": 25.0, "r_inner": 16.0, "depth": 60.0,
         "x": -160.0, "y": 40.0, "as": "b"},
        {"op": "extrude", "shape": "disc", "plane": "front",
         "r": 22.5, "depth": 30.0, "x": 10.0, "y": -5.0, "as": "c"},
    ],
    "expect": {"volume_mm3": 1.0, "volume_tol_pct": 1.0e9},
}
placed = F.emit(PLACED)

check("a placed ring keeps its radius (the point moves with the centre)",
      "CreateCircle(-0.16, 0.04, 0.0, -0.16 + _r, 0.04, 0.0)" in placed,
      [ln for ln in placed.splitlines() if "CreateCircle" in ln])

check("a placed disc does the same (centre + r, same y)",
      "CreateCircle(0.01, -0.005, 0.0, 0.0325, -0.005, 0.0)" in placed
      or "CreateCircle(0.01, -0.005, 0.0, 0.01 + 0.0225, -0.005, 0.0)" in placed,
      [ln for ln in placed.splitlines() if "CreateCircle" in ln])

check("an unplaced ring still emits the origin form",
      "CreateCircle(0.0, 0.0, 0.0, 0.0 + _r, 0.0, 0.0)" in placed,
      [ln for ln in placed.splitlines() if "CreateCircle" in ln])

check("x/y placement is validated as a number",
      any("x must be a number" in p for p in F.validate({
          "name": "bad", "features": [dict(PLACED["features"][0], x="left")],
          "expect": {"volume_mm3": 1.0}})))


print("== verify ==")

good = F.verify(MEASURED_OK, SHELL_3A["expect"])
check("a correct build passes", good["ok"] is True, good["reasons"])
check("a correct build reports its measured deviation (0.0000%)",
      good["volume_rel_pct"] == 0.0, good["volume_rel_pct"])

bad = F.verify(MEASURED_SILENT_OFFSET, SHELL_3A["expect"])
check("the silently misplaced flange is caught", bad["ok"] is False)
check("the refusal quotes both volumes and the gap",
      any("5613869" in r and "7310564.6" in r and "-23.2" in r for r in bad["reasons"]),
      bad["reasons"])
check("the refusal says a feature did not land where the tree said",
      any("did not land where the tree said" in r for r in bad["reasons"]),
      bad["reasons"])

two = F.verify({"bodies": 2, "volume_mm3": 7310564.6,
                "bbox_mm": [-500.0, -500.0, 0.0, 500.0, 500.0, 500.0]},
               SHELL_3A["expect"])
check("two solids are refused even with the right volume", two["ok"] is False)
check("the two-solid refusal explains the matrix consequence",
      any("stiffness matrix" in r for r in two["reasons"]), two["reasons"])

nobox = F.verify({"bodies": 1, "volume_mm3": 7310564.6,
                  "bbox_mm": [-500.0, -500.0, 0.0, 500.0, 500.0, 490.0]},
                 SHELL_3A["expect"])
check("a bounding box off by 10 mm is refused", nobox["ok"] is False)
check("the bbox refusal shows the measured box and the expected one",
      any("490.0" in r and "expected" in r for r in nobox["reasons"]),
      nobox["reasons"])

nometer = F.verify({"bodies": 1}, SHELL_3A["expect"])
check("a build with no measurement cannot pass",
      nometer["ok"] is False and any("no volume" in r for r in nometer["reasons"]),
      nometer["reasons"])


print("== describe ==")

line = F.describe(SHELL_3A)
check("describe counts the features", line.startswith("4 features:"), line)
check("describe names the reference plane and its offset",
      "plane p488 at 488.0 mm" in line, line)
check("describe ends with the expected volume", "expect 7310564.6 mm3" in line, line)


print()
print("CAD_FEATURES_SELFTEST %s  (%d passed, %d failed)"
      % ("OK" if not FAIL else "FAILED", len(PASS), len(FAIL)))
sys.exit(0 if not FAIL else 1)
