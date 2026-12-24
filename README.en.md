<div align="center">

# Team Up

**Orchestrate local official AI CLIs, desktop, and web agents with isolated parallel Git worktrees, deterministic verification gates, and cross-model adversarial review**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.en.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[简体中文](README.md) · **English** · [日本語](README.ja.md) · [한국어](README.ko.md) · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/teamup-demo.gif" alt="Team Up 23-second live multi-agent execution demo" width="96%" />

*23s live multi-agent run · 10-Agent Matrix (8 Built-in CLIs + Custom · Kimi Work · Gemini Web) · 6-language native Tauri v2 desktop workbench*

</div>

> **Compliance**: Calls locally installed official CLIs & official Remote MCP directly — no OAuth token extraction, no binary patching, no proxy relay, no browser scraping. Optional local quota polling (`cc-switch`) is opt-in read-only when present and defaults to no-op otherwise (`TEAMUP_QUOTA_PROVIDER=none` forces off).

---

## 10-Agent Unified Matrix: 8 Built-in CLIs + Custom · Kimi Work · Gemini Web

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 10-Agent Unified Ecosystem" width="100%" />
</div>

Every card runs in its own isolated Git worktree with `exclusive_paths` write-scope enforcement, deterministic verification commands, and read-only cross-model adversarial review:

- **8 Built-in CLIs + Custom**: Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code, plus any custom headless CLI via `~/.teamup/hosts.json`.
- **Kimi Work Desktop**: Native Stdio MCP watchdog plugin with zero-token idle wait and explicit role routing.
- **Gemini Web** (optional advanced): Local Streamable HTTP + OAuth 2.0 PKCE Remote MCP gateway with 9 sandboxed workspace tools.

---

## Autonomous 5-Stage Process Loop & Workbench Gallery

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Team Up 5-Stage Autonomous Process Loop" width="100%" />
</div>

### Live Multi-Agent Kanban

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Team Up Multi-Agent Parallel Kanban" width="96%" />
</div>

*Isolated Git worktrees per card · `All / Desktop / CLI` filter · `Decide — Execute — Review — Accept` stage bar & real-time cache hit ring*

### Code Diff & Cross-Model Adversarial Review

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Team Up Code Diff & Independent Adversarial Review" width="96%" />
</div>

*Parallel read-only review (`Codex` correctness/races + `Antigravity` security/regressions) · fails closed automatically on blockers*

### Layered Glass Drawer (Quotas · Cache · Project Archiving · Mobile & Feishu)

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Team Up Layered Glass Drawer and Project Archiving" width="96%" />
</div>

*5-tab frosted drawer · built-in 6-language switcher (`zh-CN / en / ja / ko / es / de`) · one-click project archive & restore · LAN/Tailscale mobile PWA (ETag 304) & Feishu task cards*

<details>
<summary>Expand workbench home screenshot</summary>
<div align="center">
<img src="docs/assets/en/workbench-home.png" alt="Team Up Workbench Home" width="96%" />
</div>
</details>

---

## Honest Cache Ledger · Smart Routing · Local-First Security

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up Cache Ledger, Quota Routing and Security" width="100%" />
</div>

### Cache Accounting

The cache ring reports **prompt input cache hit rate across metered CLI calls** — **not** total bill savings.

- **Formula** (`src/teamupd/telemetry.py`): `known_cache_read / known_total_in` over metered per-call rows (`granularity == "call"`, `precision != "unknown"`, `input_tokens > 0`). All `unknown` calls and `session_summary` rows are strictly excluded from the denominator.
- **Live telemetry snapshot** (`2026-12-17` – `2026-12-24`, `3,714` call rows):
  - **Metered prompt input cache hit rate**: **`96.94%`** (`125,248,013 / 129,205,079` tokens)
  - **Call coverage**: **`676 / 3,714`** metered calls (**`18.2%`**); **`3,038`** `unknown` calls (**`81.8%`**) excluded from the denominator (`33` `zcode` `session_summary` rows and `82` unreported dispatches also excluded).
  - **Metered sample distribution**: `dsh` (`deepseek-v4.1-flash`) accounts for **`98.4%`** of covered calls (`665/676`, `74.2%` of metered input tokens, `97.10%` hit rate); `codex` (`gpt-6.2-sol` / `gpt-6.3-astra`) accounts for **`1.6%`** (`11/676`, `25.8%` of metered input tokens, `96.48%` hit rate).
  - **Excluded unmetered hosts**: `opencode` (`2,586` calls, mostly `ambiguous_cache_accounting`), `kimicode` (`204`), `geminiweb` (`164`, usage not reported via MCP), `zcode` (`45` call + `33` summary rows), `antigravity` (`3`).
