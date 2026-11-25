# DSH 字段、状态与边界夹具确认单 · 2.2.0 K01–K08 返修候选

- 发起方：Kimi Code（只读窗口设计）
- 接收方：DSH「调研 | SampleApp」；由 Codex 经授权渠道转交
- 发起日期：2026-11-20，Asia/Shanghai
- 对象：`design/v2.2.0-k01-k08-r2-candidate`
- 当前状态：**待 DSH 实际确认；未对齐、未批准集成**
- `dshConfirmation = pending`；确认项目前为 0
- 渠道说明：当前 Kimi 会话没有直接呼叫 DSH 原会话的授权工具。本文件是可转交确认单，不是 DSH 回复或确认证据。

请 DSH 逐项回复“接受 / 需修改 / 无法实现”，注明实际字段、状态枚举和缺失时的投影形状。只读源码、前端自测和子 Agent 审查均不能代替 DSH 确认。

回复必须绑定本次交接单独提供的 `delivery-manifest.json` 实算 SHA-256，并说明核对的候选目录。该哈希不写入本文件，以免形成“文档包含哈希、清单又覆盖文档”的循环。若哈希或目录不一致，请先停止确认并要求重新交接。

## 1. 快照、来源与空态

建议公开字段：

```text
contractVersion / contractStatus
synthetic
source.kind / origin / snapshotId / testFixture / connectedToNativeSessions
snapshotAt
task = null | object
agents[] / userActions[] / messages[] / exceptions[]
```

待确认：

1. 候选阶段使用 `2.2.0 / candidate-awaiting-dsh-confirmation`；双方确认后再改为 `frozen-for-codex-review`，是否接受？
2. `testFixture=true` 时必须 `connectedToNativeSessions=false`，界面固定显示“测试夹具 · 模拟真实来源 · 未连接”；旧 `labels.js` 不得覆盖，是否接受？
3. 空库采用 `task=null`、`agents=[]`；非法容器必须保留结构问题，不得显示为正常空库，是否接受？
4. 真实、合成和模拟真实来源如何由后端防伪？`/snapshot.js` 响应本身是否保证不含标题、正文、回执原文、工件内容、路径、完整哈希和原始引用？

## 2. 参与者、组合身份、伪标识与顺序

建议字段：

```text
agents[].id / harness / sessionRef / hostRef / syntheticExtension
agents[].activity.state
agents[].assignment.id / currentAttemptId
agents[].receipts[].sequence
```

待确认：

1. 布局 ID 按 Unicode NFKC + trim 后非空、区分大小写且在布局内唯一；原会话身份以 `hostRef + sessionRef` 组合判重。两个布局 ID 指向同一会话时，卡片、消息、收证、汇总和操作提示均待核，是否接受？
2. 发送端和接收端都按布局 ID 与宿主+会话组合校验；重复、未知或缺失发送端不得只影响发送名称而保留合法消息链，是否接受？
3. 候选公开投影把事件、工件和任务原始 ID 映射为 `REF-n`，非 Well-known Agent 映射为 `AGENT-n`，会话/宿主/来源/快照分别映射为 `SESSION-n`、`HOST-n`、`SOURCE-n`、`SNAPSHOT-n`。后端是否接受在公开响应前完成同等映射，并保证同快照关联一致？伪标识不用于跨快照持久恢复。
4. 当前尝试与 `sequence` 是否由宿主冻结并单调递增？执行中换绑、旧尝试和序号冲突是否均待核？
5. `syntheticExtension` 必须为布尔；任何真值均只用于布局，不进入真实三端、验收或合并，非法类型待核，是否接受？

## 3. 逐消息、独立传输事件、收证与 Codex 汇总

建议字段：

```text
messages[].binding / dispatchReceipt / deliveryReceipt
messages[].state = delivered
messages[].response.deliveryReceiptId
agents[].receipts[].messageBinding
messages[].receiverReceiptLink / codexSummaryReceiptLink
messages[].receiverReceiptId / codexSummaryReceiptId  # 旧字段如存在须合法且等于显式链接 ID
```

`binding` 和 returned 回执 `messageBinding` 的公共键：

```text
messageId / senderAgentId / senderHostRef / senderSessionRef / senderAttemptId / senderAssignmentId
recipientAgentId / recipientHostRef / recipientSessionRef / recipientAttemptId
assignmentId / dispatchReceiptId / messageDeliveryReceiptId
```

建议链接形状：

```text
receiverReceiptLink = {
  receiptId, messageId, responseReceiptId,
  sourceRef, sourceVerified, messageBinding
}
codexSummaryReceiptLink = {
  receiptId, messageId, responseReceiptId, acceptanceId,
  sourceRef, sourceVerified, messageBinding
}
```

