@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 goto use_python
py -3 -B server.py --open %*
goto finished

:use_python
python -B server.py --open %*

:finished
if errorlevel 1 pause
