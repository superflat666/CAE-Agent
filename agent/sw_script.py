#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The script trunk: the model writes SolidWorks operations, we drive them.

Why this module exists
----------------------
The primitives trunk (``cad_features``) can only say ring / disc / rect /
polygon / plane.  Revolve, mirror, linear pattern and cut are simply not in
that vocabulary, and a real sentence in Chinese asks for them constantly.  So
the main trunk changed: the *model* now writes the SolidWorks operations, and
this module is the narrow, deterministic seam between its answer and the
kernel:

    plan (JSON steps)  ->  validate (ASCII, compile, allowed tools)
                       ->  apply to the step list (append / replace / drop)
                       ->  replay: MCP calls one at a time, COM steps batched
                       ->  measure  ->  gate  ->  export  (sw_rebuild owns the
                           last three; this module only produces the build)

Correctness is NOT delegated to the model.  The model must state
``expect_mm3`` for the whole part every turn; ``sw_session.check_gate`` --
the same gate the primitives trunk uses -- compares it with what SolidWorks
actually measured.  A plausible-looking wrong script therefore fails the same
way a wrong primitive would: it does not export.

Two kinds of step, because the machine has two kinds of capability (measured,
see ``runs/probe_script_ops/RESULTS.md`` and facts SW-015..SW-022):

    {"n":1,"kind":"mcp","label":"建方块","calls":[["create_sketch",{...}],...]}
        -- base geometry through the MCP tools.  They are measured working and
           they carry their own error text, so a failure names the tool.
    {"n":2,"kind":"com","label":"...","code":"<pure ASCII python>"}
        -- anything the tools cannot do.  The code runs inside one chunk with
           ``cad_features._PREAMBLE`` already in scope (_M, _PL, _EMPTY,
           _pick, _profiles, _extrude, _measure, doc, sw).

Both kinds act on the SAME ActiveDoc and in strict ``n`` order: MCP calls are
issued when encountered, consecutive COM steps are concatenated into one chunk
and executed before the next MCP call.  Measurement always happens after the
last step -- if the last step was an MCP call an empty measurement chunk is
appended, so the caller never has to think about it.

Every turn replays the WHOLE step history into a fresh part (the same
semantic as the feature-tree replay): there is no in-place state to be off by
one, and "撤销" is just one step shorter.
"""

from __future__ import annotations

import builtins
import ast
import json
import re
import symtable
import time
from pathlib import Path

import cad_features as CADF
import facts as FACTS


#: What ``cad_features._PREAMBLE`` guarantees every COM step: the module-level
#: names a step may read without defining them itself.  Kept as an explicit
#: list rather than parsed from the preamble because the preamble is the file
#: we would be checking; a name added there must be added here too, and the
#: selftest pins both directions (every name here exists in the preamble).
PREAMBLE_NAMES = ("_j", "_wc", "_pc", "_M", "_PL", "_EMPTY", "_OUT", "_name",
                  "_profiles", "_pick", "_sketch", "_extrude", "_record",
                  "_measure", "sw", "doc")

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MANUAL = ROOT / "knowledge" / "script_manual.md"
SAMPLES = ROOT / "knowledge" / "script_samples.json"
FAILURES = ROOT / "knowledge" / "script_failures.jsonl"
FAILURE_RULES = ROOT / "knowledge" / "failure_rules.json"

MAX_STEPS = 40
MAX_CODE_LINES = 80
DEFAULT_TOL_PCT = 0.5

#: The MCP tools a plan may call.  Anything else is refused before SolidWorks
#: sees it -- an invented tool name must not become a silent no-op.
MCP_TOOLS = {
    "create_sketch": ("plane",),
    "create_sketch_on_face": ("x", "y", "z", "unit"),
    "draw_line": ("x1", "y1", "x2", "y2", "unit"),
    "draw_circle": ("x", "y", "radius", "unit"),
    "draw_rectangle": ("x1", "y1", "x2", "y2", "unit"),
    "draw_arc": ("cx", "cy", "radius", "start_angle", "end_angle", "unit"),
    "draw_polygon": ("cx", "cy", "radius", "sides", "unit"),
    "extrude_sketch": ("depth", "both_directions", "unit"),
    "cut_extrude": ("depth", "through_all", "both_directions", "unit"),
    "fillet_edges": (),
    "chamfer_edges": (),
    "close_sketch": (),
    "get_sketch_status": (),
    "list_features": (),
    "get_document_info": (),
    "set_units": ("unit",),
    # STEP / part import (2026-11-12): opens the file SolidWorks already
    # imported as the part document.  It is prelude material, not a plan
    # step -- the only legal caller is the replay that carries
    # import_from -- so its argument is not part of the step-model
    # validator's vocabulary.
    "open_document": ("filepath",),
}

#: The facts that make or break a script turn.  SW-015 (overlapping extrusions
#: merge) is the single most important one: it is what makes the geometry
#: route legitimate rather than a hack.  SW-023..028 arrived with the tube /
#: flange / bolt-circle / rib family: without them a plan draws a thin wall as
#: "extrude then cut", cuts bolt holes the wrong way, and makes ribs that do
#: not fuse -- all measured failures, not opinions.  SW-029/030 arrived with
#: the first square-tube case: a hand-written feature loop crashed the whole
#: turn on `f.GetTypeName2()` ('str' object is not callable) -- the member is
#: a property here, and the sketch type is 'ProfileFeature', not 'Sketch'.
#:
#: SW-054 (plane normal = extrusion axis) joined 2026-12-07 after measuring it
#: never arrived: it was injected only via `facts.search`, which retrieved it
#: for 6 of the 102 corpus sentences and for NONE of the 11 that came out on
#: the wrong axis (runs/_p143.py).  Its text says 轴向 while the sentences say
#: 轴线, so the one rule that prevents the biggest single class of red was the
#: one the keyword picker kept missing.  432 characters per turn.
ALWAYS_FACTS = ("SW-015", "SW-016", "SW-017", "SW-018", "SW-019", "SW-020",
                "SW-021", "SW-010", "SW-023", "SW-024", "SW-025", "SW-026",
                "SW-028", "SW-029", "SW-030", "SW-054")


class ScriptRefusal(Exception):
    """The plan cannot become a runnable step list.  A normal outcome."""

    def __init__(self, message, card=None):
        Exception.__init__(self, message)
        self.card = card or {}


# --------------------------------------------------------------------------
# step validation -- the only place a model answer is trusted, and it is not
# --------------------------------------------------------------------------
def _ascii(code) -> str:
    text = str(code or "")
    try:
        text.encode("ascii", "strict")
    except UnicodeEncodeError as exc:
        raise ScriptRefusal(
            "COM 代码必须是纯 ASCII（第 %d 个字符是 %r）：中文只能写在 label 里，"
            "代码里请用英文/数字" % (exc.start, text[exc.start:exc.start + 1]))
    return text


def _compile_ok(code, where) -> str:
    try:
        compile(code, "<%s>" % where, "exec")
    except SyntaxError as exc:
        raise ScriptRefusal("%s 有语法错误：第 %s 行 %s"
                            % (where, exc.lineno, exc.msg))
    return code


#: Names the composed chunk itself binds before any step runs.  ``result`` is
#: written by the postamble; a step writing it would be overwritten, which is
#: harmless, but binding it in the checker keeps a model that assigns
#: ``result`` from tripping the typo test.
_CHUNK_NAMES = ("_SCRIPT_ERR", "_run_step", "result", "__name__",
                "__builtins__", "__file__", "__doc__")

#: Interned names CPython's symtable fabricates for class bodies.  They are
#: referenced but never written by the model, so they are never a typo.
_SYM_ARTIFACTS = ("__classdict__", "__classcell__", "__class__")


def _bound_names(table, outer) -> set:
    """Names this scope (and the enclosing scopes) binds."""
    local = set(outer)
    for sym in table.get_symbols():
        if sym.is_assigned() or sym.is_imported() or sym.is_parameter():
            local.add(sym.get_name())
    return local


def unbound_names(code, known=None) -> list:
    """Names ``code`` reads that nothing in its chunk will ever bind.

    A static, offline replacement for learning this from SolidWorks: the
    composed chunk is exec'd in the MCP server's globals, so an undefined
    name is a ``NameError`` after the whole replay has already run -- measured
    2026-11-11, case 3 turn 2: the model wrote ``_FL_IN = _R_OUT - FL_T``
    (the constant is ``_FL_T``) and ``FL_L * _M``; ``compile()`` passed both,
    SolidWorks spent 46 s rebuilding, then the turn died on step 2 with
    ``name 'FL_T' is not defined``.  ``compile`` cannot see this; the symbol
    table can, in microseconds, with no SolidWorks at all.

    Deliberately conservative -- it reports a name only when no scope in the
    snippet binds it and it is neither a builtin nor a preamble/chunk name.
    Scoping subtleties a static pass gets wrong (a name bound only inside a
    ``try`` that raised, ``del``, ``global`` tricks) can only make it MISS a
    typo, never invent one.
    """
    text = str(code or "")
    try:
        table = symtable.symtable(text, "<step>", "exec")
    except SyntaxError:
        return []                       # _compile_ok owns that message
    allowed = set(known or ())
    allowed.update(_CHUNK_NAMES)
    allowed.update(PREAMBLE_NAMES)
    allowed.update(dir(builtins))
    missing = []

    def walk(scope, outer):
        local = _bound_names(scope, outer)
        for sym in scope.get_symbols():
            if not sym.is_referenced():
                continue
            name = sym.get_name()
            if name in local or name in allowed or name in _SYM_ARTIFACTS:
                continue
            if name not in missing:
                missing.append(name)
        for child in scope.get_children():
            walk(child, local)

    walk(table, ())
    return missing


def _names_defined(code) -> set:
    """Every name a snippet binds at module level -- the cross-step check.

    Steps share one ``globals()`` dict in the chunk (``_run_step`` execs into
    ``globals()``), so a later step may legally read a name an earlier step
    defined.  That is how the manual's multi-step COM recipes work.
    """
    try:
        table = symtable.symtable(str(code or ""), "<step>", "exec")
    except SyntaxError:
        return set()
    return _bound_names(table, ())


def check_cut_flips(steps, where="步骤表") -> None:
    """Refuse a ``FeatureCut4`` that flips direction TWICE.

    Measured 2026-12-07 (runs/_p154.py): of 114 twenty-seven-argument
    ``FeatureCut4`` calls on later corpus turns, the combination

        ReverseDir (3rd arg) = True   AND   T0 (24th arg) = 3

    appears 14 times and removes material **0 times** (C017, C310, C408, C410,
    C414, C438, C442, C444).  The other three combinations remove material
    72/73, 21/21 and 4/5.  Both instructions are individually correct and are
    written down that way -- "ReverseDir=True **or** T0=3 + StartOffset" -- and
    a plan that does both cancels itself: the tool starts at the far face and
    travels away from the material, silently.

    Refused offline (microseconds, no SolidWorks) so it costs one re-ask
    instead of a 20-40 s replay that ends with an unchanged volume.
    """
    for index, step in enumerate(steps or [], 1):
        code = str((step or {}).get("code") or "")
        if "FeatureCut4" not in code:
            continue
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue                     # _compile_ok reports that, not this
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "attr", None) or getattr(func, "id", None)
            if name != "FeatureCut4" or len(node.args) < 24:
                continue
            rev, t0 = node.args[2], node.args[23]
            rev_true = (isinstance(rev, ast.Constant) and rev.value is True)
            t0_three = (isinstance(t0, ast.Constant) and t0.value == 3
                        and not isinstance(t0.value, bool))
            if rev_true and t0_three:
                n = step.get("n") or index
                raise ScriptRefusal(
                    "%s 第 %d 步（COM）的 FeatureCut4 把方向翻了两次：第 3 参"
                    "（ReverseDir）=True **同时**第 24 参（T0）=3。两者各自都对，"
                    "一起用就互相抵消 —— 刀具从远端面起、往材料外面走，"
                    "不报错、体积一点不变（实测 14 次这样的调用，0 次切到材料："
                    "C017 C310 C408 C410 C414 C438 C442 C444）。"
                    "二选一：**A** ReverseDir=True 且 T0=0；"
                    "**B** T0=3 + StartOffset=<米> 且 ReverseDir=False。"
                    "（手册 §16.3）"
                    % (where, n))


def check_script_names(steps, where="步骤表") -> None:
    """Refuse a com step that reads a name nothing in the table ever binds.

    Steps are exec'd in order into one ``globals()`` dict, so step k may read
    what steps 1..k-1 defined; a name defined only LATER is still a NameError
    at the moment it is read, which is why this walks forward and accumulates
    instead of unioning the whole table.

    Costs microseconds and no SolidWorks.  Measured cost of NOT having it
    (2026-11-11, case 3 turn 2): a 46 s replay that ended in
    ``step 2 (NameError): name 'FL_T' is not defined``.
    """
    defined = set()
    for index, step in enumerate(steps or [], 1):
        if str((step or {}).get("kind") or "") != "com":
            continue
        code = str((step or {}).get("code") or "")
        missing = unbound_names(code, known=defined)
        if missing:
            n = step.get("n") or index
            line = _first_line_using(code, missing[0])
            raise ScriptRefusal(
                "%s 第 %d 步（COM）用了自己没定义、前面步骤也没定义的名字：%s"
                "%s。这些名字在 SolidWorks 里会抛 NameError，整轮重放白跑；"
                "拼错的常量或漏写的下划线最常见，请改成前面步骤里定义过的名字，"
                "或者在这一步里先定义它"
                % (where, n, ", ".join(repr(x) for x in missing),
                   ("（第一次出现在第 %d 行：%s）"
                    % (line[0], line[1])) if line else ""))
        defined |= _names_defined(code)


def _first_line_using(code, name):
    """(lineno, source line) of the first use of ``name``, for the message."""
    pattern = re.compile(r"(?<![A-Za-z0-9_.])%s(?![A-Za-z0-9_])"
                         % re.escape(str(name)))
    for lineno, text in enumerate(str(code or "").splitlines(), 1):
        if pattern.search(text):
            return (lineno, text.strip()[:120])
    return None


#: Modules a COM step may import.  Measured 2026-11-23 (runs/_imports_in_steps.py)
#: over every SUCCESSFUL recorded step: 507 `json`, 492 `win32com.client`, 492
#: `pythoncom`, 151 `math` -- and NOTHING else.  The chunk runs in the MCP
#: server's process, so an unlisted import is not a style question.
#:
#: Why this exists at all: the offline validators (compile + the symbol-table
#: typo check + the ASCII gate) all PASS `import os; os.system(...)` -- measured
#: in runs/_probe_com_screening.py -- so before this list, a model-written step
#: could run any command on the box and the turn would report success.  Every
#: recorded step is inside the list, so a refusal here is a real anomaly.
ALLOWED_IMPORTS = ("json", "math", "win32com.client", "pythoncom", "time")


def _imports_of(code):
    """[(module, lineno)] for every import statement in ``code``."""
    out = []
    try:
        tree = ast.parse(str(code or ""))
    except SyntaxError:
        return out                        # _compile_ok owns that message
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                out.append((alias.name, node.lineno))
        elif isinstance(node, ast.ImportFrom):
            out.append((node.module or "", node.lineno))
    return out


def check_imports(code, where="步骤") -> None:
    """Refuse an import outside ``ALLOWED_IMPORTS``.

    The step is exec'd in the MCP server's globals, so this is the only place
    that stands between a model-written line and the host: `os`, `subprocess`,
    `shutil` and `pathlib` all compile, pass the typo check, are pure ASCII,
    and would run.  Textual names only -- a dotted name is allowed when its ROOT
    is in the list, which is what `from win32com.client import Dispatch` needs.
    """
    for module, lineno in _imports_of(code):
        name = str(module or "")
        # `import win32com.client` and `from win32com.client import Dispatch`
        # both name the FULL dotted module; `import win32com.client as _wc`
        # names it too.  Match on the full name and on its root so either
        # spelling of an allowed module passes and nothing else does.
        root = name.split(".")[0]
        if name in ALLOWED_IMPORTS or root in ALLOWED_IMPORTS:
            continue
        raise ScriptRefusal(
            "%s 第 %d 行导入了 %r，不在允许清单里（只允许 %s）。COM 步骤在 "
            "SolidWorks 的 MCP 进程里执行，导一个别的模块等于在那台机器上执行任意"
            "代码；建模不需要它。要用三角函数请用 `import math as _m`，"
            "要读写文件请交给 MCP 工具或 save_as"
            % (where, lineno, module, "、".join(ALLOWED_IMPORTS)))


def normalise_step(step, index=1) -> dict:
    """One step from a model answer -> the stored shape, or ScriptRefusal."""
    if not isinstance(step, dict):
        raise ScriptRefusal("第 %d 步不是对象：%r" % (index, step))
    kind = str(step.get("kind") or "").strip().lower()
    label = str(step.get("label") or "").strip()
    if kind not in ("mcp", "com"):
        raise ScriptRefusal("第 %d 步的 kind 必须是 mcp 或 com，收到 %r"
                            % (index, step.get("kind")))
    if not label:
        label = "步骤 %d" % index

    if kind == "mcp":
        calls = step.get("calls")
        if not isinstance(calls, list) or not calls:
            raise ScriptRefusal("第 %d 步（mcp）必须有非空的 calls" % index)
        clean = []
        for call in calls:
            if not isinstance(call, (list, tuple)) or len(call) != 2:
                raise ScriptRefusal(
                    "第 %d 步的 calls 每项必须是 [工具名, 参数字典]，收到 %r"
                    % (index, call))
            tool, args = str(call[0]), call[1]
            if tool not in MCP_TOOLS:
                raise ScriptRefusal(
                    "第 %d 步调用了不存在的 MCP 工具 %r（可用：%s）"
                    % (index, tool, ", ".join(sorted(MCP_TOOLS))))
            if not isinstance(args, dict):
                raise ScriptRefusal("第 %d 步 %s 的参数不是对象：%r"
                                   % (index, tool, args))
            clean.append([tool, dict(args)])
        return {"kind": "mcp", "label": label, "calls": clean}

    code = _ascii(step.get("code"))
    if not code.strip():
        raise ScriptRefusal("第 %d 步（com）的 code 是空的" % index)
    _compile_ok(code, "第 %d 步" % index)
    check_imports(code, "第 %d 步（COM）" % index)
    return {"kind": "com", "label": label, "code": code}


def _renumber(steps):
    out = []
    for i, one in enumerate(steps or [], 1):
        step = dict(one)
        step["n"] = i
        out.append(step)
    return out


def apply_steps(tree, steps=None, edit_step=None, drop_last=False,
                rewrite=None) -> dict:
    """The tree after this turn's increment.  PURE -- testable offline.

    Returns ``{"tree": {...}, "changes": {"added": [n..], "replaced": n|None,
    "dropped": bool, "rewrote": bool, "before": int, "after": int}}``.

    ``rewrite`` replaces the WHOLE table.  It exists for one real request
    class: a global transform of the part ("把整个实体绕 Z 轴旋转 30°",
    "整体平移").  Those change every corner of every step, so append /
    edit-one / drop-one cannot express them -- and there is no API for it on
    this machine (no IMathTransform, SW-018), so redrawing the whole part is
    the only honest route.  History is replaced deliberately: after it, the
    table IS the part.
    """
    base = dict(tree or {})
    old = [dict(s) for s in (base.get("script_steps") or [])]
    changes = {"added": [], "replaced": None, "dropped": False,
               "rewrote": False, "before": len(old), "after": 0}
    new = list(old)

    if rewrite is not None:
        if not isinstance(rewrite, list) or not rewrite:
            raise ScriptRefusal("rewrite 必须是完整的步骤数组（不能为空）")
        if steps or edit_step is not None or drop_last:
            raise ScriptRefusal("rewrite 是整表替换，不能和 steps / edit_step / "
                                "drop_last 同时用")
        if len(rewrite) > MAX_STEPS:
            raise ScriptRefusal("重写后步骤数 %d 超过上限 %d"
                                % (len(rewrite), MAX_STEPS))
        new = [normalise_step(raw, i) for i, raw in enumerate(rewrite, 1)]
        changes["rewrote"] = True
        changes["added"] = list(range(1, len(new) + 1))

    if drop_last:
        if not new:
            raise ScriptRefusal("步骤表是空的，没有可撤销的步骤")
        new.pop()
        changes["dropped"] = True

    if edit_step is not None:
        if not isinstance(edit_step, dict):
            raise ScriptRefusal("edit_step 必须是对象，收到 %r" % (edit_step,))
        try:
            n = int(edit_step.get("n"))
        except (TypeError, ValueError):
            raise ScriptRefusal("edit_step.n 必须是整数，收到 %r"
                                % (edit_step.get("n"),))
        if not (1 <= n <= len(new)):
            raise ScriptRefusal("edit_step.n=%d 超出范围：当前共 %d 步"
                                % (n, len(new)))
        new[n - 1] = normalise_step({k: v for k, v in edit_step.items()
                                     if k != "n"}, n)
        changes["replaced"] = n

    for raw in (steps or []):
        new.append(normalise_step(raw, len(new) + 1))
        changes["added"].append(len(new))

    if not (changes["dropped"] or changes["replaced"] or changes["added"]):
        raise ScriptRefusal("这一轮没有给出 steps / edit_step / drop_last / "
                            "rewrite 中的任何一个")
    if len(new) > MAX_STEPS:
        raise ScriptRefusal("步骤数 %d 超过上限 %d：请新开一个会话"
                            % (len(new), MAX_STEPS))

    new = _renumber(new)
    out = dict(base)
    out["name"] = base.get("name") or "script"
    out.setdefault("features", [])
    out["script_steps"] = new
    out["mode"] = "script"
    changes["after"] = len(new)
    return {"tree": out, "changes": changes}


def steps_of(tree) -> list:
    return list((tree or {}).get("script_steps") or [])


# --------------------------------------------------------------------------
# chunk assembly
# --------------------------------------------------------------------------
_STEP_RUNNER = r"""
_SCRIPT_ERR = None


