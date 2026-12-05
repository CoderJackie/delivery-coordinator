@echo off
REM dotq Windows 启动器：把本文件所在目录加入 PATH 即可用 dotq <command>
setlocal
set "DOTQ_HOME=%~dp0"
py -3 "%DOTQ_HOME%dotq.py" %*
exit /b %ERRORLEVEL%
