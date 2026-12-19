#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/context_view.py -- pure logic, no CAE, no bridge.

Run:  <venv python> agent/context_view_selftest.py
Exit: 0 all checks pass, 1 otherwise.

The assertions that matter most are the last three, because they are about what
the view must NOT be able to do: change the frozen task card, change a gate's
decision, or stand in for a missing confirmation channel.  A "helpful" context
feature that quietly widens any of those would undo knife 2 and knife 5.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
import tempfile
from pathlib import Path

import context_view as CV
import state as st
import task_spec as TS
import workflow as WF

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


class FakeBus(object):
    def __init__(self):
        self.events = []
        self.run_id = "ctxselftest"

    def emit(self, typ, **fields):
        ev = dict(fields)
        ev["type"] = typ
        self.events.append(ev)

    def typed(self, typ):
        return [e for e in self.events if e["type"] == typ]


def _wf(done=8, failed=0, node="N6"):
    """A checkpoint with a plausible history, three gates, and a study gap."""
    order = ["N1", "N2", "N3", "N4a", "N4b", "N4c", "N5", "N6", "N7", "N8"]
    hist = []
    for i in range(done):
        hist.append({"node": order[i], "status": "ok" if i < done - failed else "fail",
                     "elapsed_s": 1.5, "detail": "", "ts": "2026-10-28T10:00:00"})
    wf = st.new_state("run_ctx", "plate", Path("."))
    wf["history"] = hist
    wf["node"] = node
    wf["flags"] = {"hitl_A": "approve", "hitl_A_by": "user",
                   "hitl_B": "revise", "hitl_B_by": "user"}
    wf["study"] = {"tags": ["M1", "M2", "M3"], "reference": "M2",
                   "rows": {"M1": {"tag": "M1", "ok": True}, "M2": {"tag": "M2", "ok": True},
                            "M3": {"tag": "M3", "ok": False}},
                   "family_restarts": 1}
    wf["result_summary"] = {"verification": {
        "level_achieved": "L1", "target_level": 3, "chain_broken_at": "L2",
        "levels": {"L0": {"status": "achieved"},
                   "L1": {"status": "achieved"},
                   "L2": {"status": "unavailable", "reason": "the order could not be established"},
                   "L3": {"status": "not_attempted"},
                   "L4": {"status": "not_attempted"}}}}
    wf["artifacts"] = [{"name": "mesh_report.json"}, {"name": "report_draft.md"}]
    return wf


