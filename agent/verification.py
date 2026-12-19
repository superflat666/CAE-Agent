# -*- coding: utf-8 -*-
"""Verification ladder L0..L4 for the workflow engine (knife 3.5).

Why this module exists
----------------------
A run whose ``.sta`` says COMPLETED proves the solver finished, not that the
numbers are right.  Every task package therefore declares how far its claim is
backed, and every run records which level it actually reached.  The report
headline must say "L2 / target L4" instead of a bare "PASS".

Levels
------
L0  finished          ``.sta`` completed, no solver error/abort
L1  physically sound  reaction resultant balances the applied load, plus
                      direction and unit-magnitude self-checks
L2  mesh converged    two-mesh relative difference within tolerance, evidenced
                      by an offline convergence study (never re-run per job)
L3  third-party ref   an INDEPENDENT anchor APPLIES to this geometry
                      (``third_party.kind`` = analytical/literature) AND the
                      measured number lands in ``third_party.expected_value
                      +/- band``.  A self-calibration only proves
                      reproducibility -- never correctness.  Since knife 11 the
                      anchor is enough: not having measured this size before
                      (``criteria_exact`` = False) no longer switches L3 off,
                      because agreeing with somebody else's solution does not
                      require a baseline of our own.
L4  two channels      the bypass reader (``abq2020.bat python``) reproduces the
                      in-kernel extract values

Status vocabulary (per level)
-----------------------------
``achieved | failed | unavailable | waived | not_attempted``

* ``level_achieved`` is the highest level reached by an *unbroken* chain from
  L0.  A failed/unavailable/not_attempted level stops the chain there, even if
  a higher level happened to pass (e.g. L3 is a self-calibration but L4's
  cross-check is clean).  That is the honest number for a report headline.
* ``levels_passed`` lists every achieved level regardless of the chain;
  ``chain_gaps`` lists every level that is neither achieved nor waived.
* ``waived`` means "this level does not apply to this task" (a 64-element
  verification model has no production mesh family to converge) and does not
  break the chain, but it never counts as achieved either.
"""

from __future__ import annotations

LEVELS = ("L0", "L1", "L2", "L3", "L4")
LABELS = {"L0": "完成", "L1": "平衡", "L2": "收敛", "L3": "参考", "L4": "双通道"}
STATUSES = ("achieved", "failed", "unavailable", "waived", "not_attempted")
MARKS = {"achieved": "OK", "failed": "FAIL", "unavailable": "-",
         "waived": "n/a", "not_attempted": "."}


def entry(status, **detail):
    """One level's result.  Unknown statuses are a programming error."""
    if status not in STATUSES:
        raise ValueError("unknown verification status %r" % (status,))
    out = {"status": status}
    for key in detail:
        if detail[key] is not None:
            out[key] = detail[key]
    return out


def summarize(levels, target_level=None):
    """Fold per-level results into the report-facing summary.

    ``levels`` is ``{"L0": {...}, ...}``; missing levels become
    ``not_attempted`` so the chain semantics stay total (no silent holes).
    """
    norm = {}
    for name in LEVELS:
        row = (levels or {}).get(name)
        norm[name] = dict(row) if isinstance(row, dict) and row.get("status") else entry("not_attempted")
    achieved = []
    level_achieved = None
    broken_at = None
    for name in LEVELS:
        st = norm[name].get("status")
        if st == "achieved":
            achieved.append(name)
            if broken_at is None:
                level_achieved = name
            continue
        if st == "waived":
            continue
        if broken_at is None:
            broken_at = name
    gaps = [n for n in LEVELS if norm[n].get("status") not in ("achieved", "waived")]
    return {"target_level": target_level, "level_achieved": level_achieved,
            "levels_passed": achieved, "chain_gaps": gaps,
            "chain_broken_at": broken_at, "levels": norm}


#: Study verdicts that withdraw an in-band L3 claim (knife 15).  NOT_ENOUGH was
#: knife 10's whole set; HARD_FAIL joined it because "it agrees with the anchor
#: today" cannot stand in for an error bar that grows with every refinement.
#: SUSPECT is deliberately absent: the values moved in a measurable range there,
#: so the anchor is the only falsifier we have, and deleting it would remove the
#: one piece of evidence that can settle the doubt.
MESH_VOID_VERDICTS = ("NOT_ENOUGH", "HARD_FAIL")