对应实际回执除相同 `sourceRef/sourceVerified`、完整 `messageBinding` 和自身当前分支 `branchBinding` 外，收证须提供 `responseReceiptId`，汇总须提供 `responseReceiptId` 与 `acceptanceId`。收证不得早于该消息交回；汇总不得早于该消息有效验收，且均不得晚于快照。收证实际类型为 returned、汇总实际类型为 progress；状态非法不认定。

待确认：

1. `dispatchReceipt.id` 与 `deliveryReceipt.id` 是否由独立事件生成，且所有消息的派工/送达传输事件 ID 在全快照唯一？跨消息复用、错绑或同 ID 是否统一待核？
2. 是否接受上述显式链接？若已有等价字段，请给出准确名称与形状。非法旧链接 ID 是否不得被投影为缺失后继续验收？
3. 所有来源的“已送达”是否均要求完整派工/送达绑定和有效时序，而非仅凭两个时间字段？公开模式另要求 `state=delivered`。
4. 派工、送达、returned、发送方收证和 Codex 汇总是否都能冻结到同一消息、宿主、会话、响应回执和当前尝试？换绑、旧尝试、未送达、迟到或错绑是否统一待核并进入异常聚合？
5. 消息 ID、发送端或接收端重复/缺失/未知是否身份待核？是否保证不从“同尝试最新交回”、文案、阶段或时间推断回复与验收？

## 4. 回执、工件与验收的独立核验

建议公开字段：

```text
receipts[].verification = {
  registeredStatus, currentStatus, comparisonStatus
}
receipts[].artifacts[].verification = {
  registeredStatus, currentStatus, comparisonStatus
}
receipts[].branchBinding / acceptances[].branchBinding = { agentId, hostRef, sessionRef, attemptId, assignmentId }
acceptances[].verificationState / artifactIds / sourceRef / sourceVerified / contentRef / contentVerified
```

建议状态语义：

- `registeredStatus`：交回时登记摘要的可信状态，例如 `verified / missing / unknown`。
- `currentStatus`：当前字节实算状态，例如 `verified / unreadable / missing / unknown`。
- `comparisonStatus`：独立比较，例如 `match / mismatch / unknown`。
- 只有登记和当前均 `verified` 且比较为 `match`，最终验收才可显示已核；登记已核但当前不可读时分别展示，最终待核。
- returned 回执的非空状态仅 `completed` 可继续；缺失/`null` 仅作旧兼容。失败、取消、未知、大小写/空白变体、对象、数组等均待核。请确认实际成功枚举。
- 旧尝试失败回执只保留历史结构提醒，不污染当前有效尝试；请确认后端如何区分历史问题和当前否决。

待确认：

1. 是否接受上述字段和枚举？请提供实际状态值，不要由窗口猜测。
2. 登记摘要与当前实算是否来自独立证据，而非同一当前值填两次？可信来源、算法、规范化、内容快照及最终验收时的字节重检如何提供？
3. 工件漂移或不可读是否撤销旧评审并保持待核？单项异常时其他卡片是否继续可读？
4. `artifactIds` 必须完整、非空、规范化唯一且与交回工件集合一致；缺字段、非法成员或子集均待核，是否接受？
5. 同 ID 验收重复仅在来源非空、已验证且完整原始内容一致时幂等去重；公开投影额外要求一致且已验证的 `contentRef/contentVerified`，否则待核。真实来源与内容一致性证明如何生成、校验？
6. 回执和验收绑定 `{agentId,hostRef,sessionRef,attemptId,assignmentId}` 及逐消息实际收证/汇总引用能否由后端冻结提供？无法提供时是否接受待核？

## 5. 取消与停写

取消待办无需 `branch`，但需：

```text
userActions[].type = cancel
cancelEvidence.targetAgentId
cancelEvidence.request = {
  eventId, time, state, sourceRef, sourceVerified,
  hostRef, sessionRef, taskId, attemptId
}
cancelEvidence.stop = {
  state, stoppedAt,
  scope: { hostRef, sessionRef, taskId, attemptId },
  host: { eventId, stoppedAt, hostRef, sessionRef, taskId, attemptId },
  expectedSubtaskIds,
  subtasks: [{ id, eventId, stoppedAt, hostRef, sessionRef, taskId, attemptId }],
  pendingWritesEvidence: {
    eventId, checkedAt, pendingWrites,
    hostRef, sessionRef, taskId, attemptId
  }
}
```

待确认：

