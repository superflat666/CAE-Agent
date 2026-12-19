#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Geometry health report: the one page every later decision reads.

Why this module exists
----------------------
The CAD stage already refuses to export a part that is not one solid of the
right volume (``cad_stage.gate``).  That answers "is the file the part we
asked for".  It does not answer the next three questions, and until now each
of them was answered somewhere else, in prose, by whoever was looking:

    can this be meshed at all, with which element, at which size,
    and does that size fit in the solve budget?

For a 300 x 200 x 10 plate the answer is "yes, tets, ~3.3 mm through the
thickness, ~24 k elements".  For the 1 m tube with a 2.5 mm skin the answer
is "not with solids": three first-order tets across 2.5 mm means 0.83 mm
elements, which is ~7.6e7 tets -- five days of solving for one load case.
That number is a geometry fact, not a meshing preference, and it is much
cheaper to read here than to discover after a week of CAD work.

So this module turns the measured geometry into a report that carries the
numbers AND the verdict, and every consumer (CAD evidence, import gate,
task card, final report) reads the same dict.  Nothing here calls COM, MCP
or Abaqus: it is a pure function over facts that other modules measured.

What is measured, and what is honestly not
------------------------------------------
``solids`` / ``faces`` / ``closed_shell`` come from the STEP file's own entity
counts -- that is the file Abaqus will read, so its numbers win over anything
the CAD kernel says about itself.  ``volume`` and ``bbox`` are measured in the
CAD kernel (SolidWorks) and re-measured by Abaqus on import; the relative
difference between the two numbers is itself evidence, so both are kept.

``min_wall_mm`` is NOT measured by the CAD kernel.  SolidWorks can report the
thinnest wall, but the API call for it (``GetThicknessAnalysis``) is not
verified on this install, and rule 6 says an unverified API name does not go
into the pipeline.  So the wall comes from the two places that can state it
without guessing:

* the feature tree -- a ring extrude's wall is ``r_outer - r_inner``, a rect
  extrude's is ``min(w, h, depth)``; this is exact by construction;
* the task spec -- ``thick`` for a plate, ``skin_thick`` for a shell.

When neither exists the report says ``min_wall_mm: null`` and the advice
degrades to "unknown", never to a guessed number.

``min_curve_radius_mm`` IS read from the STEP file, by parsing the CIRCLE
records.  It is a lower bound on the curvature the mesh must follow (a hole of
R10 needs elements well under 10 mm to keep its shape), and unlike the wall it
costs nothing to obtain.

The element-count estimate
--------------------------
Two constants, both from measurements on this machine:

* ``TETS_PER_CUBE = 6.0`` -- a Delaunay tet mesh of a cube of side h carries
  five or six tets; six is the conservative end.
* ``MS_PER_ELEM = 5.7e-3`` -- 36,630 C3D4 elements took 208 s (knife 13,
  ``runs/2026-11-03_knife13``), i.e. 5.7 ms per element for one linear-static
  increment.  Linear extrapolation, labelled as such wherever it is printed.

The output of this arithmetic is an ORDER OF MAGNITUDE, and it is used only to
separate "worth trying" from "not in this lifetime".  The mesh ladder itself
still comes from the calibrated table -- the report never invents seeds for
the convergence study, only the through-thickness requirement.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

#: tets per h^3 cube in a Delaunay mesh (5..6; take the conservative end)
TETS_PER_CUBE = 6.0

#: seconds per first-order tet element, measured: 36,630 elems -> 208 s
MS_PER_ELEM = 5.7e-3

#: Largest solid mesh this pipeline has actually solved is 36,630 elements.
#: 1.0e5 is ~2.7x that (~570 s at the rate above) and is treated as the point
#: where "coarse demo" stops being an honest description.
MAX_SOLID_ELEMS = 1.0e5

#: The outer solve bound in ``workflow_policy.json`` (timeout_s).
BUDGET_S = 900.0

#: thin_ratio = min_wall / bbox diagonal.  Thresholds are engineering
#: judgement, stated once, here:
#:   <= 0.010  a shell: through-thickness resolution with solids is impractical
#:   <= 0.10   a thin plate: solids work, but the thickness needs >= 3 layers
#:   >  0.10   a chunky body: the global ladder decides, no wall constraint
SHELL_RATIO = 0.010
THIN_RATIO = 0.10

