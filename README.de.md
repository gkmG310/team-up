<div align="center">

# Team Up

**Orchestriere deine lokalen offiziellen KI-CLIs, Desktop-Clients und Web-Agenten mit isolierten parallelen Git-Worktrees, deterministischen Verifikations-Gates und modellübergreifendem Adversarial-Review**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.de.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · [日本語](README.ja.md) · [한국어](README.ko.md) · [Español](README.es.md) · **Deutsch**

<br />

<img src="docs/assets/teamup-demo.gif" alt="23-Sekunden-Live-Demo der parallelen Multi-Agenten-Ausführung in Team Up" width="96%" />

*23-s-Live-Demo · 10-Agenten-Matrix (8 integrierte CLIs + Custom · Kimi Work · Gemini Web) · Native 6-Sprachen-Workbench auf Tauri v2*

</div>

> **Compliance-Hinweis**: Ruft lokal installierte offizielle CLIs und offizielles Remote-MCP direkt auf — keine OAuth-Token-Extraktion, kein Binary-Patching, kein Proxy-Relay und kein Browser-Scraping. Die optionale lokale Kontingentabfrage (`cc-switch`) ist opt-in und rein lesend, sofern vorhanden (`TEAMUP_QUOTA_PROVIDER=none` schaltet sie vollständig ab).

---

## Einheitliche 10-Agenten-Matrix: 8 integrierte CLIs + Custom · Kimi Work · Gemini Web

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 10-Agenten-Ökosystem" width="100%" />
</div>

Jede Aufgabenkarte läuft in einem eigenen isolierten Git-Worktree mit `exclusive_paths`-Schreibbereichsschutz, deterministischen Prüfkommandos und modellübergreifendem Nur-Lese-Adversarial-Review:

- **8 integrierte CLIs + Custom**: Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code sowie beliebige Headless-CLIs über `~/.teamup/hosts.json`.
- **Kimi Work Desktop**: Natives Stdio-MCP-Watchdog-Plugin mit tokenfreiem Leerlauf und explizitem Rollen-Routing.
- **Gemini Web** (optional fortgeschritten): Lokales Streamable-HTTP- + OAuth-2.0-PKCE-Remote-MCP-Gateway mit 9 Sandbox-Werkzeugen.

---

## Autonomer 5-Stufen-Prozess & Workbench-Galerie

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Autonomer 5-Stufen-Prozess von Team Up" width="100%" />
</div>

### Paralleles Multi-Agenten-Kanban

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Paralleles Multi-Agenten-Kanban von Team Up" width="96%" />
</div>

*Isolierte Git-Worktrees pro Karte · Filter `All / Desktop / CLI` · Phasenleiste `Decide — Execute — Review — Accept` & Echtzeit-Cache-Ring*

### Code-Diff & Modellübergreifendes Adversarial-Review

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Code-Diff und unabhängiges Adversarial-Review von Team Up" width="96%" />
</div>

*Paralleles Nur-Lese-Review (`Codex` Korrektheit/Race-Conditions + `Antigravity` Sicherheit/Regressionen) · Stoppt den Merge bei Blockern automatisch (fail-closed)*

### Glas-Drawer in Ebenen (Kontingente · Cache · Archiv · Mobil & Feishu)

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Team Up Glas-Drawer und Projektarchivierung" width="96%" />
</div>

*5-Tab-Drawer · Sofortige Umschaltung zwischen 6 Sprachen · Ein-Klick-Archivierung & Wiederherstellung · LAN/Tailscale-Mobil-PWA (ETag 304) & Feishu-Karten*

<details>
<summary>Workbench-Startbildschirm einblenden</summary>
<div align="center">
<img src="docs/assets/en/workbench-home.png" alt="Team Up Workbench Startseite" width="96%" />
</div>
</details>

---

## Ehrliches Cache-Ledger · Intelligentes Routing · Local-First-Sicherheit

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up Cache-Ledger, Kontingent-Routing und Sicherheit" width="100%" />
</div>

### Cache-Bilanzierung (Cache Accounting)

Der Cache-Ring zeigt die **Prompt-Input-Cache-Trefferquote über gemessene CLI-Aufrufe** — **nicht** eine prozentuale Gesamtkostenersparnis.

- **Formel** (`src/teamupd/telemetry.py`): `known_cache_read / known_total_in` über gemessene Einzelaufrufe (`granularity == "call"`, `precision != "unknown"`, `input_tokens > 0`). Alle `unknown`-Aufrufe und `session_summary`-Zeilen werden strikt aus dem Nenner ausgeschlossen.
- **Live-Telemetrie-Snapshot** (`2026-12-17` – `2026-12-24`, `3,714` Aufrufe):
  - **Gemessene Prompt-Input-Cache-Trefferquote**: **`96.94%`** (`125,248,013 / 129,205,079` Tokens)
  - **Aufruf-Abdeckung**: **`676 / 3,714`** gemessene Aufrufe (**`18.2%`**); **`3,038`** `unknown`-Aufrufe (**`81.8%`**) ausgeschlossen (zuzüglich `33` `zcode`-`session_summary`-Zeilen und `82` nicht gemeldeter Dispatches).
  - **Verteilung der gemessenen Stichprobe**: `dsh` (`deepseek-v4.1-flash`) stellt **`98.4%`** der erfassten Aufrufe (`665/676`, `74.2%` der gemessenen Input-Tokens, `97.10%` Trefferquote); `codex` (`gpt-6.2-sol` / `gpt-6.3-astra`) stellt **`1.6%`** (`11/676`, `25.8%` der gemessenen Input-Tokens, `96.48%` Trefferquote).
  - **Ausgeschlossene ungemessene Hosts**: `opencode` (`2,586` Aufrufe, überwiegend `ambiguous_cache_accounting`), `kimicode` (`204`), `geminiweb` (`164`, keine MCP-Nutzungsdaten), `zcode` (`45` Aufrufe + `33` Zusammenfassungen), `antigravity` (`3`).
