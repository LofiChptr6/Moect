@echo off
setlocal
if exist "%~dp0Moect.exe" (
    start "" "%~dp0Moect.exe" --live-api 8766 --api-refresh-seconds 60
) else if exist "%~dp0..\dist\Moect\Moect.exe" (
    start "" "%~dp0..\dist\Moect\Moect.exe" --live-api 8766 --api-refresh-seconds 60
) else (
    echo Build Moect with python scripts/build.py first.
    pause
)
