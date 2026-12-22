@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0" || (
    echo SecVerse could not open the launcher directory.
    if "%~1"=="" pause
    exit /b 1
)

if not defined SECVERSE_MODELS set "SECVERSE_MODELS=%CD%\models"
set "SECVERSE_LAUNCH_EXE="
if exist "SecVerse.exe" if exist "_internal\." set "SECVERSE_LAUNCH_EXE=.\SecVerse.exe"
if exist "dist\SecVerse\SecVerse.exe" if exist "dist\SecVerse\_internal\." set "SECVERSE_LAUNCH_EXE=.\dist\SecVerse\SecVerse.exe"

rem In a source checkout, run the current code when its environment is available.
if exist "app\main.py" if exist ".venv\Scripts\python.exe" set "SECVERSE_LAUNCH_EXE="
if not "%~1"=="" if exist ".venv\Scripts\python.exe" goto source
if not defined SECVERSE_LAUNCH_EXE if not exist ".venv\Scripts\python.exe" goto missing_runtime
if "%~1"=="" if not exist "%SECVERSE_MODELS%\asr\medasr\model.safetensors" goto missing_models
if "%~1"=="" if not exist "%SECVERSE_MODELS%\intelligence\medgemma-2-e4b\medgemma-2-e4b-it.litertlm" goto missing_models
if not defined SECVERSE_LAUNCH_EXE goto source

if "%~1"=="" (
    start "" "%SECVERSE_LAUNCH_EXE%"
) else (
    start "" /wait "%SECVERSE_LAUNCH_EXE%" %*
)
goto result

:source
".venv\Scripts\python.exe" -m app.main %*

:result
set "SECVERSE_LAUNCH_CODE=%ERRORLEVEL%"
if "%SECVERSE_LAUNCH_CODE%"=="0" goto finish
echo SecVerse exited with code %SECVERSE_LAUNCH_CODE%.
goto failed

:missing_runtime
set "SECVERSE_LAUNCH_CODE=1"
echo SecVerse could not find a complete Windows package or Python environment.
echo Keep SecVerse.exe and its _internal folder together, or run "Setup SecVerse.bat".
goto failed

:missing_models
set "SECVERSE_LAUNCH_CODE=1"
echo SecVerse could not find the local MedASR and MedGemma model files.
echo Model directory: "%SECVERSE_MODELS%"
echo Place the provisioned model folders there, or set SECVERSE_MODELS to their location.

:failed
if "%~1"=="" pause

:finish
popd
exit /b %SECVERSE_LAUNCH_CODE%
