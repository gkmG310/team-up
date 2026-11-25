# 状态映射与证据契约 · 2.2.0 返修候选

## 候选状态

- 契约版本：`2.2.0`
- 候选目录：`design/v2.2.0-k01-k08-r2-candidate`
- 状态：`candidate-awaiting-dsh-confirmation`
- DSH 确认：`pending`
- 集成批准：`false`

本文件记录第二轮候选的设计语义，尚不是双方确认后的正式冻结契约；不表示 DSH 已接受字段或 Codex 已批准集成。页面所有卡片与状态均为合成样例，真实试点只有 Codex / DSH / Kimi Code 三端。状态文字是权威展示，颜色与图标只辅助扫描。

## 1. 两类输入与公开投影

### 原始合成测试输入

`sample-scenario.json` / `sample-data.js` 保留完整合成哈希、正文和私有字段，供反例测试。它们不是生产事件协议，不得直接作为真实 `/snapshot.js` 发布。

### 公开快照

实际入口 `snapshot.js` 和同源测试响应使用 `public-projection.js` 的白名单投影：

- 不透传任务/会话标题、消息/回复正文、回执摘要、工件名称、路径、完整哈希、原始会话引用或私有对象。
- 事件、工件、任务等原始 ID 映射为 `REF-n`；非 Well-known Agent 引用映射为 `AGENT-n`；会话、宿主、来源、快照分别映射为 `SESSION-n`、`HOST-n`、`SOURCE-n`、`SNAPSHOT-n`。
- 映射在同一快照内保持一致，只用于核对关联，不是跨快照持久身份，也不是凭据。
- 只读取对象自有属性；按结构路径校验标量类型、上下文枚举和带时区时间。非法值丢弃并记录固定脱敏 `projectionIssues`。
- 外部问题字符串仅可保留真实结构路径；伪造、哈希、路径、canary、原始引用及分段编码统一记为 `projectionIssues`，不回显原字符串。
- 二次投影保留既有问题。缺失或非法列表保留 `null`、无效位置或结构提醒，不清洗成合法空列表/子集；列表最多投影 10000 项并记录问题。

公开分支只能使用 `verification.registeredStatus/currentStatus/comparisonStatus` 和验收 `verificationState/artifactIds`。真实独立证据如何生成、签名和重检由 DSH 确认；前端不从同一当前值派生两个“独立”结论。

## 2. 参与者与身份

| 字段 | 含义 | 降级 |
| --- | --- | --- |
| `source.kind/origin/snapshotId/testFixture/connectedToNativeSessions` | 来源与测试标记 | 不兼容来源拒绝渲染；测试来源不得显示真实连接 |
| `snapshotAt` | 带时区 ISO 8601 快照时间 | 非法时不计算超时，相关证据待核 |
| `task=null` | 合法空库 | 显示暂无任务；非法任务结构同时显示投影待核 |
| `agents[]` | 参与者列表 | 非法容器显示结构待核，不按空库处理 |
| `agents[].id` | 布局内参与者 ID | NFKC + trim 后非空、区分大小写且在布局内唯一；重复/缺失全链路身份待核 |
| `agents[].sessionRef/hostRef` | 脱敏会话与宿主引用 | 二者组合是原会话判重身份；缺失、换绑或两个布局 ID 指向同一会话均待核 |
| `agents[].activity.state` | 尚无有效交回时的原生状态 | 未知状态待核，不猜测完成 |
| `assignment.currentAttemptId` | 当前尝试 | 缺失时当前交回和验收均待核 |
| `syntheticExtension` | 独立布局端标记 | 必须为布尔；任何真值均禁止验收/合并，非法类型记结构问题 |

发送端和接收端都按布局 ID 与 `hostRef + sessionRef` 解析。重复或未知发送端使消息、收证、汇总及操作提示身份待核；不能只校验接收端。

`extensionScenario` 是独立四卡布局场景，不产生真实派工、验收或合并资格。未知/重复 `participantRefs`、非法 `participantRefs/agents` 容器和非法成员必须保留结构问题或占位，不能呈现为合法子集。扩展端头部、整卡和详情均显示验收不适用，合并保持锁定。

## 3. 最新有效交回

对当前尝试内的 `receipts[kind=returned]`：

1. `kind` 只接受 `progress` / `returned`；其他或缺失值待核，不能按进度回执兜底。
2. 回执 ID 与尝试 ID 必须非空，回执 ID 在该参与者所有交回中唯一。
3. 每条当前交回必须有带时区的有效时间，且不晚于 `snapshotAt`。
4. 当前尝试中只要任一交回提供 `sequence`，则所有交回必须有互不相同的整数序号；否则待核。全部无序号时按时间倒序，前两条并列则待核。
5. `state` 缺失或 `null` 仅用于旧投影兼容；唯一明确可继续的非空值是 `completed`。失败、取消、大小写/空白变体、对象、数组和其他未知值均待核。
6. 当前尝试缺失时，不得把未绑定回执当作有效当前交回。生产应由宿主提供单调 `sequence`，不能依赖跨机器时钟。

