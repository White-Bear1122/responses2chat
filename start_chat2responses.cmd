@echo off
setlocal
cd /d "%~dp0"

where python.exe >nul 2>&1
if errorlevel 1 (
    echo Python 3.10 or newer was not found in PATH.
    pause
    exit /b 1
)

python.exe -c "import sys; raise SystemExit(sys.version_info.major != 3 or sys.version_info.minor in range(0, 10))"
if errorlevel 1 (
    echo Chat2Responses requires Python 3.10 or newer.
    pause
    exit /b 1
)

where pythonw.exe >nul 2>&1
if errorlevel 1 (
    echo pythonw.exe was not found in PATH.
    pause
    exit /b 1
)

start "" pythonw.exe "%~dp0chat2responses_gui.py"
