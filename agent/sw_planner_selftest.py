#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/sw_planner.py -- the planning station, offline.

Run:  "<venv python>" agent/sw_planner_selftest.py
Exit: 0 all checks pass, 1 otherwise.

No LLM call: check_plan() and card_markdown() are the pure parts, and the
model answer is the JSON they parse -- exactly what a good model turn would
have returned.  The 2026-11-11 file-intent field (manual section 1.4) is
exercised here because it is a semantic commitment the runner executes.
"""

from __future__ import annotations

import sys

import sw_planner as P

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


def add_plan(extra=None):
    p = {"intent": "add",
         "ops": [{"op": "add",
                  "feature": {"op": "extrude", "shape": "rect", "plane": "front",
                              "w": 100, "h": 80, "depth": 40, "as": "body"}}]}
    p["say"] = "建一个 100x80x40 的方块"
    if extra:
        p.update(extra)
    return p


def main():
    ok_tree = {"name": "t", "features": [
        {"op": "extrude", "shape": "rect", "plane": "front",
         "w": 100, "h": 80, "depth": 40, "as": "body"}],
        "expect": {}}

    # -- file field: absent == current (the default the card must show) ----
    out = P.check_plan(add_plan())
    check("absent file field normalises to current",
          out["file"] == {"mode": "current", "reason": ""}, out.get("file"))
    out = P.check_plan(add_plan({"file": {"mode": "current", "reason": "没说文件词"}}))
    check("explicit current passes", out["file"]["mode"] == "current", out)
    out = P.check_plan(add_plan({"file": "save_as", "ops": []}))
    check("bare-mode-word file field is tolerated", out["file"]["mode"] == "save_as", out)

    # -- save_as: a pure file op, no geometry --------------------------------
    plan = add_plan({"file": {"mode": "save_as", "reason": "用户：另存一个 STEP"},
                     "ops": [], "say": "把当前零件另存一份 STEP"})
    # save_as intent check: empty ops must NOT trip the shape check
    plan["intent"] = "add"          # the model's word; the check rewrites it
    out = P.check_plan(plan)
    check("save_as with empty ops -> intent normalised to save_as",
          out["intent"] == "save_as" and out["ops"] == []
          and out["file"]["mode"] == "save_as", out)
    card = P.card_markdown(out, describe=lambda f: "?")
    check("the save_as card says no geometry",
          "不建模" in card and "另存" in card, card)

    bad = add_plan({"file": {"mode": "save_as"}, "ops": [
        {"op": "add", "feature": {"op": "extrude", "shape": "rect",
                                  "plane": "front", "w": 1, "h": 1,
                                  "depth": 1, "as": "z"}}]})
    try:
        P.check_plan(bad)
        check("save_as with ops is refused", False, "no refusal raised")
    except P.PlanRefusal:
        check("save_as with ops is refused", True)

    # -- new_session: the part word means add-only ops ----------------------
    new_plan = {"intent": "add",
                "ops": [{"op": "add",
                         "feature": {"op": "extrude", "shape": "disc",
                                     "plane": "front", "r": 25, "depth": 30,
                                     "as": "cyl"}}],
                "file": {"mode": "new_session", "reason": "用户：再建一个新零件"},
                "say": "新会话里建一个圆柱"}
    out = P.check_plan(new_plan)
    check("new_session with add-only ops passes",
          out["file"]["mode"] == "new_session", out)

    bad = {"intent": "add",
           "ops": [{"op": "add",
                    "feature": {"op": "extrude", "shape": "rect",
                                "plane": "front", "w": 5, "h": 5,
                                "depth": 5, "as": "z"}},
                   {"op": "edit", "as": "body", "changes": {"depth": 50}}],
           "file": {"mode": "new_session", "reason": "new part"},
           "say": "x"}
    try:
        P.check_plan(bad)
        check("new_session touching the old tree is refused", False,
              "no refusal raised")
    except P.PlanRefusal as exc:
        check("new_session touching the old tree is refused",
              "edit" in str(exc) or "新会话" in str(exc), str(exc))

    # -- malformed fields -----------------------------------------------------
    for field, why in (({"mode": "overwrite"}, "unknown mode"),
                       (["current"], "not a dict")):
        try:
            P.check_plan(add_plan({"file": field}))
            check("malformed file field %s refused" % why, False,
                  "no refusal raised")
        except P.PlanRefusal:
            check("malformed file field %s refused" % why, True)

    # -- the card carries the file line the user must sign -------------------
    card = P.card_markdown(add_plan(), describe=lambda f: "?")
    check("the default card shows the current-file line",
          "文件：在当前文件上建模" in card, card)
    card = P.card_markdown(new_plan_ok_card(), describe=lambda f: "?")
    check("the new_session card shows the new-file line",
          "新建会话 / 新文件" in card, card)

    # -- non-building intents never carry a file field ----------------------
    out = P.check_plan({"intent": "chat", "say": "你好"})
    check("chat plans have no file field", "file" not in out, out)
    out = P.check_plan({"intent": "clarify", "clarify": "缺尺寸"})
    check("clarify plans have no file field", "file" not in out, out)

    # -- parse_plan still feeds check_plan (fenced JSON) --------------------
    import json
    raw = "```json\n%s\n```" % json.dumps(add_plan(
        {"file": {"mode": "new_session", "reason": "再建一个新的"}}))
    out = P.check_plan(P.parse_plan(raw))
    check("fenced JSON with the file field parses and validates",
          out["file"]["mode"] == "new_session", out)

    # A cut-off answer must not read like a non-answer (2026-12-07): the reader
    # of "没有返回 JSON 对象" fixes the prompt, while the action that works is a
    # retry or a bigger completion budget.
    try:
        P.parse_plan('{"intent":"add","ops":[{"kind":"rect",')
        check("a truncated answer is refused", False)
    except P.PlanRefusal as exc:
        check("the primitive station also says 'cut off', with the budget hint",
              "截断了" in str(exc) and "预算" in str(exc), str(exc))
    try:
        P.parse_plan("我想想再回答你")
        check("prose is refused", False)
    except P.PlanRefusal as exc:
        check("prose keeps the no-JSON wording",
              "没有返回 JSON" in str(exc), str(exc))

    # -- the new_session path plans against the EMPTY tree ------------------
    # (what runner._sw_new_session does before re-planning in the new file)
    empty = {"name": "x", "features": [], "expect": {}}
    verdict = P.check_plan(add_plan())   # structure is fine...
    import sw_session as SS
    v = SS.apply(empty, verdict["ops"])
    check("the same ops build cleanly on an empty tree (new_session pre-plan)",
          v["status"] == "ok", v.get("problems"))

    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


def new_plan_ok_card():
    """A validated new_session plan, the way check_plan hands it to the card."""
    p = {"intent": "add",
         "ops": [{"op": "add",
                  "feature": {"op": "extrude", "shape": "disc", "plane": "front",
                              "r": 25, "depth": 30, "as": "cyl"}}],
         "file": {"mode": "new_session", "reason": "用户：再建一个新零件"},
         "say": "x"}
    p = P.check_plan(p)
    p["verdict"] = {"gate": {"mode": "point", "expect_mm3": 58904.9}}
    return p


if __name__ == "__main__":
    sys.exit(main())
