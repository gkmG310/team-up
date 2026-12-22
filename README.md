<div align="center">

# Team Up

**把你本机所有的 AI CLI 与桌面端协作成员，编排成一支并行、可控、可观测的本地工程团队**

[![Version](https://img.shields.io/badge/version-v0.8.4-6366f1?style=flat-square)](docs/ROADMAP.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![License](https://img.shields.io/badge/License-MIT-10b981?style=flat-square)](LICENSE)

**简体中文** · [English](README.en.md)

<br />

<img src="docs/assets/workbench-home.png" alt="Team Up 默认工作台首页" width="96%" />

*默认工作台首页：自然语言统一入口 · 左侧项目与成员/额度/缓存监控 · 右侧「成果 / 看板 / 甘特图 / 改动」四视图舞台*

</div>

---

## 为什么是 Team Up？

大多数开发者本机已经装了好几个 AI 编程工具——各自有各自的强项、订阅额度与上下文窗口，却只能一个个手动切窗口、复制粘贴、人工对齐改动。

**Team Up** 是一个**零外部依赖、本机优先（Local-First）**的多端协同编排引擎（`teamupd`）。你不需要为它再买一份 API Key，也不用把代码上传到任何中转平台：它直接驱动你本机已登录的多个 AI CLI 与桌面协作端，在隔离的 Git Worktree 中并行开发、自动验收、跨端对抗评审，再干净地合并回主仓库。

### 三大核心特色

<table>
<tr>
<td width="33%" valign="top">

### 1. 不止 CLI，打通桌面端协同
- **内置 8 个主流 AI CLI 适配器**：Codex、Antigravity、Claude Code、Gemini CLI、OpenCode、Kimi Code、Z-Code、DSH
- **打通桌面协作端**：原生纳入桌面端成员（如 Kimi Work），在同一项目、同一「全部 / 桌面 / CLI」看板与同一验收闭环内联动
- **声明式扩展**：无需改源码，在 `~/.teamup/hosts.json` 声明配置即可接入任意自定义无头 CLI

</td>
<td width="33%" valign="top">


### 2. 工作台 + 本机 CLI 双形态
- **给人类用**：浏览器打开即用的三栏工作台，支持自然语言流式讨论、比稿对比、拖拽分栏与系统原生提示音
- **给任意 Coding Agent 用**：守护进程自动发布零依赖 JSON CLI（`teamup`），无论你正在使用 Claude Code、Codex、Antigravity 还是其他 Agent，都能直接调用 Team Up 拆卡并行、跑门禁、查 Diff 与一键合入

</td>
<td width="33%" valign="top">


### 3. 全景可观测：额度 · 缓存 · 断点 · 看板
- **额度与健康路由**：可选对接 `cc-switch` 监控各端 5h / 周 / 月剩余额度与近 7 天可靠性，遇 429 限流或认证失效自动熔断切池
- **真实逐调用缓存账本**：按 `已知缓存读取 / 已知总输入` 诚实计量命中率与微额费用，未知数据绝不凑分母
- **遥测断点 + 四视图看板**：自动聚合超时/限流/异常退出等产品断点；「成果 / 看板 / 甘特图 / 改动」一眼看清开发全局

</td>
</tr>
</table>

---

## 界面一览：多端并行推进与独立对抗审查

### 多端并行看板（CLI + 桌面端统一视角）

<div align="center">
<img src="docs/assets/workbench-kanban.png" alt="Team Up 多端并行看板视图" width="96%" />
</div>

- **一眼看清开发全局**：三栏实时联动展示各端交付卡片、文件改动与原生验证绿灯，右上角支持「全部 / 桌面 / CLI」切换筛选，底部实时映射 `拍板 — 执行 — 复核 — 验收` 四阶段与逐调用缓存命中率环。


### 代码改动与多视角独立对抗审查

<div align="center">
<img src="docs/assets/workbench-diff.png" alt="Team Up 代码改动与独立对抗审查视图" width="96%" />
</div>

- **多视角委员会复核 + 后台无感守护**：`Codex (correctness)` 与 `Antigravity (security)` 并行只读复核把关；内置守护进程级原生系统提示音（`v0.6.4`），任务就绪待验收或遇到阻断/失败需人工介入时自动响铃，最小化或关闭浏览器也不错过。

---


## 核心架构与质量闭环

```mermaid
flowchart LR
    U["开发者 / 任意 Coding Agent"] -->|"工作台 SSE 或 JSON CLI"| D["teamupd 单进程守护引擎<br/>(SQLite 状态机 + 127.0.0.1)"]
    D --> L["主控规划与讨论<br/>复杂度自动路由 L0 / L1 / L2"]
    L --> W["隔离 Git Worktree 并行 DAG<br/>(单端 4 并发 · 全局 12 并发 · 写域门禁)"]
    W --> CLI["CLI 端池<br/>Codex / AGY / Claude / Gemini<br/>OpenCode / Kimi / Z-Code / DSH / Custom"]
    W --> DESK["桌面协作端<br/>Kimi Work"]
    CLI --> V["原生验收门禁 + 三级修复漏斗<br/>pytest / tsc · 强端只读会诊 · 兜底验收"]
    V --> R["多端只读对抗评审会<br/>(reviewCommittee)"]
    R -->|"通过 / 确认放行"| M["原子合入主仓库 + 系统提示音"]
```


### 工程级能力清单（`v0.8.0`）

| 能力维度 | 核心特性 |
| :--- | :--- |
| **并行编排与写域保护** | 每张卡片独占独立 Git worktree；支持**单端 4 并发 / 全局 12 并发**；强制校验 `exclusive_paths` 写域边界与只读依赖挂载，彻底避免并发互踩 |
| **活动感知软超时（Option A）** | 覆盖写代码卡与只读对抗审查卡；软超时后只要仍在活跃输出或执行，自动顺延最多 `+15 分钟`（总硬顶 `≤45 分钟`，顺延期 `90s` 静默即切），兼顾慢思考模型与卡死止损 |
| **原生门禁与三级修复漏斗** | 交回自动跑原生 `pytest` / `tsc` / 自定义验证命令；原端热会话自修失败后触发强端隔离只读会诊（`advisor`）；非零退出但已有改动时走客观门禁兜底验收或热交接 |
| **只读对抗评审会（`reviewCommittee`）** | 支持多强端分视角（正确性/竞态 + 安全/回归）隔离只读并发复核；Turbo 模式下大改动自动触发合入前门禁，有阻断即 fail-closed 暂停合入 |
| **多产物验收闭环** | 除 `code` 代码改动外，原生支持 `consult` / `research` / `file` / `controlled_op` 多产物验收与逐卡回读确认机制 |
| **本机 A 级安全边界** | 零系统服务安装、零 UAC 弹窗、仅绑定 `127.0.0.1`、HMAC CLI 会话证明、只读任务空目录启动隔离（防 `.env` 与业务 Key 串味）、跨帧脱敏 Diff 与无跟随符号链接清理 |

---

## Agent-First CLI：让任意 Coding Agent 轻松调用 Team Up

Team Up 不只是一个图形工作台——守护进程启动后，会自动发布免配置、零依赖的本机 CLI 入口（全部命令输出结构化 UTF-8 JSON）。

你可以把 Team Up 当作任何 Coding Agent（Claude Code、Codex、Antigravity、OpenCode、Cursor 等）的**多端并行执行底座**：让主 Agent 专注架构决策与验收，把拆好的并行子任务交给 `teamup` 调度其他端同时落地：

```bash
# 查看守护进程、各端健康分与剩余额度
teamup status

# 注册一个 Git 仓库为协作项目
teamup projects create --name my-app --workspace /path/to/your-git-repo

# 使用上一步返回的 project.project_id 预检或直接派发多卡并行任务（自动路由最健康的执行端）
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode auto

# 阻塞等待全部卡片绿灯就绪，随后查看脱敏 Diff 并合入主工作树
teamup wait --task TASK-XXXXXXXX --until collect_ready --timeout 1800
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

> **入口位置**（启动后自动原子发布，不擅自改写系统 `PATH`）：
> - **Windows**：`%LOCALAPPDATA%\TeamUp\teamup.cmd`
> - **macOS**：`~/Library/Application Support/TeamUp/teamup`
> - **Linux**：`${XDG_STATE_HOME:-~/.local/state}/teamup/teamup`

---

## 5 分钟快速上手

### 环境要求

- **Python `3.11+`**（仅使用标准库，零 `pip install`）
- **Git `2.30+`**
- 至少安装并登录 1 个本机 AI CLI（详见 [HOST-MATRIX.md](HOST-MATRIX.md)）

### 1. 克隆并启动守护进程

```bash
git clone https://github.com/tiboman310/team-up.git
cd team-up
```

**Windows (PowerShell)：**

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_teamupd.ps1 -OpenBrowser
```

**macOS / Linux (Bash)：**

```bash
chmod +x ./scripts/start_teamupd.sh ./scripts/stop_teamupd.sh
./scripts/start_teamupd.sh --open-browser
```

启动后浏览器访问 `http://127.0.0.1:8766` 即可进入工作台。更多启停参数、自定义数据目录、开机自启与排障见 [docs/START-STOP.md](docs/START-STOP.md)。

### 2. 自定义 CLI 适配器（可选）

无需修改源码，通过 `~/.teamup/hosts.json`（或 `TEAMUP_HOSTS_CONFIG`）即可覆盖内置端路径、开关内置端，或接入任意支持无头执行的自定义 CLI：

<details>
<summary>点击展开 <code>~/.teamup/hosts.json</code> 配置示例</summary>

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
    },
    "zcode": {
      "enabled": false
    }
  }
}
```

- **环境变量覆写**：`TEAMUP_HOST_<ROLE>_EXE` 可直接指定单个端可执行路径（优先级高于 `hosts.json`）。
- **系统提示音开关**：守护进程默认开启，如需静音可设置 `TEAMUP_SOUND_NOTIFY=0`。
- **额度桥说明**：检测到本机 `cc-switch` 数据库时自动只读接入配额与缓存遥测；未安装时自动静默降级，不影响核心调度。

</details>

---

## 文档导航

| 文档 | 说明 |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | 内置 8 端 CLI、桌面协作端与声明式自定义适配器能力矩阵 |
| [docs/START-STOP.md](docs/START-STOP.md) | Windows / macOS / Linux 启停脚本、自启配置与运维排障指南 |
| [docs/DESIGN.md](docs/DESIGN.md) | 单进程引擎、SQLite 状态机、DAG 并行、对抗评审会与跨平台进程树监督设计 |
| [docs/SECURITY.md](docs/SECURITY.md) | 本地安全边界、脱敏机制与威胁模型 |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini 网页端远程 MCP 网关接入指南（Tailscale Funnel + OAuth 2.0 PKCE） |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 版本演进记录与路线图单一真相页（当前基线 `v0.8.4`） |

---

## 本地测试

```bash
# macOS / Linux
PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py"

# Windows (PowerShell)
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests -p "test_*.py"
```

## 开源许可

本项目基于 [MIT License](LICENSE) 开源；第三方声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