最新交回变化后，旧回执和旧验收保留为历史证据，但不能继续驱动当前状态。旧尝试失败回执的结构问题仍保留，界面标为“历史回执待核 · 不影响当前尝试”，不得重复生成当前分支异常。

## 4. 登记摘要、当前实算与比较

| 状态 | 条件 | 界面 |
| --- | --- | --- |
| 已核 | 登记与当前均 `verified`，比较 `match` | 登记摘要：已核；当前实算：已核；比较：一致 |
| 当前不可读 | 登记可 `verified`，当前 `unreadable` | 两项分别展示，最终待核 |
| 不一致 | 两个独立合法摘要比较为 `mismatch` | 比较：不一致，最终待核 |
| 缺失/未知 | 任一状态缺失、非法或无法核对 | 对应项待核，不伪称不匹配 |

原始合成测试还可使用 `receiptHash`、工件 `sha256` 和验收 `artifactHashes` 验证判定逻辑；这些完整值不得进入公开投影。正式接入必须由可信适配器对实际工件字节计算摘要，记录算法、规范化、内容快照和来源，并在最终验收时重检。

工件集合须非空、ID 唯一。公开验收 `artifactIds` 必须完整、唯一且与最新交回工件集合一致；缺字段、非法成员或合法化子集均待核。

## 5. Codex 验收判定

一条验收只有同时满足以下条件才有效：

- 验收 ID 非空且在同一参与者集合内可唯一解析。
- 同 ID 重复投递仅在每条都有相同非空来源、`sourceVerified=true` 且完整原始内容规范化键序后完全一致时幂等去重；公开投影还要求相同非空 `contentRef` 且 `contentVerified=true`。投影前检测到原始内容冲突时保留问题，不得因省略哈希而抹平冲突；其他情况待核。
- `acceptedAt` 可解析，不早于对应交回，且不晚于快照。
- `attemptId` 等于当前尝试，`receiptId` 等于当前最新有效交回。验收及交回各自的 `branchBinding={agentId,hostRef,sessionRef,attemptId,assignmentId}` 必须与当前参与者和派工匹配；缺失或换绑时待核。
- 当前交回没有失败/未知状态、结构问题、时间或顺序冲突。
- 回执登记/当前核验和全部工件核验均为已核。
- 验收工件集合与最新交回完全一致，没有缺失、多余或冲突验收。

| `acceptanceState` | 界面 | 条件 |
| --- | --- | --- |
| `accepted` | 已验收 | 上述证据全部有效 |
| `pending` | 待验收 | 当前交回有效，尚无验收记录 |
| `reaccept` | 待重新验收 | 只有旧尝试/旧回执验收，或新交回替换被验收回执 |
| `verification` | 待核 | 缺字段、状态、时间、顺序、摘要、工件或身份异常 |
| `none` | 未验收 | 当前尝试尚无有效交回 |

同一记录的“Agent 已交回”和“Codex 已验收”并列展示。任何自动异常卡都不能代替分支本身的否决。

## 6. 八状态与优先级

| ID | 文字 | 主要来源 |
| --- | --- | --- |
| `pending-receipt` | 待接收 | 派工已登记，未确认接收 |
| `executing` | 执行中 | 原生执行状态证据 |
| `waiting-context` | 等待上下文 | 等待回复、证据或重新验收 |
| `pending-approval` | 待审批 | 有效合并资格仍需用户原应用审批 |
| `returned` | 已交回 | 当前尝试存在有效交回 |
| `codex-accepted` | 已验收 | 当前最新交回与验收完全匹配 |
| `blocked` | 阻塞 | 无法安全推进 |
| `needs-verification` | 待核 | 字段、身份、状态、顺序或证据冲突 |

多工作项选取顺序：阻塞 → 待核 → 待审批 → 等待上下文 → 执行中 → 待接收 → 已交回 → 已验收。本候选每个参与者仅展示一个任务分支，多工作项聚合是正式接入要求。

## 7. 待办与消息

### 合并与取消待办

- 当前最新交回且验收有效时才可显示待审批；看板仍只引导回 Codex 原应用。
- 新交回、旧尝试、旧回执、字段/摘要待核、阻塞或身份异常均保持合并锁定。
- `syntheticExtension` 为真或 `harness=synthetic-extension` 时显示非试点不可合并，不进入普通验收路径；扩展端不作为有效消息发送端。
- 待办 ID 重复或缺失时详情键使用位置降级，不能撞稳定键；重复待办保持待核。
- 不同取消待办不得复用同一 `cancelEvidence.request.eventId`；复用与重复待办分别提示原因，不重复显示停写已确认。

