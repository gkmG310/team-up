@echo off
rem 启动三原 MCP HTTP 服务（仅回环，供 Kimi Work 个人插件连接）
setlocal
set "PYTHONPATH=%~dp0..\src;%PYTHONPATH%"
set "PYTHONIOENCODING=utf-8"
python -m trisession.mcp_server --transport http --endpoint kimiwork --port 8766
exit /b %ERRORLEVEL%
