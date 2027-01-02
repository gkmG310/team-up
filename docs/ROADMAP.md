# Team Up Roadmap（单一真相页）

> **维护规则**：本文件是 Team Up 路线图与版本进度的唯一真相页。每次发版（`v0.3.x` / `v0.4.x` / `v1.0.0`）同步勾选已完成项、**合回 `main` 分支（确保 `main` 始终指向最新已发布稳定版）**、在 `main` 上打 tag 并推送；禁止在多处复制待办台账。
>
> **现网基线**：`v0.9.4`（`main` / `refs/tags/v0.9.4`，最后同步日期：2027-01-02）
> **推进总路线（已拍板 · 全球化本地优先主线）**：**`v0.3.0`–`v0.9.0` 全部主线里程碑已发布；后续按需迭代 `v1.0.0`（长期稳定与生态深化）。**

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
  - **B1. 各端 CLI 彻底解耦与插件化适配**：抽象统一 `CliAdapter` 契约与注册表（`src/teamupd/adapters/`），8 个内置适配器（现行 `MITNC-1.0` 矩阵：Codex / Antigravity / OpenCode / Kimi Code / Z-Code / DSH / CodeBuddy / Gemini CLI）；支持声明式 `~/.teamup/hosts.json` 与环境变量覆盖、新增自定义 CLI 端及主控候选（含 Win32 无重解析句柄安全读盘、保留字防护与世代同步栅栏）；额度桥（`quota_bridge.py`）支持可选 `cc-switch` Provider 与无插件开箱降级；后端调度/认领/讨论/比稿/蓝图与前端工作台（`/api/hosts` 动态驱动角色名、模型胶囊、主控选项、成员抽屉、粘性分离派工/比稿名单预检与禁用成员阻断、Ops `CLI 插件注册表`）全链路解耦。
- [x] **`v0.5.0`**（`refs/tags/v0.5.0` / `fcc5bdf`）
  - **B2. 历史遗留代码瘦身**：清理旧版 R1–R10 / V2.4.2 归档清单、旧安装包、历史单端 fixtures、旧 KimiWork 插件壳与废弃脚本（移除 66 项旧资产，保留现行 `src/teamupd/`、`src/trisession/` 与 `window/kimi_vendor/` 底座）。
  - **B3. 源码开放文档与契约刷新**：重写 `README.md`、`HOST-MATRIX.md`、`docs/START-STOP.md`、`docs/DESIGN.md`、`docs/SECURITY.md` 与 `THIRD_PARTY_NOTICES.md` 对齐 `v0.5.0` 插件化多端架构与 5 分钟上手指南。
  - **B4. 跨平台基础兼容（macOS / Linux）**：补齐 `headless_job.py` / `runtime.py` / `scheduler.py` / `store.py` / `daemon.py` 的 POSIX 隔离进程组生命周期、启动前原子 `launching` 登记、取消/重派/返工原事务原子排空持锁与单调 `drained` 对称 CAS、旧 `v0.4.0` 升级库未证实排空取消行保护（零盲杀）、分批重启逐路径幂等回收，以及纯 LF `scripts/start_teamupd.sh` / `scripts/stop_teamupd.sh`（支持 Linux `NULARGV:` 无损解析与 macOS `ps` 引号/空格路径精确匹配）。
- [x] **`v0.6.0`**（`refs/tags/v0.6.0` / U1 Slice 1 `89947aa` + Slice 2 `47de739`）
  - **U1 Slice 1（Codex R3 APPROVED）**：以 `TeamUp-U1.html` 为唯一交互基准，完成三区布局、250px 常驻项目/会话管理栏、双 7px 独立可拖动分隔条（指针/键盘/双击重置/折叠与窄屏还原）、深黑与明白双主题 A11y 对比度、完整保留现版实时多卡看板/甘特图/动效与切会话内存态草稿/滚动锚点保持。
  - **U1 Slice 2（Codex R7 APPROVED）**：短群聊决策聚焦与 `/conclusions` 投影、零模型调用进展简报、预览与拍板分离；`@mention` 真实投递回执与 Win32 结构化命令行原子送达、系统/进度事件折叠与就地刷新；多产物验收扩展（`code` / `consult` / `research` / `file` / `controlled_op` 逐卡回读乐观锁 `readbackRev` 与双窗口 409/SSE 无刷新恢复）；真实逐调用缓存账本（`已知缓存读取 / 已知总输入`、未知不计分母、Decimal 微额费用、同轮部分报费与纯汇总轮次去重排他）。
- [x] **`v0.6.1`**（`refs/tags/v0.6.1` / `feat/u1-visual-v061` `599b2e2`，Codex R5 APPROVED）
  - **U1 视觉外壳全面对齐 `TeamUp-U1.html`（`U1-Light` / `U1-Kanban`）**：左侧栏顺序对齐（`项目` 与 `历史与归档` 上移、`工作台` 下沉 + `我的空间` 页脚）、中栏轻量面包屑与醒目任务标题/实时真实成员头像/丝带空态/紧致单卡输入区、右栏四标签工作区（`成果` / `看板` / `甘特图` / `改动`）与 20px 圆角舞台框架、底部 4 阶段条（`拍板 — 执行 — 复核 — 验收`）与真实逐调用缓存命中率环。
  - **边界加固**：跨端 `artifact_accepted` 严格项目+任务归属同步与防误弹守卫、同卡换人返工/同人重试/返工排队成果按轮次隔离、真实 `worker_handback` 占位统一识别与完整路径文件去重、窄中栏（`@container chat-pane <= 400px`）与短屏（`<= 780px`）双开简报+拍板纵向预算自适应、甘特图来源筛选与统计同步。
