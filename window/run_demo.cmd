@echo off
rem 合成 Demo 入口：明确标注「合成 Demo」，不连接真实会话。
setlocal
set "PYTHONPATH=%~dp0..\src;%PYTHONPATH%"
set "PYTHONIOENCODING=utf-8"
python -m trisession.cli --source synthetic window --demo %*
exit /b %ERRORLEVEL%
