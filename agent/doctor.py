# -*- coding: utf-8 -*-
"""Setup check for a fresh clone: what is missing, and the command that fixes it.

Why this exists
---------------
A clone of this repo is code, not an installation.  Three things live outside
it and each one fails differently when absent:

  * an OpenAI-compatible LLM endpoint + key   (a 401 or an empty URL)
  * the Abaqus MCP server, in its own venv    (FileNotFoundError deep in stdio)
  * the SolidWorks MCP server, in its own venv(only used by the modelling UI)

Each failure used to surface as a sentence that described the symptom
("规划站失败", "校核失败") and sent the reader looking at geometry.  This module
answers the actual question -- is the machine set up -- in one place, and it is
local only: no network or SolidWorks; a bounded native verifier subprocess probes OCCT.  ``GET /api/doctor`` serves it;
``python runs/doctor.py`` prints it.
"""
from __future__ import annotations

from pathlib import Path


def _exists(path) -> bool:
    try:
        return bool(path) and Path(str(path)).exists()
    except (OSError, ValueError):
        return False


def _check(ok, label, detail, fix=None, blocking=True):
    # A green row carries no fix: the action text is only there to be pasted
    # when something is missing, and a page that shows "how to set up" next to
    # a ticked item reads like the setup is still pending.
    return {"ok": bool(ok), "label": label, "detail": detail,
            "fix": fix if not ok else None, "blocking": bool(blocking)}


#: The packages this repo imports directly (requirements.txt).  The doctor
#: checks them FIRST, because on a bare clone they are the reason nothing else
#: can even be inspected -- `import cae_agent` dies on httpx before this file
#: gets a chance to say anything useful.
REQUIRED = ("httpx", "mcp", "starlette", "uvicorn", "sse_starlette")


def missing_deps():
    """[(module, ImportError text)] for each required package that is absent."""
    import importlib
    out = []
    for name in REQUIRED:
        try:
            importlib.import_module(name)
        except Exception as exc:            # noqa: BLE001
            out.append((name, "%s: %s" % (type(exc).__name__, exc)))
    return out


def report_without_config(deps):
    """The answer when the config cannot even be loaded.

    ``runs/doctor.py`` calls this when ``import cae_agent`` raises -- which on a
    fresh clone it does, with ModuleNotFoundError: httpx.  Reporting that as
    "the check crashed" would be true and useless; this says which packages are
    missing and the one command that installs them.
    """
    rows = []
    for name, err in deps:
        rows.append(_check(
            False, "依赖 %s" % name, err,
            fix="pip install -r requirements.txt   （或逐个：pip install %s）"
                % name,
        ))
    if not deps:
        rows.append(_check(
            False, "配置", "依赖都在，但 cae_agent 仍然导入失败（见控制台的堆栈）",
            fix="把上面的堆栈发出来；这可能是代码问题，不是环境问题",
        ))
    return {"ok": False,
            "blocking_failures": [r["label"] for r in rows],
            "rows": rows,
            "needs": "pip install -r requirements.txt"}


