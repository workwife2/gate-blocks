@echo off
REM Pre-commit preflight. Double-click to run. If any BLOCK shows up, do not commit.
REM This checks commit readiness. The gate chain is run by run_close.cmd.
REM NOTE: keep this file ASCII-only. cmd.exe reads it as GBK, Chinese turns into garbage.
setlocal
set REPO=%~dp0..\..
cd /d "%~dp0"
python preflight.py --repo "%REPO%"
set RC=%ERRORLEVEL%
echo.
if not "%RC%"=="0" goto bad
echo [OK] preflight passed - safe to commit
goto done
:bad
echo [STOP] there are BLOCK items above - fix them first
:done
echo.
echo [TIP] gate chain not green? run_close.cmd now enters fixloop on its own,
echo       and writes a fix ticket telling you exactly what to change.
echo.
pause
exit /b %RC%
