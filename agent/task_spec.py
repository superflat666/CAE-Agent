#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Task specification (phase 4.5 "param slice").

One task = {"task_type": ..., params}.  Two task types:

    cube_compression :  linear-static compression of a cube  (units: SI, m/N/Pa)
        edge      float  cube edge, m             (default 1.0)
        pressure  float  top-face pressure, Pa    (default 10e6)
        material  dict   {name, E, nu, rho}       (default steel)

    plate_hole :  tension of a plate with a central hole, QUARTER symmetry,
                  all-hex mesh            (units: mm / N / MPa -- see below)
        plate_len float  full plate length, mm    (default 300.0)
        plate_wid float  full plate width,  mm    (default 200.0)
        thick     float  plate thickness,   mm    (default 10.0)
        hole_dia  float  hole diameter,     mm    (default 20.0)
        seed_part float  global seed size,  mm    (default 3.0)
        seed_arc  float  hole-arc seed size,mm    (default 0.8)
        sigma     float  far-field tension, MPa   (default 10.0)
        material  dict   {name, E, nu, rho}       (E in Pa, as everywhere)

    Unit note: the cube package runs in SI; the plate package runs in mm/N/MPa
    because its geometry, verified builder and Kt/U3 baseline were all measured
    that way.  Units are recorded in the spec, the task card and the banner so a
    mixed-unit run can never pass unnoticed.  Kt is dimensionless either way.

Everything else the playbook needs is DERIVED here, so the rendered
system prompt is byte-identical for the default spec (asserted by the
selftest and verifiable against system_prompt.orig.md).

Derived quantities (cube)
    seed          = edge / 4        keeps the 4x4x4 = 64-element C3D20R
                                    topology the calibration was measured on
    expect_mises  = MF * (p / 1e7)  MF = 1.0684115e7 Pa (nu = 0.3, std mesh)
    expect_U      = UF * (p / 1e7) * edge * (2.1e11 / E)
                                    UF = 4.76276254630648e-5 m

Scaling is exact for geometry-similar 64-element models (linear statics:
stress fields are scale-invariant, displacements scale with L/E and p).
nu moves the stress-concentration factor, so the calibration table is
keyed by nu; outside it the criteria degrade to "run-completed only" and
the banner says so.

Derived quantities (plate_hole)
    nelem/seed    the mesh plan comes from the spec seeds directly (no scaling)
    expect_kt     gross stress-concentration factor, from PLATE_CALIBRATION
    expect_u3     min out-of-plane displacement (mm), from PLATE_CALIBRATION
    Until the knife-3 S8 acceptance run measures them the plate criteria are
    deliberately DEGRADED (run-completed only) -- the same rule the cube uses
    for an uncalibrated nu.

The cube prompt template is NOT rendered for plate_hole: render_prompt()
short-circuits to the package's own prompt text (the cube playbook is full of
cube-specific instructions).

