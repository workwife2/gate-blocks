@echo off
rem run_repair.cmd —— 唯一返工入口：只调 repair_loop.py，不自己做任何判断
rem 用法（在命令行里带参数）：
rem   run_repair.cmd --root "D:\项目根" --run-id CARD_001 --task "任务卡路径" ^
rem                  --run-dir "运行目录" --target "被核对象" --allow "允许改的目录1;目录2"
rem 双击不带参数会提示缺 --root，不会静默跑空。
setlocal
chcp 65001 >nul
cd /d "%~dp0"
python repair_loop.py run %*
set RC=%ERRORLEVEL%
echo REPAIR_EXIT=%RC%
endlocal & exit /b %RC%
