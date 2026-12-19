#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-tests for agent/failure_modes.py (knife 4; pure logic, no CAE, no disk).

Run:  "<repo venv python>" agent/failure_modes_selftest.py

Why this file is separate from workflow_selftest.py: failure_modes claims to be
PURE (no Abaqus, no bridge, no clock, no ``import workflow``).  A test module
that imports the whole engine to check it would not be able to prove that
claim, and the injection matrix has to run in milliseconds against the same
code path a real run uses.  This module imports nothing but stdlib + FM.

Covers: the decision order (a total order, not a bag of rules), the needle
channels (which file may testify for which kind), the route table, the repair
ladders (data-driven, loud on typos), and the 20-fixture corpus.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import failure_modes as FM      # noqa: E402

PASS = []
FAIL = []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


def _raises(fn, exc=Exception):
    try:
        fn()
    except exc:
        return True
    except Exception:
        return False
    return False


# ==========================================================================
# 1. the decision order
# ==========================================================================
def test_order():
    order = FM.DECISION_ORDER
    check("order: every kind appears exactly once",
          len(set(order)) == len(order), order)
    check("order: every kind has a matcher",
          all(k in FM._MATCHERS for k in order), [k for k in order if k not in FM._MATCHERS])
    check("order: every kind has a route",
          all(k in FM.ROUTES for k in FM.ROUTES) and set(FM.ROUTES) == set(order),
          sorted(set(FM.ROUTES) ^ set(order)))
    check("order: ok is first (a finished solve outranks every other file)",
          order[0] == "ok", order[:3])
    check("order: memory and license precede driver",
          order.index("memory") < order.index("driver")
          and order.index("license") < order.index("driver"), order)
    check("order: stall precedes driver (never delete files a live job writes)",
          order.index("stall") < order.index("driver"), order)
    check("order: stall precedes mesh and convergence",
          order.index("stall") < order.index("mesh")
          and order.index("stall") < order.index("convergence"), order)
    check("order: mesh precedes convergence",
          order.index("mesh") < order.index("convergence"), order)
    check("order: unknown is last (the fallback never shadows a real answer)",
          order[-1] == "unknown", order[-2:])

    # routes: target / counter must be stations and counters the loop knows
    targets = set(FM.ROUTES[k][1] for k in FM.ROUTES)
    check("routes: every target is a real station",
          targets <= {"N4b", "N6", "N9", "N12"}, sorted(targets))
    counters = set(FM.ROUTES[k][2] for k in FM.ROUTES)
    check("routes: counters are only mesh / solve / none",
          counters <= {None, "mesh", "solve"}, sorted(str(c) for c in counters))
    check("routes: a stall spends no retry budget (a human decides)",
          FM.ROUTES["stall"][2] is None and FM.ROUTES["stall"][1] == "N12",
          FM.ROUTES["stall"])
    check("routes: an unrecognised failure burns no budget either",
          FM.ROUTES["unknown"][2] is None, FM.ROUTES["unknown"])
    check("routes: mesh reflows to the mesh station, not to the solver",
          FM.ROUTES["mesh"][1] == "N4b" and FM.ROUTES["mesh"][2] == "mesh",
          FM.ROUTES["mesh"])


# ==========================================================================
# 2. channels -- which file is allowed to testify
# ==========================================================================
def test_channels():
    for kind in ("mesh", "convergence"):
        ch = set(FM.NEEDLES[kind]["channels"])
        check("channels: %s never reads .log" % kind, "log" not in ch, sorted(ch))
    check("channels: driver reads .log only",
          tuple(FM.NEEDLES["driver"]["channels"]) == ("log",),
          FM.NEEDLES["driver"]["channels"])
    check("channels: the same mesh words in .log decide nothing",
          FM.classify(FM.signals(msg_text="", sta_text="",
                                 log_text="pre.exe: EXCESSIVE DISTORTION"))["kind"]
          == "silent",
          FM.classify(FM.signals(log_text="pre.exe: EXCESSIVE DISTORTION"))["kind"])
    check("channels: a healthy licence checkout line is not a failure",
          FM.classify(FM.signals(
              sta_text="THE ANALYSIS HAS COMPLETED SUCCESSFULLY",
              sta_exists=True, sta_flags=["completed"],
              log_text="Abaqus License Manager checked out the following license: "
                       "simulia.abaqus_standard"))["kind"] == "ok",
          FM.classify(FM.signals(
              log_text="Abaqus License Manager checked out the following license"))["kind"])
    check("channels: a bare LICENSE word is not in the needle table",
          not any("LICENSE" == n or n == "LICENC" for n in
                  FM.NEEDLES["license"]["needles"]),
          FM.NEEDLES["license"]["needles"])


