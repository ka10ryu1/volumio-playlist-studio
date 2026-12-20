@echo off
rem Volumio Playlist Studio restore launcher. The PowerShell implementation is kept under scripts\windows.
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows\restore.ps1" %*
if errorlevel 1 (
  echo.
  echo Restore failed. Check the messages above.
  pause
  exit /b 1
)
