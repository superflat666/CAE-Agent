#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Harness -- the five gates between "the LLM asks for a tool call" and execution.

Roadmap phase 4.  Lives inside cae_agent.run_one_tool_call():

    gate a  param validation   mesh-size range, path whitelist, delete heuristics
    gate b  permission         role table (full/preprocess/solve/post), kernel submit
    gate c  timeout + retry    <= cap (45 s), failure classification, <= 3 retries
    gate d  result summarize   bounded, image-elided, error-preserving, number-first
    gate e  audit              one JSONL line per tool call (blocked calls included)

Design notes
------------
* Host-side Python 3, stdlib only.  Kernel code is analysed STATICALLY as a
  string: this is defense-in-depth, not a sandbox.  Variable-assembled paths or
  encoded payloads can bypass it -- documented limitation (phase 4 scope).
* Policy lives in agent/harness_policy.json (thresholds and lists only); the
  regexes live here so the JSON stays hand-editable.  A missing or corrupt
  policy file falls back to DEFAULT_POLICY below -- the agent still runs.
  Since knife 7 every TOOL LIST in DEFAULT_POLICY is generated from
  agent/capabilities.json, so the fallback can no longer drift from the JSON
  (it used to be a stale copy missing read_run_file).
* ConsoleSink has no branches for the new events (tool.blocked / tool.retry):
  the CLI console text stays byte-identical to phase 3.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from datetime import timedelta
from pathlib import Path

import capabilities as CAP
import guardrails as G
from events import describe_exception

HERE = Path(__file__).resolve().parent
POLICY_PATH = HERE / "harness_policy.json"

TIMEOUT_CAP = 45.0  # project discipline: one kernel command <= 45 s


# --------------------------------------------------------------------------
# policy
# --------------------------------------------------------------------------
DEFAULT_POLICY = {
    "version": 5,
    "task_names": ["CubeAgent", "PlateHoleHex"],
    # --- generated from agent/capabilities.json (knife 7) -------------------
    "blocked_tools": CAP.blocked_tools(),
    "roles": CAP.harness_roles(),
    "param_rules": CAP.param_rules(),
    "timeouts": {"cap": 45, "default": 45, "per_tool": CAP.timeouts()},
    # -----------------------------------------------------------------------
    "default_role": "full",
    #: Relative to the repo (see load_policy).  An absolute path here would
    #: whitelist one machine's drive; "runs" resolves to <repo>/runs.
    "path_whitelist": {"roots": ["runs"], "readonly_roots": []},
    "retry": {
        "max": 3, "backoff_s": [0.5, 1.5, 3.0],
        "retryable_kinds": ["timeout", "transport"],
        "idempotent_tools": CAP.idempotent_tools(),
    },
    "summarize": {"elide_image_over_bytes": 2048, "max_bytes": 4096},
    # knife-3 mesh-quality gate -- thresholds only; logic in agent/mesh_quality.py
    "mesh_quality": {
        "enabled": True,
        "require_all_hex": True,
        "require_full_coverage": False,
        "allowed_element_types": ["C3D8R", "C3D8", "C3D8I", "C3D20R", "C3D20", "C3D6", "C3D4"],
        "expected_element_type": None,
        "element_count": {"min": 1, "max": 5000000},
        "checks": {
            "aspect_ratio": {"criterion": "ASPECT_RATIO", "direction": "max",
                             "pass": 5.0, "fail": 10.0, "enabled": True},
            "geom_deviation": {"criterion": "GEOM_DEVIATION_FACTOR", "direction": "max",
                               "pass": 0.002, "fail": 0.01, "enabled": True,
                               "judge": False},
            "shortest_edge": {"criterion": "SHORTEST_EDGE", "direction": "min",
                              "pass": 0.0, "fail": 0.0, "enabled": False},
            "longest_edge": {"criterion": "LONGEST_EDGE", "direction": "max",
                             "pass": 1.0e6, "fail": 1.0e7, "enabled": False},
        },
        "analysis_checks": {"max_failed": 0, "max_warning": -1},
        "degraded_checks": ["JACOBIAN", "JACOBIAN_RATIO", "WARPING_ANGLE", "SKEW"],
    },
}


