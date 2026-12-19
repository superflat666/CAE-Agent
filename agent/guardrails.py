#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Client-side hard guardrails for the minimal CAE agent (phase 3).

Single policy entry point:  screen_tool_call(name, args) -> None | (verdict, msg)
    verdict "BLOCK" -> refuse the call, feed msg back to the model
    verdict "WARN"  -> allow, prefix the msg to the tool result

Why these rules exist (all learned the hard way, see project memory):
  * submit_job (MCP tool) calls job.waitForCompletion() -> freezes the kernel
    bridge for ~25 min. Use non-blocking job.submit() + .sta polling instead.
  * The Abaqus kernel is Python 2.7 on Chinese Windows: no f-strings, no print
    (stdout is a unicode-only stream -> fake TypeError), ASCII paths only.
  * Library calls that print internally (submit / writeInput / generateMesh /
    openOdb) must be wrapped in the kernel-side _quiet() helper.
"""

from __future__ import annotations

import re

import capabilities as CAP

# --------------------------------------------------------------------------
# 1. blocked tools
# --------------------------------------------------------------------------
# Generated from agent/capabilities.json (knife 7): the registry says why a tool
# is blocked, this module says what the model is told when it tries anyway.
BLOCKED_TOOLS = set(CAP.blocked_tools())

MSG_BLOCKED_TOOL = (
    "submit_job is DISABLED by the client guardrail: it runs waitForCompletion(), "
    "which freezes the Abaqus kernel bridge (historic lock-up ~25 min) and raises a "
    "fake unicode exception on this Py2.7/GBK setup. "
    "Do this instead: run_python with  job.submit(consistencyChecking=False)  "
    "(wrapped as: _quiet(lambda: job.submit(consistencyChecking=False))), then poll "
    "monitor_job_status(job_name='CubeAgent') until .sta shows "
    "'THE ANALYSIS HAS COMPLETED SUCCESSFULLY'."
)

# --------------------------------------------------------------------------
# 2. kernel-code scans (run_python / execute_script)
# --------------------------------------------------------------------------
FSTRING_RE = re.compile(r"(?<![\w.])f[\"']")
PRINT_CALL_RE = re.compile(r"(?<![\w.])print\s*\(")
PRINT_STMT_RE = re.compile(r"(?m)^[ \t]*print\b")
PRINT_EXC_RE = re.compile(r"print_exc\b")

QUIET_MARKERS = (".submit(", "writeInput", "generateMesh", "openOdb")

MSG_WAITFORCOMPLETION = (
    "waitForCompletion() detected: it blocks the Abaqus kernel bridge. "
    "Submit non-blocking instead: _quiet(lambda: job.submit(consistencyChecking=False)); "
    "then poll monitor_job_status(job_name='CubeAgent')."
)
MSG_FSTRING = (
    "f-string detected: the Abaqus kernel is Python 2.7 and cannot parse it. "
    "Use '%s' % value or '...'.format(value) instead."
)
MSG_PRINT = (
    "print detected: the kernel stdout is a unicode-only stream; a bare print raises a "
    "fake 'unicode argument expected' TypeError. Return data via  result = {...}  instead "
    "and never print."
)
MSG_NONASCII = (
    "Non-ASCII characters detected in kernel code: the kernel is Python 2.7 on Chinese "
    "Windows and only accepts pure ASCII code and paths. Rewrite with ASCII only."
)
MSG_QUIET_WARN = (
    "Heads-up: this chunk calls a library routine that prints internally "
    "(submit/writeInput/generateMesh/openOdb). Wrap it in the kernel helper _quiet(...) "
    "(define _quiet once in step 1); otherwise the internal print may raise a fake "
    "unicode TypeError even though the action succeeded."
)


def scan_kernel_code(code):
    """Return None | ("BLOCK", msg) | ("WARN", msg) for a kernel code chunk."""
    if not isinstance(code, str) or not code.strip():
        return None
    if "waitForCompletion" in code:
        return ("BLOCK", MSG_WAITFORCOMPLETION)
    if FSTRING_RE.search(code):
        return ("BLOCK", MSG_FSTRING)
    if PRINT_CALL_RE.search(code) or PRINT_STMT_RE.search(code) or PRINT_EXC_RE.search(code):
        return ("BLOCK", MSG_PRINT)
    for ch in code:
        if ord(ch) > 126:
            return ("BLOCK", MSG_NONASCII)
    if any(marker in code for marker in QUIET_MARKERS) and "_quiet" not in code:
        return ("WARN", MSG_QUIET_WARN)
    return None


def screen_tool_call(name, args):
    """Policy entry point. Returns None, ("WARN", msg) or ("BLOCK", msg)."""
    if name in BLOCKED_TOOLS:
        return ("BLOCK", MSG_BLOCKED_TOOL)
    if name in ("run_python", "execute_script") and isinstance(args, dict):
        chunk = args.get("code") if name == "run_python" else args.get("script")
        return scan_kernel_code(chunk)
    return None


# --------------------------------------------------------------------------
# 3. result truncation
# --------------------------------------------------------------------------
TRUNCATE_LIMIT = 4096


def truncate(text, limit=TRUNCATE_LIMIT):
    """Byte-aware truncation; keeps the head and appends a visible marker."""
    if not isinstance(text, str):
        text = str(text)
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    head = data[:limit].decode("utf-8", "ignore")
    return "%s\n...(truncated %d bytes of %d)...\n" % (head, len(data) - limit, len(data))


# --------------------------------------------------------------------------
# 4. per-tool timeouts (seconds) -- project discipline: <= 45 s per kernel call
#    (phase 4).  Generated from agent/capabilities.json since knife 7, so this
#    table, the harness policy JSON and the registry cannot disagree (selftest
#    still asserts equality with the JSON as an independent witness).
# --------------------------------------------------------------------------
TIMEOUT_TABLE = CAP.timeouts()
DEFAULT_TIMEOUT = 45.0


def timeout_for(name):
    return TIMEOUT_TABLE.get(name, DEFAULT_TIMEOUT)


def clamp_timeout(name, value):
    """Never let the model raise a per-call timeout above the policy cap."""
    cap = timeout_for(name)
    try:
        value = float(value)
    except (TypeError, ValueError):
        return cap
    return min(value, cap) if value > 0 else cap
