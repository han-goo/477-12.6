@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 goto use_python
set "PYTHON=py -3"
goto bootstrap
:use_python
set "PYTHON=python"
:bootstrap
if not exist ".venv\Scripts\python.exe" (
  echo Creating local Python environment...
  %PYTHON% -m venv .venv
  if errorlevel 1 goto failed
  .venv\Scripts\python.exe -m pip install -r requirements.txt
  if errorlevel 1 goto failed
)
.venv\Scripts\python.exe -B server.py --open %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo OfferPilot failed to start. Review the error above.
pause
exit /b 1
