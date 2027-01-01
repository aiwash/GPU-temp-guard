@echo off
setlocal
cd /d "%~dp0"

powershell -NoProfile -Command "if (Get-CimInstance Win32_Process | Where-Object { $_.Name -in 'python.exe','pythonw.exe' -and $_.CommandLine -like '*gpu_temp_guard.py*' }) { exit 1 } else { exit 0 }"
if errorlevel 1 (
    echo GPU Temp Guard is already running.
    exit /b 0
)

start "" pythonw "%~dp0gpu_temp_guard.py"
exit /b 0
