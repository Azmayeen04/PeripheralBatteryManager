@echo off
setlocal
cd /d "%~dp0"

REM A ready-to-install release contains the executable beside this launcher.
if exist "%~dp0PeripheralBatteryManager.exe" (
  powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0installer\Install_PBM.ps1"
  exit /b %ERRORLEVEL%
)

REM A developer/source kit builds once, then immediately installs the result.
echo Preparing PBM for this PC. The first build can take several minutes.
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0build\Build_PBM_Windows.ps1"
if errorlevel 1 (
  echo.
  echo PBM could not be prepared. Review the error above.
  pause
  exit /b 1
)

set "PBM_RELEASE="
for /f "usebackq delims=" %%I in (`powershell.exe -NoLogo -NoProfile -Command "$d=Get-ChildItem -LiteralPath '%~dp0release' -Directory | Sort-Object LastWriteTime -Descending | Select-Object -First 1; if($d){$d.FullName}"`) do set "PBM_RELEASE=%%I"
if not defined PBM_RELEASE (
  echo The build completed but its install folder could not be found.
  pause
  exit /b 2
)
call "%PBM_RELEASE%\Install_PBM.bat"
exit /b %ERRORLEVEL%
