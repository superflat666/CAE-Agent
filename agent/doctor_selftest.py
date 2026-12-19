# -*- coding: utf-8 -*-
"""Offline checks for the setup doctor.

The doctor is the first thing a stranger runs on a fresh clone, so it must be
right on the machine that is NOT set up.  These pin:

  * an empty base_url / api_key / missing MCP paths are BLOCKING failures and
    carry a copy-pasteable fix, not just a complaint;
  * a present SolidWorks MCP is only a warning (the modelling UI needs it, the
    solve pipeline does not);
  * the doctor itself is pure -- importing and calling it touches no network.
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "agent"))

from unittest.mock import patch
import step_handover as HO
import doctor as DOC  # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if ok else "FAIL", name,
                         ("  <- %s" % (detail,)) if detail and not ok else ""))


def main():
    empty = {"base_url": "", "api_key": "", "server_py": "/nope/mcp_server.py",
             "server_python": "/nope/python.exe", "cad_server_py": "/nope/sw.py",
             "solve": False}
    with patch.object(HO, "run_verifier", return_value={"ok": False, "error":"missing OCP"}):
        res = DOC.report(empty)
    check("a bare clone is NOT ok", res["ok"] is False, res)
    labels = res["blocking_failures"]
    check("the endpoint is a blocking failure", "LLM 端点" in labels, labels)
    check("the key is a blocking failure", "LLM key" in labels, labels)
    check("the Abaqus MCP server is a blocking failure",
          "Abaqus MCP 服务" in labels, labels)
    check("the Abaqus venv is a blocking failure",
          "Abaqus MCP 的 venv" in labels, labels)
    check("a missing SolidWorks MCP is only a warning",
          "SolidWorks MCP 服务" not in labels, labels)

    rows = {r["label"]: r for r in res["rows"]}
    check("every failing row carries a fix",
          all(r["fix"] for r in res["rows"] if not r["ok"]),
          [r["label"] for r in res["rows"] if not r["ok"] and not r["fix"]])
    check("the endpoint fix names the env var",
          "CAE_AGENT_LLM_BASE_URL" in (rows["LLM 端点"]["fix"] or ""),
          rows["LLM 端点"].get("fix"))
    check("the Abaqus fix names the upstream repo",
          "CAE-Agent-Hub" in (rows["Abaqus MCP 服务"]["fix"] or ""),
          rows["Abaqus MCP 服务"].get("fix"))
    check("the SolidWorks fix names the upstream repo",
          "solidworks-mcp" in (rows["SolidWorks MCP 服务"]["fix"] or ""),
          rows["SolidWorks MCP 服务"].get("fix"))

    # A fully configured machine reads as ready, and its rows carry no fix.
    ready = {"base_url": "http://example.invalid/v1", "api_key": "sk-x",
             "server_py": __file__, "server_python": __file__,
             "cad_server_py": __file__, "solve": True}
    with patch.object(HO, "run_verifier", return_value={"ok": True, "backend":"occt", "version":"test"}):
        res2 = DOC.report(ready)
    with patch.object(HO, "run_verifier", return_value={"ok": False, "error":"missing OCP"}):
        missing = DOC.report(ready)
    check("configured CAD with missing verifier is blocked", "STEP 独立几何验证器" in missing["blocking_failures"])
    check("a configured machine is ok", res2["ok"] is True, res2)
    check("no fix text on a green row",
          all(not r.get("fix") for r in res2["rows"] if r["ok"]), res2["rows"])

    text = DOC.render(res)
    check("the text report says how many are missing", "还差 4 项" in text, text)
    check("the text report shows the fix under a FAIL line",
          "-> 运行 python configure.py" in text, text)
    check("the ready report says so", "一切就绪" in DOC.render(res2))

    # A bare clone cannot even import cae_agent (httpx is missing), and the
    # first command a stranger types is `python runs/doctor.py`.  That path must
    # name the packages and the install command, not raise.
    bare = DOC.report_without_config(
        [("httpx", "ModuleNotFoundError: No module named 'httpx'")])
    check("a bare clone's doctor is not ok", bare["ok"] is False, bare)
    check("...it names the missing package", "依赖 httpx" in bare["blocking_failures"],
          bare["blocking_failures"])
    check("...and the one command that fixes it",
          "pip install -r requirements.txt" in DOC.render(bare), DOC.render(bare))
    with_deps = DOC.report_without_config([])
    check("imports that fail WITH deps present are not blamed on pip",
          "代码问题" in DOC.render(with_deps), DOC.render(with_deps))

    print()
    print("%d ok, %d failed" % (len(PASS), len(FAIL)))
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
