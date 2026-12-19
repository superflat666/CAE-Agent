#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Compare two runs for reproducibility (knife 3.5).

    python scripts/repro_check.py --a RUN_A --b RUN_B [--rel-tol 1e-6] [--json out.json]

Exit code 0 = PASS, 1 = FAIL.

What counts as "the same run"
-----------------------------
Hard criteria (decide PASS/FAIL):

* every numeric value in result_summary.json / mesh_report.json /
  physics_check.json / crosscheck.json agrees within ``--rel-tol``
  (absolute for near-zero references),
* every non-numeric value (status, expect.exact, verdict, level statuses)
  is identical,
* the artifact name set is identical after normalising the per-run logs
  (``trace_123.jsonl`` -> ``trace_*.jsonl``),
* the element/node counts are identical.

Soft (reported, never fails the run): the sha256 column of
artifacts_index.json.  Timestamps live inside state.json, archive.json,
result_summary.json and the ODB header, so byte equality across two runs is
not achievable and pretending otherwise would make the check meaningless.
The hash table is printed so a reader can see exactly which payloads *are*
byte-identical.

Keys excluded from the strict comparison are listed in IGNORE_KEYS: they are
wall-clock or path values that legitimately differ between runs.

``--allow-added`` exists for ONE situation: comparing two runs from DIFFERENT
builds, where the newer one legitimately writes new fields.  It softens keys that
appear only in B to INFO and never touches anything else -- a key that disappears
still fails.  Do not use it on two runs of the same build; there, a new key is
information, not noise.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

IGNORE_KEYS = {
    # wall clock / bookkeeping
    "ts", "created", "updated", "finished", "checked", "submitted", "submit_ts",
    "solve_s", "elapsed_s", "polls", "duration_s", "captured", "note",
    "first_seen_sta_ts", "first_seen_lck_ts", "completed_ts", "odds",
    # ``odb_mtime`` is a float epoch: two runs' ODBs are ~40 s apart, i.e. a
    # 2.4e-8 relative difference -- small enough to sneak under a 1e-6
    # tolerance and quietly "pass" as if it were a payload number.
    "odb_mtime",
    # identifiers / paths
    "run_id", "run_dir", "odb", "path", "cmd", "stdout_tail", "params_file_used",
    "params", "artifact", "abaqus_bat", "script", "cwd", "root", "workdir",
    # derived by the run, not part of the payload identity
    "reused", "bypass_meta", "artifacts", "artifacts_index",
}

# Files whose contents are compared numerically (others: presence only).
COMPARED = ("result_summary.json", "mesh_report.json", "physics_check.json",
            "crosscheck.json", "result_raw.json")
PRESENT_ONLY = ("env.json", "archive.json", "artifacts_index.json",
                "report_draft.md", "mesh_sample.json", "cleanup_report.json",
                "crosscheck_params.json", "state.json")


def _norm_name(name):
    """Collapse per-run suffixes so two runs' logs compare as sets.

    Production names carry a wall-clock stamp (``trace_20261026_112515.jsonl``
    -- kind, date, time), not the single counter a hand-written test likes to
    use, so match the whole tail rather than ``\\d+\\.jsonl``.
    """
    return re.sub(r"^(trace|audit|chat)_.*\.jsonl$", r"\1_*.jsonl", name)


def flatten(obj, prefix="", out=None):
    """Collect numerics and strings from a JSON tree, skipping IGNORE_KEYS."""
    out = {} if out is None else out
    if isinstance(obj, dict):
        for key in obj:
            if key in IGNORE_KEYS:
                continue
            child = "%s.%s" % (prefix, key) if prefix else str(key)
            flatten(obj[key], child, out)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            flatten(item, "%s[%d]" % (prefix, idx), out)
    elif isinstance(obj, bool):
        out[prefix] = ("bool", bool(obj))
    elif isinstance(obj, (int, float)):
        out[prefix] = ("num", float(obj))
    elif isinstance(obj, str):
        out[prefix] = ("str", obj)
    else:
        # ``null`` must be a KEY holding "nothing", not an absent key.  Without
        # this branch a field that is "xyz" in A and null in B is reported as
        # "only in A" -- the wrong diagnosis, on the wrong file, hiding a real
        # change behind a key-set complaint.
        out[prefix] = ("null", None)
    return out


