# Team up 二期 P0 全量 9 项工程蓝图与六端细粒度派工单

- **制定时间**：2026-11-30
- **产品/UI/交互总控**：`Antigravity`
- **后端总控架构与最终审查合并**：`Codex`（线程 `01a1f4a2-c006-7833-b3f2-d914593fc44a`）
- **仓库根目录**：`/path/to/team-up`
- **基线分支**：`codex/r9-six-shared-ledger`

---

## 一、已锁定架构边界与省额度分工规则

1. **P0-#1 主 Agent 思考拆单与路由**：复用本地已绑定的主控端（`Codex` / `Antigravity`），不接外部付费 LLM Key，支持多轮对话增量修改而不覆盖未提及成员分工。
2. **P0-#3 「项目 → 任务会话」两级隔离**：采用**单账本多项目切换 + 群聊记录持久化**，按项目隔离目录元数据、历史任务与群聊上下文；实际调度复用 `shared_task_start.py` 的 FIFO 排队与停写顺序晋升机制。
3. **P0-#5 可读代码 Diff**：本机 `127.0.0.1` 同源工作台直接展示只读真代码 Diff（保留 `connect-src 'self'` 零外链 CSP，强制剥离 API Key / Token / 私钥 / 密码 / DSN）；所有写操作与批准仍严格锁在 High IL 物理确认窗（`POST /api/drafts/approve` 永久保持 `404`）。
4. **Codex 省额度与前后端严格分工硬约束**：
   - `Codex` 仅承担**后端接口冻结、Team up 分波次派工、安全审查与最终合并打包**，不亲自批量编写新业务模块代码；
   - **所有纯后端模块（`BE-01` ~ `BE-10`）全部由 `OpenCode` 与 `DSH` 承接**；
   - **`Kimi Code` 与 `Kimi Work` 仅承接前端功能、样式状态、文案与前端联调验收任务（`FE-01`、`FE-02`）**，不派发后端 Python 模块。
5. **模块解耦硬约束**：Wave 1 六张工单全部落在独立新文件 `src/trisession/*.py` + 独立单测 `tests/test_*.py`，零文件重叠、零合入冲突；`window/kimi_board.py` 与 `scripts/approval_window.py` 收口到 Wave 2 的 `BE-10` 统一接线。

---

## 二、波次依赖拓扑与分工总表

```text
Wave 1（6 单全并行 · 零文件冲突 · 纯后端 OpenCode 3 单 / DSH 3 单）
  BE-01 (opencode) project_store.py ────┐
  BE-02 (dsh)      chat_events.py   ────┼──▶ Wave 2
  BE-03 (opencode) readable_diff.py ────┤      ├─ BE-07 (dsh)      lead_router.py (依赖 BE-02, quota_telemetry, handoff)
  BE-04 (dsh)      quota_collector.py ──┤      ├─ BE-08 (opencode) review_runner.py (依赖 BE-02, orchestration_primitives)
  BE-05 (opencode) policy_bridge.py ────┤      ├─ BE-09 (dsh)      无头 3 断点修复 + 状态进 BE-02
  BE-06 (dsh)      notify_sinks.py  ────┘      └─ BE-10 (opencode写 / codex审) kimi_board.py + approval_window.py 全接线
                                                      │
                                                      ▼
                                               Wave 3（前端双端协作 + 终审）
                                                 ├─ FE-01 (kimicode) window/kimi_vendor/{index.html,workbench.js,FROZEN.json} 真接口联调
                                                 ├─ FE-02 (kimiwork) window/kimi_vendor/styles.css 异常/Diff样式 + P2-P0-UX-COPY-AND-QA.md
                                                 └─ REV-01 (codex + antigravity) 全量回归 + 打包 + 3 视角对抗审查
```

---

## 三、Wave 1 工单详细契约（6 端细拆，可直接派工）

