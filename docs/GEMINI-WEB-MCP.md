# Team Up × Gemini Web 远程 MCP 接入指南（`geminiweb`）

通过 **Tailscale Funnel + Streamable HTTP + OAuth 2.0 PKCE**，把 **Gemini 网页端 / 独立桌面应用**（`gemini.google.com/customize/connectors`）安全接入为 Team Up 的一等执行端 `geminiweb`。

- **合规**：仅使用 Google 官方自定义 MCP 连接器，不抓 Cookie、不逆向前端接口。
- **免费且固定域名**：Tailscale Funnel 免费提供固定 `https://<machine>.<tailnet>.ts.net` 与自动续期证书。
- **严格隔离**：公网只暴露网关端口 `8767`（不暴露 `teamupd` 主端口 `8766`）；网关角色固定为 `geminiweb`；写入锁死在已领卡片 `worktreePath` + `paths` 白名单内；`teamup_run_verify` 与提交验测（含下游继承该提交的自动验测）统一在断网、只读根文件系统、低权限（`65534:65534`）的 **Docker 容器**中对封存快照执行（默认镜像 `python:3.12-slim`，可用 `TEAMUP_DOCKER_VERIFY_IMAGE` 覆盖）。Docker 不可用时 `geminiweb` 自动 **fail-closed** 拒绝领取与执行 `code` 卡，仅保留只读任务（`consult` / `research`）。

## 第 1 步：开启 Tailscale Funnel（一次配置）

安装并登录 Tailscale 后，在本机执行：

```powershell
tailscale funnel --bg 8767
tailscale funnel status
```

记录输出的固定 HTTPS 地址，例如 `https://my-pc.tail12345.ts.net`。

## 第 2 步：初始化凭据并启动远程 MCP 网关

```powershell
cd C:\Users\Administrator\.codex\worktrees\v24-multitask\team-up
$env:PYTHONPATH = "src"

# 首次初始化（生成的 clientId / clientSecret / adminPin 仅明文打印一次；磁盘只存 PBKDF2 哈希）
# 可重复传 --redirect-uri 精确绑定静态 OAuth 客户端的完整回调地址（默认登记 Google 官方回调）
python -B -m teamupd.mcp_remote init --port 8767

# 启动回环网关（默认监听 127.0.0.1:8767，角色固定为 geminiweb）
python -B -m teamupd.mcp_remote serve --public-url https://my-pc.tail12345.ts.net
```

日常运维（立即对运行中的网关生效）：
- 轮换密钥：`python -B -m teamupd.mcp_remote init --rotate-secret`
- 轮换授权 PIN：`python -B -m teamupd.mcp_remote init --rotate-pin`
- 立即吊销全部已签发 Token：`python -B -m teamupd.mcp_remote revoke`

## 第 3 步：在 Gemini 中关联自定义 MCP

1. 打开 `https://gemini.google.com/customize/connectors` → 点击右上角 **`+ 自定义`**。
2. 填入：
   - **MCP 服务器网址**：`https://my-pc.tail12345.ts.net/mcp`
   - 展开 **其他设置**：填入第 2 步输出的 **客户端 ID** 与 **客户端密钥**。
3. 点击 **下一个**，在授权页面输入第 2 步输出的 **adminPin** 完成一次性绑定。

## 配套 Tool（9 个，角色死锁为 `geminiweb`）

| 分类 | 工具 | 说明 |
| --- | --- | --- |
| 卡片生命周期 | `teamup_wait_for_card` | 短轮询检查分给 `geminiweb` 的卡片（默认 `timeout_sec=0` 立即返回，上限 20 秒） |
| 卡片生命周期 | `teamup_list_cards` | 只读查看排队卡片与当前租约 |
| 卡片生命周期 | `teamup_heartbeat` | 长任务中途续约与进度汇报 |
| 卡片生命周期 | `teamup_submit_card` | 提交成果并触发写域与 `verifyCommands` 门禁（支持原地热自修） |
| 卡片生命周期 | `teamup_release_card` | 无法完成时主动释放卡片 |
| 沙箱工作区 | `teamup_list_files` | 列出当前租约工作区文件（跳过 `.git`、依赖目录、敏感密钥与符号链接） |
| 沙箱工作区 | `teamup_read_file` | 按行范围读取文本文件（单次 ≤ 800 行 / 48 KiB） |
| 沙箱工作区 | `teamup_edit_file` | 仅限 `code` 卡片且位于 `card.paths` 内（`replace` / `write`） |
| 沙箱工作区 | `teamup_run_verify` | 仅运行卡片预设 `verifyCommands`（不接受任意命令） |

## 推荐 Gemini `Skill` 与「已安排」接力提示词

可将以下文本保存到 Gemini 顶部 **`Skill`**（名称 `teamup-geminiweb`），并在左侧 **`已安排`** 中配置定时触发：

> Team Up `geminiweb` 定时接力：先调用 `teamup_wait_for_card(timeout_sec=0, auto_claim=True)`。无单立即结束本次任务，不解释不轮询。有单则读取 `card.artifactType`、`card.paths`、`card.confirmedDecisions` 与 `card.verifyCommands`，把 `card.dispatchId` 传给 `dispatch_id`：`code` 卡片使用 `teamup_list_files` / `teamup_read_file` / `teamup_edit_file`（仅修改 `card.paths` 内文件），完成后调用 `teamup_run_verify` 验证，再调用 `teamup_submit_card(dispatch_id, summary, passed=True)`；若返回 `retryInPlace: true`，按 `outOfScopePaths` 或 `verifyFailure` 原地修复并重提（最多 3 次）。`consult`/`research` 只读卡片仅调用 `teamup_list_files` / `teamup_read_file` 查阅后提交结论。交付后继续调用一次 `teamup_wait_for_card(timeout_sec=0, auto_claim=True)`，直到无单退出。

## 派单给 Gemini Web

```bash
teamup dispatch --project <PROJECT_ID> --spec-file ./cards.json
```

在卡片 JSON 中显式指定 `"eligibleRoles": ["geminiweb"]` 即可将卡片定向派给 Gemini Web 端。