def _deep_merge(base, extra):
    """Recursively merge ``extra`` over ``base`` (dicts only; lists replaced)."""
    out = dict(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_policy(path=None, run_dir=None) -> dict:
    """Load the policy: explicit path > env CAE_AGENT_POLICY > shipped json >
    built-in default.  ``run_dir`` (the active run directory) is prepended to
    the writable roots -- the web UI stamps a new Run_ dir for every run."""
    candidates = []
    if path:
        candidates.append(str(path))
    env_path = os.environ.get("CAE_AGENT_POLICY")
    if env_path:
        candidates.append(env_path)
    candidates.append(str(POLICY_PATH))
    loaded = None
    for cand in candidates:
        try:
            loaded = json.loads(Path(cand).read_text(encoding="utf-8"))
            break
        except Exception:
            loaded = None
    policy = _deep_merge(DEFAULT_POLICY, loaded or {})
    # A relative root (the shipped default, and what a policy file should
    # carry) resolves against the repo, so the same checkout behaves the
    # same on every machine.  Absolute roots are kept as given.
    for key in ("roots", "readonly_roots"):
        vals = [str(v) for v in policy["path_whitelist"].get(key) or []]
        policy["path_whitelist"][key] = [
            v if Path(v).is_absolute() else (HERE.parent / v).as_posix()
            for v in vals]
    roots = list(policy["path_whitelist"].get("roots") or [])
    if run_dir is not None:
        rd = Path(run_dir).as_posix() if not isinstance(run_dir, str) else run_dir.replace("\\", "/")
        if rd not in roots:
            roots.insert(0, rd)
    policy["path_whitelist"]["roots"] = roots
    return policy


# --------------------------------------------------------------------------
# MCP result plumbing (moved from cae_agent; re-exported there for compat)
# --------------------------------------------------------------------------
def response_payload(result) -> object:
    """CallToolResult -> payload (dict/str). Raises on isError."""
    if getattr(result, "isError", False):
        text = "\n".join(getattr(item, "text", "") for item in result.content)
        raise RuntimeError(text or "MCP tool returned isError=true")
    structured = getattr(result, "structuredContent", None)
    if structured:
        if set(structured) == {"result"} and isinstance(structured["result"], dict):
            return structured["result"]
        return structured
    for item in result.content:
        text = getattr(item, "text", "")
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                return {"text": text}
            if isinstance(parsed, dict):
                return parsed.get("result", parsed)
            return {"result": parsed}
    raise RuntimeError("MCP tool returned no structured or text content")


def build_tool_content(payload) -> str:
    """Serialize a payload with the important keys first (survive truncation)."""
    if isinstance(payload, dict):
        ordered = {}
        for key in ("ok", "return_value", "stderr", "stdout"):
            if key in payload:
                ordered[key] = payload[key]
        for key in payload:
            if key not in ordered:
                ordered[key] = payload[key]
        return json.dumps(ordered, ensure_ascii=False, default=str)
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, ensure_ascii=False, default=str)


# --------------------------------------------------------------------------
# failure classification (gate c helper)
# --------------------------------------------------------------------------
def _leaf_exceptions(exc) -> list:
    """Flatten an ExceptionGroup tree into concrete leaf exceptions."""
    try:
        group_cls = BaseExceptionGroup
    except NameError:  # pragma: no cover - py < 3.11
        group_cls = ()
    leaves = []
    queue = [exc]
    while queue:
        err = queue.pop(0)
        if isinstance(err, group_cls):
            queue = list(err.exceptions) + queue
            continue
        leaves.append(err)
    return leaves


_TRANSPORT_NAME_TOKENS = ("endofstream", "closedresource", "brokenresource", "connection",
                          "connecterror", "brokenpipe", "remoteprotocol", "readerror",
                          "writeerror", "eof")
_TRANSPORT_TEXT_TOKENS = ("connection closed", "connection reset", "connection refused",
                          "broken pipe", "end of stream", "stream closed",
                          "all connection attempts failed", "server disconnected")
_TIMEOUT_NAME_TOKENS = ("timeout",)
_TIMEOUT_TEXT_TOKENS = ("timed out", "timeout")
_DETERMINISTIC_OSERRORS = (FileNotFoundError, FileExistsError, PermissionError,
                           IsADirectoryError, NotADirectoryError)


