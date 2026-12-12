@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  set "PYTHON=.venv\Scripts\python.exe"
  goto launch
)
where py >nul 2>&1
if errorlevel 1 goto use_python
set "PYTHON=py -3"
goto launch
:use_python
set "PYTHON=python"
:launch
%PYTHON% -B server.py --open %*
if errorlevel 1 goto failed
exit /b 0
:failed
echo 启动失败。请确认已安装 Python 3.10 或更新版本，并查看上方提示。
pause
exit /b 1
