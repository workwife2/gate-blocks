@echo off
REM One-click close-phase run. Double-click this file. No arguments needed.
REM Step 1: runner.py selftest + runner.py run --phase close (g4_current + g7_data)
REM Step 2: if not all green, enter fixloop automatically:
REM           emit a fix ticket, count the attempt, reject identical resubmission.
REM Results land in 05_自动化\gates\_results\runs\<run_id>\
REM NOTE: keep this file ASCII-only. cmd.exe reads it as GBK, Chinese turns into garbage.
setlocal
cd /d "%~dp0"
set REPO=%~dp0..\..
python run_close.py
set RC=%ERRORLEVEL%
echo.
if "%RC%"=="0" goto ok
echo [NOTE] not all green - entering fixloop, a fix ticket will be written
python fixloop.py run --root "%REPO%" --phase close --max-attempts 3 --note "auto follow-up from run_close"
set FRC=%ERRORLEVEL%
echo.
echo [NOTE] fixloop exit=%FRC%
echo        0=passed  1=needs fix  2=locked  4=duplicate rejected
echo        ticket: 05_自动化\gates\_results\fixsessions\<session>\fix_ticket.json
goto done
:ok
echo [OK] close phase finished with all gates green
:done
echo.
pause
exit /b %RC%
