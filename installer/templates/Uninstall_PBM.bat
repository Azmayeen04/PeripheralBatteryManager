@echo off
setlocal EnableExtensions

REM Never keep this process' current directory inside the folder being removed.
if defined TEMP if exist "%TEMP%\." cd /d "%TEMP%"
if defined LOCALAPPDATA if exist "%LOCALAPPDATA%\Temp\." cd /d "%LOCALAPPDATA%\Temp"
if defined SystemRoot if exist "%SystemRoot%\Temp\." cd /d "%SystemRoot%\Temp"
for %%I in ("%~dp0.") do set "PBM_LAUNCH_DIR=%%~fI"
if /i "%CD%"=="%PBM_LAUNCH_DIR%" (
  echo Could not move the uninstaller outside the PBM folder.
  echo Check that your Windows TEMP folder exists and is writable, then retry.
  exit /b 3
)

REM This template is embedded into the installed app folder by the Windows builder.
if exist "%~dp0PeripheralBatteryManager.exe" if exist "%~dp0Uninstall_PBM.ps1" (
  powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0Uninstall_PBM.ps1"
  exit /b %ERRORLEVEL%
)

echo This is an installer template, not a standalone uninstaller.
echo To uninstall PBM, use Uninstall_PBM.bat in the installed application folder.
exit /b 2
