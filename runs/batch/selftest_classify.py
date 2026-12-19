"""A model step's exception must not be filed as OUR bug.

`script build failed: step N (...)` wraps a MODEL-WRITTEN chunk raising.  The
classifier used to file any AttributeError/TypeError as CODE, so measured
2026-11-24 (runs 20261124_095832 and 20261124_103505) reported two of our bugs
that were `<unknown>.InsertSketch2` inside chunks the model wrote -- the same
mistake as filing the cut-miss rule's own firing as CODE.

Run:  sh runs/run_probe.sh runs/batch/selftest_classify.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import classify_run as C  # noqa: E402


def check(name, ok, detail=""):
    print("%-4s %s%s" % ("ok" if ok else "FAIL", name,
                         "" if ok else "  <-- " + str(detail)))
    return ok


CASES = [
    # (reason, expected class, label)
    ("the turn failed: script build failed: step 2 (AttributeError): "
     "<unknown>.InsertSketch2", "MODEL", "a model chunk's AttributeError"),
    ("the turn failed: script build failed: step 2 (RuntimeError): "
     "counterbore cut returned nothing", "MODEL", "the model's own guard"),
    ("the turn failed: script build failed: step 3 (com_error): "
     "(-2147352561, '非选择性的参数。')", "MODEL", "a COM argument-shape error"),
    ("the turn failed: gate failed: volume 100 vs expected 200",
     "MODEL", "a gate verdict"),
    ("the turn failed: gate failed: volume 100.0 mm3 vs expected 98.0 mm3; "
     "cut miss: this turn only removes material", "RULE", "our rule firing"),
    ("the turn failed: 模型接口不可用：连不上接口 http://x/v1", "ENV",
     "the probe's hard stop"),
    ("Traceback (most recent call last):\\n  File \\\"x\\\"", "CODE",
     "a real traceback in the runner"),
    ("KeyError: 'gate'", "CODE", "a bare KeyError with no step wrapper"),
    ("status 'clarify', expected 'gap'", "MODEL",
     "a different kind of answer than asked"),
    ("status 'failed', expected 'gap'", "MODEL",
     "a failed answer where gap was wanted"),
    # 2026-12-07: a cut-off answer is not a non-answer.  run 20261207_093053's
    # C302/C020 carry the OLD wording, and their excerpt is unbalanced -- so
    # the classifier has to look at the excerpt, not just the sentence.
    ("the turn failed: 模型没有返回 JSON 对象（前 200 字）："
     '{"intent":"build","say":"叠板","steps":[{"n":2,"kind":"mcp",',
     "ENV", "the old wording on a cut-off answer"),
    ("the turn failed: 模型没有返回 JSON 对象（前 200 字）：我不确定你要什么",
     "MODEL", "the old wording on prose"),
    ("the turn failed: 模型的答案被截断了（花括号没闭合）",
     "ENV", "the new wording on a cut-off answer"),
]


def main():
    good = []
    for reason, want, label in CASES:
        got, why = C.classify(reason)
        good.append(check("%s -> %s" % (label, want), got == want,
                          "got %s (%s)" % (got, why)))
    print()
    print("%d ok, %d failed" % (len(good), sum(1 for g in good if not g)))
    return 0 if all(good) else 1


if __name__ == "__main__":
    sys.exit(main())
