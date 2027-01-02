<div align="center">

# Team Up

**Pon a trabajar juntas tus herramientas locales de IA: ramas aisladas, pruebas automáticas y revisión cruzada antes de fusionar.**

[![Version](https://img.shields.io/badge/version-v0.9.4-6366f1?style=flat-square)](docs/ROADMAP.md)
[![i18n](https://img.shields.io/badge/i18n-6%20languages-10b981?style=flat-square)](README.es.md)
[![Python](https://img.shields.io/badge/Python-3.11%2B%20stdlib-3776ab?style=flat-square&logo=python&logoColor=white)](docs/START-STOP.md)
[![Platform](https://img.shields.io/badge/Platform-Win%20%26%20macOS%20App%20%7C%20Linux%20CLI-0ea5e9?style=flat-square)](https://github.com/gkmG310/team-up/releases/latest)
[![Source-available](https://img.shields.io/badge/Source--available-MITNC--1.0-ef4444?style=flat-square)](LICENSE)

[English](README.md) · [简体中文](README.zh-CN.md) · [日本語](README.ja.md) · [한국어](README.ko.md) · **Español** · [Deutsch](README.de.md)

<br />

<img src="docs/assets/teamup-demo.gif" alt="Demo en vivo de 28 segundos de Team Up" width="96%" />

*Demo en vivo de 28 s · 10 herramientas (8 CLI integrados + personalizados · Kimi Work · Gemini Web) · App de escritorio en 6 idiomas*

</div>

> **Cómo se conecta**: Llama directamente a tus CLI oficiales locales y al MCP remoto oficial — sin extraer tokens OAuth, sin parchear binarios, sin proxy y sin scraping de navegador.
> La lectura local de cuotas (`cc-switch`) es opcional y de solo lectura solo si está instalada (`TEAMUP_QUOTA_PROVIDER=none` la apaga).

---

## Qué Puedes Conectar (10 Herramientas)

<div align="center">
<img src="docs/assets/ecosystem-bento-en.svg" alt="Ecosistema de 10 herramientas de Team Up" width="100%" />
</div>

- **8 CLI integrados + personalizados**: Codex, Antigravity, Gemini CLI, OpenCode, Kimi Code, CodeBuddy, DSH, Z-Code — y cualquier CLI que agregues en `~/.teamup/hosts.json`.
- **Kimi Work escritorio**: Solo se activa cuando le toca trabajar; no gasta cuota en reposo.
- **Gemini Web (opcional)**: Conexión segura limitada a tu carpeta de proyecto.

---

## Cómo Funciona

<div align="center">
<img src="docs/assets/process-loop-en.svg" alt="Flujo de 5 pasos de Team Up" width="100%" />
</div>

- **Sin pisarse archivos**: Cada tarjeta trabaja en su propia rama y toca solo sus archivos asignados.
- **Pruebas automáticas**: Los cambios deben pasar pruebas reales antes de entregarse.
- **Revisión cruzada**: Otra IA revisa primero; si hay bloqueadores, el merge se detiene solo.

### Tablero en Paralelo

<div align="center">
<img src="docs/assets/en/workbench-kanban.png" alt="Tablero paralelo de Team Up" width="96%" />
</div>

*Varias tarjetas a la vez · Filtro Todo / Escritorio / CLI · Barra de progreso y caché en vivo*

### Cambios y Revisión Cruzada

<div align="center">
<img src="docs/assets/en/workbench-diff.png" alt="Cambios y revisión cruzada de Team Up" width="96%" />
</div>

*Codex revisa lógica y concurrencia; Antigravity revisa seguridad y regresiones; si hay fallos graves, se pausa*

### Cuotas y Ajustes

<div align="center">
<img src="docs/assets/en/workbench-layer2.png" alt="Cuotas, caché y archivo de proyectos de Team Up" width="96%" />
</div>

*Cuotas, detalle de caché y proyectos archivados en un solo panel · 6 idiomas · Sigue el avance desde tu móvil*

<details>
<summary>Ver pantalla de inicio</summary>
<div align="center">
<img src="docs/assets/en/workbench-home.png" alt="Inicio de Team Up" width="96%" />
</div>
</details>

---

## Caché Sin Engaños

<div align="center">
<img src="docs/assets/cache-trust-bento-en.svg" alt="Caché, enrutamiento y seguridad local de Team Up" width="100%" />
</div>

- **Solo caché de entrada, no ahorro total de factura**: `96.94%` mide aciertos de entrada repetida en llamadas CLI que reportan caché (`known_cache_read / known_total_in` = `125,248,013 / 129,205,079` tokens).
- **Solo cuentan llamadas medidas** (`2026-12-17` – `2026-12-24`, `3,714` llamadas): se contaron **`676` medidas (`18.2%`)**; **`3,038` sin dato (`81.8%`)** quedan fuera en lugar de inventarse (también fuera `33` resúmenes y `82` envíos sin reporte).
- **De dónde salen esas 676**: `98.4%` DSH (`deepseek-v4.1-flash`, `97.10%`) y `1.6%` Codex (`gpt-6.2-sol` / `gpt-6.3-astra`, `96.48%`). Las `3,038` excluidas incluyen los hosts no medidos (OpenCode, Kimi Code, Gemini Web, Z-Code, Antigravity) más `36` llamadas sin dato en DSH/Codex.
- **Sin costes inventados**: Las suscripciones sin tarifa por llamada (`costComplete: false`) dejan el coste unitario vacío (`null`).

---

## Usar Desde Cualquier CLI

Al iniciar `teamupd` queda listo el comando `teamup` para que Codex, Antigravity, OpenCode, Gemini CLI, Cursor o tu propio agente lancen tareas en paralelo:

```bash
# Ver estado y cuotas
teamup status

# Registrar un repo Git local (usa el project.project_id devuelto)
teamup projects create --name my-app --workspace /path/to/your-git-repo

# Enviar tarjetas en paralelo y esperar a que terminen
teamup dispatch --project "$PROJECT_ID" --spec-file ./cards.json --approval-mode turbo --wait

# Ver cambios y fusionar (modos no turbo)
teamup diff --task TASK-XXXXXXXX --text
teamup task accept --task TASK-XXXXXXXX
```

---

## Empezar

### Qué Necesitas

1. **App de escritorio (Windows / macOS)**: Descarga el instalador en [GitHub Releases](https://github.com/gkmG310/team-up/releases/latest) y ábrelo directo. (En modo CLI/fuente en Windows, macOS o Linux solo hace falta **Python 3.11+** y **Git 2.30+**, sin `pip install`.)
2. **Tus CLI de IA**: Instala e inicia sesión en al menos un CLI oficial local (o añade el tuyo en `~/.teamup/hosts.json`).
3. **Gemini Web (opcional)**: Solo necesita un túnel HTTPS (como Tailscale Funnel); **Docker ahora es opcional** (`teamup remote-mcp setup --lang en`). Si Docker está instalado y listo, las comprobaciones de código de `geminiweb` se ejecutan automáticamente en un contenedor Docker sin red; si no está instalado, Team Up pasa automáticamente a ejecutar solo los `verifyCommands` preaprobados de la tarjeta directamente en tu equipo dentro del Git worktree de la tarjeta. Para exigir solo Docker, define `TEAMUP_REMOTE_VERIFY_MODE=docker` (o `host` para omitir la comprobación de Docker; por defecto `auto`).

### Arrancar Por Consola

```bash
# Opción A: Instalar e iniciar en una línea
# macOS / Linux
curl -fsSL https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.sh | sh
# Windows (PowerShell)
irm https://raw.githubusercontent.com/gkmG310/team-up/main/scripts/install.ps1 | iex

# Opción B: Directo con uvx (sin clonar)
uvx --from git+https://github.com/gkmG310/team-up.git teamup start --open-browser

# Opción C: Desde el código fuente
git clone https://github.com/gkmG310/team-up.git && cd team-up
./scripts/start_teamupd.sh --open-browser  # Windows: .\scripts\start_teamupd.ps1 -OpenBrowser

# Opcional: Asistente para Gemini Web
teamup remote-mcp setup --lang en
```

Luego abre `http://127.0.0.1:8766`.

### Notas Del Instalador

Los instaladores anteriores a v1.0 aún no tienen firma digital:

- **macOS**: El `.dmg` para Apple Silicon (`aarch64`) ya está probado en un Mac físico, pero aún sin notarizar. Si Gatekeeper lo bloquea al abrirlo, ejecuta `xattr -cr "/Applications/Team Up.app"`.
- **Windows**: Si salta SmartScreen, pulsa **Más información → Ejecutar de todas formas**.
- **Linux**: Usa `uvx`, `pip` o el script de arriba (CLI + interfaz web; v0.9.4 no incluye instalador de escritorio para Linux).
- **Verificar archivos**: Comprueba los hashes con `SHA256SUMS.txt` en [Releases](https://github.com/gkmG310/team-up/releases/latest) (`sha256sum -c SHA256SUMS.txt` o PowerShell `Get-FileHash`).
- **¿Prefieres código fuente?**: Usa `uvx`, el script o `git clone` arriba.

---

## Documentos

| Documento | Qué incluye |
| :--- | :--- |
| [HOST-MATRIX.md](HOST-MATRIX.md) | Herramientas compatibles y CLI propios |
| [docs/GEMINI-WEB-MCP.md](docs/GEMINI-WEB-MCP.md) | Cómo conectar Gemini Web |
| [docs/WORKER-PROTOCOL.md](docs/WORKER-PROTOCOL.md) | Protocolo de workers v1.0 |
| [docs/REMOTE-MOBILE-FEISHU.md](docs/REMOTE-MOBILE-FEISHU.md) | Vista móvil y bot de Feishu |
| [docs/START-STOP.md](docs/START-STOP.md) | Inicio, parada y solución de fallos |
| [docs/DESIGN.md](docs/DESIGN.md) | Cómo funciona por dentro |
| [docs/SECURITY.md](docs/SECURITY.md) | Seguridad local y ocultación de claves |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Historial y hoja de ruta (base actual `v0.9.4`) |

## Licencia

Source-available bajo licencia [MITNC-1.0](LICENSE) (`LicenseRef-MITNC-1.0`) · Avisos de terceros en [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