def _run_step(_n, _code):
    global _SCRIPT_ERR
    if _SCRIPT_ERR is not None:
        return
    try:
        exec(compile(_code, '<script step %d>' % _n, 'exec'), globals())
    except Exception as _e:
        _SCRIPT_ERR = 'step %d (%s): %s' % (_n, type(_e).__name__, str(_e)[:400])
"""

_POSTAMBLE = r"""
try:
    _measure()
except Exception as _e:
    _OUT['measure_error'] = type(_e).__name__ + ': ' + str(_e)[:200]
_OUT['error'] = _SCRIPT_ERR
_OUT['ok'] = (_SCRIPT_ERR is None)
result = _j.dumps(_OUT)
"""


def compose_chunk(com_steps) -> str:
    """Preamble + the COM steps + the honest postamble.

    Refused here, before SolidWorks spends a second: the composed chunk must
    be ASCII and must compile as a whole (a step can be valid alone and still
    break the chunk if it ends inside a string literal, which ``compile`` of
    the concatenation catches and ``compile`` of the step cannot).
    """
    body = [_STEP_RUNNER]
    # Second net, and the one that matters for a table already stored in the
    # session: check_plan runs this on the planned table, but a tree can reach
    # the rebuild from disk or from an older plan.
    check_script_names(com_steps or [])
    # Same net, same reason: a double flip removes nothing and does not raise,
    # so a plan that reaches the replay with it wastes 20-40 s and burns a turn.
    check_cut_flips(com_steps or [])
    for step in com_steps or []:
        code = _ascii(step.get("code"))
        body.append("_run_step(%d, %s)\n" % (int(step.get("n") or 0),
                                             json.dumps(code)))
    chunk = CADF._PREAMBLE + "\n" + "\n".join(body) + _POSTAMBLE
    _ascii(chunk)
    _compile_ok(chunk, "composed chunk")
    return chunk


# --------------------------------------------------------------------------
# the driver
# --------------------------------------------------------------------------
def _progress(cb, phase, text, detail=None):
    """A progress callback that can never fail the build.

    The person waiting on the page needs a line of text for every wait; a
    broken reporter must not cost them the part they asked for.  Offline
    callers pass nothing, so this is a no-op for every existing test.
    """
    if cb is None:
        return
    try:
        cb(phase, text, detail)
    except Exception:                       # noqa: BLE001 -- see docstring
        pass


async def run_steps(session, steps, timeout=None, on_progress=None) -> dict:
    """Execute steps in order against an OPEN MCP session.

    Returns ``{"ok", "error", "ops", "bodies", "volume_mm3", "bbox_mm",
    "calls": [{"tool", "ok", "error"}], "chunks": n}``.

    ``on_progress(phase, text, detail)`` is optional and never required: the
    web runner passes one so the page can say what it is waiting for (replay,
    step k of n, tool name, measurement, union, export).  Every existing
    caller passes nothing and sees no change.

    The caller owns the part: this function does NOT call create_new_part --
    ``sw_rebuild``'s prelude does, exactly as it does for the primitives trunk,
    so both trunks share one document lifecycle.
    """
    import cad_stage as CAD

    steps = _renumber(steps)
    calls = []
    chunks = 0
    result = {"ok": True, "error": None, "ops": [], "bodies": None,
              "volume_mm3": None, "bbox_mm": None, "calls": calls,
              "chunks": 0}
    pending = []

    async def flush():
        nonlocal chunks
        if not pending:
            return None
        chunk = compose_chunk(pending)
        pending.clear()
        chunks += 1
        _progress(on_progress, "code",
                  "正在执行 %d 段 COM 代码（第 %d 段）" % (len(chunk.splitlines()),
                                                         chunks))
        m = await CAD._kernel(session, chunk, timeout=timeout)
        return m

    for step in steps:
        if step["kind"] == "mcp":
            m = await flush()
            if m is not None:
                data = m.get("data") or {}
                if not m.get("ok") or not data.get("ok"):
                    result["ok"] = False
                    result["error"] = ("step %d (%s) chunk failed: %s"
                                       % (int(step.get("n") or 0),
                                          step.get("label"),
                                          data.get("error") or m.get("error")))
                    result.update({k: data.get(k) for k in
                                   ("bodies", "volume_mm3", "bbox_mm",
                        "faces", "edges", "circles")})
                    result["chunks"] = chunks
                    return result
                result["ops"].extend(data.get("ops") or [])
            for tool, args in step["calls"]:
                _progress(on_progress, "tool",
                          "第 %d 步：%s（%s）"
                          % (int(step.get("n") or 0), step.get("label"), tool),
                          {"n": int(step.get("n") or 0), "tool": tool})
                out = await CAD._call(session, tool, args, timeout=timeout)
                calls.append({"step": int(step.get("n") or 0), "tool": tool,
                              "ok": bool(out.get("ok")),
                              "error": out.get("error")})
                if not out.get("ok"):
                    result["ok"] = False
                    result["error"] = ("step %d (%s) tool %s failed: %s"
                                       % (int(step.get("n") or 0),
                                          step.get("label"), tool,
                                          out.get("error")))
                    result["chunks"] = chunks
                    return result
        else:
            if not pending:
                _progress(on_progress, "code",
                          "第 %d 步：%s（写 COM 代码）"
                          % (int(step.get("n") or 0), step.get("label")),
                          {"n": int(step.get("n") or 0)})
            pending.append(step)

    _progress(on_progress, "measure", "正在测量体积和实体数")
    m = await flush()
    if m is not None:
        data = m.get("data") or {}
        result.update({k: data.get(k) for k in
                       ("bodies", "volume_mm3", "bbox_mm",
                        "faces", "edges", "circles")})
        result["ops"].extend(data.get("ops") or [])
        if not m.get("ok") or not data.get("ok"):
            result["ok"] = False
            result["error"] = data.get("error") or m.get("error")
            result["chunks"] = chunks
            return result
    # Measurement always runs AFTER the last step.  If the last step was an
    # MCP call the numbers above are stale/missing -- append an empty chunk,
    # which is preamble + postamble and therefore a measurement.
    if m is None or (steps and steps[-1]["kind"] == "mcp"):
        chunks += 1
        # compose_chunk([]) is preamble + the step runner + postamble: a pure
        # measurement chunk.  It must not hand-roll PREAMBLE + _POSTAMBLE,
        # because the postamble reads _SCRIPT_ERR and that name only exists
        # once the runner is in the chunk.
        me = await CAD._kernel(session, compose_chunk([]), timeout=timeout)
        data = me.get("data") or {}
        result.update({k: data.get(k) for k in
                       ("bodies", "volume_mm3", "bbox_mm",
                        "faces", "edges", "circles")})
        if not me.get("ok") or not data.get("ok"):
            result["ok"] = False
            result["error"] = data.get("error") or me.get("error")

    result["chunks"] = chunks
    return result


# --------------------------------------------------------------------------
# prompt
# --------------------------------------------------------------------------
SYSTEM_HEAD = """你是工业 CAE agent 的 SolidWorks 脚本规划站。
你只做一件事：把用户这一句话，翻译成对当前**步骤表**的增量。
几何是**你亲手写出来的**：要么一段 SolidWorks 操作代码（步骤的 `code` 字段），
要么一组 MCP 工具调用（步骤的 `calls` 字段）。外面那层 JSON 只是投递用的信封
（它带 expect_mm3 闸门、步骤编号、增量语义），**不是建模内容**，不要把它当模板填空。