- [x] **`v0.6.2`**（`refs/tags/v0.6.2` / `release/v0.6.2` `6051443`，Codex R3 APPROVED）
  - **适配器驱动的只读启动目录隔离（根治 DSH 撞目标仓库 `.env` 秒崩与业务 Key 串味）**：`CliAdapter` 新增 `needs_clean_launch_cwd(workspace, *, read_only=False)` 通用钩子与 `build_argv(..., read_only=False)`（9 端 LSP 对齐 + 旧插件签名兼容）；`DshAdapter` 在只读任务（`consult` / `research`）无条件使用空临时目录作启动 `cwd` + 原生 `--permission-mode read-only` + `--add-dir <resolved_workspace>`，消灭 `.env` TOCTOU 窗口且写卡（`code`/`file`/`controlled_op`）行为不变。
  - **安全与边界加固**：`workers.py` 注入与抬头一致的 `[隔离启动目录锚点]`（自动附带仓库内非逃逸 `AGENTS.md` 路径，对 ASCII 控制符/DEL 及 Unicode 分行符 `U+0085`/`U+2028`/`U+2029` 采用可逆 ASCII JSON 转义）；Win32 30k 命令行预算改按 UTF-16 码元计量（防非 BMP 字符触发 `WinError 206`）；临时目录采用 `safe_remove_tree_no_follow` 无跟随清理，`JobDrainUnverified` 冻结保留，重启恢复与在线 `retry_card`/`cancel`/`rework` 共用 `drain_orphaned_dispatch_process` 物理排空后回收。
- [x] **`v0.6.3`**（`refs/tags/v0.6.3` / `release/v0.6.3` `101d2f3`，Codex R13 APPROVED `02db10a`）
  - **精准报错分类、脱敏与遥测断点重构**：新增 `headless_quota_exceeded` / `headless_auth_failed` 精确分类、真实 `timeoutSeconds` 展示、单行脱敏 `errorDetail`（含统一流帧解析 `_iter_stream_frames`、跨帧 PEM 脱敏与真 `O(1)` 栈深 `_OversizedJsonTracker`）；`telemetry.py` 独立拆分额度限流/认证失效/守卫门禁断点、全量中文主因与历史 `headless_stalled` 429 归因。
  - **单端 4 并发 / 全局 12 并发**：同端可跨独立 worktree 并行承接最多 4 张卡片，闲端优先均衡调度，保留 `runningRoles` 多槽聚合向后兼容、`drainHeld` 全局+单端槽位记账与 `_publish_rev` 栅栏。
  - **活动感知软超时 + 活跃顺延（Option A）与 480s 静默看门狗**：覆盖写代码与只读对抗性审查（`consult`/`research`）全链路；软超时后若仍在吐字/调工具/有 CPU 活动则自动顺延（最多 `+15 分钟`、总硬顶 `<=45 分钟`，顺延期内 `90s` 静默即切，统一 AGY 内外层硬截止预算与 Windows 定时门禁），默认静默看门狗由 `300s` 提升至 `480s`。
  - **现网断点根因闭环与技术债清零**：Z-Code / 通用 429 长退避（`>=60s`）权威单对象早停（成功终帧撤销、双流终态错误与纯文本 HTTP 5xx 优先于短退避兜底、Z-Code 失败 `result` 5 秒收尾计时）；非零退出带改动时走客观 `verifyCommands` 兜底验收或热交接（保留 `detach_repo_map` 清理门禁与真实退出码/来源留痕）；彻底关闭 `prepare_worktree` 返回前取消路径补记与建树失败清理技术债。
- [x] **`v0.6.4`**（`refs/tags/v0.6.4` / `main` `5055dff`，Codex R3 APPROVED `fd0576f`）
  - **守护进程级原生系统提示音（Plan A）**：新增零依赖异步非阻塞 `src/teamupd/sound_notify.py` 挂接 `TeamUpApp._on_store_event`，在工作台未打开或最小化时也能原生播报——进入待合并验收（`ready_to_accept`）播放 `SystemAsterisk`（`ready`），整单失败 / `strict` 待批准 / 评审阻断（`review_blocked`）/ Turbo 自动合入冲突（`autoAcceptError`）播放 `SystemExclamation`（`attention`），其余事件静默。
  - **防抖、节流与优先级保护**：单后台守护线程单槽播放，支持 `3.0s` 同任务同类冷却、`0.8s` 全局最小间隔、已消费 `ready` 后短窗内 `attention` 自动延迟至剩余间隔补播（无需第三条事件）、待播 `attention` 防 `ready` 覆盖、`close()` 即时唤醒丢弃及 `TEAMUP_SOUND_NOTIFY=0` 开关；`TeamUpApp` 默认 `sound_notifier=None` 保持单测完全静默。
- [x] **`v0.6.5`**（`refs/tags/v0.6.5` / `main`，Codex R2 APPROVED `7d464df`）
  - **OpenCode Desktop `v2.6.1+` Windows CLI 探测热修**：`OpenCodeAdapter.discover_exe` 新增优先探测 `%LOCALAPPDATA%\Programs\ai.opencode.desktop\opencode-cli.exe`（新版安装位置，仅接受绝对 `LOCALAPPDATA` 路径），保留 `.opencode/bin/opencode.exe` 最高优先级及旧版 `resources/opencode-cli.exe` 回退，修复 OpenCode Desktop 自动升级后掉线问题。
  - **双语源码开放主页刷新**：新增 `README.md` / `README.en.md` 与 `2x` HiDPI 脱敏工作台截图（默认欢迎页、多端并行看板、独立对抗审查），同步文档版本锚点测试。
- [x] **`v0.6.6`**（`refs/tags/v0.6.6` / `main`，Codex R4 APPROVED `c841dc1`）
  - **Kimi Official 凭据续期独立解耦并恢复工作台按钮**：新增 `src/teamupd/kimi_auth.py`（`KimiRenewalManager` + 防钓鱼 `LoginCapture`）与独立能力位 `capabilities.kimiRenewal`（保持 `providerSwitch.wired = false` 不复活历史弹窗），基于 `AdapterRegistry` 解析本机 Kimi CLI、最小安全环境变量白名单与 `kimi_renewal.py` NTFS 事务 CAS 原子提交，接入 `GET/POST /api/ops/credential-dialog`、纯只读 `GET /api/quota-pools` 状态透出与 `POST /api/quota-pools/refresh` 自动续期（支持 `credential_rejected_401` 强制刷新与 90s 冷却），恢复工作台 Kimi Official 卡片「立即续期」与「换号 / 重新登录」两步设备码授权闭环。
