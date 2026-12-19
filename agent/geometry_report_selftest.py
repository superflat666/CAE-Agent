#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/geometry_report.py -- no SolidWorks, no Abaqus, no MCP.

Run:  <venv python> agent/geometry_report_selftest.py
Exit: 0 all checks pass, 1 otherwise.

Every number below is a measurement from this machine, not an invention:

* ``shell3a.step`` (28,636 B, 1 solid, 12 faces, smallest circle R450) and its
  tree, both from the knife-15 kernel probe;
* the plate's analytic volume 149,214.6018 mm3 from ``task_spec``;
* the silent-offset volume 5,613,869.0 mm3 -- the build where the second
  flange landed on top of the first, short by exactly one flange.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import geometry_report as G

HERE = Path(__file__).resolve().parent
PROBE = HERE.parent / "runs" / "2026-11-06_knife15" / "_probe"

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


def load(name):
    try:
        return json.loads((PROBE / name).read_text(encoding="utf-8"))
    except OSError:
        return None


SHELL_TREE = load("shell3a_tree.json")
SHELL_EV = load("shell3a_evidence.json")
SHELL_STEP = PROBE / "shell3a.step"

MEASURED_OK = {"bodies": 1, "volume_mm3": 7310564.645,
               "bbox_mm": [-500.0, -500.0, 0.0, 500.0, 500.0, 500.0]}
EXPECT = {"volume_mm3": 7310564.6, "volume_tol_pct": 0.5,
          "bbox_mm": [-500.0, -500.0, 0.0, 500.0, 500.0, 500.0]}

BLANK_STEP = {"bytes": 4459, "manifold_solid_brep": 0, "closed_shell": 0,
              "advanced_face": 0, "min_curve_radius_mm": None}
HALF_STEP = {"bytes": 9000, "manifold_solid_brep": 1, "closed_shell": 1,
             "advanced_face": 3, "min_curve_radius_mm": 10.0}


