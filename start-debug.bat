@echo off
rem ===================================================================
rem  CamRelay 调试启动（保留控制台，能看到实时日志与异常堆栈）
rem ===================================================================
setlocal
cd /d "%~dp0"
set "PY=D:\APPS\anaconda\python.exe"
if not exist "%PY%" set "PY=python.exe"
"%PY%" "%~dp0main.py" %*
pause
