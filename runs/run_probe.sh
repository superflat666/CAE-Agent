#!/bin/sh
# Run a probe/driver with an interpreter that has this repo's dependencies.
#   sh runs/run_probe.sh runs/probe_tube.py [args...]
#
# The MCP venv's path contains full-width parentheses ("Abaqus（2020）"), which
# is why it is resolved with a wildcard rather than written out.  Until
# 2026-12-08 this also assumed the venv lives under one particular Desktop
# layout; a clone elsewhere got "[error] MCP venv python not found" with no hint.
#
# Order of preference, same as start.cmd:
#   1. CAE_AGENT_PY                      (explicit override)
#   2. this repo's own .venv
#   3. the Abaqus MCP venv under the Desktop (either layout)
#   4. python on PATH
set -u
cd "$(dirname "$0")/.." || exit 3
ROOT=$(pwd)

pick() { [ -n "${1:-}" ] && [ -f "$1" ] && { echo "$1"; return 0; }; return 1; }

PY=""
# An explicit override that is wrong must NOT fall through silently: it means
# the person believes they are running a different interpreter than they are.
if [ -n "${CAE_AGENT_PY:-}" ]; then
  if [ -f "$CAE_AGENT_PY" ]; then
    PY="$CAE_AGENT_PY"
  else
    echo "[error] CAE_AGENT_PY is set to '$CAE_AGENT_PY', which is not a file."
    exit 3
  fi
fi
if [ -z "$PY" ]; then PY=$(pick "$ROOT/.venv/Scripts/python.exe") || PY=""; fi
if [ -z "$PY" ]; then PY=$(pick "$ROOT/.venv/bin/python") || PY=""; fi
if [ -z "$PY" ]; then
  for cand in \
    "$USERPROFILE"/Desktop/CAE-Agent-Hub-main/*/MCP/Abaqus*/.venv/Scripts/python.exe \
    "$USERPROFILE"/Desktop/CAE-Agent-Hub-main/MCP/Abaqus*/.venv/Scripts/python.exe
  do
    if [ -f "$cand" ]; then PY="$cand"; fi
  done
fi
if [ -z "$PY" ] && command -v python >/dev/null 2>&1; then PY=$(command -v python); fi

if [ -z "$PY" ]; then
  echo "[error] no interpreter found."
  echo "        python -m venv .venv && .venv/Scripts/pip install -r requirements.txt"
  echo "        (or set CAE_AGENT_PY=/path/to/python.exe)"
  exit 3
fi

if ! "$PY" -c "import httpx, mcp" >/dev/null 2>&1; then
  echo "[error] $PY is missing httpx or mcp."
  echo "        $PY -m pip install -r requirements.txt"
  echo "        (or set CAE_AGENT_PY=/path/to/python.exe)"
  exit 4
fi

exec "$PY" "$@"
