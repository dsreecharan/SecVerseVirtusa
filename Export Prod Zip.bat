@echo off
setlocal
cd /d "%~dp0"
set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -m scripts.build_prod_zip %*
if errorlevel 1 (
    echo [ERROR] Failed to create Production Source Zip.
    if "%~1"=="" pause
    exit /b 1
)
echo.
echo Export ready in dist\SecVerse-Edge-Prod-v1.0.zip
if "%~1"=="" pause
