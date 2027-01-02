# Security Policy / 安全策略

## Supported Versions / 支持版本

| Version | Supported |
| :--- | :--- |
| `0.9.x` (latest) | Yes |
| `< 0.9.0` | No — please upgrade to the latest release |

## Reporting a Vulnerability / 漏洞报告方式

Please **do not** open a public GitHub Issue for an unpatched security vulnerability.

Use GitHub **Private Vulnerability Reporting** instead:

- [Report a vulnerability privately](https://github.com/gkmG310/team-up/security/advisories/new)

Include the Team Up version, OS, reproduction steps, and impact. Please redact any tokens, cookies, API keys, or private local paths before submitting. We aim to acknowledge reports within **72 hours**.

## Security Model & Verification / 安全边界与核验

Team Up runs as a local-first daemon bound to loopback (`127.0.0.1`) by default, with Git worktree write-scope gates, subprocess environment scrubbing, secret/PEM redaction, and Docker-optional verification (`TEAMUP_REMOTE_VERIFY_MODE=auto` by default) for remote MCP (`geminiweb`) code tasks.

- Full local threat model and built-in gates: [docs/SECURITY.md](docs/SECURITY.md)
- Release checksums, Ed25519 signature (`SHA256SUMS.txt.sig`), and SLSA verification SOP: [docs/RELEASE-SECURITY.md](docs/RELEASE-SECURITY.md) (trusted public key: [packaging/allowed_signers](packaging/allowed_signers))
- Pre-1.0 desktop installers are currently unsigned by commercial OS certificates; verify release downloads against `SHA256SUMS.txt` and `SHA256SUMS.txt.sig` on the [Releases](https://github.com/gkmG310/team-up/releases/latest) page, or run directly from source.

### Remote Worker (`geminiweb`) Trust Model / 远程端（`geminiweb`）信任模型

- **Auto-fallback verification (`TEAMUP_REMOTE_VERIFY_MODE=auto`, default)**: When Docker is installed and ready, `geminiweb` code verification runs inside an offline, read-only Linux Docker container. When Docker is absent, Team Up automatically falls back to running only the card's pre-approved `verifyCommands` directly on the local host inside the card's Git worktree (set `TEAMUP_REMOTE_VERIFY_MODE=host` to skip Docker probing).
- **Honest host-fallback trust boundary**: In host-fallback mode (when Docker is absent), `geminiweb` shares the same host-execution trust model as local CLIs (`codex`, `opencode`, `kimicode`, `dsh`, etc.). The public Tailscale Funnel boundary remains protected by **OAuth 2.0 + PKCE**, **PBKDF2 PIN + lockout**, **Google redirect URI allowlist**, **`paths` write-scope allowlist**, and the **pre-approved `verifyCommands` allowlist** (no arbitrary remote shell execution).
- **Strict container isolation opt-in**: Users requiring container isolation for remote workers can install Docker and set `TEAMUP_REMOTE_VERIFY_MODE=docker` (fail-closed when Docker or the verify image is unavailable).
- **中文说明**：默认 `auto` 模式下，有 Docker 时自动在断网容器内验测，无 Docker 时自动回退到本机仅执行卡片预批准的 `verifyCommands`；此时 `geminiweb` 与本机内置 CLI（`codex`、`opencode`、`kimicode`、`dsh` 等）处于同等宿主机执行信任模型，同时公网 Tailscale Funnel 入口仍受 OAuth 2.0 + PKCE、PBKDF2 PIN 与防爆破锁定、Google 回调白名单、`paths` 写域白名单及预批准 `verifyCommands` 白名单保护。如需强制容器隔离，请安装 Docker 并设置 `TEAMUP_REMOTE_VERIFY_MODE=docker`。

### Out of Scope / 明确不防御的威胁

- A malicious process running under the same OS user account (which can already access the user's home directory and local SQLite ledger).
- Arbitrary local commands explicitly configured and authorized by the user in `verifyCommands` or `~/.teamup/hosts.json` (including `verifyCommands` run locally in host-fallback mode when Docker is absent).
