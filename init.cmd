@echo off
rem Home Theater init wrapper: runs init.ps1 with execution-policy bypass.
setlocal
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0init.ps1" %*
exit /b %ERRORLEVEL%
