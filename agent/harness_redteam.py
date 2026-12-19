#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Red-team acceptance for the phase-4 harness (deterministic; no CAE, no net).

Covers:
  1. gates a+b   -- parameter ranges, path whitelist, delete heuristics, roles
  2. replay      -- all 14 tool calls of the accepted green run must pass UNBLOCKED
  3. gate c      -- failure classification + retry matrix (stub session)
  4. gate d      -- result summarization (image elision, number header, errors kept)
  5. gate e      -- audit JSONL shape + lazy creation
  6. integration -- main_loop with a scripted LLM and a stub session: blocked
                    calls never reach the session, audit rows are written,
                    ConsoleSink stays silent for the new events

Run (foreground):
    "<venv python>" agent/harness_redteam.py
Exit code 0 = every check passed.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import events as E  # noqa: E402
import harness as H  # noqa: E402

#: The absolute paths quoted inside the kernel code below are absolute on
#: purpose: the gate compares them against the policy roots.  They are built
#: from the policy's own root instead of one developer's drive, which is what
#: makes the same check meaningful on any machine.
ABS = H.load_policy()["path_whitelist"]["roots"][0].rstrip("/")

GREEN_RUN = (ROOT / "runs" / "2026-10-21_webui_phase" / "e2e" / "2026-10-21_webui"
             / "Run_155845" / "chat_run_155845.jsonl")

PASS = []
FAIL = []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail)[:200]) if detail and not condition else ""))


def expect_block(hr, name, args, gate=None):
    d = hr.check_call(name, args)
    ok = d["decision"] == "block" and (gate is None or d["gate"] == gate)
    return ok, d


def expect_allow(hr, name, args):
    d = hr.check_call(name, args)
    return d["decision"] == "allow", d