#: Through-thickness layers for the estimate.  Three is the membrane minimum
#: for first-order tets; bending across the wall needs more, and the note in
#: the advice says so instead of pretending 3 is enough for everything.
LAYERS_TET1 = 3

#: A closed solid needs at least four faces (a tetrahedron).  Fewer than
#: 4 * solids means the STEP carries a partially written body -- measured
#: 2026-11-06: a blank export was brep=0 (caught by the content gate), but a
#: half-written one would be brep=1 with a handful of faces and would sail
#: through that gate.
MIN_FACES_PER_SOLID = 4

# ``CIRCLE ( 'NONE', #127, 450.0000000000000000 )`` -- measured wording from
# SolidWorks 33.0.0's AP203 writer.  The name slot is ``'NONE'`` here and
# ``''`` in other writers, so it is matched loosely rather than pinned.
_CIRCLE_RE = re.compile(r"CIRCLE\s*\(\s*'[^']*'\s*,\s*#\d+\s*,\s*([0-9.eE+-]+)\s*\)")

# The file states its own length unit; the radius is in THAT unit.  This one
# was nearly wrong: the numbers (450, 500) look like millimetres and are --
# but only because the header says ``SI_UNIT ( .MILLI., .METRE. )``.  Reading
# the unit instead of assuming it is the difference between a 450 mm radius
# and a 450 m one on the next exporter that writes metres.
_UNIT_RE = re.compile(r"SI_UNIT\s*\(\s*(\.MILLI\.|\$)\s*,\s*\.METRE\.\s*\)")
_INCH_RE = re.compile(r"CONVERSION_BASED_UNIT\s*\(\s*'INCH'", re.I)


def _mm_per_unit(text) -> float:
    if _INCH_RE.search(text):
        return 25.4
    m = _UNIT_RE.search(text)
    if m and m.group(1) == ".MILLI.":
        return 1.0
    return 1000.0              # SI_UNIT($, .METRE.) or no unit at all -> metres


class GeometryRefusal(Exception):
    """Reserved for callers that want an exception instead of a verdict."""


# --------------------------------------------------------------------------
# STEP reading -- one place, because two counters would be two truths
# --------------------------------------------------------------------------
def read_step(path) -> dict:
    """Entity counts and smallest circle radius from a STEP file.

    ``latin-1`` on purpose: the header carries a timestamp and a local path,
    and decoding it as the machine code page raised on byte 0xaa (gbk) the
    first time this was tried in knife 15.

    A missing file is not an exception: it returns zeros, because the caller's
    next question is always "so what did we get", and "nothing" is an answer.
    """
    out = {"path": str(path), "bytes": 0, "manifold_solid_brep": 0,
           "brep_with_voids": 0, "closed_shell": 0, "advanced_face": 0,
           "min_curve_radius_mm": None, "n_circles": 0}
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return out
    text = raw.decode("latin-1")
    out["bytes"] = len(raw)
    out["manifold_solid_brep"] = text.count("MANIFOLD_SOLID_BREP")
    # A solid with sealed internal bores is the OTHER entity form.  Measured
    # 2026-11-11 (case 1 square-tube frame, one body with four closed square
    # bores): BREP_WITH_VOIDS=1, MANIFOLD_SOLID_BREP=0.  Counting only the
    # manifold form says "0 solids" about a correct part.
    out["brep_with_voids"] = text.count("BREP_WITH_VOIDS")
    out["closed_shell"] = text.count("CLOSED_SHELL")
    out["advanced_face"] = text.count("ADVANCED_FACE")
    # STEP allows a solid to be written as MANIFOLD_SOLID_BREP, as
    # BREP_WITH_VOIDS, or as a bare CLOSED_SHELL, so a reader that knows only
    # the first form would call a good part empty.  This field is a GUARD, not
    # a repair: every STEP on this install that actually contains a body
    # carries one of those tokens (measured 2026-11-09 over 20 files: 18 valid
    # parts brep=1 shell=1; the one genuinely empty export, 4,459 B, has
    # brep=0 AND shell=0).  So this does not rescue that failure -- it only
    # stops the other forms from being misread.  The knife-18 "empty STEP"
    # alarm was NOT this; it was a caller asking build() for a key build() has
    # never had, which reported 0 solids for a file that says otherwise.
    out["solids"] = (out["manifold_solid_brep"] + out["brep_with_voids"] or
                     (1 if out["closed_shell"] == 1 else out["closed_shell"]))
    radii = [float(m) for m in _CIRCLE_RE.findall(text)]
    factor = _mm_per_unit(text)
    radii = [r * factor for r in radii if r > 0.0]
    out["n_circles"] = len(radii)
    if radii:
        out["min_curve_radius_mm"] = round(min(radii), 3)
    return out


