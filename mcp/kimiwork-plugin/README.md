# 三原任务领取 · Kimi Work 个人插件样例

## 文件

- `kimi.plugin.json`：Kimi 原生插件清单，声明一个 MCP server（回环 Streamable HTTP）。
- `skills/using-trisession/SKILL.md`：领单/交回使用说明。

## 前置

1. 试点侧生成接入端注册：`python scripts/mcp_endpoint_init.py --endpoint kimiwork ...`
   （会写入 `config/mcp/kimiwork.json`，含服务端授权根 `roots`）。
2. 本样例默认使用 **stdio**（本地进程，无网络凭据）：把 `kimi.plugin.json` 的
   `<IMPLEMENTATION>` 替换为本机 implementation 绝对路径即可导入；插件只访问服务端已授权任务。
3. 如改用 HTTP：先设置 `TRISESSION_MCP_HTTP_TOKEN` 并运行 `scripts/run_mcp_http.cmd`
   （仅回环，HTTP 默认强制 Bearer 鉴权），客户端请求需带 `Authorization` 与 `Mcp-Session-Id`。
4. 试点侧先创建含 `kimi-work` 参与者的任务（`task create --plan`）。

## 导入

把本目录或 `dist/trisession-claim-0.1.0.zip` 交给 Kimi Work 的 Plugin Builder/个人插件市场导入，
安装后在新会话中调用「三原任务领取」或直接要求领取任务。

## 停用/卸载

- Kimi Work 插件市场「个人」页卸载，或在 `/plugins` 中禁用；
- 停止 MCP HTTP 服务进程；
- 如需清理接入端：停止服务后删除 `config/mcp/kimiwork.json`（建议先保留审计记录）。

本插件不包含令牌、不修改原会话历史/权限/审批设置。