硬规则：
1. 只输出一个 JSON 对象。不要 markdown 代码块，不要前后解释。
2. 你写的是 SolidWorks 操作本身：基础几何用 MCP 工具（kind="mcp"），
   工具做不到的写 COM 代码（kind="com"）。**整本手册都是你的能力**：第 2 节列
   MCP 工具有哪些，第 3 节列 COM 里能直接用的名字，第 4 节讲哪些 API 不能用、
   怎么用几何绕过去，第 9/10 节是薄壁筒族和圆锥台族实测过的配方。手册里没有的
   API 不要凭空猜参数个数（SolidWorks 的很多方法对参数个数极敏感），先按已有配方表达。
3. **镜像 / 线性阵列 / 旋转不要调用对应 API**（实测全部不可用）。
   按手册第 4 节用几何表达：重叠的第二次拉伸会自动并成一个实体。
4. 必须给 expect_mm3（整个零件这一轮结束时的体积，mm³）。这是唯一的对错判据。
   **强烈建议写成公式而不是算好的数**：`"expect_mm3": "=100*100*10 - 4*pi*4**2*10"`。
   公式由机器求值（只允许数字、+-*/、括号、`pi`、min/max/abs/round/len/float/int，以及 sqrt/sin/cos/tan/asin/acos/atan/atan2/degrees/radians —— 圆弧、弓形这类几何要用的都在里面），
   可读、可核对、每次跑都一样；写成算好的数则要你自己在心算里完成全部加减，
   实测这是最容易出错的一步（2026-11-18：10 句 × 3 遍里错了 4 次，全是算错）。
   公式里把每一块体积和每一次重叠都用括号写清楚。**写公式时按下面四步走，
   这四步是实测里最容易漏的地方**：
     第 1 步 列出每一块的正体积：`400*300*15`、`10*300*60`、`pi*4**2*10`。
     第 2 步 **把每一对重叠都减掉**。两块都是长方体且重叠 x×y×z → 减 `x*y*z`；
            一块穿过另一块 → 按"穿过几次"算（手册第 5 节：轴线在块里面就是 2 次）。
            漏掉这一步是最常见的错（实测：`12000 + 60*20*10` 忘了减 10mm 重叠，
            差 2000 mm³，闸门必退）。
     第 3 步 一律从**上一轮公式**出发加这一轮的增量，不要重新心算整个零件。
            **已经在上一轮减掉的东西不要再减一次**：如果上一轮已经扣了某个孔/
            某块重叠，这一轮只加/减**新的**那一部分。实测（2026-11-18，案例 C003
            第 3 轮）：上一轮已减过 φ10 孔，这一轮又把那块减了一次，于是「新减的
            量」恰好等于 0，期望比真值高 130.9 mm³。
     第 4 步 **自查**：算出来的体积必须**小于等于你自己给的包围盒体积**
            （相当于零件被自己的盒子装满）。大于就是漏了重叠，机器会直接拒绝。
   包围盒也要按规则算：`[xmin,ymin,zmin,xmax,ymax,zmax]` 是**零件实际占的位置**，
   不是"以原点居中"。例：中心在 x=10 的 40×20×10 方块是
   `[-10,-10,0,30,10,10]`；绕 Z 转 45° 后是 `[-14.142,-14.142,0,28.284,28.284,10]`
   （不是 `[-21.213,...]` —— 那是把方块当成了以原点居中）。
   算不准就改设计或返回 gap，不许瞎写。
4b. **写完步骤表后，逐条自查下面三件事**（2026-11-19 实测，每一条都是真实事故）：
   (1) **参数位置**：`FeatureExtrusion2` 的第 21 参才是起始条件 T0、第 22 参才是
       StartOffset（米），第 23 参是 FlipStartOffset。**不要按记忆数位置**，手册
       第 9.3 节有全部 23 个位置。实测事故：模型把 3 写进第 4 参（端条件）、把
       偏移写进第 7 参（D2），于是 `T0` 没生效、`FeatureExtrusion2` 返回 `None`。
   (1b) **`FeatureCut4` 是 27 个参数，不是 23 个**，和 `FeatureExtrusion2` 的
       位置表不一样。实测统计（49 次成功的 `FeatureCut4` 调用，全部 27 参）：
       第 4 参 = 终止条件（0 盲切 / 1 完全贯穿）、第 6 参 = 深度（贯穿时写 0.0）、
       **第 24 参 = T0、第 25 参 = StartOffset（米）、第 26 参 = FlipStartOffset**，
       第 22/23 参都是 False。把拉伸的 23 参表直接套到切除上，SolidWorks 会报
       `com_error -2147352561 非选择性的参数`，整轮白跑（实测 2026-11-23 C004 第 7 轮）。
       不确定就照抄手册 §9.4 那条 27 参的调用再改数字，**不要自己数位置**。
   (2) **草图平面能不能表达你要画的东西**：旋转切除的轮廓必须画在**包含回转轴**的
       平面里（孔轴沿 Z 时就是 `上视基准面`）。画在前视基准面上时三角形躺在 XY
       平面、与回转轴共面，`FeatureRevolve2` **返回一个特征但什么都不切、不报错**。
       判别方法：这一轮要切东西，`expect_mm3` 就**必须比上一轮小**；没变小就是没切到。
   (3) **偏移/放置的值要和句子里的几何对得上**：要坐在 75mm 高的筋顶上，那块 15mm
       板的 StartOffset 就是 **75**（板占 z 75~90），不是 60 也不是 0。
       实测事故：同一句话四次跑出四个不同的错偏移（90 / 60 / 61），几何模板每次都对。
   (4) **切除的方向**：轮廓所在的平面落在实体内部或端面上时，方向不能靠默认。
       `FeatureCut4` 用默认方向会从平面往外切进空气，**不报错**，只是体积没变小。
       两种改法**只能二选一**：**A** `ReverseDir=True`（第 3 参）且 T0 保持 0；
       **B** `T0=3` + `StartOffset=<米>` 且 ReverseDir 保持 False。
       **两个一起用就翻两次、又回到反方向**——实测 14 次「ReverseDir=True + T0=3」
       的调用**一次也没切到材料**（C017 C310 C408 C410 C414 C438 C442 C444）。
       实测三次单向的事故：C419 该切 18095.6 只切了 2480.8；C441 该切 328434.7 只切了
       135359.2 而且切穿到底面（bbox 出现 z=-3.346）；C446 **一点都没切掉**
       （体积与切之前逐位相同）。
       判别法同上：切完没变小就是切进空气了，**改方向，不要改期望值**。
   (6) **基准面的法线 = 拉伸方向；但切除的默认方向是反的。** 三条基准面的法线
       分别是前视 +Z、上视 +Y、右视 +X，`FeatureExtrusion2` 从这个方向长出去。
       句子说「轴线沿 Z」就要画在**前视基准面**上；画在上视基准面上，拉出来的
       轴向就是 Y。实测（2026-11-19，C444/C446）：两句都写「轴线沿 Z」，都画在
       上视上，bbox 分别是 `[-35,0,-35,35,40,35]` 与 `[-30,0,-30,30,80,30]` ——
       40 和 80 全跑到 Y 向去了。
       2026-12-07 全库复核（盘上全部跑次的 turn-1，按「面 + 成形」分组）：
       **上视 + `FeatureExtrusion2` = 10 次全 Y 向；前视 + 拉伸 = 61 次 Z 向**；
       上视 + `FeatureRevolve2` = 17 次 Z 向（对）。所以：
       **圆 + 拉伸 → 前视；轮廓 + 中心线 + 回转 → 上视。**
       上面那句「回转在哪个面上画都行」**不适用于拉伸**：把圆画在上视再拉伸，
       就是这条 Y 向事故本身（C418/C426/C441/C444/C446）。
       **`FeatureCut4` 不是这个方向**：同一个前视基准面，画在它上面的草图默认往
       **−Z** 切，也就是**背向材料**。真机实测（`runs/_cut_dir_probe.py`，
       2026-11-24，前视基准面草图 + 20mm 厚块 z 0..20）：
       ReverseDir=False（第 3 参 False）**一点都切不掉**（72000 → 72000）；
       ReverseDir=True 切掉 785.398（= π·5²·10，正确）；`T0=3 + StartOffset=20`
       同样切掉 785.398。所以**切除要显式翻方向**：`ReverseDir=True` 或
       `T0=3 + StartOffset` 从远端面往回切，**二选一，不要同时给**（同时给就是
       rule (4) 那 14 次一次都没切掉的形态）。别用默认。事实库 SW-025/SW-034 说的
       「前视基准面的法向是 −z」讲的就是这件事，不是拉伸方向，两张表不矛盾。
   (5) **融合让位只在真的做了才扣**：两块**相切**的面要靠"往里让 1 mm"才融合
       （手册 SW-026），但那只在你**真的写了**那 1 mm 时才产生体积。实测两次
       （C437、C445）你都在 expect_mm3 里扣了让位、而步骤里没让，于是实测正好是
       不扣的纯和，你自己的闸门（0.5%）把一个**正确**的零件拒了。
       要么按"相切但零重叠"写期望，要么让步骤真的让 1 mm —— 两者必须一致。
   (7) **圆角/倒角选边：选 Edge 对象，不要点选**。点选在任何位置都只成 3 条
       （实测 7 条路线都是 3/4，永远缺同一个角 —— 顶点被相邻边占住）。
       拿 `_ed.Select4(True, _EMPTY)` 逐个追加，全部选完再调**一次**工具：
       实测 4/4，一次特征做掉四条。手册 §11.1b 有可抄的代码；
       调用工具前用 `SelectionManager.GetSelectedObjectCount2(-1)` 数一下。
