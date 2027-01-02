# Team Up Open Worker Protocol v1.0

> Team Up 拉取型 Worker 开放接入规范（Desktop Agent & Web Agent）
> Standard specification for pull-based MCP workers in Team Up.

---

## 1. 概述 / Overview

Team Up 将执行端分为两类：
- **Push Workers（推送型 CLI 端）**：由本地守护进程直接拉起，角色保留为 `RESERVED_PUSH_ROLES`（`codex`, `antigravity`, `kimicode`, `opencode`, `dsh`, `zcode`, `gemini`, `codebuddy`）。
- **Pull Workers（拉取型 MCP 端）**：由外部 Desktop Agent 或 Web Agent 主动通过 MCP 协议领单、读写沙箱工作树、运行预置验证并提交成果。内置参考实现为 `kimiwork` 与 `geminiweb`。

协议版本常量：`WORKER_PROTOCOL_VERSION = "1.0"`。

---

## 2. 两种接入模式与鉴权模型 / Transport Modes & Auth

### 2.1 `mcp_stdio` — Desktop Agent（如 Kimi Work）
- **传输帧格式**：JSON-RPC 2.0 over stdio，自动探测 NDJSON 或 LSP `Content-Length` 帧头。
- **启动入口**：`python -m teamupd.mcp_worker --role <role>`
- **鉴权模型**：读取本机受保护的 `cli-session.json` 并通过本地 Session Proof 完成双向认证，stdout 仅输出协议帧，诊断日志输出至 stderr。

### 2.2 `mcp_remote` — Web Agent（如 Gemini Web）
- **传输帧格式**：Streamable HTTP JSON-RPC（`https://<tunnel-host>/mcp`）。
- **鉴权模型**：**OAuth 2.0 PKCE** 授权流 + Bearer Token；网关在服务端将连接**不可变绑定**到特定 `role`，工具调用参数无法篡改或越权冒充其他角色。

---

## 3. 10 工具契约 / 10-Tool MCP Contract

### 3.1 基础拉取与租约工具（`CORE_PULL_TOOLS`，5 个）
1. `teamup_wait_for_card`：短轮询或 0 秒非阻塞检查分给本端的排队卡片，支持 `auto_claim=true` 自动领单创建租约。
2. `teamup_list_cards`：只读查看排队卡片与当前持有的租约状态。
3. `teamup_heartbeat`：长任务中途汇报进度并顺延租约 TTL，防止超时回收。
4. `teamup_submit_card`：提交交付摘要并触发写域校验与 `verifyCommands` 客观门禁；若返回 `retryInPlace: true`，可在同一工作树原地修复后重试（最多 3 次）。
5. `teamup_release_card`：无法完成任务时主动释放租约并说明原因，便于重新调度。

### 3.2 沙箱工作区工具（`WORKSPACE_SANDBOX_TOOLS`，5 个）
6. `teamup_list_files`：列出租约工作树内的非敏感文件（自动跳过 `.git`、依赖目录、密钥文件且不跟随符号链接）。
7. `teamup_read_file`：按行范围读取工作树内文本文件（单次最多 800 行 / 48 KiB）。
8. `teamup_read_files_batch`：单次批量只读 1..16 个文本文件（总预算 128 KiB，单条失败隔离）。
9. `teamup_edit_file`：仅限 `code` 工作树租约且位于 `card.paths` 批准白名单内的精确替换（`replace`）或覆写（`write`），支持 `expected_hash` 乐观并发条件写与 `operation_id` 幂等重放保护。
10. `teamup_run_verify`：在当前工作树内仅执行卡片预先声明的白名单 `verifyCommands`（禁止任意 shell 命令）。

---

## 4. 租约生命周期与失败码 / Lease Lifecycle & Error Codes

典型状态流转：
`queued -> claimed -> running (heartbeat) -> verifying -> submitted -> accepted`
异常分支：`retryInPlace`（最多 3 次原地修复）、`released`（主动释放）、`expired`（租约超时回收）。

常见门禁与策略错误码：
- `workbench_unavailable`：工作台不可达或连接中断。
- `unauthorized`：鉴权失败或令牌失效。
- `sensitive_path_denied` / `symlink_path_denied` / `binary_file_denied`：触发工作区安全红线。
- `ambiguous_redaction_denied`：远程脱敏边界无法安全判定，默认 fail-closed 拒绝。
- `headless_write_scope_mismatch`：文件改动超出 `card.paths` 批准写域。
- `verify_hook_failed` / `remote_verify_failed`：预置验证命令未通过。

---

## 5. 安全红线与 Docker 隔离验证 / Security Redlines & Docker Verification

- **角色不可变绑定**：Worker 角色由网关或启动参数锁定，工具参数无法覆盖。
- **路径监禁与 Fail-Closed**：严格禁止 UNC 路径、父目录穿越（`..`）、符号链接/NTFS 重解析点、敏感凭据文件（如 `.env`、`.pem`、`*.db`）及二进制读取。
- **禁止任意 Shell**：拉取端永远不可执行自由 shell 命令，只能调用 `teamup_run_verify` 运行卡片预置的 `verifyCommands`。
- **Docker 可选验证与自动回退（`TEAMUP_REMOTE_VERIFY_MODE`）**：对远程拉取端（如 `geminiweb` / `mcp_remote`）的代码卡片，**Docker 现为可选项**（默认 `TEAMUP_REMOTE_VERIFY_MODE=auto`）。本机 Docker 已安装且就绪时，自动在断网 Docker 容器沙箱中执行 `verifyCommands`；未安装 Docker 时，自动回退到在卡片独立 Git worktree 内仅运行预先批准的 `verifyCommands`（开箱免装 Docker）。如需严格容器隔离，可设 `TEAMUP_REMOTE_VERIFY_MODE=docker`（设为 `host` 可跳过 Docker 探测直接本机执行）。

---

## 6. 声明式扩展接入 / Declarative Registration (`~/.teamup/hosts.json`)

社区自定义拉取端可通过 `~/.teamup/hosts.json` 中的可选 `pullWorkers` 对象声明（文件上限 128 KiB，禁止 UNC 与符号链接）：

```json
{
  "pullWorkers": {
    "my_desktop_agent": {
      "displayName": "My Desktop Agent",
      "transport": "mcp_stdio",
      "maxConcurrency": 2,
      "supportsCodeWorktree": true,
      "homepageUrl": "https://example.com/my-agent"
    },
    "my_web_agent": {
      "displayName": "My Web Agent",
      "transport": "mcp_remote",
      "maxConcurrency": 1,
      "supportsCodeWorktree": true,
      "homepageUrl": "https://agents.example.org/web"
    }
  }
}
```

校验规则摘要：
- `role` 须匹配 `^[a-z][a-z0-9_-]{1,31}$`，不得碰撞 `RESERVED_PUSH_ROLES` 或覆盖内置 `kimiwork` / `geminiweb`。
- `transport` 仅限 `"mcp_stdio"` 或 `"mcp_remote"`。
- `maxConcurrency` 为 `1..4` 的整数（拒绝布尔值）。
- `displayName` 不含控制字符且裁剪至 `<= 48` 字。
- `supportsCodeWorktree` 须为布尔值。
- 可选 `homepageUrl` 仅允许公网 `https://` URL（禁止 `http:`、`javascript:`、内网/本地地址）。
- 单条配置非法时仅记录 warning 并跳过，不影响内置或其他合法 Worker。
