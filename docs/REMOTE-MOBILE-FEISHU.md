# Team Up v0.9.3 私有远程访问、移动端 PWA 与飞书长连接机器人运维指南

本指南说明如何在 **零公网暴露** 的前提下，为 Team Up 本地工作台开启 **Tailscale Serve 私有 HTTPS**、在手机端安装 **PWA 响应式工作台**，并接入 **飞书企业自建应用出站 WebSocket 长连接机器人**，实现随时随地查看进展、审批拍板与发起任务。

---

## 1. 架构与安全边界说明

Team Up v0.9.3 采用三层纵深防护，确保开发机上的源码、凭据与本地控制面绝不暴露在公网：

1. **私有 Tailscale Serve HTTPS（绝不开公网 Funnel，且默认隔离 443 端口）**
   - `teamupd` 工作台继续仅监听本机回环 `http://127.0.0.1:8766`。
   - 默认通过 `tailscale serve --bg --https=8443 http://127.0.0.1:8766` 将本机 `8766` 端口发布到非 443 私有 HTTPS 端口（`https://<your-machine>.<your-tailnet>.ts.net:8443`），避免与本机已占用的 `443` 端口（例如 Gemini Web Remote MCP 的公网 Funnel `-> http://127.0.0.1:8767`）发生冲突。
   - **严禁覆盖或关闭既有 443 端口的 Funnel 映射，也严禁对工作台端口 `8766` 开启 `tailscale funnel`**（Funnel 会把服务暴露到公网）。
2. **非回环 Pairing PIN + 设备代次 Cookie 安全锁**
   - 本机纯回环访问（`127.0.0.1` / `localhost` / `::1` 且无代理头）保持零摩擦直通，原有桌面体验零变更。
   - 任何远端或经代理转发的请求必须同时满足：已显式启用远程访问（`enabled: true`）、`Host` 与 `Origin` 命中显式配置的 `*.ts.net` 白名单（禁止通配 `*`，远端 Origin 必须为 `https://`）、并通过 **Pairing PIN** 配对验证。
   - Pairing PIN 使用 PBKDF2-HMAC-SHA256 哈希存储，绝不落盘或回显明文；连续输错 **5 次** 自动触发 **300 秒锁定（HTTP 429）**。
   - 配对成功后签发随机 256-bit 会话令牌，服务端仅保存 SHA-256 摘要，浏览器端通过 `HttpOnly; SameSite=Strict; Secure` Cookie 持有，并绑定 `deviceGeneration`（设备代次），可一键吊销全部历史设备会话。
   - **硬性隔离**：即使已持有有效远端会话 Cookie，远端请求访问 `/api/cli/*` 与 `/api/mcp/worker/*` 也永远返回 `403 remote_cli_denied`。
3. **飞书企业自建应用出站 WebSocket 长连接**
   - 由本机主动向飞书开放平台建立 **出站 WebSocket 长连接**，无需配置公网 Webhook 回调域名或开放任何入站端口。
   - 推送卡片仅包含脱敏后的任务状态摘要与私有 tailnet Deep Link，**严禁包含源码正文、环境变量、密钥或任何本地 CLI Token**。
   - 所有入站指令强制校验发送者/群组白名单（`allowedOpenIds` / `allowedChatIds`），白名单为空时 fail-closed 拒绝全部消息。

---

## 2. Tailscale Serve 一键配置与运维命令

确保本机和手机均已登录同一 Tailscale 账号（加入同一 tailnet），并在 Tailscale 管理后台启用了 **MagicDNS** 与 **HTTPS Certificates**。

### 2.1 检查端口占用并执行私有 Tailscale Serve 命令

执行映射前，先查看当前机台已存在的 `tailscale serve` / `funnel` 配置，避免覆盖 `443` 端口上的既有服务（例如 Gemini Web Remote MCP 的公网 Funnel `-> http://127.0.0.1:8767`）：

```bash
# 1) 先检查现有端口映射（确认 443 是否已被占用，例如 Gemini Web Remote MCP -> 127.0.0.1:8767）
tailscale serve status

# 2) 查看标准私有 Tailscale Serve 启动命令（默认 --https=8443，绝不含 funnel）
python -m teamupd.remote_access tailscale-cmd
```

执行输出的标准命令，将本机 `8766` 端口发布到私有 tailnet HTTPS 的 `8443` 端口（不触碰 `443` 端口的既有 Funnel 映射）：

```bash
tailscale serve --bg --https=8443 http://127.0.0.1:8766
```

### 2.2 设置 Pairing PIN 与常用运维命令

