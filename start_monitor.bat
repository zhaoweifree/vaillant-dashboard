@echo off
setlocal
cd /d "%~dp0"
if not exist "%~dp0data" mkdir "%~dp0data"

rem Priority: VAILLANT_PYW override, bundled runtime, then system pythonw.
set "PYW=%VAILLANT_PYW%"
if not defined PYW if exist "%~dp0runtime\python\pythonw.exe" set "PYW=%~dp0runtime\python\pythonw.exe"
if not defined PYW set "PYW=pythonw"

start "" "%PYW%" "%~dp0tray.py"
exit /b 0
