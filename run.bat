@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [*] Creating isolated .venv with uv...
    uv sync
    if errorlevel 1 (
        echo [!] uv sync failed. Ensure Python 3.11+ and uv are installed.
        pause
        exit /b 1
    )
)

".venv\Scripts\python.exe" -m cadence_gateway %*
