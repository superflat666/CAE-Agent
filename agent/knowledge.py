#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Knowledge backflow: what a finished run teaches the NEXT one (knife 5).

The rule that the whole module is built around
---------------------------------------------
A knowledge base can reach a user in two ways, and only one of them is safe:

  * as TEXT a human reads -- "同规格历史 3 次，KT_gross 3.01105~3.01106",
    "上次这个几何用了 7092 单元/36457 节点".  Useful, harmless, and the reason
    the feature exists.
  * as a NUMBER a gate judges -- a criteria reference, a mesh recipe, a
    verification anchor.  This is where it poisons the run: a stored value that
    came from a previous SELF-calibration gets re-used as if it were knowledge
    about the physics, every later run agrees with it, and the pipeline becomes
    very confident and very wrong.

So: the knowledge base feeds `payload["lines"]` and `archive.json` and nothing
else.  There are assertions in ``workflow_selftest.py`` that fail if a card, a
criteria block, a verification level or a mesh recipe ever starts to move when
the knowledge base changes.

What is deliberately NOT stored
------------------------------
``card["criteria"]``, the L2 convergence evidence, ``CALIBRATION`` /
``PLATE_CALIBRATION``, ``_calibration_state`` / ``_effective_recipe`` and the L4
``reused`` cache are all numbers that exist to be CONSUMED.  Copying them into a
database creates a second source of truth that nobody re-validates.  We store
what a run OBSERVED (inputs, mesh actually used, measured metrics, verdict text)
and never what a run EXPECTED.

Also excluded, because their numbers are not evidence:
  * injected runs (``CAE_AGENT_INJECTION``) -- a simulated fault teaches nothing
    about the real behaviour of the model;
  * deviation runs (status != done) -- the numbers are known-wrong, and averaging
    them into a range would corrupt the range.

Storage
-------
``<kb>/runs.jsonl``   one record per eligible run, append-only, never rewritten.
``<kb>/index.json``   derived aggregate keyed by the 4-segment key below.
Same key twice -> the aggregate's ``count`` rises and the metrics range widens;
the JSONL keeps both rows (history is not editable).

The key has FIVE segments on purpose:
    task_type | geometry+seed | LOAD | material identity | mesh recipe
``task_spec.plate_signature`` is the natural geometry key, but it does NOT
include the material -- a steel plate and an aluminium plate with the same
picture share that string.  Keying on it alone would have merged them and
published "KT 3.011 (steel)" as the history of an aluminium run.

The LOAD is its own segment for the same reason, and the 2026-10-26 acceptance
runs are the proof: R4 (sigma = 20 MPa) and R5 (sigma = 10 MPa) share geometry,
material and mesh exactly.  KT is dimensionless and identical in both; U3 doubles.
Merged into one entry they would publish "U3_MIN -5.44e-4 ~ -2.72e-4" as the
history of ONE experiment, i.e. a range that is really two different questions.
"Same picture, heavier load" is not a repeated measurement.

CLI
---
    python agent/knowledge.py --list
    python agent/knowledge.py --show plate_hole
    python agent/knowledge.py --dir D:/some/other/kb --list
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import state as st          # noqa: E402
import task_spec as TS      # noqa: E402

JSONL = "runs.jsonl"
INDEX = "index.json"
ENV_DIR = "CAE_AGENT_KNOWLEDGE_DIR"

#: Recipe fields that describe the MESH that produced the numbers.  A different
#: mesh means different numbers, so it belongs in the key rather than in a
#: footnote: "the same plate, meshed differently" is not a repeated experiment.
_RECIPE_KEYS = ("elem_type", "technique", "algorithm", "seed", "seed_arc",
                "seed_scale", "arc_scale", "arc_refine")


def default_dir():
    return Path(os.environ.get(ENV_DIR) or (ROOT / "knowledge"))


# --------------------------------------------------------------------------
# record building
# --------------------------------------------------------------------------
def _geometry(spec):
    """Geometry + seeds, WITHOUT the material (see the module docstring)."""
    spec = spec or {}
    if spec.get("task_type") == TS.PLATE:
        return TS.plate_signature(spec) or "?"
    return "edge=%g" % float(spec.get("edge") or 0)