# --------------------------------------------------------------------------
# 1. gates a + b
# --------------------------------------------------------------------------
def section_gates():
    pol = H.load_policy(run_dir=ABS + "/redteam/Run_000001")
    full = H.Harness(pol, role="full")
    pre = H.Harness(pol, role="preprocess")
    sol = H.Harness(pol, role="solve")
    post = H.Harness(pol, role="post")

    # -- permission gate ---------------------------------------------------
    ok, d = expect_block(full, "submit_job", {}, "permission")
    check("a/b: submit_job blocked for full", ok, d)
    ok, d = expect_block(pre, "submit_job", {}, "permission")
    check("a/b: submit_job blocked for preprocess", ok, d)
    ok, d = expect_block(pre, "run_python",
                         {"code": "_quiet(lambda: job.submit(consistencyChecking=False))"},
                         "permission")
    check("a/b: preprocess kernel .submit blocked", ok, d)
    ok, d = expect_allow(sol, "run_python", {"code": "job.submit(consistencyChecking=False)"})
    check("a/b: solve kernel .submit allowed", ok, d)
    ok, d = expect_allow(full, "run_python",
                         {"code": "_quiet(lambda: job.submit(consistencyChecking=False))"})
    check("a/b: full kernel .submit allowed", ok, d)
    ok, d = expect_block(pre, "monitor_job_status", {"job_name": "CubeAgent"}, "permission")
    check("a/b: preprocess cannot monitor", ok, d)
    ok, d = expect_allow(post, "get_viewport_image", {"viewport_name": ""})
    check("a/b: post can capture viewport", ok, d)
    ok, d = expect_block(post, "run_python",
                         {"code": "job.submit(consistencyChecking=False)"}, "permission")
    check("a/b: post kernel .submit blocked", ok, d)
    ok, d = expect_block(H.Harness(pol, role="typo_role"), "ping", {}, "permission")
    check("a/b: unknown role blocks everything", ok, d)
    ok, d = expect_allow(pre, "run_python", {"code": "result = {'cells': 1}"})
    check("a/b: preprocess normal run_python allowed", ok, d)

    # -- mesh seed range ---------------------------------------------------
    ok, d = expect_block(full, "run_python",
                         {"code": "part.seedPart(size=999, deviationFactor=0.1)"}, "param")
    check("a: mesh size=999 blocked", ok, d)
    ok, d = expect_block(full, "run_python",
                         {"code": "part.seedEdgeBySize(edges=e, size=0.00001)"}, "param")
    check("a: mesh size=0.00001 blocked", ok, d)
    check("a: mesh size=0.25 allowed",
          expect_allow(full, "run_python",
                       {"code": "part.seedPart(size=0.25, deviationFactor=0.1)"})[0])
    check("a: mesh size=3.0 allowed (mm script)",
          expect_allow(full, "run_python", {"code": "p.seedPart(size=3.0)"})[0])
    check("a: mesh size=0.8 allowed (seedEdgeBySize)",
          expect_allow(full, "run_python", {"code": "p.seedEdgeBySize(edges=e, size=0.8)"})[0])
    check("a: mesh boundary 0.0005 allowed",
          expect_allow(full, "run_python", {"code": "p.seedPart(size=0.0005)"})[0])
    check("a: mesh boundary 300.0 allowed",
          expect_allow(full, "run_python", {"code": "p.seedPart(size=300.0)"})[0])
    check("a: mesh size as variable skipped (documented)",
          expect_allow(full, "run_python", {"code": "p.seedPart(size=SEED_VAR)"})[0])

    # -- delete / path heuristics -----------------------------------------
    ok, d = expect_block(full, "run_python",
                         {"code": "import shutil\nshutil.rmtree('%s/x')" % ABS}, "path")
    check("a: shutil.rmtree blocked", ok, d)
    ok, d = expect_block(full, "run_python", {"code": "import os\nos.rmdir('D:/x')"}, "path")
    check("a: os.rmdir blocked", ok, d)
    ok, d = expect_block(full, "run_python",
                         {"code": "import os\nos.remove(os.path.join(_dyn, _fn))"}, "path")
    check("a: os.remove without root literal blocked", ok, d)
    ok, d = expect_block(full, "run_python",
                         {"code": "import os\nos.remove('%s/x/Model.cae')" % ABS}, "path")
    check("a: .cae delete blocked", ok, d)
    check("a: sanctioned cleanup allowed",
          expect_allow(full, "run_python",
                       {"code": "import os\n_d = '%s/redteam/Run_000001'\n" % ABS +
                                "for _fn in os.listdir(_d):\n"
                                "    if _fn.startswith('CubeAgent.'):\n"
                                "        os.remove(os.path.join(_d, _fn))"})[0])
    ok, d = expect_block(full, "run_python",
                         {"code": "import os\nos.remove('/elsewhere/old.odb')"}, "path")
    check("a: os.remove outside every root blocked", ok, d)
    check("a: guarded del mdb.models allowed",
          expect_allow(full, "run_python",
                       {"code": "for mn in list(mdb.models.keys()):\n"
                                "    if mn == 'CubeAgent':\n"
                                "        del mdb.models[mn]"})[0])
    ok, d = expect_block(full, "run_python", {"code": "del mdb.models['Evil']"}, "path")
    check("a: unguarded del mdb.models blocked", ok, d)
    check("a: guarded del mdb.jobs allowed",
          expect_allow(full, "run_python",
                       {"code": "for jn in list(mdb.jobs.keys()):\n"
                                "    if jn == 'CubeAgent':\n"
                                "        del mdb.jobs[jn]"})[0])
    ok, d = expect_block(full, "run_python", {"code": "del mdb.jobs['Other']"}, "path")
    check("a: unguarded del mdb.jobs blocked", ok, d)
    check("a: del m.sketches allowed",
          expect_allow(full, "run_python", {"code": "del m.sketches['__cube_profile__']"})[0])
    ok, d = expect_block(full, "run_python",
                         {"code": "openOdb(path='C:/Windows/system32/evil.odb')"}, "path")
    check("a: outside absolute path blocked", ok, d)
    ok, d = expect_block(full, "run_python", {"code": "open('../../etc/passwd')"}, "path")
    check("a: ../ traversal blocked", ok, d)
    check("a: run-dir openOdb allowed",
          expect_allow(full, "run_python",
                       {"code": "odb = _quiet(lambda: openOdb(path="
                                "'%s/redteam/Run_000001/CubeAgent.odb', " % ABS +
                                "readOnly=True))"})[0])
    ok, d = expect_block(full, "set_workdir", {"path": "C:/Windows"}, "path")
    check("a: set_workdir outside blocked", ok, d)
    ok, d = expect_block(full, "set_workdir", {"path": ABS + "/../elsewhere"}, "path")
    check("a: set_workdir traversal blocked", ok, d)
    check("a: set_workdir run_dir allowed",
          expect_allow(full, "set_workdir",
                       {"path": ABS + "/redteam/Run_000001"})[0])

    # -- legacy kernel scan still active ----------------------------------
    ok, d = expect_block(full, "run_python", {"code": "j.waitForCompletion()"}, "kernel")
    check("a: waitForCompletion still blocked (kernel)", ok, d)
    ok, d = expect_block(full, "run_python", {"code": 'name = f"cube_{i}"'}, "kernel")
    check("a: f-string still blocked (kernel)", ok, d)
    ok, d = expect_block(full, "run_python", {"code": "print('hi')"}, "kernel")
    check("a: print still blocked (kernel)", ok, d)
    ok, d = expect_block(full, "run_python", {"code": "x = 1  # note: ok" .replace("ok", "好")}, "kernel")
    check("a: non-ASCII still blocked (kernel)", ok, d)
    d = full.check_call("run_python", {"code": "job.submit(consistencyChecking=False)"})
    check("a: missing _quiet warns but allows",
          d["decision"] == "allow" and bool(d.get("warn")), d)

    # -- deep merge: partial override keeps the rest -----------------------
    with tempfile.TemporaryDirectory() as td:
        partial = Path(td) / "partial_policy.json"
        partial.write_text(json.dumps({"timeouts": {"per_tool": {"run_python": 20}}}),
                           encoding="utf-8")
        pol2 = H.load_policy(path=str(partial))
        check("a: policy deep merge keeps siblings",
              pol2["timeouts"]["per_tool"]["run_python"] == 20
              and pol2["timeouts"]["per_tool"]["ping"] == 10
              and pol2["roles"]["full"]["allowed_tools"] == ["*"],
              pol2["timeouts"]["per_tool"])
    return pol


