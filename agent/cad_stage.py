#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CAD pre-stage (knife 14): build ONE merged solid in SolidWorks, export STEP.

Why this stage exists
---------------------
The user's constraint (2026-11-05): 输出中间文件的时候一定要把所有零件合并成一个整体，
不然到 abaqus 计算的时候会出错（某个矩阵不对）.  A STEP that carries several lumps
imports as several cells; the mesh then has disconnected blocks, each block
contributes its own rigid-body modes, and the solver stops with "numerical
singularity" -- a message that names nothing the user did.  So the handover file
must be ONE solid, and this stage refuses to write it otherwise.

Three gates, in the order they can fail
---------------------------------------
1. ``bodies == 1`` after the build -- measured, never assumed.
2. ``volume == `` the analytic value of the shape we asked for.
3. ``bbox == `` the analytic extent of that shape.

Nothing is exported until all three pass.  A failure is ``rc 8 = cad_failed``,
which is its own terminal state: not "deviation" (we never reached Abaqus) and
not "rejected" (the automation was willing; the geometry was not).

A fourth gate reads the exported FILE (knife 16): ``geometry_report`` counts the
solids and faces inside the STEP and refuses a body that is half-written
(``MANIFOLD_SOLID_BREP=1`` with three faces), which the kernel-side gates above
cannot see.  The same report then states what the part will cost to mesh --
element family, through-thickness size, element count -- and is quoted by the
final report instead of being recomputed there.

Measured API facts (2026-11-05, SolidWorks 33.0.0, this machine)
---------------------------------------------------------------
* ``doc.GetBodies2(0, True)`` -> tuple of Body2 (or None); its length is the
  body count.
* ``body.GetBodyBox()`` -> flat 6-tuple ``(xmin,ymin,zmin,xmax,ymax,zmax)`` in
  METRES; multiply by 1000 for mm.
* ``body.GetMassProperties(1.0)`` -> flat tuple, index 3 is the volume in m^3.
  ``doc.GetMassProperties(1.0)`` is NOT callable through win32com dynamic
  dispatch (it resolves to an attribute); per-body is the reliable accessor.
* ``doc.SaveAs3(path, 0, 1)`` returns 0 on success for ``.SLDPRT`` and ``.step``.
  Exporting to STEP does NOT rebind the document to the new path.
* ``SWBODYADD = 15903``, read out of ``D:\\solidworks\\SOLIDWORKS\\swconst.tlb``
  (enum ``swBodyOperationType_e``).  ``swCombineBodiesOperationType_e`` (0/1/2)
  is a DIFFERENT enum and is not what InsertCombineFeature takes.
* ``InsertCombineFeature(SWBODYADD, main, tool)`` on two DISJOINT lumps returns
  ``None`` and leaves both bodies in place: no exception, no feature.  The
  typelib even names the case (``swBodyOperationError_e`` ->
  ``swBodyOperationDisjointBodies = 5``).  Consequence: for the sketch+extrude
  recipe a bodies>1 part can only be disconnected lumps, which no union can turn
  into one connected solid.  The union is still attempted (an overlapping-parts
  family would need it) and the gate reads the body count AFTER the call --
  never the return value, because ``None`` is also what a silent failure gives.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import timedelta
from pathlib import Path

import task_spec as TS
import geometry_report as GR
import cad_features as CADF
import recipes as RCP

CAD_RC = 8                      # terminal status "cad_failed"
PRT_NAME = "solid.SLDPRT"
STEP_NAME = "solid.step"
EVIDENCE_NAME = "cad_stage.json"

#: Analytic gate tolerances.  Deliberately tight: a wrong dimension is off by
#: 100% (full length instead of half, diameter instead of radius), so 0.1% of
#: volume still catches every real mistake while tolerating kernel round-off
#: (measured relative difference on the reference part: 6.6e-10 in Abaqus,
#: ~1e-12 here).
TOL_VOLUME = 1.0e-3
TOL_BOX_MM = 1.0e-2

#: Tool budget.  SolidWorks answers in well under a second once connected; the
#: long timeout is for the FIRST call, which may have to start the application.
TIMEOUT_CONNECT = 300
TIMEOUT_TOOL = 180


