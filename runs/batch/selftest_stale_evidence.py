"""Refusing stale evidence: the rule, and the proof it moves no verdict.

A turn's folder is `turn<session.turn + 1>`, and that counter only advances on a
RECORDED turn -- so a failed turn and the next one share a folder.  When the
next turn fails before producing evidence, the folder still holds the previous
turn's `replay.json`, and `observe()` falls back to that file's `measured`
block.  A turn that never measured anything could therefore be judged on its
predecessor's numbers.

Measured on run 20261124_172451: 15 of 219 turn records read another turn's
file, and C410 T3 recorded its predecessor's volume verbatim (375000.0 twice).

The batch now passes `{}` to `observe` when the file's own `turn` disagrees with
the folder it came from.  `runs/_stale_blast.py` re-judges those 15 turns with
the measurement emptied: 15 unchanged, 0 moved -- because a turn with no
evidence also has no `sw.done`, and the status check already fails it.

Run:  sh runs/run_probe.sh runs/batch/selftest_stale_evidence.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
for p in (HERE, os.path.join(ROOT, "agent")):
    sys.path.insert(0, p)

import batch_assert as BA  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if cond else "FAIL", name,
                         "" if cond else "  <-- " + str(detail)))


def is_stale(evidence, folder_number):
    """The rule run_cases applies.  Duplicated here on purpose: a test that
    calls the product's own helper cannot catch that helper being wrong."""
    t = (evidence or {}).get("turn")
    if t is None:
        return False
    try:
        return int(t) != int(folder_number)
    except (TypeError, ValueError):
        return False


def main():
    check("evidence for THIS turn is used",
          is_stale({"turn": 3}, 3) is False)
    check("evidence for another turn is refused",
          is_stale({"turn": 2}, 3) is True)
    check("no evidence at all is not 'stale' (nothing to refuse)",
          is_stale({}, 3) is False)
    check("evidence with no turn field is used (old files predate the field)",
          is_stale({"out_dir": "x"}, 3) is False)
    check("a non-numeric turn does not crash the rule",
          is_stale({"turn": "x"}, 3) is False)

    # The verdict consequence, pinned so the rule's safety is visible:
    spec = {"expect": {"volume_mm3": 375000.0, "tol_pct": 0.5}}
    common = {"exec": {"kind": "not_attempted", "exec": None,
                       "reason": "no evidence produced"},
              "status": "failed", "intent": "build", "n_steps": 1,
              "n_changed": 0, "fail": "the turn failed"}
    stale_obs = dict(common, measured={"volume_mm3": 375000.0, "bodies": 1,
                                       "bbox_mm": None})
    refused_obs = dict(common, measured={"volume_mm3": None, "bodies": None,
                                         "bbox_mm": None})
    a = BA.judge(spec, stale_obs)
    b = BA.judge(spec, refused_obs)
    check("a turn that failed is red either way (the measurement is not what "
          "decides it)", a["ok"] is False and b["ok"] is False,
          (a["ok"], b["ok"]))
    check("...and the refused version cannot accidentally PASS on a stale "
          "number", b["ok"] is False)
    check("the volume check reports 'no volume was measured' when refused",
          any(ch["name"] == "volume" and not ch["ok"]
              and "no volume" in ch["detail"] for ch in b["checks"]),
          [ch for ch in b["checks"] if ch["name"] == "volume"])

    print()
    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
