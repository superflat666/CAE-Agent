# -*- coding: utf-8 -*-
"""Self-tests for the knife-3 mesh-quality gate (agent/mesh_quality.py).

Pure logic, no CAE, no MCP -- deterministic and sub-second.  Run with::

    .venv\\Scripts\\python.exe agent\\mesh_quality_selftest.py

It prints one line per failure and a final
``MESH_QUALITY_SELFTEST OK|FAILED: N checks`` marker, so a CI/self-check can
just grep the marker and count.

The matrix covers: the calibrated pass/warn/fail bands for both threshold
directions, the all-hex / element-type / element-count / analysis-check gates,
the N/A handling that the C3D20R SHAPE_FACTOR finding forced, the informational
(record-but-never-judge) mode that the C3D8R-vs-C3D20R geom-deviation spread
forced, the degraded coverage bookkeeping, and policy-driven retuning.
"""

from __future__ import print_function

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import mesh_quality as mq  # noqa: E402


# --- fixtures ---------------------------------------------------------------
def plate_sample(**over):
    """Real numbers sampled from PlateHole/Plate on 2026-10-22."""
    s = {
        "target": "PlateHole/Plate",
        "numElements": 294,
        "numNodes": 2236,
        "shape_counts": {"hex": 294, "wedge": 0, "tet": 0, "quad": 0,
                         "tri": 0, "line": 0, "point": 0},
        "element_types": {"C3D20R": 294},
        "criteria": {
            "ASPECT_RATIO": {"threshold": 5.0, "numElements": 294,
                             "average": 1.7158533334732056,
                             "worst": 5.736857891082764, "worstElement": 1,
                             "failedElements": 9, "naElements": 0},
            "GEOM_DEVIATION_FACTOR": {"threshold": 0.1, "numElements": 294,
                                      "average": 4.521925056621967e-09,
                                      "worst": 2.6234889105580805e-07,
                                      "worstElement": 42,
                                      "failedElements": 0, "naElements": 0},
        },
        "analysis_checks": {"numElements": 294, "failedElements": 0,
                            "warningElements": 1, "naElements": 0},
        "missing_criteria": ["JACOBIAN", "JACOBIAN_RATIO", "WARPING_ANGLE", "SKEW"],
    }
    s.update(over)
    return s


def hex_sample(**over):
    """Real numbers sampled from PlateHoleHex/Plate on 2026-10-22 (all C3D8R).

    This is the knife-3 target family: 7092 first-order hexes, swept from the
    same plate geometry that yields 294 C3D20R elements.
    """
    s = {
        "target": "PlateHoleHex/Plate",
        "numElements": 7092,
        "numNodes": 9820,
        "shape_counts": {"hex": 7092, "wedge": 0, "tet": 0, "pyramid": 0},
        "element_types": {"C3D8R": 7092},
        "criteria": {
            "ASPECT_RATIO": {"threshold": 5.0, "numElements": 7092,
                             "average": 1.636873722076416,
                             "worst": 5.0713958740234375, "worstElement": 5551,
                             "failedElements": 6, "naElements": 0},
            "GEOM_DEVIATION_FACTOR": {"threshold": 0.002, "numElements": 7092,
                                      "average": 1.201078703161329e-04,
                                      "worst": 9.819479659199715e-03,
                                      "worstElement": 696,
                                      "failedElements": 60, "naElements": 2187},
            "SHORTEST_EDGE": {"threshold": 0.1, "numElements": 7092,
                              "average": 2.2192275524139404,
                              "worst": 0.6572812795639038, "worstElement": 823,
                              "failedElements": 0, "naElements": 0},
        },
        "analysis_checks": {"numElements": 7092, "failedElements": 0,
                            "warningElements": 0, "naElements": 0},
        "missing_criteria": [],
    }
    s.update(over)
    return s


def policy(**over):
    p = dict(mq.DEFAULT_MESH_POLICY)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(p.get(k), dict):
            merged = dict(p[k])
            merged.update(v)
            p[k] = merged
        else:
            p[k] = v
    return p


CHECKS = []


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond), detail))


