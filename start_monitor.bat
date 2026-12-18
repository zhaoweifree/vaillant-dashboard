@echo off
setlocal
cd /d "%~dp0"
if not exist "%~dp0data" mkdir "%~dp0data"

rem Override with VAILLANT_PYW if pythonw.exe is not on PATH.
set "PYW=%VAILLANT_PYW%"
if not defined PYW set "PYW=pythonw"

start "" "%PYW%" "%~dp0tray.py"
exit /b 0
