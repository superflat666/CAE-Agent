#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/run_qa.py -- pure logic, no CAE, no bridge, no model.

Run:  <venv python> agent/run_qa_selftest.py
Exit: 0 all checks pass, 1 otherwise.

What this suite is really protecting: the module answers from the checkpoint and
nothing else.  If it ever recomputes a number, re-judges a verdict or invents a
figure the record does not contain, the answer stops being a report of what
happened and becomes a second opinion -- which is exactly the failure knife 7
spent a whole slice removing from the report.
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
from pathlib import Path

import mesh_study as MS
import run_qa as QA
import workflow as WF

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


# --------------------------------------------------------------------------
# fixtures: the two real shapes, trimmed to the fields the reader uses
# --------------------------------------------------------------------------
def _levels_plate():
    return {
        "L0": {"status": "achieved", "note": "三档全部 COMPLETED（M1/M2/M3）"},
        "L1": {"status": "achieved"},
        "L2": {"status": "achieved", "verdict": "PASS", "metric": "KT_gross"},
        "L3": {"status": "achieved", "kind": "literature", "metric": "KT_gross",
               "measured": 3.0567564964294434, "anchor": 3.0234922222,
               "rel": 0.01100193808510587, "band": 0.02,
               "measured_source": "finest_raw"},
        "L4": {"status": "achieved", "max_rel": 0.0},
    }


def plate():
    return {
        "schema": 1,
        "run_id": "run_plate",
        "engine": "workflow",
        "status": "done",
        "created": "2026-10-28T11:44:00",
        "finished": "2026-10-28T11:46:06",
        "task_card": {"task_type": "plate_hole", "params": {
            "task_type": "plate_hole", "plate_len": 300.0, "plate_wid": 200.0,
            "thick": 10.0, "hole_dia": 20.0, "seed_part": 3.0, "seed_arc": 0.8,
            "sigma": 10.0,
            "material": {"name": "steel", "E": 2.1e11, "nu": 0.3, "rho": 7850.0}}},
        "study": {
            "tags": ["M1", "M2", "M3"], "reference": "M2",
            "rows": {
                "M1": {"tag": "M1", "elements": 3549, "nodes": 18500, "ok": True,
                       "reference": False,
                       "values": {"KT_gross": 2.9375375747680663,
                                  "U3_MIN_mm": -0.0002722339704632759}},
                "M2": {"tag": "M2", "elements": 7092, "nodes": 36457, "ok": True,
                       "reference": True,
                       "values": {"KT_gross": 3.011053466796875,
                                  "U3_MIN_mm": -0.00027213888824917376}},
                "M3": {"tag": "M3", "elements": 15996, "nodes": 77586, "ok": True,
                       "reference": False,
                       "values": {"KT_gross": 3.0567564964294434,
                                  "U3_MIN_mm": -0.000272228877292946}},
            },
            "verdict": {
                "verdict": "PASS", "primary": "KT_gross",
                "order": 1.2627896467971311, "order_trusted": False,
                "order_min_trusted": 1.4,
                "measured_source": "finest_raw",
                "measured_value": 3.0567564964294434,
                "extrapolated": 3.131857249736942,
                "metrics": {
                    "KT_gross": {"values": [2.9375375747680663, 3.011053466796875,
                                            3.0567564964294434],
                                 "trend": {"kind": "monotone"}, "order": 1.2627896467971311,
                                 "order_trusted": False, "band": 0.03,
                                 "band_judged": False, "band_ok": None,
                                 "extrapolated": 3.131857249736942},
                    "U3_MIN_mm": {"values": [-0.0002722339704632759,
                                             -0.00027213888824917376,
                                             -0.000272228877292946],
                                  "trend": {"kind": "oscillating"}},
                },
                "note": "KT_gross 单调 r=1.41/1.50 p=1.26 (阶数偏低，判据取最细档值)",
            },
        },
        "result_summary": {
            "status": "PASS", "status_detail": "",
            "metrics": {"primary": {"key": "KT_gross", "label": "KT_gross", "unit": "-",
                                    "value": 3.011053466796875},
                        "secondary": {"key": "U3_MIN_mm", "label": "U3_MIN", "unit": "mm",
                                      "value": -0.00027213888824917376}},
            "verification": {"level_achieved": "L4", "target_level": 4,
                             "chain_broken_at": None, "levels": _levels_plate()},
        },
        "history": [
            {"node": "N3", "status": "ok", "elapsed_s": 1.0},
            {"node": "N5", "status": "ok", "elapsed_s": 2.0},
            {"node": "N6", "status": "ok", "elapsed_s": 0.2},
            {"node": "N11", "status": "ok", "elapsed_s": 0.1},
        ],
        "flags": {"hitl_A": "approve", "hitl_B": "approve", "hitl_C": "approve"},
        "artifacts": {"report.md": "x", "archive.json": "y"},
    }


