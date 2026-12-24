<div align="center">

# Team Up

**Orquesta tus CLI oficiales de IA locales, clientes de escritorio y agentes Web con worktrees de Git paralelos aislados, puertas de verificación deterministas y revisión adversarial multimodelo**

[![Version](https://img.shields.io/badge/version-v0.9.2-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.es.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](docs/START-STOP.md)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[简体中文](README.md) · [English](README.en.md) · [日本語](README.ja.md) · [한국어](README.ko.md) · **Español** · [Deutsch](README.de.md)

<br />

<img src="docs/assets/teamup-demo.gif" alt="Demostración en vivo de 23 segundos de ejecución paralela multiagente de Team Up" width="96%" />

*Demo en vivo de 23 s · Matriz de 10 agentes (8 CLI integrados + personalizados · Kimi Work · Gemini Web) · Workbench nativo Tauri v2 en 6 idiomas*

</div>

> **Cumplimiento**: Invoca directamente tus CLI oficiales instalados localmente y el MCP remoto oficial — sin extracción de tokens OAuth, sin parcheo de binarios, sin proxy intermedio y sin scraping de navegador. La consulta local opcional de cuotas (`cc-switch`) es de solo lectura y opt-in únicamente cuando existe la base de datos local (`TEAMUP_QUOTA_PROVIDER=none` la desactiva por completo).

---

## Matriz Unificada de 10 Agentes: 8 CLI Integrados + Personalizados · Kimi Work · Gemini Web

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Ecosistema unificado de 10 agentes de Team Up" width="100%" />
</div>

Cada tarjeta se ejecuta en su propio worktree de Git aislado con control de alcance de escritura `exclusive_paths`, comandos de verificación deterministas y revisión adversarial multimodelo de solo lectura:

- **8 CLI integrados + personalizados**: Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code y cualquier CLI sin interfaz configurado declarativamente en `~/.teamup/hosts.json`.
- **Kimi Work Desktop**: Plugin nativo Stdio MCP watchdog con espera en reposo sin consumo de tokens y enrutamiento explícito por rol.
- **Gemini Web** (opcional avanzado): Puerta de enlace MCP remota local Streamable HTTP + OAuth 2.0 PKCE con 9 herramientas de espacio de trabajo en sandbox.

---

## Ciclo Autónomo de 5 Etapas y Galería del Workbench

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Ciclo autónomo de 5 etapas de Team Up" width="100%" />
</div>

### Kanban Paralelo Multiagente

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Kanban paralelo multiagente de Team Up" width="96%" />
</div>

*Worktrees de Git aislados por tarjeta · Filtro `All / Desktop / CLI` · Barra `Decide — Execute — Review — Accept` y anillo de caché en tiempo real*

### Diff de Código y Revisión Adversarial Multimodelo

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Diff de código y revisión adversarial independiente de Team Up" width="96%" />
</div>

*Revisión paralela de solo lectura (`Codex` corrección/concurrencia + `Antigravity` seguridad/regresiones) · Falla en cerrado (fail-closed) automáticamente ante bloqueadores*

### Panel de Cristal en Capas (Cuotas · Caché · Archivo · Móvil y Feishu)

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Panel de cristal en capas y archivado de proyectos de Team Up" width="96%" />
</div>

*Panel de 5 pestañas · Selector integrado de 6 idiomas · Archivado y restauración de proyectos en un clic · PWA móvil por LAN/Tailscale (ETag 304) y tarjetas de Feishu*

<details>
<summary>Mostrar captura de pantalla de inicio del workbench</summary>
<div align="center">
<img src="docs/assets/en/workbench-home.png" alt="Inicio del workbench Team Up" width="96%" />
</div>
</details>

---

## Registro Honesto de Caché · Enrutamiento Inteligente · Seguridad Local-First

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Registro de caché, enrutamiento de cuotas y seguridad de Team Up" width="100%" />
</div>

### Contabilidad de Caché (Cache Accounting)

El anillo de caché mide la **tasa de acierto de caché de entrada de prompts en llamadas CLI medidas**, **no** el ahorro total de factura.

- **Fórmula** (`src/teamupd/telemetry.py`): `known_cache_read / known_total_in` sobre llamadas medidas individuales (`granularity == "call"`, `precision != "unknown"`, `input_tokens > 0`). Todas las llamadas `unknown` y filas `session_summary` quedan excluidas del denominador.
- **Instantánea de telemetría real** (`2026-12-17` – `2026-12-24`, `3,714` llamadas):
  - **Tasa de acierto de caché de entrada medida**: **`96.94%`** (`125,248,013 / 129,205,079` tokens)
  - **Cobertura de llamadas**: **`676 / 3,714`** llamadas medidas (**`18.2%`**); **`3,038`** llamadas `unknown` (**`81.8%`**) excluidas del denominador (además de `33` filas `session_summary` de `zcode` y `82` despachos sin telemetría).
  - **Distribución de la muestra medida**: `dsh` (`deepseek-v4.1-flash`) representa el **`98.4%`** de las llamadas cubiertas (`665/676`, `74.2%` de los tokens de entrada medidos, `97.10%` de acierto); `codex` (`gpt-6.2-sol` / `gpt-6.3-astra`) representa el **`1.6%`** (`11/676`, `25.8%` de los tokens de entrada medidos, `96.48%` de acierto).
  - **Hosts no medidos excluidos**: `opencode` (`2,586` llamadas, principalmente `ambiguous_cache_accounting`), `kimicode` (`204`), `geminiweb` (`164`, uso no reportado por MCP), `zcode` (`45` llamadas + `33` resúmenes), `antigravity` (`3`).
- **Visibilidad de costes**: Dado que los hosts por suscripción o sin telemetría omiten datos de facturación (`costComplete: false`), el coste unitario por entrega se deja intencionadamente en `null` en lugar de estimarlo.

---

## CLI Agent-First

Al iniciar `teamupd` se publica automáticamente la CLI JSON sin dependencias (`teamup`), permitiendo que Codex, Antigravity, OpenCode, Gemini CLI, Cursor o cualquier agente personalizado lance ejecuciones paralelas:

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

## Inicio Rápido y Requisitos por Niveles

### Requisitos por Niveles

1. **Workbench de Escritorio (listo para usar)**: Descarga el instalador nativo Tauri v2 en [GitHub Releases](https://github.com/tiboman310/team-up/releases/latest) (reutiliza Python 3.11+ del sistema o utiliza el motor autónomo integrado). El modo CLI/código fuente requiere **Python 3.11+** (biblioteca estándar pura, sin dependencias externas de `pip install`) + **Git 2.30+**.
2. **Coding CLIs**: Instala e inicia sesión localmente en al menos un CLI oficial (Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code o un CLI personalizado en `~/.teamup/hosts.json`).
3. **Gemini Web Remote MCP (opcional avanzado)**: Requiere la imagen Docker de verificación + un túnel HTTPS (p. ej. Tailscale Funnel) + configuración OAuth 2.0 PKCE (`teamup remote-mcp setup --lang en`).

### Instalación y Arranque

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

# Asistente opcional avanzado para Gemini Web (diagnostica Tailscale Funnel, auth e imagen Docker)
teamup remote-mcp setup --lang en
```

Abre `http://127.0.0.1:8766` en tu navegador.

### Binarios Sin Firmar y Verificación de Sumas de Comprobación

Los instaladores de escritorio anteriores a v1.0 no están firmados digitalmente todavía:

- **macOS**: El artefacto `.dmg` / `.app.tar.gz` actual está compilado en CI para Apple Silicon (`aarch64`) y **aún no ha sido verificado manualmente en un Mac físico**. Si Gatekeeper bloquea la apertura, ejecuta `xattr -cr "/Applications/Team Up.app"`.
- **Windows**: Si SmartScreen muestra una advertencia en `.exe` o `.msi`, selecciona **Más información → Ejecutar de todas formas**.
- **Verificación de hashes**: Comprueba tus descargas con `SHA256SUMS.txt` en [Releases](https://github.com/tiboman310/team-up/releases/latest) (`sha256sum -c SHA256SUMS.txt` o PowerShell `Get-FileHash`).
- **Alternativa desde código fuente**: Puedes ejecutar siempre desde el código fuente con `uvx`, el script de instalación o `git clone`.

---

## Documentación

| Documento | Descripción |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | Matriz de adaptadores CLI integrados, escritorio y extensiones personalizadas |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Guía de puerta de enlace MCP remota para Gemini Web (Tailscale Funnel + OAuth 2.0 PKCE) |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Protocolo de integración v1.0 para Workers Web y de Escritorio |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | Guía de PWA móvil por QR LAN / Tailscale y bot de Feishu |
| [docs/START-STOP.md](docs/START-STOP.md) | Inicio, detención, recarga en caliente y diagnóstico en Windows / macOS / Linux |
| [docs/DESIGN.md](docs/DESIGN.md) | Motor de proceso único, máquina de estados SQLite, concurrencia DAG y comité de revisión |
| [docs/SECURITY.md](docs/SECURITY.md) | Límite de seguridad local-first, redacción entre tramas y modelo de amenazas |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Historial de versiones y hoja de ruta oficial (base actual `v0.9.2`) |

## Licencia

Source-available bajo licencia [MITNC-1.0](LICENSE) (`LicenseRef-MITNC-1.0`) · Avisos de terceros en [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