- [x] **`v0.7.0`**（`refs/tags/v0.7.0` / `main`，Codex R5 APPROVED `9f966b2`）
  - **E1. 守护进程无中断优雅换版、隔离快照崩溃自回滚与登录 `PATH` 同步**：新增 `src/teamupd/env_sync.py`（Windows 注册表 + POSIX 登录 shell 哨兵隔离 `PATH` 同步与安全消毒）与 `src/teamupd/reloader.py`（`data/releases/last-good/` 54 项完整运行时传递依赖 + 隔离可导入校验 + 跨进程锁原子晋升与中断对账 + 独立脱离监督器连续失败自动回滚不改动用户仓库）；打通 `scheduler.py` 受管准入挂起/原子认领预留/外部审查与 Kimi 续期准入关闭、`daemon.py` 受管启动验收握手与 POSIX `SIGHUP` 异步管道、`server.py` 单调代次排空状态机与 `GET /api/ops/upgrade-status` + `POST /api/ops/drain` + `POST /api/ops/reload-accept`、`teamup reload --wait` 钉死会话严格终态校验与工作台 Ops 换版状态/按钮/有界轮询。
  - **Team Up 专属柔和和弦提示音**：改造 `src/teamupd/sound_notify.py`，以纯标准库内存合成 22050 Hz 16-bit PCM WAV（有界两槽缓存、后台线程 `SND_MEMORY | SND_NODEFAULT` 同步播放）替代 Windows 默认系统提示音（`ready` 轻快上行大三和弦 C5→E5→G5、`attention` 温暖双拍下行 D5→A4），一眼听出是 Team Up 任务事件。
- [x] **`v0.7.1`**（`refs/tags/v0.7.1` / `main`，Codex R13 APPROVED `54bef3f`）
  - **E2. 仓库防腐烂门禁、垂线架构地图、环境清洗与模块化拆分**：新增 `scripts/repo_hygiene_check.py` 六项静态门禁（文档死链含嵌套徽章、中英文 README 版本一致、无主文档、AI 波次噪音注释、Windows `CREATE_NO_WINDOW` 严格 AST 校验、`reloader.REQUIRED_SNAPSHOT_FILES` 传递依赖与未解析本地导入校验）、`docs/architecture.md` 与 `docs/DESLOP_CHECKLIST.md`；在守护进程启动、`adapters/base.py` 与 `workers.py` 全路径统一剥离父级 Agent 会话环境变量与 `TEAMUP_CLI_TOKEN`；完成 `store.py`→`store_telemetry.py`、`workers.py`→`worker_stream.py` 零破坏拆分与兼容重导出。
  - **E3. SSE 零丢帧水位接缝、取消双事实围栏与写操作幂等**：新增 `window/kimi_vendor/workbench-sse.js` 并接入 `workbench.js`（先订阅缓冲→独立分页游标拉历史→仅在完整分页后提交 `seq > H` 水位、硬上限溢出恢复期间保持同步缓冲、服务端世代切换重置轮询游标、历史 `approval_decided` 合并刷新）；后端 `/api/events` 返回精确 `page_cursor` + `hasMore`；`scheduler.py` 补齐 `dispatchId` 取消围栏覆盖进度、落盘、验证、提交、熔断记账与 Turbo 自动合入；`server.py`/`store.py` 实现带令牌写操作输入指纹去重（在途项免驱逐、满载 503 背压、等待超时 409）与 `retry_card` 事务内 `expected_dispatch_id` 409 校验。
  - **E5. 守护进程防休眠与睡醒看门狗宽限（`Keep Awake` + `Wake Grace`）**：新增 `src/teamupd/keep_awake.py`（Windows 专用线程 `SetThreadExecutionState` 接电防休眠且释放失败自动重试、macOS `caffeinate -i` 意外退出自动回收重建、Linux 优雅降级，支持 Ops 状态透出与无丢唤醒请求序号校验）及 `WakeJumpDetector`（墙钟与单调时钟跳变检测 + 有界总宽限预算），接入 `src/trisession/headless_job.py`（120s 睡醒宽限与有界硬上限封顶）。
- [x] **`v0.7.2`**（`refs/tags/v0.7.2` / `main`，Codex Desktop R2 APPROVED `434f1af`）
  - **E4. 跨端交接与评审「首行结论 + 按需展开」上下文预算协议**：新增 `src/teamupd/context_budget.py` 并接入 `review_committee.py`、`advisor.py`、`scheduler.py`、`server.py` 与 `teamup task inspect [--full]`；真实 `get_run_inspect()` 默认有界压缩（保留最新 dispatch 裁剪日志尾与 `verifyFailure`，顶层/单卡首行提取失败根因含 `failed_exhausted`）且 `--full` 完整展开，走 `/api/cli/tasks?inspect=1` 保持 CLI 鉴权与跨版滚动兼容；`scheduler.py` 热交接 diff 采用换行与 PEM 边界安全的预脱敏上限截断（防大 diff 脱敏卡死与跨边界密钥半截泄漏）。
  - **E6. `teamup --skill` 版本绑定派单规范与 CLI 最低版本门禁**：仓库根目录单一真相源 `SKILL.md`（同步随 `reloader.py` 打入 `releases/last-good/` 回滚快照），`teamup --skill` 离线零守护进程直出并结构化报错；新增 `src/teamupd/cli_versions.py` 内置 `CLI_MIN_VERSIONS` 与安全缓存真实版本探测（严格核验退出码 0、脚本与 `.asar` stat 纳入缓存键、失败/超时不缓存、`ZCode`/`DSH` 走 `ELECTRON_RUN_AS_NODE=1` 绝不误拉 GUI），`local`/`unverified` 不误伤，过旧 CLI 在 `teamup status`、调度认领（`cli_version_outdated`）与 Ops 面板标红拦截并给升级命令。
  - **E7. 一键隔离沙箱预览与标准化 UI 验收截图**：新增 `scripts/preview_sandbox.py`（只读 `VACUUM INTO` + 无 `-shm` WAL 副本回退 + 单事务精确脱敏与 `VACUUM` + 随机端口）与 `TEAMUP_SANDBOX=1` 硬隔离（跳过 Windows 单实例互斥锁/实机 CLI 会话发布/旧库导入/外部配额探测/宿主机 `git` 与写操作，所有写入与 `/api/diff`、`/api/cli/export` 返回 HTTP 403 `sandbox_read_only` 且关闭连接）；新增 `scripts/ui_snapshot.py`（白名单主题校验、安全路径编码、`networkidle` 回退与失败退出码、XSS 安全改前改后拼图）与 `docs/UI_CHECKLIST.md`。
  - **E8. 只读内外部故障指纹归并与慢操作观测**：新增 `src/teamupd/diagnostics.py`（纯内存有界 128 指纹 LRU + 最近 5 次脱敏现场 + 64 条慢操作环形缓冲与 p95，零自动改代码自修），接入 `store.py`、`scheduler.py`、`server.py`（`GET /api/ops/diagnostics` 与 `/api/ops/status`，`parse_request()` 计时排除 Keep-Alive 空闲与 SSE 流、`request_queue_size = 64`）及工作台 Ops 只读诊断展示。
