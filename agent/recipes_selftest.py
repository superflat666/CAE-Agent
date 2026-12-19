#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Recipe library self-test: geometry is data, and data must be checked.

What this suite is for
----------------------
Knife 19 replaced ``if task_type == ...`` with ``agent/recipes.json``.  That
moves the failure mode: a bad recipe is no longer a syntax error, it is a
formula that computes a plausible number.  So the checks here are about the
data being *self-consistent*, not about the code path:

1.  Every recipe in the library builds, and its feature tree passes
    ``cad_features.validate`` -- a tree that only fails at the kernel costs a
    SolidWorks session and a 40-second build.
2.  The analytic volume agrees with the geometry it declares (shoelace for a
    polygon, pi R^2 h for a disc), to the tolerance the CAD gate uses.
3.  The two legacy families still produce EXACTLY the numbers ``task_spec``
    computes -- the CAD gate and the Abaqus import gate compare against the
    same value, so a 1e-12 drift here would be two places disagreeing about
    what the right solid is.
4.  The expression evaluator refuses what it must refuse (unknown names,
    attribute access, builtins) instead of half-building a part.
5.  **Adding a shape is a data edit**: a brand-new part (a hex prism) is
    declared at runtime by writing one JSON object, and it builds.  That is the
    claim the whole knife rests on, so it is a test, not a sentence in a report.
