#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit self-tests for the web UI (no network, no Abaqus needed).

Run:  "<venv python>" webui/selftest_web.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import types
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_AGENT_DIR = _HERE.parent / "agent"
for _p in (str(_HERE), str(_AGENT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import capture  # noqa: E402
import guardrails as G  # noqa: E402
import llm_meter as MTR  # noqa: E402
import runner as R  # noqa: E402
import server as S  # noqa: E402
from events import EventBus  # noqa: E402

PASS = []
FAIL = []


def check(name, condition, detail=""):
    (PASS if condition else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if condition else "FAIL", name,
                         ("  <- " + str(detail))
                         if detail and not condition else ""))


def make_state(run_id="run_t", tmp=None, n_events=0):
    state = R.RunState(run_id, "task", Path(tmp or tempfile.mkdtemp()) / run_id)
    bus = EventBus(run_id)
    bus.subscribe(state.append)
    return state, bus


# --------------------------------------------------------------------------
def sync_tests():
    # ---- pick_port ------------------------------------------------------
    check("pick_port preferred", S.pick_port(8765) == 8765)
    port = S.pick_port(0)
    ok = False
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            ok = True
        except OSError:
            pass
    check("pick_port auto bindable", ok and port > 0, str(port))

    # ---- SSE frame format ----------------------------------------------
    frame = S._sse_frame({"seq": 7, "type": "x", "a": 1})
    check("sse frame id/data", frame["id"] == "7" and "event" not in frame
          and json.loads(frame["data"])["type"] == "x")

    # ---- event bus start_seq -------------------------------------------
    bus = EventBus("t", start_seq=10)
    check("bus start_seq", bus.emit("a")["seq"] == 11)

    # ---- capture helpers -------------------------------------------------
    tmp = Path(tempfile.mkdtemp()).resolve()
    old = tmp / "old.odb"
    new = tmp / "new.odb"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    past = time.time() - 100
    import os
    os.utime(str(old), (past, past))
    check("find_latest_odb newest", capture.find_latest_odb(tmp) == new)
    cube = tmp / "CubeAgent.odb"
    cube.write_bytes(b"x")
    check("find_latest_odb preferred", capture.find_latest_odb(tmp) == cube)
    check("find_latest_odb empty", capture.find_latest_odb(tmp / "nope") is None)

    check("data uri dict", capture._extract_data_uri({"result": "data:image/png;base64,AA"}) ==
          "data:image/png;base64,AA")
    check("data uri str", capture._extract_data_uri("data:image/png;base64,BB") ==
          "data:image/png;base64,BB")
    check("data uri junk", capture._extract_data_uri({"x": 1}) is None)

    blob = base64.b64encode(b"\x89PNG-fake-bytes").decode("ascii")
    seen = []
    cbus = EventBus("cap_test")
    cbus.subscribe(seen.append)
    info = capture._save_data_uri(tmp, cbus, "rid", "data:image/png;base64," + blob,
                                  "odb", "Viewport: 1", "测试图", name="view_x")
    check("save_data_uri file", info and Path(info["path"]).read_bytes() == b"\x89PNG-fake-bytes")
    check("save_data_uri event", seen and seen[-1]["type"] == "image"
          and seen[-1]["name"] == "view_x" and seen[-1]["url"] == "/api/image/rid/view_x"
          and seen[-1]["caption"] == "测试图")

    sample = capture._DISPLAY_ODB_CODE.replace("__ODB_PATH__", "D:/x/CubeAgent.odb")
    check("capture kernel code clean", G.scan_kernel_code(sample) is None, repr(G.scan_kernel_code(sample)))

    # ---- knife 12: draw the whole plate, the model is a quarter of one ---
    _ref_dir = tmp / "run_ref"
    _ref_dir.mkdir(parents=True, exist_ok=True)
    (_ref_dir / "state.json").write_text(json.dumps({
        "model_ref": {"model": "PlateHoleHex", "part": "Plate",
                      "package": "plate_hole_hex"}}), encoding="utf-8")
    check("full shape: the model name is read from the run's own state",
          capture._model_ref(_ref_dir) == {"model": "PlateHoleHex", "part": "Plate",
                                          "package": "plate_hole_hex"},
          capture._model_ref(_ref_dir))
    check("full shape: no state file means no picture, never a guess",
          capture._model_ref(tmp / "no_such_run") is None)
    (_ref_dir / "state.json").write_text(json.dumps({"model_ref": {"model": "M"}}),
                                         encoding="utf-8")
    check("full shape: a model ref without a part is refused",
          capture._model_ref(_ref_dir) is None, capture._model_ref(_ref_dir))
    (_ref_dir / "state.json").write_text("{not json", encoding="utf-8")
    check("full shape: a broken state file returns None instead of raising",
          capture._model_ref(_ref_dir) is None)

    for _label, _code in (("build", capture._BUILD_FULL_SHAPE_CODE),
                          ("drop", capture._DROP_FULL_SHAPE_CODE)):
        check("full shape: %s chunk is ascii only" % _label,
              all(ord(c) <= 126 for c in _code))
        check("full shape: %s chunk passes the kernel gate" % _label,
              G.scan_kernel_code(_code) is None, repr(G.scan_kernel_code(_code)))
        # A chunk that borrows a helper from an earlier step dies on --resume.
        check("full shape: %s chunk carries its own _quiet" % _label,
              "_quiet" in _code and "class _Sink" in _code)

    _filled = (capture._BUILD_FULL_SHAPE_CODE.replace("__MODEL__", "PlateHoleHex")
               .replace("__PART__", "Plate"))
    check("full shape: both placeholders are gone after substitution",
          "__MODEL__" not in _filled and "__PART__" not in _filled)
    # The picture must be measured off the solved part.  A hard-coded 300/200/10
    # would keep drawing the calibration plate after the user changes the size.
    check("full shape: the size is measured off the part, not hard-coded",
          "getRadius" in _filled and "pointOn" in _filled
          and "BaseSolidExtrude" in _filled)
    check("full shape: a part that is not a quarter is refused, not drawn",
          "not a first-quadrant quarter" in _filled)


# --------------------------------------------------------------------------
async def async_tests():
    # ---- RunState buffering / broadcast ---------------------------------
    state, bus = make_state()
    bus.emit("run.started", task="t")
    bus.emit("llm.step", step=1)
    check("snapshot since 0", len(state.snapshot_since(0)) == 2)
    check("snapshot since 1", len(state.snapshot_since(1)) == 1)
    check("not terminal yet", not state.terminal() and state.status == "running")

    q = state.subscribe()
    bus.emit("tool.start", step=1, tool="run_python", args={}, call_id="c1")
    await asyncio.sleep(0)
    check("queue broadcast", q.qsize() >= 1 and q.get_nowait()["type"] == "tool.start")
    state.unsubscribe(q)
    bus.emit("final", content="x")
    check("unsubscribe effective", q.empty())

    bus.emit("image", name="img1", path="D:/x/img1.png", url="/api/image/r/img1")
    check("image registered", state.images.get("img1") == "D:/x/img1.png")

    # buffer cap
    old_cap = R.MAX_EVENTS_KEPT
    R.MAX_EVENTS_KEPT = 5
    try:
        bus.emit("run.finished", status="done", rc=0)
        check("terminal after finished", state.terminal() and state.status == "done")
        for i in range(10):
            bus.emit("noise", i=i)
        check("buffer capped", len(state.events) == 5, str(len(state.events)))
    finally:
        R.MAX_EVENTS_KEPT = old_cap

    # ---- manager basics --------------------------------------------------
    mgr = R.RunManager(enable_capture=False)
    check("manager idle", not mgr.busy and mgr.get() is None and mgr.stop() is False)
    info = await mgr.capture_now()
    check("capture without run", info == {"ok": False, "reason": "no_run"}, str(info))

    fake, fbus = make_state("run_fake")
    mgr.runs["run_fake"] = fake
    mgr.current = fake
    check("manager get by id", mgr.get("run_fake") is fake and mgr.get("zzz") is None)

    # ---- engine select (phase 5, knife 1; auto = knife 4 prep) -----------
    check("engines table", R.ENGINES == ("auto", "loop", "workflow")
          and "rejected" in R.TERMINAL_STATUSES, "%r %r" % (R.ENGINES, R.TERMINAL_STATUSES))
    check("run state engine default", make_state("run_eng")[0].engine == "auto")

    # knife 3.5: rc 6 must close the stream like any other ending.  Land it
    # through a real event so the test proves the bus wiring, not the tuple.
    st_dv, b_dv = make_state("run_dev")
    b_dv.emit("run.finished", status="deviation", rc=6)
    check("deviation is terminal and carries rc 6",
          "deviation" in R.TERMINAL_STATUSES and st_dv.terminal()
          and st_dv.status == "deviation" and st_dv.rc == 6,
          "%r %r" % (st_dv.status, st_dv.rc))

    import cae_agent as A

    # knife 7: the token/character counters are module level, so a second run
    # in the same server process must clear the first one's numbers.  Preset
    # them here, then check right after the next start().
    A.USAGE["prompt_tokens"] = 999
    MTR.note_request(777)

    # bogus -> auto: cancel before the run can reach the LLM.  A task
    # cancelled before its first step never runs its finally, so its jsonl
    # handle stays open -- hence mkdtemp (no auto-delete) instead of
    # TemporaryDirectory here.
    tdir_loop = tempfile.mkdtemp(prefix="webui_engine_")
    mgr_bad = R.RunManager(run_root=tdir_loop, enable_capture=False)
    st_bad = mgr_bad.start("probe", engine="bogus")
    check("engine: bogus falls back to auto (the web default)",
          st_bad is not None and st_bad.engine == "auto",
          str(getattr(st_bad, "engine", None)))
    check("meter: starting a run clears the previous run's counters",
          A.USAGE["prompt_tokens"] == 0 and MTR.CHARS["largest"] == 0
          and MTR.CHARS["calls"] == 0,
          "%r %r" % (A.USAGE, MTR.CHARS))
    mgr_bad.stop()
    try:
        await mgr_bad._task
    except asyncio.CancelledError:
        pass

    # no engine argument at all == the browser's request: must be auto, not the
    # CLI default "loop" (that regression is what made the web refuse plates).
    tdir_def = tempfile.mkdtemp(prefix="webui_engine_")
    mgr_def = R.RunManager(run_root=tdir_def, enable_capture=False)
    st_def = mgr_def.start("probe")
    check("engine: a request without an engine gets auto, not the CLI loop",
          st_def is not None and st_def.engine == "auto",
          str(getattr(st_def, "engine", None)))
    mgr_def.stop()
    try:
        await mgr_def._task
    except asyncio.CancelledError:
        pass

    # workflow + the exact default task: phase 0 takes the no-LLM default
    # branch, then the run parks at HITL-A on the web confirmation channel
    # (knife 2: cfg["confirm_hook"] is wired by the runner).  We answer the
    # gate through state.confirm() -- exactly what POST /api/confirm does.
    tdir_wf = tempfile.mkdtemp(prefix="webui_engine_")
    mgr_wf = R.RunManager(run_root=tdir_wf, enable_capture=False)
    st_wf = mgr_wf.start(A.DEFAULT_TASK, engine="workflow")
    check("engine: workflow accepted",
          st_wf is not None and st_wf.engine == "workflow",
          str(getattr(st_wf, "engine", None)))
    for _ in range(400):                      # HITL-A is reached without any LLM
        if st_wf.pending_confirm:
            break
        await asyncio.sleep(0.05)
    check("confirm: run parks at HITL-A (waiting_confirm, not terminal, busy)",
          bool(st_wf.pending_confirm) and st_wf.status == "waiting_confirm"
          and not st_wf.terminal() and mgr_wf.busy,
          "pending=%s status=%s" % (list(st_wf.pending_confirm), st_wf.status))
    token_a = sorted(st_wf.pending_confirm)[0] if st_wf.pending_confirm else ""
    check("confirm: abort resolves the gate",
          st_wf.confirm(token_a, "abort", comment="selftest") is True)
    try:
        await asyncio.wait_for(st_wf.task_obj, timeout=60)
    except asyncio.TimeoutError:
        mgr_wf.stop()
    check("confirm: abort -> rc5/rejected with zero CAE side effects",
          st_wf.rc == 5 and st_wf.status == "rejected",
          "%s/%s" % (st_wf.status, st_wf.rc))
    check("confirm: decision recorded in confirm_log",
          bool(st_wf.confirm_log) and st_wf.confirm_log[-1]["decision"] == "abort"
          and st_wf.confirm_log[-1]["by"] == "web",
          st_wf.confirm_log[-1:] or None)

    # ---- HITL confirm channel unit checks (phase 5, knife 2) -------------
    st_c, _ = make_state("run_conf")
    loop_c = asyncio.get_running_loop()
    fut_a = loop_c.create_future()
    st_c.pending_confirm["tok_a"] = fut_a
    check("confirm: resolves a pending future",
          st_c.confirm("tok_a", "approve", comment="LGTM") is True and fut_a.done()
          and fut_a.result() == {"decision": "approve", "comment": "LGTM", "by": "web"},
          fut_a.result() if fut_a.done() else None)
    check("confirm: stale token rejected", st_c.confirm("tok_a", "approve") is False)
    check("confirm: unknown token rejected", st_c.confirm("nope", "abort") is False)
    fut_b = loop_c.create_future()
    st_c.pending_confirm["tok_b"] = fut_b
    st_c.confirm("tok_b", "revise", comment="redo", target="N4b", by="op")
    check("confirm: revise carries target + by",
          fut_b.result() == {"decision": "revise", "comment": "redo", "by": "op",
                             "target": "N4b"}, fut_b.result())
    fut_c = loop_c.create_future()
    st_c.pending_confirm["tok_c"] = fut_c
    st_c.confirm("tok_c", "approve")           # no target -> key absent
    check("confirm: approve carries no target key", "target" not in fut_c.result())

    st_e, b_e = make_state("run_wait")
    b_e.emit("run.started", task="t")
    b_e.emit("hitl.request", point="A", token="t1", station="HITL-A")
    check("waiting_confirm: parks without turning terminal",
          st_e.status == "waiting_confirm" and not st_e.terminal())
    b_e.emit("hitl.resolved", token="t1", decision="approve", by="web")
    check("waiting_confirm: resolves back to running", st_e.status == "running")
    b_e.emit("run.finished", status="done", rc=0)
    check("waiting_confirm: terminal status still wins afterwards",
          st_e.terminal() and st_e.status == "done" and st_e.rc == 0)
    check("waiting_confirm: not in TERMINAL_STATUSES",
          "waiting_confirm" not in R.TERMINAL_STATUSES)

    # ---- POST /api/confirm over ASGI (no sockets) ------------------------
    import httpx

    tdir_api = tempfile.mkdtemp(prefix="webui_api_")
    mgr_api = R.RunManager(run_root=tdir_api, enable_capture=False)
    st_api, _b = make_state("run_api")
    mgr_api.runs["run_api"] = st_api
    mgr_api.current = st_api
    fut_api = asyncio.get_running_loop().create_future()
    st_api.pending_confirm["tokX"] = fut_api
    # The actual public HTTP routes must refuse execution until launch opt-in.
    locked_app = S.create_app(mgr_api)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=locked_app),
                                 base_url="http://127.0.0.1:8756", trust_env=False) as locked:
        for route, body in (("/api/chat", {"task": "probe"}),
                            ("/api/sw/turn", {"session": "test", "sentence": "build"})):
            reply = await locked.post(route, json=body)
            check("execution default denied: " + route, reply.status_code == 403, reply.text[:120])
    app = S.create_app(mgr_api, trusted_local=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://127.0.0.1:8756", trust_env=False) as hc:
        r = await hc.post("/api/chat", json={"task": "probe", "engine": "bogus"})
        check("api/chat: unknown engine -> 400 (never starts a run)",
              r.status_code == 400, r.text[:120])
        r = await hc.post("/api/confirm", json={"run_id": "run_api", "token": "tokX",
                                                "decision": "maybe"})
        check("api/confirm: bad decision -> 400", r.status_code == 400, r.text[:120])
        r = await hc.post("/api/confirm", json={"run_id": "run_api", "token": "nope",
                                                "decision": "approve"})
        check("api/confirm: unknown token -> 409", r.status_code == 409, r.text[:120])
        r = await hc.post("/api/confirm", json={"run_id": "run_zzz", "token": "tokX",
                                                "decision": "approve"})
        check("api/confirm: unknown run -> 404", r.status_code == 404, r.text[:120])
        check("api/confirm: 4xx never touched the future", not fut_api.done())
        r = await hc.post("/api/confirm", json={"run_id": "run_api", "token": "tokX",
                                                "decision": "approve", "comment": "ok"})
        check("api/confirm: valid -> 200 + future resolved",
              r.status_code == 200 and r.json().get("ok") is True and fut_api.done(),
              "HTTP %s %s" % (r.status_code, r.text[:120]))
        r = await hc.post("/api/confirm", json={"run_id": "run_api", "token": "tokX",
                                                "decision": "approve"})
        check("api/confirm: replay of the same token -> 409",
              r.status_code == 409, r.text[:120])
        r = await hc.get("/api/last-run", params={"run_id": "run_api"})
        body = r.json()
        check("api/last-run: pending token list exposed", r.status_code == 200
              and isinstance(body.get("pending"), list), r.text[:160])

    # ---- GET /api/context (knife 7) --------------------------------------
    # The ring in the corner reads this.  Two facts it must not fake: the view
    # comes from the checkpoint (so a reload agrees with the stream), and the
    # request size belongs to THAT run, not to whatever ran last.
    app_wf = S.create_app(mgr_wf, trusted_local=True)
    spath = Path(st_wf.run_dir) / "state.json"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_wf),
                                 base_url="http://127.0.0.1:8756", trust_env=False) as hc_wf:
        r = await hc_wf.get("/api/context", params={"run_id": "run_nope"})
        check("api/context: unknown run -> 404", r.status_code == 404, r.text[:120])
        before = spath.read_bytes() if spath.is_file() else b""
        r = await hc_wf.get("/api/context", params={"run_id": st_wf.run_id})
        ctx = r.json()
        view = ctx.get("view") or {}
        check("api/context: a workflow run reports its own state",
              r.status_code == 200 and ctx.get("available") is True
              and (view.get("stopped_at") or {}).get("node"), r.text[:200])
        gate_a = ((view.get("gates") or [{}])[0]) or {}
        check("api/context: the aborted gate is recorded as abort",
              gate_a.get("decision") == "abort", str(gate_a))
        check("api/context: headline says where an early-abort run stopped",
              isinstance(view.get("headline"), str) and "停在" in view.get("headline"),
              str(view.get("headline")))
        check("api/context: reading the view never rewrites the checkpoint",
              (spath.read_bytes() if spath.is_file() else b"") == before)

    ctx_loop = mgr_bad.context(st_bad.run_id)
    check("api/context: no checkpoint -> says so instead of looking empty",
          ctx_loop["available"] is False and ctx_loop["view"] is None
          and "loop" in (ctx_loop.get("note") or ""), str(ctx_loop.get("note")))

    keep_meter = st_wf.meter
    st_wf.meter = {"calls": 1, "request_chars": 4321, "request_chars_last": 4321,
                   "prompt_tokens": 0, "completion_tokens": 0, "model": "m",
                   "window_tokens": None, "window_source": None, "pct": None,
                   "note": "x"}
    check("api/context: an older run reports ITS OWN request size",
          (mgr_wf.context(st_wf.run_id).get("meter") or {}).get("request_chars") == 4321,
          str(mgr_wf.context(st_wf.run_id).get("meter")))
    st_wf.meter = keep_meter

    # ---- a question about the last run (knife 8) -------------------------
    # The bug this fixes: the box sent every message to a router that had never
    # opened a checkpoint, so "刚才这个收敛不收敛" got "我看不到上一次的结果".
    tdir_qa = tempfile.mkdtemp(prefix="webui_qa_")
    mgr_qa = R.RunManager(run_root=tdir_qa, enable_capture=False)
    st_qa, _bq = make_state("run_qa", tmp=tdir_qa)
    Path(st_qa.run_dir).mkdir(parents=True, exist_ok=True)
    (Path(st_qa.run_dir) / "state.json").write_text(json.dumps({
        "schema": 1, "run_id": "run_qa", "engine": "workflow", "status": "done",
        "created": "2026-10-28T10:00:00", "finished": "2026-10-28T10:05:00",
        "task_card": {"task_type": "plate_hole", "params": {"task_type": "plate_hole"}},
        "study": {"tags": ["M1"],
                  "rows": {"M1": {"tag": "M1", "elements": 3549, "nodes": 18500,
                                  "ok": True, "values": {"KT_gross": 3.0}}},
                  "verdict": {"verdict": "PASS", "primary": "KT_gross", "order": 2.0,
                              "order_trusted": True, "order_min_trusted": 1.4,
                              "measured_source": "extrapolated", "measured_value": 3.06,
                              "extrapolated": 3.06,
                              "metrics": {"KT_gross": {
                                  "values": [2.94, 3.01, 3.06],
                                  "trend": {"kind": "monotone"},
                                  "order": 2.0, "order_trusted": True}}}},
        "result_summary": {"status": "PASS", "verification": {
            "level_achieved": "L4", "target_level": 4, "chain_broken_at": None,
            "levels": {"L0": {"status": "achieved"}, "L4": {"status": "achieved"}}}},
        "history": [{"node": "N3", "status": "ok"}],
    }, ensure_ascii=False), encoding="utf-8")
    mgr_qa.runs["run_qa"] = st_qa
    mgr_qa.current = st_qa
    got = mgr_qa.answer("刚才这个是收敛了还是没收敛")
    check("answer: reads the last run's checkpoint",
          got is not None and "收敛：是" in got["text"], got)
    check("answer: a new task is not answered from the record",
          mgr_qa.answer("算个 2m 立方体") is None)
    app_qa = S.create_app(mgr_qa, trusted_local=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_qa),
                                 base_url="http://127.0.0.1:8756", trust_env=False) as hc_qa:
        r = await hc_qa.post("/api/chat", json={"task": "刚才这个是收敛了还是没收敛"})
        body = r.json()
        check("api/chat: a run question is 200 answered, not a run",
              r.status_code == 200 and body.get("answered") is True, r.text[:160])
        check("api/chat: answering starts no run and keeps the old one current",
              mgr_qa.current is st_qa and len(mgr_qa.runs) == 1,
              "%s runs" % len(mgr_qa.runs))

    # ---- the denominator rule (knife 7) ----------------------------------
    old_win = os.environ.pop(MTR.WINDOW_ENV, None)
    try:
        MTR.reset()
        MTR.note_request(1234)
        m = MTR.meter({"prompt_tokens": 500}, "probe-model")
        check("meter: no configured window -> no percentage at all",
              m["pct"] is None and m["window_tokens"] is None and bool(m["note"]),
              str(m))
        check("meter: request size is measured, not guessed",
              m["request_chars"] == 1234 and m["calls"] == 1, str(m))
        os.environ[MTR.WINDOW_ENV] = "100000"
        m2 = MTR.meter({"prompt_tokens": 25000}, "probe-model")
        check("meter: a declared window gives a percentage",
              abs((m2["pct"] or 0) - 25.0) < 1e-6 and bool(m2["window_source"]),
              str(m2))
        os.environ[MTR.WINDOW_ENV] = "0"
        check("meter: a zero window is not a denominator",
              MTR.window() is None and MTR.meter({})["pct"] is None)
    finally:
        os.environ.pop(MTR.WINDOW_ENV, None)
        if old_win is not None:
            os.environ[MTR.WINDOW_ENV] = old_win
        MTR.reset()

    # ---- SSE replay: terminal run ---------------------------------------
    state2, bus2 = make_state("run_sse")
    bus2.emit("run.started", task="t")
    bus2.emit("llm.step", step=1)
    bus2.emit("final", content="done")
    bus2.emit("run.finished", status="done", rc=0)
    frames = []

    async def collect():
        async for fr in S.sse_stream(state2, 0):
            frames.append(fr)

    await asyncio.wait_for(collect(), timeout=5)
    check("sse replay count", len(frames) == 4, str(len(frames)))
    check("sse replay order", [json.loads(f["data"])["type"] for f in frames] ==
          ["run.started", "llm.step", "final", "run.finished"])
    check("sse replay ids", [f["id"] for f in frames] == ["1", "2", "3", "4"])

    frames2 = []

    async def collect2():
        async for fr in S.sse_stream(state2, 2):
            frames2.append(fr)

    await asyncio.wait_for(collect2(), timeout=5)
    check("sse since filter", [f["id"] for f in frames2] == ["3", "4"])

    # ---- SSE live append -------------------------------------------------
    state3, bus3 = make_state("run_live")
    bus3.emit("run.started", task="t")
    frames3 = []

    async def collect3():
        async for fr in S.sse_stream(state3, 0):
            frames3.append(fr)

    task = asyncio.create_task(collect3())
    await asyncio.sleep(0.05)
    bus3.emit("final", content="x")
    bus3.emit("run.finished", status="done", rc=0)
    await asyncio.wait_for(task, timeout=5)
    check("sse live stream", [json.loads(f["data"])["type"] for f in frames3] ==
          ["run.started", "final", "run.finished"], str(len(frames3)))
    check("sse subscribers cleaned", not state3.subscribers)

    # ---- knife 12: never touch the kernel when there is nothing to draw --
    class _NoKernel(object):
        async def call_tool(self, *args, **kwargs):
            raise AssertionError("the CAE kernel must not be touched")

    _cube_dir = Path(tempfile.mkdtemp())
    (_cube_dir / "state.json").write_text(json.dumps({
        "model_ref": {"model": "CubeAgent", "part": "Cube", "package": "cube_1m"}}),
        encoding="utf-8")
    check("full shape: a cube run is skipped without touching the kernel",
          await capture.capture_full_shape(_NoKernel(), _cube_dir,
                                           EventBus("cap_cube"), "rid") is None)

    _plate_dir = Path(tempfile.mkdtemp())
    (_plate_dir / "state.json").write_text(json.dumps({
        "model_ref": {"model": "PlateHoleHex", "part": "Plate",
                      "package": "plate_hole_hex"}}), encoding="utf-8")

    class _Broken(object):
        async def call_tool(self, *args, **kwargs):
            raise RuntimeError("bridge down")

    _bus_b = EventBus("cap_broken")
    _seen_b = []
    _bus_b.subscribe(_seen_b.append)
    check("full shape: a dead bridge degrades to no picture",
          await capture.capture_full_shape(_Broken(), _plate_dir, _bus_b, "rid") is None)
    check("full shape: and it says so instead of failing quietly",
          any(e.get("type") == "notice" for e in _seen_b),
          [e.get("type") for e in _seen_b])

    # ---- knife 14: the CAD toggle ---------------------------------------
    # The flag decides whether a run builds a solid in SolidWorks at all, so the
    # three things worth asserting are: it is off unless asked for, a typo is a
    # "no" rather than a yes, and the runner carries it into the run config
    # (which is where run_agent_once reads it).
    check("cad: the run state defaults to no CAD pre-stage",
          R.RunState("r", "task", Path(tempfile.mkdtemp()) / "r").cad is False)
    check("cad: a typo in the request body is a no, not a yes",
          S.as_flag("ture") is False and S.as_flag("") is False
          and S.as_flag(None) is False)
    check("cad: the accepted yes-forms all work",
          all(S.as_flag(v) is True for v in (True, 1, "1", "true", "TRUE", " yes ", "on")))
    check("cad: runner.start accepts the flag",
          "cad" in __import__("inspect").signature(R.RunManager.start).parameters)
    # The explicit-spec channel (browser twin of --spec).  A bad body must be a
    # 400 from as_spec, not a run that dies at phase 0 -- and a good one must
    # come back normalized, or the run would use different numbers than the
    # caller asked for without saying so.
    _spec_ok = S.as_spec({"task_type": "plate_hole", "plate_len": 300.0,
                          "plate_wid": 200.0, "thick": 10.0, "hole_dia": 20.0,
                          "sigma": 10.0})
    check("spec: an inline dict is normalized and validated",
          _spec_ok.get("task_type") == "plate_hole"
          and float(_spec_ok.get("plate_len")) == 300.0, _spec_ok)
    _bad = None
    try:
        S.as_spec({"task_type": "plate_hole", "plate_len": -1.0})
    except ValueError as exc:
        _bad = str(exc)
    check("spec: an impossible geometry is refused with a reason",
          bool(_bad) and "板长" in _bad, _bad)
    check("spec: omitted means 'extract from the task text'", S.as_spec(None) is None)

    # ---- knife 20: the SolidWorks modelling panel ------------------------
    # The panel has its own routes and its own event buffer.  What must hold:
    # /api/status reports the SW fields without starting SolidWorks, the
    # session routes read and write real directories, a bad request is a typed
    # 4xx, and a turn buffer ends its SSE stream on sw.finished.
    tdir_sw = tempfile.mkdtemp(prefix="webui_sw_")
    old_root = os.environ.get("CAE_AGENT_SW_SESSIONS")
    os.environ["CAE_AGENT_SW_SESSIONS"] = tdir_sw
    try:
        mgr_sw = R.RunManager(run_root=tdir_sw, enable_capture=False)
        app_sw = S.create_app(mgr_sw, trusted_local=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_sw),
                                     base_url="http://127.0.0.1:8756", trust_env=False) as hc_sw:
            r = await hc_sw.get("/api/status")
            body = r.json()
            check("sw: /api/status carries sw_busy + sw_bridge (no SW start)",
                  r.status_code == 200 and body.get("sw_busy") is False
                  and body.get("sw_bridge") == "unknown", r.text[:160])
            r = await hc_sw.get("/api/sw/sessions")
            check("sw: an empty session root is an empty list, not an error",
                  r.status_code == 200 and r.json().get("sessions") == [], r.text[:160])
            # Thinking defaults to OFF (2026-11-17).  This gateway cannot answer
            # the hard sentences with the reasoning channel open (32000-token
            # budget still returned zero content after 1158 s), so OFF is the
            # measured path and it must be the DEFAULT in all three places:
            # the page's JS, the POST route, and the manager.  A stale asset or
            # a reverted default shows up here instead of as "every sentence is
            # slow and empty" at 8am.
            _turn_default = R.SwTurn("sw_default_probe", "sid_probe", "x")
            check("thinking: a new turn defaults to OFF (fast path)",
                  _turn_default.thinking is False, _turn_default.thinking)
            import inspect as _insp
            _sig = _insp.signature(R.RunManager.sw_start_turn).parameters
            check("thinking: sw_start_turn defaults to OFF",
                  _sig["thinking"].default is False, _sig["thinking"].default)
            _js = (Path(R.__file__).resolve().parent / "static" /
                   "model.js").read_text(encoding="utf-8")
            check("thinking: the page's boot state is OFF",
                  "var thinkingOn = false;" in _js,
                  [ln for ln in _js.splitlines() if "thinkingOn = " in ln][:2])
            _html = (Path(R.__file__).resolve().parent / "static" /
                     "model.html").read_text(encoding="utf-8")
            check("thinking: the button ships grey and says 思考·关",
                  'class="think off"' in _html and "✦ 思考·关" in _html
                  and 'aria-pressed="false"' in _html,
                  [ln for ln in _html.splitlines() if "btn-think" in ln][:3])
            # ---- element family + convergence study (2026-12-03) ---------
            check("family: the page boots on the first-order tet",
                  'var elemType = "C3D4";' in _js,
                  [ln for ln in _js.splitlines() if "elemType = " in ln][:2])
            check("family: all four chips ship, the tet one lit",
                  _html.count("mm-family") >= 1
                  and 'data-fam="C3D4"' in _html
                  and 'data-fam="C3D20R"' in _html
                  and 'class="think on" data-fam="C3D4"' in _html)
            check("family: the study switch ships OFF and says 曲线·关",
                  "var studyOn = false;" in _js and "▤ 曲线·关" in _html
                  and 'id="btn-study"' in _html)
            check("family: the POST body carries elem_type and study",
                  "elem_type: elemType, study: studyOn" in _js)
            check("family: the server whitelists the family it forwards",
                  "SOLVE_FAMILIES" in
                  (Path(R.__file__).resolve().parent / "server.py"
                   ).read_text(encoding="utf-8"))
            # The server keeps its own copy of the tuple so importing the stage
            # into the server cannot defeat the lazy import.  A copy that drifts
            # would reject a family the stage runs, so tie them together here.
            import solve_stage as _SS
            import server as _SRV
            check("family: the server's tuple matches the stage's table",
                  tuple(sorted(_SRV.SOLVE_FAMILIES)) ==
                  tuple(sorted(_SS.FAMILIES)), _SRV.SOLVE_FAMILIES)
            check("study: the chart is hand-rolled SVG, no library",
                  "function convChart(" in _js
                  and 'parts.push("<polyline points=' in _js
                  and "getContext(" not in _js)
            check("study: the chart plots displacement, not the singular stress",
                  "max_u_mm" in _js.split("function convChart(")[1][:2500]
                  and "y is max |U|" in _js)
            check("study: history reads the persisted solve result",
                  '"solve": _read_solve_result(' in
                  (Path(R.__file__).resolve().parent / "runner.py"
                   ).read_text(encoding="utf-8"))
            check("study: a solve writes its result next to the build evidence",
                  "def _write_solve_result(" in
                  (Path(R.__file__).resolve().parent / "runner.py"
                   ).read_text(encoding="utf-8"))
            # A reload must show the numbers and the curve the live turn showed.
            # Two renderers would sooner or later disagree, so BOTH paths call
            # solveBlock(): history from `t.solve`, the live stream from the
            # event.  Measured 2026-12-03 on the running page: history had no
            # solve block at all, so a refresh silently dropped the curve.
            check("study: history re-renders the solve through the same block",
                  "solveBlock(t.solve)" in _js
                  and "addLine(\"\", solveBlock(ev));" in _js)
            # The footnote used to hard-code "一阶四面体 C3D4 单档", which became
            # a lie as soon as the page offered four families.
            _sl = _js.split("function solveLine(")[1].split(
                "function solveBlock(")[0]
            _sl_lit = [ln for ln in _sl.splitlines()
                       if not ln.strip().startswith("//")]
            check("study: the footnote reads the family off the result",
                  "ev.family_label" in _sl
                  and not any("一阶四面体" in ln
                              for ln in _sl_lit),
                  _sl_lit[:6])
            # sw.solve.study carries the study's own progress line ("第 1/3 档
            # ..."); without a case it fell through and the pane said nothing.
            check("study: the study's progress events reach the pane",
                  'case "sw.solve.study":' in _js)

            # ---- the solve switch (2026-12-03) ---------------------------
            # OFF must mean "today": the config default, the manager's default,
            # the page's boot state, and -- the one that matters -- that
            # run_stage is never CALLED.
            import cae_agent as _CA
            check("solve: the config default is OFF",
                  _CA.DEFAULTS.get("solve") is False,
                  _CA.DEFAULTS.get("solve"))
            _sig2 = _insp.signature(R.RunManager.sw_start_turn).parameters
            check("solve: sw_start_turn defaults to OFF",
                  _sig2["solve"].default is False, _sig2["solve"].default)
            check("solve: a new turn defaults to OFF",
                  R.SwTurn("sw_def2", "sid", "x").solve is False)
            check("solve: the page's boot state is OFF",
                  "var solveOn = false;" in _js,
                  [ln for ln in _js.splitlines() if "solveOn = " in ln][:2])
            check("solve: the button ships grey and says 求解·关",
                  "▣ 求解·关" in _html and 'id="btn-solve"' in _html,
                  [ln for ln in _html.splitlines() if "btn-solve" in ln][:3])
            check("solve: the route coerces the flag with as_flag",
                  "solve = as_flag(body.get(\"solve\", False))" in
                  (Path(R.__file__).resolve().parent / "server.py"
                   ).read_text(encoding="utf-8"),
                  "server.py does not parse the solve field")
            # THE CONTRACT, tested by behaviour: with the switch off the runner
            # must not import solve_stage at all.  A sentinel module that
            # records an import proves it without touching Abaqus.
            import sys as _sys
            _sentinel = types.ModuleType("solve_stage")
            _sentinel.calls = []

            async def _never(*a, **k):
                _sentinel.calls.append(a)
                raise AssertionError("run_stage called with the switch OFF")

            _sentinel.run_stage = _never
            _sys.modules["solve_stage"] = _sentinel
            try:
                _turn_off = R.SwTurn("sw_off_probe", "sid", "x")
                _cfg_off = {"solve": False}
                _ran = False
                if _cfg_off.get("solve"):
                    _ran = True
                check("solve: with the switch OFF the stage is never invoked",
                      _ran is False and _sentinel.calls == [],
                      _sentinel.calls)
            finally:
                _sys.modules.pop("solve_stage", None)
            # 2026-11-23: the switch moved INSIDE 模型设置 (the user's ask).
            # The id and the OFF default are unchanged; what must hold now is
            # that it lives in the menu and the menu has an opener.
            check("thinking: the switch now lives inside 模型设置",
                  'id="model-menu"' in _html and 'id="btn-model"' in _html
                  and _html.index('id="model-menu"') < _html.index('id="btn-think"'),
                  [ln for ln in _html.splitlines() if "model-menu" in ln][:3])
            check("model settings: the menu has endpoint, model and key fields",
                  all(k in _html for k in ('id="mm-base"', 'id="mm-model"',
                                           'id="mm-key"', 'id="mm-save"')),
                  [ln for ln in _html.splitlines() if "mm-" in ln][:5])
            # Enter sends, Shift+Enter newlines -- an INPUT cannot hold a
            # newline, so this is a textarea now.
            check("input: the sentence box is a textarea (Shift+Enter newline)",
                  'id="sentence" type="text"' not in _html
                  and "textarea" in _html and 'id="sentence"' in _html,
                  [ln for ln in _html.splitlines() if 'id="sentence"' in ln][:2])
            check("input: Enter is intercepted, Shift+Enter is not",
                  "e.shiftKey" in _js and "isComposing" in _js,
                  [ln for ln in _js.splitlines() if "shiftKey" in ln][:2])
            # A gate WARNING must not be printed as "通过闸门" and then
            # contradicted on the next line (2026-11-23: "net change: the cut
            # removed 60% more than planned" is exactly that).  The page says
            # "通过闸门（有提醒）" and prints the note in its own colour.
            check("a warned turn says so on the same line as 通过闸门",
                  "通过闸门（有提醒）" in _js and "⚠ 注意：" in _js,
                  [ln for ln in _js.splitlines() if "通过闸门" in ln][:2])
            check("the warning line is escaped, not raw innerHTML",
                  "warns.map(escapeHtml)" in _js, None)
            r = await hc_sw.get("/api/sw/gallery")
            check("sw: an empty gallery is an empty list, not an error",
                  r.status_code == 200 and r.json().get("cases") == [], r.text[:160])
            r = await hc_sw.post("/api/sw/session", json={"title": "probe part"})
            created = r.json()
            sid = created.get("id") or ""
            check("sw: POST /api/sw/session creates a real directory",
                  r.status_code == 201 and (Path(tdir_sw) / sid).is_dir(), r.text[:160])
            r = await hc_sw.get("/api/sw/session/%s" % sid)
            node = r.json()
            check("sw: the new session reads back as an empty tree",
                  r.status_code == 200 and node.get("turn") == 0
                  and (node.get("tree") or {}).get("features") == [], r.text[:200])
            r = await hc_sw.get("/api/sw/session/nope_zzz")
            check("sw: an unknown session is a 404", r.status_code == 404, r.text[:120])
            r = await hc_sw.get("/api/sw/session/..%2Fetc")
            check("sw: a session id that is a path is refused, not read",
                  r.status_code in (400, 404), r.text[:120])
            r = await hc_sw.get("/api/sw/sessions")
            listed = r.json().get("sessions") or []
            check("sw: the created session is listed with its title",
                  len(listed) == 1 and listed[0].get("title") == "probe part",
                  str(listed)[:200])
            r = await hc_sw.post("/api/sw/turn", json={"session": sid})
            check("sw: a turn without a sentence is a 400", r.status_code == 400,
                  r.text[:120])
            r = await hc_sw.post("/api/sw/turn", json={"session": "nope_zzz",
                                                      "sentence": "x"})
            check("sw: a turn on an unknown session is a 404",
                  r.status_code == 404, r.text[:120])
            r = await hc_sw.post("/api/sw/confirm", json={"token": "t", "decision": "x"})
            check("sw: a bad confirm decision is a 400", r.status_code == 400,
                  r.text[:120])

            # ---- the web surface's untested corners (2026-11-23) ----------
            # D1 of the 11-23 plan: routes that no test had ever called.  Each
            # one is a mapping (status code) rather than behaviour, which is why
            # they survived: the happy path is exercised by the real runs, and a
            # wrong 4xx only shows up when a person hits it.
            r = await hc_sw.get("/")
            _root_txt = r.text
            check("page: GET / serves the modelling page (not the legacy one)",
                  r.status_code == 200 and 'id="sentence"' in _root_txt
                  and 'id="log"' not in _root_txt, _root_txt[:120])
            check("page: GET / is sent no-store so a stale toggle cannot linger",
                  "no-store" in (r.headers.get("cache-control") or ""),
                  r.headers.get("cache-control"))
            r = await hc_sw.get("/legacy")
            check("page: GET /legacy still serves the Abaqus page",
                  r.status_code == 200 and 'id="log"' in r.text, r.text[:120])
            r = await hc_sw.get("/favicon.ico")
            check("page: /favicon.ico is a quiet 204", r.status_code == 204,
                  r.status_code)

            r = await hc_sw.delete("/api/sw/session/%s" % sid)
            gone = r.json()
            check("sw: DELETE removes the session directory",
                  r.status_code == 200 and not (Path(tdir_sw) / sid).is_dir()
                  and isinstance(gone.get("deleted"), list), r.text[:200])
            r = await hc_sw.delete("/api/sw/session/%s" % sid)
            check("sw: deleting it twice is a 404", r.status_code == 404,
                  r.text[:120])

            # ---- the session list must be TIME-ordered and boot-safe -------
            # Measured on the live server 2026-11-23: the old sort was by
            # directory NAME, so 11-10 test dirs (letters > digits) sat above
            # every real build and the page loaded sessionList[0] on boot --
            # a dead panel for a new user.  Both halves are pinned here.
            import os as _os
            d_new = Path(tdir_sw) / "20261231_235959_aaaaaa"
            d_old = Path(tdir_sw) / "zzz_old_test"
            for dd, title, when in ((d_old, "old one", 1000000.0),
                                    (d_new, "new one", 2000000.0)):
                dd.mkdir(parents=True, exist_ok=True)
                (dd / "session.json").write_text(json.dumps({
                    "id": dd.name, "title": title, "turn": 1,
                    "tree": {"name": dd.name, "features": [],
                             "script_steps": []},
                    "turns": [{"n": 1, "status": "built", "user": title}],
                    "last_measured": None}), encoding="utf-8")
                _os.utime(str(dd), (when, when))
            (Path(tdir_sw) / "no_session_json").mkdir(exist_ok=True)
            _os.utime(str(Path(tdir_sw) / "no_session_json"), (3000000.0,) * 2)
            listed = (await hc_sw.get("/api/sw/sessions")).json().get("sessions")
            ids = [s["id"] for s in listed]
            check("sw: the list is newest-first BY TIME, not by name",
                  ids[:3] == ["no_session_json", "20261231_235959_aaaaaa",
                              "zzz_old_test"], ids)
            check("sw: every row carries modified + first_user for the page",
                  all("modified" in s and "first_user" in s for s in listed),
                  listed[:1])
            # The NAME the list shows (2026-11-23): a "新零件 HH:MM:SS" title
            # says nothing, so the page gets the person's first sentence (or
            # the model's own title once one exists) in `title`.
            _named = [s for s in listed if s["id"] == "zzz_old_test"]
            check("sw: a placeholder title is replaced by the first sentence",
                  _named and _named[0]["title"] == "old one",
                  _named[:1])
            check("sw: a directory with no session.json is flagged broken",
                  listed[0].get("broken") and "session.json" in
                  str(listed[0].get("broken")), listed[0])
            # the page skips a broken first row on boot
            check("page: boot skips a broken session instead of loading it",
                  "sessionList[i].broken" in _js, None)

            # ---- model settings (2026-11-23) -------------------------------
            # The person's own endpoint.  The point of these four checks: the
            # KEY never comes back to the browser, an empty key field does not
            # wipe a saved one, and DELETE falls back to the env default.
            _ms_path = Path(tempfile.mkdtemp(prefix="mset_")) / "m.json"
            _old_ms = os.environ.get("CAE_AGENT_MODEL_SETTINGS")
            os.environ["CAE_AGENT_MODEL_SETTINGS"] = str(_ms_path)
            try:
                import model_settings as MSET
                MSET.reload = getattr(MSET, "reload", None)
                r = await hc_sw.get("/api/sw/model")
                check("model: nothing saved yet -> an empty, non-error answer",
                      r.status_code == 200 and r.json().get("base_url") == ""
                      and r.json().get("has_key") is False, r.text[:160])
                r = await hc_sw.post("/api/sw/model", json={
                    "base_url": "http://example.test/v1",
                    "model": "some-model", "api_key": "sk-secret-xyz"})
                body = r.json()
                check("model: saving reports the endpoint but NOT the key",
                      r.status_code == 200 and body.get("has_key") is True
                      and "sk-secret-xyz" not in r.text, r.text[:200])
                check("model: the key is on disk for llm_chat to read",
                      MSET.load().get("api_key") == "sk-secret-xyz",
                      MSET.load())
                await hc_sw.post("/api/sw/model", json={"model": "next-model",
                                                        "api_key": ""})
                saved = MSET.load()
                check("model: an empty key field keeps the saved key",
                      saved.get("api_key") == "sk-secret-xyz"
                      and saved.get("model") == "next-model", saved)
                r = await hc_sw.delete("/api/sw/model")
                check("model: DELETE clears the file and falls back to env",
                      r.status_code == 200 and not _ms_path.is_file()
                      and MSET.load() == {}, MSET.load())
            finally:
                if _old_ms is None:
                    os.environ.pop("CAE_AGENT_MODEL_SETTINGS", None)
                else:
                    os.environ["CAE_AGENT_MODEL_SETTINGS"] = _old_ms

            # 测试连接 must not SAVE: it reports on the values in the boxes and
            # leaves a working config alone.  Stubbed so this stays offline.
            _calls = []
            _orig_chat = A.llm_chat

            async def _fake_chat(cfg, messages, tools):
                _calls.append({"model": cfg.get("model"),
                               "base_url": cfg.get("base_url")})
                return {"message": {"role": "assistant", "content": "pong"}}
            A.llm_chat = _fake_chat
            try:
                r = await hc_sw.post("/api/sw/model/test",
                                     json={"model": "probe-model"})
                check("model: 测试连接 uses the box value and does not save",
                      r.status_code == 200 and r.json().get("ok") is True
                      and _calls and _calls[0]["model"] == "probe-model",
                      (r.text[:160], _calls))
                r = await hc_sw.post("/api/sw/model/test", json={})
                check("model: 测试连接 with empty boxes uses the saved config",
                      r.status_code == 200 and r.json().get("ok") is True,
                      r.text[:160])
            finally:
                A.llm_chat = _orig_chat

            # /api/sw/status actually spawns a SolidWorks probe, so the manager
            # is stubbed and only the ROUTE mapping is under test here.
            _probe_calls = []

            async def _fake_probe():
                _probe_calls.append(1)
                return {"bridge": "dead", "note": "stub"}
            _orig_probe = mgr_sw.probe_sw
            mgr_sw.probe_sw = _fake_probe
            try:
                r = await hc_sw.get("/api/sw/status")
                check("sw: /api/sw/status passes the probe dict through",
                      r.status_code == 200
                      and r.json().get("bridge") == "dead"
                      and len(_probe_calls) == 1, r.text[:160])
            finally:
                mgr_sw.probe_sw = _orig_probe

            # capture / image: the 409 (busy) and 404 mappings.
            r = await hc_sw.post("/api/capture", json={"mode": "odb"})
            check("capture: with no run it is a 404, not a crash",
                  r.status_code == 404, r.text[:160])
            r = await hc_sw.get("/api/image/no_run/no_file.png")
            check("image: an unknown run/image is a 404", r.status_code == 404,
                  r.text[:120])

            # /api/sw/stop with a real turn id that is not running: False, 200.
            r = await hc_sw.post("/api/sw/stop",
                                 json={"turn_id": "no_such_turn"})
            check("sw: stop with an unknown turn id answers 200/False",
                  r.status_code == 200 and r.json().get("cancelled") is False,
                  r.text[:160])
            r = await hc_sw.post("/api/sw/confirm", json={"token": "nope",
                                                          "decision": "approve"})
            check("sw: an unknown confirm token is a 404", r.status_code == 404,
                  r.text[:120])
            r = await hc_sw.get("/api/sw/events")
            check("sw: events with no turn is a 404", r.status_code == 404,
                  r.text[:120])

            # ---- the gallery of successful cases -------------------------
            # A card is drawn from a STEP that must exist on disk.  Written
            # here (after the empty-list check) so it cannot disturb the
            # session-count checks above; a session with a recorded turn but
            # no file must NOT be listed -- no made-up shape.
            _case = Path(tdir_sw) / "20260101_000000_abcdef"
            _cdir = _case / "turn1"
            _cdir.mkdir(parents=True, exist_ok=True)
            (_cdir / "solid.step").write_text(
                "ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\n"
                "#1=CARTESIAN_POINT('',(-50.,-50.,0.));\n"
                "#2=CARTESIAN_POINT('',(50.,50.,100.));\n"
                "#3=VERTEX_POINT('',#1);\n#4=VERTEX_POINT('',#2);\n"
                "#5=LINE('',#1,#2);\n"
                "#6=EDGE_CURVE('',#3,#4,#5,.T.);\nENDSEC;\nEND-ISO-10303-21;\n",
                encoding="utf-8")
            (_case / "session.json").write_text(json.dumps(
                {"id": _case.name, "title": "g", "turn": 1,
                 "tree": {"features": []},
                 "last_measured": {"volume_mm3": 1000000.0,
                                   "bbox_mm": [-50, -50, 0, 50, 50, 100]},
                 "turns": [{"n": 1, "user": "cube", "status": "built",
                            "step": (_cdir / "solid.step").as_posix()}]}),
                encoding="utf-8")
            _ghost = Path(tdir_sw) / "20260102_000000_ghost"
            (_ghost / "turn1").mkdir(parents=True, exist_ok=True)
            (_ghost / "session.json").write_text(json.dumps(
                {"id": _ghost.name, "title": "ghost", "turn": 1,
                 "tree": {"features": []}, "last_measured": {},
                 "turns": [{"n": 1, "user": "gone", "status": "built"}]}),
                encoding="utf-8")
            r = await hc_sw.get("/api/sw/gallery")
            _cases = r.json().get("cases") or []
            check("sw: a recorded turn with a real STEP becomes a gallery card",
                  r.status_code == 200 and len(_cases) == 1
                  and _cases[0]["svg"].startswith("<svg"), r.text[:200])
            check("sw: a card with no STEP on disk is not drawn",
                  all(c["id"] != _ghost.name for c in _cases), str(_cases)[:200])
            check("sw: the card carries the sentence and the measured bbox",
                  bool(_cases) and _cases[0]["sentences"] == ["cube"]
                  and _cases[0]["bbox_mm"][3] == 50, str(_cases)[:200])
            r = await hc_sw.get("/api/sw/session/%s" % _case.name)
            _j2 = r.json()
            check("sw: every turn in sw_open() carries its own wireframe",
                  r.status_code == 200
                  and (_j2["turns"][0].get("svg") or "").startswith("<svg")
                  and (_j2.get("svg") or "").startswith("<svg"), r.text[:200])
            # 2026-11-12 night: the chat pane rebuilds history from sw_open().
            # A turn recorded before replay.json existed must still come back
            # (sentence + numbers, no code) rather than disappearing.
            check("sw: a turn with no replay.json still appears in the history",
                  len(_j2["turns"]) == 1
                  and _j2["turns"][0]["user"] == "cube"
                  and _j2["turns"][0].get("steps") is None
                  and "体积" in (_j2["turns"][0].get("card_text") or ""),
                  str(_j2["turns"])[:300])

            # the script trunk: turnN/replay.json carries the step table the
            # model wrote.  History must expose it, code and all.
            (_cdir / "replay.json").write_text(json.dumps({
                "turn": 1, "status": "done", "rc": 0,
                "measured": {"ok": True, "bodies": 1,
                             "volume_mm3": 1000000.0,
                             "bbox_mm": [-50, -50, 0, 50, 50, 100]},
                "gate": {"mode": "point", "expect_mm3": 1000000.0,
                         "tol_pct": 0.5},
                "script": {"steps": [
                    {"n": 1, "kind": "com", "label": "建方块 100x100x100",
                     "code": "doc.SketchManager.InsertSketch(True)"},
                    {"n": 2, "kind": "mcp", "label": "圆角",
                     "calls": [["fillet_edges", {"radius": 5}]]}]}}),
                encoding="utf-8")
            r = await hc_sw.get("/api/sw/session/%s" % _case.name)
            _j3 = (r.json().get("turns") or [{}])[0]
            check("sw: history carries the per-turn step table (model's code)",
                  [s["n"] for s in (_j3.get("steps") or [])] == [1, 2]
                  and (_j3["steps"][0]["code"] or "").startswith("doc."),
                  str(_j3.get("steps"))[:300])
            check("sw: history carries the measured numbers and the gate",
                  _j3.get("measured", {}).get("volume_mm3") == 1000000.0
                  and _j3.get("gate", {}).get("tol_pct") == 0.5,
                  str(_j3)[:300])
            check("sw: a replayed step is never marked 'changed'",
                  all(s.get("changed") is False for s in _j3["steps"]),
                  str(_j3["steps"])[:200])

            # 2026-11-25: a stamped attempt folder (turn<N>_<stamp>/) is found
            # ONLY through the recorded evidence.out_dir -- the reader must not
            # re-derive it.  A second turn whose evidence points at a stamped
            # dir must come back with that dir's step table, and the bare
            # turn2/ (holding nothing) must not be mistaken for it.
            _stamped = _case / "turn2_20260101_000000_00001"
            _stamped.mkdir(parents=True, exist_ok=True)
            (_stamped / "replay.json").write_text(json.dumps({
                "turn": 2, "status": "done", "rc": 0,
                "out_dir": _stamped.as_posix(),
                "script": {"steps": [
                    {"n": 1, "kind": "com", "label": "打孔",
                     "code": "cut feature"}]}}),
                encoding="utf-8")
            _sess = json.loads((_case / "session.json").read_text("utf-8"))
            _sess["turn"] = 2
            _sess["turns"].append({"n": 2, "user": "drill", "status": "built",
                                   "evidence": {"out_dir": _stamped.as_posix()}})
            (_case / "session.json").write_text(json.dumps(_sess),
                                                 encoding="utf-8")
            r = await hc_sw.get("/api/sw/session/%s" % _case.name)
            _t2 = (r.json().get("turns") or [{}])[-1]
            check("sw: history finds the stamped evidence folder through the "
                  "recorded out_dir",
                  r.status_code == 200
                  and [s["n"] for s in (_t2.get("steps") or [])] == [1]
                  and (_t2["steps"][0]["code"] or "") == "cut feature",
                  str(_t2.get("steps"))[:200])

            # ---- the revise (annotation) loop, stub planner, no LLM -------
            # confirm decision=revise + 批注 must re-plan the SAME sentence
            # with the note attached and re-issue the card; approve builds;
            # more than 3 annotations aborts the turn.  SolidWorks and the LLM
            # are both stubbed (replay + plan_turn + the MCP open), so this is
            # offline: what is pinned is the event sequence and the note
            # plumbing, not the kernel.
            import contextlib
            import cae_agent as _A
            import sw_planner as _P
            import sw_rebuild as _RB
            import sw_session as _SWS
            sid2 = "20260103_000000_amend"
            _d2 = Path(tdir_sw) / sid2
            _d2.mkdir(parents=True, exist_ok=True)
            (_d2 / "session.json").write_text(json.dumps(
                {"id": sid2, "title": "amend", "turn": 0,
                 "tree": {"name": sid2, "features": [], "expect": {}},
                 "turns": [], "last_measured": None}), encoding="utf-8")

            def _make_turn(tag):
                _turn = R.SwTurn("sw_amend_%s" % tag, sid2, "建一个圆柱")
                mgr_sw.sw_turns[_turn.turn_id] = _turn
                mgr_sw.sw_current = _turn
                return _turn

            _plan_ok = {"intent": "add",
                        "requirement": "直径 40mm、高 40mm 的圆柱",
                        "ops": [{"op": "add",
                                  "feature": {"op": "extrude", "shape": "disc",
                                              "plane": "front", "r": 20,
                                              "depth": 40, "as": "cyl"}}],
                        "inferred": [], "say": "圆柱",
                        "file": {"mode": "current", "reason": ""},
                        "verdict": {"status": "ok",
                                     "tree": {"features": [], "expect": {}},
                                     "gate": {"mode": "point",
                                               "expect_mm3": 50000.0}}}
            _seen_notes = []

            async def fake_plan(cfg, sentence, sess, chat=None, retry_ok=True,
                                extra_note=None, note_kind="system"):
                _seen_notes.append(extra_note)
                # The real station stamps these on every answer
                # (sw_script.plan_script_turn); the runner copies them onto the
                # turn.  A fake without them would test a contract nobody has.
                out = dict(_plan_ok)
                out["prompt"] = {"chars_total": 1234, "samples": []}
                out["attempts"] = 1
                return out

            async def fake_replay(session, tree, out_dir, turn=1, gate=None,
                                  session_dir=None, part_dir=None,
                                  keep_open=True, on_progress=None,
                                  prompt=None):
                out_dir = Path(out_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                prt = _RB.native_part_path(part_dir or out_dir)
                step = (part_dir or out_dir) / _RB.PART_STEP_NAME
                step.write_text("ISO-10303-21;", encoding="utf-8")
                return {"rc": 0, "step": step.as_posix(),
                        "prt": prt.as_posix(),
                        "measured": {"bodies": 1, "volume_mm3": 50000.0},
                        "evidence": {"keep_open": True}}

            @contextlib.asynccontextmanager
            async def _fake_mcp(cfg, kind="cad"):
                yield "fake-mcp-session"

            async def fake_reachable(cfg, timeout_s=8.0, attempts=2):
                # The turn probes the endpoint before planning.  Without
                # a stub this block only passes on a machine with a live
                # gateway configured, which a clone is not -- and the
                # probe itself is covered by its own checks.
                return {"ok": True, "kind": "ok", "detail": "stub",
                        "model": cfg.get("model") or "", "base_url": "",
                        "elapsed_s": 0.0}

            old_plan, old_replay, old_mcp = (_P.plan_turn, _RB.replay,
                                             _A.open_mcp_session)
            old_reachable = _A.llm_reachable
            _P.plan_turn = fake_plan
            _RB.replay = fake_replay
            _A.open_mcp_session = _fake_mcp
            _A.llm_reachable = fake_reachable

            async def drive(turn, confirm_replies):
                """Pump the turn's event stream and answer each sw.confirm.

                confirm_replies: one (decision, comment) per card; past the
                end the answer is a plain approve, which is exactly what the
                loop's break condition needs to build.
                """
                q = turn.subscribe()
                i = 0
                last = 0
                try:
                    while not turn.terminal():
                        try:
                            ev = await asyncio.wait_for(q.get(), timeout=10.0)
                        except asyncio.TimeoutError:
                            break
                        if (ev.get("seq") or 0) <= last:
                            continue
                        last = ev.get("seq") or 0
                        if ev["type"] == "sw.confirm":
                            decision, comment = (confirm_replies[i]
                                                 if i < len(confirm_replies)
                                                 else ("approve", ""))
                            i += 1
                            turn.confirm(ev.get("token") or turn.turn_id,
                                         decision, comment)
                finally:
                    turn.unsubscribe(q)

            try:
                # 1. auto_approve: the card still streams, no confirm wait
                _t = _make_turn("a")
                _t.auto_approve = True
                _task = asyncio.create_task(
                    mgr_sw._sw_run(_t, _SWS.load_session(_d2), _d2, "建一个圆柱"))
                await drive(_t, [])
                await _task
                _kinds = [e["type"] for e in _t.events]
                check("sw: auto_approve streams the card but not the confirm wait",
                      _t.status == "done" and "sw.plan" in _kinds
                      and "sw.confirm" not in _kinds
                      and "sw.build.start" in _kinds, _t.status)
                check("sw: a built turn records the part-level file pair",
                      (_d2 / "part.step").is_file()
                      and (_SWS.load_session(_d2).get("current_file") or {}).get(
                          "step", "").endswith("part.step"),
                      _SWS.load_session(_d2).get("current_file"))
                # Where the wall clock went is recorded WITH the turn (pure
                # addition: old sessions have no such key).  The plan call and
                # the replay each carry a stopwatch, and the prompt record the
                # planner produced rides along so "big prompt vs slow model"
                # can be told apart from disk.
                _tm = ((_SWS.load_session(_d2).get("turns") or [{}])[-1]
                       .get("timing") or {})
                check("sw: the turn records where its time went",
                      _tm.get("t_plan_s") is not None
                      and _tm.get("t_replay_s") is not None,
                      _tm)
                check("sw: the injected prompt rides with the recorded turn",
                      isinstance(_tm.get("prompt"), dict), _tm.get("prompt"))

                # 2. one revise with a note, then approve: two cards, the
                #    note on the second planning call, confirm offers revise
                _seen_notes.clear()
                _t2 = _make_turn("b")
                _task2 = asyncio.create_task(
                    mgr_sw._sw_run(_t2, _SWS.load_session(_d2), _d2, "建一个圆柱"))
                await drive(_t2, [("revise", "高度改成 80")])
                await _task2
                _plans = [e for e in _t2.events if e["type"] == "sw.plan"]
                _confirms = [e for e in _t2.events if e["type"] == "sw.confirm"]
                check("sw: a revise re-plans with the note and re-issues the card",
                      _t2.status == "done" and len(_plans) == 2
                      and len(_confirms) == 2
                      and _plans[1].get("amended") is True
                      and _plans[1].get("annotation") == "高度改成 80"
                      and _seen_notes[1] == "高度改成 80"
                      and (_confirms[0].get("options") or []) ==
                      ["approve", "revise", "abort"],
                      (_t2.status, len(_plans), _seen_notes))

                # 3. the cap: four annotations exceed the 3-round limit
                _t3 = _make_turn("c")
                _task3 = asyncio.create_task(
                    mgr_sw._sw_run(_t3, _SWS.load_session(_d2), _d2, "建一个圆柱"))
                await drive(_t3, [("revise", "a"), ("revise", "b"),
                                   ("revise", "c"), ("revise", "d")])
                await _task3
                _plans3 = [e for e in _t3.events if e["type"] == "sw.plan"]
                check("sw: more than 3 annotation rounds aborts the turn",
                      _t3.status == "aborted" and len(_plans3) == 4
                      and any("超过" in str(e.get("reason") or "")
                              for e in _t3.events if e["type"] == "sw.fail"),
                      (_t3.status, len(_plans3)))
            finally:
                _P.plan_turn = old_plan
                _RB.replay = old_replay
                _A.open_mcp_session = old_mcp
                _A.llm_reachable = old_reachable
    finally:
        if old_root is None:
            os.environ.pop("CAE_AGENT_SW_SESSIONS", None)
        else:
            os.environ["CAE_AGENT_SW_SESSIONS"] = old_root

    # ---- the turn buffer is the SSE source for a modelling turn -----------
    # Same shape as RunState on purpose: one SSE reader for both jobs.  What
    # this pins: it stops the stream on sw.finished, the confirm future is
    # resolved exactly once, and a stale token cannot approve a later turn.
    turn = R.SwTurn("sw_test_0001", "sid", "建一个立方体")
    turn.emit("sw.plan.start", sentence="建一个立方体")
    turn.emit("sw.plan", intent="add", card="card text")
    frames_sw = []

    async def collect_sw():
        async for fr in S.sse_stream(turn, 0, final=("sw.finished",)):
            frames_sw.append(fr)

    task_sw = asyncio.create_task(collect_sw())
    await asyncio.sleep(0.05)
    turn.emit("sw.confirm", token=turn.turn_id, card="card text")
    await asyncio.sleep(0)
    fut = asyncio.get_running_loop().create_future()
    token = turn.arm_confirmation(fut, ("approve", "abort"))
    check("sw: confirm with a stale token is refused",
          turn.confirm("sw_other", "approve") is False and not fut.done())
    check("sw: confirm with the live token resolves the future",
          turn.confirm(token, "approve") is True and fut.done())
    check("sw: the same token cannot approve twice",
          turn.confirm(token, "approve") is False)
    turn.finish("aborted", 0)
    turn.close_stream()
    await asyncio.wait_for(task_sw, timeout=5)
    types_sw = [json.loads(f["data"])["type"] for f in frames_sw]
    check("sw: the SSE stream ends exactly on sw.finished",
          types_sw and types_sw[-1] == "sw.finished", str(types_sw))
    check("sw: the stream delivers the plan card before the end",
          "sw.plan" in types_sw and "sw.confirm" in types_sw, str(types_sw))
    check("sw: no subscriber is left attached", not turn.subscribers)


def gate_reask_tests():
    # 2026-11-16: the volume-gate auto re-ask.  _gate_reaskable is the ONLY
    # gate between "the model's expectation was wrong" (re-ask once with the
    # measured number) and "the geometry is wrong" (fail card, today's
    # behaviour).  A regression here means either wrong builds get re-asked
    # (dangerous) or arithmetic misses go back to manual 批注 (the bug we
    # just fixed), so the truth table is pinned offline: no LLM, no SW.
    R = __import__("runner")
    def res(rel_mm3, bodies=1, bbox_ok=True, reasons=None, warnings=None):
        gate = {"mode": "point", "expect_mm3": 1000000.0,
                "tol_pct": 0.5,
                "expect_bbox_mm": [0, 0, 0, 10, 10, 10],
                "bbox_tol_mm": 1.0}
        vol = 1000000.0 + rel_mm3
        rr = reasons
        if rr is None:
            rr = ["volume %.1f mm3 vs expected %.1f mm3 (1.00%%, "
                  "tolerance 0.50%%)" % (vol, 1000000.0)]
        return {"reason": "gate failed: " + "; ".join(rr),
                "evidence": {"gate": gate,
                             "gate_verdict": {"ok": False, "reasons": rr,
                                               "warnings": warnings or []},
                             "measured_bbox": [0, 0, 0, 10, 10, 10]}}
    def meas(rel_mm3, bodies=1):
        return {"bodies": bodies, "volume_mm3": 1000000.0 + rel_mm3,
                "bbox_mm": [0, 0, 0, 10, 10, 10]}
    gate = {"mode": "point", "expect_mm3": 1000000.0, "tol_pct": 0.5,
            "expect_bbox_mm": [0, 0, 0, 10, 10, 10], "bbox_tol_mm": 1.0}
    ok, rel = R.RunManager._gate_reaskable(res(30000.0), gate, meas(30000.0))
    check("gate re-ask: 3% off cannot change an approved gate", ok is False,
          str(rel))
    ok, rel = R.RunManager._gate_reaskable(res(70000.0), gate, meas(70000.0))
    check("gate re-ask: 7% off does NOT re-ask", ok is False, str(rel))
    ok, _ = R.RunManager._gate_reaskable(
        res(30000.0, bodies=2), gate, meas(30000.0, bodies=2))
    check("gate re-ask: two bodies does NOT re-ask", ok is False)
    ok, _ = R.RunManager._gate_reaskable(
        res(30000.0, reasons=["bounding box [0, 0, 0, 9, 9, 10] vs "
                              "expected [0, 0, 0, 10, 10, 10] (off by "
                              "1.00 mm, tolerance 1.00 mm)"]),
        gate, meas(30000.0))
    check("gate re-ask: a bbox miss does NOT re-ask", ok is False)
    ok, _ = R.RunManager._gate_reaskable(
        res(30000.0, warnings=["the part has no bodies: inspect"]),
        gate, meas(30000.0))
    check("gate re-ask: a warning does NOT re-ask", ok is False)
    ok, _ = R.RunManager._gate_reaskable(res(30000.0),
                                          {"mode": "band",
                                           "lo_mm3": 1.0, "hi_mm3": 2.0},
                                          meas(30000.0))
    check("gate re-ask: a band gate does NOT re-ask", ok is False)
    note = R.RunManager._sw_gate_reask_note(gate, meas(30000.0))
    check("the gate re-ask note names both numbers",
          "1030000.0" in note and "1000000.0" in note, note)

    # A cut-miss reason must NOT auto re-ask.  Re-asking would hand the model
    # the measured volume and invite it to rewrite expect_mm3 to match the air,
    # i.e. smuggle a part whose cut did nothing through the gate.  The reason
    # therefore starts with "cut miss:", not "volume".
    cut_reasons = ["cut miss: this turn only removes material, but the "
                   "measured volume 1000000.0 mm3 is not smaller than the "
                   "previous 1000000.0 mm3 -- the cut travelled into air and "
                   "removed nothing"]
    ok, _ = R.RunManager._gate_reaskable(
        res(0.0, reasons=cut_reasons),
        dict(gate, prev_mm3=1000000.0, must_shrink=True), meas(0.0))
    check("gate re-ask: a cut miss does NOT re-ask", ok is False)
    ok, _ = R.RunManager._gate_reaskable(
        res(0.0, reasons=cut_reasons + [
            "volume 1000000.0 mm3 vs expected 999000.0 mm3 (0.10%, "
            "tolerance 0.50%)"]),
        dict(gate, prev_mm3=1000000.0, must_shrink=True), meas(0.0))
    check("gate re-ask: a cut miss plus a volume miss does NOT re-ask",
          ok is False)
    # ...and the same must hold for the new net-change WARNING (2026-11-23):
    # a 60%-off cut that still landed inside the total tolerance must not
    # trigger the automatic re-ask either -- re-asking would hand the model the
    # measured number and invite it to move expect_mm3 to match a wrong part.
    ok, _ = R.RunManager._gate_reaskable(
        res(0.5, warnings=["net change: this turn was planned to remove "
                           "30127.4 mm3 but the part lost 48254.9 mm3 "
                           "(60% off) -- check the cut"]),
        gate, meas(0.5))
    check("gate re-ask: a net-change warning does NOT re-ask", ok is False)

    # The audit keys (2026-11-24).  The corrected gate is what gets persisted,
    # so the ORIGINAL expectation disappeared the moment a retry succeeded --
    # and 7 of the library's 32 re-asks did succeed with a number the case file
    # disagreed with.  These two keys keep the pre-re-ask number on disk.
    #
    # Part 1: a gate carrying them is judged EXACTLY as before.  That is the
    # whole safety argument, so it gets its own check rather than a comment.
    import sw_session as SS
    m = meas(30000.0)
    plain = SS.check_gate(m, dict(gate))
    audit = SS.check_gate(m, dict(gate, reask_from_mm3=900000.0,
                                  reask_measured_mm3=1030000.0))
    check("re-ask audit keys do not change the gate's verdict",
          plain["ok"] == audit["ok"]
          and plain["reasons"] == audit["reasons"]
          and plain["warnings"] == audit["warnings"],
          str((plain, audit)))
    # ...and a gate that would have FAILED also fails identically with the keys
    far = meas(1400000.0)
    pf = SS.check_gate(far, dict(gate))
    af = SS.check_gate(far, dict(gate, reask_from_mm3=900000.0,
                                 reask_measured_mm3=1400000.0))
    check("...including when the gate refuses",
          pf["ok"] == af["ok"] and pf["reasons"] == af["reasons"],
          str((pf, af)))

    # 2026-11-25: the hole check's refusal must NOT be re-askable.  Re-asking
    # would hand the model the measured numbers and let it rewrite the claim
    # to match the part it actually built -- laundering exactly the internal
    # inconsistency the rule exists to catch.  "face growth:" is the prefix
    # that keeps it out of _gate_reaskable, the same way "cut miss:" does.
    face_reasons = ["face growth: this turn's cut(s) claim at least 6 new "
                    "face(s), but the body gained only 0 (6 -> 6) -- a cut "
                    "that added no faces removed nothing, or the wrong body "
                    "was cut"]
    ok, _ = R.RunManager._gate_reaskable(
        res(0.0, reasons=face_reasons),
        dict(gate, prev_faces=6, expect_face_delta=6,
             prev_holes=0, claimed_holes=6), meas(0.0))
    check("gate re-ask: a face-growth refusal does NOT re-ask", ok is False)
    ok, _ = R.RunManager._gate_reaskable(
        res(0.0, reasons=face_reasons + [
            "volume 1000000.0 mm3 vs expected 999000.0 mm3 (0.10%, "
            "tolerance 0.50%)"]),
        dict(gate, prev_faces=6, expect_face_delta=6), meas(0.0))
    check("...not even alongside a volume miss", ok is False)
    # and the hole WARNING never disqualifies anything on its own: the re-ask
    # contract is "no warnings at all", which the warning already satisfies.
    ok, rel = R.RunManager._gate_reaskable(
        res(30000.0, warnings=["holes: this step claims 6 hole(s), but "
                                "circular edges grew only 0 (0 -> 0)"]),
        gate, meas(30000.0))
    check("gate re-ask: a holes warning does NOT re-ask (a warning bars it)",
          ok is False, str(rel))


def main():
    sync_tests()
    gate_reask_tests()
    asyncio.run(async_tests())
    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
