#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mesh-refinement study: three levels in, one verdict out.  Pure functions.

Why this module exists
----------------------
Before knife 7 the convergence rung (``L2`` in ``verification.py``) read a
hand-written evidence JSON with two levels and a precomputed relative
difference.  Two things were wrong with that: the numbers were frozen at the
moment somebody ran them once, and a two-level comparison cannot tell a
converging sequence from a sequence that is simply stuck (a stress
singularity does exactly that: every mesh stops at the same wrong value).

So the run now meshes three levels and this module judges the sequence.  It is
deliberately pure -- no file IO, no Abaqus, no policy reads -- because the same
code has to serve two callers that must never disagree: the in-run station
(``workflow.py``) and the offline replay (``scripts/convergence_study.py``).
Two implementations of "relative difference and order" would sooner or later
produce "passes in the run, fails in the review".

The arithmetic
--------------
``h_i = N_i ** (-1/d)`` where ``N_i`` is the MEASURED element count, not the
nominal seed.  This is not pedantry: on the plate package a seed ratio of 1.5
produced an element-count ratio of 3.93, because the hole-edge transition rings
collapse when the seed gets coarse.  Using nominal seeds would compute an order
of ~4 and then reject the run for "order out of range" -- punishing a perfectly
good second-order solution for our own arithmetic.

Three-point Richardson, with ``r`` the (checked, near-equal) refinement ratio:

    p     = ln(|v2 - v1| / |v3 - v2|) / ln(r)
    v_ex  = v3 + (v3 - v2) / (r**p - 1)
    GCI   = safety * |(v3 - v2) / v3| / (r**p - 1)

Preconditions are checked, not assumed: the two ratios must agree within
``r_tol``, the differences must decay monotonically, and ``p`` must land in
``order_range``.  When a precondition fails we say so and compute NOTHING.
A made-up order is worse than no order.

Which number does the anchor comparison use?
--------------------------------------------
An order inside ``order_range`` only means "the sequence decays"; it does not
mean the extrapolation is worth quoting.  Three-point Richardson amplifies
noise by ``1 / (r**p - 1)``, so at a low measured order the "grid-independent"
value moves further from the finest mesh than the noise it is built from.  The
plate hole showed this twice: measured orders of 1.26 and 3.42 on the same
recipe (theoretical 2.0), and the 1.26 run extrapolated to 3.1319 while the
finest mesh read 3.0568 -- a run that reproduced its calibration target to 1e-8
was then failed by 3.6% against the published anchor, purely on extrapolation.

So the extrapolation has a trust floor, ``order_min_trusted`` (default 1.4, i.e.
70% of the second-order ideal).  Above it the extrapolated value is the judged
number; below it we still REPORT the extrapolation (with the order next to it)
but the judged number is the FINEST RAW value, and ``measured_source`` says
which one was used so the report cannot quietly swap them.  The band on
extrapolation distance is only judged when the order is trusted -- judging a
band on a number we just declared unusable would reject runs for our own
arithmetic.