5. 每轮结束必须是一个实体：每一块都要和已有的块重叠至少 1 mm。
   **唯一的例外是"删除"**：用户要删/清空时，清空步骤表是合法操作，
   这一轮就得到空零件（bodies=0，不能进 Abaqus，但必须照做）。
   不要拿"必须一个实体"去拒绝删除。
6. 用户没给的尺寸，按手册的习惯补，并在 inferred 里逐条写明。
7. 步骤按 n 顺序执行、每轮全量重放；你只描述这一轮加了/改了/删了什么。
   唯一的例外是"把整个实体旋转/平移/镜像"这类**整体变换**：用 `rewrite` 给出
   完整的新步骤表（每轮全量重放意味着重画就是变换，没有"删"这一步）。
8. **必须给 `requirement`**：把"这一句 + 到目前为止的会话"理解成的**完整需求**，
   一句话，中文，把用户给过的每个关键数字都写进去（直径/高度/厚度/数量/
   分布圆/角度…）。这张卡是用户签字的东西，需求行就是他要核对的那一行。
   用户在批注里改了某个数，`requirement` 里就必须是改后的数，而且
   steps/code 必须真的按改后的数画 —— 三者对不上，这一轮会被自动打回。
   同时给 `title`：**这个零件叫什么**，8~20 个字，像人给文件起的名字
   （例："400×300 立筋加强板"、"Ø1000 蒙皮筒 18 螺栓孔"），
   不要写"用户要建…"这种句子。它显示在左侧任务列表里，太长会被截断。
   `title` 只在会话的第一轮真正生效，后面几轮写也一样（不会覆盖已定的名字）。
9. **几何一致性先自检**（手册 §9.6）：用户给的数字之间必须说得通。孔要落在
   有材料的地方，筋要落在筒体上。说不通就换一种形状读法（并在 `inferred`
   里写明"我把翻边读成端板，因为…"），换不出来就 `intent:"gap"`。
   **不要**在空气里打孔、也不要为了过一个体积闸门去凑数。
"""

SYSTEM_TAIL = """
================ 手册结束 ================
"""

#: What the LAST `build_messages` injected, for the record.  The replay writes
#: it into ``replay.json`` as ``tree.prompt`` so "how big was this turn's
#: prompt, and what was in it" is a fact on disk rather than a re-derivation.
#: It is module state on purpose: ``build_messages`` is pure and returns only
#: messages; the caller reads this right after the call.  Tests may read it
#: too -- `_INJECTED.clear()` between cases.
_INJECTED = {}


def _read_manual() -> str:
    try:
        return MANUAL.read_text(encoding="utf-8")
    except OSError as exc:
        raise ScriptRefusal("脚本手册读不到：%s" % exc)


#: Manual sections that are the CONTRACT, not recipes: the step model, the
#: MCP vocabulary, the COM preamble, the unavailable-API list, the volume rule,
#: the single-solid red line, the output format, the worked examples, and the
#: geometry-substitute table.  Dropping any of these makes the answer
#: structurally invalid, which costs a whole generation to re-ask -- strictly
#: worse than the characters saved.  The rest are looked up by keyword.
#: Sections EVERY continuing turn receives.
#:
#: "16" was added 2026-11-23 (night).  It holds the three rules that have
#: nothing to do with tubes but used to live inside §9 (whose trigger words are
#: 筒/管/蒙皮/薄壁/翻边): the FeatureExtrusion2 23-slot offset table, the
#: FeatureCut4 27-slot arity, and the cut-direction rule.  Measured with
#: runs/_manual_retrieval_audit2.py: of 120 continuing turns, 100 needed a topic
#: recipe and 99 did NOT receive it -- including C004's "盖一块顶板，底面 z=75",
#: which needs the offset table and matched none of the tube words.
MANUAL_CORE = ("1", "2", "3", "4", "5", "6", "7", "8", "15", "16")

#: section number -> the words that make it relevant.  Deliberately short and
#: fuzzy: a MISS costs a recipe the model then has to invent, so the words are
#: the terms a person actually uses, not the manual's own headings.
MANUAL_TOPICS = {
    "9": ("筒", "管", "蒙皮", "薄壁", "翻边", "端框", "法兰", "螺栓"),
    # §16 = offset extrude + cut arity + cut direction.  It is in MANUAL_CORE,
    # so these words are belt-and-braces: they keep it selected even if the
    # core list is ever trimmed, and they document WHICH sentences need it.
    "16": ("顶板", "底板", "凸台", "柱底", "板底", "板顶", "底面", "偏移",
           "叠", "盖", "挖", "通孔", "贯穿", "切穿", "切除", "盲孔", "沉孔",
           "凸", "台阶"),
    "10": ("锥", "圆锥", "锥台", "渐缩"),
    # The words a person actually types.  "倒角" gets split by 的/成
    # ("倒 2mm×45° 的角"), which is why the measured C019 sentence matched none
    # of the original list and its turn never saw the unselectable-edge rule
    # (2026-11-18).
    "11": ("圆角", "倒角", "棱", "fillet", "chamfer", "倒角边", "竖棱",
           "棱边", "倒 R", "倒R"),
    "12": ("轴", "盘", "球", "环", "回转", "阶梯", "圆环"),
    "13": ("槽", "键槽", "腰形", "长圆", "slot", "跑道"),
    "14": ("沉头", "沉孔", "锥沉", "孔", "孔系"),
}

_SECTION = re.compile(r"(?m)^##\s+(\d+)\.")


def _manual_sections() -> dict:
    """{section number: text} -- the manual split on its ``## N.`` headings."""
    text = _read_manual()
    marks = list(_SECTION.finditer(text))
    out = {"_head": text[:marks[0].start()] if marks else text}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out[m.group(1)] = text[m.start():end]
    return out


def _manual_block(sentence, tree=None, full=False) -> str:
    """The manual the model actually needs THIS turn.

    Full text on any re-ask (``full=True``: a refusal or a person's
    annotation means something in the previous answer did not land, so the
    safety net is the whole thing) and on turn 1 (``tree`` empty: nothing has
    been built yet, so no topic can be inferred from the table).  Otherwise
    the core sections plus every topic whose words appear in the sentence or
    in the step labels.
    """
    secs = _manual_sections()
    if full or tree is None or not steps_of(tree):
        _INJECTED["manual_sections"] = "all"
        return _read_manual()
    probe = (str(sentence or "") + " " + " ".join(
        str((st or {}).get("label") or "") for st in steps_of(tree))).lower()
    keep = set(MANUAL_CORE)
    for num, words in MANUAL_TOPICS.items():
        if num in secs and any(w.lower() in probe for w in words
                               if len(w) > 1):
            # len(w) > 1: a single character matches almost any sentence about a
            # part and would drag a 20k recipe in for nothing -- the selftest
            # pins that.  Multi-character topic words are the ones that mean it.
            keep.add(num)
    parts = [secs.get("_head") or ""]
    for num in sorted(secs):
        if num == "_head":
            continue
        if num in keep:
            parts.append(secs[num])
    _INJECTED["manual_sections"] = sorted(keep)
    return "".join(parts)


def _facts_block(text) -> str:
    picked, seen = [], set()
    for fid in ALWAYS_FACTS:
        try:
            picked.append(FACTS.by_id(fid))
            seen.add(fid)
        except KeyError:
            continue
    for one in FACTS.search(text or "", areas_=("solidworks", "gate", "units"),
                            limit=4):
        if one["id"] not in seen:
            picked.append(one)
            seen.add(one["id"])
    if not picked:
        return ""
    lines = ["================ 实测事实（不可违反） ================"]
    for one in picked:
        lines.append("- %s: %s" % (one["id"], one.get("statement") or ""))
        if one.get("instead"):
            lines.append("  改用：%s" % one["instead"])
    lines.append("================ 事实结束 ================")
    return "\n".join(lines) + "\n"


def _sample_family(sample, tree) -> int:
    """How many of this sample's tags already appear in the step table?

    The step table IS the model's own previous code: when the part being built
    is already a thin-wall tube, re-injecting SC-006's 22k of COM verbatim
    buys nothing and costs ~40% of the prompt.  A tag that shows up in a
    step LABEL is the cheap, dependency-free proxy for "same family" -- no
    vectors, no new import, and the labels are written by the model itself.
    """
    labels = " ".join(str((st or {}).get("label") or "")
                      for st in steps_of(tree)).lower()
    if not labels:
        return 0
    return sum(1 for tag in (sample.get("tags") or [])
               if str(tag).lower() and str(tag).lower() in labels)


def _sample_constants(sample) -> list:
    """The `_NAME = value` lines a com sample declares, in order.

    These are the numbers that must be re-derived from THIS sentence; keeping
    them in a compact injection is what makes it still a recipe rather than a
    pointer.
    """
    seen, out = set(), []
    for st in sample.get("steps") or []:
        for line in str((st or {}).get("code") or "").splitlines():
            text = line.strip()
            if (text.startswith("_") and "=" in text
                    and not text.startswith("#")):
                name = text.split("=")[0].strip()
                if name and name not in seen:
                    seen.add(name)
                    out.append(text)
    return out


#: A sample's steps count as "big" above this many characters when serialised.
#: 8 000 sits between the two clusters in knowledge/script_samples.json: the
#: ordinary recipes are 226-3 524 chars, and only SC-006 (22 113) and SC-010
#: (12 815) are above it.  Those two are the ones whose accidental injection
#: doubles the prompt, so they are the ones that must match on a real word.
BIG_SAMPLE_CHARS = 8000


