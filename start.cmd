@echo off
rem One command to start the CAE agent and find a usable Python.
rem
rem Why this exists: three interpreters are involved here and using the wrong
rem one is the most common way to waste an afternoon (mcp / httpx / win32com
rem only exist in an MCP venv). This script finds a working one and starts the
rem page; if nothing fits it prints the exact command instead of failing with
rem ModuleNotFoundError twenty lines deep inside uvicorn.
rem
rem Order of preference:
rem   1. CAE_AGENT_PY                       (explicit override, always wins)
rem   2. this repo's own .venv\Scripts\python.exe
rem   3. the Abaqus MCP venv under %USERPROFILE%\Desktop\...\MCP\Abaqus*
rem   4. python on PATH, then the py launcher
setlocal

set "PY="
if defined CAE_AGENT_PY if exist "%CAE_AGENT_PY%" set "PY=%CAE_AGENT_PY%"

if not defined PY if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"

if not defined PY call :find_mcp
if not defined PY where python >nul 2>&1 && set "PY=python"
if not defined PY where py >nul 2>&1 && set "PY=py"

if not defined PY (
  echo [error] No Python found. Install Python 3.10+ and run:
  echo           python -m venv .venv
  echo           .venv\Scripts\pip install -r requirements.txt
  exit /b 3
)

rem Prove the interpreter can import what the page needs BEFORE starting it,
rem because without this check the failure is a stack trace out of uvicorn.
"%PY%" -c "import httpx, mcp, starlette, uvicorn" >nul 2>&1
if errorlevel 1 (
  echo [error] "%PY%" is missing a dependency: httpx / mcp / starlette / uvicorn.
  echo         Fix it with:
  echo           "%PY%" -m pip install -r "%~dp0requirements.txt"
  echo         Or point at another interpreter:
  echo           set CAE_AGENT_PY=C:\path\to\python.exe
  exit /b 4
)

rem Setup check first: a clone with no endpoint and no MCP server should be
rem told so, not left guessing why every turn says the planner failed.
"%PY%" "%~dp0runs\doctor.py"
if errorlevel 2 exit /b 2

rem Context window budget and LLM timeout (process-tree only, 2026-11-12).
set "CAE_AGENT_CONTEXT_WINDOW=131072"
set "CAE_AGENT_LLM_TIMEOUT=300"
"%PY%" "%~dp0webui\server.py" %*
exit /b %ERRORLEVEL%

:find_mcp
rem cmd's FOR /D cannot match two wildcard components in one path
rem ("...\CAE-Agent-Hub-main\*\MCP\Abaqus*" silently matches nothing), so the
rem search is nested: one level to find the checkout, one to find the MCP dir.
for /d %%d in ("%USERPROFILE%\Desktop\CAE-Agent-Hub-main\*") do (
  for /d %%e in ("%%~fd\MCP\Abaqus*") do (
    if exist "%%~fe\.venv\Scripts\python.exe" set "PY=%%~fe\.venv\Scripts\python.exe"
  )
)
for /d %%d in ("%USERPROFILE%\Desktop\CAE-Agent-Hub-main\MCP\Abaqus*") do (
  if exist "%%~fd\.venv\Scripts\python.exe" set "PY=%%~fd\.venv\Scripts\python.exe"
)
exit /b 0