### `BE-01` 项目元数据与群聊记录持久化（`opencode`）
- **写域**：`src/trisession/project_store.py`、`tests/test_project_store.py`（禁止改 `core.py` 现有表结构）
- **功能要求**：
  - 使用独立 SQLite 连接或附加同库新表 `projects`（`project_id`, `name`, `workspace_path`, `repo_branch`, `created_at`, `archived`）与 `task_messages`（`msg_id`, `project_id`, `task_id`, `sender_role`, `msg_kind`, `title`, `body`, `meta_json`, `created_at`）。
  - 提供幂等迁移：无项目归属的既有 `task_id` 自动归入默认项目 `proj-default`。
  - 接口：`ensure_schema(conn)`, `create_project(...)`, `list_projects(...)`, `get_project(...)`, `assign_task_project(...)`, `append_message(...)`, `list_messages(project_id, task_id=None, since_id=0, limit=100)`。
- **墨菲验收边界**：空名称/超长名拒绝、非法工作区路径拦截、游标分页不丢消息、并发插入无锁死。

### `BE-02` 群聊进展流总线（`dsh`）
- **写域**：`src/trisession/chat_events.py`、`tests/test_chat_events.py`
- **功能要求**：
  - 定义 8 种规范事件类型：`lead_thinking`, `lead_plan`, `worker_claimed`, `worker_progress`, `worker_blocked`, `worker_handback`, `user_followup`, `lead_summary`。
  - 提供内存环形缓冲 + 可选落库回调（面向 `BE-01` 接口解耦，不硬编码导入 `project_store`），支持 `publish(...)`, `since(cursor_id, project_id=None, task_id=None)`, `format_sse(event)`。
  - 所有文本入总线前过滤控制字符与超长截断（单条正文上限 4000 字），附带统一公开字段 `{id, seq, ts, projectId, taskId, senderRole, kind, text, meta}`。
- **墨菲验收边界**：重复 `event_id` 幂等去重、`since` 断线补齐、XSS/控制字符转义、SSE `retry:` 与心跳包格式正确。

### `BE-03` 本机只读真代码 Diff 与密钥脱敏（`opencode`）
- **写域**：`src/trisession/readable_diff.py`、`tests/test_readable_diff.py`（保持 `src/trisession/shared_diff.py` 既有脱敏测试 100% 不破坏）
- **功能要求**：
  - 基于受信任的固定 commit 与 base commit（复用 `attempt_worktree._git` 安全子进程调用，禁止路径穿越 `..`/`.git`），生成可用于 `127.0.0.1` 工作台查看的真实可读 `unified` 与并排 `rows` 结构。
  - 强制内置正则脱敏拦截器，对常见私钥（`-----BEGIN .*PRIVATE KEY-----`）、Bearer/API Token（`sk-...`, `ghp_...`, `AKIA...`, `AIza...`）、环境变量赋值（`PASSWORD=`, `SECRET=`, `TOKEN=`, `DSN=`）整值替换为 `[SECRET_REDACTED]`。
  - 保持文件数上限 16、单文件行数/字节上限及二进制文件过滤。
- **墨菲验收边界**：路径穿越拒绝、符号链接越界拒绝、二进制/超大文件截断标记 `truncated=True`、多类真实模拟密钥 100% 被抹除且代码语法高亮行完整保留。

### `BE-04` 六端实时配额与上下文探针采集器（`dsh`）
- **写域**：`src/trisession/quota_collector.py`、`tests/test_quota_collector.py`
- **功能要求**：
  - 按 6 个角色（`codex`, `antigravity`, `opencode`, `kimicode`, `kimiwork`, `dsh`）注册只读本地采集探针（可注入环境路径/测试夹具，读取各端本地状态文件或只读 CLI 查询，单探针超时 <= 2s）。
  - 输出严格符合 `quota_telemetry.py` 读取的 `teamup-quotas-v2` Schema（含 `ratio`, `five_hour_ratio`, `weekly_ratio`, `context_ratio`, `cache_hit_ratio`, `source`, `as_of_date`, `expires_at`）。
  - 诚实原则：某端本机未提供真实数值或探针超时时**不写入该端伪造比例**（保留真实留空），写入目标文件使用同卷临时文件 + 原子替换。
- **墨菲验收边界**：探针抛异常/超时/损坏 JSON 不拖垮整批采集、比例越界（`<0` 或 `>1`）自动丢弃、写入结果可直接通过 `quota_telemetry.project_quota` 校验。

