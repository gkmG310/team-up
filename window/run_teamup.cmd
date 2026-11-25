@echo off
rem Team up v2.4.0 read-only console proxy. Requires TRISESSION_BOARD_TOKEN.
setlocal EnableExtensions DisableDelayedExpansion
set "PYTHONPATH=%~dp0..\src;%PYTHONPATH%"
set "PYTHONIOENCODING=utf-8"
if not defined TRISESSION_BOARD_TOKEN (
  echo [error] TRISESSION_BOARD_TOKEN is not set
  exit /b 2
)
python "%~dp0teamup_board.py" %*
exit /b %ERRORLEVEL%
