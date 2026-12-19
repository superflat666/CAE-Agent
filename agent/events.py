#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Structured event bus shared by the CLI and the web UI.

The agent core (cae_agent.py) publishes plain-dict events; sinks consume them:

  * ConsoleSink -- reproduces the phase-3 CLI console text (regression safety)
  * JsonlSink   -- appends one JSON line per event (web archive, future history)
  * (web UI)    -- RunManager subscribes a broadcast sink that feeds SSE

Envelope fields present on every event: seq (1-based, per bus), ts, run_id, type.
A broken sink must never kill a run -- emit() swallows sink exceptions.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from trace import fmt_line


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def clip(text, limit=8000) -> str:
    """Bound a display string while keeping a visible marker."""
    if text is None:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + "...(clipped %d chars)" % (len(text) - limit)


def describe_exception(exc, limit=600) -> str:
    """Readable description of an exception, unwrapping ExceptionGroups.

    anyio task groups (the MCP stdio transport, sse-starlette) wrap the real
    failure in an ExceptionGroup, whose str() is just "unhandled errors in a
    TaskGroup (1 sub-exception)" -- useless in a UI log.  This walks the group
    tree and reports every distinct leaf as "Type: message".
    """
    leaves = []
    try:                                # Python >= 3.11 (base exceptions included)
        group_cls = BaseExceptionGroup
    except NameError:                   # pragma: no cover
        group_cls = ()

    def walk(err):
        if isinstance(err, group_cls):
            for sub in err.exceptions:
                walk(sub)
            return
        # `str(httpx.ReadTimeout(""))` is the empty string, so "%s: %s" printed
        # a bare "ReadTimeout: " with nothing after it -- measured 2026-11-24
        # in the batch log and in the web turn card, where the reader could not
        # tell a timeout from a refusal.  repr() always carries the type and the
        # args, so it is the fallback, never the default.
        item = "%s: %s" % (type(err).__name__, str(err) or repr(err))
        if item not in leaves:
            leaves.append(item)

    walk(exc)
    if not leaves:
        leaves.append("%s: %s" % (type(exc).__name__, exc or repr(exc)))
    text = "; ".join(leaves)
    if isinstance(exc, group_cls) and leaves:
        text = "ExceptionGroup -> " + text
    return clip(text, limit)


class EventBus:
    def __init__(self, run_id, start_seq=0):
        self.run_id = run_id
        self._seq = int(start_seq)
        self._sinks = []

    @property
    def seq(self):
        return self._seq

    def subscribe(self, sink):
        self._sinks.append(sink)

    def emit(self, type_, **fields) -> dict:
        self._seq += 1
        event = {"seq": self._seq, "ts": now_iso(), "run_id": self.run_id, "type": type_}
        event.update(fields)
        for sink in list(self._sinks):
            try:
                sink(event)
            except Exception:
                pass  # never let a broken sink kill the run
        return event


class ConsoleSink:
    """Byte-for-byte phase-3 CLI console text, driven by structured events."""

    def __call__(self, event) -> None:
        typ = event.get("type")
        if typ == "bridge.alive":
            print("[init] bridge alive", flush=True)
        elif typ == "bridge.dead":
            if event.get("where") == "startup":
                print("[fatal] Abaqus bridge not reachable at %s"
                      % event.get("endpoint", "127.0.0.1:48152"), flush=True)
            else:
                print("[fatal] bridge unreachable -> restart Plug-ins > Abaqus MCP > "
                      "Stop/Start Socket Bridge", flush=True)
        elif typ == "init.tools":
            print("[init] %d MCP tools: %s" % (event.get("n_tools", 0),
                                               ", ".join(event.get("tools") or [])), flush=True)
        elif typ == "tool.finished":
            print(fmt_line(event.get("step", 0), event.get("tool", "?"),
                           event.get("args_bytes", 0), event.get("elapsed_s", 0.0),
                           event.get("result_bytes", 0), event.get("ok", False),
                           event.get("tag") or ""), flush=True)
        elif typ == "final":
            print("\n=== FINAL ANSWER ===\n%s\n====================" % (event.get("content") or ""),
                  flush=True)
        elif typ == "run.summary" and event.get("status") == "max_steps":
            print("[warn] max steps (%d) reached without a final answer" % event.get("steps", 0),
                  flush=True)
        elif typ == "notice":
            print(event.get("message", ""), flush=True)
        elif typ == "cad.fail":
            # Knife 14.  The reason travels with the event so the console line and
            # the web log are the same sentence; a bare "CAD 阶段失败" was what made
            # the P0 failures hard to place.
            print("[error] cad(%s): %s" % (event.get("where", "?"),
                                           event.get("reason", "?")), flush=True)
        elif typ == "error":
            print("[error] %s: %s" % (event.get("where", "?"), event.get("message", "?")),
                  flush=True)


class JsonlSink:
    """Append every event as one JSON line; flush per event (crash-safe)."""

    def __init__(self, path):
        self._fh = open(str(path), "a", encoding="utf-8")

    def __call__(self, event) -> None:
        self._fh.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        self._fh.flush()

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass
