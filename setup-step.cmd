@echo off
rem Install only into the repository-local independent STEP verifier environment.
rem Optional argument: absolute path to a known 64-bit CPython 3.13 executable.
setlocal
set "ROOT=%~dp0"
if exist "%ROOT%.venv-step\Scripts\python.exe" goto install
if exist "%ROOT%.venv-step" (
  echo [error] Existing incomplete .venv-step; choose a fresh directory or repair it manually.
  exit /b 2
)
if "%~1"=="" (
  py -3.13 -c "import sys,struct; assert sys.version_info[:2]==(3,13) and struct.calcsize('P')==8"
  if errorlevel 1 exit /b 2
  py -3.13 -m venv "%ROOT%.venv-step"
) else (
  "%~1" -c "import sys,struct; assert sys.version_info[:2]==(3,13) and struct.calcsize('P')==8"
  if errorlevel 1 exit /b 2
  "%~1" -m venv "%ROOT%.venv-step"
)
if errorlevel 1 exit /b 2
:install
"%ROOT%.venv-step\Scripts\python.exe" -c "import sys,struct; assert sys.version_info[:2]==(3,13) and struct.calcsize('P')==8"
if errorlevel 1 exit /b 2
"%ROOT%.venv-step\Scripts\python.exe" -m pip install --only-binary=:all: -r "%ROOT%requirements-step.txt"
if errorlevel 1 exit /b 3
"%ROOT%.venv-step\Scripts\python.exe" -m pip check
if errorlevel 1 exit /b 3
"%ROOT%.venv-step\Scripts\python.exe" "%ROOT%agent\step_verify_worker.py" --probe
exit /b %ERRORLEVEL%