def cube():
    wf = plate()
    wf["run_id"] = "run_cube"
    wf["status"] = "deviation"
    wf["finished"] = "2026-10-28T11:48:09"
    wf["task_card"] = {"task_type": "cube_compression", "params": {
        "task_type": "cube_compression", "edge": 1.0, "pressure": 10000000.0,
        "material": {"name": "steel", "E": 2.1e11, "nu": 0.3, "rho": 7850.0}}}
    wf["study"] = {
        "tags": ["M1", "M2", "M3"], "reference": "M1",
        "rows": {
            "M1": {"tag": "M1", "elements": 64, "nodes": 425, "ok": True,
                   "reference": True,
                   "values": {"max_mises_Pa": 10684115.0,
                              "max_U_m": 4.762762546306476e-05}},
            "M2": {"tag": "M2", "elements": 216, "nodes": 1225, "ok": True,
                   "reference": False,
                   "values": {"max_mises_Pa": 12133887.0,
                              "max_U_m": 4.768440339830704e-05}},
            "M3": {"tag": "M3", "elements": 729, "nodes": 3700, "ok": True,
                   "reference": False,
                   "values": {"max_mises_Pa": 13921329.0,
                              "max_U_m": 4.771554813487455e-05}},
        },
        "verdict": {
            "verdict": "HARD_FAIL", "primary": "max_mises_Pa",
            "order": None, "order_trusted": None, "order_min_trusted": 1.4,
            "measured_source": "finest_raw", "measured_value": 13921329.0,
            "metrics": {
                "max_mises_Pa": {"values": [10684115.0, 12133887.0, 13921329.0],
                                 "trend": {"kind": "diverging"}},
                "max_U_m": {"values": [4.762762546306476e-05, 4.768440339830704e-05,
                                       4.771554813487455e-05],
                            "trend": {"kind": "monotone"}},
            },
            "note": "HARD_FAIL max_mises_Pa 发散 r=1.50/1.50",
        },
    }
    wf["result_summary"] = {
        "status": "DEVIATION",
        "status_detail": ("verification: L2 failed: max_mises_Pa diverging: the finer "
                          "step moved the value further than the coarser step"),
        "metrics": {"primary": {"key": "max_mises_Pa", "label": "max MISES",
                                "unit": "Pa", "value": 10684115.0},
                    "secondary": {"key": "max_U_m", "label": "max |U|",
                                  "unit": "m", "value": 4.762762546306476e-05}},
        "verification": {"level_achieved": "L1", "target_level": 2,
                         "chain_broken_at": "L2",
                         "levels": {
                             "L0": {"status": "achieved"},
                             "L1": {"status": "achieved"},
                             "L2": {"status": "failed", "verdict": "HARD_FAIL",
                                    "metric": "max_mises_Pa", "trend": "diverging"},
                             "L3": {"status": "unavailable",
                                    "reason": ("reference not applicable: preset "
                                               "'cube_structured_hex' is not flagged "
                                               "calibrated")},
                             "L4": {"status": "achieved", "max_rel": 9.19e-09},
                         }},
    }
    return wf