def main():
    tmp = Path(tempfile.mkdtemp(prefix="ctxview_"))
    policy = WF.load_policy()

    # ---- 1. the five sections --------------------------------------------
    wf = _wf()
    before = json.dumps(wf, sort_keys=True, default=str)
    view = CV.build(wf, policy)
    check("build: the snapshot has all five sections",
          all(k in view for k in CV.SECTIONS), sorted(view))
    check("build: reading the checkpoint does not change it",
          json.dumps(wf, sort_keys=True, default=str) == before)
    check("build: stations are counted, retries and all",
          view["stations"]["total"] == 8 and view["stations"]["ok"] == 8
          and abs(view["stations"]["elapsed_s"] - 12.0) < 1e-9, view["stations"])
    check("build: each station carries the policy's Chinese name",
          view["stations"]["items"][0]["name"] == "意图解析"
          and view["stations"]["items"][3]["name"] == "材料赋性",
          view["stations"]["items"][:4])
    # The fixture's flags decide A and B only; D exists in the policy but was
    # never faced here, so it must read "未到" -- and it must sit BETWEEN them,
    # because that is when a person faces it.
    check("build: every policy gate is listed, chronologically, with its decision",
          [(g["gate"], g["decision"], g["by"]) for g in view["gates"]]
          == [("A", "approve", "user"), ("D", "未到", ""),
              ("B", "revise", "user"), ("C", "未到", "")],
          view["gates"])

    # knife 18: a fourth gate (D, before the export) joins the ladder.  Two
    # things must hold, and both were broken on 2026-11-09: the report must
    # SHOW every gate the policy declares, and it must show them in the order a
    # person faced them (D before B, not after C).  A hardcoded ("A","B","C")
    # printed two of four gates for a run that passed all four.
    pol4 = {
        "hitl": {"A": {"title": "任务卡确认"}, "B": {"title": "提交前确认"},
                 "C": {"title": "报告发布审核"}, "D": {"title": "导出前确认（几何）"}},
        "nodes": {},
    }
    four = _wf()
    four["flags"] = {"hitl_A": "approve", "hitl_D": "approve", "hitl_B": "approve",
                     "hitl_C": "approve"}
    four_view = CV.build(four, pol4)
    check("build: every gate the policy declares is listed, in the order faced",
          [g["gate"] for g in four_view["gates"]] == ["A", "D", "B", "C"],
          [g["gate"] for g in four_view["gates"]])
    gate_line = [ln for ln in CV.report_lines(four, pol4) if ln.startswith("- 人工确认")]
    check("report: the gate count in the text matches the gate count in the policy",
          gate_line and gate_line[0].count("；") == 3, gate_line)
    check("build: the ladder reports achieved / target / broken",
          view["ladder"]["achieved"] == "L1" and view["ladder"]["target"] == 3
          and view["ladder"]["broken_at"] == "L2", view["ladder"])
    gaps = view["gaps"]
    check("build: an undecided level and a failed mesh level both count as gaps",
          any(g["what"] == "L2" for g in gaps)
          and any("M3" in g["what"] for g in gaps), gaps)
    many = _wf()
    many["artifacts"] = [{"name": "a%d.json" % i} for i in range(8)]
    art_line = [ln for ln in CV.report_lines(many, policy) if ln.startswith("- \u4ea7\u7269")]
    check("report: a truncated artifact list says how many it left out",
          art_line and "\u53e6 3 \u4e2a" in art_line[0], art_line)

    check("build: a branch that never ran is named as such",
          any(g["kind"] == "branch" and g["what"] == "人工故障注入" for g in gaps), gaps)
    check("build: the headline says how far it got",
          "已执行 8 站" in view["headline"] and "L1" in view["headline"], view["headline"])
    check("build: a finished run does not claim to be waiting for a human",
          "等人工确认" not in view["headline"], view["headline"])
    check("build: the view knows which station the run sits on",
          (view.get("stopped_at") or {}).get("node") == wf["node"]
          and bool((view.get("stopped_at") or {}).get("name")),
          view.get("stopped_at"))

    # A run parked or aborted at gate A has NO station history: N1/N2 and the
    # gate itself run before the station loop.  Saying "还没有开始执行" there
    # would be false -- the card was built and a person answered it.
    early = _wf()
    early["history"] = []
    early["node"] = "HITL-A"
    early["node_done"] = True
    early["flags"] = {"hitl_A": "abort", "hitl_A_by": "web"}
    early["result_summary"] = {}
    open_view = CV.build(early, policy)
    check("build: a run stopped before the first station says where it stopped",
          "停在" in open_view["headline"] and "还没有开始执行" not in open_view["headline"],
          open_view["headline"])

    # Parked on a gate: the run is sitting ON it (node set, not done), which is
    # the only situation where a human is actually being waited for.
    parked = _wf()
    parked["node"] = "HITL-C"
    parked["node_done"] = False
    parked["flags"] = {"hitl_A": "approve", "hitl_A_by": "user",
                       "hitl_B": "approve", "hitl_B_by": "user"}
    parked_view = CV.build(parked, policy)
    check("build: a run parked on a gate names the gate it waits on",
          "等人工确认：报告发布审核" in parked_view["headline"],
          parked_view["headline"])
    check("build: a gate is named by its title, never by its id",
          "HITL-C" not in parked_view["headline"]
          and (parked_view.get("stopped_at") or {}).get("name") == "报告发布审核",
          parked_view.get("stopped_at"))

    # ---- 2. the three kinds of text --------------------------------------
    cards = CV.card_lines(wf, policy)
    check("card: says what is done and what is still open",
          any("已做完" in line for line in cards)
          and any("还没做" in line for line in cards), cards)
    check("card: stays short enough to read next to a card",
          len(cards) <= 4, cards)
    prompt = CV.prompt_lines(wf, policy)
    check("prompt: labels itself as reference, not as data",
          prompt[0].startswith("本次运行到目前为止") and "不构成任何数值依据" in prompt[-1], prompt)
    check("prompt: carries the decidable facts (stations and gates)",
          any("已完成的站" in line for line in prompt)
          and any("确认点" in line for line in prompt), prompt)
    report = CV.report_lines(wf, policy)
    check("report: has an execution line, a gates line and an artifact count",
          any(line.startswith("- 本次执行") for line in report)
          and any(line.startswith("- 人工确认") for line in report)
          and any(line.startswith("- 产物") for line in report), report)
    check("report: an unfinished level is reported, not smoothed over",
          any("未达成" in line for line in report), report)

    # ---- 2b. the reason translator is exported, once ---------------------
    # run_qa quotes the same reasons this module translates.  If it grew its own
    # copy of the table, a new reason would be translated in one place and leak
    # English in the other -- so the export is part of the contract, not a nicety.
    check("text: reason_zh is a public alias of the one table",
          callable(CV.reason_zh)
          and CV.reason_zh("reference not applicable: preset 'x' is not flagged calibrated")
              == CV._reason_zh("reference not applicable: preset 'x' is not flagged calibrated")
          and CV.reason_zh("deviation exceeds tol") == CV._reason_zh("deviation exceeds tol"),
          (CV.reason_zh("deviation exceeds tol"),))
    check("text: reason_zh leaves an unknown sentence alone instead of swallowing it",
          CV.reason_zh("something nobody translated") == "something nobody translated",
          CV.reason_zh("something nobody translated"))
    # Knife 11: NOT_ENOUGH has three causes and only one of them is a missing
    # level.  Translating the token as "档数不够" produced a sentence that
    # contradicted its own evidence -- "L2（档数不够：KT_gross 微动 r=1.34/1.47）"
    # on a run that had all three levels.  The token must stay cause-neutral;
    # the English phrases that DO mean "missing level" keep the specific words.
    check("text: NOT_ENOUGH is not translated as 'not enough levels'",
          "档数不够" not in CV.reason_zh("NOT_ENOUGH KT_gross 微动 r=1.34/1.47"),
          CV.reason_zh("NOT_ENOUGH KT_gross 微动 r=1.34/1.47"))
    check("text: a genuinely missing level still says so",
          CV.reason_zh("not enough levels") == "档数不够"
          and CV.reason_zh("insufficient levels") == "档数不够",
          (CV.reason_zh("not enough levels"), CV.reason_zh("insufficient levels")))

    # ---- 3. the view cannot move a number --------------------------------
    # Two prepares from identical state: one with the view wired as it ships,
    # one with card_lines silenced.  The frozen card must be byte-identical --
    # that is the whole boundary ("knowledge changes how we say it, never how we
    # compute it"), stated as an assertion instead of a promise.
    # The frozen card includes a creation timestamp. Hold the clock fixed for
    # this comparison so crossing a wall-clock second cannot cause a false
    # failure; the original full-card byte-equality assertions stay intact.
    from unittest.mock import patch
    with patch.object(st, "now_iso", return_value="2026-01-01T00:00:00"):
        spec = TS.default_spec()
        run_a = tmp / "with_view"
        run_a.mkdir()
        wf_a = st.new_state("run_a", "cube", run_a)
        bus_a = FakeBus()
        out_a = asyncio.run(WF.prepare({"run_dir": str(run_a), "auto_approve": True},
                                       wf_a, bus_a, spec, "default", policy=policy))
        real_card_lines = CV.card_lines
        CV.card_lines = lambda *a, **k: []
        try:
            run_b = tmp / "no_view"
            run_b.mkdir()
            wf_b = st.new_state("run_b", "cube", run_b)
            bus_b = FakeBus()
            out_b = asyncio.run(WF.prepare({"run_dir": str(run_b), "auto_approve": True},
                                           wf_b, bus_b, spec, "default", policy=policy))
        finally:
            CV.card_lines = real_card_lines
    card_a = json.dumps(wf_a.get("task_card"), sort_keys=True, ensure_ascii=False)
    card_b = json.dumps(wf_b.get("task_card"), sort_keys=True, ensure_ascii=False)
    check("boundary: the frozen task card is byte-identical with and without the view",
          card_a == card_b and out_a == out_b, (out_a, out_b))
    req_a = bus_a.typed("hitl.request")[0]
    req_b = bus_b.typed("hitl.request")[0]
    check("boundary: the card inside the HITL payload is identical too",
          json.dumps(req_a.get("payload", {}).get("card"), sort_keys=True) ==
          json.dumps(req_b.get("payload", {}).get("card"), sort_keys=True))
    check("boundary: the view shows up in the text the human reads",
          any("目前:" in str(x) for x in (req_a.get("payload", {}).get("lines") or []))
          and not any("目前:" in str(x) for x in (req_b.get("payload", {}).get("lines") or [])),
          req_a.get("payload", {}).get("lines"))

    # ---- 4. the view cannot weaken a gate --------------------------------
    run_c = tmp / "no_channel"
    run_c.mkdir()
    wf_c = st.new_state("run_c", "cube", run_c)
    wf_c["history"] = _wf()["history"]           # a full history to tempt a skip
    bus_c = FakeBus()
    out_c = asyncio.run(WF.prepare({"run_dir": str(run_c)}, wf_c, bus_c, spec, "default",
                                   policy=policy))
    check("gate: no confirmation channel still aborts, history or not",
          out_c.get("action") == "abort" and int(out_c.get("rc") or 0) == 5, out_c)
    check("gate: ... and the run is routed to a stop, not onward to the model",
          wf_c.get("node_next") == "N12"
          and (wf_c.get("flags") or {}).get("hitl_A") == "abort",
          (wf_c.get("node"), wf_c.get("node_next"), wf_c.get("flags")))
    check("gate: ... and the decision is recorded as nobody's",
          (wf_c.get("flags") or {}).get("hitl_A_by") == "none",
          (wf_c.get("flags") or {}))

    # A view that blows up must not block a gate either: the person keeps their
    # card, and the failure is a warning in the transcript.
    run_d = tmp / "broken_view"
    run_d.mkdir()
    wf_d = st.new_state("run_d", "cube", run_d)
    bus_d = FakeBus()

    def _boom(*_a, **_k):
        raise RuntimeError("view exploded on purpose")

    CV.card_lines = _boom
    try:
        out_d = asyncio.run(WF.prepare({"run_dir": str(run_d), "auto_approve": True},
                                       wf_d, bus_d, spec, "default", policy=policy))
    finally:
        CV.card_lines = real_card_lines
    check("gate: a broken view is a warning, not a blocked confirmation",
          out_d.get("action") == "continue"
          and any("上下文视图生成失败" in str(e.get("message") or "")
                  for e in bus_d.typed("notice")), (out_d, bus_d.typed("notice")))
    print("")
    print("CONTEXT_VIEW_SELFTEST: %d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        # Knife 17: this suite was once seen at 30/2 in a batch run and then ran
        # green 11 times in a row, so the failing names are the only thing that
        # makes a recurrence diagnosable without re-running the whole batch.
        print("CONTEXT_VIEW_SELFTEST failed: " + " | ".join(FAIL))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