- [x] **`v0.7.3`**（`refs/tags/v0.7.3` / `main`，Codex Desktop R6 APPROVED `bbf9f81`）
  - **严格按端显式路由的桌面端 MCP 拉单桥（`src/teamupd/mcp_bridge.py` + `store.requeue_undelivered_dispatch`）**：仅认领 `eligibleRoles` 显式指派给绑定角色（默认 `kimiwork`，可选 `TEAMUP_MCP_PULL_ROLES` 严禁覆盖内建/已注册无头端）的卡片，默认池绝不含 `kimiwork`；支持 Option A 原地热自修（保留 worktree/挂载/续约，最多 3 次提交）、多条顺序 `verifyCommands` 共享总预算（540s < 客户端 630s < 插件 660s）、三态取消查询防误删、未交付待核实领单原子撤回（保留已取消终态、清理受阻时保留旧 `dispatches.worktree_path` 供终态/重启 GC 补偿、不破坏已交付 `controlled_op` 回读硬门禁）、指数退避持久化待结算队列、Turbo 合入与取消落账排空占位、持锁准入过期门禁与 HTTP 严格布尔参数校验。
  - **纯标准库零依赖 Stdio MCP 看门狗服务端（`src/teamupd/mcp_worker.py`）**：支持 NDJSON / `Content-Length` 双帧自适应、`/api/cli/proof` HMAC 挑战握手与热重载前自动重连（已发非幂等 POST 禁重放），内置 `teamup_wait_for_card`（无单零 Token 空转）、`teamup_list_cards`、`teamup_heartbeat`、`teamup_submit_card`、`teamup_release_card`，随 `reloader.py` 一并纳入 `releases/last-good/` 回滚快照。
  - **Kimi Work 原生插件包、一键渲染安装器与 Allegretto 订阅入口恢复**：新增 `plugins/kimiwork-teamup/kimi.plugin.json`（含 `toolTimeoutMs: 660000`）、`plugins/kimiwork-teamup/skills/teamup-watchdog/SKILL.md`（支持 `<WORKER_ROLE>` 同步渲染、按 `artifactType` 区分工作目录、遵守 `confirmedDecisions`/`issueVersion`/`artifactSpec` 及 `automation` 5–10 分钟接力提示词）与 `scripts/install_kimiwork_plugin.py`（防 symlink/NTFS 重解析点写入）；恢复工作台 Kimi Work 额度卡无条件安全外链「查看官方订阅页」（`https://www.kimi.com/settings/subscription`）并在 Ops 面板展示 `hosts.kimiwork.mcp` 实时看门狗状态。
  - **发版后热修（`57e0374` / `f6a15d0` / `76ee52e`）**：Kimi Work 插件改用 bare PATH `python`/`python3` 并显式声明 `"deferred": false` 消除 `select_tools` 循环（现网 16/16 实单通过）；Antigravity 模型探测改为动态解析 `agy models` 全部 `<id>\t<displayName>` 家族与档位（自动接入 `Gemini Helium` 及未来新模型），并补齐 `none|minimal|xhigh` 正则与前端锁滑块保护。
- [x] **`v0.8.0`**（`refs/tags/v0.8.0` / `fdc5d54`，控制面信号保真 · Control-Plane Signal Fidelity）
  - **守护进程非阻塞、500 堆栈与 BOM 防护**：`model_probe.py` 引入 `teamup-agy-models-*` 临时目录 best-effort 清理、`stale-while-revalidate` 异步后台刷新（健康 TTL 300s / 过期 15s，锁内零子进程 I/O）及 `_clean_agy_label()` 过滤 `\ufeff` BOM；`server.py` 为 HTTP 5xx 补齐紧凑脱敏 `stackFrames` 写入 `diagnostics`。
  - **精确失败归因、`errorDetail` 去噪与活跃顺延修复**：`_cli_failure` 优先扫描 `stderr_tail`、整段剥离 `<think>` 推理块（`strip_think_tags()`）、过滤 diff/代码碎片，精准识别 `headless_provider_turn_failed` 并在 `<30s` 快速崩溃时计入熔断；`headless_job.py` 移除短超时首进宽限的 `min(60.0, idle)` 硬钳制，恢复 `180s` 慢思考任务活跃顺延并仅在真正进入顺延后透传 `extendedSec`。
  - **只读误派非阻塞强提醒与只读超时兜底回收**：Option A——当 `artifactType="code"` 携带明显只读审查意图时，`--dry-run` 与正式派单均返回非阻塞 `warnings`；`consult`/`research` 支持只读焦点 `paths` 并存并在 `headless_timed_out`/`headless_stalled` 且已有 `>=200` 字有效正文时兜底回收（标记 `salvaged=True` 与截断复核提示），绝不对写卡放宽。
  - **全端 Token/缓存精确解析与 Kimi Work 可观测**：扩展 `adapters/base.py` 解析 OpenCode `step_finish`、DSH/Z-Code camelCase `usage`（按 `totalTokens` 数学校验是否含缓存）与 Antigravity `result.usage.cache_read_tokens`，坚守未知不造假原则；`mcp_bridge.py` 结合 `active_leases > 0` 诚实反映在线态、异步节流采样 `code` worktree 进度，并支持 `teamup_submit_card` 上报可选 `model` / `usage`。