# ==========================================================================
# 3. the fixture corpus -- one classifier for real runs and injection
# ==========================================================================
def test_fixtures():
    bad = []
    for name in sorted(FM.FIXTURES):
        spec = FM.FIXTURES[name]
        got = FM.classify(FM.fixture(name))["kind"]
        if got != spec["expect"]:
            bad.append("%s: expected %s, got %s" % (name, spec["expect"], got))
    check("fixtures: all %d classify as declared" % len(FM.FIXTURES), not bad, bad)
    check("fixtures: every fixture names where its text came from",
          all((s.get("source") or "").strip() for s in FM.FIXTURES.values()),
          [n for n, s in FM.FIXTURES.items() if not (s.get("source") or "").strip()])
    check("fixtures: license is still provisional (never observed here); memory is "
          "verified against the 2026-11-03 log",
          FM.NEEDLES["license"]["confidence"] == "provisional"
          and FM.NEEDLES["memory"]["confidence"] == "verified"
          and "R_cal" in FM.NEEDLES["memory"]["provenance"],
          (FM.NEEDLES["memory"]["confidence"], FM.NEEDLES["license"]["confidence"],
           FM.NEEDLES["memory"]["provenance"]))
    # 2026-11-03: the solver's real wording ("failed to allocate memory") matched
    # none of the six documentation-guessed needles, so an out-of-memory death was
    # classified as ``driver`` and the whole memory ladder was skipped -- the run
    # stopped at a human when halving the request was the rung built for it.
    _mem = FM.classify(FM.fixture("memory_death_solver_rank0"))
    check("fixtures: the solver's own OOM line classifies as memory, not driver",
          _mem["kind"] == "memory"
          and _mem.get("needle") == "FAILED TO ALLOCATE MEMORY"
          and _mem.get("confidence") == "verified",
          (_mem.get("kind"), _mem.get("needle"), _mem.get("confidence")))
    check("fixtures: driver needles are verified against a real product",
          FM.NEEDLES["driver"]["confidence"] == "verified"
          and FM.NEEDLES["driver"]["provenance"].endswith("PlateHoleHex.log"),
          FM.NEEDLES["driver"]["provenance"])
    check("fixtures: an unknown name raises instead of silently returning empty",
          _raises(lambda: FM.fixture("no_such_fixture"), KeyError))

    # determinism: the same Signals must always give the same diagnosis
    sig = FM.fixture("driver_filedelete")
    check("fixtures: classify is deterministic (two calls are equal)",
          FM.classify(sig) == FM.classify(sig), FM.classify(sig))

    # every diagnosis must carry the evidence a human needs
    diag = FM.classify(FM.fixture("driver_filedelete"))
    check("fixtures: the diagnosis quotes the offending line, in Abaqus' case",
          "delete" in diag["evidence"].lower() and diag["evidence"] != "(no known pattern)",
          diag["evidence"])
    check("fixtures: a matched diagnosis names its needle and channel",
          bool(diag["needle"]) and diag["channel"] == "log", diag)


