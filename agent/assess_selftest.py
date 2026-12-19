#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Readiness self-test: "can we do X" must be a lookup, not a sentence.

What this suite is for
----------------------
Knife 19 removed the hardcoded menu from three places.  The last one is the
answer the agent gives when asked what it can do: it used to be a sentence in
``capabilities.json`` that nobody was forced to keep true, and it drifted twice
(it kept refusing a shell after the shell shipped, and it still offered a cube
path while that family was on a different engine).

``assess.py`` computes the answer from six lookups.  That only helps if the
computation actually reacts to the data, so the checks here are:

1.  The three real families land on the verdicts they deserve today: two ready,
    the cube on the loop engine.  If any of that changes silently, this fails.
2.  **A family that has no recipe is reported as partial and the missing stage
    is named** -- including a family that did not exist when this file was
    written (the frustum).  That is the "no longer three hardcoded types" claim,
    as a test.
3.  Each missing stage is reachable: delete a recipe, a spec_limits block or a
    verification ladder from an in-memory copy and the right stage goes red,
    with an actionable sentence.
4.  ``can_do()`` only offers ready families, and never raises for a name that
    is not a family at all.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import assess as ASM       # noqa: E402
import capabilities as CAP  # noqa: E402
import recipes as RCP      # noqa: E402
import workflow as WF      # noqa: E402

PASS = []
FAIL = []


def check(name, ok, detail=None):
    (PASS if ok else FAIL).append(name)
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else "  <- %r" % (detail,)))


def _stages(one):
    return {s["stage"]: s for s in one["stages"]}


