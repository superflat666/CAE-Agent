#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline alignment check for the capability registry.

The registry (``agent/capabilities.json``) is the single source; everything else
is a derivative.  This script proves the derivatives still agree, WITHOUT
touching Abaqus.  Exit 0 = aligned, 1 = drift (each drifted item is printed).

What it cross-checks
    registry internals      roles, blocked reasons, prefer targets, labels
    policy JSON             blocked_tools / roles / per_tool / idempotent / param_rules
    code constants          guardrails, harness.DEFAULT_POLICY, task_spec limits+labels
    prompt (loop engine)    system_prompt.default.md == fresh render; tool list matches
    prompt (router)         every family field and every refusal example is present
    refusal wording         every family label appears in the "cannot do" sentence
    documents               SKILL.md generated blocks are up to date
    --live (optional)       the MCP server source defines exactly the registered
                            MCP tools (no more, no fewer)

Usage
    python scripts/capability_check.py
    python scripts/capability_check.py --live
    python scripts/capability_check.py --quiet
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "agent"
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(AGENT))
sys.path.insert(0, str(SCRIPTS))

import capabilities as CAP  # noqa: E402

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    return bool(condition)


def _same(a, b):
    return sorted(a or []) == sorted(b or [])


# --------------------------------------------------------------------------
# 1. registry internals
# --------------------------------------------------------------------------
def check_registry():
    tools = CAP.tools()
    check("registry: has tools", len(tools) > 0, len(tools))
    check("registry: has task families", len(CAP.families()) > 0, list(CAP.families()))

    for name, entry in tools.items():
        missing = [k for k in ("kind", "summary", "roles", "timeout_s", "returns")
                   if k not in entry]
        check("registry: tool %s declares kind/summary/roles/timeout/returns" % name,
              not missing, missing)
        check("registry: tool %s has a valid kind" % name,
              entry.get("kind") in ("mcp", "local"), entry.get("kind"))
        bad_roles = [r for r in entry.get("roles") or []
                     if r not in ("preprocess", "solve", "post")]
        check("registry: tool %s lists only known roles" % name, not bad_roles, bad_roles)
        if entry.get("blocked"):
            check("registry: blocked tool %s has no role" % name,
                  not (entry.get("roles") or []), entry.get("roles"))
            check("registry: blocked tool %s states why" % name,
                  bool(entry.get("blocked_reason")), entry.get("blocked_reason"))
        prefer = entry.get("prefer")
        if prefer:
            check("registry: %s prefers a real, usable tool (%s)" % (name, prefer),
                  CAP.has_tool(prefer) and not CAP.tool(prefer).get("blocked"), prefer)
        if not entry.get("loop_denied"):
            hint = entry.get("loop_hint") or ""
            check("registry: offered tool %s has a hint naming it" % name,
                  name in hint, hint[:80])

    named = CAP.loop_named_forbidden()
    not_denied = [n for n in named if not CAP.tool(n).get("loop_denied")]
    check("registry: every named-forbidden tool is actually unlisted",
          not not_denied, not_denied)
    blocked_in_loop = [n for n, e in tools.items() if e.get("blocked") and not e.get("loop_denied")]
    check("registry: a blocked tool is also unlisted for the loop engine",
          not blocked_in_loop, blocked_in_loop)

    labels = CAP.field_labels()
    limit_keys = set()
    # Every spec family, read from the registry.  This loop used to be
    # ("cube", "plate"), so when shell_cyl was added its limits were never
    # checked for a Chinese label at all -- the test passed by not looking.
    for fam in CAP.spec_families():
        limit_keys |= set(CAP.limits(fam))
    unlabeled = sorted(limit_keys - set(labels))
    check("registry: every spec limit has a Chinese label", not unlabeled, unlabeled)
    for fam_key, fam in CAP.families().items():
        keys = ("label", "one_line", "engines", "can", "out_of_scope", "fields")
        missing = [k for k in keys if k not in fam]
        check("registry: family %s declares %s" % (fam_key, "/".join(keys)), not missing, missing)
        bad = [e for e in fam.get("engines") or [] if e not in ("loop", "workflow")]
        check("registry: family %s engines are loop/workflow" % fam_key, not bad, bad)
        lvl = fam.get("target_level")
        check("registry: family %s target_level in 0..4" % fam_key,
              isinstance(lvl, int) and 0 <= lvl <= 4, lvl)
        unlabeled = [f["name"] for f in fam.get("fields", []) if f["name"] not in labels]
        check("registry: family %s fields all have labels" % fam_key, not unlabeled, unlabeled)

    rule = CAP.param_rule("mesh_seed")
    seeds = []
    for fam in CAP.spec_families():
        for key in ("seed_part", "seed_arc"):
            lim = CAP.limits(fam).get(key)
            if lim:
                seeds.append((fam, key, lim[1]))
    too_tight = [item for item in seeds if rule and item[2] > rule["max"]]
    check("registry: mesh_seed rule is not tighter than any seed limit",
          not too_tight, too_tight)


