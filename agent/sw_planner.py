#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The planning station: one user sentence + the current tree -> ops (JSON).

Why this module exists
----------------------
Everything downstream is deterministic: ``sw_session`` applies ops, ``sw_rebuild``
builds and gates them.  The only place a model's judgement enters is HERE, and
this module's job is to make that entrance as narrow as possible:

* the model reads ``knowledge/manual_sw.md`` -- the closed vocabulary, the
  placement semantics, the single-solid rule, the template for missing
  dimensions, and the "we cannot do this" list -- and nothing else about
  SolidWorks;
* the model reads the measured facts that mention what it is about to touch
  (``facts.search`` -- the first live consumer of that store);
* the model reads the CURRENT TREE as data, not prose;
* its answer is validated by ``cad_features.validate`` + ``sw_session.apply``
  BEFORE any rebuild starts, so an out-of-vocabulary or inconsistent plan
  becomes a typed card, never a half-built part.

The model never writes kernel code. That is the same contract the rest of this
repo follows (data, not scripts), and the reason it matters most here: a wrong
API call in SolidWorks returns ``None`` and says nothing (SW-002, SW-005).

Fallbacks, in order, so one bad model turn does not end a session:
1. JSON inside a ```json fence (models do this).
2. JSON with a leading sentence ("Sure, here is the plan: {...}").
3. The model's own retry, once, with the validation problems appended.
4. A typed refusal card -- never a guessed build.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import cad_features as CADF
import facts as FACTS
import sw_session as SS

HERE = Path(__file__).resolve().parent
MANUAL = HERE.parent / "knowledge" / "manual_sw.md"

#: The facts the planner always carries: the traps that silently produce a
#: wrong part.  Everything else is pulled in by keyword from the sentence.
ALWAYS_FACTS = ("SW-001", "SW-002", "SW-006", "SW-009", "SW-010", "GD-001")


class PlanRefusal(Exception):
    """The sentence cannot be turned into a runnable plan.  A normal outcome."""

    def __init__(self, message, card=None):
        Exception.__init__(self, message)
        self.card = card or {}


# --------------------------------------------------------------------------
# prompt
# --------------------------------------------------------------------------
SYSTEM_HEAD = """你是工业 CAE agent 的 SolidWorks 建模规划站。
你只做一件事：把用户这一句话，翻译成对当前特征树的增量操作（JSON）。

硬规则：
1. 只输出一个 JSON 对象。不要 markdown 代码块，不要前后解释。
2. 你只能使用手册第 3 节列出的原语和第 2 节列出的 ops。手册里没有的，返回
   intent="gap" 的缺口报告，绝不用近似几何冒充。
3. 每个特征必须有稳定的英文别名 as。后续句子靠它定位。
4. 所有特征最终必须是 ONE 实体（互相接触/重叠），否则该轮失败。
5. 用户没给的尺寸按手册第 5 节的模板补，并在 inferred 里逐条写明。
6. 体积期望 expect_mm3 只在你能精确求和时写（手册第 6 节）。
7. 你永远不写 SolidWorks/Python 代码，也不描述 API 调用。

================ 手册（唯一契约） ================
"""

SYSTEM_TAIL = """
================ 手册结束 ================
"""


def _read_manual() -> str:
    try:
        return MANUAL.read_text(encoding="utf-8")
    except OSError as exc:
        raise PlanRefusal("手册读不到：%s" % exc)


def _facts_block(text) -> str:
    """The measured facts relevant to this sentence, plus the always-on traps."""
    picked = []
    seen = set()
    for fid in ALWAYS_FACTS:
        try:
            one = FACTS.by_id(fid)
        except KeyError:
            continue
        picked.append(one)
        seen.add(fid)
    for one in FACTS.search(text, areas_=("solidworks", "gate", "units"), limit=6):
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


def build_messages(sentence, session, extra_note=None, note_kind="system") -> list:
    """The one request this station sends.  Pure -- testable without a model.

    ``extra_note`` carries a correction the model must address; ``note_kind``
    picks the wording: "system" (the internal validator's problems -- the old
    wording) vs "user" (the user's 批注 on the card -- '只改这几点，其余保持').
    """
    tree = (session or {}).get("tree") or {"name": "?", "features": [], "expect": {}}
    measured = (session or {}).get("last_measured") or None
    parts = [SYSTEM_HEAD, _read_manual(), SYSTEM_TAIL]
    fb = _facts_block(sentence)
    if fb:
        parts.append(fb)

    state = ["================ 当前会话 ================",
             "会话 id：%s" % (session or {}).get("id", "?"),
             "已完成轮数：%s" % (session or {}).get("turn", 0)]
    if not tree.get("features"):
        state.append("当前特征树是空的（这是这个零件的第 1 句）。")
    else:
        state.append("当前特征树（JSON，这是唯一真源）：")
        state.append(json.dumps({"features": tree.get("features")},
                                ensure_ascii=False, indent=1))
        if measured:
            state.append("上一轮实测：体积 %.1f mm³，包围盒 %s"
                         % (float(measured.get("volume_mm3") or 0.0),
                            measured.get("bbox_mm")))
        state.append("可用的别名：%s"
                     % (", ".join(SS._aliases(tree)) or "（无）"))
    if extra_note:
        state.append("")
        if note_kind == "user":
            state.append("用户在卡片上批注如下；请只按批注修改这些点，"
                         "其余保持不变：")
        else:
            state.append("上一版计划被拒绝，原因如下；请只修正这些点，"
                         "其余保持不变：")
        state.append(str(extra_note))
    state.append("================ 会话结束 ================")
    state.append("")
    state.append("用户这一句：%s" % sentence)
    state.append("")
    state.append("只输出 JSON。")

    return [{"role": "system", "content": "\n".join(parts)},
            {"role": "user", "content": "\n".join(state)}]


# --------------------------------------------------------------------------
# answer parsing -- tolerant of fences and a leading sentence, strict about
# the shape
# --------------------------------------------------------------------------
_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)


def parse_plan(text):
    """The JSON object in a model answer, or raise PlanRefusal with the reason."""
    raw = str(text or "").strip()
    if not raw:
        raise PlanRefusal("模型返回了空内容")
    candidates = []
    m = _FENCE.search(raw)
    if m:
        candidates.append(m.group(1).strip())
    candidates.append(raw)
    # last resort: the outermost {...}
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
    # Same measured distinction as sw_script.parse_plan (2026-12-07): a cut-off
    # answer and a non-answer need different actions.  The helper lives in
    # sw_script because the script trunk is what runs in production; imported
    # here rather than copied, so the two stations cannot drift.
    from sw_script import answer_was_cut_off
    if answer_was_cut_off(raw):
        raise PlanRefusal(
            "模型的答案被截断了（花括号没闭合，这不是「答了废话」，是没写完）："
            "前 200 字 %s —— 重试一次，或者加长 completion 预算"
            "（thinking_max_tokens），不要改提示词" % raw[:200])
    raise PlanRefusal("模型没有返回 JSON 对象（前 200 字）：%s" % raw[:200])


INTENTS = ("add", "edit", "move", "delete", "clarify", "gap", "chat")


def check_plan(plan) -> dict:
    """Validate one plan against the vocabulary and the session rules.

    ``sw_session.apply`` is the authority for "does this turn build"; this
    function is the earlier, cheaper gate that also accepts the three
    non-building intents (clarify / gap / chat).  Returns the plan with
    ``intent`` normalised; raises PlanRefusal with a card otherwise.
    """
    if not isinstance(plan, dict):
        raise PlanRefusal("计划不是一个对象", {"refusal": "invalid", "raw": str(plan)[:400]})
    intent = str(plan.get("intent") or "").strip().lower()
    ops = plan.get("ops")

    if intent == "clarify":
        if str(plan.get("clarify") or "").strip() == "":
            raise PlanRefusal("intent=clarify 但没说要补什么",
                              {"refusal": "invalid", "plan": plan})
        return {"intent": "clarify", "ops": [],
                "clarify": str(plan["clarify"]).strip(),
                "say": str(plan.get("say") or "").strip()}

    if intent == "gap":
        gap = plan.get("gap") or {}
        if not isinstance(gap, dict) or not gap.get("missing"):
            raise PlanRefusal(
                "intent=gap 但缺口报告没写 missing",
                {"refusal": "invalid", "plan": plan})
        return {"intent": "gap", "ops": [], "gap": gap,
                "say": str(plan.get("say") or "").strip()}

    if intent == "chat":
        return {"intent": "chat", "ops": [],
                "say": str(plan.get("say") or "").strip()}

    if intent not in ("add", "edit", "move", "delete"):
        raise PlanRefusal(
            "intent 必须是 %s 之一，收到 %r" % ("/".join(INTENTS), plan.get("intent")),
            {"refusal": "invalid", "plan": plan})

    file_mode, file_reason = _check_file_field(plan.get("file"))
    if file_mode == "save_as":
        # A save-as turn changes no geometry: ops must be empty, so the
        # intent/ops consistency below is the one place to prove it.
        if plan.get("ops"):
            raise PlanRefusal("file.mode=save_as 是纯文件操作：树不变，ops 必须为空"
                              "（另存一份 STEP 不产生新几何）",
                              {"refusal": "invalid_ops",
                               "plan": {"file": {"mode": "save_as"}}})
        return {"intent": "save_as", "ops": [],
                "inferred": [str(n) for n in (plan.get("inferred") or [])],
                "say": str(plan.get("say") or "").strip(),
                "file": {"mode": "save_as", "reason": file_reason}}

    problems = SS._check_op_shape(ops)
    if problems:
        raise PlanRefusal("ops 结构有问题：%s" % "; ".join(problems),
                          {"refusal": "invalid_ops", "problems": problems,
                           "plan": plan})
    # The intent names the turn's dominant op; a turn may legitimately carry a
    # support op (adding a web plate AND adding a plane), so this is a
    # consistency note, not a hard requirement -- but at least one op must
    # match the intent or the label is a lie on the card.
    kinds = [one.get("op") for one in ops]
    if intent not in kinds:
        raise PlanRefusal(
            "intent=%s 但 ops 里没有这个操作（实际：%s）"
            % (intent, ", ".join(sorted(set(kinds)))),
            {"refusal": "invalid_ops", "problems": ["intent/ops mismatch"],
             "plan": plan})
    if file_mode == "new_session":
        bad = [one.get("op") for one in ops
               if one.get("op") in ("edit", "move", "delete")]
        if bad:
            raise PlanRefusal("file.mode=new_session 但 ops 里引用了当前会话的"
                              "特征（%s）：新会话的新文件从空树开始，只能整件 add"
                              % ", ".join(bad),
                              {"refusal": "invalid_ops",
                               "plan": {"file": {"mode": "new_session"}}})
    out = {"intent": intent, "ops": ops,
           "inferred": [str(n) for n in (plan.get("inferred") or [])],
           "say": str(plan.get("say") or "").strip(),
           "file": {"mode": file_mode, "reason": file_reason}}
    return out


FILE_MODES = ("current", "new_session", "save_as")


def _check_file_field(file_field):
    """Validate the file-intent field (manual section 1.4); -> (mode, reason).

    Absent is ``current`` -- the default, which the card must still show so
    the user confirms "model in the current file" explicitly.  A malformed
    field or an unknown mode is a typed refusal: the two non-default modes
    are semantic commitments the runner executes (new file, extra export),
    so a guess here must never pass.
    """
    if file_field is None:
        return "current", ""
    if isinstance(file_field, str):
        file_field = {"mode": file_field}          # tolerate a bare mode word
    if not isinstance(file_field, dict):
        raise PlanRefusal("file 字段不是对象：%r" % (file_field,),
                          {"refusal": "invalid", "plan": {"file": file_field}})
    mode = str(file_field.get("mode") or "current").strip().lower()
    reason = str(file_field.get("reason") or "").strip()
    if mode not in FILE_MODES:
        raise PlanRefusal("file.mode 必须是 %s 之一，收到 %r"
                          % ("/".join(FILE_MODES), mode),
                          {"refusal": "invalid", "plan": {"file": file_field}})
    return mode, reason


# --------------------------------------------------------------------------
# the station
# --------------------------------------------------------------------------
async def plan_turn(cfg, sentence, session, chat=None, retry_ok=True,
                    extra_note=None, note_kind="system") -> dict:
    """One planning call -> a validated plan.  Never raises for a model answer.

    ``chat`` is the repo's one LLM entry point (``cae_agent.llm_chat``),
    injected so a test can hand in a fake and so this module has no import
    cycle with the agent core.  ``cfg`` is any dict with base_url/model/api_key.

    ``extra_note`` (2026-11-11) seeds the FIRST request with a correction note
    -- the annotation loop's "re-plan this card" path hands in the user's
    批注 (note_kind="user") or the validator's problems (note_kind="system",
    the old wording).

    Returns one of::

        {"intent": "add|edit|move|delete", "ops": [...], "verdict": <apply()>}
        {"intent": "save_as", "ops": [...], "file": {"mode": "save_as"}}
        {"intent": "clarify"|"gap"|"chat", ...}       -- nothing is built
        {"intent": "refused", "problems": [...], "raw": ...}

    The model is asked once more ONLY when the first answer was structurally
    invalid (unparseable JSON, an op the vocabulary refuses) -- a retry with
    the problems appended.  A second failure is a card, not a third call.
    """
    if chat is None:
        raise PlanRefusal("plan_turn needs the repo's chat function")
    # Main trunk since 2026-11-11: the model writes SolidWorks operations.
    # The primitives vocabulary cannot express revolve / mirror / pattern /
    # cut, so the script station is the default; ``CAE_AGENT_SW_PLAN=primitives``
    # switches this one line back and nothing else changes.
    if str(cfg.get("sw_plan_mode") or "script") == "script":
        import sw_script as SWSC
        return await SWSC.plan_script_turn(cfg, sentence, session, chat=chat,
                                           retry_ok=retry_ok,
                                           extra_note=extra_note,
                                           note_kind=note_kind)
    messages = build_messages(sentence, session, extra_note=extra_note,
                              note_kind=note_kind)
    answer, usage, reasoning = await _ask(cfg, messages, chat)
    note = None
    for attempt in (1, 2):
        try:
            plan = check_plan(parse_plan(answer))
        except PlanRefusal as exc:
            if attempt == 2 or not retry_ok:
                return {"intent": "refused", "problems": [str(exc)],
                        "card": exc.card, "raw": str(answer)[:1200]}
            note = str(exc)
            messages = build_messages(sentence, session, extra_note=note)
            answer, usage2, reasoning2 = await _ask(cfg, messages, chat)
            usage = _merge_usage(usage, usage2)
            reasoning = reasoning + "\n---\n" + (reasoning2 or "")
            continue

        if plan["intent"] in ("clarify", "gap", "chat"):
            plan["usage"] = usage
            plan["reasoning"] = reasoning
            return plan

        # the real gate: apply the ops to a COPY of the tree and let the
        # session module validate the whole result.  Nothing here builds.
        verdict = SS.apply((session or {}).get("tree")
                           or {"name": "?", "features": [], "expect": {}},
                           plan["ops"], SS.prev_measurement(session))
        if verdict["status"] == "ok":
            plan["verdict"] = verdict
            plan["usage"] = usage
            plan["reasoning"] = reasoning
            return plan
        if attempt == 2 or not retry_ok:
            return {"intent": "refused", "problems": verdict["problems"],
                    "card": {"refusal": "invalid_ops",
                             "problems": verdict["problems"],
                             "plan": plan},
                    "raw": str(answer)[:1200]}
        note = "; ".join(verdict["problems"])
        messages = build_messages(sentence, session, extra_note=note)
        answer, usage2, reasoning2 = await _ask(cfg, messages, chat)
        usage = _merge_usage(usage, usage2)
        reasoning = reasoning + "\n---\n" + (reasoning2 or "")
    return {"intent": "refused", "problems": ["unreachable"],
            "card": {}, "raw": ""}


async def _ask(cfg, messages, chat):
    out = await chat(cfg, messages, [])
    msg = (out or {}).get("message") or {}
    return (msg.get("content") or ""), (out or {}).get("usage") or {}, \
           (out or {}).get("reasoning") or ""


def _merge_usage(a, b):
    a = dict(a or {})
    for key, value in (b or {}).items():
        try:
            a[key] = int(a.get(key) or 0) + int(value or 0)
        except (TypeError, ValueError):
            a[key] = value
    return a


# --------------------------------------------------------------------------
# the plan card (what the human sees before anything is built)
# --------------------------------------------------------------------------
def card_markdown(plan, describe=CADF.describe) -> str:
    """A short, honest card: what will be built, what was inferred, the gate."""
    intent = plan.get("intent")
    # A SCRIPT plan is a list of steps and code, not a list of features, so it
    # renders its own card (the person signing must see the code).  Detected by
    # the keys only the script station emits -- the primitives plan has "ops".
    if any(k in plan for k in ("steps", "edit_step", "drop_last", "changes")):
        import sw_script as SWSC
        return SWSC.card_markdown(plan)
    if intent == "clarify":
        return "需要你补一个尺寸\n\n%s" % plan.get("clarify")
    if intent == "gap":
        gap = plan.get("gap") or {}
        rows = ["这个词表做不到，需要先探针验证：", ""]
        rows.append("想要：%s" % gap.get("wanted", "?"))
        rows.append("缺什么：%s" % "；".join(gap.get("missing") or []))
        if gap.get("why"):
            rows.append("为什么不能近似：%s" % gap["why"])
        if gap.get("alternative"):
            rows.append("可接受的替代：%s" % gap["alternative"])
        if gap.get("next"):
            rows.append("下一步：%s" % gap["next"])
        return "\n".join(rows)
    if intent == "refused":
        return ("计划被拒绝，这一轮什么都没建：\n\n- %s"
                % "\n- ".join(plan.get("problems") or ["?"]))
    if intent == "chat":
        return plan.get("say") or ""

    verdict = plan.get("verdict") or {}
    if plan.get("intent") == "save_as":
        lines = ["这一轮不建模（树不变），只做一件事：", ""]
    else:
        lines = ["本轮所建模型", ""]
    for i, one in enumerate((plan.get("ops") or [])):
        alias = one.get("as") or (one.get("feature") or {}).get("as") or "?"
        kind = one.get("op")
        if kind == "add":
            feat = one.get("feature") or {}
            lines.append("%d. 新增 %s：%s" % (i + 1, alias, _one_feature(feat)))
        elif kind == "edit":
            lines.append("%d. 修改 %s：%s" % (i + 1, alias,
                                            json.dumps(one.get("changes"),
                                                       ensure_ascii=False)))
        elif kind == "move":
            lines.append("%d. 移动 %s 到 %s" % (i + 1, alias,
                                                json.dumps(one.get("where"),
                                                           ensure_ascii=False)))
        elif kind == "delete":
            lines.append("%d. 删除 %s" % (i + 1, alias))
    file = plan.get("file") or {}
    mode = str(file.get("mode") or "current")
    if mode == "current":
        lines.append("")
        lines.append("文件：在当前文件上建模（覆盖当前 part.step，不新建）")
    elif mode == "new_session":
        lines.append("")
        lines.append("文件：新建会话 / 新文件（当前零件保持不变）")
    elif mode == "save_as":
        lines.append("")
        lines.append("文件：另存一份新 STEP（树不变，不建模）")
    if file.get("reason"):
        lines.append("理由：%s" % file["reason"])
    gate = verdict.get("gate") or {}
    if gate.get("mode") == "point":
        line = ("体积闸门：精确 %.1f mm³（容差 %.2f%%）"
                % (float(gate.get("expect_mm3") or 0),
                   float(gate.get("tol_pct") or 0)))
        if gate.get("expect_expr"):
            # The model may give the volume as a formula (2026-11-18); showing
            # it turns "trust this number" into "check this formula".
            line += " = %s" % gate["expect_expr"]
        lines += ["", line]
    elif gate:
        lines += ["", "体积闸门：区间 [%.1f, %.1f] mm³（新特征可能与已建部分重叠，"
                      "所以只约束上下界）" % (float(gate.get("lo_mm3") or 0),
                                            float(gate.get("hi_mm3") or 0))]
    if plan.get("inferred"):
        lines += ["", "我替你补的参数（可以改）"]
        lines += ["- %s" % n for n in plan["inferred"]]
    if verdict.get("inferred"):
        lines += ["- %s" % n for n in verdict["inferred"]]
    if plan.get("say"):
        lines += ["", plan["say"]]
    if plan.get("intent") not in ("save_as", "clarify", "gap", "chat", "refused"):
        lines += ["", "建完以后再检查：ONE 实体 + 体积闸门 + STEP 内容。" ]
    return "\n".join(lines)


def card_text(plan, describe=CADF.describe) -> str:
    """The card's TEXT region (model + gates + inferred, no requirement line,
    no code boxes) -- what the page shows above the per-step code.  For a
    script plan this is sw_script's card without the requirement/code; the
    primitives plan is short enough to show whole, so it gets None there."""
    if any(k in plan for k in ("steps", "edit_step", "drop_last", "changes")):
        import sw_script as SWSC
        return SWSC.card_text(plan)
    return None


def _one_feature(feat) -> str:
    shape = feat.get("shape", "ring")
    if feat.get("op") == "plane":
        return "参考面，距 %s %.1f mm" % (feat.get("base"), float(feat.get("offset") or 0))
    if shape == "ring":
        return ("圆环 φ%.1f/φ%.1f × %.1f mm（%s）"
                % (2 * float(feat.get("r_outer") or 0),
                   2 * float(feat.get("r_inner") or 0),
                   float(feat.get("depth") or 0), feat.get("plane")))
    if shape == "disc":
        return "圆柱 φ%.1f × %.1f mm（%s）" % (2 * float(feat.get("r") or 0),
                                            float(feat.get("depth") or 0),
                                            feat.get("plane"))
    if shape == "rect":
        return "方块 %.1f×%.1f × %.1f mm（%s）" % (float(feat.get("w") or 0),
                                                float(feat.get("h") or 0),
                                                float(feat.get("depth") or 0),
                                                feat.get("plane"))
    if shape == "polygon":
        return "多边形 %d 点 × %.1f mm（%s）" % (len(feat.get("points") or []),
                                               float(feat.get("depth") or 0),
                                               feat.get("plane"))
    return shape
