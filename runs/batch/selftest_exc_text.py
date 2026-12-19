"""exc_text: the batch runner must never record a red with no information in it.

Measured 2026-11-23 (run 20261123_172321): C014 and C204 came out as
`"reason": "ReadError: "` because `str(httpx.ReadError(''))` is empty and the
row was formatted with `"%s: %s"`.  A morning reader -- or the classifier --
cannot tell a dropped socket from a timeout from anything else.

Run:  sh runs/run_probe.sh runs/batch/selftest_exc_text.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)),
                                "webui"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)),
                                "agent"))

import run_cases as RC  # noqa: E402


def check(name, ok, detail=""):
    print("%-4s %s%s" % ("ok" if ok else "FAIL", name,
                         "" if ok else "  <-- " + str(detail)))
    return ok


def main():
    good = []

    class Empty(Exception):
        def __init__(self):
            Exception.__init__(self, "")

    t = RC.exc_text(Empty())
    good.append(check("an empty message still produces a readable reason",
                      t.strip() and not t.strip().endswith(":"), t))
    good.append(check("...and the type name is in it", "Empty" in t, t))

    class Outer(Exception):
        pass

    inner = Empty()
    try:
        try:
            raise inner
        except Exception:
            raise Outer("")
    except Outer as exc:
        t2 = RC.exc_text(exc)
    good.append(check("a chained cause is followed", "Inner" in t2
                      or "Empty" in t2, t2))
    good.append(check("the chain marker is present", "<-" in t2, t2))

    t3 = RC.exc_text(ValueError("x" * 400), 60)
    good.append(check("the length is capped", len(t3) <= 60, len(t3)))

    t4 = RC.exc_text(RuntimeError("plain message"))
    good.append(check("an ordinary message is unchanged",
                      t4 == "RuntimeError: plain message", t4))

    print()
    print("%d ok, %d failed" % (len(good), len(good) - sum(1 for g in good if g)))
    return 0 if all(good) else 1


if __name__ == "__main__":
    sys.exit(main())
