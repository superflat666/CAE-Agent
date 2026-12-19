"""The re-ask note's format string must not blow up the turn.

A `%` in a %-formatted message is a format specifier.  The note carries "<5%"
and then numeric placeholders; leaving the first unescaped makes Python raise
the moment the format is applied -- inside the runner, where it turned three
library cases (C425/C429/C437 of run 20261124_172451) into UNKNOWN reds carrying
a ValueError instead of a re-ask.

Nothing tested it: the existing gate_reask selftest formats a DIFFERENT string
(`_sw_gate_reask_note`, whose own literal was already escaped).

Run:  sh runs/run_probe.sh runs/batch/selftest_reask_note.py
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))

PASS, FAIL = [], []

#: A %-formatted literal is safe when every % is part of a conversion -- %%,
#: %s / %d / %f / %.1f, and also the strftime directives (%Y-%m-%d) that share
#: the same character and are consumed by strftime rather than by %.
#: The %% alternative must span BOTH characters: matching a single "%" leaves
#: the second one "unconsumed" and the scanner then reports its own bug.
_SAFE = re.compile(r"%%|%[-+ #0]*\d*(?:\.\d+)?[a-zA-Z]")


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if cond else "FAIL", name,
                         "" if cond else "  <-- " + str(detail)))


def stray_percents(literal):
    """Percents in ``literal`` that no %-conversion could consume."""
    consumed = set()
    for m in _SAFE.finditer(literal):
        consumed.update(range(m.start(), m.end()))
    return [i for i, ch in enumerate(literal) if ch == "%" and i not in consumed]


def main():
    path = os.path.join(ROOT, "webui", "runner.py")
    src = open(path, encoding="utf-8").read()

    # Stage 4.1 deliberately retires the unsafe runtime note/re-plan path.
    # Preserve the formatting regression tests below as general coverage.
    check("unsafe measured-value re-ask message removed",
          'message=("体积门偏差 <5%%' not in src)
    check("automatic gate rewrite removed", 'gate_reask_used' not in src)
    check("re-ask compatibility predicate refuses", 'return False, None' in
          src.split('def _gate_reaskable', 1)[1].split('@staticmethod', 1)[0])
    check("failure note requests explicit user requirement revision",
          '请由用户明确提出新需求' in src)
    # The exact failure mode, so the check is not just a string match.
    try:
        "体积门偏差 <5%：几何" % ()
        raised = ""
    except (TypeError, ValueError) as exc:
        raised = type(exc).__name__
    check("an unescaped '%' in a %-formatted literal really does raise",
          raised != "", raised)

    # And the escaped form must produce the message we want.
    try:
        msg = ("体积门偏差 <5%%：几何对、期望值算错，自动带实测数重问一次。"
               "期望 %.1f → %.1f mm³" % (20605.2, 20866.9))
    except Exception as exc:            # noqa: BLE001
        msg = "RAISED " + str(exc)
    check("the escaped form formats to the intended sentence",
          msg.startswith("体积门偏差 <5%：") and "20605.2" in msg
          and "20866.9" in msg, msg)

    # The scanner itself must accept the forms this repo actually uses.
    check("the scanner accepts %.2f%% (the gate line)",
          stray_percents("闸门：精确 %.1f mm³（容差 %.2f%%）") == [],
          stray_percents("闸门：精确 %.1f mm³（容差 %.2f%%）"))
    check("...and flags a bare '<5%：'",
          stray_percents("体积门偏差 <5%：几何") != [],
          stray_percents("体积门偏差 <5%：几何"))

    # Every %-formatted literal in the shipped file must be consumable.
    bad = []
    for m in re.finditer(r'"[^"\n]*%[^"\n]*"', src):
        lit = m.group(0)
        if "{" in lit and "}" in lit and "%" not in lit.replace("%s", ""):
            continue                    # a str.format template, not %-formatted
        if stray_percents(lit):
            bad.append(lit[:90])
    check("no string literal in runner.py has an unconsumable percent",
          not bad, bad[:3])

    print()
    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