# --------------------------------------------------------------------------
# wall thickness -- stated by construction, never inferred from a picture
# --------------------------------------------------------------------------
def wall_from_tree(tree) -> float | None:
    """Thinnest load-bearing wall a feature tree builds by construction.

    Ring extrude: ``r_outer - r_inner``.  Rect extrude: ``min(w, h, depth)``.
    Reference planes build nothing and are skipped.  ``None`` when the tree has
    no solids at all, so the caller can say "unknown" rather than "0".
    """
    walls = []
    tree = tree if isinstance(tree, dict) else {}
    for f in (tree.get("features") or []):
        if not isinstance(f, dict) or f.get("op") != "extrude":
            continue
        try:
            if f.get("shape", "ring") == "ring":
                w = float(f["r_outer"]) - float(f["r_inner"])
            else:
                w = min(float(f["w"]), float(f["h"]), float(f["depth"]))
        except (KeyError, TypeError, ValueError):
            continue
        if w > 0.0:
            walls.append(w)
    return round(min(walls), 6) if walls else None


def wall_from_spec(spec) -> float | None:
    """The wall a task spec declares, by task type.  One home for the names."""
    s = spec or {}
    tt = str(s.get("task_type") or "")
    keys = {"plate_hole": ("thick",),
            "shell_cyl": ("skin_thick",),
            "shell_cyl_bolted": ("skin_thick",)}
    for key in keys.get(tt, ("thick", "skin_thick")):
        try:
            v = float(s.get(key))
        except (TypeError, ValueError):
            continue
        if v > 0.0:
            return v
    return None


