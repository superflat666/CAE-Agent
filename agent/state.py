#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Workflow state bus + on-disk checkpoint (roadmap phase 5, knife 1).

The workflow engine keeps ONE plain JSON-able dict as the data bus between
stations (the roadmap "global State"): task_card / model_ref / mesh_report /
bc_summary / job / result_summary / artifacts[] / retry{} / flags{} / history.
Large binary products (ODB, .sim, ...) only ever appear as PATH references.

Every station boundary persists the dict to ``<run_dir>/state.json`` with an
atomic write (tmp file + fsync + os.replace), so a crash -- or a pause at a
human-confirmation gate -- never leaves a half-written checkpoint behind.
Saving is best-effort at the caller level: a failed save is a warning, never
a reason to abort a run.

Pure logic: no MCP, no LLM, no CAE.  Keep it ASCII.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

SCHEMA_VERSION = 1
STATE_NAME = "state.json"


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def new_state(run_id, task_text, run_dir, engine="workflow", source=None):
    """A fresh state dict (schema >= 1)."""
    return {
        "schema": SCHEMA_VERSION,
        "engine": engine,
        "run_id": run_id,
        "task_text": task_text,
        "run_dir": Path(run_dir).as_posix(),
        "created": now_iso(),
        "updated": None,
        "source": source,
        "node": None,           # last station entered
        "node_done": False,     # did that station exit cleanly?
        "node_next": None,      # hop recorded on exit (resume target)
        "node_retries": {},     # per-station self-correction budget usage
        "step": 0,              # global tool-call counter (console [NN])
        "task_card": None,
        "model_ref": None,
        "mesh_report": None,
        "bc_summary": None,
        "job": None,
        "result_summary": None,
        "report": None,
        "diagnosis": None,
        "artifacts": [],        # [{"name":..., "path":..., "bytes":...}]
        "retry": {"parse": 0, "mesh": 0, "solve": 0},
        "flags": {"hitl_A": None, "hitl_B": None, "hitl_C": None},
        # Knife 5: where the CURRENT card came from, and the edit trail behind it.
        # `source` keeps the first request's origin; these two are what a reader
        # needs to answer "was this the card the user typed, or the one they
        # patched?".  Optional on purpose (SCHEMA_VERSION stays 1).
        "source_now": None,
        "revisions": [],
        # Knife 5: the reviewer's edit loop has THREE independent budgets, so they
        # are counted apart (see the revise branch in cae_agent):
        #   rounds     -- edits actually applied.  The only one the human sees, and
        #                 the only one a real change spends.
        #   patch_fail -- the model could not turn the note into a valid edit
        #                 (garbage JSON, unknown field, unit mismatch, out of range).
        #   noop       -- the note changed nothing: a question, or a restatement of
        #                 the value the card already shows.
        # Folding these into one counter is what lets two LLM hiccups burn the
        # reviewer's budget and leave them holding the original card with no idea
        # why.  Optional key on purpose (SCHEMA_VERSION stays 1).
        "revise": {"rounds": 0, "patch_fail": 0, "noop": 0},
        # Environment fingerprint (knife 3.5). Optional on purpose: SCHEMA_VERSION
        # stays 1 so every pre-3.5 checkpoint still loads and --resume works.
        # Readers must use (wf.get("env") or {}).
        "env": None,
        # Knife 7: the three-level mesh study.  Lives in the checkpoint, not in a
        # memory object, because every station saves state -- that is what lets a
        # resume land on "level 2, retry 3" exactly instead of restarting the loop.
        # Shape: {"tags": [...], "index": 0, "phase": "mesh"|"solve"|"done",
        #         "reference": "M2", "rows": {...}, "verdict": {...},
        #         "family_restarts": 0}
        "study": None,
        "history": [],          # [{"node", "status", "elapsed_s", "detail", "ts"}]
        "notes": [],
    }


def state_path(run_dir):
    return Path(run_dir) / STATE_NAME


def save_state(state, run_dir):
    """Atomic checkpoint write.  Raises OSError/ValueError on failure."""
    path = state_path(run_dir)
    tmp = path.with_name(STATE_NAME + ".tmp")
    state["updated"] = now_iso()
    blob = json.dumps(state, ensure_ascii=False, indent=2, default=str)
    with open(str(tmp), "w", encoding="utf-8") as fh:
        fh.write(blob)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(str(tmp), str(path))
    return path


def load_state(run_dir):
    """Load + schema-check a checkpoint.  Raises OSError/ValueError."""
    path = state_path(run_dir)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("state.json is not a JSON object")
    version = raw.get("schema")
    if version != SCHEMA_VERSION:
        raise ValueError("state.json schema %r != %r (incompatible checkpoint)"
                         % (version, SCHEMA_VERSION))
    return raw
