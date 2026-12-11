# Team Up Roadmap（单一真相页）

> **维护规则**：本文件是 Team Up 路线图与版本进度的唯一真相页。每次发版（`v0.3.x` / `v0.4.x` / `v1.0.0`）同步勾选已完成项并更新版本锚点；禁止在多处复制待办台账。
>
> **现网基线**：`v0.3.3`（tag `refs/tags/v0.3.3`，代码基线 `ca91e9f`，最后同步日期：2026-12-12）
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
- [x] **`v0.3.3`**（`refs/tags/v0.3.3` / `ca91e9f`）
  - **跨端只读技术顾问会诊（三级修复漏斗）**：Stage 1 原端热会话自修失败后触发 1 次强端（`codex` / `antigravity`，句柄绑定 Authenticode + OS `WindowsApps` 内核证明）隔离只读临时目录会诊（60s 硬超时、全量脱敏与预算保底 diff、严格 JSON `patch_plan` / `escalate_execution`），喂回原端热 `resumeSessionId` 微修，`advisor_consult` 单列遥测与事件流
  - **基于近 7 天贝叶斯胜率与归一化配额的智能端路由**：`store.role_recent_reliability`（剔除基础设施中断与取消单 + 世代同步缓存）联合 `quota_bridge` 打分并暴露于 `/api/ops/status`
  - **按 `HEAD^{tree}` 缓存的只读 `.teamup/repo-map.md`**：基于 `git ls-tree` 构建、原生验测前自动摘除、纯 Python 无跟随链接安全清理
  - **6 端 JSONL 执行中实时观测上屏**：闭集安全命令摘要、增量 UTF-8 解码、Kimi 多工具去重与 AGY `step_update` 解析，工作台实时动作条与 `advisor_consult` 状态展示

---

## 二、阶段 A：自用极致吞吐、过程透明与质量把关（当前优先）

### `v0.3.4`（当前开发版本）— 只读多端对抗评审会 + 轻量桌面通知

- [ ] **A3. 只读多端对抗评审会（`reviewCommittee`）**
  - [ ] 后端打通 `capabilities.reviewCommittee.wired = True`：复用 `v0.3.3` 句柄绑定 Authenticode + 隔离只读临时目录与全量脱敏 diff 底座，支持 `committee`（2 端并行异构视角：`codex` 正确性/竞态 + `antigravity` 安全/回归）与 `advisor`（单端综合审查）；支持手动随时触发，并在 `turbo` 自动合入模式下对多卡（≥2 卡）或较大改动（≥150 行或 ≥3 文件）自动触发合入前门禁（发现 `blocker` 阻断自动合入并保留在待验收状态）。
  - [ ] 持久化评审结果（绑定提交指纹防陈旧覆盖）与返工意见注入，新增 `POST /api/reviews/run` 与 `POST /api/reviews/rework` 接口。
  - [ ] 前端工作台接通既有审查面板，展示结构化 `blocker`/`concern`/`info` 与 `file:line` 引用，支持一键「按评审意见转返工」与「人工复核放行合入」。
- [ ] **A4. 轻量浏览器桌面通知（`notifySinks`）**
  - [ ] 零外部依赖接入浏览器 `Notification` API：提供显式开关，仅在页面处于后台且任务完成（`accepted`/`ready_to_accept`）、评审阻断或失败时弹系统通知，点击聚焦对应任务并记录至提醒审计区。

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

## 四、已裁剪项说明（奥卡姆剃刀）

- ~~`providerSwitch`（工作台在线切换外部 CLI 上游 Provider）~~：已从路线图移除，上游 Provider 与密钥统一由用户现有 `cc-switch` 管理，Team Up 专注多端熔断与健康路由。
- ~~`MicroVM / 容器级强隔离运行时`~~：已从路线图移除，Team Up 锚定 Orca 同款本机 A 级定位（Git worktree + 写域门禁 + 原生 CLI 只读沙箱），避免破坏本机 CLI 登录与依赖联结。
- ~~独立审批台（`approvalFocus`）~~：已内联至工作台 `workbench_inline_v030`，不再单建独立弹窗服务。
