#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Minimal CAE agent (phase 3) -- "can chat, can call tools".

Loop (roadmap phase 3):
    list MCP tools  ->  ask the LLM  ->  execute the tool call it asks for
    ->  feed the result back  ->  repeat until the model stops calling tools.

One fixed task for now: linear-static analysis of a 1 m steel cube
(see system_prompt.md).  No multi-agent, no LangGraph -- this is the seed of
the orchestration + execution layers.

Run (venv path contains full-width parentheses, keep the quotes):
    "D:/.../MCP/Abaqus（2020）/.venv/Scripts/python.exe" agent/cae_agent.py "算个 1m 立方体静力"

Engines (phase 5, knife 1): ``--engine loop`` (default, phase-3/4 behaviour) or
``--engine workflow`` (N1..N12 station machine; CLI needs ``--auto-approve``
until the web confirmation cards land in knife 2).

Self-check flags:  --list-tools   --ping-only   --max-steps N
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import assess as ASM
import capabilities as CAP
import cad_stage as CAD
import context_view as CV
import facts as FACTS
import guardrails as G
import harness as H
import llm_meter as MTR
import recipes as RCP
import run_qa as RQA
import task_spec as TS
import workflow as WF
from events import ConsoleSink, EventBus, clip, describe_exception
from harness import build_tool_content, response_payload  # noqa: F401  (moved; re-exported)
from trace import Tracer, fmt_line

HERE = Path(__file__).resolve().parent
#: The two MCP servers live OUTSIDE this repo (they are other people's projects:
#: github.com/Cai-aa/CAE-Agent-Hub and github.com/alisamsam/solidworks-mcp), so
#: their location cannot be a constant in a file a stranger checks out.  Until
#: 2026-12-08 these were absolute paths to one developer's Desktop, which made
#: a fresh clone fail with a FileNotFoundError naming nobody's machine.  Now the
#: search is: environment variable -> conventional Desktop location -> empty,
#: and `load_config` reports what to do instead of dying silently.
def _first_dir(env_name, *candidates):
    """Resolve a directory: env var first, then the first candidate that exists."""
    from_env = os.environ.get(env_name)
    if from_env:
        return Path(from_env).expanduser()
    for cand in candidates:
        if cand and Path(cand).is_dir():
            return Path(cand)
    return Path(candidates[0]).expanduser() if candidates and candidates[0] else Path("")


_DESKTOP = Path(os.environ.get("USERPROFILE") or Path.home()) / "Desktop"
REPO = _first_dir(
    "CAE_AGENT_ABAQUS_REPO",
    _DESKTOP / "CAE-Agent-Hub-main" / "CAE-Agent-Hub-main",
    _DESKTOP / "CAE-Agent-Hub-main",
    _DESKTOP / "CAE-Agent-Hub",
)
#: SolidWorks MCP (knife 14).  A separate server and a separate venv on purpose:
#: it drives SolidWorks, knows nothing about Abaqus, and must not be able to
#: reach the kernel socket.
SW_REPO = _first_dir(
    "CAE_AGENT_SW_REPO",
    _DESKTOP / "Solidworks-MCP-main" / "Solidworks-MCP-main",
    _DESKTOP / "Solidworks-MCP-main",
    _DESKTOP / "solidworks-mcp",
)
#: The Abaqus MCP directory under REPO has full-width parentheses in its name
#: ("Abaqus（2020）"), which is why every launcher resolves it with a wildcard
#: rather than a literal path.  Do the same here so a machine with a differently
#: versioned folder (Abaqus(2020), Abaqus(2021), ...) still works.
def _abaqus_mcp_dir(repo):
    """The MCP/Abaqus* directory under ``repo``, or the conventional name."""
    import glob as _glob
    hits = sorted(_glob.glob(str(Path(repo) / "MCP" / "Abaqus*")))
    dirs = [h for h in hits if Path(h).is_dir()]
    if dirs:
        return Path(dirs[-1])
    return Path(repo) / "MCP" / "Abaqus（2020）"