def l3_status(criteria_exact, provenance, requires, deviation_ok, measured=None,
              degraded_reason=None, calibration_void=None,
              measured_source=None, mesh_void=False, anchor_applies=None,
              mesh_step=None):
    """L3 = an independent anchor exists AND the measured number lands in it.

    Two different facts live in a provenance block and must not be conflated:

    ``provenance.kind``
        where the *criteria reference value* came from.  ``self_calibration``
        means "measured by this pipeline once" -- a reproducibility baseline
        that proves nothing about correctness.
    ``provenance.third_party.kind``
        where the *independent anchor* came from (``analytical`` /
        ``literature``).  This is what L3 judges.

    Knife 3.6 split them.  Knife 3.5 read only the first, so the ONLY way to
    light up L3 was to relabel a self-calibration as "literature" -- i.e. to
    lie in a field.  Now the criteria may stay honestly self-calibrated while
    L3 is earned by agreeing with somebody else's number: the anchor must carry
    ``expected_value`` + ``band``, and the run's value for
    ``third_party.target_metric`` must land inside them.

    ``requires`` is the whitelist for the ANCHOR kind, not the criteria kind.
    A missing anchor or a missing measurement is ``unavailable`` (not enough
    evidence to judge), never ``achieved``.  Out of band is a HARD failure: if
    the anchor is trusted enough to be called third-party, disagreeing with it
    means the number is wrong -- which is what ``rc=6`` exists for.

    ``anchor_applies`` (knife 11) says whether an independent solution
    describes THIS geometry.  It replaced ``criteria_exact`` as the gate, because
    "we never measured this size" and "nobody can say what this size should do"
    are different situations: the first only means there is no regression
    baseline, and refusing the anchor there made every hole size but the
    calibrated one unverifiable.  ``criteria_exact`` now decides only whether the
    ``deviation_ok`` comparison exists at all.  Callers that omit it keep the old
    behaviour, so replayed checkpoints do not change meaning.

    ``calibration_void`` names the reason the reference does not apply to the
    mesh that ran (a repair moved the recipe off the calibrated one).  It is
    checked BEFORE ``deviation_ok`` because the two facts are different:
    ``deviation_ok`` says "the numbers were compared and agreed", and that
    comparison is meaningless when the mesh is not the one the reference was
    measured on.  Knife 4 met the failure mode that proves the ordering matters:
    a repaired run whose numbers were 5.5e-08 from the reference reported

        L3 failed (hard), reason="deviation exceeds tol"

    -- a false accusation produced purely by the caller passing a display label
    instead of the comparison verdict.  ``unavailable`` is the honest answer: it
    caps the claim without claiming anything went wrong.

    ``mesh_void`` is the STUDY VERDICT (knife 15; it used to be a bool that only
    meant NOT_ENOUGH -- ``True`` still means that, so old callers keep their
    meaning).  Which verdicts withdraw an in-band claim is decided here, next to
    L2_VERDICT, because it is the same question asked from the other end: L2 says
    what the three levels did, L3 says whether that lets the number be quoted.
    """
    prov = provenance or {}
    tp = prov.get("third_party") or {}
    # Legacy entries carry only provenance.kind; they get judged on it and then
    # hit the "no anchor" branch below, which caps the level without failing it.
    kind = str((tp.get("kind") or prov.get("kind") or "")).strip().lower()
    # Knife 11 -- TWO facts, two gates.  ``criteria_exact`` says "this pipeline
    # has measured this size before", i.e. there is a baseline to regress
    # against.  ``anchor_applies`` says "an independent solution describes this
    # size".  They were one gate until knife 11, which made every hole size but
    # the calibrated one unverifiable: the run had no baseline, so L3 refused to
    # look at an anchor it could have checked -- even though agreeing with
    # Howland does not require us to have measured the same plate ourselves.
    #
    # The anchor is now the gate, and the baseline only decides whether the
    # ``deviation_ok`` comparison exists at all (below).  A caller that does not
    # pass ``anchor_applies`` keeps the old behaviour exactly, so no checkpoint
    # replay changes meaning.
    if anchor_applies is None:
        anchor_applies = bool(criteria_exact)
    if not anchor_applies:
        return entry("unavailable",
                     reason=degraded_reason or "no external anchor for this geometry")
    if calibration_void:
        return entry("unavailable",
                     reason="reference not applicable: %s" % (calibration_void,))
    if kind not in tuple(requires or ()):
        return entry("failed",
                     reason="no third-party anchor (anchor kind=%s)" % (kind or "unknown"))
    # ``deviation_ok`` is the criteria verdict.  With no baseline it was never
    # evaluated, and an unevaluated check must not be read as a failed one --
    # that is the ''deviation_ok=False means not-judged'' trap knife 10 wrote
    # down.  The anchor comparison below is a different measurement.
    if criteria_exact and not deviation_ok:
        return entry("failed", hard=True, reason="deviation exceeds tol")
    anchor, band = tp.get("expected_value"), tp.get("band")
    metric = tp.get("target_metric")
    if anchor is None or band is None:
        return entry("unavailable",
                     reason="anchor kind=%s has no expected_value/band, so there "
                            "is nothing to compare against" % kind)
    if measured is None:
        return entry("unavailable",
                     reason="run reports no value for third_party.target_metric=%s"
                            % (metric,))
    rel = abs(float(measured) - float(anchor)) / abs(float(anchor))
    inside = rel <= float(band)
    note = ("%s %.7g vs %s %.7g (%.3f%%, band %.1f%%)"
            % (metric or "value", float(measured), kind, float(anchor),
               100.0 * rel, 100.0 * float(band)))
    # Knife 7: which number was compared matters.  "The anchor agrees" means
    # something different when the number is a three-point extrapolation than
    # when it is one mesh's raw reading, and a reader cannot tell from the
    # digits alone.  Both sources are named in the note.
    if measured_source == "finest_raw":
        note += " [最细档原始值]"
    elif measured_source == "extrapolated":
        note += " [三点外推]"
    elif measured_source == "single_level":
        # Knife 17.  A package with no level loop has exactly one number, and it
        # must not be quoted as if a refinement study backed it.  The anchor is
        # still a real comparison (the reference is somebody else's closed form),
        # so the level is judged -- but the tag says the error bar is the mesh's
        # own, not a measured residual trend.
        note += " [单档实测]"
    src = {"measured_source": measured_source} if measured_source else {}
    if not inside:
        return entry("failed", hard=True,
                     reason="out of third-party band: " + note,
                     kind=kind, metric=metric, measured=float(measured),
                     anchor=float(anchor), rel=rel, band=float(band), **src)
    # Knife 15: ``mesh_void`` is the study verdict when the caller has one.
    # ``True``/``False`` keep the pre-knife-15 meaning (NOT_ENOUGH / nothing), so
    # a caller that only knows the boolean cannot accidentally authorise a
    # diverging mesh -- it just cannot report which verdict capped it.
    void = str(mesh_void) if isinstance(mesh_void, str) else (
        "NOT_ENOUGH" if mesh_void else "")
    if void in MESH_VOID_VERDICTS:
        # Knife 10.  The comparison happened and the number is inside the band --
        # that fact is kept (measured / rel / note), but the CLAIM is withdrawn:
        # an anchor band of 1 percent cannot be met by evidence whose own error
        # bar is unbounded, and NOT_ENOUGH means exactly that.  Out of band was
        # still a hard failure above -- silence about the mesh never excuses a
        # number that disagrees with an independent one.
        #
        # Knife 11 quantifies it, because NOT_ENOUGH has two causes and only one
        # of them leaves the error bar unbounded.  "The value is still moving and
        # we could not name an order" leaves the LAST STEP as a measured bound on
        # the residual; "the levels are not a clean refinement family" (unequal
        # measured ratios, our own seed schedule) leaves exactly the same bound.
        # Withdrawing the claim in both cases refused the anchor for our own
        # arithmetic -- the same error as computing the order from nominal
        # element counts.  So the claim is withdrawn only when the movement the
        # finest level still shows could carry the number out of the band.
        # Knife 15: HARD_FAIL never reaches the arithmetic below.  ``step_rel``
        # exists for an oscillating sequence too (it is |v3-v2|/scale), but there
        # it is not an error bar -- it is the amplitude of a value with no limit.
        # Adding it to the anchor residual would be arithmetic on a quantity that
        # does not exist in the limit, and then calling the result a bound.
        if void != "NOT_ENOUGH":
            return entry("unavailable",
                         reason="mesh independence was refused (%s): inside the "
                                "anchor band, but a sequence with no limit has no "
                                "error bar to compare against" % void,
                         kind=kind, note=note, metric=metric, measured=float(measured),
                         anchor=float(anchor), rel=rel, band=float(band), **src)
        if mesh_step is None:
            return entry("unavailable",
                         reason="mesh independence was not established (NOT_ENOUGH): "
                                "inside the anchor band, but a single mesh's number "
                                "has no error bar to compare it against",
                         kind=kind, note=note, metric=metric, measured=float(measured),
                         anchor=float(anchor), rel=rel, band=float(band), **src)
        total = rel + float(mesh_step)
        if total > float(band):
            return entry("unavailable",
                         reason="inside the anchor band (%.3f%%) but the finest mesh "
                                "still moves %.3f%% per level, so %.3f%%+%.3f%%=%.3f%% "
                                "does not fit in the %.1f%% band: capped, not failed"
                                % (100.0 * rel, 100.0 * float(mesh_step),
                                   100.0 * rel, 100.0 * float(mesh_step),
                                   100.0 * total, 100.0 * float(band)),
                         kind=kind, note=note, metric=metric, measured=float(measured),
                         anchor=float(anchor), rel=rel, band=float(band),
                         mesh_step=float(mesh_step), mesh_total=total, **src)
        note += (" [L2 未定；最细档仍在移动 %.3f%%，%.3f%%+%.3f%%=%.3f%% 仍在带内]"
                 % (100.0 * float(mesh_step), 100.0 * rel,
                    100.0 * float(mesh_step), 100.0 * total))
        return entry("achieved", kind=kind, note=note,
                     source=tp.get("source") or prov.get("source"),
                     metric=metric, measured=float(measured), anchor=float(anchor),
                     rel=rel, band=float(band), mesh_step=float(mesh_step),
                     mesh_total=total, **src)
    return entry("achieved", kind=kind, note=note,
                 source=tp.get("source") or prov.get("source"),
                 metric=metric, measured=float(measured), anchor=float(anchor),
                 rel=rel, band=float(band), **src)


