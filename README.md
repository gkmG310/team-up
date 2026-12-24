<div align="center">

# Team Up

**以隔离并行 Git Worktree、确定性验证门禁与跨模型对抗评审，编排本机官方 AI CLI、桌面端与网页端**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.en.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

**简体中文** · [English](README.en.md) · [日本語](README.ja.md) · [한국어](README.ko.md) · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/teamup-demo.gif" alt="Team Up 23 秒多端并行实录演示" width="96%" />

*23 秒多端并行实录 · 10 端矩阵（8 大内置 CLI + 自定义 · Kimi Work · Gemini Web）· 6 语种原生 Tauri v2 工作台*

</div>

> **合规声明**：直接调用你本机已安装的官方 CLI 与官方远程 MCP —— 不提取 OAuth 令牌、不篡改 CLI 二进制、不做 API 代理中转、不做浏览器抓取。可选的 `cc-switch` 额度面板仅在本机存在其数据库时启用只读查询（设置 `TEAMUP_QUOTA_PROVIDER=none` 可彻底关闭）。

---

## 10 端统一编排：8 大内置 CLI + 自定义 · Kimi Work · Gemini Web

<div align="center">
<img src="docs/assets/ecosystem-bento-zh.svg" alt="Team Up 10 端统一编排矩阵" width="100%" />
</div>

每张任务卡在独立 Git Worktree 内执行，受 `exclusive_paths` 写域门禁、客观验证命令与跨模型只读对抗评审约束：

- **8 大内置 CLI + 自定义**：Codex、Antigravity、Gemini CLI、OpenCode、Kimi Code、CodeBuddy、DSH、Z-Code，以及通过 `~/.teamup/hosts.json` 声明式接入的任意无头 CLI。
- **Kimi Work 桌面端**：原生 Stdio MCP 看门狗插件，无单零空转，显式路由不与 CLI 争抢写域。
- **Gemini Web 网页端**（可选进阶）：基于本地 Streamable HTTP + OAuth 2.0 PKCE 远程 MCP 网关与 9 个沙箱工具接入同一并行流水线。

---

## 五步闭环与工作台实景

<div align="center">
<img src="docs/assets/process-loop-zh.svg" alt="Team Up 五步闭环过程管理" width="100%" />
</div>

### 多端并行看板

<div align="center">
<img src="docs/assets/workbench-kanban.png" alt="Team Up 多端并行看板视图" width="96%" />
</div>

*每卡独立 Git Worktree 并发 · `全部 / 桌面 / CLI` 视图筛选 · 底部 `拍板 — 执行 — 复核 — 验收` 阶段条与实时缓存命中率环*

### 代码改动与跨模型对抗评审

<div align="center">
<img src="docs/assets/workbench-diff.png" alt="Team Up 代码改动与跨模型对抗评审视图" width="96%" />
</div>

*`Codex`（正确性/竞态）+ `Antigravity`（安全/回归）隔离只读并行复核 · 检出阻断项自动 fail-closed 暂停合入*

### 分层玻璃抽屉（成员额度 · 用量缓存 · 任务归档 · 手机与飞书）

<div align="center">
<img src="docs/assets/workbench-layer2.png" alt="Team Up 二级抽屉与项目归档管理" width="96%" />
</div>

*五标签抽屉 · 原生 6 语种切换 · 项目一键归档/恢复 · 局域网/Tailscale 手机 PWA（ETag 304）与飞书长连接任务卡*

<details>
<summary>展开查看工作台首页静态视图</summary>
<div align="center">
<img src="docs/assets/workbench-home.png" alt="Team Up 工作台首页视图" width="96%" />
</div>
</details>

---

## 诚实缓存账本 · 智能路由 · 本机安全边界

<div align="center">
<img src="docs/assets/cache-trust-bento-zh.svg" alt="Team Up 缓存账本、智能路由与本机安全" width="100%" />
</div>

### 缓存口径说明（Cache Accounting）

工作台显示的缓存命中率严格定义为：**可计量 CLI 调用的提示词输入缓存命中率**（而非总账单节省比例）。

- **计算公式**（`src/teamupd/telemetry.py`）：`known_cache_read / known_total_in`，仅统计单次调用粒度且已上报精确缓存字段的记录（`granularity == "call"`、`precision != "unknown"`、`input_tokens > 0`）；所有 `unknown` 调用与 `session_summary` 汇总行均从分母剔除。
- **实测样本快照**（`2026-12-17` – `2026-12-24`，共 `3,714` 条调用记录）：
  - **可计量输入缓存命中率**：**`96.94%`**（`125,248,013 / 129,205,079` tokens）
  - **样本覆盖率**：**`676 / 3,714`** 次可计量调用（**`18.2%`**）；**`3,038`** 次 `unknown` 调用（**`81.8%`**）已剔除（另有 `33` 条 `zcode` 会话汇总行与 `82` 次未上报派单未计入）。
  - **可计量样本分布**：`dsh`（`deepseek-v4.1-flash`）占覆盖调用的 **`98.4%`**（`665/676`，占可计量输入 token 的 `74.2%`，命中率 `97.10%`）；`codex`（`gpt-6.2-sol` / `gpt-6.3-astra`）占 **`1.6%`**（`11/676`，占可计量输入 token 的 `25.8%`，命中率 `96.48%`）。
  - **已剔除的未计量端**：`opencode`（`2,586` 次，多为缓存口径不明确）、`kimicode`（`204`）、`geminiweb`（`164`，MCP 未上报用量）、`zcode`（`45` 次调用 + `33` 条汇总）、`antigravity`（`3`）。