# --- T1: the measured plate mesh passes, aspect lands in the warn band -----
def t01_baseline_pass():
    rep = mq.evaluate(plate_sample())
    check("t01.verdict_pass", rep.verdict == mq.VERDICT_PASS, rep.verdict)
    check("t01.shape_pass", rep.status_of("element_shape") == mq.PASS)
    check("t01.type_pass", rep.status_of("element_type") == mq.PASS)
    check("t01.count_pass", rep.status_of("element_count") == mq.PASS)
    check("t01.aspect_warn", rep.status_of("aspect_ratio") == mq.WARN,
          "%s obs=%s" % (rep.status_of("aspect_ratio"), rep.check("aspect_ratio")["observed"]))
    # geom_deviation is informational by default (calibration note in
    # agent/mesh_quality.py): its observation is recorded, never judged
    check("t01.geomdev_info", rep.status_of("geom_deviation") == mq.INFO,
          str(rep.status_of("geom_deviation")))
    check("t01.geomdev_recorded",
          rep.check("geom_deviation")["observed"] is not None,
          str(rep.check("geom_deviation")))
    check("t01.geomdev_note", any("informationally" in n for n in rep.notes),
          str(rep.notes))
    check("t01.analysis_pass", rep.status_of("analysis_checks") == mq.PASS)
    check("t01.coverage_partial", rep.coverage == mq.COVERAGE_PARTIAL, rep.coverage)
    check("t01.degraded_nonempty", "JACOBIAN" in rep.degraded, str(rep.degraded))
    check("t01.ok_true", rep.ok is True)
    check("t01.warn_not_violation", len(rep.violations) == 0, str(rep.violations))
    check("t01.warn_recorded", any("ASPECT_RATIO" in w for w in rep.warnings), str(rep.warnings))


# --- T2: non-hex mesh fails ------------------------------------------------
def t02_non_hex_fails():
    s = plate_sample(shape_counts={"hex": 200, "wedge": 94, "tet": 0})
    s["element_types"] = {"C3D20R": 200, "C3D15": 94}
    rep = mq.evaluate(s)
    check("t02.verdict_fail", rep.verdict == mq.VERDICT_FAIL, rep.verdict)
    check("t02.shape_fail", rep.status_of("element_shape") == mq.FAIL)
    check("t02.violation_text", any("not all-hex" in v for v in rep.violations),
          str(rep.violations))
    check("t02.suggestion", any("SWEEP" in s_ for s_ in rep.suggestions))


# --- T3: element-type mismatch fails --------------------------------------
def t03_type_mismatch():
    rep = mq.evaluate(plate_sample(), spec={"element_type": "C3D8R"})
    check("t03.type_fail", rep.status_of("element_type") == mq.FAIL)
    check("t03.verdict_fail", rep.verdict == mq.VERDICT_FAIL)
    check("t03.suggestion_setelem", any("setElementType" in s_ for s_ in rep.suggestions))


# --- T4: empty mesh fails --------------------------------------------------
def t04_empty_mesh():
    s = plate_sample(numElements=0, numNodes=0,
                     shape_counts={"hex": 0}, element_types={},
                     criteria={}, analysis_checks=None)
    rep = mq.evaluate(s)
    check("t04.count_fail", rep.status_of("element_count") == mq.FAIL)
    check("t04.verdict_fail", rep.verdict == mq.VERDICT_FAIL)
    check("t04.shape_na_or_fail",
          rep.status_of("element_shape") in (mq.FAIL, mq.NA))


# --- T5: element-count band ------------------------------------------------
def t05_count_band():
    rep = mq.evaluate(plate_sample(), spec={"min_elements": 1000})
    check("t05.too_few_fail", rep.status_of("element_count") == mq.FAIL)
    rep2 = mq.evaluate(plate_sample(), spec={"max_elements": 100})
    check("t05.too_many_fail", rep2.status_of("element_count") == mq.FAIL)


# --- T6: aspect-ratio hard failure ----------------------------------------
def t06_aspect_fail():
    s = plate_sample()
    s["criteria"]["ASPECT_RATIO"]["worst"] = 13.0
    rep = mq.evaluate(s)
    check("t06.aspect_fail", rep.status_of("aspect_ratio") == mq.FAIL)
    check("t06.verdict_fail", rep.verdict == mq.VERDICT_FAIL)
    check("t06.suggestion_aspect", any("aspect" in s_.lower() for s_ in rep.suggestions))


# --- T7: SHORTEST_EDGE direction is `min` (fails BELOW) --------------------
def t07_shortest_edge_min():
    pol = policy(checks={"shortest_edge": {"criterion": "SHORTEST_EDGE",
                                           "direction": "min",
                                           "pass": 1.0, "fail": 0.5,
                                           "enabled": True}})
    for worst, want in ((1.7431, mq.PASS), (0.7, mq.WARN), (0.4, mq.FAIL)):
        s = plate_sample()
        s["criteria"]["SHORTEST_EDGE"] = {"numElements": 294, "worst": worst,
                                          "naElements": 0, "failedElements": 0}
        rep = mq.evaluate(s, policy=pol)
        check("t07.shortest_%s_%s" % (worst, want),
              rep.status_of("shortest_edge") == want,
              "%s != %s" % (rep.status_of("shortest_edge"), want))


