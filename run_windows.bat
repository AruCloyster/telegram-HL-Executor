@echo off
setlocal
cd /d "%~dp0"

echo ============================================================
echo   Telegram to Hyperliquid Auto-Executor (Windows Launcher)
echo ============================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python 3.10+ was not found in PATH.
    echo Download Python 3.11+ from https://www.python.org/downloads/windows/
    echo and check "Add python.exe to PATH" during installation.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment (.venv)...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
    echo Installing dependencies...
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies.
        pause
        exit /b 1
    )
)

echo Starting Web UI at http://127.0.0.1:8766 ...
".venv\Scripts\python.exe" app.py %*
if errorlevel 1 pause
endlocal