- **费用口径**：未计量与订阅制宿主不返回账单明细（`costComplete: false`），因此单位交付成本诚实留空（`null`），不做外推估算。

---

## Agent-First CLI

守护进程启动即自动发布零依赖 JSON CLI（`teamup`），供 Codex、Antigravity、OpenCode、Gemini CLI、Cursor 或任意自定义 Agent 直接调用：

```bash
# 查看守护进程、各端健康分、推理档位与剩余额度
teamup status

# 注册一个 Git 仓库为协作项目（使用返回的 project.project_id）
teamup projects create --name my-app --workspace /path/to/your-git-repo

# 一步派发并阻塞等待终态
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# 查看脱敏 Diff 并合入（非 turbo 模式）
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

<details>
<summary>CLI 自动发布路径（不修改系统 PATH）</summary>

- **Windows**：`%LOCALAPPDATA%\TeamUp\teamup.cmd`
- **macOS**：`~/Library/Application Support/TeamUp/teamup`
- **Linux**：`${XDG_STATE_HOME:-~/.local/state}/teamup/teamup`

</details>

---

## 快速上手与分级前置要求

### 分级前置要求

1. **桌面工作台（开箱即用）**：在 [GitHub Releases](https://github.com/tiboman310/team-up/releases/latest) 下载原生 Tauri v2 安装包（自动复用本机 Python 3.11+ 或启用内置独立引擎）。源码/CLI 运行需 **Python 3.11+**（纯标准库，零 `pip install` 运行时依赖）+ **Git 2.30+**。
2. **Coding CLI 执行端**：需自行在本机安装并登录至少 1 个官方 CLI（Codex / Antigravity / Gemini CLI / OpenCode / Kimi Code / CodeBuddy / DSH / Z-Code，或在 `~/.teamup/hosts.json` 中配置自定义 CLI）。
3. **Gemini Web 远程 MCP（可选进阶）**：需额外部署 Docker 验证镜像与 HTTPS 隧道（如 Tailscale Funnel），运行 `teamup remote-mcp setup` 完成配置。

### 安装与启动

```bash
# 方式 A：单行安装并启动
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.ps1 | iex

# 方式 B：通过 uvx 零 clone 运行
uvx --from git+https://github.com/tiboman310/team-up.git teamup start --open-browser

# 方式 C：源码直跑
git clone https://github.com/tiboman310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# Gemini Web 可选进阶向导（检测 Tailscale Funnel、认证配置与 Docker 验证镜像）
teamup remote-mcp setup
```

启动后访问 `http://127.0.0.1:8766`。

### 未签名安装包说明与校验

1.0 正式版前的桌面安装包尚未进行商业代码签名：

- **macOS**：当前 `.dmg` / `.app.tar.gz` 为 Apple Silicon (`aarch64`) CI 构建产物，**尚未在实体 Mac 上完成人工实测**。如被 Gatekeeper 拦截，可执行 `xattr -cr "/Applications/Team Up.app"`。
- **Windows**：如 SmartScreen 弹出未知发布者提示，点击 **更多信息 → 仍要运行**。
- **校验和核验**：下载后对照 Release 页的 `SHA256SUMS.txt` 核验哈希（`sha256sum -c SHA256SUMS.txt` 或 PowerShell `Get-FileHash`）。
- **源码兜底**：如不希望运行未签名二进制，可直接使用上方的 `uvx`、安装脚本或 `git clone` 源码启动。

<details>
<summary>展开 <code>~/.teamup/hosts.json</code> 自定义适配器示例与运行开关</summary>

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

- **路径覆写**：`TEAMUP_HOST_<ROLE>_EXE` 优先级高于 `hosts.json`。
- **提示音开关**：默认开启，设置 `TEAMUP_SOUND_NOTIFY=0` 可静音。
- **可选额度桥**：存在本机 `cc-switch` 数据库时只读启用；未安装时静默降级，设置 `TEAMUP_QUOTA_PROVIDER=none` 可强制关闭。

</details>

---

## 文档导航

| 文档 | 说明 |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | 内置 CLI 适配器、桌面端与声明式自定义扩展能力矩阵 |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini 网页端远程 MCP 网关接入指南（Tailscale Funnel + OAuth 2.0 PKCE） |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Web / Desktop Worker 接入协议 v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | 手机局域网扫码 / Tailscale PWA 与飞书长连接机器人配置指南 |
| [docs/START-STOP.md](docs/START-STOP.md) | Windows / macOS / Linux 启停脚本、热重载与排障指南 |
| [docs/DESIGN.md](docs/DESIGN.md) | 单进程引擎、SQLite 状态机、DAG 并发与对抗评审会架构设计 |
| [docs/SECURITY.md](docs/SECURITY.md) | 本机安全边界、跨帧脱敏与威胁模型 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 版本演进记录与路线图单一真相页（当前基线 `v0.9.2`） |

## 许可

源码公开（Source-available），基于 [MITNC-1.0](LICENSE)（`LicenseRef-MITNC-1.0`）发布 · 第三方声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