def main():
    # ---- STEP reading ---------------------------------------------------
    if SHELL_STEP.exists():
        st = G.read_step(SHELL_STEP)
        check("read_step: one solid", st["manifold_solid_brep"] == 1, st)
        check("read_step: 12 faces", st["advanced_face"] == 12, st["advanced_face"])
        check("read_step: 28636 bytes", st["bytes"] == 28636, st["bytes"])
        check("read_step: smallest circle R450 mm",
              st["min_curve_radius_mm"] == 450.0, st["min_curve_radius_mm"])
        check("read_step: 16 circles counted", st["n_circles"] == 16, st["n_circles"])
    else:
        check("read_step: probe file present", False, str(SHELL_STEP))

    check("read_step: missing file is zeros, not an exception",
          G.read_step(HERE / "no_such_file.step")["manifold_solid_brep"] == 0)

    # ---- units and circle parsing ---------------------------------------
    check("unit: MILLI METRE -> 1.0 mm/unit",
          G._mm_per_unit("LENGTH_UNIT ( ) SI_UNIT ( .MILLI., .METRE. )") == 1.0)
    check("unit: bare METRE -> 1000 mm/unit",
          G._mm_per_unit("LENGTH_UNIT ( ) SI_UNIT ( $, .METRE. )") == 1000.0)
    check("unit: CONVERSION_BASED_UNIT('INCH') -> 25.4",
          G._mm_per_unit("CONVERSION_BASED_UNIT ( 'INCH', #9 )") == 25.4)
    check("circle: 'NONE' name slot parsed",
          G._CIRCLE_RE.findall("CIRCLE ( 'NONE', #127, 450.0 )") == ["450.0"])
    check("circle: '' name slot parsed",
          G._CIRCLE_RE.findall("CIRCLE('',#8,0.01)") == ["0.01"])

    # ---- wall thickness --------------------------------------------------
    check("wall_from_tree: tube wall 2.5 mm",
          G.wall_from_tree(SHELL_TREE) == 2.5, G.wall_from_tree(SHELL_TREE))
    check("wall_from_tree: rect takes min(w,h,depth)",
          G.wall_from_tree({"features": [{"op": "extrude", "shape": "rect",
                                          "w": 150.0, "h": 100.0, "depth": 10.0,
                                          "plane": "front"}]}) == 10.0)
    check("wall_from_tree: no extrudes -> None",
          G.wall_from_tree({"features": [{"op": "plane", "base": "front",
                                          "offset": 1.0, "as": "p"}]}) is None)
    check("wall_from_tree: junk -> None", G.wall_from_tree("not a tree") is None)
    check("wall_from_spec: plate thick",
          G.wall_from_spec({"task_type": "plate_hole", "thick": 10.0}) == 10.0)
    check("wall_from_spec: shell skin",
          G.wall_from_spec({"task_type": "shell_cyl", "skin_thick": 2.5}) == 2.5)
    check("wall_from_spec: unknown type still finds thick",
          G.wall_from_spec({"task_type": "other", "thick": 8.0}) == 8.0)
    check("wall_from_spec: nothing declared -> None",
          G.wall_from_spec({"task_type": "plate_hole"}) is None)

    # ---- the real thin-wall tube ----------------------------------------
    rep = G.build(measured=MEASURED_OK, expect=EXPECT,
                  step=SHELL_STEP if SHELL_STEP.exists() else None,
                  tree=SHELL_TREE)
    check("tube: 1 solid passes", rep["gates"]["single_solid"])
    check("tube: volume passes", rep["gates"]["volume"])
    check("tube: bbox passes", rep["gates"]["bbox"])
    check("tube: thin ratio 0.001667",
          rep["thin_ratio"] == 0.001667, rep["thin_ratio"])
    check("tube: advice is shell elements",
          rep["advice"]["element_family"] == "shell", rep["advice"])
    check("tube: 3 layers over 2.5 mm -> 0.833 mm seed",
          rep["advice"]["seed_wall_mm"] == 0.833333, rep["advice"]["seed_wall_mm"])
    check("tube: ~7.6e7 tets", rep["advice"]["est_elems"] == 7.58e7,
          rep["advice"]["est_elems"])
    check("tube: not feasible with solids", rep["advice"]["feasible"] is False)
    check("tube: verdict warn, not refuse", rep["verdict"] == "warn", rep["verdict"])
    check("tube: no refusal reasons", rep["reasons"] == [], rep["reasons"])
    check("tube: lines mention the body count",
          any("几何体检" in ln for ln in rep["lines"]), rep["lines"])

    # ---- what a wrong build looks like ----------------------------------
    silent = dict(MEASURED_OK, volume_mm3=5613869.0)
    rep_bad = G.build(measured=silent, expect=EXPECT, tree=SHELL_TREE)
    check("silent offset: refused", rep_bad["verdict"] == "refuse", rep_bad["verdict"])
    check("silent offset: reason names the volume",
          any("体积" in r for r in rep_bad["reasons"]), rep_bad["reasons"])
    check("silent offset: 23.2% short",
          abs(rep_bad["volume_rel_pct"] + 23.21) < 5.0, rep_bad["volume_rel_pct"])

    two = dict(MEASURED_OK, bodies=2)
    rep_two = G.build(measured=two, expect=EXPECT, tree=SHELL_TREE)
    check("two bodies: refused", rep_two["verdict"] == "refuse")
    check("two bodies: reason names the matrix",
          any("刚度矩阵" in r for r in rep_two["reasons"]), rep_two["reasons"])

    rep_blank = G.build(measured={"bodies": 1}, step=BLANK_STEP, tree=SHELL_TREE)
    check("blank STEP: refused", rep_blank["verdict"] == "refuse", rep_blank["verdict"])
    check("blank STEP: reason names the face count",
          any("个面" in r for r in rep_blank["reasons"]), rep_blank["reasons"])

    rep_half = G.build(measured={"bodies": 1}, step=HALF_STEP, tree=SHELL_TREE)
    check("half-written STEP (3 faces): refused",
          rep_half["verdict"] == "refuse", rep_half["gates"])
    check("half-written STEP: faces gate false", rep_half["gates"]["faces"] is False)

    rep_box = G.build(measured=dict(MEASURED_OK, bbox_mm=[-500, -500, 0, 500, 500, 480]),
                      expect=EXPECT)
    check("short bbox: refused", rep_box["verdict"] == "refuse", rep_box["verdict"])
    check("short bbox: deviation 20 mm", rep_box["bbox_max_dev_mm"] == 20.0,
          rep_box["bbox_max_dev_mm"])

    # ---- the plate: thin, but solids are fine ---------------------------
    plate_v = 149214.60183660255
    rep_plate = G.build(measured={"bodies": 1, "volume_mm3": plate_v,
                                  "bbox_mm": [0, 0, 0, 150, 100, 10]},
                        expect={"volume_mm3": plate_v, "bbox_mm": [0, 0, 0, 150, 100, 10]},
                        wall_mm=10.0)
    check("plate: 3 layers over 10 mm -> 3.33 mm seed",
          abs(rep_plate["advice"]["seed_wall_mm"] - 3.333333) < 1e-6,
          rep_plate["advice"]["seed_wall_mm"])
    check("plate: ~2.4e4 tets", abs(rep_plate["advice"]["est_elems"] - 24192) < 60,
          rep_plate["advice"]["est_elems"])
    check("plate: feasible with solids", rep_plate["advice"]["feasible"] is True)
    check("plate: verdict ok", rep_plate["verdict"] == "ok",
          (rep_plate["verdict"], rep_plate["advice"]))
    check("plate: family stays tet", rep_plate["advice"]["element_family"] == "tet")

    # ---- a chunky body has no wall constraint ---------------------------
    rep_cube = G.build(measured={"bodies": 1, "volume_mm3": 1.0e9,
                                 "bbox_mm": [0, 0, 0, 1000, 1000, 1000]})
    check("cube: thick branch, no wall layers", rep_cube["advice"]["layers"] is None)
    check("cube: no seed invented", rep_cube["advice"]["seed_wall_mm"] is None)
    check("cube: verdict ok", rep_cube["verdict"] == "ok")

    # ---- unknown wall degrades to unknown, never to a guess -------------
    rep_nowall = G.build(measured=MEASURED_OK, expect=EXPECT)
    check("no wall: advice unknown",
          rep_nowall["advice"]["element_family"] == "unknown", rep_nowall["advice"])
    check("no wall: warning says so",
          any("壁厚" in w for w in rep_nowall["warnings"]), rep_nowall["warnings"])
    check("no wall: geometry itself still ok", rep_nowall["verdict"] == "ok",
          rep_nowall["verdict"])

    # ---- a report about nothing is still a report -----------------------
    rep_none = G.build()
    check("empty build: refused, not raised", rep_none["verdict"] == "refuse")
    check("empty build: lines still produced", len(rep_none["lines"]) >= 2)
    check("empty build: no crash on missing volume", rep_none["volume_mm3"] is None)

    print("\nGEOMETRY_REPORT_SELFTEST %d/%d ok" % (len(PASS), len(PASS) + len(FAIL)))
    if FAIL:
        print("FAILED: " + "; ".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
