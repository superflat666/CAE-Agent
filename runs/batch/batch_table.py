# -*- coding: utf-8 -*-
"""Loading and filtering the case table.  Pure, offline, importable.

Kept apart from run_cases.py so the table rules live in one place: the selftest
and the runner must not disagree about what counts as a case file, or a typo
would be "valid" to one and fatal to the other.
"""
from __future__ import annotations

import json
from pathlib import Path

CASES_DIR = Path(__file__).resolve().parent.parent.parent / "cases"


def load_families():
    data = json.loads((CASES_DIR / "families.json").read_text(encoding="utf-8"))
    return {f["id"]: f for f in data["families"]}


def load_cases(only=None, family=None, limit=None):
    """Every case file, filtered and ordered by family order then id.

    ``_schema.json`` and ``families.json`` are the table's metadata, not cases.
    """
    out = []
    for path in sorted(CASES_DIR.rglob("*.json")):
        if path.name.startswith("_") or path.name == "families.json":
            continue
        try:
            case = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:              # noqa: BLE001
            raise SystemExit("bad case file %s: %s" % (path, exc))
        case["__path"] = path.as_posix()
        if only and case.get("id") not in only:
            continue
        if family and case.get("family") != family:
            continue
        out.append(case)
    order = {fid: int(f.get("order") or 99) for fid, f in load_families().items()}
    out.sort(key=lambda c: (order.get(c.get("family"), 99), c.get("id") or ""))
    if limit:
        out = out[:int(limit)]
    return out


def list_cases(cases):
    print("%-6s %-12s %-5s %-50s %s"
          % ("id", "family", "turns", "why", "ref"))
    for c in cases:
        print("%-6s %-12s %-5d %-50s %s"
              % (c.get("id"), c.get("family"), len(c.get("turns") or []),
                 str(c.get("why") or "")[:50], c.get("ref") or ""))
    per = {}
    for c in cases:
        per[c.get("family")] = per.get(c.get("family"), 0) + 1
    print("\n%d cases:" % len(cases))
    for fid, f in sorted(load_families().items(),
                         key=lambda kv: int(kv[1].get("order") or 99)):
        print("  %-12s %-22s %d case(s)  %s"
              % (fid, f.get("label"), per.get(fid, 0), f.get("matrix") or ""))