def _material(spec):
    mat = (spec or {}).get("material") or {}
    try:
        return "%s:E=%.6g,nu=%.4g,rho=%.6g" % (
            mat.get("name") or "custom", float(mat.get("E") or 0),
            float(mat.get("nu") or 0), float(mat.get("rho") or 0))
    except (TypeError, ValueError):
        return "?"


def _load(spec):
    """What the model was pulled with.  Part of the key -- see the docstring."""
    spec = spec or {}
    if spec.get("task_type") == TS.PLATE:
        return "sigma=%g" % float(spec.get("sigma") or 0)
    return "pressure=%g" % float(spec.get("pressure") or 0)


def _recipe(wf):
    """The mesh that actually ran -- from the JOB record, not from the card.

    ``task_card`` holds what was REQUESTED; after a repair the two differ, and
    the numbers belong to the repaired mesh.  ``wf["job"]["recipe"]`` is written
    at submit time, which is the only place that knows.
    """
    recipe = ((wf.get("job") or {}).get("recipe")) or {}
    out = {}
    for key in _RECIPE_KEYS:
        if key in recipe:
            out[key] = recipe[key]
    if not out:      # very old checkpoint: fall back to the card's mesh plan
        plan = ((wf.get("task_card") or {}).get("mesh_plan")) or {}
        out = dict((k, plan[k]) for k in ("elem_type", "seed", "seed_arc") if k in plan)
    return out