_ABAQUS_MCP = _abaqus_mcp_dir(REPO)
DEFAULTS = {
    #: An OpenAI-compatible endpoint.  A fresh clone has no key and no endpoint;
    #: the page's 模型设置 writes agent/model_settings.json, and CAE_AGENT_LLM_*
    #: overrides this.  An empty value is deliberate: it fails with a sentence
    #: about configuration rather than a 401 from somebody else's gateway.
    "base_url": "",
    #: Empty for the same reason as base_url: a model name is a property of
    #: the endpoint the person configured, not of this repository.
    "model": "",
    "max_steps": 40,
    "engine": "loop",
    #: Relative to this repo on purpose: runs/ is where every artefact goes, and
    #: a clone should not need to know the author's drive letter.
    "run_dir": str(HERE.parent / "runs" / "2026-10-21_phase3_agent"),
    "server_python": str(_ABAQUS_MCP / ".venv" / "Scripts" / "python.exe"),
    "server_py": str(_ABAQUS_MCP / "mcp_server.py"),
    "cad_server_python": str(SW_REPO / ".venv" / "Scripts" / "python.exe"),
    "cad_server_py": str(SW_REPO / "solidworks_mcp_server.py"),
    #: CAD pre-stage is OFF unless asked for: the phase-3/4/5 recipes script the
    #: geometry inside Abaqus, and turning SolidWorks on by default would change
    #: every existing run (and its baselines) without anyone requesting it.
    "cad": False,
    #: The SOLVE stage (SolidWorks -> STEP -> Abaqus -> C3D4).  OFF, and the
    #: environment default in load_config is OFF too -- unlike `cad`, where the
    #: two disagree (DEFAULTS false, CAE_AGENT_CAD "1").  See the note there.
    "solve": False,
}
DEFAULT_TASK = "算个 1m 立方体静力"


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------
def load_dotenv_local(path: Path) -> None:
    """Optional local key file (plain KEY=VALUE lines); never overwrite env."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def load_config(run_dir=None, prompt_vars=None) -> dict:
    """Config from config.local.json / env / .env.local.  ``run_dir`` overrides
    the default; the system prompt substitutes ``{{RUN_DIR}}`` plus any extra
    ``prompt_vars``.  Called with no arguments the result (incl. prompt text)
    is identical to the phase-3 behaviour.

    Sources, lowest priority first: ``DEFAULTS`` -> ``config.local.json`` (what
    ``configure.py`` writes) -> ``agent/.env.local`` -> the real environment ->
    the page's 模型设置.  ``config_file.apply`` only uses ``setdefault``, so a
    real environment variable still beats the file.
    """
    load_dotenv_local(HERE / ".env.local")
    try:
        import config_file as CFILE
        CFILE.apply()
    except Exception:      # noqa: BLE001 -- a broken file must not stop a build
        pass
    cfg = dict(DEFAULTS)
    cfg["base_url"] = os.environ.get("CAE_AGENT_LLM_BASE_URL", DEFAULTS["base_url"])
    cfg["model"] = os.environ.get("CAE_AGENT_LLM_MODEL", DEFAULTS["model"])
    cfg["api_key"] = os.environ.get("CAE_AGENT_LLM_API_KEY", "")
    # The web page's 模型设置 writes agent/model_settings.json (2026-11-23).
    # It wins over the environment on purpose: the file only exists because a
    # person chose an endpoint in the page, while .env.local is the machine's
    # standing default.  A missing or malformed file is {} and changes nothing.
    try:
        import model_settings as MSET
        _saved = MSET.load()
    except Exception:
        _saved = {}
    if _saved.get("base_url"):
        cfg["base_url"] = _saved["base_url"]
    if _saved.get("model"):
        cfg["model"] = _saved["model"]
    if _saved.get("api_key"):
        cfg["api_key"] = _saved["api_key"]
    if run_dir is not None:
        cfg["run_dir"] = Path(run_dir)
    else:
        cfg["run_dir"] = Path(os.environ.get("CAE_AGENT_RUN_DIR", DEFAULTS["run_dir"]))
    # Absolute from here on (knife 15).  Every path derived from this one leaves
    # the process: SolidWorks resolves a path against ITS working directory and
    # Abaqus against the solve directory, neither of which is this one.  A
    # relative run dir was measured on 2026-11-06 doing exactly that -- the CAD
    # geometry gate passed, then SaveAs3 returned 1 for the .SLDPRT and the
    # .step, one integer for a dozen possible causes and no file on disk.
    cfg["run_dir"] = Path(cfg["run_dir"]).resolve()
    cfg["max_steps"] = int(os.environ.get("CAE_AGENT_MAX_STEPS", DEFAULTS["max_steps"]))
    cfg["engine"] = str(os.environ.get("CAE_AGENT_ENGINE", DEFAULTS["engine"])).strip().lower()
    cfg["server_python"] = os.environ.get("CAE_AGENT_MCP_SERVER_PYTHON", DEFAULTS["server_python"])
    cfg["server_py"] = os.environ.get("CAE_AGENT_MCP_SERVER_PY", DEFAULTS["server_py"])
    cfg["cad_server_python"] = os.environ.get("CAE_AGENT_SW_MCP_PYTHON",
                                              DEFAULTS["cad_server_python"])
    cfg["cad_server_py"] = os.environ.get("CAE_AGENT_SW_MCP_PY", DEFAULTS["cad_server_py"])
    # Which main trunk the SolidWorks planner speaks (2026-11-11).
    #   "script"     -- the model writes SolidWorks operations directly: MCP
    #                   tool calls for the base geometry, raw COM where the
    #                   tools stop (knowledge/script_manual.md).  DEFAULT: the
    #                   primitives vocabulary cannot express revolve / mirror /
    #                   pattern / cut at all.
    #   "primitives" -- the old closed vocabulary (ring/disc/rect/polygon/
    #                   plane -> cad_features.emit).  Kept whole and working;
    #                   one env var switches back, nothing was deleted.
    cfg["sw_plan_mode"] = str(os.environ.get("CAE_AGENT_SW_PLAN", "script")
                              ).strip().lower() or "script"
    # Which EXECUTOR builds the tree (2026-11-16 night).
    #   "incr"   -- agent/sw_incr.py: apply only this turn's delta to the
    #               document the previous turn left behind, and fall back to
    #               the full replay whenever the delta cannot be trusted
    #               (unsupported change shape, COM error, gate miss).
    #               Measured on this machine: runs/probe_incr/PROBE.md.
    #   "replay" -- agent/sw_rebuild.replay, the pre-2026-11-16 behaviour:
    #               mint a fresh part and replay the whole table every turn.
    #               Kept whole and working, one env var switches back.
    # DEFAULT is "incr" per the user's call (尽量都用增量, 不行再保底).  The
    # fallback is not a degraded mode: a turn that takes it ends with exactly
    # the numbers the replay path has always produced.
    cfg["sw_exec"] = str(os.environ.get("CAE_AGENT_SW_EXEC", "incr")
                         ).strip().lower() or "incr"
    if cfg["sw_exec"] not in ("incr", "replay"):
        cfg["sw_exec"] = "incr"
    # The reasoning-channel switch (see LLM_NO_THINKING): on the cfg so a run,
    # a probe or the web server all read the same decision, and a single
    # `cfg["no_thinking"] = False` flips one call back for an A/B.
    cfg["no_thinking"] = LLM_NO_THINKING
    # Knife 18: modelling is ON by default.  A stage that runs only when a flag
    # is set is not a stage -- it is the reason three families used to have three
    # different chains.  `CAE_AGENT_CAD=0` / `--no-cad` switches the BACKEND off,
    # and the four modelling stations then record "skipped, no backend" instead
    # of quietly not existing; that is a difference a reader can see.
    cfg["cad"] = str(os.environ.get("CAE_AGENT_CAD", "1")).strip().lower() in (
        "1", "true", "yes", "on")
    # The SOLVE stage (2026-11-25 night): SolidWorks -> STEP -> Abaqus -> C3D4.
    # The exact OPPOSITE default from `cad`, on purpose.  `cad` is the modelling
    # backend inside a CAE run and it ships ON; `solve` is a whole extra stage
    # bolted onto the SolidWorks loop, and the user's requirement is that with
    # the switch OFF this repo is byte-for-byte today's SolidWorks product.  So
    # OFF is the default, and `agent/solve_stage.py` is imported lazily -- a
    # checkout without that file still runs, it just never solves.
    cfg["solve"] = str(os.environ.get("CAE_AGENT_SOLVE", "0")).strip().lower() in (
        "1", "true", "yes", "on")
    vars_ = {"RUN_DIR": cfg["run_dir"].as_posix()}
    vars_.update(prompt_vars or {})
    text = (HERE / "system_prompt.md").read_text(encoding="utf-8")
    for key, value in vars_.items():
        text = text.replace("{{%s}}" % key, value)
    cfg["prompt"] = text
    return cfg


# --------------------------------------------------------------------------
# MCP plumbing
# --------------------------------------------------------------------------
def mcp_tools_to_openai_schema(tools) -> list:
    """MCP Tool objects -> OpenAI function-calling schema."""
    out = []
    for tool in tools:
        out.append({
            "type": "function",
            "function": {
                "name": tool.name,
                "description": (tool.description or "")[:1000],
                "parameters": tool.inputSchema or {"type": "object", "properties": {}},
            },
        })
    return out


# --------------------------------------------------------------------------
# LLM call (OpenAI-compatible, httpx only)
# --------------------------------------------------------------------------
#: How long ONE request may take.  Measured 2026-11-11 (runs/_llm_latency.py,
#: same endpoint and model): a 41-char prompt answers in 0.2 s and a
#: 30,000-char prompt in 0.6 s, but the script planner's REAL prompt for a
#: complex sentence (52,881 chars, 2,697 chars of answer) took 240.2 s.  The
#: old fixed 120 s therefore guaranteed a timeout on exactly the sentences
#: that need planning most: case 5 turn 2 died with "endpoint unreachable
#: after 3 attempts" -- 3 x 120 s of timeouts, endpoint perfectly healthy.
#: The endpoint was never down; the budget was too small.  Both the budget and
#: the attempt count are env-overridable so a slower/faster gateway needs no
#: code change.
LLM_TIMEOUT_S = float(os.environ.get("CAE_AGENT_LLM_TIMEOUT", "300") or 300.0)
LLM_ATTEMPTS = max(1, int(os.environ.get("CAE_AGENT_LLM_ATTEMPTS", "3") or 3))
#: Reasoning channel of the gateway (2026-11-12).  The endpoint answers with
#: ``reasoning_content`` filled and ``content`` empty, and it spends EVERY
#: completion token there on the harder sentences -- measured, same prompt,
#: max_tokens=2000 (``runs/reasoning_cost.log``):
#:
#:     cube   3.6 s  reply 487  reasoning  305  finish=stop
#:     plate  3.0 s  reply 462  reasoning  199  finish=stop
#:     A-arm 31.2 s  reply   0  reasoning 2962  finish=length   <- never answers
#:
#: Five spellings of "stop thinking" were sent to the gateway
#: (``runs/arm1_thinking.log``); four are silently ignored -- `reasoning_effort`,
#: `thinking:{type:disabled}`, `reasoning:off`, and a bare `thinking disabled`
#: all still return reasoning-only text.  ONE works: a chat-template kwarg,
#: `chat_template_kwargs: {"enable_thinking": false}` -> 647 chars of content in
#: 4.8 s with zero reasoning.  It is accepted WITH a tools schema as well
#: (``runs/thinking_off_turns.log``: HTTP 200, tool_calls present), so the
#: Abaqus loop engine is unaffected.
#:
#: Which is why this is ON (thinking disabled) by default: with it off the
#: A-arm sentence that had timed out at 150/240/300/400/500 s answers in 5-13 s
#: through the shipping station, and the ordinary sentences stay valid
#: (``runs/thinking_off_matrix.log``: cube 3.0 s, plate 4.5 s, tube 16.2 s,
#: arm 6.0 s, all gate=point; "在顶板上打一个孔" is clarify in BOTH modes).
#: `CAE_AGENT_LLM_THINKING=on` puts the gateway back to its default.
#:
#: The cost is visible and stated: the UI's thinking panel has nothing to show,
#: because the gateway now returns no reasoning text.
LLM_THINKING = str(os.environ.get("CAE_AGENT_LLM_THINKING", "off") or "off").strip().lower()
LLM_NO_THINKING = LLM_THINKING not in ("on", "1", "true", "yes")
#: Completion budget for a THINKING turn (2026-11-16).  Measured: without it
#: the gateway's default cap is eaten by reasoning_content on the hard
#: sentences (finish_reason="length", zero content, five timeouts); with
#: max_tokens=8000 the same A-arm sentence produced 2 555 chars in 90.7 s
#: (runs/thinking_gears.log).  8000 is the smallest budget proven to work --
#: 20000 and 40000 did not answer inside 420 s, so a larger cap buys nothing
#: and only lengthens a doomed call.
LLM_THINKING_MAX_TOKENS = int(os.environ.get("CAE_AGENT_LLM_THINK_MAX", "8000")
                              or 8000)


async def llm_reachable(cfg: dict, timeout_s: float = 8.0,
                        attempts: int = 2) -> dict:
    """Is the configured endpoint reachable AT ALL, right now?  -> verdict dict.

    Cheap and deliberate: this sends a 1-token request and reports what came
    back, so a dead gateway costs a few seconds instead of the full retry
    ladder.  Measured 2026-11-23: an unreachable gateway makes one planning
    call sit for 3 x 300 s = 15 MINUTES before the page says anything, which
    reads as "the agent is thinking" rather than "the network is down".

    **A read timeout is NOT a dead gateway** (measured 2026-11-24, run
    20261124_093620).  The socket was accepted and the answer was slow, so the
    probe is told "slow", never "network": standing a whole batch down because
    the gateway was busy turns block C's own safety net into the outage.  Same
    evening, five probes in a row answered in 0.1 s while four batch cases were
    stopped by an 8 s read timeout -- the gateway queues behind a long call.

    Only a CONNECT failure (refused / no route / DNS) means the endpoint is
    unusable, and that is what "network" is reserved for.

    Returns {"ok": bool, "kind": str, "detail": str, "model": str,
             "base_url": str, "elapsed_s": float}.  Kind is one of
    ok / slow / network / auth / url / http.  Never raises: a probe that can
    fail a turn is worse than no probe.
    """
    t0 = time.time()
    out = {"ok": False, "detail": "", "kind": "", "model": cfg.get("model") or "",
           "base_url": cfg.get("base_url") or "", "elapsed_s": 0.0}
    url = str(cfg.get("base_url") or "").rstrip("/") + "/chat/completions"
    headers = {"Authorization": "Bearer " + str(cfg.get("api_key") or ""),
               "Content-Type": "application/json"}
    body = {"model": cfg.get("model"), "messages": [
        {"role": "user", "content": "ping"}], "max_tokens": 1,
        "chat_template_kwargs": {"enable_thinking": False}}
    last = None
    for attempt in range(max(1, int(attempts))):
        try:
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                resp = await client.post(url, headers=headers, json=body)
        except Exception as exc:
            last = exc
            # httpx's read-side failures: the connection was made, the answer
            # was late.  Retry once, then report "slow" -- never "network".
            slow = isinstance(exc, (httpx.TimeoutException, httpx.ReadError))
            if slow and attempt + 1 < max(1, int(attempts)):
                continue
            out["kind"] = "slow" if slow else "network"
            if slow:
                out["detail"] = ("接口连上了但 %.0f 秒内没回话（%s）。"
                                 "网关可能只是忙；这一句仍然会照常尝试。"
                                 % (timeout_s, describe_exception(exc, 80)))
            else:
                out["detail"] = ("连不上接口 %s：%s。检查网络/网关，"
                                 "或到 ⚙ 模型设置里换一个。"
                                 % (url, describe_exception(exc, 120)))
            out["elapsed_s"] = round(time.time() - t0, 2)
            return out
        if resp.status_code in (401, 403):
            out["kind"] = "auth"
            out["detail"] = ("接口拒绝了这把 API Key（HTTP %d）。"
                             "在 ⚙ 模型设置里重新填一把。" % resp.status_code)
            out["elapsed_s"] = round(time.time() - t0, 2)
            return out
        if resp.status_code == 404:
            out["kind"] = "url"
            out["detail"] = ("接口地址不对（HTTP 404）：%s 下没有 /chat/completions。"
                             "检查 ⚙ 模型设置里的「接口地址」。" % url)
            out["elapsed_s"] = round(time.time() - t0, 2)
            return out
        if resp.status_code >= 400:
            # A 4xx/5xx to a 1-token ping does NOT prove the real call fails
            # (some gateways reject max_tokens=1).  Not a hard stop.
            out["kind"] = "http"
            out["detail"] = ("接口返回 HTTP %d：%s"
                             % (resp.status_code, resp.text[:200]))
            out["elapsed_s"] = round(time.time() - t0, 2)
            return out
        out["ok"] = True
        out["kind"] = "ok"
        out["detail"] = "接口可用（%.1f s）" % (time.time() - t0)
        out["elapsed_s"] = round(time.time() - t0, 2)
        return out
    out["elapsed_s"] = round(time.time() - t0, 2)
    if last is not None:
        out["kind"] = "network"
        out["detail"] = ("连不上接口 %s：%s"
                         % (url, describe_exception(last, 120)))
    return out


async def llm_chat(cfg: dict, messages: list, tools_schema: list) -> dict:
    url = cfg["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Authorization": "Bearer " + cfg["api_key"], "Content-Type": "application/json"}
    body = {"model": cfg["model"], "messages": messages, "temperature": 0}
    # thinking_high (2026-11-16, the web switch's ON gear).  Measured twice:
    #
    # * runs/thinking_gears.log + runs/thinking_repeat.log: the effort
    #   spellings (reasoning_effort low/high/max, reasoning.effort,
    #   thinking.budget_tokens) move the reasoning-token count by LESS than
    #   the same spelling moves itself between repeats (within-gear spread
    #   249 vs between-gear 204) -- the gear is NOISE on this gateway, so
    #   asking for "high" is theatre.
    # * The thing that actually blocked the hard sentences was the COMPLETION
    #   BUDGET: with no max_tokens in the body the gateway's default cap is
    #   spent entirely on reasoning_content and finish_reason comes back
    #   "length" with zero content.  Given max_tokens=8000 the SAME A-arm
    #   sentence that had timed out five times answered with 2 555 chars of
    #   content in 90.7 s (runs/thinking_gears.log part B).
    #
    # So ON = "let the model reason, and give it room to finish": the
    # reasoning channel is left at its default (no chat_template_kwargs) and
    # the body carries a reasoning-sized max_tokens.  OFF stays the measured
    # 5-13 s path (enable_thinking: false).
    if bool(cfg.get("no_thinking", LLM_NO_THINKING)):
        body["chat_template_kwargs"] = {"enable_thinking": False}
    elif bool(cfg.get("thinking_high")):
        body["max_tokens"] = int(cfg.get("thinking_max_tokens")
                                 or LLM_THINKING_MAX_TOKENS)
    # cfg["llm_timeout_s"] widens the per-call ceiling for that slower path
    # (the web runner sets 600 when thinking is on; 300 s is the fast path).
    timeout_s = float(cfg.get("llm_timeout_s") or LLM_TIMEOUT_S)
    # Knife 7: the only place that knows how big the request actually was.  The
    # web UI's context ring reads this number (characters, measured) -- never a
    # guess from a model name.
    MTR.note_request(len(json.dumps(messages, ensure_ascii=False, default=str)))
    if tools_schema:
        body["tools"] = tools_schema
        body["tool_choice"] = "auto"
    last = None
    for attempt in range(LLM_ATTEMPTS):
        try:
            # CONNECT and READ get separate budgets (2026-11-23 night).
            # Measured: the hard sentences legitimately need the full 300 s to
            # READ an answer, but that same 300 s was also the CONNECT budget,
            # so a blackholed gateway made each of the 3 attempts wait the whole
            # 300 s before giving up -- 15 minutes of a page that looks like it
            # is thinking.  With the connect budget on its own, a dead host
            # fails in seconds while a slow-but-healthy answer still gets the
            # full read budget.
            _tmo = httpx.Timeout(float(timeout_s),
                                 connect=min(20.0, float(timeout_s)))
            async with httpx.AsyncClient(timeout=_tmo) as client:
                resp = await client.post(url, headers=headers, json=body)
            if resp.status_code >= 500:
                raise RuntimeError("LLM HTTP %d: %s" % (resp.status_code, resp.text[:200]))
            resp.raise_for_status()
            data = resp.json()
            choice = data["choices"][0]
            raw = choice["message"]
            # Keep reasoning OUT of the dialogue (reasoners reject it back),
            # but return it so the UI can render the thinking process.
            reasoning = raw.get("reasoning_content") or raw.get("reasoning")
            clean = {k: raw.get(k) for k in ("role", "content", "tool_calls")}
            return {"message": clean, "finish_reason": choice.get("finish_reason"),
                    "usage": data.get("usage") or {}, "reasoning": reasoning}
        except httpx.HTTPStatusError as exc:
            raise RuntimeError("LLM HTTP error %s: %s" % (exc.response.status_code,
                                                          exc.response.text[:300]))
        except Exception as exc:  # network / 5xx / JSON -> retry with backoff
            last = exc
            if attempt < LLM_ATTEMPTS - 1:
                await asyncio.sleep(1.0 * (2 ** attempt))
    raise RuntimeError("LLM endpoint unreachable after %d attempts (%.0fs each): %s"
                       % (LLM_ATTEMPTS, LLM_TIMEOUT_S, last))


# --------------------------------------------------------------------------
# task spec (phase 4.5): resolve -> render the playbook prompt
# --------------------------------------------------------------------------
class SpecError(RuntimeError):
    """The task text / --spec could not be turned into a runnable spec."""


class SpecRefused(Exception):

    """The message is not a runnable task -- a NORMAL outcome, not a failure.

    ``kind`` is "unsupported" (a CAE request beyond this agent's one task),
    "chat" (not a modelling request at all: greeting, meta question, ...), or
    "invalid" (a modelling request whose numbers cannot be run as written --
    a negative diameter, say).  All three are rc 4: the user gets one sentence
    and nothing gets built, which is the point.
    ``reply`` is one short sentence to show the user.  Before the 2026-10-22
    fix every one of these came back as a red "internal error".
    """

    def __init__(self, kind, reply):
        Exception.__init__(self, reply)
        self.kind = kind
        self.reply = reply


#: Refusal / small-talk wording, generated from agent/capabilities.json so that
#: "what the agent can do" is said the same way here, in the routing prompt and
#: in the skill document.  Editing these sentences means editing the registry.
DEFAULT_REPLY = CAP.default_replies()


#: Token usage of the workflow engine's two LLM calls (spec extraction and the
#: annotation patch).  The loop engine counts its own usage inside the loop; the
#: workflow engine has no loop, so these two calls used to be discarded and
#: run.summary always reported 0 tokens.  A dict, not a scalar, because the
#: context view (knife 7) needs the per-purpose split.
USAGE = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}


def reset_usage():
    USAGE.update({"calls": 0, "prompt_tokens": 0, "completion_tokens": 0})
    MTR.reset()


def record_usage(usage):
    """Accumulate one LLM call's usage.  Never raises: metering must not break a run."""
    usage = usage or {}
    USAGE["calls"] += 1
    try:
        USAGE["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
        USAGE["completion_tokens"] += int(usage.get("completion_tokens") or 0)
    except (TypeError, ValueError):
        pass
    return usage


def workflow_only_refusal(spec, engine):
    """Reason string when the loop engine is asked for a workflow-only package.

    A package that sets workflow_only=true owns its recipe in the phase-5
    station bodies (scripted kernel chunks).  The loop engine would have to
    guess, so it refuses -- and the refusal happens before the MCP session, so
    it costs zero CAE side effects.  Returns None when the request is fine.
    """
    if str(engine or "loop").strip().lower() == "workflow":
        return None
    try:
        entry = WF.package_entry((spec or {}).get("task_type"))
    except Exception:               # policy unreadable -> let the normal path run
        return None
    if not entry.get("workflow_only"):
        return None
    return ("「%s」任务包只能由工作流引擎执行（node 脚本持有全部配方，loop 引擎没有对应"
            "playbook）。请用 --engine workflow 重试；若只想跑立方体压缩，去掉该任务类型即可。"
            % ((spec or {}).get("task_type"),))


def resolve_engine(spec, engine, resumed=False):
    """Decide which engine actually runs this spec.

    Returns ``{"engine", "switched", "refusal", "rc"}``:
      * ``engine``   -- the engine that will run (meaningful only when refusal is None)
      * ``switched`` -- True when "auto" moved the run to another engine
      * ``refusal``  -- human text to show instead of running (None = run it)
      * ``rc``       -- 4 out-of-scope / 3 usage error / None

    "auto" exists because the web UI has no engine picker: a request the loop
    engine would have to refuse can be served by the workflow engine, because
    the package already carries its scripted recipe.  So auto means "loop when
    loop is enough, otherwise workflow" -- and it must never change the cube's
    path (that is the phase-3/4 byte-for-byte baseline).

    The explicit engines keep their old meaning: ``loop`` still refuses a
    workflow-only package (rc 4) rather than silently switching, because a CLI
    user asked for loop on purpose.

    ``--resume`` needs the engine *before* the spec is known (it loads the
    checkpoint first), so auto is refused there instead of guessed -- and that
    is a usage error (rc 3), not an out-of-scope request.
    """
    eng = str(engine or "loop").strip().lower()
    auto = eng == "auto"

    def _run(chosen, switched=False):
        return {"engine": chosen, "switched": switched, "refusal": None, "rc": None}

    if auto and resumed:
        return {"engine": eng, "switched": False, "rc": 3,
                "refusal": "自动引擎无法续跑（--resume 要先知道引擎才能加载检查点）。"
                           "请显式指定 --engine workflow。"}
    if eng == "workflow":            # already the engine that owns every recipe
        return _run(eng)
    reason = workflow_only_refusal(spec, "loop")
    if reason is None:               # loop can serve it (cube, or any loop-capable package)
        return _run("loop" if auto else eng)
    if auto:                         # the whole point of auto: switch instead of refuse
        return _run("workflow", True)
    return {"engine": eng, "switched": False, "refusal": reason, "rc": 4}


EXTRACT_SYSTEM_PROMPT = """\
You route ONE Chinese/English message that a user sent to a CAE automation agent.

WHAT THE AGENT CAN ANSWER -- generated from agent/capabilities.json; these are the
task families that have BOTH a recipe and a criterion.  Never add a family here
that the registry does not list:
__FAMILIES__

WHAT GEOMETRY IT CAN BUILD -- generated from agent/recipes.json.  This is the
list of shapes that have a measured recipe, which is a different question from
"can this request be answered".  A shape that serves a family is wired end to
end (geometry + mesh + criteria).  A shape listed as build-only has geometry and
nothing to judge it by, so a request for it is still "unsupported" -- but say
WHICH half is missing instead of pretending the geometry is impossible:
__RECIPES__

WHAT IT REFUSES -- a request for any of the following is "unsupported", whatever
wording it arrives in:
__OUT_OF_SCOPE__

Answer with exactly ONE JSON object and nothing else -- no prose, no code
fences.  Decide the "kind" from the MEANING of the message, never from keywords:

1) The message IS one of the families above -> answer with that family's JSON
   skeleton, filling in only the fields the message actually states.  Never
   invent a value and never drop a value the message gives.  A message asking
   for a plate / panel / sheet WITH a hole under tension or pulling is the
   plate family.  Only convert units when the user states a unit; the units
   above are the units to fill in (the plate family works in millimetres and
   MPa, the cube family in metres and pascals).

2) It IS a CAE/modelling request, but NOT one of the families above:
   {"kind": "unsupported",
    "reply": "<one short sentence: what is missing, plus what the agent CAN do>"}
   Say what is missing, not that the shape is impossible: if the geometry is in
   the build list but has no criterion, say "能建但还没有判据"; if the geometry
   is not in the build list, name the missing action (for example a frustum
   needs a loft or draft action that has not been measured yet).  A refusal that
   names the gap is a work order; "cannot do it" is a dead end.

3) It is NOT a modelling request at all (greeting, chit-chat, asking who you
   are / which model you are / what the agent can do, meta questions):
   {"kind": "chat", "reply": "<one short sentence answering it>"}
   If asked what you are: you are this agent's request router -- describe the
   agent's job (the families listed above).  Never claim to be a specific
   upstream model or vendor, and never guess.

4) NEVER repair an impossible number.  If the message gives a negative or zero
   length / diameter / thickness / seed / load (e.g. "孔直径 -20mm"), copy the
   value EXACTLY as written, minus sign included.  Range validation refuses it
   and tells the user which field is wrong.  Dropping the minus sign turns an
   illegal request into a plausible-looking run -- every check passes and the
   result has nothing to do with what was asked.  Refusing is always better.

Write "reply" in the language of the user's message (usually Chinese).
"""


def _build_extract_prompt():
    """Fill the generated blocks; raises if a placeholder survives.

    A prompt that silently kept ``__FAMILIES__`` would still route, and the
    router would then deny every task it has ever accepted -- so the check is
    loud on purpose."""
    need = ("__FAMILIES__", "__RECIPES__", "__OUT_OF_SCOPE__")
    for block in need:
        if block not in EXTRACT_SYSTEM_PROMPT:
            raise RuntimeError("EXTRACT_SYSTEM_PROMPT lost its generated block %s" % block)
    oos = "\n".join("  - " + item for item in CAP.out_of_scope_examples())
    text = EXTRACT_SYSTEM_PROMPT.replace("__FAMILIES__", CAP.families_extract_block())
    text = text.replace("__RECIPES__", RCP.prompt_block())
    text = text.replace("__OUT_OF_SCOPE__", oos)
    for block in need:
        if block in text:
            raise RuntimeError("unresolved block %s in EXTRACT_SYSTEM_PROMPT" % block)
    return text


EXTRACT_SYSTEM_PROMPT = _build_extract_prompt()



# --------------------------------------------------------------------------
# knife 5: a revision is an EDIT, not a new request
# --------------------------------------------------------------------------
# Why this is a separate prompt instead of reusing the one above
# --------------------------------------------------------------
# A confirmed card plus a note like "受 100 MPa 拉伸" is a perfectly clear edit to
# a human, and complete nonsense as a request: it names a load and no geometry.
# The router above answers "I cannot run a request that only gives a load" -> rc 4
# -> the card stops appearing, which is exactly the dead end reviewers hit.
# Reusing it would also re-open the phase-3 hole it was written to close (a
# missing field filled with a default turned "10 m" into 1 m and still produced an
# impressive report).  So the note never becomes a request: the old card is an
# explicit input, and the model may only return the fields that change.
PATCH_SYSTEM_PROMPT = """\
A CAE task card has already been confirmed by a human.  They now send ONE short
note asking to change part of it.  Turn that note into a MINIMAL edit.

The user message contains two things:
  当前卡片 -- the confirmed parameters as JSON. This is the only truth; you never
              restate what you are not changing.
  批注     -- what the human wants changed.

Answer with exactly ONE JSON object and nothing else -- no prose, no code fences:
  {"patch":   {<only the fields this note changes>},
   "units":   {<field>: "<the unit your number is in>"},
   "explain": "<one short sentence in the human's language>"}

Rules, ordered by how badly they bite when broken:

1) ONLY the fields the note changes.  Everything you omit keeps its current value.
   Never echo the whole card back: a field you return unasked can silently
   overwrite a value the human never mentioned, and the card they see next round
   will look like they asked for it.
2) NEVER include "task_type".  Changing the task type is a new request, not an
   edit, and it is rejected.
3) Numbers go in the CANONICAL unit of the field, which the card itself uses:
     cube_compression : edge -> METERS,  pressure -> PASCALS
     plate_hole       : plate_len, plate_wid, thick, hole_dia, seed_part,
                        seed_arc -> MILLIMETRES,  sigma -> MPa
   Because the card shows the current value of every field, "压力改成 5" means 5
   in the SAME unit the card already uses -- convert nothing, assume nothing.
   If the note DOES state a unit ("5 MPa", "20 mm"), convert it to the canonical
   one above.
4) `units` is not decoration.  State, per field you output, which unit that number
   is in.  A unit mistake here is the one error no physics check can catch: 5 Pa
   instead of 5 MPa is a fully self-consistent model that is 10^6 too small, and
   it only surfaces as a deviation report twenty seconds later.
5) A note that only ASKS about the card ("为什么网格这么粗？") is not an edit.
   Answer {"patch": {}, "explain": "<the answer>"} so the card is shown again with
   your sentence attached.
6) Never invent a value the human did not give, and never adjust a field to make
   the physics nicer.  This is their edit, not your design review.
7) material is either a preset name ("steel" / "aluminum") or an object
   {"name", "E", "nu", "rho"}.  An object REPLACES the whole material -- never
   send only E and expect the old nu to survive.
"""

#: Unit names an LLM writes, folded onto the canonical spelling in task_spec.
_PATCH_UNIT_ALIASES = {"pa": "Pa", "pascal": "Pa", "pascals": "Pa", "帕": "Pa",
                       "mpa": "MPa", "兆帕": "MPa",
                       "m": "m", "meter": "m", "metre": "m", "meters": "m", "米": "m",
                       "mm": "mm", "millimeter": "mm", "millimetre": "mm", "毫米": "mm"}


def _strip_fences(content):
    """Shared JSON unfencing for the two classifiers (models like ```json)."""
    content = (content or "").strip()
    if content.startswith("```"):
        content = content.strip("`").strip()
        if content.lower().startswith("json"):
            content = content[4:].strip()
    return content


async def classify_patch_via_llm(cfg, base_spec, comment, context_lines=None):
    """(confirmed card, reviewer note) -> a minimal edit applied to the card.

    Returns ``{"spec", "changed", "lines", "error", "explain"}``.  ``error`` is a
    sentence to show WHILE HANDING THE CARD BACK -- it is not a run failure.  A bad
    note must cost one round of review, never the whole run; that separation is the
    point, because rc=4 on a valid edit is what made the card disappear.

    Raises SpecError only when the LLM itself is unreachable.  A model that answers
    with garbage is a review round too, not a malfunction -- so it comes back as
    ``error``, and the counter that limits it is the machine-side one.
    """
    shown = dict(base_spec or {})
    editable = list(TS.PATCHABLE_FIELDS) + ["task_type"]
    visible = dict((k, shown.get(k)) for k in editable if k in shown)
    # Knife 7: the one moment the model needs history.  A reviewer's note such as
    # "把它改回上一次的值" or "这级不是没达成吗" is unanswerable without knowing what
    # already ran.  It goes in as a REFERENCE block, and the last line says it is
    # not a numerical source -- knowledge may change how we say things, never how
    # we compute them.
    ref = ""
    if context_lines:
        ref = "\n".join(str(x) for x in context_lines) + "\n\n"
    user = "当前卡片：\n%s\n\n%s批注：%s" % (
        json.dumps(visible, ensure_ascii=False, sort_keys=True, default=str),
        ref, str(comment or "").strip())
    messages = [{"role": "system", "content": PATCH_SYSTEM_PROMPT},
                {"role": "user", "content": user}]
    try:
        reply = await llm_chat(cfg, messages, [])
    except Exception as exc:
        raise SpecError("patch extraction failed (LLM): %s" % exc)
    record_usage(reply.get("usage"))

    def _fail(message, explain=""):
        # Always returns the UNCHANGED card: a rejected edit must leave the screen
        # showing what is really going to run, not a half-applied guess.
        return {"spec": dict(shown), "changed": [], "lines": [],
                "error": message, "explain": explain}

    content = _strip_fences(reply["message"].get("content"))
    try:
        raw = json.loads(content)
    except ValueError:
        return _fail("模型这次没给出 JSON（%s）；卡片没动，请重新批注。" % content[:120])
    if not isinstance(raw, dict):
        return _fail("模型返回的不是一个对象；卡片没动，请重新批注。")

    patch = raw.get("patch")
    if patch is None:      # tolerate a flat {"pressure": ...} answer
        patch = dict((k, v) for k, v in raw.items() if k in TS.PATCHABLE_FIELDS)
    units = raw.get("units") if isinstance(raw.get("units"), dict) else {}
    explain = str(raw.get("explain") or "").strip()

    wanted = patch.get("task_type") if isinstance(patch, dict) else None
    if wanted not in (None, "") and wanted != shown.get("task_type"):
        # Not an edit at all: the reviewer described ANOTHER task.  Signalled
        # structurally rather than as an error, so the caller can re-parse it as a
        # request and show a new card -- answering "changing the task type is a new
        # request" to someone whose only channel IS this box is the same dead end
        # this knife removes.  apply_patch keeps its own hard refusal for direct
        # callers; this is the friendly route taken before reaching it.
        return {"spec": dict(shown), "changed": [], "lines": [], "error": None,
                "explain": explain, "switch": str(wanted)}

    merged, changed, error = TS.apply_patch(base_spec, patch)
    if error:
        return _fail(error, explain)

    wanted_units = TS.patch_units()
    wrong = []
    for field in changed:
        if field not in wanted_units or field not in units:
            continue
        said = _PATCH_UNIT_ALIASES.get(str(units[field]).strip().lower())
        if said and said != wanted_units[field]:
            wrong.append("%s（模型说 %s，该字段是 %s）"
                         % (field, said, wanted_units[field]))
    if wrong:
        return _fail("单位对不上：%s；卡片没动，请连单位一起说。" % "、".join(wrong),
                     explain)

    errs = TS.validate(merged)
    if errs:
        return _fail("改完超出允许范围：%s；卡片没动。" % "；".join(errs), explain)

    # Same trap as the first parse: 「孔径改成 -30」 can come back as +30, which
    # passes validate() and quietly runs a different model than the reviewer
    # asked for.  The comment is the only place the sign survived.
    dropped = TS.dropped_signs(comment, merged)
    if dropped:
        return _fail("批注里的负号没生效：%s；卡片没动。"
                     % "；".join(TS.explain_dropped_signs(dropped)), explain)

    return {"spec": merged, "changed": changed,
            "lines": TS.describe_patch(base_spec, merged, changed),
            "error": None, "explain": explain}


async def apply_review_edit(cfg, base_spec, comment, context_lines=None):
    """classify_patch_via_llm + re-render the prompt for the merged spec.

    The prompt is re-rendered even for a no-op edit: the loop engine reads
    ``cfg["prompt"]``, and a spec that did not change has the same prompt anyway,
    so there is no branch here to get wrong.
    """
    out = await classify_patch_via_llm(cfg, base_spec, comment, context_lines=context_lines)
    if out.get("spec"):
        cfg["prompt"] = TS.render_prompt(cfg["run_dir"], out["spec"])
    return out


async def classify_request_via_llm(cfg, task_text):
    """One LLM call: message text -> runnable spec, or SpecRefused.

    Raises SpecError only for a genuine malfunction (LLM unreachable, or a reply
    whose JSON is structurally broken).  A message that is not a task, and a task
    whose numbers cannot be run as written, both become SpecRefused -- the first
    as "unsupported"/"chat", the second as "invalid".  All of them are rc 4, so the
    user sees one sentence instead of a red "internal error"."""
    messages = [{"role": "system", "content": EXTRACT_SYSTEM_PROMPT},
                {"role": "user", "content": str(task_text)}]
    try:
        reply = await llm_chat(cfg, messages, [])
    except Exception as exc:
        raise SpecError("spec extraction failed (LLM): %s" % exc)
    record_usage(reply.get("usage"))
    content = (reply["message"].get("content") or "").strip()
    if content.startswith("```"):
        content = content.strip("`").strip()
        if content.lower().startswith("json"):
            content = content[4:].strip()
    try:
        raw = json.loads(content)
    except ValueError:
        # The model answered in prose ("I am Claude, ...").  That IS the chat
        # reply -- never a JSON-parsing failure.
        raise SpecRefused("chat", content[:400] or "(empty reply)")
    if not isinstance(raw, dict):
        raise SpecRefused("chat", content[:400])
    kind = str(raw.get("kind") or "").strip().lower()
    if not kind:      # back-compat: a bare spec, or the old {"error": ...} form
        if any(k in raw for k in ("task_type", "edge", "pressure", "material",
                                  "plate_len", "hole_dia", "thick")):
            kind = "task"
        elif raw.get("error"):
            kind, raw["reply"] = "unsupported", str(raw["error"])
        else:
            kind = "chat"
    if kind in ("chat", "unsupported"):
        text = str(raw.get("reply") or raw.get("error") or "").strip()
        raise SpecRefused(kind, text or DEFAULT_REPLY[kind])
    if kind != "task":
        raise SpecError("spec extraction: unknown kind %r" % kind)
    try:
        spec, _warns = TS.normalize(raw)
    except ValueError as exc:
        raise SpecError("spec extraction: %s" % exc)
    # A minus sign the extractor "helpfully" removed never reaches validate() --
    # the value it produces is legal, so the run would go ahead and be wrong.
    # Refuse it as an input problem (rc 4), not as a malfunction (rc 3).
    dropped = TS.dropped_signs(task_text, spec)
    if dropped:
        raise SpecRefused("invalid",
                          "这个参数不合法：" + "；".join(TS.explain_dropped_signs(dropped))
                          + "。请把正确的数值重新发一次。")
    errs = TS.validate(spec)
    if errs:
        # Same bucket as a dropped sign: these are numbers the USER can fix, not a
        # malfunction.  rc 3 paints the run red ("internal error") in the web UI and
        # sends the user hunting for a bug instead of a typo, so a human-authored
        # range violation is refused (rc 4) with the offending fields spelled out.
        raise SpecRefused("invalid",
                          "这个参数不合法：" + "；".join(errs) + "。请改好数值重新发一次。")
    return spec


async def resolve_and_render_spec(cfg, task_text, ignore_spec_raw=False):
    """Phase 0 of a run: decide the spec, then render cfg['prompt'].

    Priority: cfg['spec_raw'] (CLI --spec, already validated) > LLM extraction
    (only when the request differs from the historical default) > default spec
    (1 m steel cube -- the pre-phase-4.5 behaviour).  Returns (spec, source).

    ``ignore_spec_raw`` exists for exactly one caller: a reviewer who describes a
    completely different task at HITL-A.  On a resumed run ``cfg["spec_raw"]``
    holds the CHECKPOINT's own params (see the --resume branch), so honouring it
    there would silently rebuild the card they are trying to replace.
    """
    raw = None if ignore_spec_raw else cfg.get("spec_raw")
    if raw is not None:
        try:
            spec, _warns = TS.normalize(raw)
        except ValueError as exc:      # defensive: the CLI already validated it
            raise SpecError(str(exc))
        errs = TS.validate(spec)
        if errs:
            raise SpecError("spec out of range: %s" % "; ".join(errs))
        source = "spec"
    elif not TS.is_default_request(task_text):
        spec = await classify_request_via_llm(cfg, task_text)
        source = "extract"
    else:
        spec = TS.default_spec()
        source = "default"
    cfg["prompt"] = TS.render_prompt(cfg["run_dir"], spec)
    return spec, source


# --------------------------------------------------------------------------
# tool execution (guardrails -> call -> truncate -> feed back)
# --------------------------------------------------------------------------
async def run_one_tool_call(cfg, session, tc, tracer, step, bus=None, call_id=None, harness=None):
    """One LLM tool call, gated by the harness (phase 4).

    Order: emit tool.start -> gates a+b (check_call) -> gate c (guarded_call) ->
    gate d (summarize) -> gate e (audit) -> tracer/emit tool.finished.
    Returns (content, ok, tag) -- ``content`` is what enters the LLM context.
    """
    name = tc["function"]["name"]
    raw_args = tc["function"]["arguments"] or "{}"
    try:
        args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
    except ValueError:
        args = {}
    if not isinstance(args, dict):
        args = {}

    args_bytes = len(raw_args.encode("utf-8"))
    if bus is not None:
        bus.emit("tool.start", step=step, call_id=call_id, tool=name,
                 args=dict(args), args_bytes=args_bytes)

    if harness is None:  # direct callers/tests without a harness: build a bare one
        harness = H.Harness(role=cfg.get("role", "full"), run_dir=cfg.get("run_dir"))

    t0 = time.perf_counter()
    decision = harness.check_call(name, args)
    warn = decision.get("warn") or ""
    kind = ""
    attempts = retries = 0
    timeout_s = 0.0
    raw_bytes = 0
    if decision["decision"] == "block":
        content, ok, tag = "[BLOCKED] " + decision["reason"], False, "BLOCKED"
        kind = "guard_block"
        if bus is not None:
            bus.emit("tool.blocked", step=step, call_id=call_id, tool=name,
                     gate=decision["gate"], reason=decision["reason"], role=harness.role)
    else:
        timeout_s = harness.resolve_timeout(name, args.get("timeout"))
        args["timeout"] = timeout_s

        def _on_retry(attempt, max_retries, kind, delay_s, error):
            if bus is not None:
                bus.emit("tool.retry", step=step, call_id=call_id, tool=name,
                         attempt=attempt, max_retries=max_retries, kind=kind,
                         delay_s=delay_s, error=error)

        if name in LOCAL_TOOL_NAMES:
            outcome = local_tool_outcome(cfg, name, args)          # never touches MCP
        else:
            outcome = await harness.guarded_call(session, name, args, timeout_s,
                                                 emit_retry=_on_retry)
        kind = outcome["kind"]
        attempts, retries = outcome["attempts"], outcome["retries"]
        if outcome["payload"] is not None:
            content = harness.summarize(outcome["payload"], name)
            raw_bytes = len(outcome["raw_text"].encode("utf-8", "replace"))
        else:
            content = harness.summarize(outcome["error_text"], name)
            raw_bytes = len(outcome["error_text"].encode("utf-8", "replace"))
        ok, tag = outcome["ok"], outcome["tag"]
        if warn:
            content = "[WARN] " + warn + "\n" + content

    content = G.truncate(content)
    elapsed = time.perf_counter() - t0
    result_bytes = len(content.encode("utf-8"))
    harness.record_call(step=step, call_id=call_id, tool=name, args=args, args_bytes=args_bytes,
                        decision=decision["decision"], gate=decision.get("gate") or "",
                        reason=decision.get("reason") or "", attempts=attempts, retries=retries,
                        timeout_s=timeout_s, ok=ok, tag=tag, kind=kind, content=content,
                        raw_bytes=raw_bytes, elapsed=elapsed)
    tracer.tool_step(step=step, tool=name, args=args, args_bytes=args_bytes,
                     elapsed=elapsed, result_bytes=result_bytes, ok=ok, tag=tag,
                     short_result=content[:200])
    if bus is not None:
        bus.emit("tool.finished", step=step, call_id=call_id, tool=name, ok=ok, tag=tag,
                 elapsed_s=elapsed, args_bytes=args_bytes, result_bytes=result_bytes,
                 warn=bool(warn), result_preview=clip(content, 4096))
    else:
        print(fmt_line(step, name, args_bytes, elapsed, result_bytes, ok, tag), flush=True)
    return content, ok, tag


# --------------------------------------------------------------------------
# local tools (never touch the bridge) -- 2026-10-22
#
# The Abaqus bridge executes kernel commands on the CAE main thread and busy-
# waits for the response (abaqus_mcp_plugin.py: _handle_on_gui_thread ->
# _run_kernel_code), so any bridge call issued while the kernel is solving can
# freeze the CAE window -- and two real freezes both happened in the
# submit/solve window.  Watching a job only needs the .sta/.msg files, which
# this process can read straight from disk.
# --------------------------------------------------------------------------
LOCAL_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "read_run_file",
            "description": (
                "Read a small text file from the run directory STRAIGHT FROM DISK, without "
                "using the Abaqus bridge. Use it to watch a submitted job (CubeAgent.sta / "
                ".msg / .log / .dat) -- it keeps working while the kernel is busy solving, "
                "when bridge calls would block or freeze the CAE window."),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string",
                             "description": "file name inside the run directory, "
                                            "e.g. 'CubeAgent.sta'"},
                    "tail": {"type": "integer",
                             "description": "return only the last N lines (default 20, max 200)"},
                    "grep": {"type": "string",
                             "description": "optional case-insensitive substring filter"},
                },
                "required": ["name"],
            },
        },
    },
]
LOCAL_TOOL_NAMES = tuple(s["function"]["name"] for s in LOCAL_TOOL_SCHEMAS)