# --- T8: LONGEST_EDGE direction is `max` (fails ABOVE) --------------------
def t08_longest_edge_max():
    pol = policy(checks={"longest_edge": {"criterion": "LONGEST_EDGE",
                                          "direction": "max",
                                          "pass": 12.0, "fail": 25.0,
                                          "enabled": True}})
    for worst, want in ((10.0, mq.PASS), (20.0, mq.WARN), (30.0, mq.FAIL)):
        s = plate_sample()
        s["criteria"]["LONGEST_EDGE"] = {"numElements": 294, "worst": worst,
                                         "naElements": 0, "failedElements": 0}
        rep = mq.evaluate(s, policy=pol)
        check("t08.longest_%s_%s" % (worst, want),
              rep.status_of("longest_edge") == want,
              "%s != %s" % (rep.status_of("longest_edge"), want))


# --- T9: SHAPE_FACTOR N/A for C3D20R must NOT fail the gate ---------------
def t09_shape_factor_na():
    pol = policy(checks={"shape_factor": {"criterion": "SHAPE_FACTOR",
                                          "direction": "min",
                                          "pass": 0.1, "fail": 0.05,
                                          "enabled": True}})
    s = plate_sample()
    s["criteria"]["SHAPE_FACTOR"] = {"numElements": 294, "worst": None,
                                     "average": None, "naElements": 294,
                                     "failedElements": 0}
    rep = mq.evaluate(s, policy=pol)
    check("t09.shape_factor_na", rep.status_of("shape_factor") == mq.NA,
          str(rep.status_of("shape_factor")))
    check("t09.na_not_fail", rep.verdict == mq.VERDICT_PASS, rep.verdict)
    check("t09.note_mentions_na", any("not applicable" in n for n in rep.notes),
          str(rep.notes))


# --- T10: a wanted-but-absent criterion degrades, not fails ---------------
def t10_missing_criterion_degrades():
    pol = policy(checks={"jacobian": {"criterion": "JACOBIAN", "direction": "min",
                                      "pass": 0.5, "fail": 0.2, "enabled": True}})
    rep = mq.evaluate(plate_sample(), policy=pol)
    check("t10.jacobian_degraded", rep.status_of("jacobian") == mq.DEGRADED,
          str(rep.status_of("jacobian")))
    check("t10.degraded_listed", "JACOBIAN" in rep.degraded, str(rep.degraded))
    check("t10.verdict_still_pass", rep.verdict == mq.VERDICT_PASS, rep.verdict)


# --- T11: require_full_coverage turns a coverage gap into DEGRADED --------
def t11_require_full_coverage():
    pol = policy(require_full_coverage=True)
    rep = mq.evaluate(plate_sample(), policy=pol)
    check("t11.verdict_degraded", rep.verdict == mq.VERDICT_DEGRADED, rep.verdict)
    check("t11.not_ok", rep.ok is False)


# --- T12/T13: composite ANALYSIS_CHECKS -----------------------------------
def t12_analysis_failed():
    s = plate_sample()
    s["analysis_checks"] = {"numElements": 294, "failedElements": 3,
                            "warningElements": 0, "naElements": 0}
    rep = mq.evaluate(s)
    check("t12.analysis_fail", rep.status_of("analysis_checks") == mq.FAIL)
    check("t12.verdict_fail", rep.verdict == mq.VERDICT_FAIL)


def t13_analysis_warn_band():
    s = plate_sample()
    s["analysis_checks"] = {"numElements": 294, "failedElements": 0,
                            "warningElements": 2, "naElements": 0}
    rep = mq.evaluate(s, policy=policy(analysis_checks={"max_failed": 0,
                                                        "max_warning": 0}))
    check("t13.analysis_warn", rep.status_of("analysis_checks") == mq.WARN,
          str(rep.status_of("analysis_checks")))
    check("t13.verdict_pass", rep.verdict == mq.VERDICT_PASS, rep.verdict)


