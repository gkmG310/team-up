# Team up 二期 P0 · 极简中文文案规范与前端墨菲验收清单

- **适用范围**：`window/kimi_vendor/{index.html,workbench.js,styles.css}`
- **设计原则**：界面文案克制，不堆叠次级说明，由布局本身承载结构；严格区分「本地预览」与「已落盘/已系统确认」状态，绝不伪造进度、百分比或倒计时。

---

## 一、极简中文文案规范

### 1. 确认档位（3 档映射）与改档待核状态

| 后端值 | 前端选项文案 | 待审批微章 | 状态提示 |
| --- | --- | --- | --- |
| `auto`（含旧值 `default`） | `常规自动 · 关键确认` | `待系统确认` | `已提交改档请求：常规自动 · 关键确认（待系统确认窗批准生效）` |
| `strict` | `每步都问我` | `待系统确认` | `已提交改档请求：每步都问我（待系统确认窗批准生效）` |
| `turbo` | `尽量自动` | `待系统确认` | `已提交改档请求：尽量自动（待系统确认窗批准生效）` |

- **红线**：Browser 侧调用 `POST /api/policy/request` 仅提交待确认请求，**不得直接把档位标记为已生效**；仅当后续快照 `snapshot.approvalPolicy` 同步为目标档位时，清除 `待系统确认` 微章并提示 `确认方式已生效：<档位名>`。

### 2. 高权限确认窗唤醒与降级提示

- **主按钮**：`去系统确认窗批准`
- **唤醒成功**（`POST /api/approval/focus` 返回 `{ok: true}`）：
  - `已为你切到桌面的「Team up · 人工确认」确认窗，点击「批准」即可继续。`
- **唤醒失败或平台不支持**（`ok === false` 或接口离线）：
  - 优先原样展示服务端返回的 `data.hint`（如 `请手动切换到“Team up · 人工确认”系统确认窗完成批准。`），同时在确认弹窗反馈区与右下角 Toast（`#v4-toast`）提示。

### 3. 连接、暂停与离线降级文案

| 场景 | 状态标签 | 横幅文案 |
| --- | --- | --- |
| SSE 实时连接正常 | `实时流` | （无横幅） |
| SSE 断开降级轮询 | `轮询补齐` | `实时推送暂不可用，已自动切换轮询补齐群聊进展。` |
| 快照连接中断（`stale`） | `快照离线` | `协调器连接暂时中断（最后快照 HH:MM:SS），已保留最近快照并继续尝试重连。` |
| 停写证据缺失暂停派工 | （告警横幅） | `已暂停派工 · <执行端> 可能仍在写` / `缺少原生停写证据，试点保持写锁。` / `请到原窗口查看；看板只读，不自动接管或继续派工。` |

### 4. 配额、代码 Diff、独立审查与运维自检

- **配额未上报**：单端或单项指标缺席时显示 `未上报` 或中性短横 `—`，副标题在离线时标注 `快照离线 · 未虚构数值`。
- **代码改动 Diff**：
  - 视图切换：`并排` / `统一`
  - 加载状态：`正在读取改动…` / `已加载改动预览` / `已加载安全预览（部分大文件或敏感结构已截断）` / `暂无已保存改动。`
  - 密钥脱敏占位：`[SECRET_REDACTED]`、`[redacted]`、`[REDACTED]` 使用醒目徽章高亮。
- **独立审查（`POST /api/reviews/run`）**：
  - 模式：`多视角委员会`（`committee`）/ `单端顾问`（`advisor`）
  - 结论：`审查通过`（`pass`）/ `存在关注项`（`concern`）/ `阻断放行`（`blocker`）
  - 阻断横幅：`发现阻断项，已阻止静默放行`
- **运维自检（`GET /api/ops/status`）**：
  - 总体状态：`运行正常`（`healthy`）/ `需处理`（`action_required`）/ `存在占用锁`（`locked`）/ `服务异常`（`degraded`）
  - 宿主状态：`就绪`（`ready`）/ `待处理`（`needs_attention`）/ `未配置`（`missing`）
  - 未接线/离线：`当前模式未连接运维自检接口（仅在线联调/生产环境可用）。`

---

## 二、前端墨菲定律验收清单（覆盖全部 9 项 P0）

### P0-#1 主控思考拆单与多轮保活
- [ ] 发送任务需求时优先调用 `POST /api/lead/plan`，渲染可折叠「思考过程」与各端分工列表。
- [ ] 当 `/api/lead/plan` 返回 `404`/`501` 或离线超时时，自动降级 `POST /api/drafts/chat` 及本地规则兜底，界面不卡死。
- [ ] 点击成员分工行的 `锁定` 按钮后再次追加调整指令，请求体 `pinned_roles` 包含已锁定角色且已锁定成员不被覆盖。

