"""D: classify every red in a batch run as CODE / MODEL / ENV, automatically.

Until now that call was made by hand in cases/_triaged.json, which means it was
made once, for the cases someone happened to look at.  This script makes it a
repeatable judgement with its evidence on the line, so tomorrow's question --
"is this a bug of ours or the model's arithmetic?" -- does not need a human to
re-read 20 sessions.

How each class is decided (all offline, from the run's own files):

  ENV        the turn died on the LLM endpoint / MCP session.  Not a verdict.
  CODE       the ENGINE rejected something it should have accepted:
               * a reason starting with "cut miss:" or "net change:" -- these
                 come from the gate's own new rules
               * "Traceback" / AttributeError / KeyError in the reason
               * the turn failed BEFORE any model output (plan station crash)
  MODEL      the model produced a part the gate refused, i.e. every other
             gate failure -- wrong volume, wrong bbox, refused plan
  UNKNOWN    no recognisable signature (kept, not guessed)

Usage:
  sh runs/run_probe.sh runs/batch/classify_run.py                 # newest run
  sh runs/run_probe.sh runs/batch/classify_run.py --run 20261123_172321
  sh runs/run_probe.sh runs/batch/classify_run.py --markdown      # for a report
"""
import argparse
import glob
import json
import os
import sys

ROOT = "runs/batch/out"

ENV_SIGNS = (
    "LLM endpoint unreachable", "接口不可用", "连不上接口",
    "MCP 会话", "bridge", "ConnectionError", "timed out",
)
CODE_SIGNS = (
    "Traceback", "AttributeError", "KeyError", "TypeError", "IndexError",
    "规划站失败", "会话打不开", "落盘失败", "NameError",
)


def classify(reason, status=None, exec_kind=None):
    """One failure reason -> (class, why).  Ordered: ENV before CODE before MODEL."""
    r = str(reason or "")
    if any(s in r for s in ENV_SIGNS):
        return "ENV", "the turn died on the endpoint/session, not on geometry"
    # `script build failed: step N (...)` is the wrapper around a MODEL-WRITTEN
    # chunk raising -- the engine ran the model's code and the code threw.  Our
    # own bugs arrive as a traceback in the runner, a refusal, or a crash before
    # any model output.  Without this, every AttributeError/TypeError inside a
    # model step was filed CODE ("our bug"): measured 2026-11-24, C302 and C020
    # were `<unknown>.InsertSketch2` in a chunk the model wrote, and the morning
    # report listed them as ours.
    if "script build failed: step" in r or "the model's own step" in r:
        return "MODEL", "a model-written step raised inside its own code"
    if any(s in r for s in CODE_SIGNS):
        return "CODE", "an exception, not a gate verdict"
    # OUR rules firing on a MEASURED part.  The rule did its job; the question
    # a human still has to answer is whether the rule was right for that turn.
    # Filed as RULE (review), not CODE (fix), because calling it CODE made the
    # morning report claim two of our bugs where the model's cut had simply
    # removed nothing (measured 20261123_172321: C424, C443).
    if "cut miss:" in r:
        return "RULE", "the cut-miss rule caught a cut that removed nothing"
    if "net change:" in r:
        return "RULE", "the net-change rule caught a wrong-sized cut"
    if "这一轮只切除材料" in r:
        return "RULE", "the pre-build cut rule fired before the build"
    if "gate failed" in r or "expect_mm3" in r or "volume" in r or "bbox" in r:
        return "MODEL", "the model's part missed its own stated expectation"
    # a case-level measurement miss (the assertion's own wording, not the gate's)
    if r.startswith("measured ") and " vs expected " in r:
        return "MODEL", "the case's own measurement assertion missed"
    if status in ("refused",) or "计划被拒绝" in r:
        return "MODEL", "the plan was refused for structure/geometry"
    if not r:
        return "UNKNOWN", "no reason was recorded"
    # a runner-level read failure (the run's own JSON was unreadable): the
    # harness, not the product.  Measured in 20261123_172321 (C014, C204).
    if r.startswith("ReadError") or "ReadError:" in r:
        return "ENV", "the runner could not read its own result file"
    # a case that demands an unusual answer and got a build instead
    if "acceptable [" in r:
        return "MODEL", "the sentence demanded clarify/gap and the model built"
    # the shared verdict comparison's own wording ("status 'X', expected 'Y'"):
    # the model gave a different KIND of answer than the sentence called for.
    # Measured 2026-11-24: C436 said clarify where gap was wanted, C448 failed
    # where gap was wanted -- both are the model's reading of the sentence.
    if r.startswith("status '") and ", expected '" in r:
        return "MODEL", "the model gave a different kind of answer than asked"
    # a COM call rejected by SolidWorks with an argument-count/shape error:
    # OURS to fix only when the manual gave the wrong shape; otherwise the
    # model mis-copied a documented signature.  Default to MODEL and say so.
    if "com_error" in r and "非选择性的参数" in r:
        return "MODEL", "a COM call with the wrong argument shape (see §16)"
    # A CUT-OFF answer and a non-answer are different defects (2026-12-07):
    # every stored no-JSON refusal was an answer that opened correctly and
    # stopped mid-object (unit test: runs/_p140.py found 3/3 unbalanced).
    # Filed ENV because the fix is on the endpoint side -- a retry or a larger
    # completion budget -- not in the prompt or the geometry.
    if "截断了" in r or "花括号没闭合" in r:
        return "ENV", "the model's answer was cut off by the completion budget"
    if "没有返回 JSON" in r:
        # Older runs carry the pre-2026-12-07 wording for BOTH cases.  The
        # excerpt after the colon is the answer's first 200 chars: if the
        # braces do not balance there, it was cut off, not prose.
        tail = r.rsplit("：", 1)[-1] if "：" in r else ""
        if tail.count("{") > tail.count("}"):
            return "ENV", "the answer was cut off (unbalanced braces in the excerpt)"
        return "MODEL", "the model answered with prose, not a plan"
    # the model's own guard inside its COM step: "cut returned nothing" means
    # FeatureCut4 returned None -- the geometry/direction was wrong, and the
    # model wrote (or copied) that shape.  Measured 2026-11-23 (C413).
    if "cut returned nothing" in r or "extrude returned nothing" in r:
        return "MODEL", "the model's own step reported a feature returning None"
    return "UNKNOWN", "no signature matched: %r" % r[:80]


