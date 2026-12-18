@echo off
rem Home Theater optional embedding setup wrapper.
setlocal
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup-embedding.ps1" %*
exit /b %ERRORLEVEL%
