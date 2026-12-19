#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run manager for the web UI: exactly one serialized agent run at a time.

Holds, per run: the event buffer (for SSE replay), the subscriber queues,
the terminal status and the asyncio task handle.  Also owns the global
MCP lock -- every MCP use (agent run, bridge probe, manual capture) goes
through it, because the Abaqus socket bridge is a single shared kernel.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
from datetime import timedelta
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_AGENT_DIR = _HERE.parent / "agent"
for _p in (str(_HERE), str(_AGENT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cae_agent as A  # noqa: E402
import capture  # noqa: E402
from confirmation import ConfirmationGate  # noqa: E402
import context_view as CV  # noqa: E402
import difflib  # noqa: E402
import llm_meter as MTR  # noqa: E402
import run_qa as RQA  # noqa: E402
import state as ST  # noqa: E402
import sw_planner as SWPL  # noqa: E402
import sw_rebuild as SWRB  # noqa: E402
import sw_session as SWS  # noqa: E402
import simulation_spec as SIM  # noqa: E402
import step_wire as SWW  # noqa: E402
import workflow as WF  # noqa: E402
from events import EventBus, JsonlSink, describe_exception  # noqa: E402

MAX_EVENTS_KEPT = 4000      # per-run replay buffer cap (drop-oldest beyond)
MAX_RUNS_KEPT = 5           # finished runs kept addressable
#: Relative to this repo, not to a drive letter: runs/ is where every artefact
#: goes and a clone should not have to know the author's layout.  The old
#: literal was the author's drive path, which on a stranger's checkout either failed
#: or -- worse -- wrote into a directory of the same name that happened to exist.
RUN_ROOT_DEFAULT = str(Path(__file__).resolve().parent.parent / "runs")
TERMINAL_STATUSES = ("done", "max_steps", "bridge_dead", "cancelled", "error",
                     "refused", "rejected", "deviation", "answered", "cad_failed")
# NOTE: "waiting_confirm" (knife 2) is deliberately NOT terminal -- the run is
# parked at a HITL gate, busy stays true and the SSE stream stays open.
# "auto" is the web default: the browser has no engine picker, so the backend
# picks loop when loop can serve the request and the workflow engine when the
# task package only exists as scripted station bodies (agent.resolve_engine).
ENGINES = ("auto", "loop", "workflow")


def n_steps(tree):
    """How many operations this tree holds -- script steps win over features.

    The page shows one row per step in script mode and one per feature in the
    legacy primitives mode; the two never mix inside one tree, so a single
    number is enough for the header ("N 步" / "N 特征").
    """
    tree = tree or {}
    script = tree.get("script_steps") or []
    if script:
        return len(script)
    return len(tree.get("features") or [])


#: When to say out loud that the gateway is being slow (2026-11-24).
#: The page already ticks a 1 Hz counter, so the person can see the wait -- but
#: not that it is NORMAL: measured over 1360 planning calls the median is 2.8 s
#: and 3% exceed 60 s, with one at 263 s (a healthy gateway whose queue is deep).
#: Two thresholds, so the message escalates once and then stays quiet.
SLOW_PLAN_S = (120, 240)
SLOW_PLAN_TEXT = (
    "已等 %s 秒。网关正常 3 秒左右回话，忙的时候会到几分钟——"
    "这不是卡死，最长会等 15 分钟（3 次 × 300 秒）才报错。",
    "已等 %s 秒，网关很慢。可以继续等，也可以按 ⏹ 取消这一轮再重发"
    "（树不会改变）。",
)


def _write_solve_result(out_dir, payload):
    """Park this turn's solve result next to its build evidence.

    One file for both modes (a single level is simply a one-element ``levels``),
    because two files would be two sources of truth.  Never raises: a solve that
    succeeded must not become a failure because a write failed.
    """
    try:
        d = Path(out_dir)
        if not d.is_dir():
            return
        (d / "solve_result.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8")
    except (OSError, ValueError):
        pass


def _read_solve_result(out_dir):
    """The result written above, or None.  A 64 KB cap: this rides the turn view."""
    try:
        p = Path(str(out_dir)) / "solve_result.json"
        if not p.is_file() or p.stat().st_size > 65536:
            return None
        doc = json.loads(p.read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


def _fmt_secs(value):
    """'120' for a normal wait, '0.1' when a test patches the threshold down.

    The threshold is quoted verbatim in the note, so a sub-second threshold must
    not print as "0 秒" -- the message would be nonsense in exactly the place a
    reader is already confused.
    """
    v = float(value)
    return ("%d" % round(v)) if v >= 1.0 else ("%.1f" % v)


async def _slow_plan_notice(turn, emit, started, cancel_flag):
    """Emit an explanation each time the wait crosses a threshold.

    ``cancel_flag`` is a one-element list the caller sets when the call returns,
    so this task never talks about a wait that is over -- a note that arrives
    after the answer reads as a bug.  Cancellation is the normal exit; every
    exception is swallowed because a progress note must never cost a turn.
    """
    try:
        for threshold, text in zip(SLOW_PLAN_S, SLOW_PLAN_TEXT):
            while True:
                left = threshold - (time.time() - started)
                if left <= 0:
                    break
                await asyncio.sleep(min(left, 5.0))
                if cancel_flag[0]:
                    return
            if cancel_flag[0]:
                return
            await asyncio.sleep(0)
            emit(text % _fmt_secs(threshold))
        # keep waiting without more notes: the 1 Hz counter is enough now
        while not cancel_flag[0]:
            await asyncio.sleep(5.0)
    except asyncio.CancelledError:
        raise
    except Exception:                    # noqa: BLE001
        return


async def plan_with_slow_notice(cfg, sentence, sess, turn, emit):
    """`plan_turn`, with a spoken explanation if the gateway takes minutes.

    Extracted so it can be unit-tested without an LLM: pass an ``emit`` that
    records, and a fake planner that sleeps.  The product call is unchanged --
    this is a wrapper around exactly the call the runner already made.
    """
    started = time.time()
    cancel_flag = [False]

    async def _watch():
        await _slow_plan_notice(turn, emit, started, cancel_flag)

    watcher = asyncio.create_task(_watch())
    try:
        return await SWPL.plan_turn(cfg, sentence, sess, chat=A.llm_chat)
    finally:
        cancel_flag[0] = True
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        except Exception:                # noqa: BLE001
            pass



class RunState:
    def __init__(self, run_id, task_text, run_dir):
        self.run_id = run_id
        self.task_text = task_text
        self.run_dir = Path(run_dir)
        self.engine = "auto"
        self.events = []            # full event dicts, replay source of truth
        self.images = {}            # name -> absolute png path
        self.subscribers = set()    # asyncio.Queue
        self.status = "starting"
        self.rc = None
        self.result = None
        self.task_obj = None
        self.cancel_event = asyncio.Event()
        self.pending_confirm = {}   # HITL token -> asyncio.Future (knife 2)
        self.confirm_log = []       # resolved HITL decisions (audit trail)
        self.model = None           # LLM name, for the context ring (knife 7)
        self.meter = None           # request-size snapshot taken at run end
        self.cad = False            # knife 14: CAD pre-stage requested by the browser

    # ---- buffer / broadcast ---------------------------------------------
    def append(self, event):
        self.events.append(event)
        if len(self.events) > MAX_EVENTS_KEPT:
            del self.events[: len(self.events) - MAX_EVENTS_KEPT]
        typ = event.get("type")
        if typ == "run.started":
            self.status = "running"
        elif typ == "hitl.request":
            self.status = "waiting_confirm"     # not terminal: busy stays true
        elif typ == "hitl.resolved":
            if self.status == "waiting_confirm":
                self.status = "running"
        elif typ == "image":
            self.images[event.get("name")] = event.get("path")
        elif typ == "run.finished":
            self.status = event.get("status") or self.status
            self.rc = event.get("rc")
        for q in list(self.subscribers):
            try:
                q.put_nowait(event)
            except Exception:
                pass

    def terminal(self):
        return self.status in TERMINAL_STATUSES

    def confirm(self, token, decision, comment="", target="", by="web"):
        """Resolve one pending HITL gate (knife 2); True when the token was live.

        Called from the HTTP layer (``POST /api/confirm``).  The web
        confirmation channel is a set of futures created by the runner's
        ``confirm_hook``: resolving the future lets the agent coroutine
        continue inside the same event loop.  Stale/unknown tokens are
        rejected -- never guess on behalf of a human.
        """
        fut = self.pending_confirm.get(token)
        if fut is None or fut.done():
            return False
        reply = {"decision": decision, "comment": comment, "by": by}
        if decision == "revise" and target:
            reply["target"] = target
        self.confirm_log.append({"token": token, "decision": decision,
                                 "comment": comment, "target": target, "by": by,
                                 "ts": time.strftime("%Y-%m-%dT%H:%M:%S")})
        fut.set_result(reply)
        return True

    def snapshot_since(self, since):
        return [e for e in self.events if e["seq"] > since]

    def subscribe(self):
        q = asyncio.Queue()
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q):
        self.subscribers.discard(q)

    def latest_summary(self):
        summary = None
        for e in self.events:
            if e["type"] == "run.summary":
                summary = e
        return summary


class RunManager:
    def __init__(self, run_root=None, enable_capture=True):
        self.run_root = Path(run_root or RUN_ROOT_DEFAULT)
        self.enable_capture = enable_capture
        self.mcp_lock = asyncio.Lock()
        self.runs = {}              # run_id -> RunState (insertion ordered)
        self.current = None         # the running / most recent RunState
        self._task = None
        self._status_cache = {"busy": False, "bridge": "unknown", "ts": 0.0}
        # ---- SolidWorks modelling (knife 20) -----------------------------
        # One modelling session at a time, because SolidWorks is one desktop
        # application (SW-013) and two concurrent replays would fight over the
        # active document.  The lock is separate from ``mcp_lock`` on purpose:
        # an Abaqus run and a modelling turn must not overlap either, and they
        # DO share ``mcp_lock`` -- this one only serialises turns against each
        # other so the second request gets a clean 409 instead of a queue.
        self.sw_turns = {}          # turn_id -> SwTurn
        self.sw_current = None      # the last SwTurn (for SSE replay)
        self._sw_task = None
        self._sw_sessions = None    # cached session list (see sw_sessions)
        self._sw_status = {"sw_bridge": "unknown", "ts": 0.0}

    # ---- helpers ---------------------------------------------------------
    @property
    def busy(self):
        return self._task is not None and not self._task.done()

    def current_id(self):
        return self.current.run_id if self.current else None

    def get(self, run_id=None):
        if run_id:
            return self.runs.get(run_id)
        return self.current

    # ---- run lifecycle ---------------------------------------------------
    def answer(self, text):
        """Answer a question about the last run, without starting a run.

        Knife 8: the browser's input box is also how a person asks "刚才这个
       收敛不收敛".  Returning None means "not a question about a recorded
        run", and the caller starts a normal run -- a new task, a refusal and a
        real answer are three different things and only the last one skips the
        runner entirely.
        """
        prev = self.current
        cfg = {"context_run_dir": str(prev.run_dir) if prev is not None else None}
        try:
            return RQA.answer(cfg, text)
        except Exception:
            return None

    def start(self, task_text, engine=None, cad=False, spec=None):
        """Start a run; returns the RunState, or None when busy.

        ``spec`` (knife 14) is the browser-side equivalent of the CLI's
        ``--spec``: a fully specified request that skips LLM extraction.  It
        exists because the CAD handover run has to be reproducible from a
        browser too -- when the extraction endpoint is unreachable, or when the
        point is to accept a fixed geometry, "type it and hope the model parses
        it" is the wrong tool.  ``None`` keeps today's behaviour exactly.
        """
        if self.busy:
            return None
        stamp = time.strftime("%H%M%S")
        run_id = "run_%s" % stamp
        run_dir = self.run_root / (time.strftime("%Y-%m-%d") + "_webui") / ("Run_%s" % stamp)
        run_dir.mkdir(parents=True, exist_ok=True)
        state = RunState(run_id, task_text, run_dir)
        state.cad = bool(cad)
        self.runs[run_id] = state
        while len(self.runs) > MAX_RUNS_KEPT:
            oldest = next(iter(self.runs))
            if oldest == run_id:
                break
            del self.runs[oldest]
        self.current = state

        bus = EventBus(run_id)
        bus.subscribe(state.append)
        jsonl = JsonlSink(run_dir / ("chat_%s.jsonl" % run_id))
        bus.subscribe(jsonl)

        hook = None
        if self.enable_capture:
            async def hook(session):
                # Knife 12 comes first on purpose: the reader meets the shape
                # ("this is the plate") before the contour ("this is the
                # answer").  The plate is solved as a quarter, which a screenshot
                # renders as a plate with a bite out of its edge.
                await capture.capture_full_shape(session, run_dir, bus, run_id)
                await capture.capture_odb_view(session, run_dir, bus, run_id)

        cfg = A.load_config(run_dir=run_dir)
        # The web default is "auto", NOT cfg["engine"] (that is the CLI default
        # "loop"): reading it here would silently swallow auto and put every
        # browser request back on the loop engine, which is exactly the bug this
        # fixes.  CAE_AGENT_ENGINE still wins when someone sets it on purpose.
        chosen = str(engine or os.environ.get("CAE_AGENT_ENGINE") or "auto").strip().lower()
        cfg["engine"] = chosen if chosen in ENGINES else "auto"
        state.engine = cfg["engine"]
        # Knife 14: the pre-stage is a property of THIS run, not of the process.
        # `load_config` reads CAE_AGENT_CAD from the environment; a browser tick
        # has to win over it in both directions, or "unticked" would still build.
        cfg["cad"] = bool(state.cad)
        if spec is not None:
            # Validated by the caller (server.as_spec) so a bad body is a 400
            # instead of a run that dies at phase 0 with a stack trace.
            cfg["spec_raw"] = dict(spec)
        cfg["mcp_errlog"] = str(run_dir / "mcp_server.log")  # child stderr, post-mortem

        # ---- HITL confirmation channel (knife 2) ---------------------------
        # The web UI is the human: each gate registers a future, the SSE
        # stream shows the confirm card, POST /api/confirm resolves the
        # future.  No auto-approve here -- a web run always waits for a real
        # person (the CLI keeps --auto-approve for regressions).
        async def confirm_hook(point, token, title, payload, options):
            fut = asyncio.get_running_loop().create_future()
            state.pending_confirm[token] = fut
            try:
                return await fut
            finally:
                state.pending_confirm.pop(token, None)

        cfg["confirm_hook"] = confirm_hook
        state.model = cfg.get("model")
        # One process, many runs: the token/character counters are module level,
        # so without this reset run #2 would report run #1's request as its own.
        A.reset_usage()

        async def _task():
            try:
                async with self.mcp_lock:
                    state.result = await A.run_agent_once(
                        cfg, bus, task_text,
                        cancel_check=state.cancel_event.is_set,
                        after_success=hook)
            except asyncio.CancelledError:
                if not state.terminal():  # last-resort terminal state
                    bus.emit("notice", level="warn", message="运行已取消。")
                    bus.emit("run.finished", status="cancelled", rc=130)
            except Exception as exc:
                if not state.terminal():
                    bus.emit("error", where="runner", message=describe_exception(exc))
                    bus.emit("run.finished", status="error", rc=9)
            finally:
                # Snapshot the size of THIS run's request before the next run
                # resets the counters.  The ring must never read a later run's
                # numbers when the browser is looking at an older one.
                try:
                    state.meter = MTR.meter(A.USAGE, state.model)
                except Exception:
                    state.meter = None
                jsonl.close()

        state.task_obj = asyncio.create_task(_task())
        self._task = state.task_obj
        return state

    def stop(self):
        """Request cancellation of the running task; True if one was running."""
        state = self.current
        if not state or not self.busy or state.task_obj is None:
            return False
        for fut in list(state.pending_confirm.values()):
            if not fut.done():
                fut.cancel()            # unblock a HITL wait, if any
        state.cancel_event.set()
        state.task_obj.cancel()
        return True

    # ---- context view (knife 7) ------------------------------------------
    def context(self, run_id=None):
        """What this run has done, what it skipped, and how big the request was.

        Built from the checkpoint rather than from the event buffer, so it
        survives a page reload and a server restart -- the two moments when a
        browser-side accumulator would show nothing.  Read-only: it never
        writes to the run directory and never touches the task card.
        """
        state = self.get(run_id)
        out = {"run_id": state.run_id if state else None,
               "available": False, "view": None, "meter": None, "note": None,
               "engine": getattr(state, "engine", None)}
        if state is None:
            return out
        # The stored snapshot belongs to this run; the live meter is only right
        # while this run is still the current one.
        out["meter"] = getattr(state, "meter", None) or MTR.meter(A.USAGE, state.model)
        wf = self._checkpoint(state)
        if not wf:
            out["note"] = ("这次运行没有站点检查点（loop 引擎），只能报请求体量。")
            return out
        try:
            out["view"] = CV.build(wf, WF.load_policy())
            out["available"] = True
        except Exception as exc:
            out["note"] = "上下文视图生成失败: %s" % describe_exception(exc)
        return out

    def _checkpoint(self, state):
        """``state.json`` of one run, or None.  A bad file is not an error here."""
        try:
            path = Path(state.run_dir) / ST.STATE_NAME
            if not path.is_file():
                return None
            return ST.load_state(state.run_dir)
        except Exception:
            return None

    # ---- bridge status probe --------------------------------------------
    async def probe_status(self, max_age=10.0):
        now = time.time()
        cached = dict(self._status_cache)
        cached["busy"] = self.busy
        cached["sw_busy"] = self.sw_busy
        if self.busy or (now - cached.get("ts", 0.0)) < max_age or self.mcp_lock.locked():
            cached.setdefault("bridge", "unknown")
            cached["sw_bridge"] = self._sw_bridge_state(max_age)
            return cached

        async def _probe():
            async with self.mcp_lock:
                cfg = A.load_config()
                async with A.open_mcp_session(cfg) as session:
                    return await A.smoke_ping(session)

        try:
            ok = await asyncio.wait_for(_probe(), timeout=8.0)
            bridge = "alive" if ok else "dead"
        except Exception:
            bridge = "dead"
        self._status_cache = {"busy": self.busy, "bridge": bridge, "ts": time.time()}
        out = dict(self._status_cache)
        out["sw_busy"] = self.sw_busy
        out["sw_bridge"] = self._sw_bridge_state(max_age)
        return out

    def _sw_bridge_state(self, max_age):
        """The cached SolidWorks health, refreshed by ``probe_sw`` (never here).

        SolidWorks' probe starts a desktop application when it is closed, and
        ``/api/status`` is polled every 15 seconds by the page -- so this
        function must never do the cheap thing and start one.  A separate
        explicit probe (``/api/sw/status``) owns the refresh; this only reads
        what it last found, and says ``unknown`` until asked.
        """
        state = dict(self._sw_status)
        if (time.time() - float(state.get("ts") or 0.0)) > max(60.0, max_age):
            state["sw_bridge"] = "unknown"
        return state.get("sw_bridge") or "unknown"

    async def probe_sw(self, max_age=30.0):
        """Explicitly check whether the SolidWorks MCP server answers.

        Unlike the Abaqus ping, this one is on-demand: it spawns the CAD MCP
        server (a separate venv) and asks it to connect to SolidWorks, which is
        visible to the user (a window comes to the front).  Called by the model
        panel's refresh button and by the first turn of a session -- nowhere
        that happens automatically.
        """
        now = time.time()
        # ``sw_busy`` rides on every answer (cached, busy-shortcut, fresh):
        # the page uses it to tell "a turn is in flight somewhere" apart
        # from "the bridge is just idle", and to arm the cancel button
        # when the in-flight turn belongs to ANOTHER tab.
        if (now - float(self._sw_status.get("ts") or 0.0)) < max_age:
            out = dict(self._sw_status)
            out["sw_busy"] = self.sw_busy
            return out
        if self.sw_busy or self.mcp_lock.locked():
            return {"sw_bridge": "unknown", "reason": "busy",
                    "sw_busy": True,
                    "ts": self._sw_status.get("ts")}
        async def _probe():
            async with self.mcp_lock:
                cfg = A.load_config()
                async with A.open_mcp_session(cfg, kind="cad") as session:
                    # ``read_timeout_seconds`` is a datetime.timedelta, NOT an
                    # int: an int dies inside the MCP session with
                    # "'int' object has no attribute 'total_seconds'", which
                    # the stdio transport surfaces as a bare
                    # "ExceptionGroup -> BrokenResourceError".  That is what
                    # made the status light say "dead" while builds worked.
                    out = await session.call_tool(
                        "connect_solidworks", {},
                        read_timeout_seconds=timedelta(seconds=60))
                    text = "\n".join(getattr(c, "text", "") or ""
                                     for c in (getattr(out, "content", None) or []))
                    if getattr(out, "isError", False):
                        return False, text[:300]
                    return text.lstrip().startswith("[SUCCESS]"), text[:300]
        try:
            ok, note = await asyncio.wait_for(_probe(), timeout=90.0)
            state = {"sw_bridge": "alive" if ok else "dead", "ts": time.time(),
                     "note": note}
        except Exception as exc:
            state = {"sw_bridge": "dead", "ts": time.time(),
                     "note": describe_exception(exc, 300)}
        self._sw_status = state
        out = dict(state)
        out["sw_busy"] = self.sw_busy
        return out

    # ---- manual capture (terminal run only) ------------------------------
    async def capture_now(self, mode="odb"):
        if self.busy or self.mcp_lock.locked():
            return {"ok": False, "reason": "busy"}
        state = self.current
        if state is None:
            return {"ok": False, "reason": "no_run"}
        name = "view_%s%s" % (mode if mode == "current" else "", time.strftime("%H%M%S"))
        async with self.mcp_lock:
            base_seq = state.events[-1]["seq"] if state.events else 0
            bus = EventBus(state.run_id, start_seq=base_seq)
            bus.subscribe(state.append)
            cfg = A.load_config()
            try:
                async with A.open_mcp_session(cfg) as session:
                    if mode == "current":
                        info = await capture.capture_current(session, state.run_dir, bus,
                                                             state.run_id, name=name)
                    else:
                        info = await capture.capture_odb_view(session, state.run_dir, bus,
                                                              state.run_id, name=name)
            except Exception as exc:
                return {"ok": False, "reason": "%s: %s" % (type(exc).__name__, exc)}
        if info is None:
            return {"ok": False, "reason": "capture failed"}
        return {"ok": True, "mode": mode, **info}

    # ----------------------------------------------------------------------
    # SolidWorks modelling turns (knife 20)
    # ----------------------------------------------------------------------
    @property
    def sw_busy(self):
        return self._sw_task is not None and not self._sw_task.done()

    def sw_sessions(self):
        """Every session on disk, NEWEST FIRST BY TIME -- a cheap directory read.

        Sessions are one directory per part (``sessions/<id>/session.json``),
        so this needs no index and cannot disagree with the files.  A session
        whose file will not load is listed with ``broken`` instead of being
        hidden: a part that vanished is worth seeing.

        2026-11-23: the sort used to be ``sorted(iterdir(), reverse=True)``,
        i.e. by directory NAME.  Measured on the live server: the 11-10 test
        directories (``probe_arm``, ``e2e_dry`` -- letters sort after digits)
        sat above every 11-23 build, and the page loads ``sessionList[0]`` on
        boot, so a new user opened a dead panel.  Sorting by mtime is what the
        docstring always claimed; ``modified`` was computed and never used.
        """
        root = SWRB.session_root()
        out = []
        if not root.is_dir():
            return out
        dirs = []
        for d in root.iterdir():
            if not d.is_dir():
                continue
            try:
                mt = d.stat().st_mtime
            except OSError:
                mt = 0.0
            dirs.append((mt, d))
        dirs.sort(key=lambda p: p[0], reverse=True)
        for mt, d in dirs:
            try:
                sess = SWS.load_session(d)
            except Exception as exc:
                out.append({"id": d.name, "broken": describe_exception(exc, 200),
                            # same row SHAPE as a readable session: the page
                            # renders every row with one code path, so a
                            # missing key would print "undefined".
                            "title": d.name, "first_user": "", "turn": 0,
                            "features": 0, "steps": 0, "script": False,
                            "volume_mm3": None, "title_auto": False,
                            "modified": mt})
                continue
            lm = sess.get("last_measured") or {}
            n = n_steps(sess.get("tree"))
            # The list needs something a person can recognise.  A session
            # titled "新零件 14:01:51" says nothing; the first sentence the
            # user typed does, and it is already on disk.  The page prefers
            # `title` when the summariser wrote it, else this.
            first_user = ""
            for t in sess.get("turns") or []:
                if t.get("user"):
                    first_user = " ".join(str(t["user"]).split())
                    break
            raw_title = str(sess.get("title") or "")
            # What the LEFT LIST prints (2026-11-23, the user's ask): the
            # model's own name for the part, else the person's first sentence,
            # else the raw title.  "新零件 14:01:51" told the user nothing, and
            # every session made before today is titled exactly that.  The
            # model now writes `title` (sw_script SYSTEM rule 8) and
            # record_turn stores it once, so new sessions get a real name.
            if sess.get("title_auto") and raw_title:
                label = raw_title
            elif first_user:
                label = first_user[:28] + ("…" if len(first_user) > 28 else "")
            else:
                label = raw_title or sess["id"]
            out.append({"id": sess["id"], "title": label,
                        "raw_title": raw_title,
                        "first_user": first_user,
                        "turn": sess.get("turn"),
                        "features": n,
                        # the same number under the name the page reads for
                        # script sessions ("N 步" instead of "N 特征")
                        "steps": n,
                        "script": bool((sess.get("tree") or {}
                                        ).get("script_steps")),
                        "volume_mm3": lm.get("volume_mm3"),
                        # True when the title was written by the summariser
                        # rather than by the person -- the page may replace it.
                        "title_auto": bool(sess.get("title_auto")),
                        "modified": mt})
        return out

    def sw_gallery(self, limit=12):
        """The successful cases, as pictures -- newest first.

        A "successful case" is a session with at least one RECORDED turn, and
        the turn's own ``solid.step`` must still be readable: the wireframe is
        parsed from it, so a case whose file is gone is not shown as a picture
        with a made-up shape.  This is what the demo screen lists.
        """
        out = []
        root = SWRB.session_root()
        if not root.is_dir():
            return out
        for d in sorted(root.iterdir(), reverse=True):
            if not d.is_dir() or len(out) >= int(limit):
                continue
            try:
                sess = SWS.load_session(d)
            except Exception:
                continue
            turns = sess.get("turns") or []
            built = [t for t in turns if t.get("status") == "built"]
            if not built:
                continue
            last = built[-1]
            step = last.get("step") or self._sw_find_step(d, last.get("n"))
            svg = self._sw_svg(step, width=240, height=180)
            if not svg:
                continue
            lm = sess.get("last_measured") or {}
            out.append({"id": sess["id"], "title": sess.get("title"),
                        "turn": sess.get("turn"), "svg": svg,
                        "volume_mm3": lm.get("volume_mm3"),
                        "bbox_mm": lm.get("bbox_mm"),
                        "sentences": [t.get("user") for t in turns
                                      if t.get("user")][:4],
                        "step": step})
        return out

    def _sw_turn_view(self, session_dir, t, fallback_measured=None):
        """One recorded turn as the CHAT HISTORY rebuilds it (2026-11-12 night).

        The middle pane used to replay history as a one-line-per-turn banner:
        the code the model wrote, the card text, the measured numbers and the
        failure log were all dropped on every ``closeTurn()``.  This dict is
        what a full transcript needs, and every field degrades to None rather
        than raising -- a 2026-11-10 session must still open.

        Sources, in order:
          * the session turn itself (user / ops / requirement / status / gate /
            measured / inferred);
          * ``turnN/replay.json`` -- ``script.steps`` is the per-turn snapshot
            of the step table the model wrote (the session keeps only the
            latest tree), plus ``build`` (which MCP calls ran) and
            ``gate_verdict``;
          * nothing else: ``say`` / ``annotation`` / ``card_text`` were never
            persisted, so they are synthesised from what IS on disk rather
            than invented.
        """
        n = t.get("n")
        step_path = t.get("step") or self._sw_find_step(session_dir, n)
        replay = self._sw_replay(session_dir, n,
                                 (t.get("evidence") or {}).get("out_dir"))
        steps = self._sw_history_steps(replay)
        measured = t.get("measured") or (replay or {}).get("measured") \
            or fallback_measured
        if isinstance(measured, dict) and "_tree" in measured:
            # last_measured carries the whole step table under "_tree"; the
            # history only needs the numbers.
            measured = {k: v for k, v in measured.items() if k != "_tree"}
        gate = t.get("gate") or (replay or {}).get("gate")
        out = {"n": n, "user": t.get("user"), "status": t.get("status"),
               "gate": gate, "measured": measured,
               "step": step_path, "inferred": t.get("inferred"),
               "svg": self._sw_svg(step_path),
               # new for the transcript, all optional
               "ops": t.get("ops"),
               "requirement": t.get("requirement"),
               "steps": steps,
               "card_text": self._sw_history_card(t, measured, gate),
               "failure": self._sw_history_failure(replay),
               # Where the wall clock went (plan / build / export seconds) and
               # how big the injected prompt was.  Absent on sessions recorded
               # before 2026-11-12 night -- the page then just shows nothing.
               "timing": t.get("timing"),
               # What this turn solved, read back from its own evidence dir.
               # None on a turn that never solved, and on any session recorded
               # before solve results were persisted.
               "solve": _read_solve_result(
                   (t.get("evidence") or {}).get("out_dir"))}
        return out

    @staticmethod
    def _sw_replay(session_dir, n, out_dir=None):
        """The per-turn evidence file, or None.

        2026-11-25 read order: the RECORD says where this turn's evidence is
        (``turns[].evidence.out_dir`` -- stamped attempt folders), so use it
        first.  Then the newest ``turn<N>*`` attempt by mtime (a recorded turn
        whose evidence block predates the field), then the legacy bare
        ``turn<N>/`` for pre-stamp sessions.
        """
        if n is None:
            return None
        candidates = []
        if out_dir:
            p = Path(str(out_dir)) / SWRB.EVIDENCE_NAME
            if p.is_file():
                candidates.append(p)
        if not candidates:
            d = Path(session_dir)
            stamped = sorted(
                (d / f for f in os.listdir(d)
                 if f.startswith("turn%d_" % int(n)) and (d / f).is_dir()),
                key=lambda p: p.name)
            for f in reversed(stamped):
                p = f / SWRB.EVIDENCE_NAME
                if p.is_file():
                    candidates.append(p)
        if not candidates:
            p = Path(session_dir) / ("turn%d" % int(n)) / SWRB.EVIDENCE_NAME
            if p.is_file():
                candidates.append(p)
        if not candidates:
            return None
        try:
            return json.loads(candidates[0].read_text(encoding="utf-8"))
        except Exception:
            return None

    @staticmethod
    def _sw_history_steps(replay):
        """The step table THIS turn wrote, as the card's code boxes need it.

        ``replay.json`` keeps ``script.steps`` for every script-trunk replay
        (139 of 237 measured files); the primitives trunk had no code boxes,
        so None there.  ``changed`` is unknown after the fact -- a replayed
        card shows every step plain, which is honest: the red "本轮改动" flag
        belonged to the moment, not to the record.
        """
        script = (replay or {}).get("script") or {}
        raw = script.get("steps")
        if not isinstance(raw, list) or not raw:
            return None
        out = []
        for st in raw:
            if not isinstance(st, dict):
                continue
            out.append({"n": st.get("n"), "kind": st.get("kind"),
                        "label": st.get("label") or "",
                        "code": st.get("code"), "calls": st.get("calls"),
                        "changed": False})
        return out or None

    @staticmethod
    def _sw_history_card(t, measured, gate):
        """The card's TEXT region, rebuilt from what the turn recorded.

        ``card_text`` was never saved, so this is a plain, honest summary of
        the recorded facts (what was asked, the gate, what was measured) --
        NOT a guess at the model's prose.  The page shows it in the same
        ``pre.card-text`` box a live card uses, so history and live turns
        read alike.
        """
        rows = []
        if measured and measured.get("volume_mm3") is not None:
            rows.append("体积 %.1f mm³ · %s 实体"
                        % (float(measured["volume_mm3"]),
                           measured.get("bodies")))
        if measured and measured.get("bbox_mm"):
            bb = measured["bbox_mm"]
            rows.append("包围盒 [%s]" % ", ".join("%.1f" % float(v) for v in bb))
        if gate:
            if gate.get("mode") == "point":
                rows.append("闸门：精确 %.1f mm³（容差 %.2f%%）"
                            % (float(gate.get("expect_mm3") or 0),
                               float(gate.get("tol_pct") or 0)))
            elif gate.get("expect_mm3") is not None:
                rows.append("闸门：%.1f mm³" % float(gate["expect_mm3"]))
            if gate.get("mode") == "empty":
                rows.append("这一轮清空了步骤表（空零件）")
            if gate.get("mode") == "import_baseline":
                rows.append("导入基线：量到的数就是基线")
        if t.get("inferred"):
            rows.append("补的参数：%s" % "；".join(
                str(x) for x in t["inferred"]))
        return "\n".join(rows) or None

    @staticmethod
    def _sw_history_failure(replay):
        """A recorded non-zero replay: {where, reason, evidence} or None.

        A failed turn is never folded into the session's ``turns`` (only
        accepted replays are), so in practice this stays None; it is here so
        that a future failed-turn record still renders its red block instead
        of silently disappearing from the history.
        """
        if not replay:
            return None
        if int(replay.get("rc") or 0) == 0:
            return None
        return {"reason": replay.get("reason") or "建模失败",
                "evidence": {"out_dir": replay.get("out_dir"),
                             "step": replay.get("step"),
                             "failed_step": replay.get("failed_step")}}

    def sw_open(self, session_id):
        """One session as the model panel shows it: tree, turns, last numbers.

        Each turn also carries ``svg`` -- an isometric wireframe parsed from the
        turn's OWN ``solid.step`` (step_wire).  The panel therefore shows the
        part that is actually on disk, not a rendering of what was intended;
        a wrong export would look wrong in the picture too.
        """
        d = SWRB.session_dir_for(session_id)
        if not d.is_dir():
            return {"error": "no such session", "id": session_id}
        sess = SWS.load_session(d)
        turns_in = sess.get("turns") or []
        last_n = int(sess.get("turn") or 0)
        lm = sess.get("last_measured") or {}
        turns = []
        for t in turns_in:
            # ``last_measured`` is the tree AFTER the FINAL turn, so it is a
            # legitimate fallback for that turn only (older records had no
            # per-turn ``measured``); attributing it to an earlier turn would
            # put the wrong numbers on the wrong card.
            fb = lm if int(t.get("n") or -1) == last_n else None
            turns.append(self._sw_turn_view(d, t, fallback_measured=fb))
        return {"id": sess["id"], "title": sess.get("title"),
                "turn": sess.get("turn"), "tree": sess.get("tree"),
                "n_steps": n_steps(sess.get("tree")),
                "script": bool((sess.get("tree") or {}).get("script_steps")),
                "last_measured": sess.get("last_measured"), "turns": turns,
                "current_file": sess.get("current_file"),
                # import_step: which file this session's part came from
                # (the prelude opens it instead of minting an empty part).
                "import_from": sess.get("import_from"),
                "svg": self._sw_tree_svg(sess, turns), "dir": d.as_posix(),
                # what a delete would actually remove: the page's dialog shows
                # this BEFORE the click, so the person signs the file list,
                # not the word "删除".
                "files": self._sw_session_files(d)}

    @staticmethod
    def _sw_find_step(session_dir, n):
        """The STEP a turn wrote, for turns recorded before ``step`` was saved.

        Every replay has always written ``sessions/<id>/turn<N>/solid.step``;
        what was missing was the path in session.json.  Reading the directory
        is how an older session gets its picture without re-running anything.
        """
        if n is None:
            return None
        p = Path(session_dir) / ("turn%d" % int(n)) / SWRB.STEP_NAME
        return p.as_posix() if p.is_file() else None

    @staticmethod
    def _sw_svg(step_path, width=300, height=220):
        if not step_path:
            return None
        p = Path(str(step_path))
        try:
            if not p.is_file() or p.stat().st_size == 0:
                return None
            return SWW.svg(p, width=width, height=height)
        except Exception:
            return None          # a picture is a nicety; never a 500

    def _sw_tree_svg(self, sess, turns):
        """The CURRENT tree's picture: the last turn that has a STEP on disk."""
        for t in reversed(turns or []):
            if t.get("status") == "built" and t.get("svg"):
                return t["svg"]
        return self._sw_svg((sess.get("last_measured") or {}).get("step"))

    @staticmethod
    def _sw_session_files(d):
        """The entries a session directory holds, with sizes.

        The delete dialog's content: the person must see which part.SLDPRT,
        part.step and replay folders are in for it.  Mirrors
        delete_session_files' manifest, computed for a directory that still
        exists.
        """
        out = []
        try:
            for p in sorted(Path(d).iterdir()):
                out.append({"name": p.name, "dir": p.is_dir(),
                            "bytes": None if p.is_dir() else p.stat().st_size})
        except OSError:
            pass
        return out

    @staticmethod
    def _sw_gate_reask_note(gate, measured):
        """Report discrepancy without instructing a model to change the gate."""
        return ("体积验证失败：实测 %s mm³，已确认期望 %s mm³。"
                "请核查几何；如需修改验收标准，请由用户明确提出新需求。"
                % ((measured or {}).get("volume_mm3"), (gate or {}).get("expect_mm3")))

    @staticmethod
    def _sw_fail_explain(res, reason):
        """One Chinese line per failure CLASS, for the card's red block.

        The raw log stays verbatim (the evidence); this line only says what
        kind of failure it is, so a person reading the card knows whether to
        fix the sentence, the path, or wait for SolidWorks to be restarted.
        """
        r = str(reason or "")
        ev = res.get("evidence") or {}
        if "MCP 会话打不开" in r or "bridge died" in r or "MCP" in r[:40]:
            return "SolidWorks 桥断了：确认 SolidWorks 还开着，点「开始规划」重试。"
        if ev.get("failed_step"):
            return "第 %s 步（%s）在 SolidWorks 里失败了：这一步代码有问题，按批注改写它。" % (
                ev.get("failed_step"), ev.get("failed_step"))
        if "gate failed" in r:
            return "尺寸没到闸门：量测结果与已确认的要求不符，请核查几何后重新规划。"
        if "STEP handover" in r or "STEP carries no solid" in r:
            return "STEP 交接验证失败：禁止进入 Abaqus，请检查导出和回读证据。"
        if "refused" in r.lower():
            return "这一轮的代码没通过静态检查：哪一步违规写着在原因里。"
        if "export failed" in r:
            return "零件建出来了，但导出 STEP 失败：多半是文件被 SolidWorks 占着，关掉文档重试。"
        if "open_modified" in r or "保存或关闭" in r:
            return "你在 SolidWorks 里改过当前零件文件：先保存或关闭，再重新建。"
        return "建模失败：原始日志见下方；把这段连同你的句子再发一次，模型会带着失败归档重写。"

    @staticmethod
    def _gate_reaskable(res, gate, measured):
        """Compatibility shim: automatic measured-value re-approval is disabled."""
        return False, None

    @staticmethod
    def requirement_delta(previous, current):
        """Segments of the NEW requirement, each [[text, changed_from_prev]].

        The page renders a changed segment red, so on turn N the person sees
        exactly what turn N ADDED to the requirement (an empty previous
        means everything is new -- the first turn is all red-free baseline,
        which is the right look).
        """
        previous = str(previous or "")
        current = str(current or "")
        if previous == current:
            return [[current, False]]
        if not previous:
            return [[current, False]]
        sm = difflib.SequenceMatcher(None, previous, current, autojunk=False)
        out = []
        for op, i1, i2, j1, j2 in sm.get_opcodes():
            seg = current[j1:j2]
            if not seg:
                continue
            if op in ("insert", "replace"):
                out.append([seg, True])
            else:                       # equal
                out.append([seg, False])
        return out or [[current, False]]

    @staticmethod
    def sw_steps_view(plan):
        """The step table the card shows, with this turn's changed flags.

        A segment-based view, not the full tree: the card only needs the
        code boxes plus which steps are new/replaced, and the full table
        already lives in the session for the right pane.
        """
        verdict = plan.get("verdict") or {}
        tree = verdict.get("tree") or {}
        steps = tree.get("script_steps") or []
        changes = verdict.get("changes") or plan.get("changes") or {}
        added = set(int(n) for n in (changes.get("added") or []))
        replaced = changes.get("replaced")
        rewrote = bool(changes.get("rewrote"))
        out = []
        for st in steps:
            n = int(st.get("n") or 0)
            out.append({
                "n": n,
                "kind": st.get("kind"),
                "label": st.get("label") or "",
                "code": st.get("code"),
                "calls": st.get("calls"),
                # the card marks what this sentence changed, not what the
                # table already was.
                "changed": rewrote or n in added or n == replaced,
            })
        return out


    def sw_new(self, title=None):
        root = SWRB.session_root()
        sess = SWS.new_session(root, title or "sw session")
        return {"id": sess["id"], "dir": (root / sess["id"]).as_posix()}

    @staticmethod
    def delete_session_files(d):
        """Delete one session directory and return the manifest of what was in it.

        The manifest is computed BEFORE anything is removed: the web page's
        delete dialog shows the person exactly which files -- part.SLDPRT,
        part.step, alt_*.step, every turnN/ replay -- they are about to lose.
        Deleting the directory is one atomic-ish step (each entry's removal
        is still reported), so a half-deletion is not possible silently.
        """
        d = Path(d)
        if not d.is_dir():
            raise ValueError("no such session directory: %s" % d.name)
        manifest = []
        for p in sorted(d.iterdir()):
            manifest.append({"name": p.name,
                            "dir": p.is_dir(),
                            "bytes": None if p.is_dir() else p.stat().st_size})
        shutil.rmtree(str(d), ignore_errors=True)
        # `ignore_errors=True` means "never blow up the request", NOT "the
        # delete worked".  Measured 2026-11-23 on the D2 run: SolidWorks still
        # held part.SLDPRT open (keep_open), rmtree removed everything it could
        # and silently left the locked file, and the route answered ok:true with
        # a manifest -- i.e. the page said "deleted" while the files were still
        # on disk.  So the leftovers are checked and reported, and the caller
        # turns a non-empty leftover list into a refusal it can show.
        left = sorted(p.name for p in d.iterdir()) if d.is_dir() else []
        if left:
            manifest = [m for m in manifest if m["name"] in left]
            for m in manifest:
                m["left_over"] = True
        return manifest

    def sw_delete(self, session_id):
        """Delete a session (its directory, with the manifest above).

        Refuses while a turn of THIS session is in flight: deleting the tree
        under a live build would leave SolidWorks pointing at a vanished
        part.SLDPRT.  A different session may be building freely.
        """
        turn = self.sw_current
        if (turn is not None and self.sw_busy
                and getattr(turn, "session_id", None) == session_id):
            return {"ok": False, "code": 409,
                    "reason": "这个会话有一轮还在建，先停下再删"}
        d = SWRB.session_dir_for(session_id)
        if not d.is_dir():
            return {"ok": False, "code": 404, "reason": "no such session: %s" % session_id}
        manifest = self.delete_session_files(d)
        if any(m.get("left_over") for m in manifest):
            # SolidWorks still holds a file open.  Say so instead of claiming a
            # clean delete: the page's dialog shows `reason` verbatim, and the
            # person's fix is "close the part in SolidWorks, then delete again".
            return {"ok": False, "code": 409, "reason":
                    "SolidWorks 还占着这些文件：%s —— 先在 SolidWorks 里关掉它，再删一次"
                    % "、".join(m["name"] for m in manifest if m.get("left_over")),
                    "left_over": [m["name"] for m in manifest
                                  if m.get("left_over")]}
        return {"ok": True, "id": session_id, "deleted": manifest}

    def sw_stop(self, turn_id=None):
        """Cancel the running modelling turn; True if one was running.

        The same cooperative contract as ``stop``: the turn ends at the next
        await point.  It is needed because the SolidWorks connect call is
        allowed 300 s (SW may have to start), and without a way out a dead
        bridge would hold the panel -- and every other turn -- for five
        minutes.
        """
        turn = self.sw_turns.get(turn_id) if turn_id else self.sw_current
        if turn is None or not self.sw_busy:
            return False
        if turn is not self.sw_current:
            return False
        fut = turn.pending
        if fut is not None and not fut.done():
            fut.cancel()
        if turn.task_obj is not None:
            turn.task_obj.cancel()
        return True

    async def _sw_solve(self, turn, session_dir, cfg, res):
        """Run the solve stage on this turn's STEP, if the switch is on.

        LAZY IMPORT, inside the branch that already decided to solve: a
        checkout without `agent/solve_stage.py` still runs, and with
        ``cfg["solve"]`` false this function is never called at all.

        A solve that fails does NOT change the turn's verdict.  The geometry is
        built and recorded before this runs; the solve is a separate statement
        about it, and a red solver must never turn a good build into a red
        build (that is also what makes the switch one-way safe to revert).
        """
        step = (res or {}).get("step")
        if not step:
            turn.emit("sw.solve.fail", reason="这一轮没有导出 STEP，无法求解")
            return None
        try:
            import solve_stage as SSE          # lazy: see the docstring
        except ImportError as exc:
            turn.emit("sw.solve.fail",
                      reason="求解段未安装（%s），只交付建模结果" % exc)
            return None
        try:
            fam_key, fam = SSE.family_of(cfg.get("solve_elem_type"))
        except ValueError as exc:
            turn.emit("sw.solve.fail", reason=str(exc))
            return None
        study = bool(cfg.get("solve_study"))
        # WHERE the products go: this turn's OWN attempt directory, taken from
        # the build's evidence (the folder `sw.build.start` announces).  Before
        # this, every turn solved into `<session>/solve/` and each turn
        # overwrote the last one's ODB and evidence -- measured 2026-12-03, and
        # the reason a reloaded session could not show what it had solved.
        out_dir = Path(str(((res or {}).get("evidence") or {}).get("out_dir")
                           or session_dir))
        # Extract data from the actual user request, not from generated CAD code.
        # The model can propose defaults; only the operator approves them.
        def refuse(reason, spec=None):
            payload = {"rc": 8, "reason": reason, "measured": {}, "spec": spec}
            _write_solve_result(out_dir, payload)
            turn.emit("sw.solve.fail", **payload)
            return payload

        import step_handover as HO
        try:
            step = HO.checked_step(res).as_posix()
        except (OSError, ValueError) as exc:
            return refuse("STEP 交接验证失败：" + str(exc))
        turn.emit("sw.solve.progress", text="正在提取并校验仿真工况")
        try:
            request = turn.sentence
            if turn.simulation_notes:
                request += "\nUser revisions (later notes take precedence):\n" + "\n".join(turn.simulation_notes)
            spec = await SIM.extract(cfg, request, A.llm_chat, fam_key, study)
            fam_key, fam = SSE.family_of(spec["elem_type"])
            study = spec["study"]
        except Exception as exc:
            return refuse("仿真工况无法确认，请补充明确参数：" + describe_exception(exc, 800))
        # Separate confirmation after the geometry has actually been exported.
        # Do not implicitly reuse approval of the CAD plan for the CAE solve.
        if not turn.auto_approve:
            fut = asyncio.get_running_loop().create_future()
            token = turn.arm_confirmation(fut, ("approve", "abort"))
            turn.emit("sw.solve.confirm", token=token, spec=spec,
                      options=["approve", "abort"])
            try:
                reply = await fut
            finally:
                turn.clear_confirmation()
            if (reply or {}).get("decision") != "approve":
                return refuse("仿真工况未获批准，未启动 Abaqus 求解", spec)
        else:
            # Explicitly trusted non-browser regression path only.
            turn.emit("sw.solve.spec", spec=spec, approval="regression_auto_approve")
        try:
            step = HO.checked_step(res).as_posix()
        except (OSError, ValueError) as exc:
            return refuse("STEP 在确认期间发生变化：" + str(exc), spec)
        turn.emit("sw.solve.start", step=step, elem_type=fam_key,
                  family_label=fam.get("label"), study=study,
                  pressure_mpa=spec.get("pressure_mpa"), spec=spec)

        def _emit(phase, text, detail=None):
            try:
                typ = ("sw.solve.level" if phase == "level"
                       else "sw.solve.study" if phase == "study"
                       else "sw.solve.progress")
                # A caller that hands the whole record in the TEXT slot (the
                # shape run_study used before 2026-12-03) must not turn the
                # progress line into "[object Object]": move it to the fields
                # and let the page compose its own sentence.
                if isinstance(text, dict):
                    detail, text = (detail if detail is not None else text), ""
                fields = dict(detail) if isinstance(detail, dict) else {}
                turn.emit(typ, phase=phase, text=text, detail=detail, **fields)
            except Exception:
                pass

        opts = SIM.solver_options(spec)
        opts["handover_expected"] = res["measured"]
        opts["handover_sha256"] = res["evidence"]["handover"]["sha256"]
        opts["job_name"] = "S" + str(getattr(turn, "turn_id", "x"))[-6:]
        async def confirm_regions(selection):
            # Explicitly confirm the actual Abaqus geometry entities, before submission.
            if turn.auto_approve:
                turn.emit("sw.solve.selection", selection=selection, approval="regression_auto_approve")
                return True
            fut = asyncio.get_running_loop().create_future()
            token = turn.arm_confirmation(fut, ("approve", "abort"))
            turn.emit("sw.solve.confirm", token=token, spec=spec, selection=selection,
                      options=["approve", "abort"])
            try:
                reply = await fut
                return (reply or {}).get("decision") == "approve"
            finally:
                turn.clear_confirmation()
        opts['confirm_regions'] = confirm_regions
        try:
            async with A.open_mcp_session(cfg, kind="abaqus") as session:
                if study:
                    result = await SSE.run_study(session, step, out_dir,
                                                 opts=opts, emit=_emit)
                else:
                    result = await SSE.run_stage(session, step, out_dir,
                                                 opts=opts, emit=_emit)
        except Exception as exc:
            # A dead bridge lands here; the stage itself promises not to raise,
            # but opening the session is the caller's job.  rc 7 = environment.
            payload = {"rc": 7, "reason": "Abaqus 桥不可用：%s" % describe_exception(exc, 200), "spec": spec, "measured": {}}
            _write_solve_result(out_dir, payload)
            turn.emit("sw.solve.fail", **payload)
            return payload
        measured = (result or {}).get("measured") or {}
        payload = {"rc": (result or {}).get("rc"),
                   "reason": (result or {}).get("reason"),
                   "measured": measured, "elem_type": fam_key,
                   "family_label": fam.get("label"), "study": study, "spec": spec}
        if study:
            payload["levels"] = (result or {}).get("levels") or []
            payload["judge"] = ((result or {}).get("study") or {}).get("judge")
        _write_solve_result(out_dir, payload)
        if (result or {}).get("rc") == 0:
            turn.emit("sw.solve.done", **payload)
        else:
            turn.emit("sw.solve.fail", **payload)
        return result

    def sw_start_turn(self, session_id, sentence, auto_approve=False,
                      thinking=False, solve=False, elem_type="C3D4",
                      study=False):
        """Plan -> card -> (confirm) -> build -> record.  Returns a SwTurn or None.

        One turn at a time (SolidWorks is one desktop application).  A busy
        manager answers ``None`` and the caller turns that into a 409 -- the
        user sees "上一条还在建", not a silent queue.

        ``auto_approve`` is the CLI's ``--auto-approve`` twin: the card is
        still produced and still streamed, but the turn does not wait for a
        click.  It exists for the acceptance script, which is a person
        approving in a script; the browser never sets it.

        ``thinking`` (2026-11-16, default flipped to OFF 2026-11-17) is the
        page's GPT-style switch: it rides this turn's whole planning path
        (the card loop and every re-plan) as cfg["no_thinking"] /
        cfg["thinking_high"], and widens the LLM timeout for the slower
        reasoning channel.  OFF is the default because this gateway cannot
        answer the hard sentences with it ON (32000 tokens still produced
        zero content after 1158 s, runs/thinking_budget_ladder.log); the
        fast path is the measured 5-13 s route.  It is emitted on
        sw.plan.start so the status line can say which way this turn went.
        """
        if self.sw_busy or self.mcp_lock.locked():
            return None
        d = SWRB.session_dir_for(session_id)
        if not d.is_dir():
            raise ValueError("no such session: %s" % session_id)
        sess = SWS.load_session(d)
        # ``%H%M%S`` alone collides when two turns start inside one second
        # (a fast plan refusal followed by a corrected sentence is exactly
        # that), and the turn id is also the SSE run_id and the confirm
        # token -- a collision would let a stale card approve the next turn.
        turn_id = "sw_%s_%04x" % (time.strftime("%H%M%S"),
                                  int(os.urandom(2).hex(), 16) & 0xFFFF)
        turn = SwTurn(turn_id, session_id, sentence, auto_approve)
        turn.thinking = bool(thinking)
        turn.solve = bool(solve)
        turn.elem_type = str(elem_type or "C3D4")
        turn.study = bool(study)
        self.sw_turns[turn_id] = turn
        while len(self.sw_turns) > 10:
            oldest = next(iter(self.sw_turns))
            if oldest == turn_id:
                break
            del self.sw_turns[oldest]
        self.sw_current = turn

        async def _task():
            try:
                async with self.mcp_lock:
                    await self._sw_run(turn, sess, d, sentence,
                                       thinking=turn.thinking,
                                       solve=getattr(turn, "solve", False),
                                       elem_type=getattr(turn, "elem_type",
                                                         "C3D4"),
                                       study=getattr(turn, "study", False))
            except asyncio.CancelledError:
                turn.emit("sw.fail", reason="已取消", where="cancel")
                turn.finish("cancelled", 130)
            except Exception as exc:
                turn.emit("sw.fail", where="runner",
                          reason=describe_exception(exc))
                turn.finish("error", 9)
            finally:
                turn.close_stream()

        self._sw_task = asyncio.create_task(_task())
        turn.task_obj = self._sw_task
        return turn

    async def _sw_run(self, turn, sess, session_dir, sentence, thinking=False,
                      solve=False, elem_type="C3D4", study=False):
        cfg = A.load_config()
        # The page's thinking switch rides THIS turn's whole planning path:
        # the card, every annotation re-plan, and the gate re-ask all reuse
        # this cfg dict.  ON (default): the gateway's reasoning channel is
        # left open -- answers can take minutes on the hard sentences, so the
        # per-call LLM timeout is widened to 600 s instead of the 300 s the
        # launcher sets for the fast path.  OFF: the measured 5-13 s path.
        cfg["no_thinking"] = not thinking
        cfg["thinking_high"] = thinking
        # The solve switch, per turn (2026-12-03).  OFF unless the page asked:
        # with it off `_sw_solve` is never entered, so the turn is exactly
        # today's (pinned by webui/selftest_web.py).
        cfg["solve"] = bool(solve)
        cfg["solve_elem_type"] = str(elem_type or "C3D4")
        cfg["solve_study"] = bool(study)
        if thinking:
            # The reasoning channel needs BOTH room and time: the measured
            # completion budget is set inside llm_chat (LLM_THINKING_MAX_TOKENS,
            # 8000 -- the smallest proven to finish the A-arm sentence), and
            # the per-call ceiling is widened here.
            cfg["llm_timeout_s"] = 600.0
        turn.emit("sw.plan.start", sentence=sentence,
                  session=sess["id"], turn=int(sess.get("turn", 0)) + 1,
                  thinking=thinking)

        def _p(phase, text, detail=None):
            # Same contract as the build's progress(): a dead socket must
            # never cost the turn.
            try:
                turn.emit("sw.progress", phase=phase, text=text, detail=detail)
            except Exception:
                pass

        # ---- 1. plan (the only model call in this path) -------------------
        # Probe FIRST (2026-11-23 night).  Measured: an unreachable gateway
        # makes this call sit through 3 x 300 s = 15 minutes before the page
        # says anything, which reads as "the agent is thinking" rather than
        # "the network is down".  One cheap round-trip turns that into a
        # sentence in a few seconds, and it names the fix (which field to
        # check) instead of a stack trace.
        # It is a WARNING, not a gate: a gateway that answers 500 to a 1-token
        # ping may still answer the real call, and a probe that blocks a turn
        # would be a new way to fail.  Only a hard connection failure stops.
        _p("plan", "正在让模型读需求、查知识库、写步骤表")
        _probe = await A.llm_reachable(cfg)
        if not _probe.get("ok"):
            hard = _probe.get("kind") in ("network", "auth", "url")
            try:
                turn.emit("sw.progress", phase="plan", text=_probe["detail"],
                          detail="probe")
            except Exception:
                pass
            if hard:
                reason = "模型接口不可用：%s" % _probe.get("detail")
                turn.emit("sw.fail", where="plan", reason=reason,
                          explain="这一句还没开始规划就停了——不是模型的问题，"
                                  "是接口连不上或 Key/地址不对。")
                turn.finish("error", 9, reason=reason)
                return
        _t_plan0 = time.time()
        try:
            plan = await plan_with_slow_notice(
                cfg, sentence, sess, turn,
                lambda text: _p("plan", text, detail="slow"))
        except Exception as exc:
            reason = "规划站失败：%s" % describe_exception(exc)
            turn.emit("sw.fail", where="plan", reason=reason)
            turn.finish("error", 9, reason=reason)
            return
        turn.timing = {"t_plan_s": round(time.time() - _t_plan0, 2),
                       "prompt": plan.get("prompt"),
                       "thinking": bool(thinking),
                       "plan_attempts": plan.get("attempts")}

        def _plan_dead(p):
            """One of 'end' (a question, not a failed build), 'refused', 'ok'."""
            i = p.get("intent")
            if i in ("clarify", "gap", "chat"):
                return "end", i
            if i == "refused" or (i != "save_as" and "verdict" not in p):
                # save_as carries NO verdict on purpose (ops empty, tree
                # untouched) -- the file op below proves the precondition.
                return "refused", i
            return "ok", i

        # ---- 2. card + sign, with annotated re-planning (cap 3) ----------
        # The card is the plan the person signs (same discipline as the Abaqus
        # task card).  ``auto_approve`` skips the wait, never the card.  A
        # "revise" with an annotation re-plans the SAME sentence against the
        # SAME session tree with the note attached, re-issues the card, and
        # asks for a fresh signature -- the tree is only touched after an
        # 'approve'.
        MAX_AMEND = 3
        amend_count = 0
        annotation = None
        # Explicit user annotations remain separate from execution failures.
        dead, intent = _plan_dead(plan)
        last_req = [str(t.get("requirement") or "")
                    for t in reversed(sess.get("turns") or [])
                    if t.get("requirement")]
        last_req = last_req[0] if last_req else ""
        while True:
            card = SWPL.card_markdown(plan)
            turn.plan = plan
            # The card's page fields, carried by EVERY event that re-issues
            # the card (sw.plan, then each sw.confirm / sw.note re-arm): the
            # text region, the red-diff requirement, and the step code boxes.
            def _card_fields(p):
                return {
                    "card_text": SWPL.card_text(p),
                    "requirement": p.get("requirement"),
                    "requirement_delta": self.requirement_delta(
                        last_req, p.get("requirement")),
                    "steps": self.sw_steps_view(p),
                }

            turn.emit("sw.plan", intent=intent, card=card,
                      say=plan.get("say"), inferred=plan.get("inferred") or [],
                      gate=(plan.get("verdict") or {}).get("gate"),
                      usage=plan.get("usage"),
                      amended=amend_count > 0,
                      annotation=annotation,
                      amend_round=amend_count,
                      # The requirement is the line the person actually signs.
                      # The frontend shows it as its own bubble, and the next
                      # turn's prompt gets it back from the session file -- a
                      # plan whose card says 90 while the annotation said 45 is
                      # exactly the bug this field exists to make visible.
                      **_card_fields(plan))
            if dead == "end":
                # Nothing is built and the tree is untouched -- a question is
                # not a failed build, so the status says what happened.
                turn.emit("sw.done", status=intent, card=card, say=plan.get("say"))
                turn.finish(intent, 0)
                return
            if dead == "refused":
                reason = "; ".join(plan.get("problems") or ["计划被拒绝"])
                turn.emit("sw.fail", where="plan", reason=reason, card=card)
                turn.finish("refused", 2, reason=reason)
                return

            decision, comment = "approve", ""
            if not turn.auto_approve:
                fut = asyncio.get_running_loop().create_future()
                token = turn.arm_confirmation(fut, ("approve", "revise", "abort"))
                turn.emit("sw.confirm", token=token, card=card,
                          options=["approve", "revise", "abort"],
                          amended=amend_count > 0, annotation=annotation,
                          **_card_fields(plan))
                try:
                    reply = await fut
                except asyncio.CancelledError:
                    raise
                finally:
                    turn.clear_confirmation()
                decision = (reply or {}).get("decision")
                comment = str((reply or {}).get("comment") or "").strip()
            if decision == "approve":
                turn.emit("sw.confirmed", decision="approve", comment=comment)
                break
            if decision == "abort":
                turn.emit("sw.done", status="aborted",
                          card=card, say="没有建，树保持不变。")
                turn.finish("aborted", 0)
                return
            # revise: the annotation IS the re-plan instruction.  An empty
            # one also burns the cap (2026-11-12 fix): the old `continue`
            # re-armed the card without counting, so a user clicking 批注修改
            # with a blank note could loop FOREVER.  Now an empty note costs
            # one of the MAX_AMEND re-plans like any other revise.
            amend_count += 1
            if amend_count > MAX_AMEND:
                turn.emit("sw.fail", where="confirm",
                          reason="批注重规划超过 %d 轮，本条终止（树保持不变）"
                                 % MAX_AMEND)
                turn.finish("aborted", 0, reason="amend cap exceeded")
                return
            if not comment:
                turn.emit("sw.note",
                          message="批注不能为空：写一句批注再点「批注修改」"
                                  "（剩余重规划机会 %d）。"
                                  % (MAX_AMEND - amend_count + 1),
                          card=card)
                continue
            annotation = comment
            turn.simulation_notes.append(comment)
            _p("replan", "正在按批注重写需求与步骤表", detail=annotation)
            _t_re0 = time.time()
            try:
                plan = await SWPL.plan_turn(cfg, sentence, sess, chat=A.llm_chat,
                                            extra_note=annotation,
                                            note_kind="user")
            except Exception as exc:
                reason = "带批注重规划失败：%s" % describe_exception(exc)
                turn.emit("sw.fail", where="plan", reason=reason)
                turn.finish("error", 9, reason=reason)
                return
            _tr = turn.timing if isinstance(turn.timing, dict) else {}
            _tr["t_replan_s"] = round(float(_tr.get("t_replan_s") or 0.0)
                                      + time.time() - _t_re0, 2)
            _tr["prompt"] = plan.get("prompt")
            _tr["plan_attempts"] = plan.get("attempts")
            turn.timing = _tr
            dead, intent = _plan_dead(plan)

        # ---- 4. file intent: the mode the user just signed on the card ---
        # The default is "current" (build into this session's part file).  The
        # two file-word modes are semantic commitments, so each gets its own
        # path: a NEW part means a NEW session (empty tree, new file); a
        # save-as copies the just-exported STEP to an extra path.
        file_mode = str(((plan.get("file") or {}).get("mode")) or "current")
        if file_mode in ("new_session", "import_step"):
            return await self._sw_new_session(turn, sess, plan, sentence, cfg)
        if intent == "save_as":
            return await self._sw_save_as(turn, sess, session_dir, sentence, cfg)
        # The approved gate is immutable for this execution. A mismatch is a
        # failure, not evidence that the user's expected value was wrong.
        return await self._sw_build_current(
            turn, sess, session_dir, plan, sentence, cfg, file_mode)

    async def _sw_new_session(self, turn, old_sess, plan, sentence, cfg):
        """file.mode=new_session: the sentence describes a NEW part.

        Plan AGAINST THE EMPTY tree of a fresh session and show that card --
        the one the user signs is the card of what will actually be built,
        not the old tree's re-interpretation of the sentence.  The new session
        is created even if the follow-up confirms nothing: the id is already
        on the wire (``sw.new_session``) and an abandoned empty session is
        harmless (it has no tree, no part file, nothing to clean up).
        """
        new_sess = SWS.new_session(SWRB.session_root(),
                                   "新建：" + (sentence or "")[:30])
        turn.emit("sw.new_session", new_session=new_sess["id"],
                  title=new_sess.get("title"),
                  dir=(SWRB.session_dir_for(new_sess["id"])).as_posix())
        try:
            turn.emit("sw.progress", phase="plan",
                      text="新建零件：正在对新零件重新规划", detail=None)
        except Exception:
            pass
        nplan = await SWPL.plan_turn(cfg, sentence, new_sess, chat=A.llm_chat)
        # The import path was verified OFFLINE on the first plan.  The
        # re-plan against the empty session may drop the file field (the
        # model just "sees" a new part to build) -- carry the verified
        # import through either way, so the card the person signs says
        # "import + measure", not whatever the re-plan hallucinated.
        orig_file = plan.get("file") or {}
        if orig_file.get("mode") == "import_step":
            nplan["file"] = {"mode": "import_step",
                             "path": orig_file.get("path"),
                             "reason": orig_file.get("reason") or ""}
            nv = nplan.setdefault("verdict", {})
            base_tree = dict(nv.get("tree") or {})
            base_tree["import_from"] = orig_file.get("path")
            base_tree["script_steps"] = []
            base_tree.setdefault("mode", "script")
            nv["tree"] = base_tree
            nv["gate"] = {"mode": "import_baseline"}
        nintent = nplan.get("intent")
        ncard = SWPL.card_markdown(nplan)
        nmode = str(((nplan.get("file") or {}).get("mode")) or "new_session")
        turn.plan = nplan
        turn.emit("sw.plan", intent=nintent, card=ncard,
                  say=nplan.get("say"), inferred=nplan.get("inferred") or [],
                  gate=(nplan.get("verdict") or {}).get("gate"),
                  file_mode=nmode, new_session=new_sess["id"],
                  card_text=SWPL.card_text(nplan),
                  requirement=nplan.get("requirement"),
                  requirement_delta=self.requirement_delta(
                      "", nplan.get("requirement")),
                  steps=self.sw_steps_view(nplan))
        if nintent in ("clarify", "gap", "chat"):
            turn.emit("sw.done", status=nintent, card=ncard, say=nplan.get("say"))
            turn.finish(nintent, 0)
            return
        if nintent == "refused" or "verdict" not in nplan:
            reason = "; ".join(nplan.get("problems") or ["计划被拒绝"])
            turn.emit("sw.fail", where="plan", reason=reason, card=ncard)
            turn.finish("refused", 2, reason=reason)
            return
        if not turn.auto_approve:
            # Second card, second signature: the first one was the old tree's
            # reading, this one is the new file's.  Same token, re-armed
            # future -- the frontend just re-renders the card it is waiting
            # on and the 【建】 click lands on THIS plan.
            fut = asyncio.get_running_loop().create_future()
            token = turn.arm_confirmation(fut, ("approve", "abort"))
            turn.emit("sw.confirm", token=token, card=ncard,
                      options=["approve", "abort"], amended=True,
                      new_session=new_sess["id"],
                      card_text=SWPL.card_text(nplan),
                      requirement_delta=self.requirement_delta(
                          "", nplan.get("requirement")),
                      steps=self.sw_steps_view(nplan))
            try:
                reply = await fut
            except asyncio.CancelledError:
                raise
            finally:
                turn.clear_confirmation()
            decision = (reply or {}).get("decision")
            if decision != "approve":
                turn.emit("sw.done", status="aborted", card=ncard,
                          say="没有建，新会话保持空。")
                turn.finish("aborted", 0)
                return
        nmode = str(((nplan.get("file") or {}).get("mode")) or "new_session")
        await self._sw_build_current(turn, new_sess, SWRB.session_dir_for(new_sess["id"]),
                                     nplan, sentence, cfg, nmode,
                                     new_session=new_sess["id"])

    async def _sw_save_as(self, turn, sess, session_dir, sentence, cfg):
        """intent=save_as: no geometry, one extra STEP copy of the current part.

        The session's ``part.step`` was just exported from exactly this tree
        (the keep-open doc IS the current part), so a byte copy to
        ``sessions/<sid>/alt_<n>.step`` is the whole operation -- cheaper and
        safer than re-opening SolidWorks to re-export.  The agent owns the
        path; the planner only carried the intent + the user's reason.
        """
        src = session_dir / SWRB.PART_STEP_NAME
        if not src.is_file():
            turn.emit("sw.fail", where="save_as",
                      reason="当前还没有 part.step 可以另存：先建一轮（当前文件建模）"
                             "再另存。")
            turn.finish("error", 9, reason="no current part.step to copy")
            return
        highest = 0
        for p in session_dir.glob("alt_*.step"):
            m = re.match(r"alt_(\d+)\.step$", p.name)
            if m:
                highest = max(highest, int(m.group(1)))
        target = session_dir / ("alt_%d.step" % (highest + 1))
        shutil.copy2(src, target)
        on_disk = SWS.load_session(session_dir)
        on_disk.setdefault("save_as_files", []).append(
            {"path": target.as_posix(), "copy_of": src.as_posix(),
             "turn": int(sess.get("turn", 0)),
             "ts": time.strftime("%Y-%m-%dT%H:%M:%S")})
        SWS.save_session(session_dir, on_disk)
        turn.emit("sw.done", status="save_as", file=target.as_posix(),
                  copy_of=src.as_posix(), say="已另存一份：%s（树未改动）" % target.name)
        turn.finish("done", 0)

    async def _sw_build_current(self, turn, sess, session_dir, plan, sentence,
                                cfg, file_mode, new_session=None):
        """The default build: replay the session tree into its part file."""
        verdict = plan["verdict"]
        n = int(sess.get("turn", 0)) + 1
        # Every attempt (this build, and any re-ask rebuild after it) gets its
        # OWN folder: turn<N>_<stamp>/.  A failed attempt and the next attempt
        # of the same case turn used to share turn<N>/, which is where the
        # 2026-11-24 stale-evidence defect came from.  The stamped folder is
        # announced to the page on sw.build.start (out_dir) and recorded on
        # session.json (turns[].evidence.out_dir); readers go through those,
        # never re-derive the name.
        out = SWRB.attempt_out_dir(sess["id"], n, SWRB.attempt_stamp())
        # part_dir = the session root: this turn OVERWRITES the session-level
        # part.SLDPRT / part.step ("model in the current file"), and keeps the
        # doc open so the user's SolidWorks shows the result without a click.
        prt = SWRB.native_part_path(session_dir).as_posix()
        step = (session_dir / SWRB.PART_STEP_NAME).as_posix()
        # import_step (2026-11-12): the replay opens the imported file
        # instead of minting an empty part, and the tree it records carries
        # import_from.  The session DICT gets the key even when this turn
        # ends in failure: a re-confirm replays the same tree, and a failed
        # import must not silently become a create_new_part replay of an
        # empty tree.  The dict is the on-disk session, so a load then
        # re-plan carries the prelude either way.
        is_import = file_mode == "import_step"
        if is_import:
            sess["import_from"] = (plan.get("file") or {}).get("path")
            SWS.save_session(session_dir, sess)
        turn.emit("sw.build.start", turn=n, out_dir=out.as_posix(),
                  n_features=n_steps(verdict["tree"]),
                  n_steps=n_steps(verdict["tree"]),
                  gate=verdict.get("gate"),
                  file_mode=file_mode,
                  current_file={"prt": prt, "step": step},
                  new_session=new_session)

        # ---- 3. build: full-tree replay into SolidWorks -------------------
        def progress(phase, text, detail=None):
            # Every wait gets a sentence: the page must never sit on a blank
            # "正在建模" for the 10-30 s a replay takes.  A failing reporter
            # must not cost the build, hence the try.
            try:
                turn.emit("sw.progress", phase=phase, text=text, detail=detail)
            except Exception:
                pass

        try:
            progress("open", "正在连接 SolidWorks")
            _t_rep0 = time.time()
            # Which executor: cfg["sw_exec"] ("incr" default, "replay" to
            # restore the pre-2026-11-16 behaviour).  sw_incr.replay has the
            # same signature and return contract as sw_rebuild.replay and
            # falls back to it on any unsupported delta, so every failure
            # path below is unchanged either way.
            _exec = str(cfg.get("sw_exec") or "incr")
            async with A.open_mcp_session(cfg, kind="cad") as mcp:
                if _exec == "incr":
                    # The incremental executor also takes the delta; on
                    # any shape it cannot prove it falls back to
                    # sw_rebuild.replay internally, so this is the only
                    # call site that has to know about the switch.
                    #
                    # prev_steps is the tree BEFORE this turn (record()
                    # overwrites sess["tree"] only at the end).  The replaced
                    # path compares old against new to see whether the SKETCH
                    # or a FEATURE parameter changed -- only the sketch is
                    # reachable, measured in P11, 2026-11-17.
                    import sw_incr as SWINC
                    _prev = (sess.get("tree") or {}).get("script_steps") or []
                    res = await SWINC.replay(
                        mcp, verdict["tree"], out, turn=n,
                        gate=verdict.get("gate"),
                        part_dir=session_dir,
                        on_progress=progress,
                        prompt=(turn.timing or {}).get("prompt"),
                        changes=verdict.get("changes"),
                        prev_steps=_prev)
                else:
                    # The shipping full replay, called EXACTLY as it was
                    # before this switch existed -- same keyword set, so
                    # a test double or any older caller keeps working.
                    res = await SWRB.replay(
                        mcp, verdict["tree"], out, turn=n,
                        gate=verdict.get("gate"),
                        part_dir=session_dir,
                        on_progress=progress,
                        prompt=(turn.timing or {}).get("prompt"))
            _tm = turn.timing if isinstance(turn.timing, dict) else {}
            _tm["t_replay_s"] = round(time.time() - _t_rep0, 2)
            _ev = res.get("evidence") if isinstance(res.get("evidence"),
                                                    dict) else {}
            _tm["exec"] = _ev.get("exec")
            _tm["incr_fallback"] = _ev.get("incr_fallback")
            # Set when the turn never ENTERED the incremental path at all
            # (first turn, rewritten table, step that cannot be redrawn).
            # Different from incr_fallback: nothing was attempted and undone.
            _tm["incr_skip"] = _ev.get("incr_skip")
            turn.timing = _tm
        except Exception as exc:
            reason = "SolidWorks MCP 会话打不开或中途断开：%s" % describe_exception(exc)
            turn.emit("sw.fail", where="session", reason=reason)
            turn.finish("error", 9, reason=reason)
            return

        measured = res.get("measured") or {}
        gv = (res.get("evidence") or {}).get("gate_verdict") or {}
        turn.emit("sw.measure", bodies=measured.get("bodies"),
                  volume_mm3=measured.get("volume_mm3"),
                  bbox_mm=measured.get("bbox_mm"),
                  union=measured.get("union"),
                  warnings=list(gv.get("warnings") or []),
                  abaqus_ready=(res.get("rc") == 0 and bool((res.get("evidence") or {}).get("handover", {}).get("ok"))),
                  gate=verdict.get("gate"))
        if int(res.get("rc") or 0) != 0:
            reason = res.get("reason") or "构建失败"
            turn.emit("sw.fail", where="build", reason=reason,
                      evidence=res.get("evidence"),
                      # a human line, not a new log: what class of failure this
                      # was, in Chinese.  The raw log is the evidence itself.
                      explain=self._sw_fail_explain(res, reason))
            # the failure archive feeds the next prompt ("越用越稳"): only the
            # script trunk has one, and a refusal to append must never turn a
            # reported build failure into a crash.
            try:
                import sw_script as SWSC
                tree_now = verdict.get("tree") or {}
                if tree_now.get("script_steps"):
                    SWSC.record_failure(sentence, tree_now.get("script_steps"),
                                        reason, measured=measured,
                                        expect_mm3=(verdict.get("gate") or {}
                                                    ).get("expect_mm3"),
                                        evidence_dir=(res.get("evidence") or {}
                                                      ).get("out_dir"))
            except Exception:
                pass
            turn.finish("cad_failed", 8, reason=reason)
            return

        # ---- 4. record (the tree is now this turn's; atomic) -------------
        # The requirement rides on the verdict so record_turn persists it
        # with the turn: it is what the NEXT turn's red diff diffs against.
        verdict.setdefault("requirement", plan.get("requirement"))
        try:
            entry = SWRB.record(sess["id"], verdict, measured, verdict.get("gate"),
                                res, sentence, plan.get("ops") or [],
                                timing=turn.timing)
        except Exception as exc:
            reason = "构建成功但会话落盘失败：%s" % describe_exception(exc)
            turn.emit("sw.fail", where="record", reason=reason)
            turn.finish("error", 9, reason=reason)
            return
        if file_mode == "import_step":
            # The import turn's result is the BASELINE: the numbers of the
            # file that just opened, not geometry the model invented.  The
            # green line says "imported", not "built" -- the two read
            # differently on the card, and the next turn's gate starts from
            # this measurement.
            turn.emit("sw.done", status="imported", turn=entry["n"],
                      import_from=(plan.get("file") or {}).get("path"),
                      measured=measured, gate=verdict.get("gate"),
                      current_file={"prt": res.get("prt"), "step": res.get("step")},
                      n_steps=n_steps(verdict["tree"]),
                      timing=turn.timing,
                      new_session=new_session)
        else:
            turn.emit("sw.done", status="built", turn=entry["n"],
                      step=res.get("step"), measured=measured,
                      gate=verdict.get("gate"),
                      current_file={"prt": res.get("prt"), "step": res.get("step")},
                      keep_open=bool((res.get("evidence") or {}).get("keep_open")),
                      n_features=n_steps(verdict["tree"]),
                      n_steps=n_steps(verdict["tree"]),
                      timing=turn.timing,
                      new_session=new_session)
        # ---- 5. solve (only when the switch is on) ------------------------
        # After the record, never before: the tree this turn built is already
        # persisted, so a red solver cannot lose it.  With the switch off this
        # block does not run at all -- that is what makes "ship only the
        # SolidWorks part" a revert instead of surgery.
        if cfg.get("solve"):
            solved = await self._sw_solve(turn, session_dir, cfg, res)
            if solved is not None:
                turn.solve_result = {
                    "rc": solved.get("rc"),
                    "reason": solved.get("reason"),
                    "measured": solved.get("measured") or {}}
        turn.finish("done", 0)


class SwTurn(ConfirmationGate):
    """One modelling turn's event buffer + confirm channel (the SSE source).

    Deliberately the same shape as ``RunState`` (events with ``seq``,
    ``subscribe``/``snapshot_since``, ``terminal``) so ``server.sse_stream``
    serves both without a second streaming path -- one SSE client, two kinds
    of work.
    """

    TERMINAL = ("done", "cad_failed", "refused", "aborted", "clarify", "gap",
                "chat", "cancelled", "error")

    def __init__(self, turn_id, session_id, sentence, auto_approve=False):
        self.turn_id = turn_id
        self.run_id = turn_id          # what the SSE frame carries
        self.session_id = session_id
        self.sentence = sentence
        self.auto_approve = bool(auto_approve)
        self.thinking = False         # the switch that rides this turn's plan
        self.solve = False            # solve after the build (cfg["solve"])
        self.solve_result = None      # what run_stage returned, when it ran
        self.elem_type = "C3D4"       # element family this turn asked for
        self.study = False            # convergence study requested
        self.events = []
        self.subscribers = set()
        self.status = "starting"
        self.rc = None
        self.plan = None
        # Where this turn's wall clock went, filled as the turn progresses:
        # t_plan_s / t_replan_s from the planning station, t_replay_s around
        # the SolidWorks replay, plus the injected prompt record.  Recorded
        # with the turn (session.json ``turns[].timing``) and shown on the
        # result line as "规划 38s · 建模 22s".
        self.timing = {}
        self.pending = None           # asyncio.Future for sw.confirm
        self.pending_token = None
        self.pending_options = ()
        self.simulation_notes = []
        self.task_obj = None
        self._seq = 0
        self.images = {}

    # ---- buffer / broadcast ---------------------------------------------
    def emit(self, typ, **fields):
        self._seq += 1
        ev = {"seq": self._seq, "type": typ, "run_id": self.turn_id,
              "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
        ev.update({k: v for k, v in fields.items() if v is not None})
        self.events.append(ev)
        if len(self.events) > 2000:
            del self.events[:len(self.events) - 2000]
        for q in list(self.subscribers):
            try:
                q.put_nowait(ev)
            except Exception:
                pass
        return ev

    def finish(self, status, rc, **fields):
        self.status = status
        self.rc = rc
        self.emit("sw.finished", status=status, rc=rc, **fields)

    def close_stream(self):
        # The SSE generator ends on sw.finished; closing the queues lets any
        # straggling reader return instead of waiting for the 15 s ping.
        for q in list(self.subscribers):
            try:
                q.put_nowait({"seq": self._seq + 1, "type": "sw.finished",
                              "run_id": self.turn_id, "status": self.status,
                              "rc": self.rc, "_synthetic": True})
            except Exception:
                pass

    def terminal(self):
        return self.status in self.TERMINAL

    def snapshot_since(self, since):
        return [e for e in self.events if e["seq"] > since]

    def subscribe(self):
        q = asyncio.Queue()
        self.subscribers.add(q)
        return q

    def unsubscribe(self, q):
        self.subscribers.discard(q)

    def latest_summary(self):
        return None