# --------------------------------------------------------------------------
# 2. policy JSON + code constants
# --------------------------------------------------------------------------
def check_policy_json():
    path = AGENT / "harness_policy.json"
    pol = json.loads(path.read_text(encoding="utf-8"))
    check("policy: blocked_tools == registry",
          _same(pol.get("blocked_tools"), CAP.blocked_tools()),
          (pol.get("blocked_tools"), CAP.blocked_tools()))
    gen_roles = CAP.harness_roles()
    for role in ("full", "preprocess", "solve", "post"):
        have = ((pol.get("roles") or {}).get(role) or {}).get("allowed_tools")
        want = gen_roles[role]["allowed_tools"]
        check("policy: role %s tool list == registry" % role, _same(have, want), (have, want))
        have_sub = ((pol.get("roles") or {}).get(role) or {}).get("allow_job_submit")
        check("policy: role %s allow_job_submit unchanged" % role,
              have_sub == gen_roles[role]["allow_job_submit"], (have_sub, gen_roles[role]["allow_job_submit"]))
    have_t = dict((k, float(v)) for k, v in ((pol.get("timeouts") or {}).get("per_tool") or {}).items())
    check("policy: per_tool timeouts == registry", have_t == CAP.timeouts(), have_t)
    check("policy: idempotent_tools == registry",
          _same((pol.get("retry") or {}).get("idempotent_tools"), CAP.idempotent_tools()),
          ((pol.get("retry") or {}).get("idempotent_tools"), CAP.idempotent_tools()))
    check("policy: param_rules == registry",
          (pol.get("param_rules") or {}) == CAP.param_rules(),
          (pol.get("param_rules"), CAP.param_rules()))
    cap = float((pol.get("timeouts") or {}).get("cap") or 0)
    over = [n for n, t in CAP.timeouts().items() if t > cap]
    check("policy: no tool timeout exceeds the 45 s cap", not over, over)

    # The claim level a family advertises is stated twice: once for humans in
    # capabilities.json, once for the ladder in workflow_policy.json.  Knife 7
    # moved the cube's policy copy from 3 to 2 and the registry kept saying 3 --
    # nothing noticed, because nothing compared them.  One fact, one check.
    wpol = json.loads((AGENT / "workflow_policy.json").read_text(encoding="utf-8"))
    for fam_key, fam in CAP.families().items():
        entry = (wpol.get("tasks") or {}).get(fam_key) or {}
        want = (entry.get("verification") or {}).get("target_level")
        check("policy: family %s target_level == workflow policy" % fam_key,
              fam.get("target_level") == want,
              (fam.get("target_level"), want))
        # The number a run quotes and the number L2 judges must be the SAME
        # quantity, or the ladder compares two things and calls it one claim.
        # Knife 10 changed mesh_study.primary first and only noticed the split
        # while wiring the report; this makes the next attempt fail loudly.
        metrics = entry.get("metrics") or {}
        primary_key = (metrics.get("primary") or {}).get("key")
        study_key = (entry.get("mesh_study") or {}).get("primary")
        if study_key:
            check("policy: family %s judged metric == quoted metric" % fam_key,
                  primary_key == study_key, (primary_key, study_key))


