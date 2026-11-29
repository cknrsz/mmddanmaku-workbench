@echo off
setlocal
set "logdir=%~dp0..\data\logs"
if not exist "%logdir%\." mkdir "%logdir%" 2>nul
if not exist "%logdir%\." goto degraded
for %%F in ("%logdir%\bootstrap.log") do if exist "%%~fF" if %%~zF GEQ 65536 (
    move /y "%%~fF" "%%~fF.1" >nul 2>nul
    if errorlevel 1 goto degraded
)
(>>"%logdir%\bootstrap.log" echo %date% %time% stage=%~1 exit_code=%~2) 2>nul
if not errorlevel 1 exit /b 0
:degraded
>&2 echo Danmaku diagnostics unavailable. Check data\logs.
exit /b 0
