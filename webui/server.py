#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Web UI server for the Abaqus CAE agent.

Starlette + uvicorn only (already in the venv; no new dependencies).
Binds 127.0.0.1 exclusively.  The MCP lock inside the RunManager serializes
everything that touches the CAE kernel bridge.

Routes
  GET  /                        -> static/index.html
  GET  /static/...              -> static assets
  GET  /api/status              -> {"busy": bool, "bridge": "alive|dead|unknown"}
  GET  /api/last-run[?run_id=]  -> run meta + latest summary (or {"run_id": null})
  GET  /api/context[?run_id=]   -> context view (what ran / what was skipped)
                                   + the metered request size of that run
  POST /api/chat   {"task":..}  -> 202 {"run_id"} | 409 {"busy": true}
                                   | 200 {"answered": true, "text": ...}
                                   (a question about the last run is answered
                                    from its checkpoint; no run is created)
  GET  /api/events?run_id=&since= -> SSE (replay + live; ends on run.finished)
  POST /api/stop                -> {"cancelled": bool}
  POST /api/confirm {"run_id","token","decision","comment","target"} -> {"ok":..} | 400/404/409
  POST /api/capture {"mode": }  -> {"ok": true, <image info>} | 409/404
  GET  /api/image/{run_id}/{name} -> the captured PNG

Launch:  "<venv python>" webui/server.py [--port N] [--no-browser] [--no-capture]
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from sse_starlette.sse import EventSourceResponse

