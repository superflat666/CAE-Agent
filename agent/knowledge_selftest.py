# -*- coding: utf-8 -*-
"""knowledge/ must not contradict itself.

Why this exists: SW-038 said "GetFeatures(False) 是倒序，最新在 [0]" while
P2a measured "整棵树、几何部分正序、[0] 是收藏".  Both were in the repo at the
same time and the model read whichever the search picked.  A wrong fact that
is consistent is a bug you find by failing; a CONTRADICTION is worse -- it
cannot be resolved by reading, so every turn flips a coin.

What is checked (offline, no SolidWorks):

  1. every fact has an id, an area, a statement and an evidence pointer;
  2. ids are unique and the SW-/GD- numbering has no accidental duplicate;
  3. every evidence path that names a `runs/...` file exists on disk, so a
     fact cannot cite a probe that was never run or has been renamed;
  4. no knowledge file still claims the feature list is 倒序 (the specific
     contradiction above), while a fact that says 树序 exists;
  5. every fact id mentioned in capability_matrix.md exists in facts.json.

Run:  sh runs/run_probe.sh agent/knowledge_selftest.py
"""
from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import facts as F            # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("ok   %s" % name)
    else:
        FAIL.append(name)
        print("FAIL %s   <- %s" % (name, detail))


def load_raw():
    return json.loads(io.open(F.FACTS_PATH, encoding="utf-8").read())


def test_shape(data):
    bad = [f for f in data["facts"]
           if not (f.get("id") and f.get("area") and f.get("statement")
                   and f.get("evidence"))]
    check("every fact has id / area / statement / evidence",
          not bad, [f.get("id") for f in bad])
    ids = [f["id"] for f in data["facts"]]
    check("fact ids are unique", len(ids) == len(set(ids)),
          [i for i in ids if ids.count(i) > 1])
    check("more than 70 facts are on file", len(ids) > 70, len(ids))


#: Facts whose evidence artifact is in NEITHER repo.  They predate this
#: round and their probe output was never committed (`runs/*` is gitignored
#: in this repo, so an artifact only survives if someone un-ignored it).
#: Listing them is the honest option: deleting the fact would throw away a
#: measured result, and inventing evidence would be worse.  The test asserts
#: this list does not GROW -- a new fact must come with a path that exists.
KNOWN_GAP = {
    ("SW-003", "runs/2026-11-05_knife14/plate_cad/cad/cad_stage.json"),
    ("SW-004", "runs/2026-11-05_knife14/plate_cad/cad/cad_stage.json"),
    ("AB-005", "runs/2026-11-09_knife16/e2e_shell_tet.py"),
    ("AB-006", "runs/2026-11-09_knife16"),
    ("AB-007", "runs/2026-11-09_knife16"),
    ("OR-001", "runs/2026-11-09_knife16"),
}

#: `runs/*` is gitignored, so a fresh clone legitimately lacks most probe
#: output.  The sibling repo is where the working tree lives; checking both
#: is what makes this test meaningful instead of always-red.
SIBLING = ROOT.parent / "my_agent"


def _evidence_exists(rel):
    roots = [ROOT] + ([SIBLING] if SIBLING.is_dir() else [])
    for root in roots:
        if "*" in rel:
            if list(root.glob(rel)):
                return True
        elif (root / rel).exists():
            return True
    return False


def test_evidence_exists(data):
    """A fact may not cite a probe that is in neither repo."""
    missing, new_gaps = [], []
    for f in data["facts"]:
        for m in re.finditer(r"runs/[A-Za-z0-9_./\\-]+", f.get("evidence") or ""):
            rel = m.group(0).rstrip(".;,）)）").replace("\\", "/")
            if _evidence_exists(rel):
                continue
            key = (f["id"], rel)
            missing.append(key)
            if key not in KNOWN_GAP:
                new_gaps.append(key)
    check("every runs/... evidence path exists (or is a known, listed gap)",
          not new_gaps,
          "new gaps: %s  (all gaps: %d)" % (new_gaps[:6], len(missing)))
    check("the known-gap list did not grow",
          len(missing) <= len(KNOWN_GAP), missing)


def test_no_contradiction(data):
    """The specific contradiction that cost a turn: 倒序 vs 树序."""
    wrong = []
    for name in ("capability_matrix.md", "script_manual.md"):
        p = ROOT / "knowledge" / name
        if not p.is_file():
            continue
        text = io.open(p, encoding="utf-8").read()
        for i, line in enumerate(text.splitlines(), 1):
            if "倒序" in line and "GetFeatures" in line:
                wrong.append("%s:%d" % (name, i))
    check("no knowledge file claims GetFeatures is 倒序 (P2a measured 树序)",
          not wrong, wrong)

    sw38 = F.by_id("SW-038")
    check("SW-038 now says 整棵树 / 树序",
          ("整棵树" in sw38["statement"] and "树序" in sw38["statement"]),
          sw38["statement"][:80])


def test_matrix_ids_resolve(data):
    p = ROOT / "knowledge" / "capability_matrix.md"
    text = io.open(p, encoding="utf-8").read()
    known = set(f["id"] for f in data["facts"])
    cited = set(re.findall(r"SW-\d{3}", text))
    unknown = sorted(cited - known)
    check("every SW- id cited in capability_matrix.md exists in facts.json",
          not unknown, unknown)


def test_new_facts_present(data):
    """The three facts this round added, so a later edit cannot drop them."""
    for fid, needle in (("SW-051", "EditSketch"),
                        ("SW-052", "特征参数"),
                        ("SW-038", "树序")):
        hit = [f for f in data["facts"] if f["id"] == fid]
        check("%s is on file and mentions %s" % (fid, needle),
              hit and needle in hit[0]["statement"],
              hit[0]["statement"][:60] if hit else "missing")


def main():
    data = load_raw()
    test_shape(data)
    test_evidence_exists(data)
    test_no_contradiction(data)
    test_matrix_ids_resolve(data)
    test_new_facts_present(data)
    print("\n%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
