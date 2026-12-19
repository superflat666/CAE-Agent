# -*- coding: utf-8 -*-
"""Close every SolidWorks document, for real, and verify.

The user's rule: too many open windows hang SolidWorks.  Thirty documents left
open is what turned probe_api_sig9's five cut attempts into
"-2147352567 发生意外 / 内部应用程序出错", so this script has to prove the
window list is empty before a heavy probe starts.

``sw.GetDocuments`` is a property (a tuple), not a method, and
``CloseAllDocuments`` needs its force flag.  Both are tried, then the doc list
is re-read and printed -- "after: []" is the only pass.

Run:  sh runs/run_probe.sh runs/sw_close_all.py
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, "<repo>/agent")
import cae_agent as A          # noqa: E402
import cad_stage as CAD        # noqa: E402
from mcp import ClientSession, StdioServerParameters   # noqa: E402
from mcp.client.stdio import stdio_client              # noqa: E402

LIST = r"""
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
"""

CLOSE = r"""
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
"""


async def main():
    cfg = A.load_config()
    params = StdioServerParameters(command=cfg["cad_server_python"],
                                   args=[cfg["cad_server_py"]],
                                   env=dict(os.environ))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            await CAD._call(s, "connect_solidworks", {}, timeout=300)
            for round_ in range(3):
                before = await CAD._kernel(s, LIST, timeout=300)
                titles = (before.get("data") or {}).get("titles") or []
                print("round %d: %d open %s"
                      % (round_, len(titles), titles[:6]), flush=True)
                if not titles:
                    break
                k = await CAD._kernel(s, CLOSE, timeout=300)
                print("   close ->", json.dumps(k.get("data")
                                                or k.get("error"),
                                                ensure_ascii=False)[:200],
                      flush=True)
            after = await CAD._kernel(s, LIST, timeout=300)
            print("after:", json.dumps((after.get("data") or {}).get("titles"),
                                       ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())