1. 请求、`stop.scope`、宿主、每个子任务和独立回读必须匹配当前任务、目标参与者、宿主、会话和当前尝试；旧任务或旧会话自洽证据不得确认当前取消/停写，是否接受？
2. 取消不是超时，内部使用 `cancel-stop`，不伪造 `ack-timeout/threshold=0`；公开异常类型如何命名？
3. 请求 `eventId` 不得与宿主、任一子任务或独立回读事件 ID 复用；不同取消待办也不得复用同一请求事件 ID，是否接受？
4. 重复待办 ID 与取消请求复用是否分别保留原因并待核，不重复显示“停写已确认”？
5. 明确 `expectedSubtaskIds=[]` 才表示无子任务；缺失、非法成员、空白或重复 ID 均待核。独立回读必须作用域一致且 `pendingWrites=0`，是否接受？
6. 全部停写证据有效也只显示“待 Codex 确认取消”，窗口自身不确认取消、不恢复写入，是否接受？

## 6. 异常、公开投影与同源 CSP

待确认：

1. 稳定异常类型建议至少包括 `ack-timeout / delivery-unknown / message-undelivered / receipt-hash-mismatch / receipt-error / projection-invalid`；未知类型待核，是否接受？
2. 字段和值是否按真实结构路径校验类型、上下文枚举及带时区时间？非法值丢弃并记录固定脱敏路径，是否接受？
3. 缺失或非法 `receipts/acceptances/artifacts/artifactIds/expectedSubtaskIds/subtasks` 不得清洗成空列表或合法子集；五类非法顶层成员保留 `null`，二次投影也须保留问题且问题列表幂等，是否接受？
4. 外部 `projectionIssues` 只能保留真实结构路径；哈希、路径、canary、原始引用及分段编码统一降级为 `projectionIssues`，不得原样进入公开响应，是否接受？
5. `/snapshot.js` 响应本身必须是已脱敏公开投影，不能依赖前端遮罩；请 DSH 在后端实现同等白名单与伪标识映射。
6. 保留同源 `snapshot.js` 与 CSP `script-src 'self'; connect-src 'none'`；不得加载跨域脚本。旧 `labels.js` 不得覆盖测试来源，DSH 计划如何修正？
7. 窗口不审批、不合并、不恢复写入；单项损坏不导致全页空白，是否接受？

## 7. 请求确认的 52 个存储合成夹具

全部位于 `projection-fixtures.json`，显式 `testFixture=true`，不含真实会话数据。构成为 32 个基础夹具、7 个 K 系列主反例、13 个相邻反例；另有不存入文件的生成式 `null` 成员、10001 项列表和二次投影幂等测试。

### 32 个基础夹具

| 夹具 | 预期 |
| --- | --- |
| `empty_initialized` | 暂无任务、0 卡，不报错 |
| `cancel_without_branch` | 无 `branch` 可渲染；取消请求/停写缺证据时待核 |
| `cancel_confirmed` | 作用域和停写证据有效时，仅“待 Codex 确认取消” |
| `cancel_wrong_task_scope` | 旧任务证据不得确认当前取消 |
| `cancel_request_reuses_host_event` | 请求复用停写事件 ID 时待核 |
| `native_legacy_shape` | 模拟真实来源标识明确；旧投影缺证据待核 |
| `fourth_blocked` | 第四卡为合成扩展端且阻塞，不进入真实试点 |
| `fourth_accepted_cannot_merge` | 扩展端证据完整也不可合并 |
| `fourth_string_extension_flag` | 非布尔扩展标记记结构问题且不可合并 |
| `message_pending` | 消息缺绑定/送达证据时待核 |
| `projected_verified` | 完整合成公开证据可显示已交回/已验收，且无结构问题 |
| `projected_unreadable` | 当前不可读使最终验收待核 |
| `projected_registered_current_unreadable` | 登记已核和当前不可读分别展示 |
| `projected_missing_receipts` | 缺回执列表不得当成尚无交回 |
| `projected_missing_acceptances` | 缺验收列表不得当成待验收 |
| `projected_invalid_artifact_ids` | 非法成员不得被过滤成合法集合 |
| `projected_missing_artifact_ids` | 缺工件清单不得显示已验收 |
| `projected_invalid_subtask_list` | 非法子任务清单不得显示确认停写 |
| `receiver_receipt_before_message` | 不显示早于消息/交回的收证时间 |
| `receiver_receipt_wrong_message` | 错消息收证不得进入当前消息时间线 |
| `summary_receipt_wrong_acceptance` | 错验收汇总不得进入当前消息时间线 |
| `projected_failed_returned` | 失败回执不得验收或合并 |
| `projected_unknown_returned_state` | 任意未知非空状态不得验收或合并 |
| `projected_object_returned_state` | 对象状态不得被省略后沿用验收 |
| `projected_response_receipt_missing` | 回复回执待核进入异常聚合 |
| `projection_idempotent_invalid` | 非法容器经二次投影仍保留结构提醒 |
| `prototype_agent_id` | 原型键形状不导致页面崩溃 |
| `invalid_receipt_kind` | 未知回执类型不得按进度回执处理 |
| `duplicate_message` | 重复消息身份待核且详情键唯一 |
| `long_public_ids` | 长公开标识保持可读且无横向溢出 |
| `private_and_embedded_hash_ids` | 原始私有编号不透传，嵌入哈希编号无效 |
| `private_extension_id` | 扩展场景原始编号不透传 |