### `BE-05` 审核档位映射与 High IL 确认窗唤醒桥（`opencode`）
- **写域**：`src/trisession/policy_bridge.py`、`tests/test_policy_bridge.py`
- **功能要求**：
  - 统一前端 3 档用户语言与后端 4 档策略映射：
    - `strict` ⇄ `"每步都问我"`
    - `auto`（含旧值 `default` 兼容） ⇄ `"常规自动 · 关键确认"`
    - `turbo` ⇄ `"尽量自动"`
  - 提供浏览侧可提交的「请求变更审核档位」只读排队数据对象（仅写 pending request，**绝不直接生效新档位**，仍须 High IL 物理确认）。
  - 提供 Win32 本机前景唤醒辅助函数 `focus_high_il_window(pid=None, title="Team up · 人工确认")`，在有待审批单或用户点「去系统确认窗批准」时安全尝试置前聚焦，失败返回结构化诊断码但不抛未捕获异常。
- **墨菲验收边界**：非法档位值拒绝、Medium 侧无权直接更改生效策略、窗口不存在或无权限置前时降级返回 `{ok: False, reason: "window_not_found"}`。

### `BE-06` 外部只读通知投递器（`dsh`）
- **写域**：`src/trisession/notify_sinks.py`、`tests/test_notify_sinks.py`
- **功能要求**：
  - 实现两个可插拔 sink 函数，直接传给 `im_notify.deliver_notification(card, sink)`：
    1. `build_feishu_sink(webhook_url, timeout=3.0)`：校验必须为 HTTPS 官方飞书 Webhook 域名，发送只读摘要交互卡片（仅含卡片标题、脱敏 `taskRef` 与引导提示，绝不携带审批 token 或可执行链接）；
    2. `build_toast_sink(title_prefix="Team up")`：调用本机桌面 Toast（支持测试注入 mock，无桌面会话时安全返回 `False`）。
  - 实现通知去重节流器（同一 `(kind, taskRef)` 在冷却窗口内不重复轰炸）。
- **墨菲验收边界**：非 HTTPS / 恶意内网 Webhook SSRF 地址拦截、网络超时/HTTP 5xx 隔离不向上抛异常、卡片不包含越权操作按钮。

---

## 四、Wave 2 工单详细契约（待 Wave 1 合并后派工）

### `BE-07` 本机主控自动思考拆单与配额感知路由（`dsh`）
- **写域**：`src/trisession/lead_router.py`、`tests/test_lead_router.py`
- **功能要求**：
  - 调用本地已绑定主控端（优先 `Codex`，其次 `Antigravity`；支持规则回退与超时保护），把自然语言多轮对话转为 `{thinkingSummary, title, scope, subtasks: [{role, deliverable, quotaNote, handoff}]}`。
  - 结合 `quota_telemetry`：若某候选执行端 `remainingRatio < 0.15` 或 `contextRatio > 0.85`，自动告警并优先切换给同类健康替补端（如 `kimicode`/`dsh`/`opencode`），同时用 `orchestration_primitives.handoff` 生成 5 段式交接摘要。
  - **多轮保活红线**：用户在后续轮次只修改某 1 个成员或追加需求时，只增量更新受影响成员，不得覆盖用户已手改的其它成员分工。

### `BE-08` 独立审查自动拉起与结论回流（`opencode`）
- **写域**：`src/trisession/review_runner.py`、`tests/test_review_runner.py`
- **功能要求**：
  - 接通 `orchestration_primitives.advisor` 与 `committee`：在关键任务交回或终验前，按白名单工具隔离拉起只读审查端（默认无写权），解析结构化结论 `{verdict: "pass"|"concern"|"blocker", findings: [...]}`。
  - 通过 `BE-02` 写入群聊流（`worker_progress` / `lead_summary` 形式展示审查结果）并写入终验前证据摘要；存在 `blocker` 时阻止静默放行并提示用户确认。

