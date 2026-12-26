# Team Up 架构设计说明（`v0.9.3`）

## 1. 设计目标与第一性原理

Team Up 锚定**本机 A 级多端协同编排器**定位：直接复用用户本机已登录、已配置依赖与规则的多个 AI CLI，通过**单进程守护引擎 + Git Worktree 隔离 + 写域门禁 + 原生验测与只读对抗评审**完成可靠并发交付，不引入重量级系统服务或破坏登录态的强容器壳。

## 2. 总体架构

```text
Browser Workbench (window/kimi_vendor/)  <-- HTTP + SSE -->  teamupd (src/teamupd/)
Local CLI (scripts/teamup_cli.py)        <-- Loopback HMAC ->  ├── server.py (REST + SSE)
                                                               ├── store.py (SQLite WAL 账本)
                                                               ├── scheduler.py (DAG 并行调度 & 熔断)
                                                               ├── runtime.py (Git Worktree & 原生验测)
                                                               ├── adapters/ (8 内置 + 自定义 CliAdapter)
                                                               ├── advisor.py (三级修复漏斗只读会诊)
                                                               ├── review_committee.py (多端只读对抗评审会)
                                                               ├── quota_bridge.py (可选 cc-switch 桥)
                                                               └── telemetry.py (断点洞察与统计)
```

## 3. 核心机制

### 3.1 插件化 CLI 适配器（`src/teamupd/adapters/`）
- `CliAdapter` 统一抽象 `discover`、`build_argv`、`parse_output`、`is_terminal_event`、`advance_stream_state`、`extract_live_activity`、`capabilities` 与 `health_check`。
- `AdapterRegistry` 按「环境变量 `TEAMUP_HOST_<ROLE>_EXE` → `~/.teamup/hosts.json` → 平台默认探测」加载并经无重解析点安全读盘；`DispatchScheduler` 维护世代号与单调发布序列号（`_publish_rev`），保障刷新并发一致性。
- `DeclarativeCliAdapter` 允许零代码声明接入新 CLI，仅接受受控参数模板，严禁 shell 注入。

### 3.2 SQLite WAL 账本与 DAG 调度（`store.py` / `scheduler.py`）
- 任务、卡片、派发尝试（`dispatches`）、讨论态、评审记录与遥测事件统一写入单一 SQLite WAL 数据库（`teamup.sqlite3`）。
- `claim_next_dispatch` 与 `fail_unclaimable_tasks` 使用原子事务栅栏（`tx_fence`）与角色并发独占槽位，按 DAG `depends_on` 逐波解锁。
- **智能端路由**：结合近 7 天贝叶斯胜率（剔除重启中断与取消单）与归一化配额打分；对 10 分钟内连续 2 次 `<15s` 秒崩的基础设施异常触发 15 分钟端级熔断且不扣减卡片重试额度。

### 3.3 Worktree 隔离、写域门禁与原生验收（`runtime.py`）
- 每张执行卡签出独立 Git worktree，并可挂载项目级只读依赖联结/符号链接（Windows NTFS Junction / POSIX symlink），验测与清理前严格按无跟随策略摘除，绝不越界删除宿主依赖。
- 交回前校验所有改动均落在批准 `exclusive_paths` 内；随后运行原生 `verifyCommands`（在 `dispatch` / `--dry-run` 阶段即前置校验命令合法性）。
- **Salvage Verify**：若 Worker 超时或静默但批准路径内已产出有效 diff，自动执行一次原生验收，全绿直接晋级不白废产出。

### 3.4 三级修复漏斗与只读对抗评审会（`advisor.py` / `review_committee.py`）
1. **Stage 1**：原生验测失败时，优先复用原端热 `resumeSessionId` 自主热修。
2. **Stage 2**：原端自修仍失败，触发 1 次强端（`codex` / `antigravity`）在隔离只读临时目录执行 60s 硬超时只读会诊（全量脱敏 diff + 预算封顶），返回严格 JSON `patch_plan` 喂回原端微修。
3. **合入前对抗评审会（`reviewCommittee`）**：Turbo 自动合入达到阈值（≥2 卡 或 ≥3 文件 或 ≥150 行）自动触发多端只读对抗审查；阻断或无可用评审端时 fail-closed 暂停合入，支持按 `reviewId + diffFingerprint` 一键转返工（传递重置下游 DAG）或人工复核放行。

### 3.5 跨平台进程树监督（`src/trisession/headless_job.py` / `daemon.py`）
- **Windows**：Win32 Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）+ `FindFirstChangeNotificationW` + Named Mutex 单实例锁。
- **macOS / Linux**：`subprocess.Popen(..., start_new_session=True)` 隔离进程组 + `selectors` 双路非阻塞公平排空 + 递归无跟随工作树变化指纹 + `os.killpg`（`SIGTERM` → 等待 → `SIGKILL`，严格校验不向守护进程自身进程组发信号）+ `fcntl.flock` 单实例锁。

## 4. 安全边界

完整威胁模型与只读沙箱、脱敏、HMAC 证明与写域门禁约束见 [docs/SECURITY.md](SECURITY.md)。
