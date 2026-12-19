#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/mesh_levels.py -- pure state machine, no CAE, no files.

Run:  <venv python> agent/mesh_levels_selftest.py
Exit: 0 all checks pass, 1 otherwise.

Two models are used on purpose:

* a SMOOTH power law, where the arithmetic of the search can be checked exactly
  (the secant should land in two or three probes);
* a STAIRCASE built from the plate's measured steps (seed 3.90 -> 3,834,
  3.95..4.00 -> 3,549, 4.05 -> 2,314), where "hit" is not guaranteed and the
  point of the test is that a miss is reported as a miss, with the trace.

And one regression that matters more than both: on the CALIBRATION board the
targets are already met, so the probe must accept the declared multipliers
without moving them.  If that ever fails, knife 12b has disturbed the mesh that
carries the published KT.
"""

from __future__ import annotations

import math
import sys

import mesh_levels as ML

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


# --------------------------------------------------------------------------
# models
# --------------------------------------------------------------------------
class Smooth(object):
    """N(s) = N0 / s**p -- the textbook case, exponent recoverable exactly."""

    def __init__(self, n0, p):
        self.n0, self.p, self.calls = n0, p, 0

    def __call__(self, s):
        self.calls += 1
        return int(round(self.n0 / (s ** self.p)))


class Staircase(object):
    """Piecewise-constant N(s): [(upper_seed_bound, count), ...].

    Seeds at or below a bound get that bound's count; above the last bound, the
    last count.  This is the shape a re-mesh actually produces.
    """

    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = 0

    def __call__(self, s):
        self.calls += 1
        for bound, count in self.steps:
            if s <= bound:
                return count
        return self.steps[-1][1]


#: the plate's measured transition (seed -> elements), coarse side included
PLATE_STEPS = [(3.20, 5200), (3.90, 3834), (4.001, 3549), (4.05, 2314)]


def run(measure, start, target, **kw):
    probe = ML.LevelProbe(target, **kw)
    scale = start
    while scale is not None:
        probe.observe(scale, measure(scale))
        scale = probe.next_scale()
    return probe.result()


def main():
    # ------------------------------------------------------------------
    # 1. the regression that protects the calibration
    # ------------------------------------------------------------------
    CAL_COUNTS = {"M1": 3549, "M2": 7092, "M3": 15996}
    ratios = ML.count_ratios(
        [{"tag": "M1"}, {"tag": "M2", "reference": True}, {"tag": "M3"}],
        CAL_COUNTS)
    check("targets: count ratios are the calibration's, to 1e-6",
          abs(ratios["M1"] - 0.5004230) < 5e-7 and abs(ratios["M3"] - 2.2554992) < 5e-7,
          ratios)

    t_m1 = int(round(7092 * ratios["M1"]))
    t_m3 = int(round(7092 * ratios["M3"]))
    check("targets: the calibration's own counts qualify as hits",
          t_m1 == 3549 and t_m3 == 15996, (t_m1, t_m3))

    r_m1 = run(Staircase([(1.31667, 3549), (1.0, 7092), (9.9, 15996)]), 1.31667, t_m1)
    check("calibration: M1 accepts its declared seed without moving",
          r_m1["probes"] == 1 and r_m1["hit"] and abs(r_m1["scale"] - 1.31667) < 1e-9,
          r_m1)
    r_m3 = run(Staircase([(0.80, 15996), (1.0, 7092), (9.9, 3549)]), 0.79333, t_m3)
    check("calibration: M3 accepts its declared seed without moving",
          r_m3["probes"] == 1 and r_m3["hit"] and abs(r_m3["scale"] - 0.79333) < 1e-9,
          r_m3)

    # the consequence the whole knife exists for: same r1/r2 as the calibration
    n1, n2, n3 = r_m1["elements"], 7092, r_m3["elements"]
    r1 = (float(n2) / n1) ** 0.5
    r2 = (float(n3) / n2) ** 0.5
    check("calibration: the pair reproduces r=1.4136/1.5018 and passes the 10% check",
          abs(r1 - 1.413616) < 1e-5 and abs(r2 - 1.501832) < 1e-5
          and ML.ratio_spread(r1, r2) < 0.10, (r1, r2))

    check("targets: an undeclared level is not invented",
          set(ML.count_ratios([{"tag": "M1"}, {"tag": "M2", "reference": True}],
                              {"M1": 10, "M2": 20})) == {"M1"},
          ML.count_ratios([{"tag": "M1"}, {"tag": "M2", "reference": True}],
                          {"M1": 10, "M2": 20}))
    check("targets: no reference level means no targets, never a guess",
          ML.count_ratios([{"tag": "M1"}, {"tag": "M2"}], {"M1": 10, "M2": 20}) == {},
          ML.count_ratios([{"tag": "M1"}, {"tag": "M2"}], {"M1": 10, "M2": 20}))

    # ------------------------------------------------------------------
    # 2. a smooth law: the arithmetic of the search
    # ------------------------------------------------------------------
    m = Smooth(7092.0, 2.0)
    r = run(m, 3.0, 6000)
    check("smooth: lands inside the tolerance",
          r["hit"] and abs(r["drift"]) <= ML.DEFAULT_TOL, r)
    check("smooth: two or three probes, not the whole budget",
          r["probes"] <= 3, r["probes"])
    check("smooth: the trace is complete and starts where we asked",
          len(r["trace"]) == r["probes"] and r["trace"][0]["seed_scale"] == 3.0,
          r["trace"])

    # exponent recovery from two bracketing points (N ~ s**-2.5)
    p = ML.LevelProbe(1000.0)
    p.observe(1.0, 1000.0)
    p.observe(2.0, 1000.0 * 2.0 ** -2.5)
    check("exponent: recovers 2.5 from two points (counts are integers)", abs(p.exponent() - 2.5) < 0.01,
          p.exponent())
    p.observe(0.5, 1000.0 * 0.5 ** -2.5)
    check("exponent: still 2.5 once the target is bracketed on both sides",
          abs(p.exponent() - 2.5) < 0.01, p.exponent())

    # a plateau must not produce a zero/negative exponent
    q = ML.LevelProbe(1000.0)
    q.observe(1.0, 1200)
    q.observe(1.1, 1200)
    check("exponent: a plateau falls back to the first guess, never 0",
          q.exponent() == ML.FIRST_EXPONENT, q.exponent())
    check("plateau: detected from two equal counts at two seeds", q.plateau())
    nxt = q.next_scale()
    plain = 1.0 * math.exp(math.log(1200.0 / 1000.0) / ML.FIRST_EXPONENT)
    check("plateau: the next step is the secant's, multiplied by the gain",
          nxt is not None and nxt > plain * 1.05, (nxt, plain))

    # ------------------------------------------------------------------
    # 3. a real staircase: misses are reported, not hidden
    # ------------------------------------------------------------------
    # target 3,600 sits 6.5% above the 3,834 step; reachable only past 3.90
    r = run(Staircase(PLATE_STEPS), 3.4, 3600)
    check("staircase: a reachable target is found across a wider step",
          r["hit"] and r["elements"] == 3549, r)
    check("staircase: ... and it took more than one probe to get there",
          r["probes"] > 1, r["probes"])

    # 3,680 lies between the steps (3,834 = +4.2%, 3,549 = -3.6%): unreachable
    r = run(Staircase(PLATE_STEPS), 3.4, 3680)
    check("staircase: an unreachable target reports hit=False", not r["hit"], r)
    check("staircase: ... and still returns the closest step it saw",
          r["elements"] in (3549, 3834), r["elements"])
    check("staircase: ... after spending at most max_probes measurements",
          r["probes"] <= ML.DEFAULT_MAX_PROBES, r["probes"])
    check("staircase: ... with every measurement in the trace",
          len(r["trace"]) == r["probes"], r["trace"])

    # one probe means "no search happened", which the caller must be able to tell
    # apart from "searched and gave up"
    r = run(Staircase(PLATE_STEPS), 3.95, 3549)
    check("staircase: starting on the answer costs exactly one probe",
          r["probes"] == 1 and r["hit"], r)

    # ------------------------------------------------------------------
    # 4. degenerate inputs
    # ------------------------------------------------------------------
    def broken_then_fine(probe_scale):
        return 0 if probe_scale > 3.0 else 3549

    r = run(broken_then_fine, 3.4, 3549, anchor_scale=1.0)
    check("failed mesh: a zero-element seed is stepped back toward the anchor",
          r["hit"] and r["elements"] == 3549, r)
    check("failed mesh: the zero stays in the trace as evidence",
          any(p["elements"] == 0 for p in r["trace"]), r["trace"])

    r = run(Smooth(7092.0, 2.0), 1.0, 1000000, band=(0.25, 1.0))
    check("band: a target past the band is clamped, and says so",
          r["band_clamped"] and all(0.25 <= p["seed_scale"] <= 1.0 for p in r["trace"]),
          r)

    probe = ML.LevelProbe(1000.0, max_probes=1)
    probe.observe(1.0, 2000)
    check("budget: max_probes=1 stops immediately, even when off target",
          probe.next_scale() is None and not probe.hit(), probe.result())

    # dedupe: a prediction that lands on a probed seed must not re-measure it
    d = ML.LevelProbe(1000.0)
    d.observe(1.0, 1000.0)
    check("dedupe: already at target -> no next scale", d.next_scale() is None, d.trace)
    d2 = ML.LevelProbe(1000.0)
    d2.observe(1.0, 8000.0)
    nxt = d2.next_scale()
    check("dedupe: the next seed is not one already measured",
          nxt is not None and abs(nxt - 1.0) > 1e-6, nxt)

    # ------------------------------------------------------------------
    # 5. the real failing case: 350x300x10, d=30 (Run_150124)
    # ------------------------------------------------------------------
    # Three measured points from that run; log-log interpolation between them
    # stands in for the staircase (the test is about direction and outcome, not
    # about predicting that specific mesh).
    PTS = [(0.79333, 27488), (1.0, 12774), (1.31667, 7410)]

    def interp(s):
        pts = sorted(PTS, key=lambda p: p[0])
        lo, hi = pts[0], pts[1]
        if s <= pts[0][0]:
            lo, hi = pts[0], pts[1]
        elif s >= pts[-1][0]:
            lo, hi = pts[-2], pts[-1]
        else:
            for i in range(len(pts) - 1):
                if pts[i][0] <= s <= pts[i + 1][0]:
                    lo, hi = pts[i], pts[i + 1]
                    break
        t = (math.log(s) - math.log(lo[0])) / (math.log(hi[0]) - math.log(lo[0]))
        return int(round(math.exp(math.log(lo[1]) + t * (math.log(hi[1]) - math.log(lo[1])))))

    anchor = 12774
    before = [(7410, 12774), (12774, 27488)]
    b1 = (12774.0 / before[0][0]) ** 0.5
    b2 = (before[1][1] / 12774.0) ** 0.5
    check("run_150124: the declared levels really do miss the 10% check",
          ML.ratio_spread(b1, b2) > 0.10, (b1, b2, ML.ratio_spread(b1, b2)))

    r_m1 = run(interp, 1.31667, int(round(anchor * 0.5004230118)))
    r_m3 = run(interp, 0.79333, int(round(anchor * 2.2554992)))
    a1 = (float(anchor) / r_m1["elements"]) ** 0.5
    a2 = (float(r_m3["elements"]) / anchor) ** 0.5
    check("run_150124: after resolving, the pair fits inside the 10% check",
          ML.ratio_spread(a1, a2) < 0.10,
          (a1, a2, ML.ratio_spread(a1, a2), r_m1, r_m3))
    check("run_150124: both levels needed real searching (more than one probe)",
          r_m1["probes"] > 1 and r_m3["probes"] > 1, (r_m1["probes"], r_m3["probes"]))

    print("")
    print("MESH_LEVELS_SELFTEST: %d passed, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
