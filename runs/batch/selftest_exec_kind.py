"""exec_kind has three states, never a fourth -- and the verdict must not move.

The 2026-11-18 contract: `exec` is incr / fallback / not_attempted, so "it
tried and gave up" can never look like "it never ran".  A fourth value,
"unknown", was returned whenever a turn produced no evidence; measured
2026-11-24 that was 55 turns of one full run and 116 across the library's
history, and it made the report unreadable.

The rename is cosmetic ONLY IF the judgement is unchanged, which is the second
half of what this file pins: a case expecting `replay` and getting no evidence
has always been red, and still is.

Run:  sh runs/run_probe.sh runs/batch/selftest_exec_kind.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for p in (HERE, os.path.join(ROOT, "agent")):
    sys.path.insert(0, p)

import batch_assert as BA  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if cond else "FAIL", name,
                         "" if cond else "  <-- " + str(detail)))


def judge_exec(expect, evidence):
    obs = {"measured": {}, "exec": BA.exec_kind(evidence), "status": "built",
           "intent": "build", "n_steps": 1, "n_changed": 1, "fail": None}
    out = []
    BA._check_exec(expect, obs, out)
    return out[0]


def main():
    # ---- the three documented states ------------------------------------
    check("incr", BA.exec_kind({"exec": "incr"})["kind"] == "incr")
    check("fallback", BA.exec_kind(
        {"exec": "replay", "incr_fallback": "step 1 cannot redraw"})["kind"]
        == "fallback")
    check("not_attempted", BA.exec_kind(
        {"exec": "replay", "incr_skip": "no previous part on disk"})["kind"]
        == "not_attempted")

    # ---- the fourth branch no longer says "unknown" ----------------------
    k = BA.exec_kind({})
    check("no evidence at all -> not_attempted, not unknown",
          k["kind"] == "not_attempted", k)
    check("...and it says why", "no evidence" in (k["reason"] or ""), k)
    check("...and it is marked unresolved so the verdict can stay identical",
          k.get("unresolved") is True, k)
    k2 = BA.exec_kind({"out_dir": "x", "turn": 1})
    check("evidence with no exec/incr key -> also not_attempted",
          k2["kind"] == "not_attempted" and k2.get("unresolved") is True, k2)

    # ---- the judgement is unchanged -------------------------------------
    check("wanting replay and having NO evidence is still RED",
          judge_exec({"exec": "replay"}, {})["ok"] is False,
          judge_exec({"exec": "replay"}, {})["detail"])
    check("...and stays red with allow_fallback=False said explicitly",
          judge_exec({"exec": "replay", "allow_fallback": False}, {})["ok"]
          is False)
    check("...but allow_fallback=True accepts it, as before",
          judge_exec({"exec": "replay", "allow_fallback": True}, {})["ok"]
          is True)
    check("a real not_attempted still PASSES a replay expectation",
          judge_exec({"exec": "replay"},
                     {"exec": "replay", "incr_skip": "first turn"})["ok"]
          is True)
    check("a fallback still FAILS without allow_fallback",
          judge_exec({"exec": "replay"},
                     {"exec": "replay", "incr_fallback": "x"})["ok"] is False)
    check("wanting incr and getting incr passes",
          judge_exec({"exec": "incr"}, {"exec": "incr"})["ok"] is True)
    check("wanting incr and having no evidence fails",
          judge_exec({"exec": "incr"}, {})["ok"] is False)
    # ---- an OLD run file re-judged by this code must keep its verdict ----
    legacy = {"measured": {}, "exec": {"kind": "unknown", "exec": None,
                                       "reason": None},
              "status": "built", "intent": "build", "n_steps": 1,
              "n_changed": 1, "fail": None}
    out = []
    BA._check_exec({"exec": "replay"}, legacy, out)
    check("a legacy 'unknown' observation still fails a replay expectation",
          out[0]["ok"] is False, out[0])

    print()
    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
