@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    call scripts\bootstrap-diagnostics.cmd launch_python_missing 1
    echo Setup required. See the Windows instructions in README.md.
    exit /b 1
)
".venv\Scripts\python.exe" -m danmaku --windows-launch %*
set "launch_status=%errorlevel%"
if not "%launch_status%"=="0" call scripts\bootstrap-diagnostics.cmd launch_python_exit %launch_status%
exit /b %launch_status%