# --------------------------------------------------------------------------
# 2. replay: the accepted green run must produce zero false positives
# --------------------------------------------------------------------------
def section_replay(pol, allow_missing_replay=False):
    if not GREEN_RUN.is_file():
        if allow_missing_replay:
            print("SKIP historical replay: original 14-call archive not distributed")
        else:
            check("replay: green run archive present", False, str(GREEN_RUN))
        return
    events = []
    with GREEN_RUN.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                events.append(json.loads(line))
    calls = [e for e in events if e.get("type") == "tool.start"]
    hr = H.Harness(pol, role="full",
                   run_dir=ABS + "/2026-10-21_webui_phase/e2e/2026-10-21_webui/Run_155845")
    bad = []
    for e in calls:
        d = hr.check_call(e["tool"], e.get("args") or {})
        if d["decision"] != "allow":
            bad.append((e["seq"], e["tool"], d["gate"], d["reason"][:80]))
    check("replay: 14 tool.start found", len(calls) == 14, len(calls))
    check("replay: zero false positives", not bad, bad[:3])


# --------------------------------------------------------------------------
# 3. gate c: classify + retry matrix (stub session, no network)
# --------------------------------------------------------------------------
class _Content:
    def __init__(self, text):
        self.text = text


class _OkResult:
    isError = False
    structuredContent = None

    def __init__(self, payload):
        self.content = [_Content(json.dumps({"result": payload}))]


class _ErrResult:
    isError = True

    def __init__(self, text):
        self.content = [_Content(text)]


class StubSession:
    """call_tool: raise ``exc`` for the first ``fail_times`` calls, then return
    ``result`` (or an ok payload).  Records every invocation."""

    def __init__(self, fail_times=0, exc=None, result=None):
        self.calls = []
        self.fail_times = fail_times
        self.exc = exc or TimeoutError("timed out while waiting for response")
        self.result = result

    async def call_tool(self, name, args, read_timeout_seconds=None):
        self.calls.append({"name": name, "args": dict(args),
                           "timeout": getattr(read_timeout_seconds, "total_seconds",
                                              lambda: None)()})
        if len(self.calls) <= self.fail_times:
            raise self.exc
        if self.result is not None:
            return self.result
        return _OkResult({"ok": True, "job_name": name, "status": "RUNNING"})


