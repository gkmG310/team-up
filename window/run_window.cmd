@echo off
rem 独立只读进度窗（实时快照）。需先设置 TRISESSION_BOARD_TOKEN，并已运行 board-serve。
setlocal
set "PYTHONPATH=%~dp0..\src;%PYTHONPATH%"
set "PYTHONIOENCODING=utf-8"
if "%TRISESSION_BOARD_TOKEN%"=="" (
  echo [error] 请先在受控终端设置 TRISESSION_BOARD_TOKEN
  exit /b 2
)
python "%~dp0kimi_board.py" %*
exit /b %ERRORLEVEL%