def newest_run():
    runs = sorted(os.path.basename(os.path.dirname(p))
                  for p in glob.glob(os.path.join(ROOT, "*", "results.json")))
    return runs[-1] if runs else None


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default=None)
    ap.add_argument("--markdown", action="store_true")
    args = ap.parse_args(argv)

    run = args.run or newest_run()
    if not run:
        print("no completed run under %s" % ROOT)
        return 2
    d = os.path.join(ROOT, run)
    cases = []
    for f in sorted(glob.glob(os.path.join(d, "case_*.json"))):
        try:
            cases.append(json.load(open(f, encoding="utf-8")))
        except Exception:
            continue

    rows = []
    for c in cases:
        # `status` is the verdict field in these files (`verdict` is absent and
        # `ok` is the boolean twin); reading the wrong key made every case look
        # failed on the first try -- measured on run 20261123_123259.
        passed = (str(c.get("status") or "") == "pass") or c.get("ok") is True
        if passed:
            continue
        checks = c.get("checks") or []
        first = (checks[0].get("detail") if checks else "") or c.get("reason") or c.get("why") or ""
        cls, why = classify(first, c.get("status"), c.get("mode"))
        rows.append({"case": c.get("case"), "class": cls, "why": why,
                     "detail": str(first)[:180]})

    counts = {}
    for r in rows:
        counts[r["class"]] = counts.get(r["class"], 0) + 1

    if args.markdown:
        print("## %s 自动分类\n" % run)
        print("- 跑了 %d 例，失败 %d 例" % (len(cases), len(rows)))
        for k in ("CODE", "RULE", "MODEL", "ENV", "UNKNOWN"):
            if k in counts:
                print("- **%s**: %d" % (k, counts[k]))
        print()
        print("| 案例 | 类别 | 依据 | 详情 |")
        print("|---|---|---|---|")
        for r in rows:
            print("| %s | %s | %s | %s |"
                  % (r["case"], r["class"], r["why"],
                     r["detail"].replace("|", "/")[:120]))
    else:
        print("run:", run)
        print("cases: %d | failed: %d" % (len(cases), len(rows)))
        for k in ("CODE", "RULE", "MODEL", "ENV", "UNKNOWN"):
            if k in counts:
                print("   %-8s %d" % (k, counts[k]))
        print()
        for r in rows:
            print("%-6s %-8s %-58s %s"
                  % (r["case"], r["class"], r["why"][:56], r["detail"][:90]))
        if counts.get("CODE"):
            print("\nCODE failures are OURS and need a fix:")
            for r in rows:
                if r["class"] == "CODE":
                    print("   %s: %s" % (r["case"], r["detail"][:150]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
