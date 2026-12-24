<div align="center">

# Team Up

**Convierte tus agentes Web, de escritorio y todos tus CLI de IA locales en un equipo de ingeniería paralelo, verificable y observable**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.es.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![License](https://img.shields.io/badge/License-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · [日本語](README.ja.md) · [한국어](README.ko.md) · **Español** · [Deutsch](README.de.md)

<br />

<img src="docs/assets/en/workbench-home.png" alt="Inicio del espacio de trabajo Team Up Apple Stack-Glass" width="96%" />

*Espacio de trabajo Apple Stack-Glass · Interfaz integrada en 6 idiomas (`zh-CN / en / ja / ko / es / de`) · App de escritorio 100% Rust Tauri v2 · Matriz de 11 agentes · Anillo de acierto de caché por llamada en tiempo real*

</div>

---

## Matriz Unificada de 11 Agentes: Kimi Work + Gemini Web + 9 CLI Locales

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Ecosistema unificado de 11 agentes de Team Up" width="100%" />
</div>

> **Sin relés API adicionales ni dependencia de la nube**: reutiliza todas las suscripciones que ya tienes, incorporando incluso **Gemini Web** (puerta de enlace MCP remota + OAuth 2.0 PKCE + 9 herramientas en sandbox) y **Kimi Work Desktop** (watchdog Stdio MCP sin consumo de tokens) en la misma tubería paralela con worktrees de Git aislados.

---

## Ciclo Autónomo de 5 Etapas

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Ciclo autónomo de 5 etapas de Team Up" width="100%" />
</div>

### Kanban Paralelo Multiagente (Gemini Web + Kimi Work + CLIs en vivo)

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Kanban paralelo multiagente de Team Up" width="96%" />
</div>

*Worktrees de Git aislados por tarjeta · Filtro `All / Desktop / CLI` · Barra de etapas `Decide — Execute — Review — Accept` y anillo de caché en tiempo real*

### Diff de Código y Revisión Adversarial de Doble Perspectiva

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Diff de código y revisión adversarial independiente de Team Up" width="96%" />
</div>

*Revisión paralela de solo lectura (`Codex` en corrección/concurrencia + `Antigravity` en seguridad/regresiones) · Se detiene automáticamente (fail-closed) si hay bloqueadores*

---

## Registro Honesto de Caché · Enrutamiento Inteligente · Seguridad Local-First

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Registro de caché, enrutamiento de cuotas y seguridad de Team Up" width="100%" />
</div>

### Panel de Cristal en Capas: Cuotas · Caché · Tareas y Archivado de Proyectos

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Panel de cristal en capas y archivado de proyectos de Team Up" width="96%" />
</div>

*Fondo difuminado · Panel de 5 pestañas · Selector integrado de 6 idiomas (`简体中文 / English / 日本語 / 한국어 / Español / Deutsch`) · Archivado y restauración de proyectos en un clic · PWA móvil por LAN/Tailscale (recarga instantánea ETag 304) y tarjetas claras para Feishu*

---

## CLI Agent-First: Paralelismo en una Llamada para Cualquier Agente

Al iniciar `teamupd` se publica automáticamente la CLI JSON sin dependencias (`teamup`), permitiendo que Claude Code, Codex, Antigravity, OpenCode, Cursor o cualquier agente personalizado ejecute tareas en paralelo:

```bash
# Consultar salud del demonio, fiabilidad por host, nivel de esfuerzo y cuotas
teamup status

# Registrar un repositorio Git como proyecto (usa el project.project_id devuelto)
teamup projects create --name my-app --workspace /path/to/your-git-repo

# Despachar tarjetas en paralelo y esperar el estado final en un solo paso
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# Inspeccionar el diff redactado y fusionar (modos no turbo)
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

---

## Inicio Rápido en 10 Segundos (Instalador de Escritorio / Una Línea / `uvx`)

> **App de Escritorio lista para usar**: descarga el instalador nativo para Windows / macOS / Linux en [GitHub Releases](https://github.com/tiboman310/team-up/releases/latest) (shell Tauri v2 100% Rust con motor dual: reutiliza Python 3.11+ del sistema o arranca con el motor autónomo incluido).
>
> **CLI / Workbench Web**: solo requiere **Python 3.11+** (biblioteca estándar pura, cero dependencias externas de `pip install`) + **Git 2.30+** + al menos 1 host con sesión iniciada (CLI / Kimi Work / Gemini Web).

```bash
# Opción A: Instalar e iniciar en una línea
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/tiboman310/team-up/main/scripts/install.ps1 | iex

# Opción B: Ejecutar directamente con uvx (sin clonar manualmente)
uvx --from git+https://github.com/tiboman310/team-up.git teamup start --open-browser

# Opción C: Ejecutar desde el código fuente
git clone https://github.com/tiboman310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# Asistente de 2 minutos para Gemini Web (diagnostica Tailscale Funnel, credenciales e imagen Docker)
teamup remote-mcp setup --lang en
```

Abre `http://127.0.0.1:8766` en tu navegador. Puedes conectar cualquier CLI personalizado de forma declarativa mediante `~/.teamup/hosts.json`.

---

## Documentación

| Documento | Descripción |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | Matriz de adaptadores CLI integrados, escritorio y extensiones personalizadas |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Guía de puerta de enlace MCP remota para Gemini Web (Tailscale Funnel + OAuth 2.0 PKCE) |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Protocolo abierto v1.0 para Workers Web y de Escritorio |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | Guía de PWA móvil por QR LAN / Tailscale y bot de Feishu |
| [docs/START-STOP.md](docs/START-STOP.md) | Inicio, detención, recarga en caliente y diagnóstico en Windows / macOS / Linux |
| [docs/DESIGN.md](docs/DESIGN.md) | Motor de proceso único, máquina de estados SQLite, concurrencia DAG y comité de revisión |
| [docs/SECURITY.md](docs/SECURITY.md) | Límite de seguridad local-first, redacción entre tramas y modelo de amenazas |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Historial de versiones y hoja de ruta oficial (base actual `v0.9.2`) |

## Pruebas y Licencia

```bash
# macOS / Linux
PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py"

# Windows (PowerShell)
$env:PYTHONPATH = "src"; python -B -m unittest discover -s tests -p "test_*.py"
```

Distribuido bajo licencia [MITNC-1.0](LICENSE) (`LicenseRef-MITNC-1.0`) · Avisos de terceros en [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
