@echo off
setlocal
set "ROOT=%~dp0.."
for %%I in ("%ROOT%") do set "ROOT=%%~fI"

set "CSC=%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%CSC%" set "CSC=%WINDIR%\Microsoft.NET\Framework\v4.0.30319\csc.exe"
if not exist "%CSC%" (
    echo .NET Framework C# compiler not found.
    exit /b 1
)

"%CSC%" /nologo /target:winexe /optimize+ /codepage:65001 ^
  /win32icon:"%ROOT%\backend\src\danmaku\assets\workbench.ico" ^
  /r:System.Windows.Forms.dll ^
  /out:"%ROOT%\launch-windows.exe" "%ROOT%\scripts\local_launcher.cs"
if errorlevel 1 exit /b %errorlevel%

echo Created launch-windows.exe