L2_VERDICT = {
    "PASS": ("achieved", "the three levels converge"),
    "HARD_FAIL": ("failed", "diverging or oscillating"),
    "SUSPECT": ("failed", "the value moved, but not the way a discretisation converges"),
    "NOT_ENOUGH": ("unavailable", "the trend or the order could not be established"),
}


def l2_status(cfg, study=None, abaqus_version=None):
    """L2 = this run's own three-level study says the mesh is converged.

    ``study`` is what :func:`agent.mesh_study.judge` returns.  Knife 7 replaced
    the offline evidence file with an in-run study for one reason: an offline
    file answers "did this recipe converge once, on some machine", while the
    ladder has to answer "are THESE three results grid-independent".  Keeping
    both would let a run pass L2 while the numbers it just produced diverged.

    Verdict mapping, and why ``hard`` is set on exactly one of them:

    * ``PASS``        -> achieved
    * ``HARD_FAIL``   -> failed, ``hard=True``.  Diverging / oscillating means
      the discretisation family itself is not settling.  This is the one L2
      signal that turns a finished run into a deviation (rc 6).
    * ``SUSPECT``     -> failed, NOT hard.  The value did not move when the
      mesh changed, which usually means the mesh never took effect or the field
      was read wrong.  Suspicious enough to break the chain, but the user's
      rule is that only divergence / oscillation is rc 6, and the criteria and
      L4 checks still catch a wrong reading on their own.
    * ``NOT_ENOUGH``  -> unavailable (a missing level, inconsistent ratios, or
      an extrapolation outside the band).  All three cap the ladder; none of
      them is a claim that the answer is wrong.

    A low order is NOT a failure.  An order below the trust floor still lands
    in ``achieved``: the three levels decay monotonically, so the mesh IS
    converging -- slowly.  What the low order forbids is quoting the three-point
    extrapolation, and that choice is made inside ``mesh_study.judge``
    (``measured_source``), not here.  Made here, L2 and L3 could disagree about
    which number was judged.
    """
    cfg = cfg or {}
    if not cfg.get("enabled"):
        return entry("waived", reason=cfg.get("waiver") or "disabled in policy")
    if not study:
        return entry("unavailable",
                     reason="no three-level study in this run; level capped")
    verdict = str(study.get("verdict") or "")
    if verdict not in L2_VERDICT:
        return entry("unavailable",
                     reason="unrecognised study verdict %r; level capped" % verdict)
    status, why = L2_VERDICT[verdict]
    metric = study.get("primary")
    row = (study.get("metrics") or {}).get(metric) or {}
    trend = (row.get("trend") or {}).get("kind")
    reasons = study.get("reasons") or []

    # The per-level row carries mesh_study's own one-liner, verbatim.  This
    # module never re-derives a ratio or an order -- one place computes, one
    # place prints.
    note = study.get("note") or ("%s: %s" % (verdict, why))

    detail = {"verdict": verdict, "metric": metric, "trend": trend,
              "order": row.get("order"), "extrapolated": row.get("extrapolated"),
              "extrap_rel": row.get("extrap_rel"), "band": row.get("band"),
              "gci": row.get("gci"), "ratios": study.get("ratios"),
              "reasons": reasons, "note": note,
              "levels": study.get("levels"),
              # rendered by mesh_study, replayed verbatim: the report's
              # three-level block and the in-run verdict cannot drift apart
              "study_lines": study.get("lines")}

    if status == "failed" and verdict == "HARD_FAIL":
        detail["hard"] = True
    return entry(status, reason=None if status == "achieved" else "; ".join(reasons or [why]),
                 **detail)