def check_code_constants():
    import guardrails as G
    import harness as H
    import task_spec as TS

    check("code: guardrails.BLOCKED_TOOLS == registry",
          G.BLOCKED_TOOLS == set(CAP.blocked_tools()), G.BLOCKED_TOOLS)
    check("code: guardrails.TIMEOUT_TABLE == registry",
          G.TIMEOUT_TABLE == CAP.timeouts(), G.TIMEOUT_TABLE)
    gen = H.DEFAULT_POLICY
    check("code: harness.DEFAULT_POLICY blocked_tools == registry",
          _same(gen.get("blocked_tools"), CAP.blocked_tools()), gen.get("blocked_tools"))
    for role in ("preprocess", "solve", "post"):
        check("code: harness.DEFAULT_POLICY role %s == registry" % role,
              _same((gen.get("roles") or {}).get(role, {}).get("allowed_tools"),
                    (CAP.harness_roles().get(role) or {}).get("allowed_tools")))
    check("code: harness.DEFAULT_POLICY per_tool == registry",
          dict((k, float(v)) for k, v in (gen.get("timeouts") or {}).get("per_tool", {}).items())
          == CAP.timeouts())
    check("code: task_spec.LIMITS == registry cube limits",
          TS.LIMITS == CAP.limits("cube"), (TS.LIMITS, CAP.limits("cube")))
    check("code: task_spec.PLATE_LIMITS == registry plate limits",
          TS.PLATE_LIMITS == CAP.limits("plate"), (TS.PLATE_LIMITS, CAP.limits("plate")))
    check("code: task_spec.FIELD_LABEL == registry labels",
          TS.FIELD_LABEL == CAP.field_labels(), TS.FIELD_LABEL)
    # Knife 11: the d/W curve is a claim about WHERE an external anchor exists.
    # capabilities.json is what the router and the docs read; task_spec is what
    # the ladder actually compares against.  If they drift, the product either
    # advertises a size it cannot verify or hides one it can -- and both are
    # silent, because every individual file stays self-consistent.
    _anchor = ((CAP.families().get("plate_hole") or {}).get("anchor") or {})
    _curve = TS.PLATE_CURVE
    check("code: plate anchor curve id == task_spec.PLATE_CURVE",
          _anchor.get("curve") == _curve["id"], (_anchor.get("curve"), _curve["id"]))
    check("code: plate anchor d/W range == task_spec.PLATE_CURVE",
          _anchor.get("d_over_w") == [_curve["r_min"], _curve["r_max"]],
          (_anchor.get("d_over_w"), [_curve["r_min"], _curve["r_max"]]))
    check("code: plate anchor band == the fit's own accuracy",
          _anchor.get("band") == _curve["band"], (_anchor.get("band"), _curve["band"]))
    # Knife 13 replaced the single t/W value with a table of measured sites.  Two
    # checks instead of one, because they fail differently: a drifted station LIST
    # means the registry advertises a thickness the ladder will refuse, while a
    # drifted MODE means the two files disagree about how the table is read.
    _th = _curve["thickness"]
    _ath = _anchor.get("thickness") or {}
    _sites = lambda src: [{"t_over_w": s["t_over_w"], "excess": s["excess"]}
                          for s in (src or [])]
    check("code: plate anchor thickness stations == task_spec.PLATE_CURVE",
          _sites(_ath.get("stations")) == _sites(_th.get("stations")),
          (_sites(_ath.get("stations")), _sites(_th.get("stations"))))
    check("code: plate anchor thickness rule == task_spec.PLATE_CURVE",
          _ath.get("mode") == _th.get("mode")
          and _ath.get("window_rel") == _th.get("window_rel")
          and _ath.get("reference_tol") == _th.get("reference_tol")
          and _ath.get("interp_resid_max") == _th.get("interp_resid_max")
          and _anchor.get("edge_margin") == _curve["edge_margin"],
          (_ath.get("mode"), _th.get("mode")))
    # This one reads the curve ALONE -- it does not compare two files, because two
    # files that are wrong the same way would pass that.  It catches the one way
    # this table can lie: claiming interpolation while the data does not support
    # it.  The pre-registered line is in PLATE_CURVE; nothing else may move it.
    _st = sorted((_th.get("stations") or []), key=lambda s: float(s["t_over_w"]))
    _inc = all(float(a["t_over_w"]) < float(b["t_over_w"])
               for a, b in zip(_st, _st[1:]))
    _resid = _th.get("fit_resid")
    check("curve: interpolation is claimed only when the pre-registered residual passes",
          _inc and (_th.get("mode") != "interp"
                    or (len(_st) >= 3 and _resid is not None
                        and float(_resid) <= float(_th.get("interp_resid_max") or 0.0))),
          (_th.get("mode"), len(_st), _resid, _th.get("interp_resid_max")))
    check("code: the registry admits the anchor is literature, not our own number",
          _anchor.get("kind") == "literature", _anchor.get("kind"))
    # ... and the human-readable claim next to it must describe the SAME
    # condition.  Knife 11 replaced "L/W >= 1.5" with the measured grip distance
    # and updated the anchor block, but the `can` line kept advertising the old
    # rule -- and nothing failed, because both files were self-consistent.  A
    # capability table that promises the wrong acceptance condition is worse than
    # no table: the router sends work here on the strength of that sentence.
    _can = " ".join((CAP.families().get("plate_hole") or {}).get("can") or [])
    _one = str(_anchor.get("one_line") or "")
    check("docs: the plate 'can' line no longer advertises the retired L/W rule",
          "L/W" not in _can, _can)
    check("docs: the plate 'can' line and the anchor block name the same condition",
          ("%.2f 倍板宽" % _curve["edge_margin"]) in _can
          and ("%.2f 倍板宽" % _curve["edge_margin"]) in _one,
          (_can, _one))


