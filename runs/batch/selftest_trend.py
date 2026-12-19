"""The trend row must not blame the code for the network.

Measured 2026-12-07 (run 20261207_093053): the runner prints "65/102 cases
pass", but 12 of the 37 non-passes died on the LLM gateway.  Read as a bare
number the round looked like a 3-case regression against 20261125_102150
(68/102); with ENV removed both sides are 72.2% vs 72.3%.

trend.py exists so that distinction is a number on every run, not a paragraph
someone writes afterwards.  This pins its arithmetic on synthetic cases and its
reading of a REAL run's results.json.

Run:  sh runs/run_probe.sh runs/batch/selftest_trend.py
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, HERE)

import trend as TR  # noqa: E402


def check(name, ok, detail=""):
    print("%-4s %s%s" % ("ok" if ok else "FAIL", name,
                         "" if ok else "  <-- " + str(detail)))
    return ok


def main():
    good = []

    # -- the arithmetic ----------------------------------------------------
    cases = {
        "A": {"ok": True},
        "B": {"ok": True},
        "C": {"ok": False, "status": "fail"},
        "D": {"ok": False, "status": "env_error"},
        "E": {"ok": False, "status": "env_error"},
    }
    s = TR.summarise(cases)
    good.append(check("total/pass counted", s["total"] == 5 and s["pass"] == 2, s))
    good.append(check("env deaths are separate from red",
                      s["env"] == 2 and s["red"] == 1, s))
    good.append(check("the denominator drops env deaths",
                      s["real"] == 3, s))
    good.append(check("pass rate is over cases with a verdict",
                      abs(s["pass_pct_of_real"] - 66.7) < 0.05, s))
    good.append(check("the env case list is by id",
                      TR.env_cases(cases) == ["D", "E"], TR.env_cases(cases)))

    # A run where EVERY case died on the network has no pass rate at all.
    s = TR.summarise({"X": {"ok": False, "status": "env_error"}})
    good.append(check("an all-ENV run reports 0% instead of dividing by zero",
                      s["real"] == 0 and s["pass_pct_of_real"] == 0.0, s))

    # -- reading a real run -------------------------------------------------
    out = os.path.join(HERE, "out")
    rows = TR.load_runs(out)
    good.append(check("real runs are found under out/", bool(rows), len(rows)))
    if rows:
        run, sum_, env, model = rows[-1]
        good.append(check("the newest run is the highest id",
                          run == max(r[0] for r in rows), run))
        good.append(check("a real row's parts add up",
                          sum_["pass"] + sum_["env"] + sum_["red"]
                          == sum_["total"], sum_))
        good.append(check("the ENV list matches the case statuses",
                          len(env) == sum_["env"], (env, sum_)))

    # -- the append contract -------------------------------------------------
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "trend.jsonl")
        TR.append_rows([("R1", {"total": 2, "pass": 1, "env": 0, "red": 1,
                                "real": 2, "pass_pct_of_real": 50.0},
                        [], "m")], path)
        TR.append_rows([("R1", {"total": 3, "pass": 3, "env": 0, "red": 0,
                                "real": 3, "pass_pct_of_real": 100.0},
                        [], "m")], path)
        with open(path, encoding="utf-8") as handle:
            lines = [json.loads(x) for x in handle if x.strip()]
        good.append(check("one line per append, not per run",
                          len(lines) == 2, lines))
        good.append(check("a resumed run appends a NEW line (last wins on read)",
                          lines[-1]["total"] == 3, lines[-1]))

    # -- the model name is best-effort, never fatal --------------------------
    good.append(check("a run without REPORT.md yields an empty model name",
                      TR.model_of(os.path.join(HERE, "does_not_exist")) == ""))

    print()
    print("%d ok, %d failed" % (len(good), sum(1 for g in good if not g)))
    return 0 if all(good) else 1


if __name__ == "__main__":
    sys.exit(main())
