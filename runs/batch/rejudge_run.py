"""Re-judge a recorded run with TODAY's batch_assert and compare to what it said.

This is the strongest cheap check that a change to `batch_assert` moved no
verdict: every case file stores each turn's observation (volume, bodies, bbox,
exec, status, intent, n_steps, n_changed) plus the checks that were produced at
the time.  Re-running `judge` on those observations must reproduce exactly the
same per-turn ok/not-ok.

Run:  sh runs/run_probe.sh runs/batch/rejudge_run.py [run_id]
"""
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for p in (HERE, os.path.join(ROOT, "agent")):
    sys.path.insert(0, p)

import batch_assert as BA  # noqa: E402

RUN = sys.argv[1] if len(sys.argv) > 1 else "20261124_095832"
D = os.path.join(ROOT, "runs/batch/out", RUN)


def case_turn(cid, n):
    for f in glob.glob(os.path.join(ROOT, "cases", "*", "*.json")):
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        if d.get("id") != cid:
            continue
        ts = d.get("turns") or []
        return ts[n - 1] if n - 1 < len(ts) else None
    return None


same = moved = skipped = 0
moves = []
for f in sorted(glob.glob(os.path.join(D, "case_*.json"))):
    c = json.load(open(f, encoding="utf-8"))
    for t in c.get("turns") or []:
        spec = case_turn(c.get("case"), int(t.get("n") or 0))
        if not spec or not spec.get("expect"):
            skipped += 1
            continue
        obs = {"measured": {"volume_mm3": t.get("volume_mm3"),
                            "bodies": t.get("bodies"),
                            "bbox_mm": t.get("bbox_mm")},
               "exec": t.get("exec") or {},
               "status": t.get("status"), "intent": t.get("intent"),
               "n_steps": t.get("n_steps"),
               "n_changed": t.get("n_changed"),
               "fail": None}
        re = BA.judge(spec, obs)
        was = all(ch.get("ok") for ch in (t.get("checks") or []))
        if bool(re["ok"]) == bool(was):
            same += 1
        else:
            moved += 1
            moves.append((c.get("case"), t.get("n"), was, re["ok"],
                          [ch["name"] for ch in re["checks"]
                           if not ch["ok"]][:3]))

print("run:", RUN)
print("turns re-judged identically:", same)
print("turns whose verdict MOVED    :", moved)
for m in moves[:15]:
    print("   %-6s T%-3s was_ok=%-5s now_ok=%-5s failing=%s" % m)
print("turns with no expectation (record-only):", skipped)
sys.exit(0 if moved == 0 else 1)
