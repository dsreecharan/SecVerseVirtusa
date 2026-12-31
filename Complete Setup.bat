@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || (
    echo SecVerse could not open the setup directory.
    if "%~1"=="" pause
    exit /b 1
)

set "INTERACTIVE=0"
if "%~1"=="" set "INTERACTIVE=1"
set "SKIP_DIAG=0"
set "LAUNCH_APP=0"
:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--skip-diagnostics" set "SKIP_DIAG=1"
if /I "%~1"=="--launch" set "LAUNCH_APP=1"
shift
goto parse_args
:args_done

echo ============================================================
echo   SecVerse Edge - Complete First-Time Setup
echo ============================================================
echo.

py -3.11 --version >nul 2>&1
if errorlevel 1 (
    echo [ERROR] 64-bit Python 3.11 was not found via "py -3.11".
    echo Install Python 3.11 ^(64-bit^) from python.org and re-run Complete Setup.bat.
    set "EXIT_CODE=1"
    goto done
)

echo [1/3] Setting up Python 3.11 virtual environment and dependencies...
set "PIP_NO_CACHE_DIR=1"
call "Setup SecVerse.bat"
if errorlevel 1 (
    echo [ERROR] Python environment setup failed.
    set "EXIT_CODE=1"
    goto done
)

echo.
echo [2/3] Downloading and verifying local AI models...
".venv\Scripts\python.exe" -m scripts.download_models
if errorlevel 1 (
    echo [ERROR] Model provisioning or checksum verification failed.
    set "EXIT_CODE=1"
    goto done
)

if "%SKIP_DIAG%"=="1" (
    echo.
    echo [3/3] Skipping offline diagnostics ^(--skip-diagnostics^).
    set "EXIT_CODE=0"
    goto success
)

echo.
echo [3/3] Running offline readiness diagnostics...
call "Run Diagnostics.bat" --output data\setup-diagnostics.json
if errorlevel 1 (
    echo [ERROR] Offline diagnostics failed. Inspect data\setup-diagnostics.json.
    set "EXIT_CODE=1"
    goto done
)

:success
set "EXIT_CODE=0"
echo.
echo ============================================================
echo   Setup complete! All dependencies and models are verified.
echo   Launch anytime using "Run SecVerse.bat".
echo ============================================================
if "%LAUNCH_APP%"=="1" call "Run SecVerse.bat"

:done
popd
if "%INTERACTIVE%"=="1" pause
exit /b %EXIT_CODE%
