#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Solve each mesh level's seed from an element-count target (knife 12b).

The problem this fixes
----------------------
The three levels used to be declared as fixed *seed multipliers*
(plate: 1.3167 / 1.0 / 0.7933).  Those numbers were not guessed -- they were
measured onto the element-count staircase of the CALIBRATION board, where they
produce 3,549 / 7,092 / 15,996 elements, i.e. refinement ratios 1.4136 / 1.5018
(5.9% apart, inside the 10% check).  A multiplier is a statement about ONE
geometry.  On a different board the same multipliers land on a different part of
the staircase, the two ratios drift apart, and ``mesh_study.check_ratios``
refuses to compute an order.  It is right to refuse: the three-point Richardson
formula in that module carries a single ``r``, so two different ratios cannot
both be described by the recovered order.

Measured example (runs/2026-10-28_webui/Run_150124, 350x300x10, d=30): the same
multipliers gave 7,410 / 12,774 / 27,488 elements -> r = 1.313 / 1.467, 10.5%
apart.  The run then reported "L2 收敛 NOT_ENOUGH" -- not because the mesh was
bad, but because the experiment was mis-aimed.

The rule
--------
Targets are COUNT ratios copied from the calibration run, not seed ratios:

    N(M1) / N(M2) = 3,549 / 7,092  = 0.5004230
    N(M3) / N(M2) = 15,996 / 7,092 = 2.2554992

The reference level keeps the seed it declares, because that seed carries the
calibration (its ODB is the one the published KT was measured on).  The other
levels are driven to their count targets.  On the calibration board the targets
are already met, so nothing moves -- the same numbers come out bit for bit.
On another board the same two ratios are reproduced, so the study can compute an
order instead of declining.

Why not solve for the seed analytically: seed -> element count is a STAIRCASE,
not a function.  Measured on the plate (seed -> elements): 3.90 -> 3,834,
3.95..4.00 -> 3,549, 4.05 -> 2,314.  The local exponent ``d lnN / d lns`` is
between 2.5 and 3.5 depending on where you stand.  So the mapping has to be
probed, and a probe costs one mesh (~0.6-1.1 s measured on 7k-27k elements).