def _num_ok(a, b, rel_tol):
    if abs(b) < 1e-12:
        return abs(a - b) <= max(1e-18, rel_tol * 1e-12)
    return abs(a - b) / abs(b) <= rel_tol


def _rel(a, b):
    if abs(b) < 1e-12:
        return abs(a - b)
    return abs(a - b) / abs(b)


def compare_doc(name, a, b, rel_tol, allow_added=False):
    """Compare two JSON documents; returns (rows, ok).

    One-sided keys get ONE ROW EACH.  They used to be collapsed onto a single
    ``<keys>`` row that printed the first six, so the summary said "6 failed"
    while the reader could see one line -- a report that disagrees with itself is
    worse than no report.

    ``allow_added`` softens keys that exist only in B (a newer build writing new
    fields) to INFO.  It is deliberately named after one direction: a key that
    DISAPPEARS in B always fails, because a vanished number is the failure this
    tool exists to catch.  It must not be used to compare two runs of the same
    build -- that is what its off-by-default state is for.
    """
    rows = []
    ok = True
    fa, fb = flatten(a), flatten(b)
    for key in sorted(set(fa) - set(fb)):
        ok = False
        rows.append({"file": name, "key": key, "status": "FAIL",
                     "detail": "only in A (%s) -- gone from B" % fa[key][0]})
    for key in sorted(set(fb) - set(fa)):
        if not allow_added:
            ok = False
        rows.append({"file": name, "key": key,
                     "status": "INFO" if allow_added else "FAIL",
                     "detail": "only in B (%s)" % fb[key][0]})
    for key in sorted(set(fa) & set(fb)):
        ta, va = fa[key]
        tb, vb = fb[key]
        if ta != tb:
            ok = False
            rows.append({"file": name, "key": key, "status": "FAIL",
                         "detail": "type %s vs %s" % (ta, tb)})
            continue
        if ta == "num":
            good = _num_ok(va, vb, rel_tol)
            rows.append({"file": name, "key": key,
                         "status": "PASS" if good else "FAIL",
                         "a": va, "b": vb, "rel": _rel(va, vb)})
        else:
            good = (va == vb)
            rows.append({"file": name, "key": key,
                         "status": "PASS" if good else "FAIL", "a": va, "b": vb})
        if not good:
            ok = False
    return rows, ok


def load(run_dir, name):
    path = Path(run_dir) / name
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError) as exc:
        return None, str(exc)


def compare_artifacts(a_dir, b_dir):
    """Name-set equality + a soft sha256 table."""
    rows = []
    ok = True
    ia, _ = load(a_dir, "artifacts_index.json")
    ib, _ = load(b_dir, "artifacts_index.json")
    if ia is None and ib is None:
        return [{"file": "artifacts_index.json", "key": "<presence>",
                 "status": "INFO", "detail": "neither run has an index"}], True
    if ia is None or ib is None:
        return [{"file": "artifacts_index.json", "key": "<presence>",
                 "status": "FAIL",
                 "detail": "index only in %s" % ("A" if ia else "B")}], False
    na = {_norm_name(r.get("name") or "") for r in ia.get("files") or []}
    nb = {_norm_name(r.get("name") or "") for r in ib.get("files") or []}
    if na == nb:
        rows.append({"file": "artifacts_index.json", "key": "<names>",
                     "status": "PASS", "detail": "%d files" % len(na)})
    else:
        ok = False
        rows.append({"file": "artifacts_index.json", "key": "<names>",
                     "status": "FAIL",
                     "detail": "only in A: %s | only in B: %s"
                               % (sorted(na - nb)[:8], sorted(nb - na)[:8])})
    hb = {_norm_name(r.get("name") or ""): r.get("sha256")
          for r in ib.get("files") or []}
    same = diff = 0
    diffs = []
    for rowa in ia.get("files") or []:
        name = _norm_name(rowa.get("name") or "")
        if rowa.get("name") == "artifacts_index.json":
            continue
        ha, hx = rowa.get("sha256"), hb.get(name)
        if not ha or not hx:
            continue
        if ha == hx:
            same += 1
        else:
            diff += 1
            diffs.append(name)
    rows.append({"file": "artifacts_index.json", "key": "<sha256>", "status": "INFO",
                 "detail": "%d byte-identical, %d differ%s"
                           % (same, diff, (" (%s)" % ", ".join(sorted(diffs)[:6])) if diffs else "")})
    return rows, ok


