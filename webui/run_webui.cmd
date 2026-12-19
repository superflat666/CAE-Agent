@echo off
rem Launcher for the CAE agent web page.  ASCII only.
rem
rem Delegates to the repo-root start.cmd, which finds a usable interpreter
rem (CAE_AGENT_PY -> .venv -> Abaqus MCP venv -> PATH), runs the setup check,
rem and then starts webui\server.py.  Keeping one copy of that search is what
rem stops this file from drifting back to one developer's Desktop path.
setlocal
call "%~dp0..\start.cmd" %*
exit /b %ERRORLEVEL%