#: What a feature-tree build needs before the chunk can run: a connected
#: SolidWorks, millimetres, and a NEW part (the emitted chunk operates on the
#: active document -- ``doc`` is the name the host injects).
TREE_PRELUDE = (("connect_solidworks", {}),
                ("set_units", {"unit": "mm"}),
                ("create_new_part", {}))


class CadUnsupported(Exception):
    """The spec asks for a shape this stage has no recipe for."""


# --------------------------------------------------------------------------
# plan: what we must build, and what it must measure (pure, offline)
# --------------------------------------------------------------------------
def plan(spec, names=None) -> dict:
    """Analytic description of the single solid the CAD stage must produce.

    Knife 19: the ladder of ``if task_type == ...`` is gone.  Which part gets
    built, out of which features, with what analytic volume and bounding box,
    is a declaration in ``recipes.json``; this function asks the library.

    That matters for two reasons.  Adding a shape no longer touches this file
    (the library says ``build: steps`` or ``build: tree`` and nothing here
    cares which), and "can we build X" has one answer computed from the same
    data the build reads -- instead of a refusal list that drifts away from the
    implementation, which is how the capability table ended up forbidding
    cylinders in one family while another family was building one.

    ``names`` stays a caller concern (model/part names differ per pipeline);
    the recipe only supplies the defaults.
    """
    try:
        return RCP.build(spec, names=names)
    except RCP.NoRecipe as exc:
        raise CadUnsupported(str(exc))


def signature(spec):
    """The numbers the exported solid depends on, or None if unsupported.

    One home for "did the shape move".  A reviewer's revision that changes only
    the pressure must NOT rebuild the solid (two minutes of SolidWorks for a
    byte-identical file), and a revision that changes a dimension must.  The
    comparison has to be against something, and this is the smallest thing that
    describes the export completely.

    The tuple starts with the family name: a plate and a tube can share a
    number by accident, and a cache hit across families would hand Abaqus a
    solid of the wrong shape -- the one failure the whole stage exists to
    prevent.

    ``None`` means "this spec has no CAD recipe": the caller lets ``run_stage``
    produce its own refusal instead of inventing one here.
    """
    try:
        p = plan(spec)
    except CadUnsupported:
        return None
    # The recipe declares which quantities the export depends on; the order is
    # the echo order in recipes.json, so the same spec always hashes the same.
    return (p["family"],) + tuple((p.get("dims") or {}).values())


def signature_text(sig) -> str:
    """``HL150 HW100 R10 T10`` / ``D1000 H500 T2.5`` -- in the card's words."""
    try:
        items = tuple(sig)
    except TypeError:
        return "?"
    if len(items) == 6 and items[0] == "shell_cyl":
        _, dia, h, t, fw, ft = items
        txt = "D%g H%g T%g" % (dia, h, t)
        return txt + (" FW%g FT%g" % (fw, ft) if fw else "")
    # 5 = (family, hl, hw, r, t); 4 = the same numbers without the family
    # prefix, i.e. a card written before knife 16.  Old cards are still on disk
    # in runs/, and printing "?" for a shape we can read perfectly well would
    # hide the very numbers that make a rebuild decision look wrong.
    if len(items) in (4, 5):
        hl, hw, r, t = items[-4:]
        try:
            return "HL%g HW%g R%g T%g" % (hl, hw, r, t)
        except (TypeError, ValueError):
            return "?"
    # Any other recipe: "family k=v k=v".  Printed rather than hidden, because a
    # cache decision the reader cannot see is a cache decision nobody can audit.
    if len(items) >= 2 and isinstance(items[0], str):
        try:
            return items[0] + " " + " ".join("%g" % float(v) for v in items[1:])
        except (TypeError, ValueError):
            return str(items[0])
    return "?"


