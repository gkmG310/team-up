<div align="center">

# Team Up

**Turn Web, Desktop, and all your local AI CLIs into one parallel, verifiable, and observable engineering team**

[![Version](https://img.shields.io/badge/version-v0.8.5-6366f1?style=flat-square)](docs/ROADMAP.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![License](https://img.shields.io/badge/License-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[简体中文](README.md) · **English**

<br />

<img src="docs/assets/workbench-home.png" alt="Team Up Apple Stack-Glass Workbench Home" width="96%" />

*Apple Stack-Glass Layered Workbench · Turbo Autonomous Mode · 11-Agent Matrix · Live Per-Call Cache Hit Ring*

</div>

---

## 11-Agent Unified Matrix: Kimi Work + Gemini Web + 9 Headless CLIs

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 11-Agent Unified Ecosystem" width="100%" />
</div>

> **Zero extra API relay, zero cloud lock-in**: reuse every subscription you already have—even bringing **Gemini Web** (Remote MCP Gateway + OAuth 2.0 PKCE + 9 sandboxed tools) and **Kimi Work Desktop** (zero-token Stdio MCP watchdog) into the same isolated Git worktree pipeline.

---

## Autonomous 5-Stage Process Loop

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Team Up 5-Stage Autonomous Process Loop" width="100%" />
</div>

### Live Multi-Agent Kanban (Gemini Web + Kimi Work + CLIs Side-by-Side)

<div align="center">
<img src="docs/assets/workbench-kanban.png" alt="Team Up Multi-Agent Parallel Kanban" width="96%" />
</div>

*Isolated Git worktrees per card · `All / Desktop / CLI` filter · `Approve — Execute — Review — Accept` stage bar & real-time cache hit ring*

### Code Diff & Dual-Lens Adversarial Review

<div align="center">
<img src="docs/assets/workbench-diff.png" alt="Team Up Code Diff & Independent Adversarial Review" width="96%" />
</div>

*Parallel read-only review (`Codex` correctness + `Antigravity` security) · fails closed automatically on blockers*

---

## Honest Cache Ledger · Smart Routing · Local-First Security

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up Cache Ledger, Quota Routing and Security" width="100%" />
</div>

### Layered Glass Drawer: Quotas · Cache · Task & Project Archiving

<div align="center">
<img src="docs/assets/workbench-layer2.png" alt="Team Up Layered Glass Drawer and Project Archiving" width="96%" />
</div>

*Soft-receded workspace backdrop · 5-tab frosted drawer · one-click project folder archive & restore · LAN/Tailscale mobile PWA (ETag 304 instant reload) & human-readable Feishu task cards*

---

## Agent-First CLI: One-Call Parallelism for Any Coding Agent

Starting `teamupd` atomically publishes a zero-dependency JSON CLI (`teamup`), turning Team Up into a parallel execution engine for Claude Code, Codex, Antigravity, OpenCode, Cursor, or any custom agent:

```bash
# Inspect daemon health, per-host reliability, effort levels, and quotas
teamup status

# Register a Git repository as a project (use returned project.project_id)
teamup projects create --name my-app --workspace /path/to/your-git-repo

# Dispatch parallel cards and wait for terminal completion in one call
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# Inspect redacted diff and merge (non-turbo modes)
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

<details>
<summary>Published CLI locations (without mutating system PATH)</summary>

- **Windows**: `%LOCALAPPDATA%\TeamUp\teamup.cmd`
- **macOS**: `~/Library/Application Support/TeamUp/teamup`
- **Linux**: `${XDG_STATE_HOME:-~/.local/state}/teamup/teamup`

</details>

---

## 5-Minute Quick Start

> Requires only **Python 3.11+** (standard library only, zero `pip install`) + **Git 2.30+** + at least 1 signed-in host (CLI / Kimi Work / Gemini Web).

```bash
git clone https://github.com/tiboman310/team-up.git && cd team-up

# Windows (PowerShell)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_teamupd.ps1 -OpenBrowser

# macOS / Linux
chmod +x ./scripts/start_teamupd.sh ./scripts/stop_teamupd.sh
./scripts/start_teamupd.sh --open-browser
```

Open `http://127.0.0.1:8766` in your browser. Plug in any custom headless CLI via `~/.teamup/hosts.json` or override paths with `TEAMUP_HOST_<ROLE>_EXE`:

<details>
<summary>Expand <code>~/.teamup/hosts.json</code> custom adapter example & runtime toggles</summary>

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

- **Executable override**: `TEAMUP_HOST_<ROLE>_EXE` takes precedence over `hosts.json`.
- **Chord sound alerts**: enabled by default; set `TEAMUP_SOUND_NOTIFY=0` to mute.
- **Quota bridge**: auto-reads local `cc-switch` databases read-only when installed, degrading silently otherwise.

</details>

---

## Documentation

| Document | Description |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | Built-in CLI adapters, desktop collaborator, and declarative custom adapter matrix |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini Web remote MCP gateway setup (Tailscale Funnel + OAuth 2.0 PKCE) |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | Mobile LAN QR / Tailscale PWA & Feishu long-connection bot guide |
| [docs/START-STOP.md](docs/START-STOP.md) | Windows / macOS / Linux start, stop, hot-reload, and troubleshooting guide |
| [docs/DESIGN.md](docs/DESIGN.md) | Single-process engine, SQLite state machine, DAG concurrency, and review committee |
| [docs/SECURITY.md](docs/SECURITY.md) | Local-first security boundary, cross-frame redaction, and threat model |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Release history and single-source-of-truth roadmap (baseline `v0.8.5`) |

## Testing & License

```bash
# macOS / Linux
PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py"

# Windows (PowerShell)
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests -p "test_*.py"
```

Licensed under [MITNC-1.0](LICENSE) (`LicenseRef-MITNC-1.0`) · Third-party notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
