@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Restart this installation in LAN mode: restart-wb-proxy.bat [port] [api-key]
rem The upgrade launcher owns the Go gateway and its Python panel. Stop the
rem whole tree before the panel, or Go will restart its worker. Match absolute
rem script arguments only, leaving other installations and unrelated apps alone.
set "WB_RESTART_ROOT=%~dp0"
if not exist "%~dp0backend\wb_proxy.py" if not exist "%~dp0wb_proxy.py" goto no_script
echo Stopping the gateway in this folder ...
powershell -NoProfile -NonInteractive -Command ^
  "$ErrorActionPreference='Stop';" ^
  "$root=[regex]::Escape($env:WB_RESTART_ROOT);" ^
  "foreach ($script in 'wb_upgrade','wb_proxy') {" ^
  "  $pattern='(?:^|[\s\x22])'+$root+'(?:backend\\)?'+$script+'\.py(?=[\s\x22]|$)';" ^
  "  $targets=Get-CimInstance Win32_Process | Where-Object { $_.Name -in @('python.exe','pythonw.exe') -and $_.CommandLine -match $pattern };" ^
  "  foreach ($p in $targets) {" ^
  "    taskkill.exe /T /F /PID $p.ProcessId | Out-Null;" ^
  "    if ($LASTEXITCODE -and (Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue)) { exit 1 }" ^
  "  }" ^
  "}; exit 0"
if errorlevel 1 goto stop_failed

echo Starting LAN mode ...
call "%~dp0start-wb-proxy-lan.bat" %*
exit /b %errorlevel%

:stop_failed
echo [ERROR] Could not stop the previous gateway. Close it before restarting.
pause
exit /b 1

:no_script
echo [ERROR] No proxy entry point in this installation.
exit /b 1