_HERE = Path(__file__).resolve().parent
_AGENT_DIR = _HERE.parent / "agent"
for _p in (str(_HERE), str(_AGENT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import runner as R  # noqa: E402
from local_security import LocalRequestGuard  # noqa: E402
from events import describe_exception  # noqa: E402

STATIC_DIR = _HERE / "static"
DEFAULT_PORT = 8756
PORT_SCAN_RANGE = 11


def pick_port(preferred):
    """Explicit port wins; 0 scans 8756..8766, then falls back to an OS port."""
    if preferred:
        return int(preferred)
    for port in range(DEFAULT_PORT, DEFAULT_PORT + PORT_SCAN_RANGE):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


#: The element families this build's solve stage runs.  Duplicated here on
#: purpose: importing `agent/solve_stage.py` into the server module would defeat
#: the lazy import that lets a checkout without it still serve the SW pages.
#: `webui/selftest_web.py` asserts this tuple equals `solve_stage.FAMILIES`.
SOLVE_FAMILIES = ("C3D4", "C3D10", "C3D8R", "C3D20R")


def as_flag(value):
    """Coerce a JSON body field to a real boolean.

    Knife 14.  ``{"cad": "yes"}`` from a hand-written request should work; a
    typo (``"ture"``) should mean "no", not "yes"; and ``null`` must not become
    True through a bare ``bool()``.  Kept as a function rather than inlined so
    the truth table is a unit test instead of a claim in a comment.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    try:
        return str(value or "").strip().lower() in ("1", "true", "yes", "on")
    except Exception:               # a non-string str() that raises: treat as no
        return False


def as_spec(value):
    """Return a validated spec dict, or raise ValueError with the reason.

    Knife 14.  Two accepted forms, matching the CLI:
      * an inline dict (``{"task_type": "plate_hole", ...}``)
      * ``{"file": "<path>"}`` -- read with the same loader as ``--spec``

    Validation is the agent's own, not a second opinion: ``TS.normalize`` +
    ``TS.validate`` are the functions every other entry point uses, so a body
    that passes here cannot be rejected later for a different reason.
    """
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = {"file": value}
    if not isinstance(value, dict):
        raise ValueError("spec must be an object or a path string")
    try:
        import task_spec as TS
    except Exception as exc:                      # pragma: no cover
        raise ValueError("task_spec unavailable: %s" % exc)
    if "file" in value:
        raw, _warns = TS.load_spec_arg(str(value["file"]))
    else:
        raw = value
    spec, _warns = TS.normalize(raw)
    errs = TS.validate(spec)
    if errs:
        raise ValueError("; ".join(errs))
    return spec


def _sse_frame(event):
    # NOTE: no "event:" field -- the frontend listens via onmessage (default
    # event type); the JSON payload carries the real type.
    return {"id": str(event["seq"]),
            "data": json.dumps(event, ensure_ascii=False, default=str)}


async def sse_stream(state, since, final=("run.finished",)):
    """Replay events with seq > ``since``, then stream live ones.

    Ends right after a terminal event (or immediately for a terminal state).
    Subscribing *before* the first snapshot avoids losing events that land
    between the snapshot and the subscription; duplicates are filtered by seq.

    ``final`` names the event type that ends the stream.  A modelling turn
    (``SwTurn``) deliberately has the same buffer shape as a run -- events
    with ``seq``, ``subscribe``/``snapshot_since``, ``terminal`` -- so the
    browser keeps ONE SSE reader for both kinds of work instead of two that
    can drift apart.  Its terminal event is ``sw.finished``.
    """
    q = state.subscribe()
    try:
        seen = since
        while True:
            for ev in state.snapshot_since(seen):  # replay (incl. catch-up)
                seen = ev["seq"]
                yield _sse_frame(ev)
                if ev["type"] in final:
                    return
            if state.terminal():
                return
            ev = await q.get()
            if ev["seq"] > seen:
                seen = ev["seq"]
                yield _sse_frame(ev)
                if ev["type"] in final:
                    return
    finally:
        state.unsubscribe(q)


def create_app(manager=None, *, trusted_local=False):
    manager = manager or R.RunManager()

    async def index(request):
        # 2026-11-11: the modelling page is the front door now; the old
        # Abaqus-workflow page survives at /legacy (files untouched).
        #
        # no-store (2026-11-16): measured root cause of "the thinking
        # button does nothing" -- the shell was cached, so the browser
        # kept running an OLD model.js (one predating the toggle, or one
        # whose handler could not change the label) while the HTML
        # showed the new button.  This page is a few KB on localhost;
        # re-reading it costs nothing, and a stale shell can then never
        # outlive a deploy again.
        return FileResponse(str(STATIC_DIR / "model.html"),
                            headers={"Cache-Control": "no-store"})

    async def legacy(request):
        return FileResponse(str(STATIC_DIR / "index.html"))

    async def favicon(request):
        return Response(status_code=204)

    async def api_status(request):
        return JSONResponse(await manager.probe_status())

    async def api_doctor(request):
        """Is this machine set up?  Pure: no network, no SolidWorks, no probe.

        A fresh clone fails in three places that are all outside the repo (the
        LLM endpoint, the Abaqus MCP venv, the SolidWorks MCP venv), and each
        used to surface as a geometry-sounding sentence.  This is the one place
        that answers the setup question directly; the page calls it on boot.
        """
        import cae_agent as A
        import doctor as DOC
        try:
            return JSONResponse(DOC.report(A.load_config()))
        except Exception as exc:            # noqa: BLE001
            return JSONResponse({"ok": False, "rows": [],
                                 "blocking_failures": ["环境检查本身出错"],
                                 "error": "%s: %s" % (type(exc).__name__, exc)})

    async def api_last_run(request):
        state = manager.get(request.query_params.get("run_id"))
        if state is None:
            return JSONResponse({"run_id": None})
        return JSONResponse({
            "run_id": state.run_id,
            "task": state.task_text,
            "engine": getattr(state, "engine", "loop"),
            "status": state.status,
            "rc": state.rc,
            "run_dir": state.run_dir.as_posix(),
            "n_events": len(state.events),
            "busy": manager.busy,
            "pending": sorted(getattr(state, "pending_confirm", {}) or {}),
            "summary": state.latest_summary(),
        })

    async def api_context(request):
        """Read-only context snapshot for the ring in the corner (knife 7).

        Answers from the run's checkpoint, so the browser can be reloaded -- or
        the server restarted -- and still show what actually happened.  A run
        with no checkpoint (loop engine) answers ``available: false`` with a
        reason instead of an empty view that would read like "nothing ran".
        """
        state = manager.get(request.query_params.get("run_id"))
        if state is None:
            return JSONResponse({"error": "no such run"}, status_code=404)
        return JSONResponse(manager.context(state.run_id))

    def execution_disabled():
        return JSONResponse({"error": "Execution disabled. Restart with start.cmd --trusted-local after reviewing SECURITY.md."}, status_code=403)

    async def api_chat(request):
        if trusted_local is not True:
            return execution_disabled()
        try:
            body = await request.json()
        except Exception:
            body = {}
        task = str(body.get("task") or "").strip()
        if not task:
            return JSONResponse({"error": "empty task"}, status_code=400)
        engine = str(body.get("engine") or "").strip().lower()
        if engine and engine not in R.ENGINES:
            return JSONResponse({"error": "unknown engine: %s" % engine}, status_code=400)
        # Knife 14: the browser asks for the CAD pre-stage explicitly.  Only a
        # real boolean/1/"1"/"true" counts as yes -- a typo must not silently
        # start a SolidWorks build, and it must not silently drop a request
        # either, so anything else is coerced to False and the run says which
        # plan it used on its first line.
        cad = as_flag(body.get("cad"))
        # Knife 14: an explicitly specified request, the browser twin of --spec.
        # A bad one is a 400 here, not a run that dies at phase 0.
        try:
            spec = as_spec(body.get("spec"))
        except (ValueError, OSError) as exc:
            return JSONResponse({"error": "bad spec: %s" % exc}, status_code=400)
        # Knife 8: a question about the last run is answered from its checkpoint
        # here, before a run is created.  That is why the answer has no step
        # counter and no status strip -- it did not run anything, and pretending
        # otherwise would file a real answer under "refused".
        qa = manager.answer(task)
        if qa is not None:
            return JSONResponse({"answered": True, "text": qa["text"],
                                 "topic": qa.get("topic"),
                                 "run_id": qa.get("run_id")}, status_code=200)
        state = manager.start(task, engine=engine or None, cad=cad, spec=spec)
        if state is None:
            return JSONResponse({"busy": True}, status_code=409)
        return JSONResponse({"run_id": state.run_id, "engine": state.engine,
                             "cad": bool(state.cad),
                             "spec_explicit": spec is not None}, status_code=202)

    async def api_events(request):
        run_id = request.query_params.get("run_id")
        try:
            since = int(request.query_params.get("since") or "0")
        except ValueError:
            since = 0
        last_event_id = request.headers.get("last-event-id")
        if last_event_id and last_event_id.isdigit():
            since = max(since, int(last_event_id))
        state = manager.get(run_id)
        if state is None:
            return JSONResponse({"error": "no such run"}, status_code=404)
        return EventSourceResponse(sse_stream(state, since), ping=15)

    async def api_stop(request):
        return JSONResponse({"cancelled": bool(manager.stop())})

    async def api_confirm(request):
        """Resolve one HITL confirmation gate (knife 2).

        409 = the token is unknown or already resolved (stale card);
        the client should reload state instead of retrying blindly.
        """
        try:
            body = await request.json()
        except Exception:
            body = {}
        run_id = str(body.get("run_id") or "").strip()
        token = str(body.get("token") or "").strip()
        decision = str(body.get("decision") or "").strip().lower()
        if decision not in ("approve", "revise", "abort"):
            return JSONResponse({"ok": False, "reason": "bad decision"}, status_code=400)
        if not token:
            return JSONResponse({"ok": False, "reason": "missing token"}, status_code=400)
        state = manager.get(run_id or None)
        if state is None:
            return JSONResponse({"ok": False, "reason": "no such run"}, status_code=404)
        ok = state.confirm(token, decision,
                           comment=str(body.get("comment") or "").strip(),
                           target=str(body.get("target") or "").strip())
        if not ok:
            return JSONResponse({"ok": False, "reason": "no such token"}, status_code=409)
        return JSONResponse({"ok": True, "run_id": state.run_id, "token": token,
                             "decision": decision})

    async def api_capture(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        mode = "current" if body.get("mode") == "current" else "odb"
        info: Any = await manager.capture_now(mode=mode)
        status = 200 if info.get("ok") else (409 if info.get("reason") == "busy" else 404)
        return JSONResponse(info, status_code=status)

    async def api_image(request):
        run_id = request.path_params["run_id"]
        name = request.path_params["name"]
        state = manager.get(run_id)
        path = state.images.get(name) if state else None
        if not path or not Path(path).is_file():
            return JSONResponse({"error": "image not found"}, status_code=404)
        return FileResponse(path)

    # ---- model settings (2026-11-23) -------------------------------------
    # The person's own endpoint: base_url / model / api_key.  GET never returns
    # the key -- `has_key` is all the page needs, because a page that could read
    # it would hand it to any script on the box.  POST merges (an empty key
    # field means "keep the saved one").  The file is read on every turn, so a
    # save takes effect on the next sentence without restarting the server.
    async def api_model_settings(request):
        import model_settings as MSET
        if request.method == "GET":
            return JSONResponse(MSET.public())
        if request.method == "DELETE":
            MSET.clear()
            return JSONResponse({"ok": True, "cleared": True})
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse({"error": "settings must be an object"},
                                status_code=400)
        saved = MSET.save({k: body.get(k) for k in MSET.FIELDS})
        pub = MSET.public()
        pub.update({"ok": True, "model": saved.get("model") or "",
                    "base_url": saved.get("base_url") or ""})
        return JSONResponse(pub)

    async def api_model_test(request):
        """One cheap round-trip to an endpoint, for the 测试连接 button.

        Uses the same llm_chat the planner uses, so a pass here means the key,
        the URL and the model id all work.  Failure is reported with the
        endpoint's own words -- a person debugging a key wants the 401 body,
        not "something went wrong".

        The values in the BOXES win over the saved file (2026-11-23): testing a
        new endpoint must not overwrite a working key, so this route never
        saves.  An empty field falls back to what is configured.
        """
        import cae_agent as A
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            cfg = A.load_config()
        except Exception as exc:
            return JSONResponse({"ok": False,
                                 "reason": describe_exception(exc, 300)},
                                status_code=500)
        for key in ("base_url", "model", "api_key"):
            value = str(body.get(key) or "").strip()
            if value:
                cfg[key] = value
        cfg["llm_timeout_s"] = 30.0
        cfg["no_thinking"] = True
        try:
            res = await A.llm_chat(cfg, [{"role": "user",
                                          "content": "ping"}], [])
            answer = str((res.get("message") or {}).get("content") or "")[:120]
            return JSONResponse({"ok": True, "model": cfg.get("model"),
                                 "base_url": cfg.get("base_url"),
                                 "answer": answer})
        except Exception as exc:
            return JSONResponse({"ok": False, "model": cfg.get("model"),
                                 "base_url": cfg.get("base_url"),
                                 "reason": describe_exception(exc, 300)},
                                status_code=200)


    # These routes create a session, submit a modelling turn and stream events.
    # Geometry planning is
    # sw_planner's, applying is sw_session's, building is sw_rebuild's.

    async def api_sw_sessions(request):
        try:
            return JSONResponse({"sessions": manager.sw_sessions()})
        except Exception as exc:
            return JSONResponse({"error": describe_exception(exc, 300)},
                                status_code=500)

    # The successful cases as wireframes -- what the demo screen shows.
    async def api_sw_gallery(request):
        return JSONResponse({"cases": manager.sw_gallery(limit=12)})

    async def api_sw_session(request):
        sid = str(request.path_params.get("sid") or "").strip()
        if request.method == "DELETE":
            # Deleting a session is a data operation on the user's own
            # part files; the 409 means "this session has a turn in
            # flight" and the browser's dialog shows that reason verbatim.
            res = manager.sw_delete(sid)
            return JSONResponse(res, status_code=res.get("code", 200))
        try:
            out = manager.sw_open(sid)
        except Exception as exc:
            return JSONResponse({"error": describe_exception(exc, 300)},
                                status_code=400)
        if "error" in out:
            return JSONResponse(out, status_code=404)
        return JSONResponse(out)

    async def api_sw_new(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        title = str(body.get("title") or "").strip() or None
        try:
            return JSONResponse(manager.sw_new(title), status_code=201)
        except Exception as exc:
            return JSONResponse({"error": describe_exception(exc, 300)},
                                status_code=500)

    async def api_sw_turn(request):
        if trusted_local is not True:
            return execution_disabled()
        """Start ONE modelling turn.  The SSE stream carries the plan card.

        409 means another turn (or an Abaqus run) owns SolidWorks right now.
        The turn itself answers through ``/api/sw/events`` -- the same contract
        as ``/api/chat`` + ``/api/events``: start the work, then watch it.
        """
        try:
            body = await request.json()
        except Exception:
            body = {}
        sid = str(body.get("session") or "").strip()
        sentence = str(body.get("sentence") or "").strip()
        # thinking (2026-11-16, default flipped 2026-11-17): the page's
        # GPT-style switch.  Absent field now means OFF, matching the page's
        # own default -- the gateway cannot answer the hard sentences with the
        # reasoning channel open (measured: 32000-token budget still returned
        # zero content after 1158 s, runs/thinking_budget_ladder.log), so the
        # measured 5-13 s fast path is the default and thinking is opt-in.
        thinking = bool(body.get("thinking", False))
        # The solve switch (2026-12-03): the page's checkbox.  Absent means OFF,
        # which is what cfg["solve"] has always defaulted to -- so a request
        # that predates the checkbox behaves exactly as before.
        solve = as_flag(body.get("solve", False))
        # The element family and the study switch (2026-12-03).  The family is
        # WHITELISTED against the stage's own table rather than trusted: a typo
        # that reached the stage would become rc 8 halfway through a turn, and
        # a value the page invents later should be a 400 now, not a mystery.
        study = as_flag(body.get("study", False))
        elem_type = str(body.get("elem_type") or "C3D4").strip().upper()
        if elem_type not in SOLVE_FAMILIES:
            return JSONResponse({"error": "unknown elem_type %r: %s"
                                          % (elem_type,
                                             ", ".join(SOLVE_FAMILIES))},
                                status_code=400)
        if not sid or not sentence:
            return JSONResponse({"error": "session and sentence are required"},
                                status_code=400)
        try:
            turn = manager.sw_start_turn(sid, sentence, thinking=thinking,
                                         solve=solve, elem_type=elem_type,
                                         study=study)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except Exception as exc:
            return JSONResponse({"error": describe_exception(exc, 300)},
                                status_code=400)
        if turn is None:
            return JSONResponse({"busy": True, "sw_busy": manager.sw_busy},
                                status_code=409)
        return JSONResponse({"turn_id": turn.turn_id, "session": sid},
                            status_code=202)

    async def api_sw_events(request):
        turn_id = str(request.query_params.get("turn_id") or "").strip()
        turn = manager.sw_turns.get(turn_id) or (manager.sw_current
                                                 if not turn_id else None)
        if turn is None:
            return JSONResponse({"error": "no such turn"}, status_code=404)
        try:
            since = int(request.query_params.get("since") or "0")
        except ValueError:
            since = 0
        last_event_id = request.headers.get("last-event-id")
        if last_event_id and last_event_id.isdigit():
            since = max(since, int(last_event_id))
        return EventSourceResponse(sse_stream(turn, since, final=("sw.finished",)),
                                   ping=15)

    async def api_sw_confirm(request):
        """Sign the plan card of the running turn (the HITL gate).

        ``decision`` is ``approve`` (build it), ``abort`` (do not build, tree
        untouched) or ``revise`` (2026-11-11: re-plan the SAME sentence with
        the annotation attached and re-issue the card -- the runner's
        confirmation loop drives that; a revise without an annotation is a
        typed note back, not a loop burn)."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        token = str(body.get("token") or "").strip()
        decision = str(body.get("decision") or "").strip().lower()
        if decision not in ("approve", "revise", "abort"):
            return JSONResponse({"ok": False, "reason": "bad decision"},
                                status_code=400)
        if not token:
            return JSONResponse({"ok": False, "reason": "missing token"},
                                status_code=400)
        turn = next((t for t in manager.sw_turns.values() if t.pending_token == token), None)
        if turn is None:
            return JSONResponse({"ok": False, "reason": "no such turn"},
                                status_code=404)
        ok = turn.confirm(token, decision,
                          comment=str(body.get("comment") or "").strip())
        if not ok:
            return JSONResponse({"ok": False, "reason": "no such token"},
                                status_code=409)
        return JSONResponse({"ok": True, "token": token, "decision": decision})

    async def api_sw_status(request):
        """Explicit SolidWorks health check (it may bring the app forward)."""
        return JSONResponse(await manager.probe_sw())

    async def api_sw_stop(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        wanted = str(body.get("turn_id") or "").strip() or None
        return JSONResponse({"cancelled": bool(manager.sw_stop(wanted))})

    routes = [
        Route("/", index),
        Route("/legacy", legacy),
        Route("/favicon.ico", favicon),
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR))),
        Route("/api/status", api_status),
        Route("/api/doctor", api_doctor),
        Route("/api/last-run", api_last_run),
        Route("/api/context", api_context),
        Route("/api/chat", api_chat, methods=["POST"]),
        Route("/api/events", api_events),
        Route("/api/stop", api_stop, methods=["POST"]),
        Route("/api/confirm", api_confirm, methods=["POST"]),
        Route("/api/capture", api_capture, methods=["POST"]),
        Route("/api/image/{run_id}/{name}", api_image),
        # Model settings (2026-11-23): the endpoint the person picks in the
        # page.  GET/POST/DELETE on one path, and a separate 测试 route so the
        # "test connection" button never has to save a wrong key first.
        Route("/api/sw/model", api_model_settings,
              methods=["GET", "POST", "DELETE"]),
        Route("/api/sw/model/test", api_model_test, methods=["POST"]),
        # SolidWorks modelling (knife 20)
        Route("/api/sw/sessions", api_sw_sessions),
        Route("/api/sw/gallery", api_sw_gallery),
        Route("/api/sw/session", api_sw_new, methods=["POST"]),
        # GET reads a session, DELETE removes it.  Declaring only the
        # path (no methods=) registered GET alone, so the browser's
        # delete button got 405 and the handler's DELETE branch was
        # unreachable (measured 2026-11-23).
        Route("/api/sw/session/{sid}", api_sw_session,
              methods=["GET", "DELETE"]),
        Route("/api/sw/turn", api_sw_turn, methods=["POST"]),
        Route("/api/sw/events", api_sw_events),
        Route("/api/sw/confirm", api_sw_confirm, methods=["POST"]),
        Route("/api/sw/status", api_sw_status),
        Route("/api/sw/stop", api_sw_stop, methods=["POST"]),
    ]
    return Starlette(routes=routes, middleware=[Middleware(LocalRequestGuard)])


