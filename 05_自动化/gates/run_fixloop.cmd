@echo off
REM 双击即可：跑一遍闸门链，失败就出待修单；原样重推会被同指纹拒掉
setlocal
cd /d "%~dp0"
if "%~1"=="" goto run
python fixloop.py %*
set RC=%ERRORLEVEL%
goto tail
:run
python fixloop.py run --root "%~dp0..\.." --phase start --max-attempts 3
set RC=%ERRORLEVEL%
:tail
echo.
echo ---- 退出码 %RC% ：0=全绿  1=待修（看上面的 TICKET_FILE）  2=已锁死  4=同指纹被拒 ----
echo.
pause
exit /b %RC%
