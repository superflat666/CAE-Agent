# -*- coding: utf-8 -*-
"""Run-to-run trend: one row per stored corpus run, ENV separated from red.

Why this exists
---------------
Measured 2026-12-07 (run 20261207_093053): the runner printed "65/102 cases
pass" while 12 of the 37 non-passes died on the LLM gateway, not on geometry.
Read as a bare number, the round looked like a 3-case regression against
20261125_102150 (68/102).  With ENV removed both sides are 72.2% vs 72.3%.

A single run can therefore not answer "did we get worse"; the answer lives in
the sequence.  This prints that sequence and appends one JSON row per run so
the next round can be compared without re-deriving anything.

Usage
-----
  python runs/batch/trend.py                    # every stored run, oldest first
  python runs/batch/trend.py --append           # ...and add today's rows to trend.jsonl
  python runs/batch/trend.py --since 20261124   # only runs from that date on
"""
import argparse
import glob
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")
TREND = os.path.join(HERE, "trend.jsonl")

#: Same needle list as run_cases.ENV_NEEDLES, kept in sync by selftest_trend.
ENV_STATUS = "env_error"

_MODEL = re.compile(r"model\s+`?([^`\s]+)`?")


def summarise(cases):
    """{total, pass, env, red, real, pass_pct_of_real} for one run's cases."""
    total = len(cases)
    passed = sum(1 for v in cases.values() if v.get("ok"))
    env = sum(1 for v in cases.values()
              if not v.get("ok") and v.get("status") == ENV_STATUS)
    red = total - passed - env
    real = total - env
    pct = (100.0 * passed / real) if real else 0.0
    return {"total": total, "pass": passed, "env": env, "red": red,
            "real": real, "pass_pct_of_real": round(pct, 1)}


def env_cases(cases):
    return sorted(cid for cid, v in cases.items()
                  if not v.get("ok") and v.get("status") == ENV_STATUS)


def model_of(run_dir):
    """The model name the report recorded, or "" -- never raises.

    results.json does not carry the model; REPORT.md's header does
    ("执行器 `incr`　模型 `<name>`").  Best effort on purpose: a trend row
    without a model name is still a row.
    """
    path = os.path.join(run_dir, "REPORT.md")
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if "model" not in line.lower():
                    continue
                hit = _MODEL.search(line)
                if hit and hit.group(1) not in ("?", ""):
                    return hit.group(1)
    except OSError:
        pass
    return ""


def load_runs(out_root=OUT, since=None):
    """[(run_id, summary, env_list, model)] oldest first, unreadable runs skipped."""
    rows = []
    for path in sorted(glob.glob(os.path.join(out_root, "*", "results.json"))):
        run = os.path.basename(os.path.dirname(path))
        if since and run < since:
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        cases = data.get("cases") or {}
        if not cases:
            continue
        rows.append((run, summarise(cases), env_cases(cases),
                     model_of(os.path.dirname(path))))
    return rows


def print_table(rows):
    if not rows:
        print("no runs with results.json under out/")
        return
    print("%-18s %5s %4s %4s %5s %11s  %s"
          % ("run", "pass", "env", "red", "real", "pass(real)", "env cases"))
    for run, s, env, model in rows:
        print("%-18s %5d %4d %4d %5d %10.1f%%  %s"
              % (run, s["pass"], s["env"], s["red"], s["real"],
                 s["pass_pct_of_real"], " ".join(env)[:60]))
    print()
    full = [r for r in rows if r[1]["total"] >= 50]
    if len(full) >= 2:
        print("full-corpus runs only (>=50 cases):")
        for run, s, _env, _m in full:
            print("  %-18s %3d/%3d = %5.1f%% of cases that got a verdict"
                  % (run, s["pass"], s["real"], s["pass_pct_of_real"]))
        first, last = full[0][1], full[-1][1]
        print("  change %s -> %s: %+.1f points over %d runs"
              % (full[0][0], full[-1][0],
                 last["pass_pct_of_real"] - first["pass_pct_of_real"],
                 len(full)))


def append_rows(rows, path=TREND):
    """Append one JSON line per run, replacing that run's earlier line.

    Appending blindly would make a resumed run (same id, more cases) show up
    twice.  Last line per run id wins on read, same contract as cases.jsonl.
    """
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        for run, s, env, model in rows:
            handle.write(json.dumps({"run": run, "model": model,
                                     "env": env, **s},
                                    ensure_ascii=False) + "\n")
    return path


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", default=None, help="only run ids >= this")
    ap.add_argument("--append", action="store_true",
                    help="write the rows into trend.jsonl")
    ap.add_argument("--out-root", default=OUT)
    args = ap.parse_args(argv)
    rows = load_runs(args.out_root, since=args.since)
    print_table(rows)
    if args.append:
        print("\nappended %d row(s) to %s" % (len(rows), append_rows(rows)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
