# Team Up

**Team Up** 是一个轻量级、本机优先（local-first）的多端 AI 编程协同编排引擎（`teamupd`）。
它把你本机已登录的多个 AI CLI 工具（Codex、Antigravity、Claude Code、Gemini CLI、OpenCode、Kimi Code、Z-Code、DSH 以及任意自定义 CLI）统一接入同一个单进程守护服务，在隔离的 Git worktree 中并行推进 DAG 任务、执行原生验收与跨端只读评审，并通过浏览器工作台与本机 CLI 提供完整观测。

> **当前版本**：`v0.5.0`（支持 Windows / macOS / Linux，零外部运行时依赖，Python 3.11+ 标准库即可启动）

---

## 核心能力

- **插件化 CLI 适配器注册表（`CliAdapter`）**：内置 8 个主流 AI CLI 适配器；支持通过 `~/.teamup/hosts.json` 或环境变量声明式覆盖路径、禁用端或接入自定义 CLI，前端与调度层完全由 `/api/hosts` 动态驱动。
- **Git Worktree 并行 DAG + 写域门禁**：每张卡片在独立 worktree 中执行，强制校验 `exclusive_paths` 写域边界与只读依赖挂载，避免多端并发互踩。
- **原生验收 + 三级修复漏斗 + 只读对抗评审会**：执行交回后自动运行原生 `pytest` / `tsc` / 自定义验证命令；原端热会话自修失败后触发强端隔离只读会诊（`advisor`）；合入前按阈值触发多端只读对抗评审会（`reviewCommittee`）。
- **流式主控讨论与多端比稿**：支持真流式 SSE 讨论、可折叠思考面板、独立比稿方案隔离对比、粘性分离的派工/比稿名单与禁用成员显式阻断。
- **可选配额与真缓存遥测**：自动对接可选的本机 `cc-switch` 数据库；未安装时自动降级为空操作 Provider，不影响任何核心调度功能。
- **本机 A 级安全边界**：零系统服务安装、零 UAC 弹窗、回环地址绑定 + HMAC CLI 会话证明、脱敏 Diff 与全路径无跟随符号链接清理。

---

## 5 分钟快速上手

### 环境要求

- Python `3.11+`（仅需标准库）
- Git `2.30+`
- 至少安装并登录 1 个本机 AI CLI（见 [HOST-MATRIX.md](HOST-MATRIX.md)）

### 1. 启动守护进程与工作台

**Windows (PowerShell):**

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_teamupd.ps1 -OpenBrowser
```

**macOS / Linux (Bash):**

```bash
chmod +x ./scripts/start_teamupd.sh ./scripts/stop_teamupd.sh
./scripts/start_teamupd.sh --open-browser
```

启动后浏览器打开 `http://127.0.0.1:8766` 即可进入工作台。详细参数、自定义数据目录与停止方式见 [docs/START-STOP.md](docs/START-STOP.md)。

### 2. 使用本机 CLI（可选）

守护进程启动后会自动发布 `cli-session.json` 与可执行入口（不自动修改 `PATH`）：
- **Windows**：`%LOCALAPPDATA%\TeamUp\teamup.cmd`
- **macOS**：`~/Library/Application Support/TeamUp/teamup`
- **Linux**：`${XDG_STATE_HOME:-~/.local/state}/teamup/teamup`

可直接按完整路径调用（或把上述目录加入 `PATH`），全部命令输出 UTF-8 JSON：

```bash
# 以 Linux 为例（macOS / Windows 替换为上方对应入口路径）
TEAMUP_BIN="${XDG_STATE_HOME:-$HOME/.local/state}/teamup/teamup"

# 1. 查看守护进程与适配器状态
"$TEAMUP_BIN" status

# 2. 注册一个已有提交的 Git 仓库为项目（注意：内置 proj-default 指向数据目录，不含 Git HEAD）
"$TEAMUP_BIN" projects create --name my-repo --workspace /path/to/your-git-repo

# 3. 列出项目与角色模型
"$TEAMUP_BIN" projects list
"$TEAMUP_BIN" models list --role opencode

# 4. 使用上一步返回的 project.project_id（或 project.id）预检派工单（不执行）
"$TEAMUP_BIN" dispatch --project "$PROJECT_ID" --prompt-file ./request.md --dry-run

# 5. 查看脱敏 Diff
"$TEAMUP_BIN" diff --task TASK-XXXXXXXX --role opencode --text
```

---

## 自定义 CLI 适配器（`~/.teamup/hosts.json`）

无需改源码即可通过 `~/.teamup/hosts.json`（或 `TEAMUP_HOSTS_CONFIG` 指定路径）覆盖内置端路径、开关内置端，或注册任意自定义无头 CLI：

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

- 环境变量覆盖：`TEAMUP_HOST_<ROLE>_EXE` 可直接指定单个端的可执行路径（优先级高于 `~/.teamup/hosts.json`）。
- 额度桥说明：若本机装有 `cc-switch`，Team Up 会以只读方式读取其配额/缓存指标；未安装时自动降级，无需额外配置。

---

## 文档导航

- [HOST-MATRIX.md](HOST-MATRIX.md) — 内置 8 端与自定义 CLI 适配器能力矩阵
- [docs/START-STOP.md](docs/START-STOP.md) — Windows / macOS / Linux 启停、自启与排障指南
- [docs/DESIGN.md](docs/DESIGN.md) — 单进程引擎、SQLite 状态机、DAG、评审会与跨平台进程树监督设计
- [docs/SECURITY.md](docs/SECURITY.md) — 安全边界与威胁模型
- [docs/ROADMAP.md](docs/ROADMAP.md) — 版本路线图单一真相页

---

## 本地测试

```bash
# macOS / Linux
PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py"

# Windows (PowerShell)
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests -p "test_*.py"
```

## 开源许可

见 [LICENSE](LICENSE) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
