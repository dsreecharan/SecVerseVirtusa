@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    py -3.11 -m venv .venv || exit /b 1
)
set "PY=.venv\Scripts\python.exe"
"%PY%" -m pip install --disable-pip-version-check --upgrade pip==26.0.1 || exit /b 1
"%PY%" -m pip install --disable-pip-version-check --only-binary=:all: -r requirements.txt || exit /b 1
"%PY%" -m pip check
