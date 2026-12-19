#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The endpoint the person picks in the web UI, as a file instead of an env var.

Why a file and not more env vars
--------------------------------
2026-11-23, the user's ask: "对话框旁边加一个模型设置，用户可以自定义接入任何
大模型 api，默认的话是现在用的这个".  The running server was launched by
``run_webui.cmd`` before the user touched anything, so an env var cannot change
it without a restart -- and a restart throws away the session the person is in
the middle of.  A small JSON file is read on EVERY ``load_config()``, so a
change in the page takes effect on the next turn.

Precedence
----------
file > environment > ``DEFAULTS``.  That is the opposite of the usual
"env wins" rule on purpose: the file only exists because somebody clicked
something, while ``.env.local`` is the machine's standing config.

What is never done here
-----------------------
* The key is never returned to a browser: ``public()`` reports only whether one
  is set.  A page that could read the key would leak it to any JS on the box.
* The key is never logged or printed.
* The file is gitignored.  ``CAE_AGENT_MODEL_SETTINGS`` points a test at a
  temporary path so a selftest never touches the real one.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_PATH = HERE / "model_settings.json"

#: The three fields a person can set.  ``api_key`` empty means "keep what is
#: already configured" -- the page shows a "已保存" hint instead of the key, so
#: the field arrives empty unless the person deliberately types a new one.
FIELDS = ("base_url", "model", "api_key")


def path() -> Path:
    return Path(os.environ.get("CAE_AGENT_MODEL_SETTINGS") or DEFAULT_PATH)


def load() -> dict:
    """The saved settings; ``{}`` when nobody has saved any (the normal case).

    A malformed file is NOT an error the caller has to handle: it falls back to
    ``{}`` so a half-written file can never stop a build.  The bad file is left
    on disk (nothing here deletes a person's file).
    """
    p = path()
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: str(data[k]) for k in FIELDS
            if isinstance(data.get(k), str) and data.get(k).strip()}


def save(settings: dict) -> dict:
    """Merge ``settings`` into the file and return what is now stored.

    Only non-empty values overwrite: the page sends the key field empty when the
    person did not retype it, and an empty submit must not wipe a working key.
    """
    p = path()
    cur = load()
    for key in FIELDS:
        value = settings.get(key)
        if value is None:
            continue
        value = str(value).strip()
        if not value:
            continue
        cur[key] = value
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.next")
    tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(str(tmp), str(p))
    return cur


def public() -> dict:
    """What the PAGE may see: the endpoint and model, and whether a key is set."""
    cur = load()
    return {"base_url": cur.get("base_url") or "",
            "model": cur.get("model") or "",
            "has_key": bool(cur.get("api_key"))}


def clear() -> None:
    """Forget the saved endpoint and fall back to env/DEFAULTS.

    ``unlink(missing_ok=True)`` -- a missing file is already the desired state.
    """
    p = path()
    try:
        p.unlink()
    except FileNotFoundError:
        pass