`python -m teamupd.remote_access` 默认与 `teamupd` 守护进程共用同一个 `DEFAULT_DATA_ROOT`（优先读取环境变量 `TEAMUP_DATA_ROOT`；未设置时在 Windows 若存在 `D:\Teamup\data` 则使用该目录，其余平台回退 `~/.teamup/data`）。若启动 `daemon.py` 时传了自定义 `--data-dir <PATH>`，所有 `remote_access` 运维命令（`pin`、`status`、`revoke`）**必须同步传 `--data-root <PATH>`** 指向同一目录（命令输出的 JSON 会回显 `dataRoot` 与 `configExists` 以便核对）：

```bash
# 1) 设置或自动生成一次性的 6 位 Pairing PIN（仅在设置时显示一次，磁盘仅存 PBKDF2 哈希）
python -m teamupd.remote_access pin
# 或手动指定 4-64 位 PIN（若 daemon 使用自定义 --data-dir <PATH>，同步加 --data-root <PATH>）：
python -m teamupd.remote_access --data-root <PATH> pin --pin <YOUR_PAIRING_PIN>

# 2) 查看脱敏后的远程访问状态（不含 pinHash / pinSalt / 会话令牌，回显 dataRoot 与 configExists）
python -m teamupd.remote_access status

# 3) 一键吊销全部已配对手机/远端会话（递增 deviceGeneration，旧 Cookie 立即失效）
python -m teamupd.remote_access revoke

# 4) 关闭工作台的私有 Tailscale Serve 映射（仅停 8443，切勿对 443 执行 off 以免误伤其他服务）
tailscale serve --https=8443 off
```

> **提示**：在 `data_root/remote_access.json` 中开启 `"enabled": true` 并将 `"allowedHosts"` 配置为包含私有端口的完整 tailnet 地址（例如 `["<your-machine>.<your-tailnet>.ts.net:8443"]`），不要使用通配符。

---

## 3. 手机端 PWA 安装与使用步骤

工作台内置响应式 PWA 静态壳（`manifest.json`、`sw.js`、`mobile.css`），仅缓存静态前端资源，**`/api/*` 与 `/events` 实时流永远走网络直连、绝不缓存**；桌面端（`> 768px`）保持原有 U1 布局不变。

### 3.1 安装到手机主屏幕

- **iOS（Safari）**：
  1. 确认手机已开启 Tailscale VPN 并连接到同一 tailnet。
  2. 在 Safari 中打开 `https://<your-machine>.<your-tailnet>.ts.net:8443/`。
  3. 点击底部工具栏的 **「分享」** 图标 → 选择 **「添加到主屏幕」** → 确认名称为 **Team Up** 并点击 **「添加」**。
- **Android（Chrome）**：
  1. 确认手机已开启 Tailscale VPN 并连接到同一 tailnet。
  2. 在 Chrome 中打开 `https://<your-machine>.<your-tailnet>.ts.net:8443/`。
  3. 点击地址栏右侧菜单（`⋮`）→ 选择 **「安装应用」** 或 **「添加到主屏幕」**，按提示完成安装。

### 3.2 首次配对 PIN 登录与注销

1. 打开手机端 PWA 后，若当前会话未认证，工作台会自动弹出 **「远端访问配对验证」** 浮层。
2. 输入第 2 步在本机设置的 **Pairing PIN** 并点击 **「配对登录」**（调用 `POST /api/auth/pair` 签发 `HttpOnly; SameSite=Strict; Secure` Cookie）。
3. 认证成功后，顶部操作栏会显示 **「注销远端」** 按钮；点击即可调用 `POST /api/auth/logout` 销毁当前设备会话并重新锁定界面。

### 3.3 移动端底部 4 Tab 导航说明

在窄屏（`<= 768px`）下，桌面双分隔条自动隐藏，底部固定展示 4 个触控友好的主导航 Tab（适配 `safe-area-inset-bottom`）：

| Tab | 功能说明 |
| --- | --- |
| **会话** | 查看当前任务对话流、进展简报、待拍板事项并发送补充指令 |
| **看板** | 切换成果 / 看板 / 甘特图 / 改动视图，跟踪各端卡片执行进度 |
| **审批** | 快速查看待确认与历史审批记录 |
| **状态** | 查看运行状态自检、成员连接与受控管理入口 |

---

## 4. 飞书企业自建应用长连接机器人配置

### 4.1 飞书开放平台配置步骤

1. 登录飞书开放平台，创建 **「企业自建应用」**。
2. 在 **「添加应用能力」** 中开启 **「机器人」** 能力。
3. 在 **「事件与回调 → 事件配置」** 中，将订阅方式设为 **「使用长连接接收事件」**（出站 WebSocket，无需填写公网请求网址），并订阅接收消息事件（如 `im.message.receive_v1`）与卡片回传交互回调 `card.action.trigger`（用于接收互动卡片按钮点击回调，与 `feishu_bot.py` 注册的 `card_action_trigger` 处理项一致）。
4. 在 **「权限管理」** 中按需开通机器人读取消息、发送单聊/群聊消息与互动卡片权限，然后发布应用版本并确保对你本人或目标群组可见。