def classify_exception(exc):
    """-> (kind, description).  kind: transport | timeout | unknown.

    Unwraps anyio/MCP ExceptionGroups into typed leaves: a raw group string
    ("unhandled errors in a TaskGroup") carries no actionable information for
    the retry decision."""
    kinds = []
    for leaf in _leaf_exceptions(exc):
        name = type(leaf).__name__.lower()
        text = str(leaf).lower()
        if any(tok in name for tok in _TIMEOUT_NAME_TOKENS) or \
                any(tok in text for tok in _TIMEOUT_TEXT_TOKENS):
            kinds.append("timeout")
        elif (any(tok in name for tok in _TRANSPORT_NAME_TOKENS)
              or (isinstance(leaf, OSError) and not isinstance(leaf, _DETERMINISTIC_OSERRORS))
              or any(tok in text for tok in _TRANSPORT_TEXT_TOKENS)):
            kinds.append("transport")
        else:
            kinds.append("unknown")
    if "transport" in kinds:
        kind = "transport"
    elif "timeout" in kinds:
        kind = "timeout"
    else:
        kind = "unknown"
    return kind, describe_exception(exc)


# --------------------------------------------------------------------------
# static patterns (gates a + b)
# --------------------------------------------------------------------------
KERNEL_CODE_ARGS = {"run_python": "code", "execute_script": "script"}

JOB_SUBMIT_RE = re.compile(r"\.submit\s*\(")
MESH_CALL_RE = re.compile(r"(?:seedPart|seedEdgeBySize|setElementSize)\s*\(([^)]*)")
SIZE_KW_RE = re.compile(r"(?<!\w)size\s*=\s*([0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)")
RMTREE_RE = re.compile(r"\bshutil\.rmtree\s*\(")
RMDIR_RE = re.compile(r"\bos\.removedirs?\s*\(")
OS_DELETE_RE = re.compile(r"\bos\.(?:remove|unlink)\s*\(")
DEL_MODEL_RE = re.compile(r"del\s+mdb\.(?:models|jobs)\s*\[")
ABS_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^'\"\r\n]*")
TRAVERSAL_RE = re.compile(r"\.\.[\\/]")
DATA_URI_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]+")

ERR_LINE_RE = re.compile(r"error|traceback|exception|aborted|\*\*\*|fail", re.I)

# keys that mark a "known result" dict (gate d number-first header)
RESULT_KEYS = ("max_mises_Pa", "max_mises", "max_U_m", "max_u", "umax",
               "max_mises_node", "elements", "nodes", "kt", "KT")


def _norm_path(text) -> str:
    return str(text).replace("\\", "/").lower()


def _under(norm, roots) -> bool:
    return any(norm == root or norm.startswith(root + "/") for root in roots)


def _digest(obj) -> str:
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False,
                                                       sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _preview(obj, limit=512) -> str:
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, default=str)
    return text[:limit]


# --------------------------------------------------------------------------
# audit log (gate e)
# --------------------------------------------------------------------------
class AuditLog:
    """Append-only JSONL audit of tool calls; created lazily on first write."""

    def __init__(self, path, run_id):
        self.path = str(path)
        self.run_id = run_id
        self.count = 0
        self._fh = None

    def write(self, **fields) -> None:
        try:
            if self._fh is None:
                self._fh = open(self.path, "a", encoding="utf-8")
            self.count += 1
            record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "run_id": self.run_id,
                      "n": self.count}
            record.update(fields)
            self._fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            self._fh.flush()
        except Exception:
            pass  # auditing must never kill a run

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None


# --------------------------------------------------------------------------
# the harness
# --------------------------------------------------------------------------
def _verdict(decision, gate="", reason="", warn=""):
    return {"decision": decision, "gate": gate, "reason": reason, "warn": warn}