def main(argv=None):
    parser = argparse.ArgumentParser(description="CAE agent web UI")
    parser.add_argument("--port", type=int, default=None,
                        help="fixed port (default: scan 8756+)")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-capture", action="store_true",
                        help="disable automatic viewport capture after a run")
    parser.add_argument("--trusted-local", action="store_true",
                        help="enable generated Python/COM execution as the current user (not sandboxed)")
    args = parser.parse_args(argv)

    env_port = int(os.environ.get("CAE_AGENT_WEB_PORT", "0") or 0)
    port = pick_port(args.port or env_port)
    manager = R.RunManager(enable_capture=not args.no_capture)
    app = create_app(manager, trusted_local=args.trusted_local)
    print("[security] " + ("TRUSTED LOCAL EXECUTION ENABLED: generated code runs with your account privileges." if args.trusted_local else "Execution disabled; review SECURITY.md and restart with --trusted-local to run CAD/CAE."), flush=True)
    url = "http://127.0.0.1:%d" % port
    print("[webui] CAE agent interface: %s" % url, flush=True)
    print("[webui] Ctrl+C stops the server; Abaqus bridge state is shown in the UI.", flush=True)
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    import uvicorn  # imported late so --help works without uvicorn missing noise
    # Win32: keep uvicorn's default loop (Proactor) -- required for MCP stdio.
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