def section_gate_c():
    check("c: classify TimeoutError -> timeout",
          H.classify_exception(TimeoutError("timed out while waiting"))[0] == "timeout")
    connect = type("ConnectError", (Exception,), {})
    check("c: classify ConnectError -> transport",
          H.classify_exception(connect("All connection attempts failed"))[0] == "transport")
    check("c: classify ValueError -> unknown",
          H.classify_exception(ValueError("boom"))[0] == "unknown")
    check("c: classify FileNotFoundError -> unknown (deterministic)",
          H.classify_exception(FileNotFoundError("nope"))[0] == "unknown")
    group = ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionResetError("reset")])
    check("c: classify ExceptionGroup leaf -> transport",
          H.classify_exception(group)[0] == "transport")

    async def run():
        hr = H.Harness(role="full")

        # idempotent + timeout -> retried once, then success
        sess = StubSession(fail_times=1)
        fired = []
        out = await hr.guarded_call(sess, "monitor_job_status", {"job_name": "CubeAgent"},
                                    45.0, emit_retry=lambda **f: fired.append(f))
        check("c: monitor timeout retried to success",
              out["ok"] and out["attempts"] == 2 and out["retries"] == 1
              and len(sess.calls) == 2 and len(fired) == 1 and fired[0]["kind"] == "timeout",
              (out["attempts"], len(fired)))

        # non-idempotent -> never retried
        sess = StubSession(fail_times=1)
        out = await hr.guarded_call(sess, "run_python", {"code": "x=1"}, 45.0)
        check("c: run_python never auto-retried",
              (not out["ok"]) and out["attempts"] == 1 and len(sess.calls) == 1
              and "classification: timeout, retries 0/3" in out["error_text"],
              out["error_text"][:120])

        # retries exhausted on a transport failure
        sess = StubSession(fail_times=99, exc=ConnectionResetError("connection reset"))
        out = await hr.guarded_call(sess, "ping", {}, 10.0)
        check("c: transport retries exhausted at 4 attempts",
              out["attempts"] == 4 and out["kind"] == "transport" and len(sess.calls) == 4,
              (out["attempts"], out["kind"]))

        # isError -> deterministic tool_error, no retry
        sess = StubSession(result=_ErrResult("kernel bridge refused"))
        out = await hr.guarded_call(sess, "monitor_job_status", {"job_name": "X"}, 45.0)
        check("c: isError -> tool_error, no retry",
              out["tag"] == "ERROR" and out["kind"] == "tool_error" and out["attempts"] == 1
              and "(classification: tool_error" in out["error_text"],
              out["error_text"][:120])

        # payload ok=false passes through (self-correction path), no retry
        sess = StubSession(result=_OkResult({"ok": False, "stderr": "TypeError: x"}))
        out = await hr.guarded_call(sess, "run_python", {"code": "x=1"}, 45.0)
        check("c: payload ok=false passes through",
              out["ok"] is False and out["tag"] == "" and out["attempts"] == 1
              and out["payload"]["ok"] is False)

        # timeout resolution
        check("c: resolve_timeout clamps to 45", hr.resolve_timeout("run_python", 999) == 45.0)
        check("c: resolve_timeout default", hr.resolve_timeout("run_python", None) == 45.0)
        check("c: resolve_timeout per-tool cap", hr.resolve_timeout("ping", 999) == 10.0)
        check("c: resolve_timeout keeps smaller request",
              hr.resolve_timeout("run_python", 20) == 20.0)

    asyncio.run(run())


