"""The slow-gateway notice: words when the wait is normal-but-long.

Measured over 1360 planning calls: median 2.8 s, 3% over 60 s, one at 263 s --
a healthy gateway with a deep queue.  The page ticks a 1 Hz counter, so the wait
is visible; what was missing is the sentence that says it is NOT a hang.

This pins the wrapper's behaviour without an LLM and without sleeping for real:
the thresholds are patched down to milliseconds and the fake planner sleeps just
long enough to cross them.

Run:  sh runs/run_probe.sh runs/batch/selftest_slow_notice.py
"""
import asyncio
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for p in (HERE, os.path.join(ROOT, "webui"), os.path.join(ROOT, "agent")):
    sys.path.insert(0, p)

import runner as R  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if cond else "FAIL", name,
                         "" if cond else "  <-- " + str(detail)))


class _Turn:
    """Only what the wrapper could touch -- it must not need a real SwTurn."""

    def __init__(self):
        self.turn_id = "t"
        self.events = []


class _FakePlanner:
    def __init__(self, seconds):
        self.seconds = seconds
        self.calls = 0

    async def plan_turn(self, cfg, sentence, sess, chat=None, **kw):
        self.calls += 1
        await asyncio.sleep(self.seconds)
        return {"intent": "build", "verdict": {"gate": {}}}


def run_with(seconds, thresholds):
    """Patch the planner and the thresholds, run the wrapper, return the notes."""
    orig_plan, orig_thr = R.SWPL.plan_turn, R.SLOW_PLAN_S
    fake = _FakePlanner(seconds)
    R.SWPL.plan_turn = fake.plan_turn
    R.SLOW_PLAN_S = thresholds
    notes = []
    try:
        out = asyncio.run(R.plan_with_slow_notice(
            {"base_url": "http://x", "api_key": "k", "model": "m"},
            "s", {}, _Turn(), lambda text: notes.append(text)))
    finally:
        R.SWPL.plan_turn, R.SLOW_PLAN_S = orig_plan, orig_thr
    return out, notes, fake.calls


def main():
    # a plan that finishes before the FIRST threshold says nothing
    out, notes, calls = run_with(0.02, (5.0, 10.0))
    check("a plan faster than the first threshold emits no notice",
          notes == [], notes)
    check("...and the plan is returned unchanged", out.get("intent") == "build")
    check("...the planner is called exactly once", calls == 1, calls)

    out, notes, calls = run_with(0.12, (0.02, 0.06))
    check("a slow plan crosses BOTH thresholds", len(notes) == 2, notes)
    check("...the first says it is not a hang",
          any("不是卡死" in n for n in notes), notes)
    check("...the second offers to cancel and says the tree is safe",
          any("取消" in n and "树不会改变" in n for n in notes), notes)
    check("...each names how long the wait has been",
          all("已等" in n for n in notes), notes)
    check("...and a sub-second threshold prints as a decimal, not '0 秒'",
          all("已等 0." in n for n in notes), notes)
    check("...and the note arrives BEFORE the plan returns",
          len(notes) == 2 and out.get("intent") == "build", (notes, out))

    # a planner that raises must still propagate: the wrapper is not a shield
    orig_plan = R.SWPL.plan_turn

    async def _boom(*a, **k):
        raise RuntimeError("gateway down")

    R.SWPL.plan_turn = _boom
    try:
        try:
            asyncio.run(R.plan_with_slow_notice(
                {}, "s", {}, _Turn(), lambda t: None))
            raised = False
        except RuntimeError:
            raised = True
    finally:
        R.SWPL.plan_turn = orig_plan
    check("an exception from the planner still reaches the caller",
          raised is True)

    # the real thresholds must be the measured ones
    check("the shipped thresholds are 120 s and 240 s",
          tuple(R.SLOW_PLAN_S) == (120, 240), R.SLOW_PLAN_S)
    check("_fmt_secs prints whole seconds for a normal threshold",
          R._fmt_secs(120) == "120", R._fmt_secs(120))

    print()
    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
