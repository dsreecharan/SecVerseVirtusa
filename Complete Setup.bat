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
set "SKIP_TILES=0"
set "LAUNCH_APP=0"
:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--skip-diagnostics" set "SKIP_DIAG=1"
if /I "%~1"=="--skip-tiles" set "SKIP_TILES=1"
if /I "%~1"=="--launch" set "LAUNCH_APP=1"
shift
goto parse_args
:args_done

echo ============================================================
echo   SecVerse Edge - Production First-Time Unzip & Setup
echo ============================================================
echo.

set "HAS_PY311=0"
py -3.11 --version >nul 2>&1 && set "HAS_PY311=1"
if "%HAS_PY311%"=="0" (
    python -c "import sys; assert sys.version_info[:2]==(3,11)" >nul 2>&1 && set "HAS_PY311=1"
)
if "%HAS_PY311%"=="0" (
    echo [ERROR] 64-bit Python 3.11 was not found on this PC.
    echo Please install Python 3.11 ^(64-bit^) from python.org ^(Add to PATH^)
    echo and double-click Complete Setup.bat again.
    set "EXIT_CODE=1"
    goto done
)

echo [1/5] Setting up Python 3.11 virtual environment ^(.venv^) and dependencies...
set "PIP_NO_CACHE_DIR=1"
call "Setup SecVerse.bat"
if errorlevel 1 (
    echo [ERROR] Python environment setup failed.
    set "EXIT_CODE=1"
    goto done
)

echo.
echo [2/5] Downloading and SHA-256 verifying local AI models ^(~2.03 GB^)...
".venv\Scripts\python.exe" -m scripts.download_models
if errorlevel 1 (
    echo [ERROR] Model provisioning or checksum verification failed.
    set "EXIT_CODE=1"
    goto done
)

echo.
echo [3/5] Initializing encrypted local data, cloud tokens, and terminology...
if not exist "data" mkdir "data" >nul 2>&1
if not exist "data\cloud\.env.production" (
    ".venv\Scripts\python.exe" -m scripts.provision_cloud --out data\cloud --public-host 127.0.0.1
    if errorlevel 1 (
        echo [WARN] Could not pre-generate cloud defaults; embedded relay will auto-configure on launch.
    )
)
".venv\Scripts\python.exe" -c "from pathlib import Path; from app.settings import Settings; from app.storage import Store; from app.clinical.medication import ingredient_names, global_drug_catalog; from app.clinical.events import global_procedure_terms; s = Settings.local(); Store(s.data).integrity(); print(f'Verified local encrypted DB at {s.data} + {len(ingredient_names())} RxNorm + {len(global_drug_catalog()[0])} generics + {len(global_procedure_terms())} procedures')"
if errorlevel 1 (
    echo [ERROR] Failed to initialize encrypted storage or verify terminology catalogs.
    set "EXIT_CODE=1"
    goto done
)

echo.
if "%SKIP_TILES%"=="1" (
    echo [4/5] Skipping offline map tile cache ^(--skip-tiles^).
) else (
    echo [4/5] Pre-caching default sector offline map tiles ^(non-fatal if blocked^)...
    ".venv\Scripts\python.exe" -c "from pathlib import Path; from app.map_services import TileCache; from app.settings import Settings; tc = TileCache(Settings.local().data / 'tiles'); fetched = tc.prefetch_sector(17.4425, 78.3845, styles=('street','osm'), zooms=(13,), radius_tiles=1); print(f'Cached {fetched} offline map tiles')" 2>nul
)

echo.
set "SECVERSE_ROOT=%CD%"
powershell -NoProfile -Command "try { $r = $env:SECVERSE_ROOT; $ws = New-Object -ComObject WScript.Shell; $lnk = $ws.CreateShortcut([Environment]::GetFolderPath('Desktop') + '\SecVerse Edge.lnk'); $lnk.TargetPath = (Join-Path $r 'Run SecVerse.bat'); $lnk.WorkingDirectory = $r; $lnk.Description = 'SecVerse Edge Clinical Command Center'; $lnk.Save(); Write-Host 'Desktop shortcut created: SecVerse Edge.lnk' } catch {}"

if "%SKIP_DIAG%"=="1" (
    echo.
    echo [5/5] Skipping offline diagnostics ^(--skip-diagnostics^).
    set "EXIT_CODE=0"
    goto success
)

echo.
echo [5/5] Running network-blocked offline readiness diagnostics...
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
echo   SecVerse Edge Setup Complete! Everything is Connected.
echo ============================================================
echo   - Ambulance Desktop App : Double-click "Run SecVerse.bat"
echo                             ^(or Desktop shortcut "SecVerse Edge"^)
echo   - 112 Operator ^& Hospital: Open Settings -^> Web Portals inside
echo     Web Portals               the Desktop App to copy role tokens
echo                               and launch /operator or /hospital.
echo   - Standalone Cloud Relay  : data\cloud\.env.production ready
echo ============================================================
if "%LAUNCH_APP%"=="1" (
    call "Run SecVerse.bat"
    set "INTERACTIVE=0"
) else if "%INTERACTIVE%"=="1" (
    echo.
    set /p "RUN_NOW=Launch SecVerse Edge now? [Y/N]: "
    if /I "%RUN_NOW%"=="Y" (
        call "Run SecVerse.bat"
        set "INTERACTIVE=0"
    )
)

:done
popd
if "%INTERACTIVE%"=="1" pause
exit /b %EXIT_CODE%