### `BE-09` 无头执行真机修复、OpenCode CLI 轨道与正式桥放行（`dsh`）
- **写域**：`src/trisession/headless_coordinator.py`、`scripts/headless_desktop.py`、`bridges/dsh-host-bridge/index.js`、对应回归测试
- **功能要求**：
  - 逐一闭合 M4/M5 真机遗留 4 项断点：
    1. `Kimi Code` 无头 CLI 退出码异常（`headless_cli_exit_1`）定位并修复参数/工作目录/编码边界；
    2. `DSH` 健康核验失败（`dsh_health_unverified`）及正式版桥接（`bridges/dsh-host-bridge/index.js`）在固定 TLS + `session_rebind === true && allow_real_delivery === true` 下的安全启用条件修复（不依赖外置环境变量，保留目标绑定、鉴权、先登记后投递与停写门禁）；
    3. `Antigravity` 无头空改动（`headless_no_project_changes`）区分「只读分析完成」与「代码未落盘告警」，避免静默空交回；
    4. **`OpenCode` 无头 CLI Worker 轨道**：新增并切入 `opencode` 无头 CLI 执行轨道（干净零上下文启动 + 5 段式 `handoff` + Windows Job Object 进程树托管），彻底消除复用桌面老会话的 59K 历史缓存干扰与纯文本 `idle` 假执行盲区；
  - 将各端领单、执行中节点、退出异常与交回结果结构化推入 `BE-02` 群聊总线。

### `BE-10` 工作台 HTTP 与 High IL 审批窗全量接线（`opencode` 编写 · `codex` 逐行安全审查）
- **写域**：`window/kimi_board.py`、`scripts/approval_window.py`、`tests/test_workbench_p2_api.py`
- **功能要求**：
  - `kimi_board.py` 新增本机同源接口（复用 `_draft_origin` 校验，严格零写/零直接审批）：
    - `GET /api/projects`、`POST /api/projects`
    - `GET /api/tasks/<task_ref>/messages`、`POST /api/lead/plan`（转发给 `BE-07`，流式推送至 `BE-02`）
    - `GET /api/events?since=<cursor>`（支持增量 JSON 与 `text/event-stream`）
    - `GET /api/diff?task_ref=...&role=...&mode=readable`（调用 `BE-03` 脱敏真代码 Diff）
    - `POST /api/policy/request` 与 `POST /api/approval/focus`（调用 `BE-05`）
  - `approval_window.py`：响应本机前景聚焦信号；增加审核档位变更确认卡片；`POST /api/drafts/approve` 依然保持 404。

---

## 五、Wave 3 联调、QA 与终验（待 Wave 2 合入后派工）

### `FE-01` v4 工作台核心交互与真后端联调（`kimicode`）
- **写域**：`window/kimi_vendor/{index.html,workbench.js,FROZEN.json}`
- **功能要求**：
  - 将目前前端 Demo 状态全部切换到 Wave 2 真实接口：项目列表与群聊消息走持久化 API（仅在离线预览模式降级本地 Demo）、SSE 增量刷新群聊与右栏三列看板、点击「看改动」渲染真实可读代码 Diff（支持并排/统一视图）、左侧档位选择器提交待确认改档请求、弹窗点「去系统确认窗批准」调用 `/api/approval/focus`、Quota 页实时展示 `quotas.json` 数据（未上报端保持诚实提示）。
  - 汇总合入 `FE-02` 的样式更新后重算并写入 `FROZEN.json` 大写 SHA-256，保持零外链 CSP。

### `FE-02` 前端状态样式、极简文案与前端边界验收（`kimiwork`）
- **写域**：`window/kimi_vendor/styles.css`、`docs/P2-P0-UX-COPY-AND-QA.md`
- **功能要求**：
  - 完善 v4 工作台在真实业务状态下的 CSS 表现：并排/统一可读代码 Diff（增删行配色与密钥脱敏高亮 `[SECRET_REDACTED]`）、断连降级横幅、独立审查阻断态卡片、改档「待系统确认」微章与深浅色 1280px/375px 自适应；
  - 输出面向普通用户的极简中文报错/空态/待核文案规范，以及覆盖 9 项 P0 的前端互动与墨菲边界验收清单（与 `FE-01` 在合入 `FROZEN.json` 前对齐）。

### `REV-01` 最终对抗审查与候选打包（`codex` + `antigravity`）
- **`codex`**：后端安全边界逐条核验 + 全量 `unittest discover`（0 失败 0 跳过）+ `git diff --check` + 生产候选打包与 SHA-256 核对。
- **`antigravity`**：真实浏览器全流程交互与视觉逐帧把关 + 3 视角（正确性 / 权限隔离 / 恢复边界）对抗审查后交付用户投产。
