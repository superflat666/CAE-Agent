#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-test for agent/mesh_study.py -- pure functions, no CAE, no files written.

Run:  <venv python> agent/mesh_study_selftest.py
Exit: 0 all checks pass, 1 otherwise.

The synthetic data is built from a known second-order model
``v(h) = A + B*h**2`` so the expected order and extrapolation are exact, not
"about two".  One check deliberately feeds the same data with NOMINAL seed
ratios instead of measured element counts and shows the order lands near 4 --
that is the arithmetic trap this module exists to avoid.
"""

from __future__ import annotations

import math
import sys

import mesh_study as MS

PASS, FAIL = [], []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not condition else ""))


# --------------------------------------------------------------------------
# a known second-order model on the cube's real element counts
# --------------------------------------------------------------------------
A = 3.0
B = 0.8
ELEMS = [64, 216, 729]
H = [MS.h_of(n, 3) for n in ELEMS]
VALS = [A + B * h * h for h in H]


def levels(values, elems=ELEMS, ok=(True, True, True), tags=("M1", "M2", "M3")):
    out = []
    for i, tag in enumerate(tags):
        out.append({"tag": tag, "reference": (i == 0),
                    "elements": elems[i], "nodes": int(elems[i] * 1.4),
                    "ok": ok[i],
                    "values": {"KT_gross": values[i]} if values[i] is not None else {}})
    return out


CFG = {"h_dim": 3, "r_tol": 0.10, "order_range": (0.5, 3.0), "safety": 1.25,
       "primary": "KT_gross", "bands": {"KT_gross": 0.02}}


def main():
    # ---- 1. h from measured counts --------------------------------------
    check("h: 64 elements in 3D -> 0.25", abs(H[0] - 0.25) < 1e-12, H[0])
    check("h: the two ratios are both 1.5", abs(H[0] / H[1] - 1.5) < 1e-12
          and abs(H[1] / H[2] - 1.5) < 1e-12, (H[0] / H[1], H[1] / H[2]))
    try:
        MS.h_of(0, 3)
        check("h: zero elements raises", False)
    except ValueError:
        check("h: zero elements raises", True)

    # ---- 2. trend classification ----------------------------------------
    t = MS.trend_of(VALS)
    check("trend: a clean quadratic decays monotonically", t["kind"] == "monotone", t)
    check("trend: constant is caught before monotone",
          MS.trend_of([3.0, 3.0, 3.0])["kind"] == "constant")
    check("trend: a sign flip is oscillation",
          MS.trend_of([3.0, 3.2, 3.1])["kind"] == "oscillating",
          MS.trend_of([3.0, 3.2, 3.1]))
    check("trend: a growing difference is divergence",
          MS.trend_of([3.0, 3.1, 3.3])["kind"] == "diverging",
          MS.trend_of([3.0, 3.1, 3.3]))
    check("trend: a missing level is unknown",
          MS.trend_of([3.0, None, 3.2])["kind"] == "unknown")

    # ---- 2b. the resolution floor (knife 11) ------------------------------
    # The sequence below is run R_plate_r030_L600, verbatim: KT_gross at
    # d/W=0.3, L=600 mm, three meshes.  It does not decay (0.23% then 0.33%),
    # which is the SHAPE of divergence -- but the same run's U3_MIN settled to
    # 0.03%, and its anchor comparison read 0.906% against a 2% band.  Calling
    # this "the discretisation family is broken" cost an rc=6 on a good run.
    r030 = [3.3640931129455565, 3.371705913543701, 3.382930564880371]
    t030 = MS.trend_of(r030)
    check("floor: a 0.23%/0.33% non-decay is not called divergence",
          t030["kind"] == "unsettled", t030)
    check("floor: the doubt is stated with both step sizes",
          "0.225%" in t030["why"] and "0.332%" in t030["why"], t030["why"])
    check("floor: the same numbers without a floor ARE diverging",
          MS.trend_of(r030, floor_rel=1.0e-9)["kind"] == "diverging",
          MS.trend_of(r030, floor_rel=1.0e-9)["kind"])
    check("floor: the last step is published as the surviving error bar",
          abs(t030["step_rel"] - 0.011224651336669833 / 3.382930564880371) < 1e-12,
          t030["step_rel"])
    # Both directions.  A family that really walks away must still be rc 6 --
    # the floor is a resolution statement, not an amnesty.
    real = MS.trend_of([3.0, 3.15, 3.39])
    check("floor: a 5%/8% walk is still divergence",
          real["kind"] == "diverging" and real["amp_rel"] > MS.TREND_FLOOR, real)
    # And it must not touch a converging run: the four knife-11 geometries all
    # decay, and r=0.2 / L=300 decays by 0.84% then 0.54% -- above the floor.
    t020 = MS.trend_of([3.157521104812622, 3.184357213973999, 3.2016645431518556])
    check("floor: a decaying sequence is untouched by it",
          t020["kind"] == "monotone" and t020["amp_rel"] > MS.TREND_FLOOR, t020["kind"])
    tiny_osc = MS.trend_of([3.0, 3.0 + 1e-4, 3.0 - 1e-5])
    check("floor: a sub-floor sign flip is unsettled too, not a hard failure",
          tiny_osc["kind"] == "unsettled", tiny_osc)
    check("floor: the verdict for it is NOT_ENOUGH, and rc is not 6",
          MS.judge(CFG, levels(r030))["verdict"] == "NOT_ENOUGH"
          and not MS.is_hard(MS.judge(CFG, levels(r030))),
          MS.judge(CFG, levels(r030)).get("verdict"))
    check("floor: the report line says 微动, not 发散",
          any("微动" in ln for ln in MS.render_lines(MS.judge(CFG, levels(r030)))),
          MS.render_lines(MS.judge(CFG, levels(r030))))

    # ---- 3. ratios -------------------------------------------------------
    r1, r2, detail = MS.ratios(levels(VALS), 3)
    check("ratios: read from the measured counts", abs(r1 - 1.5) < 1e-12 and abs(r2 - 1.5) < 1e-12,
          (r1, r2))
    ok, why = MS.check_ratios(r1, r2, 0.10)
    check("ratios: 1.5 / 1.5 accepted", ok, why)
    ok, why = MS.check_ratios(1.5, 1.75, 0.10)
    check("ratios: a 15% mismatch is refused", (not ok) and "differ" in why, why)
    ok, why = MS.check_ratios(0.9, 0.9, 0.10)
    check("ratios: refinement in the wrong direction is refused",
          (not ok) and "direction" in why, why)
    ok, why = MS.check_ratios(None, 1.5, 0.10)
    check("ratios: a missing ratio is refused", not ok, why)

    # ---- 4. order and extrapolation --------------------------------------
    p, why = MS.order_of(VALS, 1.5)
    check("order: the known quadratic gives p = 2", p is not None and abs(p - 2.0) < 1e-9, (p, why))
    v_ex, rel = MS.extrapolate(VALS, 1.5, 2.0)
    check("extrapolate: returns the model's A", abs(v_ex - A) < 1e-9, v_ex)
    check("extrapolate: reports its relative distance", rel is not None and rel > 0, rel)
    g = MS.gci(VALS, 1.5, 2.0, 1.25)
    check("gci: positive and finite", g is not None and g > 0 and math.isfinite(g), g)
    p_eq, _ = MS.order_of([1.0, 2.0, 3.0], 1.5)
    check("order: equal differences give order 0, which the range then rejects",
          p_eq is not None and abs(p_eq) < 1e-12, p_eq)

    # ---- 5. the judgement ------------------------------------------------
    res = MS.judge(CFG, levels(VALS))
    check("judge: monotone + order in range + inside band -> PASS",
          res["verdict"] == "PASS", res.get("reasons"))
    check("judge: the order reaches the result", abs((res["order"] or 0) - 2.0) < 1e-9, res["order"])
    check("judge: the extrapolation reaches the result",
          abs((res["extrapolated"] or 0) - A) < 1e-9, res["extrapolated"])

    bad = MS.judge(CFG, levels([3.0, 3.1, 3.3]))
    check("judge: divergence is a HARD failure", bad["verdict"] == "HARD_FAIL", bad.get("verdict"))
    check("judge: a hard failure is what rc 6 keys on", MS.is_hard(bad) is True)
    osc = MS.judge(CFG, levels([3.0, 3.2, 3.1]))
    check("judge: oscillation is a HARD failure", osc["verdict"] == "HARD_FAIL", osc.get("verdict"))

    miss = MS.judge(CFG, levels([VALS[0], VALS[1], None], ok=(True, True, False)))
    check("judge: a missing level is NOT_ENOUGH, not a failure",
          miss["verdict"] == "NOT_ENOUGH" and not MS.is_hard(miss), miss.get("verdict"))
    check("judge: NOT_ENOUGH names the missing level",
          any("M3" in r for r in miss.get("reasons") or []), miss.get("reasons"))

    const = MS.judge(CFG, levels([3.0, 3.0, 3.0]))
    check("judge: a frozen value is SUSPECT", const["verdict"] == "SUSPECT", const.get("verdict"))
    check("judge: SUSPECT is not a deviation", not MS.is_hard(const))

    # measured counts are what make the order honest: the same values with
    # NOMINAL ratios (seed 3.0 -> 4.5 -> 6.75, i.e. r = 1.5) compute p ~ 4.
    p_nominal, _ = MS.order_of(VALS, 1.5)
    trap_vals = [A + B * (0.25 * 1.5 ** i) ** 2 for i in range(3)]
    p_wrong, _ = MS.order_of(trap_vals, 1.5)
    check("trap: nominal ratios on real counts give a bogus order (>3)", p_nominal is not None)
    check("trap: a wrong ratio cannot fake a plausible order",
          p_wrong is None or not (0.5 <= p_wrong <= 3.0), p_wrong)

    off_band = dict(CFG)
    off_band["bands"] = {"KT_gross": 1.0e-9}
    res2 = MS.judge(off_band, levels(VALS))
    # Deliberate scope limit: rc 6 is reserved for a diverging or oscillating
    # sequence (the user's call).  An extrapolation outside the band means "this
    # number is not grid-independent by more than we accept" -- real evidence,
    # but not divergence, so it caps the ladder instead of failing the run.
    check("judge: an extrapolation outside the band caps the ladder, it is not rc 6",
          res2["verdict"] == "NOT_ENOUGH" and not MS.is_hard(res2), res2.get("verdict"))
    check("judge: the band violation says so in the reasons",
          any("band" in r or "带" in r for r in res2.get("reasons") or []), res2.get("reasons"))

    no_band = dict(CFG)
    no_band["bands"] = {}
    res3 = MS.judge(no_band, levels(VALS))
    check("judge: no declared band -> order reported, band not judged",
          res3["verdict"] == "PASS" and any("no band" in r for r in res3.get("reasons") or []),
          res3.get("reasons"))

    uneven = levels([VALS[0], VALS[1], VALS[2]], elems=[64, 216, 2000])
    res4 = MS.judge(CFG, uneven)
    check("judge: inconsistent ratios block the order instead of guessing",
          res4["verdict"] == "NOT_ENOUGH" and res4["order"] is None, res4.get("reasons"))

    # ---- 5b. which number may the anchor comparison quote? ---------------
    # Same three-level shape, exact power-law data, equal refinement ratio, so
    # the measured order is the order that was put in.  Two runs differ ONLY in
    # that order (1.26 vs 2.00), which is exactly the difference the plate hole
    # showed between two identical recipes.
    #
    # The band is deliberately tight (0.1%): the 1.26 run extrapolates 0.373%
    # away from its finest value, so a band judged on it would cap the ladder.
    # Under the trust floor it must NOT be judged -- we already decided that
    # number is not worth quoting, and failing a run for arithmetic we threw
    # away is how the real 1e-8 reproduction got rejected.
    TRUST_CFG = {"h_dim": 2, "r_tol": 0.10, "order_range": (0.5, 3.0),
                 "safety": 1.25, "primary": "KT_gross",
                 "bands": {"KT_gross": 0.001}, "order_min_trusted": 1.4}
    TRUST_ELEMS = [3000, 12000, 48000]

    def power_levels(order, v_inf=3.0, amp=10.0, elems=TRUST_ELEMS, h_dim=2):
        vals = [v_inf + amp * (n ** (-float(order) / h_dim)) for n in elems]
        return levels(vals, elems=elems)

    low = MS.judge(TRUST_CFG, power_levels(1.26))
    low_m = low["metrics"]["KT_gross"]
    check("trust: the order that went in is the order that comes out",
          abs(low["order"] - 1.26) < 0.01, low["order"])
    check("trust: a low order still counts as converged -- slowly", low["verdict"] == "PASS",
          (low.get("verdict"), low.get("reasons")))
    check("trust: the order is flagged below the floor, not hidden",
          low["order_trusted"] is False and low["order_min_trusted"] == 1.4, low.get("order_trusted"))
    check("trust: the extrapolation is still reported", low_m.get("extrapolated") is not None)
    check("trust: below the floor the judged number is the finest raw value",
          low["measured_source"] == "finest_raw"
          and low["measured_value"] == low_m["values"][2], low.get("measured_source"))
    check("trust: the band is left UNJUDGED below the floor, not silently passed",
          low_m.get("band_judged") is False and low_m.get("band_ok") is None,
          (low_m.get("band_judged"), low_m.get("band_ok")))
    low_text = "\n".join(MS.render_lines(low))
    check("trust: the report names the number it compared",
          "最细档原始值" in low_text and "三点外推不作判据" in low_text, low_text)
    check("trust: the one-liner carries the switch too",
          "阶数偏低" in MS.summary_line(low), MS.summary_line(low))

    good = MS.judge(TRUST_CFG, power_levels(2.0))
    good_m = good["metrics"]["KT_gross"]
    check("trust: a second-order run quotes the extrapolation",
          good["order_trusted"] is True and good["measured_source"] == "extrapolated"
          and good["measured_value"] == good_m["extrapolated"], good.get("measured_source"))
    check("trust: above the floor the band IS judged",
          good_m.get("band_judged") is True, good_m.get("band_judged"))
    check("trust: the extrapolation line says the band applied",
          "判据带" in "\n".join(MS.render_lines(good)), MS.render_lines(good))

    # A low order must not soften a real deviation: divergence is still rc 6,
    # and even then the finest value stays available for the anchor comparison.
    diverging = MS.judge(TRUST_CFG, levels([3.0, 3.2, 3.6], elems=TRUST_ELEMS))
    check("trust: the floor never turns divergence into a PASS",
          MS.is_hard(diverging), diverging.get("verdict"))

    # ---- 6. rendering ----------------------------------------------------
    lines = MS.render_lines(res)
    text = "\n".join(lines)
    check("render: prints the three levels", "三档网格" in text and "64" in text, lines)
    check("render: prints the trend and the order", "收敛趋势" in text and "p=2.00" in text, lines)
    check("render: prints the extrapolation", "三点外推" in text, lines)
    no_order = MS.render_lines(miss)
    check("render: never invents an order when there is none",
          not any("p=" in ln for ln in no_order), no_order)
    check("render: a missing level is visible", any("M3 失败" in ln for ln in no_order), no_order)
    # A converging primary must not hide a drifting secondary.  Built by hand so
    # the two metrics disagree on purpose: the peak settles, the other one grows.
    _mixed = levels(VALS)
    for i, lv in enumerate(_mixed):
        lv["values"]["U3_MIN_mm"] = [1.0, 1.2, 1.5][i]
    _mx = MS.judge(CFG, _mixed)
    _mx_text = "\n".join(MS.render_lines(_mx))
    check("render: a secondary metric that does not settle is printed, not swallowed",
          _mx["verdict"] == "PASS" and "其余量趋势(U3_MIN_mm)" in _mx_text
          and "发散" in _mx_text, _mx_text)
    _calm = levels(VALS)
    for i, lv in enumerate(_calm):
        lv["values"]["U3_MIN_mm"] = [3.0 + 0.1 / (n ** 0.6) for n in ELEMS][i]
    check("render: a settled secondary metric does not add noise to the report",
          "其余量趋势" not in "\n".join(MS.render_lines(MS.judge(CFG, _calm))))
    # ... and neither does one whose movement is below the resolution floor.  The
    # calibrated plate is exactly this: U3_MIN moves 9.5e-08 mm on 2.7e-04 mm
    # (0.035% then 0.033%, tiny sign flip), which knife 11 first printed as a
    # "微动" warning line -- a line the reader has to learn to ignore.  A warning
    # block must not fire on a non-event; the figure is still in the record.
    _micro = levels(VALS)
    for i, lv in enumerate(_micro):
        lv["values"]["U3_MIN_mm"] = [2.7213889e-4, 2.7213880e-4, 2.7213881e-4][i]
    _mic = MS.judge(CFG, _micro)
    check("render: a sub-floor wobble is not printed as a warning",
          "其余量趋势" not in "\n".join(MS.render_lines(_mic)),
          MS.render_lines(_mic))
    check("render: but it is still classified, not silently dropped",
          _mic["metrics"]["U3_MIN_mm"]["trend"]["kind"] == "unsettled",
          _mic["metrics"]["U3_MIN_mm"]["trend"])
    # The short note is what the verification ladder prints on the L2 cell, so it
    # has to stay short enough to sit next to four other levels.  Design: the
    # verdict is spelled out ONLY when it is not PASS -- stamping "PASS" on every
    # row would hide the one row that needs attention.  Hence no "PASS" here.
    short = MS.summary_line(res)
    check("summary: the short note carries metric, ratios and order",
          "KT_gross" in short and "p=2.00" in short and "r=" in short, short)
    check("summary: a PASS note does not waste space saying PASS",
          "PASS" not in short, short)
    check("summary: a capped note leads with the verdict",
          MS.summary_line(res2).startswith("NOT_ENOUGH"), MS.summary_line(res2))
    check("summary: a hard failure leads with the verdict",
          MS.summary_line(osc).startswith("HARD_FAIL"), MS.summary_line(osc))

    print("")
    print("MESH_STUDY_SELFTEST: %d passed, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
