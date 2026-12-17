@echo off
rem Home Theater update wrapper: runs update.ps1 with execution-policy bypass.
setlocal
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0update.ps1" %*
exit /b %ERRORLEVEL%
