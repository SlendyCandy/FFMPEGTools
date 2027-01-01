@echo off
setlocal
set "ROOT=%~dp0"
if exist "%ROOT%check_env.ps1" (
    powershell -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%ROOT%check_env.ps1" %*
    exit /b
)
start "" pythonw "%ROOT%FFmpegTools.py" %*
exit /b
