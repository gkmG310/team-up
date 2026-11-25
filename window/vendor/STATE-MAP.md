# 状态映射与证据契约

## 契约冻结

- 契约版本：`2.1.0`
- 状态：`frozen-for-codex-review`；仅冻结待 Codex 独立复审，不表示已批准 DSH 接入。
- 本版冻结布局方向、参与者列表、状态语义、证据字段、降级规则和稳定详情键。
- 页面所有卡片与状态均为离线合成样例，未连接原会话。真实试点只有 Codex / DSH / Kimi Code 三端。

状态文字是权威展示，颜色与图标只辅助扫描。

## 1. 统一证据模型

```text
快照来源 source
  └─ 参与者 agents[] / 合成扩展场景 extensionScenario
      └─ 本次任务 assignment
          └─ 当前尝试 assignment.currentAttemptId
              └─ 交回 receipts[kind=returned]
                  ├─ 回执 ID、尝试 ID、有效时间
                  ├─ 回执登记哈希 / 实算哈希
                  └─ 工件 ID、文件名、工件 SHA-256
                      └─ Codex 验收 acceptances[]
                          └─ 验收 ID、尝试 ID、回执 ID、验收时间、工件哈希表
```

- `receipts[]` 同时保存 `progress` 与 `returned`；只有 `returned` 参与交回和验收判定。
- `acceptances[]` 是独立证据，不能由交回、阶段完成或绿色样式推导。
- Agent 卡、工件、合并待办、跨端消息和边界样例均调用同一个 `evaluateBranch()`，不接受各自预设的完成状态。
- 同一记录证据齐全时，必须同时显示「Agent 已交回」与「Codex 已验收」。

## 2. 来源与参与者字段

| 字段 | 含义 | 降级 |
| --- | --- | --- |
| `source.kind` | 快照来源类型；Demo 固定 `synthetic` | 非合成来源未接入时不得冒充真实运行 |
| `source.snapshotId` | 快照标识 | 缺失显示「未编号」 |
| `source.connectedToNativeSessions` | 是否连接原会话；Demo 固定 `false` | 缺失按未连接处理 |
| `snapshotAt` | 快照时间，带时区 ISO 8601 | 非法时显示「时间未记录」，超时时长不计算 |
| `agents[]` | 真实试点的参与者列表 | 空列表显示「暂无参与 Agent」 |
| `agents[].harness` | Harness / 运行宿主，如 `codex`、`dsh`、`kimi-code` | 缺失显示「Harness · 未记录」 |
| `agents[].sessionTitle` | 会话显示信息，不是凭据或权限来源 | 缺失显示「目标会话 · 未记录」 |
| `agents[].role` | 本次任务职责 | 缺失显示「职责未记录」 |
| `agents[].activity.state` | 尚无当前交回时的原生执行状态 | 未知、缺失或伪称已交回/已验收时显示待核，不猜测完成 |
| `assignment.currentAttemptId` | 当前尝试，验收必须与其匹配 | 缺失时当前交回和验收均待核 |

参与者 ID 必须是字符串，按 Unicode NFKC 规范化并去除首尾空白后非空；比较区分大小写。主 `agents[]` 是唯一性范围；规范化后重复或缺失时，相关卡片、工件、待办和消息均显示身份待核，不能取第一条。冲突卡片使用仅供本次渲染的 `@identity-pending-{位置}` 键，不能用于刷新恢复；正常 ID 经 `encodeURIComponent` 编入稳定键。

`extensionScenario` 是独立四卡布局场景。`participantRefs` 引用三个合成主卡，`agents[]` 只包含「合成扩展端」。该场景不产生真实派工、验收或合并资格。

## 3. 最新有效交回

对当前尝试内的 `returned` 回执：

1. 回执 ID 与尝试 ID 必须非空，回执 ID 在该参与者所有交回中唯一；缺失或重复时整体待核。
2. 每条当前交回必须有带时区的有效 ISO 8601 `time`，且不晚于 `snapshotAt`；存在无效记录时整体待核。
3. 当前尝试中只要任一交回提供 `sequence`，则所有当前交回都必须有互不相同的整数序号，按序号倒序选最新；部分缺失、重复或无效时待核。
4. 全部没有 `sequence` 时按时间倒序选最新，前两条时间相同则待核。
5. 当前尝试缺失时，不得把未绑定回执当作有效当前交回。生产环境应提供由宿主维护的单调 `sequence`，不能依赖不同机器的时间戳。

最新交回变化后，旧回执和旧验收保留为历史证据，但不能继续驱动当前状态。

## 4. 哈希判定

| 状态 | 条件 | 界面 |
| --- | --- | --- |
| `verified` | 登记值与实算值均为合法 SHA-256，且相同 | 哈希已核 |
| `missing` | 任一值缺失 | 哈希缺失 · 待核 |
| `unknown` | 任一值存在但不是 64 位十六进制 | 哈希无法核对 · 待核 |
| `mismatch` | 两个合法 SHA-256 实际不同 | 哈希不匹配 · 待核 |