# --------------------------------------------------------------------------
# gate: measured single-solid stats vs the plan (pure, offline)
# --------------------------------------------------------------------------
def gate(measured, expected, tol_volume=None, tol_box=None) -> dict:
    """Three checks on the measured solid; ``ok`` means "safe to export".

    Returns the numbers next to every verdict -- the refusal has to say how far
    off it was, not just that it refused.
    """
    tol_volume = TOL_VOLUME if tol_volume is None else float(tol_volume)
    tol_box = TOL_BOX_MM if tol_box is None else float(tol_box)
    lines = []
    checks = {}

    bodies = int(measured.get("bodies") or 0)
    checks["bodies"] = bodies == 1
    lines.append("实体数 %d（要求 1）%s" % (bodies, "" if bodies == 1 else "  <- 不是单一实体"))
    for i, one in enumerate(measured.get("per_body") or []):
        box = one.get("box_mm") or []
        lines.append("  实体%d 体积 %.6f mm3  包围盒 %s"
                     % (i, float(one.get("volume_mm3") or 0.0),
                        _fmt_box(box)))

    want_v = float(expected["volume_mm3"])
    got_v = float(measured.get("volume_mm3") or 0.0)
    rel = abs(got_v - want_v) / want_v if want_v else float("inf")
    checks["volume"] = rel <= tol_volume
    lines.append("体积 %.6f mm3  vs 解析 %.6f mm3  相对差 %.3e（容差 %.1e）%s"
                 % (got_v, want_v, rel, tol_volume,
                    "" if checks["volume"] else "  <- 尺寸不是设计值"))

    want_b = [float(v) for v in expected["bbox_mm"]]
    got_b = [float(v) for v in (measured.get("bbox_mm") or [0.0] * 6)]
    dbox = max(abs(a - b) for a, b in zip(got_b, want_b)) if len(got_b) == 6 else float("inf")
    checks["bbox"] = dbox <= tol_box
    lines.append("包围盒 %s  vs 解析 %s  最大偏差 %.3e mm（容差 %.1e）%s"
                 % (_fmt_box(got_b), _fmt_box(want_b), dbox, tol_box,
                    "" if checks["bbox"] else "  <- 形状位置不对"))

    ok = all(checks.values())
    return {"ok": ok, "checks": checks, "lines": lines,
            "bodies": bodies, "volume_mm3": got_v, "volume_expected_mm3": want_v,
            "volume_rel": rel, "bbox_mm": got_b, "bbox_expected_mm": want_b,
            "bbox_max_dev_mm": dbox,
            "union": measured.get("union")}


def _fmt_box(box) -> str:
    if not box or len(box) != 6:
        return "(不可用)"
    return "(%g, %g, %g)-(%g, %g, %g)" % tuple(float(v) for v in box)


# --------------------------------------------------------------------------
# MCP plumbing
# --------------------------------------------------------------------------
def _details(text) -> dict:
    """Pull the JSON body out of format_result's "[SUCCESS] msg / Details: {...}"."""
    marker = "\nDetails: "
    idx = text.find(marker)
    if idx < 0:
        return {}
    try:
        return json.loads(text[idx + len(marker):])
    except ValueError:
        return {}


async def _call(session, tool, args=None, timeout=None) -> dict:
    """One MCP tool call -> {ok, text, data, error}.

    The SolidWorks server reports failure in the TEXT ("[ERROR] ..."), not via
    ``isError``, so both have to be checked: a call that "succeeded" at the
    transport level and refused at the document level must not be read as ok.
    """
    timeout = TIMEOUT_TOOL if timeout is None else timeout
    result = await session.call_tool(tool, dict(args or {}),
                                     read_timeout_seconds=timedelta(seconds=timeout))
    text = "\n".join(getattr(c, "text", "") or "" for c in (getattr(result, "content", None) or []))
    is_error = bool(getattr(result, "isError", False))
    ok = (not is_error) and text.lstrip().startswith("[SUCCESS]")
    return {"ok": ok, "text": text, "data": _details(text),
            "error": None if ok else (text.strip().splitlines() or ["(空返回)"])[0][:400]}


async def _kernel(session, code, timeout=None) -> dict:
    """Run ``code`` inside the SolidWorks server's python, return its JSON.

    ``execute_python`` hands back ``data.result`` as ``str(result)``; the code
    therefore sets ``result`` to a ``json.dumps`` string, so what comes back
    here is JSON and not a Python repr.
    """
    out = await _call(session, "execute_python", {"code": code}, timeout=timeout)
    if not out["ok"]:
        return {"ok": False, "error": out["error"], "data": {}}
    raw = (out["data"] or {}).get("result")
    if not raw:
        return {"ok": False, "error": "execute_python 没有返回 result", "data": out["data"]}
    try:
        return {"ok": True, "error": None, "data": json.loads(raw)}
    except ValueError:
        return {"ok": False, "error": "result 不是 JSON：%s" % str(raw)[:200], "data": out["data"]}


