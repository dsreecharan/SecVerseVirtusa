@echo off
setlocal
cd /d "%~dp0"
".venv\Scripts\python.exe" -m app.diagnostics --block-network %*