# --------------------------------------------------------------------------
# the report
# --------------------------------------------------------------------------
def build(measured=None, expect=None, step=None, wall_mm=None,
          tree=None, spec=None, budget_s=None) -> dict:
    """Assemble the geometry report.

    ``measured``: ``{bodies|cells, volume_mm3, bbox_mm}`` from the CAD kernel
    or the Abaqus import.  ``expect``: ``{volume_mm3, volume_tol_pct,
    bbox_mm, bbox_tol_mm}``.  ``step``: the dict ``read_step`` returns (or a
    path -- it will be read).  ``wall_mm`` wins over ``tree``, ``tree`` wins
    over ``spec``, and the order is the order of reliability.

    Never raises: a report that cannot be produced is itself a report.
    """
    measured = dict(measured or {})
    expect = dict(expect or {})
    if isinstance(step, (str, Path)):
        step = read_step(step)
    step = dict(step or {})
    budget_s = BUDGET_S if budget_s is None else float(budget_s)

    reasons, warnings = [], []
    gates = {}

    # ---- how many solids -------------------------------------------------
    solids = measured.get("bodies", measured.get("cells"))
    if solids is None:
        # `solids` first: read_step answers with both names, and the one that
        # knows about the bare-closed-shell form is the one worth trusting.
        solids = step.get("solids")
    if solids is None:
        solids = step.get("manifold_solid_brep")
    try:
        solids = int(solids or 0)
    except (TypeError, ValueError):
        solids = 0
    gates["single_solid"] = solids == 1
    if not gates["single_solid"]:
        reasons.append(
            "实体数 %d，要求 1：多块实体到 Abaqus 会拆成多个 cell，"
            "每块自带刚体模态，刚度矩阵奇异" % solids)

    faces = step.get("advanced_face")
    shells = step.get("closed_shell")
    if step:
        gates["faces"] = int(faces or 0) >= MIN_FACES_PER_SOLID * max(solids, 1)
        if not gates["faces"]:
            reasons.append(
                "STEP 只有 %d 个面（单个实体至少 %d 个）：这是写了一半的几何，"
                "不是完整实体" % (int(faces or 0), MIN_FACES_PER_SOLID * max(solids, 1)))
        gates["closed"] = int(shells or 0) >= 1
        if not gates["closed"]:
            reasons.append("STEP 里没有闭合壳（CLOSED_SHELL=0），实体不封闭")

    # ---- volume ----------------------------------------------------------
    got_v = measured.get("volume_mm3")
    exp_v = expect.get("volume_mm3")
    vol_rel = None
    if got_v is not None and _positive(exp_v):
        got_v, exp_v = float(got_v), float(exp_v)
        vol_rel = round((got_v - exp_v) / exp_v * 100.0, 6)
        tol = float(expect.get("volume_tol_pct", 0.5) or 0.5)
        gates["volume"] = abs(vol_rel) <= tol
        if not gates["volume"]:
            reasons.append(
                "体积 %.1f mm3，设计值 %.1f mm3（差 %.4f%%，容差 %.2f%%）："
                "某个特征的尺寸或位置不是图纸上的" % (got_v, exp_v, vol_rel, tol))

    # ---- bounding box ----------------------------------------------------
    box = _box(measured.get("bbox_mm"))
    exp_box = _box(expect.get("bbox_mm"))
    box_dev = None
    if box and exp_box:
        box_dev = round(max(abs(a - b) for a, b in zip(box, exp_box)), 6)
        btol = float(expect.get("bbox_tol_mm", 0.5) or 0.5)
        gates["bbox"] = box_dev <= btol
        if not gates["bbox"]:
            reasons.append("包围盒 %s，设计值 %s（最大偏差 %.3f mm，容差 %g mm）"
                           % (_fmt_box(box), _fmt_box(exp_box), box_dev, btol))
    if box is None and exp_box is not None:
        warnings.append("没有量到包围盒，无法核对整体尺寸")

    size = [round(box[3] - box[0], 3), round(box[4] - box[1], 3),
            round(box[5] - box[2], 3)] if box else None
    diag = round(math.sqrt(sum(v * v for v in size)), 3) if size else None

    # ---- wall and thin ratio --------------------------------------------
    wall = _positive(wall_mm) and float(wall_mm) or None
    wall_src = "given"
    if wall is None:
        wall = wall_from_tree(tree)
        wall_src = "tree"
    if wall is None:
        wall = wall_from_spec(spec)
        wall_src = "spec"
    if wall is None:
        wall_src = None
        warnings.append("没有壁厚来源（没有特征树、规格里也没有 thick/skin_thick）："
                        "薄壁比与单元尺寸只能标为未知")
    ratio = round(float(wall) / diag, 6) if (wall and diag) else None

    advice = _advise(solids=solids, wall=wall, ratio=ratio, diag=diag,
                     volume=got_v if got_v is not None else exp_v,
                     budget_s=budget_s)

    verdict = "refuse" if reasons else ("warn" if advice.get("feasible") is False
                                        else "ok")
    rep = {
        "solids": solids,
        "faces": int(faces) if faces is not None else None,
        "closed_shells": int(shells) if shells is not None else None,
        "step_bytes": step.get("bytes") if step else None,
        "min_curve_radius_mm": step.get("min_curve_radius_mm") if step else None,
        "volume_mm3": round(float(got_v), 6) if got_v is not None else None,
        "volume_expected_mm3": round(float(exp_v), 6) if _positive(exp_v) else None,
        "volume_rel_pct": vol_rel,
        "bbox_mm": box,
        "bbox_expected_mm": exp_box,
        "bbox_max_dev_mm": box_dev,
        "size_mm": size,
        "diag_mm": diag,
        "min_wall_mm": wall,
        "min_wall_source": wall_src,
        "thin_ratio": ratio,
        "gates": gates,
        "verdict": verdict,
        "reasons": reasons,
        "warnings": warnings,
        "advice": advice,
    }
    rep["lines"] = _lines(rep)
    return rep


