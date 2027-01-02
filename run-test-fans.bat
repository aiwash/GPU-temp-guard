@echo off
setlocal
title test_fans
cd /d "%~dp0"

rem FanControl's userConfig.json is writable only by Administrators.
rem Relaunch this bat elevated (UAC prompt) if not started as admin.
powershell -NoProfile -Command "if ([Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { exit 0 } else { exit 1 }"
if errorlevel 1 (
    echo Relaunching elevated (accept the UAC prompt)...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b 0
)

powershell -NoProfile -Command "if (Get-CimInstance Win32_Process | Where-Object { $_.Name -in 'python.exe','pythonw.exe' -and $_.CommandLine -like '*test_fans.py*' -and $_.CommandLine -notlike '*--watchdog*' }) { exit 1 } else { exit 0 }"
if errorlevel 1 (
    echo Fan test is already running.
    exit /b 0
)

rem Run in foreground so this bat stays alive while the test runs.
python "%~dp0test_fans.py"
if errorlevel 1 (
    echo test_fans exited with an error - see the messages above.
    pause
    exit /b 1
)

rem Fallback cleanup if the console was closed abruptly (watchdog also does this).
python "%~dp0test_fans.py" --release
exit /b 0