def _samples_block(sentence, limit=3, tree=None) -> str:
    try:
        data = json.loads(SAMPLES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    text = str(sentence or "").lower()
    scored = []
    for sample in data.get("samples") or []:
        tags = [str(t).lower() for t in (sample.get("tags") or []) if str(t)]
        hits = [t for t in tags if t in text]
        score = len(hits)
        # A recipe that costs 20k characters must match on a real word, not on
        # a single character.  Measured 2026-11-12: the A-arm sentence
        # ("大端套筒外径70mm") hits SC-006's one-character tag 筒 -- inside
        # 套筒, a sleeve, not a shell -- and that one hit dragged SC-006's
        # 22 113-char nine-step recipe in: a 53 214-char prompt, the same size
        # that timed out in runs/llm_latency.json.  That turn then timed out at
        # 300 s, 400 s and 500 s while every other matrix case answered in
        # 5-90 s.  A one-hit match on a 500-char recipe is still a useful hint,
        # so the rule only guards the big ones.  Self-retrieval stays 20/20
        # (runs/_tag_rule_probe.py, runs/probe_sample_retrieval.py).
        size = len(json.dumps(sample.get("steps"), ensure_ascii=False))
        strong = any(len(t) >= 2 for t in hits)
        blocked = size > BIG_SAMPLE_CHARS and not strong
        scored.append((score, blocked, sample))
    scored.sort(key=lambda row: (-row[0], row[1]))
    # A blocked sample is dropped, not merely ranked lower: it must not take a
    # slot from a recipe that actually applies.
    open_rows = [row for row in scored if not row[1]]
    picked = [s for _score, _b, s in open_rows[:limit] if s.get("measured")]
    if not picked:
        return ""
    lines = ["================ 成功样例（实测通过，可照抄） ================"]
    compact = []
    for sample in picked:
        # Same family already in the table -> the model's own code is in the
        # state block, so only the numbers and the shape of the answer are
        # injected.  Turn 1 has an empty table, so it always gets the full
        # recipe -- which is the turn that actually needs it.
        if tree is not None and _sample_family(sample, tree) >= 2:
            compact.append(sample.get("id"))
            lines.append("样例 %s（同族几何已在步骤表里，只给要点）：%s"
                         % (sample.get("id"), sample.get("sentence")))
            note = str(sample.get("note") or "")
            if note:
                lines.append("  说明：%s" % note[:400])
            consts = _sample_constants(sample)
            if consts:
                lines.append("  它声明的常量（按这句话重算）：")
                for one in consts:
                    lines.append("    %s" % one)
            continue
        lines.append("样例 %s：%s" % (sample.get("id"), sample.get("sentence")))
        if sample.get("note"):
            lines.append("  说明：%s" % sample["note"])
        lines.append("  步骤：%s" % json.dumps(sample.get("steps"),
                                              ensure_ascii=False))
        lines.append("  实测：%s" % json.dumps(sample.get("measured"),
                                              ensure_ascii=False))
    lines.append("================ 样例结束 ================")
    block = "\n".join(lines) + "\n"
    _INJECTED["samples"] = [s.get("id") for s in picked]
    _INJECTED["samples_compact"] = compact
    _INJECTED["samples_chars"] = len(block)
    return block


def _failure_rules_block() -> str:
    try:
        rules = json.loads(FAILURE_RULES.read_text(encoding="utf-8"))["rules"]
        return "\n通用失败预防规则（历史错误提炼，非当前任务判据）：\n" + "\n".join("- " + r["guidance"] for r in rules) + "\n"
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def _failures_block(limit=3) -> str:
    target = Path(FAILURES)
    if not target.is_file():
        return ""
    rows = []
    try:
        for line in target.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        return ""
    if not rows:
        return ""
    lines = ["================ 最近失败的脚本（别重犯） ================"]
    for row in rows[-limit:]:
        lines.append("- %s" % (row.get("sentence") or ""))
        lines.append("  错误：%s" % (str(row.get("error") or "")[:300]))
        measured = row.get("measured") or {}
        if measured.get("volume_mm3") is not None:
            lines.append("  实测体积：%s（期望 %s）"
                         % (measured.get("volume_mm3"), row.get("expect_mm3")))
    lines.append("================ 失败归档结束 ================")
    return "\n".join(lines) + "\n"


def build_messages(sentence, session, extra_note=None, note_kind="system",
                   full_manual=None) -> list:
    """The one request.  Pure -- testable without a model, like sw_planner's.

    ``full_manual`` defaults to "any re-ask carries the whole manual": a
    refusal or a person's annotation means part of the previous answer did not
    land, and the safety net for that is everything.  The first attempt of a
    continuing turn gets the core sections plus whatever topics its sentence
    and step labels hit (``_manual_block``); turn 1 always gets everything.
    """
    tree = (session or {}).get("tree") or {}
    steps = steps_of(tree)
    measured = (session or {}).get("last_measured") or None
    if full_manual is None:
        full_manual = bool(extra_note)

    _INJECTED.clear()
    manual = _manual_block(sentence, tree, full=full_manual)
    parts = [SYSTEM_HEAD, manual, SYSTEM_TAIL]
    fb = _facts_block(sentence)
    if fb:
        parts.append(fb)
    sb = _samples_block(sentence, tree=tree)
    if sb:
        parts.append(sb)
    fblocks = _failure_rules_block() + _failures_block()
    if fblocks:
        parts.append(fblocks)

    state = ["================ 当前会话 ================",
             "会话 id：%s" % (session or {}).get("id", "?"),
             "已完成轮数：%s" % (session or {}).get("turn", 0)]
    # The last ACCEPTED requirement: this sentence is read relative to it, and
    # an annotation that rewrote the need has to survive the page reload.
    last_req = ""
    for turn in reversed((session or {}).get("turns") or []):
        if turn.get("requirement"):
            last_req = str(turn["requirement"])
            break
    if last_req:
        state.append("这个零件当前的需求（上一轮卡片上签字的那一版，批注已并入）：%s"
                     % last_req)
    if not steps:
        state.append("当前步骤表是空的（这是这个零件的第 1 句）。")
    else:
        state.append("当前步骤表（%d 步，这是唯一真源；每轮从这里全量重放）："
                     % len(steps))
        for step in steps:
            state.append(json.dumps(step, ensure_ascii=False))
        if measured:
            state.append("上一轮实测：体积 %.1f mm³，实体 %s 个，包围盒 %s"
                         % (float(measured.get("volume_mm3") or 0.0),
                            measured.get("bodies"),
                            measured.get("bbox_mm")))
            if measured.get("abaqus_ready") is False:
                state.append("注意：上一轮不是单一实体，还不满足 Abaqus 要求。")
    if extra_note:
        state.append("")
        if note_kind == "user":
            state.append("用户在卡片上批注如下；请只按批注修改这些点，"
                         "其余步骤保持不变：")
        else:
            state.append("上一版步骤表被拒绝，原因如下；请只修正这些点，"
                         "其余保持不变：")
        state.append(str(extra_note))
    state.append("================ 会话结束 ================")
    state.append("")
    state.append("用户这一句：%s" % sentence)
    state.append("")
    state.append("只输出 JSON。")
    system_text = "\n".join(parts)
    user_text = "\n".join(state)
    # What went in, for the record: the replay writes this into
    # ``replay.json`` ``tree.prompt`` so a slow turn can be explained later
    # without rebuilding the prompt from the session file.
    _INJECTED.update({"chars_system": len(system_text),
                      "chars_user": len(user_text),
                      "chars_total": len(system_text) + len(user_text),
                      "manual_chars": len(manual),
                      "facts_chars": len(fb),
                      "samples_chars": len(sb),
                      "failures_chars": len(fblocks),
                      "note_kind": note_kind if extra_note else None,
                      "full_manual": bool(full_manual)})
    return [{"role": "system", "content": system_text},
            {"role": "user", "content": user_text}]


# --------------------------------------------------------------------------
# answer parsing
# --------------------------------------------------------------------------
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)
INTENTS = ("build", "clarify", "gap", "chat", "new_session", "save_as")


def answer_was_cut_off(raw) -> bool:
    """An unparseable answer that looks TRUNCATED, not wrong.

    Measured 2026-12-07 (run 20261207_093053, C302/C020): every stored refusal
    carrying the no-JSON wording is an answer that opens with a valid
    `{"intent":...` and stops mid-object -- unbalanced braces, no closing one.
    "模型没有返回 JSON 对象" sent the reader to fix the PROMPT; the action that
    works is a retry or a bigger completion budget (the gateway's default cap
    goes to reasoning_content -- see ``LLM_THINKING_MAX_TOKENS`` in
    cae_agent.py).  Braces are the offline signal available; a fenced answer
    that was cut off also fails this test, which is what we want.
    """
    text = str(raw or "")
    return text.count("{") > text.count("}")


