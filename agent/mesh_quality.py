# -*- coding: utf-8 -*-
"""Mesh-quality gate for the phase-5 workflow (knife 3, step S2).

PURE LOGIC -- this module imports NO Abaqus module, so it can be unit-tested
and replayed offline.  The kernel side (``scripts/verify_mesh_quality.py``)
samples the raw numbers from the live CAE session; this module turns those
numbers into a :class:`MeshReport`.

Everything it decides is driven by the ``mesh_quality`` block of
``harness_policy.json`` -- thresholds live there, never here -- so the gate can
be retuned without touching code.

Calibration note (measured 2026-10-22 on PlateHole/Plate, 294 x C3D20R; see
runs/2026-10-22_phase5_wf3/mesh_api_probe.*):

* ``Part.verifyMeshQuality(criterion, threshold=t)`` returns, for a SINGLE
  criterion, ``{numElements, average, worst, worstElement, failedElements,
  naElements}``.  The composite ``ANALYSIS_CHECKS`` only ever returns
  ``{numElements, failedElements, warningElements, naElements}`` -- no
  average/worst.  So the gate must call one criterion at a time.
* failure direction: ``ASPECT_RATIO`` / ``LONGEST_EDGE`` /
  ``GEOM_DEVIATION_FACTOR`` fail ABOVE the threshold; ``SHORTEST_EDGE`` fails
  BELOW it.  In both cases the reported ``worst`` is the worst element, so a
  single ``worst`` + direction pair decides the check.
* ``SHAPE_FACTOR`` is N/A for every C3D20R element (naElements == numElements)
  -> it must not be treated as a failure.
* ``JACOBIAN`` / ``JACOBIAN_RATIO`` / ``WARPING_ANGLE`` / ``SKEW`` /
  ``GEOMETRIC_CHECKS`` are NOT exposed in ``abaqusConstants`` on this install
  -> no jacobian-style check is possible; they are reported as coverage gaps.
"""

from __future__ import annotations

import json

# --- status / verdict vocabulary -------------------------------------------
PASS = "pass"
WARN = "warn"
FAIL = "fail"
NA = "na"              # the check does not apply to this element family
INFO = "info"          # recorded for the log, but deliberately not judged
DEGRADED = "degraded"  # the check was wanted but the kernel cannot run it

VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_DEGRADED = "DEGRADED"

#: how much of the intended coverage the gate actually achieved
COVERAGE_FULL = "full"
COVERAGE_PARTIAL = "partial"

#: fallback thresholds, used only when harness_policy.json has no mesh_quality
#: block at all (the shipped json always has one).  Numeric defaults are
#: deliberately loose -- a tight gate is a per-spec choice, not a global one.
DEFAULT_MESH_POLICY = {
    "enabled": True,
    "require_all_hex": True,
    "require_full_coverage": False,
    "allowed_element_types": ["C3D8R", "C3D8", "C3D8I", "C3D20R", "C3D20", "C3D6", "C3D4"],
    "expected_element_type": None,
    "element_count": {"min": 1, "max": 5000000},
    "checks": {
        "aspect_ratio": {"criterion": "ASPECT_RATIO", "direction": "max",
                         "pass": 5.0, "fail": 10.0, "enabled": True},
        # informational by default: one threshold cannot fit both element
        # families -- measured worst is ~2.6e-7 for C3D20R but ~9.8e-3 for
        # first-order C3D8R (2026-10-22, wf3).  A spec that knows its family
        # opts in with judge=True plus its own pass/fail.
        "geom_deviation": {"criterion": "GEOM_DEVIATION_FACTOR", "direction": "max",
                           "pass": 0.002, "fail": 0.01, "enabled": True,
                           "judge": False},
        "shortest_edge": {"criterion": "SHORTEST_EDGE", "direction": "min",
                          "pass": 0.0, "fail": 0.0, "enabled": False},
        "longest_edge": {"criterion": "LONGEST_EDGE", "direction": "max",
                         "pass": 1.0e6, "fail": 1.0e7, "enabled": False},
    },
    "analysis_checks": {"max_failed": 0, "max_warning": -1},
    "degraded_checks": ["JACOBIAN", "JACOBIAN_RATIO", "WARPING_ANGLE", "SKEW"],
    "suggestions": {},
}