def l4_status(cfg, result, main_values, signature_ok=True):
    """Fold a crosscheck result dict into an L4 entry.

    ``result`` is what :mod:`agent.crosscheck` returns::

        {"status": "achieved" | "mismatch" | "unavailable",
         "items": [{"key": ..., "main": ..., "bypass": ..., "rel": ...}, ...],
         "reason": ..., "artifact": ...}

    ``mismatch`` is promoted to a hard deviation by N9 (two readers of the
    same ODB disagreeing means the reading itself is untrustworthy -- worse
    than a physical deviation).  ``unavailable`` only caps the level.
    """
    cfg = cfg or {}
    # ``cause`` is the human sentence for "why there is no number".  Three
    # different situations printed the same words until knife 10: the level was
    # switched off, nobody tried, and the bypass could not read the ODB.  A
    # reader deciding whether to re-run needs to tell those apart.
    if not cfg.get("enabled"):
        return entry("waived", cause="策略里关掉了这一级",
                     reason=cfg.get("waiver") or "disabled in policy")
    if not isinstance(result, dict):
        return entry("not_attempted", cause="没有发起交叉验证（本次不检查）",
                     reason="crosscheck not run")
    st = result.get("status")
    if st == "achieved" and signature_ok:
        rels = [abs(float(i.get("rel") or 0.0)) for i in result.get("items") or []]
        return entry("achieved", kind="bypass", artifact=result.get("artifact"),
                     rel_tol=cfg.get("rel_tol"), max_rel=(max(rels) if rels else None),
                     items=result.get("items"))
    if st == "mismatch":
        return entry("failed", cause="两条通道读同一个 ODB 读出不同的数",
                     reason=result.get("reason") or "bypass mismatch",
                     items=result.get("items"), artifact=result.get("artifact"))
    if st == "achieved" and not signature_ok:
        return entry("unavailable", cause="旁路结果属于另一个 ODB，不能比",
                     reason="bypass result belongs to another ODB")
    return entry("unavailable", cause="旁路读不出数（不是数不对）",
                 reason=result.get("reason") or "bypass unavailable")