_MARKERS = (
    ("completed", ("HAS COMPLETED SUCCESSFULLY",)),
    ("aborted", ("HAS BEEN ABORTED", "HAS BEEN TERMINATED", "ANALYSIS ABORTED")),
    ("error", ("***ERROR", "ERROR IN ", "TOO MANY ATTEMPTS")),
)


def local_read_run_file(cfg, args):
    """Read a text file under ``run_dir`` (local I/O; bridge untouched)."""
    name = str(args.get("name") or "").strip()
    if not name:
        raise ValueError("name is required")
    run_dir = Path(cfg["run_dir"]).resolve()
    target = (run_dir / name).resolve()
    if target != run_dir and run_dir not in target.parents:
        raise ValueError("path escapes the run directory: %r" % name)
    if not target.is_file():
        return {"file": name, "exists": False, "run_dir": run_dir.as_posix(),
                "note": "not created yet (the job may not have started)"}
    try:
        tail_n = int(args.get("tail") or 20)
    except (TypeError, ValueError):
        tail_n = 20
    tail_n = max(1, min(tail_n, 200))
    head = target.read_bytes()[:4096]
    if b"\x00" in head:      # .odb / .sim / .prt ...: report metadata only
        return {"file": name, "exists": True, "bytes": target.stat().st_size,
                "binary": True, "note": "binary file - only exists/bytes reported"}
    text = target.read_bytes().decode("utf-8", "replace")
    lines = text.splitlines()
    upper = text.upper()
    flags = [tag for tag, needles in _MARKERS if any(n in upper for n in needles)]
    needle = str(args.get("grep") or "").strip().lower()
    if needle:
        picked = [line for line in lines if needle in line.lower()]
        body = picked[-tail_n:]
    else:
        body = lines[-tail_n:]
    return {"file": name, "exists": True, "bytes": target.stat().st_size,
            "lines_total": len(lines), "lines_returned": len(body),
            "flags": flags, "text": "\n".join(body)}


