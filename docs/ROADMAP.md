# Team Up Roadmap（单一真相页）

> **维护规则**：本文件是 Team Up 路线图与版本进度的唯一真相页。每次发版（`v0.3.x` / `v0.4.x` / `v1.0.0`）同步勾选已完成项并更新版本锚点；禁止在多处复制待办台账。
>
> **现网基线**：`v0.4.0`（tag `refs/tags/v0.4.0`，代码基线 `4588ff1`，最后同步日期：2026-12-13）
> **推进总路线（已拍板）**：**阶段 A（`v0.3.3`–`v0.3.4`）与 `v0.4.0`（B1 CLI 解耦）已完成 → 推进 `v0.5.0`（B2–B4 开源瘦身/文档/跨平台）与已选稿 `U1`（工作台交互与布局升级）**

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
- [x] **`v0.3.4`**（`refs/tags/v0.3.4` / `799b6ac`）
  - **A3. 只读多端对抗评审会（`reviewCommittee`）**：复用句柄绑定 Authenticode + 隔离只读临时目录与 14,000 字总预算脱敏 diff 底座，支持 `committee`（`codex` 正确性/竞态 + `antigravity` 安全/回归并行）与 `advisor` 单端模式；`turbo` 自动合入按 Option A 阈值（≥2 卡 或 ≥3 文件 或 ≥150 行）自动触发合入前门禁并在阻断/无评审端时 fail-closed 暂停合入；`POST /api/reviews/run` 与 `POST /api/reviews/rework` 及人工放行均强绑定 `reviewId + diffFingerprint`（含 `projectId`）并在验收锁与一致 WAL MVCC 读快照下校验；工作台支持结构化 `file:line` 展示、一键转返工（传递重置下游 DAG）与人工复核放行合入。
  - **A4. 轻量浏览器桌面通知（`notifySinks`）**：零外部依赖接入浏览器 `Notification` API，显式开关，仅在后台且任务完成/评审阻断/失败时去重弹窗并写入提醒审计区（支持历史回放与过期事件水位抑制）。
- [x] **`v0.4.0`**（`refs/tags/v0.4.0` / `4588ff1`）
  - **B1. 各端 CLI 彻底解耦与插件化适配**：抽象统一 `CliAdapter` 契约与注册表（`src/teamupd/adapters/`），8 个内置适配器（Codex / Antigravity / OpenCode / Kimi Code / Z-Code / DSH / Claude Code / Gemini CLI）按模块拆出；支持声明式 `~/.teamup/hosts.json` 与环境变量覆盖、新增自定义 CLI 端及主控候选（含 Win32 无重解析句柄安全读盘、保留字防护与世代同步栅栏）；额度桥（`quota_bridge.py`）支持可选 `cc-switch` Provider 与无插件开箱降级；后端调度/认领/讨论/比稿/蓝图与前端工作台（`/api/hosts` 动态驱动角色名、模型胶囊、主控选项、成员抽屉、粘性分离派工/比稿名单预检与禁用成员阻断、Ops `CLI 插件注册表`）全链路解耦。

---

## 二、阶段 B：开源架构基座与发布就绪（进行中）

### `v0.5.0` / `v1.0.0`（下一开发版本）— 开源发布就绪

- [ ] **B2. 历史遗留代码瘦身**
  - [ ] 清理仓库内 `v0.3.x` 已不再依赖的旧版 R1–R10 / V2.4.2 SCM 服务壳、历史单端 Pilot、旧版多套看板、废弃桥接与闭合验收脚本，并对超大文件去重。
- [ ] **B3. 开源文档与契约刷新**
  - [ ] 全面重写 `README.md`、`HOST-MATRIX.md`、`docs/START-STOP.md`、`docs/DESIGN.md` 为 `v0.3.x`/`v0.4.0` 插件化架构口径，补充 5 分钟上手与自定义 CLI 适配器接入指南。
- [ ] **B4. 跨平台基础兼容（macOS / Linux）**
  - [ ] 补齐 `headless_job.py`、`runtime.py` 的 POSIX 进程组强杀、非 Windows 路径发现与 macOS/Linux 启停入口。

---

## 三、已裁剪项说明（奥卡姆剃刀）

- ~~`providerSwitch`（工作台在线切换外部 CLI 上游 Provider）~~：已从路线图移除，上游 Provider 与密钥统一由用户现有 `cc-switch` 管理，Team Up 专注多端熔断与健康路由。
- ~~`MicroVM / 容器级强隔离运行时`~~：已从路线图移除，Team Up 锚定 Orca 同款本机 A 级定位（Git worktree + 写域门禁 + 原生 CLI 只读沙箱），避免破坏本机 CLI 登录与依赖联结。
- ~~独立审批台（`approvalFocus`）~~：已内联至工作台 `workbench_inline_v030`，不再单建独立弹窗服务。

---

## 四、已选稿设计提案（待融合稿落盘后推进研发）

- [ ] **U1. 工作台交互与布局升级（用户已选定「A 为主线、吸收 B 的决策聚焦」，不改动/不锁 B2–B4 版本计划）**
  - **定位与边界**：基于现版增量迭代、暂不重构，完整保留既有 CLI 适配器、SQLite/事件流、项目/会话、模型与成员、比稿、看板/甘特、审批、Diff、统计与通知入口；允许重排布局，深黑与明白双主题同等完整。
  - **协作与决策流**：主控按难度、专长、实时可用性与成本点名，简单需求不开会；参会/执行/复核与比稿/派工名单分离可见，用户指定成员不可用时显式标红阻断、禁止静默增减；成员短结论 + 证据、@ 提问带投递回执、系统事件可折叠；进展同条就地刷新，可逆细节主控收口，目标/费用/数据/发布范围交由用户拍板。
  - **多产物验收与真实缓存账本**：同一任务底座扩展覆盖代码、咨询、调研、文件交付与受控操作，按产物类型验收且无能力显式提示；上下文按角色仅投递必要增量并保留硬约束；遥测逐调用展示真实缓存读取 / 已报总输入、上报覆盖率与未知调用、会话续接与编排传递开销，不以会话复用率冒充缓存命中率。
  - **选稿与融合状态**：共同演示题「新用户第一次打开SampleApp，先试用还是先登录？」，用户已选定「A 为主线、吸收 B 的决策聚焦」，待 Codex 优化融合稿交付后按标准五步研发流推进。
  - **设计归档说明**：联合设计方案与离线演示见归档目录（`TeamUp-Plan.md`、`Demo-A.html`、`Demo-B.html`、`Brief.md`、`AG-Reply.md`）。