This module is pure logic: no MCP, no LLM, no CAE.  Keep it ASCII.
"""

from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path

import capabilities as CAP

HERE = Path(__file__).resolve().parent
PROMPT_FILE = HERE / "system_prompt.md"
# system_prompt.orig.md = the pre-template copy (phase 4.5 evidence, frozen).
# system_prompt.default.md = golden DEFAULT render of the current template; the
# selftest compares against it, so a template edit must be a deliberate act
# (2026-10-22: the playbook gained read_run_file, hence a new golden file).
PROMPT_BASELINE = HERE / "system_prompt.default.md"
PROMPT_ORIGINAL = HERE / "system_prompt.orig.md"
# Run dir baked into the golden render above (render_prompt always substitutes
# the caller's run dir; this constant lets tests re-anchor the golden).
# Repo-relative on purpose: a golden file that names one developer's drive
# made every checkout without that drive render a different baseline.
GOLDEN_RUN_DIR = "runs/default_run"

CAMEL = "cube_compression"        # the historical default, kept explicit
PLATE = "plate_hole"

#: The thin-wall tube (knife 16).  Separate from ``PLATE`` because every
#: dimension, the BC set and the element family differ; the shared machinery is
#: the pipeline, not the part.
SHELL_CYL = "shell_cyl"

#: Parameter *semantics* this module implements.  A family is not "known"
#: because somebody typed its name here; it is known because the registry says
#: which of these three quantity sets its numbers belong to (``validator`` in
#: ``capabilities.json``).  Knife 19: the tuple below is derived, so adding a
#: family whose numbers mean the same thing as an existing one is a data edit.
#: Adding a family whose numbers mean something NEW still needs a validator --
#: that is physics, not a menu, and it must not be guessed.
VALIDATORS = ("cube", "plate", "shell")

#: family -> validator, straight from the registry
VALIDATOR_OF = {key: entry.get("validator") for key, entry in CAP.families().items()}

#: Every task type the pipeline accepts: the registry's families that declare a
#: validator this module actually has.  A family with no (or an unknown)
#: validator is not silently accepted and mis-validated as a cube -- it is left
#: out here, so the refusal names the real problem.
TASK_TYPES = tuple(key for key, val in VALIDATOR_OF.items() if val in VALIDATORS)


def validator_of(spec):
    """Which quantity set a spec's numbers belong to ('cube' | 'plate' | 'shell').

    One accessor instead of ``spec["task_type"] == ...`` repeated in six places:
    all six were asking the same question, and each was a place a new family
    could be forgotten.  ``None`` means "no semantics declared" -- the callers
    that must not guess (``validate``) treat it as an error rather than as a
    cube.
    """
    return VALIDATOR_OF.get((spec or {}).get("task_type"))


MATERIAL_PRESETS = {
    "steel":    {"E": 210.0e9, "nu": 0.30, "rho": 7850.0},
    "aluminum": {"E": 70.0e9,  "nu": 0.33, "rho": 2700.0},
}

LIMITS = CAP.limits("cube")

#: plate fields are mm / MPa (see the module docstring unit note)
PLATE_LIMITS = CAP.limits("plate")

PLATE_FIELDS = ("plate_len", "plate_wid", "thick", "hole_dia",
                "seed_part", "seed_arc", "sigma")

#: Fields the PIPELINE puts into a spec that a user cannot type (knife 14).
#: They are carried through `normalize` so a resumed run still knows which STEP
#: it was importing, but they are not numbers: no limits, not patchable, not
#: printed as task parameters.  A separate list rather than more PLATE_FIELDS is
#: what keeps "the reviewer may edit this" and "the pipeline recorded this" from
#: becoming the same question.
PLATE_INTERNAL_FIELDS = ("step_file",)

#: shell_cyl limits / fields.  Units are mm and MPa, like the plate (the cube is
#: the only SI family, and that asymmetry is deliberate -- see the module
#: docstring: a drawing is in mm).
SHELL_LIMITS = CAP.limits("shell")

#: Relative band for the three analytic anchors.  Measured residual at seed 20 is
#: 6.7e-5 (the meshed perimeter is a polygon), so 5e-3 leaves ~75x headroom while
#: still catching a wrong modulus, a wrong wall, or a load applied the wrong way.
SHELL_ANCHOR_BAND = 5.0e-3

SHELL_FIELDS = ("dia", "height", "skin_thick", "flange_w", "flange_thick",
                "sigma", "seed_part")

#: ``step_file`` for the same reason as the plate: it is what the CAD stage
#: handed over, not something a user types.
#:
#: ``link_only`` (knife 17) is the reviewer's explicit authorisation to compute a
#: thin wall with SOLID tets anyway.  It is a scope decision, not a parameter, so
#: it travels with the spec but is deliberately NOT patchable -- an edit that
#: flips "this number is a deliverable" to "this number is only a link check"
#: must not ride along with "make the wall 3 mm".
SHELL_INTERNAL_FIELDS = ("step_file", "link_only")

CALIBRATION_NU_TOL = 1.0e-9

CALIBRATION = {
    # nu -> factors measured on the 64-element C3D20R cube model.
    # 0.3: phase-3/4 acceptance baseline (independent bypass verification).
    0.30: {"mises_factor": 10684115.0, "u_factor": 4.76276254630648e-5,
           # Knife 3.5: a baseline that came from our own run is a
           # REPRODUCIBILITY anchor, not proof of correctness.  The ladder
           # (agent/verification.py) refuses to promote kind=self_calibration
           # to L3 until a third-party value is filled in below.
           "provenance": {
               "kind": "self_calibration",
               "source": "phase-3/4 acceptance baseline, in-house 64-element C3D20R cube",
               "claim": "repeats to <1e-3 relative; proves reproducibility, not correctness",
               "third_party": {
                   # Knife 10: registered as a real anchor on the user's call
                   # (1 percent band).  |u3| = p*L/E is the uniaxial
                   # compression displacement of a column of length L.
                   #
                   # WHY IT IS ALLOWED TO BITE: the bottom face is fully fixed,
                   # so the exact solution does not hold pointwise.  The number
                   # compared is the peak |U3| on the loaded top face, measured
                   # 2026-10-28 on the 1 m / 10 MPa / 210 GPa model as a
                   # three-point extrapolation: 4.775338948e-05 m, 0.282 percent
                   # from p*L/E.  That is inside a 1 percent band with room, and
                   # the caveat below says what the comparison does NOT prove.
                   #
                   # expected_value is kept for the CALIBRATION reference state
                   # only.  _derive_cube recomputes it from (pressure, edge, E)
                   # for every other spec, because a dimensional anchor reused
                   # across specs would judge a 2 m / 5 MPa cube against the
                   # 1 m / 10 MPa answer and report rc=6 -- an accusation that
                   # reaches the archive and the knowledge base.
                   "kind": "analytical",
                   "target_metric": "max_U_m",
                   "reference": "uniaxial compression: |u3| = p*L/E = 10e6*1/2.1e11 m",
                   "formula": "p*L/E",
                   "expected_value": 4.7619047619e-05,
                   "band": 0.01,
                   "caveat": ("the bottom face is fully fixed, so the exact uniaxial "
                              "solution does not hold pointwise; what is compared is the "
                              "peak |U3| on the loaded top face of a 1 m cube at 10 MPa, "
                              "which agrees to 0.28 percent.  This anchor validates the "
                              "axial stiffness of the model, not the stress field near "
                              "the fixed corner (that peak has no continuum limit -- see "
                              "mesh_study.primary_rationale)")}},
           },
    # 0.33: filled by the aluminum calibration run (see runs/ archive).
}

#: plate calibration, keyed by the exact (geometry + seed) signature because
#: the quarter-symmetry all-hex mesh has no similarity scaling.
#:   kt_gross = sigma_max / sigma_gross   (dimensionless; sigma_gross = sigma)
#:   u3_min   = min out-of-plane displacement, mm (negative under tension)
#:   tol      = relative tolerance for both metrics (optional, default 0.01)
#: Filled by the knife-3 S8 acceptance run; the baseline the plan anchors on is
#: KT_gross = 3.0110533, U3_MIN = -2.72138888e-04 (mm).  Until an entry exists
#: the plate criteria stay DEGRADED (run-completed only) -- never guessed.
#: Store the REFERENCE value, never the value just measured: a calibration that
#: copies the run it judges proves nothing.
PLATE_CALIBRATION = {
    # Measured 2026-10-26 (runs/2026-10-22_phase5_wf3/hex_run2): KT 3.011053467,
    # U3 -2.72138888e-04 -- i.e. the current pipeline reproduces the reference
    # baseline to 5.5e-08 / 9.2e-10.  The entry stores the REFERENCE values with
    # a 1% band: a calibration that copies the run it judges proves nothing.
    "300x200x10_d20_s3_a0.8": {
        "kt_gross": 3.0110533, "u3_min": -2.72138888e-04, "tol": 0.01,
        # Knife 3.6 -- the REFERENCE STATE.  The two numbers above were measured
        # at exactly this load and this stiffness; every other request is judged
        # against them scaled (see _derive_plate).  Without this, sigma=11 MPa --
        # a perfectly legal request -- was a guaranteed DEVIATION, because 11 MPa
        # really does move U3 by 10%.  KT needs no scaling (dimensionless), U3
        # needs (sigma/sigma_ref)*(e_ref/E), and nu needs a MEASUREMENT this
        # model had never taken, so it degrades instead (never guess a
        # coefficient) -- see the R6 note below for the first one.
        "sigma_ref": 10.0,        # MPa
        "e_ref": 210.0e9,         # Pa
        "nu_ref": 0.30,
        # MEASURED (knife 3.6, runs/2026-10-26_knife36/R6_alu_degraded): an
        # aluminium plate (E=70 GPa, nu=0.33) moved U3 by 3.305311x while the
        # E-only prediction was 3.000000x, so the leftover factor is 1.101770
        # against nu/nu_ref = 1.100000 -- i.e. u3 looks very nearly proportional
        # to nu/E, off by 0.16%.  KT moved only +0.381%, so "KT is nearly
        # nu-independent" survives but is not exact.  ONE point does not justify
        # a nu scale factor (a second nu would be needed to tell "proportional"
        # from "happens to fit"), so the criteria still degrade.  When someone
        # runs nu=0.28 the prediction to test is x(0.28/0.30) = x0.9333.
        # Knife 3.5 provenance: honest about what the number proves.
        # kt_gross is normalised by the GROSS section (sigma), which is why
        # 3.011 > 3.0 (the infinite-plate limit) is not a contradiction.
        "provenance": {
            "kind": "self_calibration",
            "source": "in-house baseline, runs/2026-10-22_phase5_wf3/hex_run2 (2026-10-26)",
            "claim": ("reproduces itself to 5.5e-08 (KT) / 9.2e-10 (U3); "
                      "proves reproducibility, not correctness"),
            # Knife 3.6: the independent anchor.  L3 now compares the run
            # against this number instead of trusting a label, so the criteria
            # above may stay honestly self-calibrated while the CLAIM gets
            # checked against somebody else's solution.
            "third_party": {
                "pending": False,
                "kind": "literature",
                "target_metric": "KT_gross",
                "reference": ("Howland (1930) finite-width strip with a central "
                              "circular hole under uniaxial tension, d/W = 0.1"),
                "formula": ("Kt_net   = 3.000 - 3.140*r + 3.667*r^2 - 1.527*r^3"
                            "   (Peterson/Roark cubic fit to Howland's exact "
                            "elasticity solution, 0 <= r <= 1, within ~2% of "
                            "exact, referenced to NET section)\n"
                            "Kt_gross = Kt_net / (1 - r)\n"
                            "r = d/W = 20/200 = 0.1"),
                "inputs": {"d_over_w": 0.1},
                "expected_value": 3.0234922222,
                "band": 0.02,
                "sources": [
                    "Howland, R.C.J. (1930), Phil. Trans. R. Soc. Lond. A 229, 49-86",
                    "Peterson's Stress Concentration Factors (Pilkey & Pilkey), "
                    "Chart 4.1 reproduces Howland; the cubic above is the "
                    "standard curve fit to it",
                ],
                "caveat": (
                    "the anchor is a 2D plane-stress thin-strip solution; this "
                    "model is a 3D plate (t/W = 0.05) meshed in C3D20R, so a "
                    "fraction of a percent of difference is physical, not error. "
                    "The band is 2% because that is the fit's OWN accuracy -- a "
                    "1% band would claim precision the anchor does not have. "
                    "Disclosure: the measured value was already known when the "
                    "band was picked (same practice as the L2 band), but the "
                    "anchor value itself is COMPUTED from the formula above, "
                    "never copied from a run"),
            },
        },
    },
    # (keys come from plate_signature(): "%g" formatting, so 3.0 renders as 3)
}


#: The external anchor for the plate family, as a CURVE instead of one number.
#:
#: Knife 11.  ``PLATE_CALIBRATION`` above answers "has this pipeline measured
#: this exact geometry before" -- a reproducibility baseline.  This table answers
#: a different question: "is there an independent solution for this hole size".
#: They were the same question for as long as the plate had exactly one entry,
#: and that is why changing d/W used to switch L3 off: the ladder asked for a
#: baseline before it would look at an anchor.
#:
#: The 2D elasticity solution depends on d/W alone (thin strip, uniform tension),
#: so a table of pinned points would be three numbers pretending to be a curve --
#: the fourth hole size would degrade for no physical reason.  What the curve
#: does NOT cover is the third dimension: this model is a 3D plate, and its
#: deviation from the 2D solution is governed by t/W, which has been measured at
#: exactly one value.  A request that leaves that similarity class is refused
#: (``plate_anchor``), not judged -- "we have no evidence" beats "we have a
#: number from a different plate".
PLATE_CURVE = {
    "id": "howland_net_cubic",
    "r_min": 0.05,
    "r_max": 0.40,
    # 2%, the fit's own accuracy against Howland's exact series.  A 1% band would
    # claim precision the anchor does not have (same reasoning as knife 3.6).
    "band": 0.02,
    # The 3D-vs-2D correction is a function of t/W, so ONE measured value means
    # every other thickness is refused.  Knife 13 replaced that scalar with a
    # table of measured SITES.  Two design points carry the honesty of it:
    #
    # * ``excess`` is measured against Howland using the SAME run's finest-mesh
    #   reading (``finest_raw``), not the criteria slot.  On the calibration
    #   board those two differ -- M2 reads 3.0110534668 (-0.41% against Howland)
    #   while the finest mesh reads 3.0567564964 (+1.10%) -- and L3 compares the
    #   latter.  A site defined on the former would move the published 1.10% to
    #   0.00%, i.e. quietly rewrite the baseline.
    # * the value applied to a request is ``excess - excess(reference)``, never
    #   the absolute excess.  Applied absolutely, every site would be compared
    #   against a number derived from itself and L3 would certify nothing.  As a
    #   difference, the reference keeps its real 1.10% and a thickness that
    #   behaves differently still moves off it -- the check stays falsifiable.
    "thickness": {
        #: "pinned" = only the sites, each within its own window; "interp" =
        #: linear in t/W between sites, never outside them.  Which one applies is
        #: DATA: scripts/thickness_study.py applies the pre-registered rule below
        #: and the answer is written back here, not chosen per run.
        "mode": "pinned",
        "reference_t_over_w": 0.05,
        #: The reference site keeps the absolute tolerance the published
        #: behaviour was established with.  A relative window would widen it for
        #: free: 0.15 * 0.05 = 0.0075 > 0.005, i.e. +50% of admitted thickness.
        "reference_tol": 0.005,
        #: Every other site accepts +/- 15% of its own t/W.  Sites are 0.025
        #: apart, so a window must stay well under half that (0.0125) or one
        #: request would match two sites; 0.00375 does.  The cost is that the
        #: gaps are refused out loud, which is the whole point of measuring them.
        "window_rel": 0.15,
        #: PRE-REGISTERED (knife 13, written before the four boards were run):
        #: interpolation is allowed only if the sites' least-squares residual
        #: against t/W is <= 15% of the 2% anchor band.  Do not re-tune this
        #: after looking at the data.
        "interp_resid_max": 0.003,
        "fit_resid": None,
        "stations": [
            {
                "t_over_w": 0.05,
                "d_over_w": 0.1,
                "excess": 0.011001938077675154,
                "measured_kt_gross": 3.0567564964,
                "measured_source": "finest_raw",
                "reference_kt_gross": 3.011053466796875,
                "run": "runs/2026-10-29_knife12b/R_regress2",
                "note": ("the calibrated plate itself, so this site is both the "
                         "reference and a measurement.  Both readings are kept on "
                         "purpose: the criteria slot (M2, 3.0110534668) and the "
                         "finest mesh (3.0567564964).  L3 compares the second, so "
                         "excess is defined on it."),
            },
        ],
        "provenance": ("runs/2026-10-29_knife12b/R_regress2 (t/W = 0.05, the "
                       "calibrated plate).  Further thickness sites: knife 13."),
    },
    #: Minimum admissible distance from the HOLE EDGE to the loaded end, in
    #: plate widths: (L/2 - d/2)/W.  Howland's solution is a strip loaded by a
    #: uniform far-field tension; a grip closer than ~one width to the hole is
    #: a different boundary-value problem, and the measured Kt comes out high.
    #:
    #: This replaced ``l_over_w_min = 1.5`` (knife 11).  That rule was a
    #: coincidence of the calibrated plate -- it ignored the hole, so it rated
    #: 300x200 with d=40 the same as with d=20, and the four knife-11 runs
    #: showed the two are not the same question: d=40 at L=300 (margin 0.65)
    #: measured +2.19% against Howland, i.e. OUTSIDE the 2% band, while the
    #: same d/W at L=600 (margin 1.40) measured +1.10%, inside it.  Measured
    #: margins: 0.60 fail, 0.65 fail, 0.675 pass, 0.70 / 1.35 / 1.40 pass.
    #: The threshold sits in the gap the runs actually bracketed.
    "edge_margin": 0.66,
    "formula": ("Kt_net   = 3.000 - 3.140*r + 3.667*r^2 - 1.527*r^3"
                "   (Peterson/Roark cubic fit to Howland's exact elasticity "
                "solution, 0 <= r <= 1, within ~2% of exact, referenced to NET "
                "section)\n"
                "Kt_gross = Kt_net / (1 - r)\n"
                "r = d/W"),
    "sources": [
        "Howland, R.C.J. (1930), Phil. Trans. R. Soc. Lond. A 229, 49-86",
        "Peterson's Stress Concentration Factors (Pilkey & Pilkey), "
        "Chart 4.1 reproduces Howland; the cubic above is the standard curve "
        "fit to it",
    ],
    "caveat": ("the anchor is a 2D plane-stress thin-strip solution; this model "
               "is a 3D plate (t/W = 0.05) meshed in C3D20R, so a fraction of a "
               "percent of difference is physical, not error.  The band is 2% "
               "because that is the fit's OWN accuracy.  The curve is applied "
               "only inside the similarity class it was measured on: the 3D "
               "correction depends on t/W, and that dependence has never been "
               "measured here.  The loaded end must also be at least 0.66 plate "
               "widths from the hole edge -- closer than that and the grip "
               "changes the answer (measured: +2.2% at 0.65)."),
}


def plate_kt_net(r):
    """Kt referenced to the NET section (Howland's curve, as fitted by Peterson)."""
    return 3.000 - 3.140 * r + 3.667 * r * r - 1.527 * r * r * r


def plate_kt_gross(r):
    """Kt referenced to the GROSS section -- what the run measures.

    ``sigma_net = sigma_gross / (1 - r)``, so the gross-section factor is the
    net one divided by ``(1 - r)``.  At r = 0.1 this returns 3.0234922..., the
    value knife 3.6 registered by hand: the curve had to reproduce the existing
    anchor bit-for-bit before it was allowed to replace it (one value point).
    """
    return plate_kt_net(r) / (1.0 - r)


def _station_bracket(st, t):
    """The two sites that surround ``t`` (the same one twice when t is a site)."""
    for a, b in zip(st, st[1:]):
        if float(a["t_over_w"]) <= t <= float(b["t_over_w"]):
            return a, b
    return st[0], st[-1]


def _interp_excess(st, t):
    """Linear in t/W between the surrounding sites; exact when t is a site."""
    a, b = _station_bracket(st, t)
    ta, tb = float(a["t_over_w"]), float(b["t_over_w"])
    ea, eb = float(a["excess"]), float(b["excess"])
    if abs(tb - ta) < 1e-12:
        return ea
    return ea + (eb - ea) * (t - ta) / (tb - ta)


def plate_thickness_correction(t_over_w, plate_wid=None, curve=None):
    """Can the anchor be applied at this thickness, and how far does it shift?

    The 3D plate differs from Howland's 2D strip by an amount that is a function
    of t/W.  Knife 11 admitted exactly ONE value (t/W = 0.05 +/- 0.005) and
    refused everything else, which made "change the thickness" mean "stop
    verifying"; knife 13 replaces the scalar with measured SITES.

    ``applied`` is the DIFFERENCE from the reference site, never the absolute
    excess.  See ``PLATE_CURVE["thickness"]`` for why that is the difference
    between a falsifiable check and a self-certifying one.

    Nothing is extrapolated: outside the measured span -- and, in "pinned" mode,
    between two sites -- the answer is "not measured here", now able to name the
    thicknesses that WERE measured.
    """
    c = (curve or PLATE_CURVE)["thickness"]
    st = sorted((c.get("stations") or []), key=lambda s: float(s["t_over_w"]))
    ref_t = float(c.get("reference_t_over_w") or 0.05)
    ref = next((s for s in st if abs(float(s["t_over_w"]) - ref_t) < 1e-12), None)
    ref_ex = float(ref["excess"]) if ref else 0.0
    mode = str(c.get("mode") or "pinned")
    out = {"ok": False, "mode": mode, "t_over_w": float(t_over_w),
           "reference": ref_t, "stations": [float(s["t_over_w"]) for s in st],
           "why": None}
    if not st:
        out["why"] = ("厚度相似类一个站点都没有：3D 对 2D 解的修正是 t/W 的函数，"
                      "而一个厚度都没测过，所以不给锚点")
        return out
    lo, hi = float(st[0]["t_over_w"]), float(st[-1]["t_over_w"])
    if mode == "interp":
        resid = None if c.get("fit_resid") is None else float(c["fit_resid"])
        cap = float(c.get("interp_resid_max") or 0.0)
        if resid is None or not cap or resid > cap:
            out["why"] = ("厚度表声明按插值取锚点，但拟合残差 %s 没过预登记上限 %.2f%%："
                          "声明与数据不一致，按站点模式拒绝"
                          % ("n/a" if resid is None else "%.2f%%" % (100.0 * resid),
                             100.0 * cap))
            return out
        if not (lo - 1e-12 <= float(t_over_w) <= hi + 1e-12):
            out["why"] = ("t/W=%g 在实测区间 [%g, %g] 之外：不外推"
                          % (float(t_over_w), lo, hi))
            return out
        ex = _interp_excess(st, float(t_over_w))
        out.update({"ok": True, "excess": ex, "applied": ex - ref_ex,
                    "resid": resid,
                    "bracket": [float(s["t_over_w"])
                                for s in _station_bracket(st, float(t_over_w))]})
        return out
    for s in st:
        t_s = float(s["t_over_w"])
        tol = (float(c.get("reference_tol") or 0.0)
               if abs(t_s - ref_t) < 1e-12
               else float(c.get("window_rel") or 0.0) * t_s)
        if abs(float(t_over_w) - t_s) <= tol + 1e-12:
            out.update({"ok": True, "station": t_s, "excess": float(s["excess"]),
                        "applied": float(s["excess"]) - ref_ex,
                        "measured_source": s.get("measured_source"),
                        "resid": 0.0, "run": s.get("run")})
            return out
    # The millimetre hint belongs to the MEASURED sites, not to the t/W that was
    # just rejected: printed after "不在实测相似类里" it read as "this thickness
    # is 10 mm", which is the opposite of what it means.
    _mm = ""
    if plate_wid:
        _mm = "板宽 %g mm 时即厚 %s mm；" % (
            float(plate_wid),
            "、".join("%g" % (float(s["t_over_w"]) * float(plate_wid)) for s in st))
    out["why"] = ("厚度 t/W=%g 不在实测相似类里：本机只测过 t/W = %s（%s"
                  "参考档 %.3g 认 ±%.3g，其余各档认自身 ±%.0f%%），"
                  "档与档之间没有实测数据 —— 3D 对 2D 解的修正量在那里不知道，"
                  "所以不给锚点，也不外推"
                  % (float(t_over_w),
                     "、".join("%.4g" % float(s["t_over_w"]) for s in st), _mm,
                     ref_t, float(c.get("reference_tol") or 0.0),
                     100.0 * float(c.get("window_rel") or 0.0)))
    return out


def _thickness_phrase(th):
    """One clause saying which thickness site (or interpolation) the anchor used."""
    if not isinstance(th, dict) or not th.get("ok"):
        return ""
    applied = float(th.get("applied") or 0.0)
    t = float(th["t_over_w"])
    if th.get("mode") == "interp":
        return ("；厚度 t/W=%.4g 由 %s 插值（残差 %.2f%%），修正 %+.3f%%"
                % (t, "/".join("%.4g" % x for x in (th.get("bracket") or [])),
                   100.0 * float(th.get("resid") or 0.0), 100.0 * applied))
    station = float(th.get("station") if th.get("station") is not None else t)
    if abs(station - float(th.get("reference") or station)) > 1e-12:
        return ("；厚度 t/W=%.4g 命中实测站点 t/W=%.4g，修正 %+.3f%%"
                % (t, station, 100.0 * applied))
    # ``reference_tol`` is a BAND, not an identity: t/W = 0.055 is admitted because
    # the 0.05 site's +/-0.005 covers it, but it is not the site that was measured.
    # The old wording ("即参考站点") claimed an exact match it did not have.
    if abs(t - station) > 1e-12:
        return ("；厚度 t/W=%.4g 落在参考站点 %.4g 的容差带内，按该站点取值、无修正"
                % (t, station))
    return "；厚度 t/W=%.4g 即参考站点，无修正" % t


def plate_anchor(spec):
    """Does the Howland curve apply to THIS plate, and what does it predict?

    Returns a dict whose ``ok`` decides whether L3 may compare at all.  The
    refusals are deliberately separate from the criteria: "this size has no
    in-house baseline" and "this size has no external anchor" are different
    facts, and knife 11 exists because conflating them made every size but the
    calibrated one unverifiable.
    """
    wid = float(spec["plate_wid"])
    thick = float(spec["thick"])
    length = float(spec["plate_len"])
    hole = float(spec["hole_dia"])
    r = hole / wid
    curve = PLATE_CURVE
    out = {"ok": False, "r": r, "band": float(curve["band"]),
           "kind": "literature", "curve": curve["id"], "reasons": []}
    if not (curve["r_min"] <= r <= curve["r_max"]):
        out["reasons"].append(
            "d/W=%g 超出曲线适用范围 [%g, %g]" % (r, curve["r_min"], curve["r_max"]))
    t_over_w = thick / wid
    out["t_over_w"] = t_over_w
    thickness = plate_thickness_correction(t_over_w, plate_wid=wid, curve=curve)
    out["thickness"] = thickness
    if not thickness.get("ok"):
        out["reasons"].append(thickness.get("why") or
                              "厚度 t/W=%g 没有实测过：不给锚点" % t_over_w)
    # Knife 11: the hole edge to the loaded end, in plate widths.  This replaces
    # "L/W >= 1.5", which ignored the hole and therefore rated 300x200 with d=20
    # and with d=40 identically -- the runs showed those two land on opposite
    # sides of the band (0.41% vs 2.19%).  The distance is what the idealisation
    # needs; L/W only happens to correlate with it on one plate.
    dist = 0.5 * (length - hole)
    margin = dist / wid
    out["edge_margin"] = margin
    out["edge_margin_min"] = float(curve["edge_margin"])
    if margin < curve["edge_margin"]:
        out["reasons"].append(
            "孔边到受载端 %.4g mm = %.3f 倍板宽 < %.2f：Howland 解假定受载端是"
            "均匀远场；实测 0.65 倍时 KT 已高 2.2%%、0.60 倍时高 3.3%%"
            % (dist, margin, curve["edge_margin"]))
    if out["reasons"]:
        return out
    out["ok"] = True
    applied = float(thickness.get("applied") or 0.0)
    out["applied_correction"] = applied
    # Multiplying by 1.0 is exact, so at the reference thickness this is the
    # curve's own number bit for bit: the registered 3.0234922222 at r = 0.1 and
    # the published 1.10% L3 deviation both survive the thickness table.
    out["kt_net"] = plate_kt_net(r) * (1.0 + applied)
    out["kt_gross"] = out["kt_net"] / (1.0 - r)
    out["reference"] = (
        "Howland (1930) finite-width strip, central circular hole, uniaxial "
        "tension: Kt_net = %.7g -> Kt_gross = %.10g at d/W = %g"
        % (out["kt_net"], out["kt_gross"], r)) + _thickness_phrase(thickness)
    return out


# --------------------------------------------------------------------------
# number formatting (must reproduce the historical prompt byte-for-byte)
# --------------------------------------------------------------------------
def _fmt_plain(x):
    """"1.0", "0.25", "7850.0" -- shortest decimal with at least one digit."""
    s = "%.10g" % x
    if "e" in s.lower():
        return s
    if "." not in s:
        s += ".0"
    return s


def _fmt_short(x):
    """"1", "2", "10.5" -- %g style, no trailing .0."""
    return "%g" % x


def _fmt_e(x, exp, plain=True):
    """210.0e9 / 210e9 / 10.0e6 / 10e6 style."""
    v = x / (10.0 ** exp)
    return (_fmt_plain(v) if plain else _fmt_short(v)) + "e%d" % exp


def _fmt_sci(x, prec):
    """"1.0684115e7", "4.76276e-5" -- mantissa without +/0 in the exponent."""
    s = "%.*e" % (prec, x)
    mant, exp = s.split("e")
    exp = int(exp)
    if "." in mant:
        mant = mant.rstrip("0").rstrip(".")
    if "." not in mant:
        mant += ".0"
    return "%se%d" % (mant, exp)


# --------------------------------------------------------------------------
# spec: defaults / normalize / validate / derive
# --------------------------------------------------------------------------
def default_spec():
    """The phase-3 task exactly: 1 m steel cube, 10 MPa top pressure."""
    return {
        "task_type": CAMEL,
        "edge": 1.0,
        "pressure": 10.0e6,
        "material": {"name": "steel", "E": 210.0e9, "nu": 0.30, "rho": 7850.0},
    }


def plate_default_spec():
    """The knife-3 counterpart: 300x200x10 mm steel plate, 20 mm hole, 10 MPa.

    Quarter symmetry, all-hex C3D20R; seeds are the ones the verified builder
    (scripts/build_plate_hole_hex.py) was calibrated with.
    """
    return {
        "task_type": PLATE,
        "plate_len": 300.0,
        "plate_wid": 200.0,
        "thick": 10.0,
        "hole_dia": 20.0,
        "seed_part": 3.0,
        "seed_arc": 0.8,
        "sigma": 10.0,
        "material": {"name": "steel", "E": 210.0e9, "nu": 0.30, "rho": 7850.0},
    }


def default_spec_for(task_type):
    validator = VALIDATOR_OF.get(task_type)
    if validator == "plate":
        return plate_default_spec()
    if validator == "shell":
        return shell_default_spec()
    return default_spec()


def plate_signature(spec):
    """Calibration key for a plate spec: geometry + the two seeds."""
    return "%gx%gx%g_d%g_s%g_a%g" % (
        spec["plate_len"], spec["plate_wid"], spec["thick"],
        spec["hole_dia"], spec["seed_part"], spec["seed_arc"])


def _as_float(value, field):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("%s: expected a number, got %r" % (field, value))
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s: not a number: %r" % (field, value))
    if not math.isfinite(x):
        raise ValueError("%s: not finite: %r" % (field, value))
    return x


def _pick_material(raw, warns):
    """Shared material handling for both task types."""
    if raw is None:
        return None
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key not in MATERIAL_PRESETS:
            raise ValueError("unknown material preset %r (known: %s)"
                             % (raw, ", ".join(sorted(MATERIAL_PRESETS))))
        preset = MATERIAL_PRESETS[key]
        return {"name": key, "E": preset["E"], "nu": preset["nu"],
                "rho": preset["rho"]}
    if isinstance(raw, dict):
        m = {"name": "steel", "E": MATERIAL_PRESETS["steel"]["E"],
             "nu": MATERIAL_PRESETS["steel"]["nu"],
             "rho": MATERIAL_PRESETS["steel"]["rho"]}
        for k in [k for k in raw if k not in ("name", "E", "nu", "rho")]:
            warns.append("unknown material field ignored: %s" % k)
        if "name" in raw:
            m["name"] = str(raw["name"])
        if "E" in raw:
            m["E"] = _as_float(raw["E"], "material.E")
        if "nu" in raw:
            m["nu"] = _as_float(raw["nu"], "material.nu")
        if "rho" in raw:
            m["rho"] = _as_float(raw["rho"], "material.rho")
        return m
    raise ValueError("material: expected a preset name or a dict, got %r" % (raw,))


def normalize(raw):
    """Partial/loose spec dict -> (complete spec, warnings).  Raises ValueError.

    Unknown top-level fields are dropped with a warning (LLM extraction may
    add harmless extras); unknown *values* (task type, material preset) are
    hard errors -- guessing there would silently run the wrong analysis.
    """
    warns = []
    raw = dict(raw or {})

    tt = raw.get("task_type")
    if tt is None:
        # The three field sets are disjoint, so a bare spec (the LLM back-compat
        # path) can be typed by which geometry fields it carries.  Shell first:
        # `sigma` is shared with the plate and must not decide the family.
        if any(k in raw for k in SHELL_FIELDS):
            tt = SHELL_CYL
        elif any(k in raw for k in PLATE_FIELDS):
            tt = PLATE
        else:
            tt = CAMEL
    if tt not in TASK_TYPES:
        raise ValueError("unknown task_type %r (known: %s)"
                         % (tt, ", ".join(TASK_TYPES)))
    validator = VALIDATOR_OF.get(tt)
    if validator == "shell":
        return _normalize_shell(raw, warns)
    if validator == "plate":
        return _normalize_plate(raw, warns)

    for key in [k for k in raw if k not in ("task_type", "edge", "pressure", "material")]:
        warns.append("unknown field ignored: %s" % key)
        raw.pop(key)

    spec = default_spec()
    spec["task_type"] = tt
    if "edge" in raw:
        spec["edge"] = _as_float(raw["edge"], "edge")
    if "pressure" in raw:
        spec["pressure"] = _as_float(raw["pressure"], "pressure")
    mat = _pick_material(raw.get("material"), warns)
    if mat is not None:
        spec["material"] = mat
    return spec, warns


def _normalize_plate(raw, warns):
    """plate_hole branch of :func:`normalize` (mm / MPa; see module docstring)."""
    allowed = set(("task_type",) + PLATE_FIELDS + PLATE_INTERNAL_FIELDS + ("material",))
    for key in [k for k in raw if k not in allowed]:
        warns.append("unknown field ignored: %s" % key)
        raw.pop(key)
    spec = plate_default_spec()
    for key in PLATE_FIELDS:
        if key in raw:
            spec[key] = _as_float(raw[key], key)
    # Internal fields are pass-through, and only when actually set: an absent
    # `step_file` is what says "script the geometry in Abaqus" (the pre-knife-14
    # recipe), so it must not appear with an empty value.  A Path is normalised to
    # a POSIX string; anything else is passed through UNCHANGED so `validate` can
    # name the wrong type instead of a str() quietly hiding it.
    for key in PLATE_INTERNAL_FIELDS:
        value = raw.get(key)
        if value:
            spec[key] = value.as_posix() if isinstance(value, Path) else value
    mat = _pick_material(raw.get("material"), warns)
    if mat is not None:
        spec["material"] = mat
    return spec, warns


def _normalize_shell(raw, warns):
    """shell_cyl branch of :func:`normalize` (mm / MPa; see module docstring).

    Same contract as ``_normalize_plate``: unknown keys are dropped WITH a warning
    (an LLM may add harmless extras), unknown values raise.  The one addition is
    ``link_only``, a boolean that must not go through ``_as_float``.
    """
    allowed = set(("task_type",) + SHELL_FIELDS + SHELL_INTERNAL_FIELDS + ("material",))
    for key in [k for k in raw if k not in allowed]:
        warns.append("unknown field ignored: %s" % key)
        raw.pop(key)
    spec = shell_default_spec()
    for key in SHELL_FIELDS:
        if key in raw:
            spec[key] = _as_float(raw[key], key)
    for key in SHELL_INTERNAL_FIELDS:
        value = raw.get(key)
        if key == "link_only":
            # Truthy only when actually set; a literal False is the same as
            # absent, and both mean "these numbers are a deliverable".
            if value:
                spec[key] = True
            continue
        if value:
            spec[key] = value.as_posix() if isinstance(value, Path) else value
    mat = _pick_material(raw.get("material"), warns)
    if mat is not None:
        spec["material"] = mat
    return spec, warns


#: Fields a reviewer's edit may touch.  Anything else in a patch is an error, not
#: a warning: `normalize` deliberately drops unknown keys quietly (an LLM may add
#: harmless extras), but a TYPO in a hand-written edit would then look applied when
#: nothing changed.  Two different trust levels, two different functions.
#:
#: This is the UNION across families, kept for callers that need "everything the
#: agent understands" (the LLM-facing editable list).  `apply_patch` uses
#: :func:`patchable_fields`, which narrows it to the card's own family -- a plate
#: edit must not be able to write `dia` onto a plate and look applied.
PATCHABLE_FIELDS = PLATE_FIELDS + SHELL_FIELDS + ("edge", "pressure", "material")


def patchable_fields(task_type=None):
    """The patchable fields of ONE family (``None`` -> the union)."""
    validator = VALIDATOR_OF.get(task_type)
    if validator == "shell":
        return SHELL_FIELDS + ("material",)
    if validator == "plate":
        return PLATE_FIELDS + ("material",)
    if validator == "cube":
        return ("edge", "pressure", "material")
    return PATCHABLE_FIELDS


#: Units per field, for the "what actually changed" line a human reads.
_PATCH_UNITS = {"edge": "m", "pressure": "Pa", "plate_len": "mm", "plate_wid": "mm",
                "thick": "mm", "hole_dia": "mm", "seed_part": "mm",
                "seed_arc": "mm", "sigma": "MPa",
                "dia": "mm", "height": "mm", "skin_thick": "mm",
                "flange_w": "mm", "flange_thick": "mm"}


def _patch_number(value, field):
    """Cast one patch value, tolerating a string ("100" / "100 mm" is the LLM's)."""
    if isinstance(value, str):
        value = value.strip()
        # tolerate a trailing unit the model repeated from the prompt
        for unit in ("mpa", "pa", "mm", "m"):
            if value.lower().endswith(unit):
                value = value[: -len(unit)].strip()
                break
    return _as_float(value, field)


def apply_patch(base, patch):
    """Merge a reviewer's edit onto an already-confirmed spec.

    Returns ``(merged_raw, changed_keys, error)``.  ``error`` is a human sentence
    (the caller shows it and lets the reviewer try again); ``changed_keys`` is
    empty when the edit was a no-op, which is a different thing from success --
    "you asked for the pressure it already has" must not consume a retry and must
    not look like an edit happened.

    Why this exists at all
    ----------------------
    Until knife 5 a revision was re-parsed as a brand-new request, so a reviewer
    who wrote "rest it at 100 MPa" got "I cannot handle a request that only gives
    a load" and the run died.  The requirement that caused it was right (a phase-3
    bug turned "10 m" into 1 m by filling the gap with defaults), so the fix is not
    "trust the old values more" -- it is "make the old values an explicit input".

    Three rules that are not obvious:
    * pure function -- `build_card` stores the spec object itself as `params`, so an
      in-place edit would silently rewrite the card the reviewer already saw.
    * `task_type` is refused, never merged.  A cube spec plus plate fields merges
      into a plate whose dimensions nobody ever mentioned, and every gate passes.
      Changing the type is a new request, not an edit.
    * material is replaced, never merged key-by-key.  Merging "name=aluminum" onto
      the steel dict yields a material that is called aluminium and behaves like
      steel -- self-consistent, wrong, and invisible to every physics check.
    """
    if not isinstance(patch, dict):
        return dict(base or {}), [], "patch is not an object"
    merged = copy.deepcopy(dict(base or {}))
    if not merged:
        return merged, [], "no confirmed card to patch"
    base_type = merged.get("task_type")
    editable = patchable_fields(base_type)

    unknown = [k for k in patch
               if k not in editable and k not in ("task_type", "unit")]
    if unknown:
        return merged, [], "unrecognised field(s) for %s: %s (editable: %s)" % (
            base_type,
            ", ".join(sorted(unknown)),
            ", ".join(sorted(editable)))

    wanted_type = patch.get("task_type")
    if wanted_type not in (None, "", base_type):
        return merged, [], ("changing the task type (%s -> %s) is a new request, "
                            "not an edit; describe the whole task instead"
                            % (base_type, wanted_type))

    changed = []
    for field in editable:
        if field == "material" or field not in patch:
            continue
        raw = patch[field]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue                      # omitted means "leave it alone"
        try:
            value = _patch_number(raw, field)
        except ValueError as exc:
            return merged, [], str(exc)
        old = merged.get(field)
        # Magnitude guard.  "把压力改成 5" with no unit is the one edit that fails
        # silently rather than loudly: 5 Pa is a legal pressure, the run builds a
        # perfectly self-consistent wrong model, L1 reaction balance agrees with its
        # own wrong load, and the reviewer only learns 20 s later from a deviation
        # report.  A 4-decade jump is not a real edit to these fields -- it is a unit
        # mistake -- so refuse it while the human is still looking at the card.
        if isinstance(old, (int, float)) and old and value:
            ratio = abs(float(value) / float(old))
            if ratio < 1e-4 or ratio > 1e4:
                return merged, [], ("「%s」从 %s 变成 %s（相差 %s 倍），单位大概不对"
                                    "（这个字段用 %s）；本次修改未生效，请连单位一起说。"
                                    % (field, _fmt_plain(old), _fmt_plain(value),
                                       _fmt_plain(ratio), _PATCH_UNITS.get(field, "?")))
        if field not in merged or merged[field] != value:
            merged[field] = value
            changed.append(field)

    if "material" in patch and patch["material"] not in (None, ""):
        try:
            merged_mat = _patch_material(merged.get("material") or {}, patch["material"])
        except ValueError as exc:
            return merged, [], str(exc)
        if merged_mat != merged.get("material"):
            merged["material"] = merged_mat
            changed.append("material")

    return merged, changed, None


def _patch_material(current, raw):
    """Whole-replacement material handling (see apply_patch's third rule)."""
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key not in MATERIAL_PRESETS:
            raise ValueError("unknown material preset %r (known: %s)"
                             % (raw, ", ".join(sorted(MATERIAL_PRESETS))))
        preset = MATERIAL_PRESETS[key]
        return {"name": key, "E": preset["E"], "nu": preset["nu"], "rho": preset["rho"]}
    if not isinstance(raw, dict):
        raise ValueError("material must be a name or an object, got %r" % (raw,))
    nums = dict((k, raw[k]) for k in ("E", "nu", "rho") if raw.get(k) is not None)
    name = str(raw.get("name") or "").strip().lower()
    if not nums:
        if name not in MATERIAL_PRESETS:
            raise ValueError("material name %r is not a known preset and no "
                             "E/nu/rho were given" % (raw.get("name"),))
        preset = MATERIAL_PRESETS[name]
        return {"name": name, "E": preset["E"], "nu": preset["nu"], "rho": preset["rho"]}
    out = {"name": name or "custom",
           "E": float(current.get("E") or MATERIAL_PRESETS["steel"]["E"]),
           "nu": float(current.get("nu") or MATERIAL_PRESETS["steel"]["nu"]),
           "rho": float(current.get("rho") or MATERIAL_PRESETS["steel"]["rho"])}
    for key, value in nums.items():
        out[key] = _as_float(value, "material.%s" % key)
    if not name:
        # Half-specified numbers on top of the old ones: the result is neither of
        # the presets, so it must not keep a preset's name.
        out["name"] = "custom"
    return out


def patch_units():
    """field -> canonical unit.  Public accessor on purpose: the parser echoes this
    table at the LLM and would otherwise have to import a private name."""
    return dict(_PATCH_UNITS)


def describe_patch(base, merged, changed):
    """Human lines for "what changed", with units -- the card's diff display."""
    lines = []
    for field in changed:
        if field == "material":
            before = (base.get("material") or {}).get("name") or "?"
            after = (merged.get("material") or {}).get("name") or "?"
            lines.append("material %s -> %s" % (before, after))
            continue
        unit = _PATCH_UNITS.get(field, "")
        lines.append("%s %s%s -> %s%s" % (field, _fmt_plain(base.get(field)), unit,
                                          _fmt_plain(merged.get(field)), unit))
    return lines


def validate(spec):
    """Range/consistency check -> list of human-readable errors ([] = ok)."""
    validator = validator_of(spec)
    if validator == "plate":
        return _validate_plate(spec)
    if validator == "shell":
        return _validate_shell(spec)
    return _validate_cube(spec)


# ---------------------------------------------------------------------------
# "you wrote a minus sign and it came back positive"
# ---------------------------------------------------------------------------
# Knife 6, found by web case R4: the message 「孔直径 -20mm」 became hole_dia=20.0
# -- the minus sign never reached the validator, so a request that MUST be
# refused ran to completion, passed every physics check and reported rc=0.  The
# run was internally consistent and completely unrelated to what was asked.
#
# validate() cannot catch this on its own: by the time it sees the spec, the
# value is legal.  The only place the sign still exists is the user's text, so
# that is what gets compared against.
_NEG_LITERAL = re.compile(u"[-－−]\\s*(\\d+(?:\\.\\d+)?)|负\\s*(\\d+(?:\\.\\d+)?)")

#: Fields where a dropped sign silently changes the physics.  ``sigma`` and
#: ``pressure`` are here for the mirror-image reason: a negative load means
#: compression, which these two packages cannot run -- reading it as tension is
#: just as wrong as reading a negative diameter as a positive one.
SIGN_SENSITIVE = ("hole_dia", "thick", "plate_len", "plate_wid", "edge",
                  "seed_part", "seed_arc", "sigma", "pressure",
                  "dia", "height", "skin_thick", "flange_w", "flange_thick")


def dropped_signs(text, values):
    """Magnitudes the message wrote with a minus sign that came back positive.

    ``values`` maps field name -> number; only ``SIGN_SENSITIVE`` fields are
    inspected.  Returns ``[(field, magnitude, as_written)]`` -- empty when every
    minus sign survived (or the text never had one).

    The magnitude is compared across a few powers of ten, because the spec's unit
    is not always the message's: ``-10MPa`` becomes ``pressure = 10e6`` Pa, and a
    plain equality test would call that a miss.

    Deliberately one-sided: a sign that came back NEGATIVE is left alone, because
    range validation already rejects it with a message that names the field.
    """
    written = {}
    for m in _NEG_LITERAL.finditer(str(text or "")):
        mag = m.group(1) or m.group(2)
        try:
            written[round(float(mag), 9)] = m.group(0).replace(" ", "")
        except (TypeError, ValueError):
            continue
    if not written:
        return []
    found = []
    for field in SIGN_SENSITIVE:
        if not isinstance(values, dict) or field not in values:
            continue
        try:
            v = float(values[field])
        except (TypeError, ValueError):
            continue
        if v <= 0.0:
            continue
        for scale in (1.0, 1e-3, 1e-6, 1e3, 1e6):
            key = round(v * scale, 9)
            if key in written:
                found.append((field, v, written[key]))
                break
    return found


def explain_dropped_signs(found):
    """One sentence per dropped sign, for the reviewer to read."""
    return ["%s：你说的是 %s，但参数里成了 %s（正数）"
            % (field, as_written, _fmt_plain(mag))
            for field, mag, as_written in found]


#: Chinese names for the spec fields, so a range error names the thing the user
#: actually typed instead of the dict key.  The validator is the single place
#: that decides "is this legal"; these tables only decide how to say it, which is
#: why they live next to it -- a message built anywhere else would drift.
#: Since knife 7 they come from agent/capabilities.json: the same names appear in
#: the routing prompt and in the skill document, so one edit has to move all
#: three.  Go through label(); do not import the dict into new code.
FIELD_LABEL = CAP.field_labels()


def label(field):
    return FIELD_LABEL.get(str(field).split(".")[-1], field)


def _range_err(field, value, lo, hi, unit, sci=False):
    f = _fmt_sci if sci else _fmt_plain
    u = (" " + unit) if unit else ""
    return "%s %s%s 超出允许范围 [%s, %s]%s" % (
        label(field), f(value), u, f(lo), f(hi), u)


def _validate_cube(spec):
    errs = []
    e = spec["edge"]
    lo, hi = LIMITS["edge"]
    if not (lo <= e <= hi):
        errs.append(_range_err("edge", e, lo, hi, "m"))
    p = spec["pressure"]
    lo, hi = LIMITS["pressure"]
    if not (lo <= p <= hi):
        errs.append(_range_err("pressure", p, lo, hi, "Pa", sci=True))
    m = spec["material"]
    for field in ("E", "nu", "rho"):
        if field not in m:
            errs.append("缺少材料参数：%s" % label(field))
    if "E" in m:
        lo, hi = LIMITS["E"]
        if not (lo <= m["E"] <= hi):
            errs.append(_range_err("E", m["E"], lo, hi, "Pa", sci=True))
    if "nu" in m:
        lo, hi = LIMITS["nu"]
        if not (lo <= m["nu"] <= hi):
            errs.append(_range_err("nu", m["nu"], lo, hi, ""))
    if "rho" in m:
        lo, hi = LIMITS["rho"]
        if not (lo <= m["rho"] <= hi):
            errs.append(_range_err("rho", m["rho"], lo, hi, "kg/m3"))
    return errs


def plate_expected_volume(spec):
    """Analytic volume (mm^3) of the QUARTER solid the CAD stage must produce.

    The one home of this formula.  The CAD gate compares SolidWorks against it,
    and the import gate (knife 14, P3) compares Abaqus against the same number --
    a second copy of ``(HL*HW - pi*R^2/4)*T`` would be two places to disagree
    about what "the right solid" means.

    Deliberately not validated here: a nonsense spec is caught by ``validate``,
    which can say which field is wrong.  Callers gate on ``validate`` first.
    """
    s = spec or {}
    hl = float(s.get("plate_len", 300.0)) / 2.0
    hw = float(s.get("plate_wid", 200.0)) / 2.0
    t = float(s.get("thick", 10.0))
    r = float(s.get("hole_dia", 20.0)) / 2.0
    return (hl * hw - math.pi * r * r / 4.0) * t


def shell_expected_volume(spec):
    """Analytic volume (mm^3) of the thin-wall tube the CAD stage must produce.

    The one home of this formula, for the same reason as
    ``plate_expected_volume``: the CAD gate and the Abaqus import gate must
    compare against the same number, and the number has a subtlety.

    A tube with two end flanges is built as three overlapping ring extrudes, and
    the union removes the overlap -- the flange ring covers r in
    ``[R-fw, R]`` and the skin covers ``[r, R]``, so the part of the flange that
    sits over the skin (width ``R - r``, height ``ft``) is counted twice by a
    naive sum.  Measured proof (knife 15, real SolidWorks): naive sum
    7,498,583 mm3, union 7,310,564.645 mm3, difference 188,018 mm3 = exactly
    the two overlaps.  So:

        V = pi*(R^2 - r^2)*(H - 2*ft) + 2*pi*(R^2 - (R-fw)^2)*ft

    With ``flange_w = 0`` (or ``flange_thick = 0``) this collapses to the bare
    tube ``pi*(R^2-r^2)*H``.  Fields are mm, like the drawing.
    """
    s = spec or {}
    R = float(s.get("dia", 1000.0)) / 2.0
    H = float(s.get("height", 500.0))
    t = float(s.get("skin_thick", 2.5))
    fw = float(s.get("flange_w", 0.0) or 0.0)
    ft = float(s.get("flange_thick", 0.0) or 0.0)
    r = R - t
    v = math.pi * (R * R - r * r) * H
    if fw > 0.0 and ft > 0.0:
        v += 2.0 * math.pi * (R * R - (R - fw) * (R - fw)) * ft
        v -= 2.0 * math.pi * (R * R - r * r) * ft
    return v


def shell_mid_radius(spec):
    """Mid-surface radius (mm) -- the radius the SHELL model is built on.

    The CAD solid has an outer radius ``dia/2``; the shell has no thickness, so
    it lives on the mid-surface one half-wall inboard.  Every shell quantity
    (area, load, perimeter) is derived from this one function.
    """
    s = spec or {}
    return (float(s.get("dia", 1000.0)) / 2.0
            - float(s.get("skin_thick", 2.5)) / 2.0)


def shell_top_area(spec):
    """Cross-section area (mm^2) that carries the axial load.

    ``2*pi*R_mid*t`` and ``pi*(R^2 - r^2)`` are algebraically IDENTICAL -- the
    ``t^2/4`` terms cancel exactly:

        2*pi*(R - t/2)*t = 2*pi*R*t - pi*t^2
        pi*(R^2 - (R-t)^2) = pi*(2*R*t - t^2) = 2*pi*R*t - pi*t^2

    So the force the shell model must reproduce and the force implied by the CAD
    solid are the same number, not two approximations that happen to agree. That
    identity is what lets the L1 check and the geometric cross-check be written
    independently.
    """
    return 2.0 * math.pi * shell_mid_radius(spec) * float((spec or {}).get("skin_thick", 2.5))


def shell_default_spec():
    """The 3a reference part: 1 m tube, 2.5 mm skin, optional end flanges.

    ``flange_w = 0`` builds the bare tube -- the case with an EXACT analytic
    answer under axial compression (sigma = p, u = p*H/E, no bending anywhere),
    which is what a new geometry should be proved on before flanges are added.

    Aluminium by default: the part this family was specified for is an aluminium
    shell, and a 2.5 mm steel tube at the same stress would need a different
    buckling story that this family does not tell.
    """
    return {"task_type": SHELL_CYL, "dia": 1000.0, "height": 500.0,
            "skin_thick": 2.5, "flange_w": 0.0, "flange_thick": 0.0,
            "sigma": 1.0, "seed_part": 20.0,
            "material": {"name": "aluminum",
                         "E": MATERIAL_PRESETS["aluminum"]["E"],
                         "nu": MATERIAL_PRESETS["aluminum"]["nu"],
                         "rho": MATERIAL_PRESETS["aluminum"]["rho"]}}


def _validate_plate(spec):
    """plate_hole range/consistency check (mm / MPa)."""
    errs = []
    reported = set()
    for field in PLATE_FIELDS:
        if field not in spec:
            errs.append("缺少参数：%s" % label(field))
            continue
        lo, hi = PLATE_LIMITS[field]
        v = spec[field]
        unit = "MPa" if field == "sigma" else "mm"
        if not (lo <= v <= hi):
            errs.append(_range_err(field, v, lo, hi, unit))
            reported.add(field)
    # geometry consistency: the hole must sit strictly inside the plate
    if all(f in spec for f in ("hole_dia", "plate_len", "plate_wid")):
        r = spec["hole_dia"] / 2.0
        # A non-positive diameter is already reported by the range check above;
        # repeating it as a geometry error would just make the sentence longer.
        if r <= 0.0 and "hole_dia" not in reported:
            errs.append("孔径必须是正数（当前 %s mm）" % _fmt_plain(spec["hole_dia"]))
        elif r >= spec["plate_len"] / 2.0 or r >= spec["plate_wid"] / 2.0:
            errs.append("孔径 %s mm 的孔放不进 %s x %s mm 的板里（孔壁会切掉边界）"
                        % (_fmt_plain(spec["hole_dia"]), _fmt_plain(spec["plate_len"]),
                           _fmt_plain(spec["plate_wid"])))
    # the arc seed must not be coarser than the global seed (it would be a no-op)
    if spec.get("seed_arc", 0) > spec.get("seed_part", 0):
        errs.append("孔边种子 %s mm 比全局种子 %s mm 还粗，孔边加密会失效"
                    % (_fmt_plain(spec["seed_arc"]), _fmt_plain(spec["seed_part"])))
    m = spec.get("material") or {}
    for field in ("E", "nu", "rho"):
        if field not in m:
            errs.append("缺少材料参数：%s" % label(field))
    for field, table, unit in (("E", "E", "Pa"), ("nu", "nu", ""), ("rho", "rho", "kg/m3")):
        if field in m:
            lo, hi = LIMITS[table]
            if not (lo <= m[field] <= hi):
                errs.append(_range_err(field, m[field], lo, hi, unit))
    errs.extend(_validate_step_file(spec))
    return errs


def _validate_shell(spec):
    """shell_cyl range/consistency check (mm / MPa)."""
    errs = []
    reported = set()
    for field in SHELL_FIELDS:
        if field not in spec:
            errs.append("缺少参数：%s" % label(field))
            continue
        lo, hi = SHELL_LIMITS[field]
        v = spec[field]
        unit = "MPa" if field == "sigma" else "mm"
        if not (lo <= v <= hi):
            errs.append(_range_err(field, v, lo, hi, unit))
            reported.add(field)
    # geometry consistency: the wall must leave a real bore
    R = spec.get("dia", 0.0) / 2.0
    t = spec.get("skin_thick", 0.0)
    if t > 0.0 and "dia" in spec and "skin_thick" in spec and "skin_thick" not in reported:
        if t >= R:
            errs.append("壁厚 %s mm 不小于半径 %s mm，筒没有内孔"
                        % (_fmt_plain(t), _fmt_plain(R)))
    # a flange is two numbers or none: half a flange is a modelling decision
    # nobody asked for
    fw = spec.get("flange_w", 0.0) or 0.0
    ft = spec.get("flange_thick", 0.0) or 0.0
    if (fw > 0.0) != (ft > 0.0):
        errs.append("翻边要同时给宽度和厚度（当前 宽 %s / 厚 %s mm）："
                    "只给一个，另一次该是 0 还是默认值没有答案"
                    % (_fmt_plain(fw), _fmt_plain(ft)))
    elif fw > 0.0:
        # Knife 17 refuses flanges OUTRIGHT rather than routing them to the solid
        # route.  The CAD stage can already build them (knife 15), but the shell
        # model is a mid-surface: at a flange the surface turns a corner and has
        # to be split into two segments sharing an edge, and that joint is not
        # built.  A shell model that silently ignores the flange would be a
        # 1 m tube with a 50 mm collar left out of the analysis -- every gate
        # passes, the answer is for a different part.
        errs.append("翻边暂不支持（宽 %s / 厚 %s mm）：壳模型是筒壁中面，"
                    "翻边处中面要拐弯并拆成两段共用一条边，这个接缝还没做；"
                    "把 flange_w 与 flange_thick 置 0 可跑不带翻边的筒"
                    % (_fmt_plain(fw), _fmt_plain(ft)))
    # thickness sanity against the diameter: thin_ratio is what decides the
    # element family, and geometry_report owns that judgement -- this is only the
    # "obviously wrong" end of it
    if t > 0.0 and R > 0.0 and t > 0.25 * R:
        errs.append("壁厚 %s mm 超过半径的 1/4（%s mm）：这已经是有内孔的厚壁件，"
                    "不是薄壁筒，本族不适用"
                    % (_fmt_plain(t), _fmt_plain(0.25 * R)))
    m = spec.get("material") or {}
    for field in ("E", "nu", "rho"):
        if field not in m:
            errs.append("缺少材料参数：%s" % label(field))
    for field, table, unit in (("E", "E", "Pa"), ("nu", "nu", ""), ("rho", "rho", "kg/m3")):
        if field in m:
            lo, hi = LIMITS[table]
            if not (lo <= m[field] <= hi):
                errs.append(_range_err(field, m[field], lo, hi, unit))
    errs.extend(_validate_step_file(spec))
    return errs


def _validate_step_file(spec):
    """Check the pipeline-supplied STEP path (knife 14).

    Three failures worth separating, because they send someone to three
    different places: not a string (a bug in whatever filled it), wrong suffix
    (Abaqus' PartFromGeometryFile picks the reader by extension), missing file
    (the CAD stage said rc 0 but the file is not there -- or a resumed run is
    pointing at a run directory that got cleaned).
    """
    errs = []
    if "step_file" not in spec:
        return errs                  # absent = script the geometry, the old path
    sf = spec.get("step_file")
    if not isinstance(sf, str) or not sf.strip():
        errs.append("step_file 必须是路径字符串（当前 %r）" % (sf,))
        return errs
    if not sf.lower().endswith((".step", ".stp")):
        errs.append("step_file 必须是 .step/.stp 文件：%s" % sf)
        return errs
    if not Path(sf).is_file():
        errs.append("step_file 指向的文件不存在：%s" % sf)
    return errs


def _calibration_for(nu):
    for key, val in CALIBRATION.items():
        if abs(nu - key) <= CALIBRATION_NU_TOL:
            return val
    return None


def _calibration_for_plate(spec):
    return PLATE_CALIBRATION.get(plate_signature(spec))


def derive(spec):
    """Derived playbook quantities (see module docstring)."""
    validator = validator_of(spec)
    if validator == "plate":
        return _derive_plate(spec)
    if validator == "shell":
        return _derive_shell(spec)
    return _derive_cube(spec)


def _derive_cube(spec):
    edge = spec["edge"]
    p = spec["pressure"]
    m = spec["material"]
    nedge = 4                       # seed = edge/4 keeps this constant
    cal = _calibration_for(m["nu"])
    exact = cal is not None
    if exact:
        expect_mises = cal["mises_factor"] * (p / 1.0e7)
        expect_u = cal["u_factor"] * (p / 1.0e7) * edge * (2.1e11 / m["E"])
    else:
        expect_mises = None
        expect_u = None
    return {
        "seed": edge / float(nedge),
        "nedge": nedge,
        "nelem": nedge ** 3,
        "expect_mises": expect_mises,
        "expect_u": expect_u,
        "expect_kt": None,
        "expect_u3": None,
        "tol": None,
        "provenance": (_cube_provenance(cal, p, edge, m["E"]) if exact else None),
        "criteria_exact": exact,
        "units": "SI (m, N, Pa)",
    }


def _cube_provenance(cal, pressure, edge, young):
    """The calibration provenance block, with the anchor scaled to THIS spec.

    ``CALIBRATION`` is a module-level table: its ``provenance`` dict is shared by
    every spec that hits the same nu.  Handing that dict out and then writing a
    per-spec ``expected_value`` into it would make the anchor depend on which
    spec was derived last -- a value that changes with call order is worse than a
    wrong constant, because it is right in tests and wrong in a batch.  Hence the
    deepcopy, and hence the formula living in DATA (``third_party.formula``):
    p*L/E is dimensional, so a 2 m cube at 5 MPa must be judged against its own
    answer, not against the 1 m cube's.
    """
    prov = copy.deepcopy(cal.get("provenance") or {})
    tp = prov.get("third_party") or {}
    if tp.get("formula") == "p*L/E":
        anchor = pressure * edge / young
        tp["expected_value"] = anchor
        tp["reference"] = ("uniaxial compression: |u3| = p*L/E = %g*%g/%g = %.10g m"
                           % (pressure, edge, young, anchor))
        prov["third_party"] = tp
    return prov


def _plate_anchor_for(spec):
    """``plate_anchor`` with a malformed spec degrading instead of raising.

    A partial spec (a test fixture, a legacy checkpoint) must lose the anchor,
    not kill the run: the criteria path already treats a data gap as "degrade",
    and the anchor path has to behave the same way.
    """
    try:
        return plate_anchor(spec)
    except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        return {"ok": False, "r": None, "band": float(PLATE_CURVE["band"]),
                "kind": "literature", "curve": PLATE_CURVE["id"],
                "reasons": ["plate geometry cannot be anchored: %s" % (exc,)]}


def _plate_provenance(cal, anchor):
    """Provenance for THIS geometry, with the anchor recomputed from the curve.

    Two rules, both learned the hard way:

    * the value handed to L3 is always the curve's own number.  The
      ``expected_value`` stored in ``PLATE_CALIBRATION`` is the historical record
      of what was registered at d/W = 0.1; keeping it as the live anchor would
      put the same number in two places, and a later edit could move one of
      them.  A test asserts the curve reproduces the registered 3.0234922222 at
      r = 0.1 -- that equality is what proves the substitution changed nothing
      at the calibrated point.
    * a geometry with no baseline still gets the ANCHOR's provenance.  The
      criteria must not borrow it (L3 would then be judging our own number), but
      L3 must not be denied it just because we never measured this size.  That
      conflation is exactly what made "change the hole size" mean "stop
      verifying" before knife 11.
    """
    if not (anchor or {}).get("ok"):
        return copy.deepcopy(cal.get("provenance")) if cal else None
    prov = copy.deepcopy((cal or {}).get("provenance") or {})
    tp = dict(prov.get("third_party") or {})
    tp.setdefault("kind", "literature")
    tp.setdefault("target_metric", "KT_gross")
    tp.setdefault("formula", PLATE_CURVE["formula"])
    tp.setdefault("sources", list(PLATE_CURVE["sources"]))
    tp.setdefault("caveat", PLATE_CURVE["caveat"])
    tp["pending"] = False
    tp["expected_value"] = anchor["kt_gross"]
    tp["band"] = float(anchor["band"])
    tp["inputs"] = {"d_over_w": anchor["r"],
                    "t_over_w": anchor.get("t_over_w"),
                    "thickness": anchor.get("thickness")}
    tp["reference"] = anchor["reference"]
    # Knife 13: at the reference thickness nothing is added here and L3 keeps
    # comparing exactly what it compared before.  Off the reference thickness the
    # anchor carries OUR measured correction, so the honest label is "reproduces
    # this pipeline's own 3D offset", not "agrees with a third party".
    _applied = float(anchor.get("applied_correction") or 0.0)
    if _applied:
        _th = anchor.get("thickness") or {}
        tp["inhouse_correction"] = {
            "applied": _applied,
            "station": _th.get("station"),
            "run": _th.get("run"),
            "why": ("锚点 = Howland x (1 + 本机厚度修正)。修正是本管线自己测的，"
                    "所以这一级检验的是复现性（这个厚度是否与标定厚度一致），"
                    "不是与第三方解逐位独立；参考厚度上修正为 0，那里仍是纯 Howland。"),
        }
        tp["caveat"] = (str(tp.get("caveat") or "")
                        + "  本厚度的锚点含本机实测修正（%+.3f%%），"
                          "检验的是复现性，不是与第三方解逐位独立。"
                          % (100.0 * _applied))
        if _th.get("measured_source"):
            # The site was measured on one reading of the study; comparing the
            # other reading would be a 2.5% mismatch that has nothing to do with
            # the geometry.  Record which one the anchor is quoted against.
            tp["expected_source"] = _th["measured_source"]
    prov["third_party"] = tp
    if not prov.get("kind"):
        prov["kind"] = "external_curve"
        prov["source"] = "Howland (1930) curve -- see third_party"
        prov["claim"] = ("no in-house baseline at this size: the criteria stay "
                         "completion-only and correctness rests on the external "
                         "anchor alone")
    return prov


def _derive_plate(spec):
    """Plate mesh plan, plus Kt / U3 criteria when a calibration exists.

    Knife 3.6 -- UNIT RESPONSE.  A calibration entry stores two numbers measured
    at ``(sigma_ref, e_ref, nu_ref)``.  A request at another load or another
    stiffness is judged against the SCALED reference, not the raw one:

        KT_gross  dimensionless, and for a linear elastic body under traction
                  loading the whole stress field is independent of sigma and E
                  ->  no scaling
        U3_MIN    linear statics: u = (sigma/E) * L * f(nu, geometry)
                  ->  u3_ref * (sigma/sigma_ref) * (e_ref/E)

    nu is deliberately NOT scaled.  For a thin plate the out-of-plane
    contraction is close to ``-nu*(sx+sy)*t/(2E)``, so u3 depends on nu as well,
    but the coefficient has never been measured on THIS model, and inventing one
    is the failure mode this repo forbids.  A nu outside the entry degrades to
    completion-only instead -- the same rule the cube already applies to an
    uncalibrated nu.

    The scaling is recorded in ``scaled_by`` and travels into the frozen task
    card and ``result_summary.json``, so a reader can always tell "3.0e-4 was
    expected because 11 MPa is 1.1x the reference" from "3.0e-4 was hardcoded".
    """
    cal = _calibration_for_plate(spec)
    anchor = _plate_anchor_for(spec)
    mat = spec.get("material") or {}
    nu = mat.get("nu")
    reason = None
    degraded_kind = None
    scaled_by = None
    if cal is None:
        exact = False
        degraded_kind = "no_baseline"
        reason = ("本尺寸没有本机基线（d/W=%g）：判据降级为「只判跑完」，"
                  "不拿别的尺寸的 KT 来比" % anchor["r"])
    elif (cal.get("sigma_ref") is None or cal.get("e_ref") is None
          or cal.get("nu_ref") is None):
        # A hand-written / legacy entry may carry the two numbers without the
        # state they were measured in.  Without that state there is no honest
        # way to move them to another load, so the criteria degrade instead of
        # raising -- a KeyError here would kill a whole run over a data gap.
        exact = False
        degraded_kind = "no_reference_state"
        reason = ("这条标定记录没有参考态（sigma_ref/e_ref/nu_ref），"
                  "换载荷或换刚度就无从缩放——判据降级，不猜")
    elif nu is not None and abs(float(nu) - float(cal["nu_ref"])) > CALIBRATION_NU_TOL:
        exact = False
        degraded_kind = "material_nu"
        reason = ("nu=%g 没有标定过（记录是 nu=%g）：KT 几乎不随 nu 变，"
                  "但 U3 会变，而那个系数从来没测过——判据降级，不猜系数"
                  % (float(nu), float(cal["nu_ref"])))
    else:
        exact = True
    if exact:
        s_ratio = float(spec["sigma"]) / float(cal["sigma_ref"])
        e_ratio = float(cal["e_ref"]) / float(mat["E"])
        expect_kt = cal["kt_gross"]
        expect_u3 = cal["u3_min"] * s_ratio * e_ratio
        tol = cal.get("tol", 0.01)
        scaled_by = {
            "sigma_ratio": s_ratio,
            "e_ratio": e_ratio,
            "product": s_ratio * e_ratio,
            "applied_to": ["expect_u3"],
            "not_applied_to": ["expect_kt"],
            "rule": ("KT_gross is dimensionless and the stress field under "
                     "traction loading is independent of sigma and E; U3_MIN "
                     "scales as (sigma/sigma_ref)*(e_ref/E)"),
            "reference_state": {"sigma_ref": cal["sigma_ref"],
                                "e_ref": cal["e_ref"], "nu_ref": cal["nu_ref"]},
        }
    else:
        expect_kt = None
        expect_u3 = None
        tol = None
    return {
        "seed": spec["seed_part"],
        "seed_arc": spec["seed_arc"],
        "nedge": None,              # no structured NxNxN topology here
        "nelem": None,              # the gate checks the count it actually gets
        "expect_mises": None,
        "expect_u": None,
        "expect_kt": expect_kt,
        "expect_u3": expect_u3,
        "tol": tol,
        "provenance": _plate_provenance(cal, anchor),
        "criteria_exact": exact,
        "criteria_reason": reason,
        # Knife 11: WHY the criteria degraded, as a token rather than a sentence.
        # "no baseline at this size" and "this material was never calibrated" are
        # different problems with different fixes, and L3 is allowed to stand on
        # the anchor in the first case only when the anchor applies.
        "criteria_degraded_kind": degraded_kind,
        "anchor": anchor,
        "anchor_applies": bool(anchor.get("ok")),
        "scaled_by": scaled_by,
        "units": "mm / N / MPa",
        "signature": plate_signature(spec),
    }


def _derive_shell(spec):
    """shell_cyl mesh plan plus the three ANALYTIC anchors.

    No calibration table.  A calibration stores a number this machine measured;
    here the reference is a closed-form solution that holds for any tube with a
    free radial edge, so it needs no per-signature entry -- but it also cannot be
    "reproduced better next time", which is why it carries a 5e-3 band rather
    than the plate's 1e-2.

    The three anchors, and why all three:

        u3     = -p*H/E        the whole point: axial stiffness
        Mises  = p             proves the load reached the section as stress,
                               not as a bending or shear artefact
        sumRF3 = p*A           proves equilibrium with the number that the CAD
                               solid implies (A is algebraically the same as
                               pi*(R^2-r^2) -- see shell_top_area)

    Any one alone is passable by a wrong model: a model 10% too stiff in E and
    10% too short would still satisfy u3.  Together they pin load, material and
    boundary at once, and they are cheap -- this is one linear solve, one
    increment.

    Flanges break the 1D solution (the collar carries load on a different lever
    arm, so sigma is no longer uniform), therefore ``criteria_exact`` is False
    and the reason says so instead of comparing against a number that does not
    describe the part.  Validate refuses flanges for now anyway; keeping the
    branch here means lifting that refusal later cannot silently produce a PASS
    against the bare-tube answer.
    """
    s = spec or {}
    R = float(s.get("dia", 1000.0)) / 2.0
    t = float(s.get("skin_thick", 2.5))
    H = float(s.get("height", 500.0))
    p = float(s.get("sigma", 1.0))
    m = s.get("material") or {}
    e_pa = float(m.get("E") or MATERIAL_PRESETS["aluminum"]["E"])
    fw = float(s.get("flange_w", 0.0) or 0.0)
    ft = float(s.get("flange_thick", 0.0) or 0.0)

    r_mid = shell_mid_radius(s)
    area = shell_top_area(s)              # mm^2
    force = p * area                      # N  (MPa * mm^2 = N, 1 MPa = 1 N/mm^2)
    e_mpa = e_pa / 1.0e6
    u_ref = -p * H / e_mpa                # mm, negative = compression

    has_flange = fw > 0.0 and ft > 0.0
    if has_flange:
        exact = False
        degraded_kind = "flange_no_anchor"
        reason = ("带翻边的筒没有 1D 解（翻边在另一个力臂上承力，sigma 不再均匀）："
                  "三个解析锚点只对裸筒成立，判据降级为「只判跑完」")
    else:
        exact = True
        degraded_kind = None
        reason = None

    provenance = {
        "kind": "analytical",
        "source": "uniform uniaxial compression of a circular tube, 3D exact",
        "claim": ("holds pointwise for the bare tube: u3=p*H/E, Mises=p, "
                  "sumRF3=p*A; proves correctness of load, material and boundary "
                  "together, not just reproducibility"),
        "third_party": {
            "kind": "analytical",
            "target_metric": "U3_MIN_mm",
            "reference": "uniaxial compression: u3 = -p*H/E",
            "formula": "p*H/E",
            "expected_value": u_ref,
            "band": SHELL_ANCHOR_BAND,
            "caveat": ("the reference is the exact 3D solution, so the only "
                       "residual is geometric: the meshed mid-surface perimeter "
                       "is a polygon, shorter than the circle by 6.7e-5 at seed "
                       "20, which shows up in u3 and Mises alike.  It says "
                       "nothing about a flange, a bend, or a wall thick enough "
                       "for through-thickness shear to matter"),
        },
    }

    return {
        "seed": float(s.get("seed_part", 20.0)),
        "nedge": None,               # no structured NxNxN topology
        "nelem": None,               # the mesh gate checks what it actually gets
        "expect_mises": p if exact else None,
        "expect_u": u_ref if exact else None,
        "expect_kt": None,
        "expect_u3": u_ref if exact else None,
        "tol": SHELL_ANCHOR_BAND if exact else None,
        "provenance": provenance if exact else None,
        "criteria_exact": exact,
        "criteria_reason": reason,
        "criteria_degraded_kind": degraded_kind,
        "anchor": {"applies": exact, "kind": "analytical",
                   "band": SHELL_ANCHOR_BAND, "reference": "p*H/E"},
        "anchor_applies": exact,
        "scaled_by": None,           # an analytic formula needs no scaling table
        # Shell-specific, consumed by the card, the L1 block and the chunk filler.
        "r_mid_mm": r_mid,
        "wall_mm": t,
        "height_mm": H,
        "area_mm2": area,
        "force_n": force,
        "u_ref_mm": u_ref,
        "mises_ref_mpa": p,
        "expect_rf3": force if exact else None,
        "units": "mm / N / MPa",
        "signature": shell_signature(s),
    }


def shell_signature(spec):
    """Human/registry key for a shell spec: geometry + seed."""
    s = spec or {}
    return "D%gx%g_t%g_f%gx%g_s%g" % (
        float(s.get("dia", 1000.0)), float(s.get("height", 500.0)),
        float(s.get("skin_thick", 2.5)),
        float(s.get("flange_w", 0.0) or 0.0), float(s.get("flange_thick", 0.0) or 0.0),
        float(s.get("seed_part", 20.0)))


# --------------------------------------------------------------------------
# prompt variables + rendering
# --------------------------------------------------------------------------
def prompt_vars(spec, derived=None):
    """{{PLACEHOLDER}} -> rendered string map for system_prompt.md."""
    d = derived or derive(spec)
    m = spec["material"]
    edge = spec["edge"]
    p = spec["pressure"]
    em = d["expect_mises"]
    eu = d["expect_u"]
    return {
        "EDGE":         _fmt_plain(edge),
        "EDGE_SHORT":   _fmt_short(edge),
        "EDGE_HALF":    _fmt_plain(edge / 2.0),
        "SHEET":        _fmt_plain(edge * 4.0),
        "MAT_NAME":     m["name"],
        "E_TABLE":      _fmt_e(m["E"], 9, plain=True),
        "E_SHORT":      _fmt_e(m["E"], 9, plain=False),
        "NU":           _fmt_plain(m["nu"]),
        "RHO":          _fmt_plain(m["rho"]),
        "RHO_SHORT":    _fmt_short(m["rho"]),
        "P_MAG":        _fmt_e(p, 6, plain=True),
        "P_DESC":       _fmt_e(p, 6, plain=False),
        "P_MPA":        _fmt_short(p / 1.0e6),
        "SEED":         _fmt_plain(d["seed"]),
        "NEDGE":        str(d["nedge"]),
        "NELEM":        str(d["nelem"]),
        "EXPECT_MISES": _fmt_sci(em, 7) if em is not None else "n/a",
        "EXPECT_U":     _fmt_sci(eu, 5) if eu is not None else "n/a",
        # Knife 7: the tool list is generated from agent/capabilities.json, so the
        # prompt can never offer a tool that does not exist (or hide a blocked one).
        "TOOL_TABLE":    CAP.loop_tool_lines(),
        "TOOL_FORBIDDEN": "\n".join(CAP.loop_forbidden_lines()),
    }


def render_prompt(run_dir, spec=None, derived=None):
    """Read system_prompt.md and substitute RUN_DIR + spec variables.

    Only the cube package renders the playbook template.  Any other task type
    short-circuits to its own package prompt: the cube playbook is a scripted
    recipe full of cube-specific instructions, so rendering it for a plate
    would be worse than useless.

    Raises RuntimeError if any {{PLACEHOLDER}} is left over (a template
    typo must fail loudly, not reach the model)."""
    spec = spec or default_spec()
    if validator_of(spec) != "cube":
        return _package_prompt(run_dir, spec, derived or derive(spec))
    d = derived or derive(spec)
    text = PROMPT_FILE.read_text(encoding="utf-8")
    variables = {"RUN_DIR": Path(run_dir).as_posix()}
    variables.update(prompt_vars(spec, d))
    for key, value in variables.items():
        text = text.replace("{{%s}}" % key, value)
    if "{{" in text:
        import re
        left = sorted(set(re.findall(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}", text)))
        raise RuntimeError("unresolved placeholders in system_prompt.md: %s" % ", ".join(left))
    return text


def _package_prompt(run_dir, spec, d):
    """Non-cube prompt text (knife 3: the plate_hole_hex package).

    Deliberately short: the workflow engine drives this package through the
    scripted chunks in agent/workflow.py, so the model is only asked for the
    spec extraction / diagnosis rulings, never for the recipe itself.
    """
    lines = [
        "TASK PACKAGE: %s (workflow-driven; the recipe is scripted)" % spec["task_type"],
        "UNITS: %s" % d.get("units"),
        "RUN DIR: %s" % Path(run_dir).as_posix(),
        "",
    ]
    if spec.get("task_type") == PLATE:
        m = spec["material"]
        lines += [
            "Geometry : quarter-symmetry plate %s x %s x %s mm, central hole "
            "diameter %s mm" % (_fmt_plain(spec["plate_len"]), _fmt_plain(spec["plate_wid"]),
                                _fmt_plain(spec["thick"]), _fmt_plain(spec["hole_dia"])),
            "Material : %s (E=%s Pa, nu=%s, rho=%s kg/m3)"
            % (m["name"], _fmt_e(m["E"], 9, plain=True), _fmt_plain(m["nu"]),
               _fmt_plain(m["rho"])),
            "Load     : far-field tension %s MPa on the END face"
            % _fmt_plain(spec["sigma"]),
            "Mesh     : all-hex C3D20R, SWEEP + ADVANCING_FRONT, seed %s mm "
            "(hole arc %s mm)" % (_fmt_plain(spec["seed_part"]),
                                  _fmt_plain(spec["seed_arc"])),
            "Symmetry : u1=0 on SYM_X, u2=0 on SYM_Y, u3=0 at the far corner",
        ]
    lines += [
        "",
        "Call no tool until the workflow asks you to; the station script owns "
        "the sequence.",
    ]
    return "\n".join(lines) + "\n"


def prompt_baseline_text(run_dir=None):
    """Golden default render, re-anchored to `run_dir` when one is given.

    system_prompt.default.md is a pre-rendered golden (GOLDEN_RUN_DIR). The
    template has no literal run-dir string, so swapping the golden run dir
    for the caller's reproduces exactly what render_prompt(run_dir) emits.
    """
    text = PROMPT_BASELINE.read_text(encoding="utf-8")
    if run_dir is not None:
        anchor = Path(run_dir).as_posix()
        if anchor != GOLDEN_RUN_DIR:
            text = text.replace(GOLDEN_RUN_DIR, anchor)
    return text


# --------------------------------------------------------------------------
# banner + CLI helpers
# --------------------------------------------------------------------------
def banner(spec, derived=None):
    """One-line human summary for the console / web notice."""
    d = derived or derive(spec)
    validator = validator_of(spec)
    if validator == "plate":
        return _banner_plate(spec, d)
    if validator == "shell":
        return _banner_shell(spec, d)
    m = spec["material"]
    parts = [
        "[spec] %s" % spec["task_type"],
        "edge=%s m" % _fmt_plain(spec["edge"]),
        "p=%s Pa" % _fmt_e(spec["pressure"], 6, plain=True),
        "%s(E=%s, nu=%s, rho=%s)" % (m["name"], _fmt_e(m["E"], 9, plain=True),
                                     _fmt_plain(m["nu"]), _fmt_plain(m["rho"])),
        "mesh %dx%dx%d=%d" % (d["nedge"], d["nedge"], d["nedge"], d["nelem"]),
    ]
    if d["criteria_exact"]:
        parts.append("expect MISES=%s Pa, U=%s m"
                     % (_fmt_sci(d["expect_mises"], 7), _fmt_sci(d["expect_u"], 5)))
        parts.append("criteria=exact")
    else:
        parts.append("criteria=degraded (no calibration for nu=%s)" % _fmt_plain(m["nu"]))
    return " | ".join(parts)


def _banner_plate(spec, d):
    m = spec["material"]
    parts = [
        "[spec] %s (units mm/N/MPa)" % spec["task_type"],
        "plate %sx%sx%s mm" % (_fmt_plain(spec["plate_len"]),
                               _fmt_plain(spec["plate_wid"]),
                               _fmt_plain(spec["thick"])),
        "hole d=%s mm" % _fmt_plain(spec["hole_dia"]),
        "sigma=%s MPa" % _fmt_plain(spec["sigma"]),
        "%s(E=%s, nu=%s)" % (m["name"], _fmt_e(m["E"], 9, plain=True), _fmt_plain(m["nu"])),
        "mesh all-hex C3D20R seed %s / arc %s mm" % (_fmt_plain(spec["seed_part"]),
                                                    _fmt_plain(spec["seed_arc"])),
    ]
    if d["criteria_exact"]:
        parts.append("expect KT=%s, U3_MIN=%s mm"
                     % (_fmt_sci(d["expect_kt"], 7), _fmt_sci(d["expect_u3"], 5)))
        # Knife 3.6: say when the expectation was moved to this request.
        # Silently showing a scaled number as if it were the stored one is how
        # a reader ends up unable to tell "1.1x" from "hardcoded".
        _prod = float((d.get("scaled_by") or {}).get("product") or 1.0)
        if abs(_prod - 1.0) > 1e-12:
            parts.append("scaled x%s from the reference state (KT unscaled)"
                         % _fmt_plain(_prod))
        parts.append("criteria=exact (%s)" % d.get("signature"))
    else:
        # The reason matters: "no calibration for this signature" and "nu was
        # never calibrated here" are different problems with different fixes.
        parts.append("criteria=degraded (%s)"
                     % (d.get("criteria_reason")
                        or "no calibration for %s" % d.get("signature")))
    return " | ".join(parts)


def _banner_shell(spec, d):
    m = spec["material"]
    fw = float(spec.get("flange_w") or 0.0)
    ft = float(spec.get("flange_thick") or 0.0)
    parts = [
        "[spec] %s (units mm/N/MPa)" % spec["task_type"],
        "tube D%s x H%s x t%s mm" % (_fmt_plain(spec["dia"]),
                                     _fmt_plain(spec["height"]),
                                     _fmt_plain(spec["skin_thick"])),
        ("flange %s x %s mm" % (_fmt_plain(fw), _fmt_plain(ft))) if fw and ft
        else "no flange",
        "sigma=%s MPa" % _fmt_plain(spec["sigma"]),
        "%s(E=%s, nu=%s)" % (m["name"], _fmt_e(m["E"], 9, plain=True), _fmt_plain(m["nu"])),
        "shell S4R on R_mid=%s mm, seed %s mm"
        % (_fmt_plain(d.get("r_mid_mm") or 0.0), _fmt_plain(spec["seed_part"])),
        "A=%s mm2, F=%s N" % (_fmt_plain(d.get("area_mm2") or 0.0),
                              _fmt_sci(d.get("force_n") or 0.0, 6)),
    ]
    if d["criteria_exact"]:
        parts.append("expect u3=%s mm, Mises=%s MPa"
                     % (_fmt_sci(d["expect_u3"], 6), _fmt_plain(d["expect_mises"])))
        parts.append("criteria=exact (analytic, band %g)" % (d["tol"] or 0.0))
    else:
        parts.append("criteria=degraded (%s)"
                     % (d.get("criteria_reason") or "no analytic anchor"))
    return " | ".join(parts)


def is_default_request(task_text):
    """True when the request is the historical default task (skip extraction).

    Anything else goes through LLM extraction so that a *different* analysis
    is either run correctly or refused -- never silently replaced by the
    default (the phase-3 "10m -> 1m" failure mode)."""
    if task_text is None:
        return True
    t = " ".join(str(task_text).split()).strip().lower()
    return t in ("", "算个 1m 立方体静力", "算1m立方体静力", "算个1m立方体静力")


def load_spec_arg(value):
    """CLI --spec VALUE: inline JSON or a path to a .json file -> spec."""
    path = Path(value)
    if path.is_file():
        raw = json.loads(path.read_text(encoding="utf-8"))
    else:
        raw = json.loads(value)
    spec, warns = normalize(raw)
    errs = validate(spec)
    if errs:
        raise ValueError("; ".join(errs))
    return spec, warns