# --------------------------------------------------------------------------
# policy
# --------------------------------------------------------------------------
def mesh_policy(policy=None):
    """Return the effective ``mesh_quality`` block.

    ``policy`` may be a full harness policy dict, an already-extracted
    ``mesh_quality`` block, or None (in which case the shipped policy file is
    loaded through :func:`harness.load_policy`).  The result is always merged
    over :data:`DEFAULT_MESH_POLICY` so every key exists.
    """
    block = None
    if isinstance(policy, dict):
        if "mesh_quality" in policy:
            block = policy["mesh_quality"]
        elif "checks" in policy or "require_all_hex" in policy:
            block = policy          # already the mesh_quality block itself
    elif policy is None:
        try:
            from harness import load_policy
            block = (load_policy() or {}).get("mesh_quality")
        except Exception:
            block = None
    return _merge(DEFAULT_MESH_POLICY, block or {})


def _merge(base, extra):
    out = dict(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------
class MeshReport(object):
    """Outcome of one mesh-quality evaluation."""

    def __init__(self, verdict, checks, violations, warnings, suggestions,
                 degraded, notes, target="", counts=None, coverage=COVERAGE_FULL):
        self.verdict = verdict
        self.checks = checks
        self.violations = violations
        self.warnings = warnings
        self.suggestions = suggestions
        self.degraded = degraded
        self.notes = notes
        self.target = target
        self.counts = counts or {}
        self.coverage = coverage

    @property
    def ok(self):
        return self.verdict == VERDICT_PASS

    def check(self, name):
        for c in self.checks:
            if c["name"] == name:
                return c
        return None

    def status_of(self, name):
        c = self.check(name)
        return c["status"] if c else None

    def as_dict(self):
        return {
            "verdict": self.verdict,
            "coverage": self.coverage,
            "target": self.target,
            "counts": self.counts,
            "checks": self.checks,
            "violations": self.violations,
            "warnings": self.warnings,
            "degraded": self.degraded,
            "suggestions": self.suggestions,
            "notes": self.notes,
        }

    def to_json(self):
        return json.dumps(self.as_dict(), indent=2, sort_keys=True)

    def banner(self):
        """Compact multi-line summary for run logs."""
        lines = ["[mesh-quality] verdict=%s coverage=%s target=%s" % (
            self.verdict, self.coverage, self.target or "-")]
        c = self.counts
        if c:
            lines.append("  elems=%s nodes=%s hex=%.1f%% types=%s" % (
                c.get("numElements", "?"), c.get("numNodes", "?"),
                100.0 * c.get("hex_frac", 0.0), c.get("element_types", {})))
        for ck in self.checks:
            obs = ck.get("observed")
            obs_s = ("%.6g" % obs) if isinstance(obs, float) else str(obs)
            thr = ck.get("detail") or ""
            lines.append("  %-4s %-18s %s %s" % (
                ck["status"], ck["name"], obs_s, thr))
        if self.degraded:
            lines.append("  coverage gaps: %s" % ", ".join(self.degraded))
        for s in self.suggestions:
            lines.append("  -> %s" % s)
        return "\n".join(lines)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _criterion_status(value, direction, pass_thr, fail_thr):
    """Classify one scalar against a two-threshold band."""
    if value is None:
        return NA, "no value"
    p, f = _f(pass_thr), _f(fail_thr)
    if direction == "min":
        if p is None or value >= p:
            return PASS, ">= pass %s" % p
        if f is None or value >= f:
            return WARN, ">= fail %s" % f
        return FAIL, "< fail %s" % f
    if p is None or value <= p:
        return PASS, "<= pass %s" % p
    if f is None or value <= f:
        return WARN, "<= fail %s" % f
    return FAIL, "> fail %s" % f


def _mk(name, status, observed=None, criterion=None, detail="", note=""):
    return {"name": name, "status": status, "observed": observed,
            "criterion": criterion, "detail": detail, "note": note}


# --------------------------------------------------------------------------
# evaluation
# --------------------------------------------------------------------------
def evaluate(sample, policy=None, spec=None):
    """Evaluate one kernel sample.

    ``sample`` keys (all optional except numElements):

    ==================  ==================================================
    target              "Model/Part" label for logs
    numElements         total element count
    numNodes            total node count
    shape_counts        {"hex": n, "wedge": n, "tet": n, "quad": n, ...}
    element_types       {"C3D20R": n, ...}
    criteria            {CRITERION: {threshold, average, worst,
                         worstElement, failedElements, naElements}}
    analysis_checks     {numElements, failedElements, warningElements,
                         naElements}
    missing_criteria    [names the kernel could not evaluate]
    ==================  ==================================================

    ``spec`` (optional) carries per-task expectations and overrides the
    policy: ``element_type`` / ``require_hex`` / ``min_elements`` /
    ``max_elements``.
    """
    pol = mesh_policy(policy)
    spec = spec or {}
    checks, violations, warnings, degraded, notes, suggestions = [], [], [], [], [], []

    counts = _counts(sample)
    shape = sample.get("shape_counts") or {}
    types = sample.get("element_types") or {}

    # 1) element shape (all-hex) ------------------------------------------
    require_hex = spec.get("require_hex", pol.get("require_all_hex", True))
    total = counts["numElements"]
    n_hex = int(shape.get("hex", 0) or 0)
    hex_frac = (float(n_hex) / total) if total else 0.0
    counts["hex_frac"] = hex_frac
    if not require_hex:
        checks.append(_mk("element_shape", NA, hex_frac, detail="all-hex not required"))
    elif total and n_hex == total:
        checks.append(_mk("element_shape", PASS, hex_frac, detail="all-hex"))
    else:
        bad = {k: v for k, v in shape.items() if v and k != "hex"}
        status = FAIL if total else NA
        checks.append(_mk("element_shape", status, hex_frac,
                          detail="non-hex present: %s" % (bad or "unknown")))
        if status == FAIL:
            violations.append("mesh is not all-hex: %s" % (bad or "unknown"))
            suggestions.append(
                "force a hex mesh: partition the cell and use "
                "setMeshControls(technique=SWEEP|STRUCTURED), or reduce the "
                "seed size / switch algorithm to MEDIAL_AXIS or ADVANCING_FRONT")

    # 2) element type ------------------------------------------------------
    expect = spec.get("element_type") or pol.get("expected_element_type")
    allowed = list(pol.get("allowed_element_types") or [])
    if expect:
        if set(types.keys()) == {expect}:
            checks.append(_mk("element_type", PASS, expect, detail="only %s" % expect))
        else:
            checks.append(_mk("element_type", FAIL, expect,
                              detail="found %s" % ", ".join(sorted(types.keys()))))
            violations.append("element type mismatch: expected only %s, found %s"
                              % (expect, ", ".join(sorted(types.keys()))))
            suggestions.append(
                "call setElementType(elemTypes=(ElemType(elemCode=%s, "
                "elemLibrary=STANDARD),)) and regenerate the mesh" % expect)
    elif allowed:
        bad = [t for t in types if t not in allowed]
        if bad:
            checks.append(_mk("element_type", FAIL, None, detail="disallowed: %s" % bad))
            violations.append("disallowed element types: %s" % ", ".join(sorted(bad)))
        else:
            checks.append(_mk("element_type", PASS, None, detail="allowed"))

    # 3) element count -----------------------------------------------------
    ec = pol.get("element_count") or {}
    lo = spec.get("min_elements", ec.get("min"))
    hi = spec.get("max_elements", ec.get("max"))
    lo_f, hi_f = _f(lo), _f(hi)
    if total <= 0:
        checks.append(_mk("element_count", FAIL, total, detail="empty mesh"))
        violations.append("the part carries no elements")
        suggestions.append("generate the mesh before running the quality gate")
    elif (lo_f is not None and total < lo_f) or (hi_f is not None and total > hi_f):
        checks.append(_mk("element_count", FAIL, total,
                          detail="outside [%s, %s]" % (lo, hi)))
        violations.append("element count %d outside [%s, %s]" % (total, lo, hi))
    else:
        checks.append(_mk("element_count", PASS, total, detail="within [%s, %s]" % (lo, hi)))

    # 4) per-criterion numeric checks -------------------------------------
    crit = sample.get("criteria") or {}
    missing = set(sample.get("missing_criteria") or [])
    for key in sorted((pol.get("checks") or {}).keys()):
        rule = pol["checks"][key] or {}
        if not rule.get("enabled", True):
            continue
        name = rule.get("criterion") or key.upper()
        got = crit.get(name)
        if got is None:
            checks.append(_mk(key, DEGRADED, None, criterion=name,
                              note="kernel returned no sample for %s" % name))
            if name not in degraded:
                degraded.append(name)
            continue
        na_n = int(got.get("naElements", 0) or 0)
        ne_n = int(got.get("numElements", total) or 0)
        if na_n and na_n >= ne_n:
            checks.append(_mk(key, NA, None, criterion=name,
                              note="N/A for this element family"))
            notes.append("%s is not applicable here (N/A for all %d elements)" % (name, na_n))
            continue
        worst = _f(got.get("worst"))
        status, detail = _criterion_status(worst, rule.get("direction", "max"),
                                           rule.get("pass"), rule.get("fail"))
        failed = got.get("failedElements")
        if failed is not None:
            try:
                detail = "%s, failed=%d" % (detail, len(failed))
            except TypeError:
                detail = "%s, failed=%s" % (detail, failed)
        if not rule.get("judge", True):
            # record the observation (and what it *would* have been) without
            # letting it move the verdict -- see the calibration note above
            checks.append(_mk(key, INFO, worst, criterion=name, detail=detail,
                              note="informational only; would be %s" % status))
            notes.append("%s worst=%s is recorded informationally (not judged)"
                         % (name, worst))
            continue
        checks.append(_mk(key, status, worst, criterion=name, detail=detail))
        if status == WARN:
            warnings.append("%s worst=%s (%s)" % (name, worst, detail))
        elif status == FAIL:
            violations.append("%s worst=%s %s" % (name, worst, detail))
            suggestions.append(_suggest(key, name, rule))

    # 5) composite analysis checks ----------------------------------------
    ac = sample.get("analysis_checks")
    if ac:
        max_failed = int((pol.get("analysis_checks") or {}).get("max_failed", 0))
        max_warn = int((pol.get("analysis_checks") or {}).get("max_warning", -1))
        nf = int(ac.get("failedElements", 0) or 0)
        nw = int(ac.get("warningElements", 0) or 0)
        if nf > max_failed:
            checks.append(_mk("analysis_checks", FAIL, nf,
                              criterion="ANALYSIS_CHECKS",
                              detail="failed=%d > allowed %d" % (nf, max_failed)))
            violations.append("ANALYSIS_CHECKS reports %d failed element(s)" % nf)
            suggestions.append(
                "inspect the failed elements (labels are in the sample) and "
                "re-mesh that region with a finer seed")
        elif max_warn >= 0 and nw > max_warn:
            checks.append(_mk("analysis_checks", WARN, nw,
                              criterion="ANALYSIS_CHECKS",
                              detail="warnings=%d > %d" % (nw, max_warn)))
            warnings.append("ANALYSIS_CHECKS reports %d warning element(s)" % nw)
        else:
            checks.append(_mk("analysis_checks", PASS, nf,
                              criterion="ANALYSIS_CHECKS",
                              detail="failed=%d warnings=%d" % (nf, nw)))

    # 6) coverage gaps -----------------------------------------------------
    for name in (pol.get("degraded_checks") or []):
        if name in missing or True:  # these are absent from this install
            if name not in degraded:
                degraded.append(name)
    if degraded:
        notes.append(
            "coverage gap: %s cannot be evaluated in Abaqus 2020 (constant not "
            "exposed) -- the gate ran without them" % ", ".join(degraded))

    # 7) verdict -----------------------------------------------------------
    if any(c["status"] == FAIL for c in checks):
        verdict = VERDICT_FAIL
    elif degraded and pol.get("require_full_coverage"):
        verdict = VERDICT_DEGRADED
    else:
        verdict = VERDICT_PASS
    coverage = COVERAGE_PARTIAL if degraded else COVERAGE_FULL

    return MeshReport(verdict, checks, violations, warnings, suggestions,
                      degraded, notes, target=sample.get("target", ""),
                      counts=counts, coverage=coverage)


def _counts(sample):
    shape = sample.get("shape_counts") or {}
    out = {
        "numElements": int(sample.get("numElements", 0) or 0),
        "numNodes": int(sample.get("numNodes", 0) or 0),
        "element_types": sample.get("element_types") or {},
    }
    for k, v in shape.items():
        out["n_%s" % k] = int(v or 0)
    return out


def _suggest(key, criterion, rule):
    tips = {
        "aspect_ratio": "improve element aspect ratio: re-seed the offending "
                        "region uniformly (target <= %s) or enable mapped/sweep "
                        "meshing there" % rule.get("pass"),
        "geom_deviation": "reduce geometric deviation: refine the seed on the "
                          "curved boundary or switch to a curved-sided element "
                          "family",
        "shortest_edge": "avoid sliver elements: raise the local seed size above "
                         "%s (mm) or relax the bias" % rule.get("pass"),
        "longest_edge": "limit element size: lower the seed size below %s (mm)" % rule.get("pass"),
    }
    return tips.get(key, "review the %s criterion (worst element label is in the sample)" % criterion)


# --------------------------------------------------------------------------
# convenience: pass/fail from a kernel result dict
# --------------------------------------------------------------------------
def evaluate_result(kernel_result, policy=None, spec=None):
    """Evaluate the dict produced by ``scripts/verify_mesh_quality.py``."""
    if not isinstance(kernel_result, dict):
        raise TypeError("kernel_result must be a dict, got %r" % type(kernel_result))
    sample = kernel_result.get("sample", kernel_result)
    return evaluate(sample, policy=policy, spec=spec)