"""

from __future__ import annotations

import json
import math
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cad_features as CADF  # noqa: E402
import cad_stage as CAD     # noqa: E402
import recipes as RCP       # noqa: E402
import task_spec as TS      # noqa: E402

PASS = []
FAIL = []


def check(name, ok, detail=None):
    (PASS if ok else FAIL).append(name)
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  <- %r" % (detail,)))


def main():
    # ---- 1. the library loads and every recipe is buildable -------------
    rows = RCP.capability_rows()
    check("library: at least the four shapes exist",
          len(rows) >= 4, [r["recipe"] for r in rows])
    check("library: every recipe declares a build mode",
          all(r["build"] in ("steps", "tree") for r in rows), rows)
    check("library: every recipe's primitives are verified",
          all(r["verified"] for r in rows), [r for r in rows if not r["verified"]])

    for rid in RCP.recipes():
        rec = RCP.recipe(rid)
        spec = {"recipe": rid}
        if rid == "prism":
            spec["profile"] = [[0, 0], [100, 0], [100, 60], [0, 60]]
        try:
            plan = CAD.plan(spec)
            ok = True
            why = ""
        except Exception as exc:                       # noqa: BLE001 - reported
            ok, why, plan = False, "%s: %s" % (type(exc).__name__, exc), {}
        check("recipe %s: builds from defaults" % rid, ok, why)
        if not ok:
            continue
        check("recipe %s: has a label a human can read" % rid,
              bool(plan["label"]) and "{" not in plan["label"], plan["label"])
        check("recipe %s: volume is a positive number" % rid,
              float(plan["volume_mm3"]) > 0.0, plan["volume_mm3"])
        check("recipe %s: bbox is six increasing numbers" % rid,
              len(plan["bbox_mm"]) == 6
              and plan["bbox_mm"][3] > plan["bbox_mm"][0]
              and plan["bbox_mm"][5] > plan["bbox_mm"][2], plan["bbox_mm"])
        if rec["build"] == "tree":
            problems = CADF.validate(plan["tree"])
            check("recipe %s: the feature tree validates offline" % rid,
                  not problems, problems)
            chunk = CADF.emit(plan["tree"])
            check("recipe %s: the emitted chunk is pure ASCII" % rid,
                  all(ord(c) < 128 for c in chunk),
                  [c for c in chunk if ord(c) >= 128][:5])
            check("recipe %s: the chunk sets result" % rid,
                  "result = _j.dumps(_OUT)" in chunk)
        else:
            tools = [name for name, _args in plan["build"]]
            check("recipe %s: starts by connecting and setting mm" % rid,
                  tools[:3] == ["connect_solidworks", "set_units", "create_new_part"],
                  tools[:3])
            check("recipe %s: builds something before exporting" % rid,
                  any(t in tools for t in ("extrude_sketch", "cut_extrude")), tools)

    # ---- 2. analytic volume vs the geometry it declares ------------------
    prism = CAD.plan({"recipe": "prism",
                      "profile": [[0, 0], [200, 0], [200, 100], [0, 100]],
                      "depth": 10.0})
    check("prism: 200x100x10 -> 200,000 mm3", abs(prism["volume_mm3"] - 200000.0) < 1e-9,
          prism["volume_mm3"])
    prism2 = CAD.plan({"recipe": "prism",
                       "profile": [[0, 0], [100, 0], [100, 100]], "depth": 5.0})
    check("prism: a right triangle is half the box",
          abs(prism2["volume_mm3"] - 25000.0) < 1e-9, prism2["volume_mm3"])
    disc = CAD.plan({"recipe": "disc", "diameter": 200.0, "depth": 25.0})
    check("disc: pi R^2 h",
          abs(disc["volume_mm3"] - math.pi * 100.0 ** 2 * 25.0) < 1e-6,
          disc["volume_mm3"])

    # ---- 3. the legacy families are numerically unchanged ----------------
    plate_spec = {"task_type": "plate_hole"}
    shell_spec = {"task_type": "shell_cyl", "flange_w": 50.0, "flange_thick": 12.0}
    check("plate: volume is bit-identical to task_spec.plate_expected_volume",
          CAD.plan(plate_spec)["volume_mm3"] == TS.plate_expected_volume(plate_spec),
          CAD.plan(plate_spec)["volume_mm3"])
    check("shell: volume is bit-identical to task_spec.shell_expected_volume",
          CAD.plan(shell_spec)["volume_mm3"] == TS.shell_expected_volume(shell_spec),
          CAD.plan(shell_spec)["volume_mm3"])
    check("shell: the flanged tree still puts the second flange on its own plane",
          [f.get("as") for f in CAD.plan(shell_spec)["tree"]["features"]]
          == ["skin", "flange_a", "top_plane", "flange_b"],
          CAD.plan(shell_spec)["tree"]["features"])
    check("shell: that plane is at H-ft, not an extrude offset",
          CAD.plan(shell_spec)["tree"]["features"][2]["offset"] == 488.0)

    # ---- 4. the evaluator refuses, it does not half-build ---------------
    for expr, why in (("=no_such_name * 2", "unknown name"),
                      ("=(1).__class__", "attribute access"),
                      ("=__import__('os')", "dunder / import"),
                      ("=1 / 0", "division by zero")):
        try:
            RCP.evaluate(expr[1:], {}, "test")
            check("evaluator refuses %s" % why, False, "no exception")
        except RCP.NoRecipe as exc:
            check("evaluator refuses %s" % why, bool(str(exc)), str(exc)[:60])

    # A recipe that divides by a zero parameter must be a refusal with the
    # recipe's name in it, not a ZeroDivisionError escaping to the caller.
    bad = {"name": "bad_div", "build": "tree", "serves": [],
           "expr": {"X": "=a / b"}, "features": [
               {"op": "extrude", "shape": "rect", "plane": "front",
                "w": "=X", "h": "=X", "depth": "=X"}],
           "volume": ["=X * X * X"], "bbox": "=[0, 0, 0, X, X, X]",
           "defaults": {"a": 1.0, "b": 0.0}}
    _with_extra_recipe(bad, lambda: _expect_refusal("bad_div", "division by zero"))

    # ---- 5. adding a shape is a data edit -------------------------------
    # A hexagonal prism is not in the library.  Adding it means writing this
    # object -- no Python, no branch in cad_stage, no new emit code.
    hexrec = {
        "title": "六棱柱", "build": "tree", "serves": [],
        "expr": {"AF": "=af", "DEPTH": "=h"},
        "features": [{"op": "extrude", "shape": "polygon", "plane": "front",
                      "points": [[50, 0], [25, 43.3012701892], [-25, 43.3012701892], [-50, 0], [-25, -43.3012701892], [25, -43.3012701892]], "depth": "=DEPTH", "as": "body"}],
        "tree_name": "hex_{AF:g}",
        "volume_of": "prism", "bbox_of": "points",
        "defaults": {"af": 50.0, "h": 20.0},
    }
    # `hexagon(...)` is a function the evaluator does not have -- on purpose:
    # it proves a recipe cannot smuggle code in.  The polygon is written out
    # instead, which is what a real recipe does.
    _with_extra_recipe(hexrec, _hex_checks)

    # ---- 6. the refusal is a work order, not a dead end -----------------
    try:
        CAD.plan({"task_type": "frustum"})
        check("refusal: an unknown shape raises", False, "no exception")
    except CAD.CadUnsupported as exc:
        text = str(exc)
        check("refusal: names the file to edit", "recipes.json" in text, text[:80])
        check("refusal: names what the library already has",
              "plate_quarter" in text and "shell_tube" in text, text[:120])
        check("refusal: says the gap is data, not code",
              "代码" in text, text[-80:])

    # ---- the formula evaluator's allow-list (2026-11-19) ----------------
    # Widened so arc/segment geometry can be written: C446 lost a whole turn to
    # "只能调用 abs、float、int、len、max、min、pi" for a CORRECT segment formula.
    # Widening an allow-list is exactly the change that can quietly become eval,
    # so what it must still refuse is pinned right next to what it accepts.
    import math as _m

    check("formula: sqrt evaluates", RCP.evaluate("sqrt(16)", {}) == 4.0)
    check("formula: acos evaluates", abs(RCP.evaluate("acos(0)", {})
                                         - _m.pi / 2.0) < 1e-12)
    check("formula: degrees evaluates", abs(RCP.evaluate("degrees(pi)", {})
                                            - 180.0) < 1e-12)
    seg = RCP.evaluate("(30**2*acos(22/30) - 22*sqrt(30**2-22**2))*80", {})
    check("formula: the circular-segment area C446 needed", abs(seg - 17928.98) < 1.0,
          seg)
    for bad in ("__import__('os')", "open('x')", "math.sqrt(4)",
                "(1).__class__", "eval('1')", "lambda: 1"):
        try:
            RCP.evaluate(bad, {})
            check("formula still refuses %r" % bad, False, "it evaluated")
        except RCP.NoRecipe:
            check("formula still refuses %r" % bad[:28], True)

    print("")
    print("RECIPES_SELFTEST: %d passed, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


def _with_extra_recipe(rec, fn):
    """Temporarily add one recipe to the in-memory registry, then restore it."""
    reg = RCP.registry()
    rid = rec.get("name") or rec.get("title") or "extra"
    rec = dict(rec)
    rec.pop("name", None)
    RCP.recipes()[rid] = rec
    try:
        fn()
    finally:
        RCP.recipes().pop(rid, None)


def _expect_refusal(rid, needle):
    try:
        CAD.plan({"recipe": rid, "a": 1.0, "b": 0.0})
        check("recipe %s is refused (%s)" % (rid, needle), False, "no exception")
    except CAD.CadUnsupported as exc:
        check("recipe %s is refused (%s)" % (rid, needle),
              needle in str(exc), str(exc)[:120])


def _hex_checks():
    plan = CAD.plan({"recipe": "六棱柱"})
    area = 3.0 * math.sqrt(3.0) / 2.0 * 50.0 ** 2
    check("new shape: a hex prism declared as data builds",
          abs(plan["volume_mm3"] - area * 20.0) < 1e-6,
          (plan["volume_mm3"], area * 20.0))
    check("new shape: its tree validates",
          not CADF.validate(plan["tree"]), CADF.validate(plan["tree"]))
    check("new shape: six segments are emitted",
          CADF.emit(plan["tree"]).count("CreateLine") == 6,
          CADF.emit(plan["tree"]).count("CreateLine"))
    check("new shape: no Python was added to build it",
          "hexagon" not in Path(CAD.__file__).read_text(encoding="utf-8").lower())


if __name__ == "__main__":
    sys.exit(main())