# --------------------------------------------------------------------------
def main():
    pol = WF.load_policy()

    # ---- routing: is this a question about a run, or a new task? ---------
    check("routing: the sentence that used to fail is a question",
          QA.looks_like_question("刚才这个是收敛了还是没收敛"))
    check("routing: a task is not a question",
          not QA.looks_like_question("算个 1m 立方体静力"))
    check("routing: a task ending in 吗 is still a task",
          not QA.looks_like_question("算个 2m 立方体行吗"))
    check("routing: '改成 20MPa' is an edit, not a question",
          not QA.looks_like_question("压力改成 20MPa 是不是更合理"))
    check("routing: greetings are not questions either (the router keeps them)",
          not QA.looks_like_question("你好"))

    # ---- topics ----------------------------------------------------------
    for text, want in (("收敛不收敛", "converge"), ("这个结果准不准", "accuracy"),
                       ("为什么没通过", "why"), ("验到第几级", "level"),
                       ("用的什么参数", "params"), ("跑了多少单元", "numbers"),
                       ("做了什么", "done"), ("下一步怎么办", "next"),
                       ("你说呢", "digest")):
        check("topic: %s -> %s" % (text, want), QA.detect_topic(text) == want,
              QA.detect_topic(text))

    # ---- trend vocabulary ------------------------------------------------
    # Every kind the judge can emit must have its own sentence here.  The lookup
    # is a .get() with a fallback, so a missing key does not crash -- it quietly
    # answers "档数不够，看不出走势", which is a DIFFERENT fact.  Knife 11 added
    # ``unsettled``; without this check it would have been described to the user
    # as "not enough levels" for ever.
    _missing = [k for k in MS.TRENDS if k not in QA.TREND_ZH]
    check("trend words: every kind the judge emits has its own sentence",
          not _missing, _missing)
    check("trend words: 'unsettled' is not described as 'unknown'",
          QA.TREND_ZH.get("unsettled") != QA.TREND_ZH["unknown"]
          and "分辨率下限" in QA.TREND_ZH.get("unsettled", ""),
          QA.TREND_ZH.get("unsettled"))

    # ---- the plate run: converged, low order, criteria on the finest value
    pf = plate()
    before = copy.deepcopy(pf)
    txt = QA.compose(pf, "converge", pol)
    check("plate/converge: says yes", "收敛：是" in txt, txt)
    check("plate/converge: quotes all three levels",
          "2.937538" in txt and "3.011053" in txt and "3.056756" in txt, txt)
    check("plate/converge: explains the low order",
          "1.26" in txt and "1.4" in txt, txt)
    check("plate/converge: says which number was judged",
          "最细档原值" in txt and "3.131857" in txt, txt)
    check("plate/converge: says the band was NOT judged",
          "带宽没有判" in txt, txt)
    check("plate/converge: reports the secondary metric too",
          "U3_MIN" in txt and "来回摆" in txt, txt)
    check("plate/converge: never mutates the checkpoint", pf == before)

    acc = QA.compose(pf, "accuracy", pol)
    check("plate/accuracy: anchor and deviation",
          "3.023492" in acc and "1.100%" in acc, acc)
    check("plate/accuracy: names the source of the compared number",
          "最细档原值" in acc, acc)
    lvl = QA.compose(pf, "level", pol)
    check("plate/level: all five levels listed",
          all(n + "：" in lvl for n in ("L0", "L1", "L2", "L3", "L4")), lvl)
    check("plate/level: no 'L' inside a Chinese ordinal",
          "第 L4 级" not in lvl, lvl)

    # ---- the cube run: diverging by design, no anchor --------------------
    cb = cube()
    ctxt = QA.compose(cb, "converge", pol)
    check("cube/converge: says no", "不是" in ctxt and "发散" in ctxt, ctxt)
    check("cube/converge: no order, and says why",
          "没有估阶数" in ctxt, ctxt)
    check("cube/converge: quotes the three peaks",
          "10.68 MPa" in ctxt and "12.13 MPa" in ctxt and "13.92 MPa" in ctxt, ctxt)
    check("cube/converge: quotes the design rationale from policy",
          "角点有应力集中" in ctxt, ctxt)
    why = QA.compose(cb, "why", pol)
    check("cube/why: names the level and the metric",
          "卡在 L2" in why and "max MISES" in why, why)
    check("cube/why: distinguishes deviation from crash",
          "退出码 6" in why, why)
    # Knife 15: a run whose mesh refused the comparison answers "how accurate"
    # with the refusal first, and answers "why" with the mesh rather than with
    # the criteria arithmetic -- otherwise the user goes looking for a reading
    # bug in a run that diverged.
    check("cube/accuracy: an authorised run says nothing about authorisation",
          "不作数" not in QA.compose(cb, "accuracy", pol),
          QA.compose(cb, "accuracy", pol))
    cb15 = cube()
    cb15["result_summary"]["deviation"] = {
        "primary": 0.005, "secondary": 0.08, "max_ratio": 8.0,
        "authorized": False, "auth_level": "L2", "mesh_verdict": "HARD_FAIL",
        "auth_why": "max_mises_Pa diverging"}
    acc15 = QA.compose(cb15, "accuracy", pol)
    check("cube/accuracy: the refusal comes before any percentage",
          acc15.index("先说授权") < acc15.index("0.500%") and "不作数" in acc15, acc15)
    why15 = QA.compose(cb15, "why", pol)
    check("cube/why: names the refused comparison, not just the exit code",
          "不作数" in why15 and "退出码 6" in why15, why15)
    clvl = QA.compose(cb, "level", pol)
    check("cube/level: the failed level carries a Chinese reason",
          "没通过（max MISES 判了发散）" in clvl, clvl)
    check("cube/level: the calibration sentence is Chinese",
          "没有标定参考值" in clvl and "is not flagged" not in clvl, clvl)

    # ---- params / numbers / digest --------------------------------------
    par = QA.compose(pf, "params", pol)
    check("plate/params: units are attached",
          "板长 300 mm" in par and "拉应力 10 MPa" in par, par)
    check("plate/params: material is spelled out",
          "钢（E 210 GPa" in par, par)
    num = QA.compose(pf, "numbers", pol)
    check("plate/numbers: element counts per level",
          "3549" in num and "7092" in num and "15996" in num, num)
    dig = QA.compose(cb, "digest", pol)
    check("digest: always answers something, never 'I cannot see it'",
          "你可以接着问" in dig and "看不到" not in dig, dig)

    # ---- the reader itself ---------------------------------------------
    check("answer(): a task is not answered from the checkpoint",
          QA.answer({"context_run_dir": None}, "算个 1m 立方体") is None)

    with tempfile.TemporaryDirectory() as td:
        run_dir = Path(td) / "run_x"
        run_dir.mkdir()
        (run_dir / "state.json").write_text(json.dumps(plate(), ensure_ascii=False),
                                            encoding="utf-8")
        got = QA.answer({"context_run_dir": str(run_dir)}, "刚才收敛了吗")
        check("answer(): reads the checkpoint it is pointed at",
              got is not None and "收敛：是" in got["text"], got)
        check("answer(): reports which run it read",
              got is not None and got["run_id"] == "run_plate", got)
        check("answer(): a missing run directory falls back to nothing",
              QA.answer({"context_run_dir": str(Path(td) / "missing"),
                         "repo_root": td}, "收敛了吗") is None)

    print("")
    print("RUN_QA_SELFTEST: %d passed, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
