@echo off
rem ===================================================================
rem  CamRelay 启动脚本（无控制台窗口）
rem  用 pythonw.exe 启动，日志写到 logs\camrelay_YYYYMMDD.log
rem ===================================================================
setlocal
cd /d "%~dp0"

set "PY=D:\APPS\anaconda\pythonw.exe"
if not exist "%PY%" set "PY=pythonw.exe"

if not exist "logs" mkdir "logs"

for /f "tokens=1-4 delims=/ " %%a in ('echo %date%') do set "D=%%d%%b%%c"

start "" "%PY%" "%~dp0main.py" >> "logs\camrelay_%D%.log" 2>&1
exit /b 0