def main():
    policy = WF.load_policy()

    # ---- 1. today's verdicts, one at a time ----------------------------
    for tt, want in (("plate_hole", "ready"), ("shell_cyl", "ready"),
                     ("cube_compression", "loop")):
        one = ASM.assess(tt, policy)
        check("verdict: %s is %s" % (tt, want), one["verdict"] == want,
              (one["verdict"], one["missing"]))
        check("verdict: %s reports a sentence" % tt,
              len(ASM.speak(one)) > 10, ASM.speak(one))

    check("verdict: every stage is accounted for",
          all(set(_stages(one)) == set(ASM.STAGES) for one in ASM.matrix(policy)),
          [sorted(_stages(o)) for o in ASM.matrix(policy)])
    check("verdict: a passing stage carries a detail, a failing one a next step",
          all((s["detail"] and (s["ok"] or s["why"]))
              for one in ASM.matrix(policy) for s in one["stages"]),
          [(o["task_type"], s) for o in ASM.matrix(policy)
           for s in o["stages"] if not (s["detail"] and (s["ok"] or s["why"]))])

    # ---- 2. the cube is on the loop engine, and that is a debt ---------
    cube = ASM.assess("cube_compression", policy)
    check("loop engine: the cube is not claimed as ready",
          cube["verdict"] == "loop" and cube["engine"] == "loop", cube)
    check("loop engine: its eight stages are all present, only frozen is off",
          [s["stage"] for s in cube["stages"] if not s["ok"]] == ["frozen"],
          [s["stage"] for s in cube["stages"] if not s["ok"]])
    check("loop engine: can_do does not offer it",
          "cube_compression" not in ASM.can_do(), ASM.can_do())
    check("loop engine: the sentence says 'not reproducible', not 'cannot run'",
          "不保证一样" in ASM.speak(cube), ASM.speak(cube))

    # ---- 3. a shape nobody wrote code for ------------------------------
    # Adding a family is a data edit.  Simulate the frustrating case: the
    # router now recognises a frustum, but nobody built a recipe for it.
    fam = copy.deepcopy(CAP.families())
    fam["frustum"] = {"label": "四棱台", "one_line": "frustum compression",
                      "validator": "plate"}
    kept = CAP._CACHE.get("reg")
    try:
        CAP._CACHE["reg"] = dict(CAP.registry(), task_families=fam)
        one = ASM.assess("frustum", policy)
        stages = _stages(one)
        check("new family: it is recognised, not rejected as unknown",
              stages["family"]["ok"] and one["verdict"] == "partial", one["verdict"])
        check("new family: the first missing thing is the recipe",
              one["missing"] and one["missing"][0] == "有几何配方", one["missing"])
        check("new family: the next step names the file to edit",
              "recipes.json" in stages["recipe"]["why"], stages["recipe"]["why"])
        check("new family: every stage it lacks is reported, none is invented",
              set(one["missing"]) == {s["label"] for s in one["stages"]
                                      if not s["ok"] and s["stage"] in ASM.REQUIRED},
              one["missing"])
    finally:
        if kept is None:
            CAP._CACHE.pop("reg", None)
        else:
            CAP._CACHE["reg"] = kept

    # ---- 4. each stage really is a gate --------------------------------
    # 4a. drop the plate recipe -> recipe stage red, and only that one.
    saved = dict(RCP.recipes())
    try:
        RCP._CACHE["reg"] = dict(RCP.registry(),
                                 recipes={k: v for k, v in saved.items()
                                          if "plate_hole" not in (v.get("serves") or [])})
        one = ASM.assess("plate_hole", policy)
        check("gate: no recipe -> partial, recipe stage red",
              one["verdict"] == "partial" and not _stages(one)["recipe"]["ok"], one)
        check("gate: and the sentence lists what is missing",
              "有几何配方" in ASM.speak(one), ASM.speak(one))
    finally:
        RCP._CACHE["reg"] = dict(RCP.registry(), recipes=saved)

    # 4b. drop the criteria ladder -> criteria stage red.
    thin = copy.deepcopy(policy)
    thin["tasks"]["plate_hole"].pop("verification", None)
    one = ASM.assess("plate_hole", thin)
    check("gate: no criteria ladder -> partial",
          one["verdict"] == "partial" and not _stages(one)["criteria"]["ok"], one)
    check("gate: a missing criterion is never called a capability gap",
          "判据" in _stages(one)["criteria"]["why"], _stages(one)["criteria"]["why"])

    # 4c. drop the spec_limits block -> the range gate is red.
    reg = CAP.registry()
    blocks = dict(reg["spec_limits"])
    blocks.pop("shell", None)
    try:
        CAP._CACHE["reg"] = dict(reg, spec_limits=blocks)
        one = ASM.assess("shell_cyl", policy)
        check("gate: no spec_limits -> partial",
              one["verdict"] == "partial" and not _stages(one)["limits"]["ok"], one)
    finally:
        CAP._CACHE["reg"] = reg

    # 4d. drop a kernel chunk -> the chunk stage names the stage.
    chunk_saved = dict(WF.CODE)
    try:
        for key in [k for k in WF.CODE if k == "bc" or k == "plate_hole_hex.bc"]:
            WF.CODE.pop(key, None)
        one = ASM.assess("plate_hole", policy)
        check("gate: a missing kernel chunk -> partial, stage named",
              one["verdict"] == "partial" and "bc" in _stages(one)["chunks"]["detail"],
              _stages(one)["chunks"])
    finally:
        WF.CODE.clear()
        WF.CODE.update(chunk_saved)

    # ---- 5. unknown names never raise ----------------------------------
    one = ASM.assess("hexahedron_of_doom", policy)
    check("unknown: a non-family is 'unknown' and does not raise",
          one["verdict"] == "unknown", one["verdict"])
    check("unknown: the empty name is handled too",
          ASM.assess("", policy)["verdict"] == "unknown", None)
    check("unknown: can_do still answers",
          isinstance(ASM.can_do(), list), ASM.can_do())

    # ---- 6. readiness is a subset of what is declared ------------------
    check("consistency: can_do is a subset of the declared families",
          set(ASM.can_do()) <= set(CAP.families()), ASM.can_do())
    check("consistency: every declared family assesses without raising",
          len(ASM.matrix(policy)) == len(CAP.families()), None)
    check("consistency: no declared family is merely 'partial'",
          all(o["verdict"] in ("ready", "loop") for o in ASM.matrix(policy)),
          [o["task_type"] for o in ASM.matrix(policy) if o["verdict"] == "partial"])

    # ---- 7. the rendered table says the same thing as the objects ------
    text = ASM.render(policy)
    check("render: one line per family",
          sum(1 for line in text.splitlines()
              if line.strip().startswith(("OK", "LOOP", "MISS"))) == len(CAP.families()),
          text)
    check("render: unverified primitives are named, not hidden",
          "loft" in text and "revolve" in text, text)
    check("render: it is JSON-free plain text (one screen)",
          len(text.encode("utf-8")) < 4000, len(text.encode("utf-8")))

    print("")
    print("ASSESS_SELFTEST: %d passed, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
