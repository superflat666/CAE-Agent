#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase-5 workflow engine (knife 1): N1..N12 handwritten state machine.

Design rules (approved plan, 2026-10-22):

  * The wheel goes to the model in exactly three places -- N1 intent parsing
    (reuses cae_agent phase 0), the N4b mesh strategy and N8 failure routing.
    Knife 1 ships deterministic bodies for N4b/N8; knives 3/4 upgrade them.
    Everything else is scripted: a known task type must not improvise.
  * Node == role: entering a station sets ``harness.role`` from
    workflow_policy.json, so "only N6 may submit" falls straight out of the
    harness role table (allow_job_submit).
  * Tool calls never bypass the pipeline: every scripted call goes through
    ``cae_agent.run_one_tool_call`` -- tool.start/finished events, the five
    harness gates, audit rows, truncation and the tracer all apply unchanged.
  * Big files stay out of the state bus: stations keep metrics and path
    references only (the ODB is never read into any context).
  * The cube task body replays the exact playbook chunks from
    agent/system_prompt.md, so the ODB stays bit-identical to the loop engine
    while the console narration gains only new event types (node.*/hitl.*),
    which ConsoleSink has no branch for -- silent by default.

Control flow is a plain loop over stations (no graph library): 14 stations,
three named retry counters (parse/mesh/solve) and a per-station
self-correction budget, all bounded and checkpointed after every hop.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import os
import platform
import time
from pathlib import Path

import cad_stage as CAD
import capabilities as CAP
import context_view as CV
import failure_modes as FM
import geometry_report as GR
import knowledge as KB
import state as st
import task_spec as TS
import verification as V
from events import describe_exception

HERE = Path(__file__).resolve().parent
POLICY_FILE = HERE / "workflow_policy.json"
HITL_NODES = ("HITL-A", "HITL-B", "HITL-C", "HITL-D")

_POLICY_CACHE = None


def load_policy(path=None):
    """Station table (cached for the default file)."""
    global _POLICY_CACHE
    if path is not None:
        with open(str(path), "r", encoding="utf-8") as fh:
            return json.load(fh)
    if _POLICY_CACHE is None:
        with open(str(POLICY_FILE), "r", encoding="utf-8") as fh:
            _POLICY_CACHE = json.load(fh)
    return _POLICY_CACHE


def caps(counter, policy=None):
    return int(((policy or load_policy()).get("retry_caps") or {}).get(counter, 0))


#: Defaults for the optional per-preset mesh fields (knife 4).  Declared in code
#: so a policy written before those fields existed behaves exactly as before.
_RECIPE_DEFAULTS = {
    "seed_scale": 1.0,
    "arc_scale": 1.0,
    "arc_refine": True,
    "elem_shape": "HEX",
}


def _effective_recipe(entry, presets, overrides=None):
    """The mesh recipe a render should use, after any repair override.

    A repair changes DATA, not code: ``wf["repair"]`` may carry ``mesh_preset`` /
    ``seed_scale`` / ``arc_scale`` / ``arc_refine``, and this folds those over the
    preset the task package ships.  Nothing downstream needs to know whether a
    recipe was repaired -- it just renders what it is handed.

    ``sources`` and ``calibrated`` record which half came from a repair, because a
    report that cannot say "this run used a repaired seed" hides the main risk of
    an automatic repair: the calibrated reference values no longer describe the
    mesh, so N9 has to be able to clear ``calibration_valid``.
    """
    over = dict(overrides or {})
    entry = entry or {}
    key = str(over.get("mesh_preset") or entry.get("mesh_preset") or "")
    preset = dict((presets or {}).get(key) or {})
    out = {}
    for name, default in _RECIPE_DEFAULTS.items():
        out[name] = over.get(name, preset.get(name, default))
    for name in ("seed_scale", "arc_scale"):
        try:
            out[name] = float(out[name])
        except (TypeError, ValueError):
            out[name] = 1.0
    out["arc_refine"] = bool(out["arc_refine"])
    out["elem_shape"] = str(out["elem_shape"] or "HEX").upper()
    out["preset_key"] = key
    out["preset"] = preset
    # A preset is only "the calibrated recipe" when nothing about the mesh moved.
    out["calibrated"] = bool(preset.get("calibrated")) \
        and abs(out["seed_scale"] - 1.0) < 1e-12 \
        and abs(out["arc_scale"] - 1.0) < 1e-12 \
        and out["arc_refine"] is True
    out["sources"] = {
        "preset": "repair" if over.get("mesh_preset") else "policy",
        "seed": ("repair" if any(k in over for k in
                                 ("seed_scale", "arc_scale", "arc_refine"))
                 else "policy"),
    }
    return out


def _seed_values(spec, recipe):
    """The (seed, seed_arc) a render will actually use, or (None, None).

    One implementation on purpose: the chunk renderer and the mesh_report both
    need these numbers, and two copies of a scaling rule is exactly how knife 3
    ended up with two drifting driver checks.
    """
    try:
        base = float(TS.derive(spec or {}).get("seed"))
    except Exception:                            # noqa: BLE001 - recorded
        return (None, None)
    scale = float(recipe.get("seed_scale") or 1.0)
    arc_scale = float(recipe.get("arc_scale") or 1.0)
    # round(): 3.0 * 0.7 is 2.0999999999999996 in binary floating point, and a
    # seed rendered as that would look like a bug in every log and report. Ten
    # decimals is far below any seed the kernel can distinguish.
    part = round(base * scale, 10)
    if recipe.get("arc_refine", True):
        raw = (spec or {}).get("seed_arc")
        arc = part if raw is None else round(float(raw) * arc_scale, 10)
    else:
        # No local refinement: the hole edges get the global size, which is
        # exactly the pre-knife-3 shape the injection preset reproduces.
        arc = part
    return (part, arc)


# --------------------------------------------------------------------------
# state helpers
# --------------------------------------------------------------------------
def new_state(run_id, task_text, run_dir, source=None):
    return st.new_state(run_id=run_id, task_text=task_text, run_dir=run_dir,
                        source=source)


def load_resume(cfg):
    """Load a checkpoint for --resume (workflow runs only).  Raises on a bad file."""
    wf = st.load_state(cfg["run_dir"])
    if wf.get("engine") != "workflow":
        raise ValueError("state.json was not written by the workflow engine")
    return wf


def resume_point(wf):
    """The station to (re-)enter when resuming a checkpoint.

    Returns None for a TERMINAL checkpoint (``_finish`` has stamped a status):
    re-entering a finished run would re-run N11 archiving for nothing, so the
    caller reports "already finished" and stops instead."""
    if wf.get("status") or wf.get("finished"):
        return None
    if wf.get("node_done") and wf.get("node_next"):
        return wf["node_next"]
    if wf.get("node"):
        return wf["node"]
    return "N3"


def _enter(wf, node):
    wf["node"] = node
    wf["node_done"] = False
    wf["node_next"] = None


def _exit(wf, node, next_node):
    wf["node"] = node
    wf["node_done"] = True
    wf["node_next"] = next_node


class Saver(object):
    """Best-effort atomic checkpoint: warn once on failure, never raise."""

    def __init__(self, run_dir, bus=None):
        self.run_dir = run_dir
        self.bus = bus
        self.ok = True
        self._warned = False

    def __call__(self, wf):
        try:
            st.save_state(wf, self.run_dir)
            self.ok = True
            return True
        except Exception as exc:
            self.ok = False
            if not self._warned:
                self._warned = True
                if self.bus is not None:
                    self.bus.emit("notice", level="warn",
                                  message="state checkpoint save failed: %s" % exc)
            return False


# --------------------------------------------------------------------------
# task card (N1/N2)
# --------------------------------------------------------------------------
_CARD_FIELDS = ("task_type", "params", "criteria", "mesh_plan")


def package_entry(task_type, policy=None):
    """The workflow_policy `tasks.<t>` entry for a task type ({} if unknown)."""
    return ((policy or load_policy()).get("tasks") or {}).get(task_type) or {}


def mesh_preset_for(task_type, policy=None, family="hex"):
    """The N4b mesh preset a task package points at ({} if unknown)."""
    entry = package_entry(task_type, policy)
    key = entry.get("mesh_preset")
    if family and family != "hex":
        key = ((entry.get("families") or {}).get(family) or {}).get("mesh_preset", key)
    return ((policy or load_policy()).get("n4b_presets") or {}).get(key) or {}


#: The task-entry keys a `families.<name>` block is allowed to override.
#: Enumerated on purpose: a typo in the policy has to be a loud KeyError the
#: moment a card is built, not a key that silently never reaches a station.
FAMILY_KEYS = ("mesh_preset", "mesh_levels", "mesh_level_targets", "mesh_study",
               "readback", "names", "job_desc", "verification", "description")


def family_of(spec):
    """Which discretisation family this request asks for: ``"hex"``, ``"tet"`` or ``"shell"``.

    Two things decide it, and the order matters.  A ``shell_cyl`` request is a
    SHELL family whatever else it carries -- it does carry a ``step_file`` (the
    CAD stage produced a solid), and reading that as "tet" would mesh a 2.5 mm
    wall with 20 mm tetrahedra and call it a day.  For the other two families the
    only thing that decides it is whether the run was handed an external solid:
    a request carrying ``step_file`` came out of the CAD pre-stage (knife 14) and
    is imported and meshed with first-order tetrahedra, while a parametrised
    request keeps the scripted hex builder that the published KT / L3 numbers
    were measured on.

    Deliberately no policy here: a "family" field in the spec would let a user
    ask for a tetrahedral mesh of a solid nobody built, and the two would then
    disagree about which one the run used.
    """
    s = spec or {}
    if s.get("task_type") == TS.SHELL_CYL:
        return "shell"
    return "tet" if str(s.get("step_file") or "").strip() else "hex"


def entry_for(spec, policy=None):
    """``package_entry`` with the family's overrides folded in.

    ONE accessor, because fifteen call sites read ``mesh_levels`` /
    ``mesh_study`` / ``mesh_level_targets`` off the task entry.  A family that
    reached only some of them would produce a run that meshes tetrahedra and
    then judges them with the hex ladder's ``h_dim=2`` -- the counts would look
    like a refinement ratio of 1.37 instead of 1.23, the order would come out
    wrong, and nothing in the report would say why.

    The returned dict is a copy: callers may mutate it (``_level_rows`` pops
    keys) and the policy cache must stay pristine.
    """
    tt = (spec or {}).get("task_type") or TS.CAMEL
    base = copy.deepcopy(package_entry(tt, policy))
    base.setdefault("task_type", tt)
    fams = base.pop("families", None) or {}
    fam = family_of(spec)
    # Kept on every entry (both families) so a report can say what ELSE the
    # package could have built without re-reading the policy.
    base["family"] = fam
    base["families_available"] = sorted(fams)
    # Knife 17: "shell" has exactly ONE discretisation, so its recipe IS the task
    # entry -- there is no `families.shell` block to fold in, and demanding one
    # would only let a policy author describe a shell task that meshes hex.
    if fam in ("hex", "shell"):
        return base
    over = fams.get(fam)
    if not isinstance(over, dict):
        raise KeyError("task %r declares no %r family block: the request carries "
                       "step_file=%r but the package knows only %s"
                       % (base.get("task_type"), fam, (spec or {}).get("step_file"),
                          ", ".join(sorted(fams)) or "no families"))
    bad = sorted(k for k in over if k not in FAMILY_KEYS)
    if bad:
        raise KeyError("task %r family %r overrides unknown key(s) %s (allowed: %s)"
                       % (base.get("task_type"), fam, ", ".join(bad),
                          ", ".join(FAMILY_KEYS)))
    base.update(copy.deepcopy(over))
    return base


def build_card(spec, source, policy=None):
    d = TS.derive(spec)
    # Family-aware: a request carrying step_file is meshed with first-order
    # tetrahedra, and the card has to freeze THAT ladder -- the levels, the h
    # exponent and the preset -- or the reviewer approves a hex plan and the run
    # executes another one.
    entry = entry_for(spec, policy)
    preset = ((policy or load_policy()).get("n4b_presets") or {}).get(
        entry.get("mesh_preset")) or {}
    return {
        "task_type": spec["task_type"],
        "params": spec,
        "criteria": {"expect_mises": d.get("expect_mises"),
                     "expect_u": d.get("expect_u"),
                     "expect_kt": d.get("expect_kt"),
                     "expect_u3": d.get("expect_u3"),
                     "exact": d["criteria_exact"],
                     "tol": float(d.get("tol") or 0.01),
                     # Knife 3.6: how the reference was moved to this request
                     # (sigma / E), and why it was NOT moved (nu, or geometry).
                     # Frozen into the card so the report never has to guess
                     # whether an expectation was scaled or hardcoded.
                     "scaled_by": d.get("scaled_by"),
                     "degraded_reason": d.get("criteria_reason"),
                     # Knife 11: whether an EXTERNAL anchor describes this
                     # geometry, and which d/W it was evaluated at.  Frozen into
                     # the card next to -- not inside -- the criteria, because
                     # the two answer different questions: the criteria are a
                     # regression baseline we may not have, the anchor is a
                     # third-party solution that may still apply.
                     "anchor": {"applies": bool(d.get("anchor_applies")),
                                "d_over_w": (d.get("anchor") or {}).get("r"),
                                "kt_gross": (d.get("anchor") or {}).get("kt_gross"),
                                "band": (d.get("anchor") or {}).get("band"),
                                "curve": (d.get("anchor") or {}).get("curve"),
                                # Knife 11: how much room the loaded end had.
                                # The rule is a distance, so the card carries the
                                # distance, not a verdict about L/W.
                                "edge_margin": (d.get("anchor") or {}).get("edge_margin"),
                                "edge_margin_min": (d.get("anchor") or {}).get("edge_margin_min"),
                                # Knife 13: which thickness site the anchor came
                                # from, and how far it was shifted.  Frozen here so
                                # the report can say it without re-deriving it.
                                "t_over_w": (d.get("anchor") or {}).get("t_over_w"),
                                "applied_correction": (d.get("anchor") or {}).get("applied_correction"),
                                "thickness": (d.get("anchor") or {}).get("thickness"),
                                "reference": (d.get("anchor") or {}).get("reference"),
                                "reasons": list((d.get("anchor") or {}).get("reasons") or [])},
                     "degraded_kind": d.get("criteria_degraded_kind"),
                     # Knife 3.5: what the reference value actually proves
                     # (self-calibration vs analytical/literature).
                     "provenance": d.get("provenance"),
                     "units": d.get("units")},
        # Declared claim level, snapshotted into the frozen card so a later
        # policy edit cannot silently change what this run promised.
        "verification": dict(entry.get("verification") or {}),
        "mesh_plan": {"nedge": d.get("nedge"), "nelem": d.get("nelem"),
                      "seed": d.get("seed"), "seed_arc": d.get("seed_arc"),
                      "elem_type": preset.get("elem_type") or "C3D20R",
                      "technique": preset.get("technique"),
                      "algorithm": preset.get("algorithm"),
                      # Knife 17: the shell model's own dimensions.  The card says
                      # "wall 2.5 mm" and "R_mid 498.75 mm" next to each other so
                      # nobody has to work out that the shell surface is NOT the
                      # imported solid's outer surface.
                      "r_mid": d.get("r_mid_mm"),
                      "area_mm2": d.get("area_mm2"),
                      "force_n": d.get("force_n"),
                      # Knife 14: which discretisation family the run will use,
                      # and where its solid comes from.  Both frozen so the
                      # report never has to infer them from the element type.
                      "family": entry.get("family") or "hex",
                      "elem_shape": preset.get("elem_shape") or "HEX",
                      "step_file": (spec or {}).get("step_file"),
                      "preset": entry.get("mesh_preset"),
                      # Knife 7: the three declared levels, frozen with the card.
                      # The keys above still describe the single nominal mesh the
                      # request asked for; these are the scales the solve loop
                      # applies to it.  Freezing them here means a later policy
                      # edit cannot change what this run promised -- the same
                      # reason `verification` is snapshotted.
                      "levels": [dict(lvl) for lvl in (entry.get("mesh_levels") or [])]},
        "source": source,
        "created": st.now_iso(),
    }


def _g(x):
    return "%g" % float(x)


def _sci(x):
    if x is None:
        return "n/a"
    return "%.10g" % float(x)


def _trace_lines(card):
    """Reference provenance + declared claim level (knife 3.5)."""
    c = card.get("criteria") or {}
    out = []
    v = c.get("provenance") or {}
    if v:
        out.append("reference : %s -- %s" % (v.get("kind"), v.get("source")))
    verif = card.get("verification") or {}
    lv = verif.get("levels") or {}
    if verif:
        out.append("verify    : target L%s (%s)"
                   % (verif.get("target_level"),
                      ", ".join("%s=%s" % (k, "on" if (lv.get(k) or {}).get("enabled") else "off")
                                for k in sorted(lv))))
    return out


def _calibrated_plate_shape():
    """The specimen the plate calibration was measured on.

    The shape is recorded in the table's KEY (``300x200x10_d20_s3_a0.8``); the
    entry holds the result, not the specimen.  Parsed rather than copied into a
    second constant, so the two can never drift apart.
    """
    for key in sorted((getattr(TS, "PLATE_CALIBRATION", {}) or {})):
        parts = str(key).split("_")
        if len(parts) != 4:
            continue
        try:
            length, width, thick = [float(x) for x in parts[0].split("x")]
            return {"plate_len": length, "plate_wid": width, "thick": thick,
                    "hole_dia": float(parts[1][1:]),
                    "seed_part": float(parts[2][1:]),
                    "seed_arc": float(parts[3][1:])}
        except (ValueError, IndexError):
            continue
    return None


def _anchor_row(card):
    """The frozen ``criteria.anchor`` block, or ``{}`` on a pre-knife-11 card."""
    row = ((card.get("criteria") or {}).get("anchor") or {})
    return row if isinstance(row, dict) else {}


def _thickness_note(a):
    """The thickness clause for lines that quote the anchor (knife 13).

    ``anchor["reference"]`` already carries it, but the card and the report print
    the NUMBERS, not that reference string -- so the caveat that belongs to those
    numbers has to be added where they are printed, not where they are computed.
    """
    th = (a or {}).get("thickness") or {}
    if not isinstance(th, dict) or not th.get("ok"):
        return ""
    applied = float((a or {}).get("applied_correction") or 0.0)
    t = th.get("t_over_w")
    if th.get("mode") == "interp":
        return ("；厚度 t/W=%s 由站点插值（残差 %.2f%%），修正 %+.3f%%"
                % (_g(t), 100.0 * float(th.get("resid") or 0.0), 100.0 * applied))
    station = th.get("station") if th.get("station") is not None else t
    # Same three cases as task_spec._thickness_phrase, and for the same reason:
    # the reference tolerance admits 0.055 as *covered by* the 0.05 site, not as
    # *being* it, so only an exact hit may be called the reference station.
    if abs(float(station) - float(th.get("reference") or station)) > 1e-12:
        return ("；厚度 t/W=%s 命中实测站点 t/W=%s，修正 %+.3f%%"
                "（含本机修正，判的是复现性）"
                % (_g(t), _g(station), 100.0 * applied))
    if abs(float(t) - float(station)) > 1e-12:
        return ("；厚度 t/W=%s 落在参考站点 %s 的容差带内，按该站点取值、无修正"
                % (_g(t), _g(station)))
    return "；厚度 t/W=%s 即参考站点，无修正" % _g(t)


def _anchor_note_lines(card):
    """One line answering "is anything at all checking the number?" (knife 11).

    Before the d/W curve, a size nobody had calibrated fell through to "criteria
    degraded" and that was the whole story: the reviewer read "no numeric check"
    and had no way to know that an external solution might still apply.  Now the
    card says which of the two it is, because the answer changes what the run is
    worth: an anchor makes the number comparable to somebody else's solution, a
    refusal means there is nothing to compare and L3 will be ``unavailable``
    rather than ``failed``.
    """
    a = _anchor_row(card)
    if not a:
        return []
    if not a.get("applies"):
        why = (a.get("reasons") or ["这条曲线不覆盖该几何"])[0]
        return ["外部锚点  : 无 —— %s。所以这一单没有第三方数可比，"
                "L3 会记「未达成」，不是「判不过」" % (why,)]
    room = ""
    if a.get("edge_margin") is not None:
        room = "；孔边到受载端 %.2f 倍板宽（下限 %s）" % (
            float(a["edge_margin"]), _g(a.get("edge_margin_min") or 0))
    # Knife 13: a shifted anchor is not the same claim as the curve's own number,
    # so the sentence that quotes it has to say which thickness site it came from.
    room += _thickness_note(a)
    if (card.get("criteria") or {}).get("exact"):
        return ["外部锚点  : 有 —— Howland 曲线 d/W=%s 预测 Kt_gross=%.7g"
                "（band %.0f%%）%s；本尺寸同时有本机基线（上面那行 1%% 回归带），"
                "L3 判的是外部解，不是自己的旧数"
                % (_g(a.get("d_over_w")), float(a.get("kt_gross") or 0),
                   100.0 * float(a.get("band") or 0), room)]
    return ["外部锚点  : 有 —— Howland 曲线 d/W=%s 预测 Kt_gross=%.7g"
            "（band %.0f%%）%s；本尺寸没有本机基线，但 L3 仍拿这个外部解判"
            % (_g(a.get("d_over_w")), float(a.get("kt_gross") or 0),
               100.0 * float(a.get("band") or 0), room)]


def _degraded_criteria_lines(card, params):
    """Why the numeric check is off, in words that let the reviewer decide.

    Knife 9 made "approve + 改成400×100×10" a real edit, which put this branch on
    the normal path: an edited plate lands on a signature nobody calibrated, and
    until now the card said "degraded (run-completed only): no plate calibration
    for this geometry/seed".  Accurate and useless -- the reviewer cannot tell
    "the reference no longer applies" (true) from "your model is not checked at
    all" (false: the reaction self-check and the mesh study still run).

    So the line says what IS still checked, then names the number that moved.
    d/W is the helpful one, because that is what KT actually depends on.  When
    d/W is unchanged the honest answer is "this combination was never measured",
    not a story about ratios.
    """
    reason = str(card.get("degraded_reason") or "").strip()
    low = reason.lower()
    # Dispatch on the token, not on the sentence (knife 11).  This branch used to
    # test `"nu=" in reason and "calibration" in reason`, i.e. it parsed English
    # prose that the report also prints verbatim -- so translating the message
    # would have silently re-routed every degraded card to the geometry branch.
    kind = str(card.get("degraded_kind") or "").strip()
    p = params or {}
    cal = _calibrated_plate_shape()
    out = ["criteria  : 不判数值（本尺寸没有本机基线）—— 仍判：跑完、反力自检、三档收敛"]

    if kind == "material_nu" or (not kind and "nu=" in low):
        # Poisson's ratio: the calibrated entry has no coefficient for it, and
        # inventing one would be a number nobody measured (knife 3.6 note).
        out.append("            原因：这个泊松比没有标定过。KT 几乎不随 nu 变，但 U3 会变，"
                   "而那个系数从来没测过——宁可不判，也不猜一个系数。")
        return out + _anchor_note_lines(card)

    if cal is None:
        out.append("            原因：%s" % (reason or "这个算例没有标定参考值"))
        return out + _anchor_note_lines(card)

    now_d = float(p.get("hole_dia") or 0)
    now_w = float(p.get("plate_wid") or 0)
    ref_d, ref_w = cal["hole_dia"], cal["plate_wid"]
    if now_d and now_w and ref_w and abs(now_d / now_w - ref_d / ref_w) > 1e-9:
        out.append("            原因：标定只在 %s x %s x %s mm、孔 %s mm 上做过，"
                   "那时孔径占板宽 %s / %s = %.2f。"
                   % (_g(cal["plate_len"]), _g(cal["plate_wid"]), _g(cal["thick"]),
                      _g(ref_d), _g(ref_d), _g(ref_w), ref_d / ref_w))
        out.append("            现在孔径占板宽 %s / %s = %.2f。这个比例一动，应力集中系数"
                   "就换了一个值，拿标定的 KT 去比，会把正常的几何差异判成「算错了」。"
                   % (_g(now_d), _g(now_w), now_d / now_w))
    else:
        out.append("            原因：%s x %s x %s mm、孔 %s、seed %s / %s 这个组合没有标定过"
                   "（标定的那一组是 %s x %s x %s、孔 %s、seed %s / %s）。"
                   % (_g(p.get("plate_len", 0)), _g(p.get("plate_wid", 0)),
                      _g(p.get("thick", 0)), _g(p.get("hole_dia", 0)),
                      _g(p.get("seed_part", 0)), _g(p.get("seed_arc", 0)),
                      _g(cal["plate_len"]), _g(cal["plate_wid"]), _g(cal["thick"]),
                      _g(cal["hole_dia"]), _g(cal["seed_part"]), _g(cal["seed_arc"])))
        out.append("            参考值是绑在这个组合上的，换一组就得重新标定，不能拿旧值凑。")
    return out + _anchor_note_lines(card)


def card_lines(card):
    p = card.get("params") or {}
    m = p.get("material") or {}
    mp = card.get("mesh_plan") or {}
    c = card.get("criteria") or {}
    lines = [
        "task_type : %s  (source=%s)" % (card.get("task_type"), card.get("source")),
    ]
    if card.get("task_type") == TS.PLATE:
        lines += [
            "geometry  : quarter plate %s x %s x %s mm, hole d = %s mm"
                         % (_g(p.get("plate_len", 0)), _g(p.get("plate_wid", 0)),
                            _g(p.get("thick", 0)), _g(p.get("hole_dia", 0))),
            "units     : %s" % (c.get("units") or "mm / N / MPa"),
            "material  : %s  E=%s Pa, nu=%s, rho=%s kg/m3"
                         % (m.get("name"), _g(m.get("E", 0)), _g(m.get("nu", 0)),
                            _g(m.get("rho", 0))),
            "load      : far-field tension %s MPa on END face; u1=0 on SYM_X, "
            "u2=0 on SYM_Y, u3=0 at the far corner" % _g(p.get("sigma", 0)),
        ]
        # Knife 14: a run whose solid came from the CAD stage must SAY so on the
        # card the human approves -- "all-hex" on a tetrahedral run is the same
        # class of defect as a job file named after the wrong element family.
        if (mp.get("family") or "hex") != "hex":
            lines.append("solid     : imported from the CAD stage (%s), one cell"
                         % Path(str(p.get("step_file") or "")).name)
        lines.append(
            "mesh      : %s %s (%s + %s), seed %s mm, hole arc %s mm"
                         % ("all-hex" if (mp.get("elem_shape") or "HEX") == "HEX"
                            else "free-tet", mp.get("elem_type"), mp.get("technique"),
                            mp.get("algorithm"), _g(mp.get("seed", 0)),
                            _g(mp.get("seed_arc", 0))))
        if c.get("exact"):
            lines.append("criteria  : KT_gross ~= %s, U3_MIN ~= %s mm  (tol %.0f%%)"
                         % (_sci(c.get("expect_kt")), _sci(c.get("expect_u3")),
                            100.0 * float(c.get("tol") or 0.01)))
            sb = c.get("scaled_by") or {}
            # Only speak up when something actually moved: at the reference
            # state the banner stays byte-identical to the pre-3.6 output, which
            # is what lets the default run claim "nothing changed".
            if sb and abs(float(sb.get("product") or 1.0) - 1.0) > 1e-12:
                lines.append("            | scaled from the reference state: "
                             "sigma %s -> %s MPa (x%s), E ratio %s; U3 x%s, "
                             "KT unscaled"
                             % (_g((sb.get("reference_state") or {}).get("sigma_ref", 0)),
                                _g(p.get("sigma", 0)),
                                _g(sb.get("sigma_ratio", 1.0)),
                                _g(sb.get("e_ratio", 1.0)),
                                _g(sb.get("product", 1.0))))
        else:
            lines.extend(_degraded_criteria_lines(c, p))
        return lines + _trace_lines(card)
    if card.get("task_type") == TS.SHELL_CYL:
        fw = _g(p.get("flange_w", 0))
        ft = _g(p.get("flange_thick", 0))
        lines += [
            "geometry  : tube D%s x H%s mm, wall %s mm%s"
                         % (_g(p.get("dia", 0)), _g(p.get("height", 0)),
                            _g(p.get("skin_thick", 0)),
                            (", flange %s x %s mm" % (_g(fw), _g(ft))) if fw and ft
                            else ", no flange"),
            "units     : %s" % (c.get("units") or "mm / N / MPa"),
            "material  : %s  E=%s Pa, nu=%s, rho=%s kg/m3"
                         % (m.get("name"), _g(m.get("E", 0)), _g(m.get("nu", 0)),
                            _g(m.get("rho", 0))),
            "load      : uniform axial compression %s MPa on the top ring; "
            "u3=0 on the bottom ring (radial FREE), one node pinned in x/y"
                         % _g(p.get("sigma", 0)),
        ]
        # Only when there IS one.  A parametric shell run has no step_file, and
        # an unconditional line printed "imported from the CAD stage (), one
        # cell" on the card the human approves while the finished report said
        # "未开 CAD 阶段（中面由 spec 直接建）" -- two readers describing the
        # same run differently is the defect, not the cosmetics.
        if str(p.get("step_file") or "").strip():
            lines.append("solid     : imported from the CAD stage (%s), one cell"
                         % Path(str(p.get("step_file"))).name)
        lines += [
            # Two different geometries, one spec: say both out loud, because the
            # shell model is NOT the file that was imported and a reader who
            # assumes otherwise will look for a 2.5 mm dimension in a surface.
            "model     : shell mid-surface R_mid = %s mm (derived from the spec, "
            "not imported), %s %s (%s + %s), seed %s mm"
                         % (_g(mp.get("r_mid", 0)), mp.get("elem_type"),
                            mp.get("elem_shape"), mp.get("technique"),
                            mp.get("algorithm"), _g(mp.get("seed", 0))),
        ]
        if c.get("exact"):
            lines.append("criteria  : u3 ~= %s mm, Mises ~= %s MPa  (tol %.2f%%)"
                         % (_sci(c.get("expect_u3")), _sci(c.get("expect_mises")),
                            100.0 * float(c.get("tol") or 0.005)))
            lines.append("            | analytic: u3=-p*H/E, Mises=p, sumRF3=p*A "
                         "with A=%s mm2 (= pi*(R^2-r^2) exactly), F=%s N"
                         % (_g((mp.get("area_mm2") or 0)),
                            _sci(mp.get("force_n"))))
        else:
            lines.extend(_degraded_criteria_lines(c, p))
        return lines + _trace_lines(card)
    lines += [
        "geometry  : cube, edge = %s m" % _g(p.get("edge", 0)),
        "material  : %s  E=%s Pa, nu=%s, rho=%s kg/m3"
                     % (m.get("name"), _g(m.get("E", 0)), _g(m.get("nu", 0)),
                        _g(m.get("rho", 0))),
        "load      : top pressure %s Pa (compression), bottom face fully fixed"
                     % _g(p.get("pressure", 0)),
        "mesh      : %s x %s x %s = %s elements, %s, seed %s m"
                     % (mp.get("nedge"), mp.get("nedge"), mp.get("nedge"),
                        mp.get("nelem"), mp.get("elem_type"), _g(mp.get("seed", 0))),
    ]
    if c.get("exact"):
        lines.append("criteria  : max MISES ~= %s Pa, max |U| ~= %s m  (tol %.0f%%)"
                     % (_sci(c.get("expect_mises")), _sci(c.get("expect_u")),
                        100.0 * float(c.get("tol") or 0.01)))
    else:
        lines.append("criteria  : degraded (run-completed only; no calibration "
                     "for this material)")
    return lines + _trace_lines(card)


def _card_errors(card):
    errs = ["missing field %s" % key for key in _CARD_FIELDS if not card.get(key)]
    p = card.get("params")
    if isinstance(p, dict) and p:
        errs.extend(TS.validate(p))
    return errs


# --------------------------------------------------------------------------
# HITL gates
# --------------------------------------------------------------------------
#: Words that mean "I want a different number", with no digits in them.
#: Kept next to ``wants_edit`` because the two are one decision: this list may
#: be incomplete, the digit test may be over-eager, and both directions are
#: acceptable only because the cost is lopsided (see ``wants_edit``).
_EDIT_WORDS = ("改成", "改为", "换成", "换作", "调成", "调到", "调整为", "调整到",
               "设为", "设成", "放大", "缩小", "加厚", "减薄", "加长", "缩短",
               "加大", "减小", "厚一点", "长一点", "宽一点")
_MATERIAL_WORDS = ("钢", "铝", "铜", "钛", "steel", "aluminum", "aluminium",
                   "copper", "titanium")


def wants_edit(text):
    """Does this free text look like it asks for a parameter change?

    Deliberately generous: ANY digit counts.  The asymmetry is the whole point.
    Spending one extra model call on a sentence that turns out to be a
    compliment costs about two seconds; treating a real edit as a compliment
    costs the entire run.  On 2026-10-28 a reviewer wrote "改成400×100×10" in
    the box next to the Approve button, the run built 300x200x10, meshed it at
    three levels and stopped at the second gate asking to submit a model nobody
    asked for.

    This is a *routing* test, not an interpretation: a True answer says "go read
    this sentence with the model", and the model may still come back with "that
    changes nothing" (a real compliment carrying a number: "the 7092-element
    mesh looks right").  A False answer means the sentence takes the note path.
    """
    t = str(text or "").strip()
    if not t:
        return False
    if any(ch.isdigit() for ch in t):
        return True
    low = t.lower()
    if any(w in low for w in _MATERIAL_WORDS):
        return True
    return any(w in t for w in _EDIT_WORDS)


def add_note(wf, text, point, by="web"):
    """Record something a human said that did not change the run.

    ``wf["notes"]`` existed since knife 2 and was never written: every remark a
    reviewer typed was kept only in the JSONL event stream, so the report, the
    context view and the next reviewer could not see it.  A sentence that is
    read, answered and then dropped is worse than one that is refused.
    """
    text = str(text or "").strip()
    if not text:
        return None
    row = {"text": text, "point": point, "by": str(by or "web"), "at": st.now_iso()}
    wf.setdefault("notes", []).append(row)
    return row


def _norm_decision(reply, meta):
    if isinstance(reply, str):
        reply = {"decision": reply}
    if not isinstance(reply, dict):
        return None
    decision = str(reply.get("decision") or "").strip().lower()
    if decision not in (meta.get("options") or []):
        return None
    out = {"decision": decision,
           "comment": str(reply.get("comment") or "").strip(),
           "by": str(reply.get("by") or "user")}
    if decision == "revise":
        targets = list(meta.get("revise_targets") or [])
        target = str(reply.get("target") or "").strip()
        if target not in targets:
            target = targets[0] if targets else ""
        out["target"] = target
    return out


async def request_hitl(cfg, bus, policy, point, payload, wf=None):
    """Ask a human (or the auto-approve stand-in) to decide at one HITL gate.

    Channels, in order of precedence:
      * ``cfg["confirm_hook"]`` -- async callable wired by the web runner
        (knife 2).  Receives point/token/title/payload/options, returns
        {"decision", "comment", "by", "target"} or a bare decision string.
      * ``cfg["auto_approve"]`` -- CLI regression flag.
      * otherwise: stop safely (the caller maps it to rc 5) -- never guess.
    """
    meta = (policy.get("hitl") or {}).get(point) or {}
    station = "HITL-%s" % point
    token = "%s%06d" % (point, int(time.time() * 1000) % 1000000)
    options = list(meta.get("options") or ["approve", "abort"])
    # Knife 7: the human about to decide gets the run's own history appended --
    # what already ran, what did not, and why.  Appended HERE, not at the three
    # call sites, so a new gate cannot be added without it; and appended to
    # `lines` only, which is the text a person reads.  `payload["card"]` is the
    # frozen card and is never touched (asserted in context_view_selftest by
    # comparing a card produced with and without the view, byte for byte).
    if wf is not None:
        try:
            payload = dict(payload or {})
            payload["lines"] = list(payload.get("lines") or []) + CV.card_lines(wf, policy)
            # Knife 9: what people already said, at the top of every later gate.
            # A remark that was recorded but never shown again is indistinguishable
            # from one that was thrown away -- and the reviewer at the next gate is
            # usually the same person, who should not have to wonder.
            notes = [n for n in (wf.get("notes") or []) if isinstance(n, dict)]
            if notes:
                payload["lines"] = list(payload["lines"]) + [
                    "此前批注（%s，只作记录）：%s" % (n.get("point") or "?", n.get("text") or "")
                    for n in notes[-3:]]
        except Exception as exc:      # a broken view must never block a gate
            bus.emit("notice", level="warn",
                     message="上下文视图生成失败（不影响确认）：%s" % describe_exception(exc))
    bus.emit("hitl.request", point=meta.get("point") or point, station=station,
             title=meta.get("title") or station, token=token, options=options,
             revise_targets=list(meta.get("revise_targets") or []),
             # Knife 9: what the free-text box can actually do HERE.  "edit"
             # means a sentence is a change request (the task card); "note"
             # means the run has already been built from the card and a
             # sentence can only be recorded (pre-submit, report review).  The
             # page says which one it is before the human types, because
             # "try it and find out" is how the 2026-10-28 run happened.
             comment_effect=str(meta.get("comment_effect") or "note"),
             payload=payload)
    decision = None
    hook = cfg.get("confirm_hook")
    if hook is not None:
        try:
            decision = _norm_decision(
                await hook(point=point, token=token, title=meta.get("title") or station,
                           payload=payload, options=options), meta)
        except Exception as exc:
            bus.emit("notice", level="warn", message="confirm hook failed: %s" % exc)
    if decision is None and cfg.get("auto_approve"):
        decision = {"decision": "approve", "comment": "", "by": "auto"}
    if decision is None:
        decision = {"decision": "abort", "comment": "no confirmation channel", "by": "none"}
        bus.emit("notice", level="warn",
                 message="需要人工确认（%s），但当前没有可用的确认通道："
                         "CLI 请加 --auto-approve，网页端刀 2 接通。" % (meta.get("title") or station))
    bus.emit("hitl.resolved", point=meta.get("point") or point, station=station, token=token,
             decision=decision["decision"], comment=decision.get("comment") or "",
             by=decision.get("by") or "user", target=decision.get("target") or "")
    # WHO decided, next to WHAT was decided.  A view that says "批准" without
    # saying whether a person or the --auto-approve stand-in did it would make a
    # regression run look like a reviewed one.
    if wf is not None:
        try:
            (wf.setdefault("flags", {}))["hitl_%s_by" % point] = decision.get("by") or "user"
        except Exception:
            pass
    return decision


# --------------------------------------------------------------------------
# pre-session flow: N1 + N2 + HITL-A (no MCP session, no kernel lock held)
# --------------------------------------------------------------------------
async def prepare(cfg, wf, bus, spec, source, saver=None, policy=None, resumed=False,
                  revision=None):
    """Returns {"action": "continue"} | {"action": "abort", "rc": 5}
    | {"action": "revise", "comment": str}.

    ``revision`` (knife 5) describes what happened to the PREVIOUS card, if the
    reviewer sent one back: ``{"attempt", "error", "changed"}``.  It is display
    only -- it goes into the HITL payload and into ``wf["revisions"]`` so a reader
    can reconstruct the whole edit history, and it never touches the card itself.
    The card is rebuilt from ``spec`` every time, which is what makes "edit one
    field, see the whole thing again" work.
    """
    policy = policy or load_policy()
    saver = saver or Saver(cfg["run_dir"], bus)
    if resumed and (wf.get("flags") or {}).get("hitl_A") == "approve":
        bus.emit("notice", message="[resume] 任务卡此前已确认，跳过 N1/N2/HITL-A。")
        return {"action": "continue"}

    # ---- N1: intent (the parsing itself happened in phase 0) ----
    n1 = (policy.get("nodes") or {}).get("N1") or {}
    _enter(wf, "N1")
    bus.emit("node.enter", node="N1", name=n1.get("name") or "N1",
             kind="llm" if source == "extract" else "det", role="")
    saver(wf)
    try:
        card = build_card(spec, source, policy)
    except KeyError as exc:
        # A request carrying ``step_file`` asks for the IMPORTED family, and a
        # task package that declares no such family cannot run it.  Until now
        # this KeyError escaped prepare() and surfaced as "run_agent_once:
        # KeyError(...)" -- rc 9, a stack trace, and no sentence a person could
        # act on.  Measured 2026-11-10: ticking the browser's CAD toggle on a
        # cube (or a shell tube) hit exactly this.  It is a REFUSAL with a
        # reason, not a crash: say which family is missing and what to do.
        reason = ("这个任务的 CAD 交接件（SolidWorks 建实体 → STEP → 一阶四面体）"
                  "没有配方：%s。取消勾选「CAD 交接件」按原配方跑，"
                  "或换一个支持导入实体的任务（plate_hole）。" % (exc,))
        _exit(wf, "N1", "N12")
        bus.emit("node.exit", node="N1", name=n1.get("name") or "N1",
                 status="fail", elapsed_s=0.0, detail=str(exc)[:300])
        bus.emit("notice", level="warn", message=reason)
        saver(wf)
        return {"action": "abort", "rc": 5}
    # `source` is where the FIRST request came from; `source_now` is where the card
    # on screen came from.  After an edit they differ ("extract" -> "patch"), and
    # overwriting the first one would lose the answer to "what did the user
    # originally ask for" -- which is the question archive.json exists to answer.
    wf["source_now"] = source
    _exit(wf, "N1", "N2")
    bus.emit("node.exit", node="N1", name=n1.get("name") or "N1", status="ok",
             elapsed_s=0.0, detail="spec source=%s" % source)
    saver(wf)

    # ---- N2: validate + freeze the task card ----
    n2 = (policy.get("nodes") or {}).get("N2") or {}
    _enter(wf, "N2")
    bus.emit("node.enter", node="N2", name=n2.get("name") or "N2", kind="det", role="")
    saver(wf)
    if card["task_type"] not in (policy.get("tasks") or {}):
        _exit(wf, "N2", "N12")
        bus.emit("node.exit", node="N2", name=n2.get("name") or "N2", status="fail",
                 elapsed_s=0.0, detail="task_type not in the workflow package table")
        bus.emit("notice", level="warn",
                 message="工作流引擎暂不支持 task_type=%s（可用：%s）。"
                         % (card["task_type"],
                            ", ".join(sorted((policy.get("tasks") or {}).keys()))))
        saver(wf)
        return {"action": "abort", "rc": 5}
    errs = _card_errors(card)
    if errs:
        _exit(wf, "N2", "N12")
        bus.emit("node.exit", node="N2", name=n2.get("name") or "N2", status="fail",
                 elapsed_s=0.0, detail="; ".join(errs))
        bus.emit("notice", level="warn", message="任务卡校验失败：%s" % "; ".join(errs))
        saver(wf)
        return {"action": "abort", "rc": 5}
    wf["task_card"] = card      # frozen: read-only from here on
    _exit(wf, "N2", "HITL-A")
    bus.emit("node.exit", node="N2", name=n2.get("name") or "N2", status="ok",
             elapsed_s=0.0, detail="card frozen")
    saver(wf)

    # ---- HITL-A: task card confirmation ----
    payload = {"card": card, "lines": card_lines(card)}
    # Knife 5: a hint from earlier runs of the SAME geometry and material,
    # appended to the text a HUMAN reads.  It never enters `card`: the card's
    # criteria are what this run will be judged against, and a remembered number
    # must not be able to move them.  (workflow_selftest asserts exactly that.)
    try:
        hint = KB.card_lines(KB.lookup(spec, (policy or {}).get("knowledge_dir")))
        if hint:
            payload["lines"] = list(payload["lines"]) + hint
    except Exception as exc:      # a broken hint is not a reason to block a run
        bus.emit("notice", level="warn", message="知识库读取失败（不影响本次运行）：%s"
                                                 % describe_exception(exc))
    if revision:
        wf.setdefault("revisions", []).append(dict(revision))
        # Two readers, two channels: `lines` is the console/transcript text, the
        # structured key is for the browser (it highlights the changed fields).
        payload["revision"] = revision
        extra = []
        if revision.get("error"):
            extra.append("上次修改未生效：%s（下面是当前卡片，请重新批注）"
                         % revision["error"])
        else:
            # `lines` is the human diff ("pressure 10 MPa -> 5 MPa"); `changed` is
            # the bare field list, used when the caller had no numbers to show.
            diff = revision.get("lines") or revision.get("changed") or []
            if diff:
                extra.append("本次改动：%s" % "，".join(diff))
        if revision.get("note"):
            # The model's one-line answer to a note that was a QUESTION, not an
            # edit.  Without this the reviewer sees an identical card and cannot
            # tell whether their question was even read.
            extra.append("批注回复：%s" % revision["note"])
        payload["lines"] = list(payload["lines"]) + extra
    decision = await request_hitl(cfg, bus, policy, "A", payload, wf=wf)
    # Knife 9: the button no longer decides alone.  Writing "改成400×100×10" in
    # the box and pressing Approve used to record a cheerful "approve" with the
    # sentence kept as decoration, and the run went on to build the dimensions
    # nobody asked for.  A sentence that asks for a change IS a change request,
    # whichever button was pressed; ignoring it is not a decision, it is a bug.
    # Pure remarks ("the mesh looks fine") fall through to approve below, with
    # the text stored in `notes` so it is neither executed nor lost.
    if decision["decision"] == "approve" and wants_edit(decision.get("comment")):
        wf["node"] = "HITL-A"
        wf["node_done"] = False
        saver(wf)
        return {"action": "revise", "comment": decision["comment"],
                "from_approve": True}
    wf["flags"]["hitl_A"] = decision["decision"]
    if decision["decision"] == "approve":
        if decision.get("comment"):
            add_note(wf, decision["comment"], "task_card", decision.get("by"))
            bus.emit("notice",
                     message="批注已记录为备注（没有读出要改的参数）：%s" % decision["comment"])
        _exit(wf, "HITL-A", "N3")
        saver(wf)
        return {"action": "continue"}
    if decision["decision"] == "revise":
        wf["node"] = "HITL-A"
        wf["node_done"] = False
        saver(wf)
        return {"action": "revise", "comment": decision.get("comment") or ""}
    _exit(wf, "HITL-A", "N12")
    bus.emit("notice",
             message="任务卡未通过确认（%s），运行终止；未创建任何 Abaqus 模型。"
                     % decision["decision"])
    saver(wf)
    return {"action": "abort", "rc": 5}


# --------------------------------------------------------------------------
# station loop: hop + context
# --------------------------------------------------------------------------
class Hop(object):
    """One station transition: where to go next, or the run's exit code."""

    __slots__ = ("next", "rc", "status", "detail")

    def __init__(self, next=None, rc=None, status="ok", detail=""):
        self.next = next
        self.rc = rc
        self.status = status
        self.detail = detail


class _Ctx(object):
    """Everything a station body may touch (scripted calls + hop helpers)."""

    def __init__(self, cfg, session, tracer, bus, wf, harness, policy, saver,
                 cancel_check=None, cad_runner=None):
        self.cfg = cfg
        self.session = session
        self.tracer = tracer
        self.bus = bus
        self.wf = wf
        self.harness = harness
        self.policy = policy
        self.saver = saver
        self.cancel_check = cancel_check
        # Knife 18: how the modelling stations reach SolidWorks.  Injected
        # rather than imported, because opening a CAD session needs the MCP
        # transport that lives in the caller -- and because a station that
        # cannot be given a backend must still record "skipped, no backend"
        # instead of failing to import.
        self.cad_runner = cad_runner
        self.node = "N3"
        self.node_cfg = {}
        self.blocks = 0
        self.errors = 0

    # ---- paths / spec ----------------------------------------------------
    @property
    def run_dir(self):
        return Path(self.cfg["run_dir"])

    @property
    def spec(self):
        return (self.wf.get("task_card") or {}).get("params") or {}

    def code(self, template_key, extra=None):
        """Resolve a scripted chunk, package first.

        `plate_hole_hex.mesh` wins over `mesh`; a package that only overrides
        part of the recipe inherits the rest.  Tokens come from the spec, the
        task package's `names` block and any `extra` values the station passes.
        The task's mesh preset also publishes ELEM/TECH/ALGO so a mesh chunk
        never spells an element family out.
        """
        tpl = CODE.get("%s.%s" % (self.package, template_key))
        if tpl is None:
            tpl = CODE[template_key]
        merged = dict(extra or {})
        # Knife 7: `level_recipe`, not `mesh_recipe`.  The level's seed/arc scale
        # has to reach the renderer, but it must NOT reach `_calibration_state`
        # (which reads `mesh_recipe` to decide whether a repair moved the mesh off
        # the calibrated recipe -- a level scale is not a repair).
        recipe = self.level_recipe
        preset = recipe.get("preset") or {}
        if preset:
            merged.setdefault("ELEM", str(preset.get("elem_type") or "C3D20R"))
            merged.setdefault("TECH", str(preset.get("technique") or "STRUCTURED"))
            merged.setdefault("ALGO", str(preset.get("algorithm") or "DEFAULT"))
        merged.setdefault("SHAPE", recipe.get("elem_shape") or "HEX")
        desc = str(self.task_entry.get("job_desc") or "")
        if desc:
            merged.setdefault("JOB_DESC", desc)
        # Knife 7: every chunk names its job after the CURRENT level.  One
        # setdefault here is why submit / extract / crosscheck / odb paths needed
        # no level awareness of their own.
        merged.setdefault("JOB", self.job_name)
        merged.setdefault("JOB_STEM", str(self.names.get("job") or "CubeAgent"))
        # Absolute memory request.  The Abaqus default is 90% of PHYSICAL memory,
        # which a shared workstation cannot honour while CAE itself holds a large
        # session: pre.exe then dies with "THE REQUESTED MEMORY CANNOT BE
        # ALLOCATED" before the solver starts (2026-10-26, hex_run2).
        merged.setdefault("JOB_MEM_MB", str(self.memory_mb))
        merged.setdefault("JOB_NUM_CPUS", str(int(self.policy.get("job_num_cpus") or 1)))
        merged.setdefault("JOB_NUM_DOMAINS", str(int(self.policy.get("job_num_domains") or 1)))
        # Mesh-scale overrides.  ``_fill`` applies `extra` AFTER its own values, so
        # putting SEED / SEED_ARC here is the whole implementation -- the mesh
        # chunks stay untouched (verified: _fill does values.update(extra) last).
        # Knife 7: this is also where a mesh LEVEL changes the seed, because the
        # level's scale arrives already folded into `recipe` by `level_recipe`.
        scale = float(recipe.get("seed_scale") or 1.0)
        arc_scale = float(recipe.get("arc_scale") or 1.0)
        if abs(scale - 1.0) > 1e-12 or abs(arc_scale - 1.0) > 1e-12 \
                or not recipe.get("arc_refine", True):
            part, arc = _seed_values(self.spec, recipe)
            if part is not None:
                merged.setdefault("SEED", _num(part))
            if arc is not None:
                merged.setdefault("SEED_ARC", _num(arc))
        l1 = (((self.task_entry.get("verification") or {}).get("levels") or {})
              .get("L1") or {})
        merged.setdefault("L1_SET", str(l1.get("set") or "BOTTOM"))
        _comp = str(l1.get("component") or "RF3").strip()
        _last = _comp[-1:]
        merged.setdefault("L1_IDX", str(int(_last) - 1) if _last.isdigit() else "2")
        rendered = _fill(tpl, self.spec, self.run_dir, extra=merged, names=self.names)
        # A single non-ASCII character ANYWHERE in a kernel chunk takes the whole
        # bridge down, and what the client sees is
        # "socket closed before a complete message was received" -- 1.3 s, no
        # traceback, no mention of the chunk.  Measured 2026-11-09: five Chinese
        # characters in a comment (position 663-667 of the rendered chunk) did
        # exactly that, six times in a row, while the kernel ran every statement
        # correctly.  Mechanism: after sendCommand has already succeeded, the
        # plugin logs `str(code)` on a Python-2 unicode and dies on the first
        # non-ASCII character; the error reply then dies on the same encoding.
        # So the check belongs HERE, before any traffic, and it names the offset.
        for _idx, _ch in enumerate(rendered):
            if ord(_ch) > 127:
                raise ValueError(
                    "kernel chunk %r must be pure ASCII: non-ASCII at %d (%r)"
                    % (template_key, _idx, rendered[_idx:_idx + 12]))
        return rendered

    # ---- task package -----------------------------------------------------
    @property
    def task_entry(self):
        """The policy entry for this task, with the discretisation family folded in.

        Knife 14 moved this from "read the policy" to "read the policy for the
        family this request asks for", which is why every station below
        (N3's import-or-script branch, N5a's level loop, N5's mesh gate, N9's
        study judgement) sees one consistent entry without a single new read.
        """
        return entry_for(self.spec, self.policy)

    @property
    def family(self):
        """``"hex"`` or ``"tet"`` -- the shape of the discretisation, not the task."""
        return family_of(self.spec)

    @property
    def package(self):
        return self.task_entry.get("package") or "cube"

    @property
    def names(self):
        return dict(self.task_entry.get("names") or {})

    @property
    def job_name(self):
        """The package's job stem plus the level tag, for every on-disk file.

        Falls back to the cube's historical name so a package that omits `names`
        keeps working; every station that touches a solver file must go through
        this property rather than spelling the name out (that leak cost us a full
        run: the plate job finished as PlateHoleHex while N7 polled CubeAgent.sta).

        Knife 7 appends ``_M1/_M2/_M3`` from the level loop.  Doing it HERE is
        the whole implementation of "one job per level": submit, monitor,
        diagnose, extract, cleanup, crosscheck and the ``.sta`` poll all read
        this property, so none of them needed to learn about levels.  With no
        study in the run (loop engine, old checkpoints, single-level package)
        the name is byte-identical to pre-knife-7.
        """
        stem = str(self.names.get("job") or "CubeAgent")
        tag = self.level_tag
        return ("%s_%s" % (stem, tag)) if tag else stem

    # ---- knife 7: the level loop ----------------------------------------
    @property
    def study(self):
        """The three-level study state, created on first touch.

        Kept in the checkpoint (``wf["study"]``) rather than on ``self``: the
        loop position has to survive a kill, and a memory attribute does not.

        "First touch" includes the first ``job_name`` read, because ``level_tag``
        goes through here.  So a package that declares ``mesh_levels`` starts on
        its coarse level (index 0) even before N3 runs.  That is intended: every
        station that names a solver file should name the level it is working on.
        A package that declares no levels gets ``tags: []`` and therefore the
        bare historical job name.
        """
        wf = self.wf
        if not isinstance(wf, dict):
            # No checkpoint yet (unit tests, a card-only path).  Answer "no loop"
            # instead of crashing: `level_tag` goes through here on every
            # `job_name` read, so raising would take out the plainest call.
            return {"tags": [], "index": 0, "phase": "mesh", "reference": None,
                    "rows": {}, "verdict": None, "family_restarts": 0}
        stt = wf.get("study")
        if not isinstance(stt, dict):
            levels = list(self.task_entry.get("mesh_levels") or [])
            ref = None
            for lvl in levels:
                if lvl.get("reference"):
                    ref = lvl.get("tag")
            stt = {"tags": [lvl.get("tag") for lvl in levels],
                   "index": 0,
                   "phase": "mesh",
                   "reference": ref or (levels[0].get("tag") if levels else None),
                   "rows": {},
                   "verdict": None,
                   "family_restarts": 0}
            wf["study"] = stt
        return stt

    @property
    def level_tag(self):
        """The tag of the level the loop is on, or '' when there is no loop.

        The discriminator is "does the checkpoint carry a study", NOT "does the
        package declare levels".  Declaring levels is not the same as running
        them: a card-only path, a unit test or a resume of a pre-knife-7
        checkpoint must keep the historical job name, because the files on disk
        are named that way.  ``study`` is created by N3's reset / N5a and by
        nothing else, so the key's presence IS "the loop has started".
        """
        stt = self.wf.get("study")
        if not isinstance(stt, dict):
            return ""
        tags = stt.get("tags") or []
        idx = int(stt.get("index") or 0)
        if not tags:
            return ""
        return str(tags[idx]) if 0 <= idx < len(tags) else ""

    @property
    def level(self):
        """The level declaration (tag / seed_scale / arc_scale / reference)."""
        tag = self.level_tag
        for lvl in (self.task_entry.get("mesh_levels") or []):
            if lvl.get("tag") == tag:
                return dict(lvl)
        return {}

    @property
    def reference_tag(self):
        """The level the calibrated reference values describe (M1 cube / M2 plate)."""
        return (self.study.get("reference") or "") if self.level_tag else ""

    @property
    def finest_tag(self):
        """The last level -- L1 and L4 are pinned to it (plan section 2.6).

        Deliberately does NOT depend on ``level_tag``: the settling station runs
        after the loop has advanced past the last level, and a cursor-derived
        answer became "" exactly there.  That made ``job_name`` fall back to the
        bare stem, so the bypass reader looked for an ODB that never existed
        (``PlateHoleHex.odb`` instead of ``PlateHoleHex_M3.odb``).  An empty
        study still returns "", so single-level packages are unaffected.
        """
        stt = self.study
        tags = stt.get("tags") or []
        if not tags:
            return ""
        return str(tags[-1])

    @property
    def is_reference_level(self):
        return bool(self.level_tag) and self.level_tag == self.reference_tag

    @property
    def is_finest_level(self):
        return bool(self.level_tag) and self.level_tag == self.finest_tag

    @property
    def level_recipe(self):
        """The mesh recipe with THIS level's scale folded in.

        Kept separate from ``mesh_recipe`` on purpose: ``_calibration_state``
        reads ``mesh_recipe`` to answer "did a repair move the mesh off the
        calibrated recipe", and if the level scale lived in there every level
        except the reference would look repaired.  So the level scaling is
        applied by the renderer and by the mesh report, never by the recipe.

        Knife 12b: when N5a resolved this level onto an element-count target it
        writes ``seed_factor`` into the study row, and that wins over the
        declared multiplier -- but only for the seed/arc scale.  The recipe
        itself is untouched, so the calibration question above still has exactly
        the answer it had before.
        """
        recipe = dict(self.mesh_recipe)
        lvl = self.level
        tag = lvl.get("tag")
        try:
            declared_seed = float(lvl.get("seed_scale") or 1.0)
            declared_arc = float(lvl.get("arc_scale") or lvl.get("seed_scale") or 1.0)
        except (TypeError, ValueError):
            declared_seed = declared_arc = None
        resolved = None
        if tag:
            row = (self.study.get("rows") or {}).get(tag) or {}
            factor = row.get("seed_factor")
            if factor:
                resolved = float(factor)
        if declared_seed is not None:
            try:
                level_seed = resolved if resolved is not None else declared_seed
                # The arc keeps the level's declared ratio to the global seed:
                # on the plate they are equal, so a re-aimed level scales both.
                ratio = (declared_arc / declared_seed) if declared_seed else 1.0
                recipe["seed_scale"] = float(recipe.get("seed_scale") or 1.0) * level_seed
                recipe["arc_scale"] = float(recipe.get("arc_scale") or 1.0) \
                    * level_seed * ratio
            except (TypeError, ValueError):
                pass
        recipe["level"] = tag
        recipe["level_reference"] = bool(lvl.get("reference"))
        recipe["level_expected_elements"] = lvl.get("expected_elements")
        return recipe

    @property
    def n4b_preset(self):
        key = self.task_entry.get("mesh_preset")
        return ((self.policy.get("n4b_presets") or {}).get(key) or {})

    @property
    def mesh_recipe(self):
        """The recipe a render should use: policy preset folded under any repair."""
        return _effective_recipe(self.task_entry,
                                 self.policy.get("n4b_presets"),
                                 self.wf.get("repair"))

    @property
    def memory_mb(self):
        """Solver memory for the next submit: the repair value wins over policy.

        Absolute megabytes, never a percentage -- a percentage bakes the state of
        this machine into the job definition and pre.exe then cannot allocate even
        256 MB while CAE holds a large session (2026-10-26 incident).
        """
        val = (self.wf.get("repair") or {}).get("job_memory_mb")
        if val is None:
            val = self.policy.get("job_memory_mb")
        try:
            return int(val or 2048)
        except (TypeError, ValueError):
            return 2048

    def check_cancel(self):
        if self.cancel_check is not None and self.cancel_check():
            raise asyncio.CancelledError()

    # ---- one scripted tool call (same pipeline as the loop engine) -------
    async def call(self, name, args):
        import cae_agent as A          # lazy import: cae_agent imports this module
        # Knife 6: a stop is honoured between kernel commands, not only between
        # stations.  This is only defensible because every station is now
        # re-entrant: an interrupt can land with half a station's work committed,
        # and the resume has to reconcile or rebuild rather than assume "this
        # station never ran".  Before knife 6 this line would have produced
        # half-built models the station then duplicated.
        self.check_cancel()
        self.wf["step"] = int(self.wf.get("step") or 0) + 1
        step = self.wf["step"]
        call_id = "wf_%s_%d" % (self.node.replace("-", "").lower(), step)
        tc = {"id": call_id, "type": "function",
              "function": {"name": name, "arguments": json.dumps(args)}}
        content, ok, tag = await A.run_one_tool_call(
            self.cfg, self.session, tc, self.tracer, step,
            bus=self.bus, call_id=call_id, harness=self.harness)
        if tag == "BLOCKED":
            self.blocks += 1
        if not ok:
            self.errors += 1
        return content, ok, tag

    # ---- hop helpers ------------------------------------------------------
    def fail(self, message, target=None):
        """Failure hop: honor the station's self-correction budget, else on_fail."""
        node = self.node
        on_fail = self.node_cfg.get("on_fail") or {}
        if target is None:
            budget = int(on_fail.get("self_retry") or 0)
            used = int((self.wf.setdefault("node_retries", {}) or {}).get(node, 0))
            if budget and used < budget:
                self.wf["node_retries"][node] = used + 1
                self.bus.emit("notice", level="warn",
                              message="[%s] %s -> 自纠错重试 %d/%d"
                                      % (node, message, used + 1, budget))
                return Hop(next=node, status="retry", detail=message)
            target = on_fail.get("target") or "N12"
        return Hop(next=target, status="fail", detail=message)

    def retry_back(self, target, counter, detail):
        """Counted reflow (mesh/solve): over the cap -> N12, else back to target."""
        cap = caps(counter, self.policy)
        cur = int((self.wf.get("retry") or {}).get(counter, 0)) + 1
        if cur > cap:
            self.bus.emit("notice", level="warn",
                          message="[%s] %s 回炉次数已达上限 (%d)，转 N12。"
                                  % (self.node, counter, cap))
            return Hop(next="N12", status="fail",
                       detail="%s retries exhausted (%d): %s" % (counter, cap, detail))
        self.wf["retry"][counter] = cur
        self.bus.emit("notice", level="warn",
                      message="[%s] 回炉 %s=%d/%d -> %s（%s）"
                              % (self.node, counter, cur, cap, target, detail))
        return Hop(next=target, status="retry", detail=detail)

    # ---- repair ladder (knife 4) -----------------------------------------
    def repair_current(self):
        """The state a repair plan is computed against."""
        recipe = self.mesh_recipe
        seed, arc = _seed_values(self.spec, recipe)
        return {"preset": recipe.get("preset_key"), "seed": seed, "seed_arc": arc,
                "memory_mb": self.memory_mb,
                "elem_type": (recipe.get("preset") or {}).get("elem_type")}

    def apply_repair(self, plan):
        """Write a plan's parameters into ``wf["repair"]``.

        The plan's ``changes`` list is what a human reads; ``params`` is what the
        machine applies.  They are separate on purpose: "seed 3.0 -> 2.1" is
        legible, while the state actually stores the factor 0.7 so two repairs
        cannot compound into something nobody declared.
        """
        action = plan.get("action")
        params = plan.get("params") or {}
        rep = self.wf.setdefault("repair", {})
        before = dict(rep)
        if action == "preset":
            _to = params.get("to")
            # Knife 17: a repair may not move a shell run onto a solid recipe.
            # The part has faces and no cells, so setMeshControls(regions=
            # part.cells) would raise on an empty sequence and setElementType
            # would reject C3D20R -- i.e. the rung would fail in the kernel with
            # a message about geometry, four stations away from the policy line
            # that asked for it, and the ladder would spend its budget learning
            # something it can know here.  Refused as a rung, not as a failure:
            # the next rung may still be a seed retune, which is legitimate.
            _target = ((self.policy.get("n4b_presets") or {}).get(_to) or {})
            _shape = str(_target.get("elem_shape") or "HEX").upper()
            if self.family == "shell" and _shape != "SHELL":
                self.bus.emit(
                    "notice", level="warn",
                    message="[%s] 修复档 target=%s 的单元族是 %s，而本次是壳族："
                            "壳部件只有面没有体，换实体 preset 必然在网格站失败。"
                            "该档不应用，按原配方重试一次。" % (self.node, _to, _shape))
                return {"applied": False, "why": "preset %s is %s, family is shell"
                        % (_to, _shape)}
            rep["mesh_preset"] = _to
            # A preset switch replaces the whole recipe.  Leaving an earlier
            # seed_scale in place would silently compound "rung 1 preset" with
            # "rung 2 scale" and produce a mesh no rung ever described.
            for key in ("seed_scale", "arc_scale", "arc_refine"):
                rep.pop(key, None)
        elif action == "seed_scale":
            if params.get("seed") is not None:
                rep["seed_scale"] = float(params["seed"])
            if params.get("arc") is not None:
                rep["arc_scale"] = float(params["arc"])
        elif action == "memory_mb":
            rep["job_memory_mb"] = int(params.get("value"))
        elif action == "step_control":
            rep["step"] = {"initial_inc": params.get("initial_inc"),
                           "min_inc": params.get("min_inc"),
                           "stabilize": bool(params.get("stabilize"))}
        elif action == "wait":
            rep["wait_s"] = float(params.get("seconds") or 0.0)

        entry = {"ts": st.now_iso(), "station": self.node,
                 "kind": plan.get("kind"), "action": action,
                 "attempt": plan.get("attempt"),
                 "changes": plan.get("changes") or [],
                 "why": plan.get("why"),
                 "calibration_impact": plan.get("calibration_impact"),
                 "applicable": plan.get("applicable")}
        log = self.wf.setdefault("repair_log", [])
        log.append(entry)
        limit = int((self.policy.get("repair") or {}).get("log_limit") or 20)
        if len(log) > limit:
            del log[:-limit]
        if plan.get("applicable"):
            self.bus.emit("notice", level="warn",
                          message="[%s] 修复 %s/%s：%s（%s）"
                                  % (self.node, plan.get("kind"), action,
                                     "; ".join("%s %s -> %s" % (c.get("field"),
                                                                c.get("from"), c.get("to"))
                                               for c in (plan.get("changes") or [])) or "-",
                                     plan.get("why") or "-"))
        else:
            self.bus.emit("notice", level="warn",
                          message="[%s] 修复阶梯已用尽（%s）：按原样重试一次。"
                                  % (self.node, plan.get("why") or "-"))
        return before

    # ---- knife 7: level-loop actions -------------------------------------
    def reset_study(self, reason=""):
        """Forget every measured level.  Called whenever the mesh is invalidated.

        The rigid rule from the plan: any hop that rebuilds the mesh (N3, a
        reviewer edit that reaches modelling or meshing, a material/BC change
        that demands a rebuild, a repair that changes the mesh) resets the loop.
        Without it the study would mix levels from two different discretisation
        families and the computed order would be meaningless -- the numbers would
        still look plausible, which is the dangerous part.

        A package that declares no levels keeps ``study`` at None, so its job
        names, artefacts and reports stay byte-identical to pre-knife-7.
        """
        if not (self.task_entry.get("mesh_levels") or []):
            self.wf["study"] = None
            return False
        stt = self.study
        had = bool(stt.get("rows"))
        stt["index"] = 0
        stt["rows"] = {}
        stt["verdict"] = None
        stt["phase"] = "mesh"
        if had:
            self.bus.emit("notice", level="warn",
                          message="[%s] 三档数据已作废（%s）：重新从 M1 开始量。"
                                  % (self.node, reason or "网格已失效"))
        return had

    def _repair_pollutes_family(self, plan):
        """True when applying this repair in place would corrupt the family.

        A repair that changes the mesh is only meaningful if all three levels
        share it.  Applied at level 2 it would leave M1 from the old recipe and
        M3 from the new one, and the "order" would then be the difference
        between two unrelated meshes.  Such a repair must restart the family.
        """
        stt = self.wf.get("study")
        if not isinstance(stt, dict) or int(stt.get("index") or 0) == 0:
            return False
        if not (stt.get("rows") or {}):
            return False
        return plan.get("action") in ("preset", "seed_scale")

    def level_missing(self, why):
        """Record the current level as missing and continue with the next one.

        Used when a NON-reference level cannot produce numbers (its solve died,
        or the ODB would not open after every retry).  The plan is explicit that
        this is "evidence insufficient", not "the answer is wrong": the ladder
        caps at L1 and the run still exits 0.  The reference level never takes
        this path -- there the criteria have nothing to compare against, so a
        human decides (rc 5).
        """
        tag = self.level_tag
        if not tag:
            return None
        (self.study.setdefault("rows", {})).setdefault(tag, {}).update(
            {"tag": tag, "ok": False, "job": self.job_name, "why": why,
             "reference": self.is_reference_level})
        self.bus.emit("notice", level="warn",
                      message="[%s] %s 记为缺失：%s。收敛趋势将因此无法建立。"
                              % (self.node, tag, why))
        return Hop(next="N9a", status="fail", detail="level %s missing: %s" % (tag, why))

    def family_restart(self, plan, detail):
        """Re-run all three levels with the repaired recipe, or give up.

        Budget is one restart per run: a second one means the repair ladder is
        guessing, and guessing with three solves per guess is exactly how a
        30-second job becomes a 10-minute one.
        """
        cap = caps("family_restart", self.policy)
        cur = int((self.wf.get("retry") or {}).get("family_restart", 0)) + 1
        if cur > cap:
            self.bus.emit("notice", level="warn",
                          message="[%s] 整族重跑已达上限 (%d)，转 N12。" % (self.node, cap))
            return Hop(next="N12", status="fail",
                       detail="family_restart exhausted (%d): %s" % (cap, detail))
        self.wf.setdefault("retry", {})["family_restart"] = cur
        self.apply_repair(plan)
        self.reset_study("修复改动网格，整族重跑 %d/%d" % (cur, cap))
        self.bus.emit("notice", level="warn",
                      message="[%s] 该修复会改动网格，不能在档内就地应用："
                              "按新配方从 N3 整族重跑（%d/%d）。"
                              % (self.node, cur, cap))
        return Hop(next="N3", status="retry", detail=detail)

    async def repair_and_retry(self, diag, detail):
        """Counted reflow that also changes something.

        ``retry_back`` alone increments a counter and hops back to the same
        station: same input, same result, one budget burnt.  This wraps it -- pick
        the rung for the counter value about to be consumed, apply it, then hand
        over to ``retry_back`` so the cap stays in exactly one place.

        Order matters: the cap is checked BEFORE the repair is applied, so a run
        that is out of budget leaves no half-applied change behind (a selftest
        asserts repair_log does not grow in that case).
        """
        diag = diag or {}
        counter, target = diag.get("counter"), diag.get("target")
        if not counter or not target:
            return Hop(next=target or "N12", status="fail", detail=detail)
        cap = caps(counter, self.policy)
        nxt = int((self.wf.get("retry") or {}).get(counter, 0)) + 1
        if nxt > cap:
            return self.retry_back(target, counter, detail)
        plan = FM.plan_repair(diag, nxt, self.policy, current=self.repair_current())
        if self._repair_pollutes_family(plan):
            # The cap above was charged to the level's counter; this path spends
            # a different budget (whole-family restarts) and returns on its own.
            return self.family_restart(plan, detail)
        self.apply_repair(plan)
        if plan.get("action") == "wait":
            secs = float((plan.get("params") or {}).get("seconds") or 0.0)
            if secs > 0:
                self.bus.emit("notice",
                              message="[%s] 等待 %.0fs 后原样重提（令牌队列，不动参数）"
                                      % (self.node, secs))
                await asyncio.sleep(secs)
        return self.retry_back(target, counter, detail)

    def add_artifact(self, rel_name):
        path = self.run_dir / rel_name
        entry = {"name": rel_name, "path": path.as_posix()}
        try:
            entry["bytes"] = path.stat().st_size
        except OSError:
            entry["bytes"] = None
        arts = self.wf.setdefault("artifacts", [])
        for old in arts:
            if old.get("name") == rel_name:
                old.update(entry)
                return entry
        arts.append(entry)
        return entry


# --------------------------------------------------------------------------
# station bodies (knife 1: cube_compression package)
# --------------------------------------------------------------------------
async def _readback_gate(ctx, kind, content):
    """Compare a chunk's readback dict against the package's expectations.

    Expectations come from workflow_policy tasks.<t>.readback.<kind>, so a new
    task package declares its own geometry signature instead of editing nodes.
    Returns an error string, or "" when the readback matches.
    """
    expect = (ctx.task_entry.get("readback") or {}).get(kind) or {}
    rv = _rv(content)
    bad = ["%s: expected %s, got %s" % (k, v, rv.get(k))
           for k, v in sorted(expect.items()) if rv.get(k) != v]
    if bad:
        return "%s readback unexpected (%s)" % (kind, "; ".join(bad))
    return ""


def _git_describe(head, changed):
    """``abc1234`` when the tree matches HEAD, ``abc1234+dirty(N)`` when not.

    A bare hash is a lie whenever the working tree has edits: the run would be
    pinned to a commit whose code it never executed, and the environment
    fingerprint is the one place a reader looks to answer "which code made this
    number?".  Pure so the selftest can pin both branches.
    """
    return "%s+dirty(%d)" % (head, changed) if changed else head


def _git_short():
    """Short HEAD hash, or a plain reason why there is none.

    ``None`` used to mean both "not a repo" and "git blew up"; a run pinned to
    an unpinned tree should say so out loud, because the environment
    fingerprint is otherwise unable to name the code that produced the result.

    ``-uno`` on the status call is deliberate: this tree regenerates run
    outputs (``runs/*/*.md``, spec JSON) on every acceptance pass, and counting
    those would leave the flag permanently lit, which destroys the signal.  The
    question being answered is "does HEAD fully describe the tracked code that
    ran?", not "is the working directory tidy?".
    """
    try:
        if not (HERE.parent / ".git").exists():
            return "no-repo (tree is not under version control)"
        import subprocess
        root = str(HERE.parent)
        out = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5)
        head = (out.stdout or "").strip()
        if not head:
            return "no-head (repository has no commit yet)"
        st = subprocess.run(["git", "-C", root, "status", "--porcelain", "-uno"],
                            capture_output=True, text=True, timeout=5)
        changed = len([ln for ln in (st.stdout or "").splitlines() if ln.strip()])
        return _git_describe(head, changed)
    except Exception as exc:                             # noqa: BLE001 - recorded
        return "git-error: %s" % exc


def _harness_policy_version():
    try:
        hp = json.loads((HERE / "harness_policy.json").read_text(encoding="utf-8"))
        return hp.get("version")
    except (OSError, ValueError):
        return None


async def _capture_env(ctx):
    """Record the environment fingerprint once per run (knife 3.5).

    A run is only reproducible against a known environment: version, host,
    policy revisions and the job arguments we pinned.  Failing to read the
    kernel half is a warning, never a station failure.
    """
    pol = ctx.policy
    host = {"python": platform.python_version(),
            "platform": platform.platform(),
            "cpus": os.cpu_count(),
            "git": _git_short()}
    kernel = {}
    content, ok, _tag = await ctx.call("run_python", {"code": ctx.code("env_fingerprint")})
    if ok:
        kernel = _read_json_artifact(ctx, "env.json") or _rv(content) or {}
        if (ctx.run_dir / "env.json").is_file():
            ctx.add_artifact("env.json")
    else:
        ctx.bus.emit("notice", level="warn",
                     message="[N3] 环境指纹采集失败（不影响分析）：%s" % _head(content))
    ctx.wf["env"] = {
        "host": host,
        "kernel": kernel,
        "job": {"memory_mb": int(pol.get("job_memory_mb") or 2048),
                "num_cpus": int(pol.get("job_num_cpus") or 1),
                "num_domains": int(pol.get("job_num_domains") or 1),
                "precision": "SINGLE (abaqus default, deliberately not overridden)"},
        "policy": {"workflow": pol.get("version"),
                   "harness": _harness_policy_version()},
        "captured": st.now_iso()}
    kv = ((kernel or {}).get("abaqus") or {})
    ctx.bus.emit("notice",
                 message="[N3] 环境指纹: Abaqus %s (source=%s), %s, %s CPU, job %s CPU/%s domain"
                         % (kv.get("value") or "?", kv.get("source") or "?",
                            (kernel or {}).get("kernel_python") or host["python"],
                            host["cpus"], ctx.wf["env"]["job"]["num_cpus"],
                            ctx.wf["env"]["job"]["num_domains"]))


async def node_n3(ctx):
    """几何建模: rundir + _quiet + fresh model, part, instance, sets, surface."""
    content, ok, tag = await ctx.call("run_python", {"code": ctx.code("setup")})
    if not ok:
        return ctx.fail("setup chunk failed (%s)" % _head(content))
    # Knife 7: a fresh model means every level measured so far is gone.  The
    # setup chunk has just swept the whole job family (<stem> and <stem>_M<n>)
    # off the disk, so the checkpoint must agree with the disk -- a stale row
    # would let N9b compare M1-from-family-A with M3-from-family-B.
    ctx.reset_study("N3 重建模型")
    # The kernel working directory is pinned ONCE per run, in ``_pin_workdir``
    # (before the station loop).  It used to be pinned here instead, which is
    # why every run that resumed after N3 went on solving in the previous run's
    # directory -- see KNIFE6_REPORT.md section 3.1.
    await _capture_env(ctx)
    # Knife 14: two ways to get a solid, and the run does one of them.
    # A request carrying step_file came from the CAD pre-stage, so the part is
    # IMPORTED (no sketch exists to replay).  Everything else replays the
    # scripted builder that carries the published calibration.  Both chunks end
    # with the same readback keys, so the gate below is unchanged and a family
    # that produced a different solid fails it either way.
    #
    # Knife 17 makes the test "is this the TETRAHEDRAL family" rather than "is
    # this not hex".  A shell request also carries a step_file (the CAD stage
    # proves the solid), but a shell has no thickness to import -- its part is a
    # mid-surface built from the spec.  Testing `family != "hex"` sent it to
    # import_step and would have modelled the OUTER FACE of the tube as a shell,
    # which is a 1000 mm surface where the answer needs the 997.5 mm one.
    if ctx.family == "tet":
        content, ok, tag = await ctx.call("run_python", {"code": ctx.code("import_step")})
        if not ok:
            return ctx.fail("import_step chunk failed (%s)" % _head(content))
    else:
        content, ok, tag = await ctx.call("run_python", {"code": ctx.code("part")})
        if not ok:
            return ctx.fail("part chunk failed (%s)" % _head(content))
    err = await _readback_gate(ctx, "part", content)
    if err:
        return ctx.fail(err)
    # Taken from the PART chunk, before the assembly call overwrites `content`:
    # this is the only place in the run that has the imported solid's own
    # numbers, and the archive has to carry them.
    part_rv = _rv(content)
    content, ok, tag = await ctx.call("run_python", {"code": ctx.code("assembly")})
    if not ok:
        return ctx.fail("assembly chunk failed (%s)" % _head(content))
    err = await _readback_gate(ctx, "assembly", content)
    if err:
        return ctx.fail(err)
    # a fresh model invalidates everything downstream of geometry
    ctx.wf["mesh_report"] = None
    ctx.wf["bc_summary"] = None
    names = ctx.names
    ctx.wf["model_ref"] = {"model": names.get("model"), "part": names.get("part"),
                           "instance": names.get("instance"),
                           "package": ctx.package, "units": ctx.task_entry.get("units"),
                           # Knife 14: where the solid came from, and the two
                           # numbers that prove it is the right solid.  Recorded
                           # rather than derived: the STEP file on disk is
                           # whatever the last CAD stage wrote, so the archive
                           # has to carry the reading this run actually got.
                           "family": ctx.family,
                           "solid_source": part_rv.get("source") or "scripted_sketch",
                           "step_file": (ctx.spec or {}).get("step_file"),
                           "volume_mm3": part_rv.get("volume_mm3"),
                           "volume_rel": part_rv.get("volume_rel"),
                           "run_dir": ctx.run_dir.as_posix()}
    return Hop(next="N4a")


async def node_n4a(ctx):
    """材料赋性: material + section + section assignment.

    Re-entrant by reconcile, not by hope (knife 6).  The chunk reports what it
    found -- ``created`` / ``reused`` / ``rebuild_required`` -- because the
    kernel does not complain about a duplicate name: it silently replaces, and
    a section assignment (a sequence, not a name) is silently appended.  The
    station has nothing to repair when the model is already right, and nothing
    it *can* repair when it is wrong, so "wrong" means rebuild the geometry
    rather than patch it (see DUP_PROBE_FINDING.md).
    """
    content, ok, tag = await ctx.call("run_python", {"code": ctx.code("material")})
    if not ok:
        return ctx.fail("material chunk failed (%s)" % _head(content))
    rv = _rv(content)
    if rv.get("reconcile") == "rebuild_required":
        ctx.bus.emit("notice", level="warn",
                     message="[N4a] 模型上的截面赋值不是本工程能造出的状态（%s）。"
                             "不做静默修补，改走 N3 重建模型。" % (rv.get("why") or "-"))
        return ctx.retry_back("N3", "rebuild", str(rv.get("why") or "-"))
    if not rv.get("section_assigned"):
        return ctx.fail("section assignment readback missing: %s" % _head(content))
    if rv.get("skipped"):
        ctx.bus.emit("notice",
                     message="[N4a] 材料/截面/集合已在模型上且截面赋值恰好 %s 条："
                             "只回读核对，未重建。"
                             % rv.get("n_section_assignments"))
    else:
        ctx.bus.emit("notice",
                     message="[N4a] 材料与截面已写入，截面赋值 %s 条。"
                             % rv.get("n_section_assignments"))
    mat = ctx.spec.get("material") or {}
    ref = ctx.wf.get("model_ref") or {}
    ref["material"] = {"name": mat.get("name"), "E": mat.get("E"),
                       "nu": mat.get("nu"), "rho": mat.get("rho")}
    ctx.wf["model_ref"] = ref
    # Knife 7: the pre-mesh pass goes here, before the first real mesh.  It has
    # to run after the material is on the model (the quality gate reads the
    # section's element type) and before N4c, so the reviewer's single
    # confirmation can quote three REAL element counts.
    # A package with no levels falls through N5a's early exit to N4c.
    return Hop(next="N5a")


async def node_n4b(ctx):
    """网格划分: the task package's mesh recipe.

    The recipe is a policy preset (tasks.<t>.mesh_preset -> n4b_presets), so a
    package declares its technique/algorithm/element family in
    workflow_policy.json and the station body stays generic.  Mesh reflows
    (N5 FAIL / N8 route-a) hop straight back to N5 when the BC/load station
    already ran -- re-creating Step-1/BC-Fixed/Pressure would raise in CAE
    (duplicate names), and the reflow only ever changes the mesh.
    """
    content, ok, tag = await ctx.call("run_python", {"code": ctx.code("mesh")})
    if not ok:
        return ctx.fail("mesh chunk failed (%s)" % _head(content))
    rv = _rv(content)
    plan = (ctx.wf.get("task_card") or {}).get("mesh_plan") or {}
    # `level_recipe`, not `mesh_recipe`: the report quotes the seed that was
    # actually rendered, and on a level run that number includes the level's
    # scale (plate M1 is 3.0 x 1.3 = 3.9, not 3.0).  Quoting the base seed here
    # would print a mesh recipe that no level ever used.
    recipe = ctx.level_recipe
    preset = recipe.get("preset") or {}
    seed, seed_arc = _seed_values(ctx.spec, recipe)
    ctx.wf["mesh_report"] = {
        # `strategy` is the preset that was actually used, which after a repair
        # is not necessarily the one the task card declared.
        "strategy": recipe.get("preset_key") or plan.get("preset") or "cube_structured_hex",
        "preset_key": recipe.get("preset_key"),
        "recipe_source": recipe.get("sources") or {},
        "calibrated_recipe": recipe.get("calibrated"),
        "seed": seed, "seed_arc": seed_arc,
        "seed_declared": plan.get("seed"), "seed_arc_declared": plan.get("seed_arc"),
        "seed_scale": recipe.get("seed_scale"), "arc_scale": recipe.get("arc_scale"),
        "arc_refine": recipe.get("arc_refine"),
        "elem_shape": recipe.get("elem_shape"),
        "elem_type": rv.get("elem_type") or preset.get("elem_type"),
        "technique": preset.get("technique"), "algorithm": preset.get("algorithm"),
        "elements": rv.get("elements"), "nodes": rv.get("nodes"),
        "arc_edges_seeded": rv.get("arc_edges_seeded"),
        "status": "draft", "ts": st.now_iso()}
    return Hop(next="N5" if ctx.wf.get("bc_summary") else "N4c")


async def node_n4c(ctx):
    """边界/载荷: static step + bottom fix + top pressure.

    Re-entrant by rebuild, and the rebuild is safe only because the chunk
    deletes its own load/BC first: replacing a StaticStep silently drops the
    loads defined inside it, which yields a solve that converges on an
    unloaded model (knife 6, DUP_PROBE_FINDING.md).  ``bc_summary`` is taken
    from the kernel's own readback -- it used to be a hard-coded cube-shaped
    string, so a plate run recorded 'BC-Fixed / Load-TopPressure / SI (m,N,Pa)'
    while the model held BC-SymX / BC-SymY / BC-Z / Load-Tension (measured,
    RED_n4a).
    """
    content, ok, tag = await ctx.call("run_python", {"code": ctx.code("bc")})
    if not ok:
        return ctx.fail("BC/load chunk failed (%s)" % _head(content))
    rv = _rv(content)
    if rv.get("reconcile") == "rebuild_required":
        ctx.bus.emit("notice", level="warn",
                     message="[N4c] 模型上已有不属于本站的载荷/边界/分析步（%s）。"
                             "不做静默覆盖，改走 N3 重建模型。" % (rv.get("why") or "-"))
        return ctx.retry_back("N3", "rebuild", str(rv.get("why") or "-"))
    steps, bcs, loads = (rv.get("steps") or []), (rv.get("bcs") or []), (rv.get("loads") or [])
    if not (len(steps) == 2 and bcs and loads):
        return ctx.fail("BC/load readback unexpected: %s" % _head(content))
    # One source for what is in the model: the kernel's containers.  No name,
    # magnitude or unit is typed in here.
    ctx.wf["bc_summary"] = {
        "step": steps[-1],
        "bc": ", ".join(bcs),
        "load": ", ".join(loads),
        "steps": list(steps), "bcs": list(bcs), "loads": list(loads),
        "units": ctx.task_entry.get("units"),
        "source": "kernel readback (N4c)",
        "ts": st.now_iso()}
    return Hop(next="N5")


def _sample_spec(crit_rules):
    """{CRITERION: sampling threshold} for the enabled mesh_quality checks.

    The kernel needs a threshold to return the rich {average, worst, ...}
    form, so each enabled check is sampled at its `pass` value (falling back to
    `fail`).  Whether a sampled value is actually *judged* is the gate's
    business (agent/mesh_quality.py, `judge`), not the sampler's.
    """
    out = {}
    for key, rule in sorted((crit_rules or {}).items()):
        if not rule.get("enabled", True):
            continue
        name = rule.get("criterion")
        thr = rule.get("pass")
        if not thr:
            thr = rule.get("fail")
        if name and thr:
            out[name] = float(thr)
    return out


def _read_json_artifact(ctx, name):
    """Read a kernel-written JSON artefact straight off the local disk.

    The kernel writes the authoritative copy because the harness summarizes and
    clips tool-result text; reading the file also keeps the numbers on a second,
    independent channel (project discipline: cross-check the key values).
    """
    try:
        return json.loads((ctx.run_dir / name).read_text(encoding="utf-8"))
    except Exception:
        return None


async def _run_mesh_gate(ctx, expect_type=None, require_hex=None):
    """Sample the live mesh, then run the policy-driven quality gate.

    Returns (report, error).  Thresholds live in harness_policy.mesh_quality;
    the sampling thresholds are derived from them so the kernel and the gate
    can never disagree about what was measured.

    ``require_hex`` is passed by the caller from the EFFECTIVE recipe's element
    shape, never defaulted here.  Knife 14: a free-tetrahedral run is not a
    failed hex run -- with the policy default (True) the gate would fail
    ``element_shape`` on a mesh that is exactly what was asked for, and the run
    would be routed to the repair ladder to fix a non-problem.  Passing False
    makes the check NA ("all-hex not required"), which is a different statement
    from PASS and is what the report prints.
    """
    import mesh_quality as MQ
    rules = ((ctx.harness.policy or {}).get("mesh_quality") or {}).get("checks") or {}
    crit = _sample_spec(rules)
    content, ok, tag = await ctx.call(
        "run_python", {"code": ctx.code("verify_quality",
                                       extra={"CRIT_SPEC": repr(crit)})})
    if not ok:
        return None, "mesh-quality sampling failed (%s)" % _head(content)
    sample = _read_json_artifact(ctx, "mesh_sample.json") or _rv(content)
    if not sample:
        return None, "mesh-quality sampling returned no readback"
    gate_spec = {}
    if expect_type:
        gate_spec["element_type"] = expect_type
    if require_hex is not None:
        gate_spec["require_hex"] = bool(require_hex)
    report = MQ.evaluate_result({"sample": sample}, policy=ctx.harness.policy,
                                spec=gate_spec)
    return report, ""


async def node_n5(ctx):
    """网格质量检查: readback (knife 1) + the policy-driven gate (knife 3).

    Two independent channels feed one verdict: the cheap readback (element
    count + family, straight off the part) and Abaqus' own verifyMeshQuality
    metrics.  No threshold is written in this file -- they all come from
    harness_policy.mesh_quality, so retuning never touches code.
    """
    content, ok, tag = await ctx.call("run_python", {"code": ctx.code("mesh_readback")})
    if not ok:
        return ctx.fail("mesh readback failed (%s)" % _head(content))
    rv = _rv(content)
    plan = (ctx.wf.get("task_card") or {}).get("mesh_plan") or {}
    recipe = ctx.level_recipe
    preset = recipe.get("preset") or {}
    # What the mesh SHOULD be is the effective recipe, not the frozen card.
    # The card records what was requested; after a repair the recipe is what
    # N4b just rendered, and comparing against the card made a legitimate repair
    # un-passable (R1, 2026-10-26: the tetrahedral injection repaired back to
    # C3D20R, and N5 then demanded C3D4 forever until the budget ran out).
    expect_type = preset.get("elem_type") or plan.get("elem_type")
    # The element COUNT is only meaningful while the recipe still is the declared
    # one: any mesh repair changes it by design, so holding the card's number
    # would be the same bug in a different check.
    mesh_touched = any(k in (ctx.wf.get("repair") or {})
                       for k in ("mesh_preset", "seed_scale", "arc_scale"))
    checks = []
    # What the count is compared against, and why in this order:
    #   1. the level's own pre-mesh measurement (N5a meshed THIS model with THIS
    #      recipe seconds ago).  A mismatch here is a real defect -- the mesh is
    #      not reproducible -- not a wrong declaration.
    #   2. the card's nelem, only for a package with no levels at all.
    # A declared `expected_elements` is deliberately NOT an expectation here: it
    # is a calibration note that N5a turns into a drift warning.  Using it as a
    # hard expectation is what made knife 7's first run "fail" a perfectly good
    # 3834-element mesh because the declaration said 3102, burn a repair round,
    # and then skip the check anyway (a repair marks the mesh as touched).
    lvl_row = (ctx.study.get("rows") or {}).get(ctx.level_tag) or {}
    if ctx.level_tag:
        want_n = lvl_row.get("elements")
        if want_n is None:
            ctx.bus.emit("notice",
                         message="[N5] %s 没有预划分记录（N5a 未跑），跳过单元数核对："
                                 "没有实测就没有可比的对象。" % ctx.level_tag)
    else:
        want_n = plan.get("nelem")
    if want_n is not None and not mesh_touched:
        checks.append({"name": "%selements == %s" % (ctx.level_tag + " " if ctx.level_tag else "",
                                                     want_n),
                       "ok": rv.get("elements") == want_n,
                       "value": rv.get("elements")})
    if expect_type:
        checks.append({"name": "elem_type == %s" % expect_type,
                       "ok": rv.get("elem_type") == expect_type,
                       "value": rv.get("elem_type")})
    checks.append({"name": "nodes > 0", "ok": bool(rv.get("nodes")),
                   "value": rv.get("nodes")})

    gate = None
    if ctx.task_entry.get("mesh_gate", True):
        # Knife 14: the all-hex requirement follows the recipe's element SHAPE,
        # not the policy default.  Same source `expect_type` came from, so the
        # gate cannot ask for C3D4 and an all-hex mesh at the same time.
        gate, err = await _run_mesh_gate(
            ctx, expect_type,
            require_hex=(recipe.get("elem_shape") or "HEX") == "HEX")
        if gate is None:
            return ctx.fail(err)
        checks.append({"name": "mesh_quality verdict == PASS",
                       "ok": gate.ok, "value": gate.verdict,
                       "detail": "%s (coverage %s)" % (gate.verdict, gate.coverage)})

    failed = [c for c in checks if not c["ok"]]
    report = ctx.wf.get("mesh_report") or {}
    report.update({"checks": checks, "checked": st.now_iso(),
                   "status": "PASS" if not failed else "FAIL"})
    if gate is not None:
        report["quality"] = gate.as_dict()
        report["quality_lines"] = gate.banner().splitlines()
    ctx.wf["mesh_report"] = report
    _write_mesh_report(ctx, report)
    if ctx.level_tag:
        row = (ctx.study.setdefault("rows", {})).setdefault(ctx.level_tag, {})
        row.update({"tag": ctx.level_tag, "elements": rv.get("elements"),
                    "nodes": rv.get("nodes"), "elem_type": rv.get("elem_type"),
                    "quality": (gate.verdict if gate is not None else None),
                    "mesh_status": report["status"],
                    "reference": ctx.is_reference_level})
    if failed:
        names = [c["name"] for c in failed]
        # Knife 4: the gate writes the same diagnosis shape N8 does, so
        # "why did it go back to N4b" is answerable from one place regardless of
        # which station noticed the problem.
        diag = {"kind": "mesh", "route": "a", "target": "N4b", "counter": "mesh",
                "evidence": "mesh gate FAIL: " + "; ".join(names),
                "needle": "", "channel": "mesh_gate",
                "order_index": FM.DECISION_ORDER.index("mesh"),
                "confidence": "verified"}
        return await _route_failure(ctx, diag,
                                    "mesh quality FAIL: " + "; ".join(names),
                                    source="N5")
    # Knife 7: with three levels there is exactly ONE pre-submit confirmation,
    # and it already covered the whole family (HITL-B showed all three counts).
    # Re-asking after each re-mesh would manufacture a safety point that carries
    # no new information -- the human already approved this geometry, this BC and
    # these three meshes.  A run with no approval on record still stops here, so
    # a resume that jumped into the solve branch cannot slip past the gate.
    if ctx.level_tag and str((ctx.wf.get("flags") or {}).get("hitl_B")) == "approve":
        return Hop(next="N6")
    return Hop(next="HITL-B")


def _write_mesh_study(ctx):
    """Persist mesh_study.json -- the single multi-level evidence file.

    Written incrementally (after every settled level) for two reasons: a run
    killed at level 3 leaves M1/M2 on disk rather than nothing, and the offline
    replay script reads exactly this file, so "in-run said X, replay said Y"
    would show up as a diff instead of a quiet disagreement.

    ``allow_nan=False``: an unset stabilisation magnitude comes back as
    ``Infinity`` and would make the file unparseable downstream (knife 4 lesson).
    """
    import mesh_study as MS
    stt = ctx.wf.get("study") or {}
    rows = _level_rows(ctx)
    try:
        body = {"task_type": (ctx.wf.get("task_card") or {}).get("task_type"),
                "package": ctx.package,
                "tags": stt.get("tags"), "reference": stt.get("reference"),
                "levels": rows,
                "level_targets": _level_targets_echo(ctx),
                "verdict": stt.get("verdict"),
                "summary": MS.summary_line(stt.get("verdict") or {}),
                "lines": (stt.get("verdict") or {}).get("lines"),
                "family_restarts": stt.get("family_restarts"),
                "ts": st.now_iso()}
        (ctx.run_dir / "mesh_study.json").write_text(
            json.dumps(body, ensure_ascii=False, indent=2, allow_nan=False,
                       default=str), encoding="utf-8")
        ctx.add_artifact("mesh_study.json")
    except (OSError, ValueError) as exc:
        ctx.bus.emit("notice", level="warn",
                     message="mesh_study.json 写入失败：%s" % exc)


def _meshed_counts(ctx):
    """This level's RENDERED element/node counts, when N4b recorded them.

    Returns ``{}`` -- not ``{"elements": None}`` -- when there is no report, so a
    caller can merge it without erasing a count somebody else measured.  A
    missing measurement is not a zero (knife 7); writing None over a good number
    is worse, because the study then says "a level did not produce a mesh" about
    a level that did.
    """
    mr = ctx.wf.get("mesh_report") or {}
    out = {}
    if mr.get("elements"):
        out["elements"] = mr["elements"]
        out["nodes"] = mr.get("nodes")
    return out


def _level_targets_echo(ctx):
    """The count targets a level was aimed at, minus the essay.

    ``mesh_study.json`` is read by a person asking "why is M1 meshed with seed
    4.02 when the policy says 3.95".  The answer has to be in the same file as
    the numbers, not only in the transcript of a run that has scrolled away.
    Returns ``{}`` for a task that declares no targets (the cube).

    The policy block alone is NOT the answer: it is the request, not what the
    search did with it.  So the resolved spread and -- when the search refused to
    buy agreement by coarsening a mesh -- the refusal go in beside it.  Without
    them a reader of this file sees ``count_hit: false`` on M1, no explanation,
    and a policy block that reads as if everything went to plan.  Measured on the
    350x300 board 2026-10-29: the refusal was announced on stderr only, i.e. the
    decision lived in a log nobody keeps while the artifact said nothing.
    """
    cfg = ctx.task_entry.get("mesh_level_targets") or {}
    if not cfg:
        return {}
    out = {"anchor": cfg.get("anchor") or ctx.study.get("reference"),
           "count_ratio": cfg.get("count_ratio") or {},
           "count_tol": cfg.get("count_tol"),
           "max_probes": cfg.get("max_probes"),
           "round2": cfg.get("round2") or {},
           "provenance": cfg.get("provenance")}
    spread = ctx.study.get("ratio_spread")
    if spread is not None:
        out["ratio_spread"] = round(float(spread), 6)
    note = ctx.study.get("level_targets_note")
    if note:
        out["note"] = note
    return out


def _level_rows(ctx):
    """The study rows in level order, one dict per declared level (may be empty)."""
    tags = (ctx.task_entry.get("mesh_levels") or [])
    rows = ctx.study.get("rows") or {}
    ref_tag = ctx.study.get("reference") or (ctx.task_entry.get("mesh_study") or {}).get("reference")
    # A declared count is the CALIBRATION board's.  On this board the anchor is
    # not aimed at any target -- the ratios are taken relative to whatever it
    # produced -- so "expected 7,092" next to a measured 12,774 reads as a level
    # that missed by 80%, when nothing was aiming at it.  Decide once per study
    # whether this is the calibration board (anchor matches its declaration) and
    # rename the label on every row if it is not: the label names the source.
    # The calibration board keeps the exact key its baseline has.
    anchor = (rows.get(ref_tag) or {})
    off_board = bool(anchor.get("elements") and anchor.get("expected_elements")
                     and abs(float(anchor["elements"]) - float(anchor["expected_elements"]))
                     > 0.05 * float(anchor["expected_elements"]))
    out = []
    for lvl in tags:
        tag = lvl.get("tag")
        row = dict(rows.get(tag) or {})
        row.setdefault("tag", tag)
        row.setdefault("expected_elements", lvl.get("expected_elements"))
        row.setdefault("reference", bool(lvl.get("reference")))
        if off_board and row.get("expected_elements") is not None:
            row["calibration_elements"] = row.pop("expected_elements")
        out.append(row)
    return out


async def node_n5a(ctx):
    """预划分档: mesh all three levels once and record the REAL element counts.

    Why a whole station for this: the reviewer's single confirmation has to show
    three real numbers, and a nominal seed ratio is not a number -- measured
    2026-10-28, seed 3.0 -> 1.5 (ratio 1.5) moved the plate from 7,092 to 1,806
    elements (ratio 3.93), because the hole-edge transition ring collapses at
    coarse seeds.  Asking a human to approve "about 2.25x" would be asking them
    to approve a fiction.

    The pass costs about 0.5 s per level and is throwaway: N4b re-meshes M1
    afterwards with the normal bookkeeping (mesh_report, recipes, calibration),
    so there is exactly one station that produces the mesh a job is submitted
    with.  Leaving the measuring mesh in place would mean the model on disk was
    meshed by a code path that writes no report.

    A package with no ``mesh_levels`` (single-level) skips the measuring
    entirely and still hands to N4b, so the loop engine and every pre-knife-7
    checkpoint behave exactly as before.
    """
    levels = ctx.task_entry.get("mesh_levels") or []
    if not levels:
        return Hop(next="N4b")
    stt = ctx.study
    rows = stt.setdefault("rows", {})
    # Knife 12b: pass 1 always measures the DECLARED multipliers, so a resume
    # re-derives the same numbers instead of measuring whatever the last attempt
    # had already resolved to.
    for lvl in levels:
        row = rows.get(lvl.get("tag"))
        if isinstance(row, dict):
            row.pop("seed_factor", None)
            row.pop("arc_factor", None)
    for i, lvl in enumerate(levels):
        tag = lvl.get("tag")
        stt["index"] = i
        content, ok, _tag = await ctx.call("run_python", {"code": ctx.code("mesh")})
        if not ok:
            return ctx.fail("预划分 %s 失败：%s" % (tag, _head(content)))
        rv = _rv(content)
        got, want = rv.get("elements"), lvl.get("expected_elements")
        row = dict(rows.get(tag) or {})
        # Absolute seed in mm, not the scale: the report prints this next to the
        # element count, and "seed 1 mm" for a level whose scale is 1.0 would be
        # a number no mesh ever used.  The scale is kept beside it for tracing.
        seed_mm, arc_mm = _seed_values(ctx.spec, ctx.level_recipe)
        row.update({"tag": tag, "elements": got, "nodes": rv.get("nodes"),
                    "elem_type": rv.get("elem_type"),
                    "seed": seed_mm, "seed_arc": arc_mm,
                    "seed_scale": ctx.level_recipe.get("seed_scale"),
                    "arc_scale": ctx.level_recipe.get("arc_scale"),
                    "expected_elements": want, "reference": bool(lvl.get("reference"))})
        rows[tag] = row
        # "标定预期" is the CALIBRATION board's count.  On a board that solves its
        # own targets, printing it here puts a number from another geometry next
        # to a number from this one -- the reader then asks why 7,410 is "wrong"
        # when it is simply a different board.  The target for THIS board arrives
        # one step later from the solver, and says so.
        _want_note = ""
        if want and not ctx.task_entry.get("mesh_level_targets"):
            _want_note = "（标定预期 %s）" % want
        ctx.bus.emit("notice",
                     message="[N5a] %s 预划分：%s 单元 / %s 节点%s"
                             % (tag, got, rv.get("nodes"), _want_note))
        if want and got and not ctx.task_entry.get("mesh_level_targets"):
            drift = abs(float(got) - float(want)) / float(want)
            if drift > 0.15:
                ctx.bus.emit("notice", level="warn",
                             message="[N5a] %s 单元数与标定值相差 %.0f%%：档位比例可能已失效，"
                                     "收敛阶会因此失真，报告会照实写出。"
                                     % (tag, 100.0 * drift))
    # Knife 12b, pass 2: re-aim the non-reference levels at their COUNT targets.
    await _resolve_level_targets(ctx, levels, rows)
    # Back to the coarse level: N4b is about to mesh it for real.
    stt["index"] = 0
    stt["phase"] = "mesh"
    return Hop(next="N4b")


async def _resolve_level_targets(ctx, levels, rows):
    """Aim the mesh levels at element-count targets so the ratios can agree.

    Two rounds, because the first one can legitimately fail and the second one is
    what makes the study judgeable anyway.

    Round 1 aims each non-reference level at ``anchor_count * count_ratio[tag]``
    -- the calibration run's own count ratios.  On the calibration board those
    targets are already met, so this round costs ZERO extra meshes and the
    published KT keeps the mesh it was measured on.

    Round 2 exists because the two targets are not independent.  A consistent
    three-level study needs ``N1 * N3 ~= N2**2`` (both refinement ratios equal),
    so if ONE level is stuck -- its target fell into an element-count cliff, e.g.
    the 350x300 board where seed 3.95 -> 7,410 elements and seed 4.02 -> 4,736 --
    then driving the OTHER level to its own target makes the spread WORSE, not
    better.      Measured: aiming M3 at 28,812 moved r2 from 1.467 to 1.485 while r1
    stayed 1.313, i.e. 10.5% spread became 11.6%.

    What round 2 does about that is the knife-13 correction.  It used to hold
    whichever level was stuck and re-aim the REST at the ratio that level could
    support; on most off-calibration boards the stuck level is the coarse one, so
    "the rest" was the finest level -- and coarsening that was refused, leaving
    every such board at NOT_ENOUGH.  Round 2 now holds the FINEST pair (M2 and M3
    are where the criterion value comes from) and re-aims only the coarse level at
    ``N2 / r2**h_dim``, where ``r2`` is the ratio the finest pair already
    produced.  Coarsening the coarse level costs nothing; coarsening the finest
    level costs resolution.  When only the finer direction is available, when the
    ratio would fall below ``r_min_usable``, or when the move lands on the band
    edge, the study declines with a named reason instead of inventing an order.

    A miss is never hidden: the row carries ``count_hit``, ``target_elements``
    and the whole probe trace, and a study that still cannot agree keeps saying
    NOT_ENOUGH.

    The search itself lives in ``mesh_levels.LevelProbe`` (pure, unit-tested);
    this function only supplies the clock: measure, observe, ask for the next
    seed, until the probe says stop or the budget is spent.  Each probe is one
    kernel command (~0.6-1.2 s measured), so a level costs at most four of them.
    """
    import mesh_levels as ML
    cfg = ctx.task_entry.get("mesh_level_targets") or {}
    if not cfg:
        return
    ratio_by_tag = cfg.get("count_ratio") or {}
    anchor_tag = cfg.get("anchor") or ctx.study.get("reference")
    anchor_count = (rows.get(anchor_tag) or {}).get("elements")
    if not ratio_by_tag or not anchor_count:
        ctx.bus.emit("notice", level="warn",
                     message="[N5a] 档位目标已配置但锚点（%s）没有单元数，按声明档位继续。"
                             % (anchor_tag or "-"))
        return
    band = cfg.get("scale_band") or [0.25, 4.0]
    tol = float(cfg.get("count_tol") or ML.DEFAULT_TOL)
    budget = int(cfg.get("max_probes") or ML.DEFAULT_MAX_PROBES)
    r_tol = float((ctx.task_entry.get("mesh_study") or {}).get("r_tol") or 0.10)
    movable = [(i, lvl) for i, lvl in enumerate(levels)
               if lvl.get("tag") != anchor_tag and lvl.get("tag") in ratio_by_tag
               and (rows.get(lvl.get("tag")) or {}).get("elements")]
    # ---- round 1: the calibration's own count ratios --------------------
    results = {}
    for i, lvl in movable:
        target = anchor_count * float(ratio_by_tag[lvl["tag"]])
        results[lvl["tag"]] = await _aim_level(ctx, lvl, i, target, rows, cfg,
                                               band, tol, budget)
    if len(movable) < 2:
        ctx.study["index"] = 0
        return
    if _ratio_spread_ok(ctx, rows, anchor_tag, r_tol):
        ctx.study["index"] = 0
        return
    # ---- round 2: keep the finest pair, bend the COARSE side ---------------
    # Knife 13.  The previous rule let the FINEST level accommodate whichever one
    # was stuck, and then refused to pay for it by coarsening -- so a board whose
    # target fell into a staircase cliff ended at NOT_ENOUGH for a reason that
    # cost nothing to fix.  Direction is the whole point:
    #   * M2 carries the published KT and must never move.
    #   * M3 is what the criterion reads, so coarsening it trades resolution for
    #     a formula precondition -- measured 2026-10-29: M3 28,152 -> 21,384
    #     bought a 1.8% spread and an order of 4.25, i.e. the price was paid and
    #     the verdict did not change.
    #   * M1 only supplies the third point of the order formula, so it is the one
    #     to bend; coarser here loses nothing.
    # Round 2 therefore takes the ratio the finest pair already defines and
    # re-aims the coarse level at it.  ``LevelProbe.best()`` lands on the measured
    # count closest to that target in log space, which is also, to first order,
    # the step that minimises the spread -- so there is no second search over the
    # trace to run.
    h_dim = _h_dim(ctx)
    r_min = float((cfg.get("round2") or {}).get("r_min_usable") or 1.2)
    tags = [lvl.get("tag") for lvl in (ctx.task_entry.get("mesh_levels") or [])]
    fine_tag = tags[-1] if tags else None

    def _count(tag):
        try:
            return float((rows.get(tag or "") or {}).get("elements") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _decline(kind, why, **extra):
        note = {"declined": kind, "why": why, "anchor": anchor_tag,
                "finest": fine_tag, "h_dim": h_dim, "r_min_usable": r_min,
                "n_anchor": int(_count(anchor_tag)),
                "n_finest": int(_count(fine_tag))}
        note.update(extra)
        ctx.study["level_targets_note"] = note
        ctx.bus.emit("notice", level="warn", message="[N5a] " + why)
        ctx.study["index"] = 0

    n2, n3 = _count(anchor_tag), _count(fine_tag)
    if fine_tag == anchor_tag or not n2 or not n3 or n3 <= n2:
        return _decline(
            "level_order",
            "三档的单元数排不出加密比（锚点 %d / 最细 %d）：不编造阶数，L2 会照实说判不了。"
            % (int(n2), int(n3)))
    r2 = (n3 / n2) ** (1.0 / h_dim)
    if r2 < r_min:
        return _decline(
            "r_too_close",
            "最细档只有 %d 单元（锚点 %d），两档加密比 r2=%.4f 低于可用下限 %.2f："
            "三档太近时阶会被离散噪声主导。不改粗最细档、也不硬凑比例，L2 判「判不了」。"
            % (int(n3), int(n2), r2, r_min), r2=round(r2, 6))
    coarser = [t for t in tags
               if t and t != anchor_tag and 0 < _count(t) < n2]
    if not coarser:
        return _decline(
            "no_coarse_level",
            "除锚点外没有更粗的档可以迁就（最细档 %d / 锚点 %d，r2=%.4f）："
            "不动最细档就没有可调项，L2 判「判不了」。" % (int(n3), int(n2), r2),
            r2=round(r2, 6))
    coarse_tag = min(coarser, key=_count)
    target = n2 / (r2 ** h_dim)
    current = _count(coarse_tag)
    if abs(math.log(target / current)) < 1e-9:
        return _decline(
            "no_change",
            "%s 已经在目标上（%d vs 目标 %d），两档比例却仍对不上：这条修法用不上，"
            "L2 判「判不了」。" % (coarse_tag, int(current), int(round(target))),
            r2=round(r2, 6), moved=coarse_tag, target=int(round(target)))

    def _miss(tag):
        drift = (results.get(tag) or {}).get("drift")
        return abs(math.log(1.0 + drift)) if drift is not None else 0.0
    worst = max(results, key=_miss) if results else coarse_tag
    ctx.bus.emit("notice", level="warn",
                 message="[N5a] %s 的单元数目标落在网格断崖上（差 %s）。改为让粗档迁就最细档："
                         "r2=%.4f，%s 目标 %d 单元（最细档 %d、锚点 %d 都不动）。"
                         % (worst, _pct((results.get(worst) or {}).get("drift")), r2,
                            coarse_tag, int(round(target)), int(n3), int(n2)))
    index = [i for i, lvl in enumerate(levels) if lvl.get("tag") == coarse_tag][0]
    res = await _aim_level(ctx, levels[index], index, target, rows, cfg, band, tol,
                           budget, round_no=2)
    got = float(res.get("elements") or 0)
    spread = _spread(ctx, rows, anchor_tag)
    note = {"moved": coarse_tag, "r2": round(r2, 6),
            "target": int(round(target)), "from": int(current), "to": int(got),
            "drift": res.get("drift"), "probes": int(res.get("probes") or 0),
            "band_clamped": bool(res.get("band_clamped")),
            "anchor": anchor_tag, "finest": fine_tag,
            "spread": None if spread is None else round(float(spread), 6)}
    if not got:
        note["declined"] = "mesh_failed"
    elif res.get("band_clamped"):
        note["declined"] = "band_clamped"
    elif spread is None or float(spread) > r_tol:
        note["declined"] = "ratio_still_off"
    ctx.study["level_targets_note"] = note
    if note.get("declined"):
        ctx.bus.emit("notice", level="warn",
                     message="[N5a] 粗档迁就之后两档加密比仍差 %s（%s）：不编造阶数，"
                             "L2 会照实说判不了（详情见 mesh_study.json 的 level_targets）。"
                             % ("n/a" if spread is None else "%.2f%%" % (100.0 * float(spread)),
                                note["declined"]))
    else:
        moved_n = _count(coarse_tag)
        r1 = (n2 / moved_n) ** (1.0 / h_dim) if moved_n else 0.0
        ctx.bus.emit("notice",
                     message="[N5a] 三档加密比已对齐（第 2 轮：粗档迁就最细档）："
                             "%s %d→%d，r=%.4f/%.4f；最细档 %d 与锚点 %d 未动。"
                             % (coarse_tag, int(current), int(moved_n), r1, r2,
                                int(n3), int(n2)))
    ctx.study["index"] = 0


def _h_dim(ctx):
    """The dimension element counts scale in (``N ~ h**-d``; 2 for these plates)."""
    try:
        return float((ctx.task_entry.get("mesh_study") or {}).get("h_dim") or 2)
    except (TypeError, ValueError):
        return 2.0


def _spread(ctx, rows, anchor_tag):
    """The relative gap between the two refinement ratios, or ``None``.

    The ONE place that turns element counts into a spread: N5a's gate, the
    refusal note and the report all quote this number, and knife 13 is partly a
    lesson in what happens when two places compute the same criterion.  It also
    records the result on the study, and records ``None`` when it cannot be
    computed -- a stale value left over from round 1 next to round-2 counts is
    worse than no value at all.
    """
    import mesh_levels as ML
    h_dim = _h_dim(ctx)
    tags = [lvl.get("tag") for lvl in (ctx.task_entry.get("mesh_levels") or [])]
    spread = None
    if anchor_tag in tags and len(tags) >= 3:
        els = []
        for tag in tags:
            n = (rows.get(tag) or {}).get("elements")
            if not n:
                els = []
                break
            els.append(float(n) ** (-1.0 / h_dim))
        if len(els) >= 3:
            spread = ML.ratio_spread(els[0] / els[1], els[1] / els[2])
    ctx.study["ratio_spread"] = spread
    return spread


def _ratio_spread_ok(ctx, rows, anchor_tag, r_tol):
    """Do the three rows imply two refinement ratios within ``r_tol``?"""
    spread = _spread(ctx, rows, anchor_tag)
    return bool(spread is not None and spread <= r_tol)


async def _aim_level(ctx, lvl, index, target, rows, cfg, band, tol, budget,
                     round_no=1):
    """Run one level's seed search to ``target`` and record what it produced."""
    import mesh_levels as ML
    tag = lvl.get("tag")
    row = rows.get(tag) or {}
    probe = ML.LevelProbe(target, tol=tol, max_probes=budget, band=band,
                          anchor_scale=float(lvl.get("seed_scale") or 1.0))
    # Round 1 starts from the declared seed; round 2 starts from whatever
    # round 1 settled on, so it does not re-measure a mesh it already has.
    probe.observe(float(row.get("seed_factor") or lvl.get("seed_scale") or 1.0),
                  row.get("elements"))
    while True:
        factor = probe.next_scale()
        if factor is None:
            break
        ctx.study["index"] = index
        seed, arc = _level_seeds(ctx, lvl, factor)
        extra = {}
        if seed is not None:
            extra["SEED"] = _num(seed)
        if arc is not None:
            extra["SEED_ARC"] = _num(arc)
        content, ok, _tag = await ctx.call(
            "run_python", {"code": ctx.code("mesh", extra=extra)})
        if not ok:
            ctx.bus.emit("notice", level="warn",
                         message="[N5a] %s 档位探测（×%.4f）失败：%s；保留已测到的最好一档。"
                                 % (tag, factor, _head(content)))
            break
        got = _rv(content).get("elements")
        probe.observe(factor, got)
        ctx.bus.emit("notice",
                     message="[N5a] %s 档位探测 ×%.4f：%s 单元（目标 %d，差 %s）"
                             % (tag, factor, got, int(round(target)),
                                _pct((float(got or 0) - target) / target)))
    res = probe.result()
    if res["probes"] > 1:
        ctx.study["index"] = index
        row["seed_factor"] = res["scale"]
        rows[tag] = row
        # Read the seeds back through `level_recipe` (which now honours the
        # resolved factor) instead of computing them a second time here: the
        # number in the report has to be the number the renderer uses.
        rec = ctx.level_recipe
        seed, arc = _seed_values(ctx.spec, rec)
        row.update({"seed": seed, "seed_arc": arc,
                    "seed_scale": rec.get("seed_scale"),
                    "arc_scale": rec.get("arc_scale"),
                    "elements": res["elements"]})
        rows[tag] = row
    row.update({"target_elements": res["target_elements"],
                "count_hit": res["hit"], "probes": res["probes"],
                "probe_trace": res["trace"], "round": round_no})
    rows[tag] = row
    if res["probes"] > 1:
        ctx.bus.emit("notice",
                     level="info" if res["hit"] else "warn",
                     message="[N5a] %s 档位已重解（第 %d 轮）：seed %s mm（×%.4f）→ %s 单元，"
                             "目标 %s，差 %s（%d 次划分）%s"
                             % (tag, round_no, _g(row.get("seed")), res["scale"],
                                res["elements"], res["target_elements"],
                                _pct(res["drift"]), res["probes"],
                                "" if res["hit"] else "；未命中"))
    return res


def _level_seeds(ctx, level, factor):
    """(seed, seed_arc) in mm for one level at a candidate seed multiplier.

    Mirrors ``_Ctx.level_recipe``: the multiplier folds over the preset/repair
    scale, and the hole-arc seed keeps the level's declared ratio to the global
    seed (on the plate arc_scale == seed_scale, so both scale together).  Two
    copies of this rule is how the renderer and the report would drift apart, so
    ``level_recipe`` reads the resolved factor back from the study row instead
    of recomputing it -- this function is only used while SEARCHING.
    """
    base = ctx.mesh_recipe
    lvl_seed = float(level.get("seed_scale") or 1.0)
    lvl_arc = float(level.get("arc_scale") or lvl_seed)
    ratio = (lvl_arc / lvl_seed) if lvl_seed else 1.0
    rec = dict(base)
    rec["seed_scale"] = float(base.get("seed_scale") or 1.0) * float(factor)
    rec["arc_scale"] = float(base.get("arc_scale") or 1.0) * float(factor) * ratio
    return _seed_values(ctx.spec, rec)


async def node_n5b(ctx):
    """求解分档: open the next level of the solve loop.

    Thin on purpose.  Everything that actually differs per level (job name, seed,
    element count, ODB path) is derived from ``study.index`` by the properties
    on ``_Ctx``, so this station only has to say "we are now solving Mx" and hand
    over to the mesh station.  The alternative -- passing a level argument
    through six stations -- is how seven copies of "which file do I read" appear.
    """
    stt = ctx.study
    tags = stt.get("tags") or []
    idx = int(stt.get("index") or 0)
    if idx >= len(tags):
        return Hop(next="N9b")
    stt["phase"] = "solve"
    ctx.bus.emit("notice",
                 message="[N5b] 开始求解第 %d/%d 档 %s（作业名 %s）"
                         % (idx + 1, len(tags), tags[idx], ctx.job_name))
    return Hop(next="N4b")


def _write_mesh_report(ctx, report):
    """Persist mesh_report.json next to the run's other artefacts."""
    try:
        path = ctx.run_dir / "mesh_report.json"
        path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
        ctx.bus.emit("notice", message="[mesh] 质量报告已落盘 %s" % path.as_posix())
    except Exception as exc:
        ctx.bus.emit("notice", level="warn",
                     message="mesh_report.json 写入失败：%s" % exc)


async def node_hitl_b(ctx):
    """提交前确认: BC/load/material/mesh digest -- the last gate before submitting."""
    wf = ctx.wf
    payload = {"card": wf.get("task_card"), "mesh_report": wf.get("mesh_report"),
               "bc_summary": wf.get("bc_summary"), "lines": _pre_submit_lines(wf)}
    decision = await request_hitl(ctx.cfg, ctx.bus, ctx.policy, "B", payload, wf=ctx.wf)
    wf["flags"]["hitl_B"] = decision["decision"]
    # Knife 9: whatever the reviewer typed is kept, and if it reads like a change
    # request the notice says so out loud.  This gate cannot apply a change -- the
    # model and the mesh already exist, and the card it would have to edit is the
    # frozen one every downstream number is derived from -- so the only honest
    # thing to do with "改成400×100×10" here is record it and point at the gate
    # that CAN, instead of folding it into a silent approve.
    comment = (decision.get("comment") or "").strip()
    if comment:
        add_note(wf, comment, "pre_submit", decision.get("by"))
        if wants_edit(comment):
            ctx.bus.emit("notice", level="warn",
                         message="批注「%s」读起来是要改参数，但这一步模型和网格已经按任务卡"
                                 "建好了，改不了。这句已记进报告备注；要改尺寸或载荷，"
                                 "请先终止本次运行，回到任务卡上改。" % comment)
        else:
            ctx.bus.emit("notice", message="批注已记录（不影响本次提交）：%s" % comment)
    if decision["decision"] == "abort":
        ctx.bus.emit("notice",
                     message="提交前确认被终止：未提交任何作业，模型保留在 CAE 会话中。")
        return Hop(rc=5)
    if decision["decision"] == "revise":
        target = decision.get("target") or "N3"
        # A rewind here re-runs stations that read the SAME frozen card, so it
        # cannot change a single parameter -- it can only retry the build with
        # the parameters it already had.  Without a budget that is an unbounded
        # loop: rewrite the note, rebuild, same card, rewrite the note.
        used = int((wf.setdefault("node_retries", {}) or {}).get("HITL-B", 0))
        budget = int(((ctx.policy.get("hitl") or {}).get("B") or {})
                     .get("revise_budget") or 2)
        if used >= budget:
            ctx.bus.emit("notice", level="warn",
                         message="提交前回退已用过 %d 次（上限 %d）。回退只是拿同一张卡"
                                 "重建，参数不会变；本次运行在此终止，未提交任何作业。"
                                 "要改参数请重新发起，并在任务卡上写清楚。"
                                 % (used, budget))
            return Hop(rc=5)
        wf["node_retries"]["HITL-B"] = used + 1
        ctx.bus.emit("notice", level="warn",
                     message="按批注回退到 %s 重新建模%s"
                             % (target, ("：" + comment) if comment else
                                "（没有批注，参数不变，只是重试）"))
        return Hop(next=target, status="retry", detail="hitl_b revise -> %s" % target)
    return Hop(next="N6")


async def _apply_step_repair(ctx):
    """Retune Step-1 in place when a convergence repair asked for it.

    Called from N6 because the reflow path (N8 -> N6) never re-runs N4c, and
    because N6 is the last station before the model is frozen into an INP.

    Idempotent by construction: ``setValues()`` with the same numbers is a
    no-op, so a second submit after a second failure is safe and needs no
    "already applied" flag (a flag would be one more piece of state that can
    desynchronise from the model).

    Never blocks the submit -- N6 does not know failure classes.  If the retune
    failed, the warning says "this resubmit is a plain retry" so nobody reads a
    fake fix into the log; the next N8 routes convergence again and lands on the
    next rung, which changes something else.
    """
    rep = (ctx.wf.get("repair") or {}).get("step")
    if not rep:
        return True
    extra = {"INITIAL_INC": _num(float(rep.get("initial_inc") or 0.01)),
             "MIN_INC": _num(float(rep.get("min_inc") or 1e-08)),
             "STABILIZE": "True" if rep.get("stabilize") else "False",
             "STAB_MAG": _num(float(rep.get("magnitude") or 0.0002))}
    content, ok, tag = await ctx.call("run_python",
                                      {"code": ctx.code("repair_step", extra=extra)})
    rv = _rv(content) if ok else {}
    changed = bool(rv.get("changed"))
    for entry in reversed(ctx.wf.get("repair_log") or []):
        if entry.get("action") == "step_control":
            entry["applied"] = changed
            entry["applied_detail"] = (rv.get("error")
                                       or "%s -> %s" % (rv.get("before"), rv.get("after")))
            break
    if not changed:
        ctx.bus.emit("notice", level="warn",
                     message="[N6] 收敛修复（Step-1 增量/稳定化）未能应用：%s。"
                             "本次重提等于原样重试。" % (rv.get("error") or _head(content, 120)))
        return False
    ctx.bus.emit("notice", message="[N6] 收敛修复已就地应用：Step-1 %s -> %s"
                                   % (rv.get("before"), rv.get("after")))
    return True


def _submission_snapshot(ctx):
    """The bill of materials for the submit about to happen.  State only.

    Returns ``(snapshot, problems)``.  A non-empty ``problems`` means something
    the workflow already proved is missing from state -- that is a bookkeeping
    failure, not a physics one, and it must stop the submit: launching a job with
    no load path costs a solver run and teaches nobody anything.

    Scope is completeness + echo, NEVER a feasibility verdict.  Three reasons:

      * model completeness is a fact state can answer for free -- no bridge, no
        kernel, no disk;
      * memory feasibility needs machine facts the host only approximates;
      * refusing an oversized memory request HERE would make N8's ``memory``
        route unreachable, i.e. it would disable the very loop knife 4 exists to
        prove.  Same reasoning as ``mesh_quality.geom_deviation.judge=false``:
        if you cannot know, do not guess.

    What the record buys: "what did we actually submit" becomes answerable from
    the checkpoint.  That is exactly what makes "this retry only got another
    chance" visible to a reader instead of hidden in a log.
    """
    wf = ctx.wf
    card = wf.get("task_card") or {}
    mr = wf.get("mesh_report") or {}
    bc = wf.get("bc_summary") or {}
    plan = card.get("mesh_plan") or {}
    # The pre-submit bill of materials must describe the mesh that is about to
    # be submitted, so it reads the same level-folded recipe the renderer used.
    recipe = ctx.level_recipe
    preset = recipe.get("preset") or {}
    seed, seed_arc = _seed_values(ctx.spec, recipe)
    problems = []
    if not card:
        problems.append("task card is not frozen (N2 never ran)")
    if not bc:
        problems.append("bc_summary is empty (N4c never ran)")
    if mr.get("status") != "PASS":
        problems.append("mesh gate status is %r, not PASS" % (mr.get("status"),))
    if not mr.get("elements"):
        problems.append("mesh report carries no element count")
    snap = {
        "ts": st.now_iso(),
        "attempt": int((wf.get("job") or {}).get("attempt") or 0) + 1,
        "card_frozen": bool(card),
        "task_type": card.get("task_type"),
        "mesh": {"status": mr.get("status"), "elements": mr.get("elements"),
                 "nodes": mr.get("nodes"), "elem_type": mr.get("elem_type"),
                 "quality_verdict": (mr.get("quality") or {}).get("verdict")},
        "recipe": {"preset_key": recipe.get("preset_key"),
                   "seed": seed, "seed_arc": seed_arc,
                   "seed_declared": plan.get("seed"),
                   "seed_arc_declared": plan.get("seed_arc"),
                   "seed_scale": recipe.get("seed_scale"),
                   "arc_scale": recipe.get("arc_scale"),
                   "arc_refine": recipe.get("arc_refine"),
                   "elem_shape": recipe.get("elem_shape"),
                   "elem_type": preset.get("elem_type"),
                   "technique": preset.get("technique"),
                   "algorithm": preset.get("algorithm"),
                   "calibrated": recipe.get("calibrated"),
                   "sources": recipe.get("sources") or {}},
        "bc": {"step": bc.get("step"), "bc": bc.get("bc"), "load": bc.get("load"),
               "units": bc.get("units")},
        "job": {"name": ctx.job_name, "memory_mb": ctx.memory_mb,
                "num_cpus": int(ctx.policy.get("job_num_cpus") or 1),
                "num_domains": int(ctx.policy.get("job_num_domains") or 1),
                "memory_policy": ("repair override" if
                                  (wf.get("repair") or {}).get("job_memory_mb")
                                  is not None else "policy")},
        "retry": dict(wf.get("retry") or {}),
        "memory_headroom": "not judged (see policy.preflight.note)",
    }
    return snap, problems


async def node_n6(ctx):
    """求解提交: preflight snapshot, stale-lock check, verifiable cleanup, submit.

    Knife 4 adds the snapshot: before touching the bridge, record what is about
    to be submitted (card / mesh / recipe / BC / memory+cpus) and refuse if a
    part the workflow already proved is missing.  It is an echo, not a verdict --
    see ``_submission_snapshot`` for why feasibility must NOT be judged here.

    Two hard rules learned from S8 (2026-10-22):

      * cleanup runs before EVERY submit, not only on a re-submit -- the run
        that failed had never submitted before and still tripped over the
        leftovers of an earlier one;
      * a submit is only allowed when the directory readback is empty.  A
        locked <job>.odb cannot be deleted, and submitting anyway just re-runs
        the same FileDeletionError one second later with a polluted .log.
    """
    wf = ctx.wf
    jn = ctx.job_name
    snap, problems = _submission_snapshot(ctx)
    wf["job_preflight"] = snap
    if problems:
        msg = "提交前快照不完整，拒绝提交：%s" % "; ".join(problems)
        ctx.bus.emit("notice", level="warn", message="[N6] " + msg)
        return ctx.fail(msg, target="N12")
    ctx.bus.emit("notice",
                 message="[N6] 提交前快照: mesh=%s elements=%s recipe=%s seed=%s/%s "
                         "mem=%sMB cpu=%s dom=%s"
                         % (snap["mesh"]["status"], snap["mesh"]["elements"],
                            snap["recipe"]["preset_key"], snap["recipe"]["seed"],
                            snap["recipe"]["seed_arc"], snap["job"]["memory_mb"],
                            snap["job"]["num_cpus"], snap["job"]["num_domains"]))
    # ---- knife 7 hard gates on the level loop ----------------------------
    if ctx.level_tag:
        # (1) The pre-submit confirmation must be an APPROVAL on record.  Three
        #     levels means one click, and a resume can enter the loop from N5b
        #     without ever passing HITL-B -- so the gate has to be here, in front
        #     of the submit, not only in the station that normally runs before it.
        approved = str((wf.get("flags") or {}).get("hitl_B")) == "approve"
        if not approved:
            msg = ("提交前确认未记录为批准（hitl_B=%s），拒绝提交"
                   % ((wf.get("flags") or {}).get("hitl_B") or "none"))
            ctx.bus.emit("notice", level="warn", message="[N6] " + msg)
            return ctx.fail(msg, target="N12")
        # (2) Another level must not still be holding the directory.  A solver
        #     outlives the agent (the stop button kills the agent tree, not
        #     standard.exe), so "level 2 is still writing" is a real state a
        #     resume can land in.  Two jobs in one directory corrupt each other.
        #
        #     But a lock file on its own does NOT mean "still writing": Abaqus
        #     deletes its lock during teardown, which trails the .sta completion
        #     line by a second or two.  Measured 2026-10-28 on the plate run: M1
        #     finished, N9a settled in 0.9 s, N5b re-entered N6, and M1's lock
        #     was still on disk -- so this gate stopped a perfectly clean run
        #     with rc=5 "needs a human".  The discriminator is the other level's
        #     OWN .sta: a live solver truncates it at submit, so a terminal .sta
        #     means the lock is a leftover, and a non-terminal one means the
        #     level really is mid-run.
        stem = str(ctx.names.get("job") or "CubeAgent")
        for other in (ctx.study.get("tags") or []):
            if other == ctx.level_tag:
                continue
            lock_name = "%s_%s.lck" % (stem, other)
            c, _, _ = await ctx.call("read_run_file", {"name": lock_name})
            if not _file_exists(c):
                continue
            sta_c, _, _ = await ctx.call("read_run_file",
                                         {"name": "%s_%s.sta" % (stem, other)})
            if not _sta_terminal(sta_c):
                msg = ("另一档 %s 仍持有锁文件 %s，且它的 .sta 没有到终态：不并发提交。"
                       "在 CAE 里等它结束或关闭它之后 resume。" % (other, lock_name))
                ctx.bus.emit("notice", level="warn", message="[N6] " + msg)
                return ctx.fail(msg, target="N12")
            # Finished level, leftover lock: wait for the teardown to release it
            # instead of submitting into a directory Abaqus may still be tidying.
            wait_s = int(ctx.policy.get("level_lock_wait_s", 8) or 0)
            gone = False
            for _ in range(wait_s):
                await asyncio.sleep(1.0)
                c2, _, _ = await ctx.call("read_run_file", {"name": lock_name})
                if not _file_exists(c2):
                    gone = True
                    break
            ctx.bus.emit("notice",
                         message="[N6] 上一档 %s 的锁文件是收尾遗留（%s_%s.sta 已到终态），%s"
                                 % (other, stem, other,
                                    "已释放，继续" if gone
                                    else "%ds 后仍在；该档已结束，继续提交" % wait_s))
    await _apply_step_repair(ctx)
    # Knife 6 -- "already finished" guard, BEFORE anything touches the
    # directory.  A run that stops between N6 and N7, or one whose solver
    # outlived the agent (the stop button kills the agent tree, not
    # standard.exe), comes back to a directory holding a COMPLETED .sta and no
    # live lock.  The code below could not tell that apart from "nothing was
    # ever submitted": it cleaned the directory -- deleting the ODB -- and
    # submitted again, so a resumed run either burned a full re-solve or
    # overwrote a finished result.  Judged with the same classifier N8 uses,
    # narrowed to kind=="ok" because fast_fail() demands a scene
    # (clean_ok + submit_ts) that a resumed checkpoint does not always carry.
    sta_c, _, _ = await ctx.call("read_run_file", {"name": "%s.sta" % jn})
    if _file_exists(sta_c):
        log_c, _, _ = await ctx.call("read_run_file", {"name": "%s.log" % jn})
        msg_c, _, _ = await ctx.call("read_run_file", {"name": "%s.msg" % jn})
        lck_c, _, _ = await ctx.call("read_run_file", {"name": "%s.lck" % jn})
        done = FM.classify(
            FM.signals(sta_text=_file_text(sta_c), log_text=_file_text(log_c),
                       msg_text=_file_text(msg_c),
                       sta_exists=True, log_exists=_file_exists(log_c),
                       msg_exists=_file_exists(msg_c),
                       lck_exists=_file_exists(lck_c),
                       job=wf.get("job") or {}),
            ctx.policy)
        if done["kind"] == "ok":
            ctx.bus.emit("notice",
                         message="[N6] %s.sta 已 COMPLETED（%s）：作业已完工，不清理、"
                                 "不重提，直接转入监控，ODB 保持原样。"
                                 % (jn, done.get("evidence") or "-"))
            return Hop(next="N7")
    content, ok, tag = await ctx.call("read_run_file", {"name": "%s.lck" % jn})
    if _file_exists(content):
        sta_c, _, _ = await ctx.call("read_run_file", {"name": "%s.sta" % jn})
        log_c, _, _ = await ctx.call("read_run_file", {"name": "%s.log" % jn})
        # "Is this lock held by a live job?"  Judged by the same classifier N8
        # uses, so a lock left behind by a memory or licence death is stale here
        # too (knife 4).  NB: FM.fast_fail is NOT usable at this station -- it
        # requires lck_exists=False by construction, which is never true when we
        # are asking about a lock.  The plan named it; the scene requirement
        # makes it inapplicable.  Recorded in the knife-4 report.
        prev = wf.get("job") or {}
        verdict = FM.classify(
            FM.signals(sta_text=_file_text(sta_c), log_text=_file_text(log_c),
                       sta_exists=_file_exists(sta_c), lck_exists=True, job=prev),
            ctx.policy)
        stale = verdict["kind"] in ("ok", "memory", "license", "driver")
        if not stale:
            ctx.bus.emit("notice", level="warn",
                         message="%s.lck 存在：作业可能仍在运行，不重复提交，直接转入监控。" % jn)
            return Hop(next="N7")
        ctx.bus.emit("notice", level="warn",
                     message="%s.lck 是陈旧锁（判定 %s：%s）：清理后重新提交。"
                             % (jn, verdict["kind"], verdict.get("evidence") or "-"))
    content, ok, tag = await ctx.call("run_python", {"code": ctx.code("cleanup_job")})
    if not ok:
        return ctx.fail("job cleanup failed (%s)" % _head(content), target="N12")
    rep = _read_json_artifact(ctx, "cleanup_report.json") or _rv(content)
    if not rep:
        return ctx.fail("cleanup 没有可核实的回执（cleanup_report.json 缺失且工具返回为空）",
                        target="N12")
    remaining = int(rep.get("remaining_n") or 0)
    if remaining:
        names = ", ".join(str(x) for x in (rep.get("remaining") or [])[:6])
        return ctx.fail("cleanup left %d locked job file(s): %s -- 在 CAE 里关闭它们后 resume"
                        % (remaining, names), target="N12")
    skipped = rep.get("skipped") or []
    if skipped:
        ctx.bus.emit("notice", level="warn",
                     message="[N6] 清理过程中有 %d 个文件首次删除被拒（重试后已成功）：%s"
                             % (len(skipped), _head(skipped[0], 120)))
    closed = rep.get("closed_odbs") or []
    if closed:
        ctx.bus.emit("notice", message="[N6] 已释放会话中打开的 ODB：%s"
                                       % ", ".join(str(x) for x in closed[:5]))
    prev = wf.get("job") or {}
    attempt = int(prev.get("attempt") or 0) + 1
    ts = time.time()
    content, ok, tag = await ctx.call("run_python", {"code": ctx.code("submit")})
    if not ok:
        if tag == "BLOCKED":
            return ctx.fail("submit blocked by the harness: %s" % _head(content), target="N12")
        # submit raised -- per the playbook it may STILL have been submitted; check disk
        c_sta, _, _ = await ctx.call("read_run_file", {"name": "%s.sta" % jn})
        c_lck, _, _ = await ctx.call("read_run_file", {"name": "%s.lck" % jn})
        if _file_exists(c_sta) or _file_exists(c_lck):
            ctx.bus.emit("notice", level="warn",
                         message="submit 抛异常但磁盘已有 .sta/.lck：按已提交处理，转入监控"
                                 "（绝不二次提交）。")
            wf["job"] = {"name": jn, "submitted": True, "attempt": attempt,
                         "clean_ok": True, "submit_ts": ts,
                         "closed_odbs": closed,
                         "memory_mb": snap["job"]["memory_mb"],
                         "recipe": snap["recipe"],
                         "note": "submit raised; disk shows started"}
            return Hop(next="N7")
        # .lck is created by standard.exe, i.e. only AFTER the input processor
        # has accepted the .inp -- 4 s in on a 24k-element tube (measured
        # 2026-11-09); .sta is later still.  Inside that window only the
        # launcher's own products exist, so a check that insists on .sta/.lck
        # reports "nothing on disk" for a job that is demonstrably running:
        # its .log already says "Analysis initiated".  Ask for either kind.
        c_log, _, _ = await ctx.call("read_run_file", {"name": "%s.log" % jn})
        c_com, _, _ = await ctx.call("read_run_file", {"name": "%s.com" % jn})
        if _file_exists(c_log) or _file_exists(c_com):
            ctx.bus.emit("notice", level="warn",
                         message="submit 抛异常但磁盘已有 .log/.com（求解器尚未写 .lck）："
                                 "按已提交处理，转入监控（绝不二次提交）。")
            wf["job"] = {"name": jn, "submitted": True, "attempt": attempt,
                         "clean_ok": True, "submit_ts": ts,
                         "closed_odbs": closed,
                         "memory_mb": snap["job"]["memory_mb"],
                         "recipe": snap["recipe"],
                         "note": "submit raised; launcher products on disk"}
            return Hop(next="N7")
        return ctx.fail("submit failed and no job files on disk (%s)" % _head(content),
                        target="N8")
    rv = _rv(content)
    wf["job"] = {"name": jn, "submitted": True, "attempt": attempt,
                 "clean_ok": True, "submit_ts": ts, "closed_odbs": closed,
                 "memory_mb": snap["job"]["memory_mb"], "recipe": snap["recipe"],
                 "lck_exists": rv.get("lck_exists"), "sta_exists": rv.get("sta_exists"),
                 "status_attr": rv.get("job_status_attr"), "submitted_at": st.now_iso()}
    return Hop(next="N7")


#: Driver-layer fatal signatures.  The table itself now lives in
#: agent/failure_modes.py (``FM.DRIVER_FATAL``) -- knife 3 shipped two
#: independent copies of it, N7's and N8's, and they drifted.  This alias stays
#: so a reader looking for "where are the fatal strings" lands here and is sent
#: to the single owner.  Ordering matters for readability only (the first hit
#: becomes the evidence line), which is why the human message precedes the
#: exception repr.
#: Every needle is quoted from a real Abaqus 2020 output:
#:   runs/2026-10-22_phase5_wf3/hex_run/PlateHoleHex.log
#:     "Abaqus Error: Unable to delete file(s) (['...'],). Please check that ..."
#:     "driverExceptions.FileDeletionError: ['...\\PlateHoleHex.023']"
#:   runs/2026-10-20_phase2_accept/sa_probe_bg/CubeDemo.log
#:     "Abaqus Error: Analysis Input File Processor exited with an error."
#: A healthy log ends with "Abaqus JOB <name> COMPLETED" and carries none of
#: these.  "COMPLETED" in .log is deliberately NOT a success signal -- only
#: .sta may prove a solve finished.
DRIVER_FATAL = FM.DRIVER_FATAL


def _bridge_log_stat():
    """(age_seconds, bytes) of the MCP bridge log, or (None, None).

    This is the only new disk read knife 4 adds OUTSIDE the run directory, and it
    is a plain ``stat()`` on the host -- no MCP call, no socket, no thread.

    Why it exists at all: when the bridge is wedged, every bridge call blocks for
    the full timeout (measured 142 s on 2026-10-22), so probing liveness over the
    wire from inside a monitor loop would convert a human's one-minute CAE
    restart into a machine's two-minute hang.  A log whose mtime stopped moving
    is enough to say "the GUI is not doing anything either".

    Unreadable or missing path returns (None, None): the stall verdict then
    degrades to a pure solver stall, which is the honest answer when the bridge
    log cannot be found.
    """
    try:
        import tempfile
        path = Path(tempfile.gettempdir()) / "abaqus_mcp_socket_bridge.log"
        info = path.stat()
        return (round(time.time() - info.st_mtime, 1), info.st_size)
    except Exception:                            # noqa: BLE001 - recorded
        return (None, None)


def _clean_verified(job):
    """True when this submission's products provably post-date the cleanup.

    node_n6 deletes every <job>.* file and refuses to submit unless the
    directory readback is empty, so files on disk can only come from this
    submit.  An older checkpoint has no `clean_ok` -> the cautious answer.
    """
    return bool(job) and job.get("clean_ok") is True and bool(job.get("submit_ts"))


async def _route_failure(ctx, diag, detail="", source=""):
    """One decision point for "this failed, so where does it go".

    N5 (the pre-submit mesh gate) and N8 (post-solve diagnosis) both use it, so
    both write the same ``diagnosis`` shape, the same ``repair_log`` and the same
    trace wording.

    Why N5 does not literally pass through N8: the gate fires BEFORE a job
    exists, so ``.sta``/``.msg``/``.log`` do not exist and the classifier has no
    evidence to read.  Feeding it an empty directory would land on ``silent``
    (c1) and need a "unless the caller was N5" exception -- the same bug wearing
    a different coat.  Sharing the decision helper keeps the audit trail uniform
    without inventing a second evidence channel; the divergence from the plan
    line "N5 FAIL -> N8 -> N4b" is recorded in the knife-4 acceptance report.
    """
    diag = dict(diag or {})
    diag.setdefault("ts", st.now_iso())
    if source:
        diag["source"] = source
    ctx.wf["diagnosis"] = diag
    route = diag.get("route") or "c2"
    target = diag.get("target") or "N12"
    evidence = diag.get("evidence") or "-"
    ctx.bus.emit("notice", message="[%s] 失败诊断: route=%s evidence=%s -> %s"
                                   % (ctx.node, route, evidence, target))
    detail = detail or ("route %s (%s)" % (route, evidence))
    if not diag.get("counter"):
        return Hop(next=target, status="fail", detail=detail)
    return await ctx.repair_and_retry(diag, detail)


async def node_n7(ctx):
    """求解监控: poll <job>.sta/.msg/.log ON DISK -- zero bridge traffic.

    .sta is the only proof that a solve finished, but a job can also die in
    the driver *before* the solver starts -- and then .sta is never written at
    all (S8, 2026-10-22: FileDeletionError -> 300 s of blind polling).  So
    .log is watched too, at a sampling rate that costs nothing: a local disk
    read, the same channel as .sta, never the bridge.

    Verdict order is fixed: COMPLETED -> solver error -> memory/licence/driver
    death -> stall -> deadline.  Two rules stop this from killing a healthy job:

      * an early verdict needs a consistent scene (no .sta, no .lck, and this
        submit provably cleaned first) -- a half-written .log is not evidence;
      * "no file growth" is only a stall after ``stall_window_s`` AND while
        .lck is still held.  A linear-static solve writes almost nothing, so
        silence is the NORMAL state here; the window is 0.6x timeout_s on
        purpose (see poll.stall_note).
    """
    pol = ctx.policy.get("poll") or {}
    interval = float(pol.get("interval_s", 2.5))
    deadline = time.time() + float(pol.get("timeout_s", 300.0))
    tail = int(pol.get("sta_tail", 25))
    log_tail = int(pol.get("log_poll_tail", 40))
    grace = float(pol.get("startup_grace_s", 15.0))
    every_n = max(1, int(pol.get("log_every_n", 4)))
    stall_window = float(pol.get("stall_window_s", 180.0))
    stall_min = int(pol.get("stall_min_polls", 8))
    stall_every = max(1, int(pol.get("stall_read_every_n", 2)))
    max_polls = int(pol.get("max_polls", 4000))
    jn = ctx.job_name
    sta_name = "%s.sta" % jn
    log_name = "%s.log" % jn
    lck_name = "%s.lck" % jn
    msg_name = "%s.msg" % jn
    started = time.time()
    job = ctx.wf.get("job") or {}
    ctx.wf["job"] = job
    polls = 0
    lck_seen = False
    last_sizes = None
    static_polls = 0
    ever_grew = False
    while True:
        ctx.check_cancel()
        polls += 1
        elapsed = time.time() - started

        # ---- 1/2: the authoritative solver status ------------------------
        content, ok, tag = await ctx.call("read_run_file",
                                          {"name": sta_name, "tail": tail})
        flags = _file_flags(content)
        text = _file_text(content)
        sta_seen = _file_exists(content)
        if sta_seen and not job.get("first_seen_sta_ts"):
            job["first_seen_sta_ts"] = st.now_iso()
        if "THE ANALYSIS HAS COMPLETED SUCCESSFULLY" in text or \
                ("completed" in flags and "error" not in flags and "aborted" not in flags):
            job.update({"outcome": "COMPLETED", "polls": polls,
                        "completed_ts": st.now_iso(), "solve_s": round(elapsed, 2)})
            ctx.bus.emit("notice", message="[N7] 求解完成：第 %d 次轮询，耗时 %.1fs"
                                           % (polls, elapsed))
            return Hop(next="N9", detail="completed after %d polls in %.1fs"
                                          % (polls, elapsed))
        if "aborted" in flags or "error" in flags:
            job.update({"outcome": "FAILED", "polls": polls})
            return Hop(next="N8", status="fail",
                       detail=".sta flags: %s (after %d polls)"
                              % (",".join(flags), polls))

        # ---- 3: memory / licence / driver death (a log with no .sta) -----
        if elapsed <= grace or not sta_seen or polls % every_n == 0:
            lcontent, _, _ = await ctx.call("read_run_file",
                                            {"name": log_name, "tail": log_tail})
            ltext = _file_text(lcontent)
            # Cache the size for the stall sampler below.  Cached on purpose:
            # .log is read every log_every_n polls, the sampler runs every
            # stall_read_every_n, so the sampler sometimes compares the same
            # .log reading twice.  That can only DELAY a stall verdict (a stale
            # reading looks static), never invent one -- the safe direction.
            job["_log_bytes"] = _file_bytes(lcontent)
            c_lck, _, _ = await ctx.call("read_run_file", {"name": lck_name})
            lck_seen = _file_exists(c_lck)
            if lck_seen and not job.get("first_seen_lck_ts"):
                job["first_seen_lck_ts"] = st.now_iso()
            sig = FM.signals(sta_text=text, log_text=ltext,
                             sta_exists=sta_seen, lck_exists=lck_seen, job=job)
            early = FM.fast_fail(sig, ctx.policy)
            if early:
                outcome = {"memory": "MEMORY_FAILED", "license": "LICENSE_FAILED",
                           "driver": "DRIVER_FAILED"}.get(early["kind"], "FAILED")
                job.update({"outcome": outcome, "polls": polls,
                            "failure_kind": early["kind"],
                            "driver_error": early["evidence"]})
                ctx.bus.emit("notice", level="warn",
                             message="[N7] %s 层失败（无 .sta 无 .lck，清理已核实）：%s"
                                     % (early["kind"], early["evidence"]))
                return Hop(next="N8", status="fail",
                           detail="%s: %s" % (early["kind"], early["evidence"]))
            observed = FM.classify(sig, ctx.policy)
            if observed["kind"] in ("memory", "license", "driver") \
                    and not job.get("driver_warned"):
                job["driver_warned"] = observed["evidence"]
                ctx.bus.emit("notice", level="warn",
                             message="[N7] .log 有 %s 类错误串但现场不全"
                                     "（sta=%s lck=%s clean=%s），继续观察不判定：%s"
                                     % (observed["kind"],
                                        "present" if sta_seen else "absent",
                                        "present" if lck_seen else "absent",
                                        "yes" if _clean_verified(job) else "no",
                                        observed["evidence"]))

        # ---- 4: stall -- local byte counts only, never a bridge probe ----
        # Why a triple and not .sta alone: a linear-static .sta can stay 0 bytes
        # for the whole solve, so ".sta did not grow" is the NORMAL state and
        # says nothing.  Only all three being frozen, with .lck still held, is
        # a stall.
        if polls % stall_every == 0:
            mcontent, _, _ = await ctx.call("read_run_file",
                                            {"name": msg_name, "tail": 5})
            kcontent, _, _ = await ctx.call("read_run_file", {"name": lck_name})
            lck_seen = _file_exists(kcontent)
            sizes = (_file_bytes(content), _file_bytes(mcontent),
                     job.get("_log_bytes"))
            if sizes == last_sizes:
                static_polls += 1
            else:
                # An earlier reading is required to call this GROWTH: the first
                # sample always differs from None and would mark every job.
                if last_sizes is not None:
                    ever_grew = True
                last_sizes = sizes
                static_polls = 0
            # ``ever_grew`` separates silence from a stall.  A single-increment
            # linear-static solve writes almost nothing from start to finish, so
            # a frozen triple is its NORMAL state, not evidence.  Measured
            # 2026-11-03 (R_t20, 36,630 elements): .sta/.msg/.log stayed frozen
            # for the whole 208 s solve, the old rule declared a stall at 183 s,
            # and .sta then went on to print THE ANALYSIS HAS COMPLETED
            # SUCCESSFULLY -- a healthy job killed mid-solve, with the run
            # capping itself at L1 over a mesh level that had in fact finished.
            # Only "it moved, then stopped" is evidence.  "It never moved" goes
            # to the deadline instead: that is the honest gap for a job that
            # emits no progress signal, and waiting is the safe direction --
            # a false stall throws away a finished solve.
            if elapsed > stall_window and static_polls >= stall_min \
                    and lck_seen and ever_grew:
                age, _b = _bridge_log_stat()
                job["stall"] = {"stuck": True, "window_s": stall_window,
                                "static_polls": static_polls,
                                "sizes": list(sizes), "bridge_age_s": age,
                                "lck": lck_seen, "ever_grew": ever_grew}
                job.update({"outcome": "STALLED", "polls": polls})
                ctx.bus.emit("notice", level="warn",
                             message="[N7] 作业停滞：%.0fs 内 .sta/.msg/.log 均无增长"
                                     "（%d 次静止采样，.lck 仍被持有）-> 转诊断"
                                     % (elapsed, static_polls))
                return Hop(next="N8", status="fail",
                           detail="stalled: no file growth for %.0fs (%d static polls,"
                                  " lck=present)" % (elapsed, static_polls))

        # ---- 5: hard bounds ----------------------------------------------
        if polls >= max_polls:
            job.update({"outcome": "POLL_LIMIT", "polls": polls})
            ctx.bus.emit("notice", level="warn",
                         message="[N7] 轮询次数达到上限 (%d)，转诊断。" % max_polls)
            return Hop(next="N8", status="fail",
                       detail="poll limit reached (%d polls in %.0fs)"
                              % (polls, elapsed))
        if time.time() > deadline:
            c_lck, _, _ = await ctx.call("read_run_file", {"name": lck_name})
            lck_seen = _file_exists(c_lck)
            job.update({"outcome": "TIMEOUT", "polls": polls,
                        "lck_exists": lck_seen, "sta_exists": sta_seen})
            return Hop(next="N8", status="fail",
                       detail="solve poll timed out after %ss (sta=%s lck=%s)"
                              % (pol.get("timeout_s"),
                                 "present" if sta_seen else "absent",
                                 "present" if lck_seen else "absent"))
        await asyncio.sleep(interval)


async def node_n8(ctx):
    """失败诊断: ok > memory > license > stall > driver > mesh > convergence > silent > unknown.

    The needles and the ORDER live in agent/failure_modes.py; this station only
    gathers evidence from disk and hands over.  That split is what lets the
    injection matrix replay the production judgement instead of imitating it.

    Why the order matters, in one line each (full argument in failure_modes):

      * ``ok`` first -- only ``.sta`` proves a solve finished.  Knife 3 fixed a
        real bug where a stale ``.msg`` still carrying "TIME INCREMENT" sent a
        COMPLETED job back to a re-solve.
      * ``memory`` / ``license`` before ``driver`` -- both write
        "Abaqus Error: ...", which is also a driver needle, so driver-first would
        retry the same oversized request until the budget ran out.
      * ``stall`` before ``driver`` -- a stalled job may still be writing, so the
        "clean up and resubmit" repair would delete live files.
      * ``driver`` before ``mesh``/``convergence`` -- the solver never started, so
        any solver keyword on disk can only be a leftover.

    ``.log`` testifies for driver/memory/license only; it must never feed the
    mesh or convergence scan, because those are the solver's own words.
    """
    pol = ctx.policy.get("poll") or {}
    jn = ctx.job_name
    sta_c, _, _ = await ctx.call("read_run_file",
                                 {"name": "%s.sta" % jn,
                                  "tail": int(pol.get("sta_tail", 25))})
    msg_c, _, _ = await ctx.call("read_run_file",
                                 {"name": "%s.msg" % jn,
                                  "tail": int(pol.get("msg_tail", 60))})
    log_c, _, _ = await ctx.call("read_run_file",
                                 {"name": "%s.log" % jn,
                                  "tail": int(pol.get("log_tail", 20))})
    # The lock state decides whether "no file growth" is a stall at all, and it
    # is a local disk read like the other three -- still zero bridge traffic.
    lck_c, _, _ = await ctx.call("read_run_file", {"name": "%s.lck" % jn})
    job = ctx.wf.get("job") or {}
    sig = FM.signals(
        sta_text=_file_text(sta_c), msg_text=_file_text(msg_c),
        log_text=_file_text(log_c),
        sta_flags=_file_flags(sta_c), msg_flags=_file_flags(msg_c),
        log_flags=_file_flags(log_c),
        sta_exists=_file_exists(sta_c), msg_exists=_file_exists(msg_c),
        log_exists=_file_exists(log_c), lck_exists=_file_exists(lck_c),
        sta_bytes=_file_bytes(sta_c), msg_bytes=_file_bytes(msg_c),
        log_bytes=_file_bytes(log_c),
        job=job, stall=job.get("stall"))
    diag = FM.classify(sig, ctx.policy)

    # ---- route ok: the solve really finished (.sta is the only proof) -----
    if diag["kind"] == "ok":
        if _clean_verified(job):
            ctx.wf["diagnosis"] = {"route": "ok", "kind": "ok",
                                   "evidence": "sta completed on disk",
                                   "target": "N9", "ts": st.now_iso(),
                                   "confidence": "verified"}
            ctx.bus.emit("notice",
                         message="[N8] .sta 显示已完成且清理已核实：N7 漏判，直接取数。")
            return Hop(next="N9", detail="completed on disk; diagnosis skipped")
        ctx.wf["diagnosis"] = {"route": "ok", "kind": "ok",
                               "evidence": "completed but cleanup unverified",
                               "target": "N12", "ts": st.now_iso(),
                               "confidence": "verified"}
        ctx.bus.emit("notice", level="warn",
                     message="[N8] .sta 已完成但清理未核实（clean_ok/submit_ts 缺失）："
                             "拒绝用来路不明的 .odb 出结论 -> N12")
        return Hop(next="N12", status="fail",
                   detail="completed on disk but the clean-before-submit receipt is missing")

    # ---- knife 7: a failed NON-reference level is a missing row, not a verdict
    # Plan section 2.7: the reference level carries the criteria, so its failure
    # means there is nothing to compare and a human must look (rc 5).  Any other
    # level failing just means the trend cannot be established -- that caps the
    # ladder, it does not fail the run.  Recording the row as missing is what
    # stops a two-point "trend" from being drawn through the gap.
    #
    # The repair ladder runs first and unchanged: only its GIVE-UP outcome (the
    # hop to N12) is diverted, so the per-level budget stays in one place.
    hop = await _route_failure(ctx, diag, source="N8")
    if ctx.level_tag and not ctx.is_reference_level and hop.next == "N12":
        (ctx.study.setdefault("rows", {})).setdefault(ctx.level_tag, {}).update(
            {"tag": ctx.level_tag, "ok": False, "job": ctx.job_name,
             "why": "求解失败（%s）：%s" % (diag.get("kind"), diag.get("evidence") or "-"),
             "reference": False})
        ctx.bus.emit("notice", level="warn",
                     message="[N8] %s 求解失败且修复预算用尽：该档记为缺失，"
                             "收敛趋势因此无法建立（封顶到 L1，不判偏差）。"
                             % ctx.level_tag)
        return Hop(next="N9a", status="fail",
                   detail="level %s missing: %s" % (ctx.level_tag, diag.get("evidence") or "-"))
    return hop


def _criteria_verdict(dev_p, dev_s, tol, p_key, s_key):
    """Decide PASS / DEVIATION and build the human-readable detail.

    Knife 3.5: a metric whose deviation cannot be computed counts as NOT
    passing -- never as PASS.  Returns (status, detail, max_ratio) where
    max_ratio is (dev / tol) of the worst metric, or None when a deviation is
    not computable.  This is the single place where "is the number right?"
    turns into a machine-decidable answer.
    """
    rows = (("primary", p_key, dev_p), ("secondary", s_key, dev_s))
    ratios = []
    for _slot, _key, _dv in rows:
        ratios.append((float(_dv) / tol) if ((_dv is not None) and tol) else None)
    ok = all((r is not None) and (r <= 1.0) for r in ratios)
    if ok:
        return "PASS", "", max(ratios)
    parts = []
    for (_slot, _key, _dv), _r in zip(rows, ratios):
        if _dv is None:
            parts.append("%s %s dev n/a (not computable)" % (_slot, _key))
        else:
            parts.append("%s %s dev %.3e (%.2fx tol)" % (_slot, _key, _dv, _r))
    return ("DEVIATION", "; ".join(parts),
            (max(ratios) if all(r is not None for r in ratios) else None))


def _l1_force(task_type, params):
    """Applied load (N) that the fixed face's reaction must cancel.

    plate: sigma (MPa) * half width (mm) * thickness (mm)  -> N
    shell: sigma (MPa) * 2*pi*R_mid*t (mm^2)               -> N
    cube:  pressure (Pa) * edge^2 (m^2)                    -> N
    """
    p = params or {}
    if task_type == TS.PLATE:
        return (float(p.get("sigma") or 0.0)
                * (float(p.get("plate_wid") or 0.0) / 2.0)
                * float(p.get("thick") or 0.0))
    if task_type == TS.SHELL_CYL:
        # One home for the area: shell_top_area is algebraically identical to
        # pi*(R^2-r^2), which is the number the CAD solid implies.  Computing it
        # here a second time would be two places to disagree about what "the
        # applied force" means.
        return float(p.get("sigma") or 0.0) * TS.shell_top_area(p)
    return float(p.get("pressure") or 0.0) * float(p.get("edge") or 0.0) ** 2


def _l1_ref_disp(task_type, params):
    """Order-of-magnitude sigma*L/E used for the unit self-check.

    Any mm/MPa vs SI mix-up shifts this by 1e3..1e6, which is exactly the
    class of bug that once shipped a plate displacement 1e6 too small.
    """
    p = params or {}
    e = float((p.get("material") or {}).get("E") or 2.1e11)
    if task_type == TS.PLATE:
        # sigma and E both in MPa, L in mm
        return float(p.get("sigma") or 0.0) / (e / 1.0e6) * float(p.get("plate_len") or 0.0)
    if task_type == TS.SHELL_CYL:
        # The axial column is H tall, and the axial stress is sigma itself (no
        # Poisson contraction in the direction of the load), so this is not an
        # order-of-magnitude estimate here -- it is the exact 1D answer.
        return float(p.get("sigma") or 0.0) / (e / 1.0e6) * float(p.get("height") or 0.0)
    return float(p.get("pressure") or 0.0) / e * float(p.get("edge") or 0.0)


def _l1_load_sign(task_type):
    """Direction of the applied load along the component being summed.

    plate: far-field tension pulls the END face towards +X  -> +1
    shell: nodal forces on the TOP ring push down, along -Z  -> -1
    cube:  pressure on TOP pushes down, i.e. along -Z        -> -1

    The reaction on the fixed face is the *negative* of this.  Deriving it
    instead of hardcoding one sign is what the cube exposed: its reaction is
    +RF3 (+1.0e7 N) while the plate's is -RF1 (-1.0e4 N), so a single
    ``sign: -1`` knob failed every cube run with rel = 2.0.
    """
    return 1.0 if task_type == TS.PLATE else -1.0


def _l1_entry(row, task_type, params, cfg):
    """L1 = reaction balance + loading direction + unit scaling (knife 3.5)."""
    cfg = cfg or {}
    rel_tol = float(cfg.get("rel_tol") or 1.0e-6)
    if not isinstance(row, dict):
        return V.entry("unavailable", reason="physics_check.json missing")
    if not row.get("has_rf"):
        return V.entry("unavailable", reason="ODB has no RF field")
    rf = row.get("rf_sum")
    if rf is None:
        return V.entry("unavailable", reason="reaction sum unavailable")
    f_app = _l1_force(task_type, params)
    expected = (-_l1_load_sign(task_type)) * f_app
    dev = (abs(float(rf) - expected) / abs(expected)) if expected else None
    checks = [{"name": "reaction resultant",
               "status": "pass" if (dev is not None and dev <= rel_tol) else "fail",
               "value": float(rf), "expect": expected, "rel": dev}]
    if task_type == TS.PLATE:
        u1 = row.get("max_U1")
        checks.append({"name": "tension direction (+U1)",
                       "status": "pass" if (u1 or 0.0) > 0.0 else "fail", "value": u1})
    else:
        u3 = row.get("min_U3")
        checks.append({"name": "compression direction (-U3)",
                       "status": "pass" if (u3 or 0.0) < 0.0 else "fail", "value": u3})
    ref = _l1_ref_disp(task_type, params)
    got = row.get("max_U_mag")
    ratio = (float(got) / ref) if (ref and got is not None) else None
    checks.append({"name": "unit scaling |U|/(sigma*L/E)",
                   "status": "pass" if (ratio is not None and 0.1 <= ratio <= 10.0) else "fail",
                   "value": ratio, "band": [0.1, 10.0]})
    bad = [c["name"] for c in checks if c["status"] != "pass"]
    out = V.entry("failed" if bad else "achieved", rel_tol=rel_tol, checks=checks,
                  set=row.get("set"), fallback=row.get("rf_fallback"))
    if bad:
        out["reason"] = "failed: " + ", ".join(bad)
    return out


def _abaqus_version(ctx):
    """Kernel-reported version string, when the env fingerprint has it.

    The fingerprint stores ``{"value": ..., "source": ...}`` because *where*
    the version came from is part of the evidence; callers comparing versions
    want the bare value (knife 3.5 shipped this returning the whole dict, which
    made every L2 comparison fail as "recorded on Abaqus 2020, running
    {'source': ...}").
    """
    kernel = (ctx.wf.get("env") or {}).get("kernel") or {}
    ver = kernel.get("abaqus")
    if isinstance(ver, dict):
        ver = ver.get("value")
    return str(ver) if ver else None


def _study_result(ctx):
    """Run the three-level judgement over the rows recorded so far.

    Pure: no bridge, no disk beyond state.  The same function the offline replay
    script calls, so "in-run said monotone, replay says diverging" cannot happen
    without both lying.
    """
    import mesh_study as MS
    rows = _level_rows(ctx)
    if not rows:
        return None
    cfg = dict(ctx.task_entry.get("mesh_study") or {})
    levels = [{"tag": r.get("tag"), "elements": r.get("elements"),
               "nodes": r.get("nodes"), "ok": bool(r.get("ok")),
               "reference": bool(r.get("reference")),
               "values": dict(r.get("values") or {})} for r in rows]
    return MS.judge(cfg, levels)


async def _run_finest_checks(ctx, rv):
    """L1 and L4, pinned to the FINEST level (plan section 2.6).

    Why not every level: L1 sums a reaction on a real ODB and L4 re-reads that
    same ODB with a second process.  Running both three times buys no new
    information (the BC is identical) and costs about 40 s of bypass startup.
    Why the finest and not the reference: these two levels answer "is the number
    we are about to quote readable and balanced", and the number the report
    quotes comes from the finest mesh.
    """
    task_type = (ctx.wf.get("task_card") or {}).get("task_type")
    params = (ctx.wf.get("task_card") or {}).get("params") or {}
    cfg = ((ctx.task_entry.get("verification") or {}).get("levels") or {})
    out = {}

    l1cfg = cfg.get("L1") or {}
    if l1cfg.get("enabled"):
        row = _read_json_artifact(ctx, "physics_check.json")
        if not isinstance(row, dict):
            content, _ok, _tag = await ctx.call("run_python",
                                                {"code": ctx.code("l1_check")})
            row = _read_json_artifact(ctx, "physics_check.json") or _rv(content)
        out["l1"] = _l1_entry(row, task_type, params, l1cfg)
        out["l1_row"] = row if isinstance(row, dict) else None
        if isinstance(row, dict):
            ctx.add_artifact("physics_check.json")

    l4cfg = cfg.get("L4") or {}
    if l4cfg.get("enabled"):
        import crosscheck as X
        res = await asyncio.to_thread(X.evaluate, l4cfg, params, rv,
                                      ctx.run_dir, ctx.job_name)
        out["l4"] = V.l4_status(l4cfg, res, rv)
        out["l4_result"] = res
        for name in ("crosscheck.json", "crosscheck_params.json"):
            if (ctx.run_dir / name).is_file():
                ctx.add_artifact(name)
        if res.get("status") == "achieved":
            ctx.bus.emit("notice", message="[N9] L4 双通道一致（%s 档）：%s"
                                           % (ctx.level_tag or "-", res.get("reason")))
        elif res.get("status") == "mismatch":
            ctx.bus.emit("notice", level="warn",
                         message="[N9] L4 双通道不一致：%s" % res.get("reason"))
        else:
            ctx.bus.emit("notice", level="warn",
                         message="[N9] L4 旁路不可用（等级封顶）：%s" % res.get("reason"))
    ctx.wf["finest_level"] = ctx.level_tag or None
    return out


def _criteria_authorization(study):
    """May the criteria comparison be read as a statement about accuracy?

    Knife 15.  This is the gate knife 13 wrote down as #114 and knife 14 met in
    the wild: the tet run's ``result_summary.deviation`` said

        primary KT_gross 0.50%   (inside the 1% band -- looks fine)
        secondary U3_MIN 8.47%   (8.47x tol)

    while L2 had already judged the same three levels oscillating.  Both numbers
    are arithmetic on a mesh with no limit, so neither may be quoted as "how far
    off the model is" -- but the record, the report and the QA answer all read
    them as if they could.  A reader then goes and checks the extraction
    convention, which is not what is wrong.

    The decision is made ONCE, here, and recorded next to the numbers.  What it
    does NOT do is change the run's fate:

    * unauthorized is not a PASS -- a criteria PASS on a refused mesh is already
      relabelled by :func:`_gate_on_mesh` (NOT_ENOUGH / SUSPECT) or turned into
      a deviation by L2 ``hard`` (HARD_FAIL).
    * unauthorized is not a deviation either -- a NOT_ENOUGH study on a run that
      reproduced the calibrated recipe must still be rc 0, or every size without
      a clean refinement family could never pass.

    ``authorized`` therefore answers exactly one question: *does this number
    describe the model, or only the mesh that happened to run?*
    """
    verdict = str((study or {}).get("verdict") or "")
    if not verdict:
        # No level loop at all (single-level package): the criteria never
        # claimed grid independence, so there is nothing to refuse.  This is
        # also the shape of a resumed checkpoint from before knife 7.
        return {"authorized": True, "level": None, "verdict": None, "why": ""}
    if verdict == "PASS":
        return {"authorized": True, "level": "L2", "verdict": verdict, "why": ""}
    why = ""
    for reason in (study.get("reasons") or []):
        if reason:
            why = str(reason)
            break
    return {"authorized": False, "level": "L2", "verdict": verdict,
            "why": why or ("three-level study verdict %s" % verdict)}


def _auth_clause(rs):
    """``（不作数：L2 判了发散/震荡）`` -- printed right after a deviation number.

    Discipline 8 in one line: the refusal sits next to the digit it refuses,
    not in a paragraph three lines further down.  Empty string when the
    comparison was authorized (or when the summary predates this field).
    """
    dev = ((rs or {}).get("deviation") or {})
    if dev.get("authorized") is not False:
        return ""
    return "（不作数：%s %s）" % (dev.get("auth_level") or "L2",
                                 CV.verdict_zh(dev.get("mesh_verdict")))


def _gate_on_mesh(status, status_detail, verdict):
    """Stop a criteria PASS from meaning more than the mesh can support.

    The criteria compares the REFERENCE level's numbers against the calibrated
    reference -- i.e. it answers "did this run reproduce the recipe", not "is the
    answer grid-independent".  When the three-level study says the mesh claim was
    never established (``NOT_ENOUGH``) or moved the wrong way (``SUSPECT``), a
    bare ``PASS`` on the same page is read as "verified" by everyone who did not
    also read L2.  Knife 10 labels it instead of hiding it.

    The trigger set is deliberately asymmetric and small:

    ``NOT_ENOUGH`` / ``SUSPECT``
        label the criteria (this function).
    ``HARD_FAIL``
        NOT labelled here -- it is already a deviation, and re-labelling a
        failure is how a rc=6 turns into prose.
    ``PASS`` / anything else
        untouched.

    Only a PASS is ever relabelled.  A ``DEVIATION`` keeps its own name: numbers
    that came out wrong on a mesh with no convergence claim are still numbers a
    human has to look at, and softening them to "not authorised" would erase the
    one signal that says "this is wrong".
    """
    if verdict not in ("NOT_ENOUGH", "SUSPECT"):
        return status, status_detail
    if not str(status or "").startswith("PASS"):
        return status, status_detail
    clause = "unauthorized: mesh %s" % verdict
    text = str(status)
    if text.endswith(")"):
        new_status = text[:-1] + "; " + clause + ")"
    else:
        new_status = "%s(%s)" % (text, clause)
    detail = ("判据 PASS 只说明基准档复现了标定配方；三档网格判为 %s，"
              "网格无关性未成立，这个 PASS 不作为交付依据" % verdict)
    if status_detail:
        detail = "%s；%s" % (status_detail, detail)
    return new_status, detail


async def _verification_summary(ctx, rv, criteria_status, calibration_void=None,
                                mesh_verdict=None):
    """Assemble the L0..L4 ladder for this run (knife 3.5; three-level in 7).

    Every level is filled in, even when it is skipped: a missing key would
    silently read as "not attempted" and the report would lose the reason.

    Where each level's data comes from (plan section 2.6):

    ======  =====================================================
    L0      all three levels finished (not just the last one)
    L1      the FINEST level's reaction balance
    L2      this run's three-level study (mesh_study.judge)
    L3      the three-point EXTRAPOLATED value, not one level's raw number
    L4      the FINEST level's bypass re-read
    ======  =====================================================

    ``calibration_void`` is the reason the reference does not apply to the mesh
    that ran, or None.  Only L3 consumes it -- it is the level that compares a
    measured number against somebody else's number, and that comparison needs a
    mesh the reference describes.
    """
    card = ctx.wf.get("task_card") or {}
    task_type = card.get("task_type")
    params = card.get("params") or {}
    decl = card.get("verification") or {}
    cfg = decl.get("levels") or {}
    job = ctx.wf.get("job") or {}
    finest = ctx.wf.get("finest_checks") or {}
    levels = {}

    # L0 -- finished.  With three levels "the job finished" is not enough: one
    # failed level means the trend was never established, and calling that L0
    # achieved would let the chain reach L2 on two numbers.
    study = ctx.wf.get("study") if ctx.level_tag else None
    rows = _level_rows(ctx) if study else []
    missing = [r.get("tag") for r in rows if not r.get("ok")]
    outcome = str(job.get("outcome") or "")
    if rows:
        if missing:
            levels["L0"] = V.entry("failed",
                                   reason="档 %s 未完成，趋势无法建立"
                                          % ", ".join(str(t) for t in missing))
        else:
            levels["L0"] = V.entry("achieved",
                                   note="三档全部 COMPLETED（%s）"
                                        % "/".join(str(r.get("tag")) for r in rows))
    elif outcome == "COMPLETED":
        levels["L0"] = V.entry("achieved",
                               note="sta COMPLETED, polls=%s" % job.get("polls"))
    else:
        levels["L0"] = V.entry("failed",
                               reason="job outcome=%s" % (outcome or "unknown"))

    # L1 -- physically sound (reaction balance, direction, unit scaling)
    l1cfg = cfg.get("L1") or {}
    if not l1cfg.get("enabled"):
        levels["L1"] = V.entry("waived", reason=l1cfg.get("waiver") or "disabled in policy")
    elif finest.get("l1"):
        levels["L1"] = finest["l1"]
    else:
        levels["L1"] = V.entry("not_attempted",
                               reason="最细档 %s 没有产出，L1 无从求和"
                                      % (ctx.finest_tag or "-"))

    # L2 -- mesh convergence, from THIS run's own three-level study
    l2cfg = cfg.get("L2") or {}
    if l2cfg.get("enabled"):
        levels["L2"] = V.l2_status(l2cfg, _study_result(ctx))
    else:
        levels["L2"] = V.entry("waived", reason=l2cfg.get("waiver") or "disabled in policy")

    # L3 -- third-party reference (a self-calibration must NOT reach this)
    l3cfg = cfg.get("L3") or {}
    crit = card.get("criteria") or {}
    # None means "this card predates the anchor block", which l3_status turns
    # back into the old criteria gate.  False means "the curve was asked and
    # refused" -- that is a fact about this geometry, not a legacy card.
    _anchor_row = crit.get("anchor")
    anchor_applies = (bool(_anchor_row.get("applies"))
                      if isinstance(_anchor_row, dict) else None)
    if l3cfg.get("enabled"):
        prov = crit.get("provenance") or {}
        target = (prov.get("third_party") or {}).get("target_metric")
        # Knife 7: compare the number mesh_study decided is quotable, not the
        # luckiest of three meshes and not a second opinion computed here.  That
        # module owns the arithmetic AND the choice between the three-point value
        # and the finest mesh's own reading (order trust floor); duplicating the
        # choice here is how a report ends up saying "compared the extrapolation"
        # while the deviation was computed from the raw number.
        study_res = _study_result(ctx)
        measured = None
        source = None
        if study_res and target:
            metric = study_res.get("primary")
            if metric == target:
                measured = study_res.get("measured_value")
                source = study_res.get("measured_source")
            else:
                # A study primaried on a different metric: fall back to the
                # finest level's own value for THIS target and say so.
                fin_row = (ctx.study.get("rows") or {}).get(ctx.finest_tag) or {}
                measured = (fin_row.get("values") or {}).get(target)
                source = "finest_raw" if measured is not None else None
        elif target:
            # Knife 17: a single-level package has no level loop, so there is no
            # study to quote and no extrapolation to prefer.  Before this branch
            # ``measured`` stayed None, so L3 was permanently ``unavailable`` and
            # a declared ``target_level: 3`` could never be reached -- the shell
            # package would have shipped with a ladder that cannot go past 2.
            #
            # The number comes from the run that actually happened (N9 stores it
            # in ``reference_metrics`` for both the one-level and the three-level
            # path), and it is tagged ``single_level`` so a reader can see that
            # the anchor was met by ONE mesh.  That is a weaker claim than
            # ``extrapolated`` and the note has to say which one it is; what it
            # is NOT is unevaluated.
            ref = ctx.wf.get("reference_metrics") or {}
            if ref.get("p_key") == target:
                measured = ref.get("p_val")
            else:
                measured = (ref.get("raw") or {}).get(target)
            source = "single_level" if measured is not None else None
        # Knife 13: a thickness-corrected anchor was calibrated against ONE
        # reading of the study (the finest mesh's own value).  The other reading --
        # the three-point extrapolation -- is 2.5% away on the calibration board,
        # which is wider than the 2% band, so comparing the two against each other
        # would fail a run for a reason that has nothing to do with its geometry.
        # Quote the reading the anchor was built on; it is also the more
        # conservative of the two, so no trust floor is being overridden.
        _want_src = (prov.get("third_party") or {}).get("expected_source")
        if _want_src and target and source != _want_src:
            if _want_src == "finest_raw":
                fin_row = (ctx.study.get("rows") or {}).get(ctx.finest_tag) or {}
                _v = (fin_row.get("values") or {}).get(target)
                if _v is not None:
                    measured, source = _v, "finest_raw"
        # The residual step belongs to the study's PRIMARY metric.  Hand it over
        # only when the anchor is comparing that same metric: a step measured on
        # KT says nothing about how far U3 still moves (knife 4's "one value,
        # one place" -- two quantities must not share an error bar).
        mesh_step = (study_res.get("step_rel")
                     if (study_res and target and study_res.get("primary") == target)
                     else None)
        levels["L3"] = V.l3_status(bool(crit.get("exact")), prov,
                                   l3cfg.get("requires_provenance"),
                                   # "Were the criteria met?", not "does the label
                                   # equal PASS".  Any PASS variant counts: the
                                   # prefix says the numbers were accepted, the
                                   # parenthesis says what could not be claimed.
                                   str(criteria_status).startswith("PASS"),
                                   measured=measured,
                                   measured_source=source,
                                   degraded_reason=crit.get("degraded_reason"),
                                   calibration_void=calibration_void,
                                   # Knife 11: the anchor decides whether L3 may
                                   # judge.  A card frozen before this block
                                   # existed yields None, which keeps the old
                                   # gate -- replaying an old checkpoint must not
                                   # change its verdict.
                                   anchor_applies=anchor_applies,
                                   # Asymmetry on purpose (knife 10): with
                                   # NOT_ENOUGH there is no discretisation error
                                   # estimate at all, so landing inside a 1%
                                   # anchor band is luck, not evidence.  With
                                   # SUSPECT the values did move in a measurable
                                   # range, and the anchor is the only thing that
                                   # can say whether the number is still right --
                                   # suppressing it there would delete the one
                                   # piece of evidence that can settle the doubt.
                                   #
                                   # Knife 15 adds HARD_FAIL to the withdrawing
                                   # set.  It is the one verdict where the
                                   # anchor cannot even be a falsifier: the
                                   # sequence has no limit, so "it agrees with
                                   # Howland today" says nothing about where it
                                   # is going.  SUSPECT keeps its claim, for the
                                   # reason above.
                                   #
                                   # Knife 11: NOT_ENOUGH is not always "no error
                                   # bar".  When the three levels are a decaying
                                   # sequence whose ratios are merely unequal, the
                                   # last step is still a measured bound, so L3
                                   # gets ``mesh_step`` and withdraws the claim
                                   # only if that movement could cross the band.
                                   # Without this, a size whose only sin is our
                                   # own seed schedule could never PASS the anchor
                                   # -- it could only fail it.
                                   # Knife 15: the verdict goes over as the
                                   # verdict, not as a boolean.  Which verdicts
                                   # withdraw the claim (NOT_ENOUGH and
                                   # HARD_FAIL) is decided next to the mapping
                                   # table in verification.py, so a reader of
                                   # that module can see the whole rule.
                                   mesh_void=(mesh_verdict or False),
                                   mesh_step=mesh_step)
        if levels["L3"].get("status") == "achieved":
            ctx.bus.emit("notice", message="[N9b] L3 第三方锚点达成：%s"
                                           % levels["L3"].get("note"))
    else:
        levels["L3"] = V.entry("waived", reason=l3cfg.get("waiver") or "disabled in policy")

    # L4 -- two channels (bypass reader in its own process)
    l4cfg = cfg.get("L4") or {}
    if not l4cfg.get("enabled"):
        levels["L4"] = V.entry("waived", reason=l4cfg.get("waiver") or "disabled in policy")
    elif finest.get("l4"):
        levels["L4"] = finest["l4"]
    else:
        levels["L4"] = V.entry("not_attempted",
                               reason="最细档 %s 没有产出，L4 无文件可读"
                                      % (ctx.finest_tag or "-"))

    return V.summarize(levels, target_level=decl.get("target_level"))


def _deviation_detail(vsum):
    """Which level actually failed this run, and why -- named, not assumed.

    Knife 4 replaced two lies that lived in one line of N9:

    * the failing level was hardcoded to L4, so an L3 anchor miss was reported
      as "verification: cross-channel mismatch" while the console one line
      earlier said ``[N9] L4 双通道一致``;
    * when that hardcoded level had no ``reason`` key (an achieved L4 carries
      ``note``/``items`` instead), the caller fell back to a literal string --
      which is how a report ends up naming a check that passed.

    Order is ``V.LEVELS`` (L0..L4) so the lowest-numbered hard failure wins:
    a broken reading at L1 outranks whatever L3 makes of the number.
    """
    lv = (vsum or {}).get("levels") or {}
    for name in V.LEVELS:
        row = lv.get(name) or {}
        if row.get("hard") is True:
            return "%s %s: %s" % (name, row.get("status") or "failed",
                                  row.get("reason") or "no reason recorded")
    # is_deviation() also fires on a bare L4 ``failed`` (mismatch is not marked
    # hard -- see V.is_deviation).  Fall through to whichever row failed.
    for name in V.LEVELS:
        row = lv.get(name) or {}
        if row.get("status") == "failed":
            return "%s failed: %s" % (name, row.get("reason") or "no reason recorded")
    l4 = lv.get("L4") or {}
    return "L4 %s: %s" % (l4.get("status") or "unknown",
                          l4.get("reason") or l4.get("note") or "-")


def _calibration_state(ctx):
    """Is the mesh that ran the one the reference numbers were measured on?

    ``TS.derive`` keys the calibration off the REQUESTED seeds, taken from the
    spec.  A repair that scales those seeds or swaps the element family leaves
    the spec untouched, so the criteria stay marked ``exact`` while the mesh on
    disk is no longer the calibrated one.  This answers the question the
    criteria cannot: not "is the number right" but "was the number ever
    comparable to the reference".

    The authority is the policy's own flag: ``n4b_presets.<key>.calibrated``
    marks the recipe the reference numbers were measured on, and
    ``_effective_recipe`` folds that into ``recipe["calibrated"]`` (the flag AND
    no seed/arc scaling AND arc refinement still on).  This function unpacks
    that flag into the individual reasons a human needs to read.

    What is deliberately NOT consulted: ``task_card.mesh_plan``.  A policy
    pointer injection rewrites ``tasks.<t>.mesh_preset`` *before* N2 freezes the
    card, so the card records the INJECTED recipe.  Comparing against it called
    a repair that restored the calibrated mesh "off-calibration" and failed the
    run with rc=6 on numbers that were 5.5e-08 from the reference (R1b,
    2026-10-26).  The card says what was requested; the recipe says what ran --
    the same lesson N5 learned one station earlier.

    Seeds are not re-compared here either: ``TS`` keys the calibration table off
    ``plate_signature`` (geometry + seed + seed_arc) taken from the SPEC, so a
    spec-level seed change already arrives as ``criteria.exact = False`` and
    never reaches this function.  What CAN move without touching the spec is the
    repair's scaling factor, which is exactly what ``seed_scale`` reports.

    Knife 17 moved the element-shape requirement into the policy.  It used to be
    the literal ``"HEX"``, which is true only of a reference MEASURED ON A HEX
    MESH: the plate's KT came out of one particular hex discretisation, so a tet
    mesh is genuinely not comparable to it.  A closed-form reference has no such
    mesh -- ``u3 = p*H/E`` is what the continuum does, and demanding HEX for it
    would reject the only correct discretisation of a 2.5 mm wall (a tet there is
    a placeholder: three layers through the wall is ~7.6e7 elements).  So the
    package declares ``verification.calibration_shape``: a shape name, or
    ``ANY``.  ``ANY`` is an escape hatch and is therefore not self-certifying --
    it must carry ``calibration_why`` saying why this reference has no mesh of
    its own, or it is refused here.  Absent the key the old ``HEX`` gate stands,
    so no existing package changes meaning.

    Returns ``(valid, reasons)``; ``reasons`` is empty when valid.
    """
    recipe = ctx.mesh_recipe
    preset = recipe.get("preset") or {}
    reasons = []
    if not preset:
        reasons.append("no n4b preset resolved for this task (preset_key=%r)"
                       % (recipe.get("preset_key"),))
    decl = ctx.task_entry.get("verification") or {}
    want = str(decl.get("calibration_shape") or "HEX").strip().upper()
    shape = str(recipe.get("elem_shape") or "HEX").upper()
    if want == "ANY":
        if not str(decl.get("calibration_why") or "").strip():
            reasons.append("calibration_shape=ANY without calibration_why: an "
                           "unconditional shape waiver is not accepted")
    elif shape != want:
        reasons.append("element shape %s (the reference requires %s)" % (shape, want))
    if not preset.get("calibrated"):
        reasons.append("preset %r is not flagged calibrated"
                       % (recipe.get("preset_key"),))
    for label, scale in (("seed", recipe.get("seed_scale")),
                         ("hole-arc", recipe.get("arc_scale"))):
        try:
            moved = abs(float(scale) - 1.0) > 1e-12
        except (TypeError, ValueError):
            moved = True
        if moved:
            reasons.append("%s scaled by %s" % (label, _g(scale)))
    if recipe.get("arc_refine") is False:
        reasons.append("hole-arc refinement disabled")
    return (not reasons, reasons)


async def node_n9(ctx):
    """后处理: extract the package's primary/secondary metrics from the ODB.

    Which numbers matter is declared by the task package
    (tasks.<t>.metrics), so the station body never hardcodes a physics
    quantity.  The kernel writes result_raw.json as the authoritative copy;
    this station reads that file (second channel) and falls back to parsing the
    tool result only if it is missing.
    """
    pol = ctx.policy.get("poll") or {}
    retries = int(pol.get("odb_retries", 6))
    wait = float(pol.get("odb_retry_wait_s", 3.0))
    odb_name = "%s.odb" % ctx.job_name
    metrics = ctx.task_entry.get("metrics") or {}
    primary = metrics.get("primary") or {}
    secondary = metrics.get("secondary") or {}
    content = ""
    for attempt in range(1, retries + 1):
        ctx.check_cancel()
        content, ok, tag = await ctx.call("run_python", {"code": ctx.code("extract")})
        if ok:
            break
        c_odb, _, _ = await ctx.call("read_run_file", {"name": odb_name})
        ctx.bus.emit("notice", level="warn",
                     message="[N9] ODB 取数失败（第 %d/%d 次，odb exists=%s）：%s"
                             % (attempt, retries, _file_exists(c_odb), _head(content, 100)))
        if attempt < retries:
            await asyncio.sleep(wait)
    else:
        # A non-reference level that cannot be read is a missing row, not a
        # broken run -- the reference level still has to be judged by a human.
        if ctx.level_tag and not ctx.is_reference_level:
            return ctx.level_missing("ODB 取数失败 %d 次" % retries)
        return ctx.fail("ODB extraction failed after %d tries" % retries)
    rv = _read_json_artifact(ctx, "result_raw.json") or _rv(content)
    p_key, s_key = primary.get("key"), secondary.get("key")
    p_val, s_val = rv.get(p_key), rv.get(s_key)
    if p_val is None or s_val is None:
        if ctx.level_tag and not ctx.is_reference_level:
            return ctx.level_missing("取数没有数值（%s / %s）" % (p_key, s_key))
        return ctx.fail("extraction returned no numbers (%s / %s): %s"
                        % (p_key, s_key, _head(content, 120)))
    card = ctx.wf.get("task_card") or {}
    crit = card.get("criteria") or {}
    exp_p, exp_s = crit.get(primary.get("expect")), crit.get(secondary.get("expect"))
    dev_p = _dev(p_val, exp_p)
    dev_s = _dev(s_val, exp_s)
    tol = float(crit.get("tol") or 0.01)
    if crit.get("exact"):
        status, status_detail, max_ratio = _criteria_verdict(
            dev_p, dev_s, tol, p_key, s_key)
    else:
        # No reference value for this geometry/seed: PASS means "the run
        # finished", never "the numbers are right".  The report says so.
        status, status_detail, max_ratio = (
            "PASS(no-calibration: completion only)", "", None)

    # ---- was the number comparable at all? (knife 4) ---------------------
    # A repair can move the mesh off the calibrated recipe.  The criteria still
    # say "exact" (they were keyed off the requested seeds), so the verdict has
    # to be re-labelled or the report claims a comparison that never happened.
    #
    # Knife 7: judged on the REFERENCE level only.  The reference values were
    # measured on that mesh, so comparing M3's numbers against them would answer
    # the wrong question -- and every level but the reference carries a deliberate
    # seed scale, which `_calibration_state` would read as "repaired".
    with_study = bool(ctx.level_tag)
    if with_study and not ctx.is_reference_level:
        # Record this level's numbers and leave the judgement to N9b.
        (ctx.study.setdefault("rows", {})).setdefault(ctx.level_tag, {}).update(
            {"tag": ctx.level_tag, "ok": True, "job": ctx.job_name,
             "odb": rv.get("odb"), "values": {p_key: p_val, s_key: s_val},
             "p_key": p_key, "s_key": s_key, "reference": False})
        # Knife 12b: the count the RATIO must use is the one this level was
        # actually meshed with at N4b, not the count N5a's throwaway mesh
        # produced.  Same number on an untouched recipe, but after a repair the
        # two differ, and the study would then be judging a mesh nobody solved.
        ctx.study["rows"][ctx.level_tag].update(_meshed_counts(ctx))
        if ctx.is_finest_level:
            ctx.wf["finest_checks"] = await _run_finest_checks(ctx, rv)
        return Hop(next="N9a")

    cal_ok, cal_reasons = _calibration_state(ctx)
    if not cal_ok:
        ctx.bus.emit("notice", level="warn",
                     message="[N9] 网格已偏离标定配方（%s），判据不再与参考值可比。"
                             % "; ".join(cal_reasons))
        if status == "PASS":
            # Only a PASS is re-labelled.  A DEVIATION stays a DEVIATION: numbers
            # that came out wrong on an uncalibrated mesh are still numbers a
            # human must look at, and downgrading them to "not checked" would
            # turn rc=6 into rc=0 on the one path where the answer is unknown.
            status = "PASS(no-calibration: mesh repaired off the calibrated recipe)"

    if with_study:
        (ctx.study.setdefault("rows", {})).setdefault(ctx.level_tag, {}).update(
            {"tag": ctx.level_tag, "ok": True, "job": ctx.job_name,
             "odb": rv.get("odb"), "values": {p_key: p_val, s_key: s_val},
             "p_key": p_key, "s_key": s_key, "reference": True,
             "criteria_status": status, "criteria_detail": status_detail,
             "calibration_ok": cal_ok, "calibration_reasons": cal_reasons,
             "expect": {"primary": exp_p, "secondary": exp_s}})
        ctx.study["rows"][ctx.level_tag].update(_meshed_counts(ctx))
        if ctx.is_finest_level:
            ctx.wf["finest_checks"] = await _run_finest_checks(ctx, rv)
        ctx.wf["reference_metrics"] = _reference_metrics(
            rv, p_key, s_key, p_val, s_val, exp_p, exp_s, tol, crit,
            dev_p, dev_s, max_ratio, status, status_detail, cal_ok, cal_reasons)
        return Hop(next="N9a")

    # ---- no level loop (single-level package) ----------------------------
    # Byte-identical to pre-knife-7 behaviour: build the ladder here from this
    # one level and publish.
    ctx.wf["reference_metrics"] = _reference_metrics(
        rv, p_key, s_key, p_val, s_val, exp_p, exp_s, tol, crit,
        dev_p, dev_s, max_ratio, status, status_detail, cal_ok, cal_reasons)
    ctx.wf["finest_checks"] = await _run_finest_checks(ctx, rv)
    vsum = await _verification_summary(ctx, rv, status,
                                       calibration_void=(None if cal_ok
                                                         else "; ".join(cal_reasons)))
    if V.is_deviation(vsum) and status != "DEVIATION":
        status = "DEVIATION"
        status_detail = "verification: %s" % _deviation_detail(vsum)
    return _publish_result(ctx, rv, status, status_detail, vsum)


def _reference_metrics(rv, p_key, s_key, p_val, s_val, exp_p, exp_s, tol, crit,
                       dev_p, dev_s, max_ratio, status, status_detail,
                       cal_ok, cal_reasons):
    """Everything the reference level concluded, in one dict.

    Exists because two readers need it at different times: N9 records it while
    the reference ODB is the current one, N9b publishes it once all three levels
    are in.  Keeping it in state (not in a local) is what lets a resume from the
    middle of the solve loop still publish the right numbers.
    """
    return {"raw": rv, "p_key": p_key, "s_key": s_key,
            "p_val": p_val, "s_val": s_val,
            "expect": {"primary": exp_p, "secondary": exp_s},
            "tol": tol, "criteria": crit,
            "deviation": {"primary": dev_p, "secondary": dev_s,
                          "max_ratio": max_ratio},
            "status": status, "status_detail": status_detail,
            "calibration_ok": cal_ok, "calibration_reasons": cal_reasons}


def _publish_result(ctx, rv, status, status_detail, vsum):
    """Write result_summary.json and decide the hop.  One write point."""
    card = ctx.wf.get("task_card") or {}
    crit = card.get("criteria") or {}
    metrics = ctx.task_entry.get("metrics") or {}
    primary = metrics.get("primary") or {}
    secondary = metrics.get("secondary") or {}
    p_key, s_key = primary.get("key"), secondary.get("key")
    p_val, s_val = rv.get(p_key), rv.get(s_key)
    ref = ctx.wf.get("reference_metrics") or {}
    if ref:
        # The report's headline numbers come from the REFERENCE level: those are
        # the numbers the criteria and the third-party anchor describe.  The
        # other two levels live in the study table, not in the headline.
        p_val = ref.get("p_val", p_val)
        s_val = ref.get("s_val", s_val)
    # ---- is the comparison allowed to speak? (knife 15) -------------------
    # Decided at the write point so every reader -- report, QA, archive, a
    # human opening the JSON -- gets the same answer for the same run.  The
    # numbers themselves are NOT touched: they are what this mesh produced, and
    # deleting them is how an autopsy loses its evidence.
    auth = _criteria_authorization(_study_result(ctx))
    dev_block = dict(ref.get("deviation")
                     or {"primary": None, "secondary": None, "max_ratio": None})
    dev_block.setdefault("tol", float(crit.get("tol") or 0.01))
    dev_block.update({"authorized": bool(auth["authorized"]),
                      "auth_level": auth["level"],
                      "mesh_verdict": auth["verdict"],
                      "auth_why": auth["why"]})
    summary = {"package": ctx.package, "units": (crit.get("units")),
               "metrics": {
                   "primary": {"key": p_key, "label": primary.get("label"),
                               "unit": primary.get("unit"), "value": p_val},
                   "secondary": {"key": s_key, "label": secondary.get("label"),
                                 "unit": secondary.get("unit"), "value": s_val}},
               "raw": rv, "odb": rv.get("odb"),
               "expect": {"primary": ref.get("expect", {}).get("primary"),
                          "secondary": ref.get("expect", {}).get("secondary"),
                          "tol": float(crit.get("tol") or 0.01),
                          "exact": bool(crit.get("exact")),
                          # Knife 3.6: the expectation is only meaningful
                          # together with the reference state it was moved
                          # from -- otherwise a reader cannot tell a scaled
                          # number from a hardcoded one.
                          "scaled_by": crit.get("scaled_by"),
                          "degraded_reason": crit.get("degraded_reason")},
               "deviation": dev_block,
               "status": status, "status_detail": status_detail,
               # Knife 4: what the repair machinery did to this run, and whether
               # the numbers are still comparable to the reference.  Recorded even
               # when empty -- "no repair happened" is a fact worth reading.
               "repair": {"log": list(ctx.wf.get("repair_log") or []),
                          "count": len(ctx.wf.get("repair_log") or []),
                          "recipe": {k: (ctx.wf.get("mesh_report") or {}).get(k)
                                     for k in ("preset_key", "seed", "seed_arc",
                                               "seed_scale", "arc_scale", "arc_refine",
                                               "elem_shape", "elem_type",
                                               "calibrated_recipe")},
                          "calibration_valid": ref.get("calibration_ok", True),
                          "calibration_reasons": ref.get("calibration_reasons") or []},
               "verification": vsum, "ts": st.now_iso()}
    ctx.wf["result_summary"] = summary
    try:
        (ctx.run_dir / "result_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        ctx.add_artifact("result_summary.json")
    except OSError as exc:
        ctx.bus.emit("notice", level="warn",
                     message="result_summary.json write failed: %s" % exc)
    if status == "DEVIATION":
        # Keep going: N10/N11 must still produce the report and the evidence.
        # The exit code is decided by N11 (rc 6 instead of 0).
        ctx.bus.emit("notice", level="warn",
                     message="[N9] 判据未通过（DEVIATION）: %s。"
                             "结果与证据保留，报告标记 FAIL，终态 rc=6。" % status_detail)
        return Hop(next="N10", status="deviation", detail=status_detail)
    return Hop(next="N10")


async def node_n9a(ctx):
    """逐档结算: bank the level's row and decide whether another level is left.

    The row is written by N9 (numbers) and N5 (mesh facts); this station only
    moves the loop.  It also writes ``mesh_study.json`` incrementally, so a run
    killed at level 3 leaves the first two rows on disk instead of nothing --
    which is what makes a mid-loop resume cheap and an autopsy possible.
    """
    stt = ctx.study
    tags = stt.get("tags") or []
    idx = int(stt.get("index") or 0)
    row = (stt.get("rows") or {}).get(ctx.level_tag) or {}
    ctx.bus.emit("notice",
                 message="[N9a] %s 结算：%s 单元，%s"
                         % (ctx.level_tag, row.get("elements"),
                            ", ".join("%s=%s" % (k, _g(v))
                                      for k, v in (row.get("values") or {}).items())
                            or "无指标"))
    _write_mesh_study(ctx)
    stt["index"] = idx + 1
    if stt["index"] < len(tags):
        return Hop(next="N5b")
    stt["phase"] = "done"
    return Hop(next="N9b")


async def node_n9b(ctx):
    """收敛对比: judge the three levels, fold them into the ladder, settle.

    One assembly point on purpose.  The ladder used to be built inside N9 -- i.e.
    per level, from one level's numbers -- which cannot answer "is the mesh
    converged" by construction.  Everything that decides the run's fate
    (deviation or not) now happens here, after all three rows exist.
    """
    stt = ctx.study
    res = _study_result(ctx)
    stt["verdict"] = res
    _write_mesh_study(ctx)
    # The cursor has walked past the last level, so `level_tag` is "" here and
    # `job_name` would fall back to the bare stem.  L4 reads the delivered ODB
    # and L1 sums the delivered result file: both are pinned to the FINEST level
    # (plan section 2.6), so park the cursor there before the ladder is built.
    tags = stt.get("tags") or []
    if tags:
        stt["index"] = len(tags) - 1
    ref = ctx.wf.get("reference_metrics") or {}
    if not ref:
        # The reference level never produced numbers (its solve failed).  A
        # human has to look: without it there is no criteria verdict at all.
        return ctx.fail("参考档 %s 没有产出任何数值，判据无法评定" % (ctx.reference_tag or "-"),
                        target="N12")
    for line in (res or {}).get("lines") or []:
        ctx.bus.emit("notice", message="[N9b] " + line)
    if (res or {}).get("verdict") == "HARD_FAIL":
        ctx.bus.emit("notice", level="warn",
                     message="[N9b] 三档趋势判为发散/震荡：这不是「证据不足」，是判错。"
                             "报告照出、证据照归档，终态 rc=6。")
    status = ref.get("status")
    status_detail = ref.get("status_detail")
    status, status_detail = _gate_on_mesh(status, status_detail,
                                          (res or {}).get("verdict"))
    vsum = await _verification_summary(ctx, ref.get("raw") or {},
                                       ref.get("status") or "",
                                       calibration_void=(None if ref.get("calibration_ok", True)
                                                         else "; ".join(ref.get("calibration_reasons") or [])),
                                       mesh_verdict=(res or {}).get("verdict"))
    if V.is_deviation(vsum) and status != "DEVIATION":
        status = "DEVIATION"
        status_detail = "verification: %s" % _deviation_detail(vsum)
    return _publish_result(ctx, ref.get("raw") or {}, status, status_detail, vsum)


async def node_n10(ctx):
    """报告生成 (knife 1: deterministic template; numbers trace to result_summary)."""
    text = report_text(ctx.wf, ctx.policy)
    ctx.wf["report"] = text
    try:
        (ctx.run_dir / "report_draft.md").write_text(text + "\n", encoding="utf-8")
        ctx.add_artifact("report_draft.md")
    except OSError as exc:
        ctx.bus.emit("notice", level="warn", message="report draft write failed: %s" % exc)
    return Hop(next="HITL-C")


async def node_hitl_c(ctx):
    """报告发布审核: publish -> N11; revise -> back to N9; abort -> rc 5."""
    wf = ctx.wf
    payload = {"result_summary": wf.get("result_summary"), "report": wf.get("report"),
               "lines": _report_lines(wf)}
    decision = await request_hitl(ctx.cfg, ctx.bus, ctx.policy, "C", payload, wf=ctx.wf)
    wf["flags"]["hitl_C"] = decision["decision"]
    # Knife 9: same rule as HITL-B -- a sentence is recorded, never simulated.
    # The report is generated from `result_summary`, which comes from the solved
    # ODB; no sentence typed here can move a number in it.
    comment = (decision.get("comment") or "").strip()
    if comment:
        add_note(wf, comment, "report_publish", decision.get("by"))
        if wants_edit(comment):
            ctx.bus.emit("notice", level="warn",
                         message="批注「%s」读起来是要改参数，但报告里的数字来自求解结果，"
                                 "这一步改不了。这句已记进报告备注；要改算例请重新发起。"
                                 % comment)
        else:
            ctx.bus.emit("notice", message="批注已记录（不影响本次发布）：%s" % comment)
    if decision["decision"] == "abort":
        ctx.bus.emit("notice",
                     message="报告发布未通过：结果与产物保留在运行目录，未归档。")
        return Hop(rc=5)
    if decision["decision"] == "revise":
        target = decision.get("target") or "N9"
        ctx.bus.emit("notice", level="warn", message="报告退回重做 -> %s" % target)
        return Hop(next=target, status="retry", detail="hitl_c revise")
    return Hop(next="N11")


# Files every run must archive: the evidence chain from mesh to verdict.
_PAYLOAD_FILES = ("mesh_report.json", "mesh_sample.json", "cleanup_report.json",
                  "result_raw.json", "result_summary.json", "physics_check.json",
                  "crosscheck.json", "crosscheck_params.json", "env.json",
                  "mesh_study.json", "report_draft.md", "state.json")
_STAMPED_GLOBS = ("trace_*.jsonl", "audit_*.jsonl", "chat_*.jsonl")


def _context_view(wf, policy=None):
    """``CV.build`` with a guard: a broken view must not fail a finished run."""
    try:
        return CV.build(wf, policy)
    except Exception as exc:
        return {"error": "context view failed: %s" % describe_exception(exc)}


def _sha256(path, max_bytes=0):
    """(hexdigest, bytes, skip_reason). Oversized files are recorded, not hashed."""
    try:
        size = path.stat().st_size
        if max_bytes and size > max_bytes:
            return None, size, "too_large"
        digest = hashlib.sha256()
        with open(str(path), "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest(), size, None
    except OSError as exc:
        return None, None, "%s" % exc


def _artifacts_index(run_dir, policy, run_id, names=None):
    """sha256 over the *closed* artifact set (or the whole dir as a fallback).

    ``names`` is what N11 already decided is a deliverable: payload files, job
    files by extension, the stamped logs and ``archive.json``.  Hashing every
    file that happens to be on disk instead made two identical runs look
    different, because the solver still had its scratch next to the ODB when
    one run reached N11 a moment earlier (run R6 caught ``.lck``, ``.cid``,
    ``.mdl``, ``.stt``, ``*.SMABulk`` that were gone seconds later).

    This is the reproducibility checklist: ``scripts/repro_check.py`` compares
    two of these to decide whether the payloads really match.
    """
    max_bytes = int(((policy.get("archive") or {}).get("sha256_max_bytes") or 0))
    candidates = (sorted(Path(run_dir) / n for n in names) if names
                  else sorted(p for p in Path(run_dir).iterdir() if p.is_file()))
    rows = []
    for path in candidates:
        if path.name == "artifacts_index.json":
            continue
        if not path.is_file():
            continue
        digest, size, skip = _sha256(path, max_bytes)
        row = {"name": path.name, "bytes": size, "sha256": digest}
        if skip:
            row["skipped"] = skip
        rows.append(row)
    return {"schema": 1, "run_id": run_id, "self_excluded": True,
            "closed_over_artifacts": bool(names),
            "count": len(rows), "files": rows, "created": st.now_iso()}


async def node_n11(ctx):
    """归档: archive record (path references + sizes) and knowledge backflow.

    Knife 3.5: the exit code is decided here, not at N9 -- a deviation still
    needs its report and its evidence archived before the run ends.  The
    artifact list is closed over every payload file, every Abaqus job file and
    the trace/audit logs, and artifacts_index.json carries sizes + sha256 so
    two runs can be compared without trusting timestamps.
    """
    wf = ctx.wf
    pol = ctx.policy
    exts = tuple((pol.get("archive") or {}).get("job_exts")
                 or (".odb", ".sta", ".msg", ".log", ".dat", ".inp"))
    for rel in _PAYLOAD_FILES:
        if (ctx.run_dir / rel).is_file():
            ctx.add_artifact(rel)
    # Knife 7: one job per level, so the solver-file loop has to walk the
    # levels instead of archiving only whatever ctx.job_name happens to be at
    # N11 (the finest one).  A study whose M1 ODB was never archived cannot be
    # replayed, which would make "re-run and compare" impossible for exactly
    # the two coarse levels a reader wants to check first.
    stems = [ctx.job_name]
    stt = wf.get("study") or {}
    if isinstance(stt, dict) and stt.get("rows"):
        base = str(ctx.names.get("job") or "CubeAgent")
        stems = ["%s_%s" % (base, t) for t in (stt.get("tags") or [])] or stems
    for stem in stems:
        for e in exts:
            rel = "%s%s" % (stem, e)
            if (ctx.run_dir / rel).is_file():
                ctx.add_artifact(rel)
    for pat in _STAMPED_GLOBS:
        for path in sorted(ctx.run_dir.glob(pat)):
            ctx.add_artifact(path.name)
    rs = wf.get("result_summary") or {}
    final = "deviation" if rs.get("status") == "DEVIATION" else "done"
    # ---- knife 5: knowledge backflow -------------------------------------
    # Written BEFORE archive.json so "what the base learned" is part of the
    # archive instead of a claim made afterwards.  absorb() is best-effort by
    # design: a read-only or full disk must not fail an otherwise perfect run.
    kn = KB.absorb(wf, pol.get("knowledge_dir"), final_status=final)
    if kn.get("written"):
        ctx.bus.emit("notice", message="[N11] 知识回流：%s（同规格第 %d 次）"
                                       % (kn.get("key"), int(kn.get("count") or 1)))
    else:
        ctx.bus.emit("notice", message="[N11] 知识回流跳过：%s" % kn.get("reason"))
    # archive.json deliberately does NOT list itself: it is written before the
    # self entry exists, and claiming its own size afterwards would be a lie.
    # artifacts_index.json points at it instead.
    archive = {
        "run_id": wf.get("run_id"), "engine": "workflow", "status": final,
        "finished": st.now_iso(), "task_card": wf.get("task_card"),
        "criteria": rs.get("status"),
        "verification": rs.get("verification"),
        # Knife 7: the study itself -- three rows with element counts, values and
        # the judged trend.  The verification block above carries the L2 verdict;
        # this carries the numbers the verdict came from, so a reader (or a
        # --recompute replay) never has to re-open three ODBs to see them.
        "study": wf.get("study"),
        "env": wf.get("env"),
        "retry": wf.get("retry"), "history": wf.get("history"),
        # Knife 4: the repair trail, the pre-submit bill of materials and the
        # injected-fault marker.  Without the first two, "the loop recovered"
        # is a claim; with them it is a record.
        "repair_log": wf.get("repair_log") or [],
        "job_preflight": wf.get("job_preflight"),
        "simulation": wf.get("simulation"),
        # Knife 5: the edit trail.  A card that says sigma=20 without saying the
        # reviewer changed it is the knife-4 problem again -- a number presented
        # as if it came from the request.  `source` is where the FIRST card came
        # from, `source_now` what the one being solved came from.
        "source": wf.get("source"), "source_now": wf.get("source_now"),
        "revise": wf.get("revise"), "revisions": wf.get("revisions") or [],
        # Knife 5: what the knowledge base did with this run -- written, or why
        # not.  An empty base is otherwise indistinguishable from a dead hook.
        "knowledge": kn,
        # Knife 7: the run's own coverage record -- what ran, what never ran and
        # why.  Separate from `history` (which is machine bookkeeping): this is
        # the same text the cards and the report carried, so the browser and a
        # re-read of the archive cannot disagree about what was done.
        "context": _context_view(wf, ctx.policy),
        "artifacts": wf.get("artifacts"),
        "artifacts_index": "artifacts_index.json"}
    try:
        (ctx.run_dir / "archive.json").write_text(
            json.dumps(archive, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8")
        ctx.add_artifact("archive.json")
    except OSError as exc:
        ctx.bus.emit("notice", level="warn", message="archive.json write failed: %s" % exc)
    # Index last: archive.json is on disk with a stable hash by now, and the
    # index excludes itself (self_excluded=true).  Restricted to the closed
    # artifact set so solver scratch cannot leak in.
    try:
        idx = _artifacts_index(ctx.run_dir, pol, wf.get("run_id"),
                               names=[a.get("name") for a in wf.get("artifacts") or []])
        (ctx.run_dir / "artifacts_index.json").write_text(
            json.dumps(idx, ensure_ascii=False, indent=2), encoding="utf-8")
        ctx.add_artifact("artifacts_index.json")
    except OSError as exc:
        ctx.bus.emit("notice", level="warn",
                     message="artifacts_index.json write failed: %s" % exc)
    ctx.bus.emit("final", content=wf.get("report") or "")
    if final == "deviation":
        ctx.bus.emit("notice", level="warn",
                     message="本次运行的判据未通过：报告与产物已归档，但不得作为交付结论。"
                             "（status=deviation, rc=6）")
        return Hop(rc=6, status="deviation",
                   detail=(rs.get("status_detail") or "criteria deviation"))
    return Hop(rc=0)


async def node_n12(ctx):
    """追问澄清兜底: stop and hand the situation to a human (rc 5 rejected)."""
    wf = ctx.wf
    last = (wf.get("history") or [{}])[-1]
    detail = last.get("detail") or last.get("status") or ""
    ctx.bus.emit("notice", level="warn",
                 message="自动化已停止，需要人工介入：%s。运行现场已保留：%s"
                         % (detail, ctx.run_dir.as_posix()))
    return Hop(rc=5, status="rejected")


# --------------------------------------------------------------------------
# knife 18: the modelling stage as three stations and its own gate
# --------------------------------------------------------------------------
# WHY THE STAGE EXISTS AT ALL
#
# Until knife 17 the SolidWorks handover was a flag.  ``--cad`` inserted a block
# of work between "the reviewer approved the card" and "the session opened", it
# wrote nothing into ``wf["history"]``, and a resumed run could not tell whether
# a solid had been built.  A stage that leaves no record is not a stage, it is a
# side effect -- and the shape of the chain then differed per family, which is
# the one thing that had to stop.
#
# So the handover is three stations that ALWAYS run, plus a gate:
#
#   N2b  方案预检     arithmetic on the confirmed card; never opens SolidWorks
#   N2c  建模导出     one CAD session: build the solid, write the STEP
#   N2d  单实体校验   re-read the file from disk, count bodies, weigh it
#   HITL-D           a human compares plan against measured before Abaqus sees it
#
# A family with no recipe does not make the stations disappear.  Each one
# records "skipped, because <reason>" and hops on.  That is the difference
# between "this run never had a geometry stage" and "this run had one and it was
# skipped" -- and only the second can be audited a month later.
PRE_SESSION_NODES = ("N2b", "N2c", "N2d", "HITL-D")


def _cad_block(wf):
    """This run's modelling-stage record, created on first use."""
    blk = wf.get("cad")
    if not isinstance(blk, dict):
        blk = {}
        wf["cad"] = blk
    return blk


def _modelling_route(spec):
    """Where this family's solid comes from, as declared in the registry.

    ``abaqus_script`` means "the geometry is written inside Abaqus, there is no
    handover file"; anything else means the SolidWorks stage is expected to
    produce one.  Reading it from data keeps the two questions apart: "is there
    a recipe" (capability) and "does this pipeline use it" (policy).
    """
    tt = (spec or {}).get("task_type")
    try:
        fam = CAP.family(tt)
    except KeyError:
        return {"mode": "recipe", "note": ""}
    return {"mode": fam.get("modelling") or "solidworks",
            "note": fam.get("modelling_note") or ""}


def _plan_fingerprint(plan):
    """SHA-256 of the geometry decision, stable across processes.

    What it is for: "same request, same part" used to be a claim about the code.
    Now the part is DATA (a recipe plus parameter values), so it can be hashed.
    Two runs that produce the same fingerprint asked for the same solid; a
    fingerprint that changes when only the load changed means the geometry
    moved, which is exactly the bug a reviewer cannot see on a card.

    Only the geometry-bearing keys go in.  The label is prose and may be
    reworded; ``model``/``part`` are naming choices, not shape.
    """
    payload = {k: plan.get(k) for k in ("recipe", "family", "volume_mm3",
                                        "bbox_mm", "dims", "tree", "build")}
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _save_plan(wf, plan, digest):
    """Freeze the geometry decision on disk, next to the run it belongs to.

    The task card freezes the NUMBERS a human approved; this freezes the
    INTERPRETATION of those numbers (which recipe, which feature tree).  Without
    it, a rerun after a recipe edit builds a different part from the same card
    and nothing on disk says so.
    """
    run_dir = wf.get("run_dir")
    if not run_dir:
        return None
    try:
        out = Path(run_dir) / "cad"
        out.mkdir(parents=True, exist_ok=True)
        target = out / "plan.json"
        target.write_text(json.dumps({"sha256": digest, "plan": plan},
                                     ensure_ascii=False, sort_keys=True,
                                     indent=2, default=str) + "\n",
                          encoding="utf-8")
        return target
    except OSError as exc:                       # never fail a run over evidence
        wf["plan_save_error"] = describe_exception(exc)[:200]
        return None


def _skip_modelling(blk, why, bus=None):
    """Mark the whole modelling stage as inapplicable, once, with a reason.

    Every later station reads this instead of re-deriving it, so the four of
    them cannot disagree about whether a solid exists.
    """
    blk["state"] = "skipped"
    blk["skipped"] = {"why": str(why), "at": st.now_iso()}
    if bus is not None:
        bus.emit("notice",
                 message="[建模阶段] 本次跳过：%s。几何将由 Abaqus 侧脚本建立，"
                         "四个建模节点都会留下「跳过」记录（不是没有发生）。" % why)
    return blk["skipped"]


async def node_n2b(ctx):
    """方案预检: what this part SHOULD weigh, before 40 s of modelling.

    Pure arithmetic on the card the reviewer just signed.  Its whole value is
    failing cheaply: a wall 0.1 mm thick, a hole wider than the plate, or a
    part whose bounding box is a metre across are all visible from the numbers
    already on the card.  Finding that out here costs a second; finding it out
    after the mesh costs an hour and a run.
    """
    wf, bus = ctx.wf, ctx.bus
    blk = _cad_block(wf)
    blk.pop("skipped", None)
    blk.pop("failure", None)
    spec = dict(ctx.spec or {})
    # Which stage builds the solid is a declared property of the family
    # (`modelling` in capabilities.json), not a side effect of "does a recipe
    # exist".  Knife 19 gave the cube a recipe; without this line that fact
    # alone would have moved the cube onto the SolidWorks handover and quietly
    # changed its three mesh levels and its criterion -- a pipeline change
    # disguised as a data change.
    route = _modelling_route(spec)
    if route.get("mode") == "abaqus_script":
        _skip_modelling(blk, route.get("note") or
                        "该族声明的建模路线是 Abaqus 脚本，不走 SolidWorks 交接", bus)
        return Hop(next="N2c", detail="skipped: modelling route is abaqus_script")
    try:
        plan = CAD.plan(spec)
    except CAD.CadUnsupported as exc:
        _skip_modelling(blk, exc, bus)
        return Hop(next="N2c", detail="skipped: %s" % str(exc)[:160])
    except Exception as exc:                     # a plan that cannot be made
        _skip_modelling(blk, "方案预检失败：%s" % describe_exception(exc), bus)
        return Hop(next="N2c", detail="skipped: precheck failed")

    wall = GR.wall_from_spec(spec)
    try:
        # plan_advice, not build: build() judges a MEASURED solid, and nothing
        # is measured yet.  Asking it now produces "0 entities, expected 1" --
        # a failure that is true, useless, and trains the reader to ignore the
        # block.  The precheck answers the only question worth asking before
        # 40 s of modelling: how thin is the load path, and what does the thin
        # direction cost.
        geo = GR.plan_advice(spec, plan)
    except Exception as exc:                     # never block on the report
        geo = {"advice": {}, "lines": ["几何预检报告生成失败：%s"
                                       % describe_exception(exc)]}
    blk["plan"] = {"label": plan.get("label"), "family": plan.get("family"),
                   "recipe": plan.get("recipe"),
                   "volume_mm3": plan.get("volume_mm3"),
                   "bbox_mm": plan.get("bbox_mm"), "wall_mm": wall,
                   "dims": plan.get("dims"),
                   "sha256": _plan_fingerprint(plan)}
    _save_plan(wf, plan, blk["plan"]["sha256"])
    blk["plan_advice"] = dict(geo.get("advice") or {})
    # Knife 18: the thin-wall verdict moves from a hard refusal to a fact the
    # gate shows.  Knife 17 refused here because there was no gate to show it
    # at -- the reviewer had already approved the card and the next thing they
    # saw was a report about the wrong element type.  Now there IS a gate one
    # step later, so the disagreement is put in front of a person with both
    # exits named, and approving it deliberately is a decision instead of an
    # accident.  Auto-approve is still refused (nobody read the warning).
    adv = dict(geo.get("advice") or {})
    fam_req = family_of(spec)
    blk["conflict"] = None
    if str(adv.get("element_family") or "") == "shell" and fam_req != "shell":
        blk["conflict"] = {
            "requested": fam_req,
            "should_be": "shell",
            "wall_mm": wall,
            "thin_ratio": adv.get("thin_ratio"),
            "seed_wall_mm": adv.get("seed_wall_mm"),
            "est_elems": adv.get("est_elems"),
            "why": ("几何体检判这个件应当用壳单元（最薄壁 %s mm，薄壁比 %s），"
                    "而本次请求会按 %s 网格算" % (wall, adv.get("thin_ratio"), fam_req)),
        }
        bus.emit("notice", level="warn",
                 message="[建模预检] %s。两条出路：① 用 task_type=shell_cyl"
                         "（壳中面 S4R）；② 在下一个确认点上知情批准，按 %s 网格算，"
                         "报告会写明这一点。" % (blk["conflict"]["why"], fam_req))
    blk["state"] = "planned"
    for line in (geo.get("lines") or [])[:6]:
        bus.emit("notice", message="[几何预检] %s" % line)
    return Hop(next="N2c", detail="plan volume=%s mm3 wall=%s"
               % (plan.get("volume_mm3"), wall))


async def node_n2c(ctx):
    """建模导出: one SolidWorks session, ending with a STEP on disk.

    The export is part of THIS station rather than its own, because SolidWorks
    is a single-instance desktop program: splitting build and save into two
    stations would open it twice for no gain.  What the split buys is kept --
    N2d re-reads the file from disk and judges the artifact, so "the build
    reported success" and "the file is a single solid" stay two answers.
    """
    wf, bus = ctx.wf, ctx.bus
    blk = _cad_block(wf)
    if blk.get("skipped"):
        return Hop(next="N2d", detail="skipped: %s" % blk["skipped"]["why"][:120])
    runner = getattr(ctx, "cad_runner", None)
    if runner is None:
        _skip_modelling(blk, "本次运行没有接入建模后端（未配置 SolidWorks 连接）", bus)
        return Hop(next="N2d", detail="skipped: no modelling backend")
    spec = ctx.spec
    blk["state"] = "modelling"
    try:
        # The backend owns "did the shape move": it holds the signature of the
        # last export and reuses the solid when only the load changed.  Keeping
        # that decision in ONE place is why a revision costs seconds instead of
        # a rebuild, and why a resumed run does not rebuild a STEP that is
        # still on disk.
        res = await runner(ctx.cfg, bus, spec, blk)
    except Exception as exc:
        blk["state"] = "failed"
        blk["failure"] = {"why": describe_exception(exc)}
        return Hop(rc=8, status="cad_failed",
                   detail="modelling crashed: %s" % describe_exception(exc))
    if int(res.get("rc") or 0) != 0:
        # rc 8 is "never reached Abaqus": no geometry, so nothing downstream can
        # be about the model.  A disagreement a HUMAN has to settle (thin wall
        # vs solid request) is rc 5 and is raised at the gate, not here.
        blk["state"] = "failed"
        blk["failure"] = {"rc": int(res.get("rc") or 0),
                          "why": str(res.get("reason") or "")[:400]}
        return Hop(rc=8, status="cad_failed",
                   detail=str(res.get("reason") or "型号建立未通过")[:200])
    step = res.get("step")
    blk["step"] = step
    blk["reused"] = bool(res.get("reused"))
    blk["evidence"] = res.get("evidence")
    blk["state"] = "exported"
    spec["step_file"] = step
    bus.emit("notice", message="[建模] 单实体已导出：%s%s"
             % (step, "（几何未变，复用上次导出）" if blk["reused"] else ""))
    return Hop(next="N2d", detail="exported %s" % Path(str(step)).name)


async def node_n2d(ctx):
    """单实体校验: judge the FILE, not the build's opinion of itself.

    The build reports success in the same breath as it writes; this station
    opens the bytes a moment later and counts what is actually inside.  It is
    the only place that answers the user's hard requirement -- "all parts must
    come out as ONE solid" -- and it answers by counting, not by trusting.
    """
    wf, bus = ctx.wf, ctx.bus
    blk = _cad_block(wf)
    if blk.get("skipped"):
        return Hop(next="HITL-D", detail="skipped: %s" % blk["skipped"]["why"][:120])
    step = blk.get("step")
    if not step or not Path(str(step)).is_file():
        blk["state"] = "failed"
        blk["export"] = {"ok": False, "why": "STEP 文件不存在：%s" % step}
        return Hop(rc=8, status="cad_failed", detail="STEP missing")
    rd = GR.read_step(step)
    plan = dict(blk.get("plan") or {})
    geo_in = dict(((blk.get("evidence") or {}).get("geometry") or {}))
    # The body count comes from the BYTES, the volume from the modelling kernel
    # that built them -- and the report below is what decides whether the two
    # describe the same object.  Re-reading instead of trusting `evidence` is
    # the whole point: the build reports success in the same breath as it
    # writes, so its own opinion cannot be the evidence.
    measured = {"bodies": int(rd.get("solids") or rd.get("manifold_solid_brep") or 0),
                "volume_mm3": geo_in.get("volume_mm3"),
                "bbox_mm": geo_in.get("bbox_mm")}
    expect = {"volume_mm3": plan.get("volume_mm3"),
              "bbox_mm": plan.get("bbox_mm"), "volume_tol_pct": 0.05}
    try:
        rep = GR.build(measured=measured, expect=expect, step=rd,
                       wall_mm=plan.get("wall_mm"), spec=ctx.spec)
    except Exception as exc:                     # a report that cannot be made
        # Same keys as a real report: this station reads `solids` / `verdict`,
        # and a fallback that speaks a different dialect reports "0 solids" for
        # a report that merely failed to build -- a true statement about the
        # wrong object.
        rep = {"solids": measured["bodies"], "verdict": "refuse",
               "reasons": [describe_exception(exc)],
               "lines": ["几何校验报告生成失败：%s" % describe_exception(exc)]}
    # READ THE REPORT'S OWN KEY NAMES.  `build()` answers with `solids` and a
    # `verdict`; it has never had a `bodies` or an `ok`.  Asking for the names
    # we wished existed made `bodies` 0 on every run, so this station declared
    # "empty STEP" one line after the same report printed "1 solid" -- measured
    # 2026-11-09 on a 17,093 B tube whose file contains MANIFOLD_SOLID_BREP=1.
    # Two names for one fact is how a checker lies without ever being wrong.
    bodies = int(rep.get("solids") or 0)
    verdict = str(rep.get("verdict") or "refuse")
    blk["export"] = {
        "ok": verdict != "refuse" and bodies == 1, "bodies": bodies,
        "verdict": verdict,
        "reasons": [str(r)[:200] for r in (rep.get("reasons") or [])],
        "closed_shell": int(rd.get("closed_shell") or 0),
        "advanced_face": int(rd.get("advanced_face") or 0),
        "bytes": int(rd.get("bytes") or 0),
        "volume_mm3": rep.get("volume_mm3"),
        "volume_expected_mm3": plan.get("volume_mm3"),
        "volume_rel_pct": rep.get("volume_rel_pct"),
        "path": str(step),
        "lines": list(rep.get("lines") or []),
    }
    if not bodies:
        blk["state"] = "failed"
        return Hop(rc=8, status="cad_failed",
                   detail="导出文件里没有实体（%s 字节，%d 个面）——空壳 STEP"
                          % (rd.get("bytes"), rd.get("advanced_face") or 0))
    if bodies > 1:
        blk["state"] = "failed"
        return Hop(rc=8, status="cad_failed",
                   detail="导出 %d 个实体，必须合并成 1 个才能进 Abaqus" % bodies)
    if verdict == "refuse":
        # A single body that still fails a gate is a HALF-WRITTEN solid: the
        # failure mode the old check (">= 1 face") could not see.  rc 8, because
        # Abaqus has not been asked to do anything yet.  The reasons come from
        # the report, in its own words -- not from grepping its prose for the
        # word FAIL, which found nothing because the lines are Chinese.
        blk["state"] = "failed"
        return Hop(rc=8, status="cad_failed",
                   detail="导出通过单实体检查但没过几何闸门：%s"
                          % ("; ".join(blk["export"]["reasons"][:2]) or "见 run 目录"))
    blk["state"] = "verified"
    bus.emit("notice",
             message="[单实体校验] 1 个实体 / %d 个面 / %s 字节；体积实测 %s vs 计划 %s（差 %s）"
                     % (rd.get("advanced_face") or 0, rd.get("bytes"),
                        _num_or_dash(rep.get("volume_mm3")),
                        _num_or_dash(plan.get("volume_mm3")),
                        ("%.4f%%" % rep["volume_rel_pct"])
                        if rep.get("volume_rel_pct") is not None else "—"))
    return Hop(next="HITL-D", detail="bodies=1 volume_rel_pct=%s verdict=%s"
               % (rep.get("volume_rel_pct"), verdict))


def _num_or_dash(v):
    try:
        return "%.1f mm3" % float(v)
    except (TypeError, ValueError):
        return "—"


async def node_hitl_d(ctx):
    """导出前确认: plan against measured, before 40 s of meshing is spent.

    This is the last place where changing a dimension is still CHEAP -- after
    N3 the solid is inside Abaqus and a wall thickness means rebuilding the
    whole run.  So the free text here is a CHANGE REQUEST ("edit"), not a note,
    and a change goes back through the task card where parameters are confirmed
    -- never folded silently into an approval.
    """
    wf, bus = ctx.wf, ctx.bus
    blk = _cad_block(wf)
    if blk.get("skipped"):
        blk["state"] = "not_applicable"
        return Hop(next="N3", detail="skipped: modelling not applicable")
    payload = {"card": wf.get("task_card"), "cad": blk,
               "lines": _modelling_lines(wf)}
    decision = await request_hitl(ctx.cfg, bus, ctx.policy, "D", payload, wf=wf)
    wf.setdefault("flags", {})["hitl_D"] = decision["decision"]
    # The sentence travels with the decision: a revise here goes back to the
    # task card, and the text is what the card gets re-parsed from.
    wf["flags"]["hitl_D_comment"] = str(decision.get("comment") or "")
    # Knife 17's thin-wall refusal, now that there is a gate to hold it.  A
    # person who reads "this part should be a shell" and still says "run it as
    # a solid" has made a decision; --auto-approve has read nothing and gets
    # the old answer, because a stand-in must never authorise a non-deliverable.
    conflict = blk.get("conflict")
    if conflict and decision["decision"] == "approve":
        if str(decision.get("by") or "") == "auto":
            why = (conflict["why"] + "。自动确认不能代替这个决定（它没有读过警告），"
                   "本次运行按原规则拒绝：rc 5。要按实体算请在确认点上手动作一次"
                   "知情批准，或改用 task_type=shell_cyl。")
            ctx.bus.emit("cad.fail", where="thin_wall_gate", reason=why, rc=5)
            return Hop(rc=5, status="rejected", detail="thin wall vs solid request")
        add_note(wf, "知情批准：%s。已按 %s 网格继续，报告会写明结果不作交付结论的依据。"
                 % (conflict["why"], conflict["requested"]), "geometry_handover",
                 decision.get("by"))
        ctx.bus.emit("notice", level="warn",
                     message="[建模] 已按知情批准继续：%s。" % conflict["why"])
        blk["conflict_approved_by"] = decision.get("by") or "user"
    if decision["decision"] == "abort":
        bus.emit("notice",
                 message="导出前确认被终止：STEP 已写出但未交给 Abaqus，"
                         "本次运行不产生任何 CAE 结果。")
        return Hop(rc=5)
    if decision["decision"] == "revise":
        used = int((wf.setdefault("node_retries", {}) or {}).get("HITL-D", 0))
        budget = int(((ctx.policy.get("hitl") or {}).get("D") or {})
                     .get("revise_budget") or 2)
        if used >= budget:
            bus.emit("notice", level="warn",
                     message="导出前回退已用过 %d 次（上限 %d），本次运行在此终止。"
                             "要改尺寸请重新发起，并在任务卡上一次写清。" % (used, budget))
            return Hop(rc=5)
        wf["node_retries"]["HITL-D"] = used + 1
        return Hop(rc=None, status="revise", detail="reviewer asked for a rebuild")
    return Hop(next="N3")


def _modelling_lines(wf):
    """What the reviewer at HITL-D reads: what was planned, what came out."""
    blk = wf.get("cad") or {}
    plan = blk.get("plan") or {}
    exp = blk.get("export") or {}
    adv = blk.get("plan_advice") or {}
    lines = list(card_lines(wf.get("task_card") or {}))
    lines.append("建模阶段: %s / %s" % (plan.get("family") or "?",
                                       plan.get("label") or "?"))
    lines.append("计划体积: %s" % _num_or_dash(plan.get("volume_mm3")))
    lines.append("实测体积: %s（差 %s）"
                 % (_num_or_dash(exp.get("volume_mm3")),
                    ("%.4f%%" % (exp["volume_rel"] * 100.0))
                    if exp.get("volume_rel") is not None else "—"))
    lines.append("实体 / 面 : %s 个实体 / %s 个面 / %s 字节"
                 % (exp.get("bodies"), exp.get("advanced_face"), exp.get("bytes")))
    if adv:
        lines.append("壁厚判定 : 最薄 %s mm，薄壁比 %s -> %s"
                     % (adv.get("min_wall_mm"), adv.get("thin_ratio"),
                        adv.get("verdict")))
        if adv.get("why"):
            lines.append("            %s" % adv.get("why"))
    conflict = blk.get("conflict")
    if conflict:
        lines.append("")
        lines.append("!! 分歧：%s。" % conflict["why"])
        lines.append("!! 批准 = 按 %s 网格算下去，报告会写明这不是该用的单元；"
                     % conflict["requested"])
        lines.append("!! 要改用壳单元请点「退回」并在批注里写清楚，或终止后用 "
                     "task_type=shell_cyl 重新发起。")
    return lines


NODE_BODIES = {
    "N3": node_n3, "N4a": node_n4a, "N4b": node_n4b, "N4c": node_n4c, "N5": node_n5,
    "N5a": node_n5a, "N5b": node_n5b,
    "HITL-B": node_hitl_b, "N6": node_n6, "N7": node_n7, "N8": node_n8,
    "N9": node_n9, "N9a": node_n9a, "N9b": node_n9b, "N10": node_n10,
    "HITL-C": node_hitl_c, "N11": node_n11,
    "N12": node_n12,
}

PRE_SESSION_BODIES = {"N2b": node_n2b, "N2c": node_n2c, "N2d": node_n2d,
                      "HITL-D": node_hitl_d}


async def run_cad_stations(cfg, bus, wf, saver=None, policy=None,
                           cad_runner=None, cancel_check=None):
    """Drive N2b -> N2c -> N2d -> HITL-D.  Returns ``{"action": ...}``.

    Called AFTER the task card is confirmed and BEFORE the Abaqus session
    opens, for two reasons that point the same way: a human standing at a
    SolidWorks dialog must not hold the kernel lock, and the numbers the solid
    is built from must be the numbers a human actually signed.  (Before knife
    18 the solid was built first and the card was shown afterwards -- the
    reviewer was confirming a plan that had already been executed.)

    All four stations run on every run.  A family with no modelling recipe
    records "skipped, because <reason>" in each of them, so the chain keeps its
    shape: a stage that never happened and a stage that was skipped must never
    look the same in the record.
    """
    policy = policy or load_policy()
    saver = saver or Saver(cfg["run_dir"], bus)
    ctx = _Ctx(cfg, None, None, bus, wf, None, policy, saver, cancel_check,
               cad_runner=cad_runner)
    node = "N2b"
    while node:
        if cancel_check is not None and cancel_check():
            raise asyncio.CancelledError()
        # HITL-D hands over to N3, which lives in the SESSION loop -- this
        # pre-session chain owns only the four stations that need SolidWorks
        # and not the kernel.  Without this guard the table lookup below is a
        # KeyError on the very node the chain is supposed to hand over to, and
        # it surfaces as "station crashed: 'N3'" -- a crash report for a
        # successful handover.  Measured 2026-11-09 on the first full knife-18
        # run: N2b/N2c/N2d/HITL-D all ok, then N3 "crashed" without running.
        if node not in PRE_SESSION_BODIES:
            return {"action": "continue", "next": node}
        node_cfg = (policy.get("nodes") or {}).get(node)
        is_hitl = node in HITL_NODES
        if node_cfg is None and is_hitl:
            meta = (policy.get("hitl") or {}).get(node.split("-", 1)[1]) or {}
            node_cfg = {"name": meta.get("title") or node, "kind": "hitl", "role": ""}
        if not node_cfg:
            bus.emit("error", where="workflow", message="unknown station %r" % node)
            return {"action": "abort", "rc": 3}
        ctx.node = node
        ctx.node_cfg = node_cfg
        _enter(wf, node)
        t_node = time.time()
        if not is_hitl:
            bus.emit("node.enter", node=node, name=node_cfg.get("name") or node,
                     kind=node_cfg.get("kind") or "det", role="")
        saver(wf)
        try:
            hop = await PRE_SESSION_BODIES[node](ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            hop = Hop(rc=3, status="fail",
                      detail="station crashed: %s" % describe_exception(exc))
        elapsed = round(time.time() - t_node, 2)
        _exit(wf, node, hop.next or "")
        wf.setdefault("history", []).append(
            {"node": node, "status": hop.status, "elapsed_s": elapsed,
             "detail": (hop.detail or "")[:300], "ts": st.now_iso()})
        saver(wf)
        if not is_hitl:
            bus.emit("node.exit", node=node, name=node_cfg.get("name") or node,
                     status=hop.status, elapsed_s=elapsed,
                     detail=(hop.detail or "")[:300])
        if hop.rc is not None:
            return {"action": "abort", "rc": int(hop.rc), "status": hop.status,
                    "detail": hop.detail}
        if hop.status == "revise":
            return {"action": "revise", "node": node,
                    "comment": str((wf.get("flags") or {}).get("hitl_D_comment") or "")}
        node = hop.next
    return {"action": "continue"}


# --------------------------------------------------------------------------
# main loop
# --------------------------------------------------------------------------
def simulation_info():
    """The injected-fault marker for this run -- the ONLY place it is read.

    ``CAE_AGENT_INJECTION`` names the fault being simulated; the value travels
    into state.json, result_summary, archive.json and the report so no later
    reader can mistake a manufactured failure for a real one.  Unset (the normal
    case) returns ``{}`` and every carrier stays byte-identical to a plain run.

    Read once, at run start, on purpose: an injection that switched itself on
    mid-run would produce a run whose halves are not the same experiment, and
    the acceptance numbers would describe neither.
    """
    kind = (os.environ.get("CAE_AGENT_INJECTION") or "").strip()
    if not kind:
        return {}
    return {"active": True, "kind": kind,
            "detail": (os.environ.get("CAE_AGENT_INJECTION_DETAIL") or "").strip(),
            "recorded": st.now_iso(),
            "note": ("simulated failure: the workflow is expected to fail here and "
                     "recover from it.  Numbers produced by this run are NOT "
                     "verification evidence.")}


async def _pin_workdir(ctx):
    """Pin the kernel cwd to this run's directory and read it back.

    Returns ``None`` on success or the rc to finish with.  The readback (not the
    tool's own ``success`` flag) is the verdict: set_workdir returns both
    ``previous`` and ``current``, so "did it actually change" is answerable
    without trusting the call.
    """
    want = ctx.run_dir.as_posix()
    node_was, ctx.node = ctx.node, "cwd"      # call_id reads wf_cwd_<step>
    try:
        content, ok, tag = await ctx.call("set_workdir", {"path": want})
        rv = _rv(content) if ok else {}
    finally:
        ctx.node = node_was
    got = str(rv.get("current") or "").replace("\\", "/").rstrip("/")
    if ok and got.lower() == want.rstrip("/").lower():
        prev = str(rv.get("previous") or "").replace("\\", "/").rstrip("/")
        if prev.lower() != want.rstrip("/").lower():
            ctx.bus.emit("notice",
                         message="[cwd] 内核工作目录已从 %s 切到 %s（续跑不再沿用上一次运行的目录）"
                                 % (prev or "-", want))
        return None
    ctx.bus.emit("error", where="workflow",
                 message="[cwd] 无法把内核工作目录钉到 %s（回读=%r，%s）；作业会落到别的目录，"
                         "拒绝在错误目录下求解。" % (want, got, _head(content)))
    # rc 2 = bridge_dead: set_workdir is a bridge round-trip, so a failure here
    # means we cannot address CAE, which is the same operator action as a dead
    # bridge.  Anything else would have shown up in the readback, not here.
    return 2


async def run_workflow(cfg, session, tracer, bus, wf, harness, cancel_check=None,
                       saver=None, policy=None):
    """Drive the station loop until a terminal hop; returns the run's rc."""
    policy = policy or load_policy()
    saver = saver or Saver(cfg["run_dir"], bus)
    ctx = _Ctx(cfg, session, tracer, bus, wf, harness, policy, saver, cancel_check)
    # Knife 4: the marker is frozen before the first station runs.  setdefault,
    # not assignment -- a resumed run must keep the marker it started with.
    wf.setdefault("simulation", simulation_info())
    sim = wf.get("simulation") or {}
    if sim.get("active"):
        bus.emit("notice", level="warn",
                 message="[SIMULATED] 本次运行注入了人工故障：%s。失败是构造的，"
                         "产物带 [SIMULATED] 标记，其中的数字不得作为验证证据。"
                         % sim.get("kind"))
    node = resume_point(wf)
    t0 = time.time()
    if not node:
        status = wf.get("status") or "unknown"
        if status == "deviation":
            bus.emit("notice", level="warn",
                     message="[resume] 该运行判据未通过（deviation），不可续跑；"
                             "如需重跑请用同一 --spec 新开 run_dir。"
                             "（偏差见 result_summary.deviation）")
        else:
            bus.emit("notice",
                     message="[resume] 该运行已是终态（status=%s），无需恢复；未做任何 CAE 操作。"
                             % status)
        # "deviation" must map back to 6, not to 5: 5 means "needs a human",
        # 6 means "the run finished but the numbers are wrong".
        return _finish(ctx, {"done": 0, "deviation": 6}.get(status, 5), t0)
    # Knife 6 -- pin the kernel working directory before the first station.
    #
    # Abaqus writes job products into the kernel cwd (job.submit() takes no
    # path) while every reader on this side resolves "<job>.*" against run_dir.
    # A run that RESUMES after N3 never re-enters the one station that used to
    # call set_workdir, so the cwd stays wherever the previous run left it: the
    # solve lands in that directory, N7 polls run_dir for a .sta that will never
    # appear, and after 300 s the driver mis-reads a healthy solve as "silent"
    # (measured: RED_n4a submitted into runs/2026-10-26_knife6/n3, 2026-10-26).
    # Doing it here -- after the terminal-state early return, so a no-op resume
    # still touches nothing -- gives fresh runs and resumes ONE decision point
    # instead of "N3 happens to have done it".
    cwd_rc = await _pin_workdir(ctx)
    if cwd_rc is not None:
        return _finish(ctx, cwd_rc, t0)
    while node:
        if cancel_check is not None and cancel_check():
            raise asyncio.CancelledError()
        is_hitl = node in HITL_NODES
        node_cfg = (policy.get("nodes") or {}).get(node)
        if node_cfg is None and is_hitl:
            # HITL stations carry their meta in policy["hitl"] (title/options/...);
            # normalise it to the node_cfg shape used by the loop below.
            meta = (policy.get("hitl") or {}).get(node.split("-", 1)[1]) or {}
            node_cfg = {"name": meta.get("title") or node, "kind": "hitl", "role": ""}
        if not node_cfg:
            bus.emit("error", where="workflow", message="unknown station %r" % node)
            return _finish(ctx, 3, t0)
        ctx.node = node
        ctx.node_cfg = node_cfg
        _enter(wf, node)
        if node_cfg.get("role"):
            harness.role = node_cfg["role"]
        t_node = time.time()
        if not is_hitl:
            bus.emit("node.enter", node=node, name=node_cfg.get("name") or node,
                     kind=node_cfg.get("kind") or "det", role=harness.role)
        saver(wf)
        try:
            hop = await NODE_BODIES[node](ctx)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            hop = Hop(next=(node_cfg.get("on_fail") or {}).get("target") or "N12",
                      status="fail", detail="station crashed: %s" % describe_exception(exc))
        if not isinstance(hop, Hop):
            hop = Hop(next="N12", status="fail", detail="station returned no hop")
        elapsed_node = round(time.time() - t_node, 2)
        _exit(wf, node, hop.next)
        wf["history"].append({"node": node, "status": hop.status,
                              "elapsed_s": elapsed_node,
                              "detail": (hop.detail or "")[:300], "ts": st.now_iso()})
        saver(wf)
        if not is_hitl:
            bus.emit("node.exit", node=node, name=node_cfg.get("name") or node,
                     status=hop.status, elapsed_s=elapsed_node,
                     detail=(hop.detail or "")[:300])
        if hop.rc is not None:
            return _finish(ctx, hop.rc, t0)
        node = hop.next
    bus.emit("error", where="workflow",
             message="station chain ended without a terminal hop")
    return _finish(ctx, 3, t0)


def _finish(ctx, rc, t0):
    """Terminal bookkeeping: tracer summary + run.summary + final checkpoint."""
    import cae_agent as A            # lazy import: cae_agent imports this module
    status = A.STATUS_BY_RC.get(rc) or {3: "error", 9: "error"}.get(rc) or "unknown"
    elapsed = round(time.time() - t0, 1)
    wf = ctx.wf
    wf["finished"] = st.now_iso()
    wf["status"] = status
    steps = int(wf.get("step") or 0)
    final_message = (wf.get("report") or "") if rc in (0, 6) else ""
    ctx.saver(wf)
    if ctx.tracer is not None:
        ctx.tracer.summary(status=status, steps=steps, blocks=ctx.blocks,
                           errors=ctx.errors, elapsed_s=elapsed,
                           final_message=final_message[:2000])
    ctx.bus.emit("run.summary", status=status, steps=steps, blocks=ctx.blocks,
                 errors=ctx.errors, tokens_in_total=0, tokens_out_total=0,
                 elapsed_s=elapsed, final_message=final_message[:2000],
                 blocks_by_gate=dict(ctx.harness.gate_hits), engine="workflow",
                 # Knife 4: the UI and any downstream consumer get the flag from
                 # one field instead of re-reading the environment.
                 simulated=bool((wf.get("simulation") or {}).get("active")))
    return rc


# --------------------------------------------------------------------------
# report text (N10) -- every number comes from result_summary
# --------------------------------------------------------------------------
def _rs_slot(rs, slot, legacy_key):
    """Read a result metric, tolerating the pre-knife-3 summary shape.

    Knife 3 made result_summary package-driven ({metrics: {primary/secondary}})
    instead of cube-specific; the legacy fallback keeps `--resume` of an older
    run's state.json renderable.
    """
    m = (rs.get("metrics") or {}).get(slot) or {}
    if m.get("value") is not None:
        return m.get("value")
    return rs.get(legacy_key)


def _rs_expect(rs, slot, legacy_key):
    e = rs.get("expect") or {}
    return e.get(slot) if e.get(slot) is not None else e.get(legacy_key)


def _rs_dev(rs, slot, legacy_key):
    d = rs.get("deviation") or {}
    return d.get(slot) if d.get(slot) is not None else d.get(legacy_key)


#: ``result_summary`` before knife 3 had no ``metrics`` block: two raw keys and
#: two hand-written labels.  Kept so ``--resume`` of an old checkpoint still
#: renders both numbers -- but only as a FALLBACK: when the record carries a
#: label, the record wins.
_LEGACY_METRIC = {
    "primary": ("max_mises_Pa", "mises", "max MISES", "Pa"),
    "secondary": ("max_U_m", "u", "max |U|", "m"),
}


def _metric_line(rs, slot):
    """One reported number, labelled by the same record that holds the value.

    These two lines used to be written out by hand -- ``"max von Mises = %s Pa"``
    and ``"max |U| = %s m"``.  Knife 10 moved the cube's judging metric from
    MISES to displacement, which would have printed the displacement under the
    words "max von Mises" with unit Pa: every digit right, every word wrong, and
    no assertion in the suite could see it because the report is prose.
    """
    legacy_key, legacy_expect, legacy_label, legacy_unit = _LEGACY_METRIC[slot]
    m = (rs.get("metrics") or {}).get(slot) or {}
    value = m.get("value")
    if value is None:
        value = rs.get(legacy_key)
    if value is None:
        return None
    label = m.get("label") or legacy_label
    unit = m.get("unit") or legacy_unit
    return "- %-14s = %s %s (期望 %s, 偏差 %s)%s" % (
        label, _sci(value), unit,
        _sci(_rs_expect(rs, slot, legacy_expect)),
        _pct(_rs_dev(rs, slot, legacy_expect)), _auth_clause(rs))


def _pct(x):
    return "n/a" if x is None else "%.4f%%" % (100.0 * float(x))


#: Advice for a failed run whose numbers the mesh refused.  The default advice
#: on the two call sites ("check the extraction convention and the units") is
#: right for a number that was read wrongly and wrong for a mesh that never
#: settled: sending a reader to audit ``KT = nodal-avg S11 peak / sigma_gross``
#: is how a divergence turns into a week of looking in the wrong place.
_MESH_FIRST_ADVICE = ("先把三档网格做成立（L2 未通过）：偏差数字不作数，改取数口径解决不了"
                      "发散/震荡；网格成立之后这个数才值得看。")


def _verdict_lines(rs, advice):
    """Extra report lines when the criteria did not pass (knife 3.5).

    A DEVIATION must read as FAIL in the report -- the archive keeps the
    evidence, but the conclusion is never softened into a pass.

    Knife 15: when the mesh refused the comparison, the block says so FIRST and
    the advice is replaced.  Without that, the knife-14 tet report read

        - 判据结论: **FAIL**（KT 0.50x tol; U3 8.47x tol）
        - 建议: 先核对取数口径（KT = 节点平均 S11 峰值 / sigma_gross）…

    -- which names the two numbers as if they were measurements of the model and
    sends the reader to audit a convention that was never wrong.  The status
    stays FAIL either way; only the reason and the next step change.
    """
    if rs.get("status") != "DEVIATION":
        return []
    dev = rs.get("deviation") or {}
    head = []
    if dev.get("authorized") is False:
        head.append("- 判据授权: 未授权 —— %s %s，判据数是这次网格读到的值，不是这个模型的准度；"
                    "它们既不能拿来判定「合格」，也不能拿来判定「偏了多少」。"
                    % (dev.get("auth_level") or "L2",
                       CV.verdict_zh(dev.get("mesh_verdict"))))
        if dev.get("auth_why"):
            head.append("- 授权被拒理由: %s" % dev.get("auth_why"))
        advice = _MESH_FIRST_ADVICE
    return head + ["- 判据结论: **FAIL**（%s）" % (rs.get("status_detail") or "超出容差"),
                   "- 建议: %s" % advice]


def _shape_label(shape):
    """Element family as the report's header clause says it."""
    shape = str(shape or "HEX").upper()
    return {"HEX": "全六面体", "TET": "全四面体", "SHELL": "壳单元",
            "WEDGE": "全楔形", "PYRAMID": "全金字塔"}.get(shape, "混合单元")


def _mesh_facts(wf, card):
    """What the mesh actually was -- ``mesh_report`` first, frozen card second.

    The card records what was REQUESTED; after a repair, what ran is in
    ``mesh_report``.  The plate report used to take the element type from the
    card and the counts from the report, so R1b printed

        7092 单元 / 36457 节点, C3D4 (FREE + DEFAULT)

    for a run that rendered C3D20R (2026-10-26).  A line that is half true is
    worse than either half alone: the counts made it look authoritative and the
    element type was the injected one the repair had already undone.
    """
    mp = (card or {}).get("mesh_plan") or {}
    mr = wf.get("mesh_report") or {}
    # Knife 7: with three levels the LAST mesh_report describes the finest level,
    # while the headline numbers come from the reference level.  Mixing them here
    # would print "15957 单元 ... KT_gross 3.011" -- the exact half-true line this
    # function was written to kill.  So the reference row wins when it exists, and
    # the other two levels are printed by the study block below it.
    stt = wf.get("study") or {}
    rows = (stt.get("rows") or {}) if isinstance(stt, dict) else {}
    ref_tag = stt.get("reference") if isinstance(stt, dict) else None
    ref_row = rows.get(ref_tag) or {}

    def pick(key, *fallbacks):
        """Reference row, then mesh_report, then the card's name for it."""
        val = ref_row.get(key) if ref_row else None
        if val is None:
            val = mr.get(key)
        if val is not None:
            return val
        for name in (fallbacks or (key,)):
            val = mp.get(name)
            if val is not None:
                return val
        return None

    # No mesh_report yet (a report rendered for a hand-made state in a test, or
    # a run that died before N4b): infer the family from the element type so the
    # header clause cannot contradict the line underneath it.
    shape = mr.get("elem_shape")
    if not shape:
        etype = str(pick("elem_type") or "").upper()
        # S4R/S3R/S8R are shells; testing only for C3D4 would label a shell run
        # "全六面体" in the header of a report whose next line says S4R.
        if etype.startswith("S4") or etype.startswith("S3") or etype.startswith("S8"):
            shape = "SHELL"
        else:
            shape = "TET" if etype.startswith("C3D4") or etype.startswith("C3D10") else (
                "HEX" if etype else "HEX")

    return {"elements": pick("elements", "nelem"),
            "nodes": pick("nodes"),
            "elem_type": pick("elem_type"),
            "technique": pick("technique"),
            "algorithm": pick("algorithm"),
            "seed": pick("seed"),
            "seed_arc": pick("seed_arc"),
            "elem_shape": str(shape).upper(),
            "nedge": mp.get("nedge"),
            # True only when the render's recipe differs from the card's: worth
            # saying out loud, because the request was then not what happened.
            "repaired": bool(mr.get("preset_key")
                             and mp.get("preset")
                             and mr.get("preset_key") != mp.get("preset"))}


def _report_lines(wf):
    rs = wf.get("result_summary") or {}
    card = wf.get("task_card") or {}
    if card.get("task_type") == TS.PLATE:
        return _plate_report_lines(wf, rs, card)
    if card.get("task_type") == TS.SHELL_CYL:
        return _shell_report_lines(wf, rs, card)
    p = card.get("params") or {}
    mf = _mesh_facts(wf, card)
    m = p.get("material") or {}

    def pct(x):
        return "n/a" if x is None else "%.4f%%" % (100.0 * float(x))

    exp = rs.get("expect") or {}
    dev = rs.get("deviation") or {}
    lines = [
        "[workflow] 立方体线性静力分析完成",
        "- 任务: %s m %s 立方体, 顶面压强 %s Pa（底面全固定）"
        % (_g(p.get("edge", 0)), m.get("name"), _g(p.get("pressure", 0))),
        "- 网格: %s = %s 单元 (%s, seed %s m)"
        % (("%sx%sx%s" % (mf["nedge"], mf["nedge"], mf["nedge"]))
           if mf.get("nedge") else "网格",
           mf.get("elements"), mf.get("elem_type"), _g(mf.get("seed") or 0)),
    ] + [ln for ln in (_metric_line(rs, "primary"), _metric_line(rs, "secondary"))
         if ln] + [
        "- 判据: %s%s" % (rs.get("status"),
                         "" if not exp.get("exact")
                         else " (±%.0f%%)" % (100.0 * float(exp.get("tol") or 0.01))),
    ] + _verdict_lines(rs, "先核对取数口径与单位制（SI: m / N / Pa）；"
                           "口径无误则本模型未通过验证，不得作为交付结论。") + [
        "- ODB: %s" % rs.get("odb"),
        "- 产物: %d 项，清单与 sha256 见 artifacts_index.json"
        % len(wf.get("artifacts") or []),
    ]
    return lines


def _plate_report_lines(wf, rs, card):
    """N10 report for the plate_hole_hex package (mm / MPa)."""
    p = card.get("params") or {}
    mf = _mesh_facts(wf, card)
    m = p.get("material") or {}

    def pct(x):
        return "n/a" if x is None else "%.4f%%" % (100.0 * float(x))

    exp = rs.get("expect") or {}
    mr = wf.get("mesh_report") or {}
    q = mr.get("quality") or {}
    lines = [
        "[workflow] 带孔板拉伸分析完成（四分之一对称，%s）"
        % _shape_label(mf.get("elem_shape")),
        "- 任务: %sx%sx%s mm %s 板, 中心孔 d=%s mm, 远端拉伸 %s MPa"
        % (_g(p.get("plate_len", 0)), _g(p.get("plate_wid", 0)), _g(p.get("thick", 0)),
           m.get("name"), _g(p.get("hole_dia", 0)), _g(p.get("sigma", 0))),
        "- 约束: u1=0 on SYM_X, u2=0 on SYM_Y, u3=0 于远端角点（无刚体位移）",
        "- 网格: %s 单元 / %s 节点, %s (%s + %s), seed %s mm / 孔弧 %s mm"
        % (mf.get("elements"), mf.get("nodes"), mf.get("elem_type"),
           mf.get("technique"), mf.get("algorithm"), _g(mf.get("seed") or 0),
           _g(mf.get("seed_arc") or 0)),
        "- 网格质量门: %s (coverage %s)" % (q.get("verdict"), q.get("coverage")),
    ]
    # Knife 12b: a level whose seed was solved from a count target is meshed with
    # a number the policy does not contain.  The counts in the line above are the
    # reference level's, so without this line a reader has no way to tell "the
    # mesh the calibration was measured on" from "a mesh the search moved".
    _moved = [(t, (r or {})) for t, r in ((wf.get("study") or {}).get("rows") or {}).items()
              if (r or {}).get("seed_factor")]
    if _moved:
        _bits = ["%s seed %s mm（目标 %s%s）"
                 % (t, _g(r.get("seed")), r.get("target_elements"),
                    "" if r.get("count_hit") else "，未命中")
                 for t, r in sorted(_moved)]
        _rat = ((wf.get("study") or {}).get("verdict") or {}).get("ratios") or {}
        if _rat.get("r1") and _rat.get("r2"):
            _bits.append("加密比 r=%.4f/%.4f" % (_rat["r1"], _rat["r2"]))
        lines.append("- 档位反解: %s（按目标单元数求解，非声明的种子倍率）" % " · ".join(_bits))
    # A decided alignment is a decision, not a footnote: the study below says
    # "判不了" and this says why it stays that way instead of being fixed.  Kept
    # outside the `_moved` branch on purpose -- the decision is a fact even if no
    # row ended up carrying a resolved factor.
    #
    # Knife 13 split it in two.  A completed move and a refusal both belong here
    # and must not read alike; the old single sentence described the old rule
    # ("refuse to coarsen anything"), which is no longer what the code does.
    _note = (wf.get("study") or {}).get("level_targets_note") or {}
    if _note and _note.get("moved"):
        _d = _note.get("drift")
        _dr = "n/a" if _d is None else "%+.2f%%" % (100.0 * float(_d))
        if not _note.get("declined"):
            lines.append(
                "- 档位取舍: 只动粗档 —— %s 从 %s 迁就到 %s（目标 %s，差 %s；r2=%.4f）；"
                "最细档与锚点未动，判据取值仍是它们那个数"
                % (_note.get("moved"), _note.get("from"), _note.get("to"),
                   _note.get("target"), _dr, float(_note.get("r2") or 0)))
        else:
            _sp = _note.get("spread")
            lines.append(
                "- 档位取舍: 只动粗档 —— %s 目标 %s，实际 %s（差 %s）；"
                "最细档与锚点仍未动，但两档加密比仍差 %s（%s），"
                "所以不编造阶数，按现有网格照实判「判不了」（rc 不变）"
                % (_note.get("moved"), _note.get("target"), _note.get("to"), _dr,
                   "n/a" if _sp is None else "%.2f%%" % (100.0 * float(_sp)),
                   _note["declined"]))
    elif _note and _note.get("declined"):
        lines.append("- 档位取舍: %s（rc 不变，不是求解失败）"
                     % (_note.get("why") or "三档比例对不上，且没有可迁就的粗档"))
    lines += [
        "- KT_gross = %s (期望 %s, 偏差 %s)%s"
        % (_sci(_rs_slot(rs, "primary", "KT_gross")),
           _sci(_rs_expect(rs, "primary", "expect_kt")),
           pct(_rs_dev(rs, "primary", "kt")), _auth_clause(rs)),
        "- U3_MIN   = %s mm (期望 %s, 偏差 %s)%s"
        % (_sci(_rs_slot(rs, "secondary", "U3_MIN_mm")),
           _sci(_rs_expect(rs, "secondary", "expect_u3")),
           pct(_rs_dev(rs, "secondary", "u3")), _auth_clause(rs)),
        "- KT_net   = %s (由 KT_gross 与韧带比 W/(W-D) 推出)"
        % _sci((rs.get("raw") or {}).get("KT_net")),
        "- 判据: %s%s" % (rs.get("status"),
                         "" if not exp.get("exact")
                         else " (±%.0f%%)" % (100.0 * float(exp.get("tol") or 0.01))),
    ]
    # Knife 3.6: say out loud why the expectation has this value.  A scaled
    # reference and a hardcoded one look identical in the lines above.
    _sb = exp.get("scaled_by") or {}
    if _sb and abs(float(_sb.get("product") or 1.0) - 1.0) > 1e-12:
        lines.append("- 判据来历: 参考态 sigma=%s MPa / E=%s Pa; 本次按 sigma/E 比值 "
                     "%s 缩放 U3 期望; KT 无量纲不缩放"
                     % (_g((_sb.get("reference_state") or {}).get("sigma_ref", 0)),
                        _g((_sb.get("reference_state") or {}).get("e_ref", 0)),
                        _g(_sb.get("product", 1.0))))
    elif exp.get("degraded_reason"):
        lines.append("- 判据降级: %s" % exp.get("degraded_reason"))
    # Knife 11: a degraded criteria line and an achieved L3 are not a
    # contradiction, and a reader who sees only the first will assume nothing was
    # checked.  Say which external number judged the run, at which d/W.
    _a = _anchor_row(card)
    if _a and not exp.get("exact"):
        if _a.get("applies"):
            _room = ""
            if _a.get("edge_margin") is not None:
                _room = "；孔边到受载端 %.2f 倍板宽" % (float(_a["edge_margin"]),)
            _room += _thickness_note(_a)
            lines.append("- 外部锚点: Howland 曲线 d/W=%s -> Kt_gross=%.7g（band %.0f%%）%s；"
                         "本尺寸没有本机基线，L3 判的是这个外部解，不是自己的旧值"
                         % (_g(_a.get("d_over_w")), float(_a.get("kt_gross") or 0),
                            100.0 * float(_a.get("band") or 0), _room))
        else:
            lines.append("- 外部锚点: 无（%s）" % ((_a.get("reasons") or ["-"])[0],))
    lines += _verdict_lines(rs, "先核对取数口径（KT = 节点平均 S11 峰值 / sigma_gross）"
                            "与单位制（mm / N / MPa）；口径无误则本模型未通过验证，"
                            "不得作为交付结论。") + [
        "- ODB: %s" % rs.get("odb"),
    ]
    for line in (q.get("checks") or []):
        lines.append("- mesh[%s] %s = %s" % (line.get("status"), line.get("name"),
                                            line.get("observed")))
    lines.append("- 产物: %d 项，清单与 sha256 见 artifacts_index.json"
                 % len(wf.get("artifacts") or []))
    return lines


def _shell_report_lines(wf, rs, card):
    """N10 report for the shell_s4r package (mm / MPa).

    Four things are printed here that no other package prints, because a shell
    run raises four questions a solid run does not:

    * **R_mid.**  The shell surface is NOT the imported STEP's outer face -- it
      is the mid-surface of the same wall, derived from the spec.  A reader who
      assumes "the model is the file" will look for a 1000 mm diameter and find
      997.5, and the only way to know that is right is to be told.
    * **A = 2*pi*R_mid*t**, printed next to the note that this equals
      pi*(R^2-r^2) exactly.  That identity is why the shell's reference force and
      the solid's are the SAME number rather than two approximations of it.
    * **F = sigma*A** as a literal product, because the load is applied as equal
      nodal forces whose total is that number exactly, not approximately.
    * **L2 as a waiver, with its own text.**  ``waived`` is not ``achieved``, and
      this is the one package whose top declared level is reached while a lower
      one was never attempted -- exactly the shape a reader misreads as "all
      four levels passed".
    """
    p = card.get("params") or {}
    mf = _mesh_facts(wf, card)
    m = p.get("material") or {}
    mp = card.get("mesh_plan") or {}
    exp = rs.get("expect") or {}
    crit = card.get("criteria") or {}
    prov = crit.get("provenance") or {}
    tp = prov.get("third_party") or {}
    mr = wf.get("mesh_report") or {}
    q = mr.get("quality") or {}

    def pct(x):
        return "n/a" if x is None else "%.4f%%" % (100.0 * float(x))

    R = mp.get("r_mid")
    A = mp.get("area_mm2")
    F = mp.get("force_n")
    H = p.get("height")
    t = p.get("skin_thick")
    D = p.get("dia")
    e_mpa = (float(m.get("E") or 0.0) / 1.0e6) or None
    lines = [
        "[workflow] 圆筒轴向压缩分析完成（薄壁圆筒，%s建在中面上）"
        % _shape_label(mf.get("elem_shape")),
        "- 任务: D%s × H%s × t%s mm 圆筒, 材料 %s, 顶面均布 %s MPa 轴向压缩"
        % (_g(D), _g(H), _g(t), m.get("name"), _g(p.get("sigma", 0))),
        # The geometry sentence and the model sentence are deliberately separate.
        # Merging them is how "shell on the mid-surface" turns into "shell on the
        # imported face" in a reader's head, and then a 2.5 mm discrepancy looks
        # like an error instead of the definition.
        #
        # "or the spec directly" is not a fallback for a missing file: --cad is
        # optional, and a shell run needs nothing from the STEP (the mid-surface
        # is derived from the spec, only the one-solid PROOF comes from the file).
        "- 几何: %s → 壳体只取壁厚与回转轴，不导入厚度"
        % (("单实体 STEP（%s）" % mp.get("step_file")) if mp.get("step_file")
           else "未开 CAD 阶段（中面由 spec 直接建）"),
        "- 壳中面: R_mid = %s mm = D/2 - t/2（由 spec 推出，不是导入的外表面）"
        % _g(R),
        "- 断面: A = 2*pi*R_mid*t = %s mm^2；恒等于 pi*(D^2-d^2)/4 = %s mm^2，"
        "差 %s（与实体算例是同一个数，不是两次近似）"
        % (_sci(A), _sci((3.141592653589793 / 4.0)
                         * (float(D) ** 2 - (float(D) - 2.0 * float(t)) ** 2)),
           "0.000e+00"),
        "- 载荷: F = sigma*A = %s N，按顶环 n 个节点等分（2 节点线性边上均布线荷载的"
        "一致节点向量就是两端各半，等间距时每节点恰为 sigma*t*L/n；总和精确等于 F）"
        % _sci(F),
        "- 约束: 底环 u3=0（径向自由）+ 一个节点 pin（消刚体平动）",
        "- 网格: %s 单元 / %s 节点, %s (%s + %s), seed %s mm"
        % (mf.get("elements"), mf.get("nodes"), mf.get("elem_type"),
           mf.get("technique"), mf.get("algorithm"), _g(mf.get("seed") or 0)),
        "- 网格质量门: %s (coverage %s)" % (q.get("verdict"), q.get("coverage")),
        "- MISES_IP_MAX = %s MPa (期望 %s, 偏差 %s)%s"
        % (_sci(_rs_slot(rs, "primary", "max_mises_Pa")),
           _sci(_rs_expect(rs, "primary", "expect_mises")),
           pct(_rs_dev(rs, "primary", "mises")), _auth_clause(rs)),
        "- U3_MIN = %s mm (期望 %s, 偏差 %s)%s"
        % (_sci(_rs_slot(rs, "secondary", "max_U_m")),
           _sci(_rs_expect(rs, "secondary", "expect_u3")),
           pct(_rs_dev(rs, "secondary", "u3")), _auth_clause(rs)),
    ]
    # L1's reaction number, printed where the other two numbers are.  It is the
    # only one of the three that proves the LOAD arrived intact; Mises proves it
    # arrived as stress and u3 proves the stiffness, but neither would notice a
    # total force 5% short.
    _ch = (((wf.get("finest_checks") or {}).get("l1") or {}).get("checks") or [{}])[0]
    if _ch.get("value") is not None:
        lines.append("- sumRF3 = %s N (期望 %s, 偏差 %s, rel_tol %s)"
                     % (_sci(_ch.get("value")), _sci(_ch.get("expect")),
                        pct(_ch.get("rel")),
                        _g(((wf.get("finest_checks") or {}).get("l1") or {})
                           .get("rel_tol") or 1e-6)))
    lines.append("- 判据: %s%s" % (rs.get("status"),
                                  "" if not exp.get("exact")
                                  else " (±%.1f%%)" % (100.0 * float(exp.get("tol") or 0.01))))
    # Why the expectation has this value -- the shell's reference is a formula,
    # so the three inputs are named instead of a calibration signature.
    if tp.get("expected_value") is not None:
        lines.append("- 判据来历: 解析解（%s）u3 = -p*H/E = -%s*%s/%s = %s mm；"
                     "Mises 期望就是 p = %s MPa；sumRF3 期望 = p*A。"
                     "三式对裸筒逐点成立，不是本机标定值"
                     % (tp.get("reference") or "-", _g(p.get("sigma", 0)), _g(H),
                        _g(e_mpa or 0), _sci(tp.get("expected_value")),
                        _g(p.get("sigma", 0))))
        if tp.get("caveat"):
            lines.append("- 锚点边界: %s" % tp.get("caveat"))
    elif exp.get("degraded_reason"):
        lines.append("- 判据降级: %s" % exp.get("degraded_reason"))
    # The waiver, quoted from the policy rather than retyped: a second copy of a
    # refusal is a second chance for the two to disagree.  Only the headline is
    # printed here (the full text is one block below in the per-level row), but
    # the words "waived, not achieved" survive because that distinction is the
    # whole point of the line.
    _wv = (((card.get("verification") or {}).get("levels") or {})
           .get("L2") or {}).get("waiver") or ""
    if _wv:
        # First sentence only: the policy text is written in English and runs to
        # three numbered reasons, which is a paragraph in a policy file and a
        # wall in a report.  Cutting at the first sentence keeps the distinction
        # ("waived, not achieved") in view without out-shouting the numbers.
        _head = _wv.replace(u"。", u". ").split(u". ")[0].strip()
        if len(_head) > 160:
            _head = _head[:157].rstrip() + "..."
        lines.append("- L2: %s —— 这条判据**没有做**，不是做到了；"
                     "完整理由见「逐级」行的 L2 段（同一段 policy 文本）" % _head)
    lines += _verdict_lines(
        rs, "先核对取数口径（MISES = S 的不变量在积分点上的最大值；"
            "U3 = 节点位移最小值）与单位制（mm / N / MPa）；"
            "口径无误则本模型未通过验证，不得作为交付结论。") + [
        "- ODB: %s" % rs.get("odb"),
    ]
    for line in (q.get("checks") or []):
        lines.append("- mesh[%s] %s = %s" % (line.get("status"), line.get("name"),
                                            line.get("observed")))
    lines.append("- 产物: %d 项，清单与 sha256 见 artifacts_index.json"
                 % len(wf.get("artifacts") or []))
    return lines


def _link_only_banner(wf):
    """The first line of a run that was authorised as "pipeline only" (knife 17).

    A ``link_only`` run is one a human explicitly allowed to proceed on the wrong
    discretisation -- the geometry report said "this needs a shell", the request
    said "solid", and the answer was "prove the pipeline works, do not deliver
    the number".  That authorisation must not be visible only in a JSON field:
    the report is what gets copied into a slide, and a number born from 0.125
    elements through the wall looks exactly like a number born from a valid mesh.

    Wording deliberately states the two facts a reader needs and nothing else:
    what was authorised, and the layers-per-wall that make the result unusable as
    a deliverable.  Empty list when the run was a normal one.
    """
    card = wf.get("task_card") or {}
    p = card.get("params") or {}
    if not p.get("link_only"):
        return []
    mp = card.get("mesh_plan") or {}
    wall = p.get("skin_thick", p.get("thick"))
    seed = mp.get("seed")
    layers = None
    try:
        if wall and seed:
            layers = float(wall) / float(seed)
    except (TypeError, ValueError):
        layers = None
    bits = ["仅验链路（link_only=true）：几何体检判这个件应当用壳单元，"
            "本次按实体网格跑，只证明管线通"]
    if layers is not None:
        bits.append("壁厚 %s mm / 单元 %s mm = %.3g 层" % (_g(wall), _g(seed), layers))
    bits.append("不作交付结论")
    return ["[workflow] " + "；".join(bits)]


def report_text(wf, policy=None):
    """The published report: [SIMULATED] banner, stations' lines, repair trail.

    The banner is prepended, never woven in: an injected run must be impossible
    to read as a real one, and the first line is the only position that survives
    being skimmed, copied or quoted.
    """
    lines = list(_report_lines(wf))
    # Knife 7: the ladder is finally printed.  render_lines() was written in
    # knife 3.5 and never called, so "L2 / target 4" existed only inside
    # state.json -- a reader of the report could not tell a two-level claim from
    # a four-level one, and the three-level block did not exist at all.
    extra = _geometry_report_lines(wf)
    extra += list(V.render_lines((wf.get("result_summary") or {}).get("verification")))
    extra += _level_quote_lines(wf)
    extra += CV.report_lines(wf, policy)
    extra += _note_report_lines(wf)
    extra += _repair_report_lines(wf)
    if extra:
        lines = _insert_after(lines, "- 判据:", extra)
    # Knife 17: a link-only authorisation belongs above the numbers it qualifies,
    # not in the middle of them.  Prepended BEFORE the simulated banner so that
    # banner keeps the first line (an injected run must never be skimmable as a
    # real one).
    lines = _link_only_banner(wf) + lines
    sim = wf.get("simulation") or {}
    if sim.get("active"):
        lines = _simulation_banner(sim) + lines
    return "\n".join(lines)


def _geometry_report_lines(wf):
    """Geometry health, read back from the CAD stage evidence.

    Written by ``cad_stage`` (knife 16) from the file Abaqus actually reads, so
    it is read back rather than recomputed: two computations of "how many
    solids" would eventually disagree, and the report is where a reviewer finds
    out that a 2.5 mm skin needs 0.83 mm tets long before anyone meshes it.

    Absent evidence (no CAD stage, old run) prints nothing -- a report must not
    grow a section that says "unknown" for runs that never had a solid.
    """
    try:
        run_dir = Path(wf.get("run_dir") or "")
        ev = json.loads((run_dir / "cad" / "cad_stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    geo = (ev or {}).get("geometry") or {}
    if not geo:
        return []
    out = []
    for ln in geo.get("lines") or []:
        # Refusals and warnings already stopped the run or were printed at the
        # CAD stage; a published report only quotes what the part IS.
        if ln.startswith("注意：") or ln.startswith("不可用："):
            continue
        out.append(("  " + ln.strip()) if ln.startswith("  →") else ("- " + ln))
    return out


def _note_report_lines(wf):
    """Note what a human said, and say plainly that it changed nothing.

    Knife 9.  Everything a reviewer typed at a gate used to live only in the
    JSONL event stream, which nobody opens.  The report outlives the run, so a
    remark that was read and recorded belongs in it -- with the words "未改变"
    on the line, because a report that quotes "改成400×100×10" without saying it
    was not applied is worse than one that leaves it out.
    """
    notes = [n for n in (wf.get("notes") or [])
             if isinstance(n, dict) and n.get("text")]
    if not notes:
        return []
    point_zh = {"task_card": "任务卡确认", "pre_submit": "提交前确认",
                "report_publish": "报告审核"}
    out = ["- 人工批注（只作记录，未改变本次运行的任何参数）:"]
    for n in notes:
        out.append("  · [%s] %s" % (point_zh.get(n.get("point"), n.get("point") or "?"),
                                    n.get("text")))
    return out


def _level_quote_lines(wf):
    """Say which level's number the report is quoting, and for what.

    Knife 7 put two KT numbers on the same page: the criteria compares on the
    REFERENCE level (the calibrated mesh, so a reproduction reads 0.0000%), while
    L3 compares against the published anchor on the FINEST level.  Both are
    right, and read side by side with no explanation they look like a
    contradiction -- exactly the "two sources in one report" defect this project
    keeps paying for.
    """
    stt = wf.get("study") or {}
    tags = stt.get("tags") or []
    if len(tags) < 2:
        return []
    l3 = ((wf.get("result_summary") or {}).get("verification") or {})
    l3 = (l3.get("levels") or {}).get("L3") or {}
    if l3.get("status") != "achieved" or not l3.get("measured_source"):
        return []
    ref = stt.get("reference") or tags[0]
    fin = tags[-1]
    try:
        value = "%.7g" % float(l3.get("measured"))
    except (TypeError, ValueError):
        value = str(l3.get("measured"))
    if l3.get("measured_source") == "extrapolated":
        how = "三点外推值 %s（三档网格的网格无关估计）" % value
    else:
        how = ("最细档 %s 的原始值 %s（实测阶数不足以支撑外推，不作判据）"
               % (fin, value))
    rs = wf.get("result_summary") or {}
    # The criteria name comes from the same slots that produced the numbers.
    # "判据（KT/U3 偏差）" was hand-written and was printed on cube reports too,
    # where neither KT nor U3 exists.
    labels = [((rs.get("metrics") or {}).get(slot) or {}).get("label")
              for slot in ("primary", "secondary")]
    crit_name = " / ".join([lb for lb in labels if lb]) or "判据量"
    return ["- 判据档位: 判据（%s 偏差）在基准档 %s 上比对；锚点比对用%s。"
            "同一模型不同网格，两个数不同是分档的预期结果" % (crit_name, ref, how)]


def _insert_after(lines, prefix, extra):
    """Put ``extra`` right after the first line starting with ``prefix``.

    Used for the repair block: it belongs next to the verdict it produced, not
    at the bottom of the report where a reader comparing two runs would miss it.
    Falls back to appending if the marker line ever changes.
    """
    for i, line in enumerate(lines):
        if line.startswith(prefix):
            return lines[:i + 1] + extra + lines[i + 1:]
    return list(lines) + extra


def _simulation_banner(sim):
    """The lines that make a manufactured failure unmistakable."""
    out = ["[SIMULATED] " + "=" * 66,
           "[SIMULATED] 本次运行注入了人工故障：%s" % sim.get("kind")]
    if sim.get("detail"):
        out.append("[SIMULATED] 注入细节：%s" % sim.get("detail"))
    out.append("[SIMULATED] 失败是构造出来的，不是环境问题；下述数字不得作为验证证据、"
               "不得写入知识库。")
    out.append("[SIMULATED] " + "=" * 66)
    return out


def _repair_report_lines(wf):
    """回炉 N 次 / 每次改了什么 / 改完的配方还与标定对得上吗。

    Empty when nothing was repaired -- a clean run's report must stay
    byte-identical to knife 3's (R2 asserts exactly that).
    """
    log = wf.get("repair_log") or []
    if not log:
        return []
    rep = (wf.get("result_summary") or {}).get("repair") or {}
    retry = wf.get("retry") or {}
    out = ["- 回炉 %d 次（mesh %s / solve %s），每次修复都改变了输入："
           % (len(log), retry.get("mesh", 0), retry.get("solve", 0))]
    for i, e in enumerate(log, 1):
        changes = "; ".join("%s %s -> %s" % (c.get("field"), c.get("from"), c.get("to"))
                            for c in (e.get("changes") or [])) or "无参数变更"
        out.append("  #%d %s %s: %s%s"
                   % (i, e.get("station"), e.get("action"), changes,
                      ("（%s）" % e.get("why")) if e.get("why") else ""))
    rec = rep.get("recipe") or {}
    if rec:
        out.append("- 生效配方: preset=%s seed=%s/%s shape=%s element=%s"
                   % (rec.get("preset_key"), rec.get("seed"), rec.get("seed_arc"),
                      rec.get("elem_shape"), rec.get("elem_type")))
    if rep:
        if rep.get("calibration_valid"):
            out.append("- 标定可比性: 网格与标定配方一致，判据有效")
        else:
            out.append("- 标定可比性: 偏离标定配方（%s），判据不可比"
                       % ("; ".join(rep.get("calibration_reasons") or []) or "-"))
    return out


def _pre_submit_lines(wf):
    card = wf.get("task_card") or {}
    lines = list(card_lines(card))
    mr = wf.get("mesh_report") or {}
    lines.append("mesh check: status=%s elements=%s nodes=%s type=%s"
                 % (mr.get("status"), mr.get("elements"), mr.get("nodes"),
                    mr.get("elem_type")))
    q = mr.get("quality") or {}
    if q:
        lines.append("mesh gate : verdict=%s coverage=%s" % (q.get("verdict"),
                                                             q.get("coverage")))
        for line in (q.get("checks") or []):
            lines.append("  %-6s %-16s %s" % (line.get("status"), line.get("name"),
                                              line.get("observed")))
    bc = wf.get("bc_summary") or {}
    lines.append("step: %s | bc: %s | load: %s"
                 % (bc.get("step"), bc.get("bc"), bc.get("load")))
    # Family-aware: a tet run's files are named after the tet package's `names`,
    # and the card must not quote a job stem the run will not produce.
    job = (entry_for(card.get("params") or {}).get("names") or {}).get("job")
    stt = wf.get("study") or {}
    if isinstance(stt, dict) and stt.get("rows"):
        # Knife 7: this ONE card covers three submissions, so the human has to see
        # three real counts and the measured refinement ratios here -- approving
        # "7092 elements" and then getting 15957 is not an approval of anything.
        rows = stt.get("rows") or {}
        tags = list(stt.get("tags") or [])
        cells = ["%s %s%s" % (tag, (rows.get(tag) or {}).get("elements") or "-",
                              "（基准）" if tag == stt.get("reference") else "")
                 for tag in tags]
        lines.append("mesh levels: %s" % " · ".join(cells))
        notes, prev = [], None
        for tag in tags:
            n = (rows.get(tag) or {}).get("elements")
            if prev and n:
                notes.append("%s/%s=%.2fx" % (tag, prev[0], float(n) / float(prev[1])))
            if n:
                prev = (tag, n)
        if notes:
            lines.append("refinement : %s（名义种子比不等于单元数比，这里给实测）"
                         % "  ".join(notes))
        # Knife 12b: a re-aimed level is meshed with a seed the policy does not
        # contain.  The human is approving this mesh, so the seed that changed
        # has to be on the card -- "approved 3 levels" and then getting a seed
        # nobody wrote down is the kind of approval this card exists to prevent.
        moved = [(tag, rows.get(tag) or {}) for tag in tags
                 if (rows.get(tag) or {}).get("seed_factor")]
        if moved:
            bits = []
            for tag, row in moved:
                bits.append("%s seed %s mm（目标 %s%s）"
                            % (tag, _g(row.get("seed")),
                               row.get("target_elements"),
                               "" if row.get("count_hit") else "，未命中"))
            lines.append("level seeds: %s（按目标单元数反解，非声明值）"
                         % " · ".join(bits))
        lines.append("submits    : %d 个作业（%s），一次确认覆盖三档"
                     % (len(tags),
                        ", ".join("%s_%s" % (job, t) for t in tags)))
    lines.append("job: %s (submits into the CAE kernel work dir)" % job)
    return lines


# --------------------------------------------------------------------------
# content parsing helpers (summarize() output -> structured bits)
# --------------------------------------------------------------------------
def _payload(content):
    if not content:
        return None
    text = str(content)
    i = text.find("{")
    if i < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[i:])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _rv(content):
    """The kernel ``return_value`` dict (run_python) or the payload itself."""
    p = _payload(content)
    if isinstance(p, dict):
        rv = p.get("return_value")
        if isinstance(rv, dict):
            return rv
        return p
    return {}


def _file_payload(content):
    p = _payload(content)
    return p if isinstance(p, dict) else None


def _file_flags(content):
    p = _file_payload(content)
    if p is not None and isinstance(p.get("flags"), list):
        return [str(f) for f in p["flags"]]
    out = []          # truncated-summarization fallback
    text = str(content or "")
    if "COMPLETED SUCCESSFULLY" in text or '"completed"' in text:
        out.append("completed")
    if "HAS BEEN ABORTED" in text or "HAS BEEN TERMINATED" in text or '"aborted"' in text:
        out.append("aborted")
    if "***ERROR" in text or '"error"' in text:
        out.append("error")
    return out


def _file_text(content):
    p = _file_payload(content)
    if p is not None and isinstance(p.get("text"), str):
        return p["text"]
    return str(content or "")


def _file_exists(content):
    p = _file_payload(content)
    if p is not None:
        return bool(p.get("exists"))
    return '"exists": true' in str(content or "")


def _sta_terminal(content):
    """True when a .sta has reached a terminal state, whatever that state is.

    Used to tell "that job is still writing" from "its lock file is a leftover".
    A live solver truncates its .sta at submit, so a non-terminal (or missing)
    .sta next to an existing .lck really does mean the level is mid-run; a
    completed / aborted / errored one means nothing is holding the file any more.
    A wrong answer here is expensive in both directions: too strict stops a clean
    run for a human (measured 2026-10-28), too loose submits a second solver into
    a directory that is still being written.
    """
    return bool(set(_file_flags(content)) & {"completed", "aborted", "error"})


def _file_bytes(content):
    """Byte count from a read_run_file payload, or None when there is no file.

    ``local_read_run_file`` omits ``bytes`` for a missing file (cae_agent.py:523),
    so None means "nothing on disk" and 0 would mean "an empty file" -- the stall
    detector has to tell those two apart.
    """
    p = _file_payload(content)
    if p is None:
        return None
    return p.get("bytes")


def _head(content, n=160):
    return " ".join(str(content or "").split())[:n]


def _dev(actual, expect):
    try:
        if actual is None or expect in (None, 0):
            return None
        return abs(float(actual) - float(expect)) / abs(float(expect))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# scripted kernel chunks -- the cube package (playbook replay, Py2.7, ASCII)
# --------------------------------------------------------------------------
CODE = {}

# --------------------------------------------------------------------------
# _QUIET_PROLOGUE -- the one definition of "print without printing"
# --------------------------------------------------------------------------
# Every kernel chunk runs in ONE namespace that lives inside the Abaqus process,
# so a helper defined by an earlier chunk stays visible to later ones -- right up
# until CAE restarts, at which point the next chunk dies with NameError.  That is
# not hypothetical: it made the convergence repair silently degrade to a plain
# retry on any resumed run (knife 4, 2026-10-26), because the chunk that needed
# `_quiet` had never defined it.
#
# The fix is structural rather than a comment: `_fill` prepends this block to
# every chunk it renders, so no chunk can borrow another one's helpers, and there
# is exactly one place where the silencing behaviour can change.  Cost is ~14
# lines of payload per chunk; the alternative is a class of bug that reports
# "the repair did not help" when the truth is "the repair never ran".
_QUIET_PROLOGUE = """\
import sys
class _Sink(object):
    def write(self, s):
        return len(s)
    def flush(self):
        pass


def _quiet(fn):
    old_out, old_err = sys.stdout, sys.stderr
    sink = _Sink()
    try:
        sys.stdout = sink
        sys.stderr = sink
        return fn()
    finally:
        sys.stdout, sys.stderr = old_out, old_err

"""

CODE["setup"] = """\
import os, sys
_run_dir = '@@RUN_DIR@@'
_stem = '@@JOB_STEM@@'
# Python 2.7: os.makedirs() does NOT accept exist_ok - use an isdir() guard
if not os.path.isdir(_run_dir):
    os.makedirs(_run_dir)

def _in_family(name):
    # Exact match on the stem or on stem_M<digits> -- NOT a bare prefix.  A
    # prefix test would also eat runs whose job name merely starts the same way
    # (CubeAgentFoo), and this sweep deletes solver products.
    if name == _stem:
        return True
    if not name.startswith(_stem + '_M'):
        return False
    return name[len(_stem) + 2:].isdigit()

# remove stale job products from a previous run (never mis-read an old .sta/.odb)
for _fn in os.listdir(_run_dir):
    _p = os.path.join(_run_dir, _fn)
    if os.path.isdir(_p):
        continue
    _head, _dot, _ext = _fn.partition('.')
    if _dot and _in_family(_head):
        try:
            os.remove(_p)
        except Exception:
            pass

from abaqus import mdb
for jn in list(mdb.jobs.keys()):
    if jn == '@@JOB_STEM@@' or _in_family(str(jn)):
        del mdb.jobs[jn]
for mn in list(mdb.models.keys()):
    if mn == '@@MODEL@@':
        del mdb.models[mn]
mdb.Model(name='@@MODEL@@')
result = {'dir_ready': True, 'model_created': '@@MODEL@@' in mdb.models,
          'family_stem': _stem}
"""

CODE["part"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
sk = m.ConstrainedSketch(name='__cube_profile__', sheetSize=@@SHEET@@)
sk.rectangle(point1=(0.0, 0.0), point2=(@@EDGE@@, @@EDGE@@))
part = m.Part(name='@@PART@@', dimensionality=THREE_D, type=DEFORMABLE_BODY)
part.BaseSolidExtrude(sketch=sk, depth=@@EDGE@@)
del m.sketches['__cube_profile__']
result = {'cells': len(part.cells), 'faces': len(part.faces), 'vertices': len(part.vertices)}
"""

CODE["assembly"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
assy = m.rootAssembly
assy.DatumCsysByDefault(CARTESIAN)
inst = assy.Instance(name='@@INSTANCE@@', part=part, dependent=ON)
bottom = inst.faces.findAt(((@@HALF@@, @@HALF@@, 0.0),))
top = inst.faces.findAt(((@@HALF@@, @@HALF@@, @@EDGE@@),))
assy.Set(name='BOTTOM', faces=bottom)
assy.Set(name='TOP', faces=top)
assy.Surface(name='TOP_SURF', side1Faces=top)
result = {'bottom_faces': len(assy.sets['BOTTOM'].faces),
          'top_faces': len(assy.sets['TOP'].faces),
          'surfaces': list(assy.surfaces.keys())}
"""

CODE["material"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
_MAT = '@@MATNAME@@'
_SEC = 'Sec' + _MAT
# --- reconcile (knife 6) ---------------------------------------------------
# Same rule as the plate package: name-keyed creates replace silently, so they
# are safe to repeat; SectionAssignment appends, so it is created at most once
# and anything else is reported instead of patched (see DUP_PROBE_FINDING.md).
_n_assign = len(part.sectionAssignments)
_keep = (_n_assign == 1 and part.sectionAssignments[0].sectionName == _SEC)
if _n_assign > 1 or (_n_assign == 1 and not _keep):
    result = {'reconcile': 'rebuild_required', 'section_assigned': False,
              'n_section_assignments': _n_assign,
              'why': 'part carries %d section assignment(s), first=%r, expected 0 or 1 '
                     'on %r' % (_n_assign,
                                str(part.sectionAssignments[0].sectionName)
                                if _n_assign else None, _SEC)}
else:
    mat = m.Material(name=_MAT)
    mat.Elastic(table=((@@E@@, @@NU@@),))
    mat.Density(table=((@@RHO@@,),))
    m.HomogeneousSolidSection(name=_SEC, material=_MAT, thickness=None)
    all_cells = part.Set(cells=part.cells, name='AllCells')
    if not _keep:
        part.SectionAssignment(region=all_cells, sectionName=_SEC, offset=0.0,
                               offsetType=MIDDLE_SURFACE, thicknessAssignment=FROM_SECTION)
    result = {'reconcile': 'reused' if _keep else 'created',
              'skipped': _keep, 'section_assigned': True,
              'n_section_assignments': len(part.sectionAssignments),
              'sections': list(m.sections.keys()),
              'materials': list(m.materials.keys())}
"""

CODE["mesh"] = """\
from abaqus import *
from abaqusConstants import *
import mesh
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
part.setMeshControls(regions=part.cells, elemShape=@@SHAPE@@, technique=@@TECH@@)
elem_type = mesh.ElemType(elemCode=@@ELEM@@, elemLibrary=STANDARD)
part.setElementType(regions=(part.cells,), elemTypes=(elem_type,))
part.seedPart(size=@@SEED@@, deviationFactor=0.1, minSizeFactor=0.1)
_quiet(part.generateMesh)
result = {'elements': len(part.elements), 'nodes': len(part.nodes),
          'elem_type': '@@ELEM@@'}
"""

CODE["mesh_readback"] = """\
from abaqus import *
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
_n_elem = len(part.elements)
_n_node = len(part.nodes)
try:
    _etype = str(part.elements[0].type)
except Exception:
    _etype = 'unknown'
result = {'elements': _n_elem, 'nodes': _n_node, 'elem_type': _etype}
"""

CODE["bc"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
assy = m.rootAssembly
# --- reconcile (knife 6) ---------------------------------------------------
# Re-creating 'Step-1' does NOT raise -- it silently REPLACES the step and
# takes every load created IN it along with it (measured, runs/2026-10-26_
# knife6/DUP_PROBE_FINDING.md).  A step with no load still solves; it just
# solves a different problem and the numbers still look like numbers.  So the
# load and the BC are removed first (both deletions verified safe), and any
# load/BC/step this chunk does not own means a state it cannot have produced:
# report it, do not overwrite it.
for _n in ('Load-TopPressure',):
    if _n in m.loads.keys():
        del m.loads[_n]
for _n in ('BC-Fixed',):
    if _n in m.boundaryConditions.keys():
        del m.boundaryConditions[_n]
_leftover = sorted(m.loads.keys()) + sorted(m.boundaryConditions.keys())
_foreign_steps = [s for s in m.steps.keys() if s not in ('Initial', 'Step-1')]
if _leftover or _foreign_steps:
    result = {'reconcile': 'rebuild_required',
              'why': 'model still carries foreign load/BC/steps: %s / %s'
                     % (_leftover, _foreign_steps),
              'steps': list(m.steps.keys())}
else:
    m.StaticStep(name='Step-1', previous='Initial', nlgeom=OFF,
                 description='Static compression of a @@MAT_LC@@ cube')
    m.DisplacementBC(name='BC-Fixed', createStepName='Initial',
                     region=assy.sets['BOTTOM'], u1=0.0, u2=0.0, u3=0.0)
    m.Pressure(name='Load-TopPressure', createStepName='Step-1',
               region=assy.surfaces['TOP_SURF'], magnitude=@@P@@)
    result = {'reconcile': 'rebuilt',
              'steps': list(m.steps.keys()), 'bcs': list(m.boundaryConditions.keys()),
              'loads': list(m.loads.keys())}
"""

# Convergence repair, rung 1: retune Step-1 IN PLACE.
#
# Never rebuild the step.  The reason used to be "re-creating it raises" -- it
# does not.  Knife 6 measured a silent replace, and the replace takes the load
# inside the step with it.  That is far worse than an exception: the reflow path
# hops back to N6 without re-running N4c, so the run would go on to solve an
# unloaded model and report a converged, wrong number.  setValues() on the
# existing step stays the only option that exists.
#
# The result dict reports before/after so a repair that silently did nothing
# cannot be mistaken for one that worked.  The try/except is deliberate: a
# failed retune is a fact to record, not a reason to kill a run that is already
# in recovery.
#
# Why those stagnation keywords and not others: knife 4 first shipped this chunk
# with `stabilizationToUse=AUTOMATIC` rendered into it, because that name appears
# in the SDK docstring for StaticStep -- and no kernel had ever been asked to
# accept it.  The probe asked.  Abaqus 2020 answered "TypeError: keyword error",
# i.e. rung 1 could never have fired on a real convergence failure; the except
# below would have logged a warn and the resubmit would have been a plain retry
# with the ladder looking like it tried.  `step.setValues.__doc__` is 26
# characters long (no usable signature), so the attribute list is the only
# documentation that exists: dir(step) offers stabilizationMethod and
# stabilizationMagnitude, and nothing else.
CODE["repair_step"] = """\
import sys
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
def _snap():
    _s = m.steps['Step-1']
    def _num(_name):
        try:
            _v = float(getattr(_s, _name))
        except Exception:
            return None
        # stabilizationMagnitude carries a machine sentinel while the method is
        # still NONE: 1.797e+308 (DBL_MAX), which a serializer may hand back as
        # the bare literal Infinity -- not JSON, even though Python accepts it on
        # the way back.  Report either one as text: the payload stays legal and a
        # human reads "no stabilization" instead of a 309-digit constant.
        if _v != _v or abs(_v) >= 1.0e308:
            return 'inf'
        return _v
    def _txt(_name):
        try:
            return str(getattr(_s, _name))
        except Exception:
            return 'n/a'
    return {'initialInc': _num('initialInc'), 'minInc': _num('minInc'),
            'stabilizationMethod': _txt('stabilizationMethod'),
            'stabilizationMagnitude': _num('stabilizationMagnitude')}
try:
    _before = _snap()
    _kw = {'initialInc': @@INITIAL_INC@@, 'minInc': @@MIN_INC@@}
    if @@STABILIZE@@:
        # NO `stabilizationToUse`: Abaqus 2020 refuses it on StaticStep.setValues
        # ("TypeError: keyword error", the localized message).  It is an
        # input-file concept (*STATIC, STABILIZE), not a CAE attribute -- the step
        # object exposes only the two keywords below.  Kernel receipt:
        #   runs/2026-10-26_knife4/_probe_step_api.py  (throwaway model, real GUI)
        _kw['stabilizationMethod'] = DAMPING_FACTOR
        _kw['stabilizationMagnitude'] = @@STAB_MAG@@
    _quiet(lambda: m.steps['Step-1'].setValues(**_kw))
    result = {'step': 'Step-1', 'changed': True,
              'before': _before, 'after': _snap()}
except Exception as _e:
    result = {'step': 'Step-1', 'changed': False,
              'error': '%s: %s' % (type(_e).__name__, str(_e))}
"""

CODE["cleanup_job"] = """\
import os, json, time
_run_dir = '@@RUN_DIR@@'
_job = '@@JOB@@'

# 1) release our own ODB handles first: a live session.odbs entry keeps
#    <job>.odb open, os.remove() fails, and the driver then dies with
#    FileDeletionError (S8, 2026-10-22).  `session` comes from the CAE kernel.
_closed = []
try:
    for _k in list(session.odbs.keys()):
        try:
            session.odbs[_k].close()
            _closed.append(str(_k))
        except Exception:
            pass
except Exception:
    pass

_names = []
try:
    for _fn in os.listdir(_run_dir):
        if _fn.startswith(_job + '.') and not os.path.isdir(os.path.join(_run_dir, _fn)):
            _names.append(_fn)
except Exception:
    _names = []

def _sweep():
    _bad = []
    for _fn in _names:
        _p = os.path.join(_run_dir, _fn)
        if not os.path.exists(_p):
            continue
        try:
            os.chmod(_p, 0o666)
        except Exception:
            pass
        try:
            os.remove(_p)
        except Exception as _e:
            _bad.append((_fn, '%s: %s' % (type(_e).__name__, str(_e))))
    return _bad

_bad = _sweep()
_rounds = 0
while _bad and _rounds < 2:
    _rounds = _rounds + 1
    try:
        time.sleep(1.0)
    except Exception:
        pass
    _bad = _sweep()

# 3) read the directory back -- never report success from intent
_deleted = []
_remaining = []
for _fn in _names:
    if os.path.exists(os.path.join(_run_dir, _fn)):
        _remaining.append(_fn)
    else:
        _deleted.append(_fn)
result = {'cleaned': _deleted, 'remaining': _remaining,
          'remaining_n': len(_remaining),
          'skipped': [{'file': _f, 'error': _e} for _f, _e in _bad],
          'closed_odbs': _closed, 'rounds': _rounds}
# authoritative copy on disk (the harness clips tool results at 4096 B)
_fh = open(_run_dir + '/cleanup_report.json', 'w')
try:
    _fh.write(json.dumps(result, sort_keys=True))
finally:
    _fh.close()
"""

CODE["submit"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
job = mdb.Job(name='@@JOB@@', model='@@MODEL@@', type=ANALYSIS,
              description='@@JOB_DESC@@',
              memory=@@JOB_MEM_MB@@, memoryUnits=MEGA_BYTES,
              numCpus=@@JOB_NUM_CPUS@@, numDomains=@@JOB_NUM_DOMAINS@@)
_quiet(lambda: job.writeInput(consistencyChecking=OFF))
_quiet(lambda: job.submit(consistencyChecking=False))
import os
result = {'submitted': True,
          'job_status_attr': str(job.status),
          'lck_exists': os.path.exists('@@JOB@@.lck'),
          'sta_exists': os.path.exists('@@JOB@@.sta')}
"""

# Reproducibility fingerprint (knife 3.5): record where the version came from
# instead of assuming it.  Probed both contexts (runs/2026-10-26_knife35/
# env_probe_batch.json + env_probe_cae.json, Abaqus 2020):
#   session.getVersion / session.version -> AttributeError in BOTH contexts
#   abaqus.version                       -> '2020' in the kernel only
#   ABA_HOME / sys.executable            -> carry the year everywhere
# so the chain tries the authoritative identifier first and always records
# which one answered.
CODE["env_fingerprint"] = """\
import json
import os
import platform
import sys
_ver = None
_src = ''
try:
    _ver = str(session.getVersion())
    _src = 'session.getVersion'
except Exception:
    _ver = None
if not _ver:
    try:
        import abaqus
        _ver = str(abaqus.version)
        _src = 'abaqus.version'
    except Exception:
        _ver = None
if not _ver:
    try:
        _ver = str(session.version)
        _src = 'session.version'
    except Exception:
        _ver = None
if not _ver:
    _parts = os.environ.get('ABA_HOME', '').replace('\\\\', '/').split('/')
    for _p in _parts:
        if _p.isdigit() and len(_p) == 4:
            _ver = _p
            _src = 'env.ABA_HOME'
if not _ver:
    try:
        _parts = sys.executable.replace('\\\\', '/').split('/')
        for _p in _parts:
            if _p.isdigit() and len(_p) == 4:
                _ver = _p
                _src = 'sys.executable'
    except Exception:
        _ver = None
if not _ver:
    _cmd = os.environ.get('ABA_COMMAND_FULL') or os.environ.get('ABA_COMMAND') or ''
    if _cmd:
        _ver = os.path.basename(_cmd)
        _src = 'env.ABA_COMMAND'
result = {'abaqus': {'value': _ver, 'source': _src or 'unknown'},
          'kernel_python': platform.python_version(),
          'platform': platform.platform(),
          'cpus_env': os.environ.get('NUMBER_OF_PROCESSORS'),
          'aba_home': os.environ.get('ABA_HOME'),
          'aba_command': os.environ.get('ABA_COMMAND_FULL') or os.environ.get('ABA_COMMAND')}
_fh = open('@@RUN_DIR@@/env.json', 'w')
try:
    _fh.write(json.dumps(result, sort_keys=True))
finally:
    _fh.close()
"""

# L1 (physically sound): reaction resultant on the FIXED face must cancel the
# applied load.  The loaded face has free nodes, so its RF is ~0 -- reading the
# wrong face would "pass" trivially.  Raw numbers only; the criteria live in
# agent (testable without CAE).
CODE["l1_check"] = """\
from odbAccess import openOdb
import json
import math
_has_rf = False
_sum = None
_n = 0
_fallback = False
_maxu = None
_maxu1 = None
_minu3 = None
odb = _quiet(lambda: openOdb(path='@@RUN_DIR@@/@@JOB@@.odb', readOnly=True))
try:
    frame = odb.steps['Step-1'].frames[-1]
    _fo = frame.fieldOutputs.keys()
    if 'RF' in _fo:
        _has_rf = True
        _rf = frame.fieldOutputs['RF']
        try:
            _vals = _rf.getSubset(region=odb.rootAssembly.nodeSets['@@L1_SET@@']).values
        except Exception:
            _vals = _rf.values
            _fallback = True
        for _v in _vals:
            _d = _v.data
            try:
                _x = float(_d[@@L1_IDX@@])
            except Exception:
                _x = float(_d)
            _sum = _x if _sum is None else _sum + _x
            _n = _n + 1
    if 'U' in _fo:
        for _v in frame.fieldOutputs['U'].values:
            _d = _v.data
            _u1 = float(_d[0])
            _u3 = float(_d[2])
            _m = math.sqrt(_u1 * _u1 + float(_d[1]) * float(_d[1]) + _u3 * _u3)
            if _maxu is None or _m > _maxu:
                _maxu = _m
            if _maxu1 is None or _u1 > _maxu1:
                _maxu1 = _u1
            if _minu3 is None or _u3 < _minu3:
                _minu3 = _u3
finally:
    _quiet(odb.close)
result = {'has_rf': _has_rf, 'set': '@@L1_SET@@', 'component_idx': @@L1_IDX@@,
          'rf_sum': _sum, 'rf_nodes': _n, 'rf_fallback': _fallback,
          'max_U_mag': _maxu, 'max_U1': _maxu1, 'min_U3': _minu3}
_fh = open('@@RUN_DIR@@/physics_check.json', 'w')
try:
    _fh.write(json.dumps(result, sort_keys=True))
finally:
    _fh.close()
"""

CODE["extract"] = """\
from odbAccess import openOdb
from abaqusConstants import MISES
odb = _quiet(lambda: openOdb(path='@@RUN_DIR@@/@@JOB@@.odb',
                             readOnly=True))
frame = odb.steps['Step-1'].frames[-1]
mises = frame.fieldOutputs['S'].getScalarField(invariant=MISES)
max_mises = None
max_node = None
for value in mises.values:
    d = float(value.data)
    if max_mises is None or d > max_mises:
        max_mises = d
        max_node = value.nodeLabel
umax = None
for value in frame.fieldOutputs['U'].values:
    mag = float(value.magnitude)
    if umax is None or mag > umax:
        umax = mag
odb.close()
result = {'max_mises_Pa': max_mises, 'max_mises_node': max_node, 'max_U_m': umax,
          'odb': '@@RUN_DIR@@/@@JOB@@.odb'}
# authoritative copy on disk (the harness summarizes/clips the tool result)
import json as _json
_fh = open('@@RUN_DIR@@/result_raw.json', 'w')
try:
    _fh.write(_json.dumps(result, sort_keys=True))
finally:
    _fh.close()
"""


# --------------------------------------------------------------------------
# knife 3: the plate_hole_hex package (quarter symmetry, all-hex, mm/MPa)
# Only the chunks that genuinely differ from the cube are overridden; setup /
# mesh_readback / cleanup_job resolve through the package fallback.
# Geometry and mesh steps mirror the verified scripts/build_plate_hole_hex.py.
# --------------------------------------------------------------------------
# The shared material chunk carries the cube's SI constants (E = 210e9 Pa) and
# would silently shrink every displacement by 1e6 in the mm/MPa system, so the
# plate overrides it with E in MPa and density in t/mm^3 (S8 regression).
CODE["plate_hole_hex.material"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
_MAT = '@@MATNAME@@'
_SEC = 'Sec' + _MAT
# --- reconcile (knife 6) ---------------------------------------------------
# Abaqus 2020 does NOT raise when a name already exists: Material / Section /
# part Set are silently REPLACED (measured, runs/2026-10-26_knife6/
# DUP_PROBE_FINDING.md).  Re-creating those three is therefore idempotent.
# SectionAssignment is the exception -- it is a sequence, so a second call
# APPENDS and there is no safe way to delete one (it kills the CAE process),
# which means it must be created at most once and a model carrying more than
# one is a state this chunk could never have produced.
_n_assign = len(part.sectionAssignments)
_keep = (_n_assign == 1 and part.sectionAssignments[0].sectionName == _SEC)
if _n_assign > 1 or (_n_assign == 1 and not _keep):
    result = {'reconcile': 'rebuild_required', 'section_assigned': False,
              'n_section_assignments': _n_assign,
              'why': 'part carries %d section assignment(s), first=%r, expected 0 or 1 '
                     'on %r' % (_n_assign,
                                str(part.sectionAssignments[0].sectionName)
                                if _n_assign else None, _SEC)}
else:
    mat = m.Material(name=_MAT)
    mat.Elastic(table=((@@E_MPA@@, @@NU@@),))
    mat.Density(table=((@@RHO_MM@@,),))
    m.HomogeneousSolidSection(name=_SEC, material=_MAT, thickness=None)
    all_cells = part.Set(cells=part.cells, name='AllCells')
    if not _keep:
        part.SectionAssignment(region=all_cells, sectionName=_SEC, offset=0.0,
                               offsetType=MIDDLE_SURFACE, thicknessAssignment=FROM_SECTION)
    result = {'reconcile': 'reused' if _keep else 'created',
              'skipped': _keep, 'section_assigned': True,
              'n_section_assignments': len(part.sectionAssignments),
              'sections': list(m.sections.keys()),
              'E_MPa': @@E_MPA@@, 'rho_t_mm3': @@RHO_MM@@,
              'materials': list(m.materials.keys())}
"""

CODE["plate_hole_hex.part"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
_HL = @@HL@@
_HW = @@HW@@
_R = @@R_HOLE@@
_T = @@THICK@@
sk = m.ConstrainedSketch(name='__plate_profile__', sheetSize=4.0 * max(_HL, _HW))
sk.Line(point1=(_R, 0.0), point2=(_HL, 0.0))
sk.Line(point1=(_HL, 0.0), point2=(_HL, _HW))
sk.Line(point1=(_HL, _HW), point2=(0.0, _HW))
sk.Line(point1=(0.0, _HW), point2=(0.0, _R))
sk.ArcByCenterEnds(center=(0.0, 0.0), point1=(0.0, _R), point2=(_R, 0.0),
                   direction=CLOCKWISE)
part = m.Part(name='@@PART@@', dimensionality=THREE_D, type=DEFORMABLE_BODY)
part.BaseSolidExtrude(sketch=sk, depth=_T)
del m.sketches['__plate_profile__']
result = {'cells': len(part.cells), 'faces': len(part.faces),
          'vertices': len(part.vertices), 'edges': len(part.edges)}
"""

# --------------------------------------------------------------------------
# Knife 14: the CAD pre-stage's STEP, imported instead of re-sketched
# --------------------------------------------------------------------------
# Why a second geometry source at all: the plate above is built from four lines
# and an arc, which reproduces the calibration board exactly -- and reproduces
# nothing else.  A part that came out of SolidWorks has no sketch to replay, so
# the run imports the file the CAD stage gated and meshes THAT.
#
# The import is not trusted either.  The CAD stage already proved the solid was
# one body of the right volume (P1: bodies==1, volume relative difference
# 2.7e-12), and this chunk proves the same two things arrived in Abaqus: three
# independent readers (SolidWorks, the STEP file, Abaqus) have to agree before a
# single element exists.  Measured on the verified plate (P0-b): cells=1,
# faces=7, vertices=10, edges=15, volume 149214.601934808 mm3 against the
# analytic 149214.601836603 -- 6.6e-10 relative.
#
# API traps, both hit for real on 2026-11-05 and both fatal if guessed:
#   * PartFromGeometryFile's `geometryFile` is the object `mdb.openStep()`
#     returns, NOT the path.  A string raises TypeError with a GBK-encoded
#     message, which the bridge then turns into UnicodeDecodeError -- i.e. the
#     real cause never reaches the log.
#   * `part.getVolume()` does not exist in this version; the volume and the
#     bounding box both come from `queryGeometry(printResults=False)`, whose
#     `boundingBox` is ((xmin,ymin,zmin),(xmax,ymax,zmax)) -- nested, not flat.
CODE["plate_hole_hex.import_step"] = """\
import os
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
_p = '@@STEP_FILE@@'
if not os.path.isfile(_p):
    raise RuntimeError('STEP file is gone: ' + _p)
_f = _quiet(lambda: mdb.openStep(_p))
part = m.PartFromGeometryFile(name='@@PART@@', geometryFile=_f,
                              dimensionality=THREE_D, type=DEFORMABLE_BODY,
                              combine=True)
_g = part.queryGeometry(printResults=False)
try:
    _bb = _g['boundingBox']
    _lo, _hi = _bb[0], _bb[1]
except Exception:
    raise RuntimeError('queryGeometry returned no boundingBox: %r' % (_g,))
_ncell = len(part.cells)
if _ncell != 1:
    raise RuntimeError('imported solid is not ONE cell: cells=%d '
                       '(the CAD stage must hand over one merged solid)' % _ncell)
_vol = float(_g['volume'])
_want = @@VOL_MM3@@
_rel = abs(_vol - _want) / _want
if _rel > 1.0e-3:
    raise RuntimeError('imported volume %.6f mm3 is %.4f%% off the analytic %.6f'
                       % (_vol, 100.0 * _rel, _want))
_dev = max(abs(_lo[0]), abs(_lo[1]), abs(_lo[2]),
           abs(_hi[0] - @@HL@@), abs(_hi[1] - @@HW@@), abs(_hi[2] - @@THICK@@))
if _dev > 1.0e-2:
    raise RuntimeError('imported bounding box is %.4f mm off (0,0,0)-(%g,%g,%g): '
                       'got %r / %r' % (_dev, @@HL@@, @@HW@@, @@THICK@@, _lo, _hi))
result = {'cells': _ncell, 'faces': len(part.faces),
          'vertices': len(part.vertices), 'edges': len(part.edges),
          'volume_mm3': _vol, 'volume_rel': _rel, 'bbox_dev_mm': _dev,
          'source': 'step_import'}
"""

CODE["plate_hole_hex.assembly"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
assy = m.rootAssembly
assy.DatumCsysByDefault(CARTESIAN)
inst = assy.Instance(name='@@INSTANCE@@', part=part, dependent=ON)
_rmid = @@RMID@@
_HL = @@HL@@
_HW = @@HW@@
_T = @@THICK@@
_R = @@R_HOLE@@
def _pick1(geom, pt):
    # findAt() with a single point hands back a bare Face/Vertex when it
    # matches exactly one entity, and Assembly.Set() only accepts a real
    # sequence -- so re-slice the parent array to get a 1-element GeomSequence
    # instead of wrapping the bare entity in a tuple (which CAE rejects).
    got = geom.findAt((pt,))
    try:
        len(got)
        return got
    except TypeError:
        i = got.index
        return geom[i:i + 1]
f_symx = _pick1(inst.faces, (0.0, (_R + _HW) / 2.0, _T / 2.0))
f_symy = _pick1(inst.faces, ((_R + _HL) / 2.0, 0.0, _T / 2.0))
f_end = _pick1(inst.faces, (_HL, _HW / 2.0, _T / 2.0))
f_hole = _pick1(inst.faces, (_rmid, _rmid, _T / 2.0))
v_far = _pick1(inst.vertices, (_HL, _HW, 0.0))
assy.Set(name='SYM_X', faces=f_symx)
assy.Set(name='SYM_Y', faces=f_symy)
assy.Set(name='END', faces=f_end)
assy.Set(name='HOLE', faces=f_hole)
assy.Surface(name='END_SURF', side1Faces=f_end)
assy.Set(name='PT_ZFIX', vertices=v_far)
result = {'symx_faces': len(f_symx), 'symy_faces': len(f_symy),
          'end_faces': len(f_end), 'hole_faces': len(f_hole),
          'pt_zfix_verts': len(v_far),
          'surfaces': list(assy.surfaces.keys())}
"""

CODE["plate_hole_hex.bc"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
assy = m.rootAssembly
# --- reconcile (knife 6) ---------------------------------------------------
# Same rule as the cube package: a same-named StaticStep is silently replaced
# and the replacement drops the loads created inside it, so the load and the
# three BCs are removed first (verified safe) and anything left over is
# reported rather than overwritten.
for _n in ('Load-Tension',):
    if _n in m.loads.keys():
        del m.loads[_n]
for _n in ('BC-SymX', 'BC-SymY', 'BC-Z'):
    if _n in m.boundaryConditions.keys():
        del m.boundaryConditions[_n]
_leftover = sorted(m.loads.keys()) + sorted(m.boundaryConditions.keys())
_foreign_steps = [s for s in m.steps.keys() if s not in ('Initial', 'Step-1')]
if _leftover or _foreign_steps:
    result = {'reconcile': 'rebuild_required',
              'why': 'model still carries foreign load/BC/steps: %s / %s'
                     % (_leftover, _foreign_steps),
              'steps': list(m.steps.keys())}
else:
    m.StaticStep(name='Step-1', previous='Initial', nlgeom=OFF,
                 description='Static tension of a @@MAT_LC@@ plate with a central hole')
    m.DisplacementBC(name='BC-SymX', createStepName='Initial',
                     region=assy.sets['SYM_X'], u1=0.0)
    m.DisplacementBC(name='BC-SymY', createStepName='Initial',
                     region=assy.sets['SYM_Y'], u2=0.0)
    m.DisplacementBC(name='BC-Z', createStepName='Initial',
                     region=assy.sets['PT_ZFIX'], u3=0.0)
    m.Pressure(name='Load-Tension', createStepName='Step-1',
               region=assy.surfaces['END_SURF'], magnitude=-@@SIGMA@@)
    result = {'reconcile': 'rebuilt',
              'steps': list(m.steps.keys()), 'bcs': list(m.boundaryConditions.keys()),
              'loads': list(m.loads.keys())}
"""

CODE["plate_hole_hex.mesh"] = """\
from abaqus import *
from abaqusConstants import *
import mesh
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
part.setMeshControls(regions=part.cells, elemShape=@@SHAPE@@, technique=@@TECH@@,
                     algorithm=@@ALGO@@)
elem_type = mesh.ElemType(elemCode=@@ELEM@@, elemLibrary=STANDARD)
part.setElementType(regions=(part.cells,), elemTypes=(elem_type,))
part.seedPart(size=@@SEED@@, deviationFactor=0.1, minSizeFactor=0.1)
def _pick_edges(geom, pts):
    # same bare-entity caveat as the assembly chunk: seedEdgeBySize() wants a
    # real sequence, so re-slice the parent array when findAt() gives one only
    got = geom.findAt(*[(p,) for p in pts])
    try:
        len(got)
        return got
    except TypeError:
        i = got.index
        return geom[i:i + 1]
arc = _pick_edges(part.edges, ((@@RMID@@, @@RMID@@, 0.0),
                               (@@RMID@@, @@RMID@@, @@THICK@@)))
_n_arc = len(arc)
if _n_arc < 1:
    raise RuntimeError('hole-arc edge pick failed: 0 edges')
part.seedEdgeBySize(edges=arc, size=@@SEED_ARC@@, deviationFactor=0.1,
                    constraint=FINER)
_quiet(part.generateMesh)
result = {'elements': len(part.elements), 'nodes': len(part.nodes),
          'elem_type': '@@ELEM@@', 'arc_edges_seeded': _n_arc}
"""

CODE["plate_hole_hex.extract"] = """\
from odbAccess import openOdb
from abaqusConstants import MISES, ELEMENT_NODAL
odb = _quiet(lambda: openOdb(path='@@RUN_DIR@@/@@JOB@@.odb', readOnly=True))
frame = odb.steps['Step-1'].frames[-1]
_S = frame.fieldOutputs['S']
# KT definition copied from the verified reference extractor
# (the reference extractor that produced KT_gross = 3.0110533):
#   KT_gross = max over nodes of the ELEMENT-NODAL-AVERAGED S11 / sigma_gross.
# Integration-point peaks are recorded for diagnostics only -- on this mesh
# they under-read the hole edge (2.809 vs 3.011), so they must not gate.
_s11 = _S.getScalarField(componentLabel='S11')
_ip_s11 = None
for _v in _s11.values:
    _d = float(_v.data)
    if _ip_s11 is None or _d > _ip_s11:
        _ip_s11 = _d
_ip_mises = None
for _v in _S.getScalarField(invariant=MISES).values:
    _d = float(_v.data)
    if _ip_mises is None or _d > _ip_mises:
        _ip_mises = _d
_acc = {}
_cnt = {}
for _v in _s11.getSubset(position=ELEMENT_NODAL).values:
    _L = _v.nodeLabel
    _acc[_L] = _acc.get(_L, 0.0) + float(_v.data)
    _cnt[_L] = _cnt.get(_L, 0) + 1
_sig_max = None
_sig_node = None
for _L in _acc.keys():
    _a = _acc[_L] / float(_cnt[_L])
    if _sig_max is None or _a > _sig_max:
        _sig_max = _a
        _sig_node = _L
_u3_min = None
_u3_node = None
_u_max = 0.0
for _v in frame.fieldOutputs['U'].values:
    _u = float(_v.data[2])
    if _u3_min is None or _u < _u3_min:
        _u3_min = _u
        _u3_node = _v.nodeLabel
    _mag = float(_v.magnitude)
    if _mag > _u_max:
        _u_max = _mag
odb.close()
# far-field gross stress = the pressure applied on END_SURF (MPa); the net
# section scales by the ligament ratio (W - D) / W
_SIG = @@SIGMA@@
_W = @@PLATE_W@@
_D = @@HOLE_D@@
_kt_gross = None if _sig_max is None else _sig_max / _SIG
_kt_net = None if _kt_gross is None else _kt_gross * (_W - _D) / _W
result = {'KT_gross': _kt_gross, 'KT_net': _kt_net,
          's11_nodal_avg_max_MPa': _sig_max, 's11_nodal_avg_max_node': _sig_node,
          'ip_s11_max_MPa': _ip_s11, 'ip_mises_max_MPa': _ip_mises,
          'U3_MIN_mm': _u3_min, 'U3_MIN_node': _u3_node, 'max_U_mm': _u_max,
          'sigma_gross_MPa': _SIG, 'odb': '@@RUN_DIR@@/@@JOB@@.odb'}
# authoritative copy on disk (the harness summarizes/clips the tool result)
import json as _json
_fh = open('@@RUN_DIR@@/result_raw.json', 'w')
try:
    _fh.write(_json.dumps(result, sort_keys=True))
finally:
    _fh.close()
"""

# --------------------------------------------------------------------------
# shell_s4r -- the thin-wall cylinder package (knife 17, mm / MPa / N)
# --------------------------------------------------------------------------
# Six overrides, matching plate_hole_hex's granularity; setup / mesh_readback /
# cleanup_job / submit / l1_check resolve through the package fallback.
#
# Every sequence below was RUN on this machine before it was written here
# (runs/2026-11-09_knife17/_probe_s4r.py, 17/17).  Three of them contradict what
# the SDK docstrings suggest, and each contradiction is noted where it bites:
#
#   * the part is BaseShellExtrude of a CIRCLE, not a revolve -- both build
#     (probe P1/P1B), but extrude gives exactly 1 face / 2 edges and its area is
#     bit-for-bit 2*pi*R_mid*H, which is what the volume cross-check needs;
#   * STRUCTURED is REFUSED on a cylinder face ("the subregion cannot be
#     mapped"); SWEEP is accepted;
#   * the section is HomogeneousShellSection (there is no ShellHomogeneousSection).
CODE["shell_s4r.material"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
_MAT = '@@MATNAME@@'
_SEC = 'Sec' + _MAT
# --- reconcile (knife 6) ---------------------------------------------------
# Name-keyed creates (Material / Section / Set) silently REPLACE and are safe to
# repeat; SectionAssignment is a sequence and APPENDS, so it is created at most
# once and anything else is reported instead of patched.
_n_assign = len(part.sectionAssignments)
_keep = (_n_assign == 1 and part.sectionAssignments[0].sectionName == _SEC)
if _n_assign > 1 or (_n_assign == 1 and not _keep):
    result = {'reconcile': 'rebuild_required', 'section_assigned': False,
              'n_section_assignments': _n_assign,
              'why': 'part carries %d section assignment(s), first=%r, expected 0 or '
                     '1 on %r' % (_n_assign,
                                  str(part.sectionAssignments[0].sectionName)
                                  if _n_assign else None, _SEC)}
else:
    mat = m.Material(name=_MAT)
    # MPa, not Pa: the whole package thinks in mm / N / MPa.  Inheriting the
    # cube's SI material would shrink every displacement by 1e6 and still solve.
    mat.Elastic(table=((@@E_MPA@@, @@NU@@),))
    # t/mm^3 for the same system (7850 kg/m^3 -> 7.85e-9).  Static analysis does
    # not read it, but a package whose density is off by 1e12 cannot be extended
    # to modal or explicit work without a silent 1e6 error in the frequencies.
    mat.Density(table=((@@RHO_MM@@,),))
    # The section IS the thickness: a shell part has no cells to measure, so
    # this number is the only place @@WALL@@ mm exists in the model.
    m.HomogeneousShellSection(name=_SEC, material=_MAT, thickness=@@WALL@@)
    all_faces = part.Set(faces=part.faces, name='AllFaces')
    if not _keep:
        part.SectionAssignment(region=all_faces, sectionName=_SEC, offset=0.0,
                               offsetType=MIDDLE_SURFACE,
                               thicknessAssignment=FROM_SECTION)
    result = {'reconcile': 'reused' if _keep else 'created',
              'skipped': _keep, 'section_assigned': True,
              'n_section_assignments': len(part.sectionAssignments),
              'sections': list(m.sections.keys()),
              'materials': list(m.materials.keys()),
              'shell_thickness_mm': @@WALL@@}
"""

CODE["shell_s4r.part"] = """\
from abaqus import *
from abaqusConstants import *
import math
m = mdb.models['@@MODEL@@']
_R = @@R_MID@@
_H = @@H@@
_T = @@WALL@@
_SK = '__shell_circle__'
# Re-entry: the sketch is deleted at the end of this chunk, so it only exists if
# a previous pass died between the two lines below.  Clear it rather than let
# ConstrainedSketch(name=...) decide what a duplicate means.
try:
    if _SK in m.sketches.keys():
        del m.sketches[_SK]
except Exception:
    pass
sk = m.ConstrainedSketch(name=_SK, sheetSize=@@SHEET@@)
sk.setPrimaryObject(option=STANDALONE)
sk.CircleByCenterPerimeter(center=(0.0, 0.0), point1=(_R, 0.0))
part = m.Part(name='@@PART@@', dimensionality=THREE_D, type=DEFORMABLE_BODY)
# Extrude, not revolve: measured on this install, the extruded circle gives
# exactly 1 face / 2 edges and area == 2*pi*R_mid*H to the last bit.
part.BaseShellExtrude(sketch=sk, depth=_H)
_sk_kept = False
try:
    del m.sketches[_SK]
except Exception:
    _sk_kept = True
# --- the cross-check that ties the two geometries together -----------------
# area * t is the volume of the wall the shell stands for, and it must equal the
# volume of the SOLID the CAD stage produced.  Without this the imported part and
# the derived mid-surface could each be wrong in a way that leaves both self
# consistent.  It is an identity, not an approximation:
#     2*pi*R_mid*t*H == pi*(R^2 - r^2)*H      (the t^2/4 term cancels exactly)
_area = float(part.getArea(part.faces))
_vol_shell = _area * _T
_vol_expect = @@VOL_MM3@@
_vol_rel = abs(_vol_shell - _vol_expect) / _vol_expect if _vol_expect else None
result = {'cells': len(part.cells), 'faces': len(part.faces),
          'edges': len(part.edges), 'vertices': len(part.vertices),
          'area_mm2': _area, 'area_expect': 2.0 * math.pi * _R * _H,
          'volume_from_shell_mm3': _vol_shell, 'volume_mm3': _vol_expect,
          'volume_rel': _vol_rel, 'sketch_kept': _sk_kept,
          'source': 'derived_mid_surface'}
if _vol_rel is None or _vol_rel > 1.0e-6:
    raise RuntimeError('shell mid-surface does not match the solid volume: '
                       'area*t=%.6f expected %.6f (rel %.3e)'
                       % (_vol_shell, _vol_expect, _vol_rel or -1.0))
"""

CODE["shell_s4r.assembly"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
assy = m.rootAssembly
assy.DatumCsysByDefault(CARTESIAN)
inst = assy.Instance(name='@@INSTANCE@@', part=part, dependent=ON)
_R = @@R_MID@@
_H = @@H@@
# EDGES, not node rings.  A node set can only be built after generateMesh, and
# this station runs before N4b -- the probe could pick nodes because it meshed
# first (P2 before P3), and copying that order into production cost one red run:
# "node rings not found: bottom=0 top=0".  The two rings exist as edges the
# moment the part does, so that is what is picked here; the node sets are made
# in the bc chunk, which runs after the mesh.
def _pick1(geom, pt):
    # findAt on one point returns a bare Edge; Assembly.Set wants a sequence.
    got = geom.findAt((pt, ))
    try:
        len(got)
        return got
    except TypeError:
        return geom[got.index:got.index + 1]
_top = _pick1(inst.edges, (_R, 0.0, _H))
_bot = _pick1(inst.edges, (_R, 0.0, 0.0))
assy.Set(name='TOP_EDGE', edges=_top)
assy.Set(name='BOT_EDGE', edges=_bot)
_len_top = float(assy.sets['TOP_EDGE'].edges[0].getSize())
_len_bot = float(assy.sets['BOT_EDGE'].edges[0].getSize())
result = {'top_edges': len(_top), 'bot_edges': len(_bot),
          'top_edge_len': round(_len_top, 6), 'bot_edge_len': round(_len_bot, 6),
          'edge_len_expect': round(6.283185307179586 * _R, 6),
          'inst_edges': len(inst.edges), 'inst_faces': len(inst.faces),
          'inst_nodes_premesh': len(inst.nodes),
          'sets': sorted(assy.sets.keys())}
"""

CODE["shell_s4r.mesh"] = """\
from abaqus import *
from abaqusConstants import *
import mesh
import os
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
_faces = part.faces

def _err(_e):
    try:
        return str(_e).decode('gbk', 'replace')[:160]
    except Exception:
        return repr(_e)[:160]

# QUAD, whatever the recipe says: setMeshControls(elemShape=...) takes
# TRI/QUAD/HEX/WEDGE/TET, and @@SHAPE@@ is SHELL -- the element family, not a
# face shape.  Passing it through would be rejected with a message about an
# invalid enum, three stations away from the policy line that caused it.
_tried = []
_tech_errors = []
_tech_used = None
for _tech in (@@TECH@@, SWEEP, FREE):
    _nm = str(_tech)
    if _nm in _tried:
        continue
    _tried.append(_nm)
    try:
        part.setMeshControls(regions=_faces, elemShape=QUAD, technique=_tech)
        _tech_used = _nm
        break
    except Exception as _e:
        _tech_errors.append(_nm + ': ' + _err(_e))
if _tech_used is None:
    raise RuntimeError('no mesh technique accepted: %s' % '; '.join(_tech_errors))
_et = mesh.ElemType(elemCode=@@ELEM@@, elemLibrary=STANDARD)
part.setElementType(regions=(_faces, ), elemTypes=(_et, ))
part.seedPart(size=@@SEED@@, deviationFactor=0.1, minSizeFactor=0.1)
# The mesher reports per-element complaints straight to fd 1, in C++, which the
# Python-level _quiet cannot intercept -- on a 90k-element shell that is
# megabytes of text through a single reply, and what the client sees is
# "socket closed" 1.5 s later.  So the descriptor itself is swapped for this call.
_nul = os.open(os.devnull, os.O_WRONLY)
_cap = os.dup(1)
try:
    os.dup2(_nul, 1)
    part.generateMesh()
finally:
    os.dup2(_cap, 1)
    os.close(_cap)
    os.close(_nul)
result = {'elements': len(part.elements), 'nodes': len(part.nodes),
          'elem_type': '@@ELEM@@', 'technique': _tech_used,
          'techniques_tried': _tried, 'tech_errors': _tech_errors}
"""

CODE["shell_s4r.bc"] = """\
from abaqus import *
from abaqusConstants import *
m = mdb.models['@@MODEL@@']
assy = m.rootAssembly
# --- reconcile (knife 6) ---------------------------------------------------
# Same rule as every other package: a same-named StaticStep is silently replaced
# and the replacement takes the loads created inside it with it, so this chunk
# removes its own load and BCs first and reports anything left over instead of
# overwriting it.
for _n in ('Load-TopForce',):
    if _n in m.loads.keys():
        del m.loads[_n]
for _n in ('BC-BotZ', 'BC-PinXY'):
    if _n in m.boundaryConditions.keys():
        del m.boundaryConditions[_n]
_leftover = sorted(m.loads.keys()) + sorted(m.boundaryConditions.keys())
_foreign_steps = [s for s in m.steps.keys() if s not in ('Initial', 'Step-1')]
if _leftover or _foreign_steps:
    result = {'reconcile': 'rebuild_required',
              'why': 'model still carries foreign load/BC/steps: %s / %s'
                     % (_leftover, _foreign_steps),
              'steps': list(m.steps.keys())}
else:
    _R = @@R_MID@@
    _H = @@H@@
    _E = @@Z_EPS@@
    _inst = assy.instances['@@INSTANCE@@']
    # ---- refresh, then count ---------------------------------------------
    # A dependent instance does NOT pick up a mesh generated after it was
    # created: measured on this install (probe premesh_inst3, seed 20, 3925
    # S4R) -- right after generateMesh the instance reports 0 nodes and 0
    # elements, and after Assembly.regenerate() it reports 4082 and 3925.  The
    # part is fine the whole time; only the instance's view of it is stale.
    # Both numbers are read back so the evidence survives in result_raw.json.
    _nodes_before_regen = len(_inst.nodes)
    assy.regenerate()
    _inst = assy.instances['@@INSTANCE@@']
    _nodes_after_regen = len(_inst.nodes)
    if _nodes_after_regen == 0:
        raise RuntimeError('instance still has no nodes after regenerate: '
                           'part has %d nodes, before=%d after=%d'
                           % (len(m.parts['@@PART@@'].nodes),
                              _nodes_before_regen, _nodes_after_regen))
    # ---- node rings, and only here ---------------------------------------
    # A node set cannot be created before the part has a mesh.  The assembly
    # station runs before N4b, so it picks EDGES; by the time this chunk runs the
    # mesh exists, and the two rings are where z is exactly 0 or exactly H.  A
    # 1e-3 mm window is a signature for "on the ring", not a tolerance -- nodes
    # are placed on those planes.
    _nb = _inst.nodes.getByBoundingBox(-_R - 1.0, -_R - 1.0, -_E,
                                       _R + 1.0, _R + 1.0, _E)
    _nt = _inst.nodes.getByBoundingBox(-_R - 1.0, -_R - 1.0, _H - _E,
                                       _R + 1.0, _R + 1.0, _H + _E)
    if len(_nb) == 0 or len(_nt) == 0:
        raise RuntimeError('node rings not found after meshing: bottom=%d top=%d '
                           'at R_mid=%r H=%r (has the mesh been generated?)'
                           % (len(_nb), len(_nt), _R, _H))
    # Assembly-level sets, deliberately: a part-level set lands in the *Part block
    # of the .inp, while *Boundary is written in the assembly block with a bare
    # name -- Abaqus then reads it as an assembly set, finds nothing, and stops
    # with 12 fatals.  CAE accepts a part set as a BC region and the .inp still
    # will not run (knife 16, measured).  The model is not the input file.
    assy.Set(name='@@L1_SET@@', nodes=_nb)
    assy.Set(name='TOP_NODES', nodes=_nt)
    # One node pinned in the two lateral directions: the bottom ring is free to
    # move radially (a clamped bottom would not be the 1D solution), but without
    # this the model floats in x/y and the solve dies on a singular matrix.
    _best = None
    for _n in _nb:
        _c = _n.coordinates
        _d = (_c[0] - _R) ** 2 + _c[1] ** 2
        if _best is None or _d < _best[0]:
            _best = (_d, _n.label)
    assy.Set(name='PIN', nodes=_inst.nodes.sequenceFromLabels((_best[1], )))
    _n_top = len(assy.sets['TOP_NODES'].nodes)
    if _n_top < 2:
        raise RuntimeError('top ring has %d nodes, cannot share the load' % _n_top)
    _force = @@FORCE_N@@
    _per_node = -_force / float(_n_top)
    _rings = len(set([round(float(_n.coordinates[2]), 6) for _n in _nb]))
    m.StaticStep(name='Step-1', previous='Initial', nlgeom=OFF,
                 description='Axial compression of a @@MAT_LC@@ tube, S4R shell on the mid-surface')
    m.DisplacementBC(name='BC-BotZ', createStepName='Initial',
                     region=assy.sets['@@L1_SET@@'], u3=0.0)
    m.DisplacementBC(name='BC-PinXY', createStepName='Initial',
                     region=assy.sets['PIN'], u1=0.0, u2=0.0, u3=UNSET)
    # The axial load as equal nodal forces on the top ring.
    #
    # ShellEdgeLoad is the obvious command and it is unusable on this install:
    # every documented and positional form fails with "required arguments not
    # all specified; should provide 10, obtained 0" (probe 3/4, six region
    # flavours tried, all identical).
    #
    # What is used instead is not an approximation.  For a uniform line load on
    # a 2-node linear edge the CONSISTENT nodal vector is half the tributary
    # load at each end, and with equal spacing every node owns exactly one
    # segment, so equal nodal forces ARE the consistent load vector.
    #
    # Do not expect sumRF3 to reproduce p*A to 1e-8, though -- knife 17 spent a
    # seed change finding out why, and the cause is the .inp text, not the
    # arithmetic.  Abaqus writes cf3 with 6 significant digits, so what the
    # solver integrates is round6(p*A/n), and the printed number is up to 5e-6
    # relative away from the computed one.  seed 20 (157 nodes) writes
    # 49.900297324 as '49.9003' -> rel 5.4e-8, which looks like round-off and is
    # not; seed 5 (627 nodes) writes 12.494970781 as '12.495' -> rel 2.3e-6,
    # which broke the old 1e-6 L1 on identical physics.  Proof it is the text:
    # 627*12.495 = 7834.365 and the measured RF3_SUM was 7834.364992 (1e-9
    # apart), while p*A is 7834.346680.  Hence the L1 rel_tol of 1e-5 in
    # workflow_policy.json, sized to the format rather than to one lucky seed.
    m.ConcentratedForce(name='Load-TopForce', createStepName='Step-1',
                        region=assy.sets['TOP_NODES'], cf3=_per_node,
                        distributionType=UNIFORM)
    result = {'reconcile': 'rebuilt',
              'steps': list(m.steps.keys()),
              'bcs': list(m.boundaryConditions.keys()),
              'loads': list(m.loads.keys()),
              'bot_nodes': len(_nb), 'top_nodes': _n_top, 'pin': _best[1],
              'bot_node_rings': _rings,
              'inst_nodes_before_regen': _nodes_before_regen,
              'inst_nodes_after_regen': _nodes_after_regen,
              'force_total_n': _force,
              'force_per_node_n': _per_node,
              'force_applied_sum_n': _per_node * float(_n_top)}
"""

CODE["shell_s4r.extract"] = """\
from odbAccess import openOdb
from abaqusConstants import MISES
odb = _quiet(lambda: openOdb(path='@@RUN_DIR@@/@@JOB@@.odb', readOnly=True))
frame = odb.steps['Step-1'].frames[-1]
_u3_min = None
_u3_node = None
_u_max = 0.0
for _v in frame.fieldOutputs['U'].values:
    _d = float(_v.data[2])
    if _u3_min is None or _d < _u3_min:
        _u3_min = _d
        _u3_node = _v.nodeLabel
    _m = float(_v.magnitude)
    if _m > _u_max:
        _u_max = _m
# MISES is not a field of its own -- it is an INVARIANT of S, so
# fieldOutputs['MISES'] raises KeyError.  A shell section has two integration
# points through the thickness, so this max runs over both; for pure membrane
# action they agree, and a bending case would show them apart, which is exactly
# what makes this metric worth reporting.
_S = frame.fieldOutputs['S']
_mises_max = None
_mises_node = None
_mises_sp = None
_sp = set()
for _v in _S.values:
    if _v.mises is None:
        continue
    _sp.add(int(_v.sectionPoint.number))
    _d = float(_v.mises)
    if _mises_max is None or _d > _mises_max:
        _mises_max = _d
        _mises_node = _v.nodeLabel
        _mises_sp = int(_v.sectionPoint.number)
_rf3 = 0.0
for _v in frame.fieldOutputs['RF'].values:
    _rf3 = _rf3 + float(_v.data[2])
_n_u = len(frame.fieldOutputs['U'].values)
odb.close()
# Both keys are the policy's metrics.primary / metrics.secondary spelled
# literally: a mismatch is not caught until N9, ninety seconds and 95k elements
# later, and it fails as "extraction returned no numbers".
result = {'MISES_IP_MAX_MPa': _mises_max, 'MISES_IP_MAX_node': _mises_node,
          'MISES_IP_MAX_section_point': _mises_sp,
          'U3_MIN_mm': _u3_min, 'U3_MIN_node': _u3_node, 'max_U_mm': _u_max,
          'RF3_SUM': _rf3, 'n_nodes_with_U': _n_u,
          'n_section_points': len(_sp),
          'odb': '@@RUN_DIR@@/@@JOB@@.odb'}
# authoritative copy on disk (the harness summarizes/clips the tool result)
import json as _json
_fh = open('@@RUN_DIR@@/result_raw.json', 'w')
try:
    _fh.write(_json.dumps(result, sort_keys=True))
finally:
    _fh.close()
"""

#: shared across packages: raw mesh metrics in the mesh_quality.evaluate()
#: sample contract.  @@CRIT_SPEC@@ is a Py2.7 dict literal {NAME: threshold}
#: built by node N5 from the enabled checks of harness_policy.mesh_quality.
CODE["verify_quality"] = """\
from abaqus import *
from abaqusConstants import *
import abaqusConstants as AC
m = mdb.models['@@MODEL@@']
part = m.parts['@@PART@@']
_crit = @@CRIT_SPEC@@
_out = {}
for _nm in sorted(_crit.keys()):
    _thr = _crit[_nm]
    try:
        _fn = getattr(AC, _nm)
        _r = _quiet(lambda: part.verifyMeshQuality(_fn, threshold=_thr))
        _out[_nm] = {
            'threshold': float(_thr),
            'numElements': int(_r['numElements']),
            'average': float(_r['average']),
            'worst': float(_r['worst']),
            'worstElement': int(_r['worstElement'].label),
            'failedElements': len(_r['failedElements']),
            # the single-criterion return has NO 'warningElements' key (only the
            # composite ANALYSIS_CHECKS call does) -- probing it here raised
            # KeyError and silently voided every criterion (S8 regression).
            'warningElements': len(_r.get('warningElements') or ()),
            'naElements': len(_r['naElements']),
        }
    except Exception as _e:
        _out[_nm] = {'error': '%s: %s' % (type(_e).__name__, str(_e))}
_acr = None
try:
    _ac = _quiet(lambda: part.verifyMeshQuality(AC.ANALYSIS_CHECKS))
    _acr = {'numElements': int(_ac['numElements']),
            'failedElements': len(_ac['failedElements']),
            'warningElements': len(_ac['warningElements']),
            'naElements': len(_ac['naElements'])}
except Exception as _e:
    _acr = {'error': '%s: %s' % (type(_e).__name__, str(_e))}
_types = {}
for _e in part.elements:
    _t = str(_e.type)
    _types[_t] = _types.get(_t, 0) + 1
_shape = {'hex': 0, 'wedge': 0, 'tet': 0, 'pyramid': 0, 'shell': 0}
for _t in _types:
    if _t.startswith('C3D8') or _t.startswith('C3D20'):
        _shape['hex'] = _shape['hex'] + _types[_t]
    elif _t.startswith('C3D6') or _t.startswith('C3D15'):
        _shape['wedge'] = _shape['wedge'] + _types[_t]
    elif _t.startswith('C3D4') or _t.startswith('C3D10'):
        _shape['tet'] = _shape['tet'] + _types[_t]
    elif _t.startswith('S4') or _t.startswith('S3') or _t.startswith('S8'):
        # Knife 17: without this bucket a shell part reported every count as 0,
        # so the sample said "no elements of any known family" for a mesh of
        # 3925 S4R.  The gate does not judge this key (require_hex is False for
        # a shell), but the archive keeps the sample and a zero there reads as
        # an empty part.
        _shape['shell'] = _shape['shell'] + _types[_t]
_missing = [_k for _k in _crit if 'error' in _out[_k]]
_errors = dict([(_k, _out[_k]['error']) for _k in _missing])
result = {'target': '@@MODEL@@/@@PART@@',
          'numElements': len(part.elements), 'numNodes': len(part.nodes),
          'shape_counts': _shape, 'element_types': _types,
          'criteria': _out, 'analysis_checks': _acr,
          'missing_criteria': _missing, 'criterion_errors': _errors}
# the gate reads this from disk: the tool-result text is summarized/clipped by
# the harness, so the raw sample is persisted as the authoritative copy
import json as _json
_fh = open('@@RUN_DIR@@/mesh_sample.json', 'w')
try:
    _fh.write(_json.dumps(result, sort_keys=True))
finally:
    _fh.close()
"""


def _num(x):
    """Exact round-trip float literal (Py2.7-safe ASCII)."""
    return repr(float(x))


def _fill(template, spec, run_dir, extra=None, names=None):
    """Substitute @@TOKEN@@ placeholders; leftover tokens raise loudly.

    The token set is the union of the cube spec fields (so the knife-1 chunks
    keep working untouched), the plate geometry fields, and the task package's
    model/part/instance/job names.
    """
    p = spec or {}
    m = p.get("material") or {}
    d = TS.derive(p) if p else {"seed": 0.0}
    name = str(m.get("name") or "steel")
    n = dict(names or {})

    def _g(key, default=0.0):
        v = p.get(key)
        return float(default if v is None else v)

    values = {
        "RUN_DIR": Path(run_dir).as_posix(),
        "EDGE": _num(p.get("edge", 1.0)),
        "EDGE_SHORT": "%g" % float(p.get("edge", 1.0)),
        "HALF": _num(float(p.get("edge", 1.0)) / 2.0),
        "SHEET": _num(float(p.get("edge", 1.0)) * 4.0),
        "E": _num(m.get("E", 210.0e9)),
        "E_MPA": _num(float(m.get("E", 210.0e9)) / 1.0e6),
        "NU": _num(m.get("nu", 0.3)),
        "RHO": _num(m.get("rho", 7850.0)),
        # density in t/mm^3 for the mm/MPa/N system (7850 kg/m^3 -> 7.85e-9)
        "RHO_MM": _num(float(m.get("rho", 7850.0)) * 1.0e-12),
        "MAT_LC": name,
        "MATNAME": name.capitalize(),
        "P": _num(p.get("pressure", 10.0e6)),
        "P_MPA": "%g" % (float(p.get("pressure", 10.0e6)) / 1.0e6),
        "SEED": _num(d.get("seed", 0.25)),
        # --- plate_hole (mm / MPa) ----------------------------------------
        "PLATE_L": _num(_g("plate_len", 300.0)),
        "PLATE_W": _num(_g("plate_wid", 200.0)),
        "THICK": _num(_g("thick", 10.0)),
        "HOLE_D": _num(_g("hole_dia", 20.0)),
        "R_HOLE": _num(_g("hole_dia", 20.0) / 2.0),
        "HL": _num(_g("plate_len", 300.0) / 2.0),
        "HW": _num(_g("plate_wid", 200.0) / 2.0),
        "RMID": _num(_g("hole_dia", 20.0) / 2.0 / math.sqrt(2.0)),
        "SIGMA": _num(_g("sigma", 10.0)),
        "SEED_ARC": _num(_g("seed_arc", 0.8)),
        # --- shell_cyl (mm / MPa) ------------------------------------------
        # R is the OUTER radius the drawing gives; R_MID is what the shell is
        # built on.  Both are published rather than letting a chunk subtract
        # t/2 itself: the one place that knows the offset is
        # task_spec.shell_mid_radius, and a chunk that recomputes it will
        # eventually disagree with the number the criteria used.
        "R": _num(_g("dia", 1000.0) / 2.0),
        "R_MID": _num(TS.shell_mid_radius(p) if p else 498.75),
        "H": _num(_g("height", 500.0)),
        "WALL": _num(_g("skin_thick", 2.5)),
        # Pick point on the top/bottom ring, and the z tolerance for the
        # bounding-box node selection.  Nodes sit exactly on z=0 and z=H, so a
        # 1e-3 mm window is a signature for "the ring", not a geometric filter.
        "RPICK": _num(TS.shell_mid_radius(p) if p else 498.75),
        "Z_EPS": "1.0e-3",
        "AREA_MM2": _num(TS.shell_top_area(p) if p else 7834.346679890),
        "FORCE_N": _num(float(p.get("sigma") or 1.0) * TS.shell_top_area(p) if p else 7834.346679890),
        # --- task package names -------------------------------------------
        "MODEL": str(n.get("model") or "CubeAgent"),
        "PART": str(n.get("part") or "Cube"),
        "INSTANCE": str(n.get("instance") or "Cube-1"),
        "JOB": str(n.get("job") or "CubeAgent"),
        # Knife 7: the untagged stem.  Every job file is named after JOB, which
        # now carries the level tag (CubeAgent_M2.odb); the family sweep in the
        # setup chunk needs the stem to recognise CubeAgent.odb AND CubeAgent_M2.odb
        # as the same family without a bare prefix test.
        "JOB_STEM": str(n.get("job") or "CubeAgent"),
        # --- mesh identity: base defaults mirror the cube package; _Ctx.code()
        # overrides them from the task's n4b preset, so a mesh chunk never
        # hardcodes an element family (that leak cost us the plate's C3D20R).
        "ELEM": "C3D20R",
        "TECH": "STRUCTURED",
        "ALGO": "DEFAULT",
        # Knife 4: element shape is a token now.  A failure-injection preset
        # needs a free tetrahedral mesh to make the all-hex gate fire by
        # construction, and that is impossible while the chunk says HEX.
        "SHAPE": "HEX",
        # absolute solver memory in MB; _Ctx.code() overrides it from policy
        "JOB_MEM_MB": "2048",
        # Knife 3.5 (reproducibility): parallelism is pinned, not inherited
        # from whatever abaqus_v6.env happens to say on this machine.
        "JOB_NUM_CPUS": "1",
        "JOB_NUM_DOMAINS": "1",
        # L1 reaction-readout target; _Ctx.code() overrides from the ladder
        "L1_SET": "BOTTOM",
        "L1_IDX": "2",
    }
    # Knife 14: the solid the CAD stage handed over, and the volume it must have.
    #
    # STEP_FILE is a STRING token and is deliberately not routed through `_g()`:
    # `_g` casts to float, so a path would raise ValueError at render time --
    # loudly, but nowhere near the station that asked for it.  Forward slashes
    # because the kernel accepts them and a backslash inside a Python string
    # literal is a trap (extract has used this form since knife 1).
    #
    # Neither token has a default: a chunk that asks for @@STEP_FILE@@ on a
    # request without one must die in _fill's leftover-token check, not import
    # whatever path happened to be spelled into the default.
    _step = (p or {}).get("step_file")
    if _step:
        values["STEP_FILE"] = str(_step).replace("\\", "/")
    if str(p.get("task_type") or "") == TS.PLATE:
        # One number, one home: the CAD gate compared SolidWorks against this
        # and the import gate compares Abaqus against the same value.
        values["VOL_MM3"] = _num(TS.plate_expected_volume(p))
    if str(p.get("task_type") or "") == TS.SHELL_CYL:
        # Same reason, and it doubles as the cartesian cross-check: the shell
        # model's area*wall must reproduce this volume, which ties the two
        # geometries (imported solid / derived mid-surface) to one number.
        values["VOL_MM3"] = _num(TS.shell_expected_volume(p))
        # The sketch canvas has to contain a circle of radius R_mid.  The cube's
        # default (edge*4 = 4 mm) would put a 498.75 mm circle far outside it --
        # the sketch still builds, but every later pick fails with a message
        # about geometry that does not mention the canvas at all.
        values["SHEET"] = _num(4.0 * float(TS.shell_mid_radius(p) or 500.0))
    # Historical default job description (the cube).  A task package that wants
    # its own wording publishes `job_desc`; _Ctx.code() passes it in as extra.
    values["JOB_DESC"] = "%s: %s m %s cube, %s MPa top pressure" % (
        values["JOB"], values["EDGE_SHORT"], values["MAT_LC"], values["P_MPA"])
    if extra:
        values.update(dict((k, str(v)) for k, v in extra.items()))
    out = template
    # Every chunk carries its own helpers.  The kernel keeps one namespace across
    # run_python calls, so a chunk that borrows `_quiet` from an earlier one works
    # perfectly -- until the run is resumed after an Abaqus restart, or a probe
    # calls that chunk first, and it dies with NameError inside the chunk's own
    # try/except.  The symptom is then "the repair did not help" when the truth is
    # "the repair never ran".  Prepending here instead of in each template means
    # there is one definition and no way to forget it; the guard keeps a chunk that
    # already defines its own (order-independent case) from getting two.
    if "def _quiet(" not in out:
        out = _QUIET_PROLOGUE + out
    for key, value in values.items():
        out = out.replace("@@%s@@" % key, value)
    if "@@" in out:
        raise RuntimeError("unresolved @@TOKEN@@ left in a workflow code chunk")
    return out