def local_tool_outcome(cfg, name, args):
    """Same contract as Harness.guarded_call, for tools that never touch MCP."""
    try:
        if name == "read_run_file":
            payload = local_read_run_file(cfg, args)
        else:
            raise ValueError("unknown local tool %r" % name)
        return {"ok": True, "tag": "", "kind": "", "attempts": 1, "retries": 0,
                "timeout_s": 0.0, "payload": payload,
                "raw_text": build_tool_content(payload), "error_text": None}
    except Exception as exc:
        return {"ok": False, "tag": "ERROR", "kind": "local_error", "attempts": 1,
                "retries": 0, "timeout_s": 0.0, "payload": None, "raw_text": "",
                "error_text": "local tool error: %s" % describe_exception(exc)}


async def smoke_ping(session) -> bool:
    """True only if the bridge really answered (call_tool does not raise on isError)."""
    try:
        result = await session.call_tool("ping", {}, read_timeout_seconds=timedelta(seconds=10))
        if getattr(result, "isError", False):
            return False
        response_payload(result)
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# main loop
# --------------------------------------------------------------------------
async def list_tools(session):
    return (await session.list_tools()).tools


async def main_loop(cfg, session, tracer, task, bus=None, cancel_check=None, harness=None) -> int:
    tools = await list_tools(session)
    tools_schema = mcp_tools_to_openai_schema(tools) + LOCAL_TOOL_SCHEMAS
    if bus is not None:
        bus.emit("init.tools", n_tools=len(tools), tools=[t.name for t in tools])
    else:
        print("[init] %d MCP tools: %s" % (len(tools), ", ".join(t.name for t in tools)), flush=True)
        print("[init] local tools (no bridge): %s" % ", ".join(LOCAL_TOOL_NAMES), flush=True)

    blocks = errors = 0
    consecutive_errors = 0
    tokens_in_total = tokens_out_total = 0
    t_start = time.time()
    messages = [{"role": "system", "content": cfg["prompt"]},
                {"role": "user", "content": task}]

    def emit_summary(status, steps, elapsed_s=None, final_message=None):
        fields = {"status": status, "steps": steps, "blocks": blocks, "errors": errors,
                  "tokens_in_total": tokens_in_total, "tokens_out_total": tokens_out_total}
        if harness is not None:
            fields["blocks_by_gate"] = dict(harness.gate_hits)
        if elapsed_s is not None:
            fields["elapsed_s"] = elapsed_s
        if final_message is not None:
            fields["final_message"] = final_message
        if bus is not None:
            bus.emit("run.summary", **fields)

    for step in range(1, cfg["max_steps"] + 1):
        if cancel_check is not None and cancel_check():
            raise asyncio.CancelledError()
        reply = await llm_chat(cfg, messages, tools_schema)
        usage = reply["usage"]
        tokens_in_total += usage.get("prompt_tokens") or 0
        tokens_out_total += usage.get("completion_tokens") or 0
        tracer.llm_step(step, reply["finish_reason"], usage.get("prompt_tokens"),
                        usage.get("completion_tokens"))
        if bus is not None:
            bus.emit("llm.step", step=step, finish_reason=reply["finish_reason"],
                     tokens_in=usage.get("prompt_tokens"), tokens_out=usage.get("completion_tokens"))
            if reply.get("reasoning"):
                bus.emit("llm.reasoning", step=step, text=clip(reply["reasoning"], 8000))
        message = reply["message"]
        tool_calls = message.get("tool_calls") or []
        if tool_calls and bus is not None and (message.get("content") or "").strip():
            bus.emit("assistant.message", step=step, content=message["content"])

        if not tool_calls:
            final = message.get("content") or ""
            if bus is not None:
                bus.emit("final", content=final)
            else:
                print("\n=== FINAL ANSWER ===\n%s\n====================" % final, flush=True)
            elapsed = round(time.time() - t_start, 1)
            tracer.summary(status="done", steps=step - 1, blocks=blocks, errors=errors,
                           elapsed_s=elapsed, final_message=final[:2000])
            emit_summary("done", step - 1, elapsed_s=elapsed, final_message=final[:2000])
            return 0

        messages.append(message)
        for tc in tool_calls:
            content, ok, tag = await run_one_tool_call(cfg, session, tc, tracer, step,
                                                       bus=bus, call_id=tc.get("id"),
                                                       harness=harness)
            messages.append({"role": "tool", "tool_call_id": tc.get("id"), "content": content})
            if tag == "BLOCKED":
                blocks += 1
            if tag == "ERROR":
                errors += 1
                consecutive_errors += 1
            else:
                consecutive_errors = 0
            if consecutive_errors >= 2:
                if not await smoke_ping(session):
                    tracer.summary(status="bridge_dead", steps=step, blocks=blocks, errors=errors)
                    if bus is not None:
                        bus.emit("bridge.dead", where="loop",
                                 reason="consecutive tool errors and ping failed",
                                 endpoint="127.0.0.1:48152")
                    else:
                        print("[fatal] bridge unreachable -> restart Plug-ins > Abaqus MCP > "
                              "Stop/Start Socket Bridge", flush=True)
                    emit_summary("bridge_dead", step)
                    return 2
                consecutive_errors = 0

    elapsed = round(time.time() - t_start, 1)
    tracer.summary(status="max_steps", steps=cfg["max_steps"], blocks=blocks, errors=errors,
                   elapsed_s=elapsed)
    emit_summary("max_steps", cfg["max_steps"], elapsed_s=elapsed)
    if bus is None:
        print("[warn] max steps (%d) reached without a final answer" % cfg["max_steps"], flush=True)
    return 1


