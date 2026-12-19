#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for scripts/repro_check.py (knife 5, 2026-10-26).

Why the tool needed tests at all: it is the piece of evidence behind "this run
reproduces", and four of its own judgements were wrong.

  * ``PRESENT_ONLY`` was declared and never read, so a run that lost its report
    still passed as long as the JSON numbers matched.
  * ``flatten`` had no ``None`` branch, so "field is a string in A, null in B"
    was reported as "key only in A" -- wrong diagnosis, wrong file.
  * one-sided keys were collapsed onto a single row showing the first six, so the
    summary could say "6 failed" over a body that showed one line.
  * the printer capped at 40 rows AFTER counting, so "FAIL 6" printed five.

Every assertion below is one of those, or a rule that must not soften.

    python scripts/repro_check_selftest.py
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import repro_check as RC  # noqa: E402

RESULTS = []


def check(label, cond, detail=None):
    RESULTS.append((label, bool(cond), detail))
    print("%s %s" % ("ok  " if cond else "FAIL", label))
    if not cond and detail is not None:
        print("       %r" % (detail,))


def _write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _run(a, b, *extra):
    """Run main() and return (rc, printed text)."""
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = RC.main(["--a", str(a), "--b", str(b)] + list(extra))
    return rc, buf.getvalue()


def _pair(root, doc_a, doc_b):
    a, b = root / "A", root / "B"
    _write(a / "result_summary.json", doc_a)
    _write(b / "result_summary.json", doc_b)
    return a, b


def main():
    tmp = Path(tempfile.mkdtemp(prefix="repro_selftest_"))

    # ---- 1. the numeric comparison still does its job --------------------
    a, b = _pair(tmp / "same", {"mises": 10684115.0, "u": 4.76276e-05},
                 {"mises": 10684115.0, "u": 4.76276e-05})
    rc, out = _run(a, b)
    check("same payload -> PASS with numeric rows",
          rc == 0 and "RESULT: PASS" in out and "mises" in out, out)

    a, b = _pair(tmp / "tiny", {"mises": 10684115.0},
                 {"mises": 10684115.0 * (1.0 + 1e-9)})
    rc, out = _run(a, b)
    check("1e-9 relative difference passes at rel_tol 1e-6 (floating noise)",
          rc == 0 and "RESULT: PASS" in out, out)

    a, b = _pair(tmp / "real", {"mises": 10684115.0}, {"mises": 10685000.0})
    rc, out = _run(a, b)
    check("a real number change FAILS, and the row carries both values",
          rc == 1 and "FAIL" in out and "10685000" in out, out)

    a, b = _pair(tmp / "st", {"status": "done"}, {"status": "deviation"})
    rc, out = _run(a, b)
    check("a non-numeric verdict change FAILS", rc == 1 and "status" in out, out)

    # ---- 2. null is a VALUE, not an absent key --------------------------
    a, b = _pair(tmp / "null1", {"expect_kt": "abc"}, {"expect_kt": None})
    rc, out = _run(a, b)
    check("string vs null is a TYPE change, not a missing key",
          rc == 1 and "type" in out and "only in" not in out, out)

    a, b = _pair(tmp / "null2", {"expect_kt": None}, {"expect_kt": None})
    rc, out = _run(a, b)
    check("null vs null passes",
          rc == 0 and "RESULT: PASS" in out, out)

    # ---- 3. one-sided keys: one row each, and the count agrees ----------
    a, b = _pair(tmp / "add", {"x": 1.0}, {"x": 1.0, "y": 2.0, "z": 3.0})
    rc, out = _run(a, b)
    check("keys only in B fail by default (same-build comparison)",
          rc == 1 and "y" in out and "z" in out, out)
    rc, out = _run(a, b, "--allow-added")
    check("--allow-added turns them into INFO and the run passes",
          rc == 0 and "INFO" in out and "RESULT: PASS" in out, out)

    a, b = _pair(tmp / "drop", {"x": 1.0, "gone": 4.0}, {"x": 1.0})
    rc, out = _run(a, b, "--allow-added")
    check("--allow-added never excuses a key that DISAPPEARED",
          rc == 1 and "gone" in out, out)

    # ---- 4. count printed == count reported ----------------------------
    a, b = _pair(tmp / "many", dict(("k%d" % i, 1.0) for i in range(60)),
                 dict(("k%d" % i, 1.0) for i in range(60)))
    rc, out = _run(a, b)
    check("60 identical numeric rows are capped but the cap is ANNOUNCED",
          rc == 0 and "not shown" in out, out)

    a, b = _pair(tmp / "manyfail", dict(("k%d" % i, 1.0) for i in range(60)),
                 dict(("k%d" % i, float(i)) for i in range(60)))
    rc, out = _run(a, b)
    lines = [ln for ln in out.splitlines() if ln.startswith("FAIL")]
    check("every FAIL row is printed (not capped like a PASS row)",
          rc == 1 and len(lines) == 59, (len(lines), out[-400:]))
    check("the RESULT count equals the number of printed FAIL rows",
          ("%d failed" % len(lines)) in out, out.splitlines()[-1])

    # ---- 5. presence-only files are actually checked -------------------
    a, b = _pair(tmp / "pres", {"x": 1.0}, {"x": 1.0})
    (a / "report_draft.md").write_text("report", encoding="utf-8")
    (b / "report_draft.md").write_text("report", encoding="utf-8")
    rc, out = _run(a, b)
    check("a deliverable present in both is fine", rc == 0, out)
    (b / "report_draft.md").unlink()
    rc, out = _run(a, b)
    check("a deliverable B LOST is a failure, not a footnote",
          rc == 1 and "report_draft.md" in out, out)

    # ---- 6. artifacts name normalisation (unchanged behaviour) ---------
    check("per-run log names collapse to one identity",
          RC._norm_name("trace_20261026_112515.jsonl") == "trace_*.jsonl"
          and RC._norm_name("audit_20261026_112515.jsonl") == "audit_*.jsonl"
          and RC._norm_name("report_draft.md") == "report_draft.md")

    n_ok = sum(1 for _l, ok, _d in RESULTS if ok)
    print("\n%d/%d assertions passed" % (n_ok, len(RESULTS)))
    if n_ok != len(RESULTS):
        for label, ok, detail in RESULTS:
            if not ok:
                print("  FAILED: %s -> %r" % (label, detail))
        return 1
    print("REPRO_CHECK_SELFTEST OK: %d checks" % len(RESULTS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
