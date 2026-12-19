#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-time setup.  Writes ``config.local.json`` -- the only file you edit.

Run it once after cloning:

    python configure.py

It asks for four things (the LLM endpoint, the model name, the key, and the
two MCP checkout paths), checks each one as it goes, and writes a single
gitignored JSON file.  Nothing else in the repo needs editing: every module
reads the environment, and ``agent/config_file.py`` injects this file there.

    python configure.py --check     show what is configured, change nothing
    python configure.py --test      also send one real request to the endpoint
    python configure.py --reset     forget everything (deletes the file)

Why a program and not a README table
------------------------------------
A stranger does not know that the Abaqus MCP directory has full-width
parentheses in its name, that its venv installs with ``pip install -e .``
while the other one uses ``requirements.txt``, or which of the twelve
CAE_AGENT_* variables matter.  A wizard can check each answer and re-ask with
the measured reason instead of leaving a typo to fail an hour later inside
stdio.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "agent"))

import config_file as CF  # noqa: E402


# --------------------------------------------------------------------------
# small terminal helpers
# --------------------------------------------------------------------------
def _ask(prompt, default=""):
    """One line of input; an empty answer keeps ``default``."""
    suffix = " [%s]" % default if default else ""
    try:
        raw = input("%s%s: " % (prompt, suffix)).strip()
    except EOFError:
        raise SystemExit("\n(输入结束，已保存输入过的项)")
    return raw or default


def _ask_secret(prompt):
    """The key: not echoed when a real terminal is attached.

    ``sys.stdin.isatty()`` is checked FIRST.  getpass on Windows can block
    waiting for a console even when stdin is a redirected file, which is how
    this wizard hung the first time it was driven from a pipe.
    """
    import sys as _sys
    if not _sys.stdin.isatty():
        return _ask(prompt)
    try:
        import getpass
        return getpass.getpass("%s: " % prompt).strip()
    except (ImportError, EOFError, KeyboardInterrupt):
        return _ask(prompt)


def _yes(prompt, default=True):
    d = "Y/n" if default else "y/N"
    try:
        raw = input("%s [%s]: " % (prompt, d)).strip().lower()
    except EOFError:
        return default
    if not raw:
        return default
    return raw.startswith("y")