# --------------------------------------------------------------------------
# 3. prompts and wording
# --------------------------------------------------------------------------
def check_prompts():
    import task_spec as TS
    import cae_agent as CA

    rendered = TS.render_prompt(TS.GOLDEN_RUN_DIR, TS.default_spec())
    golden = TS.PROMPT_BASELINE.read_text(encoding="utf-8")
    check("prompt: system_prompt.default.md matches a fresh render",
          rendered == golden,
          "run scripts/gen_capability_docs.py --golden if the template change was intended")

    missing = [n for n, e in CAP.tools().items() if not e.get("loop_denied") and n not in rendered]
    check("prompt: every offered tool appears in the loop prompt", not missing, missing)
    leaked = [n for n, e in CAP.tools().items()
              if e.get("loop_denied") and not e.get("blocked")
              and ("`%s`" % n) in rendered.split("# KERNEL RULES")[0].split("NEVER call")[0]]
    check("prompt: no unlisted tool is offered as usable", not leaked, leaked)
    for name in CAP.tools():
        if CAP.tool(name).get("blocked"):
            check("prompt: blocked tool %s is forbidden by name" % name,
                  ("NEVER call `%s`" % name) in rendered)
    check("prompt: waitForCompletion is still forbidden", "NEVER use `waitForCompletion`" in rendered)

    text = CA.EXTRACT_SYSTEM_PROMPT
    check("prompt: router prompt has no unfilled block", "__FAMILIES__" not in text and "__OUT_OF_SCOPE__" not in text)
    missing = [f["name"] for fam in CAP.families().values() for f in fam.get("fields", [])
               if f["name"] not in text]
    check("prompt: router prompt lists every registered field", not missing, missing)
    missing = [x for x in CAP.out_of_scope_examples() if x not in text]
    check("prompt: router prompt lists every refusal example", not missing, missing)
    missing = [k for k in CAP.families() if k not in text]
    check("prompt: router prompt names every task family", not missing, missing)

    reply = CA.DEFAULT_REPLY
    check("wording: every refusal kind has text",
          all(reply.get(k) for k in ("unsupported", "chat", "invalid")), sorted(reply))
    missing = [v["label"] for v in CAP.families().values() if v["label"] not in reply.get("unsupported", "")]
    check("wording: the 'cannot do' sentence names every family", not missing, missing)


# --------------------------------------------------------------------------
# 4. documents
# --------------------------------------------------------------------------
def check_docs():
    import gen_capability_docs as GEN

    path = GEN.SKILL_MD
    check("docs: skill document exists", path.is_file(), str(path))
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    for name in GEN.BLOCKS:
        begin, end = GEN._markers(name)
        check("docs: %s has the %s block" % (path.name, name),
              begin in text and end in text)
    fresh = GEN.render_skill(text)
    check("docs: skill generated blocks are up to date", fresh == text,
          "run scripts/gen_capability_docs.py")
    check("docs: the skill no longer claims holes are out of scope",
          "孔、圆角" not in text and "孔 → 待扩展" not in text)


# --------------------------------------------------------------------------
# 5. per-family consistency (knife 17)
# --------------------------------------------------------------------------
#: Two shared chunks take values that do not exist until a run is under way:
#: `repair_step` gets the repair's increment controls, `verify_quality` gets the
#: criterion thresholds the sampler computed.  Rendering them with a
#: representative value is the only way to check them offline.  A THIRD chunk
#: that grows such a token fails the render check with "unresolved @@TOKEN@@",
#: which is the correct outcome: a human then adds one line here and says which
#: station publishes it.
STATION_EXTRA = {
    "repair_step": {"INITIAL_INC": "0.01", "MIN_INC": "1e-08",
                    "STABILIZE": "False", "STAB_MAG": "0.0002"},
    "verify_quality": {"CRIT_SPEC": "{}"},
}


