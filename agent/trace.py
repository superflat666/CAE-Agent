#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Structured step logging for the minimal CAE agent (phase 3).

Two outputs:
  1. one screen line per tool call  -> fmt_line(...)
  2. JSONL trace file (per step)    -> class Tracer

Line format:  [03] run_python      args=312B   4.2s  ->  1.1KB  ok=True
"""

from __future__ import annotations

import datetime
import json


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def fmt_bytes(n: int) -> str:
    if n < 1024:
        return "%dB" % n
    if n < 1024 * 1024:
        return "%.1fKB" % (n / 1024.0)
    return "%.1fMB" % (n / (1024.0 * 1024.0))


def fmt_line(step: int, tool: str, args_bytes: int, elapsed: float,
             result_bytes: int, ok: bool, tag: str = "") -> str:
    """One screen line per tool call (roadmap requirement b-3)."""
    name = tool + ("(BLOCKED)" if tag == "BLOCKED" else "")
    return "[%02d] %-22s args=%-7s %6.1fs  ->  %-8s ok=%s" % (
        step, name, fmt_bytes(args_bytes), elapsed, fmt_bytes(result_bytes), ok)


class Tracer:
    """Append-only JSONL trace: one line per step + one summary line."""

    def __init__(self, path) -> None:
        self.path = str(path)
        self._fh = open(self.path, "a", encoding="utf-8")

    def record(self, **fields) -> None:
        fields.setdefault("ts", now_iso())
        self._fh.write(json.dumps(fields, ensure_ascii=False, default=str) + "\n")
        self._fh.flush()

    def tool_step(self, step: int, tool: str, args, args_bytes: int, elapsed: float,
                  result_bytes: int, ok: bool, tag: str, short_result: str) -> None:
        self.record(type="tool", step=step, tool=tool, args=args,
                    args_bytes=args_bytes, elapsed=round(elapsed, 2),
                    result_bytes=result_bytes, ok=ok, tag=tag,
                    short_result=short_result)

    def llm_step(self, step: int, finish_reason: str, tokens_in, tokens_out) -> None:
        self.record(type="llm", step=step, finish_reason=finish_reason,
                    tokens_in=tokens_in, tokens_out=tokens_out)

    def summary(self, **fields) -> None:
        fields["type"] = "summary"
        self.record(**fields)

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass
