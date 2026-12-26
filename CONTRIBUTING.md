# Contributing to Team Up

Thank you for your interest in contributing to **Team Up**!  
感谢参与 **Team Up** 社区共建（源码开放 · MITNC-1.0）！本文档以英文为主，并在关键章节附中文索引。

## Quick Index / 快速导航

- [Architecture & Directory Map / 模块化目录地图](#architecture--directory-map--模块化目录地图)
- [Local Development & Verification / 本机开发与验收命令](#local-development--verification--本机开发与验收命令)
- [Pull Request Workflow / PR 提交流程](#pull-request-workflow--pr-提交流程)
- [Security Red Lines / 安全红线](#security-red-lines--安全红线)
- [License / 贡献协议](#license--贡献协议)
- [Reference Docs / 参考文档](#reference-docs--参考文档)

## Architecture & Directory Map / 模块化目录地图

Team Up follows a **zero-runtime-dependency Python 3.11+ stdlib core + zero-build Web UI + Rust Tauri v2 thin desktop shell** architecture:

- `desktop/` — **Tauri v2 Rust thin desktop shell** (`desktop/src-tauri/` for native window, tray, and Python sidecar lifecycle; `desktop/ui/` for splash/shell glue). It reuses the existing Web workbench without rewriting the UI or Python engine.
- `src/teamupd/` — **Python 3.11+ stdlib core daemon & orchestrator** (SQLite state machine, Git worktree isolation, dynamic dispatch pool, adversarial review committee, usage/cache ledger, local HTTP/SSE workbench server, and remote MCP gateway).
- `src/trisession/` — Session/adapter helpers and bridge assets.
- `window/kimi_vendor/` — **Zero-build, strict-CSP Web workbench frontend** (`index.html`, `styles.css`, `mobile.css`, `workbench-catalog.js`, `workbench-sse.js`, `workbench.js`, `i18n.js`, `sw.js`).
- `scripts/` — Start/stop launchers, repository hygiene checks (`scripts/repo_hygiene_check.py`), and CLI wrappers.
- `tests/` — Pure stdlib `unittest` / `pytest` regression suites.

## Local Development & Verification / 本机开发与验收命令

### Prerequisites / 环境要求

- **Python 3.11+** (pure standard library — **zero third-party runtime dependencies** in `pyproject.toml`)
- **Git 2.30+** (worktree support)
- **Node.js 22+** (optional, for `node --check` frontend syntax verification)
- **Rust stable** (optional, required only when modifying `desktop/src-tauri/`)

### Line Endings / 纯 LF 规范

All source, script, workflow, test, and documentation files **must use pure LF (`\n`, CR=0)** line endings. Never commit `\r\n` (CRLF).

### Verification Commands / 提交前必跑命令

```bash
# 1. Repository hygiene & secret/artifact guard (仓库卫生检查)
python scripts/repo_hygiene_check.py

# 2. Python unit tests via pytest (禁用 xonsh 插件以避免环境冲突)
PYTHONPATH=src pytest -p no:xonsh

# Or via pure stdlib unittest (纯标准库单测)
PYTHONPATH=src python3 -B -m unittest discover -s tests -p "test_*.py"

# 3. Frontend JavaScript syntax check (前端语法校验)
for f in window/kimi_vendor/*.js desktop/ui/*.js; do node --check "$f"; done

# 4. Tauri v2 Rust desktop shell check (修改 desktop/src-tauri 时运行)
cd desktop/src-tauri && cargo check && cargo test --lib
```

On Windows PowerShell:

```powershell
$env:PYTHONPATH="src"; python -B -m unittest discover -s tests -p "test_*.py"
$env:PYTHONPATH="src"; python -m pytest -p no:xonsh
```

## Pull Request Workflow / PR 提交流程

1. **Branch from `main`**: Create a focused feature or fix branch (`git checkout -b feat/<topic>` or `fix/<topic>`).
2. **Keep changes modular and minimal**: Respect module boundaries (`desktop/`, `src/teamupd/`, `window/kimi_vendor/`), keep pure LF line endings, and avoid adding third-party Python runtime dependencies.
3. **Add regression tests**: Every behavioral fix or new contract should include pure-stdlib `unittest` coverage under `tests/`.
4. **Run local checks**: Ensure `scripts/repo_hygiene_check.py`, `unittest`/`pytest -p no:xonsh`, and `node --check` (when touching JS) all pass before opening the PR.
5. **Open a clear PR**: Describe the motivation, scope, verification commands run, and any architectural trade-offs. All CI checks in `.github/workflows/ci.yml` must be green before merge.

## Security Red Lines / 安全红线

Please treat the following boundaries as non-negotiable:

- **Loopback-first & authenticated remote access**: Local daemon APIs bind to loopback (`127.0.0.1`) by default; any LAN/remote access must go through pairing PIN / OAuth authentication and redaction layers.
- **Strict Content Security Policy (CSP)**: `window/kimi_vendor/index.html` enforces `script-src 'self'` with **zero inline `<script>` tags** and zero external CDN scripts.
- **Zero secret leakage**: Never commit tokens, API keys, credentials, or `.env` files to the repository.
- **GitHub Actions injection safety**: Never interpolate untrusted `${{ github.event.* }}` values directly inside workflow `run:` shell commands, and default workflow `permissions` to `contents: read`.
- **Fail-closed verification**: Verification gates and write-scope allowlists must fail closed rather than silently bypassing errors.

## License / 贡献协议

By submitting a pull request or contribution to this repository, you agree that your contribution will be licensed under the repository's root [LICENSE](LICENSE) terms: **`MITNC-1.0` (`LicenseRef-MITNC-1.0`)**.

## Reference Docs / 参考文档

- [README.md](README.md) / [README.zh-CN.md](README.zh-CN.md) — Project overview and quick start
- [docs/DESIGN.md](docs/DESIGN.md) — Core architecture and orchestration model
- [docs/SECURITY.md](docs/SECURITY.md) — Local threat model and security boundaries
- [docs/RELEASE-SECURITY.md](docs/RELEASE-SECURITY.md) — Release signing, checksum verification, and SLSA provenance SOP
- [docs/START-STOP.md](docs/START-STOP.md) — Cross-platform start/stop and troubleshooting
- [docs/ROADMAP.md](docs/ROADMAP.md) — Version history and roadmap
- [HOST-MATRIX.md](HOST-MATRIX.md) — Supported CLI and agent adapters
- [LICENSE](LICENSE) — License terms (`MITNC-1.0` / `LicenseRef-MITNC-1.0`)