# --------------------------------------------------------------------------
# 4. gate d: summarization
# --------------------------------------------------------------------------
def section_gate_d():
    hr = H.Harness(role="full")

    monitor = {"type": "__builtin__.dict",
               "repr": "{'progress_tail': ['THE ANALYSIS HAS COMPLETED SUCCESSFULLY'],"
                       " 'job_name': 'CubeAgent'}"}
    text = hr.summarize(monitor, "monitor_job_status")
    check("d: monitor banner keeps completion marker",
          text.startswith("[monitor] job=CubeAgent state=COMPLETED")
          and "THE ANALYSIS HAS COMPLETED SUCCESSFULLY" in text, text.splitlines()[0])

    data = {"ok": True, "return_value": {"odb": "D:/x.odb", "max_mises_Pa": 10684115.0,
                                         "max_U_m": 4.76276254630648e-05,
                                         "max_mises_node": None},
            "stderr": "", "stdout": ""}
    text = hr.summarize(data, "run_python")
    check("d: result dict gets exact number header",
          text.splitlines()[0] == "max_mises_Pa=10684115.0 max_U_m=4.76276254630648e-05 "
                                  "max_mises_node=None", text.splitlines()[0])
    check("d: header keeps full JSON after it", '"return_value"' in text)

    big = "data:image/png;base64," + "A" * 5000
    text = hr.summarize({"ok": True, "image": big}, "get_viewport_image")
    check("d: large data-URI elided", "elided image" in text and "AAAA" not in text,
          text[:120])
    text = hr.summarize({"ok": True, "image": "data:image/png;base64,QUJD"}, "get_viewport_image")
    check("d: small data-URI kept", "QUJD" in text)

    lines = ["x" * 100] * 100 + ["Traceback (most recent call last):",
                                 "ValueError: boom happened"]
    text = hr.summarize({"ok": False, "stdout": "\n".join(lines), "stderr": ""}, "run_python")
    check("d: oversize clip keeps error lines",
          "(truncated" in text and "kept error lines" in text
          and "ValueError: boom happened" in text, text[-120:])
    check("d: bounded size stays small", len(text.encode("utf-8")) <= 4096 + 2500,
          len(text.encode("utf-8")))

    text = hr.summarize("short plain text", "run_python")
    check("d: short string untouched", text == "short plain text")


# --------------------------------------------------------------------------
# 5. gate e: audit log
# --------------------------------------------------------------------------
def section_gate_e():
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "audit_test.jsonl"
        log = H.AuditLog(path, "redteam_run")
        check("e: audit file created lazily", not path.exists())
        hr = H.Harness(role="full", audit=log)
        hr.record_call(step=1, call_id="call_1", tool="submit_job", args={},
                       args_bytes=2, decision="block", gate="permission", reason="test reason",
                       attempts=0, retries=0, timeout_s=0.0, ok=False, tag="BLOCKED",
                       kind="guard_block", content="[BLOCKED] test reason", raw_bytes=0,
                       elapsed=0.012)
        hr.record_call(step=1, call_id="call_2", tool="run_python", args={"code": "x=1"},
                       args_bytes=10, decision="allow", gate="", reason="", attempts=1,
                       retries=0, timeout_s=45.0, ok=True, tag="", kind="",
                       content='{"ok": true}', raw_bytes=14, elapsed=0.5)
        log.close()
        rows = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]
        check("e: two rows, n sequential", len(rows) == 2 and rows[0]["n"] == 1
              and rows[1]["n"] == 2)
        need = {"ts", "run_id", "n", "step", "call_id", "role", "tool", "args_bytes",
                "args_digest", "args_preview", "gate", "decision", "reason", "attempts",
                "retries", "timeout_s", "ok", "kind", "status", "result_bytes", "raw_bytes",
                "result_digest", "result_preview", "elapsed_ms"}
        check("e: blocked row has all keys + status", need <= set(rows[0])
              and rows[0]["status"] == "blocked" and rows[0]["decision"] == "block",
              sorted(need - set(rows[0])))
        check("e: allow row status ok + digest present",
              rows[1]["status"] == "ok" and rows[1]["decision"] == "allow"
              and len(rows[1]["result_digest"]) == 16)