def parse_plan(text) -> dict:
    raw = str(text or "").strip()
    if not raw:
        raise ScriptRefusal("模型返回了空内容")
    candidates = []
    m = _FENCE.search(raw)
    if m:
        candidates.append(m.group(1).strip())
    candidates.append(raw)
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        candidates.append(raw[start:end + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    if answer_was_cut_off(raw):
        raise ScriptRefusal(
            "模型的答案被截断了（花括号没闭合，这不是「答了废话」，是没写完）："
            "前 200 字 %s —— 重试一次，或者加长 completion 预算"
            "（thinking_max_tokens），不要改提示词" % raw[:200])
    raise ScriptRefusal("模型没有返回 JSON 对象（前 200 字）：%s" % raw[:200])


def _num(value, name):
    import math
    try:
        number = float(value)
        if isinstance(value, bool) or not math.isfinite(number):
            raise ValueError()
        return number
    except (TypeError, ValueError, OverflowError):
        raise ScriptRefusal("%s 必须是有限数字，收到 %r" % (name, value))


#: The prefix that turns a number into a formula.  `"=100*100*10 - 4*pi*4**2*10"`
#: is evaluated by `recipes.evaluate`, whose AST allow-list is what keeps a
#: model-written expectation from being code (`__import__`, attribute access and
#: names starting with `__` are all refused there).
EXPR_PREFIX = "="


def plan_volume(value, name="expect_mm3"):
    """A plan's volume expectation: a number, or an ``=expression`` string.

    Returns ``(number, expression_or_None, problems)`` -- never raises, because
    the caller wants to turn a bad formula into ONE refusal line that the model
    can act on, not an exception trace through the station.

    Measured 2026-11-18: the model's arithmetic was wrong 4/30 times and every
    error was in the NUMBER, not the geometry.  A formula is checkable by
    reading and does not drift between runs; `runs/thinking_study_2026-11-18.log`
    has the numbers behind that.
    """
    if isinstance(value, str) and value.strip().startswith(EXPR_PREFIX):
        expr = value.strip()[len(EXPR_PREFIX):].strip()
        if not expr:
            return None, None, ["%s 里只有一个 '='，没有公式" % name]
        try:
            # recipes.evaluate is the repo's ONE sandboxed expression
            # evaluator (AST allow-list + a fixed global namespace of
            # pi/min/max/abs/round/len/float/int).  Reusing it, rather than
            # eval or a second parser, is what makes a model-written formula
            # data instead of code.
            import recipes as _R
            number = float(_R.evaluate(expr, {}, where=name))
        except Exception as exc:              # noqa: BLE001
            return None, expr, ["%s 的公式算不出来：%s（%s）"
                                % (name, expr, str(exc)[:180])]
        if number != number or number in (float("inf"), float("-inf")):
            return None, expr, ["%s 的公式结果是 %r，不是有限数"
                                % (name, number)]
        return number, expr, []
    try:
        return _num(value, name), None, []
    except ScriptRefusal:
        return None, None, ["%s 必须是数字或 '=公式'，收到 %r" % (name, value)]


#: A cut that removes less than 1 ppm of the part is, for every part this repo
#: builds, the "tool travelled into air" case measured in C441/C446 (removed
#: exactly 0.0, bit-identical volume).  1 ppm of a 240 000 mm3 part is 0.24 mm3
#: -- no legitimate cut in this library removes less than that.
CUT_MISS_EPS = 1.0e-6


#: How much slack the plausibility check allows before refusing.  0.5% matches
#: the gate's own tolerance; the bound itself is exact, so this is only there to
#: absorb float arithmetic on a body that really does fill its bbox.
PLAUSIBLE_SLACK = 0.005


def check_plausible(expect_mm3, box, prev_mm3=None, added_only=False,
                    removed_only=False):
    """Problems with a plan's volume that geometry alone can rule out.

    ``box``           the plan's own [xmin,ymin,zmin,xmax,ymax,zmax] or None
    ``prev_mm3``      the session's last MEASURED volume, or None
    ``added_only``    the turn only appends extruded material
    ``removed_only``  the turn only appends cuts (the symmetric rule: removing
                      material cannot make the part bigger)

    Returns a list of human sentences (empty = plausible).  Pure; unit-tested.
    Every message names the number and what it violates, because the model gets
    exactly one re-ask and it has to be able to fix the formula from the text.
    """
    out = []
    try:
        vol = float(expect_mm3)
    except (TypeError, ValueError):
        return out

    if box and len(box) == 6:
        dx = float(box[3]) - float(box[0])
        dy = float(box[4]) - float(box[1])
        dz = float(box[5]) - float(box[2])
        bbox_vol = abs(dx * dy * dz)
        if bbox_vol > 0 and vol > bbox_vol * (1.0 + PLAUSIBLE_SLACK):
            out.append(
                "expect_mm3=%s 大于它自己给的包围盒体积 %s（%.1f×%s×%s）："
                "一个实体的体积不可能超过它的包围盒。最常见的原因是"
                "**漏掉了重叠体积**（两块重叠 X mm 就要减去 X mm 那一块），"
                "或者包围盒是按「以原点居中」算的而零件并不居中。"
                % (round(vol, 3), round(bbox_vol, 3), round(abs(dx), 3),
                   round(abs(dy), 3), round(abs(dz), 3)))

    if prev_mm3 is not None and added_only:
        try:
            prev = float(prev_mm3)
        except (TypeError, ValueError):
            prev = None
        if prev and prev > 0 and vol < prev * (1.0 - PLAUSIBLE_SLACK):
            out.append(
                "这一轮只增加了材料，但 expect_mm3=%s 比上一轮实测的 %s 还小。"
                "加材料不可能让零件变小；要么公式多减了一块，要么这一轮其实"
                "不是纯追加。" % (round(vol, 3), round(prev, 3)))

    if prev_mm3 is not None and removed_only:
        try:
            prev = float(prev_mm3)
        except (TypeError, ValueError):
            prev = None
        # CUT_MISS_EPS, not PLAUSIBLE_SLACK: this asks the same question the
        # measured gate asks ("did the cut remove anything at all"), so it must
        # use the same tolerance.  0.5% here refused a legitimate phi10 blind
        # hole that removed 0.21% of a 150x100x25 plate (C410, run
        # 20261123_123259) -- and probe_cut_noop.py V3 shows 0.24% is normal
        # for four R3 fillets.
        if prev and prev > 0 and vol >= prev * (1.0 - CUT_MISS_EPS):
            out.append(
                "这一轮只切除材料，但 expect_mm3=%s 不小于上一轮实测的 %s。"
                "切材料不可能让零件变大或不变；要么公式多加了一块，要么这一轮"
                "其实不是纯切除。" % (round(vol, 3), round(prev, 3)))
    return out


#: The ONLY MCP calls that add material without removing any.  A step that uses
#: anything else (cut_extrude, chamfer_edges, fillet_edges, or a tool nobody has
#: thought of yet) makes `added_material_only` stand down.
_ADDITIVE_CALLS = ("create_sketch", "create_sketch_on_face", "draw_rectangle",
                   "draw_circle", "draw_line", "draw_arc", "draw_polygon",
                   "extrude_sketch")


def added_material_only(changes, tree):
    """True when this turn only APPENDS pure-MCP steps that add material.

    A turn that replaces, drops, rewrites or cuts is not judged by the "adding
    cannot shrink" rule -- deleting or cutting legitimately makes the part
    smaller.

    A POSITIVE list, not a deny-list.  Two false positives in one baseline pass
    (run 20261118_141506) settled that: C003 turn 3 appends a COM cone CUT, and
    C019 turn 2 appends `chamfer_edges` -- neither is `cut_extrude`, both remove
    material, and my rule refused both, turning two legitimate turns into
    failures with MY reason.  The number of ways a step can remove material is
    open-ended, so the rule now stands down unless every added step is a pure MCP
    step whose every call is on `_ADDITIVE_CALLS`.  Anything else and the gate
    decides, which is the right division: the gate measures, this is an early net.
    """
    ch = changes or {}
    if ch.get("rewrote") or ch.get("dropped") or ch.get("replaced") is not None:
        return False
    added = ch.get("added") or []
    if not added:
        return False
    steps = (tree or {}).get("script_steps") or []
    want = set(int(n) for n in added)
    seen = 0
    for step in steps:
        if int(step.get("n") or 0) not in want:
            continue
        seen += 1
        if step.get("kind") != "mcp":
            return False               # a COM step might do anything
        calls = step.get("calls") or []
        if not calls:
            return False
        names = [c[0] if isinstance(c, (list, tuple)) else (c or {}).get("tool")
                 for c in calls]
        if any(n not in _ADDITIVE_CALLS for n in names):
            return False               # cut / chamfer / fillet / unknown tool
    return seen == len(want)


#: The mirror of `_ADDITIVE_CALLS`: MCP calls that only draw on a sketch, with no
#: material change.  A cut turn draws first (these), then cuts (`_CUT_CALLS`).
_CUT_PREP_CALLS = ("create_sketch", "create_sketch_on_face", "draw_rectangle",
                   "draw_circle", "draw_line", "draw_arc", "draw_polygon")
_CUT_CALLS = ("cut_extrude", "chamfer_edges", "fillet_edges")

#: A COM step counts as a cut when its code calls a cutting feature AND no
#: extrusion.  A chunk that extrudes and cuts (the add-then-cut recipe) is
#: mixed: the net effect can be a growth, so the shrink rule must stand down.
_CUT_MARKER = re.compile(r"Feature(?:Cut\d*|Chamfer\d*|Fillet\d*)\s*\(")
_EXTRUDE_MARKER = re.compile(r"Feature(?:Extrusion\d*|BossBase)\s*\(")
_REVOLVE_MARKER = re.compile(r"FeatureRevolve2\s*\(")


def _revolve_roles(code) -> set:
    """{"cut"} / {"boss"} / both / empty -- what a `FeatureRevolve2` chunk does.

    The manual's countersink recipe (§9.5b, §14) is a REVOLVE CUT:
    ``FeatureRevolve2(True, True, False, True, ...)`` with IsCut as the 4th
    argument.  That spelling matches none of ``_CUT_MARKER``'s names, so before
    this helper a revolve-cut-only turn made the shrink rule stand down and a
    cut that removed nothing came out GREEN -- measured C305 turn 3
    (2026-11-23): 79 371.681 -> 79 371.681, "built", card said success.

    Read from the AST, not from a text search: the 4th argument's position is
    what carries the meaning, and a comment or a string mentioning True must not
    be able to switch it.  Unparseable code returns empty, which stands the rule
    down (a refusal is the more expensive mistake; `_compile_ok` owns syntax).
    """
    roles = set()
    try:
        tree = ast.parse(str(code or ""))
    except SyntaxError:
        return roles
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = getattr(fn, "attr", None) or getattr(fn, "id", None)
        if name != "FeatureRevolve2":
            continue
        val = node.args[3] if len(node.args) > 3 else None
        is_cut = isinstance(val, ast.Constant) and val.value is True
        roles.add("cut" if is_cut else "boss")
    return roles


def removes_material_only(changes, tree):
    """True when the turn only APPENDS steps that REMOVE material.

    Mirror of ``added_material_only``, for the symmetric gate rule: a cut-only
    turn must actually shrink the measured volume, otherwise its tool travelled
    into air (measured 2026-11-19: C441 and C446 removed exactly 0 mm3 and
    SolidWorks reported no error).

    Stands down (False) whenever the net effect is not a pure removal:

    * any rewrite / drop / replace of existing steps;
    * a step that adds material as well (extrude + cut in one chunk, or a
      mixed MCP step);
    * a COM step with no recognizable cutting call at all;
    * any tool nobody has listed.

    MCP step: every call in ``_CUT_PREP_CALLS + _CUT_CALLS`` and at least one
    call in ``_CUT_CALLS``.  COM step: the code names a cutting feature and
    no extrusion.  A ``FeatureRevolve2`` counts as cutting only when its IsCut
    argument (the 4th) is True -- a revolve BOSS adds material, and treating it
    as a cut would refuse a perfectly good turn.  Anything else the gate
    decides, as with ``added_material_only``.
    """
    ch = changes or {}
    if ch.get("rewrote") or ch.get("dropped") or ch.get("replaced") is not None:
        return False
    added = ch.get("added") or []
    if not added:
        return False
    steps = (tree or {}).get("script_steps") or []
    want = set(int(n) for n in added)
    seen = 0
    for step in steps:
        if int(step.get("n") or 0) not in want:
            continue
        seen += 1
        kind = step.get("kind")
        if kind == "mcp":
            calls = step.get("calls") or []
            if not calls:
                return False
            names = [c[0] if isinstance(c, (list, tuple)) else (c or {}).get("tool")
                     for c in calls]
            if any(n not in _CUT_PREP_CALLS + _CUT_CALLS for n in names):
                return False              # additive or unknown tool: mixed turn
            if not any(n in _CUT_CALLS for n in names):
                return False             # a step that only draws cuts nothing
            continue
        if kind == "com":
            code = str(step.get("code") or "")
            roles = _revolve_roles(code) if _REVOLVE_MARKER.search(code) else set()
            if _EXTRUDE_MARKER.search(code):
                return False            # extrudes AND cuts: net effect unknown
            if "boss" in roles:
                return False            # a revolve BOSS in the same chunk adds
            if _CUT_MARKER.search(code):
                continue                # Cut / Chamfer / Fillet
            if "cut" in roles:
                continue                # revolve CUT (IsCut=True)
            return False                # no cutting call at all
        return False                     # an unknown step kind might do anything
    return seen == len(want)


def _check_bbox(value):
    if value is None:
        return None
    if not isinstance(value, (list, tuple)) or len(value) != 6:
        raise ScriptRefusal("expect_bbox_mm 必须是 6 个数 "
                            "[xmin,ymin,zmin,xmax,ymax,zmax]，收到 %r" % (value,))
    box = [_num(v, "expect_bbox_mm") for v in value]
    if box[0] > box[3] or box[1] > box[4] or box[2] > box[5]:
        raise ScriptRefusal("expect_bbox_mm 的 min 大于 max：%r" % (value,))
    return box


def _com_circle_claim(code) -> int:
    """The circles a COM step's code draws, counting loop BOUNDS.

    The knowledge base's measured 36-hole recipe (SW-046/SC-019) is a loop:
    ``for _i in range(36): doc.SketchManager.CreateCircleByRadius(...)`` --
    one literal call that draws thirty-six circles at runtime.  Counting it
    as one kept the gate's face-growth floor at +1, which a part that cut
    all 36 satisfies but a part that cut only 2 also does.  Reading the
    bound off a `range(<literal>)` fixes the floor for exactly the recipes
    in the manual; every other shape (a variable bound, `np.arange`, a list)
    falls back to the literal call count -- an undercount keeps the rule
    loose, which is the only direction a wrong count may lean: the gate
    must never refuse a correct part because of its own arithmetic.
    Nested loops multiply; an unparseable snippet falls back to the regex.
    """
    text = str(code or "")
    total = 0

    def _factor(node):
        it = getattr(node, "iter", None)
        if not isinstance(it, ast.Call):
            return 1
        name = getattr(it.func, "id", None) or getattr(it.func, "attr", None)
        if name != "range" or not it.args:
            return 1
        if len(it.args) == 1:
            stop = it.args[0]
            if isinstance(stop, ast.Constant) and isinstance(stop.value, int):
                return max(0, int(stop.value))
        elif len(it.args) == 2:
            s, e = it.args
            if (isinstance(s, ast.Constant) and isinstance(e, ast.Constant)
                    and isinstance(s.value, int) and isinstance(e.value, int)):
                return max(0, int(e.value) - int(s.value))
        return 1

    def _walk(node, mult):
        nonlocal total
        if isinstance(node, ast.Call):
            fname = (getattr(node.func, "id", None)
                     or getattr(node.func, "attr", None))
            if "CreateCircleByRadius" in str(fname or ""):
                total += mult
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.For):
                _walk(child, mult * _factor(child))
            else:
                _walk(child, mult)

    try:
        _walk(ast.parse(text), 1)
        return total
    except SyntaxError:
        return len(re.findall(r"CreateCircleByRadius\b", text))


def claimed_holes(changes, tree) -> int:
    """How many holes THIS turn's own steps say they will cut.

    The gate's hole check compares the model's own claim against the solid
    SolidWorks built (2026-11-25, runs/probe_feature_count): a step that drew
    six circles and cut one is internally inconsistent, and the face /
    circular-edge counts are the only interior shape the gate can read
    (the radius is not readable on this machine, so no rule claims more).

    Counted only over the steps THIS turn adds (the same walk
    ``removes_material_only`` uses): circles drawn by earlier, already-recorded
    turns are in the previous measurement, not in this claim.  COM steps
    contribute their ``CreateCircleByRadius`` calls, with the BOUND of a
    ``for ... in range(literal)`` loop multiplied in (_com_circle_claim --
    the knowledge base's 36-hole recipe is a loop, not 36 literal calls);
    MCP steps contribute their ``draw_circle`` calls when the step cuts
    through material.  A step that cuts without drawing circles (a pocket,
    a notch) claims zero holes: the face it still owes the gate (+1) comes
    from the cut_only floor in check_plan, not from this count, and a step
    mixing in a fillet or chamfer claims nothing (its circles are surface
    edges, not holes).
    """
    ch = changes or {}
    if ch.get("rewrote") or ch.get("dropped") or ch.get("replaced") is not None:
        return 0
    added = ch.get("added") or []
    if not added:
        return 0
    steps = (tree or {}).get("script_steps") or []
    want = set(int(n) for n in added)
    seen = 0
    total = 0
    for step in steps:
        if int(step.get("n") or 0) not in want:
            continue
        seen += 1
        kind = str(step.get("kind") or "")
        if kind == "com":
            code = str(step.get("code") or "")
            # A cut without circles (a pocket, a notch) claims zero holes:
            # the floor it still owes the gate (+1 face) comes from the
            # cut_only flag in check_plan, not from this count.  A loop of
            # calls counts its bound, not just the literal calls.
            total += _com_circle_claim(code)
        else:
            # mcp step: the circles its sketch drew, when the step actually
            # cut through material.  Fillets and chamfers also remove material
            # and also create circles -- but those circles are edges of a
            # surface, not holes, so a step mixing one in claims nothing.
            calls = [str(t) for t, _a in (step.get("calls") or [])]
            if ("cut_extrude" in calls
                    and "fillet_edges" not in calls
                    and "chamfer_edges" not in calls):
                total += calls.count("draw_circle")
    # every counted step is a cut: with zero circles claimed the claim stays
    # 0, which is what the warning's "claims N holes" wording wants.
    return total


def check_plan(plan, tree, sentence=None, prev_mm3=None,
               prev_measured=None) -> dict:
    """Validate one answer against the step model.  -> normalised plan.

    ``sentence`` (2026-11-16) is the user's own line, passed on for the
    requirement fallback: a build answer that omits the requirement line no
    longer hard-refuses -- the user's sentence takes its place and the card
    marks it as a substitute.  The fallback is WITHHELD when an annotation
    note is in play (the plan re-planned from "改成 45°" must carry the
    AMENDED requirement, and echoing the original sentence would lie), so
    the caller only passes sentence on the first answer of a turn.
    """
    if not isinstance(plan, dict):
        raise ScriptRefusal("计划不是对象：%r" % (plan,))
    intent = str(plan.get("intent") or "build").strip().lower()
    if intent not in INTENTS:
        raise ScriptRefusal("intent 必须是 %s 之一，收到 %r"
                            % ("/".join(INTENTS), plan.get("intent")))
    out = {"intent": intent, "say": str(plan.get("say") or ""),
           "inferred": [str(x) for x in (plan.get("inferred") or [])]}
    # ``requirement`` is what the CARD shows as the need being signed off.
    # It is mandatory for a build: the whole point of the annotation loop is
    # that "改成 45°" must show up as a changed requirement line, and a model
    # that only edits code leaves the person unable to check it.
    requirement = str(plan.get("requirement") or "").strip()
    if intent == "build" and not requirement:
        if sentence:
            # First answer of a plain sentence: the model dropped the field,
            # not the fact.  Fall back to the user's own words so the card
            # still shows a checkable requirement line instead of a refused
            # turn; the card says plainly that it is a substitute.
            requirement = str(sentence).strip()
            out["inferred"].append("需求行由用户原句代替（模型未写 requirement），请核对")
        else:
            raise ScriptRefusal(
                "build 必须给 requirement：把这一句理解成的**完整需求**写成一"
                "句话（含用户给的每个关键数字），它会显示在卡片第一行供人核对")
    if requirement:
        out["requirement"] = requirement
    # `title` (2026-11-23): a short, human name for the PART, shown in the
    # session list.  Optional and additive -- a plan without it changes
    # nothing, and the session's own title (set at creation) stays the
    # fallback.  Sanitised here rather than in the page: a model that writes
    # a 200-character sentence must not push everything else out of the list.
    title = " ".join(str(plan.get("title") or "").split())
    if title:
        out["title"] = title[:40]
    if intent in ("clarify", "gap", "chat"):
        for key in ("clarify", "gap"):
            if plan.get(key) is not None:
                out[key] = plan[key]
        return out
    if intent == "save_as":
        out["file"] = {"mode": "save_as",
                       "reason": str((plan.get("file") or {}).get("reason") or "")}
        return out
    if intent == "new_session":
        out["file"] = {"mode": "new_session",
                       "reason": str((plan.get("file") or {}).get("reason") or "")}
    # import_step (2026-11-12): "从 <path> 导入 STEP/零件，作为新任务".
    # The path is checked offline: a missing file must cost a refusal, not a
    # SolidWorks run.  The turn is 导入+量测 ONLY -- the file's content is not
    # in the model's context, so "导入 xx 再打 4 个孔" must be two
    # sentences; the early return below skips the "build must give a step"
    # check, which a pure import legally fails.  build AND new_session carry
    # it: the runner routes both to the new-task path (the import file owns
    # its own task, never the current one).
    import_path = str((plan.get("file") or {}).get("path") or "").strip()
    if intent in ("build", "new_session") and import_path:
        p = Path(import_path)
        if not p.is_file():
            raise ScriptRefusal("file.path 指向的文件不存在：%s" % import_path)
        ext = p.suffix.lower()
        if ext not in (".step", ".stp", ".sldprt"):
            raise ScriptRefusal(
                "file.path 只接受 .step / .stp / .sldprt，收到 %r" % ext)
        if (plan.get("steps") or plan.get("edit_step") is not None
                or plan.get("drop_last") or plan.get("rewrite") is not None):
            raise ScriptRefusal(
                "导入句只做 导入+量测（这一轮不开草图不动特征）："
                "对导入件做的修改放到下一句（intent=build）")
        import_tree = {"name": "import", "features": [], "expect": {},
                       "import_from": import_path,
                       "script_steps": [], "mode": "script"}
        out["file"] = {"mode": "import_step", "path": import_path,
                       "reason": str((plan.get("file") or {})
                                     .get("reason") or "")}
        out["gate"] = {"mode": "import_baseline"}
        out["steps"] = []
        out["applied"] = {"tree": import_tree,
                          "changes": {"added": [], "replaced": None,
                                      "dropped": False, "rewrote": False,
                                      "before": 0, "after": 0}}
        return out

    steps = plan.get("steps")
    if steps is not None and not isinstance(steps, list):
        raise ScriptRefusal("steps 必须是数组，收到 %r" % (steps,))
    edit = plan.get("edit_step")
    drop = bool(plan.get("drop_last") or False)
    rewrite = plan.get("rewrite")
    if not steps and edit is None and not drop and rewrite is None:
        raise ScriptRefusal("build 必须给出 steps / edit_step / drop_last / "
                            "rewrite 之一")
    if rewrite is not None and (steps or edit is not None or drop):
        raise ScriptRefusal("rewrite 是整表替换，不能再和 steps / edit_step / "
                            "drop_last 同时用")

    applied = apply_steps(tree, steps=steps, edit_step=edit, drop_last=drop,
                          rewrite=rewrite)
    # The whole resulting table, not just this turn's additions: a com step
    # may read what an earlier step defined, and an edit/rewrite must not leave
    # a step reading a name its replacement no longer defines.  This is offline
    # -- a typo costs a re-ask, not a SolidWorks replay.
    check_script_names(applied["tree"].get("script_steps"))
    check_cut_flips(applied["tree"].get("script_steps"))
    out["steps"] = steps or []
    out["edit_step"] = edit
    out["drop_last"] = drop
    if rewrite is not None:
        out["rewrite"] = rewrite
    out["changes"] = applied["changes"]

    if intent == "build":
        # An EMPTY result is legal: "把最后一步删掉" leaves a table of 0 steps,
        # and the card must be able to say so.  It is not a build the gate can
        # measure, so it gets its own gate mode instead of a fake volume.
        # import_step is the exception: "import this STEP" is usually a turn
        # that adds NO steps of its own -- the part IS the imported file -- so
        # an empty table there is the normal shape and must keep its gate.
        is_import = (bool(isinstance(out.get("file"), dict)
                          and out["file"].get("mode") == "import_step"))
        if not applied["tree"].get("script_steps") and not is_import:
            if plan.get("expect_mm3") not in (None, 0, 0.0):
                raise ScriptRefusal(
                    "这一轮把步骤表清空了，expect_mm3 只能是 0 或省略，收到 %r"
                    % (plan.get("expect_mm3"),))
            out["gate"] = {"mode": "empty", "allow_empty": True}
            out["applied"] = applied
            out["empty"] = True
            return out
        if plan.get("expect_mm3") is None and not is_import:
            raise ScriptRefusal(
                "build 必须给 expect_mm3（这一轮结束时整个零件的体积，mm³）："
                "没有它这一轮无法判断对错")
        if is_import:
            # Pure import turn: the model must not guess the file's volume.
            # expect_mm3 is optional here; the gate is import_baseline either
            # way, and the measurement of the file is what gets recorded.
            out["gate"] = {"mode": "import_baseline"}
            out["applied"] = applied
            return out
        expect, expr, problems = plan_volume(plan.get("expect_mm3"))
        if problems:
            raise ScriptRefusal("；".join(problems))
        if expect <= 0:
            raise ScriptRefusal("expect_mm3 必须大于 0，收到 %r" % expect)
        gate = {"mode": "point", "expect_mm3": expect,
                "tol_pct": _num(plan.get("expect_tol_pct", DEFAULT_TOL_PCT),
                                "expect_tol_pct")}
        if expr:
            # Carried on the gate so the CARD can show the formula the person
            # is signing, and so the evidence file can be audited later without
            # re-deriving anything.  Absent for a plain number: old sessions and
            # old answers stay byte-identical.
            gate["expect_expr"] = expr
        box = _check_bbox(plan.get("expect_bbox_mm"))
        if box:
            gate["expect_bbox_mm"] = box
            gate["bbox_tol_mm"] = _num(plan.get("bbox_tol_mm", 1.0),
                                       "bbox_tol_mm")
        if plan.get("single_solid") is False:
            gate["single_solid"] = False
        # A formula can be readable and still describe an impossible solid.  The
        # bound checked here is exact (a solid never exceeds its own bbox), so a
        # refusal means the plan contradicts itself -- worth one re-ask instead
        # of a wasted build that fails its own gate.  Measured 2026-11-18: four
        # of the five stable failures were exactly this.
        cut_only = removes_material_only(applied.get("changes"),
                                        applied.get("tree"))
        problems = check_plausible(
            expect, box,
            prev_mm3=prev_mm3,
            added_only=added_material_only(applied.get("changes"),
                                          applied.get("tree")),
            removed_only=cut_only)
        if problems:
            raise ScriptRefusal("；".join(problems))
        if cut_only and prev_mm3:
            # The gate re-checks this against the MEASURED volume after the
            # build: a cut that removed nothing (the tool travelled into air)
            # passes every formula check and SolidWorks reports no error,
            # so only a measured comparison can see it.  Both C441 and C446
            # (2026-11-19) removed exactly 0.0 and came out green.
            gate["prev_mm3"] = float(prev_mm3)
            gate["must_shrink"] = True
            gate["cut_miss_eps"] = CUT_MISS_EPS
        if prev_mm3 and not cut_only:
            # A MIXED turn (add + cut) still states how much its cut should
            # take, and that number can be off by an order of magnitude while
            # the total looks fine.  See check_gate: this only ever becomes a
            # WARNING, never a refusal.
            gate["prev_mm3_for_cut"] = float(prev_mm3)
        # The hole check's numbers (2026-11-25): how many faces THIS turn's
        # own cut steps claim to add, and the predecessor's face / circular-edge
        # counts the gate will compare against.  Both are optional: absent
        # (first turn, or the executor measured nothing) the check_gate block
        # is a no-op, exactly like the cut-miss keys above.  cut_only is the
        # natural guard -- a turn that adds a plate AND cuts holes nets out
        # positive and its face growth is not predictable from the claim.
        holes = claimed_holes(applied.get("changes"), applied.get("tree"))
        lm = prev_measured or {}
        if cut_only and holes:
            gate["claimed_holes"] = holes
            gate["expect_face_delta"] = holes
        elif cut_only:
            # A cut-only step must still add at least one face (a pocket, a
            # notch): the floor keeps the refusal reachable even when the
            # step drew no circles at all.
            gate["expect_face_delta"] = 1
        if cut_only:
            if lm.get("faces") is not None:
                gate["prev_faces"] = int(lm["faces"])
            if lm.get("circles") is not None:
                gate["prev_holes"] = int(lm["circles"])
        out["gate"] = gate
    out["applied"] = applied
    return out


# --------------------------------------------------------------------------
# annotation reconciliation (B1): the person's number must reach the plan
# --------------------------------------------------------------------------
# The bug this closes: the annotation said "逆时针旋转 45 度", the card still
# planned 90 degrees with the original corners.  The note DID reach the prompt;
# nothing checked that the model actually used it.  This is a pure function on
# purpose -- no SolidWorks second is spent on it, and it is unit-testable.
_NUM = re.compile(r"(?<![A-Za-z0-9_.])(\d+(?:\.\d+)?)\s*"
                  r"(?:°|度|mm|毫米|cm|个|根|条|处|mm³|%|孔|等分|等份)?")


def annotation_numbers(text) -> list:
    """Every number the annotation asks for, in order, as floats."""
    found = []
    for m in _NUM.finditer(str(text or "")):
        try:
            value = float(m.group(1))
        except (TypeError, ValueError):
            continue
        if value not in found:
            found.append(value)
    return found


def _plan_numbers(plan) -> list:
    """Every number the plan mentions: the requirement line, the step args,
    and the COM code.  String comparison is not enough -- 45 vs 45.0 must
    match, and 90 must not match 45."""
    chunks = [str(plan.get("requirement") or "")]
    for key in ("steps", "rewrite", "edit_step"):
        if plan.get(key) is not None:
            chunks.append(json.dumps(plan[key], ensure_ascii=False, default=str))
    for key in ("expect_mm3", "expect_bbox_mm"):
        if plan.get(key) is not None:
            chunks.append(json.dumps(plan[key], ensure_ascii=False, default=str))
    return annotation_numbers(" ".join(chunks))


def check_annotation(annotation, plan) -> list:
    """-> the annotation numbers the plan does NOT contain (empty = faithful).

    A number matches when the plan's corpus contains the same VALUE (1e-6
    tolerance), which is what "the model really used 45" means.  It is
    deliberately blind to WHERE the number sits (requirement / args / code):
    a number used only in a comment would still be a lie, and the card shows
    both the requirement line and the steps, so the person can see it.
    """
    wanted = annotation_numbers(annotation)
    if not wanted:
        return []
    have = _plan_numbers(plan)
    missing = []
    for value in wanted:
        if not any(abs(value - other) <= 1e-6 for other in have):
            missing.append(value)
    return missing


def _fmt_num(value) -> str:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return str(value)
    return ("%d" % f) if f == int(f) else ("%g" % f)


def annotation_card_line(missing, annotation) -> str:
    nums = "、".join(_fmt_num(v) for v in missing)
    return ("批注里的这些数字没有出现在计划里：%s（批注原文：%s）。"
            "批注改的数字必须真的画进 steps/code 里，不能只改说法。"
            % (nums, str(annotation or "").strip()[:120]))



# --------------------------------------------------------------------------
# the station
# --------------------------------------------------------------------------
async def _ask(cfg, messages, chat):
    out = await chat(cfg, messages, [])
    msg = (out or {}).get("message") or {}
    return ((msg.get("content") or ""), (out or {}).get("usage") or {},
            (out or {}).get("reasoning") or "")


def _merge_usage(a, b):
    a = dict(a or {})
    for key, value in (b or {}).items():
        try:
            a[key] = int(a.get(key) or 0) + int(value or 0)
        except (TypeError, ValueError):
            a[key] = value
    return a


async def plan_script_turn(cfg, sentence, session, chat=None, retry_ok=True,
                           extra_note=None, note_kind="system") -> dict:
    """One planning call -> a validated step plan.  Same return contract as
    ``sw_planner.plan_turn`` so the web runner needs no second path::

        {"intent": "build", "steps": [...], "changes": {...}, "say": ...,
         "inferred": [...], "verdict": {"status": "ok", "tree": {...},
                                        "gate": {...}, "inferred": [...]}}

    The model is asked once more ONLY when the answer was structurally
    invalid (unparseable JSON, a non-ASCII code block, a step that does not
    compile, a missing expect_mm3).  A second failure is a card, not a third
    call -- the same two-attempt contract as the primitives station.
    """
    if chat is None:
        raise ScriptRefusal("plan_script_turn needs the repo's chat function")
    tree = (session or {}).get("tree") or {}
    messages = build_messages(sentence, session, extra_note=extra_note,
                              note_kind=note_kind)
    # What went in and how long it took, carried on the plan itself: the
    # runner copies it into ``replay.json`` (``tree.prompt``) and the turn's
    # timing block, so "why was this turn slow" is answered from disk.
    _t0 = time.time()
    _inj = dict(_INJECTED)
    _calls = [0]

    def _stamp(out):
        if isinstance(out, dict):
            out.setdefault("prompt", _inj)
            out["t_plan_s"] = round(time.time() - _t0, 2)
            out["attempts"] = _calls[0]
        return out

    _calls[0] += 1
    answer, usage, reasoning = await _ask(cfg, messages, chat)
    for attempt in (1, 2):
        try:
            raw_plan = parse_plan(answer)
            # First attempt: the user's sentence backs the requirement
            # fallback (check_plan).  An annotation re-plan (note_kind=user)
            # holds the fallback: that answer's requirement is the AMENDED
            # one, and echoing the original sentence would lie.
            fb = None if (note_kind == "user" and extra_note) else sentence
            plan = check_plan(
                raw_plan, tree, sentence=fb,
                prev_mm3=((session or {}).get("last_measured") or {})
                .get("volume_mm3"),
                prev_measured=(session or {}).get("last_measured"))
            # The person's annotation must be IN the answer, not just in the
            # prompt.  Same two-attempt contract as a structural refusal: one
            # re-ask carrying the missing numbers, then a card.
            if note_kind == "user" and extra_note:
                missing = check_annotation(extra_note, raw_plan)
                if missing:
                    raise ScriptRefusal(annotation_card_line(missing,
                                                             extra_note))
        except ScriptRefusal as exc:
            if attempt == 2 or not retry_ok:
                return _stamp({"intent": "refused", "problems": [str(exc)],
                               "card": exc.card, "raw": str(answer)[:1200],
                               "usage": usage, "reasoning": reasoning})
            # The re-ask must still be ABOUT THE ANNOTATION.  Measured
            # 2026-11-11: a first answer that ignored "改成 3 个" was re-asked
            # with the refusal alone, and the second answer ignored the note
            # again -- it re-planned the original "2 个" from the sentence.
            # Keeping the person's note in the prompt (and the problems after
            # it) is what makes the second answer a correction of THIS note.
            if note_kind == "user" and extra_note:
                retry_note = ("用户在卡片上批注（这条才是要改的东西）：%s\n\n"
                              "上一版计划被拒绝，原因：%s"
                              % (str(extra_note), str(exc)))
            else:
                retry_note = str(exc)
            messages = build_messages(sentence, session,
                                      extra_note=retry_note,
                                      note_kind=("user" if (note_kind == "user"
                                                            and extra_note)
                                                 else "system"))
            _calls[0] += 1
            answer2, usage2, reasoning2 = await _ask(cfg, messages, chat)
            usage = _merge_usage(usage, usage2)
            reasoning = reasoning + "\n---\n" + (reasoning2 or "")
            answer = answer2 if answer2.strip() else answer
            continue

        plan["usage"] = usage
        plan["reasoning"] = reasoning
        if note_kind == "user" and extra_note:
            # the card shows the annotation next to the requirement line, so
            # the person sees "I asked for this" and "the plan says that" side
            # by side, in the same place every round.
            plan["annotation"] = str(extra_note)
        if plan["intent"] in ("clarify", "gap", "chat"):
            return _stamp(plan)
        if plan["intent"] == "save_as":
            return _stamp(plan)
        applied = plan.pop("applied")
        plan["verdict"] = {"status": "ok", "tree": applied["tree"],
                           "gate": plan.get("gate") or {},
                           "inferred": plan.get("inferred") or [],
                           # The short part name (2026-11-23) rides the
                           # verdict because that is the dict the runner hands
                           # to sw_rebuild.record -> sw_session.record_turn,
                           # which is the only place allowed to rename a
                           # session.  Absent = no rename, same as before.
                           "title": plan.get("title"),
                           "changes": applied["changes"]}
        return _stamp(plan)
    return {"intent": "refused", "problems": ["unreachable"], "card": {},
            "raw": ""}


# --------------------------------------------------------------------------
# the card
# --------------------------------------------------------------------------
def _step_lines(step, indent="  ") -> list:
    n = step.get("n")
    kind = "MCP" if step.get("kind") == "mcp" else "COM"
    lines = ["%d. [%s] %s" % (n, kind, step.get("label") or "")]
    if step.get("kind") == "mcp":
        for tool, args in step.get("calls") or []:
            lines.append("%s%s %s" % (indent, tool,
                                      json.dumps(args, ensure_ascii=False)))
    else:
        code = str(step.get("code") or "").splitlines()
        shown = code[:MAX_CODE_LINES]
        lines.append(indent + "```python")
        lines += [indent + row for row in shown]
        if len(code) > len(shown):
            lines.append(indent + "...（还有 %d 行，完整代码在证据文件里）"
                         % (len(code) - len(shown)))
        lines.append(indent + "```")
    return lines


def card_body(plan, include_requirement=True) -> str:
    """Sections 1-3 of the card: the model, the requirement, the text part.

    With ``include_requirement=False`` this is the TEXT REGION the page
    shows above the code boxes: the model heading, what changed, the gates,
    the inferred parameters, the say -- but NOT the requirement line (the
    page renders that with its own red diff) and NOT the annotation line.
    """
    applied = plan.get("verdict") or {}
    changes = applied.get("changes") or plan.get("changes") or {}
    file = plan.get("file") or {}
    rows = ["本轮所建模型", ""]

    # import_step: this turn's "model" IS a file the person named.  Say so
    # on the card -- the requirement line then reads against the import, not
    # against nothing.
    if file.get("mode") == "import_step":
        rows.append("导入文件：%s" % file.get("path"))
        rows.append("这一轮只做导入 + 量测基线 + 导出，不新增任何特征；"
                    "下一轮起在它上面正常建模。")
        rows.append("")

    requirement = plan.get("requirement")
    annotation = plan.get("annotation")

    delta = []
    if changes.get("rewrote"):
        delta.append("整表重写（所有步骤按这一轮的变换重新生成）")
    if changes.get("dropped"):
        delta.append("删掉最后一步")
    if changes.get("replaced"):
        delta.append("替换第 %d 步" % int(changes["replaced"]))
    if changes.get("added"):
        delta.append("新增第 %s 步" % "、".join(str(n) for n in changes["added"]))

    if include_requirement:
        if requirement:
            rows.append("需求：%s" % requirement)
            rows.append("")
        if annotation:
            rows.append("你的批注：%s" % annotation)
            rows.append("")
        if delta:
            rows.append("相对上一版：%s（步骤数 %s → %s）"
                        % ("；".join(delta), changes.get("before"),
                           changes.get("after")))
            rows.append("")
    else:
        if delta:
            rows.append("相对上一版：%s（步骤数 %s → %s）"
                        % ("；".join(delta), changes.get("before"),
                           changes.get("after")))
            rows.append("")

    gate = applied.get("gate") or plan.get("gate") or {}
    if gate.get("mode") == "import_baseline":
        # The import turn's gate checks nothing numeric: whatever the file
        # measures IS the baseline.  The card says that out loud instead of
        # a volume gate that would refuse a legitimate import.
        rows.append("闸门：导入基线 -- 量到的体积 / 实体数 / 包围盒即基线，"
                    "下一轮按它规划")
    if gate.get("mode") == "empty":
        # "把最后一步删掉" is legal; the card must say what that means instead
        # of showing a volume gate that would refuse it.
        rows.append("这一轮会清空步骤表 → 空零件（bodies=0，不能导出给 "
                    "Abaqus，但这一步照做）。")
    if gate.get("mode") == "point":
        rows.append("体积闸门：精确 %.1f mm³（容差 %.2f%%）"
                    % (float(gate.get("expect_mm3") or 0),
                       float(gate.get("tol_pct") or 0)))
    if gate.get("expect_bbox_mm"):
        rows.append("包围盒闸门：%s（±%.1f mm）"
                    % (gate["expect_bbox_mm"], float(gate.get("bbox_tol_mm") or 1.0)))
    if gate.get("mode") == "empty":
        rows.append("实体要求：这一轮不要求实体（空零件是这一轮的正确结果）")
    else:
        rows.append("实体要求：%s"
                    % ("ONE 实体（互相重叠的拉伸会自动合并）"
                       if gate.get("single_solid", True)
                       else "允许多实体（这一轮不要求合并，但还不能进 Abaqus）"))

    if plan.get("inferred"):
        rows += ["", "我替你补的参数（可以改）"]
        rows += ["- %s" % one for one in plan["inferred"]]
    if plan.get("say"):
        rows += ["", plan["say"]]
    if changes.get("rewrote"):
        rows += ["", "整表重写说明：这一句是要把整个零件做一个整体变换，而 SolidWorks 的"
                     "旋转/平移 API 不可用（实测），所以只能按变换后的坐标把零件"
                     "重新画一遍——历史上限不变，结果就是这一张表。"]
    return "\n".join(rows)


def card_text(plan) -> str:
    """The TEXT REGION above the code boxes (no requirement / no annotation).

    The page renders the requirement with its own red diff and the annotation
    as its own line, so this is everything the card says EXCEPT those two and
    the code.  A CLI / fallback that wants the whole card uses card_markdown.
    """
    return card_body(plan, include_requirement=False)


def card_markdown(plan) -> str:
    """What the human signs, in the fixed page order (2026-11-12 spec):

    1. 本轮所建模型 -- the part itself: the requirement, what changed,
       the gates it must pass;
    2. 文字部分 -- the annotation, the inferred parameters, the say;
    3. 代码 -- last, so the geometry the model wrote is read only AFTER
       the person has signed what it means.

    Plain lines, no markdown asterisks: the card is shown verbatim in the
    page's text regions, and a stray ** was the exact ugliness this
    ordering exists to remove.
    """
    intent = plan.get("intent")
    if intent == "clarify":
        return "需要你补一个尺寸\n\n%s" % plan.get("clarify")
    if intent == "gap":
        gap = plan.get("gap") or {}
        rows = ["这个需求目前的脚本通道做不到：", ""]
        rows.append("想要：%s" % gap.get("wanted", "?"))
        rows.append("缺什么：%s" % "；".join(gap.get("missing") or []))
        if gap.get("why"):
            rows.append("为什么不能近似：%s" % gap["why"])
        if gap.get("alternative"):
            rows.append("可接受的替代：%s" % gap["alternative"])
        return "\n".join(rows)
    if intent == "refused":
        return ("计划被拒绝，这一轮什么都没建：\n\n- %s"
                % "\n- ".join(plan.get("problems") or ["?"]))
    if intent == "chat":
        return plan.get("say") or ""
    if intent == "save_as":
        return ("这一轮不建模（步骤表不变），只把当前 part.step 另存一份。\n\n"
                "%s" % (plan.get("say") or ""))

    applied = plan.get("verdict") or {}
    tree = applied.get("tree") or {}
    body = card_body(plan)

    # 代码在文字之后：几何是签完字才读的部分。
    rows = [body, ""]
    for step in steps_of(tree):
        rows += _step_lines(step)
        rows.append("")
    rows += ["建完以后再检查：实体数 + 体积闸门 + STEP 内容。"]
    return "\n".join(rows)


# --------------------------------------------------------------------------
# failure archive -- the loop that makes the next turn better
# --------------------------------------------------------------------------
def record_failure(sentence, steps, error, measured=None, expect_mm3=None,
                   evidence_dir=None, tree=None, path=None) -> bool:
    """Append one failed build to the JSONL the prompt reads back.

    Never raises: an archive that can fail a turn is worse than no archive.
    The file is gitignored on purpose -- it is machine-local history, not a
    hand-authored fact.
    """
    target = Path(path or FAILURES)
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "sentence": str(sentence or ""),
           "steps": steps if steps is not None else steps_of(tree),
           "error": str(error or "")[:800],
           "measured": measured or None,
           "expect_mm3": expect_mm3,
           "evidence_dir": (Path(evidence_dir).as_posix()
                            if evidence_dir else None)}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        return True
    except OSError:
        return False


def abaqus_ready(measured) -> bool:
    """One solid body is the precondition for handing the part to Abaqus."""
    try:
        return int((measured or {}).get("bodies") or 0) == 1
    except (TypeError, ValueError):
        return False