def is_deviation(vsummary):
    """True when the ladder contains a hard failure that must fail the run.

    Only three signals are hard:

    * L4 ``failed`` -- two readers of the SAME ODB disagree, so the reading
      itself is untrustworthy (worse than a physical deviation).
    * L3 ``failed`` with ``hard=True`` -- a third-party anchor exists but the
      measured value is out of band (normally already a criteria DEVIATION).
    * L2 ``failed`` with ``hard=True`` -- the three-level study says the mesh
      diverges or oscillates, so the run has no grid-independent answer at all.
      Knife 7 added exactly this one case and nothing wider: a missing level, an
      unestablished order, a frozen value or an extrapolation outside the band
      all cap the ladder instead of failing the run.

    An L3 ``failed`` *without* ``hard`` is the common, honest case: the
    reference is a self-calibration, so the claim caps out.  That must never
    turn a correct run into rc 6 -- otherwise every run would fail.
    """
    lv = (vsummary or {}).get("levels") or {}
    if (lv.get("L4") or {}).get("status") == "failed":
        return True
    for name in ("L2", "L3"):
        row = lv.get(name) or {}
        if row.get("status") == "failed" and row.get("hard") is True:
            return True
    return False


def render_lines(summary):
    """The report's verification block: headline, per-level row, mesh study.

    Knife 3.5 wrote this function and nothing ever called it -- the ladder lived
    only inside state.json, so a reader of the report could not tell a two-level
    claim from a four-level one.  Knife 7 wires it into the report body and adds
    the three-level block, because "L2 收敛 OK" without the numbers behind it is
    a claim, not evidence.
    """
    if not summary:
        return []
    lv = summary.get("levels") or {}
    target = summary.get("target_level")
    got = summary.get("level_achieved") or "none"
    gap = summary.get("chain_broken_at")
    # "实际 L1" next to "L4 双通道 OK" reads like a contradiction.  It is not:
    # ``level_achieved`` is the highest level reached by an UNBROKEN chain, and
    # ``levels_passed`` is the set of levels that passed on their own.  Knife 10
    # names both, because a reader comparing two fields that are each correct
    # will believe the report is wrong -- and then trust neither.
    head = "- 验证等级: 连续链到 %s / 目标 %s%s" % (
        got, target if target is not None else "n/a",
        ("（链断在 %s）" % gap) if gap else "")
    cells = []
    for name in LEVELS:
        row = lv.get(name) or {}
        st = str(row.get("status") or "not_attempted")
        note = row.get("note") or row.get("reason") or ""
        if row.get("cause"):
            note = "%s（%s）" % (row["cause"], note) if note else row["cause"]
        cells.append("%s %s %s%s" % (name, LABELS.get(name, ""), MARKS.get(st, "?"),
                                     (" " + note) if note else ""))
    lines = [head, "- 逐级: " + " | ".join(cells)]

    passed = [n for n in LEVELS
              if str((lv.get(n) or {}).get("status")) == "achieved"]
    above = passed[LEVELS.index(got) + 1:] if got in LEVELS else passed
    if above:
        lines.append("- 单点达成: %s —— 这些级本身通过，但链在 %s 断了；"
                     "结论不据此升级（连续链才算）"
                     % (" / ".join(above), gap or "?"))


    l2 = lv.get("L2") or {}
    study_lines = (l2.get("study_lines") or [])
    if study_lines:
        # mesh_study's own three lines already carry the reason when it could not
        # extrapolate, so appending the same sentence again printed it twice in
        # the first knife-7 run ("KT_gross 原因: ..." then "收敛判定: ...").
        lines.extend(study_lines)
    reason = l2.get("reason")
    if not study_lines and l2.get("status") in ("failed", "unavailable") and reason:
        lines.append("- 收敛判定: %s" % reason)
    return lines