# --- T14: spec can relax the all-hex requirement --------------------------
def t14_spec_relax_hex():
    s = plate_sample(shape_counts={"hex": 200, "tet": 94},
                     element_types={"C3D20R": 200, "C3D10": 94})
    rep = mq.evaluate(s, spec={"require_hex": False})
    check("t14.shape_na", rep.status_of("element_shape") == mq.NA,
          str(rep.status_of("element_shape")))


# --- T15: policy comes from harness_policy.json when none is passed -------
def t15_policy_from_file():
    pol = mq.mesh_policy(None)
    check("t15.has_checks", "aspect_ratio" in (pol.get("checks") or {}))
    check("t15.has_degraded", "JACOBIAN" in (pol.get("degraded_checks") or []))
    check("t15.require_all_hex_true", pol.get("require_all_hex") is True)


# --- T16: thresholds are policy-driven (retune, same data) ----------------
def t16_policy_drives_thresholds():
    s = plate_sample()
    s["criteria"]["ASPECT_RATIO"]["worst"] = 5.736857891082764
    rep_tight = mq.evaluate(s, policy=policy(checks={"aspect_ratio": {
        "criterion": "ASPECT_RATIO", "direction": "max",
        "pass": 2.0, "fail": 4.0, "enabled": True}}))
    check("t16.tight_fails", rep_tight.status_of("aspect_ratio") == mq.FAIL,
          str(rep_tight.status_of("aspect_ratio")))
    rep_loose = mq.evaluate(s, policy=policy(checks={"aspect_ratio": {
        "criterion": "ASPECT_RATIO", "direction": "max",
        "pass": 100.0, "fail": 200.0, "enabled": True}}))
    check("t16.loose_passes", rep_loose.status_of("aspect_ratio") == mq.PASS,
          str(rep_loose.status_of("aspect_ratio")))


# --- T17: disabled checks are skipped -------------------------------------
def t17_disabled_skipped():
    rep = mq.evaluate(plate_sample())
    check("t17.longest_edge_absent", rep.status_of("longest_edge") is None)
    check("t17.shortest_edge_absent", rep.status_of("shortest_edge") is None)


# --- T18: failedElements given as a tuple still renders a count ----------
def t18_failed_elements_tuple():
    class _El(object):
        def __init__(self, label):
            self.label = label
    s = plate_sample()
    s["criteria"]["ASPECT_RATIO"]["failedElements"] = (_El(3), _El(7), _El(11))
    rep = mq.evaluate(s)
    ck = rep.check("aspect_ratio")
    check("t18.failed_count_rendered", "failed=3" in (ck.get("detail") or ""),
          ck.get("detail"))


# --- T19: banner + json render -------------------------------------------
def t19_rendering():
    rep = mq.evaluate(plate_sample())
    b = rep.banner()
    check("t19.banner_verdict", "verdict=PASS" in b, b[:80])
    check("t19.banner_gap", "coverage gaps" in b)
    j = rep.to_json()
    check("t19.json_roundtrip", '"verdict": "PASS"' in j, j[:60])


# --- T20: evaluate_result unwraps a {"sample": ...} envelope -------------
def t20_evaluate_result_envelope():
    rep = mq.evaluate_result({"ok": True, "sample": plate_sample()})
    check("t20.unwrap_pass", rep.verdict == mq.VERDICT_PASS, rep.verdict)
    rep2 = mq.evaluate_result(plate_sample())
    check("t20.bare_dict_pass", rep2.verdict == mq.VERDICT_PASS, rep2.verdict)


# --- T21: counts expose per-shape tallies ---------------------------------
def t21_counts():
    rep = mq.evaluate(plate_sample())
    c = rep.counts
    check("t21.count_elems", c.get("numElements") == 294)
    check("t21.count_hex", c.get("n_hex") == 294)
    check("t21.hex_frac", abs(c.get("hex_frac", 0.0) - 1.0) < 1e-9)


# --- T22/T23: informational mode (record, never judge) --------------------
def t22_info_mode_not_judged():
    """geom_deviation ships with judge=False: an out-of-band worst is recorded
    as INFO and must not move the verdict -- that is what makes one default
    threshold viable across both element families."""
    pol = policy(checks={"geom_deviation": {
        "criterion": "GEOM_DEVIATION_FACTOR", "direction": "max",
        "pass": 0.002, "fail": 0.01, "enabled": True, "judge": False}})
    s = hex_sample()
    s["criteria"]["GEOM_DEVIATION_FACTOR"]["worst"] = 5.0   # way past `fail`
    rep = mq.evaluate(s, policy=pol)
    check("t22.status_info", rep.status_of("geom_deviation") == mq.INFO,
          str(rep.status_of("geom_deviation")))
    check("t22.verdict_pass", rep.verdict == mq.VERDICT_PASS, rep.verdict)
    check("t22.no_violation", len(rep.violations) == 0, str(rep.violations))
    ck = rep.check("geom_deviation")
    check("t22.observed_kept", abs(ck["observed"] - 5.0) < 1e-12, str(ck["observed"]))
    check("t22.note_says_would_be", "would be fail" in (ck.get("note") or ""),
          str(ck.get("note")))


