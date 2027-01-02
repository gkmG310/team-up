<div align="center">

# Team Up

**让手头所有 AI 编程工具组队干活：各自改代码、自动跑测试、互相挑错后再合入**

[![Version](https://img.shields.io/badge/version-v0.9.4-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Win%20%26%20macOS%20App%20%7C%20Linux%20CLI-0ea5e9?style=flat-square)](https://github.com/gkmG310/team-up/releases/latest)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[English](README.md) · **简体中文** · [日本語](README.ja.md) · [한국어](README.ko.md) · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/teamup-demo.gif" alt="Team Up 28 秒多端并行实录" width="96%" />

*28 秒实录 · 10 端协作（8 个内置 CLI + 自定义 · Kimi Work · Gemini Web）· 6 语种原生桌面版*

</div>

> **合规说明**：直接调用你电脑上装好的官方 CLI 和官方远程 MCP —— 不偷令牌、不改软件、不走代理、不抓网页。
> 本机装了 `cc-switch` 时才会只读查看剩余额度；设 `TEAMUP_QUOTA_PROVIDER=none` 可彻底关掉。

---

## 谁能入队（10 端）

<div align="center">
<img src="docs/assets/ecosystem-bento-zh.svg" alt="Team Up 10 端协作矩阵" width="100%" />
</div>

- **8 个内置命令行 AI + 自定义**：Codex、Antigravity、Gemini CLI、OpenCode、Kimi Code、CodeBuddy、DSH、Z-Code；其他命令行工具写进 `~/.teamup/hosts.json` 就能接进来。
- **Kimi Work 桌面端**：有活才醒，闲时不烧额度。
- **Gemini 网页端（可选）**：安全直连，只改你指定的目录。

---

## 怎么干活

<div align="center">
<img src="docs/assets/process-loop-zh.svg" alt="Team Up 五步协作流程" width="100%" />
</div>

- **互不抢文件**：每张任务卡走独立分支，各自只改分到的文件。
- **自动跑测试**：改完先跑测试，过了才算交付。
- **互相挑错**：换个 AI 先审代码，发现严重问题直接拦住，不让合入。

### 并行看板

<div align="center">
<img src="docs/assets/workbench-kanban.png" alt="Team Up 多端并行看板" width="96%" />
</div>

*多张卡片同时推进 · 可按全部 / 桌面 / CLI 筛选 · 底部实时显示进度和缓存*

### 改动与挑错

<div align="center">
<img src="docs/assets/workbench-diff.png" alt="Team Up 代码改动与交叉挑错" width="96%" />
</div>

*Codex 查逻辑与并发，Antigravity 查安全与回归；有问题自动暂停合入*

### 额度与设置

<div align="center">
<img src="docs/assets/workbench-layer2.png" alt="Team Up 额度、缓存与项目归档" width="96%" />
</div>

*成员额度、缓存明细、项目归档都在这里；6 语种随时切，手机扫码也能看进度*

<details>
<summary>查看工作台首页截图</summary>
<div align="center">
<img src="docs/assets/workbench-home.png" alt="Team Up 工作台首页" width="96%" />
</div>
</details>

---

## 缓存实话实说

<div align="center">
<img src="docs/assets/cache-trust-bento-zh.svg" alt="Team Up 缓存统计、智能路由与本机安全" width="100%" />
</div>

- **只看输入缓存，不是总账单省钱**：`96.94%` 算的是「能查到明细的 CLI 调用里，重复输入命中缓存的比例」（`known_cache_read / known_total_in` = `125,248,013 / 129,205,079` tokens）。
- **只算有据可查的样本**（`2026-12-17` – `2026-12-24`，共 `3,714` 次调用）：有明细的 **`676` 次（`18.2%`）** 参与计算；没报明细的 **`3,038` 次（`81.8%`）** 直接排除，绝不凑数（另有 `33` 条汇总和 `82` 次未上报派单未计入）。
- **这 676 次来自谁**：`98.4%` 来自 DSH（`deepseek-v4.1-flash`，`97.10%`），`1.6%` 来自 Codex（`gpt-6.2-sol` / `gpt-6.3-astra`，`96.48%`）；剔除的 `3,038` 次包含未报逐次缓存的 OpenCode、Kimi Code、Gemini Web、Z-Code、Antigravity，以及 DSH/Codex 上的 `36` 次未知调用。
- **不瞎估花销**：包月和未报费用的工具拿不到账单（`costComplete: false`），单次成本直接留空（`null`）。

---

## 命令行调用

启动后自动提供 `teamup` 命令，Codex、Antigravity、OpenCode、Gemini CLI、Cursor 或其他 Agent 都能直接派活：

```bash
# 看各端状态和额度
teamup status

# 登记本地 Git 项目（记下返回的 project.project_id）
teamup projects create --name my-app --workspace /path/to/your-git-repo

# 派发任务并等全部做完
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# 看改动并确认合入（非 turbo 模式）
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

<details>
<summary>查看命令行文件位置（不改系统 PATH）</summary>

- **Windows**：`%LOCALAPPDATA%\TeamUp\teamup.cmd`
- **macOS**：`~/Library/Application Support/TeamUp/teamup`
- **Linux**：`${XDG_STATE_HOME:-~/.local/state}/teamup/teamup`

</details>

---

## 怎么用

### 准备什么

1. **桌面版（Windows / macOS）**：去 [GitHub Releases](https://github.com/gkmG310/team-up/releases/latest) 下安装包，装完即用。（不装桌面版或在 Linux 改用命令行/源码启动，需 **Python 3.11+** 和 **Git 2.30+**，零额外依赖。）
2. **AI 工具**：本机装好并登录至少 1 个官方命令行 AI（或在 `~/.teamup/hosts.json` 配自己的工具）。
3. **Gemini 网页端（可选）**：只需一个 HTTPS 通道（如 Tailscale Funnel），**Docker 现为可选项**（跑 `teamup remote-mcp setup` 一键配好）。本机装好且启动了 Docker 时，`geminiweb` 代码卡验收会自动在断网 Docker 容器里跑；没装 Docker 时，Team Up 会自动切回本机，仅在卡片独立 Git worktree 里运行预先批准的 `verifyCommands`（开箱免装 Docker）。如需强制只用 Docker 隔离，设 `TEAMUP_REMOTE_VERIFY_MODE=docker`（设 `host` 可跳过 Docker 检测；默认 `auto`）。

### 命令行启动

```bash
# 方式 A：一行安装并启动
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.ps1 | iex

# 方式 B：uvx 直接跑（免克隆）
uvx --from git+https://github.com/gkmG310/team-up.git teamup start --open-browser

# 方式 C：源码启动
git clone https://github.com/gkmG310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# 可选：配置 Gemini 网页端
teamup remote-mcp setup
```

启动后打开 `http://127.0.0.1:8766`。

### 安装包提示

1.0 前的桌面安装包暂无商业代码签名：

- **macOS**：Apple Silicon (`aarch64`) `.dmg` 已在真机 Mac 实测通过；暂未做 Apple 商业公证，首次打开若被拦截，执行 `xattr -cr "/Applications/Team Up.app"`。
- **Windows**：若 SmartScreen 提示未知发布者，点 **更多信息 → 仍要运行**。
- **Linux**：直接用上方 `uvx`、`pip` 或一键脚本启动（CLI + 网页工作台；v0.9.4 暂未提供 Linux 桌面安装包）。
- **核对文件**：下载后对照 Release 页的 `SHA256SUMS.txt` 校验哈希（`sha256sum -c SHA256SUMS.txt` 或 PowerShell `Get-FileHash`）。
- **源码兜底**：不想用未签名安装包，直接用上面的 `uvx`、脚本或源码跑即可。

<details>
<summary>展开 <code>~/.teamup/hosts.json</code> 自定义工具示例与常用开关</summary>

```json
{
  "schema": "teamup.hosts.v1",
  "hosts": {
    "mybot": {
      "enabled": true,
      "label": "MyBot CLI",
      "badge": "MB",
      "exe": "/usr/local/bin/mybot",
      "args": ["run", "--cwd", "{workspace}", "--prompt", "{prompt}"],
      "modelArgs": ["--model", "{model}"],
      "effortArgs": ["--effort", "{effort}"],
      "supportedModels": ["mybot-fast", "mybot-pro"],
      "defaultModel": "mybot-fast",
      "supportedEfforts": ["low", "medium", "high"],
      "defaultEffort": "medium"
    }
  }
}
```

- **指定路径**：环境变量 `TEAMUP_HOST_<ROLE>_EXE` 优先于 `hosts.json`。
- **关闭提示音**：设 `TEAMUP_SOUND_NOTIFY=0`。
- **关闭额度读取**：设 `TEAMUP_QUOTA_PROVIDER=none`。
- **Gemini 网页端验收模式**：`TEAMUP_REMOTE_VERIFY_MODE=auto`（默认：Docker 就绪时走断网容器，否则自动回退本机运行预批准命令）、`docker`（强制仅容器隔离）或 `host`（跳过 Docker 检测直接本机验证）。

</details>

---

## 更多文档

| 文档 | 内容 |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | 支持的 AI 工具清单与自定义接入 |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini 网页端接入步骤 |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | 网页 / 桌面端接入协议 v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | 手机扫码看进度与飞书机器人 |
| [docs/START-STOP.md](docs/START-STOP.md) | 启停脚本与常见问题 |
| [docs/DESIGN.md](docs/DESIGN.md) | 内部设计与评审机制 |
| [docs/SECURITY.md](docs/SECURITY.md) | 本地安全边界与脱敏说明 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 版本记录与路线图（当前基线 `v0.9.4`） |

## 许可

源码公开（Source-available），基于 [MITNC-1.0](LICENSE)（`LicenseRef-MITNC-1.0`）发布 · 第三方声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
