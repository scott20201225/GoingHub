@echo off
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set "HERE=%~dp0"
set "CODE=%HERE%"
if exist "%HERE%backend\wb_proxy.py" set "CODE=%HERE%backend\"
set "ENTRY=%CODE%wb_upgrade.py"
if not exist "%ENTRY%" set "ENTRY=%CODE%wb_proxy.py"
set "PYEXE=python"
if exist ".venv\Scripts\python.exe" set "PYEXE=.venv\Scripts\python.exe"
if exist "python\python.exe" set "PYEXE=python\python.exe"
"%PYEXE%" -X utf8 -u "%ENTRY%" %*
if errorlevel 1 (
  pause
  exit /b 1
)