# --------------------------------------------------------------------------
# in-SolidWorks chunks (pure ASCII: they travel over MCP as JSON and are
# executed by a different interpreter)
# --------------------------------------------------------------------------
MEASURE_CODE = r"""
import json as _j
_out = {"bodies": 0, "per_body": [], "union": None}

def _all():
    _b = doc.GetBodies2(0, True)
    return [] if _b is None else [_b[i] for i in range(len(_b))]

def _stat(b):
    _bx = b.GetBodyBox()
    _mp = b.GetMassProperties(1.0)
    return {"box_mm": [round(float(_bx[i]) * 1000.0, 6) for i in range(6)],
            "volume_mm3": round(float(_mp[3]) * 1.0e9, 6)}

def _fill():
    _bs = _all()
    _st = [_stat(b) for b in _bs]
    _out["bodies"] = len(_bs)
    _out["per_body"] = _st
    _out["volume_mm3"] = round(sum(x["volume_mm3"] for x in _st), 6)
    if _st:
        _out["bbox_mm"] = [min(x["box_mm"][0] for x in _st),
                           min(x["box_mm"][1] for x in _st),
                           min(x["box_mm"][2] for x in _st),
                           max(x["box_mm"][3] for x in _st),
                           max(x["box_mm"][4] for x in _st),
                           max(x["box_mm"][5] for x in _st)]

_fill()
_out["bodies_before"] = _out["bodies"]
_out["per_body_before"] = list(_out["per_body"])
if _out["bodies"] > 1:
    # Union is attempted only for a future overlapping-parts family: with the
    # sketch+extrude recipe the lumps are disjoint and SWBODYADD returns None.
    _tries = []
    _guard = 0
    while len(_all()) > 1 and _guard < 8:
        _guard += 1
        _bs = _all()
        try:
            _f = doc.FeatureManager.InsertCombineFeature(15903, _bs[0], _bs[1])
            _tries.append({"ret": "none" if _f is None else "feature",
                           "bodies_after": len(_all())})
        except Exception as _e:
            _tries.append({"ret": "exc:" + type(_e).__name__,
                           "bodies_after": len(_all())})
        if _tries[-1]["bodies_after"] > 1 and _tries[-1]["ret"] == "none":
            break
    _out["union"] = {"add_op": 15903, "tries": _tries,
                     "bodies_before": _out["bodies_before"],
                     "bodies_after": len(_all())}
    _fill()
result = _j.dumps(_out)
"""

EXPORT_CODE = r"""
import json as _j
import os as _o
_out = {"save": {}}

def _prop(_obj, _name):
    # The SolidWorks binding exposes API getters as properties (sw.GetDocuments
    # is a tuple), but a method would also be truthy -- accept both, and never
    # let the probe itself become the failure.
    try:
        _v = getattr(_obj, _name)
        return _v() if callable(_v) else _v
    except Exception as _e:
        return '?%s' % type(_e).__name__

# Which document is actually being saved.  Without this, a SaveAs3 that returns
# 1 leaves the single most useful fact out of the record: ret=1 is what
# SolidWorks says for a dozen different causes, and "the active document was
# somebody else's part" is the one that happened here first.
_out["doc"] = {"title": _prop(doc, "GetTitle"), "path": _prop(doc, "GetPathName")}

# AND how many documents are open around it.  A SaveAs3 that writes a header-only
# STEP is the one failure this stage cannot explain from its own evidence: the
# gate upstream measured 1 body with the right volume, the .prt saved fine, and
# then the .step came back 4,459 bytes with MANIFOLD_SOLID_BREP=0.  The one fact
# missing from that record was the document inventory -- SolidWorks had piled up
# open parts named solid.SLDPRT from earlier runs, and a live document owning the
# SaveAs3 target is the standing suspicion.  Costs nothing to record.
#
# Wrapped because ``sw`` is a name the HOST injects: if a future SolidWorks
# binding stops providing it, the lookup raises NameError when the argument is
# evaluated -- before _prop can swallow anything -- and that would take the whole
# export chunk down.  A probe must never become the failure it is probing for.
try:
    _docs = _prop(sw, "GetDocuments")
except Exception as _e:
    _docs = "?%s" % type(_e).__name__
if isinstance(_docs, (list, tuple)):
    _out["sw"] = {"documents": len(_docs),
                  "titles": [_prop(_x, "GetTitle") for _x in _docs]}
else:
    _out["sw"] = {"documents": None, "titles": [], "unreadable": str(_docs)[:80]}

for _key, _p in (("prt", __PRT__), ("step", __STEP__)):
    _info = {"path": _p,
             "dir_exists": _o.path.isdir(_o.path.dirname(_p)),
             "pre_bytes": (_o.path.getsize(_p) if _o.path.exists(_p) else None)}
    try:
        _ret = doc.SaveAs3(_p, 0, 1)
    except Exception as _e:
        _info["ret"] = "exc:" + type(_e).__name__ + ":" + str(_e)[:120]
        _out["save"][_key] = _info
        continue
    _info["ret"] = int(_ret)
    _info["bytes"] = _o.path.getsize(_p) if _o.path.exists(_p) else None
    _out["save"][_key] = _info
result = _j.dumps(_out)
"""


