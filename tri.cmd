@echo off
rem Tri-session pilot CLI entry (Windows). Usage: tri.cmd board / tri.cmd status
setlocal
set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
set "PYTHONIOENCODING=utf-8"
python -m trisession.cli %*
exit /b %ERRORLEVEL%