- [x] **`v0.8.1`**（`refs/tags/v0.8.1` / `6f5011a`，只读 Turbo 自动结单与审批弹窗持久关闭）
  - **后端 `consult`/`research` Turbo 自动验收**：写事务内逐卡绑定 `(attempt, dispatch_id)`、`approval_mode=='turbo'`、`pendingDecisions` 为空及 `delivery_json`/`stats_json` 均非 `salvaged`；拒绝空输出占位文案；`research` 严格离线校验 worker 来源 URL（防截断/内部标记污染、非法 IPv4、`/..` / 编码穿越与盘根，剥离前先解码校验 `file://` 的 `.` 与 `:`，保留成对括号与 `%20` 空格）。
  - **前端审批弹窗关闭状态持久化**：`high-il-pending` 主动关闭按 `${ref}:${phase}:${attemptSig}` 存入 `localStorage`（上限 64 LRU），读改写防双窗互盖并监听 `storage` 同步；手动打开与重跑 `attempt` 变更仍正常弹窗。
- [x] **`v0.8.2`**（`release/v0.8.2`，Gemini Web 远程 MCP 网关 · `geminiweb`）
  - **新增 `geminiweb` 一等远程 MCP 执行端**：`ALL_ROLES` / `_DEFAULT_PULL_ROLES` / `/api/ops/status` `hosts.geminiweb` / `_build_binding_sessions` / 工作台 UI 全链路接入（含 Gemini 四角星图标、官方额度页 `https://gemini.google.com/usage`、`docs/GEMINI-WEB-MCP.md` 与 `SKILL.md` 对齐）。
  - **零依赖 Streamable HTTP + OAuth 2.0 PKCE 远程网关（`src/teamupd/mcp_remote.py`）**：面向 Tailscale Funnel（`127.0.0.1:8767`），支持 RFC 9728 / RFC 8414 发现、Google 域受限 DCR、PBKDF2-HMAC-SHA256 哈希凭据/PIN + 失败锁定、单次授权码与轮换刷新令牌、`init` / `revoke` / `serve` 运维命令，及 10×10 多项目并发调度、Docker 隔离验证有界槽位（4 槽）、2 MiB `replace` 编辑上限与租期预留/绝对截止点保护。
  - **沙箱化工作区工具闭环（9 个工具）**：新增 `/api/mcp/worker/fs/list|read|edit|verify`（锁死 `worktreePath` + `paths`、拦截 `.git`/`.env`/密钥/符号链接、`verify` 仅跑卡片预设命令）及 `wait_for_card(timeout_sec=0)` 无单秒退模式。
- [x] **`v0.8.3`**（`refs/tags/v0.8.3` / `d833a4f`，CodeBuddy 适配 / Gemini Skill / PR SHA 去重账本库 / L1–L4 证据门禁库）
  - **新增 `codebuddy` 可选 CLI 适配器（`src/teamupd/adapters/codebuddy.py`）**：接入 `AdapterRegistry`、`cli_versions.py` 与 `model_probe.py` 动态读取本地配置（保持核心内置角色不变），补齐子进程隔离、符号链接/重解析点拦截、option 注入防护与 `session_id` / `error_*` 解析。
  - **Gemini Web 可复用技能模板与文档对齐（`plugins/geminiweb-skill/SKILL.md` + `docs/GEMINI-WEB-MCP.md`）**：明确 9 工具签名、并发上限与非 `code` 卡的 MCP 403 限制，随动态常量校验单测闭环。
  - **GitHub PR 按 SHA 去重审校可复用模块（`src/teamupd/pr_review_loop.py`：`PrReviewLedger` / `fetch_pr_metadata`）**：在 `v0.8.3` 中以已单测覆盖的可复用库/模块能力交付（SQLite 账本支持 40 位 SHA 精确去重与短 SHA 前缀歧义拦截、`BEGIN IMMEDIATE` 原子认领与终态防覆盖、`gh` 元数据脱敏校验），尚未接入现网自动 PR 审校触发主路径。
  - **L1–L4 分级证据门禁可复用模块**。在已有静态检查通过的前提下，L2 要求测试正常结束、至少一项通过，且没有失败、错误或意外成功。测试全部跳过、只有日志、缺少结果或运行中断时显示“没法确认”。失败与没法确认均不能升级到 L2。实机验证和终审不能跳级。
    - 仅限受信任的本地 Python 测试。调用 `teamupd.evidence_gates.run_python_test_check` 运行 unittest 或 pytest，将返回对象直接交给 `teamupd.artifacts.evaluate_artifact_evidence(checks=...)`。逐次结果见 `details.testResults`。复制出的字典、历史日志、其他工具的退出码均不能证明单测通过。
    - 本版提供库能力，尚未接入现网自动强制放行门禁主路径。保留旧任务。其他框架、容器内的结果传递和工作台展示需分别接入。
- [x] **`v0.8.4`**（`refs/tags/v0.8.4`，私有 HTTPS + 移动端 PWA + 飞书长连接机器人 + 现网防漏单与稳健性加固）
  - **Tailscale Serve 私有 HTTPS 与移动端 PWA**：纯私有 `tailscale serve` HTTPS + 非回环配对 PIN / `HttpOnly` Cookie / Origin 门禁，配套移动端底部 4 Tab PWA（`/api/*` 严禁缓存）与飞书自建应用出站 WebSocket 长连接推卡及双向指令。
  - **评审会、预检与写域诊断加固**：评审会单审超时降级与角色冷却熔断、`geminiweb` 派单前预检（脱敏/`git` 镜像检查）与可选 Python+Git 隔离验测镜像、`headless_write_scope_mismatch` 结构化归因（含行尾变更与 worker/verify 阶段区分）。
  - **防漏单一步等待与终态主动通知**：支持 `teamup dispatch --wait` 一步派单并默认同步等待至 `collect_ready`（可配 `--wait-until terminal` 等待终态），以及按数据库默认配置与任务级 CLI 参数（`--notify-url` / `--notify-bridge-alias`）触发的守护进程终态主动通知回调（SSRF 加固 Webhook / 飞书与本地桥接）。
