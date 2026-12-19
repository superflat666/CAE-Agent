#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Can this request actually run?  Computed from the four registries, not typed.

Why this module exists
----------------------
The old answer to "what can you do" was a sentence in ``capabilities.json``
listing three task types.  That sentence was editable independently of the code
that could actually run them, so it drifted twice: it kept refusing a shell
after the shell family shipped, and it still offered a cube path while that
family was quietly taking a different engine.

The honest answer is a conjunction of things that already exist somewhere:

    a declared family                      capabilities.task_families
    a geometry recipe whose primitives
      have all been measured on the box    recipes.json + primitives
    a numeric range block that can refuse
      impossible numbers                   capabilities.spec_limits
    a task block with a mesh preset and
      a resolution of element family       workflow_policy.tasks
    kernel chunks for every stage          workflow.CODE
    a criteria ladder                      workflow_policy.tasks.*.verification
    a frozen script (not the loop engine)  workflow_policy.tasks.*.workflow_only

Readiness is the AND of those.  Nothing here is a wish: every stage is a lookup,
so "we can do X" and "X runs end to end" cannot disagree any more -- if a stage
is missing, :func:`assess` names it and the family is reported as partial.

This module does NOT decide whether a run is allowed.  It answers a question a
human (or the router prompt) asked.  The gate is still ``task_spec.validate`` +
``guardrails`` + ``harness``.
"""

from __future__ import annotations

import capabilities as CAP
import recipes as RCP
import workflow as WF

#: The stage keys a plan has to fill for the pipeline to reach a report.
#: Order is the order they are needed, so the first failure is the useful one.
STAGES = ("family", "recipe", "primitives", "limits", "policy", "chunks",
          "criteria", "frozen")

STAGE_LABELS = {
    "family": "任务族已登记",
    "recipe": "有几何配方",
    "primitives": "配方里的动作全部实测过",
    "limits": "有参数范围闸门",
    "policy": "有任务策略块（网格预设/单元族）",
    "chunks": "每个阶段都有内核脚本",
    "criteria": "有判据阶梯",
    "frozen": "脚本已冻结（不再由模型驾驶）",
}

#: Stages that must be present for a run to produce a number at all.  ``frozen``
#: is deliberately NOT here: the cube runs today, it just runs under the loop
#: engine, so its verdict is "runs but is not reproducible" -- a different and
#: more important sentence than "cannot run".
REQUIRED = ("family", "recipe", "primitives", "limits", "policy", "chunks",
            "criteria")

#: Every stage the generic chunk set covers; a package may override any subset.
CHUNK_STAGES = ("part", "assembly", "material", "mesh", "bc", "submit", "extract")


def _stage(key, ok, detail, why=""):
    return {"stage": key, "ok": bool(ok), "label": STAGE_LABELS.get(key, key),
            "detail": detail, "why": why}


def _chunk_count(package):
    """How many chunks the package overrides; generic fallback is not counted."""
    prefix = "%s." % package
    return sum(1 for key in WF.CODE if key.startswith(prefix))


def _chunks_ok(package):
    """Every stage resolves: package override first, generic chunk second."""
    missing = []
    for key in CHUNK_STAGES:
        if ("%s.%s" % (package, key)) not in WF.CODE and key not in WF.CODE:
            missing.append(key)
    return missing


def assess(task_type, policy=None):
    """Stage-by-stage readiness for ONE task type.  Never raises for a name miss.

    ``verdict`` is one of:

    ``ready``    every required stage is filled and the script is frozen, so the
                 same card really does produce the same run twice.
    ``partial``  something required is missing; ``missing`` says which.
    ``loop``     it runs, but on the model-driven engine -- numbers come out and
                 no two runs are promised to match.
    ``unknown``  the name is not a declared family at all.
    """
    tt = str(task_type or "")
    policy = policy if policy is not None else WF.load_policy()
    fam = CAP.families().get(tt)
    stages = []

    stages.append(_stage("family", fam is not None,
                         fam.get("label") if fam else "未登记的任务族",
                         "" if fam else "在 agent/capabilities.json 的 task_families 里加一族"))

    rid, rec = RCP.for_task_type(tt) if tt else (None, None)
    stages.append(_stage("recipe", rec is not None,
                         "%s（%s）" % (rid, rec.get("title")) if rec else "库里没有服务这一族的配方",
                         "" if rec else "在 agent/recipes.json 加一条 serves=%s 的 recipe" % tt))

    rows = {row["recipe"]: row for row in RCP.capability_rows()}
    row = rows.get(rid) if rid else None
    bad = (row or {}).get("unverified") or (["配方"] if row is None else [])
    stages.append(_stage("primitives", row is not None and not bad,
                         "、".join(bad) if bad else ("全部已验证" if row else "无配方可查"),
                         "" if bad == [] else "先真机探一次这些动作，再把 primitives 标成 verified"))

    validator = (fam or {}).get("validator")
    limits = (CAP.registry().get("spec_limits") or {}).get(validator) if validator else None
    stages.append(_stage("limits", bool(limits),
                         "%s：%d 个字段" % (validator, len(limits)) if limits else "没有对应的 spec_limits 块",
                         "" if limits else "给这一族的参数语义（validator=%r）补一块 spec_limits" % validator))

    task = ((policy.get("tasks") or {}).get(tt)) or {}
    preset_name = task.get("mesh_preset") or ""
    preset = ((policy.get("n4b_presets") or {}).get(preset_name)) or {}
    elem = preset.get("elem") or preset.get("elem_type") or "?"
    has_policy = bool(task.get("package")) and bool(preset_name)
    stages.append(_stage("policy", has_policy,
                         "package=%s，网格预设=%s（单元 %s）"
                         % (task.get("package"), preset_name, elem)
                         if has_policy else "策略文件里没有可用的任务块",
                         "" if has_policy else "在 agent/workflow_policy.json 的 tasks 里加一块"))

    package = task.get("package") or ""
    missing_chunks = _chunks_ok(package) if package else list(CHUNK_STAGES)
    stages.append(_stage("chunks", package != "" and not missing_chunks,
                         ("%d 个包专用 chunk + 通用回落" % _chunk_count(package))
                         if package and not missing_chunks else
                         "缺阶段：%s" % "、".join(missing_chunks),
                         "" if not missing_chunks else "补 workflow.CODE 里这些阶段的脚本"))

    levels = ((task.get("verification") or {}).get("levels")) or []
    stages.append(_stage("criteria", bool(levels),
                         "target %s，%d 级" % (task.get("verification", {}).get("target_level"),
                                              len(levels)) if levels else "没有判据阶梯",
                         "" if levels else "在这一族的 verification.levels 里写判据；判据不是能力清单，不能留空"))

    frozen = bool(task.get("workflow_only"))
    stages.append(_stage("frozen", frozen,
                         "工作流引擎（脚本固定）" if frozen else "auto 下走 loop 引擎（模型现场写命令）",
                         "" if frozen else "把这一族的 workflow_only 改成 true，并重跑三档网格做基线"))

    missing = [s for s in stages if s["stage"] in REQUIRED and not s["ok"]]
    if fam is None:
        verdict = "unknown"
    elif missing:
        verdict = "partial"
    elif not frozen:
        verdict = "loop"
    else:
        verdict = "ready"

    return {"task_type": tt, "verdict": verdict, "stages": stages,
            "missing": [s["label"] for s in missing],
            "recipe": rid, "engine": "workflow" if frozen else "loop"}


def matrix(policy=None):
    """Readiness for every declared family, in registry order."""
    policy = policy if policy is not None else WF.load_policy()
    return [assess(tt, policy) for tt in CAP.families()]


def can_do():
    """The families that are ready -- the only ones a refusal may offer."""
    return [one["task_type"] for one in matrix() if one["verdict"] == "ready"]


def speak(one):
    """One sentence a human can act on, for one assessment."""
    label = (CAP.families().get(one["task_type"]) or {}).get("label") or one["task_type"]
    if one["verdict"] == "ready":
        return "%s 可以跑：从卡片到报告每一步都接上了，同一张卡重跑两次结果一样。" % label
    if one["verdict"] == "loop":
        return ("%s 能跑出数字，但 auto 下由模型现场写命令，两次不保证一样；"
                "要它进可复现的那条链，缺的是「冻结」这一步。" % label)
    if one["verdict"] == "unknown":
        return ("%r 不是一个已登记的任务族。" % one["task_type"])
    return "%s 还差：%s。" % (label, "；".join(one["missing"]))


def render(policy=None):
    """Text table for ``cae_agent --capabilities``."""
    lines = []
    for one in matrix(policy):
        mark = {"ready": "OK  ", "loop": "LOOP", "partial": "MISS", "unknown": "??  "}[one["verdict"]]
        lines.append("  %s %-18s %s" % (mark, one["task_type"], speak(one)))
        for stage in one["stages"]:
            if not stage["ok"] and stage["stage"] in REQUIRED:
                lines.append("        - %s：%s → %s"
                             % (stage["label"], stage["detail"], stage["why"]))
    unverified = sorted(p for p, v in RCP.primitives().items() if not v.get("verified"))
    if unverified:
        lines.append("")
        lines.append("  没有任何配方在用的、尚未实测的动作：%s"
                     % "、".join(unverified))
        lines.append("  新形状要能建，先探这些动作（真机），再在 agent/recipes.json 加一条 recipe。")
    return "\n".join(lines)


if __name__ == "__main__":
    print(render())