def _advise(solids, wall, ratio, diag, volume, budget_s) -> dict:
    """Element family, order and the size the thin direction demands."""
    a = {"element_family": "tet", "order": 1, "layers": None,
         "seed_wall_mm": None, "est_elems": None, "est_solve_s": None,
         "feasible": None, "note": ""}

    if ratio is None:
        a["element_family"] = "unknown"
        a["note"] = "缺壁厚或包围盒，无法判断薄壁程度"
        return a

    if ratio > THIN_RATIO:
        a["note"] = ("厚实件（薄壁比 %.3f）：网格尺寸由全局阶梯决定，"
                     "不受壁厚限制；一阶四面体可用" % ratio)
        return a

    layers = LAYERS_TET1
    seed = round(float(wall) / layers, 6)
    a["layers"] = layers
    a["seed_wall_mm"] = seed
    note = {"bending": "受弯时三层只够传膜力，弯曲需要更多层"}

    if volume and seed > 0:
        est = TETS_PER_CUBE * float(volume) / (seed ** 3)
        a["est_elems"] = float("%.3g" % est)
        a["est_solve_s"] = float("%.3g" % (est * MS_PER_ELEM))
        a["feasible"] = est <= MAX_SOLID_ELEMS

    if ratio <= SHELL_RATIO:
        a["note"] = ("薄壁/壳型（薄壁比 %.4f）：实体四面体要穿过 %.3g mm 壁厚铺 %d 层，"
                     "单元尺寸 %.3g mm。%s" % (ratio, wall, layers, seed,
                                              note["bending"]))
        if a["feasible"] is False:
            a["element_family"] = "shell"
            a["order"] = None
            a["note"] += ("；按此尺寸约 %.2e 个单元、外推 %.3g s，"
                          "超出实体单元预算（上限 %.0e 单元 / %.0f s）——"
                          "这个件应当用壳单元（S4/S4R），实体模型只能做局部或粗网格演示"
                          % (a["est_elems"], a["est_solve_s"],
                             MAX_SOLID_ELEMS, budget_s))
        elif a["feasible"] is True:
            a["note"] += "；约 %.2e 个单元、外推 %.3g s，在预算内" % (
                a["est_elems"], a["est_solve_s"])
    else:
        a["note"] = ("薄板（薄壁比 %.4f）：实体四面体可行，但要保证厚度方向 %d 层"
                     "（单元尺寸 %.3g mm）；%s" % (ratio, layers, seed, note["bending"]))
        if a["feasible"] is False:
            a["note"] += "；按此尺寸约 %.2e 个单元、外推 %.3g s，超出预算 %.0f s" % (
                a["est_elems"], a["est_solve_s"], budget_s)
        elif a["feasible"] is True:
            a["note"] += "；约 %.2e 个单元、外推 %.3g s" % (
                a["est_elems"], a["est_solve_s"])
    return a