- [x] **`v0.8.5`**（`refs/tags/v0.8.5`，苹果风 Stack-Glass 分层工作台 + 飞书任务卡人话重构 + 全自动推进 + 零刷新平滑 SSE + P0 Badcase 根治 + CodeBuddy 推理等级解锁 + 慢网/移动首屏 ETag 304 秒开）
  - **Apple Stack-Glass 分层工作台与交互全量无损**：保留双色极光底与空态流光丝带，引入三层空间收束（Layer 2 五标签抽屉：`成员与额度 / 用量与缓存 / 任务管理 / 手机与飞书 / 系统`）、统一 `linear()` 弹簧动效与严格 CSP；完整保留 `缓存` 原名、左栏悬停 `⋯` 与右键任务/项目管理菜单，并移除左栏内嵌已归档折叠组。
  - **全自动默认推进与飞书人话任务卡**：默认启用 `turbo` 尽量自动推进；飞书卡片重构为 `[状态] 项目名 · 任务标题` 与人话目标/参与者/改动摘要/结论（任务号下沉页脚、过滤内部枚举），自动验收合入时抑制 `[待验收]` 重复推卡与二次提示音，合并冲突/异常稳定告警。
  - **零刷新平滑 SSE 与慢网/移动首屏提速**：SSE 服务端推送可见 `event: keepalive`，前端解除永久断连锁并支持指数退避、45s 心跳看门狗与切屏静默回补；静态资产启用内容哈希 ETag + `Cache-Control: no-cache`（304 零字节秒开，排除 `sw.js`/`remote-pair.html`）、`/snapshot.js` 启用 gzip 压缩，并新增零内联脚本的苹果风启动进度条 `#v5-boot-loader`。
  - **P0 Badcase 根治与 CodeBuddy `--effort` 解锁**：worktree 签出与越界修复强制 LF、自动清理良性行尾/验测阶段越界漂移、严格归一远程 MCP 失败 `reason_code` 并在环境受阻时自动换端；解锁 `CodeBuddyAdapter` 与 `model_probe` 六档推理等级（`minimal/low/medium/high/xhigh/max`）。
  - **发版后增补（`v0.8.5.1` / `refs/tags/v0.8.5.1`）**：新增项目文件夹归档与一键恢复（`projects.deleted` 事务原子迁移、旧已删文件夹不回魂、左栏隐藏且任务不散落、二级抽屉「任务管理」新增「已归档项目」卡片、保护 `proj-default` 与拦截进行中/待验收任务）。
- [x] **`v0.8.6`**（`refs/tags/v0.8.6`，全球开箱与传播破冰版 · 10 秒一键安装 + EN/ZH 双语工作台与纯英文截图 + Gemini Web 2 分钟向导）
  - **10 秒一键安装与零依赖打包**：新增 `pyproject.toml`（零运行时外部依赖、`package-data` + `data-files` 完整打包前端/CLI/`SKILL.md`）、`src/teamupd/cli_entry.py`、`resolve_runtime_root()` 与跨平台单行安装脚本 `scripts/install.sh` / `scripts/install.ps1`（防 git 选项注入、兼容默认 PowerShell 执行策略），支持 `uvx` / `pipx` / 单行脚本秒级开箱。
  - **工作台 EN/ZH 双语 i18n 与纯英文视觉资产**：新增严格 CSP 零内联脚本 `window/kimi_vendor/i18n.js`（支持 `?lang=en|zh`、浏览器语言自动探测、系统页分段切换、无损双向还原与代码/用户内容保护，纳入 `remote_access.PUBLIC_SHELL_PATHS`、`sw.js` 与 `reloader.REQUIRED_SNAPSHOT_FILES`）；为 `README.en.md` 配备全套纯英文 2x HiDPI 截图（`docs/assets/en/`）。
  - **Gemini Web 2 分钟一键向导**：新增 `src/teamupd/remote_mcp_setup.py` 并接线至 `teamup remote-mcp setup`（离线免守护进程可用），自动探测 Tailscale Funnel、真实 `remote-mcp-auth.json`、`TEAMUP_DOCKER_VERIFY_IMAGE` 与回环网关，零密钥泄漏输出下一步命令与中英双语粘贴指南。
- [x] **`v0.8.7`**（`refs/tags/v0.8.7`，海外交付闭环 + 重度内核提速与单位成本账本 · Global Workflow & Power-User Core）
  - **GitHub PR 原生交付 + SHA 去重审校与 L0–L4 证据主路径接线**：新增 `src/teamupd/github_pr.py`（严格分支防注入、`stdin --body-file -` 脱敏防命令行拼接、新建/更新已有 open PR、`run_deduped_pr_review` 只读去重预检与终态安全回写），接线至 `POST /api/tasks/<ref>/create-pr`、`POST /api/ops/pr-review`（本机/CLI 鉴权护栏）、`teamup task create-pr`、`teamup pr review` 与工作台 `创建 PR` 按钮；`artifacts.summarize_run_evidence` 严格 fail-closed 接入 `build_snapshot()` 与工作台 `.evidence-tier-pill` 徽章。
  - **Slack Block Kit / Discord Embed 人话卡 + ACP 通用协议适配器**：`notify_hooks.py` 自动识别 Slack/Discord Webhook 输出防注入人话卡片（Slack `mrkdwn` 转义、Discord `allowed_mentions: {"parse": []}`、NUL 先剥离再脱敏、NAT64 `64:ff9b::/96` SSRF 拒绝）；新增 `src/teamupd/adapters/acp.py` 与 `hosts.json` `protocol: "acp"` 声明式加载（JSON-RPC 2.0 帧构造与归一化解析）。
  - **重度内核提速、MCP 批量读/条件写与单位成本账本**：修复 `runtime.py` `>512 KiB` 新文件行统计假零值（16 MiB 流式分块 + 64 MiB 未跟踪聚合预算 + 符号链接/8 KiB 二进制防线）；`mcp_bridge.py` / `mcp_worker.py` / `mcp_remote.py` 新增 `read_files_batch`（1–16 文件、128 KiB 预算、租约预检与策略错误保留）与条件写 `expected_hash`（含 `absent` 原子排他创建、单读防 TOCTOU）/`operation_id`（SHA-256 请求指纹防重放劫持）；`store_telemetry.py` 新增 `unit_cost_and_cache_summary`（`Decimal` 精度、严格缓存口径、跨币种安全降级、`since_ts` 基线对齐），接入 `GET /api/telemetry/summary` / `/api/telemetry/unit-cost` 与 Layer 2 `用量与缓存` KPI 卡片。
