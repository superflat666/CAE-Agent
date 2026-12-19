#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/sw_script.py -- the script trunk, offline.

Run:  "<venv python>" agent/sw_script_selftest.py
Exit: 0 all checks pass, 1 otherwise.

No SolidWorks, no MCP and no model: every check is a pure function, a fake
MCP session that records what it was asked for, or a fake chat function that
returns a canned answer.  The chunk that would have gone to SolidWorks is
``compile()``d here instead of executed, which is exactly the guard the real
path runs before it spends a second on the machine.
"""

from __future__ import annotations

import asyncio
import math
import json
import os
import sys
import tempfile

import sw_script as S

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


EMPTY_TREE = {"name": "t", "features": [], "expect": {}}


def box_step(n=None):
    step = {"kind": "mcp", "label": "box",
            "calls": [["create_sketch", {"plane": "Front"}],
                      ["draw_rectangle", {"x1": -10, "y1": -10, "x2": 30,
                                          "y2": 10, "unit": "mm"}],
                      ["extrude_sketch", {"depth": 10, "unit": "mm"}]]}
    if n is not None:
        step["n"] = n
    return step


# ---------------------------------------------------------------------------
# 1. step validation
# ---------------------------------------------------------------------------
def test_normalise():
    step = S.normalise_step(box_step())
    check("mcp step keeps its calls", step["kind"] == "mcp"
          and len(step["calls"]) == 3, step)
    check("a step without a label gets one", step["label"] == "box")

    try:
        S.normalise_step({"kind": "mcp", "calls": [["invent_tool", {}]]})
        check("unknown MCP tool refused", False)
    except S.ScriptRefusal as exc:
        check("unknown MCP tool refused", "invent_tool" in str(exc), exc)

    try:
        S.normalise_step({"kind": "com", "code": "x = '中文'"})
        check("non-ASCII code refused", False)
    except S.ScriptRefusal as exc:
        check("non-ASCII code refused", "ASCII" in str(exc), exc)

    try:
        S.normalise_step({"kind": "com", "code": "if True\n  pass"})
        check("syntax error refused", False)
    except S.ScriptRefusal as exc:
        check("syntax error refused", "语法" in str(exc), exc)

    try:
        S.normalise_step({"kind": "com", "code": "   "})
        check("empty code refused", False)
    except S.ScriptRefusal as exc:
        check("empty code refused", "空" in str(exc), exc)

    try:
        S.normalise_step({"kind": "sql", "code": "x"})
        check("unknown kind refused", False)
    except S.ScriptRefusal:
        check("unknown kind refused", True)

    ok = S.normalise_step({"kind": "com", "label": "l", "code": "x = 1\n"})
    check("ascii com step accepted", ok["code"] == "x = 1\n")


# ---------------------------------------------------------------------------
# 1b. undefined names -- the FL_T incident, caught before SolidWorks
# ---------------------------------------------------------------------------
_NL = chr(10)


def _code(*lines):
    return _NL.join(lines)


def test_unbound_names():
    """Measured 2026-11-11 (case 3 turn 2): the model wrote

        _FL_IN = _R_OUT - FL_T      # the constant is _FL_T
        ... FL_L * _M ...           # the constant is _FL_L

    ``compile()`` accepted both (they are valid *names*, just undefined), the
    whole 46 s replay ran, and the turn died at step 2 with
    ``NameError: name 'FL_T' is not defined``.  These checks pin the offline
    replacement: a symbol-table pass that costs microseconds.
    """
    typo = S.unbound_names(_code("_FL_IN = _R_OUT - FL_T", "_x = 1.0 * _M"))
    check("an undefined name is reported", typo == ["_R_OUT", "FL_T"], typo)
    check("a defined name is not",
          S.unbound_names(_code("_R_OUT = 500.0", "_x = _R_OUT * _M")) == [])
    check("the preamble's names are known",
          S.unbound_names(_code("_pick(_PL['front'], 'PLANE')",
                                "_nm = _profiles()[-1]",
                                "_o = _measure")) == [],
          S.unbound_names(_code("_pick(_PL['front'], 'PLANE')",
                                "_nm = _profiles()[-1]",
                                "_o = _measure")))
    check("builtins are known",
          S.unbound_names(_code("_v = len([1]) + abs(-1)")) == [])
    check("a parameter is bound",
          S.unbound_names(_code("def _f(_a):", "    _b = _a + 1",
                                "    return _b")) == [])
    check("a closure variable is bound",
          S.unbound_names(_code("def _f():", "    _q = 1", "    def _g():",
                                "        return _q", "    return _g")) == [])
    check("a comprehension variable is bound",
          S.unbound_names(_code("_h = [_e * 2 for _e in [1, 2]]")) == [])
    check("a loop variable is bound",
          S.unbound_names(_code("for _k in [1]:", "    pass",
                                "_z = _k")) == [])
    check("a name bound only in a nested scope is NOT module-visible",
          S.unbound_names(_code("def _f():", "    _inner = 1",
                                "_x = _inner")) == ["_inner"])

    # The cross-step rule: steps share one globals() dict, so step 2 may read
    # what step 1 defined -- but not the other way round.
    two = [{"n": 1, "kind": "com", "code": "_R_OUT = 500.0"},
           {"n": 2, "kind": "com", "code": "_x = _R_OUT * _M"}]
    try:
        S.check_script_names(two)
        check("a later step may read an earlier step's name", True)
    except S.ScriptRefusal as exc:
        check("a later step may read an earlier step's name", False, exc)

    backwards = [{"n": 1, "kind": "com", "code": "_x = _R_OUT * _M"},
                 {"n": 2, "kind": "com", "code": "_R_OUT = 500.0"}]
    try:
        S.check_script_names(backwards)
        check("a step may not read a name a LATER step defines", False)
    except S.ScriptRefusal as exc:
        check("a step may not read a name a LATER step defines",
              "_R_OUT" in str(exc), exc)

    # The exact shape of the measured failure, through the plan path: the
    # refusal must arrive as a card-able ScriptRefusal, not a NameError later.
    incident = [
        {"n": 1, "kind": "com",
         "code": _code("_R_OUT = 400.0", "_FL_T = 12.0", "_FL_L = 40.0")},
        {"n": 2, "kind": "com",
         "code": _code("_FL_IN = _R_OUT - FL_T   # 388.0",
                       "_fe = _M * FL_L")},
    ]
    try:
        S.check_script_names(incident, where="案例 3")
        check("the FL_T incident is refused offline", False)
    except S.ScriptRefusal as exc:
        text = str(exc)
        check("the FL_T incident is refused offline",
              "'FL_T'" in text and "'FL_L'" in text, text)
        check("the refusal names the step and the line",
              "案例 3" in text and "第 2 步" in text and "388.0" in text, text)
        check("the refusal says what to do",
              "前面步骤" in text or "先定义" in text, text)

    # The IMPORT gate (2026-11-23).  Measured in runs/_probe_com_screening.py:
    # `import os; os.system(...)` passed _ascii, compile AND the typo check,
    # because the step is exec'd in the MCP server's process.  The allow-list
    # is derived from evidence -- runs/_imports_in_steps.py found exactly four
    # modules in every successful recorded step (json 507, win32com.client 492,
    # pythoncom 492, math 151) and nothing else.
    for bad in ("import os\nos.system('calc.exe')",
                "import subprocess\nsubprocess.run(['x'])",
                "from pathlib import Path\nPath('x').unlink()",
                "import shutil\nshutil.rmtree('d:/tmp/x')"):
        try:
            S.check_imports(bad, "探针")
            check("an off-list import is refused: %s" % bad.splitlines()[0],
                  False, bad)
        except S.ScriptRefusal as exc:
            check("an off-list import is refused: %s" % bad.splitlines()[0],
                  "允许清单" in str(exc), str(exc)[:120])
    for good in ("import math as _m\n_x = _m.pi",
                 "import json as _j\n_o = _j.dumps({})",
                 "import win32com.client as _wc",
                 "from win32com.client import Dispatch"):
        try:
            S.check_imports(good, "探针")
            check("an allowed import passes: %s" % good.splitlines()[0], True)
        except S.ScriptRefusal as exc:
            check("an allowed import passes: %s" % good.splitlines()[0],
                  False, str(exc)[:120])
    # ...and a normal step that imports NOTHING is obviously fine
    S.check_imports("_nm = _profiles()[-1]", "探针")

    # Every shipped sample must pass: a sample a model copies is code that
    # will run, so a sample with an undefined name teaches the model to fail.
    samples_path = S.SAMPLES
    try:
        doc = json.loads(samples_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {"samples": []}
    bad = []
    for smp in doc.get("samples") or []:
        steps = [dict(s, n=s.get("n", i + 1))
                 for i, s in enumerate(smp.get("steps") or [])]
        try:
            S.check_script_names(steps)
        except S.ScriptRefusal as exc:
            bad.append("%s: %s" % (smp.get("id"), str(exc)[:120]))
    check("every knowledge sample defines every name it reads",
          not bad, bad)

    # PREAMBLE_NAMES is a promise about cad_features._PREAMBLE.  Pin both
    # directions so a helper added to the preamble (or removed from it) cannot
    # silently drift away from the checker's idea of what a step may read.
    try:
        import cad_features as CADF
        import symtable as _st
        table = _st.symtable(CADF._PREAMBLE, "<preamble>", "exec")
        bound = {sym.get_name() for sym in table.get_symbols()
                 if sym.is_assigned() or sym.is_imported()}
        check("every preamble binding is declared known",
              not (bound - set(S.PREAMBLE_NAMES)), sorted(bound
                                                         - set(S.PREAMBLE_NAMES)))
        extra = set(S.PREAMBLE_NAMES) - bound
        check("the only non-preamble names are the injected ones",
              extra <= {"sw", "doc"}, sorted(extra))
    except ImportError as exc:                 # pragma: no cover
        check("preamble names can be verified", False, exc)


# ---------------------------------------------------------------------------
# 2. apply_steps -- append / edit / drop, the three increments
# ---------------------------------------------------------------------------
def test_apply():
    r = S.apply_steps(EMPTY_TREE, steps=[box_step()])
    check("append one step", r["changes"]["after"] == 1
          and r["changes"]["added"] == [1], r["changes"])
    check("tree carries script_steps and mode",
          len(r["tree"]["script_steps"]) == 1 and r["tree"]["mode"] == "script")
    check("tree still has the feature list the session shape requires",
          isinstance(r["tree"]["features"], list))

    r2 = S.apply_steps(r["tree"], steps=[box_step()])
    check("append numbers the new step 2",
          r2["changes"]["after"] == 2
          and r2["tree"]["script_steps"][1]["n"] == 2, r2["changes"])

    r3 = S.apply_steps(r2["tree"], edit_step={
        "n": 2, "kind": "com", "label": "hole", "code": "x = 2"})
    check("edit_step replaces in place",
          r3["changes"]["replaced"] == 2
          and r3["tree"]["script_steps"][1]["kind"] == "com"
          and len(r3["tree"]["script_steps"]) == 2, r3["changes"])

    r4 = S.apply_steps(r3["tree"], drop_last=True)
    check("drop_last shortens the list",
          len(r4["tree"]["script_steps"]) == 1 and r4["changes"]["dropped"])

    try:
        S.apply_steps(r4["tree"], edit_step={"n": 9, "kind": "com", "code": "x"})
        check("edit_step out of range refused", False)
    except S.ScriptRefusal as exc:
        check("edit_step out of range refused", "超出范围" in str(exc), exc)

    try:
        S.apply_steps(EMPTY_TREE)
        check("empty increment refused", False)
    except S.ScriptRefusal:
        check("empty increment refused", True)

    try:
        S.apply_steps({"name": "t", "features": [], "expect": {},
                       "script_steps": []}, drop_last=True)
        check("drop on an empty list refused", False)
    except S.ScriptRefusal:
        check("drop on an empty list refused", True)

    many = {"name": "t", "features": [], "expect": {},
            "script_steps": [dict(box_step(), n=i) for i in range(S.MAX_STEPS)]}
    try:
        S.apply_steps(many, steps=[box_step()])
        check("the 40-step cap is enforced", False)
    except S.ScriptRefusal as exc:
        check("the 40-step cap is enforced", "40" in str(exc), exc)

    # ---- rewrite: the whole-table replacement (global transforms) --------
    rw = S.apply_steps(r2["tree"], rewrite=[
        {"kind": "mcp", "label": "redrawn", "calls": box_step()["calls"]}])
    check("rewrite replaces the whole table with one step",
          rw["changes"]["rewrote"] and len(rw["tree"]["script_steps"]) == 1
          and rw["tree"]["script_steps"][0]["label"] == "redrawn",
          rw["changes"])
    check("rewrite renumbers from 1",
          rw["tree"]["script_steps"][0]["n"] == 1)
    check("rewrite reports before -> after",
          rw["changes"]["before"] == 2 and rw["changes"]["after"] == 1,
          rw["changes"])
    try:
        S.apply_steps(r2["tree"], rewrite=[])
        check("an empty rewrite is refused", False)
    except S.ScriptRefusal:
        check("an empty rewrite is refused", True)
    try:
        S.apply_steps(r2["tree"], rewrite=[box_step()], steps=[box_step()])
        check("rewrite cannot be mixed with steps", False)
    except S.ScriptRefusal as exc:
        check("rewrite cannot be mixed with steps", "同时用" in str(exc), exc)
    try:
        S.apply_steps(r2["tree"], rewrite=[dict(box_step(), kind="nope")])
        check("a rewrite step is validated like any other", False)
    except S.ScriptRefusal:
        check("a rewrite step is validated like any other", True)


# ---------------------------------------------------------------------------
# 3. the chunk: ASCII, compiles, honest postamble
# ---------------------------------------------------------------------------
def test_chunk():
    one = S.compose_chunk([{"n": 1, "code": "x = 1\n"}])
    try:
        one.encode("ascii")
        check("composed chunk is ASCII", True)
    except UnicodeEncodeError as exc:
        check("composed chunk is ASCII", False, exc)
    try:
        compile(one, "chunk", "exec")
        check("composed chunk compiles", True)
    except SyntaxError as exc:
        check("composed chunk compiles", False, exc)
    check("chunk carries the preamble helpers",
          "_PL" in one and "_EMPTY" in one and "def _pick" in one)
    check("postamble derives ok from the error, not from hope",
          "_OUT['ok'] = (_SCRIPT_ERR is None)" in one, one[-400:])
    check("postamble measures the part", "_measure()" in one)

    empty = S.compose_chunk([])
    check("an empty chunk is a pure measurement chunk",
          "def _run_step" in empty and "_measure()" in empty)

    try:
        S.compose_chunk([{"n": 1, "code": "x = '中'"}])
        check("a non-ASCII step cannot reach the chunk", False)
    except S.ScriptRefusal:
        check("a non-ASCII step cannot reach the chunk", True)

    # Each step's code is embedded as a json.dumps STRING LITERAL, so quote
    # characters inside a step cannot unbalance the composed chunk.  Prove it
    # instead of assuming it: a raw text paste WOULD break right here.
    q = chr(39)
    tricky = S.compose_chunk([{"n": 1, "code": "x = " + q + "a" + q}])
    try:
        compile(tricky, "chunk", "exec")
        check("quotes inside a step cannot unbalance the chunk", True)
    except SyntaxError as exc:
        check("quotes inside a step cannot unbalance the chunk", False, exc)


# ---------------------------------------------------------------------------
# 4. run_steps against a fake MCP session
# ---------------------------------------------------------------------------
class FakeSession:
    """Records the tool calls and kernels it was asked for, answers like MCP."""

    def __init__(self, fail_tool=None, kernel_error=None):
        self.tools = []
        self.kernels = []
        self.fail_tool = fail_tool
        self.kernel_error = kernel_error

    async def call_tool(self, tool, args, read_timeout_seconds=None):
        self.tools.append((tool, dict(args)))
        if tool == self.fail_tool:
            text = "[ERROR] boom\nDetails: {}"
        elif tool == "execute_python":
            self.kernels.append(args.get("code"))
            if self.kernel_error:
                payload = {"ok": False, "error": self.kernel_error,
                           "ops": [], "bodies": 0, "volume_mm3": None,
                           "bbox_mm": None}
            else:
                payload = {"ok": True, "error": None, "ops": ["x"],
                           "bodies": 1, "volume_mm3": 8000.0,
                           "bbox_mm": [-10, -10, 0, 30, 10, 10]}
            text = ("[SUCCESS] ran\nDetails: " + json.dumps(
                {"result": json.dumps(payload)}))
        else:
            text = "[SUCCESS] ok\nDetails: {}"

        class _C:
            def __init__(self, t):
                self.text = t
        return type("R", (), {"content": [_C(text)], "isError": False})()


async def test_run_steps():
    s = FakeSession()
    r = await S.run_steps(s, S.apply_steps(EMPTY_TREE, steps=[box_step()])
                          ["tree"]["script_steps"])
    check("mcp-only turn issues the three tool calls",
          [t for t, _ in s.tools if t != "execute_python"]
          == ["create_sketch", "draw_rectangle", "extrude_sketch"], s.tools)
    check("mcp-only turn still measures (one empty chunk)",
          len(s.kernels) == 1 and "def _run_step" in s.kernels[0],
          len(s.kernels))
    check("measurement comes back to the caller",
          r["ok"] and r["volume_mm3"] == 8000.0 and r["bodies"] == 1, r)

    s = FakeSession()
    steps = S.apply_steps(
        S.apply_steps(EMPTY_TREE, steps=[box_step()])["tree"],
        steps=[{"kind": "com", "label": "c", "code": "x = 1"},
               {"kind": "com", "label": "c2", "code": "y = 2"}])["tree"]
    r = await S.run_steps(s, steps["script_steps"])
    check("two consecutive com steps become ONE chunk", len(s.kernels) == 1,
          len(s.kernels))
    check("that chunk contains both steps in order",
          s.kernels[0].count("_run_step(") == 3, s.kernels[0].count("_run_step("))
    check("the com turn reports ok", r["ok"], r)

    # mcp -> com -> mcp: the com middle must be flushed BEFORE the second mcp
    s = FakeSession()
    steps3 = S.apply_steps(
        S.apply_steps(
            S.apply_steps(EMPTY_TREE, steps=[box_step()])["tree"],
            steps=[{"kind": "com", "label": "c", "code": "x = 1"}])["tree"],
        steps=[{"kind": "mcp", "label": "m",
                "calls": [["create_sketch", {"plane": "Top"}]]}])["tree"]
    r = await S.run_steps(s, steps3["script_steps"])
    tool_calls = [t for t, _ in s.tools if t != "execute_python"]
    check("a com step between two mcp steps is flushed before the next mcp",
          len(s.kernels) == 2 and len(tool_calls) == 4,
          (len(s.kernels), tool_calls))
    check("the trailing mcp step still gets a measurement chunk",
          "def _run_step" in s.kernels[-1])

    s = FakeSession(fail_tool="draw_rectangle")
    r = await S.run_steps(s, S.apply_steps(EMPTY_TREE, steps=[box_step()])
                          ["tree"]["script_steps"])
    check("a failing tool stops the turn and names the tool",
          (not r["ok"]) and "draw_rectangle" in (r["error"] or ""), r["error"])
    check("the failing tool is recorded in calls",
          any(c["tool"] == "draw_rectangle" and not c["ok"] for c in r["calls"]))

    s = FakeSession(kernel_error="step 2 (RuntimeError): nope")
    steps_c = S.apply_steps(
        S.apply_steps(EMPTY_TREE, steps=[box_step()])["tree"],
        steps=[{"kind": "com", "label": "bad", "code": "raise ValueError('x')"}]
    )["tree"]
    r = await S.run_steps(s, steps_c["script_steps"])
    check("a kernel-level error stops the turn", (not r["ok"])
          and "nope" in (r["error"] or ""), r["error"])


# ---------------------------------------------------------------------------
# 5. parse_plan / check_plan
# ---------------------------------------------------------------------------
def test_plan_parsing():
    good = {"intent": "build", "steps": [box_step()], "expect_mm3": 8000,
            "requirement": "40x20x10 block, centre at x=10",
            "expect_bbox_mm": [-10, -10, 0, 30, 10, 10],
            "inferred": ["中心在 x=10（用户给了）"]}
    plan = S.check_plan(good, EMPTY_TREE)
    check("a build plan carries its gate", plan["gate"]["mode"] == "point"
          and plan["gate"]["expect_mm3"] == 8000.0, plan.get("gate"))
    check("a build plan carries the bbox gate",
          plan["gate"]["expect_bbox_mm"] == [-10, -10, 0, 30, 10, 10])
    check("a build plan remembers what changed",
          plan["changes"]["added"] == [1], plan["changes"])

    # `title` (2026-11-23): the short part name the session list shows.  It is
    # optional and additive; when present it is whitespace-collapsed and cut to
    # 40 chars so a model's run-on sentence cannot push the list around.
    titled = dict(good)
    titled["title"] = "  400×300   立筋加强板  "
    check("a plan carries its short title, whitespace-collapsed",
          S.check_plan(titled, EMPTY_TREE).get("title")
          == "400×300 立筋加强板",
          S.check_plan(titled, EMPTY_TREE).get("title"))
    long_t = dict(good)
    long_t["title"] = "很" * 100
    check("an over-long title is cut to 40 characters",
          len(S.check_plan(long_t, EMPTY_TREE).get("title") or "") == 40)
    check("a plan without a title simply has none (old behaviour)",
          "title" not in plan, plan.get("title"))

    no_expect = dict(good)
    no_expect.pop("expect_mm3")
    try:
        S.check_plan(no_expect, EMPTY_TREE)
        check("build without expect_mm3 refused", False)
    except S.ScriptRefusal as exc:
        check("build without expect_mm3 refused", "expect_mm3" in str(exc), exc)

    bad_box = dict(good, expect_bbox_mm=[0, 0, 0])
    try:
        S.check_plan(bad_box, EMPTY_TREE)
        check("a 3-number bbox refused", False)
    except S.ScriptRefusal:
        check("a 3-number bbox refused", True)

    inverted = dict(good, expect_bbox_mm=[30, 0, 0, -10, 10, 10])
    try:
        S.check_plan(inverted, EMPTY_TREE)
        check("an inverted bbox refused", False)
    except S.ScriptRefusal:
        check("an inverted bbox refused", True)

    multi = dict(good, single_solid=False)
    check("single_solid=false reaches the gate",
          S.check_plan(multi, EMPTY_TREE)["gate"]["single_solid"] is False)

    gap = S.check_plan({"intent": "gap", "gap": {"wanted": "自由曲面"}},
                       EMPTY_TREE)
    check("a gap plan needs no steps and no volume", gap["intent"] == "gap")

    try:
        S.check_plan({"intent": "build", "expect_mm3": 1,
                      "requirement": "x"}, EMPTY_TREE)
        check("build with no increment refused", False)
    except S.ScriptRefusal as exc:
        check("build with no increment refused", "steps" in str(exc), exc)

    rw_plan = S.check_plan({"intent": "build", "rewrite": [box_step()],
                            "requirement": "one box",
                            "expect_mm3": 8000}, EMPTY_TREE)
    check("a rewrite plan is accepted and marked as a rewrite",
          rw_plan["changes"]["rewrote"]
          and len(rw_plan["applied"]["tree"]["script_steps"]) == 1,
          rw_plan.get("changes"))
    try:
        S.check_plan({"intent": "build", "rewrite": [box_step()],
                      "steps": [box_step()], "expect_mm3": 8000,
                      "requirement": "one box"}, EMPTY_TREE)
        check("rewrite + steps refused", False)
    except S.ScriptRefusal:
        check("rewrite + steps refused", True)

    fenced = "Sure:\n```json\n" + json.dumps(good) + "\n```\n"
    check("a fenced answer parses", S.parse_plan(fenced)["intent"] == "build")
    check("a bare answer parses",
          S.parse_plan(json.dumps(good))["intent"] == "build")
    check("a sentence + json parses",
          S.parse_plan("here you go " + json.dumps(good))["intent"] == "build")
    try:
        S.parse_plan("no json at all")
        check("a non-JSON answer refused", False)
    except S.ScriptRefusal as exc:
        check("a non-JSON answer refused", True)

    # A cut-off answer is not a non-answer (2026-12-07, run 20261207_093053:
    # C302/C020 were refused with "没有返回 JSON 对象", but their stored text is
    # a valid opening that stops mid-object).  The two need different actions:
    # retry / more budget vs. fix the prompt -- so they must not share a line.
    cut = '{"intent":"build","say":"叠一块板","steps":[{"n":2,"kind":"mcp",'
    try:
        S.parse_plan(cut)
        check("a truncated answer refused", False)
    except S.ScriptRefusal as exc:
        check("a truncated answer says it was cut off, not that it was not JSON",
              "截断了" in str(exc) and "预算" in str(exc), str(exc))
    check("a complete answer is not called truncated",
          not S.answer_was_cut_off(json.dumps(good)))
    check("prose is not called truncated",
          not S.answer_was_cut_off("这里没有 JSON，只有一句话"))
    try:
        S.parse_plan("这里没有 JSON，只有一句话")
        check("prose still gets the no-JSON wording", False)
    except S.ScriptRefusal as exc:
        check("prose still gets the no-JSON wording",
              "没有返回 JSON" in str(exc), str(exc))
    # A cut that flips direction TWICE removes nothing and does not raise
    # (2026-12-07, runs/_p154.py: 14 of 14 such calls removed no material,
    # across C017 C310 C408 C410 C414 C438 C442 C444).  Both instructions
    # are individually right, so the plan must be refused BEFORE the replay.
    def cut_call(rev, t0):
        rows = [
            '_fc = doc.FeatureManager.FeatureCut4(',
            '    True, False, %s, 0, 0, 15.0 * _M, 0.0,' % rev,
            '    False, False, False, False, 0.0, 0.0,',
            '    False, False, False, False,',
            '    False, False, False,',
            '    False, False, False,',
            '    %s, 15.0 * _M, False, False)' % t0,
        ]
        return chr(10).join(rows)

    S.check_cut_flips([{"n": 1, "kind": "com",
                        "code": cut_call("True", "0")}])
    check("a cut with ReverseDir=True and T0=0 is accepted", True)
    S.check_cut_flips([{"n": 1, "kind": "com",
                        "code": cut_call("False", "3")}])
    check("a cut with T0=3 and ReverseDir=False is accepted", True)
    try:
        S.check_cut_flips([{"n": 1, "kind": "com",
                            "code": cut_call("True", "3")}])
        check("a double-flipped cut is refused", False)
    except S.ScriptRefusal as exc:
        msg = str(exc)
        check("a double-flipped cut is refused, naming both slots",
              "ReverseDir" in msg and "T0" in msg and "16.3" in msg, msg)
    # An EXTRUSION legitimately carries 3 in its 21st slot; the guard is
    # about FeatureCut4 and must not fire here.
    extrude = chr(10).join([
        '_fe = doc.FeatureManager.FeatureExtrusion2(',
        '    True, False, False, 0, 0, 10.0 * _M, 0.0,',
        '    False, False, False, False, 0.0, 0.0,',
        '    False, False, False, False,',
        '    True, True, True,',
        '    3, 75.0 * _M, False)',
    ])
    S.check_cut_flips([{"n": 1, "kind": "com", "code": extrude}])
    check("an extrusion with T0=3 is not touched by the cut guard", True)

    # Requirement fallback (2026-11-16): a build answer that omits the
    # requirement line no longer hard-refuses when the caller hands the
    # user's sentence to check_plan; the sentence takes its place and the
    # card marks it as a substitute.  Without the sentence it refuses.
    no_req = dict(good)
    no_req.pop("requirement")
    fb = S.check_plan(no_req, EMPTY_TREE, sentence="建一个 40x20x10 的方块")
    check("a missing requirement falls back to the user's sentence",
          fb.get("requirement") == "建一个 40x20x10 的方块",
          fb.get("requirement"))
    check("...and the card marks it as a substitute",
          any("代替" in x for x in (fb.get("inferred") or [])),
          fb.get("inferred"))
    try:
        S.check_plan(dict(no_req), EMPTY_TREE)
        check("without the sentence it still refuses", False)
    except S.ScriptRefusal as exc:
        check("without the sentence it still refuses",
              "requirement" in str(exc), exc)


# ---------------------------------------------------------------------------
# 6. plan_script_turn with a fake chat
# ---------------------------------------------------------------------------
async def test_station():
    asked = []

    async def chat(cfg, messages, tools):
        asked.append(messages)
        return {"message": {"content": json.dumps(
            {"intent": "build", "steps": [box_step()], "expect_mm3": 8000.0,
             "requirement": "40x20x10 block"})},
            "usage": {"total_tokens": 10}}

    plan = await S.plan_script_turn({}, "建个方块", {"tree": EMPTY_TREE},
                                    chat=chat)
    check("the station returns a verdict tree with steps",
          plan["intent"] == "build"
          and len(plan["verdict"]["tree"]["script_steps"]) == 1, plan.get("intent"))
    check("the station passes the gate through",
          plan["verdict"]["gate"]["expect_mm3"] == 8000.0)
    check("the prompt carries the manual",
          "脚本模式手册" in asked[0][0]["content"])
    check("the prompt carries the measured facts",
          "SW-015" in asked[0][0]["content"])
    check("the prompt carries a measured sample",
          "SC-001" in asked[0][0]["content"], asked[0][0]["content"][-800:])
    check("the prompt carries the user sentence",
          "建个方块" in asked[0][1]["content"])

    # one retry: a syntactically broken first answer is re-asked, not failed
    calls = {"n": 0}

    async def flaky(cfg, messages, tools):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"message": {"content": json.dumps(
                {"intent": "build", "steps": [box_step()]})}}   # no expect_mm3
        return {"message": {"content": json.dumps(
            {"intent": "build", "steps": [box_step()], "expect_mm3": 8000.0,
             "requirement": "40x20x10 block"})}}

    plan = await S.plan_script_turn({}, "建个方块", {"tree": EMPTY_TREE},
                                    chat=flaky)
    check("a structural failure is retried once", calls["n"] == 2
          and plan["intent"] == "build", calls)
    # The plan carries its own stopwatch and prompt record: the runner copies
    # them into session.json ``turns[].timing`` and ``replay.json``, which is
    # how "slow because the model was asked twice" is told from "big prompt".
    check("the plan says how many model calls it took",
          plan.get("attempts") == 2, plan.get("attempts"))
    check("the plan records the injected prompt size",
          isinstance(plan.get("prompt"), dict)
          and plan["prompt"].get("chars_total", 0) > 0, plan.get("prompt"))
    check("the plan records its own planning seconds",
          isinstance(plan.get("t_plan_s"), (int, float))
          and plan["t_plan_s"] >= 0.0, plan.get("t_plan_s"))

    async def always_bad(cfg, messages, tools):
        return {"message": {"content": "not json"}}

    plan = await S.plan_script_turn({}, "x", {"tree": EMPTY_TREE},
                                    chat=always_bad)
    check("two bad answers become a refusal, not a third call",
          plan["intent"] == "refused" and plan.get("problems"), plan)

    # the annotation path: extra_note reaches the user message
    asked.clear()

    async def chat2(cfg, messages, tools):
        asked.append(messages)
        return {"message": {"content": json.dumps(
            {"intent": "build", "steps": [box_step()], "expect_mm3": 8000.0})}}

    await S.plan_script_turn({}, "建个方块", {"tree": EMPTY_TREE}, chat=chat2,
                             extra_note="改成 3 个，间距 40",
                             note_kind="user")
    check("the user's annotation reaches the prompt",
          "改成 3 个，间距 40" in asked[0][1]["content"]
          and "只按批注修改" in asked[0][1]["content"], asked[0][1]["content"])


# ---------------------------------------------------------------------------
# 6b. annotation reconciliation -- the bug where a 45 degree annotation still
#     produced a 90 degree plan
# ---------------------------------------------------------------------------
def test_annotation_reconcile():
    check("numbers are extracted from an annotation",
          S.annotation_numbers("绕 xoy 面逆时针旋转 45 度") == [45.0],
          S.annotation_numbers("绕 xoy 面逆时针旋转 45 度"))
    check("several numbers, deduplicated, keep their order",
          S.annotation_numbers("改成 3 个，间距 40 mm，直径 φ12") == [3.0, 40.0, 12.0],
          S.annotation_numbers("改成 3 个，间距 40 mm，直径 φ12"))

    stale = {"intent": "build", "requirement": "边长 20 的方块绕原点逆时针旋转 90 度",
             "steps": [box_step()]}
    check("an annotation the plan ignores is caught",
          S.check_annotation("改成绕着 xoy 面逆时针旋转 45 度", stale) == [45.0],
          S.check_annotation("改成绕着 xoy 面逆时针旋转 45 度", stale))

    fresh = {"intent": "build",
             "requirement": "边长 20 的方块绕原点逆时针旋转 45 度",
             "steps": [{"kind": "com", "label": "rot",
                        "code": "ang = 45 * math.pi / 180.0"}]}
    check("a faithful plan passes", S.check_annotation(
        "改成绕着 xoy 面逆时针旋转 45 度", fresh) == [])

    numeric = {"intent": "build", "steps": [box_step()],
               "edit_step": {"n": 1, "label": "3 个间距 40"}}
    check("a number inside the step args counts",
          S.check_annotation("改成 3 个，间距 40", numeric) == [],
          S.check_annotation("改成 3 个，间距 40", numeric))
    check("45 and 45.0 are the same number",
          S.check_annotation("45", {"requirement": "45.0 度"}) == [])
    check("90 does not satisfy 45",
          S.check_annotation("45", {"requirement": "90 度"}) == [45.0])
    check("an annotation with no numbers needs no reconciliation",
          S.check_annotation("再高一点", {"requirement": "100"}) == [])

    # the station: a first answer that ignores the annotation is re-asked
    answers = [
        json.dumps({"intent": "build", "steps": [box_step()],
                    "expect_mm3": 8000.0, "requirement": "rotated 90 degrees"}),
        json.dumps({"intent": "build", "steps": [box_step()],
                    "expect_mm3": 8000.0, "requirement": "rotated 45 degrees"}),
    ]
    seen = {"n": 0}

    async def chat(cfg, messages, tools):
        idx = min(seen["n"], len(answers) - 1)
        seen["n"] += 1
        return {"message": {"content": answers[idx]}}

    plan = asyncio.run(S.plan_script_turn(
        {}, "建个方块", {"tree": EMPTY_TREE}, chat=chat,
        extra_note="改成逆时针 45 度", note_kind="user"))
    check("an annotation the first answer ignored is re-asked once",
          seen["n"] == 2 and plan["intent"] == "build"
          and "45" in (plan.get("requirement") or ""), (seen, plan.get("intent")))

    seen["n"] = 0
    plan = asyncio.run(S.plan_script_turn(
        {}, "建个方块", {"tree": EMPTY_TREE},
        chat=lambda c, m, t: _stale(c, m, t, seen), extra_note="改成 45 度",
        note_kind="user"))
    check("two stale answers become a refusal that names the number",
          plan["intent"] == "refused"
          and any("45" in p for p in (plan.get("problems") or [])),
          plan.get("problems"))

    # The re-ask must stay ABOUT THE ANNOTATION.  Measured 2026-11-11: the
    # retry used to carry only the refusal, so the second answer re-planned
    # the ORIGINAL sentence and dropped the person's note entirely.
    prompts = []

    async def capture(cfg, messages, tools):
        prompts.append(messages[1]["content"])
        idx = min(seen["n"], len(answers) - 1)
        seen["n"] += 1
        return {"message": {"content": answers[idx]}}

    seen["n"] = 0
    asyncio.run(S.plan_script_turn(
        {}, "建个方块", {"tree": EMPTY_TREE}, chat=capture,
        extra_note="改成逆时针 45 度", note_kind="user"))
    check("the retry prompt still carries the annotation and its reason",
          len(prompts) == 2
          and "改成逆时针 45 度" in prompts[1]
          and "被拒绝" in prompts[1], [p[-200:] for p in prompts])
    shown = S.check_plan({"intent": "build", "steps": [box_step()],
                          "expect_mm3": 8000.0,
                          "requirement": "rot 45"}, EMPTY_TREE)
    shown["verdict"] = {"tree": S.apply_steps(EMPTY_TREE,
                                              steps=[box_step()])["tree"],
                        "gate": shown["gate"], "changes": shown["changes"]}
    check("the annotation is on the card next to the requirement",
          "你的批注" in S.card_markdown(
              dict(shown, annotation="改成 45 度"))
          and "需求" in S.card_markdown(
              dict(shown, annotation="改成 45 度")))


async def _stale(cfg, messages, tools, seen):
    seen["n"] = seen.get("n", 0) + 1
    return {"message": {"content": json.dumps(
        {"intent": "build", "steps": [box_step()], "expect_mm3": 8000.0,
         "requirement": "rotated 90 degrees"})}}


# ---------------------------------------------------------------------------
# 7. cards
# ---------------------------------------------------------------------------
def test_cards():
    plan = S.check_plan({"intent": "build", "steps": [box_step()],
                         "expect_mm3": 8000.0,
                         "requirement": "40x20x10 block",
                         "expect_bbox_mm": [-10, -10, 0, 30, 10, 10],
                         "inferred": ["尺寸按用户给的"]}, EMPTY_TREE)
    plan["verdict"] = {"tree": S.apply_steps(EMPTY_TREE, steps=[box_step()])["tree"],
                       "gate": plan["gate"], "changes": plan["changes"]}
    card = S.card_markdown(plan)
    check("the card lists the step", "1. [MCP] box" in card, card[:400])
    check("the card shows the tool calls",
          "draw_rectangle" in card and "\"x1\": -10" in card, card[:600])
    check("the card shows the volume gate", "体积闸门" in card and "8000" in card)
    check("the card shows the bbox gate", "包围盒闸门" in card)
    check("the card says what changed", "新增第 1 步" in card, card[:400])

    plan2 = S.check_plan({"intent": "build", "steps": [box_step()],
                          "expect_mm3": 12000.0,
                          "requirement": "40x20x10 block"}, EMPTY_TREE)
    plan2["verdict"] = {"tree": plan["verdict"]["tree"], "gate": plan2["gate"],
                        "changes": {"added": [], "replaced": 1, "dropped": False,
                                    "before": 2, "after": 2}}
    check("a replace-only change is stated on the card",
          "替换第 1 步" in S.card_markdown(plan2))

    com = S.check_plan({"intent": "build",
                        "steps": [{"kind": "com", "label": "c",
                                   "code": "x = 1\ny = 2"}],
                        "expect_mm3": 1.0,
                        "requirement": "com probe"}, EMPTY_TREE)
    com["verdict"] = {"tree": S.apply_steps(
        EMPTY_TREE, steps=[{"kind": "com", "label": "c", "code": "x = 1\ny = 2"}]
    )["tree"], "gate": com["gate"], "changes": com["changes"]}
    card = S.card_markdown(com)
    check("the card shows com code in a fence", "```python" in card and "x = 1" in card)


# ---------------------------------------------------------------------------
# 8. failure archive + abaqus_ready
# ---------------------------------------------------------------------------
def test_archive():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "f.jsonl")
        ok = S.record_failure("建个方块", [box_step()], "step 1 failed",
                              measured={"bodies": 2, "volume_mm3": 8000.0},
                              expect_mm3=8000.0, evidence_dir=tmp, path=path)
        check("a failure is archived", ok and os.path.isfile(path))
        row = json.loads(open(path, encoding="utf-8").read().splitlines()[0])
        check("the archive row carries the error and the measurement",
              row["error"] == "step 1 failed"
              and row["measured"]["bodies"] == 2 and row["expect_mm3"] == 8000.0,
              row)
        # the prompt reads it back
        old = S.FAILURES
        S.FAILURES = path
        try:
            block = S._failures_block()
        finally:
            S.FAILURES = old
        check("the prompt reads the archive back",
              "step 1 failed" in block and "建个方块" in block, block)

    check("abaqus_ready needs exactly one body",
          S.abaqus_ready({"bodies": 1}) and not S.abaqus_ready({"bodies": 2})
          and not S.abaqus_ready({}))


# ---------------------------------------------------------------------------
# 9. the old tree still works through the same seam
# ---------------------------------------------------------------------------
def test_compat():
    legacy = {"name": "l", "features": [
        {"op": "extrude", "shape": "rect", "plane": "front", "w": 100,
         "h": 80, "depth": 40, "x": 50, "y": 40, "as": "body"}], "expect": {}}
    check("a legacy tree has no script steps", S.steps_of(legacy) == [])
    r = S.apply_steps(legacy, steps=[box_step()])
    check("a script increment on a legacy tree keeps its features",
          r["tree"]["features"] == legacy["features"])


def test_empty_table():
    """Deleting the last step is legal: an empty table is a result, not a bug.

    The old refusal path: drop_last emptied the table, sw_rebuild fell through
    to the primitives trunk, cad_features.emit refused an empty feature list,
    and even a passing replay would have failed check_gate on bodies=0.
    """
    one = S.apply_steps(EMPTY_TREE, steps=[box_step()])
    assert one["tree"]["script_steps"], one
    plan = S.check_plan({"intent": "build", "drop_last": True,
                         "requirement": "删掉最后一步，清空这个零件"},
                        one["tree"])
    check("drop_last on a one-step table is accepted",
          plan["gate"]["mode"] == "empty" and plan["gate"]["allow_empty"],
          plan.get("gate"))
    # card_markdown reads the applied tree from "verdict" (plan_script_turn
    # moves "applied" there), so build the shown plan the same way.
    shown = dict(plan)
    applied = shown.pop("applied")
    shown["verdict"] = {"status": "ok", "tree": applied["tree"],
                        "gate": shown.get("gate") or {},
                        "inferred": [], "changes": applied["changes"]}
    card = S.card_markdown(shown)
    check("the card says the part will be emptied", "空零件" in card, card)
    check("the card does not print a volume gate for an empty result",
          "体积闸门：精确" not in card, card)
    try:
        S.check_plan({"intent": "build", "drop_last": True,
                      "requirement": "清空", "expect_mm3": 5000}, one["tree"])
        check("an empty result cannot carry a volume gate", False)
    except S.ScriptRefusal as exc:
        check("an empty result cannot carry a volume gate",
              "expect_mm3" in str(exc), exc)

    g = S.check_plan({"intent": "build", "drop_last": True,
                      "requirement": "清空", "expect_mm3": 0}, one["tree"])
    check("expect_mm3=0 is accepted for an empty result",
          g["gate"]["mode"] == "empty")

    import sw_session as SS
    v = SS.check_gate({"bodies": 0, "volume_mm3": 0.0},
                      {"mode": "empty", "allow_empty": True})
    check("an empty gate passes with a warning",
          v["ok"] and v["warnings"], v)
    v2 = SS.check_gate({"bodies": 0, "volume_mm3": 0.0},
                       {"mode": "point", "expect_mm3": 100.0, "tol_pct": 0.5})
    check("a point gate still refuses an empty part", not v2["ok"], v2)


def test_import_step():
    """import_step (2026-11-12): 导入 + 量测 only, its own tree + gate."""
    from pathlib import Path
    f = Path(tempfile.mktemp(suffix=".step"))
    f.write_text("ISO-10303-21;\n", encoding="utf-8")
    try:
        plan = S.check_plan({"intent": "new_session",
                             "file": {"path": str(f)},
                             "say": "导入这个 STEP"},
                            EMPTY_TREE)
        check("an import plan carries file.mode=import_step",
              (plan.get("file") or {}).get("mode") == "import_step",
              plan.get("file"))
        check("...and the gate is import_baseline",
              plan.get("gate", {}).get("mode") == "import_baseline",
              plan.get("gate"))
        check("...with a fresh import tree carrying import_from",
              (plan["applied"]["tree"].get("import_from") == str(f)
               and plan["applied"]["tree"].get("script_steps") == []
               and plan["applied"]["tree"].get("mode") == "script"),
              plan["applied"]["tree"])

        # build intent with an import path is routed the same way
        plan2 = S.check_plan({"intent": "build",
                              "file": {"path": str(f)},
                              "requirement": "导入并作为新任务"},
                             EMPTY_TREE)
        check("a build-intent import is accepted and gets the same gate",
              (plan2.get("file") or {}).get("mode") == "import_step"
              and plan2.get("gate", {}).get("mode") == "import_baseline",
              (plan2.get("file"), plan2.get("gate")))

        # the hard refusals: a combined import+edit, a missing file, a bad ext
        try:
            S.check_plan({"intent": "new_session", "file": {"path": str(f)},
                          "steps": [box_step()]}, EMPTY_TREE)
            check("an import turn cannot carry its own steps", False)
        except S.ScriptRefusal as exc:
            check("an import turn cannot carry its own steps",
                  "导入句" in str(exc), exc)
        try:
            S.check_plan({"intent": "new_session",
                         "file": {"path": "D:/no/such.part.step"},
                         "say": "x"}, EMPTY_TREE)
            check("a missing import file is refused offline", False)
        except S.ScriptRefusal as exc:
            check("a missing import file is refused offline",
                  "不存在" in str(exc), exc)
        txt = f.with_suffix(".txt")
        try:
            txt.write_text("not a part", encoding="utf-8")
            S.check_plan({"intent": "new_session",
                          "file": {"path": str(txt)},
                          "say": "x"}, EMPTY_TREE)
            check("an import with a bad extension is refused offline", False)
        except S.ScriptRefusal as exc:
            check("an import with a bad extension is refused offline",
                  "扩展名" in str(exc) or ".step" in str(exc), exc)
        finally:
            txt.unlink(missing_ok=True)

        # a plain new_session is untouched by the import logic
        plan3 = S.check_plan({"intent": "new_session", "say": "新建一个方块",
                              "steps": [box_step()],
                              "expect_mm3": 8000.0,
                              "requirement": "新建一个 40x20x10 的方块"},
                             EMPTY_TREE)
        check("a plain new_session still gets file.mode=new_session",
              (plan3.get("file") or {}).get("mode") == "new_session",
              plan3.get("file"))
    finally:
        f.unlink(missing_ok=True)

    import sw_session as SS
    v = SS.check_gate({"bodies": 1, "volume_mm3": 999999.0},
                      {"mode": "import_baseline"})
    check("the import baseline gate accepts whatever the file measures",
          v["ok"], v)
    v2 = SS.check_gate({"bodies": 3, "volume_mm3": 999999.0},
                       {"mode": "import_baseline"})
    check("...but the single-solid red line still applies to an import",
          not v2["ok"], v2)


def test_retrieval():
    """The retrieval cut: what a continuing turn actually gets injected.

    Measured before the cut on the real group-H session (turn 7, 15 steps):
    78 576 chars total, samples 36 610 of it (46.6%) -- three samples of which
    SC-006 alone was 22k of COM the model had itself written two turns earlier.
    The cut is deliberately conservative: the core sections of the manual are
    ALWAYS in, any re-ask carries the whole manual, and turn 1 carries
    everything.  What it saves is the recipes for families this part is not.
    """
    # A tree that is already a thin-wall tube: labels carry the family words.
    tube_tree = {"name": "t", "mode": "script", "features": [], "expect": {},
                 "script_steps": [
                     {"n": 1, "kind": "com", "label": "薄壁筒 Ø1000×500，两个同心圆一次拉伸",
                      "code": "_R_OUT = 500.0\n"},
                     {"n": 2, "kind": "com", "label": "端板翻边 + 18 个螺栓孔（分布圆 φ970）",
                      "code": "_BOLT_R = 485.0\n"}]}
    sentence = "给圆筒外表面加一根轴向加强筋，截面 8x20"

    before_s = len(S._samples_block(sentence, tree=None))
    after_s = len(S._samples_block(sentence, tree=tube_tree))
    compact = S._INJECTED.get("samples_compact") or []
    check("a same-family sample is not re-injected in full",
          after_s < before_s and compact, (before_s, after_s, compact))
    check("the compact form still declares its constants",
          "_BOLT_R" in S._samples_block(sentence, tree=tube_tree)
          or "_R_OUT" in S._samples_block(sentence, tree=tube_tree),
          S._samples_block(sentence, tree=tube_tree)[:400])

    # Manual sections: §9 (tube) is a hit for this sentence, §10 (cone) is not.
    full = S._manual_block(sentence, tube_tree, full=True)
    core = S._manual_block(sentence, tube_tree, full=False)
    secs = S._INJECTED.get("manual_sections")
    check("the cone chapter is not injected for a tube part",
          "10" not in secs, secs)
    check("the tube chapter is injected for a tube part",
          "9" in secs, secs)
    check("every core section is always injected",
          set(S.MANUAL_CORE) <= set(secs), (set(S.MANUAL_CORE) - set(secs)))
    # Section 16 (2026-11-23 night): the three general recipes -- the offset
    # parameter table, the Cut4 arity, the cut direction -- used to live inside
    # section 9 and were therefore injected only for TUBE sentences.  Measured
    # over the case library (runs/_manual_retrieval_audit2.py): 99 of the 100
    # continuing turns that needed one of them did not get it.  Core now.
    check("§16 (offset/cut rules) is core, not tube-gated",
          "16" in S.MANUAL_CORE, S.MANUAL_CORE)
    _plate = "在四根立筋顶上盖一块 400×300×15 的顶板，顶板底面 z=75"
    # a NEUTRAL tree: with the tube tree above, §9 comes in legitimately from
    # the step LABELS (薄壁筒 / 翻边 / 螺栓孔), which would hide what is being
    # tested here.
    _plain_tree = {"name": "t", "mode": "script", "features": [], "expect": {},
                   "script_steps": [{"n": 1, "kind": "com",
                                     "label": "底板 400x300x15",
                                     "code": "_R = 10.0\n"}]}
    S._manual_block(_plate, _plain_tree, full=False)
    _secs_plate = S._INJECTED.get("manual_sections") or []
    check("a NON-tube sentence that places a plate at z=75 gets §16",
          "16" in _secs_plate and "9" not in _secs_plate, _secs_plate)
    check("the retrieval cut actually shrinks the manual", len(core) < len(full),
          (len(core), len(full)))

    # Turn 1 has no table, so nothing can be inferred: full manual, no compact
    # samples.  This is the turn that needs the recipes most.
    m1 = S.build_messages(sentence, {"tree": EMPTY_TREE}, None)
    inj1 = dict(S._INJECTED)
    check("turn 1 gets the whole manual",
          inj1.get("manual_sections") == "all", inj1)
    check("turn 1 gets the full sample, not the compact one",
          not inj1.get("samples_compact"), inj1)

    # Any re-ask is the safety net: refusal OR the person's annotation.
    S.build_messages(sentence, {"tree": tube_tree}, extra_note="结构不合法",
                     note_kind="system")
    check("a structural re-ask carries the whole manual",
          S._INJECTED.get("manual_sections") == "all", S._INJECTED)
    S.build_messages(sentence, {"tree": tube_tree}, extra_note="改成 3 根",
                     note_kind="user")
    check("an annotation re-ask carries the whole manual",
          S._INJECTED.get("manual_sections") == "all", S._INJECTED)

    # The record: what was injected is on the module and headed for
    # replay.json's tree.prompt, so a slow turn can be explained later.
    # Read the snapshot taken right after THAT call -- building the prompt for
    # the re-ask above overwrote the module dict, which is the whole reason
    # the caller has to read it immediately.
    check("the injected size is recorded",
          inj1.get("chars_total") == len(m1[0]["content"]) + len(m1[1]["content"]),
          inj1)

    # The FACT block must reach a CHINESE sentence.  Measured 2026-11-23
    # (runs/_facts_chinese.py): facts.search() split on whitespace and kept
    # tokens longer than 2 chars, so a Chinese sentence became 3-6 giant
    # tokens ("在顶板上沿", "方向等距挖") that matched nothing.  185 of the 222
    # case sentences (83%) retrieved ZERO facts -- SW-033 ("FeatureCut4 needs
    # 27 arguments") was on disk and never reached the C004 turn that died on
    # exactly that.  After the n-gram tokenizer: 8 of 222 (4%), and those 8
    # are the "build a plain plate" sentences with no trap to report.
    import facts as F
    s7 = ("在顶板上沿 X 方向等距挖 8 个 φ16 通孔，x 从 -150 到 150，"
          "从 z=90 往回切 15mm")
    got = [h["id"] for h in F.search(s7, areas_=("solidworks",), limit=50)]
    check("a Chinese cut sentence now retrieves the FeatureCut4 arity fact",
          "SW-033" in got, got[:8])
    check("a plain sentence does not get carpet-bombed with facts",
          len(F.search("建个立方体", limit=8)) <= 8,
          len(F.search("建个立方体", limit=8)))

    # The plane rule must be UNCONDITIONAL (2026-12-07).  Measured with
    # runs/_p143.py: SW-054 reached 6 of 102 corpus sentences through
    # facts.search and 0 of the 11 that came out on the wrong axis -- the
    # sentences say 轴线, the fact says 轴向.  It is now in ALWAYS_FACTS, and
    # this pins that the prompt of a bare cylinder actually carries it.
    S.build_messages("做一根 φ60×100 的实心圆柱，轴线沿 Z，底面在 z=0",
                     {"tree": EMPTY_TREE}, None)
    _sys = "".join(str(m.get("content")) for m in S.build_messages(
        "做一根 φ60×100 的实心圆柱，轴线沿 Z，底面在 z=0",
        {"tree": EMPTY_TREE}, None))
    check("the plane-normal fact reaches a bare cylinder sentence",
          "SW-054" in S.ALWAYS_FACTS and "SW-054" in _sys,
          {"always": S.ALWAYS_FACTS, "in_prompt": "SW-054" in _sys})
    check("...and it says which plane to use for an extrusion",
          "前视基准面" in _from_fact(_sys, "SW-054"), _from_fact(_sys, "SW-054"))

    # A big recipe must match on a real word, not on one character.  Measured
    # 2026-11-12: "大端套筒外径70mm" hits SC-006's tag 筒 (inside 套筒) and that
    # one hit pulled a 22 113-char shell recipe into a 53 214-char prompt -- the
    # size that timed out in runs/llm_latency.json; the arm turn then timed out
    # at 300 s, 400 s and 500 s while every other case answered in 5-90 s.
    arm = ("建一个汽车悬架下控制臂（A型臂）结构，"
           "大端套筒外径70mm、内径50mm、长90mm")
    S.build_messages(arm, {"tree": EMPTY_TREE}, None)
    inj_arm = dict(S._INJECTED)
    check("a one-character tag does not drag a 20k recipe in",
          "SC-006" not in (inj_arm.get("samples") or []), inj_arm)
    # The real invariant, not a magic total (2026-11-23 night).
    #
    # The 53k blow-up was SAMPLE injection: SC-006's 22k COM body came in on one
    # hit.  The manual, by contrast, is hand-written and reviewed -- growing it
    # on purpose (rule 4b(7), then §16) is not a regression, and a total-size
    # bound turns every deliberate addition into a failing test (it already
    # tripped twice: 39 900 -> 40 035 -> 42 194).
    #
    # So bound the part that is NOT the manual: SYSTEM_HEAD + state + facts +
    # whichever samples were picked.  That is ~11k today; a 22k recipe body
    # pushes it past 30k and trips here.
    _manual_chars = inj_arm.get("manual_chars") or 0
    _other = inj_arm.get("chars_total", 0) - _manual_chars
    check("...and the non-manual part of the arm prompt stays under 16k",
          _other < 16000, {"total": inj_arm.get("chars_total"),
                           "manual": _manual_chars, "other": _other})
    check("...and the shell recipe's BODY is not in the prompt",
          "CreateShell" not in "".join(str(m.get("content")) for m in
                                        S.build_messages(arm, {"tree": EMPTY_TREE},
                                                         None)),
          "a recipe body leaked")
    # The same sample must still be retrieved when the sentence really is about
    # a thin-wall tube: the rule guards size, not the sample.
    S.build_messages("建一个直径 1000mm、高度 500mm 的圆柱，蒙皮厚度 2.5mm",
                     {"tree": EMPTY_TREE}, None)
    check("a genuine tube sentence still gets the tube recipe",
          "SC-006" in (S._INJECTED.get("samples") or []), S._INJECTED)
    # And a small recipe is still allowed to match on one character: dropping
    # those would cost hints for no characters saved.
    S.build_messages("在顶板上打一个孔", {"tree": EMPTY_TREE}, None)
    check("a small recipe still matches on a single tag",
          bool(S._INJECTED.get("samples")), S._INJECTED)

    # The one-char tag 轴 matches 轴线, so SC-012 (a REVOLVE sketched on Top)
    # rides into every axis-pinned cylinder prompt -- measured 2026-12-07,
    # 40 of 63 turn-1 sentences get a sample on one-character tags only.  That
    # is tolerable ONLY if the recipe says out loud that Top is right because
    # it revolves.  Upstream fix is the note; this pins it.
    cyl = "做一根 φ60×100 的实心圆柱，轴线沿 Z，底面在 z=0"
    S.build_messages(cyl, {"tree": EMPTY_TREE}, None)
    _inj = dict(S._INJECTED)
    _block = S._samples_block(cyl, tree=None)
    check("the revolve recipe still rides in on 轴",
          "SC-012" in (_inj.get("samples") or []), _inj.get("samples"))
    check("...and its note warns that Top is for a REVOLVE, not an extrusion",
          "回转" in _block and "拉伸" in _block and "前视基准面" in _block,
          _block[:400])


def _from_fact(prompt, fid):
    """The lines of ``prompt`` that belong to fact ``fid`` (id + its '改用' line)."""
    out = []
    keep = False
    for line in prompt.splitlines():
        if line.strip().startswith("- %s:" % fid):
            keep = True
            out.append(line)
            continue
        if keep and line.strip().startswith("改用："):
            out.append(line)
            keep = False
        elif line.strip().startswith("- "):
            keep = False
    return "\n".join(out)


def test_formula_expectations():
    """expect_mm3 may be an '=expression' (2026-11-18).

    Measured: 4 of 30 planning answers had the arithmetic wrong while the
    geometry was right, so the model's own gate refused a correct part.  A
    formula is checkable by reading, is stable across runs, and is evaluated by
    the repo's one sandboxed evaluator (recipes.evaluate).
    """
    for bad in (float("nan"), float("inf"), -float("inf"), True):
        num, expr, problems = S.plan_volume(bad)
        check("non-finite/invalid plan volume rejected: %r" % bad, num is None and bool(problems))
    num, expr, problems = S.plan_volume(8000)
    check("a plain number is still accepted", num == 8000.0 and not problems,
          (num, problems))

    num, expr, problems = S.plan_volume("=100*100*10 - 4*pi*4**2*10")
    check("an '=formula' is evaluated", abs(num - 97989.3807) < 1e-3, num)
    check("...and the formula is kept for the card",
          expr == "100*100*10 - 4*pi*4**2*10", expr)

    num, expr, problems = S.plan_volume("=pi*12**2*40 + pi*18**2*50")
    check("a stepped shaft formula lands on the analytic volume",
          abs(num - (math.pi * 144 * 40 + math.pi * 324 * 50)) < 1e-6, num)

    _, _, problems = S.plan_volume("=__import__('os').system('echo hi')")
    check("a formula that imports anything is REFUSED", bool(problems),
          problems)
    _, _, problems = S.plan_volume("=open('x')")
    check("a formula that calls a non-whitelisted name is REFUSED",
          bool(problems), problems)
    _, _, problems = S.plan_volume("=")
    check("a bare '=' is REFUSED with a reason", bool(problems), problems)
    _, _, problems = S.plan_volume("abc")
    check("a non-numeric string is REFUSED", bool(problems), problems)

    # end to end through check_plan: the gate carries both number and formula
    tree = {"script_steps": [{"n": 1, "kind": "mcp", "label": "plate",
                              "calls": [["create_sketch", {"plane": "Front"}],
                                        ["draw_rectangle",
                                         {"x1": -50, "y1": -50, "x2": 50,
                                          "y2": 50, "unit": "mm"}],
                                        ["extrude_sketch",
                                         {"depth": 10, "unit": "mm"}]]}]}
    plan = {"intent": "build", "requirement": "100x100x10 平板",
            "expect_mm3": "=100*100*10", "inferred": [], "say": "",
            "steps": [{"kind": "mcp", "label": "plate",
                       "calls": [["create_sketch", {"plane": "Front"}],
                                 ["draw_rectangle",
                                  {"x1": -50, "y1": -50, "x2": 50, "y2": 50,
                                   "unit": "mm"}],
                                 ["extrude_sketch",
                                  {"depth": 10, "unit": "mm"}]]}],
            "edit_step": None, "drop_last": False}
    out = S.check_plan(plan, {"script_steps": []}, sentence="建一块平板")
    gate = out.get("gate") or {}
    check("check_plan puts the evaluated number on the gate",
          abs(float(gate.get("expect_mm3") or 0) - 100000.0) < 1e-6, gate)
    check("check_plan keeps the formula for the card",
          gate.get("expect_expr") == "100*100*10", gate)

    bad = dict(plan, expect_mm3="=1/0")
    refused = None
    try:
        S.check_plan(bad, {"script_steps": []}, sentence="建一块平板")
    except S.ScriptRefusal as exc:
        refused = str(exc)
    check("a formula that divides by zero becomes a REFUSAL, not a crash",
          bool(refused) and "公式" in refused, refused)


def _unused_tree_marker():
    return None


def test_plausible_volume():
    """A formula can be readable and still describe an impossible solid.

    Measured 2026-11-18 (three-pass baseline): four of the five stable failures
    were the model's own expectation being wrong while the part was right.  The
    bound checked here is exact -- a solid never exceeds its own bounding box --
    so a refusal is never a false accusation.
    """
    box = [-10, -10, 0, 30, 10, 10]          # 40 x 20 x 10 = 8000 mm3
    check("a volume inside its own bbox is plausible",
          S.check_plausible(8000, box) == [])
    check("a volume equal to the bbox is plausible (a solid block fills it)",
          S.check_plausible(8000.0, box) == [])

    # C001: the model added the second block without subtracting the overlap
    problems = S.check_plausible(24000, box)
    check("C001's forgotten overlap is REFUSED", bool(problems), problems)
    check("...and the refusal names the bbox number",
          any("8000" in p for p in problems), problems)

    # C014: the bbox written for a body centred on the origin
    problems = S.check_plausible(24000, [-21, -21, 0, 21, 21, 10])
    check("a bbox that is too small for the volume is REFUSED",
          bool(problems), problems)

    check("no bbox means no bbox check", S.check_plausible(99999, None) == [])

    # the second rule: adding material cannot shrink the part
    problems = S.check_plausible(1000, None, prev_mm3=2000, added_only=True)
    check("an append turn that SHRINKS the part is REFUSED",
          bool(problems), problems)
    check("...but a cut turn may shrink it",
          S.check_plausible(1000, None, prev_mm3=2000, added_only=False) == [])
    check("a first turn (no previous measurement) is not judged by that rule",
          S.check_plausible(1000, None, prev_mm3=None, added_only=True) == [])

    # tiny float noise must not trip the slack
    check("a body that exactly fills its bbox does not trip the slack",
          S.check_plausible(8000.0000001, box) == [])


def test_added_material_only():
    tree = {"script_steps": [
        {"n": 1, "kind": "mcp", "label": "base",
         "calls": [["create_sketch", {"plane": "Front"}],
                   ["extrude_sketch", {"depth": 5}]]},
        {"n": 2, "kind": "mcp", "label": "hole",
         "calls": [["create_sketch_on_face", {"x": 0, "y": 0, "z": 5}],
                   ["draw_circle", {"x": 0, "y": 0, "radius": 2}],
                   ["cut_extrude", {"depth": 5, "through_all": True}]]},
        {"n": 3, "kind": "com", "label": "com cut",
         "code": "doc.FeatureManager.FeatureCut4(True)"}]}
    check("appending an extrusion is 'adding material'",
          S.added_material_only({"added": [1]}, tree) is True)
    check("appending a CUT is not",
          S.added_material_only({"added": [2]}, tree) is False)
    check("appending a COM step that cuts is not",
          S.added_material_only({"added": [3]}, tree) is False)
    check("a replace is not",
          S.added_material_only({"replaced": 1}, tree) is False)
    check("a drop is not", S.added_material_only({"dropped": True}, tree) is False)
    check("a rewrite is not",
          S.added_material_only({"rewrote": True, "added": [1]}, tree) is False)
    check("no change at all is not",
          S.added_material_only({}, tree) is False)


def test_check_plan_refuses_impossible_volume():
    """The wiring: check_plan is where the re-ask is triggered from."""
    step = {"kind": "mcp", "label": "block",
            "calls": [["create_sketch", {"plane": "Front"}],
                      ["draw_rectangle", {"x1": -10, "y1": -10, "x2": 30,
                                          "y2": 10, "unit": "mm"}],
                      ["extrude_sketch", {"depth": 10, "unit": "mm"}]]}
    base = {"intent": "build", "requirement": "40x20x10 方块",
            "inferred": [], "say": "", "steps": [step],
            "edit_step": None, "drop_last": False}

    ok = S.check_plan(dict(base, expect_mm3="=40*20*10",
                           expect_bbox_mm=[-10, -10, 0, 30, 10, 10]),
                      {"script_steps": []}, sentence="建一个方块")
    check("a self-consistent plan passes check_plan",
          (ok.get("gate") or {}).get("expect_mm3") == 8000.0, ok.get("gate"))

    refused = None
    try:
        S.check_plan(dict(base, expect_mm3="=24000",
                          expect_bbox_mm=[-10, -10, 0, 30, 10, 10]),
                     {"script_steps": []}, sentence="建一个方块")
    except S.ScriptRefusal as exc:
        refused = str(exc)
    check("a volume bigger than its own bbox is REFUSED by check_plan",
          bool(refused) and "包围盒" in refused, refused)

    # the previous-measurement rule reaches check_plan too
    refused = None
    try:
        S.check_plan(dict(base, expect_mm3="=1000"),
                     {"script_steps": []}, sentence="再加一块",
                     prev_mm3=5000.0)
    except S.ScriptRefusal as exc:
        refused = str(exc)
    check("adding material that shrinks the part is REFUSED",
          bool(refused) and "变小" in refused, refused)


def test_removes_material_only():
    """The cut-only rule: a mirror of added_material_only for the shrink gate.

    Measured 2026-11-19: C441 and C446 removed exactly 0 mm3 and SolidWorks
    reported no error, so only a measured comparison can see them.  The rule
    must stand down on every turn whose net effect is not a pure removal --
    the same positive allow-list philosophy that survived the two false
    positives in run 20261118_141506.
    """
    tree = {"script_steps": [
        {"n": 1, "kind": "mcp", "label": "base",
         "calls": [["create_sketch", {"plane": "Front"}],
                   ["extrude_sketch", {"depth": 5}]]},
        {"n": 2, "kind": "mcp", "label": "through hole",
         "calls": [["create_sketch_on_face", {"x": 0, "y": 0, "z": 5}],
                   ["draw_circle", {"x": 0, "y": 0, "radius": 2}],
                   ["cut_extrude", {"depth": 5, "through_all": True}]]},
        {"n": 3, "kind": "com", "label": "com cone cut",
         "code": "doc.FeatureManager.FeatureCut4(True)"},
        {"n": 4, "kind": "com", "label": "com fillet",
         "code": "doc.FeatureManager.FeatureFillet3(195, 0.002)"},
        {"n": 5, "kind": "com", "label": "com extrude+cut (mixed)",
         "code": "doc.FeatureManager.FeatureExtrusion2(True)" + "\n"
                 "doc.FeatureManager.FeatureCut4(True)"},
        {"n": 6, "kind": "com", "label": "com chamfer",
         "code": "doc.FeatureManager.FeatureChamfer4(True)"},
        {"n": 7, "kind": "mcp", "label": "extrude AND cut in one step",
         "calls": [["create_sketch", {"plane": "Front"}],
                   ["extrude_sketch", {"depth": 5}],
                   ["cut_extrude", {"depth": 2}]]},
        {"n": 8, "kind": "mcp", "label": "chamfer MCP",
         "calls": [["chamfer_edges", {"distance": 3, "angle": 45,
                                       "unit": "mm"}]]},
        {"n": 9, "kind": "mcp", "label": "fillet MCP",
         "calls": [["fillet_edges", {"radius": 2, "unit": "mm"}]]},
        # the countersink recipe from §9.5b / §14: a REVOLVE cut, whose IsCut
        # flag is the 4th argument and whose name contains no "Cut" at all
        {"n": 10, "kind": "com", "label": "com revolve CUT (countersink)",
         "code": "doc.FeatureManager.FeatureRevolve2(\n"
                 "    True, True, False, True,\n"
                 "    False, False, 0, 0, 6.283185307179586, 0.0,\n"
                 "    False, False, 0.0, 0.0, 0.0, 0.0, 0.0, True, True, True)"},
        {"n": 11, "kind": "com", "label": "com revolve BOSS (a cone)",
         "code": "doc.FeatureManager.FeatureRevolve2(\n"
                 "    True, True, False, False,\n"
                 "    False, False, 0, 0, 6.283185307179586, 0.0,\n"
                 "    False, False, 0.0, 0.0, 0.0, 0.0, 0.0, True, True, True)"},
        {"n": 12, "kind": "com", "label": "revolve BOSS and revolve CUT together",
         "code": "doc.FeatureManager.FeatureRevolve2(\n"
                 "    True, True, False, False, False, False, 0, 0, 6.28, 0.0,\n"
                 "    False, False, 0.0, 0.0, 0.0, 0.0, 0.0, True, True, True)\n"
                 "doc.FeatureManager.FeatureRevolve2(\n"
                 "    True, True, False, True, False, False, 0, 0, 6.28, 0.0,\n"
                 "    False, False, 0.0, 0.0, 0.0, 0.0, 0.0, True, True, True)"},
        {"n": 13, "kind": "com", "label": "cut + revolve BOSS (mixed)",
         "code": "doc.FeatureManager.FeatureCut4(True)\n"
                 "doc.FeatureManager.FeatureRevolve2(\n"
                 "    True, True, False, False, False, False, 0, 0, 6.28, 0.0,\n"
                 "    False, False, 0.0, 0.0, 0.0, 0.0, 0.0, True, True, True)"}]}

    check("appending an MCP cut is a removal turn",
          S.removes_material_only({"added": [2]}, tree) is True)
    check("appending a COM FeatureCut4 is a removal turn",
          S.removes_material_only({"added": [3]}, tree) is True)
    check("appending a COM FeatureFillet3 is a removal turn",
          S.removes_material_only({"added": [4]}, tree) is True)
    check("appending a COM FeatureChamfer4 is a removal turn",
          S.removes_material_only({"added": [6]}, tree) is True)
    check("appending MCP chamfer_edges is a removal turn",
          S.removes_material_only({"added": [8]}, tree) is True)
    check("appending MCP fillet_edges is a removal turn",
          S.removes_material_only({"added": [9]}, tree) is True)
    check("a chunk that extrudes AND cuts stands down (mixed net effect)",
          S.removes_material_only({"added": [5]}, tree) is False)
    check("an MCP step that extrudes AND cuts stands down",
          S.removes_material_only({"added": [7]}, tree) is False)
    check("an additive step is not a removal turn",
          S.removes_material_only({"added": [1]}, tree) is False)
    check("a replace is not",
          S.removes_material_only({"replaced": 1, "added": [2]}, tree) is False)
    check("a drop is not",
          S.removes_material_only({"dropped": True, "added": [2]}, tree) is False)
    check("a rewrite is not",
          S.removes_material_only({"rewrote": True, "added": [2]}, tree) is False)
    check("no change at all is not",
          S.removes_material_only({}, tree) is False)
    check("a mix of an add and a cut stands down",
          S.removes_material_only({"added": [1, 2]}, tree) is False)
    check("an unknown step kind stands down",
          S.removes_material_only({"added": [1]},
                                  {"script_steps": [
                                      {"n": 1, "kind": "mystery",
                                       "code": "x"}]}) is False)
    # --- revolve cuts (measured 2026-11-23, C305 turn 3) --------------------
    # The countersink recipe is FeatureRevolve2(IsCut=True).  Before this, the
    # rule matched only Cut/Chamfer/Fillet by name, so a revolve-cut turn stood
    # the shrink gate DOWN and a cut that removed exactly 0 mm3 came out green
    # (C305 T3: 79371.681 -> 79371.681, status "built").
    check("appending a COM revolve CUT is a removal turn",
          S.removes_material_only({"added": [10]}, tree) is True)
    check("appending a COM revolve BOSS is NOT a removal turn",
          S.removes_material_only({"added": [11]}, tree) is False)
    check("a chunk that revolves a boss AND a cut stands down (mixed)",
          S.removes_material_only({"added": [12]}, tree) is False)
    check("a Cut4 plus a revolve BOSS stands down (mixed)",
          S.removes_material_only({"added": [13]}, tree) is False)
    # the 4th argument is read from the AST, so a comment cannot flip it
    check("a commented-out IsCut=True does not make a revolve boss a cut",
          S.removes_material_only(
              {"added": [1]},
              {"script_steps": [
                  {"n": 1, "kind": "com", "label": "boss",
                   "code": "# FeatureRevolve2(True, True, False, True)\n"
                           "doc.FeatureManager.FeatureRevolve2(\n"
                           "    True, True, False, False, False, False, 0, 0,\n"
                           "    6.28, 0.0, False, False, 0.0, 0.0, 0.0, 0.0,\n"
                           "    0.0, True, True, True)"}]}) is False)
    check("unparseable code stands down instead of guessing",
          S.removes_material_only(
              {"added": [1]},
              {"script_steps": [
                  {"n": 1, "kind": "com",
                   "code": "FeatureRevolve2(True, True, False, True"}]})
          is False)


def test_cut_shrink_rules():
    """The symmetric check_plausible rule and the gate keys it produces.

    A cut-only turn whose expect_mm3 is NOT smaller than the previous measured
    volume is refused BEFORE the build (cheap), and its gate carries
    must_shrink + prev_mm3 so the measured re-check after the build catches
    the tool that travelled into air.
    """
    check("a cut-only plan whose expect is not smaller is REFUSED",
          bool(S.check_plausible(2000, None, prev_mm3=2000,
                                 removed_only=True)))
    check("...and the refusal says removing cannot grow the part",
          any("切除" in p for p in
              S.check_plausible(2000, None, prev_mm3=2000, removed_only=True)))
    check("a cut-only plan that is smaller passes",
          S.check_plausible(1500, None, prev_mm3=2000, removed_only=True) == [])
    # C410, run 20261123_123259: a phi10 blind hole 10 mm deep removes 785.4 of
    # 375000 = 0.21%, and the rule used to compare against 0.5% and accuse it.
    check("a SMALL legitimate cut (0.21%) is not accused of not shrinking",
          S.check_plausible(374214.602, None, prev_mm3=375000.0,
                            removed_only=True) == [],
          S.check_plausible(374214.602, None, prev_mm3=375000.0,
                            removed_only=True))
    check("...while a cut that removes nothing still is",
          bool(S.check_plausible(375000.0, None, prev_mm3=375000.0,
                                 removed_only=True)))
    check("the rule stands down when removed_only is False",
          S.check_plausible(5000, None, prev_mm3=2000,
                           removed_only=False) == [])
    check("the rule stands down with no previous measurement",
          S.check_plausible(5000, None, prev_mm3=None, removed_only=True) == [])

    cut_step = {"kind": "mcp", "label": "through hole",
                "calls": [["create_sketch_on_face", {"x": 0, "y": 0, "z": 5}],
                          ["draw_circle", {"x": 0, "y": 0, "radius": 2}],
                          ["cut_extrude", {"depth": 5, "through_all": True}]]}
    base = {"intent": "build", "requirement": "打一个贯穿孔",
            "inferred": [], "say": "", "steps": [cut_step],
            "edit_step": None, "drop_last": False}
    out = S.check_plan(dict(base, expect_mm3="=1607"),
                       {"script_steps": []}, sentence="打一个贯穿孔",
                       prev_mm3=2000.0)
    gate = out.get("gate") or {}
    check("a cut-only plan's gate carries must_shrink",
          gate.get("must_shrink") is True, gate)
    check("...against the plan's own previous measurement",
          gate.get("prev_mm3") == 2000.0, gate)
    check("...with the measured cut-miss epsilon",
          gate.get("cut_miss_eps") == S.CUT_MISS_EPS, gate)

    add_step = {"kind": "mcp", "label": "a block",
                "calls": [["create_sketch", {"plane": "Front"}],
                          ["extrude_sketch", {"depth": 5}]]}
    out2 = S.check_plan(dict(base, steps=[add_step], expect_mm3="=32000"),
                        {"script_steps": []}, sentence="再加一块",
                        prev_mm3=1000.0)
    gate2 = out2.get("gate") or {}
    check("an additive plan's gate does NOT carry must_shrink",
          "must_shrink" not in gate2 and "prev_mm3" not in gate2, gate2)
    # ...but it DOES carry the baseline the net-change warning needs: an
    # additive turn can still contain a cut, and its size is what C004's turn 5
    # got wrong by 60%.  The key is passive -- only check_gate reads it.
    check("an additive plan still records the baseline for the net-change note",
          gate2.get("prev_mm3_for_cut") == 1000.0, gate2)

    # an inconsistent cut-only plan is refused by check_plan itself
    refused = None
    try:
        S.check_plan(dict(base, expect_mm3="=5000"),
                     {"script_steps": []}, sentence="打一个贯穿孔",
                     prev_mm3=2000.0)
    except S.ScriptRefusal as exc:
        refused = str(exc)
    check("a cut-only plan that does not shrink is REFUSED by check_plan",
          bool(refused) and "切除" in refused, refused)


def test_added_only_false_positives():
    """Two real false positives, pinned so the rule cannot regress into them.

    Measured 2026-11-18 (run 20261118_141506): the first version of
    added_material_only used a deny-list and refused a COM cone cut (C003 T3) and
    a chamfer (C019 T2).  Both turns legitimately shrink the part; the rule then
    asked the model to satisfy an impossible demand.  It is now a positive
    allow-list, so anything it does not positively recognise stands down.
    """
    chamfer_tree = {"script_steps": [
        {"n": 1, "kind": "com", "label": "block", "code": "x = 1"},
        {"n": 2, "kind": "mcp", "label": "chamfer the four vertical edges",
         "calls": [["chamfer_edges", {"radius": 2, "unit": "mm"}]]}]}
    check("a chamfer step is NOT treated as adding material (C019 T2)",
          S.added_material_only({"added": [2]}, chamfer_tree) is False)

    com_cut_tree = {"script_steps": [
        {"n": 1, "kind": "mcp", "label": "plate",
         "calls": [["create_sketch", {"plane": "Front"}],
                   ["extrude_sketch", {"depth": 6}]]},
        {"n": 2, "kind": "com", "label": "cone sink (a COM CUT)",
         "code": "doc.FeatureManager.FeatureCut4(True)"}]}
    check("a COM step is never assumed additive (C003 T3)",
          S.added_material_only({"added": [2]}, com_cut_tree) is False)

    # a step mixing an extrude with a cut is not additive either
    mixed = {"script_steps": [
        {"n": 1, "kind": "mcp", "label": "boss then pocket",
         "calls": [["create_sketch", {"plane": "Front"}],
                   ["extrude_sketch", {"depth": 5}],
                   ["cut_extrude", {"depth": 2}]]}]}
    check("a step that extrudes AND cuts is not additive",
          S.added_material_only({"added": [1]}, mixed) is False)

    # an unrecognised tool stands down rather than guessing
    unknown = {"script_steps": [
        {"n": 1, "kind": "mcp", "label": "something new",
         "calls": [["draft_faces", {"angle": 5}]]}]}
    check("an unrecognised MCP tool stands the rule down",
          S.added_material_only({"added": [1]}, unknown) is False)

    # the case the rule EXISTS for must still be caught
    pure = {"script_steps": [
        {"n": 1, "kind": "mcp", "label": "plate",
         "calls": [["create_sketch", {"plane": "Front"}],
                   ["extrude_sketch", {"depth": 6}]]},
        {"n": 2, "kind": "mcp", "label": "a bigger plate",
         "calls": [["create_sketch", {"plane": "Front"}],
                   ["draw_rectangle", {"x1": -60, "y1": -60, "x2": 60,
                                       "y2": 60, "unit": "mm"}],
                   ["extrude_sketch", {"depth": 6}]]}]}
    check("a pure-MCP extrude append is still recognised as additive",
          S.added_material_only({"added": [2]}, pure) is True)



def test_claimed_holes():
    """The hole check's claim side: what the model's OWN cut steps assert.

    2026-11-25: a step that drew six circles and cut one is internally
    inconsistent; the gate compares the claim against the part's face and
    circular-edge growth.  The claim counts only THIS turn's added steps.
    """
    plate = {"n": 1, "kind": "mcp", "label": "plate",
             "calls": [["create_sketch", {"plane": "Front"}],
                       ["extrude_sketch", {"depth": 6}]]}
    base_tree = {"script_steps": [dict(plate)]}
    com6 = {"n": 2, "kind": "com", "label": "six holes, one sketch",
            "code": ("doc.SketchManager.CreateCircleByRadius(0.0, 0.0, 0.0, 5.0 * _M)\n"
                     "doc.SketchManager.CreateCircleByRadius(4.0, 0.0, 0.0, 5.0 * _M)\n"
                     "doc.SketchManager.CreateCircleByRadius(8.0, 0.0, 0.0, 5.0 * _M)\n"
                     "doc.SketchManager.CreateCircleByRadius(12.0, 0.0, 0.0, 5.0 * _M)\n"
                     "doc.SketchManager.CreateCircleByRadius(16.0, 0.0, 0.0, 5.0 * _M)\n"
                     "doc.SketchManager.CreateCircleByRadius(20.0, 0.0, 0.0, 5.0 * _M)\n"
                     "doc.FeatureManager.FeatureCut4(True)\n")}
    check("a COM step that draws six literal circles claims six",
          S.claimed_holes({"added": [2]},
                          {"script_steps": [dict(plate), com6]}) == 6)
    check("...but the PREVIOUS turn's steps are not part of the claim",
          S.claimed_holes({"added": [1]},
                          {"script_steps": [dict(plate), com6]}) == 0)
    # The knowledge base's 36-hole recipe (SW-046/SC-019) is a loop, not 36
    # literal calls: a `range(36)` bound now multiplies the one literal call
    # in the body.  That is the direction the 11-25 loop-bound fix goes --
    # and only one: an unparseable or variable bound still falls back to the
    # literal call count, which keeps the floor low and can never refuse a
    # correct part.
    comloop = {"n": 2, "kind": "com", "label": "loop of holes",
               "code": ("for _i in range(36):\n"
                        "    doc.SketchManager.CreateCircleByRadius(0.0, 0.0, 0.0, 1.0 * _M)\n")}
    check("a range(36) loop of one circle call claims 36",
          S.claimed_holes({"added": [2]},
                          {"script_steps": [dict(plate), comloop]}) == 36)
    comloop2 = {"n": 2, "kind": "com", "label": "two-arg range",
                "code": ("for _i in range(2, 7):\n"
                         "    doc.SketchManager.CreateCircleByRadius(0.0, 0.0, 0.0, 1.0 * _M)\n")}
    check("a range(2, 7) loop claims 5 (stop - start)",
          S.claimed_holes({"added": [2]},
                          {"script_steps": [dict(plate), comloop2]}) == 5)
    comloopvar = {"n": 2, "kind": "com", "label": "variable bound",
                   "code": ("for _i in range(_n_holes):\n"
                            "    doc.SketchManager.CreateCircleByRadius(0.0, 0.0, 0.0, 1.0 * _M)\n")}
    check("...but a variable bound stands down to the literal call count",
          S.claimed_holes({"added": [2]},
                          {"script_steps": [dict(plate), comloopvar]}) == 1)
    comnested = {"n": 2, "kind": "com", "label": "nested loops",
                 "code": ("for _r in range(2):\n"
                          "    for _k in range(3):\n"
                          "        doc.SketchManager.CreateCircleByRadius(0.0, 0.0, 0.0, 1.0 * _M)\n")}
    check("nested literal ranges multiply (2 x 3 = 6)",
          S.claimed_holes({"added": [2]},
                          {"script_steps": [dict(plate), comnested]}) == 6)
    combroken = {"n": 2, "kind": "com", "label": "unparseable",
                 "code": "for _i in range(36:\n    doc.CreateCircleByRadius(0,0,0,1)"}
    check("an unparseable snippet falls back to the regex count (1)",
          S.claimed_holes({"added": [2]},
                          {"script_steps": [dict(plate), combroken]}) == 1)
    mcp2 = {"n": 2, "kind": "mcp", "label": "two holes",
            "calls": [["create_sketch_on_face", {"x": 0, "y": 0}],
                      ["draw_circle", {"x": 0, "y": 0, "radius": 2}],
                      ["draw_circle", {"x": 10, "y": 0, "radius": 2}],
                      ["cut_extrude", {"depth": 5, "through_all": True}]]}
    check("an MCP cut step claims its circles",
          S.claimed_holes({"added": [2]},
                          {"script_steps": [dict(plate), mcp2]}) == 2)
    mix = {"n": 2, "kind": "mcp", "label": "a cut with a chamfer on it",
           "calls": [["draw_circle", {"x": 0, "y": 0, "radius": 2}],
                     ["cut_extrude", {"depth": 5}],
                     ["chamfer_edges", {"radius": 1}]]}
    check("...and claims nothing when the step mixes in a chamfer",
          S.claimed_holes({"added": [2]},
                          {"script_steps": [dict(plate), mix]}) == 0)
    # the gate side: a cut-only plan with six claimed holes carries the check
    base = {"intent": "build", "requirement": "六个孔", "inferred": [],
            "say": "", "steps": [com6], "edit_step": None,
            "drop_last": False}
    out = S.check_plan(dict(base, expect_mm3="=1000"), base_tree,
                       sentence="打六个孔", prev_mm3=2000.0,
                       prev_measured={"volume_mm3": 2000.0, "faces": 6,
                                      "circles": 0, "bodies": 1})
    g = out.get("gate") or {}
    check("the gate claims six holes and expects six new faces",
          g.get("claimed_holes") == 6 and g.get("expect_face_delta") == 6,
          {k: g.get(k) for k in ("claimed_holes", "expect_face_delta",
                                 "prev_faces", "prev_holes")})
    check("...against the predecessor's own measurement",
          g.get("prev_faces") == 6 and g.get("prev_holes") == 0, g)
    out2 = S.check_plan(dict(base, expect_mm3="=1000",
                             steps=[{"n": 2, "kind": "mcp",
                                     "label": "a pocket",
                                     "calls": [["create_sketch", {"plane": "Top"}],
                                               ["draw_rectangle", {"x1": -5,
                                                                   "y1": -5,
                                                                   "x2": 5,
                                                                   "y2": 5}],
                                               ["cut_extrude",
                                                {"depth": 2}]]}]),
                       base_tree, sentence="挖个方槽",
                       prev_mm3=2000.0, prev_measured={"faces": 6})
    g2 = out2.get("gate") or {}
    check("a circleless cut-only step claims 0 holes but still owes +1 face",
          g2.get("claimed_holes") is None and g2.get("expect_face_delta") == 1,
          {k: g2.get(k) for k in ("claimed_holes", "expect_face_delta")})


def main():
    test_normalise()
    test_formula_expectations()
    test_plausible_volume()
    test_added_material_only()
    test_added_only_false_positives()
    test_removes_material_only()
    test_cut_shrink_rules()
    test_claimed_holes()
    test_check_plan_refuses_impossible_volume()
    test_unbound_names()
    test_apply()
    test_chunk()
    asyncio.run(test_run_steps())
    test_plan_parsing()
    asyncio.run(test_station())
    test_annotation_reconcile()
    test_empty_table()
    test_import_step()
    test_cards()
    test_archive()
    test_compat()
    test_retrieval()
    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
