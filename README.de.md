<div align="center">

# Team Up

**Alle lokalen KI-Coding-Tools in einem Team: getrennte Branches, automatische Tests, gegenseitige Prüfung vor dem Merge.**

[![Version](https://img.shields.io/badge/version-v0.9.4-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.de.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Win%20%26%20macOS%20App%20%7C%20Linux%20CLI-0ea5e9?style=flat-square)](https://github.com/gkmG310/team-up/releases/latest)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[English](README.md) · [简体中文](README.zh-CN.md) · [日本語](README.ja.md) · [한국어](README.ko.md) · [Español](README.es.md) · **Deutsch**

<br />

<img src="docs/assets/teamup-demo.gif" alt="28-Sekunden-Live-Demo von Team Up" width="96%" />

*28-s-Live-Demo · 10 Tools (8 integrierte CLIs + Custom · Kimi Work · Gemini Web) · Desktop-App in 6 Sprachen*

</div>

> **So verbindet es sich**: Ruft lokal installierte offizielle CLIs und offizielles Remote-MCP direkt auf — kein Token-Auslesen, kein Binary-Patching, kein Proxy, kein Browser-Scraping.
> Optionale lokale Kontingent-Abfrage (`cc-switch`) liest nur bei vorhandener Datenbank (`TEAMUP_QUOTA_PROVIDER=none` schaltet sie komplett ab).

---

## Wer Mitmachen Kann (10 Tools)

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Team Up 10-Tools-Übersicht" width="100%" />
</div>

- **8 integrierte CLIs + Custom**: Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code — plus jedes eigene CLI über `~/.teamup/hosts.json`.
- **Kimi Work Desktop**: Wacht nur bei zugewiesener Aufgabe auf und verbraucht im Leerlauf kein Kontingent.
- **Gemini Web (optional)**: Sichere Verbindung, strikt auf deinen Projektordner begrenzt.

---

## So Läuft Es Ab

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Team Up 5-Schritte-Ablauf" width="100%" />
</div>

- **Keine Dateikonflikte**: Jede Karte arbeitet in einem eigenen Branch und ändert nur ihre zugeteilten Dateien.
- **Automatische Tests**: Änderungen müssen erst echte Tests bestehen.
- **Gegenseitige Prüfung**: Eine zweite KI prüft zuerst; bei Blockern stoppt der Merge automatisch.

### Paralleles Board

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Paralleles Board von Team Up" width="96%" />
</div>

*Mehrere Karten gleichzeitig · Filter Alle / Desktop / CLI · Live-Fortschritt und Cache-Ring*

### Änderungen & Gegenprüfung

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Code-Änderungen und Gegenprüfung in Team Up" width="96%" />
</div>

*Codex prüft Logik und Nebenläufigkeit, Antigravity prüft Sicherheit und Regressionen — bei Problemen wird pausiert*

### Kontingente & Einstellungen

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Kontingente, Cache und Projektarchiv in Team Up" width="96%" />
</div>

*Kontingente, Cache-Details und Archiv an einem Ort · 6 Sprachen · Fortschritt auch am Handy prüfen*

<details>
<summary>Startbildschirm anzeigen</summary>
<div align="center">
<img src="docs/assets/en/workbench-home.png" alt="Team Up Startseite" width="96%" />
</div>
</details>

---

## Ehrliche Cache-Zahlen

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Cache-Zahlen, Routing und lokale Sicherheit von Team Up" width="100%" />
</div>

- **Nur Eingabe-Cache, keine Gesamtersparnis**: `96.94%` misst wiederverwendete Eingabe-Tokens bei CLI-Aufrufen mit Cache-Meldung (`known_cache_read / known_total_in` = `125,248,013 / 129,205,079` Tokens).
- **Nur gemessene Aufrufe zählen** (`2026-12-17` – `2026-12-24`, `3,714` Aufrufe): **`676` gemessene Aufrufe (`18.2%`)** fließen ein; **`3,038` unbekannte (`81.8%`)** werden ausgeschlossen statt geschätzt (ebenso `33` Zusammenfassungen und `82` nicht gemeldete Läufe).
- **Woher die 676 stammen**: `98.4%` DSH (`deepseek-v4.1-flash`, `97.10%`) und `1.6%` Codex (`gpt-6.2-sol` / `gpt-6.3-astra`, `96.48%`). Die `3,038` ausgeschlossenen Aufrufe umfassen ungemessene Hosts (OpenCode, Kimi Code, Gemini Web, Z-Code, Antigravity) plus `36` unbekannte Aufrufe bei DSH/Codex.
- **Keine geschätzten Kosten**: Flatrate- und ungemessene Tools liefern keine Preise (`costComplete: false`), daher bleibt der Stückpreis leer (`null`).

---

## Aus Jedem CLI Aufrufen

Mit dem Start von `teamupd` steht der Befehl `teamup` bereit — nutzbar aus Codex, Antigravity, OpenCode, Gemini CLI, Cursor oder eigenen Agenten:

```bash
# Status und Kontingente prüfen
teamup status

# Lokales Git-Repo anmelden (zurückgegebene project.project_id verwenden)
teamup projects create --name my-app --workspace /path/to/your-git-repo

# Karten parallel starten und auf Abschluss warten
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# Diff prüfen und mergen (Nicht-Turbo-Modi)
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

---

## Loslegen

### Was Du Brauchst

1. **Desktop-App (Windows / macOS)**: Installer unter [GitHub Releases](https://github.com/gkmG310/team-up/releases/latest) laden und direkt starten. (CLI-/Quellcode-Start auf Windows, macOS und Linux braucht nur **Python 3.11+** und **Git 2.30+**, kein `pip install`.)
2. **KI-CLIs**: Mindestens ein offizielles CLI lokal installieren und anmelden (oder eigenes in `~/.teamup/hosts.json` eintragen).
3. **Gemini Web (optional)**: Braucht nur einen HTTPS-Tunnel (z. B. Tailscale Funnel) — **Docker ist jetzt optional** (`teamup remote-mcp setup --lang en`). Ist Docker installiert und bereit, laufen `geminiweb`-Codeprüfungen automatisch in einem Offline-Docker-Container; ohne Docker wechselt Team Up automatisch auf deinen Rechner und führt im Git-Worktree der Karte ausschließlich die vorab freigegebenen `verifyCommands` aus. Für strikte Docker-Isolation setze `TEAMUP_REMOTE_VERIFY_MODE=docker` (oder `host`, um die Docker-Prüfung zu überspringen; Standard ist `auto`).

### Per Terminal Starten

```bash
# Option A: Einzeiler
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.ps1 | iex

# Option B: Direkt mit uvx (ohne git clone)
uvx --from git+https://github.com/gkmG310/team-up.git teamup start --open-browser

# Option C: Aus dem Quellcode
git clone https://github.com/gkmG310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# Optional: Assistent für Gemini Web
teamup remote-mcp setup --lang en
```

Dann `http://127.0.0.1:8766` im Browser öffnen.

### Hinweise Zum Installer

Desktop-Installer vor v1.0 sind derzeit unsigniert:

- **macOS**: Die Apple-Silicon-`.dmg` (`aarch64`) ist auf einem echten Mac getestet, aber noch nicht von Apple notarisiert. Bei Gatekeeper-Blockade `xattr -cr "/Applications/Team Up.app"` ausführen.
- **Windows**: Bei SmartScreen auf **Weitere Informationen → Trotzdem ausführen** klicken.
- **Linux**: Nutze oben `uvx`, `pip` oder das Installationsskript (CLI + Web-UI; v0.9.4 enthält keinen Linux-Desktop-Installer).
- **Prüfsummen**: Downloads mit `SHA256SUMS.txt` unter [Releases](https://github.com/gkmG310/team-up/releases/latest) prüfen (`sha256sum -c SHA256SUMS.txt` oder PowerShell `Get-FileHash`).
- **Lieber Quellcode?**: Direkt über `uvx`, das Skript oder `git clone` oben starten.

---

## Dokumente

| Dokument | Inhalt |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | Unterstützte Tools & eigene CLIs |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Gemini Web verbinden |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Worker-Protokoll v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | Handy-Ansicht & Feishu-Bot |
| [docs/START-STOP.md](docs/START-STOP.md) | Start, Stopp & Fehlerhilfe |
| [docs/DESIGN.md](docs/DESIGN.md) | Aufbau & Review-Ablauf |
| [docs/SECURITY.md](docs/SECURITY.md) | Lokale Sicherheit & Maskierung |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Verlauf & Roadmap (aktueller Stand `v0.9.4`) |

## Lizenz

Source-available unter [MITNC-1.0](LICENSE) (`LicenseRef-MITNC-1.0`) · Hinweise zu Drittanbietern in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