- [x] **`v0.8.8`**（`refs/tags/v0.8.8`，Rust 原生 Tauri v2 桌面薄壳 + 核心巨石模块化 + 三平台 CI/发版流水线）
  - **Tauri v2 Rust 原生桌面薄壳（`desktop/` + `packaging/homebrew/team-up.rb`）**：严格遵守零 Electron、复用现有 Web 前端、Python 独占业务内核的锁定架构；新增纯 Rust `sidecar.rs`（`--port` 显式传参、Python >=3.11 + `import teamupd` 有界预检、Windows `CREATE_NO_WINDOW`、`SIGTERM` 优雅停机、严格回环探测）、`doctor.rs`（3s 有界超时 + Windows `.exe`/`.cmd`/`.bat` CLI 探测）、`lib.rs`（异步 `spawn_blocking` 零主线程阻塞、单实例锁、原生系统托盘、开机自启与独立 Doctor 窗口）、严格 CSP 零跨域 CORS 启动页（`desktop/ui/boot.js` 走 Rust IPC `sidecar_status` + `hashchange` + `pollGeneration`）、全套多分辨率图标（`32x32`/`128x128`/`128x128@2x`/`icon.ico`/`icon.icns`）与 Apple Silicon Homebrew Cask 模板。
  - **核心巨石零行为变更模块化拆解**：从 `store.py`、`server.py`、`mcp_bridge.py` 与 `workbench.js` 分别拆出 `src/teamupd/store_projects.py`（`StoreProjectsMixin`）、`src/teamupd/server_helpers.py`（含静态 gzip 常量与 `EventBroadcaster`）、`src/teamupd/mcp_fs.py`（工作区沙箱路径/指纹）与 `window/kimi_vendor/workbench-catalog.js`（只读角色/状态词表），完整保留兼容重导出并登记至 `reloader.py`、`remote_access.PUBLIC_SHELL_PATHS` 与 `sw.js`（`teamup-static-shell-v088-r1`）。
  - **三平台 GitHub Actions CI / Tauri v2 发版流水线与贡献者指南**：新增 `.github/workflows/ci.yml`（Windows/macOS/Linux × Python 3.11/3.12、Node 语法检查与 Rust `cargo check`/`cargo test --lib`）、`.github/workflows/release-desktop.yml`（三平台 Tauri v2 原生打包 + Python wheel/sdist/`SHA256SUMS.txt` 自动挂接 Release）、`.gitattributes`（`* text=auto eol=lf` 跨平台纯 LF 保障）与 `CONTRIBUTING.md`。
- [x] **`v0.9.0`**（`refs/tags/v0.9.0`，自主质量智能与开放算力生态 + 统一极简苹果启动屏）
- [x] **`v0.9.1`**（`refs/tags/v0.9.1`，开箱即用双轨桌面引擎 + ReDoS 修复 + `/api/health` 轻量探活 + 设置/EN 体验收口）
- [x] **`v0.9.2`**（`refs/tags/v0.9.2`，实机 P0/P1 全清零：转义键脱敏闭环 + Rust 禁字节码 + Windows 数据目录锁隔离 + Telemetry 缓存/20s 超时 + 弹层防裁切 + 6 语种结构化国际化 `zh-CN/en/ja/ko/es/de`）
  - **统一极简苹果极光启动屏（「工作台正在准备中」）**：Web/手机工作台与 Tauri v2 桌面壳共用双色极光柔雾底、60px Team Up 轨道发光图标与 220×4px 渐变光带进度条，支持预渲染暗色无白闪、320ms 缩放淡出退场、`<svg class="svg-defs">` 前置安全渲染与独立 `#doctor` 窗口防劫持，同步 `sw.js` 缓存至 `teamup-static-shell-v090-r1`。
  - **风险触发异构核验与限 1 轮自动返工（`src/teamupd/risk_review.py`）**：确定性扫描 `security_auth` / `concurrency_lifecycle` / `schema_migration` / `cross_module_core` 四大风险面并接入 `should_auto_review_turbo`；`select_review_roles` 优先挑选异构模型家族评审端（全作者场景安全回退防死锁）；Turbo 遇 `blocker` 时按严格 `reviewId`/`diffFingerprint`/取消/排空围栏触发限 1 轮有界自动返工。
  - **最小已验收项目记忆（`src/teamupd/project_memory.py`）**：纯标准库 SQLite 记忆引擎，严格溯源 `accepted` 任务与 `commit_sha`（仅 `newly_accepted` 写入，跨项目 IDOR 隔离、非空白控制字符先行剥离脱敏、`/**` glob 路径重叠自动失效），在推送端提示词与 MCP 领单载荷自动注入有界上下文，暴露 `GET /api/projects/<pid>/memory`、`POST /api/projects/<pid>/memory/<mid>/invalidate` 与 `teamup memory list|invalidate`。
  - **Web / Desktop Worker 开放接入规范（`src/teamupd/worker_protocol.py` + `docs/WORKER-PROTOCOL.md`）**：固化 `WORKER_PROTOCOL_VERSION = "1.0"` 与 10 工具沙箱契约，支持 `~/.teamup/hosts.json` `pullWorkers` 声明式扩展（SSRF 变体 IPv4 拦截、stat 键控缓存与自定义 `maxConcurrency`），暴露 `GET /api/ops/worker-protocol` 与离线 `teamup worker-protocol`；同步修复 `scripts/start_teamupd.ps1` 在局域网 `0.0.0.0:8766` 模式下的监听检测。