### 4.2 本地配置文件与环境变量

在 Team Up 数据目录下创建 `data_root/feishu_bot.json`（以下均为占位示例，**请替换为真实值且切勿提交到 Git**）：

```json
{
  "enabled": true,
  "appId": "<YOUR_FEISHU_APP_ID>",
  "appSecret": "<YOUR_FEISHU_APP_SECRET>",
  "allowedOpenIds": ["<YOUR_FEISHU_OPEN_ID>"],
  "allowedChatIds": ["<YOUR_FEISHU_CHAT_ID>"],
  "baseUrl": "https://<your-machine>.<your-tailnet>.ts.net:8443"
}
```

也可通过环境变量覆盖（适合无落盘密钥场景）：

- `TEAMUP_FEISHU_APP_ID`：飞书企业自建应用 App ID
- `TEAMUP_FEISHU_APP_SECRET`：飞书企业自建应用 App Secret
- 搭配 `feishu_bot.json` 中的 `allowedOpenIds`、`allowedChatIds` 与 `baseUrl` 使用。

### 4.3 可选依赖 `lark-oapi` 安装说明

飞书长连接运行器依赖官方 SDK `lark-oapi`（为可选依赖，未安装时 `teamupd` 主服务不受任何影响）：

```bash
pip install lark-oapi
```

### 4.4 5 条双向指令说明

在已放行的飞书私聊或群聊中向机器人发送以下指令：

| 指令 | 说明 |
| --- | --- |
| `/status` | 查询 Team Up 当前运行状态、活跃任务数与远端/成员在线概览 |
| `/tasks` | 列出最近进行中与待处理的任务摘要列表 |
| `/approve <id>` | 批准指定编号的待确认审批请求 |
| `/reject <id>` | 拒绝指定编号的待确认审批请求 |
| `/dispatch <project> <prompt>` | 向指定 `<project>` 发起新任务派工（`<prompt>` 为需求说明） |

---

## 5. 常见问题与排障清单

1. **手机打不开工作台或提示无法连接（未开 tailnet / 端口不匹配）**
   - 检查手机与开发机是否都已开启 Tailscale 并登录同一账号。
   - 在开发机执行 `tailscale serve status`，确认 `https://<your-machine>.<your-tailnet>.ts.net:8443` 映射指向 `http://127.0.0.1:8766` 且 `teamupd` 正在运行（若 `443` 已被 Gemini Web Remote MCP Funnel 占用，保持 `443` 不动并使用 `8443`）。
   - 检查 `remote_access.json` 中 `"enabled"` 是否为 `true`，以及 `"allowedHosts"` 是否准确包含当前访问的 `*.ts.net:8443` 地址。
2. **输入 Pairing PIN 返回 `429`（PIN 锁定）**
   - 连续 5 次输入错误 PIN 会自动锁定 300 秒以防止暴力破解。
   - 等待锁定期满（参考响应中的 `retryAfter` 秒数），或在开发机本机执行 `python -m teamupd.remote_access pin` 重新设置 PIN（重置 PIN 会立即清零失败计数并解除锁定）。
3. **飞书机器人收到消息但无任何响应（空白名单拒绝）**
   - 安全设计默认 fail-closed：当 `allowedOpenIds` 与 `allowedChatIds` 同时为空时，机器人会拒绝处理全部入站消息。
   - 请在 `data_root/feishu_bot.json` 中至少配置你本人的 `open_id` 到 `allowedOpenIds`（或目标群 `chat_id` 到 `allowedChatIds`）后重试。
4. **未安装 `lark-oapi` 时的优雅降级**
   - 若环境中未安装 `lark-oapi`，飞书长连接模块会自动优雅降级为不可用状态并记录提示，不会阻塞 `teamupd` 主服务、本地桌面端或手机端 PWA 的正常运行；按第 4.3 节执行 `pip install lark-oapi` 后重启即可恢复。
5. **如何确认没有误开公网 Funnel**
   - 在开发机执行：
     ```bash
     tailscale funnel status
     ```
   - 正常情况下，工作台端口 `8766` **绝对不应出现在 `tailscale funnel status` 的任何条目中**（仅允许出现在 `tailscale serve status` 的 tailnet-only 映射中）。若发现误开，仅关闭误开的 Team Up 对应端口（例如 `tailscale funnel --https=8443 off`），并运行 `python -m teamupd.remote_access revoke`（若 `daemon.py` 启动时指定了自定义 `--data-dir <PATH>`，请同步传 `--data-root <PATH>`，并核对输出 JSON 中的 `dataRoot` 与 `configExists: true`）吊销既有会话。**警告**：若 `443` 正在托管其他服务（例如 `127.0.0.1:8767` Gemini Web Remote MCP），**切勿**执行 `tailscale funnel --https=443 off`。