def check_families():
    """One pass per task family, aimed at the ways a NEW family goes quietly wrong.

    A family is not a config entry.  It is a promise that six readers agree: the
    registry (limits + labels), the spec layer (normalize/validate/derive), the
    card the human approves, the L1 algebra, the calibration gate, and the kernel
    chunks.  The failure mode of a half-added family is never an exception -- it
    is a run that completes, passes its criteria, and reports the CUBE's numbers
    (or the cube's card with ``edge = 0 m``).  So every assertion below names the
    silent wrong turn it prevents, and the message says where to fix it.
    """
    import tempfile

    import state as st
    import task_spec as TS
    import workflow as WF

    policy = WF.load_policy()
    hpol = json.loads((AGENT / "harness_policy.json").read_text(encoding="utf-8"))
    allowed_names = set(hpol.get("task_names") or [])
    labels = CAP.field_labels()
    limited = set()
    for fam in CAP.spec_families():
        limited |= set(CAP.limits(fam))
    tmp = tempfile.mkdtemp(prefix="capfam_")

    class _Bus(object):
        def emit(self, *a, **k):
            pass

    forces = {}
    for tt in TS.TASK_TYPES:
        spec = TS.default_spec_for(tt)
        rep = "family %s" % tt

        # -- 1. registry: limits and labels exist for every patchable field ---
        # A field with no limits is a field normalize() accepts and the router
        # cannot range-check; it stays a free-text number.
        want = [f for f in TS.patchable_fields(tt) if f != "material"]
        no_lim = [f for f in want if f not in limited]
        no_lab = [f for f in want if f not in labels]
        check("%s: every patchable field has limits and a Chinese label" % rep,
              not no_lim and not no_lab,
              "no limits: %s; no label: %s (add to capabilities.json "
              "spec_limits/field_labels)" % (no_lim, no_lab))

        # -- 2. the default spec is a valid request ---------------------------
        try:
            norm, _warns = TS.normalize(spec)
            errs = TS.validate(norm)
            d = TS.derive(norm)
            ok2 = not errs
        except Exception as exc:                      # noqa: BLE001 - reported
            ok2, errs, d, norm = False, ["%s: %s" % (type(exc).__name__, exc)], {}, {}
        check("%s: the default spec survives normalize -> validate -> derive" % rep,
              ok2, errs)

        # -- 3. derive() publishes what build_card reads ----------------------
        # build_card does d.get(...) for each of these, so a missing key is not
        # an error -- it is a None that reaches N9 as "dev not computable".  The
        # anchor pair is deliberately NOT in this list: a family with no external
        # solution legitimately omits it, and the card then says applies=False.
        need = ("expect_mises", "expect_u", "expect_kt", "expect_u3",
                "criteria_exact", "tol")
        miss = [k for k in need if k not in d]
        check("%s: derive() publishes every key build_card reads" % rep,
              not miss, "+ %s; add it to task_spec._derive_*" % (miss,))
        if d.get("anchor_applies"):
            # The other half of the same contract: claiming an anchor and not
            # carrying it means N9 compares against None and calls it a miss.
            # Two legitimate shapes: a tabulated anchor carries kt_gross, an
            # analytic one carries the formula it is (shell: 'p*H/E').
            anc = d.get("anchor")
            check("%s: anchor_applies=True comes with the anchor itself" % rep,
                  isinstance(anc, dict)
                  and (anc.get("kt_gross") is not None or bool(anc.get("reference"))),
                  anc)

        # -- 4. exact criteria come with numbers ------------------------------
        # TWO, not four: the primary differs by family (cube Mises+U, plate
        # KT+U3, shell Mises+U3), but every `exact` package must be able to fill
        # a primary AND a secondary, or _dev() has nothing to divide by.
        if d.get("criteria_exact"):
            nums = [k for k in ("expect_mises", "expect_u", "expect_kt", "expect_u3")
                    if d.get(k) is not None]
            check("%s: exact criteria carry non-None expectations" % rep,
                  len(nums) >= 2,
                  "%d of them (%s): criteria_exact=True with nothing to compare "
                  "writes the correct result as DEVIATION(dev not computable); "
                  "fill task_spec._derive_*" % (len(nums), nums))

        # -- 5. the banner and the card describe THIS geometry ----------------
        # A family with no branch falls through to the cube text: "[spec] <tt> |
        # edge=..." on the banner (KeyError, because the spec has no `edge`) and
        # "geometry : cube, edge = 0 m" on the card (no error at all).  The cube
        # itself is the control: its own words must still be there.
        card = None
        try:
            card = WF.build_card(norm, "capability_check", policy)
        except Exception:                             # noqa: BLE001 - reported by 5
            card = None
        try:
            ban = TS.banner(norm, d)
            card_txt = "\n".join(WF.card_lines(card)) if card else ""
            if tt == TS.CAMEL:
                ok5 = ("edge=" in ban) and ("geometry  : cube" in card_txt)
            else:
                ok5 = bool(card) and ("edge=" not in ban) and ("cube" not in card_txt.lower())
            detail = [ban[:120], card_txt[:160]]
        except Exception as exc:                      # noqa: BLE001 - reported
            ok5, detail = False, "%s: %s" % (type(exc).__name__, exc)
        check("%s: banner and card describe its own geometry" % rep, ok5, detail)

        # -- 6. L1 algebra is non-zero and not the cube's fallback ------------
        f = WF._l1_force(tt, norm)
        u = WF._l1_ref_disp(tt, norm)
        sgn = WF._l1_load_sign(tt)
        forces[tt] = f
        cube_fallback = WF._l1_force(TS.CAMEL, norm)
        ok6 = f > 0.0 and u > 0.0 and sgn in (-1.0, 1.0)
        if tt != TS.CAMEL:
            # If the new family had no branch, _l1_force returns exactly what the
            # cube branch computes from these params (both 1e7 here) -> L1 then
            # asks the reaction to cancel a load nobody applied, and passes.
            ok6 = ok6 and f != cube_fallback
        check("%s: L1 has a positive load, a positive reference disp and a sign" % rep,
              ok6, "force=%r disp=%r sign=%r cube_fallback=%r" % (f, u, sgn, cube_fallback))

        # -- 7. the calibrated recipe clears the calibration gate -------------
        wf = st.new_state("cap_%s" % tt, "capability_check", tmp)
        wf["task_card"] = card
        ctx = WF._Ctx({"run_dir": tmp}, None, None, _Bus(), wf, None, policy, None)
        try:
            cal_ok, cal_why = WF._calibration_state(ctx)
        except Exception as exc:                      # noqa: BLE001 - reported
            cal_ok, cal_why = False, ["%s: %s" % (type(exc).__name__, exc)]
        check("%s: its own preset clears the calibration gate" % rep,
              cal_ok, "PASS(no-calibration) on an unrepaired run means the preset "
                      "is not flagged or calibration_shape rejects this family: %s"
                      % (cal_why,))

        # -- 8. family_of -> entry_for resolves -------------------------------
        fam = WF.family_of(norm)
        bad8 = []
        if fam not in ("hex", "tet", "shell"):
            bad8.append("family_of returned %r" % (fam,))
        try:
            WF.entry_for(norm, policy)
        except Exception as exc:                      # noqa: BLE001 - reported
            bad8.append("parametric: %s: %s" % (type(exc).__name__, exc))
        stepped = dict(norm)
        stepped["step_file"] = "capability_check/placeholder.step"
        try:
            WF.entry_for(stepped, policy)
        except KeyError as exc:
            # Documented refusal, and it must READ like one: N3 raises this when a
            # package is handed a solid but declares no block for that family.
            if "declares no" not in str(exc):
                bad8.append("step_file variant raised a bare KeyError: %s" % (exc,))
        except Exception as exc:                      # noqa: BLE001 - reported
            bad8.append("step_file variant: %s: %s" % (type(exc).__name__, exc))
        check("%s: family_of -> entry_for resolves (parametric, and step_file "
              "either resolves or refuses with a sentence)" % rep, not bad8, bad8)

        # -- 9/10. every kernel chunk renders, and renders as pure ASCII ------
        # _Ctx.code() raises on a leftover @@TOKEN@@ and on the first non-ASCII
        # character, so one loop covers both.  The non-ASCII one is the expensive
        # one: a single Chinese character in a comment takes the whole bridge
        # down and the client sees "socket closed" with no mention of the chunk.
        chunks = sorted(k for k in WF.CODE
                        if "." not in k or k.startswith(ctx.package + "."))
        bad9 = []
        rendered = 0
        for key in chunks:
            if key.endswith(".import_step"):
                continue                    # needs a step_file; rendered below
            try:
                ctx.code(key, extra=STATION_EXTRA.get(key))
                rendered += 1
            except Exception as exc:                  # noqa: BLE001 - reported
                bad9.append("%s: %s" % (key, exc))
        check("%s: all %d kernel chunks render with the default spec (ASCII too)"
              % (rep, rendered), not bad9, bad9)

        # The import chunk only ever runs on a CAD request, so it gets one.
        if (ctx.package + ".import_step") in WF.CODE:
            wf_imp = st.new_state("cap_imp_%s" % tt, "capability_check", tmp)
            wf_imp["task_card"] = WF.build_card(stepped, "capability_check", policy)
            ctx_imp = WF._Ctx({"run_dir": tmp}, None, None, _Bus(), wf_imp, None,
                              policy, None)
            try:
                txt = ctx_imp.code("import_step")
                ok_imp, why_imp = bool(txt), ""
            except Exception as exc:                  # noqa: BLE001 - reported
                ok_imp, why_imp = False, "%s: %s" % (type(exc).__name__, exc)
            check("%s: the import_step chunk renders for a CAD request" % rep,
                  ok_imp, why_imp)

        # -- 11. the metric the report prints is the key the extractor writes -
        primary = ((policy["tasks"][tt].get("metrics") or {}).get("primary") or {}).get("key")
        try:
            ext = ctx.code("extract")
        except Exception:                             # noqa: BLE001 - reported by 9
            ext = ""
        check("%s: metrics.primary.key (%s) is spelled literally in the extract chunk"
              % (rep, primary), bool(primary) and primary in ext,
              "the run extracts fine and then N9 fails with 'no numbers'")

        # -- 12. the harness guardrail whitelists every name ------------------
        # MODEL and JOB only: `task_names` is what the guardrail accepts as a
        # target for `del mdb.models[...]` / a job create-and-clean, and the part
        # and instance names never reach that call.  Checking all four keys would
        # demand whitelist entries for names the guardrail never sees.
        names = (WF.entry_for(norm, policy).get("names") or {})
        guarded = [str(names.get(k)) for k in ("model", "job") if names.get(k)]
        missing_names = sorted(set(guarded) - allowed_names)
        check("%s: its model and job names are whitelisted in harness_policy.task_names"
              % rep, not missing_names,
              "%s -> unguarded model delete -> rc 5 rejected, looks like "
              "'the model cannot be deleted'" % (missing_names,))

        # -- 13. a single-level package declares WHY --------------------------
        levels = ((WF.entry_for(norm, policy).get("verification") or {}).get("levels") or {})
        l2 = levels.get("L2") or {}
        if l2 and l2.get("enabled") is False:
            waive = str(l2.get("waiver") or "").strip()
            single = ((levels.get("L3") or {}).get("measured_source") or "")
            check("%s: the waived L2 carries its reason and L3 says single_level" % rep,
                  bool(waive) and single == "single_level",
                  "waiver=%r measured_source=%r -> the chain stops at L2 with no "
                  "explanation, or L3 silently compares nothing" % (waive[:60], single))

    # -- 14. the geometry health check is visible on the page ----------------
    # Backend emits these; a missing case in app.js means the verdict (thin-wall
    # ratio, element estimate, link-only) never leaves the jsonl.
    emitted = set()
    for name in ("cad_stage.py", "cae_agent.py"):
        src = (AGENT / name).read_text(encoding="utf-8", errors="replace")
        emitted |= set(re.findall(r'"(cad\.[a-z]+)"', src))
    js = (ROOT / "webui" / "static" / "app.js").read_text(encoding="utf-8", errors="replace")
    no_case = sorted(e for e in emitted if e not in js)
    check("web: every cad.* event the backend emits has a case in app.js",
          not no_case, "+ %s (add to applyEvent)" % (no_case,))