- [x] **`v0.9.3`**（`refs/tags/v0.9.3`，Tier 1+2 深度重构 + 五大巨石模块化拆解 + P0 脱敏修复 + 103/103 全量绿灯 + v7.2 实机 QA PASS + Win/Mac 桌面发版流水线收敛）
  - **Tier 1+2 清理与五大核心巨石模块化**：完成 `server` / `store` / `workers` / `workbench` 等核心巨石零行为变更拆分与兼容重导出，修复 P0 敏感信息脱敏缺陷，全套 103/103 自动化测试 100% 通过。
  - **v7.2 实机 QA 全量收口**：闭环解决 diff 409、成员胶囊同步、6 语种文案补全（含「历史已验收 · 当前未核」「已验收 · 未核」全量对齐）、看板 LRU、ARIA 焦点、Toast 回放与 `/api/models` SWR 刷新参数问题，同步 `sw.js` 缓存至 `teamup-static-shell-v093-r1`。
  - **桌面发版流水线聚焦 Windows & macOS**：`.github/workflows/release-desktop.yml` 收敛为 `windows-latest` + `macos-latest` 原生桌面安装包与 Python wheel/sdist/`SHA256SUMS.txt` 发布（源码与 CLI 继续全平台兼容 Windows / macOS / Linux）。
- [x] **`v0.9.4`**（`refs/tags/v0.9.4`，跨项目「待我处理」+ 只读 Diff 文件索引 + 低额度静默提示 + 桌面端内置引擎自校验与 Ed25519 发版签名 + 两轮实机 Badcase 收口 + 24h Remote MCP 令牌与 `gweb` 通用 CLI）
  - **跨项目「待我处理」视图、只读 Diff 文件索引与低额度静默侧栏提示**：工作台新增跨项目「待我处理」（`Needs You`）聚合视图（覆盖待拍板/待批准、审查阻断、评审端不可用与需介入失败，并即时收敛已删任务状态）、只读 Diff 文件索引（支持路径筛选、IME 兼容与首 hunk 跳转，明确标示任务基线至当前卡片提交及脱敏/二进制/截断状态），以及低额度静默侧栏提示（共享额度池去重，过期/未绑定/非正常状态池保持未知不误报）；`sw.js` 同步至 `teamup-static-shell-v094-r1`。
  - **桌面端内置引擎启动自校验与 Ed25519 发版签名门禁**：`scripts/prepare_desktop_bundle.py` 生成确定性纯 LF `INTEGRITY.json` 并在编译期将根 SHA-256 哈希内嵌至 Rust Tauri 桌面壳（`desktop/src-tauri/src/integrity.rs`），每次启动校验全部内置引擎文件与 sidecar 完整性（fail-closed）；新增 `scripts/release_integrity.py`、`packaging/allowed_signers` 与 `docs/RELEASE-SECURITY.md`，覆盖 Windows/macOS/Python 全量 `SHA256SUMS.txt`、Ed25519 签名 `SHA256SUMS.txt.sig` 与 GitHub SLSA 构建溯源证明。
  - **两轮实机 Badcase 全量收口**：强化 401 鉴权失败精准归类与只读审查误派 `code` 卡的防重试护栏，修复 CodeBuddy 401 透传与全 0 错误响应杂音过滤、Codex `--effort` 与 OpenCode/Antigravity 用量解析、脱敏误伤 JSON `tokens` 对象与纯数字 TTL/长度配置、`prune_worktree` 空父目录回收、macOS 系统根符号链接路径校验，以及 `teamup status` `geminiweb` 状态透出与 `projects create` `node_modules` 挂载建议。
  - **Remote MCP 24h 令牌稳定性与 `gweb` 通用 CLI + 210s 拉单宽限**：`src/teamupd/mcp_remote.py` 将访问令牌 TTL 升级至 24 小时并增加 10 分钟刷新令牌轮换宽限与结构化 `tools/call` 诊断日志；新增 `scripts/gweb_cli.py` 通用只读咨询/审查 CLI（兼容非 Git 与 Git 仓库），调度器为首顺位拉单端新增 210 秒等待宽限窗口。

---

## 二、下一阶段工程演进路线（全球化本地优先主线）

1. **`v1.0.0`（长期稳定与生态深化 · GA Release）**：
   - 基于三平台云端 Release 反馈打磨安装包签名、自动更新通道与社区 Worker 插件生态。

---

## 三、后续跟踪项（非阻塞技术债）

- 暂无未结技术债（`prepare_worktree` 返回前取消路径补记已随 `v0.6.3` 清零）。

---

## 四、已裁剪项说明（奥卡姆剃刀）

- ~~`官方轻云中继（原 v0.8.6C / v0.8.7）`~~：已冻结移除，彻底坚守 100% Local-First 零云端依赖原则（移动远程已由局域网扫码 + Tailscale 私有 HTTPS 闭环满足）。
- ~~`自研原生 iOS/Android App / Rust 自绘重造桌面 UI / 内置完整代码编辑器`~~：不与 Orca/IDE 拼大而全、不把桌面与手机 PWA 分裂为两套前端；专注「最强多端确定性交付引擎」。
- ~~`providerSwitch`（工作台在线切换外部 CLI 上游 Provider）~~：已从路线图移除，上游 Provider 与密钥统一由用户现有 `cc-switch` 管理，Team Up 专注多端熔断与健康路由。
- ~~`MicroVM / 容器级强隔离运行时`~~：已从路线图移除，Team Up 锚定本机 A 级定位（Git worktree + 写域门禁 + 原生 CLI 只读沙箱），避免破坏本机 CLI 登录与依赖联结。
- ~~独立审批台（`approvalFocus`）~~：已内联至工作台 `workbench_inline_v030`，不再单建独立弹窗服务。

---

## 五、已收口升级归档（`U1` → `v0.6.0`）

- [x] **U1. 工作台交互与布局升级（已合并发版至 `v0.6.0`）**
  - **验收与基线**：Slice 1（`89947aa`，Codex R3 APPROVED）与 Slice 2（`47de739`，Codex R7 APPROVED，113/113 自动化与隔离 Chromium 实测通过）均已合入 `release/v0.6.0` 并发布上线。
  - **设计归档说明**：联合设计定稿与交接见归档目录（`TeamUp-U1.html`、`U1-Handoff.md`、`U1-Dev-Ack.md`、`U1-Slice1-Review.md`、`U1-Slice2-Review.md`、`TeamUp-Plan.md`）。