### 7 个 K 系列主反例

| 夹具 | 预期 |
| --- | --- |
| `k01_non_independent_transport` | 派工与送达同事件 ID 时待核 |
| `k02_malformed_public_scalars` | 非法标量、枚举和时间脱敏降级 |
| `k03_timeout_foreign_scope` | 外来作用域停写证据不得确认 |
| `k04_duplicate_native_identity` | 同宿主+会话的重复布局身份全链路降级 |
| `k05_invalid_extension_member` | 非法扩展成员保留局部占位和待核 |
| `k06_extension_acceptance_not_applicable` | 扩展端头部与详情均验收不适用、不可合并 |
| `k07_duplicate_cancel_id` | 重复取消待办待核且不重复确认停写 |

### 13 个相邻反例

| 夹具 | 预期 |
| --- | --- |
| `k01_cross_message_event_reuse` | 跨消息复用传输事件待核 |
| `k01_invalid_legacy_link_ids` | 非法旧收证/汇总 ID 不得被省略后绕过 |
| `k03_cross_session_timeout_reuse` | 跨会话超时停写证据不得确认 |
| `k03_cross_session_cancel_reuse` | 跨会话取消停写证据不得确认 |
| `k04_duplicate_sender_identity` | 重复发送端使消息链身份待核 |
| `k04_unknown_sender` | 未知发送端使消息链身份待核 |
| `k05_unresolved_extension_ref` | 未知扩展引用保留局部待核 |
| `k05_invalid_extension_container` | 非法扩展容器不得清洗成合法空态 |
| `k02_projection_issue_injection` | 恶意问题字符串、哈希、路径和分段编码不回显 |
| `k02_contextual_enum_misuse` | 枚举必须匹配字段所在上下文 |
| `k02_nested_invalid_structures` | 非法嵌套结构保留脱敏问题且二次投影幂等 |
| `k07_reused_cancel_request_event` | 不同待办复用取消请求事件待核 |
| `historical_failed_return_does_not_poison_current` | 历史失败回执不污染当前有效尝试 |

## 8. 回复记录（只能由实际 DSH 回复填写）

```text
确认人 / 原会话：pending（无实际回复）
确认时间（含时区）：pending
确认渠道与可核回复引用：pending
核对的候选目录：pending（请求确认 design/v2.2.0-k01-k08-r2-candidate）
核对的 delivery-manifest.json SHA-256：pending
已接受字段和状态：pending（当前确认项 0）
需修改或无法实现项：pending
已确认夹具：pending（0 / 52）
未确认夹具：全部 52 个存储夹具及生成式反例
明确不批准的范围：pending；当前不发布供集成
```

在以上记录有真实 DSH 回复并核对候选哈希前，本候选始终保持“待 DSH 确认”，不得发布供集成。源码对照、自检结果和子 Agent 审查均不得填入确认人或回复引用。

## 9. 第二轮新增待确认项与夹具

上一轮 55 文件候选的 Codex 复审为 FAIL，旧 28 文件候选的回复不适用于本候选。请明确回复本 R2 目录及交接中单独提供的 manifest SHA-256，逐项确认线上契约版本、验收 `artifactIds`、登记/当前/比较公开核验状态、双端冻结消息绑定、实际收证回执的响应 ID 与汇总验收 ID、完整子任务清单与独立停写回读。不同字段名或不可提供时，请列等价方案或标注无法实现；当前无可信证据时显示待核。

`r2-evidence/independent-fixtures.json` 包含 45 个显式 `testFixture=true` 的第二轮样例；`r2-evidence/independent-results.json` 含 51 项测试结果和逐样例渲染结果。重点核对合法发送端替换、双端换绑、收证/汇总错绑、事件冲突、扩展端收发、重复普通合并/取消待办、非法扩展容器、旧尝试失败且 ID 非法、隐藏哈希冲突、列表截断和显式阻塞待办；原 52 个夹具仍在 `projection-fixtures.json`。

回复请记录确认人及原会话、含时区确认时间、确认渠道与可核回复引用、目录及 manifest 实算哈希、逐项接受/需修改/无法实现/待确认。没有实际回复前，所有项目仍为 pending；本请求不是确认记录。
