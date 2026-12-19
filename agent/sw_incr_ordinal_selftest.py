# -*- coding: utf-8 -*-
"""Pin the sketch-ordinal rule with the EXACT turn that exposed the bug.

The user's real run (a private historical session, turn 4) asked to change
the CENTRE hole of a three-step part.  The first implementation always edited
"the last sketch in the tree" -- step 3's side hole -- so the part came out
1.09% wrong and only the gate caught it.

These checks pin the mapping from (step table, replaced n) to the sketch's
position in the tree, so the same mistake cannot come back silently.
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import sw_incr as INC          # noqa: E402

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("ok   %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s   <- %s" % (name, detail))


def mcp(n, label, calls):
    return {"n": n, "kind": "mcp", "label": label, "calls": calls}


BLOCK = mcp(1, "block", [["create_sketch", {"plane": "Front"}],
                         ["draw_rectangle", {"x1": -50, "y1": -40,
                                             "x2": 50, "y2": 40,
                                             "unit": "mm"}],
                         ["extrude_sketch", {"depth": 40, "unit": "mm"}]])
HOLE20 = mcp(2, "centre D20", [
    ["create_sketch_on_face", {"x": 0, "y": 0, "z": 40, "unit": "mm"}],
    ["draw_circle", {"x": 0, "y": 0, "radius": 10, "unit": "mm"}],
    ["cut_extrude", {"depth": 40, "through_all": True, "unit": "mm"}]])
HOLE30 = mcp(2, "centre D30", [
    ["create_sketch_on_face", {"x": 0, "y": 0, "z": 40, "unit": "mm"}],
    ["draw_circle", {"x": 0, "y": 0, "radius": 15, "unit": "mm"}],
    ["cut_extrude", {"depth": 40, "through_all": True, "unit": "mm"}]])
SIDE10 = mcp(3, "side D10", [
    ["create_sketch_on_face", {"x": 30, "y": 0, "z": 40, "unit": "mm"}],
    ["draw_circle", {"x": 30, "y": 0, "radius": 5, "unit": "mm"}],
    ["cut_extrude", {"depth": 40, "through_all": True, "unit": "mm"}]])

TABLE = [BLOCK, HOLE30, SIDE10]


def test_ordinal():
    check("the FIRST step owns sketch 1",
          INC.sketch_ordinal(TABLE, 1) == 1, INC.sketch_ordinal(TABLE, 1))
    check("the MIDDLE step owns sketch 2 -- the bug the user hit",
          INC.sketch_ordinal(TABLE, 2) == 2, INC.sketch_ordinal(TABLE, 2))
    check("the LAST step owns sketch 3",
          INC.sketch_ordinal(TABLE, 3) == 3, INC.sketch_ordinal(TABLE, 3))
    check("a two-step table: step 2 owns sketch 2",
          INC.sketch_ordinal([BLOCK, HOLE20], 2) == 2)
    com = {"n": 2, "kind": "com", "label": "com", "code": "x = 1"}
    check("a COM step before the target makes the position unknowable -> 0",
          INC.sketch_ordinal([BLOCK, com, SIDE10], 3) == 0)
    two_sketch = mcp(2, "two sketches", [
        ["create_sketch", {"plane": "Front"}],
        ["draw_circle", {"x": 0, "y": 0, "radius": 5, "unit": "mm"}],
        ["create_sketch_on_face", {"x": 0, "y": 0, "z": 5, "unit": "mm"}],
        ["draw_circle", {"x": 0, "y": 0, "radius": 3, "unit": "mm"}],
        ["cut_extrude", {"depth": 5, "through_all": True, "unit": "mm"}]])
    check("a step with two sketches returns 0 (unknowable)",
          INC.sketch_ordinal([BLOCK, two_sketch], 2) == 0)
    check("a missing step returns 0", INC.sketch_ordinal(TABLE, 9) == 0)


def test_plan_carries_it():
    plan = INC.plan_delta({"added": [], "replaced": 2, "dropped": False,
                           "rewrote": False}, {"script_steps": TABLE}, True)
    check("plan_delta carries the ordinal for a replaced turn",
          plan and plan.get("sketch_ordinal") == 2, str(plan))
    bad = [BLOCK, {"n": 2, "kind": "com", "label": "c", "code": "x=1"},
           SIDE10]
    plan2 = INC.plan_delta({"added": [], "replaced": 3, "dropped": False},
                           {"script_steps": bad}, True)
    check("plan_delta refuses when the ordinal is unknowable",
          plan2 is None, str(plan2))


def test_generated_code():
    code = INC._replace_code(TABLE[1], 2)
    check("the generated code selects by ORDINAL, not 'the last sketch'",
          "_names[_ordinal - 1]" in code, code[:200])
    check("...and the ordinal is filled in", "__ORDINAL__" not in code
          and "_ordinal = 2" in code, code[:200])
    try:
        compile(code, "<incr ordinal>", "exec")
        check("the ordinal code compiles", True)
    except SyntaxError as exc:
        check("the ordinal code compiles", False, str(exc))


def main():
    test_ordinal()
    test_plan_carries_it()
    test_generated_code()
    print("\n%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
