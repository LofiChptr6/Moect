@echo off
setlocal
set "PYTHON=%~dp0..\.venv\Scripts\pythonw.exe"
if not exist "%PYTHON%" (
    echo Create the project virtual environment and install requirements.txt first.
    pause
    exit /b 1
)
start "" "%PYTHON%" "%~dp0live_alerts.py" %*
