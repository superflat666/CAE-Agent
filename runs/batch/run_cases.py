# -*- coding: utf-8 -*-
"""The batch runner: N case files, driven through the page's own HTTP routes.

WHY HTTP and not the executor directly: the five-case acceptance
(runs/merge_accept_2026-11-17/accept.py) called sw_incr.replay itself, so it
proved the EXECUTOR.  This proves the path a person actually uses:
POST /api/sw/turn -> SSE -> /api/sw/confirm -> runner._sw_build_current ->
executor.  One in-process server, one port chosen per run, never the user's 8756.

WHAT IT REUSES (import, not copy): webui/e2e_sw_model.py's wait_ready,
consume_turn, _first, _types and Driver.  Only Driver.turn is overridden -- the
original raises on 409, and a batch must treat "busy" as a wait, not as a case
failure.

THE ONE THING IT ASSERTS THAT NOTHING ELSE DOES: ``exec``.  A turn can produce
the right part through the slow path and look perfect in every number.  That is
exactly how a silent fallback survived a whole night on 2026-11-17, so a case
that says exec=incr fails when the delta did not run -- even at 0.000%.

Usage:
  sh runs/run_probe.sh runs/batch/run_cases.py --list
  sh runs/run_probe.sh runs/batch/run_cases.py --dry --limit 3
  sh runs/run_probe.sh runs/batch/run_cases.py --family holes
  sh runs/run_probe.sh runs/batch/run_cases.py --only C001,C005
  sh runs/run_probe.sh runs/batch/run_cases.py --resume <run_id>
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "webui"))
sys.path.insert(0, str(ROOT / "agent"))

import httpx                        # noqa: E402
import uvicorn                      # noqa: E402

import runner as R                  # noqa: E402
import server as S                  # noqa: E402
import sw_rebuild as SWRB           # noqa: E402
import e2e_sw_model as E            # noqa: E402
import cae_agent as A               # noqa: E402
import cad_stage as CAD             # noqa: E402
import batch_assert as BA           # noqa: E402
import batch_hygiene as HY          # noqa: E402
import batch_table as T             # noqa: E402
import batch_report as RP           # noqa: E402

OUT_ROOT = HERE / "out"

#: Phrases that mean "the environment failed", never "this case failed".  A
#: red filed under one of these tells a morning reader nothing about the part.
#:
#: "模型接口不可用" and "连不上接口" are the pre-turn probe's own wording
#: (agent/cae_agent.py).  They were missing, so run 20261124_093620 filed four
#: gateway timeouts as ordinary case failures -- 1/6 passed, and three of the
#: four "failures" were the network.  The probe's SOFT verdict ("连上了但没回话",
#: kind="slow") is deliberately NOT in this list: the turn still ran.
#:
#: "截断了" / "花括号没闭合" joined 2026-12-07.  Every stored no-JSON refusal in
#: run 20261207_093053 (C020, C302) was an answer that opened correctly and
#: stopped mid-object -- the completion budget ran out, the model never got to
#: say anything about the part.  Measured by runs/_p140.py: 3 of 3 unbalanced.
#: Filed ENV so the denominator stops blaming geometry for the budget.
ENV_NEEDLES = ("LLM endpoint unreachable", "规划站失败",
               "LLM HTTP error", "MCP 会话打不开",
               "模型接口不可用", "连不上接口",
               "截断了", "花括号没闭合")


def exc_text(exc, limit=200):
    """A row's reason for an exception: never just "ReadError: ".

    ``str(httpx.ReadError(''))`` is the empty string, so ``"%s: %s"`` produced
    exactly "ReadError: " in run 20261123_172321 (C014, C204) -- a red with no
    information in it, which is how a real cause stays unfound for days.  When
    the message is empty, fall back to ``repr`` (it at least carries the type
    and any args) and then to the chained cause, which is where httpx puts the
    socket-level detail.
    """
    parts = ["%s: %s" % (type(exc).__name__, str(exc) or repr(exc))]
    seen = {id(exc)}
    cause = getattr(exc, "__cause__", None) or getattr(exc, "__context__", None)
    while cause is not None and id(cause) not in seen and len(parts) < 3:
        seen.add(id(cause))
        parts.append("<- %s: %s" % (type(cause).__name__,
                                    str(cause) or repr(cause)))
        cause = (getattr(cause, "__cause__", None)
                 or getattr(cause, "__context__", None))
    out = " ".join(p.strip() for p in parts if p.strip())
    return out[:limit]


class BatchDriver(E.Driver):
    """E.Driver, but a busy manager is a WAIT, not a case failure.

    The original raises on a non-202 response.  A batch that treated 409 as
    "this case failed" would turn one slow turn into a cascade of red, which is
    exactly what the arm1 timeout did on 2026-11-12.

    ``wait_idle`` reads the manager in-process instead of polling
    /api/sw/status: that route actively probes (and can spawn an MCP server)
    when nothing is running, which a 100-case loop must not do between cases.
    """

    def __init__(self, client, dry=False, timeout=240.0, manager=None,
                 busy_timeout=180.0):
        E.Driver.__init__(self, client, dry=dry, timeout=timeout)
        self.manager = manager
        self.busy_timeout = float(busy_timeout)
        self.session = None            # the hygiene MCP session

    async def wait_idle(self, timeout=None):
        deadline = time.time() + float(timeout or self.busy_timeout)
        while time.time() < deadline:
            busy = bool(getattr(self.manager, "sw_busy", False))
            lock = getattr(self.manager, "mcp_lock", None)
            if not busy and not (lock is not None and lock.locked()):
                return True
            await asyncio.sleep(0.5)
        return False

    async def turn(self, sid, sentence, decision=None, timeout=None):
        await self.wait_idle()
        body = {"session": sid, "sentence": sentence,
                # thinking: false is explicit even though the server now
                # defaults to OFF -- a batch must not depend on a default that
                # a future flip could change back.
                "thinking": False}
        r = await self.client.post("/api/sw/turn", json=body)
        if r.status_code == 409:
            if not await self.wait_idle():
                return {"http": 409, "timed_out": True,
                        "reason": "manager stayed busy for %.0fs"
                                  % self.busy_timeout,
                        "events": [], "types": []}
            r = await self.client.post("/api/sw/turn", json=body)
        if r.status_code != 202:
            return {"http": r.status_code,
                    "reason": "start turn: HTTP %d %s"
                              % (r.status_code, r.text[:200]),
                    "events": [], "types": []}
        turn_id = r.json()["turn_id"]
        decision = decision or ("abort" if self.dry else "approve")
        try:
            events = await asyncio.wait_for(
                E.consume_turn(self.client, turn_id, decision=decision),
                timeout=float(timeout or self.timeout))
        except asyncio.TimeoutError:
            try:
                await self.client.post("/api/sw/stop",
                                       json={"turn_id": turn_id})
            except Exception:            # noqa: BLE001
                pass
            await self.wait_idle(timeout=120)
            return {"turn_id": turn_id, "http": 202, "timed_out": True,
                    "reason": "no answer within %.0fs"
                              % float(timeout or self.timeout),
                    "events": [], "types": []}
        return {"turn_id": turn_id, "http": 202, "events": events,
                "card": E._first(events, "sw.plan") or {},
                # The attempt's OWN evidence folder (2026-11-25): every build
                # attempt announces it on sw.build.start, success or failure.
                "out_dir": (E._first(events, "sw.build.start") or {}).get("out_dir"),
                "done": E._first(events, "sw.done") or {},
                "fail": E._first(events, "sw.fail") or {},
                "intent": (E._first(events, "sw.plan") or {}).get("intent"),
                "types": E._types(events), "timed_out": False}


def turn_evidence(sid, n, out_dir=None):
    """The executor's own evidence for the attempt in folder ``out_dir``,
    or -- when the attempt announced no folder (legacy) -- for turn ``n``.

    Read from disk rather than from the SSE payload: a failed or aborted turn
    has no sw.done, but the replay still recorded what it tried -- and "it
    tried and gave up" is a different fact from "it never ran", which is the
    whole distinction this project spent 2026-11-17 learning.

    2026-11-25: attempts write their OWN folder (turn<N>_<stamp>/), and the
    SSE sw.build.start event announces which.  So the honest read is the
    announced folder; ``n`` remains only the legacy fallback.
    """
    if out_dir:
        path = Path(str(out_dir)) / SWRB.EVIDENCE_NAME
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:                    # noqa: BLE001
                return {}
        return {}
    path = SWRB.plan_out_dir(sid, n) / SWRB.EVIDENCE_NAME
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:                    # noqa: BLE001
        return {}


def observe(t, evidence):
    """Flatten one turn into the dict batch_assert.judge() reads."""
    done = t.get("done") or {}
    card = t.get("card") or {}
    m = (evidence.get("measured") or done.get("measured") or {})
    steps = card.get("steps") or []
    fail = (t.get("fail") or {}).get("reason") or t.get("reason")
    status = done.get("status")
    if not status and fail:
        status = "failed"
    return {
        "measured": {"volume_mm3": m.get("volume_mm3"),
                     "bodies": m.get("bodies"),
                     "bbox_mm": m.get("bbox_mm")},
        "exec": BA.exec_kind(evidence),
        "status": status,
        "intent": t.get("intent"),
        "n_steps": len(steps) or (evidence.get("script") or {}).get("n_steps"),
        "n_changed": sum(1 for s in steps if s.get("changed")),
        "fail": fail,
        "timing": done.get("timing") or {},
    }


async def run_case(driver, client, case, args):
    """One case: a fresh session, its turns in order, hygiene, a result row."""
    t0 = time.time()
    row = {"case": case["id"], "family": case.get("family"),
           "why": case.get("why"), "ref": case.get("ref"),
           "turns": [], "checks": [], "ok": True, "status": "pass",
           "mode": "assert", "started": time.strftime("%Y-%m-%dT%H:%M:%S")}
    r = await client.post("/api/sw/session",
                          json={"title": "batch %s" % case["id"]})
    if r.status_code != 201:
        row.update({"status": "env_error", "ok": False,
                    "reason": "create session: HTTP %d %s"
                              % (r.status_code, r.text[:160])})
        row["wall_s"] = round(time.time() - t0, 1)
        return row
    sid = r.json()["id"]
    row["session"] = sid
    # The evidence directory is NOT the turn index: sw_rebuild writes to
    # turn<N>/ with N = session["turn"] + 1, and that counter only advances on a
    # RECORDED turn.  A failed turn reuses the same N, so using the loop index
    # made every later read in a failing chain look in the wrong folder and
    # report "exec: unknown" for turns that really did run incrementally
    # (found by the 2026-11-18 three-pass baseline).
    attempt_dir = 1

    for i, turn in enumerate(case.get("turns") or [], 1):
        sentence = str(turn.get("sentence") or "")
        if not sentence:
            row["checks"].append({"name": "schema", "ok": False, "turn": i,
                                  "detail": "turn %d has no sentence" % i})
            row["ok"] = False
            continue
        timeout = float(turn.get("timeout_s") or args.timeout)
        t = await driver.turn(sid, sentence, timeout=timeout)
        # 2026-11-25: each attempt writes its OWN folder and announces it on
        # sw.build.start, so the announced out_dir is now the primary address.
        # The session-counter bookkeeping (attempt_dir) and the stale check
        # below survive as the SECOND line of defence: the announced folder
        # must agree with the file's own turn field, and the legacy read (no
        # announcement -- pre-stamp code, or a turn that died before
        # sw.build.start) still goes through plan_out_dir as before.
        ev = turn_evidence(sid, attempt_dir, t.get("out_dir"))
        # A folder can hold a PREVIOUS turn's evidence (the counter only
        # advances on a recorded turn), and `observe` falls back to that file's
        # `measured` block -- so a turn that never measured anything could be
        # judged on its predecessor's numbers.  Measured 2026-11-24: 15 turns of
        # one run read another turn's file, and C410 T3 recorded its
        # predecessor's volume verbatim.
        #
        # Refusing it moves NO verdict on that run (runs/_stale_blast.py: 15
        # turns, 0 moves), because a turn with no evidence has no `sw.done`
        # either and already fails on status.  So the honest read is taken: the
        # file is used only when it belongs to THIS turn.  With per-attempt
        # folders the announced folder carries its own stamp, so the check is
        # now "does this file even belong to the announced folder" -- the turn
        # field still guards the legacy (unannounced) path.
        stale = (ev.get("turn") is not None
                 and int(ev.get("turn") or 0) != attempt_dir)
        obs = observe(t, {} if stale else ev)
        if stale:
            rec_note = {"stale_evidence_refused": True,
                        "stale_evidence_turn": ev.get("turn")}
        else:
            rec_note = {}
        if args.dry:
            # --dry declines every card on purpose, so there is no measurement
            # to judge.  Recording it as FAIL would train a person to ignore
            # red; the plan itself is what this mode is for.
            judged = {"ok": True, "mode": "record", "checks": []}
            obs["status"] = "dry"
            row["mode"] = "record"
        else:
            judged = BA.judge(turn, obs)
        if t.get("timed_out"):
            judged = {"ok": False, "mode": "assert",
                      "checks": [{"name": "timeout", "ok": False,
                                  "detail": t.get("reason") or "timed out"}]}
        rec = {"n": i,
               # 2026-11-25: the REAL folder name this record was judged on --
               # the attempt's own stamped folder when the attempt announced
               # one, the session-counter name on the legacy path.  Readers
               # (_evidence_pointer.py and friends) join it under
               # sessions/<sid>/, so the stored value must be the BASE name
               # (turn3_20261125_091500_xxxxx), not the absolute out_dir.
               "evidence_dir": (Path(ev.get("out_dir") or t.get("out_dir")
                                     or "").name
                                or "turn%d" % attempt_dir),
               "sentence": sentence, "exec": obs["exec"],
               "volume_mm3": obs["measured"].get("volume_mm3"),
               "bodies": obs["measured"].get("bodies"),
               "bbox_mm": obs["measured"].get("bbox_mm"),
               "intent": obs["intent"], "status": obs["status"],
               "n_steps": obs["n_steps"], "n_changed": obs["n_changed"],
               # WHOSE evidence this record was judged on (2026-11-24).  The
               # folder is derived from the SESSION counter, which only advances
               # on a recorded turn -- so a failed case turn and the next one
               # share `turn<N>`, and N legitimately lags the case turn index.
               # Comparing `evidence_turn` with the case turn (i) therefore
               # flags normal lag as a defect; the honest comparison is with the
               # FOLDER number, which is what the reader cares about: "did this
               # record read a file produced by some other attempt?".
               "evidence_dir_turn": attempt_dir,
               "evidence_turn": ev.get("turn"),
               "evidence_match": (ev.get("turn") is None
                                  or int(ev.get("turn") or 0) == attempt_dir),
               "evidence_out_dir": ev.get("out_dir"),
               "timing": {k: obs["timing"].get(k) for k in
                          ("t_plan_s", "t_replay_s", "exec",
                           "incr_fallback", "incr_skip")},
               "checks": judged["checks"]}
        rec.update(rec_note)
        if t.get("timed_out"):
            rec["timed_out"] = True
        row["turns"].append(rec)
        for ch in judged["checks"]:
            if not ch["ok"]:
                row["checks"].append(dict(ch, turn=i))
        if not judged["ok"]:
            row["ok"] = False
        if judged.get("mode") == "record":
            row["mode"] = "record"
        # A failed turn does not abort the case: the report must say WHICH turn
        # broke, and the planner is free to re-plan against the current table.
        # a RECORDED turn advances the session's counter; a failed one does not
        if str(obs.get("status") or "") in ("built", "imported"):
            attempt_dir += 1
        if obs["fail"] and not row.get("fail"):
            row["fail"] = {"turn": i,
                           "where": (t.get("fail") or {}).get("where"),
                           "reason": obs["fail"]}

    # ---- hygiene: close the documents this case left open ----------------
    if driver.session is not None:
        try:
            closed = await HY.close_all(driver.session)
            row["hygiene"] = {"ok": closed["ok"],
                              "open_after": len(closed.get("titles") or []),
                              "leaked": closed.get("leaked") or [],
                              "history": closed.get("history")}
        except Exception as exc:         # noqa: BLE001
            row["hygiene"] = {"ok": False, "error": exc_text(exc, 120)}
    row["wall_s"] = round(time.time() - t0, 1)
    if args.dry:
        row["status"] = "dry"
    elif not row["ok"] and row["status"] == "pass":
        row["status"] = "fail"
    # An unreachable gateway says nothing about the case.  The station's own
    # wording is the signal: measured 2026-11-18 (run 20261118_141506) where two
    # cases were counted as "stable-fail" purely because the LLM was down.
    #
    # The pre-turn probe's wording was missing from this list, so run
    # 20261124_093620 filed four gateway timeouts as ordinary case failures --
    # 1/6 passed, and three of the four "failures" were the network.  Both of
    # the probe's phrases belong here; "slow" deliberately does not, because a
    # slow probe no longer stops the turn.
    blob = " ".join([str(row.get("reason") or "")]
                    + [str(c.get("detail") or "") for c in row["checks"]]
                    + [str(t.get("reason") or "") for t in row["turns"]])
    for needle in ENV_NEEDLES:
        if needle in blob:
            row["status"] = "env_error"
            row["env_reason"] = needle
            break
    return row


def write_row(out_dir, row):
    """Append-only jsonl (the truth) + a per-case file (easy to read)."""
    with open(out_dir / "cases.jsonl", "a", encoding="utf-8",
              newline="\n") as fh:
        fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        fh.flush()
        try:
            os.fsync(fh.fileno())
        except OSError:
            pass
    per = out_dir / ("case_%s.json" % row["case"])
    tmp = per.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(row, ensure_ascii=False, indent=1, default=str),
                   encoding="utf-8")
    os.replace(str(tmp), str(per))


def read_rows(out_dir):
    """Finished rows, last attempt per case wins; a torn line is dropped."""
    path = out_dir / "cases.jsonl"
    if not path.is_file():
        return {}
    latest = {}
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue                     # torn last line after a kill
        if row.get("case"):
            latest[row["case"]] = row
    return latest


async def main_async(args):
    cases = T.load_cases(only=args.only_set, family=args.family,
                         limit=args.limit)
    if not cases:
        print("no case matched the filter")
        return 3
    if args.list:
        T.list_cases(cases)
        return 0

    run_id = args.resume or time.strftime("%Y%m%d_%H%M%S")
    out_dir = OUT_ROOT / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    done = read_rows(out_dir)
    if done:
        print("resuming %s: %d case(s) already on file" % (run_id, len(done)))

    cfg = A.load_config()
    meta = {"sw_exec": str(cfg.get("sw_exec") or "incr"),
            "model": str(cfg.get("model") or "")}
    sessions = out_dir / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)
    # Session isolation: the whole run lives in one folder to inspect or delete.
    os.environ["CAE_AGENT_SW_SESSIONS"] = str(sessions)

    manager = R.RunManager(run_root=out_dir, enable_capture=False)
    app = S.create_app(manager, trusted_local=True)
    port = S.pick_port(0)
    base = "http://127.0.0.1:%d" % port
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning",
                                           access_log=False))
    serve = asyncio.create_task(server.serve())
    print("batch %s | sw_exec=%s | %d case(s) | server %s"
          % (run_id, meta["sw_exec"], len(cases), base), flush=True)
    print("sessions: %s" % sessions, flush=True)

    restarts = []
    rc = 2
    try:
        async with httpx.AsyncClient(
                base_url=base, timeout=httpx.Timeout(30.0, read=None),
                trust_env=False) as client:
            if not await E.wait_ready(server, client):
                print("the in-process server never came up")
                return 2
            driver = BatchDriver(client, dry=args.dry, timeout=args.timeout,
                                 manager=manager,
                                 busy_timeout=args.busy_timeout)
            async with A.open_mcp_session(cfg, kind="cad") as mcp:
                await CAD._call(mcp, "connect_solidworks", {}, timeout=300)
                driver.session = mcp
                for i, case in enumerate(cases, 1):
                    cid = case["id"]
                    prev = done.get(cid)
                    if prev and not args.retry_failed:
                        print("[%d/%d] %-6s SKIP (on file: %s)"
                              % (i, len(cases), cid, prev.get("status")),
                              flush=True)
                        continue
                    print("[%d/%d] %-6s %-12s %d turn(s)"
                          % (i, len(cases), cid, case.get("family"),
                             len(case.get("turns") or [])), flush=True)
                    try:
                        row = await run_case(driver, client, case, args)
                    except Exception as exc:     # noqa: BLE001
                        traceback.print_exc()
                        row = {"case": cid, "family": case.get("family"),
                               "ok": False, "status": "env_error",
                               "reason": exc_text(exc),
                               "turns": [], "checks": [],
                               "wall_s": None}
                    write_row(out_dir, row)
                    done[cid] = row
                    hy = row.get("hygiene") or {}
                    print("        %-4s %s  文档干=%s 泄露=%s  %.1fs"
                          % ("PASS" if row.get("ok") else "FAIL",
                             " ".join("T%s:%s" % (t["n"],
                                                  (t["exec"] or {}).get("kind"))
                                      for t in (row.get("turns") or [])),
                             hy.get("open_after"), len(hy.get("leaked") or []),
                             row.get("wall_s") or 0), flush=True)
                    for ch in (row.get("checks") or [])[:4]:
                        print("        ! 轮%s %s: %s"
                              % (ch.get("turn"), ch.get("name"),
                                 str(ch.get("detail"))[:150]), flush=True)
                    if args.restart_every and i % args.restart_every == 0 \
                            and i < len(cases):
                        # Housekeeping, not a test: a failing restart is
                        # reported and the run continues on the old process.
                        try:
                            rs = await HY.restart(mcp)
                        except Exception as exc:      # noqa: BLE001
                            rs = {"ok": False, "why": exc_text(exc, 120)}
                        restarts.append({"after_case": i,
                                         "at": time.strftime("%H:%M:%S"), **rs})
                        print("        restart after %d cases: %s"
                              % (i, rs.get("why")), flush=True)
                    if i % max(1, args.report_every) == 0:
                        RP.build_report(cases, done, out_dir, meta)
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serve, timeout=20.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            serve.cancel()
        RP.build_report(cases, done, out_dir, meta,
                        extra={"restarts": restarts})
        if restarts:
            ok = sum(1 for r in restarts if r.get("ok"))
            print("SolidWorks restarted %d time(s), %d succeeded"
                  % (len(restarts), ok))
        bad = [r for r in done.values() if not r.get("ok")]
        # ENV separated on the console too (2026-12-07).  The old single line
        # said "65/102 cases pass" for run 20261207_093053, in which 12 of the
        # 37 non-passes were gateway deaths; against 20261125_102150 that read
        # as a 3-case regression and it took a second script to disprove.  Both
        # numbers now print on the line a person actually looks at.
        env = [r for r in bad if r.get("status") == "env_error"]
        judged = len(done) - len(env)
        pct = (100.0 * (len(done) - len(bad)) / judged) if judged else 0.0
        print("\n%d/%d cases pass.  %d/%d of cases that got a verdict (%.1f%%)"
              "  |  env_error %d  |  report: %s"
              % (len(done) - len(bad), len(cases),
                 len(done) - len(bad), judged, pct, len(env),
                 out_dir / "REPORT.md"))
        for r in bad:
            print("  FAIL %-6s %-10s %s"
                  % (r.get("case"), r.get("status") or "",
                     (r.get("checks") or [{}])[0].get("detail")
                     if r.get("checks") else r.get("reason")))
        rc = 0 if not bad else 1
    return rc


def main(argv=None):
    p = argparse.ArgumentParser(description="batch case runner (real HTTP path)")
    p.add_argument("--list", action="store_true",
                   help="print the table, run nothing")
    p.add_argument("--dry", action="store_true",
                   help="plan only: every card is declined")
    p.add_argument("--family", default=None)
    p.add_argument("--only", default=None, help="comma list of case ids")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--resume", default=None, help="run id to continue")
    p.add_argument("--retry-failed", action="store_true")
    p.add_argument("--timeout", type=float, default=240.0,
                   help="per-TURN timeout (default 240 s)")
    p.add_argument("--busy-timeout", type=float, default=180.0)
    p.add_argument("--report-every", type=int, default=5)
    p.add_argument("--restart-every", type=int, default=12,
                   help="restart SolidWorks every N cases (0 = never).  "
                        "Measured 2026-11-18: after 69 turns one process had "
                        "4965 s CPU / 2.07 GB / 37k handles and Windows raised "
                        "a Resource Monitor warning; quitting and reconnecting "
                        "costs 4.9 s.")
    a = p.parse_args(argv)
    a.only_set = set(x.strip() for x in (a.only or "").split(",") if x.strip())
    return asyncio.run(main_async(a))


if __name__ == "__main__":
    sys.exit(main())
