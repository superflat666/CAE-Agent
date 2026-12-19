"""The env_error needle list must recognise the pre-turn probe's wording.

Measured 2026-11-24 (run 20261124_093620): a gateway read timeout made the probe
stop four cases, and the runner filed all four as ordinary failures -- 1/6
passed, and three of the four "failures" said nothing about the case.  The
classifier then called them MODEL, because the reason text it read no longer
carried any of the old needles.

Run:  sh runs/run_probe.sh runs/batch/selftest_env_needles.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for p in (HERE, os.path.join(ROOT, "webui"), os.path.join(ROOT, "agent")):
    sys.path.insert(0, p)

import run_cases as RC  # noqa: E402


def check(name, ok, detail=""):
    print("%-4s %s%s" % ("ok" if ok else "FAIL", name,
                         "" if ok else "  <-- " + str(detail)))
    return ok


def classifies(blob):
    """The runner's own rule, on a one-line blob."""
    for needle in RC.ENV_NEEDLES:
        if needle in blob:
            return needle
    return None


def main():
    good = []
    # the exact wording the probe emits (agent/cae_agent.py llm_reachable)
    good.append(check(
        "the probe's hard-stop wording is recognised",
        classifies("模型接口不可用：连不上接口 http://x/v1/chat/completions："
                   "ReadTimeout") is not None))
    good.append(check("the probe's own network wording is recognised",
                      classifies("连不上接口 http://x:9075：ConnectError")
                      is not None))
    good.append(check("an ordinary geometry failure is NOT env",
                      classifies("gate failed: volume 7500 vs expected 8000")
                      is None))
    good.append(check("a slow-gateway note is NOT env (the turn still ran)",
                      classifies("接口连上了但 8 秒内没回话") is None))
    # 2026-12-07: an answer cut off by the completion budget is not a verdict
    # about the part either.  run 20261207_093053's C020/C302 were counted as
    # ordinary failures; runs/_p140.py showed all three stored no-JSON refusals
    # were unbalanced (a valid opening, no closing brace).
    good.append(check("a cut-off answer is env, not a geometry verdict",
                      classifies("模型的答案被截断了（花括号没闭合）") is not None))
    good.append(check("...and the old no-JSON wording still is NOT env by itself",
                      classifies("模型没有返回 JSON 对象（前 200 字）："
                                 "我不确定") is None))
    print()
    print("%d ok, %d failed" % (len(good),
                                sum(1 for g in good if not g)))
    return 0 if all(good) else 1


if __name__ == "__main__":
    sys.exit(main())