def _ascii_literal(text) -> str:
    """A python string literal that survives the trip (Windows path, no escapes)."""
    return repr(str(text).replace("\\", "/"))


async def _close_quiet(session, bus):
    """Close the part this stage created.  Housekeeping, never a failure.

    Without this, every run leaves one more open document in SolidWorks (13 were
    open after P0's probing) and the NEXT run's ``SaveAs3`` lands on a path a
    live document already owns.  Measured 2026-11-05: the re-run did succeed --
    but "it happened to work" is not a reason to keep the pile.
    """
    try:
        out = await _call(session, "close_document", {"save": False})
    except Exception as exc:                     # a broken close must not fail the run
        bus.emit("notice", level="warn",
                 message="[CAD] 关闭 SolidWorks 文档失败（不影响结果）：%s"
                         % (str(exc)[:120],))
        return False
    if not out["ok"]:
        bus.emit("notice", level="warn",
                 message="[CAD] 关闭 SolidWorks 文档未成功（不影响结果）：%s" % out["error"])
    return out["ok"]


# --------------------------------------------------------------------------
# the stage
# --------------------------------------------------------------------------
def _run_dir(path) -> Path:
    """The run directory, absolute -- because the next reader is another process.

    ``SaveAs3`` resolves a relative path against SolidWorks' working directory,
    not ours, so ``runs/x/cad/solid.SLDPRT`` simply does not exist as far as the
    CAD process is concerned: it returns 1, having written nothing, and the
    error says only "1".  Measured 2026-11-06 (knife 15).  The config layer also
    resolves, but this function is the boundary where the path stops being ours.
    """
    return Path(path).resolve()