class Harness:
    """Orchestrates gates a..e for one agent run.  All methods are pure except
    ``guarded_call`` (talks to the MCP session) and ``record_call`` (audit)."""

    def __init__(self, policy=None, role=None, run_dir=None, audit=None):
        self.policy = policy or load_policy(run_dir=run_dir)
        self.role = role or self.policy.get("default_role", "full")
        self.run_dir = run_dir
        self.audit = audit
        self.gate_hits = {}  # {gate: count} for the run summary

    # ---- gates a + b ----------------------------------------------------
    def check_call(self, name, args) -> dict:
        """Static verdict for one tool call: {"decision", "gate", "reason", "warn"}."""
        args = args if isinstance(args, dict) else {}
        policy = self.policy

        def block(gate, reason):
            self.gate_hits[gate] = self.gate_hits.get(gate, 0) + 1
            return _verdict("block", gate, reason)

        # 1. globally blocked tools
        if name in (policy.get("blocked_tools") or []):
            return block("permission", G.MSG_BLOCKED_TOOL)

        # 2. role permission table
        roles = policy.get("roles") or {}
        if self.role not in roles:
            return block("permission", "unknown role '%s' (not defined in harness_policy "
                                       "roles table); refusing every call" % self.role)
        role_cfg = roles[self.role]
        allowed = list(role_cfg.get("allowed_tools") or [])
        if "*" not in allowed and name not in allowed:
            return block("permission",
                         "tool '%s' is not permitted for role '%s' (allowed: %s)"
                         % (name, self.role, ", ".join(allowed)))

        code = ""
        key = KERNEL_CODE_ARGS.get(name)
        if key and isinstance(args.get(key), str):
            code = args[key]

        # 3. kernel job.submit() -- forbidden for non-solver roles
        if role_cfg.get("allow_job_submit") is False and code and JOB_SUBMIT_RE.search(code):
            return block("permission",
                         "kernel job.submit() is blocked for role '%s' (allow_job_submit=false). "
                         "Only the solve/full roles may submit jobs; this role must hand the "
                         "model over to the solver role instead." % self.role)

        # 4. parameter ranges (mesh seed)
        rule = (policy.get("param_rules") or {}).get("mesh_seed") or {}
        if code and rule and ("min" in rule or "max" in rule):
            lo, hi = rule.get("min"), rule.get("max")
            for call in MESH_CALL_RE.finditer(code):
                for size in SIZE_KW_RE.finditer(call.group(1)):
                    value = float(size.group(1))
                    if (lo is not None and value < lo) or (hi is not None and value > hi):
                        return block("param",
                                     "mesh seed size=%s is outside the allowed range [%s, %s] "
                                     "(harness_policy param_rules.mesh_seed)"
                                     % (size.group(1), lo, hi))

        # 5. delete / path heuristics (kernel code only)
        if code:
            verdict = self._check_paths(code)
            if verdict is not None:
                return block(verdict[0], verdict[1])

        # 6. legacy kernel scan (submit is already handled above; waitForCompletion,
        #    f-string, print, non-ASCII still BLOCK; missing _quiet still WARN)
        warn = ""
        if code:
            legacy = G.scan_kernel_code(code)
            if legacy:
                if legacy[0] == "BLOCK":
                    return block("kernel", legacy[1])
                warn = legacy[1]

        # 7. set_workdir must stay inside the writable roots
        if name == "set_workdir":
            path = args.get("path")
            if isinstance(path, str) and path.strip():
                norm = _norm_path(path).rstrip("/")
                roots = [_norm_path(r) for r in policy["path_whitelist"].get("roots") or []]
                if TRAVERSAL_RE.search(path) or not _under(norm, roots):
                    return block("path", "set_workdir path '%s' is outside the allowed roots "
                                         "(%s)" % (path[:160], ", ".join(roots)))

        return _verdict("allow", warn=warn)

    def _check_paths(self, code):
        """-> (gate, reason) when blocked, else None."""
        policy = self.policy
        roots = [_norm_path(r) for r in policy["path_whitelist"].get("roots") or []]
        readonly = [_norm_path(r) for r in policy["path_whitelist"].get("readonly_roots") or []]
        if RMTREE_RE.search(code) or RMDIR_RE.search(code):
            return ("path", "recursive directory delete (shutil.rmtree / os.rmdir) is never "
                            "allowed by the harness")
        if OS_DELETE_RE.search(code):
            if ".cae" in code:
                return ("path", ".cae model files must never be deleted (delete is blocked "
                                "when a .cae literal appears in the same chunk)")
            if not any(root in _norm_path(code) for root in roots):
                return ("path", "os.remove/os.unlink without an allowed-root path literal in the "
                                "same chunk (only stale job files inside the run dir may be "
                                "removed, per the sanctioned cleanup pattern)")
        for match in DEL_MODEL_RE.finditer(code):
            task_guard = re.compile(r"==\s*['\"](?:%s)['\"]"
                                    % "|".join(re.escape(str(t)) for t in policy.get("task_names") or []))
            if not task_guard.search(code):
                return ("path", "unguarded model delete (%s): del mdb.models/jobs requires a "
                                "'== <task-name>' guard in the same chunk"
                                % match.group(0).strip())
        if TRAVERSAL_RE.search(code):
            return ("path", "'../' path traversal is not allowed in kernel code")
        allowed = roots + readonly
        for match in ABS_PATH_RE.finditer(code):
            norm = _norm_path(match.group(0)).rstrip("),;:")
            if not _under(norm, allowed):
                return ("path", "absolute path '%s' is outside the allowed roots (%s)"
                                % (match.group(0)[:160], ", ".join(roots)))
        return None

    # ---- gate c ---------------------------------------------------------
    def resolve_timeout(self, name, requested=None) -> float:
        """One effective timeout (seconds), always <= cap."""
        cfg = self.policy.get("timeouts") or {}
        cap = float(cfg.get("cap", TIMEOUT_CAP))
        base = (cfg.get("per_tool") or {}).get(name)
        base = float(base) if base is not None else float(cfg.get("default", cap))
        try:
            value = float(requested)
        except (TypeError, ValueError):
            value = None
        timeout_s = base if value is None or value <= 0 else min(value, base)
        return min(timeout_s, cap)

    async def guarded_call(self, session, name, args, timeout_s, emit_retry=None) -> dict:
        """Gate c: call the tool with a hard timeout; classify failures; retry
        only idempotent/read-only tools for transport/timeout kinds (<= max)."""
        retry_cfg = self.policy.get("retry") or {}
        max_retries = int(retry_cfg.get("max", 3))
        backoff = list(retry_cfg.get("backoff_s") or [0.5, 1.5, 3.0])
        retryable = set(retry_cfg.get("retryable_kinds") or ["timeout", "transport"])
        idempotent = set(retry_cfg.get("idempotent_tools") or [])

        attempts = 0
        kind = ""
        desc = ""
        while True:
            attempts += 1
            try:
                result = await session.call_tool(
                    name, args, read_timeout_seconds=timedelta(seconds=timeout_s))
                if getattr(result, "isError", False):
                    text = "\n".join(getattr(item, "text", "") for item in result.content)
                    kind, desc = "tool_error", (text or "MCP tool returned isError=true")
                    break
                payload = response_payload(result)
                raw_text = build_tool_content(payload)
                ok = bool(payload.get("ok", True)) if isinstance(payload, dict) else True
                return {"ok": ok, "tag": "", "kind": "", "attempts": attempts,
                        "retries": attempts - 1, "timeout_s": timeout_s,
                        "payload": payload, "raw_text": raw_text, "error_text": None}
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                kind, desc = classify_exception(exc)
                if kind in retryable and name in idempotent and attempts <= max_retries:
                    delay = backoff[min(attempts - 1, len(backoff) - 1)]
                    if emit_retry is not None:
                        try:
                            emit_retry(attempt=attempts, max_retries=max_retries, kind=kind,
                                       delay_s=delay, error=desc[:300])
                        except Exception:
                            pass
                    await asyncio.sleep(delay)
                    continue
                break

        error_text = "[TOOL_ERROR] %s (classification: %s, retries %d/%d)" % (
            desc, kind or "unknown", attempts - 1, max_retries)
        return {"ok": False, "tag": "ERROR", "kind": kind or "unknown",
                "attempts": attempts, "retries": attempts - 1, "timeout_s": timeout_s,
                "payload": None, "raw_text": None, "error_text": error_text}

    # ---- gate d ---------------------------------------------------------
    def summarize(self, obj, name=None) -> str:
        """Bound a tool result before it enters the LLM context.

        1. data-URI images over the threshold -> "<elided image N bytes>"
        2. known result dicts -> number-first header line, then compact JSON
        3. monitor_job_status -> one status banner (keeps the COMPLETED marker)
        4. over max_bytes -> clip but re-append error-ish lines
        """
        cfg = self.policy.get("summarize") or {}
        limit = int(cfg.get("max_bytes", 4096))
        elide_over = int(cfg.get("elide_image_over_bytes", 2048))

        if isinstance(obj, str):
            text = self._elide_images(obj, elide_over)
            return self._bound(text, limit, error_source=text)

        text = self._elide_images(build_tool_content(obj), elide_over)
        prefix = ""
        if isinstance(obj, dict):
            banner = self._monitor_banner(obj, text) if name == "monitor_job_status" else ""
            if banner:
                prefix = banner + "\n"
            else:
                header = self._result_header(obj)
                if header:
                    prefix = header + "\n"
        return prefix + self._bound(text, limit, error_source=obj)

    def _elide_images(self, text, threshold):
        if "data:image/" not in text:
            return text

        def repl(match):
            blob = match.group(0)
            if len(blob) > threshold:
                return "<elided image %d bytes>" % len(blob)
            return blob

        return DATA_URI_RE.sub(repl, text)

    def _result_header(self, payload) -> str:
        """One-line 'key=value ...' header for known numeric result dicts."""
        holder = payload
        rv = payload.get("return_value")
        if isinstance(rv, dict):
            holder = rv
        elif payload.get("type") == "__builtin__.dict" and isinstance(payload.get("repr"), str):
            return ""
        keys = [k for k in RESULT_KEYS if k in holder]
        if not keys:
            keys = [k for k in RESULT_KEYS if k in payload] if holder is not payload else []
        if not keys:
            return ""
        parts = []
        for key in keys[:6]:
            value = holder.get(key)
            parts.append("%s=%s" % (key, str(value)[:60]))
        return " ".join(parts)

    def _monitor_banner(self, payload, text) -> str:
        job = ""
        if isinstance(payload, dict):
            job = str(payload.get("job_name") or "")
            if not job and isinstance(payload.get("repr"), str):
                m = re.search(r"'job_name':\s*'([^']+)'", payload["repr"])
                job = m.group(1) if m else ""
        up = text.upper()
        if "HAS COMPLETED SUCCESSFULLY" in up:
            return "[monitor] job=%s state=COMPLETED | THE ANALYSIS HAS COMPLETED SUCCESSFULLY" % (job or "?")
        if "ABORT" in up or "HAS NOT BEEN COMPLETED" in up:
            return "[monitor] job=%s state=ABORTED" % (job or "?")
        if "SUMMARY OF JOB INFORMATION" in up or "RUNNING" in up:
            return "[monitor] job=%s state=RUNNING" % (job or "?")
        return "[monitor] job=%s state=PENDING (no output yet)" % (job or "?")

    def _bound(self, text, limit, error_source=None):
        if len(text.encode("utf-8", "replace")) <= limit:
            return text
        cut = G.truncate(text, limit)
        kept = []
        for candidate in self._error_candidates(error_source):
            for line in candidate.replace("\\n", "\n").splitlines():
                if ERR_LINE_RE.search(line):
                    line = line.strip()[:200]
                    if line and line not in kept and line not in cut:
                        kept.append(line)
        kept = kept[:8]
        if kept:
            cut += "\n...(kept error lines)...\n" + "\n".join(kept)
        return cut

    @staticmethod
    def _error_candidates(source, budget=200000):
        """Yield strings likely to contain error text (dicts: stdout/stderr/...).

        JSON serialization escapes newlines, so line-scanning the serialized
        text misses error lines -- we scan the raw string fields instead."""
        out = []
        spent = [0]

        def walk(value, depth):
            if depth > 4 or spent[0] > budget:
                return
            if isinstance(value, str):
                if "base64," in value:   # image blobs carry no useful error text
                    return
                spent[0] += len(value)
                out.append(value)
            elif isinstance(value, dict):
                for item in value.values():
                    walk(item, depth + 1)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    walk(item, depth + 1)

        walk(source, 0)
        return out

    # ---- gate e ---------------------------------------------------------
    def record_call(self, *, step, call_id, tool, args, args_bytes, decision, gate, reason,
                    attempts, retries, timeout_s, ok, tag, kind, content, raw_bytes, elapsed,
                    call_status=None) -> None:
        if self.audit is None:
            return
        if call_status is None:
            if decision == "block":
                call_status = "blocked"
            else:
                call_status = "ok" if (ok and tag != "ERROR") else "error"
        self.audit.write(
            step=step, call_id=call_id, role=self.role, tool=tool,
            args_bytes=args_bytes, args_digest=_digest(args), args_preview=_preview(args),
            gate=gate or "", decision=decision, reason=(reason or "")[:500],
            attempts=attempts, retries=retries, timeout_s=timeout_s,
            ok=bool(ok), kind=kind or "", status=call_status,
            result_bytes=len(content.encode("utf-8", "replace")), raw_bytes=raw_bytes,
            result_digest=_digest(content), result_preview=content[:512],
            elapsed_ms=int(round(elapsed * 1000)),
        )
