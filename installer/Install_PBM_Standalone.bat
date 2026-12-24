@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0installer\Install_PBM.ps1"
set "PBM_EXIT=%ERRORLEVEL%"
if not "%PBM_EXIT%"=="0" (
  echo.
  echo Setup did not complete. Check the installer log in your TEMP folder.
  pause
)
exit /b %PBM_EXIT%