async def run_stage(session, bus, spec, run_dir, names=None) -> dict:
    """Build, gate, export.  Returns ``{"rc", "step", "reason", "evidence"}``.

    ``session`` is an OPEN MCP session to the SolidWorks server (the caller owns
    it, so the same function is used by the CLI and the web runner and a test
    can hand in a fake).  Nothing is exported before the gate passes.

    The evidence file is written on BOTH paths -- a refusal has to leave behind
    the numbers it refused on, otherwise "CAD 阶段失败" is the only thing the
    next person can see.
    """
    run_dir = _run_dir(run_dir)
    cad_dir = run_dir / "cad"
    cad_dir.mkdir(parents=True, exist_ok=True)
    prt_path = cad_dir / PRT_NAME
    step_path = cad_dir / STEP_NAME
    evidence = {"stage": "cad", "spec_task": (spec or {}).get("task_type"),
                "run_dir": run_dir.as_posix(), "status": "started"}

    def finish(rc, reason=None, **extra):
        evidence.update({"status": "done" if rc == 0 else "failed", "rc": rc})
        if reason:
            evidence["reason"] = reason
        evidence.update(extra)
        try:
            (cad_dir / EVIDENCE_NAME).write_text(
                json.dumps(evidence, ensure_ascii=False, indent=2, default=str) + "\n",
                encoding="utf-8")
        except OSError:
            pass
        return {"rc": rc, "step": None if rc else step_path.as_posix(),
                "reason": reason, "evidence": evidence}

    try:
        wanted = plan(spec, names=names)
    except CadUnsupported as exc:
        bus.emit("cad.fail", where="plan", reason=str(exc), rc=CAD_RC)
        return finish(CAD_RC, str(exc))
    evidence["plan"] = {"family": wanted["family"],
                        "dims": wanted.get("dims") or {},
                        "label": wanted.get("label") or "",
                        "volume_mm3": wanted["volume_mm3"],
                        "bbox_mm": wanted["bbox_mm"]}
    tree = wanted.get("tree")
    n_steps = len(wanted["build"]) or (len(tree["features"]) if tree else 0)
    bus.emit("cad.start", family=wanted["family"], n_steps=n_steps,
             dims=wanted.get("dims") or {},
             volume_expected_mm3=round(wanted["volume_mm3"], 6))
    bus.emit("notice", message="[CAD] 建模 %s：%s"
             % (wanted["family"], wanted.get("label") or ""))

    # -------- build -----------------------------------------------------
    # ``created`` guards the cleanup below: before create_new_part there is no
    # document of ours, and closing "the active document" would close whatever
    # the user has open.
    created = False
    if tree:
        # Feature-tree family (knife 16): open a document, then ONE chunk
        # builds every feature and measures the result.  The recipe is data
        # (``cad_features``), not a sequence of MCP tool calls, because a
        # ring+plane tree expresses the tube in four lines while its tool-call
        # equivalent needs twelve and re-measures nothing.
        for step, (tool, args) in enumerate(TREE_PRELUDE):
            out = await _call(session, tool, args,
                              timeout=TIMEOUT_CONNECT if tool == "connect_solidworks"
                              else TIMEOUT_TOOL)
            if not out["ok"]:
                reason = "SolidWorks 第 %d 步 %s 失败：%s" % (step + 1, tool, out["error"])
                bus.emit("cad.fail", where="build", step=step + 1, tool=tool,
                         reason=reason, rc=CAD_RC)
                return finish(CAD_RC, reason, failed_step=tool)
            if tool == "create_new_part":
                created = True
        try:
            chunk = CADF.emit(tree)
        except CADF.TreeRefusal as exc:
            bus.emit("cad.fail", where="tree", reason=str(exc), rc=CAD_RC)
            if created:
                await _close_quiet(session, bus)
            return finish(CAD_RC, str(exc))
        m = await _kernel(session, chunk)
        data = dict(m["data"] or {})
        evidence["tree"] = {"name": tree.get("name"), "ops": data.get("ops"),
                            "expect": tree.get("expect")}
        if not m["ok"] or not data.get("ok"):
            reason = "特征树建模失败：%s" % (data.get("error") or m["error"])
            bus.emit("cad.fail", where="tree", reason=reason,
                     ops=data.get("ops"), rc=CAD_RC)
            if created:
                await _close_quiet(session, bus)
            return finish(CAD_RC, reason)
        bus.emit("cad.build", ok=True, n_steps=len(tree["features"]),
                 ops=data.get("ops"))
    else:
        for step, (tool, args) in enumerate(wanted["build"]):
            timeout = TIMEOUT_CONNECT if tool == "connect_solidworks" else TIMEOUT_TOOL
            out = await _call(session, tool, args, timeout=timeout)
            if not out["ok"]:
                reason = "SolidWorks 第 %d 步 %s 失败：%s" % (step + 1, tool, out["error"])
                bus.emit("cad.fail", where="build", step=step + 1, tool=tool,
                         reason=reason, rc=CAD_RC)
                if created:
                    await _close_quiet(session, bus)
                return finish(CAD_RC, reason, failed_step=tool)
            if tool == "create_new_part":
                created = True
        bus.emit("cad.build", ok=True, n_steps=len(wanted["build"]))

    # -------- gate 1-3 (measure) ----------------------------------------
    m = await _kernel(session, MEASURE_CODE)
    if not m["ok"]:
        reason = "量测失败：%s" % m["error"]
        bus.emit("cad.fail", where="measure", reason=reason, rc=CAD_RC)
        await _close_quiet(session, bus)
        return finish(CAD_RC, reason)
    measured = m["data"]
    verdict = gate(measured, wanted)
    evidence["measured"] = measured
    evidence["gate"] = verdict
    bus.emit("cad.gate", ok=verdict["ok"], bodies=verdict["bodies"],
             volume_mm3=verdict["volume_mm3"],
             volume_expected_mm3=round(verdict["volume_expected_mm3"], 6),
             volume_rel=verdict["volume_rel"],
             bbox_max_dev_mm=verdict["bbox_max_dev_mm"],
             checks=verdict["checks"], union=verdict["union"],
             lines=verdict["lines"])
    for line in verdict["lines"]:
        bus.emit("notice", message="[CAD] " + line)
    if not verdict["ok"]:
        failed = [k for k, v in verdict["checks"].items() if not v]
        reason = "几何闸门未通过（%s），拒绝导出 STEP —— 多块实体到 Abaqus 会拆成多个 cell，" \
                 "刚度矩阵出现刚体模态。" % "/".join(failed)
        if verdict["bodies"] > 1 and (verdict["union"] or {}).get("bodies_after", 1) > 1:
            reason += " 已尝试布尔合并（SWBODYADD=%d）但实体数仍为 %d：这些块互不相交，" \
                      "合并无法把它们变成一个连通实体。" % (
                          15903, (verdict["union"] or {}).get("bodies_after"))
        bus.emit("cad.fail", where="gate", reason=reason,
                 checks=verdict["checks"], rc=CAD_RC)
        await _close_quiet(session, bus)
        return finish(CAD_RC, reason, failed_checks=failed)

    # -------- export (only now) -----------------------------------------
    # Share the same STEP readback verifier as the interactive full/incremental
    # paths. Do not hand a wrong but syntactically valid file to the solver.
    import step_handover as HO
    import sw_rebuild as RB
    staged = HO.new_stage(cad_dir)
    if prt_path.is_file():
        evidence["previous_native_backup"] = HO.backup_native(prt_path, cad_dir)
    e = await HO.execute_export(session, prt_path, staged, measured, _kernel, RB._export_chunk, step_counts)
    exd = e.get("data") or {}
    save = exd.get("save") or {}
    step_info = save.get("step") or {}
    prt_info = save.get("prt") or {}
    inventory = exd.get("sw") or {"documents": len(exd.get("open_docs") or []),
                                 "titles": [d.get("title") for d in exd.get("open_docs") or []]}
    evidence["export"] = {"doc": exd.get("doc"), "sw": inventory,
                          "prt": prt_info, "step": step_info}
    evidence["export_details"] = exd
    counts = step_counts(staged) if staged.is_file() else {"solids": 0, "manifold_solid_brep": 0}
    evidence["step_geometry"] = counts
    proof = dict(exd.get("handover") or {}, stage=staged.as_posix())
    evidence["handover"] = proof
    if counts.get("solids") == 0:
        reason = "STEP 里没有任何实体几何（MANIFOLD_SOLID_BREP=0、BREP_WITH_VOIDS=0）或导出失败"
        reason += "；保存时 SolidWorks 开着 %s 份文档（%s）" % (inventory.get("documents"), inventory.get("titles"))
        bus.emit("cad.fail", where="step_content", reason=reason, counts=counts, rc=CAD_RC)
        return finish(CAD_RC, reason)
    error = HO.verify_export(staged, measured, exd, counts)
    if (error or not e.get("ok") or exd.get("open_modified") or exd.get("evict_failed")
            or any(info.get("ret") != 0 or not info.get("bytes") for info in (step_info, prt_info))):
        reason = "STEP 导出/交接失败：" + str(error or e.get("error") or save)
        bus.emit("cad.fail", where="export", reason=reason, rc=CAD_RC)
        return finish(CAD_RC, reason)
    digest = proof["sha256"]

    # -------- geometry health report ------------------------------------
    # The gate above answers "is this the part we asked for".  This answers the
    # next question -- "what does it cost to mesh, and with what" -- and it is
    # recorded even when the answer is uncomfortable: a 2.5 mm skin on a 1 m
    # tube needs 0.83 mm tets (~7.6e7 elements), which is a geometry fact that
    # decides the next stage and must not live in anyone's memory.  A refusal
    # here is a NEW failure class the content gate cannot see (a half-written
    # body: MANIFOLD_SOLID_BREP=1 with 3 faces).
    geo = GR.build(measured=measured,
                   expect={"volume_mm3": wanted["volume_mm3"],
                           "volume_tol_pct": TOL_VOLUME * 100.0,
                           "bbox_mm": wanted["bbox_mm"],
                           "bbox_tol_mm": TOL_BOX_MM},
                   step=dict(counts, bytes=step_info["bytes"]),
                   tree=tree, spec=spec)
    evidence["geometry"] = geo
    bus.emit("cad.geometry", verdict=geo["verdict"], solids=geo["solids"],
             faces=geo["faces"], min_wall_mm=geo["min_wall_mm"],
             thin_ratio=geo["thin_ratio"], advice=geo["advice"],
             lines=geo["lines"])
    for line in geo["lines"]:
        bus.emit("notice", message="[几何] " + line)
    if geo["verdict"] == "refuse":
        reason = "几何体检未通过：" + "；".join(geo["reasons"])
        bus.emit("cad.fail", where="geometry_report", reason=reason,
                 reasons=geo["reasons"], rc=CAD_RC)
        await _close_quiet(session, bus)
        return finish(CAD_RC, reason, failed_checks=list(geo["gates"]))
    try:
        HO.publish(staged, step_path, proof)
    except (OSError, ValueError) as exc:
        return finish(CAD_RC, "STEP publication failed: " + str(exc))
    evidence["step"] = {"path": step_path.as_posix(), "bytes": step_info["bytes"],
                        "sha256": digest,
                        # Measured 2026-11-05: two exports of the SAME geometry
                        # differ (18354 B / 18355 B, different digests) because
                        # AP203 writes the export timestamp into FILE_NAME.  A
                        # reproducibility check must therefore compare volume and
                        # bbox, never this hash.
                        "hash_stable": False,
                        "native_sldprt": prt_path.as_posix() if prt_info.get("ret") == 0 else None}
    bus.emit("cad.export", step=step_path.as_posix(), bytes=step_info["bytes"],
             sha256=digest)
    bus.emit("notice", message="[CAD] STEP 已导出 %s（%.1f KB，sha256 %s...）"
             % (step_path.name, step_info["bytes"] / 1024.0, digest[:12]))
    bus.emit("cad.done", step=step_path.as_posix(), volume_mm3=verdict["volume_mm3"],
             bodies=verdict["bodies"])
    await _close_quiet(session, bus)
    return finish(0)