def _lines(rep) -> list:
    """Report lines, in Chinese, ready for the bus or the final report."""
    out = []
    head = "几何体检：%d 个实体" % rep["solids"]
    if rep["volume_mm3"] is not None:
        head += "，体积 %s mm3" % _num(rep["volume_mm3"])
    if rep["volume_rel_pct"] is not None:
        head += "（与设计值差 %.4f%%）" % rep["volume_rel_pct"]
    out.append(head)

    if rep["bbox_mm"]:
        s = rep["size_mm"]
        out.append("整体尺寸 %g × %g × %g mm（对角线 %s mm），包围盒 %s"
                   % (s[0], s[1], s[2], _num(rep["diag_mm"]), _fmt_box(rep["bbox_mm"])))
    if rep["faces"] is not None:
        extra = ""
        if rep["step_bytes"]:
            extra = "，STEP %s B" % _num(rep["step_bytes"])
        if rep["min_curve_radius_mm"]:
            extra += "，最小圆弧半径 %g mm" % rep["min_curve_radius_mm"]
        out.append("曲面：%d 个面 / %s 个闭合壳%s"
                   % (rep["faces"], _num(rep["closed_shells"]), extra))

    if rep["min_wall_mm"] is None:
        out.append("壁厚：未知（无特征树、规格未声明）")
    else:
        out.append("壁厚 %g mm（来源：%s），薄壁比 %s"
                   % (rep["min_wall_mm"], {"given": "调用方给定",
                                           "tree": "特征树",
                                           "spec": "任务规格"}.get(rep["min_wall_source"], "?"),
                      ("%.4f" % rep["thin_ratio"]) if rep["thin_ratio"] else "未知"))

    a = rep["advice"]
    one = "网格建议：%s" % {"tet": "一阶四面体 C3D4", "shell": "壳单元 S4/S4R",
                            "unknown": "未知（先补壁厚）"}.get(a["element_family"], a["element_family"])
    if a.get("layers"):
        one += "，过壁厚 %d 层 ⇒ 单元尺寸 %.3g mm" % (a["layers"], a["seed_wall_mm"])
    if a.get("est_elems"):
        one += "，约 %.2e 个单元、外推 %.3g s" % (a["est_elems"], a["est_solve_s"])
    out.append(one)
    if a.get("note"):
        out.append("  → " + a["note"])

    for w in rep["warnings"]:
        out.append("注意：" + w)
    for r in rep["reasons"]:
        out.append("不可用：" + r)
    return out


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def _positive(v) -> bool:
    try:
        return float(v) > 0.0
    except (TypeError, ValueError):
        return False


def _box(box):
    if not box or len(box) != 6:
        return None
    try:
        return [round(float(v), 6) for v in box]
    except (TypeError, ValueError):
        return None


def _fmt_box(box) -> str:
    if not box or len(box) != 6:
        return "(不可用)"
    return "(%g, %g, %g)-(%g, %g, %g)" % tuple(box)


def _num(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "?"
    if v == 0:
        return "0"
    if abs(v) >= 1.0e6 or abs(v) < 1.0e-3:
        return "%.3e" % v
    if abs(v) >= 1000.0:
        return "%.1f" % v
    return "%.4g" % v


def plan_advice(spec=None, plan=None) -> dict:
    """What the geometry SHOULD cost, from the spec alone -- no solid required.

    Deliberately NOT ``build()``.  ``build()`` judges a MEASURED solid, so
    calling it before anything is built makes every gate fail for the trivial
    reason that nothing exists yet ("0 solids, expected 1").  That is a warning
    which teaches the reader to ignore warnings -- measured on the first
    knife-18 run, where the precheck announced "unusable: 0 solids" one second
    before the model was built correctly.

    A precheck asks the other question: if this plan is built exactly as
    stated, how thin is the load path and how many elements will the thin
    direction demand.  It is the only place that can answer before 40 s of
    modelling, which is why it exists at all.
    """
    plan = dict(plan or {})
    spec = dict(spec or {})
    wall = wall_from_spec(spec)
    box = plan.get("bbox_mm") or []
    diag = None
    try:
        size = [float(box[3]) - float(box[0]), float(box[4]) - float(box[1]),
                float(box[5]) - float(box[2])]
        diag = round(math.sqrt(sum(v * v for v in size)), 3)
    except (IndexError, TypeError, ValueError):
        diag = None
    volume = plan.get("volume_mm3")
    ratio = round(float(wall) / diag, 6) if (wall and diag) else None
    advice = _advise(1, wall, ratio, diag, volume, BUDGET_S)
    lines = ["几何预检：%s" % (plan.get("label") or spec.get("task_type") or "?")]
    lines.append("  壁厚 %s mm（按规格给定）/ 包围盒对角线 %s mm / 薄壁比 %s"
                 % (_num(wall), _num(diag), _num(ratio)))
    lines.append("  体积按规格算 %s mm3" % _num(volume))
    lines.append("  判定：%s" % advice.get("note"))
    if advice.get("est_elems"):
        lines.append("  实体四面体预估 %.2e 个单元（厚度方向单元尺寸 %s mm，%s 层）"
                     % (advice["est_elems"], _num(advice.get("seed_wall_mm")),
                        advice.get("layers")))
    return {"advice": advice, "wall_mm": wall, "diag_mm": diag,
            "volume_mm3": volume, "lines": lines}