# --------------------------------------------------------------------------
# probes
# --------------------------------------------------------------------------
def probe_endpoint(base_url, model, api_key, timeout=20.0):
    """Send one minimal chat request.  Returns ``(ok, detail)``.

    Two requests at most: if the endpoint refuses ``/chat/completions`` the
    detail says so -- an endpoint that answers ``/models`` but not chat is a
    real and confusing failure (the URL is a gateway root, not the v1 API).
    """
    try:
        import httpx
    except ImportError:
        return False, "httpx 没装（pip install -r requirements.txt）"
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url = url + "/chat/completions"
    body = {"model": model, "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 4, "temperature": 0}
    headers = {"Authorization": "Bearer %s" % api_key} if api_key else {}
    try:
        with httpx.Client(timeout=timeout) as cli:
            resp = cli.post(url, json=body, headers=headers)
    except Exception as exc:                    # noqa: BLE001
        return False, "%s: %s" % (type(exc).__name__, exc)
    if resp.status_code == 200:
        try:
            data = resp.json()
        except ValueError:
            return False, "200 但返回的不是 JSON（URL 可能指向网页）"
        if data.get("choices"):
            return True, "ok（模型回了一个 choice）"
        if data.get("error"):
            return False, "200 但带 error：%s" % (data["error"],)
        return False, "200 但没有 choices（不是 OpenAI 兼容的响应）"
    text = resp.text[:300].replace("\n", " ")
    return False, "HTTP %d: %s" % (resp.status_code, text)


def find_mcp_checkouts():
    """Desktop locations that PASS their own check, for offering as defaults.

    Only validated directories are offered: a GitHub archive unzips into a
    nested layout (``CAE-Agent-Hub-main/CAE-Agent-Hub-main/...``), so the outer
    directory looks right by name and has none of the files.  Offering it
    produced a default the wizard's own checker then rejected.
    """
    desktop = Path(os.environ.get("USERPROFILE") or Path.home()) / "Desktop"
    out = {"abaqus": [], "solidworks": []}
    seen = set()
    for pat, key, check in (("CAE-Agent-Hub*", "abaqus", check_abaqus),
                            ("Solidworks-MCP*", "solidworks", check_solidworks),
                            ("solidworks-mcp*", "solidworks", check_solidworks)):
        for hit in sorted(desktop.glob(pat)):
            if not hit.is_dir():
                continue
            # the archive's outer dir, then the dir inside it
            for cand in [hit] + [c for c in sorted(hit.glob("*")) if c.is_dir()]:
                if str(cand) in seen:
                    continue
                if check(cand)[0]:
                    seen.add(str(cand))
                    out[key].append(cand)
    return out


def check_abaqus(path):
    """Is this an Abaqus MCP checkout, and does it have a venv?"""
    p = Path(path) if path else None
    if not p or not p.is_dir():
        return False, "目录不存在"
    hits = [h for h in sorted(p.glob("MCP/Abaqus*")) if h.is_dir()]
    if hits:
        mcp_dir = hits[-1]
    elif (p / "mcp_server.py").is_file():
        mcp_dir = p
    else:
        return False, "这里没有 MCP/Abaqus* 目录，也没有 mcp_server.py"
    py = mcp_dir / ".venv" / "Scripts" / "python.exe"
    if not py.is_file():
        return False, ("目录对了（%s），但 .venv 还没建：在该目录里 "
                       "py -m venv .venv && .venv\\Scripts\\python -m pip install -e ."
                       % mcp_dir.name)
    return True, "ok（%s）" % mcp_dir.name


def check_solidworks(path):
    p = Path(path) if path else None
    if not p or not p.is_dir():
        return False, "目录不存在"
    hits = list(p.glob("*/solidworks_mcp_server.py")) or list(p.glob("solidworks_mcp_server.py"))
    if not hits:
        return False, "这里没有 solidworks_mcp_server.py"
    root = hits[0].parent
    py = root / ".venv" / "Scripts" / "python.exe"
    if not py.is_file():
        return False, ("目录对了，但 .venv 还没建：在该目录里 "
                       "py -m venv .venv && .venv\\Scripts\\python -m pip install -r requirements.txt")
    return True, "ok（%s）" % root.name


# --------------------------------------------------------------------------
# the wizard
# --------------------------------------------------------------------------
def interactive():
    cur, _ = CF.load()
    cur = CF.clean(cur)
    found = find_mcp_checkouts()

    print("CAE Agent 配置")
    print("=" * 60)
    print("写一个文件：%s" % CF.path())
    print("这个文件在 .gitignore 里，不会被提交。直接回车 = 保持原值。")
    print()

    settings = {}

    print("--- 1/4 大模型端点 --------------------------------------------")
    base = _ask("OpenAI 兼容的接口地址（到 /v1 为止）",
                cur.get("llm_base_url") or "https://api.openai.com/v1")
    settings["llm_base_url"] = base
    model = _ask("模型名", cur.get("llm_model") or "gpt-4o-mini")
    settings["llm_model"] = model
    key = _ask_secret("API Key（不显示；留空=保持已保存的）")
    if key:
        settings["llm_api_key"] = key
    elif not cur.get("llm_api_key"):
        print("  ! 没有 key。如果端点不需要 key（本机 Ollama 之类），忽略即可。")

    print()
    print("--- 2/4 Abaqus MCP -------------------------------------------")
    print("  它是 github.com/Cai-aa/CAE-Agent-Hub 的一个子目录。")
    if found["abaqus"]:
        print("  桌面上找到：%s" % "、".join(str(p) for p in found["abaqus"]))
    default_ab = cur.get("abaqus_repo") or (
        str(found["abaqus"][0]) if found["abaqus"] else "")
    ab = _ask("CAE-Agent-Hub 目录", default_ab)
    if ab:
        ok, why = check_abaqus(ab)
        print("  %s %s" % ("ok  " if ok else "warn", why))
        if ok:
            settings["abaqus_repo"] = ab
        else:
            # Not saved: a wrong path here makes the doctor report a broken
            # server instead of an unconfigured one, which is harder to read.
            print("  （这一项没有保存；路径改对后再跑一次 configure.py）")

    print()
    print("--- 3/4 SolidWorks MCP ---------------------------------------")
    print("  github.com/alisamsam/solidworks-mcp。只影响页面建模，不影响求解。")
    if found["solidworks"]:
        print("  桌面上找到：%s" % "、".join(str(p) for p in found["solidworks"]))
    default_sw = cur.get("solidworks_repo") or (
        str(found["solidworks"][0]) if found["solidworks"] else "")
    sw = _ask("solidworks-mcp 目录（可留空：留空就没有建模界面）", default_sw)
    if sw:
        ok, why = check_solidworks(sw)
        print("  %s %s" % ("ok  " if ok else "warn", why))
        if ok:
            settings["solidworks_repo"] = sw
        else:
            print("  （这一项没有保存；路径改对后再跑一次 configure.py）")

    print()
    print("--- 4/4 验一下端点 -------------------------------------------")
    if _yes("现在发一个最小请求试试（1 次网络往返）", default=True):
        ok, why = probe_endpoint(settings.get("llm_base_url", ""),
                                 settings.get("llm_model", ""),
                                 settings.get("llm_api_key") or cur.get("llm_api_key", ""))
        print("  %s %s" % ("ok  " if ok else "FAIL", why))

    saved = CF.save(settings)
    print()
    print("已写入 %s（%d 项）" % (CF.path(), len(saved)))
    print("下一步：python runs/doctor.py    然后：start.cmd")


def show():
    summary = CF.summary()
    data, problems = CF.load()
    if not summary["present"]:
        print("还没有配置文件：%s" % summary["path"])
        print("跑一次  python configure.py")
        return 1
    print("配置文件：%s" % summary["path"])
    print("  LLM 端点  : %s" % (summary["llm_base_url"] or "<未设>"))
    print("  模型      : %s" % (summary["llm_model"] or "<未设>"))
    print("  API Key   : %s" % ("已保存（不回显）" if summary["has_key"] else "<未设>"))
    print("  Abaqus MCP: %s" % (summary["abaqus_repo"] or "<未设>"))
    print("  SolidWorks: %s" % (summary["solidworks_repo"] or "<未设>"))
    for line in problems:
        print("  ! %s" % line)
    return 0 if not problems else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="只显示，不提问")
    ap.add_argument("--json", action="store_true", help="--check 时输出 JSON")
    ap.add_argument("--test", action="store_true", help="--check 时也发一次请求")
    ap.add_argument("--reset", action="store_true", help="删除配置文件")
    ap.add_argument("--show-template", action="store_true",
                    help="打印一份空白模板，可自己手写")
    args = ap.parse_args(argv)

    if args.reset:
        p = CF.path()
        if p.is_file():
            p.unlink()
            print("已删除 %s" % p)
        else:
            print("没有配置文件，无需删除")
        return 0

    if args.show_template:
        print(json.dumps(CF.template(), ensure_ascii=False, indent=2))
        return 0

    if args.check:
        if args.json:
            out = CF.summary()
            out["problems"] = CF.load()[1]
            print(json.dumps(out, ensure_ascii=False, indent=1))
            return 0
        rc = show()
        if args.test and rc == 0:
            data = CF.clean(CF.load()[0])
            ok, why = probe_endpoint(data.get("llm_base_url", ""),
                                     data.get("llm_model", ""),
                                     data.get("llm_api_key", ""))
            print("  端点测试  : %s %s" % ("ok" if ok else "FAIL", why))
            rc = 0 if ok else 1
        return rc

    interactive()
    return 0


if __name__ == "__main__":
    sys.exit(main())