def t23_spec_can_opt_in_to_judging():
    """A spec that knows its element family flips judge=True and the very same
    numbers are then judged normally."""
    pol = policy(checks={"geom_deviation": {
        "criterion": "GEOM_DEVIATION_FACTOR", "direction": "max",
        "pass": 0.002, "fail": 0.01, "enabled": True, "judge": True}})
    s = hex_sample()
    s["criteria"]["GEOM_DEVIATION_FACTOR"]["worst"] = 0.5    # past `fail`
    rep = mq.evaluate(s, policy=pol)
    check("t23.status_fail", rep.status_of("geom_deviation") == mq.FAIL,
          str(rep.status_of("geom_deviation")))
    check("t23.verdict_fail", rep.verdict == mq.VERDICT_FAIL, rep.verdict)
    check("t23.suggestion_present",
          any("deviation" in s_.lower() for s_ in rep.suggestions),
          str(rep.suggestions))


# --- T24: the real C3D8R hex mesh passes under the shipped policy ---------
def t24_hex8_target_passes():
    pol = mq.mesh_policy(None)          # straight from harness_policy.json
    rep = mq.evaluate(hex_sample(), policy=pol,
                      spec={"element_type": "C3D8R", "require_hex": True})
    check("t24.verdict_pass", rep.verdict == mq.VERDICT_PASS, rep.verdict)
    check("t24.shape_pass", rep.status_of("element_shape") == mq.PASS)
    check("t24.type_pass", rep.status_of("element_type") == mq.PASS)
    check("t24.aspect_warn", rep.status_of("aspect_ratio") == mq.WARN,
          str(rep.status_of("aspect_ratio")))
    check("t24.geomdev_info", rep.status_of("geom_deviation") == mq.INFO,
          str(rep.status_of("geom_deviation")))
    check("t24.count_pass", rep.status_of("element_count") == mq.PASS)
    check("t24.no_violations", len(rep.violations) == 0, str(rep.violations))
    check("t24.no_warnings", len(rep.warnings) == 1, str(rep.warnings))


# --- T25: shipped policy really carries judge=False ----------------------
def t25_shipped_policy_judge_flag():
    pol = mq.mesh_policy(None)
    gd = (pol.get("checks") or {}).get("geom_deviation") or {}
    check("t25.judge_false", gd.get("judge") is False, str(gd))
    ar = (pol.get("checks") or {}).get("aspect_ratio") or {}
    check("t25.aspect_judged", ar.get("judge", True) is True, str(ar))


TESTS = [
    t01_baseline_pass, t02_non_hex_fails, t03_type_mismatch, t04_empty_mesh,
    t05_count_band, t06_aspect_fail, t07_shortest_edge_min, t08_longest_edge_max,
    t09_shape_factor_na, t10_missing_criterion_degrades, t11_require_full_coverage,
    t12_analysis_failed, t13_analysis_warn_band, t14_spec_relax_hex,
    t15_policy_from_file, t16_policy_drives_thresholds, t17_disabled_skipped,
    t18_failed_elements_tuple, t19_rendering, t20_evaluate_result_envelope,
    t21_counts, t22_info_mode_not_judged, t23_spec_can_opt_in_to_judging,
    t24_hex8_target_passes, t25_shipped_policy_judge_flag,
]


def main():
    for t in TESTS:
        try:
            t()
        except Exception as exc:  # a raised test is a failed test
            check("%s.RAISED" % t.__name__, False, "%s: %s" % (type(exc).__name__, exc))
    failed = [c for c in CHECKS if not c[1]]
    for name, _ok, detail in failed:
        print("  FAIL %-42s %s" % (name, detail))
    print("mesh_quality_selftest: %d/%d assertions passed"
          % (len(CHECKS) - len(failed), len(CHECKS)))
    print("MESH_QUALITY_SELFTEST %s: %d checks"
          % ("OK" if not failed else "FAILED", len(CHECKS)))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
