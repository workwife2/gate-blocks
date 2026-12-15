@echo off
rem open_panel.cmd -- run one round of the hub, then redraw the page.
rem Kept pure ASCII on purpose: cmd.exe mis-reads UTF-8 batch files.
setlocal
cd /d "%~dp0"
set ROOT=%~dp0..\..

set PY=""
where python >nul 2>nul && set PY=python
if not defined PY (
  where py >nul 2>nul && set PY=py
)
if "%PY%"=="" (
  echo [open_panel] python not found in PATH
  exit /b 3
)

if not exist "_results\hub" mkdir "_results\hub"
%PY% hub.py run --root "%ROOT%" --max-rounds 2 --max-sec 240 > "_results\hub\open_last.log" 2>&1
exit /b %ERRORLEVEL%