# --------------------------------------------------------------------------
# one full run (shared by the CLI and the web UI)
# --------------------------------------------------------------------------
STATUS_BY_RC = {0: "done", 1: "max_steps", 2: "bridge_dead", 4: "refused",
                5: "rejected", 6: "deviation", 7: "answered", 8: "cad_failed",
                130: "cancelled"}
# Knife 3.5: 6 means "the run finished but the criteria did not pass". It is
# deliberately NOT folded into 5 (rejected = the automation could not go on):
# a deviation still produces a report and an archive, and must never be shown
# as a completed run.
# Knife 8: 7 means "the message was a question about a recorded run, answered
# from its checkpoint". It is NOT 4 (refused): a refusal means the agent cannot
# help, and this is the case where it can. No MCP session, no model call.
# Knife 14: 8 means "the CAD pre-stage refused to hand over a file". It is NOT 6
# (deviation): 6 means the run finished and the numbers did not pass, this one
# never reached Abaqus at all. Folding the two together would file "SolidWorks
# produced two lumps" next to "the mesh does not converge".


@asynccontextmanager
async def open_mcp_session(cfg, kind="abaqus"):
    """Open one stdio MCP session; the subprocess tree is reaped on exit.

    ``kind`` selects which server: ``"abaqus"`` (default, the historical
    behaviour) or ``"cad"`` for the SolidWorks server.  Two servers, two venvs,
    two tool namespaces -- the CAD one has no route to the kernel socket.

    ``cfg["mcp_errlog"]`` (optional path) redirects the MCP server's stderr
    into that file instead of the console -- the web runner uses it to keep a
    post-mortem log next to the run; the CLI leaves it unset (unchanged)."""
    env = dict(os.environ)
    if kind == "cad":
        # `.get` + DEFAULTS: the web runner assembles its own cfg dict, and a
        # KeyError here would be reported as "SolidWorks 会话打不开" -- true but
        # useless.  The CAD paths have one definition and it is in DEFAULTS.
        command = cfg.get("cad_server_python") or DEFAULTS["cad_server_python"]
        script = cfg.get("cad_server_py") or DEFAULTS["cad_server_py"]
    elif kind == "abaqus":
        env.update({"ABAQUS_MCP_HOST": "127.0.0.1", "ABAQUS_MCP_PORT": "48152",
                    "ABAQUS_MCP_TIMEOUT": "60"})
        command, script = cfg["server_python"], cfg["server_py"]
    else:
        raise ValueError("unknown MCP kind %r (expected 'abaqus' or 'cad')" % (kind,))
    params = StdioServerParameters(command=command, args=[script], env=env)
    errlog, handle = sys.stderr, None
    if cfg.get("mcp_errlog"):
        try:
            handle = open(str(cfg["mcp_errlog"]), "a", encoding="utf-8", errors="replace")
            errlog = handle
        except OSError:
            handle = None
    try:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass


async def run_cad_stage(cfg, bus, spec):
    """Build one merged solid in SolidWorks and export the STEP (knife 14).

    Owns its own MCP session: the SolidWorks server is a different process with
    a different venv, and it must be closed before the Abaqus one opens (two MCP
    servers alive at once is two stdio subprocess trees to reap, for nothing).

    Never raises.  A failure here is ``rc 8``, and the reason is emitted as a
    ``cad.fail`` event so the console and the web log carry the same sentence --
    "CAD 阶段失败" with no numbers is exactly the kind of message that sent
    people looking in the wrong place during P0.
    """
    names = {}
    try:
        entry = (WF.load_policy().get("tasks") or {}).get(
            str((spec or {}).get("task_type") or "")) or {}
        names = dict(entry.get("names") or {})
    except Exception:            # a policy read must never be what kills a run
        pass
    try:
        async with open_mcp_session(cfg, kind="cad") as session:
            return await CAD.run_stage(session, bus, spec, cfg["run_dir"], names=names)
    except Exception as exc:
        reason = "SolidWorks MCP 会话打不开或中途断开：%s" % describe_exception(exc)
        bus.emit("cad.fail", where="session", reason=reason, rc=CAD.CAD_RC)
        return {"rc": CAD.CAD_RC, "step": None, "reason": reason, "evidence": {}}


async def ensure_cad_step(cfg, bus, spec, cache):
    """Make the STEP on disk describe ``spec``, and hand its path to the spec.

    Called immediately BEFORE the task card is built, not after it is approved,
    because the card is the plan the reviewer signs: a card that says "all-hex
    C3D20R, 7092 elements" and a run that meshes tetrahedra is the approval
    problem this repo keeps paying for.  So the solid is built first, its path
    goes into ``spec["step_file"]``, and from there ``family_of()`` flips the
    whole plan (preset, ladder, study exponent, job names) in ONE place.

    ``cache`` carries the geometry signature of the last export.  A revision
    that changes only the load reuses the solid -- the four numbers below are
    everything the export depends on, so "the shape did not move" is a fact
    rather than a guess.  It also carries ``step`` so a resumed run whose file
    is still on disk does not rebuild it.

    Returns ``{"rc": 0, "step": path, "reused": bool, "advice": {...}}`` or
    ``{"rc": 8, ...}``.  ``advice`` is the geometry report's element-family
    verdict (knife 17) -- it is returned, not re-derived, because the report is
    computed from the exported FILE and that file is not read again here.
    """
    sig = CAD.signature(spec)
    if sig is not None and cache.get("sig") == sig:
        held = cache.get("step")
        if held and Path(held).is_file():
            spec["step_file"] = held
            bus.emit("notice",
                     message="[CAD] 几何未变（%s），复用已导出的单实体 STEP：%s"
                             % (CAD.signature_text(sig), held))
            return {"rc": 0, "step": held, "reused": True,
                    "advice": dict(cache.get("advice") or {}),
                    "evidence": cache.get("evidence")}
    res = await run_cad_stage(cfg, bus, spec)
    if int(res.get("rc") or 0) != 0:
        return {"rc": int(res.get("rc") or CAD.CAD_RC),
                "reason": res.get("reason") or "CAD 阶段未通过"}
    spec["step_file"] = res["step"]
    advice = _geometry_advice(res)
    if sig is not None:
        cache["sig"] = sig
        cache["step"] = res["step"]
        # The family verdict is a property of the GEOMETRY, so it is cached with
        # the geometry: a revision that only moves the load reuses both, and the
        # thin-wall gate below still gets an answer instead of silently passing
        # for lack of evidence.
        cache["advice"] = advice
        # Knife 18: the measured volume/bbox travel with the cache too.  N2d
        # weighs the export against the plan, and a reused solid must be weighed
        # with the numbers taken when it WAS built -- not with nothing.
        cache["evidence"] = res.get("evidence")
    return {"rc": 0, "step": res["step"], "reused": False, "advice": advice,
            "evidence": res.get("evidence")}


def _geometry_advice(res):
    """The CAD stage's "what will this cost to mesh" verdict, or ``{}``.

    ``geometry_report`` answers three questions (can it be meshed, with which
    element, at what size); this keeps the answer the NEXT stage needs and the
    numbers a refusal has to quote.  Everything is copied rather than referenced
    so a later mutation of the evidence cannot change a decision already made.
    """
    geo = ((res or {}).get("evidence") or {}).get("geometry") or {}
    if not isinstance(geo, dict) or not geo:
        return {}
    adv = dict(geo.get("advice") or {})
    for key in ("min_wall_mm", "thin_ratio", "solids", "verdict"):
        if adv.get(key) is None:
            adv[key] = geo.get(key)
    return adv


def _cad_runner(cfg):
    """The modelling stations' backend, or ``None`` when this run has none.

    Returned as a plain callable so ``workflow`` never imports the CAD stage:
    the station loop must stay runnable in a test with no SolidWorks and no MCP
    transport, and a station that cannot be given a backend must record
    "skipped, no backend" instead of failing to import.

    ``--no-cad`` does not remove the stations -- it removes the backend.  The
    four of them still run and still write their records, which is what makes
    "this run had no modelling stage" a sentence a reader can check.
    """
    if not cfg.get("cad", True):
        return None
    return ensure_cad_step


def thin_wall_gate(spec, advice, bus):
    """Refuse to hand a thin-wall part to a solid mesh unless told to.

    Knife 17.  Both facts are known before the card is built: the geometry report
    says what this part costs to mesh (a 2.5 mm skin needs 0.83 mm tetrahedra,
    roughly 7.6e7 of them), and ``family_of()`` says which discretisation the
    request will use.  Nothing compared the two, so a shell-shaped part pointed
    at a solid recipe would spend 40 s of CAD, mesh a wall 0.125 elements thick,
    and come back with numbers that look like numbers.

    ``rc 5`` (needs a human), never ``rc 8``: the CAD stage SUCCEEDED -- the part
    exists and passed all four gates.  Reporting a modelling failure would send
    the next person to SolidWorks to look for a defect that is not there.

    Two exits, both cheap, and the message names them:
      1. model it as a shell (``task_type=shell_cyl``, preset ``shell_s4r_cyl``);
      2. authorise "pipeline only" with ``link_only=true``.

    ``link_only`` is deliberately NOT patchable (task_spec.patchable_fields): a
    reviewer editing "make the wall 3 mm" must not turn a non-deliverable into a
    deliverable in the same keystroke.  ``--auto-approve`` does not stand in for
    it either -- auto-approval is a testing convenience, and this is a statement
    about the scope of the result.

    Returns ``{"rc": 0, "reason": ""}`` or ``{"rc": 5, "reason": ...}``.
    """
    adv = advice or {}
    if str(adv.get("element_family") or "") != "shell":
        return {"rc": 0, "reason": ""}
    fam = WF.family_of(spec)
    if fam == "shell":
        return {"rc": 0, "reason": ""}
    wall = adv.get("min_wall_mm")
    seed = adv.get("seed_wall_mm")
    ratio = adv.get("thin_ratio")
    est = adv.get("est_elems")
    facts = []
    if wall is not None:
        facts.append("最薄壁 %.3g mm" % float(wall))
    if ratio is not None:
        facts.append("薄壁比 %.4f" % float(ratio))
    if seed is not None:
        facts.append("三层要 %.3g mm 单元" % float(seed))
    if est is not None:
        facts.append("约 %.2e 个单元" % float(est))
    detail = "；".join(facts) or "几何体检判这个件应当用壳单元"
    if bool((spec or {}).get("link_only")):
        bus.emit("notice", level="warn",
                 message="[CAD] 仅验链路（link_only=true）：%s。本次用 %s 网格，"
                         "PASS 只证明管线通，不作交付结论。"
                         % (detail, WF.family_of(spec)))
        return {"rc": 0, "reason": ""}
    reason = ("几何体检判这个件应当用壳单元（%s），而本次请求会按 %s 网格算。"
              "两条出路：① 用 task_type=shell_cyl（preset shell_s4r_cyl，壳中面 S4R）；"
              "② 确认只验管线，把 link_only 置 true 后重跑（结果不作交付结论）。"
              % (detail, fam))
    bus.emit("cad.fail", where="thin_wall_gate", reason=reason, rc=5)
    return {"rc": 5, "reason": reason}


def announce_family(spec, bus, policy=None):
    """Say out loud that the handover flipped the plan, right where it flipped.

    The ``[spec]`` banner was printed before the CAD stage ran, so it still says
    "all-hex C3D20R" -- true when it was printed, wrong one second later.  A
    reader who stops at the first line of the log would think this run was a hex
    run; the whole point of knife 14 is that it is not.  So the correction is
    emitted as its own line, with the numbers the run will actually aim at.
    """
    try:
        fam = WF.family_of(spec)
        if fam == "hex":
            return
        entry = WF.entry_for(spec, policy)
        preset = WF.mesh_preset_for((spec or {}).get("task_type"), policy, family=fam)
        levels = [l for l in (entry.get("mesh_levels") or []) if l.get("expected_elements")]
        # The noun has to follow the family.  This line said "S4R 四面体" on the
        # first shell run: the template was written for the tetra family and the
        # element type was pasted in front of a fixed word, so a quadrilateral
        # shell element was announced as a tetrahedron.  Every number on the line
        # was right, which is exactly why nobody would have caught it.
        _noun = {"tet": "一阶四面体", "shell": "四边形壳单元"}.get(fam, fam)
        if levels:
            tail = "三档目标单元数：%s。" % " / ".join(
                "%s=%d" % (l.get("tag"), int(l.get("expected_elements"))) for l in levels)
        else:
            # No ladder is a decision, not a gap: say so with the reason pointer
            # rather than leaving a reader to wonder where the levels went.
            tail = "本次只跑一张网格（该族不做三档，理由见任务包的 L2 声明）。"
        bus.emit(
            "notice",
            message="[CAD] 交接件 → 网格族 %s：%s %s（%s + %s）。上面那行 [spec] 是"
                    "交接前的计划，本次运行以任务卡为准。%s"
                    % (fam, preset.get("elem_type"), _noun, preset.get("technique"),
                       preset.get("algorithm"), tail))
    except Exception as exc:        # a log line must never be what kills a run
        bus.emit("notice", message="[CAD] 族切换说明生成失败：%s" % describe_exception(exc))