- **Kostentransparenz**: Da ungemessene und Abo-Hosts keine Abrechnungstelemetrie liefern (`costComplete: false`), bleiben Stückkosten pro Lieferung bewusst `null` statt geschätzt.

---

## Agent-First-CLI

Beim Start von `teamupd` wird automatisch die abhängigkeitsfreie JSON-CLI (`teamup`) bereitgestellt — nutzbar aus Codex, Antigravity, OpenCode, Gemini CLI, Cursor oder jedem eigenen Agenten:

```bash
# Daemon-Status, Host-Zuverlässigkeit, Denkintensität und Kontingente prüfen
teamup status

# Git-Repository als Projekt registrieren (zurückgegebene project.project_id verwenden)
teamup projects create --name my-app --workspace /path/to/your-git-repo

# Parallele Karten verteilen und in einem Schritt bis zum Abschluss warten
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# Maskierten Diff prüfen und mergen (Nicht-Turbo-Modi)
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

---

## Schnellstart & Abgestufte Voraussetzungen

### Abgestufte Voraussetzungen

1. **Desktop-Workbench (sofort startklar)**: Lade den nativen Tauri-v2-Installer unter [GitHub Releases](https://github.com/tiboman310/team-up/releases/latest) herunter (nutzt vorhandenes System-Python 3.11+ automatisch oder die integrierte Standalone-Engine). Der CLI-/Quellcode-Modus benötigt **Python 3.11+** (reine Standardbibliothek, keine externen `pip install`-Pakete) + **Git 2.30+**.
2. **Coding-CLIs**: Installiere und melde dich lokal bei mindestens einer offiziellen CLI an (Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code oder eine eigene CLI in `~/.teamup/hosts.json`).
3. **Gemini Web Remote MCP (optional fortgeschritten)**: Erfordert das Docker-Verifikationsimage + einen HTTPS-Tunnel (z. B. Tailscale Funnel) + OAuth-2.0-PKCE-Einrichtung (`teamup remote-mcp setup --lang en`).

### Installation & Start

```bash
# Option A: Einzeiler-Installation & Start
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.ps1 | iex

# Option B: Direkt über uvx starten (ohne manuelles Klonen)
uvx --from git+https://github.com/tiboman310/team-up.git teamup start --open-browser

# Option C: Aus dem Quellcode starten
git clone https://github.com/tiboman310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# Optionaler Einrichtungsassistent für Gemini Web (prüft Tailscale Funnel, Auth & Docker-Image)
teamup remote-mcp setup --lang en
```

Öffne `http://127.0.0.1:8766` im Browser.

### Unsignierte Binärdateien & Prüfsummenverifikation

Desktop-Installer vor Version 1.0 sind derzeit nicht code-signiert:

- **macOS**: Das aktuelle `.dmg`- / `.app.tar.gz`-Paket ist ein CI-Build für Apple Silicon (`aarch64`) und **noch nicht manuell auf einem physischen Mac verifiziert**. Bei Gatekeeper-Blockade hilft `xattr -cr "/Applications/Team Up.app"`.
- **Windows**: Bei einer SmartScreen-Warnung für `.exe` oder `.msi` auf **Weitere Informationen → Trotzdem ausführen** klicken.
- **Prüfsummen**: Vergleiche Downloads mit `SHA256SUMS.txt` unter [Releases](https://github.com/tiboman310/team-up/releases/latest) (`sha256sum -c SHA256SUMS.txt` oder PowerShell `Get-FileHash`).
- **Quellcode-Alternative**: Du kannst jederzeit direkt aus dem Quellcode per `uvx`, Installationsskript oder `git clone` starten.

---

## Dokumentation

| Dokument | Beschreibung |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | Matrix der integrierten CLI-Adapter, Desktop-Clients und benutzerdefinierten Erweiterungen |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Einrichtung des Remote-MCP-Gateways für Gemini Web (Tailscale Funnel + OAuth 2.0 PKCE) |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Worker-Integrationsprotokoll v1.0 für Web- und Desktop-Clients |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | Anleitung für LAN-QR / Tailscale-PWA und Feishu-Bot |
| [docs/START-STOP.md](docs/START-STOP.md) | Start, Stopp, Hot-Reload und Fehlerbehebung für Windows / macOS / Linux |
| [docs/DESIGN.md](docs/DESIGN.md) | Einzelprozess-Engine, SQLite-Zustandsautomat, DAG-Parallelität & Review-Komitee |
| [docs/SECURITY.md](docs/SECURITY.md) | Local-First-Sicherheitsgrenzen, frameübergreifende Maskierung & Bedrohungsmodell |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Versionshistorie und zentrale Roadmap (aktueller Stand `v0.9.2`) |

## Lizenz

Source-available unter [MITNC-1.0](LICENSE) (`LicenseRef-MITNC-1.0`) · Hinweise zu Drittanbietern in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