- **Cost visibility**: Because unmetered and subscription hosts omit billing telemetry (`costComplete: false`), per-delivery unit cost is intentionally withheld (`null`) rather than estimated.

---

## Agent-First CLI

Starting `teamupd` atomically publishes a zero-dependency JSON CLI (`teamup`), letting Codex, Antigravity, OpenCode, Gemini CLI, Cursor, or any custom agent dispatch parallel work:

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

## Quick Start & Prerequisites

### Tiered Prerequisites

1. **Desktop Workbench (Out of the Box)**: Download the native Tauri v2 installer from [GitHub Releases](https://github.com/tiboman310/team-up/releases/latest) (reuses system Python 3.11+ automatically or falls back to the bundled standalone engine). Source/CLI mode requires **Python 3.11+** (pure stdlib, zero `pip install` runtime deps) + **Git 2.30+**.
2. **Coding CLIs**: Install and sign in to at least one locally installed official CLI (Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code, or a custom CLI via `~/.teamup/hosts.json`).
3. **Gemini Web Remote MCP (Optional Advanced)**: Requires the Docker verification image + an HTTPS tunnel (e.g. Tailscale Funnel) + OAuth 2.0 PKCE setup (`teamup remote-mcp setup --lang en`).

### Install & Run

```bash
# Option A: One-line install & start
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.ps1 | iex

# Option B: Run directly via uvx (zero manual clone)
uvx --from git+https://github.com/tiboman310/team-up.git teamup start --open-browser

# Option C: Run from source
git clone https://github.com/tiboman310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# Gemini Web optional advanced setup wizard (probes Tailscale Funnel, auth & Docker verify image)
teamup remote-mcp setup --lang en
```

Open `http://127.0.0.1:8766` in your browser.

### Unsigned Binaries & Checksum Verification

Pre-1.0 desktop binaries are currently unsigned:

- **macOS**: The `.dmg` / `.app.tar.gz` artifact is currently Apple Silicon (`aarch64`) CI-built and **not yet manually verified on a physical Mac**. If Gatekeeper blocks launch, run `xattr -cr "/Applications/Team Up.app"`.
- **Windows**: If SmartScreen prompts on the `.exe` or `.msi`, choose **More info → Run anyway**.
- **Checksums**: Verify downloads against `SHA256SUMS.txt` on the [Releases](https://github.com/tiboman310/team-up/releases/latest) page (`sha256sum -c SHA256SUMS.txt` or PowerShell `Get-FileHash`).
- **Source fallback**: Prefer running from source anytime via `uvx`, the install script, or `git clone`.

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
- **Optional quota bridge**: opt-in read-only when local `cc-switch` exists; degrades silently otherwise (`TEAMUP_QUOTA_PROVIDER=none` forces off).

</details>

---

## Documentation

| Document | Description |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | Built-in CLI adapters, desktop collaborator, and declarative custom adapter matrix |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini Web remote MCP gateway setup (Tailscale Funnel + OAuth 2.0 PKCE) |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Web / Desktop Worker Integration Protocol v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | Mobile LAN QR / Tailscale PWA & Feishu long-connection bot guide |
| [docs/START-STOP.md](docs/START-STOP.md) | Windows / macOS / Linux start, stop, hot-reload, and troubleshooting guide |
| [docs/DESIGN.md](docs/DESIGN.md) | Single-process engine, SQLite state machine, DAG concurrency, and review committee |
| [docs/SECURITY.md](docs/SECURITY.md) | Local-first security boundary, cross-frame redaction, and threat model |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Release history and single-source-of-truth roadmap (baseline `v0.9.2`) |

## License

Source-available under [MITNC-1.0](LICENSE) (`LicenseRef-MITNC-1.0`) · Third-party notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
