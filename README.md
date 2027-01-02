<div align="center">

# Team Up

**Put all your local AI coding tools on one team: separate branches, auto-tests, cross-checks before merge.**

[![Version](https://img.shields.io/badge/version-v0.9.4-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.zh-CN.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Win%20%26%20macOS%20App%20%7C%20Linux%20CLI-0ea5e9?style=flat-square)](https://github.com/gkmG310/team-up/releases/latest)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

**English** · [简体中文](README.zh-CN.md) · [日本語](README.ja.md) · [한국어](README.ko.md) · [Español](README.es.md) · [Deutsch](README.de.md)

<br />

<img src="docs/assets/teamup-demo.gif" alt="Team Up 28-second live multi-agent demo" width="96%" />

*28s live run · 10 tools (8 built-in CLIs + custom · Kimi Work · Gemini Web) · 6-language desktop app*

</div>

> **How it connects**: Calls locally installed official CLIs & official Remote MCP directly — no OAuth token extraction, no binary patching, no proxy relay, no browser scraping.
> Optional local quota reading (`cc-switch`) is read-only when installed and off otherwise (`TEAMUP_QUOTA_PROVIDER=none` forces it off).

---

## Who Can Join (10 Tools)

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 10-Tool Ecosystem" width="100%" />
</div>

- **8 built-in CLIs + custom**: Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code — plus any CLI tool you add in `~/.teamup/hosts.json`.
- **Kimi Work desktop**: Wakes only when assigned; burns zero quota while idle.
- **Gemini Web (optional)**: Secure web connection locked to your project folder.

---

## How It Works

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Team Up 5-Step Workflow" width="100%" />
</div>

- **Separate files per agent**: Each card runs in its own Git worktree and edits only its assigned files.
- **Auto-run tests**: Changes must pass real tests before handoff.
- **Cross-check before merge**: A second AI reviews first; blockers stop the merge automatically.

### Parallel Board

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Team Up Parallel Board" width="96%" />
</div>

*Multiple cards running side by side · Filter by All / Desktop / CLI · Live stage bar and cache ring*

### Diff & Cross-Check

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Team Up Code Diff and Cross-Check" width="96%" />
</div>

*Codex checks logic and races; Antigravity checks security and regressions; blockers pause the merge*

### Quotas & Settings

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Team Up Quotas, Cache, and Project Archives" width="96%" />
</div>

*Quotas, cache details, and project archives in one drawer · 6 languages · Check progress from your phone*

<details>
<summary>Show workbench home screenshot</summary>
<div align="center">
<img src="docs/assets/en/workbench-home.png" alt="Team Up Workbench Home" width="96%" />
</div>
</details>

---

## Honest Cache Numbers

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up Cache Numbers, Routing, and Local Security" width="100%" />
</div>

- **Prompt input cache only — not total bill savings**: `96.94%` measures repeated prompt input hits across CLI calls that report cache numbers (`known_cache_read / known_total_in` = `125,248,013 / 129,205,079` tokens).
- **Only measured calls count** (`2026-12-17` – `2026-12-24`, `3,714` calls total): **`676` measured calls (`18.2%`)** are counted; **`3,038` unknown calls (`81.8%`)** are excluded rather than guessed (`33` session summaries and `82` unreported runs are also excluded).
- **Where those 676 calls come from**: `98.4%` DSH (`deepseek-v4.1-flash`, `97.10%`) and `1.6%` Codex (`gpt-6.2-sol` / `gpt-6.3-astra`, `96.48%`). The `3,038` excluded calls cover unmetered hosts (OpenCode, Kimi Code, Gemini Web, Z-Code, Antigravity) plus `36` unknown calls on DSH/Codex.
- **No guessed cost**: Flat-rate and unbilled tools don't return pricing (`costComplete: false`), so per-task cost stays blank (`null`).

---

## Use From Any CLI

Starting `teamupd` publishes a `teamup` CLI so Codex, Antigravity, OpenCode, Gemini CLI, Cursor, or any custom agent can dispatch parallel work:

```bash
# Check tool health and quotas
teamup status

# Add a local Git repo (use the returned project.project_id)
teamup projects create --name my-app --workspace /path/to/your-git-repo

# Send cards in parallel and wait until finished
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# Review diff and merge (non-turbo modes)
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

<details>
<summary>Where the CLI is installed (does not touch system PATH)</summary>

- **Windows**: `%LOCALAPPDATA%\TeamUp\teamup.cmd`
- **macOS**: `~/Library/Application Support/TeamUp/teamup`
- **Linux**: `${XDG_STATE_HOME:-~/.local/state}/teamup/teamup`

</details>

---

## Get Started

### What You Need

1. **Desktop app (Windows / macOS)**: Download the native installer from [GitHub Releases](https://github.com/gkmG310/team-up/releases/latest) — ready out of the box. (Running from CLI/source on Windows, macOS, or Linux needs **Python 3.11+** and **Git 2.30+**, zero `pip install`.)
2. **Coding CLIs**: Install and sign in to at least one official CLI on your machine (or add your own in `~/.teamup/hosts.json`).
3. **Gemini Web (optional)**: Only needs an HTTPS tunnel (such as Tailscale Funnel) — **Docker is optional** (`teamup remote-mcp setup --lang en`). When Docker is installed and ready, `geminiweb` code checks automatically run inside an offline Docker container; without Docker, Team Up automatically falls back to running only the card's pre-approved `verifyCommands` directly on your machine inside the card's Git worktree. Want Docker-only isolation? Set `TEAMUP_REMOTE_VERIFY_MODE=docker` (or `host` to skip Docker checks; default is `auto`).

### Install & Run (CLI / Source)

```bash
# Option A: One-line install & start
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.ps1 | iex

# Option B: Run directly via uvx (no git clone)
uvx --from git+https://github.com/gkmG310/team-up.git teamup start --open-browser

# Option C: Run from source
git clone https://github.com/gkmG310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# Optional: Gemini Web setup wizard
teamup remote-mcp setup --lang en
```

Then open `http://127.0.0.1:8766`.

### Installer Notes

Pre-1.0 desktop installers are currently unsigned:

- **macOS**: The Apple Silicon (`aarch64`) `.dmg` is verified on a real Mac, but not yet notarized. If Gatekeeper blocks first launch, run `xattr -cr "/Applications/Team Up.app"`.
- **Windows**: If SmartScreen warns, click **More info → Run anyway**.
- **Linux**: Use `uvx`, `pip`, or the install script above (CLI + Web UI; prebuilt Linux desktop packages are not included in v0.9.4).
- **Verify downloads**: Check file hashes against `SHA256SUMS.txt` on the [Releases](https://github.com/gkmG310/team-up/releases/latest) page (`sha256sum -c SHA256SUMS.txt` or PowerShell `Get-FileHash`).
- **Prefer source?**: Run directly with `uvx`, the install script, or `git clone` above.

<details>
<summary>Show <code>~/.teamup/hosts.json</code> custom tool example & switches</summary>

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

- **Override path**: `TEAMUP_HOST_<ROLE>_EXE` overrides `hosts.json`.
- **Mute sounds**: Set `TEAMUP_SOUND_NOTIFY=0`.
- **Disable quota polling**: Set `TEAMUP_QUOTA_PROVIDER=none`.
- **Gemini Web verification mode**: `TEAMUP_REMOTE_VERIFY_MODE=auto` (default: offline Docker if ready, otherwise host fallback), `docker` (strict Docker-only), or `host` (skip Docker check).

</details>

---

## Docs

| Doc | About |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | Supported tools and custom CLI setup |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Connect Gemini Web |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Web & desktop worker protocol v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | Phone view & Feishu bot |
| [docs/START-STOP.md](docs/START-STOP.md) | Start, stop, and troubleshooting |
| [docs/DESIGN.md](docs/DESIGN.md) | How the engine and reviews work |
| [docs/SECURITY.md](docs/SECURITY.md) | Local safety boundaries & redaction |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Release history & roadmap (baseline `v0.9.4`) |

## License

Source-available under [MITNC-1.0](LICENSE) (`LicenseRef-MITNC-1.0`) · Third-party notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