只有 `mismatch` 可以显示「哈希不匹配」。登记、实算、工件和验收哈希均先要求是字符串，再验证 64 位十六进制；数组、对象、数字等不得隐式转换。缺失、格式错误、无法读取均显示待核，不得声称不匹配。

工件还必须具备合法 `id` 与 `sha256`，工件集合须非空且 ID 唯一。工件缺失或哈希不合法时，关联分支、工件、待办和消息统一待核。Demo 不读取工件字节或计算真实哈希，两个值均为合成输入；正式接入必须由可信适配器对工件实际内容计算 `sha256`，并记录算法、规范化和来源。

## 5. Codex 验收判定

一条验收只有同时满足以下条件才有效：

- 验收 `id` 是 NFKC 规范化并去除首尾空白后非空的字符串；唯一范围是同一参与者的验收记录集合。存在可解析的 `acceptedAt`。
- 同一参与者内同 ID 重复投递：只有每条都有相同非空 `sourceRef`、`sourceVerified=true`，且完整内容规范化键序后完全一致，才可幂等去重；来源缺失/未验证、内容冲突或无法证明一致均待核。Demo 的来源验证标记只是合成数据，真实可信来源需适配器提供。
- `acceptedAt` 不早于对应交回时间，交回及验收时间均不晚于快照时间。
- 相同最新回执的验收证据不得相互冲突；存在一条有效及一条冲突验收时整体待核。
- `attemptId` 等于当前 `assignment.currentAttemptId`。
- `receiptId` 等于当前尝试的最新有效交回 ID。
- 回执登记哈希与实算哈希一致。
- 验收 `artifactHashes` 的工件 ID 集合与最新交回完全一致，无缺失或多余项。
- 每个验收哈希与对应工件的实际 SHA-256 完全一致。

| 判定 `acceptanceState` | 界面 | 条件 |
| --- | --- | --- |
| `accepted` | 已验收 | 上述证据全部有效 |
| `pending` | 待验收 | 当前交回有效，尚无验收记录 |
| `reaccept` | 待重新验收 | 只有旧尝试 / 旧回执验收，或新交回已替换被验收回执 |
| `verification` | 待核 | 缺字段、时间无效、哈希异常、工件集合不符或最新记录无法确定 |
| `none` | 未验收 | 当前尝试尚无有效交回 |

### 合成覆盖

| 场景 | 交回证据 | 验收证据 | 结果 |
| --- | --- | --- | --- |
| 主场景 Kimi | 当前尝试 `AT-K-04`，最新回执 `R-K-09` | `CA-K-09` 与两项工件哈希匹配 | 同时显示已交回、已验收 |
| 主场景 DSH | 当前尝试 `AT-D-04`，最新回执 `R-D-09` | 无当前验收 | 已交回、待验收 |
| `CASE-NEW-01` | 新回执 `R-CASE-02` 属于 `AT-CASE-02` | `CA-CASE-01` 只属于旧尝试与旧回执 | 已交回、待重新验收 |
| `CASE-HASH-02` | 实算回执哈希缺失 | 无有效验收 | 待核，不显示哈希不匹配 |
| `CASE-HASH-03` | 登记值与实算值不同，验收工件哈希也不同 | 不能沿用 `CA-CASE-04` | 待核、哈希不匹配 |

## 6. 八状态与优先级

| ID | 文字 | 主要来源 | 文字色 / 底色 | 图标 |
| --- | --- | --- | --- | --- |
| `pending-receipt` | 待接收 | 派工已登记，未确认接收 | `#5b6875` / `#edf0f4` | `circle-dot` |
| `executing` | 执行中 | 原生执行状态证据 | `#315f7e` / `#e7eff6` | `play` |
| `waiting-context` | 等待上下文 | 等待回复、证据或重新验收 | `#59687a` / `#ebeff4` | `clock` |
| `pending-approval` | 待审批 | 有效合并资格仍需用户原应用审批 | `#4f5e78` / `#e9edf4` | `shield-alert` |
| `returned` | 已交回 | 当前尝试存在有效交回 | `#365f78` / `#e7eef4` | `send` |
| `codex-accepted` | 已验收 | 当前最新交回的验收证据全部匹配 | `#2f6070` / `#e6eff3` | `badge-check` |
| `blocked` | 阻塞 | 超时或其他无法安全推进状态 | `#914844` / `#f9ecec` | `octagon-pause` |
| `needs-verification` | 待核 | 字段、哈希、顺序或证据冲突 | `#655b49` / `#f2f0ec` | `scan-search` |

一个主会话有多个工作项时，选取顺序：阻塞 → 待核 → 待审批 → 等待上下文 → 执行中 → 待接收 → 已交回 → 已验收；同级再按有效回执顺序倒序。其余工作项进入详情，不丢弃。

