#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Context view: what this run has done, what it has not, and why.

Why this is not a chat history
------------------------------
The workflow engine calls the model twice per run: once to turn a request into a
parameters card, once to turn a reviewer's note into a parameter edit.  Every
station in between is deterministic code.  So "context" here cannot mean "the
conversation so far" -- there is no conversation.  It means two real things:

  * how much text the ONE request actually carried (metered in ``cae_agent``),
  * what this pipeline has already done and what it deliberately skipped.

This module answers the second question, from the checkpoint only.  It is pure:
it reads a state dict and returns plain data, no files, no bus, no decisions.

The hard boundary
-----------------
The view may only append to text a HUMAN reads, plus a reference block for the
one moment the model needs history (answering an annotation).  It must never
touch the task card, the criteria, the verification levels or the mesh recipe:
knowledge may change how we SAY things, never how we COMPUTE them.  That is not
a promise, it is tested -- ``context_view_selftest`` runs ``prepare()`` twice,
with and without the view, and compares the frozen card byte for byte.
"""

from __future__ import annotations

SECTIONS = ("stations", "gaps", "gates", "ladder", "artifacts")

#: Verification levels in order, for the "achieved / target" sentence.
LEVELS = ("L0", "L1", "L2", "L3", "L4")

#: Statuses that mean "this rung did not claim anything".
_NOT_ACHIEVED = ("failed", "unavailable", "waived", "not_attempted")


def _node_name(policy, node):
    node = str(node or "")
    meta = ((policy or {}).get("nodes") or {}).get(node) or {}
    if meta.get("name"):
        return meta["name"]
    # Gates are not stations: their human name lives under ``hitl``.  Without
    # this a run parked at gate A would be reported as "HITL-A", which is the
    # checkpoint's spelling, not a person's.
    if node.startswith("HITL-"):
        key = node.split("-", 1)[1]
        title = (((policy or {}).get("hitl") or {}).get(key) or {}).get("title")
        if title:
            return title
    return node


def _verification(wf):
    rs = wf.get("result_summary") or {}
    v = rs.get("verification") or {}
    return v if isinstance(v, dict) else {}


#: English prefixes the verification module writes, and the Chinese handle a
#: reader needs.  Only the PREFIX is translated: whatever follows it is the
#: evidence itself and stays verbatim.  This is wording, not a judgement --
#: the status is still whatever ``verification`` said it was.
_REASON_ZH = (
    ("reference not applicable", "参考值不适用"),
    ("no reference value", "没有参考值"),
    ("not attempted", "没做到这一步"),
    ("the order could not be established", "阶数估不出来"),
    ("insufficient levels", "档数不够"),
    ("not enough levels", "档数不够"),
    ("HARD_FAIL", "硬失败"),
    ("SUSPECT", "可疑"),
    # NOT_ENOUGH used to be translated as "档数不够" (not enough levels).  That
    # was only ever one of its causes, and knife 11 added two more -- unequal
    # measured refinement ratios (our own seed schedule) and a sequence that
    # moves less than the resolution floor.  The sentence then contradicted
    # itself: "未达成: L2（档数不够：KT_gross 微动 r=1.34/1.47）" -- three levels
    # were run, and the reason printed right after says the levels were fine.
    # "判不了" is cause-neutral; whatever follows it is the evidence.
    ("NOT_ENOUGH", "判不了"),
)


def _reason_zh(text):
    """``"reference not applicable: preset 'x'…"`` -> ``"参考值不适用：preset 'x'…"``."""
    t = str(text or "").strip()
    if not t:
        return ""
    low = t.lower()
    for en, zh in _REASON_ZH:
        if low.startswith(en.lower()):
            rest = t[len(en):].lstrip(":： ").strip()
            return zh if not rest else "%s：%s" % (zh, rest)
    return t


def reason_zh(text):
    """Public alias: the module that answers run questions quotes reasons too.

    Kept as a function instead of exporting the leading-underscore name so the
    translation table stays in one place; run_qa must not grow a second copy.
    """
    return _reason_zh(text)


#: How a three-level study verdict is named when it has to sit inside a
#: sentence -- "（不作数：L2 判了发散/震荡）".  Knife 15.  This is not the verdict
#: itself (that lives in ``mesh_study.judge`` and ``verification.L2_VERDICT``);
#: it is the phrase a reader needs, kept here so the report and the QA answer
#: cannot name the same verdict two different ways.
_VERDICT_CLAUSE = {
    "PASS": "判了收敛",
    "HARD_FAIL": "判了发散/震荡",
    "SUSPECT": "判了存疑",
    "NOT_ENOUGH": "判不出结论",
}


def verdict_zh(verdict):
    """``"HARD_FAIL"`` -> ``"判了发散/震荡"``; unknown verdicts stay verbatim."""
    v = str(verdict or "").strip()
    if not v:
        return "判不了"
    return _VERDICT_CLAUSE.get(v) or ("判了 %s" % v)


def build(wf, policy=None):
    """The five-section snapshot.  Read-only: never mutates ``wf``."""
    wf = wf or {}
    policy = policy or {}

    # ---- 1. what ran -----------------------------------------------------
    items = []
    for h in (wf.get("history") or []):
        if not isinstance(h, dict):
            continue
        node = str(h.get("node") or "")
        items.append({"node": node, "name": _node_name(policy, node),
                      "status": str(h.get("status") or ""),
                      "elapsed_s": h.get("elapsed_s"), "detail": h.get("detail") or "",
                      "ts": h.get("ts")})
    elapsed = sum(float(i["elapsed_s"] or 0.0) for i in items)
    stations = {
        "total": len(items),
        "ok": sum(1 for i in items if i["status"] == "ok"),
        "failed": sum(1 for i in items if i["status"] not in ("ok", "")),
        "elapsed_s": round(elapsed, 1),
        "items": items,
    }

    # ---- 2. what was NOT done, and why ------------------------------------
    gaps = []
    v = _verification(wf)
    for name in LEVELS:
        row = (v.get("levels") or {}).get(name) or {}
        status = str(row.get("status") or "")
        if status in _NOT_ACHIEVED:
            # ``note`` first: it is the short human line the verification module
            # builds for the report; ``reason`` is the machine sentence.
            #
            # Knife 17 carries the status through.  ``waived`` belongs in this
            # list -- a reader must know a rung was never attempted -- but it is
            # not the same fact as ``failed``/``unavailable``, and calling all of
            # them "未达成" (not reached) told the shell package's reader that its
            # deliberately-waived L2 had been missed.  The split is done by the
            # two formatters below, from this field, so the JSON view and the
            # prose cannot disagree.
            gaps.append({"kind": "level", "what": name, "status": status,
                         "why": _reason_zh(row.get("note") or row.get("reason") or status)})
    broken = v.get("chain_broken_at")
    if broken:
        gaps.append({"kind": "chain", "what": "验证链断在 %s" % broken,
                     "why": "上一级没有达成，后面的级不再往上叠"})
    stt = wf.get("study") or {}
    for tag in (stt.get("tags") or []):
        row = (stt.get("rows") or {}).get(tag) or {}
        if row and not row.get("ok"):
            gaps.append({"kind": "level", "what": "网格档 %s" % tag,
                         "why": "这一档没有算出结果"})
    # Branches that were never entered.  Said out loud because "the repair ladder
    # never ran" and "the repair ladder ran and fixed nothing" are different
    # facts, and a report that omits both reads like the first.
    retry = wf.get("retry") or {}
    if not any(int(retry.get(k) or 0) for k in ("parse", "mesh", "solve")):
        gaps.append({"kind": "branch", "what": "重试",
                     "why": "解析 / 网格 / 求解三处预算都没用"})
    revise = wf.get("revise") or {}
    if not int(revise.get("rounds") or 0):
        gaps.append({"kind": "branch", "what": "改参",
                     "why": "确认点都是一次通过"})
    if not (wf.get("simulation") or {}).get("active"):
        gaps.append({"kind": "branch", "what": "人工故障注入",
                     "why": "这是一次真实运行，不是演练"})
    if (wf.get("study") or {}).get("family_restarts"):
        gaps.append({"kind": "branch",
                     "what": "网格族重建（%d 次）" % (stt.get("family_restarts") or 0),
                     "why": "单元族不对，整族重划"})

    # ---- 3. the gates ----------------------------------------------------
    flags = wf.get("flags") or {}
    # Order is CHRONOLOGICAL, not alphabetical: D (geometry, before the export)
    # sits between the card and the submit gate, so a reader sees the gates in
    # the order they were actually faced.  Any gate the policy declares but this
    # order does not know about is APPENDED rather than dropped -- the defect
    # this replaces was a hardcoded ("A", "B", "C") that silently omitted the
    # fourth gate from every report the moment one was added (measured
    # 2026-11-09: a knife-18 run passed four gates and the report printed two).
    hitl_meta = policy.get("hitl") or {}
    order = [k for k in ("A", "D", "B", "C") if k in hitl_meta]
    order += [k for k in hitl_meta if k not in order]
    gates = []
    for point in order:
        dec = flags.get("hitl_%s" % point)
        gates.append({"gate": point,
                      "title": (hitl_meta.get(point) or {}).get("title")
                               or ("确认点 %s" % point),
                      "decision": dec or "未到",
                      "by": flags.get("hitl_%s_by" % point) or ""})

    # ---- 4. the ladder ---------------------------------------------------
    ladder = {
        "achieved": v.get("level_achieved"),
        "target": v.get("target_level"),
        "broken_at": v.get("chain_broken_at"),
        "levels": [{"name": n,
                    "status": ((v.get("levels") or {}).get(n) or {}).get("status"),
                    "note": _reason_zh(((v.get("levels") or {}).get(n) or {}).get("note")
                                       or ((v.get("levels") or {}).get(n) or {}).get("reason")
                                       or "")}
                   for n in LEVELS],
    }

    # ---- 5. artifacts ----------------------------------------------------
    arts = [a for a in (wf.get("artifacts") or []) if isinstance(a, dict)]
    artifacts = {"n": len(arts), "names": [str(a.get("name") or "") for a in arts[:8]]}

    out = {
        "run_id": wf.get("run_id"),
        "task_type": ((wf.get("task_card") or {}).get("task_type")),
        "engine": wf.get("engine"),
        "status": wf.get("status") or ("running" if not wf.get("node_done") else "done"),
        "node": wf.get("node"),
        # N1/N2 (and gate A) run before the station loop, so they never reach
        # ``history``.  A run stopped there has an empty station list, and
        # "nothing ran yet" would be wrong -- say where it is instead.
        "stopped_at": {"node": wf.get("node"),
                       "name": _node_name(policy, wf.get("node")),
                       "done": bool(wf.get("node_done"))},
        "updated": wf.get("updated"),
        "stations": stations,
        "gaps": gaps,
        "gates": gates,
        "ladder": ladder,
        "artifacts": artifacts,
    }
    out["headline"] = _headline_from(out)
    return out


# --------------------------------------------------------------------------
# text: the three places a human (or the patching model) meets the history
# --------------------------------------------------------------------------
def _steps_phrase(st, stopped=None):
    if not st["total"]:
        name = str(((stopped or {}).get("name") or "")).strip()
        return ("停在「%s」站，还没有站点记录" % name) if name else "还没有开始执行"
    if st["failed"]:
        return "已执行 %d 站，其中 %d 站报错" % (st["total"], st["failed"])
    return "已执行 %d 站，全部成功" % st["total"]


def _ladder_phrase(lad):
    if not lad.get("achieved"):
        return "还没到判定"
    target = lad.get("target")
    tail = "（目标 %s）" % target if target not in (None, "") else ""
    if lad.get("broken_at"):
        return "验证到 %s%s，断在 %s" % (lad["achieved"], tail, lad["broken_at"])
    return "验证到 %s%s" % (lad["achieved"], tail)


#: Gate decisions, in Chinese, because a card is read by a person.
DECISION_LABEL = {"approve": "批准", "revise": "改参", "abort": "中止", "未到": "未到"}


def _decision_phrase(gate):
    return DECISION_LABEL.get(gate.get("decision"), gate.get("decision") or "-")


def _headline_from(view):
    """One sentence: how far this run got, and what it is waiting for."""
    bits = [_steps_phrase(view["stations"], view.get("stopped_at")),
            _ladder_phrase(view["ladder"])]
    # "Waiting for a human" is only true when the run is actually parked ON
    # that gate.  A later gate that was never reached is ``未到`` too -- but
    # after an abort nobody is waiting for anything, and saying otherwise
    # sends the reader looking for a card that does not exist.
    here = view.get("stopped_at") or {}
    waiting = [g for g in view["gates"]
               if g["decision"] == "未到" and not here.get("done")
               and str(here.get("node") or "").endswith("-" + g["gate"])]
    if waiting:
        bits.append("等人工确认：%s" % waiting[0]["title"])
    # Count only the level gaps: the chain break is a consequence of one of them
    # and is already named in the ladder phrase right before this.  A waived rung
    # is excluded (knife 17): it was removed from the chain by decision, so
    # nothing is owed -- counting it made "验证到 L3 / 目标 3；未达成 1 项" say the
    # run fell short of the level it actually reached.
    gaps = [g for g in view["gaps"]
            if g["kind"] == "level" and g.get("status") != "waived"]
    if gaps:
        bits.append("未达成 %d 项" % len(gaps))
    return "；".join(bits)


def headline(wf, policy=None):
    """``build()`` minus the sections, for callers that only want the sentence."""
    return _headline_from(build(wf, policy))


def card_lines(wf, policy=None, limit=6):
    """Lines appended to a confirmation card: what happened, what happens next.

    Text only.  It sits under the parameters a human is about to approve, so it
    has to stay short enough to read in one glance.
    """
    view = build(wf, policy)
    out = ["- 目前: %s" % view["headline"]]
    done = [i for i in view["stations"]["items"] if i["status"] == "ok"]
    if done:
        names = "、".join(i["name"] for i in done[-limit:])
        more = "…" if len(done) > limit else ""
        out.append("- 已做完: %s%s（共 %d 站，%.1f 秒）"
                   % (names, more, view["stations"]["total"],
                      view["stations"]["elapsed_s"]))
    gaps = [g for g in view["gaps"] if g["kind"] == "level"]
    if gaps:
        out.append("- 还没做: %s" % "；".join("%s（%s）" % (g["what"], g["why"])
                                            for g in gaps[:3]))
    return out


def prompt_lines(wf, policy=None, limit=6):
    """Reference block for the annotation-patch prompt.

    The model is about to edit a card it has never seen the history of.  Two
    failure modes this prevents: "reduce the pressure to 5" being applied to a
    card the reviewer already changed, and a note about a station that never ran
    being treated as if it had.  Numbers that live in the card are NOT repeated
    here -- the card itself is the input for those.
    """
    view = build(wf, policy)
    out = ["本次运行到目前为止（只作参考，不要照抄到参数里）：",
           "运行状态：%s" % view["headline"]]
    done = [i["name"] for i in view["stations"]["items"] if i["status"] == "ok"]
    if done:
        out.append("已完成的站：%s" % "、".join(done[-limit:]))
    gates = ["%s=%s" % (g["title"], _decision_phrase(g)) for g in view["gates"]
             if g["decision"] != "未到"]
    if gates:
        out.append("确认点：%s" % "，".join(gates))
    taught = [g for g in view["gaps"] if g["kind"] == "level"]
    if taught:
        out.append("还没做到：%s" % "；".join("%s（%s）" % (g["what"], g["why"])
                                            for g in taught[:3]))
    out.append("你只需要回答批注要改什么；上面这段不构成任何数值依据。")
    return out


def report_lines(wf, policy=None, limit=8):
    """The coverage paragraph of the report: what ran, what did not, why."""
    view = build(wf, policy)
    out = ["- 本次执行: %s" % view["headline"]]
    gates = ["%s %s" % (g["title"], _decision_phrase(g)) for g in view["gates"]
             if g["decision"] != "未到"]
    if gates:
        out.append("- 人工确认: %s" % "；".join(gates))
    gaps = view["gaps"]
    level_gaps = [g for g in gaps
                  if g["kind"] != "branch" and g.get("status") != "waived"]
    waived_gaps = [g for g in gaps if g.get("status") == "waived"]
    branch_gaps = [g for g in gaps if g["kind"] == "branch"]
    if level_gaps:
        out.append("- 未达成: %s" % "；".join("%s（%s）" % (g["what"], g["why"])
                                             for g in level_gaps[:limit]))
    # Knife 17: a waiver is a decision, and it has to be readable AS one.  Putting
    # it under "未达成" made a deliberate scope decision look like a miss; dropping
    # it altogether would hide that the claim is capped.  So it gets its own line,
    # with the words "不是没通过" in it.
    if waived_gaps:
        out.append("- 未做（不是没通过）: %s"
                   % "；".join("%s（%s）" % (g["what"], g["why"])
                              for g in waived_gaps[:limit]))
    if branch_gaps:
        out.append("- 未进入的分支: %s" % "；".join(g["what"] for g in branch_gaps))
    # Listing five names under "46 份" reads as if there were five.  Say how many
    # were left out -- the same defect as "KT 相对差 = -": a list that stops
    # without saying so is a claim.
    names = view["artifacts"]["names"]
    more = "" if len(names) <= 5 else "，另 %d 个" % (len(names) - 5)
    out.append("- 产物: %d 份（%s%s）" % (view["artifacts"]["n"],
                                        "、".join(names[:5]) or "-", more))
    return out
