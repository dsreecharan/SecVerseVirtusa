@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Run "Setup SecVerse.bat" first.
    exit /b 1
)
".venv\Scripts\python.exe" -m app.main %*