What this module cannot do
--------------------------
It cannot distinguish "genuinely second-order" from "all three meshes stuck at
the same wrong value".  A frozen value is flagged as SUSPECT, but a slow
singularity drift looks exactly like convergence.  Only the third-party anchor
(L3) can falsify that, which is why the plate's L2 verdict is never reported on
its own.
"""

from __future__ import annotations

import math

VERDICTS = ("PASS", "HARD_FAIL", "NOT_ENOUGH", "SUSPECT")

#: trend kinds, in decision order.  The order is the point: a sequence whose
#: values never move is not "monotone", it is a broken measurement.
#: ``unsettled`` (knife 11) sits with the non-decaying kinds because that is
#: what spawns it -- a sequence that does not decay, whose steps are too small
#: to be evidence of anything.
TRENDS = ("constant", "unsettled", "oscillating", "diverging", "monotone", "unknown")

#: below this relative change a value is considered frozen (float noise only)
CONST_REL = 1.0e-9

#: Floor on the measured order before a three-point extrapolation may be used as
#: the judged number.  1.4 is 70% of the second-order ideal: an order that low is
#: a mesh that has not entered its asymptotic range yet, and Richardson then
#: amplifies noise by 1/(r**p - 1) instead of improving the estimate.  Overridable
#: per task through ``mesh_study.order_min_trusted``; the value belongs to the
#: family (cube and plate both use 1.4 today), not to this module.
ORDER_MIN_TRUSTED = 1.4

#: Resolution floor for a NON-DECAYING sequence (knife 11).  ``|d32| > |d21|``
#: is the shape of divergence, but on a point-peak quantity it is also the shape
#: of a peak node walking between meshes: the plate's KT_gross at d/W=0.3,
#: L=600 mm moved 0.23% then 0.33% per level while its own U3_MIN settled to
#: 0.03%, and calling that "the discretisation family is broken" produced an
#: rc=6 on a run whose anchor comparison read 0.906% against a 2% band.  Below
#: this floor the direction of the last step is not evidence, so no trend is
#: claimed: the verdict becomes NOT_ENOUGH ("we could not settle it"), never
#: HARD_FAIL ("you got it wrong").  Overridable per task through
#: ``mesh_study.trend_floor``.
#:
#: Why 0.5% and not something else: the floor is only constrained by data, and
#: knife 11 bracketed it from both sides on the same quantity (KT_gross).
#: Largest observed peak-node walk: 0.33% (d/W=0.3, L=600 -> must stay below
#: the floor, or that run is accused again).  Smallest observed real divergence:
#: 1.09% (d/W=0.15, L=300, where M1..M3 walk AWAY from the anchor, 0.42% ->
#: 0.68% -> 1.79%, and the last step is 4x the previous one).  Any value in
#: (0.33%, 1.09%) separates those two runs; 0.5% is the pick, and the interval
#: -- not the point -- is what the runs measured.
TREND_FLOOR = 0.005


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def h_of(elements, h_dim):
    """Characteristic size from a MEASURED element count."""
    if not elements or elements <= 0:
        raise ValueError("element count must be positive, got %r" % (elements,))
    if not h_dim or h_dim <= 0:
        raise ValueError("h_dim must be positive, got %r" % (h_dim,))
    return float(elements) ** (-1.0 / float(h_dim))


def _rel(a, b):
    den = max(abs(a), abs(b), 1e-300)
    return abs(a - b) / den


def _sign(x):
    return 0 if x == 0 else (1 if x > 0 else -1)


def _fmt(value):
    if value is None:
        return "n/a"
    if value == 0:
        return "0"
    if abs(value) >= 1.0e-3 and abs(value) < 1.0e5:
        return "%.6g" % value
    return "%.4e" % value


# --------------------------------------------------------------------------
# trend of one metric
# --------------------------------------------------------------------------
def trend_of(values, const_rel=CONST_REL, floor_rel=TREND_FLOOR):
    """Classify a coarse -> fine value sequence.  Returns a dict.

    ``values`` is length 3 (M1, M2, M3 in coarse-to-fine order); ``None`` means
    that level produced no value (failed or had no ODB).

    Kinds, first match wins:
        unknown      fewer than three usable values -- no trend can be claimed
        constant     the mesh changed, the number did not (suspect)
        unsettled    the sequence does not decay, but every step is below
                     ``floor_rel`` -- see TREND_FLOOR.  Not a trend claim.
        oscillating  the difference changes sign
        diverging    the later difference is larger than the earlier one
        monotone     the later difference is smaller -- the only converging shape

    The dict also carries the two step sizes and their magnitudes relative to
    the value, because downstream decides two different things from them:
    ``amp_rel`` (the larger step) tests the floor, and ``step_rel`` (the LAST
    step) is the error bar a single reading still carries.
    """
    if any(v is None for v in values) or len(values) != 3:
        return {"kind": "unknown", "usable": sum(1 for v in values if v is not None),
                "why": "need three levels with a value each"}
    v1, v2, v3 = [float(v) for v in values]
    d21 = v2 - v1
    d32 = v3 - v2
    scale = max(abs(v1), abs(v2), abs(v3), 1e-300)
    detail = {"usable": 3, "d21": d21, "d32": d32, "scale": scale,
              "amp_rel": max(abs(d21), abs(d32)) / scale,
              "step_rel": abs(d32) / scale}

    if detail["amp_rel"] <= const_rel:
        return dict(detail, kind="constant",
                    why="the mesh changed but the value did not (the refinement did not take "
                        "effect, or the wrong field was read)")
    if _sign(d21) and _sign(d32) and _sign(d21) != _sign(d32):
        kind, why = "oscillating", "the difference changes sign between the two steps"
    elif abs(d32) > abs(d21):
        kind, why = ("diverging",
                     "the finer step moved the value further than the coarser step")
    elif abs(d32) < abs(d21):
        kind, why = "monotone", "the difference decays monotonically"
    else:
        # |d21| == |d32| with the same sign: the error is not decaying with h at
        # all.  This is NOT the flat case above -- the value moved plenty, it just
        # moved by the same amount each time.  It used to share the "the value did
        # not change" wording, which printed a sentence the numbers contradicted.
        kind, why = ("constant",
                     "each refinement step moved the value by the same amount, so the "
                     "discretisation error is not decaying with h")
    # Knife 11: a non-decaying sequence whose whole movement sits under the
    # resolution floor is not evidence of divergence, it is evidence that we
    # cannot resolve the trend.  Saying so with its own kind keeps the label and
    # the verdict in agreement -- the knife-4 defect was a report printing
    # "diverging" next to a verdict that had quietly downgraded to NOT_ENOUGH.
    if kind in ("oscillating", "diverging") and detail["amp_rel"] <= floor_rel:
        return dict(detail, kind="unsettled",
                    why="the sequence does not decay, but both steps (%.3f%% / %.3f%%) "
                        "are below the %.3g%% resolution floor: as likely a peak node "
                        "moving between meshes as a diverging family"
                        % (100.0 * abs(d21) / scale, 100.0 * abs(d32) / scale,
                           100.0 * floor_rel))
    return dict(detail, kind=kind, why=why)


# --------------------------------------------------------------------------
# refinement ratios (measured, not nominal)
# --------------------------------------------------------------------------
def ratios(levels, h_dim):
    """Refinement ratios between adjacent levels, coarse -> fine.

    Returns ``(r1, r2, detail)`` where ``detail`` has the h values.  Missing or
    failed levels make a ratio unavailable (``None``), never 1.0.
    """
    hs = []
    for lvl in levels:
        if lvl.get("ok") and lvl.get("elements"):
            hs.append(h_of(lvl["elements"], h_dim))
        else:
            hs.append(None)
    r1 = (hs[0] / hs[1]) if hs[0] and hs[1] else None
    r2 = (hs[1] / hs[2]) if hs[1] and hs[2] else None
    return r1, r2, {"h": hs}


def check_ratios(r1, r2, r_tol):
    """Are the two ratios close enough to use one ``r`` in the formula?"""
    if not r1 or not r2:
        return False, "a refinement ratio is missing (a level did not produce a mesh)"
    if r1 <= 1.0 or r2 <= 1.0:
        return False, ("refinement is not in the right direction (r=%.4g / %.4g); "
                       "the levels are out of order or a mesh did not take effect" % (r1, r2))
    if _rel(r1, r2) > r_tol:
        return False, ("the two refinement ratios differ by %.1f%% (r=%.4g / %.4g, tolerance %.0f%%); "
                       "one order cannot describe both steps"
                       % (100.0 * _rel(r1, r2), r1, r2, 100.0 * r_tol))
    return True, ""


# --------------------------------------------------------------------------
# order, extrapolation, GCI
# --------------------------------------------------------------------------
def order_of(values, r):
    """Three-point Richardson.  Returns ``(p, why_not)`` -- one of them is None."""
    v1, v2, v3 = [float(v) for v in values]
    d21, d32 = v2 - v1, v3 - v2
    if d21 == 0 or d32 == 0:
        return None, "a difference is exactly zero, so the log ratio is undefined"
    if _sign(d21) != _sign(d32):
        return None, "the differences have opposite signs (oscillating), so no order exists"
    try:
        p = math.log(abs(d21) / abs(d32)) / math.log(r)
    except (ValueError, ZeroDivisionError):
        return None, "the refinement ratio is 1, so no order exists"
    return p, None


def extrapolate(values, r, p):
    """Grid-independent estimate ``v_ex`` and its relative distance to the finest."""
    v2, v3 = float(values[1]), float(values[2])
    denom = (r ** p) - 1.0
    if abs(denom) < 1e-12:
        return None, "r**p is 1, so the extrapolation is undefined"
    v_ex = v3 + (v3 - v2) / denom
    rel = _rel(v_ex, v3)
    return v_ex, rel


def gci(values, r, p, safety):
    """Grid Convergence Index of the finest level (Roache), as a fraction."""
    v2, v3 = float(values[1]), float(values[2])
    denom = (r ** p) - 1.0
    if abs(denom) < 1e-12 or v3 == 0:
        return None
    return abs(safety * ((v3 - v2) / v3) / denom)


# --------------------------------------------------------------------------
# the verdict
# --------------------------------------------------------------------------
def judge(cfg, levels):
    """Judge a three-level study.

    ``cfg``    task study config: h_dim, r_tol, order_range, safety, primary, bands
    ``levels`` three dicts in coarse-to-fine order:
               {"tag", "reference", "elements", "nodes", "ok", "values": {metric: float}}

    Returns a JSON-friendly dict; ``verdict`` is one of VERDICTS:
        PASS        monotone, order computed, every primary metric inside its band
        HARD_FAIL   (a primary metric) diverges or oscillates -> this is a deviation
        SUSPECT     the value moved, but not the way a discretisation converges
        NOT_ENOUGH  a level is missing, or the preconditions for an order fail
    """
    cfg = cfg or {}
    h_dim = cfg.get("h_dim", 3)
    r_tol = float(cfg.get("r_tol", 0.10))
    order_range = tuple(cfg.get("order_range") or (0.5, 3.0))
    order_min_trusted = float(cfg.get("order_min_trusted", ORDER_MIN_TRUSTED))
    trend_floor = float(cfg.get("trend_floor", TREND_FLOOR))
    safety = float(cfg.get("safety", 1.25))
    bands = dict(cfg.get("bands") or {})
    primary = cfg.get("primary")
    if primary is None:
        primary = list(bands)[0] if bands else "value"

    levels = list(levels or [])
    tags = [lvl.get("tag") or ("M%d" % (i + 1)) for i, lvl in enumerate(levels)]
    out = {
        "verdict": "NOT_ENOUGH",
        "metrics": {},
        "primary": primary,
        "levels": [{"tag": tags[i],
                    "elements": (levels[i].get("elements") if i < len(levels) else None),
                    "nodes": (levels[i].get("nodes") if i < len(levels) else None),
                    "ok": bool(levels[i].get("ok")) if i < len(levels) else False,
                    "reference": bool(levels[i].get("reference")) if i < len(levels) else False}
                   for i in range(max(3, len(levels)))],
        "ratios": {"r1": None, "r2": None},
        "ratio_ok": False,
        "order": None,
        "order_trusted": None,
        "order_min_trusted": order_min_trusted,
        "gci": None,
        #: which number a downstream anchor comparison may quote, decided HERE
        #: and nowhere else: "extrapolated" when the order earned the trust
        #: floor, else "finest_raw".  None only when the finest level has no
        #: value at all.
        "measured_source": None,
        "measured_value": None,
        "reasons": [],
        "lines": [],
    }
    if len(levels) != 3:
        out["reasons"].append("expected three levels, got %d" % len(levels))

    # ---- 1. per-metric trend ------------------------------------------------
    names = []
    for lvl in levels:
        for key in (lvl.get("values") or {}):
            if key not in names:
                names.append(key)
    for name in names:
        seq = []
        for i in range(3):
            lvl = levels[i] if i < len(levels) else {}
            value = (lvl.get("values") or {}).get(name)
            seq.append(value if (lvl.get("ok") and value is not None) else None)
        out["metrics"][name] = {"values": seq,
                                "trend": trend_of(seq, floor_rel=trend_floor)}

    # The default answer to "which number may be quoted": the finest mesh's own
    # reading.  Every branch below starts here, so an unestablished order or a
    # diverging sequence still leaves a real measured number for the anchor
    # comparison instead of a blank.  Only a trusted order overwrites it.
    prim_seq = (out["metrics"].get(primary) or {}).get("values") or [None, None, None]
    if prim_seq[2] is not None:
        out["measured_source"] = "finest_raw"
        out["measured_value"] = prim_seq[2]

    # ---- 2. ratios ----------------------------------------------------------
    if len(levels) == 3:
        r1, r2, detail = ratios(levels, h_dim)
        out["ratios"] = {"r1": r1, "r2": r2, "h": detail["h"]}
        ratio_ok, why = check_ratios(r1, r2, r_tol)
        out["ratio_ok"] = ratio_ok
        if not ratio_ok:
            out["reasons"].append(why)
        r_used = math.sqrt(r1 * r2) if ratio_ok else None
        out["ratios"]["r_used"] = r_used

    # ---- 3. decide, in the order the plan fixed -----------------------------
    prim = out["metrics"].get(primary)
    hard = [n for n, m in out["metrics"].items()
            if n == primary and m["trend"]["kind"] in ("diverging", "oscillating")]
    suspect = [n for n, m in out["metrics"].items()
               if n == primary and m["trend"]["kind"] == "constant"]
    unsettled = [n for n, m in out["metrics"].items()
                 if n == primary and m["trend"]["kind"] == "unsettled"]
    unknown = [n for n, m in out["metrics"].items() if m["trend"]["kind"] == "unknown"]

    # The error bar that survives when no order could be established: how far
    # the finest level moved past the one before it.  ``l3_status`` needs it to
    # decide whether an in-band anchor comparison is still worth claiming.
    out["step_rel"] = (prim or {}).get("trend", {}).get("step_rel")

    if hard:
        out["verdict"] = "HARD_FAIL"
        out["reasons"].append("%s %s: %s" % (primary, prim["trend"]["kind"], prim["trend"]["why"]))
    elif suspect:
        out["verdict"] = "SUSPECT"
        out["reasons"].append("%s is not converging under refinement: %s"
                              % (primary, prim["trend"]["why"]))
    elif unsettled:
        out["verdict"] = "NOT_ENOUGH"
        out["reasons"].append("%s: %s" % (primary, prim["trend"]["why"]))
    elif unknown or len(levels) != 3:
        out["verdict"] = "NOT_ENOUGH"
        missing = [t for i, t in enumerate(tags) if i >= len(levels) or not levels[i].get("ok")]
        if unknown:
            out["reasons"].append("%s has no value on every level (missing: %s)"
                                  % (primary, ", ".join(missing) or "unknown"))
    elif not out["ratio_ok"]:
        out["verdict"] = "NOT_ENOUGH"
    else:
        # ---- 4. order / extrapolation for every metric that earned it -------
        r_used = out["ratios"]["r_used"]
        lo, hi = order_range
        order_bad = None          # why the primary order could not be established
        band_bad = None           # primary extrapolation distance, when out of band
        for name, metric in out["metrics"].items():
            trend = metric["trend"]
            if trend["kind"] != "monotone":
                continue
            p, why = order_of(metric["values"], r_used)
            if p is None:
                metric["order_note"] = why
                if name == primary:
                    order_bad = why
                continue
            if not (lo <= p <= hi):
                metric["order_note"] = ("order %.3g is outside the plausible range [%.3g, %.3g]"
                                        % (p, lo, hi))
                if name == primary:
                    order_bad = metric["order_note"]
                continue
            v_ex, rel = extrapolate(metric["values"], r_used, p)
            band = bands.get(name)
            trusted = p >= order_min_trusted
            metric.update({"order": p, "order_trusted": trusted,
                           "extrapolated": v_ex, "extrap_rel": rel,
                           "gci": gci(metric["values"], r_used, p, safety),
                           "band": band})
            if not trusted:
                metric["order_note"] = ("order %.3g is below the trusted floor %.3g: "
                                        "the mesh has not reached its asymptotic range, "
                                        "so the three-point value is reported but not judged"
                                        % (p, order_min_trusted))
            # A band on the distance between the finest value and the
            # extrapolation only means something when the extrapolation means
            # something.  Below the floor the band is left unjudged on purpose,
            # not silently passed.
            if band is not None and trusted:
                metric["band_ok"] = bool(rel is not None and rel <= band)
                metric["band_judged"] = True
                if name == primary and not metric["band_ok"]:
                    band_bad = rel
            elif band is not None:
                metric["band_ok"] = None
                metric["band_judged"] = False
        if prim is not None:
            out["order"] = prim.get("order")
            out["order_trusted"] = prim.get("order_trusted")
            out["gci"] = prim.get("gci")
            out["extrapolated"] = prim.get("extrapolated")
            out["extrap_rel"] = prim.get("extrap_rel")
            if prim.get("order_trusted") and prim.get("extrapolated") is not None:
                out["measured_source"] = "extrapolated"
                out["measured_value"] = prim.get("extrapolated")
        band = bands.get(primary)
        # The primary metric is the binding constraint: it is the one that
        # converges slowest, so a secondary metric still inside its band cannot
        # rescue a primary one that is not.  Secondary results stay in
        # metrics[key] for the report to print honestly.
        if order_bad:
            out["verdict"] = "NOT_ENOUGH"
            out["reasons"].append("the order could not be established for %s: %s"
                                  % (primary, order_bad))
        elif band_bad is not None:
            # Out-of-band is evidence, not a deviation: the three levels agree
            # with each other (the trend is monotone and the order plausible),
            # they simply have not settled enough to quote a grid-independent
            # number.  Only diverging / oscillating -- handled above -- says the
            # discretisation family itself is broken, and only that is rc 6.
            out["verdict"] = "NOT_ENOUGH"
            out["reasons"].append("%s extrapolates %.1f%% away from the finest value "
                                  "(band %.1f%%): capped, not failed"
                                  % (primary, 100.0 * band_bad, 100.0 * band))
        else:
            out["verdict"] = "PASS"
            if band is None:
                out["reasons"].append("no band declared for %s: order computed, band not judged"
                                      % primary)
            # Passing on the finest raw value when the order is below the floor
            # is not a reason (nothing is wrong) -- it is said in the one-liner
            # and on the "judged number" line, where the reader meets the number.

    out["note"] = summary_line(out)
    out["lines"] = render_lines(out)
    return out


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------
TREND_LABEL = {
    "constant": "不动",
    "unsettled": "微动",
    "oscillating": "震荡",
    "diverging": "发散",
    "monotone": "单调",
    "unknown": "未知",
}


def render_lines(result):
    """Human lines for the report.  Never invents a number that was not computed."""
    lines = []
    levels = result.get("levels") or []
    parts = []
    for lvl in levels:
        tag = lvl.get("tag")
        if not lvl.get("ok"):
            parts.append("%s 失败" % tag)
        elif lvl.get("elements"):
            parts.append("%s %s 单元%s" % (tag, _thousands(lvl["elements"]),
                                           "（基准）" if lvl.get("reference") else ""))
        else:
            parts.append("%s -" % tag)
    lines.append("- 三档网格: %s" % " · ".join(parts))

    name = result.get("primary")
    metric = (result.get("metrics") or {}).get(name) or {}
    trend = (metric.get("trend") or {}).get("kind")
    ratios = result.get("ratios") or {}
    r1, r2 = ratios.get("r1"), ratios.get("r2")
    head = "- 收敛趋势(%s): %s" % (name, TREND_LABEL.get(trend, trend or "未知"))
    if r1 and r2:
        head += " r=%.3g/%.3g" % (r1, r2)
    if metric.get("order") is not None:
        head += " p=%.2f" % metric["order"]
    lines.append(head)

    if metric.get("extrapolated") is not None:
        tail = "- 三点外推(%s): %s" % (name, _fmt(metric["extrapolated"]))
        if metric.get("extrap_rel") is not None:
            tail += "（与最细档相差 %.2f%%" % (100.0 * metric["extrap_rel"])
            if metric.get("band") is not None and metric.get("band_judged"):
                tail += "，判据带 %.1f%%" % (100.0 * metric["band"])
            tail += "）"
        if metric.get("gci") is not None:
            tail += " GCI %.2f%%" % (100.0 * metric["gci"])
        if metric.get("order_trusted") is False:
            tail += "（阶数低于可信门槛，未采用）"
        lines.append(tail)

    measured = measured_line(result)
    if measured:
        lines.append(measured)

    # A secondary metric that does not settle is a fact about the model, and the
    # verdict is not allowed to swallow it.  The plate's KT can converge while
    # its peak U3 drifts, and a report that only prints the primary trend would
    # read as "everything settled".  Only the unsettled ones are listed: printing
    # three "monotone" lines would bury the one that matters.
    #
    # ``unsettled`` is deliberately NOT in this list (knife 11).  It means "both
    # steps are below the resolution floor" -- a non-event by construction, and
    # this block is a warning block.  The calibrated plate proves the point: its
    # U3_MIN moves 9.5e-08 mm between meshes on a 2.7e-04 mm value (0.035% /
    # 0.033%, with a float-level sign flip), and printing that as a warning put
    # a line in the report that a reader had to learn to ignore.  The primary
    # metric is unaffected: its trend is printed by the head line above, which
    # does say 微动 when that is the reason the verdict capped.
    for other, m in (result.get("metrics") or {}).items():
        if other == name:
            continue
        kind = (m.get("trend") or {}).get("kind")
        if kind in ("diverging", "oscillating", "constant", "unknown"):
            lines.append("- 其余量趋势(%s): %s —— %s"
                         % (other, TREND_LABEL.get(kind, kind),
                            (m.get("trend") or {}).get("why") or "无趋势可判"))

    if result.get("verdict") in ("HARD_FAIL", "SUSPECT", "NOT_ENOUGH"):
        for reason in result.get("reasons") or []:
            lines.append("- %s 原因: %s" % (name, reason))
    return lines


def measured_line(result):
    """One line stating WHICH number the anchor comparison will quote, and why.

    Printed next to the extrapolation so the two can never be confused: on the
    plate hole the extrapolated 3.1319 and the finest raw 3.0568 differ by 2.4%,
    which is the difference between passing and failing a 2% anchor band.
    """
    value = (result or {}).get("measured_value")
    source = (result or {}).get("measured_source")
    if value is None or not source:
        return None
    name = result.get("primary")
    order = result.get("order")
    floor = result.get("order_min_trusted")
    if source == "extrapolated":
        return ("- 判据取值(%s): %s = 三点外推值（阶数 %.2f ≥ 可信门槛 %.2f）"
                % (name, _fmt(value), order, floor))
    if order is None:
        why = "阶数未能建立"
    else:
        why = "阶数 %.2f < 可信门槛 %.2f" % (order, floor)
    return ("- 判据取值(%s): %s = 最细档原始值（%s，三点外推不作判据）"
            % (name, _fmt(value), why))


def _thousands(n):
    try:
        return "{:,}".format(int(n))
    except (TypeError, ValueError):
        return str(n)


def summary_line(result):
    """The short note the verification ladder's per-level row carries.

    Deliberately terse: "L2 收敛 OK KT_gross 单调 r=1.49/1.50 p=1.98" has to fit
    on one line next to four other levels.  The verdict is only spelled out when
    it is not PASS -- writing "PASS" on every row would make the one row that
    matters invisible.  The full reasons live in ``reasons`` and are printed
    under the per-level row by verification.render_lines.
    """
    verdict = result.get("verdict") or "?"
    name = result.get("primary")
    metric = (result.get("metrics") or {}).get(name) or {}
    trend = (metric.get("trend") or {}).get("kind") or "unknown"
    bits = []
    if verdict != "PASS":
        bits.append(verdict)
    bits.append("%s %s" % (name, TREND_LABEL.get(trend, trend)))
    ratios = result.get("ratios") or {}
    if ratios.get("r1") and ratios.get("r2"):
        bits.append("r=%.2f/%.2f" % (ratios["r1"], ratios["r2"]))
    if metric.get("order") is not None:
        bits.append("p=%.2f" % metric["order"])
    if metric.get("order_trusted") is False:
        # The one-liner is where most readers meet this row, so the switch away
        # from the extrapolation has to be visible here, not only in the report.
        bits.append("(阶数偏低，判据取最细档值)")
    elif metric.get("extrap_rel") is not None:
        bits.append("外推偏差 %.2f%%" % (100.0 * metric["extrap_rel"]))
    return " ".join(bits)


def is_hard(result):
    """True when the study is a deviation (rc 6 territory), not just thin evidence."""
    return (result or {}).get("verdict") == "HARD_FAIL"