def dedupe_key(task_type, geometry, load, material, recipe):
    blob = json.dumps({"t": task_type, "g": geometry, "l": load,
                       "m": material, "r": recipe},
                      sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
    return "%s|%s|%s" % (task_type or "?", digest, material.split(":")[0])


def metrics_of(wf):
    """Measured numbers only, flattened to {name: value} (no booleans, no text).

    Every key carries its unit in the name, which is the only safe way to put
    the cube's SI values (``max_U_m`` in metres) next to the plate's mm/MPa
    ones in the same row.  The cube keys were missing until knife 10, so all 22
    rows in ``runs.jsonl`` were plate runs -- a whole task family had never
    reached the knowledge base and nothing said so.
    """
    rs = wf.get("result_summary") or {}
    raw = rs.get("raw") or {}
    out = {}
    for key in ("KT_gross", "KT_net", "U3_MIN_mm", "ip_mises_max_MPa",
                "ip_s11_max_MPa", "max_U_mm", "s11_nodal_avg_max_MPa",
                "MISES_MAX", "U_MAX", "max_mises_Pa", "max_U_m"):
        val = raw.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            out[key] = float(val)
    return out


def _final_status(wf, given=None):
    """The run's verdict, resolved from wherever it is authoritative.

    ``wf["status"]`` is stamped by ``_finish()`` -- i.e. AFTER the station chain,
    which means it is still empty inside N11.  Reading only that field made every
    backflow silently skip with "状态是 ?", which is why the caller may pass the
    verdict it already computed, and why there is a fallback to result_summary.
    """
    status = str(given or wf.get("status") or "")
    if status:
        return status
    rs = wf.get("result_summary") or {}
    if rs.get("status") == "DEVIATION":
        return "deviation"
    if rs.get("raw") or rs.get("metrics"):
        return "done"
    return ""


def build_record(wf, kb=None, final_status=None):
    """(record, skip_reason).  Exactly one of them is None.

    Skip rules are checked here rather than at the call site so no caller can
    forget them: a simulated run and a deviation run both look perfectly
    well-formed from the outside.
    """
    wf = wf or {}
    sim = wf.get("simulation") or {}
    if sim.get("injected") or sim.get("simulated"):
        return None, "本次是故障注入演练（[SIMULATED]），不能进知识库"
    status = _final_status(wf, final_status)
    if status != "done":
        return None, "本次运行状态是 %s，数字不作数，不能进知识库" % (status or "?")
    card = wf.get("task_card") or {}
    spec = card.get("params") or {}
    if not spec:
        return None, "没有任务卡，无法确定规格"
    geometry, material = _geometry(spec), _material(spec)
    load = _load(spec)
    recipe = _recipe(wf)
    metrics = metrics_of(wf)
    if not metrics:
        return None, "没有可复现的观测量（result_summary.raw 为空）"
    rec = {
        "key": dedupe_key(spec.get("task_type"), geometry, load, material, recipe),
        "task_type": spec.get("task_type"),
        "geometry": geometry,
        "load": load,
        "material": material,
        "recipe": recipe,
        "params": dict((k, v) for k, v in spec.items() if k != "material"),
        "metrics": metrics,
        "status": status,
        "verdict": ((wf.get("result_summary") or {}).get("verification") or {}).get("summary")
                   or ((wf.get("result_summary") or {}).get("status")),
        # mesh_report calls them `elements` / `nodes` (they are counts).
        "element_count": (wf.get("mesh_report") or {}).get("elements"),
        "node_count": (wf.get("mesh_report") or {}).get("nodes"),
        "run_id": wf.get("run_id"),
        "run_dir": wf.get("run_dir"),
        "ts": st.now_iso(),
        "git": ((wf.get("env") or {}).get("host") or {}).get("git"),
    }
    return rec, None


# --------------------------------------------------------------------------
# storage (best effort: a knowledge base must never fail a run)
# --------------------------------------------------------------------------
def _read_index(kb):
    try:
        return json.loads((Path(kb) / INDEX).read_text(encoding="utf-8"))
    except Exception:
        return {"version": 1, "entries": {}}


def _merge(entry, rec):
    entry = dict(entry or {})
    entry["count"] = int(entry.get("count") or 0) + 1
    entry["first_ts"] = entry.get("first_ts") or rec["ts"]
    entry["last_ts"] = rec["ts"]
    entry["task_type"] = rec["task_type"]
    entry["geometry"] = rec["geometry"]
    entry["load"] = rec.get("load")
    entry["material"] = rec["material"]
    entry["recipe"] = rec["recipe"]
    entry["metrics"] = rec["metrics"]
    if rec.get("element_count"):
        entry["element_count"] = rec["element_count"]
    if rec.get("node_count"):
        entry["node_count"] = rec["node_count"]
    span = dict(entry.get("metrics_span") or {})
    for key, val in (rec["metrics"] or {}).items():
        lo, hi = span.get(key) or (val, val)
        span[key] = [min(float(lo), float(val)), max(float(hi), float(val))]
    entry["metrics_span"] = span
    entry["runs"] = (list(entry.get("runs") or []) + [rec.get("run_id")])[-8:]
    return entry


def absorb(wf, kb=None, final_status=None):
    """Write one finished run into the knowledge base.  Never raises.

    Returns the block that goes into ``archive.json`` -- a record of what
    happened, including WHY nothing was written, because "the knowledge base is
    empty" is otherwise indistinguishable from "the hook is broken".
    """
    kb = Path(kb or default_dir())
    rec, skip = build_record(wf, final_status=final_status)
    if rec is None:
        return {"written": False, "reason": skip, "kb": kb.as_posix()}
    try:
        kb.mkdir(parents=True, exist_ok=True)
        with (kb / JSONL).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        idx = _read_index(kb)
        entries = idx.setdefault("entries", {})
        entries[rec["key"]] = _merge(entries.get(rec["key"]), rec)
        entries[rec["key"]]["key"] = rec["key"]   # the dict key is not inside the value
        entries[rec["key"]]["key"] = rec["key"]   # the dict key is not inside the value
        idx["version"] = idx.get("version") or 1
        idx["updated"] = rec["ts"]
        tmp = kb / (INDEX + ".tmp")
        tmp.write_text(json.dumps(idx, ensure_ascii=False, indent=2, default=str),
                       encoding="utf-8")
        tmp.replace(kb / INDEX)
    except Exception as exc:            # disk full, permissions, concurrent write
        return {"written": False, "reason": "知识库写入失败：%s" % exc,
                "kb": kb.as_posix(), "key": rec["key"]}
    return {"written": True, "key": rec["key"], "kb": kb.as_posix(),
            "count": entries[rec["key"]]["count"],
            "metrics": rec["metrics"]}


# --------------------------------------------------------------------------
# read side (display only -- see the module docstring)
# --------------------------------------------------------------------------
def lookup(spec, kb=None):
    """The aggregate entry for this spec's geometry+material, or None."""
    spec = spec or {}
    kb = Path(kb or default_dir())
    idx = _read_index(kb)
    geometry, material = _geometry(spec), _material(spec)
    load = _load(spec)
    best = None
    for entry in (idx.get("entries") or {}).values():
        if entry.get("task_type") != spec.get("task_type"):
            continue
        if (entry.get("geometry") != geometry or entry.get("material") != material
                or entry.get("load") != load):
            continue
        # A different mesh is a different experiment, but it is still worth
        # saying so -- reported as a separate line, never merged into the range.
        if best is None or int(entry.get("count") or 0) > int(best.get("count") or 0):
            best = dict(entry)
    return best


def card_lines(entry):
    """One or two plain sentences for the confirmation card's `lines` list."""
    if not entry:
        return []
    out = []
    n = int(entry.get("count") or 0)
    if n <= 0:
        return []
    span = entry.get("metrics_span") or {}
    bits = []
    for key in ("KT_gross", "U3_MIN_mm", "MISES_MAX", "U_MAX"):
        if key in span:
            lo, hi = span[key]
            bits.append("%s %.6g~%.6g" % (key, lo, hi) if lo != hi
                        else "%s %.6g" % (key, lo))
    out.append("历史参考（仅供参考，不参与判据）：同规格已跑过 %d 次，%s"
               % (n, "；".join(bits) if bits else "无观测量"))
    if entry.get("element_count"):
        out.append("历史网格：%s 单元 / %s 节点"
                   % (entry.get("element_count"), entry.get("node_count") or "?"))
    return out


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _fmt_entry(entry):
    span = entry.get("metrics_span") or {}
    metrics = ", ".join("%s %.7g~%.7g" % (k, v[0], v[1]) if v[0] != v[1]
                        else "%s %.7g" % (k, v[0]) for k, v in sorted(span.items()))
    return ("%-34s x%-3d %s\n    geometry=%s\n    load=%s\n    material=%s\n    %s"
            % (entry.get("key"), int(entry.get("count") or 0),
               entry.get("last_ts") or "?", entry.get("geometry"),
               entry.get("load") or "?", entry.get("material"),
               metrics or "(no metrics)"))


def main(argv=None):
    ap = argparse.ArgumentParser(description="inspect the CAE agent knowledge base")
    ap.add_argument("--dir", default=None, help="knowledge directory (default: %s)"
                                               % default_dir())
    ap.add_argument("--list", action="store_true", help="list every aggregate entry")
    ap.add_argument("--show", default=None, metavar="TASK_TYPE",
                    help="show entries for one task type")
    ap.add_argument("--backfill", nargs="+", metavar="RUN_DIR", default=None,
                    help="absorb finished runs from their archived state.json.  This "
                         "is how a base is rebuilt on a new machine, and how a run "
                         "made before the hook existed still teaches something.  "
                         "Refuses anything that is not status=done.")
    ap.add_argument("--raw", action="store_true", help="also print every stored record")
    args = ap.parse_args(argv)
    kb = Path(args.dir or default_dir())
    idx = _read_index(kb)
    entries = sorted((idx.get("entries") or {}).values(),
                     key=lambda e: (e.get("task_type") or "", -int(e.get("count") or 0)))
    if args.backfill:
        for d in args.backfill:
            path = Path(d) / "state.json"
            try:
                wf = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                print("[backfill] %s -> skipped (%s)" % (d, exc))
                continue
            out = absorb(wf, kb)
            print("[backfill] %s -> %s" % (
                d, ("written " + str(out.get("key"))) if out.get("written")
                else ("skipped: %s" % out.get("reason"))))
        idx = _read_index(kb)
        entries = sorted((idx.get("entries") or {}).values(),
                         key=lambda e: (e.get("task_type") or "",
                                        -int(e.get("count") or 0)))
    if args.show:
        entries = [e for e in entries if e.get("task_type") == args.show]
    print("knowledge dir: %s" % kb.as_posix())
    print("index updated: %s   entries: %d"
          % (idx.get("updated") or "-", len(idx.get("entries") or {})))
    if not entries:
        print("(nothing recorded -- a clean run writes one entry at N11)")
        return 0
    for entry in entries:
        print("")
        print(_fmt_entry(entry))
    if args.raw:
        print("\n---- runs.jsonl ----")
        path = kb / JSONL
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