async def run_agent_once(cfg, bus, task, cancel_check=None, after_success=None) -> dict:
    """One complete agent run: ping -> engine -> terminal summary.

    Never raises for ordinary failures; returns {"rc": int, "status": str}.
    ``cfg["engine"]`` selects the execution engine: "loop" (the phase-3/4.5
    behaviour, still the default) or "workflow" (the phase-5 N1..N12 station
    machine).  The workflow engine runs its pre-session stations (N1/N2 +
    HITL-A) BEFORE the MCP session opens, so a human confirmation never holds
    the kernel lock; the station loop then replaces ``main_loop`` with the
    same session/tracer/audit/harness plumbing.  ``after_success(session)``
    (optional async callable) runs with the live MCP session while the run
    finished with rc==0 -- the web UI uses it to display the ODB and grab a
    screenshot.  Cancellation is swallowed only AFTER the MCP session context
    has been unwound (see layout below), so the stdio subprocess tree is
    reaped and the next run starts clean.  An already submitted Abaqus job is
    NOT stopped -- the UI/CLI is told via a notice."""
    cfg["run_dir"].mkdir(parents=True, exist_ok=True)
    cfg.setdefault("role", "full")
    engine = str(cfg.get("engine") or "loop").strip().lower()
    bus.emit("run.started", task=task, run_dir=cfg["run_dir"].as_posix(),
             max_steps=cfg["max_steps"], model=cfg["model"], role=cfg["role"],
             engine=engine)
    # -------- a question about a recorded run (knife 8) --------------------
    # The chat box used to hand every message to a router that had never opened
    # a checkpoint, so "刚才这个收敛不收敛" got "我看不到上一次的结果".  This
    # branch reads the newest checkpoint and answers from it: no MCP session, no
    # model call, no CAE side effect.  rc 7 is its own status -- "answered" is
    # not "refused", and a run that only answered questions must not be filed
    # next to one that was out of scope.
    qa = RQA.answer(cfg, task)
    if qa is not None:
        bus.emit("final", content=qa["text"])
        bus.emit("run.summary", status="answered", steps=0, blocks=0, errors=0,
                 tokens_in_total=0, tokens_out_total=0, elapsed_s=0.0,
                 final_message=qa["text"])
        return {"rc": 7, "status": "answered"}
    result = {"rc": 9, "status": "error"}
    tracer = None
    audit = None
    try:
        try:
            if engine not in ("auto", "loop", "workflow"):
                bus.emit("error", where="engine",
                         message="unknown engine %r (expected 'auto', 'loop' or "
                                 "'workflow')" % engine)
                result = {"rc": 3, "status": "error"}
                return result
            # auto needs the spec before it can pick an engine, but --resume needs
            # the engine before it can load the checkpoint.  Fail fast instead of
            # burning a spec extraction first; the rule itself lives in
            # resolve_engine so there is only one place to test.
            if engine == "auto" and cfg.get("resume_state"):
                _r = resolve_engine(None, engine, resumed=True)
                bus.emit("error", where="engine", message=_r["refusal"])
                result = {"rc": _r["rc"], "status": STATUS_BY_RC.get(_r["rc"], "error")}
                return result
            # -------- workflow resume (--resume RUN_DIR) --------
            wf = None
            if engine == "workflow" and cfg.get("resume_state"):
                try:
                    wf = WF.load_resume(cfg)
                except Exception as exc:
                    bus.emit("error", where="resume", message=describe_exception(exc))
                    result = {"rc": 3, "status": "error"}
                    return result
                params = (wf.get("task_card") or {}).get("params")
                if isinstance(params, dict):
                    cfg["spec_raw"] = params   # phase 0 then takes the explicit-spec branch
                rp = WF.resume_point(wf)
                if rp:
                    bus.emit("notice", message="[resume] 从 %s 恢复运行：%s"
                             % (rp, cfg["run_dir"].as_posix()))
                # rp is None for a terminal checkpoint: run_workflow reports the
                # "already finished" case itself once the session is up.
            # -------- phase 0: resolve the task spec + render the prompt --------
            # (no MCP needed; a failed/refused spec ends the run cleanly)
            try:
                spec, source = await resolve_and_render_spec(cfg, task)
            except SpecRefused as exc:
                # Not a runnable task (unsupported request, or not a modelling
                # request at all): answer in one line and end cleanly.  No MCP
                # session, no CAE side effects, and -- deliberately -- no
                # "internal error".  rc 4 = refused.
                prefix = "[out-of-scope] " if exc.kind == "unsupported" else ""
                bus.emit("notice", message=prefix + exc.reply)
                result = {"rc": 4, "status": "refused"}
                return result
            except SpecError as exc:
                bus.emit("error", where="spec", message=str(exc))
                result = {"rc": 3, "status": "error"}
                return result
            if source != "default":
                bus.emit("notice", message=TS.banner(spec))

            # -------- engine routing / workflow_only guard (knife 3 + web auto) --
            # A task package that declares workflow_only=true keeps its recipe in
            # the station bodies (scripted chunks).  "loop" refuses rather than
            # approximating -- rc 4, before the MCP session, zero CAE side
            # effects.  "auto" (the web default) switches to the engine that owns
            # the recipe, so a web user never has to pick one.
            route = resolve_engine(spec, engine, resumed=bool(cfg.get("resume_state")))
            if route["refusal"] is not None:
                rc = int(route["rc"])
                prefix = "[out-of-scope] " if rc == 4 else ""
                bus.emit("notice" if rc == 4 else "error", message=prefix + route["refusal"])
                result = {"rc": rc, "status": STATUS_BY_RC.get(rc, "error")}
                return result
            if route["switched"]:
                engine = route["engine"]
                cfg["engine"] = engine
                bus.emit("notice",
                         message="[auto] 「%s」只有工作流配方，已自动切换工作流引擎。"
                                 % (spec.get("task_type"),))

            # -------- workflow pre-session: N1/N2 + HITL-A --------
            # (before the MCP session: waiting for a human holds no kernel lock)
            wf_saver = None
            if engine == "workflow":
                if wf is None:
                    wf = WF.new_state(bus.run_id, task, cfg["run_dir"], source=source)
                wf_saver = WF.Saver(cfg["run_dir"], bus)
                # The card on screen is the base of every edit, and the card that
                # counts is the FROZEN one -- `wf["task_card"]["params"]` -- not the
                # `spec` this function was handed.  Holding a local copy means a
                # second edit folds onto the card the reviewer just re-confirmed,
                # instead of onto the request they originally typed.
                card_spec = ((wf.get("task_card") or {}).get("params")) or spec
                # A checkpoint written before knife 5 has no `revise` block at all,
                # so fill it per key rather than whole-dict: --resume must never be
                # the thing that crashes the run it was meant to rescue.
                wf.setdefault("revise", {})
                for _k in ("rounds", "patch_fail", "noop"):
                    wf["revise"].setdefault(_k, 0)

                def _spend(kind, message):
                    """Charge one edit-loop budget; True means the run must end.

                    Three budgets, three failure shapes: an applied edit spends
                    ``rounds`` (the reviewer's, cap 2), a note the model could not
                    turn into a valid edit spends ``patch_fail``, and a note that
                    changed nothing spends ``noop``.  Sharing one counter is what
                    made two model hiccups eat the human's edit budget.
                    """
                    wf["revise"][kind] = int(wf["revise"].get(kind) or 0) + 1
                    if wf["revise"][kind] <= WF.caps(kind):
                        return False
                    bus.emit("notice", level="warn", message=message)
                    return True

                def _note_and_approve(text, why):
                    """A sentence written next to Approve that changed nothing.

                    Keep it, say what it did, and let the approval stand.  Do NOT
                    re-open the card: the reviewer already decided, and asking
                    them to press Approve again because they added a remark is
                    the system passing its own caution on to the person.

                    Knife 9 -- the reason this branch exists at all: on 2026-10-28
                    "改成400×100×10" was typed in that box, the button was
                    Approve, and the run went to the second gate with 300x200x10
                    while the sentence sat in the event log doing nothing.  Of the
                    three possible interpretations (execute it / say it did not
                    happen / store it and continue) only the last one is honest
                    here, and it must be visible in `notes`, the run summary and
                    the report -- not just in a JSONL nobody reads.
                    """
                    wf["flags"]["hitl_A"] = "approve"
                    WF.add_note(wf, text, "task_card", "web")
                    bus.emit("notice",
                             message="这句批注没有改动任何参数（%s），已记为备注，"
                                     "按「通过」继续：%s" % (why, text))

                revision = None
                while True:
                    outcome = await WF.prepare(cfg, wf, bus, card_spec, source,
                                               saver=wf_saver,
                                               resumed=bool(cfg.get("resume_state")),
                                               revision=revision)
                    action = outcome.get("action")
                    if action == "abort":
                        rc = int(outcome.get("rc") or 5)
                        result = {"rc": rc, "status": STATUS_BY_RC.get(rc, "rejected")}
                        return result
                    if action == "continue":
                        # -------- knife 18: modelling is a STAGE, not a flag ----
                        # Here, AFTER the card is confirmed, so the solid is built
                        # from the numbers a human actually signed.  (Until knife
                        # 17 the solid was built first and the card was shown
                        # afterwards -- the reviewer approved a plan that had
                        # already been executed.)  Still before the Abaqus session
                        # opens, because a human standing at a SolidWorks dialog
                        # must not hold the kernel lock.
                        cad_out = await WF.run_cad_stations(
                            cfg, bus, wf, saver=wf_saver,
                            cad_runner=_cad_runner(cfg))
                        if cad_out["action"] == "continue":
                            spec = card_spec    # downstream keeps reading `spec`
                            break
                        if cad_out["action"] == "abort":
                            rc = int(cad_out.get("rc") or 5)
                            result = {"rc": rc,
                                      "status": STATUS_BY_RC.get(rc, "rejected")}
                            return result
                        # HITL-D sent the geometry back.  Same treatment as HITL-A,
                        # through the same branch below: a change request is a
                        # change request wherever it was typed, and it still has
                        # to come back through the card before anything is built.
                        gate_outcome = cad_out
                    else:
                        gate_outcome = outcome

                    # ---- action == "revise": EDIT the card, never re-request it ----
                    # This whole branch used to re-parse the note as a brand-new
                    # request, so "受 100 MPa 拉伸" (a load, no geometry) came back as
                    # `unsupported` -> rc 4 -> no card, no retry, run over.  That is
                    # the dead end a reviewer reported as "it will not let me change
                    # my request".  See classify_patch_via_llm for why the fix is
                    # "old card is an explicit input", not "trust old values more".
                    comment = (gate_outcome.get("comment") or "").strip()
                    # Knife 9: the same path serves a change request typed next to
                    # "approve".  The only difference is what happens when the model
                    # finds nothing to change: the approval stands and the sentence
                    # becomes a note, rather than charging the reviewer a retry for
                    # adding a remark.
                    from_approve = bool(gate_outcome.get("from_approve"))
                    attempt = int(wf["revise"]["rounds"]) + 1
                    if not comment:
                        # Pressed 修改 and sent an empty box.  A machine-side miss,
                        # so it costs patch_fail -- not one of the reviewer's two.
                        if _spend("patch_fail",
                                  "连续 %d 次批注是空的，终止运行（未执行任何 CAE 操作）。"
                                  % WF.caps("patch_fail")):
                            result = {"rc": 5, "status": "rejected"}
                            return result
                        revision = {"attempt": attempt,
                                    "error": "批注是空的，请写下要改哪个参数。"}
                        continue
                    if attempt > WF.caps("revise"):
                        # Checked BEFORE applying, so the card on screen is always a
                        # card the reviewer may still approve.  HITL-A was never
                        # approved, hence "rejected": nothing ran, nothing was built.
                        bus.emit("notice", level="warn",
                                 message="任务卡修改次数已达上限（%d 次），终止运行；"
                                         "没有创建任何 Abaqus 模型。要换需求请重新发起一次请求。"
                                         "%s" % (WF.caps("revise"),
                                                 ("（这一轮是从「通过」时写的批注里读出了改动，"
                                                  "同样计入修改次数）") if from_approve else ""))
                        result = {"rc": 5, "status": "rejected"}
                        return result
                    try:
                        ref_lines = CV.prompt_lines(wf, WF.load_policy())
                    except Exception:      # a broken view must not break an edit
                        ref_lines = None
                    try:
                        edit = await apply_review_edit(
                            cfg, card_spec, comment, context_lines=ref_lines)
                    except SpecError as exc:
                        # The LLM itself is unreachable: a genuine malfunction (rc 3).
                        # Retrying it against a human's note just wastes their time.
                        bus.emit("error", where="spec", message=str(exc))
                        result = {"rc": 3, "status": "error"}
                        return result

                    if edit.get("switch"):
                        # The reviewer described a DIFFERENT task, not an edit of
                        # this one.  Re-parsing is the only honest reading (old
                        # values cannot be carried across task types), and the new
                        # card is confirmed before anything runs -- so the phase-3
                        # "a default filled the gap and nobody noticed" accident
                        # cannot come back silently.  If the router refuses, hand
                        # the SAME card back with the sentence attached: never rc 4.
                        try:
                            new_spec, new_source = await resolve_and_render_spec(
                                cfg, comment, ignore_spec_raw=True)
                        except (SpecRefused, SpecError) as exc:
                            why = getattr(exc, "reply", None) or str(exc)
                            if _spend("patch_fail",
                                      "连续 %d 次没能把批注变成有效修改，终止运行。"
                                      "最后一次说的是：「%s」" % (WF.caps("patch_fail"), why)):
                                result = {"rc": 5, "status": "rejected"}
                                return result
                            revision = {"attempt": attempt,
                                        "error": "换任务类型没解析成功：%s" % why}
                            continue
                        revision = {"attempt": attempt,
                                    "lines": ["任务类型 %s -> %s"
                                              % (card_spec.get("task_type"),
                                                 new_spec.get("task_type"))],
                                    "note": edit.get("explain")}
                        card_spec, source = new_spec, new_source
                        wf["revise"]["rounds"] += 1
                        bus.emit("notice", message=TS.banner(card_spec))
                        continue

                    if from_approve and (edit.get("error") or not edit.get("changed")):
                        # "I approve -- and by the way, ..." where the remark moved
                        # nothing.  Record it, keep the approval, and go build the
                        # model the reviewer actually confirmed.
                        _note_and_approve(comment, edit.get("error")
                                          or edit.get("explain")
                                          or "没有读出要改的参数")
                        spec = card_spec
                        wf_saver(wf)
                        break

                    if edit["error"]:
                        if _spend("patch_fail",
                                  "连续 %d 次没能把批注变成有效修改（最后一次：%s），终止运行。"
                                  % (WF.caps("patch_fail"), edit["error"])):
                            result = {"rc": 5, "status": "rejected"}
                            return result
                        revision = {"attempt": attempt, "error": edit["error"],
                                    "note": edit.get("explain")}
                        continue

                    if not edit["changed"]:
                        # A question about the card, or a restatement of the value
                        # it already shows.  Show the same card again WITH the
                        # model's sentence, so "did it even read me?" stops being a
                        # question the reviewer has to ask twice.
                        if _spend("noop",
                                  "连续 %d 次批注没有改变任何参数，终止运行。"
                                  "要调整请直接给出新数值，否则请确认或终止。"
                                  % WF.caps("noop")):
                            result = {"rc": 5, "status": "rejected"}
                            return result
                        revision = {"attempt": attempt, "note": edit.get("explain")}
                        continue

                    # applied: the reviewer gets a fresh full card to confirm
                    wf["revise"]["rounds"] += 1
                    card_spec, source = edit["spec"], "patch"
                    revision = {"attempt": attempt, "changed": edit["changed"],
                                "lines": edit["lines"], "note": edit.get("explain")}
                    bus.emit("notice", message=TS.banner(card_spec))

            async with open_mcp_session(cfg) as session:
                stamp = time.strftime("%Y%m%d_%H%M%S")
                tracer = Tracer(cfg["run_dir"] / ("trace_%s.jsonl" % stamp))
                audit = H.AuditLog(cfg["run_dir"] / ("audit_%s.jsonl" % stamp), bus.run_id)
                hrn = H.Harness(role=cfg.get("role", "full"), run_dir=cfg["run_dir"],
                                audit=audit)
                if not await smoke_ping(session):
                    bus.emit("bridge.dead", where="startup", endpoint="127.0.0.1:48152")
                    tracer.summary(status="bridge_dead", steps=0)
                    result = {"rc": 2, "status": "bridge_dead"}
                else:
                    bus.emit("bridge.alive", endpoint="127.0.0.1:48152")
                    if engine == "workflow":
                        rc = await WF.run_workflow(cfg, session, tracer, bus, wf, hrn,
                                                   cancel_check=cancel_check,
                                                   saver=wf_saver)
                    else:
                        rc = await main_loop(cfg, session, tracer, task, bus=bus,
                                             cancel_check=cancel_check, harness=hrn)
                    result = {"rc": rc, "status": STATUS_BY_RC.get(rc, "unknown")}
                    if rc == 0 and after_success is not None:
                        try:
                            await after_success(session)
                        except asyncio.CancelledError:
                            pass  # stop pressed during post-processing: keep the result
                        except Exception as exc:
                            bus.emit("notice", level="warn",
                                     message="post-run hook failed: %s" % exc)
        except asyncio.CancelledError:
            # The session context has already unwound here (subprocess tree
            # reaped).  Swallow the cancellation and report a clean terminal
            # state so the web UI can start the next run immediately.
            bus.emit("notice", level="warn",
                     message="运行已取消（已提交的 Abaqus 作业不会自动终止，CAE 里仍在继续）。")
            if tracer is not None:
                tracer.summary(status="cancelled")
            result = {"rc": 130, "status": "cancelled"}
    except Exception as exc:
        bus.emit("error", where="run_agent_once", message=describe_exception(exc))
        result = {"rc": 9, "status": "error"}
    finally:
        if tracer is not None:
            tracer.close()
        if audit is not None:
            audit.close()
        bus.emit("run.finished", status=result["status"], rc=result["rc"])
    return result


