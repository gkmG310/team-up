# Team Up × Gemini Web 远程 MCP 接入指南（`geminiweb`）

通过 **Tailscale Funnel + Streamable HTTP + OAuth 2.0 PKCE**，把 **Gemini 网页端 / 独立桌面应用**（`gemini.google.com/customize/connectors`）安全接入为 Team Up 的一等执行端 `geminiweb`。

- **合规**：仅使用 Google 官方自定义 MCP 连接器，不抓 Cookie、不逆向前端接口。
- **免费且固定域名**：Tailscale Funnel 免费提供固定 `https://<machine>.<tailnet>.ts.net` 与自动续期证书。
- **安全边界与免 Docker 开箱即用**：公网只暴露网关端口 `8767`（不暴露 `teamupd` 主端口 `8766`）；网关角色固定为 `geminiweb`；写入锁死在已领卡片 `worktreePath` + `paths` 白名单内；**Docker 现为可选项**（默认 `TEAMUP_REMOTE_VERIFY_MODE=auto`）：本机装好并启动 Docker 时，`teamup_run_verify` 与提交验测（含下游继承该提交的自动验测）自动在断网、只读根文件系统、低权限（`65534:65534`）的 **Docker 容器**中对封存快照执行（默认镜像 `python:3.12-slim`，可用 `TEAMUP_DOCKER_VERIFY_IMAGE` 覆盖）；本机未装 Docker 时，Team Up 自动切回本机，在卡片独立 Git worktree 中**仅运行卡片预先批准的 `verifyCommands`**（开箱免装 Docker，照常领取和验收 `code` 卡）。如需强制只用 Docker 容器隔离，设 `TEAMUP_REMOTE_VERIFY_MODE=docker`（设 `host` 可跳过 Docker 检测；详见 [安全边界与威胁模型](SECURITY.md)）。

## 第 1 步：开启 Tailscale Funnel（一次配置）

安装并登录 Tailscale 后，在本机执行：

```powershell
tailscale funnel --bg 8767
tailscale funnel status
```

记录输出的固定 HTTPS 地址，例如 `https://<your-funnel-host>`。

## 第 2 步：初始化凭据并启动远程 MCP 网关

```powershell
cd <path-to-team-up>
$env:PYTHONPATH = "src"

# 首次初始化（生成的 clientId / clientSecret / adminPin 仅明文打印一次；磁盘只存 PBKDF2 哈希）
# 可重复传 --redirect-uri 精确绑定静态 OAuth 客户端的完整回调地址（默认登记 Google 官方回调）
python -B -m teamupd.mcp_remote init --port 8767

# 启动回环网关（默认监听 127.0.0.1:8767，角色固定为 geminiweb）
python -B -m teamupd.mcp_remote serve --public-url https://<your-funnel-host>
```

日常运维（立即对运行中的网关生效）：
- 轮换密钥：`python -B -m teamupd.mcp_remote init --rotate-secret`
- 轮换授权 PIN：`python -B -m teamupd.mcp_remote init --rotate-pin`
- 立即吊销全部已签发 Token：`python -B -m teamupd.mcp_remote revoke`

## 第 3 步：在 Gemini 中关联自定义 MCP

1. 打开 `https://gemini.google.com/customize/connectors` → 点击右上角 **`+ 自定义`**。
2. 填入：
   - **MCP 服务器网址**：`https://<your-funnel-host>/mcp`
   - 展开 **其他设置**：填入第 2 步输出的 **客户端 ID** 与 **客户端密钥**。
3. 点击 **下一个**，在授权页面输入第 2 步输出的 **adminPin** 完成一次性绑定。

## 配套 Tool（10 个，角色死锁为 `geminiweb`）

| 分类 | 工具 | 说明 |
| --- | --- | --- |
| 卡片生命周期 | `teamup_wait_for_card` | 短轮询检查分给 `geminiweb` 的卡片（默认 `timeout_sec=0` 立即返回，上限 20 秒） |
| 卡片生命周期 | `teamup_list_cards` | 只读查看排队卡片与当前租约 |
| 卡片生命周期 | `teamup_heartbeat` | 长任务中途续约与进度汇报 |
| 卡片生命周期 | `teamup_submit_card` | 提交成果并触发写域与 `verifyCommands` 门禁（支持原地热自修；无独立 `evidence` 参数，核验依据统一写入 `summary`） |
| 卡片生命周期 | `teamup_release_card` | 无法完成时主动释放卡片 |
| 沙箱工作区 | `teamup_list_files` | 列出当前租约工作区文件（跳过 `.git`、依赖目录、敏感密钥与符号链接） |
| 沙箱工作区 | `teamup_read_file` | 按行范围读取文本文件（单次 ≤ 800 行 / 48 KiB） |
| 沙箱工作区 | `teamup_read_files_batch` | 批量只读读取 1..16 个工作区文本文件（整批内容预算 128 KiB，单条失败隔离，拒绝敏感文件与越界路径） |
| 沙箱工作区 | `teamup_edit_file` | **仅限 `code` 卡片**且位于 `card.paths` 内（`replace` / `write`，支持可选 `expected_hash` 条件写与 `operation_id` 幂等；非 `code` 卡片调用返回 403 `readonly_artifact_write_denied`） |
| 沙箱工作区 | `teamup_run_verify` | **仅限 `code` 卡片**运行卡片预设 `verifyCommands`（不接受任意命令；非 `code` 卡片调用返回 403 `verify_requires_code_worktree`） |

