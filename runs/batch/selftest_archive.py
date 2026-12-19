"""The evidence-archive truth table: a success must not bury a failure.

Measured 2026-11-24: 27 of 1532 turn records pointed at another turn's
replay.json.  The cause was that `replay()` renamed an old failed scene aside
only when the NEW write also failed -- so a retry that succeeded (the common
case: the volume-gate re-ask) silently destroyed the failure that caused it.

`archive_name(old, new_turn)` is the rule, extracted as a pure function so it
can be tested here; it used to live inside a closure in `replay()` where
nothing could reach it.

Run:  sh runs/run_probe.sh agent/sw_rebuild_selftest.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "agent"))

import sw_rebuild as RB  # noqa: E402

PASS = []
FAIL = []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         "" if condition else "  <-- " + str(detail)))


def main():
    failed_same = {"turn": 3, "status": "failed", "rc": 8}
    done_same = {"turn": 3, "status": "done", "rc": 0}
    failed_other = {"turn": 2, "status": "failed", "rc": 8}
    done_other = {"turn": 2, "status": "done", "rc": 0}

    n = RB.archive_name(failed_same, 3)
    check("an old FAILED attempt of the same turn is archived, whatever the new rc",
          isinstance(n, str) and n.startswith(RB.ARCHIVE_PREFIX), n)
    check("...and the name carries a timestamp",
          n.endswith(".json") and any(ch.isdigit() for ch in n), n)

    check("a SECOND failure of the same turn also archives (the 11-12 rule)",
          isinstance(RB.archive_name(failed_same, 3), str))

    check("an old SUCCESSFUL attempt of the same turn is NOT archived "
          "(it is superseded, not lost)", RB.archive_name(done_same, 3) is None)

    check("another turn's scene is never renamed under this turn's name",
          RB.archive_name(failed_other, 3) is None)
    check("...not even when that other scene was a success",
          RB.archive_name(done_other, 3) is None)

    check("nothing on disk -> no archive", RB.archive_name(None, 3) is None)
    check("unreadable content -> no archive", RB.archive_name("garbage", 3) is None)
    check("a missing turn field -> no archive",
          RB.archive_name({"status": "failed"}, 3) is None)
    check("a non-numeric turn -> no archive",
          RB.archive_name({"turn": "x", "status": "failed"}, 3) is None)
    check("a 'started' scene is not archived (nothing failed yet)",
          RB.archive_name({"turn": 3, "status": "started"}, 3) is None)

    print()
    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
