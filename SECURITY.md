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

Team Up runs as a local-first daemon bound to loopback (`127.0.0.1`) by default, with Git worktree write-scope gates, subprocess environment scrubbing, secret/PEM redaction, and isolated Docker verification for remote MCP code tasks.

- Full local threat model and built-in gates: [docs/SECURITY.md](docs/SECURITY.md)
- Release checksums, Ed25519 signature (`SHA256SUMS.txt.sig`), and SLSA verification SOP: [docs/RELEASE-SECURITY.md](docs/RELEASE-SECURITY.md) (trusted public key: [packaging/allowed_signers](packaging/allowed_signers))
- Pre-1.0 desktop installers are currently unsigned by commercial OS certificates; verify release downloads against `SHA256SUMS.txt` and `SHA256SUMS.txt.sig` on the [Releases](https://github.com/gkmG310/team-up/releases/latest) page, or run directly from source.

### Out of Scope / 明确不防御的威胁

- A malicious process running under the same OS user account (which can already access the user's home directory and local SQLite ledger).
- Arbitrary local commands explicitly configured and authorized by the user in `verifyCommands` or `~/.teamup/hosts.json`.
