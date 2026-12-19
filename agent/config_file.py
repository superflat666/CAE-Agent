# -*- coding: utf-8 -*-
"""One settings file a person can write, read by everything else as env vars.

Why this exists
---------------
2026-12-08, the user's ask: a clone should not carry the author's endpoint or
drive letters; instead there should be a program a person runs to say where
things are.  Until now the only channels were ``agent/.env.local`` (hand-edited
KEY=VALUE) and the page's 模型设置 (LLM only).  Neither covers the MCP server
locations, and a stranger does not know the variable names.

So: ``config.local.json`` at the repo root, written by ``configure.py``, and
injected here as ``os.environ.setdefault``.  Every existing reader
(``cae_agent.load_config``, ``doctor``, ``start.cmd``, the solve stage) already
consults the environment, so one injection point configures all of them and no
caller had to learn a second mechanism.

Precedence, and why it is this order
------------------------------------
    page 模型设置  >  real environment  >  config.local.json  >  DEFAULTS

* The page file wins because it only exists because somebody clicked 保存 in
  this session.
* A real environment variable beats the file because that is how a launcher,
  a CI job or an A/B override a checkout without editing it -- and because
  ``setdefault`` cannot clobber what is already there.
* The file beats DEFAULTS because that is its entire purpose.

What is never done here
-----------------------
* Nothing is written.  Reading config must not modify a checkout.
* The API key is not echoed anywhere; ``summary()`` reports only whether one
  is present.
* A malformed file is not an error: it is reported by ``problems()`` so the
  doctor can name the line, and the pipeline keeps running on defaults.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

#: Overridable so a test never touches the real file.
ENV_PATH = "CAE_AGENT_CONFIG_FILE"
DEFAULT_NAME = "config.local.json"

#: Settings file key -> environment variable the rest of the code reads.
#: Keep this table the ONLY place the mapping exists; a second copy is how the
#: doctor and the pipeline start disagreeing about what "configured" means.
MAP = {
    "llm_base_url": "CAE_AGENT_LLM_BASE_URL",
    "llm_model": "CAE_AGENT_LLM_MODEL",
    "llm_api_key": "CAE_AGENT_LLM_API_KEY",
    "abaqus_repo": "CAE_AGENT_ABAQUS_REPO",
    "solidworks_repo": "CAE_AGENT_SW_REPO",
    "abaqus_bat": "CAE_AGENT_ABAQUS_BAT",
    "run_dir": "CAE_AGENT_RUN_DIR",
    "python": "CAE_AGENT_PY",
}

#: What each key means, in the words a stranger needs.  ``configure.py`` prints
#: this as the prompt text and the README table is generated from it, so the
#: explanation cannot drift from the writer.
HELP = {
    "llm_base_url": ("OpenAI-compatible endpoint", "例如 https://api.openai.com/v1"),
    "llm_model": ("model name", "例如 gpt-4o-mini / deepseek-chat"),
    "llm_api_key": ("API key (stored locally, never printed)",
                    "sk-..."),
    "abaqus_repo": ("path to the CAE-Agent-Hub checkout",
                    r"例如 C:\Users\you\Desktop\CAE-Agent-Hub-main\CAE-Agent-Hub-main"),
    "solidworks_repo": ("path to the solidworks-mcp checkout",
                        r"例如 C:\Users\you\Desktop\Solidworks-MCP-main\Solidworks-MCP-main"),
    "abaqus_bat": ("Abaqus launcher (optional, auto-detected)", ""),
    "run_dir": ("where run artefacts go (optional)", "默认 runs/"),
    "python": ("interpreter for the MCP servers (optional)", ""),
}


def path() -> Path:
    """The settings file this checkout uses."""
    return Path(os.environ.get(ENV_PATH) or (ROOT / DEFAULT_NAME))


def load():
    """``(data, problems)``.  ``data`` is ``{}`` when there is no file.

    Malformed JSON is reported, not raised: a half-written file must not stop
    a build, and the person needs to be told which line to fix.
    """
    p = path()
    if not p.is_file():
        return {}, []
    try:
        raw = p.read_text(encoding="utf-8")
    except OSError as exc:
        return {}, ["%s: %s" % (p.name, exc)]
    try:
        data = json.loads(raw)
    except ValueError as exc:
        return {}, ["%s 不是合法 JSON：%s" % (p.name, exc)]
    if not isinstance(data, dict):
        return {}, ["%s 的顶层必须是一个对象" % p.name]
    problems = []
    unknown = sorted(set(data) - set(MAP))
    if unknown:
        problems.append("%s 里有未知键：%s（会被忽略）"
                        % (p.name, "、".join(unknown)))
    return data, problems


def clean(data):
    """Only the known keys, only non-empty strings, values stripped."""
    out = {}
    for key in MAP:
        val = data.get(key)
        if val is None:
            continue
        val = str(val).strip()
        if val:
            out[key] = val
    return out


def apply(environ=None):
    """Inject the file into the environment.  Returns the keys applied.

    ``setdefault``, never assignment: a real environment variable is a
    deliberate override and must survive.
    """
    env = os.environ if environ is None else environ
    data, _problems = load()
    applied = []
    for key, value in clean(data).items():
        env_name = MAP[key]
        if env_name not in env:
            env[env_name] = value
            applied.append(env_name)
    return applied


def save(settings):
    """Write the settings file, merging into what is already there.

    An empty value deletes the key rather than blanking it: the wizard sends
    "" for "leave as is", and a file that stores ``"llm_api_key": ""`` would
    look configured to anyone reading it.
    """
    p = path()
    cur, _ = load()
    cur = dict(cur)
    for key in MAP:
        if key not in settings:
            continue
        value = str(settings[key] or "").strip()
        if value:
            cur[key] = value
        else:
            cur.pop(key, None)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.next")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(str(tmp), str(p))
    return cur


def summary():
    """What is configured, safe to print.  The key is reduced to a boolean."""
    data, _ = load()
    data = clean(data)
    return {"path": str(path()),
            "present": path().is_file(),
            "llm_base_url": data.get("llm_base_url", ""),
            "llm_model": data.get("llm_model", ""),
            "has_key": bool(data.get("llm_api_key")),
            "abaqus_repo": data.get("abaqus_repo", ""),
            "solidworks_repo": data.get("solidworks_repo", "")}


def template():
    """The file a person would hand-edit, with every key present and blank."""
    return {"_comment": "由 configure.py 生成；也可以照这个格式手写。"
                        "此文件已在 .gitignore 里，不会被提交。",
            **{key: "" for key in MAP}}
