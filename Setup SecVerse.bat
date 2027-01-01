@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0"

set "BASE_PY="
py -3.11 --version >nul 2>&1 && set "BASE_PY=py -3.11"
if not defined BASE_PY (
    python -c "import sys; assert sys.version_info[:2]==(3,11)" >nul 2>&1 && set "BASE_PY=python"
)
if not defined BASE_PY (
    echo [ERROR] 64-bit Python 3.11 was not found ^(checked "py -3.11" and "python"^).
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating Python 3.11 virtual environment ^(.venv^)...
    %BASE_PY% -m venv .venv || exit /b 1
)

set "PY=.venv\Scripts\python.exe"
"%PY%" -m pip install --disable-pip-version-check --upgrade pip==26.0.1 || exit /b 1
"%PY%" -m pip install --disable-pip-version-check --only-binary=:all: -r requirements.txt
if errorlevel 1 (
    echo Retrying dependency installation without binary-only lock...
    "%PY%" -m pip install --disable-pip-version-check -r requirements.txt || exit /b 1
)
"%PY%" -m pip check || exit /b 1