What this module does NOT promise
---------------------------------
A hit.  Steps can straddle the target.  When they do, ``hit`` is False and the
closest step is returned with its trace, so the caller can print "tried 3 seeds,
closest 6,412 of 6,387 (+0.4%)" instead of inventing an order.  A miss leaves
the study saying NOT_ENOUGH, which is the truth.
"""

from __future__ import annotations

import math

#: Target tolerance, as a fraction of the target element count.  Not a free
#: parameter: it is bounded by what the ratio check can still absorb.  With
#: r = sqrt(N_anchor / N_level), a count error ``t`` moves r by about ``t/2``,
#: so two levels erring in opposite directions move the SPREAD by ~``t``.  The
#: calibration pair already sits 5.87% apart against the 10% check; 3.5% of
#: count error lands the worst case at ~9.3%, inside the check with 0.7 points
#: of margin.  5% would put it at 10.7% -- a "hit" that fails the next gate is
#: worse than an honest miss, so the tolerance is set by the gate, not by taste.
DEFAULT_TOL = 0.035

#: Measurements per level, including the first one.  Two is the minimum that can
#: measure a slope; the third and fourth cover a secant overshoot and a plateau
#: that had to be jumped.  Bounded because each probe is a kernel round trip
#: (~1.2 s on 27k elements, measured) inside a 45 s command budget.
DEFAULT_MAX_PROBES = 4

#: Sanity band on the multiplier.  0.25 means a seed four times finer than
#: declared; beyond that the target is not a level of this study, it is a
#: different experiment, and a runaway would eat the 45 s command budget.
DEFAULT_BAND = (0.25, 4.0)

#: First guess for ``d lnN / d lns`` before any slope can be measured.  3.0 sits
#: between the two slopes the plate actually showed (2.52 going coarse from the
#: reference, 3.51 going fine), so the first shot is a compromise, not a claim.
FIRST_EXPONENT = 3.0

#: Clamp on a MEASURED slope.  Outside this the two points are not describing a
#: refinement -- usually a plateau (same count at two seeds) or a mesh that
#: collapsed, and extrapolating such a slope shoots the seed to the band edge.
EXPONENT_RANGE = (1.0, 8.0)

#: How much further to step when the last two probes returned the SAME element
#: count.  A plateau means the step we took was narrower than one stair, so the
#: secant's own slope (which reads as flat) would keep us crawling along it: on
#: the plate a 15%-wide seed window returns exactly 3,834 elements.  Multiplying
#: the log-step by this factor escapes the plateau.
#:
#: SEARCH heuristic, not a calibration: it changes how fast the search arrives,
#: never whether a level is accepted (acceptance is always the measured count
#: against the target).  Every probe is printed, so a bad gain is visible.
PLATEAU_GAIN = 3.0


def _clamp(x, lo, hi):
    return lo if x < lo else (hi if x > hi else x)


def _rel(a, b):
    den = max(abs(a), abs(b), 1e-300)
    return abs(a - b) / den


class LevelProbe(object):
    """One level's seed search, driven from outside so the caller owns the clock.

    The workflow cannot run a loop inside a kernel command (45 s cap, and a
    half-finished mesh is a half-finished model), so this object is a pure state
    machine: the caller measures, calls :meth:`observe`, asks for
    :meth:`next_scale`, and stops when it gets ``None``.  That also makes the
    whole search testable without CAE.
    """

    def __init__(self, target, tol=DEFAULT_TOL, max_probes=DEFAULT_MAX_PROBES,
                 band=DEFAULT_BAND, exponent0=FIRST_EXPONENT,
                 anchor_scale=None):
        self.target = float(target)
        self.tol = float(tol)
        self.max_probes = max(1, int(max_probes))
        self.lo, self.hi = float(band[0]), float(band[1])
        self.exponent0 = float(exponent0)
        #: Scale to fall back toward when a mesh produced no elements at all.
        self.anchor_scale = float(anchor_scale) if anchor_scale else 1.0
        #: [(scale, elements)] in the order they were measured.
        self.trace = []
        #: True once any prediction had to be cut by the band.
        self.band_clamped = False

    # -- input ---------------------------------------------------------
    def observe(self, scale, elements):
        """Record one measurement.  ``elements`` may be 0 (meshing failed)."""
        try:
            n = int(round(float(elements or 0)))
        except (TypeError, ValueError):
            n = 0
        self.trace.append((float(scale), n))

    # -- state ---------------------------------------------------------
    def hit(self):
        best = self.best()
        if not best or best[1] <= 0:
            return False
        return _rel(best[1], self.target) <= self.tol

    def best(self):
        """The measurement closest to the target, in log space.

        Log space on purpose: being 10% high and 10% low are equally wrong, and
        a linear comparison would prefer the high side on a coarse level.

        Ties go to the MOST RECENT measurement, not the first one.  Two seeds
        that return the same count are exactly what a plateau looks like, and
        returning the older one makes the next step start from a seed the search
        has already moved past -- measured: a search walked 3.40 -> 3.47 -> 3.62
        and then predicted from 3.40 again, crawling along the plateau until the
        probe budget ran out.
        """
        good = [(i, s, n) for i, (s, n) in enumerate(self.trace) if n > 0]
        if not good:
            return self.trace[-1] if self.trace else (1.0, 0)
        _i, s, n = min(good, key=lambda p: (abs(math.log(float(p[2]) / self.target)), -p[0]))
        return (s, n)

    def exponent(self):
        """Local ``-d lnN / d lns`` from the two points that bracket the target.

        Bracketing (rather than using the two extremes) is what keeps a
        staircase readable: the step next to the target is the step whose slope
        predicts where the target lives.
        """
        good = [(s, n) for s, n in self.trace if n > 0]
        if len(good) < 2:
            return self.exponent0
        above = [p for p in good if p[1] >= self.target]
        below = [p for p in good if p[1] < self.target]
        if above and below:
            a = min(above, key=lambda p: p[1])
            b = max(below, key=lambda p: p[1])
        else:
            ordered = sorted(good, key=lambda p: p[0])
            a, b = ordered[0], ordered[-1]
        ds = math.log(a[0] / b[0])
        dn = math.log(float(a[1]) / float(b[1]))
        if abs(ds) < 1e-12:
            return self.exponent0
        p = -dn / ds
        if not p > 0:
            return self.exponent0
        return _clamp(p, EXPONENT_RANGE[0], EXPONENT_RANGE[1])

    def plateau(self):
        """True when the last two probes returned the same count at two seeds."""
        if len(self.trace) < 2:
            return False
        (s1, n1), (s2, n2) = self.trace[-2], self.trace[-1]
        return n1 > 0 and n1 == n2 and _rel(s1, s2) > 1e-9

    # -- next move -----------------------------------------------------
    def next_scale(self):
        """The next multiplier to try, or ``None`` when the search is over."""
        if not self.trace or len(self.trace) >= self.max_probes or self.hit():
            return None
        scale, n = self.best()
        if n <= 0:
            # A mesh with no elements is not evidence about the staircase; it
            # says this seed is unusable on this geometry.  Walk back toward the
            # anchor (geometric midpoint, so "half way" means the same in both
            # directions) rather than extrapolating from a zero.
            cand = math.sqrt(max(scale, 1e-12) * max(self.anchor_scale, 1e-12))
            return self._dedupe(self._limit(cand), scale)
        # Secant in log-log: where the local exponent says the target lives.
        move = math.log(float(n) / self.target) / self.exponent()
        if self.plateau():
            move *= PLATEAU_GAIN
        cand = scale * math.exp(move)
        return self._dedupe(self._limit(cand), scale)

    def _limit(self, cand):
        if cand < self.lo:
            self.band_clamped = True
            return self.lo
        if cand > self.hi:
            self.band_clamped = True
            return self.hi
        return cand

    def _dedupe(self, cand, from_scale):
        """Refuse to re-measure a seed we already have a number for.

        A staircase makes this likely: the secant can predict a seed 1e-9 away
        from one already probed, and a second identical mesh would burn a probe
        to learn nothing.  Nudge to the side that has not been tried, preferring
        the direction the search was already heading.
        """
        tried = [s for s, _ in self.trace]
        if not any(_rel(cand, s) < 1e-6 for s in tried):
            return cand
        up = cand * 1.05
        down = cand / 1.05
        going_coarse = cand >= from_scale
        order = (up, down) if going_coarse else (down, up)
        for option in order:
            if not (self.lo <= option <= self.hi):
                continue
            if not any(_rel(option, s) < 1e-6 for s in tried):
                return option
        return None

    # -- answer --------------------------------------------------------
    def result(self):
        """What the caller records for this level."""
        scale, n = self.best()
        drift = None if n <= 0 else (float(n) - self.target) / self.target
        return {"scale": scale, "elements": n,
                "target_elements": int(round(self.target)),
                "drift": drift,
                "hit": bool(drift is not None and abs(drift) <= self.tol),
                "probes": len(self.trace),
                "band_clamped": self.band_clamped,
                "trace": [{"seed_scale": s, "elements": e} for s, e in self.trace]}


def count_ratios(levels, counts):
    """Element-count ratios to the reference level, for the levels that ran.

    Used to RECORD what a calibration run actually produced, so the targets in
    the policy are measured numbers with a provenance, not numbers typed in by
    hand.  ``levels`` is the policy's level list, ``counts`` maps tag -> elements.
    """
    ref = None
    for lvl in levels or []:
        if lvl.get("reference"):
            ref = lvl.get("tag")
    if ref is None:
        return {}
    base = (counts or {}).get(ref)
    if not base:
        return {}
    out = {}
    for lvl in levels or []:
        tag = lvl.get("tag")
        n = (counts or {}).get(tag)
        if tag == ref or not n:
            continue
        out[tag] = float(n) / float(base)
    return out


def ratio_spread(r1, r2):
    """How far apart two refinement ratios are, as a fraction of the larger.

    Same definition ``mesh_study.check_ratios`` uses, repeated here only so the
    probe's own self-test can assert the consequence of a hit without importing
    the judging module (which owns a different question).
    """
    if not r1 or not r2:
        return None
    return abs(r1 - r2) / max(abs(r1), abs(r2))