# --------------------------------------------------------------------------
# entry
# --------------------------------------------------------------------------
def make_parser():
    parser = argparse.ArgumentParser(description="Minimal CAE agent (phase 3)")
    parser.add_argument("task", nargs="?", default=DEFAULT_TASK, help="natural-language task")
    parser.add_argument("--max-steps", type=int, default=None)
    parser.add_argument("--list-tools", action="store_true", help="print MCP tools and exit")
    parser.add_argument("--capabilities", action="store_true",
                        help="print the capability sheet (tools, task families, limits) "
                             "from agent/capabilities.json and exit -- offline, no bridge")
    parser.add_argument("--ping-only", action="store_true", help="ping the bridge and exit")
    parser.add_argument("--role", default=None,
                        help="harness role from harness_policy.json (default: full)")
    parser.add_argument("--spec", default=None, metavar="JSON|FILE",
                        help="task spec as inline JSON or a .json file path "
                             "(default: extract from the task text, or the 1m steel cube)")
    parser.add_argument("--engine", choices=("auto", "loop", "workflow"), default=None,
                        help="execution engine (default: env CAE_AGENT_ENGINE, else loop; "
                             "'auto' = loop when it can, otherwise the engine that owns the "
                             "task package's recipe -- the web UI's default)")
    parser.add_argument("--auto-approve", action="store_true",
                        help="workflow: approve all three human confirmation gates "
                             "automatically (regression runs)")
    parser.add_argument("--resume", default=None, metavar="RUN_DIR",
                        help="workflow: resume a checkpointed run from RUN_DIR/state.json")
    parser.add_argument("--cad", dest="cad", action="store_true", default=None,
                        help="knife 18: the SolidWorks stations (N2b health gate -> "
                             "N2c build -> N2d single-solid check) run by DEFAULT; "
                             "CAE_AGENT_CAD=0 or --no-cad turns them off and the run "
                             "falls back to scripted modelling")
    parser.add_argument("--no-cad", dest="cad", action="store_false",
                        help="force the CAD pre-stage off even if CAE_AGENT_CAD=1")
    parser.add_argument("--solve", dest="solve", action="store_true", default=None,
                        help="2026-11-25: after a turn builds and exports, import the "
                             "STEP into Abaqus 2020 and solve it with first-order "
                             "tetrahedra (C3D4).  OFF by default; CAE_AGENT_SOLVE=1 "
                             "or this flag turns it on")
    parser.add_argument("--no-solve", dest="solve", action="store_false",
                        help="force the solve stage off (the shipped default)")
    return parser


def make_cli_confirm_hook():
    """Interactive stdin confirmation for the workflow engine (knife 2, TTY only).

    Returns None when stdin is not a TTY: piped/background runs keep the
    safe-stop behaviour (no channel -> abort -> rc 5) unless --auto-approve
    is passed.  input() must not block the event loop, so the waits happen
    in the default executor thread.
    """
    if not sys.stdin.isatty():
        return None

    async def confirm_hook(point, token, title, payload, options):
        lines = (payload or {}).get("lines") or []
        opts = [str(o) for o in (options or ["approve", "abort"])]
        print("")
        print("=" * 72)
        print("[HITL-%s] %s" % (point, title))
        for ln in lines:
            print("  " + str(ln))
        print("-" * 72)
        loop = asyncio.get_running_loop()

        def ask(prompt, default):
            try:
                return input(prompt).strip()
            except EOFError:
                return default

        raw = await loop.run_in_executor(
            None, ask, "决定 [%s]（回车=abort）: " % "/".join(opts), "abort")
        decision = raw.lower()
        if decision not in opts:
            if decision in ("y", "yes") and "approve" in opts:
                decision = "approve"
            else:
                decision = "abort"
        reply = {"decision": decision, "by": "cli"}
        if decision == "revise":
            # Knife 5: the note EDITS this card, so say what to change rather than
            # describing a whole new task (that path is the same box, but it costs
            # a fresh parse and a brand-new card).
            comment = await loop.run_in_executor(
                None, ask, "批注（说清改哪个参数，例如「压力改成 5 MPa」）: ", "")
            reply["comment"] = comment
        print("[HITL-%s] -> %s" % (point, decision))
        return reply

    return confirm_hook


async def run(args) -> int:
    """CLI entry: assemble a ConsoleSink event bus and run one task."""
    if getattr(args, "capabilities", False):
        # Offline on purpose: this is the "read the manual before deciding whether
        # the job is in scope" step, so it must work with no bridge and no API key.
        # Knife 19: the answer is computed -- geometry from recipes.json, the
        # measured facts from knowledge/facts.json -- instead of being a list
        # somebody remembered to update.
        print(CAP.describe(), flush=True)
        print("", flush=True)
        print(RCP.describe(), flush=True)
        print("", flush=True)
        print(FACTS.describe(), flush=True)
        print("", flush=True)
        print("端到端就绪度（每一格都是查出来的，不是写下来的）：", flush=True)
        print(ASM.render(), flush=True)
        return 0
    cfg = load_config()
    if args.max_steps:
        cfg["max_steps"] = args.max_steps
    if args.role:
        cfg["role"] = args.role
    if args.engine:
        cfg["engine"] = args.engine
    if args.cad is not None:
        cfg["cad"] = bool(args.cad)
    if getattr(args, "solve", None) is not None:
        cfg["solve"] = bool(args.solve)
    if args.auto_approve:
        cfg["auto_approve"] = True
    else:
        cli_hook = make_cli_confirm_hook()   # interactive TTY channel (knife 2)
        if cli_hook is not None:
            cfg["confirm_hook"] = cli_hook
    if args.spec and args.resume:
        # A resumed run takes its task card from the checkpoint, and the checkpoint
        # wins.  Until knife 5 that swap was silent, so " --spec" looked applied and
        # the numbers came out of the old card -- the kind of quiet mismatch this
        # whole run was built to avoid.  Usage error, not an out-of-scope request.
        print("[fatal] --spec cannot be combined with --resume: a resumed run uses "
              "the task card frozen in the checkpoint. Start a NEW run to change "
              "parameters.", flush=True)
        return 3
    if args.resume:
        rdir = Path(args.resume)
        if not (rdir / "state.json").is_file():
            print("[fatal] --resume: no state.json under %s" % rdir.as_posix(), flush=True)
            return 3
        cfg["run_dir"] = rdir
        cfg["resume_state"] = True
        cfg["engine"] = "workflow"
    if args.spec:
        try:
            spec, warns = TS.load_spec_arg(args.spec)
        except (ValueError, OSError) as exc:
            print("[fatal] --spec: %s" % exc, flush=True)
            return 3
        cfg["spec_raw"] = spec
        for w in warns:
            print("[spec] warning: %s" % w, flush=True)
    if not args.list_tools and not args.ping_only and not cfg["api_key"]:
        print("[fatal] CAE_AGENT_LLM_API_KEY is not set (env or agent/.env.local)", flush=True)
        return 3

    cfg["run_dir"].mkdir(parents=True, exist_ok=True)
    if args.list_tools or args.ping_only:
        async with open_mcp_session(cfg) as session:
            if args.list_tools:
                for tool in await list_tools(session):
                    print("* %s  -- %s" % (tool.name, (tool.description or "").splitlines()[0][:90]))
                return 0
            if not await smoke_ping(session):
                print("[fatal] Abaqus bridge not reachable at 127.0.0.1:48152", flush=True)
                return 2
            print("[init] bridge alive", flush=True)
            return 0

    bus = EventBus("cli_%s" % time.strftime("%Y%m%d_%H%M%S"))
    bus.subscribe(ConsoleSink())
    result = await run_agent_once(cfg, bus, args.task)
    return result["rc"]


def main() -> int:
    try:
        return asyncio.run(run(make_parser().parse_args()))
    except KeyboardInterrupt:
        return 130
    except asyncio.CancelledError:
        return 130


if __name__ == "__main__":
    sys.exit(main())
