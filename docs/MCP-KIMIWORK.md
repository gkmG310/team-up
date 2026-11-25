# Kimi Work MCP 接入（试点补充迭代）

## 1. 兼容性确认（实际环境）

| 项 | 结果 |
| --- | --- |
| 宿主 | Kimi Work Windows 桌面端，已安装 `C:\Users\Administrator\AppData\Local\Programs\kimi-desktop` |
| 客户端版本 | `Kimi.exe` FileVersion/ProductVersion = **3.2.28.33**（北京月之暗面科技有限公司） |
| 插件格式 | 官方个人插件 = `kimi.plugin.json` + Skills/MCP 等组件；MCP server 可声明 `url`（Streamable HTTP）或 stdio command（Kimi Code 插件定义复用） |
| 传输选择 | **stdio（插件首选，本地进程）**：`python -m trisession.mcp_server --transport stdio`；回环 HTTP 作为通用客户端通道（`http://127.0.0.1:8766/mcp`） |
| 鉴权 | 服务端注册文件 `config/mcp/<endpoint>.json` 决定接入身份/会话/工作区/授权根；HTTP **默认强制客户端 Bearer**（`TRISESSION_MCP_HTTP_TOKEN`）并登记/校验会话头；stdio 由本地插件进程启动，不把令牌写入清单 |
| 握手实测 | **协议侧已实测**：通用 MCP 客户端完成 initialize / tools/list / 领单 / 交回（见 `tests/test_mcp.py`）。**Kimi Work 实机导入/握手 = BLOCKED**：未在真实 Kimi Work 会话中导入插件（保留生产会话，未获独立测试环境授权） |
| 官方资料 | <https://www.kimi.com/help/plugins-and-skills/create>、<https://modelcontextprotocol.io/specification/2025-11-25/server/tools>、<https://modelcontextprotocol.io/specification/2025-11-25/basic/transports> |

## 2. 链路

```
试点创建任务（task create，plan 含 kimi-work 参与者）
  → 服务端挂出可领取状态（分支 pending）
  → Kimi Work 会话：trisession_list_tasks → trisession_claim_task
  → 领单成功：服务端原子写入 attempt（state=claimed），绑定 endpoint/task/attempt/工作区
  → Kimi Work 执行（本地只访问任务授权范围）
  → trisession_submit_result（summary/assertions/evidence/artifacts 路径）
  → 复用现有 handback：实算证据/工件哈希，记录回执；后续 Codex 评审/验收不变
```

工具只有三个：`trisession_list_tasks`、`trisession_claim_task`、`trisession_submit_result`。
不提供新建/取消/审批/改范围工具；任务创建与取消仍走试点 CLI。

## 3. 身份与权限（服务端核验）

- 接入身份来自服务端注册文件 `config/mcp/<endpoint>.json`（`endpointId/sessionKey/host/workspace`），
  **工具参数不接受 session_id、session 名或 workspace 自报**。
- 领单原子性：`claim_mcp_task` 在试点文件锁内检查当前 attempt；并发领单只有一个成功，
  重试同一任务读回同一 `claimReceiptId`，不会重复分配；服务端持久化 claim 回执
  （接入端/会话/宿主/工作区/任务/attempt），读回时逐项核对冻结绑定。
- HTTP 会话：initialize 签发并登记会话，后续请求必须同时通过 Bearer 与有效
  `Mcp-Session-Id`；未知/过期会话拒绝。协议版本只协商服务端实现版本 2025-11-25。
- 输入/路径：工具拒绝 schema 外字段与类型错误；提交工件/证据必须是接入端 `roots`
  授权根内的绝对路径，授权根外返回 `path_forbidden`。
- 交回校验：endpoint 工作区必须等于绑定工作区；`claimReceiptId` 必须等于当前 attempt 的
  `delivery_id`；过期/换绑/取消后的 attempt 不能影响新尝试；最终验收仍由 Codex 独立评审。
- 取消：任务 `cancel_requested/cancelled` 后领单返回 `claim_closed`，交回被拒绝；
  已领任务的桌面本地执行是否停写仍需宿主证据（MCP 不伪造停写）。
- 超时/断连：客户端断连后重新 initialize，`claim_task` 读回已有回执；`submit_result` 可重试，
  不得自动重新派发。
- 权限边界：插件与 MCP 服务只处理显式授权任务与其交回材料；令牌不写入插件清单、工具返回或日志。

## 4. 启动与插件导入

1. 生成接入端注册（一次）：
   ```bat
   set PYTHONPATH=src
   python scripts/mcp_endpoint_init.py --endpoint kimiwork --session-key kimiwork ^
     --host kimi-work-desktop --workspace pilot-workspace
   ```
2. 启动 MCP HTTP 服务（受控终端）：
   ```bat
   scripts\run_mcp_http.cmd
   ```
   或 stdio：`python -m trisession.mcp_server --transport stdio --endpoint kimiwork`。
3. 打包插件样例：`python scripts/package_kimiwork_plugin.py`
   → `dist/trisession-claim-0.2.0.zip`
4. 在 Kimi Work 中用 Plugin Builder/个人插件市场导入该 zip（或目录）前，把清单中
   `<IMPLEMENTATION>` 替换为实际路径；安装后在新会话调用插件。样例使用 stdio，不含令牌。
   如改 HTTP，必须配置 Bearer 令牌并在客户端发送 `Authorization`/`Mcp-Session-Id`。
5. 卸载/停用：插件市场「个人」页卸载，或 `/plugins` 禁用；停止 `run_mcp_http` 进程；
   删除 `config/mcp/kimiwork.json`（可选，保留审计则只停用）。不会修改原会话历史/权限/审批设置。

## 5. 验证

```bat
set PYTHONPATH=src
python -m unittest tests.test_mcp -v
python -m unittest discover -s tests -p "test_*.py"
```

`tests/test_mcp.py` 覆盖：initialize/tools/list、完整领单交回、重复领取回执一致、并发领单只有一份、
错工作区拒绝、取消后拒绝交回、断连后读回、交回首响丢失后精确读回、schema 外字段拒绝、
授权根外路径拒绝、HTTP Origin/未鉴权/坏会话拒绝与版本协商。

## 6. 状态（分别记录）

| 维度 | 状态 | 证据/说明 |
| --- | --- | --- |
| MCP 协议 | **通过** | 通用 stdio/HTTP 客户端 7 条回归全绿；三工具、initialize、回执读回 |
| Kimi Work 实机 | **BLOCKED** | 已确认客户端 3.2.28.33 与插件格式；未在独立测试环境导入实测（保留生产会话） |
| 原会话可控性 | **BLOCKED** | DSH/Kimi Code/Kimi Work 原会话上下文、全局/项目规则、原生审批未在真实阶段验证；仍需宿主接口与证据 |
