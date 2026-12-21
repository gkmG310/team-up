<div align="center">

# Team Up

**Turn all your local AI CLIs and desktop collaborators into one parallel, verifiable, and observable engineering team**

[![Version](https://img.shields.io/badge/version-v0.8.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![License](https://img.shields.io/badge/License-MIT-10b981?style=flat-square)](LICENSE)

[简体中文](README.md) · **English**

<br />

<img src="docs/assets/workbench-home.png" alt="Team Up Default Workbench Home" width="96%" />

*Default workbench home: unified natural-language composer · left project, quota, and cache telemetry sidebar · 4-view stage (Deliverables / Kanban / Gantt / Diff)*

</div>

---

## Why Team Up?

Most developers already run multiple AI coding tools locally—each with its own strengths, rate-limit pool, and context window—yet still end up juggling terminals, copy-pasting diffs, and reconciling conflicts by hand.

**Team Up** is a **zero-dependency, local-first** multi-agent orchestration daemon (`teamupd`). No extra API relay, no cloud lock-in: it orchestrates the AI CLIs and desktop collaborators already logged in on your machine across isolated Git worktrees, runs native test gates and independent read-only adversarial reviews, and merges verified work cleanly back to your repository.

### Three Core Pillars

<table>
<tr>
<td width="33%" valign="top">

### 1. Beyond CLIs: Desktop + CLI Unified
- **8 built-in AI CLI adapters**: Codex, Antigravity, Claude Code, Gemini CLI, OpenCode, Kimi Code, Z-Code, and DSH
- **Desktop collaborator integration**: Bridges desktop agents (such as Kimi Work) into the same project, unified `All / Desktop / CLI` Kanban board, and acceptance flow
- **Declarative extensibility**: Register any headless CLI in `~/.teamup/hosts.json` with zero source-code changes

</td>
<td width="33%" valign="top">

### 2. Dual Form Factor: Workbench + Agent-First CLI
- **For humans**: A zero-install local web workbench with streaming lead discussions, side-by-side bake-offs, resizable panes, and native OS sound alerts
- **For any Coding Agent**: Starting `teamupd` atomically publishes a zero-dependency JSON CLI (`teamup`). Any agent—Claude Code, Codex, Antigravity, OpenCode, Cursor, or custom—can dispatch parallel DAG cards, wait on native gates, inspect redacted diffs, and merge cleanly

</td>
<td width="33%" valign="top">

### 3. Full Observability: Quotas, Cache, Telemetry & Kanban
- **Quota & reliability routing**: Optional read-only `cc-switch` integration tracks 5h / weekly / monthly quota windows and 7-day Bayesian pass rates, auto-tripping circuit breakers on 429 or auth errors
- **Honest per-call cache ledger**: Computes cache hit rate strictly as `known_cache_read / known_total_input` without inflating denominators on missing telemetry
- **Breakpoint insights & 4-view board**: Surfaces timeouts, rate limits, and crash hotspots alongside live Deliverables, Kanban, Gantt, and Diff views

</td>
</tr>
</table>

---

## Visual Preview: Parallel Execution & Independent Review

### Multi-Agent Parallel Kanban (CLI + Desktop Unified)

<div align="center">
<img src="docs/assets/workbench-kanban.png" alt="Team Up Multi-Agent Parallel Kanban View" width="96%" />
</div>

- **Instant situational awareness**: Live 3-column layout linking worker handbacks, file diffs, native verification badges, `All / Desktop / CLI` filters, the `Approve — Execute — Review — Accept` stage bar, and the real-time cache hit ring.

### Code Diff & Multi-Lens Adversarial Review

<div align="center">
<img src="docs/assets/workbench-diff.png" alt="Team Up Code Diff & Independent Adversarial Review" width="96%" />
</div>

- **Committee gate + unattended OS sound alerts (`v0.6.4`)**: Parallel read-only review (`Codex` correctness + `Antigravity` security) plus non-blocking daemon-level system chimes whenever a run is ready to merge (`ready`) or needs human intervention (`attention`)—even with the browser closed or minimized.

---

## Architecture & Quality Loop

```mermaid
flowchart LR
    U["Developer / Any Coding Agent"] -->|"Workbench SSE or JSON CLI"| D["teamupd Single-Process Daemon<br/>(SQLite State Machine · 127.0.0.1)"]
    D --> L["Lead Discussion & Routing<br/>Auto Complexity Tiers L0 / L1 / L2"]
    L --> W["Isolated Git Worktree Parallel DAG<br/>(4 per role · 12 global · Write-Scope Gate)"]
    W --> CLI["CLI Worker Pool<br/>Codex / AGY / Claude / Gemini<br/>OpenCode / Kimi / Z-Code / DSH / Custom"]
    W --> DESK["Desktop Collaborator<br/>Kimi Work"]
    CLI --> V["Native Verification + 3-Stage Repair Funnel<br/>pytest / tsc · Read-Only Advisor · Salvage Verify"]
    V --> R["Read-Only Adversarial Review Committee<br/>(reviewCommittee)"]
    R -->|"Pass / Human Sign-off"| M["Atomic Merge + Native OS Sound Alert"]
```

### Engineering Capabilities (`v0.8.0`)

| Area | Capabilities |
| :--- | :--- |
| **Parallel DAG & Write-Scope Isolation** | Dedicated Git worktree per card; **up to 4 concurrent tasks per role / 12 globally**; strict `exclusive_paths` write-scope enforcement and read-only dependency mounts |
| **Activity-Aware Soft Timeout (Option A)** | Applies uniformly to both code cards and read-only adversarial review cards; actively progressing runs automatically extend up to `+15 min` (hard cap `≤45 min`, `90s` idle cut during grace) |
| **Native Gates & 3-Stage Repair Funnel** | Runs native `pytest` / `tsc` / custom verify commands on handback; escalates failed warm-session self-repairs to an isolated read-only strong advisor; salvages or warm-hands-off completed worktree edits on transient non-zero exits |
| **Adversarial Review Committee** | Parallel multi-lens read-only review (correctness/races + security/regressions); auto-gates large or multi-card merges in Turbo mode and fails closed on blockers |
| **Multi-Artifact Acceptance** | Native support beyond `code` for `consult`, `research`, `file`, and `controlled_op` deliverables with per-card optimistic readback locking |
| **Local-First Security Boundary** | Zero OS service installation, zero UAC prompts, `127.0.0.1` loopback binding, HMAC CLI session proofs, clean-cwd isolation for read-only tasks (prevents `.env` / API-key leakage), secret-redacted diffs, and no-follow symlink cleanup |

---

## Agent-First CLI: Plug Team Up into Any Coding Agent

Team Up ships both a browser workbench and an atomically published local JSON CLI (`teamup` / `teamup.cmd`), allowing any coding agent to delegate parallel multi-agent execution as a single tool call:

```bash
# Inspect daemon health, per-host reliability, and quota status
teamup status

# Register an existing Git repository as a project
teamup projects create --name my-app --workspace /path/to/your-git-repo

# Dispatch parallel cards (auto-routed to healthy roles)
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode auto

# Wait until all cards pass native gates, inspect redacted diff, and merge
teamup wait --task TASK-XXXXXXXX --until collect_ready --timeout 1800
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

> **Published CLI entry points** (created atomically on startup without mutating `PATH`):
> - **Windows**: `%LOCALAPPDATA%\TeamUp\teamup.cmd`
> - **macOS**: `~/Library/Application Support/TeamUp/teamup`
> - **Linux**: `${XDG_STATE_HOME:-~/.local/state}/teamup/teamup`

---

## 5-Minute Quick Start

### Prerequisites

- **Python `3.11+`** (standard library only — zero `pip install`)
- **Git `2.30+`**
- At least 1 local AI CLI installed and signed in (see [HOST-MATRIX.md](HOST-MATRIX.md))

### 1. Clone & Start the Daemon

```bash
git clone https://github.com/tiboman310/team-up.git
cd team-up
```

**Windows (PowerShell):**

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_teamupd.ps1 -OpenBrowser
```

**macOS / Linux (Bash):**

```bash
chmod +x ./scripts/start_teamupd.sh ./scripts/stop_teamupd.sh
./scripts/start_teamupd.sh --open-browser
```

Open `http://127.0.0.1:8766` in your browser. See [docs/START-STOP.md](docs/START-STOP.md) for custom data directories, startup registration, and stop commands.

### 2. Custom CLI Adapters (Optional)

Override built-in paths, toggle hosts, or plug in any custom headless CLI via `~/.teamup/hosts.json` (or `TEAMUP_HOSTS_CONFIG`):

<details>
<summary>Expand <code>~/.teamup/hosts.json</code> example</summary>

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

- **Environment overrides**: `TEAMUP_HOST_<ROLE>_EXE` overrides a single executable path (takes precedence over `hosts.json`).
- **System sound toggle**: Enabled by default in `teamupd`; set `TEAMUP_SOUND_NOTIFY=0` to mute.
- **Quota bridge**: Automatically reads local `cc-switch` databases in read-only mode when present, and degrades gracefully to a no-op provider otherwise.

</details>

---

## Documentation

| Document | Description |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | Built-in 8 CLI adapters, desktop collaborator, and declarative custom adapter matrix |
| [docs/START-STOP.md](docs/START-STOP.md) | Windows / macOS / Linux start, stop, auto-start, and troubleshooting guide |
| [docs/DESIGN.md](docs/DESIGN.md) | Single-process engine, SQLite state machine, DAG concurrency, review committee, and process-tree supervision |
| [docs/SECURITY.md](docs/SECURITY.md) | Local security boundary, redaction model, and threat analysis |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini Web remote MCP gateway setup guide (Tailscale Funnel + OAuth 2.0 PKCE) |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Release history and single-source-of-truth roadmap (baseline `v0.8.2`) |

---

## Running Tests Locally

```bash
# macOS / Linux
PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py"

# Windows (PowerShell)
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests -p "test_*.py"
```

## License

Licensed under the [MIT License](LICENSE). Third-party notices are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