# --------------------------------------------------------------------------
# 5c. readiness: a declared family must be runnable, and the two must not drift
# --------------------------------------------------------------------------
def check_readiness():
    """Every declared family is runnable end to end -- checked, not promised.

    ``capabilities.json`` is a claim; ``assess.py`` recomputes it from the six
    places a run actually needs (recipe, primitives, limits, policy, chunks,
    criteria).  This group is the join between the two, and it exists because
    the claim drifted twice in this project: the global refusal list kept
    refusing a shell for two knives after the shell family shipped, and the
    cube was still offered as a normal family while running on the engine that
    is not reproducible.

    Consequences, both deliberate:
      * a family nobody can run must NOT be declared -- that is what the
        ``frustum`` recipe entry is for while it is still being built;
      * a family may be ``loop`` (runs, not reproducible) but it must be
        *reported* as such, so a reviewer reading --capabilities is never told
        "ready" about a run that may come out different next time.
    """
    import assess as ASM
    import recipes as RCP
    import workflow as WF

    policy = WF.load_policy()
    rows = {row["recipe"]: row for row in RCP.capability_rows()}

    for tt in CAP.families():
        one = ASM.assess(tt, policy)
        check("readiness %s: it is not merely declared -- it can be run" % tt,
              one["verdict"] in ("ready", "loop"),
              "verdict=%s missing=%s (declare a family only once the stage it "
              "lacks exists; check `cae_agent --capabilities`)"
              % (one["verdict"], one["missing"]))
        # The recipe it routes to must be a verified one.  An unverified recipe
        # is a shape whose primitives never ran on this install: it would build
        # a part, or silently build nothing (FeatureRevolve2), and the geometry
        # gate would then compare a real volume against zero.
        rid = one["recipe"]
        check("readiness %s: its recipe's primitives are all measured" % tt,
              rid is None or (rows.get(rid) or {}).get("verified") is True,
              "%r -> %r" % (rid, (rows.get(rid) or {}).get("unverified")))

    # -- the claim and the computation must agree on the SHAPE of the answer --
    ready = ASM.can_do()
    check("readiness: can_do() is exactly the families that are ready",
          set(ready) == {o["task_type"] for o in ASM.matrix(policy)
                         if o["verdict"] == "ready"},
          ready)
    # -- and the router prompt must not describe a library different from the
    #    one that runs: every recipe listed in the prompt block is a real key.
    import cae_agent as CA
    text = CA.EXTRACT_SYSTEM_PROMPT
    listed = set(re.findall(r"- `([a-z_]+)` \(", text))
    check("readiness: the router prompt lists recipes that exist",
          listed and listed <= set(RCP.recipes()), sorted(listed - set(RCP.recipes())))
    missing = sorted(set(r for r in RCP.recipes()
                         if (RCP.recipes()[r].get("serves") or [])) - listed)
    check("readiness: no recipe that serves a family is missing from the prompt",
          not missing, "+ %s" % (missing,))