def report(cfg) -> dict:
    """Every setup fact a person needs, in the order they need it.

    ``cfg`` is ``cae_agent.load_config()``.  Each row is
    ``{ok, label, detail, fix, blocking}``; ``fix`` is a copy-pasteable action
    and is present only when the row is not ok.
    """
    rows = []

    # ---- 1. the model endpoint -------------------------------------------
    base_url = str(cfg.get("base_url") or "").strip()
    rows.append(_check(
        bool(base_url),
        "LLM 端点",
        base_url or "未配置（DEFAULTS 为空，需要环境变量或页面里的 模型设置）",
        fix="运行 python configure.py（推荐，会逐项验证并写 config.local.json），"
            "或在页面「模型设置」里填；命令行等价写法："
            "CAE_AGENT_LLM_BASE_URL=https://你的网关/v1",
    ))
    rows.append(_check(
        bool(str(cfg.get("api_key") or "").strip()),
        "LLM key",
        "已配置" if str(cfg.get("api_key") or "").strip() else "未配置",
        fix="运行 python configure.py 填 key（写在 config.local.json 里，"
            "该文件已在 .gitignore 里），或设 CAE_AGENT_LLM_API_KEY=sk-...",
    ))

    # ---- 2. the Abaqus MCP server ----------------------------------------
    server_py = cfg.get("server_py") or ""
    server_python = cfg.get("server_python") or ""
    rows.append(_check(
        _exists(server_py),
        "Abaqus MCP 服务",
        Path(server_py).as_posix() if server_py else "未配置",
        fix="clone github.com/Cai-aa/CAE-Agent-Hub，然后运行 python configure.py "
            "填它的路径（也可设 CAE_AGENT_ABAQUS_REPO=该目录），再在 "
            "MCP/Abaqus*(2020) 里建 venv",
    ))
    rows.append(_check(
        _exists(server_python),
        "Abaqus MCP 的 venv",
        Path(server_python).as_posix() if server_python else "未配置",
        fix="在 MCP/Abaqus*(2020) 目录里（它用 pyproject.toml，不是 requirements）："
            "py -m venv .venv && .venv\\Scripts\\python -m pip install -e .",
    ))

    # ---- 3. the SolidWorks MCP server (needed only for modelling) --------
    cad_py = cfg.get("cad_server_py") or ""
    rows.append(_check(
        _exists(cad_py),
        "SolidWorks MCP 服务",
        Path(cad_py).as_posix() if cad_py else "未配置",
        fix="clone github.com/alisamsam/solidworks-mcp，然后运行 python "
            "configure.py 填它的路径（也可设 CAE_AGENT_SW_REPO=该目录），"
            "并建 .venv 装 requirements.txt",
        blocking=False,
    ))

    # OCCT is intentionally in a separate interpreter/venv.  A successful
    # import checks native DLL loading, without opening CAD or sending requests.
    from step_handover import run_verifier
    probe = run_verifier()
    rows.append(_check(
        probe.get('ok') is True and probe.get('backend') == 'occt',
        'STEP 独立几何验证器',
        ('OCCT %s (%s)' % (probe.get('version'), probe.get('python'))) if probe.get('ok') else str(probe.get('error')),
        fix='运行 setup-step.cmd（需要 64 位 Python 3.13），或设置 CAE_AGENT_STEP_PY 指向已安装 requirements-step.txt 的解释器',
        blocking=_exists(cad_py),
    ))

    # ---- 4. the things that make the pipeline keep its promises ----------
    rows.append(_check(
        True,
        "求解段开关",
        "开（CAE_AGENT_SOLVE=1）" if cfg.get("solve") else
        "关（默认；页面里勾「求解」才跑 Abaqus）",
        blocking=False,
    ))

    blocking_bad = [r for r in rows if r["blocking"] and not r["ok"]]
    return {
        "ok": not blocking_bad,
        "blocking_failures": [r["label"] for r in blocking_bad],
        "rows": rows,
    }


def render(res) -> str:
    """The report as plain text, for a terminal or a log."""
    lines = ["CAE agent 环境检查", ""]
    for row in res["rows"]:
        mark = "ok  " if row["ok"] else ("FAIL" if row["blocking"] else "warn")
        lines.append("%-5s %-18s %s" % (mark, row["label"], row["detail"]))
        if row.get("fix") and not row["ok"]:
            lines.append("      -> %s" % row["fix"])
    lines.append("")
    if res["ok"]:
        lines.append("一切就绪：可以打开页面建模/求解了。")
    else:
        lines.append("还差 %d 项（见上面的 FAIL 行）：%s"
                     % (len(res["blocking_failures"]),
                        "、".join(res["blocking_failures"])))
    return "\n".join(lines)
