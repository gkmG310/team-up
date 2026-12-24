<div align="center">

# Team Up

**把网页端、桌面端与本机全部 AI CLI，编排成一支并行、可验证、可观测的本地工程团队**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.en.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![License](https://img.shields.io/badge/License-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

**简体中文** · [English](README.en.md) · [日本語](README.ja.md) · [한국어](README.ko.md) · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/workbench-home.png" alt="Team Up Apple Stack-Glass 工作台首页" width="96%" />

*Apple Stack-Glass 分层工作台 · 原生内置 6 语种切换（中 / 英 / 日 / 韩 / 西 / 德） · 100% Rust Tauri v2 桌面端 · 11 端协同 · 实时逐调用缓存命中率环*

</div>

---

## 11 端大一统：Kimi Work 桌面端 + Gemini Web 网页端 + 9 大 CLI

<div align="center">
<img src="docs/assets/ecosystem-bento-zh.svg" alt="Team Up 11 端大一统生态矩阵" width="100%" />
</div>

> **零额外 API 费用、零云端锁死**：直接复用你已有订阅——甚至把 **Gemini 网页端**（远程 MCP 网关 + OAuth 2.0 PKCE + 9 沙箱工具）与 **Kimi Work 桌面端**（Stdio MCP 零空转看门狗）一起拉进同一条 Git Worktree 并行流水线。

---

## 全自动闭环过程管理

<div align="center">
<img src="docs/assets/process-loop-zh.svg" alt="Team Up 五步全自动闭环过程管理" width="100%" />
</div>

### 多端并行实战看板（Gemini Web + Kimi Work + CLI 同屏推进）

<div align="center">
<img src="docs/assets/workbench-kanban.png" alt="Team Up 多端并行看板视图" width="96%" />
</div>

*四卡独立 Git Worktree 并发 · 右上角「全部 / 桌面 / CLI」切换 · 底部 `拍板 — 执行 — 复核 — 验收` 阶段条与实时缓存命中率环*

### 代码改动与双视角对抗评审

<div align="center">
<img src="docs/assets/workbench-diff.png" alt="Team Up 代码改动与独立对抗评审视图" width="96%" />
</div>

*Codex（正确性/竞态）+ Antigravity（安全/回归）隔离只读并发把关 · 有阻断即 fail-closed 暂停合入*

---

## 缓存账本 · 智能路由 · 本机 A 级安全

<div align="center">
<img src="docs/assets/cache-trust-bento-zh.svg" alt="Team Up 真实缓存账本、智能路由与本机安全" width="100%" />
</div>

### 空间分层抽屉：成员额度 · 用量与缓存 · 任务管理与项目归档

<div align="center">
<img src="docs/assets/workbench-layer2.png" alt="Team Up Apple Stack-Glass 二级抽屉与项目归档管理" width="96%" />
</div>

*背景双栏柔焦退让、五标签玻璃抽屉收束低频管理 · 内置 6 语种实时切换（简体中文 / English / 日本語 / 한국어 / Español / Deutsch）、项目文件夹一键归档与恢复、局域网/Tailscale 手机扫码（ETag 304 秒开）与飞书人话任务卡*

---

## Agent-First CLI：让任意 Coding Agent 一行调用多端并行

守护进程启动即自动发布零依赖 JSON CLI（`teamup`），无论你正在使用 Claude Code、Codex、Antigravity、OpenCode 还是其他 Agent，都能把它当作并行执行底座：

```bash
# 查看守护进程、各端健康分、推理档位与剩余额度
teamup status

# 注册一个 Git 仓库为协作项目（使用返回的 project.project_id）
teamup projects create --name my-app --workspace /path/to/your-git-repo

# 一步派发并阻塞等待终态，避免漏单
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# 查看脱敏 Diff 并合入（非 turbo 模式）
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

<details>
<summary>CLI 自动发布路径（零侵入系统 PATH）</summary>

- **Windows**：`%LOCALAPPDATA%\TeamUp\teamup.cmd`
- **macOS**：`~/Library/Application Support/TeamUp/teamup`
- **Linux**：`${XDG_STATE_HOME:-~/.local/state}/teamup/teamup`

</details>

---

## 10 秒上手（桌面安装包 / 一行安装 / `uvx`）

> **桌面端开箱即用**：在 [GitHub Releases](https://github.com/tiboman310/team-up/releases/latest) 直接下载 Windows / macOS / Linux 原生安装包（Tauri v2 双轨引擎：自动复用本机 Python 3.11+ 或零配置启用内置引擎）。
>
> **命令行运行**：仅需 **Python 3.11+**（纯标准库，零 `pip install` 第三方依赖）+ **Git 2.30+** + 至少 1 个已登录端（CLI / Kimi Work / Gemini Web）。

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

# Gemini Web 2 分钟一键向导（自动检测 Tailscale Funnel、认证配置与 Docker 验测镜像）
teamup remote-mcp setup
```

浏览器打开 `http://127.0.0.1:8766` 即可使用。支持通过 `~/.teamup/hosts.json` 声明式扩展任意无头 CLI，或用环境变量 `TEAMUP_HOST_<ROLE>_EXE` 覆写路径：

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
- **专属和弦提示音**：默认开启，设置 `TEAMUP_SOUND_NOTIFY=0` 可静音。
- **额度桥**：自动只读接入本机 `cc-switch` 数据库，未安装时静默降级。

</details>

---

## 文档导航

| 文档 | 说明 |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | 内置 CLI 适配器、桌面端与声明式自定义扩展能力矩阵 |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini 网页端远程 MCP 网关接入指南（Tailscale Funnel + OAuth 2.0 PKCE） |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Web / Desktop Worker 开放接入协议 v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | 手机局域网扫码 / Tailscale PWA 与飞书长连接机器人配置指南 |
| [docs/START-STOP.md](docs/START-STOP.md) | Windows / macOS / Linux 启停脚本、热重载与排障指南 |
| [docs/DESIGN.md](docs/DESIGN.md) | 单进程引擎、SQLite 状态机、DAG 并发与对抗评审会架构设计 |
| [docs/SECURITY.md](docs/SECURITY.md) | 本机安全边界、跨帧脱敏与威胁模型 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 版本演进记录与路线图单一真相页（当前基线 `v0.9.2`） |

## 测试与许可

```bash
# macOS / Linux
PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py"

# Windows (PowerShell)
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests -p "test_*.py"
```

基于 [MITNC-1.0](LICENSE) 协议发布（`LicenseRef-MITNC-1.0`）· 第三方声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
