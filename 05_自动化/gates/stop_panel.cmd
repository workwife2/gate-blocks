@echo off
rem stop_panel.cmd -- kill any gate processes left over from a panel round.
rem Only touches processes whose command line names one of our own scripts.
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'hub\.py|stack\.py|watchdog\.py|reviewer\.py|supervise\.py|view_flow\.py' -and $_.ProcessId -ne $PID } | ForEach-Object { Write-Host ('killed ' + $_.ProcessId + '  ' + $_.Name); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" 2>nul
if errorlevel 1 echo nothing to stop
exit /b 0