def step_for(run_dir) -> Path:
    """Where run_stage puts the handover file (single source, used by P3 wiring)."""
    return _run_dir(run_dir) / "cad" / STEP_NAME


def step_counts(path) -> dict:
    """Entity counts in a STEP file: how many solids, shells and faces.

    ``ret == 0`` plus ``bytes > 0`` is what the SolidWorks API promises, and on
    2026-11-06 that is all it delivered -- a 4,459-byte file with a valid
    header, a valid footer and no geometry at all (``MANIFOLD_SOLID_BREP=0``).
    The number of solids is the one fact worth counting before the file is
    handed to Abaqus, because "one merged solid" is the whole point of this
    stage and an empty file is not a solid.

    ``latin-1`` on purpose: the file is ASCII in principle, but the header
    carries a timestamp and a local path, and decoding it as the machine's code
    page raised on byte 0xaa the first time this was tried (gbk).
    """
    # A solid WITH INTERNAL VOIDS is a different STEP entity: the exporter
    # writes it as BREP_WITH_VOIDS, never as MANIFOLD_SOLID_BREP.  Measured
    # 2026-11-11 (case 1, the square-tube frame): base plate + four 40x40x4
    # posts + top plate built as ONE body -- the build measured bodies=1 --
    # and its STEP reads MANIFOLD_SOLID_BREP=0, BREP_WITH_VOIDS=1,
    # CLOSED_SHELL=9.  The four sealed square bores are the voids.  Counting
    # only the manifold form called a correct single solid "not a part" and
    # failed a turn that was already built and gated.  Both forms are one
    # solid, so ``solids`` sums them; the raw counts stay visible so an
    # evidence reader can still tell which form the exporter chose.
    try:
        text = Path(path).read_bytes().decode("latin-1")
    except OSError:
        return {"manifold_solid_brep": 0, "brep_with_voids": 0, "solids": 0,
                "closed_shell": 0, "advanced_face": 0}
    manifold = text.count("MANIFOLD_SOLID_BREP")
    voided = text.count("BREP_WITH_VOIDS")
    return {"manifold_solid_brep": manifold,
            "brep_with_voids": voided,
            "solids": manifold + voided,
            "closed_shell": text.count("CLOSED_SHELL"),
            "advanced_face": text.count("ADVANCED_FACE")}


def file_size(path) -> int:
    try:
        return os.path.getsize(str(path))
    except OSError:
        return 0
