# -*- coding: utf-8 -*-
"""Turning finished case rows into the report a person reads at 8am.

Split from run_cases.py so ``--report-only`` can regenerate the write-up from
cases.jsonl without touching SolidWorks, and so the runner's control flow stays
readable.

What the report must make impossible to miss, in this order:
  1. which cases FAILED and on which turn/axis;
  2. how much of the work actually ran incrementally, per family, over turns
     after the first (turn 1 can never be incremental -- there is no previous
     part -- so including it would understate the number by design);
  3. WHY anything did not run incrementally, grouped, because the reasons are
     different fixes;
  4. the volumes, so a wrong part cannot hide behind a green tick.
"""
from __future__ import annotations

import json
from pathlib import Path

import batch_assert as BA
import batch_table as T



def _patterns():
    """The cross-case patterns recorded in cases/_triaged.json, if readable.

    Never raises: a report that cannot be written because an optional annotation
    file has a typo would be worse than a report without the annotation.
    """
    try:
        p = Path(__file__).resolve().parent.parent.parent / "cases" / "_triaged.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        return data.get("_patterns") or {}
    except Exception:                      # noqa: BLE001
        return {}


def build_report(cases, rows, out_dir, meta, extra=None):
    """Write REPORT.md + results.json into ``out_dir``; return the markdown.

    ``extra`` carries run-level facts the case rows cannot know -- currently the
    SolidWorks restarts.  They belong in the report because a restart costs ~20 s
    and changes which process built which part.
    """
    fams = T.load_families()
    order = {fid: int(f.get("order") or 99) for fid, f in fams.items()}
    by_fam = {}
    for c in cases:
        by_fam.setdefault(c.get("family"), []).append(c)

    lines = ["# 批量跑例报告", ""]
    lines.append("- run: `%s`  （`--resume %s` 可续跑）"
                 % (out_dir.name, out_dir.name))
    lines.append("- 案例 %d，已跑 %d" % (len(cases), len(rows)))
    lines.append("- 执行器 `%s`　模型 `%s`" % (meta.get("sw_exec"),
                                              meta.get("model") or "?"))
    # ENV separated from red IN THE HEADER (2026-12-07).  Measured: run
    # 20261207_093053 printed "65/102 cases pass" while 12 of the 37 non-passes
    # were gateway deaths -- read as a bare number the round looked like a
    # regression against 20261125_102150 (68/102), and with ENV removed the two
    # are 72.2% vs 72.3%.  A morning reader must see both numbers on one line,
    # or the network gets blamed on the code for the third time.
    env_rows = sorted(r.get("case") or "?" for r in rows.values()
                      if not r.get("ok") and r.get("status") == "env_error")
    got_verdict = [r for r in rows.values()
                   if not (not r.get("ok") and r.get("status") == "env_error")]
    passed = sum(1 for r in rows.values() if r.get("ok"))
    if rows:
        pct = (100.0 * passed / len(got_verdict)) if got_verdict else 0.0
        lines.append("- **通过 %d / %d 判定**（%.1f%%）　环境死亡 %d 例"
                     "（env_error，不计入分母）"
                     % (passed, len(got_verdict), pct, len(env_rows)))
        if env_rows:
            lines.append("  - 环境死亡的例：%s" % "、".join(env_rows))
    lines.append("")
    lines.append("> **看 `增量` 一列**。答案对但静默退回全量，2026-11-17 那一夜"
                 "就是这样漏了整整一晚；本轮把 `exec` 当成硬断言。")
    lines.append("")

    # Cross-case patterns: a rule learned from TWO failures is worth more than the
    # two failures, and it is invisible if it lives only in the triage file.
    pats = _patterns()
    if pats:
        lines.append("> **今晚已确认的跨案例缺陷模式**（每个都有两次以上实测）：")
        for key, p in pats.items():
            lines.append("> - `%s`（%s）：%s"
                         % (key, "、".join(p.get("cases") or []),
                            str(p.get("statement") or "")[:160]))
        lines.append("")

    overall = {"pass": 0, "fail": 0, "env_error": 0, "skipped": 0}
    fam_blocks = []
    for fid, f in sorted(fams.items(), key=lambda kv: order.get(kv[0], 99)):
        group = [rows[c["id"]] for c in by_fam.get(fid, []) if c["id"] in rows]
        if not group:
            continue
        s = BA.summarise_family(group)
        block = ["## %s — %s" % (fid, f.get("label") or ""), ""]
        block.append("- 通过 **%d / %d**" % (s["passed"], s["cases"]))
        if s["later_turns"]:
            block.append("- 第 2 轮及以后走增量：**%d / %d（%.1f%%）**"
                         % (s["later_incr"], s["later_turns"],
                            s["later_incr_pct"]))
        if s["not_incremental"]:
            block.append("- 没走增量的原因：")
            for why, n in s["not_incremental"]:
                block.append("  - %d× %s" % (n, why))
        block.append("")
        block.append("| 案例 | 结论 | 轮数 | 最终体积 | 增量轮 | 耗时 | 参考 |")
        block.append("|---|---|---|---|---|---|---|")
        for c in by_fam.get(fid, []):
            row = rows.get(c["id"])
            if not row:
                block.append("| %s | 未跑 | %d | — | — | — | %s |"
                             % (c["id"], len(c.get("turns") or []),
                                c.get("ref") or ""))
                continue
            turns = row.get("turns") or []
            last = turns[-1] if turns else {}
            incr = sum(1 for t in turns
                       if (t.get("exec") or {}).get("kind") == "incr")
            block.append("| %s | %s | %d | %s | %d | %ss | %s |"
                         % (c["id"], "PASS" if row.get("ok") else "**FAIL**",
                            len(turns), last.get("volume_mm3"), incr,
                            row.get("wall_s"), c.get("ref") or ""))
            st = row.get("status") if row.get("status") in overall else "fail"
            overall[st] += 1
        block.append("")
        for c in by_fam.get(fid, []):
            row = rows.get(c["id"])
            if not row or row.get("ok"):
                continue
            block.append("### %s 失败明细" % c["id"])
            block.append("")
            for ch in (row.get("checks") or []):
                block.append("- 第 %s 轮 · %s：%s"
                             % (ch.get("turn", "?"), ch.get("name"),
                                ch.get("detail")))
            if row.get("fail"):
                block.append("- 失败点：第 %s 轮 %s — %s"
                             % (row["fail"].get("turn"),
                                row["fail"].get("where"),
                                row["fail"].get("reason")))
            hy = row.get("hygiene") or {}
            if hy and not hy.get("ok"):
                block.append("- 文档卫生：%s（泄露 %s）"
                             % (hy, hy.get("leaked")))
            block.append("")
        fam_blocks.append("\n".join(block))

    lines.extend(fam_blocks)
    lines.append("## 总计")
    lines.append("")
    lines.append("| 通过 | 失败 | 环境错误 | 跳过 |")
    lines.append("|---|---|---|---|")
    lines.append("| %d | %d | %d | %d |"
                 % (overall["pass"], overall["fail"],
                    overall["env_error"], overall["skipped"]))
    lines.append("")

    extra = extra or {}
    if extra.get("restarts"):
        lines.append("")
        lines.append("## SolidWorks 重启记录")
        lines.append("")
        lines.append("| 第几例之后 | 时间 | 结果 | 退出耗时 | 重连耗时 |")
        lines.append("|---|---|---|---|---|")
        for r in extra["restarts"]:
            lines.append("| %s | %s | %s | %ss | %ss |"
                         % (r.get("after_case"), r.get("at"),
                            "OK" if r.get("ok") else "**失败**：%s"
                            % str(r.get("why"))[:60],
                            r.get("died_after_s"), r.get("relaunch_s")))
        lines.append("")

    text = "\n".join(lines) + "\n"
    (out_dir / "REPORT.md").write_text(text, encoding="utf-8")
    (out_dir / "results.json").write_text(
        json.dumps({"cases": rows, "summary": overall,
                    "restarts": extra.get("restarts") or []},
                   ensure_ascii=False, indent=1, default=str),
        encoding="utf-8")
    return text
