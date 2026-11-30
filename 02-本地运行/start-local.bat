@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo Create the Python 3.12 virtual environment first. See the handoff guide.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -B "runtime\scripts\run_local.py" %*
if errorlevel 1 (
  pause
  exit /b 1
)
