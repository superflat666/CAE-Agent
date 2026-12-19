# -*- coding: utf-8 -*-
"""STEP 3: classify each stable failure into one of three, with evidence.

The three-pass baseline sorted the table into 17 stable-pass / 5 stable-fail /
1 flaky.  The 5 stable failures are NOT the same kind of problem, and treating
them as one would waste the next day.  Each row needs one of:

  MODEL-FORMULA   the geometry came out right; the model wrote a wrong formula
                  (arithmetic on its own numbers).  Fixable by the model, visible
                  on the card, and NOT a code defect.
  GENERATION      the model produced a step that does not do what it says
                  (a COM step that cuts nothing; a chamfer that cannot select
                  its edge).  A generation-quality problem.
  CASE-DEFECT     MY case file is wrong -- the expectation or the sentence.
                  Fixed by editing the case, and the code is innocent.

The point of the split is the next action: MODEL-FORMULA and GENERATION are
worth fixing in the model layer; CASE-DEFECT must be fixed before the case is
used as a baseline at all.

This script gathers the evidence for each (gate number vs measured volume, the
formula the model wrote, the failing step's own error) and prints it, then reads
a per-case verdict from cases/_triaged.json if it exists.  It does not edit
anything -- the verdicts are a judgement, and they belong in a file a person can
read and change.
"""
import glob
import json
import os
import sys

TRIAGE = "cases/_triaged.json"


def load_case(cid):
    for p in glob.glob("cases/*/%s_*.json" % cid):
        return json.load(open(p, encoding="utf-8")), p
    return None, None


def evidence(run, cid):
    """Everything known about one failing case in one run."""
    d = json.load(open("runs/batch/out/%s/results.json" % run,
                       encoding="utf-8"))["cases"]
    row = d.get(cid) or {}
    sid = row.get("session")
    turns = []
    for t in (row.get("turns") or []):
        n = t.get("n")
        rec = {"n": n, "exec": (t.get("exec") or {}).get("kind"),
               "status": t.get("status"),
               "volume_mm3": t.get("volume_mm3"),
               "evidence_dir": t.get("evidence_dir")}
        # read the executor's own gate + formula from the evidence file
        dirn = t.get("evidence_dir") or ("turn%d" % n)
        p = "runs/batch/out/%s/sessions/%s/%s/replay.json" % (run, sid, dirn)
        if os.path.isfile(p):
            ev = json.load(open(p, encoding="utf-8"))
            g = ev.get("gate") or {}
            rec["expect_expr"] = g.get("expect_expr")
            rec["expect_mm3"] = g.get("expect_mm3")
            rec["measured_mm3"] = (ev.get("measured") or {}).get("volume_mm3")
            calls = (ev.get("build") or {}).get("calls") or []
            rec["failed_calls"] = [c for c in calls if not c.get("ok")][:3]
        turns.append(rec)
    return row, turns


def main(argv=None):
    run = argv[0] if argv else "20261118_105405"
    failing = (argv[1].split(",") if len(argv) > 1
               else ["C001", "C003", "C004", "C014", "C019"])
    verdicts = {}
    if os.path.isfile(TRIAGE):
        # the file is {"cases": {cid: {class, verdict, action}}}; older versions
        # of this script assumed a flat cid -> string map
        data = json.load(open(TRIAGE, encoding="utf-8"))
        verdicts = data.get("cases") or data

    for cid in failing:
        case, path = load_case(cid)
        row, turns = evidence(run, cid)
        print("=" * 74)
        print("%s  %s" % (cid, (case or {}).get("why", "")[:60]))
        print("  case file : %s" % path)
        v = verdicts.get(cid) or {}
        if isinstance(v, str):
            v = {"class": "?", "verdict": v}
        print("  class     : %s" % (v.get("class") or "(not triaged yet)"))
        if v.get("verdict"):
            print("  why       : %s" % v["verdict"])
        if v.get("action"):
            print("  action    : %s" % v["action"])
        for t in turns:
            if t["volume_mm3"] is None and not t.get("expect_mm3"):
                continue
            print("  T%s exec=%-14s measured=%-14s expect=%-14s %s"
                  % (t["n"], t["exec"], t.get("measured_mm3"),
                     t.get("expect_mm3"),
                     ("expr=" + str(t["expect_expr"])) if t.get("expect_expr")
                     else ""))
            for c in t.get("failed_calls") or []:
                print("       failed call: step%s %s -> %s"
                      % (c.get("step"), c.get("tool"),
                         str(c.get("error"))[:100]))
        # what MY case expected, for comparison
        exp = [((tt.get("expect") or {}).get("volume_mm3"),
                (tt.get("expect") or {}).get("bbox_mm"))
               for tt in (case or {}).get("turns", [])]
        print("  my expectations per turn: %s" % exp)
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