def main(argv=None):
    ap = argparse.ArgumentParser(description="compare two runs for reproducibility")
    ap.add_argument("--a", required=True, help="baseline run directory")
    ap.add_argument("--b", required=True, help="repeat run directory")
    ap.add_argument("--rel-tol", type=float, default=1e-6)
    ap.add_argument("--allow-added", action="store_true",
                    help="treat keys that exist ONLY in B as INFO instead of FAIL. "
                         "Only for comparing across builds (a newer version writes "
                         "new fields); never for two runs of the same build.")
    ap.add_argument("--json", help="also write the report here")
    args = ap.parse_args(argv)

    a_dir, b_dir = Path(args.a), Path(args.b)
    for path in (a_dir, b_dir):
        if not path.is_dir():
            print("FAIL: not a run directory: %s" % path)
            return 1

    rows = []
    ok = True
    for name in COMPARED:
        da, ea = load(a_dir, name)
        db, eb = load(b_dir, name)
        if da is None and db is None:
            continue
        if da is None or db is None:
            ok = False
            rows.append({"file": name, "key": "<presence>", "status": "FAIL",
                         "detail": "A:%s B:%s" % (ea or "ok", eb or "ok")})
            continue
        sub, good = compare_doc(name, da, db, args.rel_tol, args.allow_added)
        rows.extend(sub)
        ok = ok and good

    # Presence-only files were declared (PRESENT_ONLY) but never checked, so a run
    # that lost its report still "reproduced" as long as the JSON numbers matched.
    # A missing deliverable is a failure, not a detail.
    for name in PRESENT_ONLY:
        in_a = (a_dir / name).is_file()
        in_b = (b_dir / name).is_file()
        if in_a and in_b:
            status = "PASS"
        elif in_a and not in_b:
            status = "FAIL"          # B lost a deliverable A had
            ok = False
        elif in_b and not in_a:
            status = "INFO"          # B writes a new artifact (newer build)
        else:
            status = "PASS"          # both absent: nothing to compare
        rows.append({"file": name, "key": name + ":<presence>", "status": status,
                     "detail": "%s / %s" % ("A:yes" if in_a else "A:no",
                                            "B:yes" if in_b else "B:no")})

    art_rows, art_ok = compare_artifacts(a_dir, b_dir)
    rows.extend(art_rows)
    ok = ok and art_ok

    # ---- print -----------------------------------------------------------
    print("A = %s" % a_dir)
    print("B = %s" % b_dir)
    print("rel_tol = %.1e" % args.rel_tol)
    # Every FAIL/INFO row is printed; only PASS rows are capped.  The old order
    # (count first, then skip) meant "FAIL 6" could print five lines, and a report
    # whose own count disagrees with its body is worse than a long one.
    n_pass = 0
    n_elided = 0
    for row in rows:
        st = row["status"]
        if st in ("FAIL", "INFO"):
            print("%-4s  %-52s %s"
                  % (st, row["key"],
                     row.get("detail") or "%r vs %r" % (row.get("a"), row.get("b"))))
            continue
        if st == "PASS" and "rel" in row:
            if n_pass >= 40:
                n_elided += 1
                continue
            n_pass += 1
            print("PASS  %-52s %.17g  vs %.17g  rel %.3e"
                  % (row["key"], row["a"], row["b"], row["rel"]))
    if n_elided:
        print("... %d more passing numeric rows not shown (all within rel_tol) ..."
              % n_elided)
    n_fail = sum(1 for r in rows if r["status"] == "FAIL")
    n_num = sum(1 for r in rows if "rel" in r)
    print("RESULT: %s (%d numeric comparisons, %d checks, %d failed)"
          % ("PASS" if ok else "FAIL", n_num, len(rows), n_fail))
    if args.json:
        Path(args.json).write_text(
            json.dumps({"a": str(a_dir), "b": str(b_dir), "rel_tol": args.rel_tol,
                        "ok": ok, "rows": rows}, ensure_ascii=False, indent=2),
            encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
