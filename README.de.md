<div align="center">

# Team Up

**Verwandle Web-Agenten, Desktop-Clients und all deine lokalen KI-CLIs in ein paralleles, überprüfbares und beobachtbares Engineering-Team**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.de.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![License](https://img.shields.io/badge/License-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · [日本語](README.ja.md) · [한국어](README.ko.md) · [Español](README.es.md) · **Deutsch**

<br />

<img src="docs/assets/en/workbench-home.png" alt="Team Up Apple Stack-Glass Workbench Startseite" width="96%" />

*Apple Stack-Glass Workbench · Integrierte 6-Sprachen-Oberfläche (`zh-CN / en / ja / ko / es / de`) · 100 % Rust Tauri-v2-Desktop · 11-Agenten-Matrix · Live-Cache-Trefferquote pro Aufruf*

</div>

---

## Einheitliche 11-Agenten-Matrix: Kimi Work + Gemini Web + 9 lokale CLIs

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 11-Agenten-Ökosystem" width="100%" />
</div>

> **Kein API-Relay, kein Cloud-Lock-in**: Nutze alle vorhandenen Abonnements direkt weiter — einschließlich **Gemini Web** (Remote-MCP-Gateway + OAuth 2.0 PKCE + 9 Sandbox-Tools) und **Kimi Work Desktop** (tokenfreier Stdio-MCP-Watchdog) innerhalb derselben isolierten Git-Worktree-Pipeline.

---

## Autonomer 5-Stufen-Prozess

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Autonomer 5-Stufen-Prozess von Team Up" width="100%" />
</div>

### Paralleles Multi-Agenten-Kanban (Gemini Web + Kimi Work + CLIs live)

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Paralleles Multi-Agenten-Kanban von Team Up" width="96%" />
</div>

*Isolierte Git-Worktrees pro Karte · Filter `All / Desktop / CLI` · Phasenleiste `Decide — Execute — Review — Accept` & Echtzeit-Cache-Ring*

### Code-Diff & Duales Adversarial-Review

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Code-Diff und unabhängiges Adversarial-Review von Team Up" width="96%" />
</div>

*Paralleles Nur-Lese-Review (`Codex` für Korrektheit/Race-Conditions + `Antigravity` für Sicherheit/Regressionen) · Bei Blockern stoppt der Merge automatisch (fail-closed)*

---

## Ehrliches Cache-Ledger · Intelligentes Routing · Local-First-Sicherheit

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Team Up Cache-Ledger, Kontingent-Routing und Sicherheit" width="100%" />
</div>

### Glas-Drawer in Ebenen: Kontingente · Cache · Aufgaben & Projektarchiv

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Team Up Glas-Drawer und Projektarchivierung" width="96%" />
</div>

*Weichgezeichneter Hintergrund · 5-Tab-Drawer · Sofortige Umschaltung zwischen 6 Sprachen (`简体中文 / English / 日本語 / 한국어 / Español / Deutsch`) · Ein-Klick-Archivierung & Wiederherstellung von Projekten · LAN/Tailscale-Mobil-PWA (ETag 304) & verständliche Feishu-Aufgabenkarten*

---

## Agent-First-CLI: Parallele Ausführung per Einzelbefehl für jeden Coding-Agenten

Beim Start von `teamupd` wird automatisch die abhängigkeitsfreie JSON-CLI (`teamup`) bereitgestellt — nutzbar aus Claude Code, Codex, Antigravity, OpenCode, Cursor oder jedem eigenen Agenten:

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

## 10-Sekunden-Schnellstart (Desktop-Installer / Einzeiler / `uvx`)

> **Desktop-App (sofort startklar)**: Lade den nativen Installer für Windows / macOS / Linux unter [GitHub Releases](https://github.com/tiboman310/team-up/releases/latest) herunter (100 % Rust Tauri-v2-Shell mit Dual-Track-Engine: nutzt vorhandenes Python 3.11+ automatisch oder startet direkt mit der integrierten Engine).
>
> **CLI / Web-Workbench**: Benötigt nur **Python 3.11+** (reine Standardbibliothek, kein `pip install` externer Pakete) + **Git 2.30+** + mindestens 1 angemeldeten Host (CLI / Kimi Work / Gemini Web).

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

# 2-Minuten-Assistent für Gemini Web (prüft Tailscale Funnel, Auth & Docker-Testimage)
teamup remote-mcp setup --lang en
```

Öffne `http://127.0.0.1:8766` im Browser. Eigene Headless-CLIs lassen sich deklarativ über `~/.teamup/hosts.json` anbinden.

---

## Dokumentation

| Dokument | Beschreibung |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | Matrix der integrierten CLI-Adapter, Desktop-Clients und benutzerdefinierten Erweiterungen |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Einrichtung des Remote-MCP-Gateways für Gemini Web (Tailscale Funnel + OAuth 2.0 PKCE) |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Offenes Worker-Protokoll v1.0 für Web- und Desktop-Clients |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | Anleitung für LAN-QR / Tailscale-PWA und Feishu-Bot |
| [docs/START-STOP.md](docs/START-STOP.md) | Start, Stopp, Hot-Reload und Fehlerbehebung für Windows / macOS / Linux |
| [docs/DESIGN.md](docs/DESIGN.md) | Einzelprozess-Engine, SQLite-Zustandsautomat, DAG-Parallelität & Review-Komitee |
| [docs/SECURITY.md](docs/SECURITY.md) | Local-First-Sicherheitsgrenzen, frameübergreifende Maskierung & Bedrohungsmodell |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Versionshistorie und zentrale Roadmap (aktueller Stand `v0.9.2`) |

## Tests & Lizenz

```bash
# macOS / Linux
PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py"

# Windows (PowerShell)
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests -p "test_*.py"
```

Veröffentlicht unter [MITNC-1.0](LICENSE) (`LicenseRef-MITNC-1.0`) · Hinweise zu Drittanbietern in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
