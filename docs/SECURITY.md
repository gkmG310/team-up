# Team Up 安全边界与威胁模型（`v0.9.3`）

## 1. 安全定位（本机 A 级）

Team Up 是运行在当前用户会话内的本机多端编排守护进程（`teamupd`；本机 A 级威胁模型自 `v0.5.0` 确立并持续演进至 `v0.9.3`）：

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

## 3. 明确不防御的威胁

- 同一操作系统用户下运行的恶意本地进程（可直接读取用户主目录与 SQLite 账本）。
- 用户显式在 `verifyCommands` 或自定义 CLI 适配器中配置并授权执行的任意本机命令。