# ==========================================================================
# 4. N7's early exit needs a consistent scene
# ==========================================================================
def test_fast_fail():
    clean_job = {"name": "x", "clean_ok": True, "submit_ts": 1.0}
    sig = FM.signals(log_text="Abaqus Error: Unable to delete file(s) (['x.msg'],).",
                     job=clean_job)
    early = FM.fast_fail(sig)
    check("fast_fail: a driver death on a clean scene stops the poll loop",
          bool(early) and early["kind"] == "driver", early)

    check("fast_fail: no receipt -> no early verdict (a stale log is not evidence)",
          FM.fast_fail(FM.signals(log_text=sig["log_text"], job={"name": "x"})) is None)

    check("fast_fail: a .sta on disk vetoes the early exit",
          FM.fast_fail(FM.signals(log_text=sig["log_text"], sta_exists=True,
                                  job=clean_job)) is None)
    check("fast_fail: a held .lck vetoes the early exit",
          FM.fast_fail(FM.signals(log_text=sig["log_text"], lck_exists=True,
                                  job=clean_job)) is None)
    mem = FM.fixture("memory_death_no_sta")
    mem["job"] = clean_job
    early_mem = FM.fast_fail(mem)
    check("fast_fail: a memory death is caught in the same early pass",
          bool(early_mem) and early_mem["kind"] == "memory", early_mem)
    check("fast_fail: is_hard_failure marks the routes that need a human",
          FM.is_hard_failure({"kind": "stall", "counter": None})
          and not FM.is_hard_failure({"kind": "mesh", "counter": "mesh"})
          and not FM.is_hard_failure({"kind": "ok", "counter": None}))


# ==========================================================================
# 5b. O6 -- replay a HISTORICAL scene through the new classifier
# ==========================================================================
# This is the only test in the suite that reads real solver output, and it is
# the one that matters most: on 2026-10-22 this exact directory made the old
# N7/N8 judge a FileDeletionError as a CONVERGENCE failure, because the stale
# .msg from an earlier run carries "TIME INCREMENT" 15 times.  The run then
# re-solved a job whose driver had never started.
#
# It is skipped (not failed) when the archive is not present: a fresh clone that
# did not ship runs/ must not fail its own test suite over missing evidence.
SCENE = ROOT / "runs" / "2026-10-22_phase5_wf3" / "hex_run"


def test_replay():
    if not (SCENE / "PlateHoleHex.log").is_file():
        print("skip O6 replay: %s is not in this checkout" % SCENE)
        return
    log = (SCENE / "PlateHoleHex.log").read_text(errors="replace")
    msg = (SCENE / "PlateHoleHex.msg").read_text(errors="replace")
    sta_p = SCENE / "PlateHoleHex.sta"
    sta = sta_p.read_text(errors="replace") if sta_p.is_file() else ""

    check("O6: the archived .msg really does carry the convergence trap",
          msg.upper().count("TIME INCREMENT") >= 10,
          msg.upper().count("TIME INCREMENT"))

    v = FM.classify(FM.signals(sta_text=sta, msg_text=msg, log_text=log,
                               sta_exists=bool(sta.strip()), msg_exists=True,
                               log_exists=True,
                               job={"name": "PlateHoleHex", "clean_ok": True,
                                    "submit_ts": 1.0}))
    check("O6: the 2026-10-22 FileDeletion scene classifies as driver",
          v["kind"] == "driver" and v["route"] == "d", v)
    check("O6: ... and NOT as the convergence failure the old code reported",
          v["kind"] != "convergence", v["kind"])
    check("O6: the evidence line is quoted from the real log",
          "Unable to delete file" in str(v.get("evidence") or "")
          or "FileDeletionError" in str(v.get("evidence") or ""), v.get("evidence"))

    early = FM.fast_fail(FM.signals(log_text=log, msg_text=msg, msg_exists=True,
                                    log_exists=True,
                                    job={"name": "PlateHoleHex", "clean_ok": True,
                                         "submit_ts": 1.0}))
    check("O6: the same scene is decided on the first poll, not after 300 s",
          bool(early) and early["kind"] == "driver", early)


# ==========================================================================
# 5. repair ladders -- data, not code
# ==========================================================================
LADDER = {"repair": {
    "log_limit": 20,
    "mesh": {"steps": [
        {"action": "preset", "to": "sweep_hex_quarter", "why": "restore"},
        {"action": "seed_scale", "seed": 0.7, "arc": 0.7, "why": "refine"},
        {"action": "none", "why": "spent"}]},
    "convergence": {"steps": [
        {"action": "step_control", "initial_inc": 0.05, "min_inc": 1e-08,
         "stabilize": True, "why": "cut the increment"},
        {"action": "none", "why": "spent"}]},
    "memory": {"steps": [
        {"action": "memory_mb", "value": 2048, "why": "pinned"},
        {"action": "none", "why": "spent"}]},
    "license": {"steps": [{"action": "wait", "seconds": 5.0, "why": "queue"}]},
    "driver": {"steps": [{"action": "none", "why": "clean + resubmit"}]},
}}


