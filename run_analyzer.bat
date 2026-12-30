@echo off
setlocal
cd /d "%~dp0"

set "PY_EXE="
if exist "%~dp0.env" (
    for /f "usebackq tokens=1,* delims==" %%A in ("%~dp0.env") do (
        if /i "%%A"=="PYTHON_EXE" set "PY_EXE=%%B"
    )
)

if not defined PY_EXE (
    if exist "%~dp0.venv\Scripts\python.exe" (
        set "PY_EXE=%~dp0.venv\Scripts\python.exe"
    ) else if exist "%~dp0venv\Scripts\python.exe" (
        set "PY_EXE=%~dp0venv\Scripts\python.exe"
    ) else (
        set "PY_EXE=python"
    )
)

"%PY_EXE%" "%~dp0analyze_matches.py" %*
if errorlevel 1 (
    echo.
    echo [ERROR] Replay analysis failed. See details above.
    pause
    exit /b 1
)

ping -n 4 127.0.0.1 >nul