### P0-#2 群聊实时流与断线补齐
- [ ] 建链 `EventSource('/api/events?stream=1')` 并监听全部 8 类规范事件（`lead_thinking`、`lead_plan`、`worker_claimed`、`worker_progress`、`worker_blocked`、`worker_handback`、`user_followup`、`lead_summary`）。
- [ ] 同一 `id`/`seq` 事件在重连回放时不重复追加消息气泡。
- [ ] SSE 触发 `onerror` 时自动切换 `GET /api/events?since=<cursor>` 轮询，顶部出现 `轮询补齐` 状态与降级横幅；若接口返回 `404`/`501`（静态/旧版兼容），停止无效重连避免控制台刷屏报错。
- [ ] 在活跃任务中发送消息调用 `POST /api/tasks/<ref>/messages`；若 `fell_behind === true`，自动拉取一次 `/api/tasks/<ref>/messages` 补齐。

### P0-#3 「项目 → 任务会话」两级隔离
- [ ] 启动后调用 `GET /api/projects` 并与默认项目合并，侧栏树正确折叠/展开且展示工作区路径（如有）。
- [ ] 点击 `+` 弹出新建项目弹窗，表单走 `POST /api/projects`（阻止原生提交以符合 `form-action 'none'` CSP）。
- [ ] 输入非法 Windows 路径或重复 ID 时，服务端返回 `400`/`409`，弹窗内联提示具体中文错误且**不关闭弹窗、不伪造本地项目**。
- [ ] 仅在服务端不可达/`404`/`501` 的独立预览模式下，允许降级本地项目并 Toast 提示 `离线预览：项目仅保存在当前页面`。

### P0-#4 六端实时配额诚实展示
- [ ] 成员抽屉与额度仪表盘完整支持 `remainingRatio`、`fiveHourRatio`、`weeklyRatio`、`contextRatio`、`cacheHitRatio`。
- [ ] 任一端或任一指标缺失、越界（`<0` 或 `>1`）或快照 `stale` 时，显示 `未上报` / `—`，严禁以 `0%` 或 `100%` 占位假装已上报。

### P0-#5 可读代码 Diff 与密钥脱敏高亮
- [ ] 点击「看改动」优先请求 `GET /api/diff?task_ref=...&role=...&mode=readable`；若旧服务端返回 `400`，自动回退 `GET /api/diff?task_ref=...&role=...`。
- [ ] 支持 `rows`（并排视图）与 `unified`/`diff`（统一视图）自由切换；视图切换保留已展开文件列表与焦点。
- [ ] 文件路径及代码内容中出现的 `[SECRET_REDACTED]`、`[redacted]`、`[REDACTED]`、`[REDACTED_HEX]` 均以安全 DOM 节点渲染高亮胶囊（零 `innerHTML` 拼接，防 XSS）。
- [ ] `truncated: true` 或 `content: "omitted"` 时明确提示已截断/不可预览，不丢报错。

### P0-#6 3 档策略待核与 High IL 确认窗聚焦
- [ ] 切换左侧 `#approval-tier` 时调用 `POST /api/policy/request`，立刻显示 `待系统确认` 徽章，刷新或收到未确认快照前持续保留该徽章。
- [ ] 只有当后端快照 `snapshot.approvalPolicy` 变为新档位时，才清除 `待系统确认` 并弹出确认生效提示。
- [ ] 点击确认窗中「去系统确认窗批准」调用 `POST /api/approval/focus`；当返回 `ok: false` 时，在弹窗反馈区与 Toast 中完整显示 `data.hint` 手动切换指引。
- [ ] 前端永不请求 `POST /api/drafts/approve`（物理确认严格留在 High IL 窗）。

### P0-#7 独立只读审查与阻断放行
- [ ] 在右侧审查抽屉切换 `多视角委员会` / `单端顾问` 并点击「发起只读审查」，调用 `POST /api/reviews/run`。
- [ ] 返回 `blocksRelease: true` 或 `verdict: "blocker"`（含通过 SSE `lead_summary` 下发）时，显式弹出红色阻断告警横幅与看板阻断卡片。
- [ ] 审查端超时或输出异常时按关注项（`concern`）展示，不伪装成 `pass`。

### P0-#8 暂停横幅保活与草案幂等重试
- [ ] 快照含 `task.pause.pauseActive === true` 时显示 `#v4-pause-banner`，写入 `sessionStorage("teamup_v4_last_pause")`；后续快照变为 `stale` 或页面重载时仍保留暂停横幅。
- [ ] 相同草案提交并返回 `committed` 后，保留该 `requestId` 映射以保证重试幂等，并允许通过「再跑一次」显式生成新 `requestId`。

### P0-#9 运维自检卡、响应式与零外链 CSP
- [ ] 点击左侧「运行状态」触发 `GET /api/ops/status`，展示总体状态、部署标识、六端自检明细及脱敏后的 `lockHolders`。
- [ ] 页面严格遵守 `connect-src 'self'`，在 `window/kimi_vendor/` 内零外部 `http://`/`https://` 脚本、字体、图标或样式请求。
- [ ] 在 `1280px` 桌面端与 `375px` 窄屏下，配合深色/浅色主题切换：侧栏抽屉可正常展开收起，并排 Diff 在窄屏下自动堆叠不出现横向溢出，弹窗与按钮触控区无遮挡。