# --------------------------------------------------------------------------
# 5b. optional live cross-check (still offline: reads the server source)
# --------------------------------------------------------------------------
def _server_path():
    """The Abaqus MCP server source, from the same resolution the agent uses.

    Was the literal path to one developer's Desktop; --live then reported "not
    found" on every other machine, which reads like a code failure.
    """
    env = os.environ.get("CAE_AGENT_MCP_SERVER_PY")
    if env and Path(env).is_file():
        return Path(env)
    try:
        import sys as _sys
        _sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent"))
        import cae_agent as _A
        cand = Path(_A.DEFAULTS["server_py"])
        return cand if cand.is_file() else None
    except Exception:                       # noqa: BLE001
        return None


def check_live():
    src = _server_path()
    if src is None:
        check("live: MCP server source found", False, "set the path in _server_path()")
        return
    text = src.read_text(encoding="utf-8", errors="replace")
    declared = re.findall(r"@mcp\.tool\(\)\s*\n\s*async def (\w+)\(", text)
    registered = [n for n, e in CAP.tools().items() if e.get("kind") == "mcp"]
    check("live: server tool count == registry MCP tool count",
          len(declared) == len(registered), (len(declared), len(registered)))
    check("live: server tools == registered MCP tools",
          _same(declared, registered), (sorted(declared), sorted(registered)))
    extra = [n for n in registered if n not in declared]
    check("live: no registered MCP tool is missing on the server", not extra, extra)


# --------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="capability registry alignment check")
    ap.add_argument("--live", action="store_true", help="also compare with the MCP server source")
    ap.add_argument("--quiet", action="store_true", help="only print failures and the summary")
    args = ap.parse_args(argv)

    for fn in (check_registry, check_policy_json, check_code_constants, check_prompts,
               check_docs, check_families, check_readiness):
        fn()
    if args.live:
        check_live()

    failed = [(n, d) for n, ok, d in RESULTS if not ok]
    if not args.quiet:
        for name, ok, _ in RESULTS:
            if ok:
                print("ok   %s" % name)
    for name, detail in failed:
        print("FAIL %s  <- %s" % (name, detail))
    print("")
    print("CAPABILITY_CHECK: %d passed, %d failed%s"
          % (len(RESULTS) - len(failed), len(failed), "" if not args.live else " (live)"))
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
