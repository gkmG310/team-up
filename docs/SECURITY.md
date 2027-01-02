# Team Up 安全边界与威胁模型（`v0.9.4`）

## 1. 安全定位（本机 A 级）

Team Up 是运行在当前用户会话内的本机多端编排守护进程（`teamupd`；本机 A 级威胁模型自 `v0.5.0` 确立并持续演进至 `v0.9.4`）：

- **监听范围**：严格绑定 `127.0.0.1` 回环地址，不对外暴露公网或局域网端口。
- **权限最小化**：无需管理员权限、不安装 Windows SCM 系统服务、不创建本地 SAM 服务账号、不修改宿主 CLI 登录态与上游 Provider 密钥。

## 2. 内置安全门禁

| 门禁 | 机制说明 | 代码位置 |
| --- | --- | --- |
| **CLI 回环 HMAC 证明** | 守护进程以最小权限原子发布 `cli-session.json`（POSIX `0600` + `O_CREAT\|O_EXCL\|O_NOFOLLOW`）与 CLI 入口；`teamup_cli.py` 每次连接均通过 `/api/cli/proof` 校验 64 位随机十六进制 token 的 HMAC-SHA256 证明。 | `src/teamupd/daemon.py`, `scripts/teamup_cli.py` |
| **Git Worktree 与写域门禁** | 每张卡片在独立 worktree 中执行；交回前严格校验改动路径落入批准的 `exclusive_paths`，越界改动立即阻断合入。 | `src/teamupd/runtime.py`, `src/trisession/dispatch_spec.py` |
| **无跟随清理与只读依赖挂载** | 依赖挂载（NTFS Junction / POSIX symlink）与 `.teamup/repo-map.md` 在验测和清理前按 `lstat` 无跟随摘除，绝不跨边界删除或 `chmod` 宿主机目录。 | `src/teamupd/runtime.py` |
| **子进程隔离与环境清洗** | 子进程启动前剥离 `PYTHONPATH`、`PYTHONSTARTUP`、`NODE_OPTIONS` 等敏感注入变量；Windows 通过非逃逸 Job Object，macOS/Linux 通过独立进程组（`start_new_session=True` + `os.killpg`）收口整个进程树。 | `src/teamupd/adapters/base.py`, `src/trisession/headless_job.py` |
| **强端只读会诊与评审沙箱** | `advisor` 与 `reviewCommittee` 仅在隔离只读临时目录运行；Windows 通过句柄锁定校验 Authenticode 签名与 OS `WindowsApps` 内核路径，POSIX 采用 `O_NOFOLLOW` 句柄 SHA-256 钉扎（fail-closed）；所有输入 diff 与上下文均经敏感密钥/PEM 脱敏。 | `src/teamupd/advisor.py`, `src/teamupd/review_committee.py`, `src/trisession/readable_diff.py` |
| **配置与自定义适配器护栏** | `~/.teamup/hosts.json` 经无重解析点句柄/FD 读取；`DeclarativeCliAdapter` 严禁 shell 拼接，并自动剥离用户 `extra` 中的受信任保留键（`sha256`、`publisher`、`verified` 等）。 | `src/teamupd/adapters/registry.py`, `src/teamupd/adapters/base.py`, `src/teamupd/adapters/custom.py` |

## 3. 远程 MCP 执行端（`geminiweb`）信任模型与验测模式

- **Docker 可选与自动回退（默认 `TEAMUP_REMOTE_VERIFY_MODE=auto`）**：当本机已安装且就绪 Linux Docker 引擎时，`geminiweb` 代码卡验测会自动在断网、只读根文件系统、低权限（`65534:65534`）的 Docker 容器中对封存快照执行；当本机未安装或未启动 Docker 时，Team Up 会自动回退到宿主机，在卡片独立 Git worktree 中**仅运行卡片预先批准的 `verifyCommands`**（设置 `TEAMUP_REMOTE_VERIFY_MODE=host` 可跳过 Docker 探测）。
- **宿主机回退模式的信任边界**：在无 Docker 的宿主机回退模式下，`geminiweb` 与本机内置 CLI（`codex`、`opencode`、`kimicode`、`dsh` 等）处于**同等的宿主机执行信任模型**——即其仅在批准 `paths` 写域内改动的项目代码，会在当前操作系统用户下由预先批准的 `verifyCommands` 直接验测。
- **公网边界多重护栏不变**：即使处于宿主机回退模式，经由 Tailscale Funnel 暴露的远程 MCP 网关边界仍完整保留 **OAuth 2.0 + PKCE**、**PBKDF2 哈希授权 PIN + 暴力破解锁定（lockout）**、**Google 官方回调地址白名单（redirect allowlist）**、**`paths` 写域白名单**以及**预批准 `verifyCommands` 白名单**（远端永远不能执行任意 shell 命令）。
- **严格容器隔离选项**：对远程执行端有强制容器隔离要求的用户，可安装 Docker 并设置 `TEAMUP_REMOTE_VERIFY_MODE=docker`（Docker 或镜像不可用时 fail-closed，拒绝回退宿主机）。

## 4. 明确不防御的威胁

- 同一操作系统用户下运行的恶意本地进程（可直接读取用户主目录与 SQLite 账本）。
- 用户显式在 `verifyCommands` 或自定义 CLI 适配器中配置并授权执行的任意本机命令（含无 Docker 回退模式下在宿主机直接运行的 `verifyCommands`）。