该多工作项排序是正式接入要求，本 Demo 每个参与者仅展示一个任务分支，未实现多工作项聚合。同一工作项的「已交回」与「已验收」是两个并列事实，不用上述优先级隐藏其中一项；分支阻塞时卡片显示阻塞并锁定合并，但仍可查看已发生的交回与验收证据。

## 7. 待办与消息共用判定

### 合并待办

`userActions[].branch` 通过 `agentId + receiptId` 引用证据分支：

- 当前最新交回且验收有效：显示「待审批」，引导用户回 Codex 原应用确认范围。
- 新交回、旧尝试或旧回执：显示「待重新验收」，原审批失效，不引导合并。
- 哈希或字段待核：显示「待核」，保留核对提示，合并保持锁定。
- 看板永远没有合并、审批或恢复写入按钮。

### 跨端消息

- `已送达`：合成样例的发送与接收时间有效且在快照之前，是传输状态，不是 Agent 交回；缺失或时间倒序时显示待核。生产仍须提供逐消息的送达回执。
- `已交回`：`response.deliveryReceiptId` 必须唯一引用返回回执；消息 `binding`、独立 `dispatchReceipt`、`deliveryReceipt`、回执 `messageBinding` 的消息 ID、接收 Agent、会话 `sessionRef`、当前尝试、派工 ID 及派工/送达回执 ID 均相互匹配。
- 派工与送达回执时间须分别等于消息发送与送达时间，交回时间不早于送达，验收时间不早于交回。时间顺序只是必要条件，不代替明确关联。
- `已验收`：消息引用的回执就是当前分支的最新交回，且通过统一验收判定；历史消息不得继承先于发送或送达的交回，也不得借用后续无关回执的验收。
- 回复被新交回替换时显示「待重新验收」，不得借用新交回的验收编号；身份、绑定、证据或时间异常时显示「待核」。传输时间有效时仍可独立显示「已送达」。
- 详情分别展示「传输 / Agent 回执 / Codex 验收」，不能用一个状态覆盖三者。无回复的 Q-011 只是聚合送达合成示意，不证明逐接收端真实送达。
- 生产需由可信适配器冻结 `recipientSessionRef`、`recipientAttemptId`、`assignmentId`、`dispatchReceiptId`、`messageDeliveryReceiptId`，并提供逐消息回执和交回绑定；排队期间换绑或缺失均待核。

## 8. 超时与停写

### 超时，停写待确认

- `type = ack-timeout`
- `stop.state = unknown`
- 已超过 `timeoutAfterSeconds`，但宿主、子任务或回读证据未到齐。
- 显示「阻塞」「超时，停写待确认」「停写状态：待确认」。
- 不得显示已停写时间，不得声称 `pendingWrites=0`。

### 宿主及子任务已确认停写

只有以下证据齐全才显示确认停写：

- `stop.state = confirmed`
- `type` 必须为 `ack-timeout` 且达到阈值；未知异常类型一律待核，不显示超时或确认停写。
- `stop.scope` 的 `hostRef`、`taskId`、`attemptId` 必须为规范化后非空字符串，并与宿主、每个子任务和独立回读逐一匹配。
- `stop.host.eventId` 与有效 `stoppedAt`，并提供完整的 `stop.expectedSubtaskIds` 清单；明确空数组表示无子任务，缺失不等于空。宿主、子任务及回读 ID 必须为 NFKC 规范化并去除首尾空白后非空的字符串。
- `stop.subtasks` 的 ID 集合与预期清单完全一致，每个子任务均有唯一 ID、唯一事件 ID 与有效 `stoppedAt`；宿主和子任务事件 ID 不得重复。
- 所有停写事件时间均不早于最后确认时间，且不晚于快照时间。
- 汇总 `stop.stoppedAt` 等于最晚的宿主/子任务停写时间，且不早于最后确认时间加超时时长。
- 独立 `stop.pendingWritesEvidence` 必须有不同于停写事件的 `eventId`、`pendingWrites = 0` 和 `checkedAt`；回读时间不早于汇总停写时间且不晚于快照。

证据缺失、时间冲突或字段不全时显示「停写证据待核」，不能显示确认停写。

## 9. 阶段、时间与稳定详情键

- 无可信总量时不显示百分比。显示阶段文字和最近回执时间。
- `stage.total` 缺失、非法或大于 20 时只显示阶段名；不生成虚假阶段条。
- 所有时间使用带时区 ISO 8601；Demo 固定按 `Asia/Shanghai` 格式化。
- 稳定详情键：
  - `action:{actionId}:evidence`
  - `main:agent:{agentId}:receipts`
  - `main:agent:{agentId}:artifacts`
  - `layout-04:agent:{agentId}:receipts`
  - `layout-04:agent:{agentId}:artifacts`
  - `message:{messageId}`
  - `case:{caseId}:artifacts`
  - `exception:{exceptionId}:evidence`
  - `status-legend`

真实刷新后的展开状态与焦点恢复由最终接入版验收，本静态 Demo 不实现刷新。