### 非 `code` 卡片能力边界

- `teamup_edit_file` 与 `teamup_run_verify` **仅适用于 `code` 卡片**；在非 `code` 卡片上调用会分别返回 403 `readonly_artifact_write_denied` 与 403 `verify_requires_code_worktree`。
- `consult` / `research` 卡片仅通过 `teamup_list_files`、`teamup_read_file`、`teamup_read_files_batch` 只读核验，并经 `teamup_submit_card` 提交（无独立 `evidence` 参数，所有核验结论与依据写入 `summary`）。
- `file` / `controlled_op` 卡片当前远程 MCP 不提供写入或结构化回读工具：仅在可按只读/摘要能力交付时提交，若需要写入文件产物或执行受控操作，应调用 `teamup_release_card` 主动释放卡片以便重新调度。

## 导入 `teamup-worker` Gemini Skill

仓库已沉淀标准化技能模板：[plugins/geminiweb-skill/SKILL.md](../plugins/geminiweb-skill/SKILL.md)（`name: teamup-worker`）。

1. 打开 Gemini「**自定义 → Skill**」，新建技能并将 [plugins/geminiweb-skill/SKILL.md](../plugins/geminiweb-skill/SKILL.md) 原文粘贴或导入。
2. 模板已内置 0 秒领单、无单秒退、按 `card.artifactType` / `card.paths` / `card.confirmedDecisions` 严格执行、长步骤心跳续租、验证失败原地热自修（最多 3 次）以及循环清队协议。

## 10 路 24/7 全自动定时接单

1. **工具免确认授权**：在 Gemini 关联应用设置（`https://gemini.google.com/customize/connectors`）中，将 `Teamup Remote Mcp` 下的全部 **10 个 MCP 工具**全部切换为 **「始终允许」**，避免定时后台执行时弹窗阻塞。
2. **开启活动记录**：确认 Gemini 账号已开启「活动记录」，使「已安排」定时任务可在后台持续运行。
3. **配置 10 路错峰定时任务**：在 Gemini「已安排」中创建 10 条「每小时重复一次」的定时任务（命名为 `Teamup-Worker-01` 至 `Teamup-Worker-10`），按 6 分钟间隔均匀错开触发，等价于约每 6 分钟自动巡检一次且无单秒退：

| 任务名 | 每小时触发分钟（近似） | 说明 |
| --- | --- | --- |
| `Teamup-Worker-01` ~ `Teamup-Worker-05` | `:00` / `:06` / `:12` / `:18` / `:24` | 上半小时每 6 分钟巡检 |
| `Teamup-Worker-06` ~ `Teamup-Worker-10` | `:30` / `:36` / `:42` / `:48` / `:54` | 下半小时每 6 分钟巡检 |

10 条任务共用同一条拉单指令（直接引用 `teamup-worker` 技能或下述精简指令）：

> 调用 `teamup_wait_for_card(timeout_sec=0, auto_claim=True)`；若 `claimed` 为 `false` 直接回复“无单退出”并结束。领到卡片后按 `card.summary`、`card.paths`、`card.confirmedDecisions` 与 `card.artifactType` 处理（长步骤穿插 `teamup_heartbeat`）；`code` 卡完成后运行 `teamup_run_verify(dispatch_id)`，通过则调用 `teamup_submit_card(dispatch_id, summary, passed=True)`，失败原地修复重试（最多 3 次）；非 `code` 卡若无法仅靠只读摘要交付则调用 `teamup_release_card` 主动释放；提交成功后继续调用 `teamup_wait_for_card(timeout_sec=0, auto_claim=True)` 直到无单退出。

## 10×10 并发、编辑上限与验测模式

- **10×10 独立并发模型**：`geminiweb` 远程拉取端支持 **10 个项目 × 每项目 10 张卡 = 100 并发**，与本地 CLI 工作节点的 `max_concurrency=12` 相互解耦；使用 Docker 容器验测时保留并发护栏上限 **4**，防止本机容器资源过载。
- **大文件编辑上限**：`teamup_edit_file` 的 `replace` 模式支持最大 **2 MiB** 的目标文件，并保留单次编辑净增长上限 **512 KiB**，兼顾大文件精准局部修改与安全护栏。
- **验测模式开关（`TEAMUP_REMOTE_VERIFY_MODE`）**：
  - `auto`（默认）：Docker 已安装且就绪时走断网 Docker 容器验测；未安装 Docker 时自动回退到本机，在卡片独立 Git worktree 中仅执行预先批准的 `verifyCommands`（免装 Docker 开箱即用）。
  - `docker`（严格隔离）：强制仅在离线 Docker 容器内验测；Docker 或镜像不可用时 fail-closed，不回退本机。
  - `host`（纯本机）：跳过 Docker 探测，直接在卡片独立 Git worktree 中运行卡片预先批准的 `verifyCommands`。

## 额度查看入口

- **Gemini 官方用量与额度页**：`https://gemini.google.com/usage`
- **自定义 MCP 连接器管理页**：`https://gemini.google.com/customize/connectors`
- **Team Up 本地工作台**：在工作台「配额与状态」面板中可直接查看 **Gemini Web** 卡片连接与运行状态。

## 派单给 Gemini Web

```bash
teamup dispatch --project <PROJECT_ID> --spec-file ./cards.json
```

在卡片 JSON 中显式指定 `"eligibleRoles": ["geminiweb"]` 即可将卡片定向派给 Gemini Web 端。
