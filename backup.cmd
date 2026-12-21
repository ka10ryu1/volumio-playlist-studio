@echo off
rem Volumio Playlist Studio backup launcher. The PowerShell implementation is kept under scripts\windows.
rem The PowerShell script waits for Enter by itself (unless -NoPause), so this batch does not pause again.
rem Exit code: 0 = done, 3 = cancelled (nothing was changed), other = failed.
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\windows\backup.ps1" %*
exit /b %errorlevel%
