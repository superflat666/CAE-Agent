# -*- coding: utf-8 -*-
"""SolidWorks document hygiene for long batches -- import-safe, no side effects.

Why a module and not a call into runs/sw_close_all.py: that script is a
__main__ program (it opens its own stdio session when run), and the batch needs
the same kernels BETWEEN cases inside its own session.  The two kernel strings
are copied here verbatim from runs/sw_close_all.py (LIST / CLOSE) and driven
through cad_stage._kernel, which is the same call the runner uses.

The measured reason this exists (agent/probe_hygiene.py header): with about
9-10 documents open, EVERY SaveAs3 starts failing with "another document owns
the file name".  A 100-case batch with keep_open=True -- the shipping default --
would hit that within the first ten cases unless documents are closed between
them.

Nothing here kills a process.  Restarting SolidWorks is reported, never done.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import cad_stage as CAD          # noqa: E402

#: sw.GetDocuments is a PROPERTY returning a tuple on this build (SW-039:
#: calling it raises "'tuple' object is not callable"), hence callable().
LIST_CODE = r'''
import json as _j
_o = {"titles": []}
try:
    _docs = sw.GetDocuments
    if callable(_docs):
        _docs = _docs()
    for _d in (_docs or ()):
        try:
            _t = getattr(_d, "GetTitle", None)
            _o["titles"].append(str(_t() if callable(_t) else _t))
        except Exception:
            pass
except Exception as _e:
    _o["err"] = type(_e).__name__ + ": " + str(_e)[:200]
result = _j.dumps(_o)
'''

CLOSE_CODE = r'''
import json as _j
_o = {"method": None, "n_before": 0, "err": None}
try:
    _docs = sw.GetDocuments
    if callable(_docs):
        _docs = _docs()
    _o["n_before"] = len(_docs or ())
    try:
        sw.CloseAllDocuments(True)
        _o["method"] = "CloseAllDocuments(True)"
    except Exception as _e:
        _o["method"] = "CloseAllDocuments failed: " + str(_e)[:120]
        for _d in (_docs or ()):
            try:
                _t = getattr(_d, "GetTitle", None)
                sw.CloseDoc(str(_t() if callable(_t) else _t))
            except Exception:
                pass
except Exception as _e:
    _o["err"] = type(_e).__name__ + ": " + str(_e)[:250]
result = _j.dumps(_o)
'''


async def inventory(session):
    """The titles of every open document.  "after: []" is the only pass."""
    k = await CAD._kernel(session, LIST_CODE, timeout=180)
    data = (k.get("data") or {}) if k.get("ok") else {}
    return {"ok": bool(k.get("ok")) and not data.get("err"),
            "titles": list(data.get("titles") or []),
            "error": data.get("err") or k.get("error")}


async def close_all(session, rounds=3):
    """Close every document and PROVE the list came back empty.

    Three rounds is what runs/sw_close_all.py does: SolidWorks occasionally
    refuses the first CloseAllDocuments while a feature is still rebuilding,
    and the second round takes it.  A round that closes nothing is not retried
    a fourth time -- the caller gets ``ok=False`` and escalates.
    """
    history = []
    titles = None
    for i in range(max(1, int(rounds))):
        before = await inventory(session)
        k = await CAD._kernel(session, CLOSE_CODE, timeout=300)
        data = (k.get("data") or {}) if k.get("ok") else {}
        after = await inventory(session)
        history.append({"round": i, "before": len(before["titles"]),
                        "method": data.get("method"),
                        "after": len(after["titles"]),
                        "still_open": after["titles"][:6]})
        titles = after["titles"]
        if not titles:
            return {"ok": True, "history": history, "titles": [],
                    "leaked": []}
    return {"ok": False, "history": history, "titles": titles or [],
            "leaked": list(titles or [])}


def health(result, max_open=2):
    """A one-line verdict for the batch report.

    ``max_open=2`` rather than 0 for the HEALTH CHECK only: the run's own
    just-closed document sometimes lingers in GetDocuments for a moment on this
    build.  The batch still reports the exact titles so nothing hides.
    """
    n = len(result.get("titles") or [])
    return {"ok": bool(result.get("ok")) or n <= int(max_open),
            "open": n, "titles": list(result.get("titles") or [])[:6],
            "verdict": ("clean" if n == 0 else
                        "closed, %d lingering" % n if n <= int(max_open) else
                        "%d documents still open -- SaveAs3 will start failing"
                        % n)}


#: sw.ExitApp() -- measured 2026-11-18 (runs/probe_sw_restart.json): it exists,
#: returns without raising, and the process is gone within ~18 s.
EXIT_APP_CODE = '''
import json as _j
_o = {"called": False, "err": None}
try:
    _o["called"] = True
    sw.ExitApp()
except Exception as _e:
    _o["err"] = type(_e).__name__ + ": " + str(_e)[:200]
result = _j.dumps(_o)
'''


def _sw_pids():
    """PIDs of SLDWORKS.exe via tasklist (no psutil on this box)."""
    import subprocess
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq SLDWORKS.exe",
                              "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, errors="replace")
    except OSError:
        return None
    pids = []
    for line in (out.stdout or "").splitlines():
        parts = [x.strip('"') for x in line.split('","')]
        if parts and parts[0].lower().startswith("sldworks"):
            pids.append(parts[1])
    return pids


async def restart(session, wait_gone=120, connect_timeout=600):
    """Quit SolidWorks and let the MCP server bring it back.  Measured safe.

    Returns {"ok", "why", "exit", "died_after_s", "relaunch_s"}.  ok is False --
    and the batch keeps going on the existing process -- when anything does not
    hold: documents open, ExitApp refused, the process survived, or the reconnect
    failed.  Nothing here kills a process.
    """
    import asyncio as _aio
    import time as _time

    inv = await inventory(session)
    if inv["titles"]:
        return {"ok": False, "exit": None, "died_after_s": None,
                "relaunch_s": None,
                "why": "%d document(s) still open: %s"
                       % (len(inv["titles"]), inv["titles"][:3])}

    k = await CAD._kernel(session, EXIT_APP_CODE, timeout=180)
    data = (k.get("data") or {}) if k.get("ok") else {}
    if not data.get("called") or data.get("err"):
        return {"ok": False, "exit": data, "died_after_s": None,
                "relaunch_s": None,
                "why": "ExitApp did not run: %s"
                       % (data.get("err") or k.get("error"))}

    t0 = _time.time()
    pids = _sw_pids()
    while pids and (_time.time() - t0) < float(wait_gone):
        await _aio.sleep(2.0)
        pids = _sw_pids()
    died = round(_time.time() - t0, 1)
    if pids is None:
        return {"ok": False, "exit": data, "died_after_s": None,
                "relaunch_s": None,
                "why": "could not read the process list to confirm the exit"}
    if pids:
        # Deliberately NOT escalated to a kill: an automation that force-kills
        # the user's CAD is not one this project should own.
        return {"ok": False, "exit": data, "died_after_s": None,
                "relaunch_s": None,
                "why": "SolidWorks is still running (%s) after ExitApp -- ask "
                       "for a manual restart" % pids}

    t0 = _time.time()
    r = await CAD._call(session, "connect_solidworks", {},
                        timeout=float(connect_timeout))
    relaunch = round(_time.time() - t0, 1)
    if not r.get("ok"):
        return {"ok": False, "exit": data, "died_after_s": died,
                "relaunch_s": relaunch,
                "why": "reconnect after the restart failed: %s"
                       % (r.get("error") or r.get("data"))}
    return {"ok": True, "exit": data, "died_after_s": died,
            "relaunch_s": relaunch,
            "why": "quit, process gone in %.0fs, back in %.1fs"
                   % (died, relaunch)}