def _diag(kind):
    return {"kind": kind, "route": FM.ROUTES[kind][0], "target": FM.ROUTES[kind][1],
            "counter": FM.ROUTES[kind][2], "evidence": "test"}


def test_repair():
    p1 = FM.plan_repair(_diag("mesh"), 1, LADDER)
    check("repair: mesh rung 1 restores the verified preset",
          p1["action"] == "preset" and p1["params"]["to"] == "sweep_hex_quarter"
          and p1["applicable"] is True, p1)
    p2 = FM.plan_repair(_diag("mesh"), 2, LADDER, current={"seed": 3.0, "seed_arc": 0.8})
    fields = dict((c["field"], c) for c in p2["changes"])
    check("repair: mesh rung 2 really changes the seed (3.0 -> 2.1, 0.8 -> 0.56)",
          p2["action"] == "seed_scale"
          and abs(fields["seed"]["to"] - 2.1) < 1e-9
          and abs(fields["seed_arc"]["to"] - 0.56) < 1e-9, p2["changes"])
    check("repair: a seed change declares that it invalidates the calibration",
          "calibrated" in (p2["calibration_impact"] or ""), p2["calibration_impact"])
    p3 = FM.plan_repair(_diag("mesh"), 3, LADDER)
    check("repair: mesh rung 3 is 'none' -- no honest change is left",
          p3["action"] == "none" and p3["applicable"] is False, p3)
    p9 = FM.plan_repair(_diag("mesh"), 99, LADDER)
    check("repair: an over-budget counter clamps to the last rung instead of raising",
          p9["action"] == "none" and p9["attempt"] == 99, p9)

    pm = FM.plan_repair(_diag("memory"), 1, LADDER, current={"memory_mb": 1000000})
    check("repair: memory is set to an ABSOLUTE value, not divided from the old one",
          pm["params"]["value"] == 2048, pm)
    pc = FM.plan_repair(_diag("convergence"), 1, LADDER)
    check("repair: convergence rung 1 retunes the step in place",
          pc["action"] == "step_control"
          and dict((c["field"], c["to"]) for c in pc["changes"])["step.initial_inc"]
          == 0.05, pc)
    pd = FM.plan_repair(_diag("driver"), 1, LADDER)
    check("repair: a driver death changes no parameter (clean + resubmit is the fix)",
          pd["action"] == "none" and pd["changes"] == [], pd)
    pl = FM.plan_repair(_diag("license"), 1, LADDER)
    check("repair: a licence failure waits instead of touching the model",
          pl["action"] == "wait" and pl["params"]["seconds"] == 5.0, pl)

    bad = {"repair": {"mesh": {"steps": [{"action": "rebless_the_mesh"}]}}}
    check("repair: a typo in policy raises instead of silently doing nothing",
          _raises(lambda: FM.plan_repair(_diag("mesh"), 1, bad), ValueError))
    check("repair: every declared action has an implementation",
          all(a in FM.ACTIONS for a in (s.get("action") for ladder in LADDER["repair"].values()
                                        if isinstance(ladder, dict)
                                        for s in (ladder.get("steps") or []))),
          FM.ACTIONS)
    check("repair: the action list is the only vocabulary (no free text)",
          FM.ACTIONS == ("none", "preset", "seed_scale", "memory_mb",
                         "step_control", "wait"), FM.ACTIONS)


def main():
    test_order()
    test_channels()
    test_fixtures()
    test_fast_fail()
    test_replay()
    test_repair()
    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("FAILED: " + "; ".join(FAIL))
        return 1
    print("FAILURE_MODES_SELFTEST OK: %d checks" % len(PASS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
