#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""configure.py -- the one entry point a stranger runs.

What this pins, and why each one was a real failure while building it:

  1. the wizard WRITES config.local.json and the pipeline READS it back
     (config_file.apply -> cae_agent.load_config);
  2. a real environment variable still wins over the file;
  3. a path the wizard's own checker rejects is NOT saved (a mistyped
     SolidWorks path used to be written with only a warning, which made the
     doctor report a broken server instead of an unconfigured one);
  4. the key is never printed and never returned by `--check`;
  5. only validated checkouts are offered as defaults: a GitHub archive unzips
     into `X/X/...`, and offering the outer directory produced a default that
     the checker then rejected;
  6. a malformed config file is reported, not raised (a half-written file must
     not stop a build);
  7. `--show-template` prints every key the wizard can write.

Run:  python agent/configure_selftest.py
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

import config_file as CF  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print("%-4s %s%s" % ("ok" if cond else "FAIL", name,
                         ("  <- " + str(detail)) if detail and not cond else ""))


def _run(args, env, stdin=""):
    return subprocess.run([sys.executable, str(ROOT / "configure.py")] + args,
                          cwd=str(ROOT), env=env, input=stdin,
                          capture_output=True, text=True, errors="replace")


def main():
    tmp = tempfile.mkdtemp()
    cfg_path = os.path.join(tmp, "config.local.json")
    env = dict(os.environ)
    env[CF.ENV_PATH] = cfg_path
    for key in CF.MAP.values():
        env.pop(key, None)

    # ---- 7. the template names every key -------------------------------
    out = _run(["--show-template"], env)
    templ = json.loads(out.stdout)
    missing = [k for k in CF.MAP if k not in templ]
    check("--show-template names every writable key", not missing, missing)

    # ---- 1. nothing configured yet --------------------------------------
    out = _run(["--check"], env)
    check("--check with no file says how to create one",
          out.returncode == 1 and "configure.py" in out.stdout, out.stdout[:200])

    # ---- 3. a rejected path is not saved --------------------------------
    bogus = os.path.join(tmp, "definitely_not_a_checkout")
    stdin = "\n".join(["https://api.example.com/v1", "test-model", "",
                       bogus, bogus, "n"]) + "\n"
    out = _run([], env, stdin=stdin)
    saved = json.load(io.open(cfg_path, encoding="utf-8")) if os.path.isfile(cfg_path) else {}
    check("the wizard writes the endpoint",
          saved.get("llm_base_url") == "https://api.example.com/v1", saved)
    check("the wizard writes the model name",
          saved.get("llm_model") == "test-model", saved)
    check("a rejected Abaqus path is NOT saved", "abaqus_repo" not in saved, saved)
    check("a rejected SolidWorks path is NOT saved",
          "solidworks_repo" not in saved, saved)
    check("the wizard says the item was not saved",
          "没有保存" in out.stdout, out.stdout[-300:])

    # ---- 4. the key never comes back ------------------------------------
    # CF.save()/CF.load() read os.environ, so point THIS process at the
    # temp file as well; the subprocesses get it through `env`.
    os.environ[CF.ENV_PATH] = cfg_path
    CF.save({"llm_api_key": "sk-very-secret-xyz"})
    out = _run(["--check", "--json"], env)
    check("--check --json never contains the key", "sk-very-secret-xyz" not in out.stdout,
          out.stdout[:300])
    check("--check --json reports has_key instead",
          json.loads(out.stdout).get("has_key") is True)
    out = _run(["--check"], env)
    check("--check (text) never contains the key", "sk-very-secret-xyz" not in out.stdout)

    # ---- 1b. the pipeline reads what the wizard wrote -------------------
    _probe = {k: v for k, v in os.environ.items()
              if k not in CF.MAP.values()}
    applied = CF.apply(_probe)
    check("apply() injects the file into the environment it is given",
          _probe.get("CAE_AGENT_LLM_BASE_URL") == "https://api.example.com/v1",
          (applied, _probe.get("CAE_AGENT_LLM_BASE_URL")))

    # ---- 2. a real environment variable wins ---------------------------
    probe = {}
    probe["CAE_AGENT_LLM_BASE_URL"] = "https://from-environment/v1"
    applied = CF.apply(probe)
    check("a real environment variable is not overwritten",
          probe["CAE_AGENT_LLM_BASE_URL"] == "https://from-environment/v1",
          probe["CAE_AGENT_LLM_BASE_URL"])
    check("apply() reports only what it actually set",
          "CAE_AGENT_LLM_BASE_URL" not in applied, applied)

    # ---- 6. a malformed file is reported, not raised --------------------
    io.open(cfg_path, "w", encoding="utf-8").write("{not json")
    data, problems = CF.load()
    check("a malformed file loads as {}", data == {}, data)
    check("a malformed file is reported with a reason", bool(problems), problems)
    check("apply() still works on a malformed file", isinstance(CF.apply({}), list))

    io.open(cfg_path, "w", encoding="utf-8").write(
        json.dumps({"llm_base_url": "https://x/v1", "typo_key": "y"}))
    data, problems = CF.load()
    check("an unknown key is reported", any("typo_key" in p for p in problems), problems)
    check("an unknown key does not break the known ones",
          data.get("llm_base_url") == "https://x/v1", data)

    # ---- 5. discovery offers only validated checkouts ------------------
    import configure as WIZ
    fake_home = os.path.join(tmp, "home")
    outer = Path(fake_home) / "Desktop" / "CAE-Agent-Hub-main"
    inner = outer / "CAE-Agent-Hub-main"
    mcp = inner / "MCP" / "Abaqus（2020）"
    (mcp / ".venv" / "Scripts").mkdir(parents=True)
    (mcp / "mcp_server.py").write_text("x", encoding="utf-8")
    (mcp / ".venv" / "Scripts" / "python.exe").write_text("x", encoding="utf-8")
    old_user = os.environ.get("USERPROFILE")
    os.environ["USERPROFILE"] = fake_home
    try:
        found = WIZ.find_mcp_checkouts()
    finally:
        if old_user is None:
            os.environ.pop("USERPROFILE", None)
        else:
            os.environ["USERPROFILE"] = old_user
    paths = [str(p) for p in found["abaqus"]]
    check("discovery finds the INNER checkout of an unzipped archive",
          any(p.endswith("CAE-Agent-Hub-main" + os.sep + "CAE-Agent-Hub-main")
              for p in paths), paths)
    check("discovery does not offer the outer directory",
          str(outer) not in paths, paths)

    # cleanup: this test must not leave the caller's env pointing at a temp file
    os.environ.pop(CF.ENV_PATH, None)
    for key in CF.MAP.values():
        if key in os.environ and os.environ[key] == "https://api.example.com/v1":
            os.environ.pop(key, None)

    print()
    print("CONFIGURE_SELFTEST: %d passed, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
