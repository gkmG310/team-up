# Team Up Roadmap（单一真相页）

> **维护规则**：本文件是 Team Up 路线图与版本进度的唯一真相页。每次发版（`v0.3.x` / `v0.4.x` / `v1.0.0`）同步勾选已完成项并更新版本锚点；禁止在多处复制待办台账。
>
> **现网基线**：`v0.3.2`（tag `refs/tags/v0.3.2`，commit `f58abeb`，最后同步日期：2026-12-11）
> **推进总路线（已拍板）**：**先 A（自用极致吞吐、透明与交付质量：`v0.3.3`–`v0.3.4`）→ 后 B（开源架构解耦、瘦身与跨平台：`v0.4.0`–`v1.0.0`）**

---

## 一、已发布里程碑（冻结）

- [x] **`v0.3.0`**（`refs/tags/v0.3.0` / `6debf6a`）
  - 单进程本地守护引擎 `src/teamupd/`（SQLite + Git worktree 并行 DAG + `exclusive_paths` 写域门禁 + 原生 `pytest`/`tsc` 验收与热自修 + Turbo 自动合入）
  - 统一自然语言入口与复杂度自动路由蓝图（`POST /api/lead/blueprint`）
  - P0 静默看门狗抗 `stderr` 噪音、双路管道公平排空、6 端早停状态机、15 分钟基础设施熔断与 `Salvage Verify` 兜底
  - 数据洞察真实 SQLite 聚合、时间窗精确复筛与 `重置基线` / `恢复全量`
  - 初始 `repo_map` 摘要注入（`workers.py` 接入 `build_repo_map_summary`）
- [x] **`v0.3.1`**（`refs/tags/v0.3.1` / `11a953a`）
  - SemVer 版本号与部署标识治理（`TEAMUP-V031-LOCAL`）
  - 数据洞察误报收口（区分主动锁单/非就绪讨论与真实放弃，修正跨项目讨论 ID 聚合碰撞）
  - 守护进程冷启/热重载与 CLI 会话原子握手加固
- [x] **`v0.3.2`**（`refs/tags/v0.3.2` / `f58abeb`）
  - 真流式主控讨论（`POST /api/lead/discuss/stream` SSE + `agy --output-format stream-json` + `codex exec --json`）
  - 讨论气泡实时流式渲染、可折叠思考面板（完成后自动折叠）、停止生成与原地「重试主控」
  - 跨帧敏感信息脱敏（共享 `readable_diff.py` PEM 语法）、严格独立终态协议行白名单、草稿讨论刷新回放与单归属持久删除

---

## 二、阶段 A：自用极致吞吐、过程透明与质量把关（当前优先）

### `v0.3.3`（当前开发版本）— 研发吞吐引擎 + 执行中实时观测

- [ ] **A1. 研发吞吐引擎增强**
  - [ ] **跨端只读技术顾问会诊（三级修复漏斗）**：Stage 1 原端热会话自修失败后，派健康强端在独立只读临时目录做单轮低 token 诊断（输入 `advisor-brief.md`：卡目标 + 脱敏 diff + `verifyFailure` + 堆栈命中的最多 3 个仓内只读源码切片 + `repo-map.md`，硬超时 60s，输出严格 JSON `patch_plan` / `escalate_execution`），喂回原端热 `resumeSessionId` 微修（单 attempt 最多会诊 1 次，失败再换端；账单/遥测单列 `advisor_consult`）。
  - [ ] **基于近 7 天真实胜率与配额的智能端路由**：结合 `dispatches` 近 7 天真实非基础设施故障胜率（带贝叶斯平滑，剔除 `headless_runner_interrupted` / `task_cancelled`）与额度健康度联合打分派卡。
  - [ ] **按 `baseCommit` 缓存的只读 `.teamup/repo-map.md`**：将当前 Prompt 内联升级为按 `baseCommit` 缓存并写入 worktree 的只读文件（严格排除在 git diff/commit 与 `exclusive_paths` 检查之外），避免重复扫描与 Windows 32K 命令行截断。
- [ ] **A2. 执行中实时观测上屏**
  - [ ] 复用 `workers.py` 现有 6 端 JSONL 实时流解析与 `on_progress` / SSE 通道，提取当前动作摘要（正在读/改哪个文件、执行的测试/命令、工具调用计数、当前阶段）并实时展示在工作台任务卡上，消除长任务黑盒感。

### `v0.3.4` — 只读多端对抗评审会

- [ ] **A3. 只读多端对抗评审会（`reviewCommittee`）**
  - [ ] 后端打通 `server.py` 中 `capabilities.reviewCommittee.wired = True`：验收/合入前一键（或按配置自动）触发 2+ 异构端在只读视图并行对抗审查，输出结构化 P0/P1/P2 阻断项与文件行号引用。
  - [ ] 前端工作台接入评审面板，支持查看对抗结论、一键转返工或放行合入。

---

## 三、阶段 B：开源架构基座与发布就绪（阶段 A 完成后启动）

### `v0.4.0` — 各端 CLI 彻底解耦与插件化适配

- [ ] **B1. 各端 CLI 彻底解耦与插件化适配（开源必需）**
  - [ ] 抽象统一 `CliAdapter` 接口（`discover` / `build_argv` / `parse_stream_event` / `health_check` / `capabilities`）与注册表，内置适配器（Codex / Antigravity / OpenCode / Kimi Code / Z-Code / DSH / Claude Code / Gemini CLI 等）按独立模块拆出。
  - [ ] 支持声明式用户配置（`~/.teamup/hosts.json` 或环境变量）覆盖路径、新增自定义 CLI 端与主控候选，彻底剥离个人 Windows 路径硬编码与固定角色枚举。
  - [ ] 额度桥（`quota_bridge.py`）改为可选 Provider 插件（无 `cc-switch` 也可开箱降级运行）。
  - [ ] 前端所有角色名称、模型胶囊、主控选择与成员抽屉完全由 `/api/hosts` 动态元数据驱动。

### `v0.5.0` / `v1.0.0` — 开源发布就绪

- [ ] **B2. 历史遗留代码瘦身**
  - [ ] 清理仓库内 `v0.3.x` 已不再依赖的旧版 R1–R10 / V2.4.2 SCM 服务壳、历史单端 Pilot、旧版多套看板、废弃桥接与闭合验收脚本，并对超大文件去重。
- [ ] **B3. 开源文档与契约刷新**
  - [ ] 全面重写 `README.md`、`HOST-MATRIX.md`、`docs/START-STOP.md`、`docs/DESIGN.md` 为 `v0.3.x`/`v0.4.0` 插件化架构口径，补充 5 分钟上手与自定义 CLI 适配器接入指南。
- [ ] **B4. 跨平台基础兼容（macOS / Linux）**
  - [ ] 补齐 `headless_job.py`、`runtime.py` 的 POSIX 进程组强杀、非 Windows 路径发现与 macOS/Linux 启停入口。

---

## 四、按需演进（阶段 A、B 之后）

- [ ] **C1. 工作台运维能力补齐**：`providerSwitch`（在线切换单端上游 Provider）、`notifySinks`（长任务完成/阻断桌面或 Webhook 通知）。*（注：`approvalFocus` 已在 `v0.3.0+` 内联至工作台 `workbench_inline_v030`，不再单建独立审批台。）*
- [ ] **C2. MicroVM / 强隔离执行运行时**：基于 `src/teamupd/runtime.py` 预留的 `RuntimeAdapter` / `MicroVMRuntime` 契约，按需接入 Docker `sbx` / WSL2 / 容器级强隔离运行时。
