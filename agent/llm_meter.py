#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""How big was the model request, and how much room is there?

Why this is a module and not two lines in the web server
--------------------------------------------------------
Two facts must not be invented:

  * **the absolute size** -- "how much text did this run actually send".  It is
    measured where the call is made (``cae_agent.llm_chat``), because that is the
    only place that has the messages.
  * **the denominator** -- how many tokens the model's window holds.  The repo has
    never known this number, and guessing it from a model name is exactly the kind
    of plausible-but-wrong value this project keeps deleting.  So it comes from an
    explicit environment variable (``CAE_AGENT_CONTEXT_WINDOW``); when it is not
    set there is no percentage at all, and the UI shows the absolute number only.

The engine makes ONE OR TWO calls per run (spec extraction, and an annotation
patch if a reviewer sends one back), so "context used" here is not a growing chat
log -- it is the size of that single request.  The ring that reads this says so
rather than implying a conversation is filling up.

Token counts deliberately do NOT live here: ``cae_agent.USAGE`` already counts
them, and a second counter would be a second answer.  ``meter()`` takes that dict
as an argument.
"""

from __future__ import annotations

import os

#: Environment variable that names the window size, in tokens.  Unset -> no
#: percentage anywhere in the product.  Never derived from the model name.
WINDOW_ENV = "CAE_AGENT_CONTEXT_WINDOW"

#: Characters of the messages this process sent (largest and most recent).
CHARS = {"largest": 0, "last": 0, "calls": 0}


def reset():
    CHARS.update({"largest": 0, "last": 0, "calls": 0})


def note_request(chars):
    """Record the size of one outgoing request, in characters.  Never raises."""
    try:
        chars = int(chars or 0)
    except (TypeError, ValueError):
        chars = 0
    CHARS["calls"] = int(CHARS.get("calls") or 0) + 1
    CHARS["last"] = chars
    CHARS["largest"] = max(int(CHARS.get("largest") or 0), chars)


def window():
    """The configured window size in tokens, or None when nobody configured one."""
    raw = str(os.environ.get(WINDOW_ENV) or "").strip()
    if not raw:
        return None
    try:
        value = int(float(raw))
    except ValueError:
        return None
    return value if value > 0 else None


def meter(usage=None, model=None):
    """The block the web UI reads.  ``pct`` is None unless a window is configured."""
    usage = usage or {}
    win = window()
    try:
        used = int(usage.get("prompt_tokens") or 0)
    except (TypeError, ValueError):
        used = 0
    pct = None
    if win:
        pct = max(0.0, min(100.0, 100.0 * used / float(win)))
    return {
        "calls": int(CHARS.get("calls") or 0),
        # Characters measured where the request was built.  Always present.
        "request_chars": int(CHARS.get("largest") or 0),
        "request_chars_last": int(CHARS.get("last") or 0),
        "prompt_tokens": used,
        "completion_tokens": int(usage.get("completion_tokens") or 0),
        "model": model,
        # The denominator, and where it came from.  A percentage without a
        # declared denominator is a made-up number.
        "window_tokens": win,
        "window_source": ("env:%s" % WINDOW_ENV) if win else None,
        "pct": pct,
        "note": None if win else ("窗口大小未配置（%s），只报绝对值，不画百分比"
                                  % WINDOW_ENV),
    }