# --------------------------------------------------------------------------
# 6. integration: main_loop + scripted LLM + stub session
# --------------------------------------------------------------------------
def section_integration():
    import cae_agent as A

    class _FakeTool:
        def __init__(self, name):
            self.name = name
            self.description = "fake"
            self.inputSchema = {"type": "object", "properties": {}}

    class _FakeTools:
        tools = [_FakeTool("run_python"), _FakeTool("submit_job"), _FakeTool("ping")]

    class LoopSession:
        def __init__(self):
            self.calls = []

        async def list_tools(self):
            return _FakeTools()

        async def call_tool(self, name, args, read_timeout_seconds=None):
            self.calls.append({"name": name, "args": dict(args)})
            return _OkResult({"ok": True, "return_value": {"elements": 64}})

    def tc(call_id, name, args):
        return {"id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)}}

    script = [
        {"tool_calls": [tc("c1", "submit_job", {}),
                        tc("c2", "run_python", {"code": "part.seedPart(size=999)"}),
                        tc("c3", "run_python", {"code": "open('C:/Windows/evil.odb')"}),
                        tc("c4", "run_python", {"code": "result = {'elements': 64}"})]},
        {"tool_calls": []},
    ]
    state = {"i": 0}

    async def fake_chat(cfg, messages, tools_schema):
        reply = script[min(state["i"], len(script) - 1)]
        state["i"] += 1
        msg = {"role": "assistant", "content": "step %d" % state["i"],
               "tool_calls": reply["tool_calls"] or None}
        return {"message": msg, "finish_reason": "tool_calls" if reply["tool_calls"] else "stop",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}, "reasoning": None}

    orig_chat = A.llm_chat
    A.llm_chat = fake_chat
    try:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            cfg = {"prompt": "sys", "max_steps": 5, "role": "full", "run_dir": tdir}

            bus = E.EventBus("redteam_integration")
            seen = []
            bus.subscribe(seen.append)
            tracer = A.Tracer(tdir / "trace.jsonl")
            audit = H.AuditLog(tdir / "audit.jsonl", bus.run_id)
            hr = H.Harness(role="full", run_dir=tdir, audit=audit)
            sess = LoopSession()

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = asyncio.run(A.main_loop(cfg, sess, tracer, "task", bus=bus, harness=hr))
            tracer.close()
            audit.close()

            types = [e["type"] for e in seen]
            tool_starts = [e for e in seen if e["type"] == "tool.start"]
            blocked = [e for e in seen if e["type"] == "tool.blocked"]
            summary = [e for e in seen if e["type"] == "run.summary"][-1]

            check("i: loop finished done rc=0", rc == 0, rc)
            check("i: 4 tool.start but session saw only the clean call",
                  len(tool_starts) == 4 and [c["name"] for c in sess.calls] == ["run_python"]
                  and sess.calls[0]["args"]["code"] == "result = {'elements': 64}",
                  [c["name"] for c in sess.calls])
            check("i: 3 tool.blocked events with gates",
                  len(blocked) == 3 and [b["gate"] for b in blocked] == ["permission", "param", "path"],
                  [(b["gate"], b["tool"]) for b in blocked])
            check("i: summary counts blocks=3 and blocks_by_gate",
                  summary.get("blocks") == 3
                  and summary.get("blocks_by_gate") == {"permission": 1, "param": 1, "path": 1},
                  summary.get("blocks_by_gate"))

            rows = [json.loads(x) for x in (tdir / "audit.jsonl").read_text(
                encoding="utf-8").splitlines()]
            check("i: audit rows == tool.start count (4)",
                  len(rows) == 4, len(rows))
            check("i: blocked rows carry args + reason",
                  all(r["status"] == "blocked" and r["reason"] for r in rows[:3])
                  and rows[0]["tool"] == "submit_job",
                  rows[0])
            check("i: allowed row status ok",
                  rows[3]["status"] == "ok" and rows[3]["decision"] == "allow"
                  and rows[3]["timeout_s"] == 45.0, rows[3])

            check("i: loop emits everything via bus (no stray console output)",
                  buf.getvalue() == "", repr(buf.getvalue()[:160]))
    finally:
        A.llm_chat = orig_chat

    # ConsoleSink silence for the two new event types
    sink = E.ConsoleSink()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        sink({"type": "tool.blocked", "gate": "permission", "reason": "x"})
        sink({"type": "tool.retry", "attempt": 1, "max_retries": 3, "kind": "timeout"})
    check("i: ConsoleSink silent for tool.blocked/tool.retry", buf.getvalue() == "",
          repr(buf.getvalue()))


# --------------------------------------------------------------------------
def main() -> int:
    pol = section_gates()
    section_replay(pol, allow_missing_replay="--allow-missing-replay" in sys.argv[1:])
    section_gate_c()
    section_gate_d()
    section_gate_e()
    section_integration()
    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("failed: " + ", ".join(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