### 跨端消息

所有来源的“已送达”均要求：

- 消息 ID 唯一且有效，发送端和接收 Agent 均唯一且身份可解析。
- `dispatchReceipt.id` 与 `deliveryReceipt.id` 彼此独立；所有消息的派工/送达传输事件 ID 在全快照唯一，重复或错绑待核。
- `binding`、独立 `dispatchReceipt`、`deliveryReceipt` 的消息、发送/接收布局身份、宿主、会话、当前尝试、派工和回执 ID 相互匹配。双方绑定键为 `messageId`、`senderAgentId/senderHostRef/senderSessionRef/senderAttemptId/senderAssignmentId`、`recipientAgentId/recipientHostRef/recipientSessionRef/recipientAttemptId`、`assignmentId/dispatchReceiptId/messageDeliveryReceiptId`；独立事件另以自身 `id/time` 表示事件。
- 派工时间等于发送时间，送达回执时间等于接收时间，发送 ≤ 接收 ≤ 快照。
- 公开模式另要求 `message.state=delivered`。

有回复时，`response.deliveryReceiptId` 必须唯一引用 returned 回执；回执 `messageBinding` 与消息完整匹配，交回不早于送达。消息验收只能继承该回执作为当前最新有效交回时的有效验收，不能借用同尝试其他交回。

收证链接和它实际定位到的 returned 回执都必须匹配同一消息、`responseReceiptId`、完整 `messageBinding` 和可信来源；实际回执的 `branchBinding` 须匹配发出端当前分支，时间不得早于交回。Codex 汇总链接与实际 progress 回执还必须各自匹配当前 `acceptanceId` 和 `responseReceiptId`，时间不得早于验收；实际回执状态/类型非法时不能进入时间线。汇总仅在收证和验收均有效时展示。旧 `receiverReceiptId/codexSummaryReceiptId` 若存在，必须为合法 ID 且等于显式链接 ID；非法值不得被公开投影省略后绕过校验。传输已送达但回复或验收待核时，异常区生成对应待核提醒。

## 8. 取消、超时与停写

### 取消不是超时

取消待办无需 `branch`，使用独立 `cancel-stop` 判定：

- `cancelEvidence.request` 已确认、来源已验证、时间有效，且 `hostRef/sessionRef/taskId/attemptId` 与停写作用域一致。
- 当前 `task.id`、目标参与者、宿主、会话和当前尝试逐一匹配。
- 请求 `eventId` 不得与宿主、任一子任务、独立回读或其他取消待办的请求事件 ID 复用。
- 停写证据完整也只显示“待 Codex 确认取消”，窗口不确认取消、不恢复写入。

### 超时，停写待确认

- `type=ack-timeout`、`stop.state=unknown`，已达到阈值但证据未齐。
- 不显示已停写时间，不声称 `pendingWrites=0`。

### 宿主及子任务已确认停写

- 超时或取消类型必须明确，未知异常类型待核。
- `stop.scope` 与宿主、每个子任务和独立回读逐一匹配 `hostRef/sessionRef/taskId/attemptId`，并与当前任务、目标参与者、宿主、会话和当前尝试一致。
- 宿主事件有效，`expectedSubtaskIds` 完整；明确空数组才表示无子任务。
- 子任务 ID 集合与预期完全一致；宿主、子任务和回读事件 ID 唯一。
- 所有时间位于最后确认和快照之间，汇总停写时间等于最晚事件时间。
- 独立回读在停写后、快照前确认 `pendingWrites=0`。

证据缺失、非法成员、时间冲突或作用域错误均显示“停写证据待核”。

## 9. 时间与稳定详情键

- 无可信总量时不显示百分比。
- `stage` 为 `null`、数组或非对象时按未记录处理，不中断页面。
- 时间使用带时区 ISO 8601；候选按 `Asia/Shanghai` 格式化。
- 正常稳定键：
  - `action:{actionId}:evidence`
  - `main:agent:{agentId}:receipts`
  - `main:agent:{agentId}:artifacts`
  - `layout-04:agent:{agentId}:receipts`
  - `layout-04:agent:{agentId}:artifacts`
  - `message:{messageId}`
  - `case:{caseId}:artifacts`
  - `exception:{exceptionId}:evidence`
  - `status-legend`
- 任一身份重复或缺失时使用 `@identity-pending-{位置}` 降级键，仅用于本次渲染，不能作为刷新恢复身份。

真实刷新后的展开状态与焦点恢复由最终接入版验收，本静态候选不实现刷新。
