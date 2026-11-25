# 看板快照契约（Kimi 2.1.0，供独立窗口/验收消费）

- 契约版本：`contractVersion = "2.1.0"`，`contractStatus = "frozen-for-codex-review"`
- 接口：`GET /api/board/snapshot?task=<id>`（需 `X-Board-Token`，仅回环）
- 实现：`src/trisession/snapshot.py:build_snapshot`
- 设计冻结：`window/vendor/`（逐文件哈希见 `window/FROZEN.json`）

## 顶层字段

| 字段 | 说明 |
| --- | --- |
| `contractVersion` / `contractStatus` | 固定 `2.1.0` / `frozen-for-codex-review` |
| `synthetic` / `source` | 合成标记与来源；`connectedToNativeSessions` 按实际适配器复算 |
| `snapshotAt` / `scenarioId` | 任务最后更新时间与任务 ID（无任务为 `no-task`） |
| `task` | 空库也返回合法空任务对象（`id=no-task`），窗口不得因 `task:null` 崩溃 |
| `agents[]` | 参与者：`id/name/harness/sessionTitle/sessionRef/role/syntheticExtension/activity/assignment/receipts/acceptances/subagents` |
| `messages[]` | 仅已确认送达的消息；每条含 `binding/dispatchReceipt/deliveryReceipt/response` |
| `userActions[]` | 所有条目都有 `agentId/type/branch`（取消为 `U-CANCEL` + `branch.agentId=codex`） |
| `exceptions[]` | 超时停止证据、投递/回执待核、未送达消息；`stop.state=confirmed` 必须带宿主、子任务与独立回读证据 |
| `backendMissingForProduction[]` | 真实接入仍缺字段/能力 |

## 逐消息归属（2.1）

- `binding`：`messageId/recipientAgentId/recipientSessionRef/recipientAttemptId/assignmentId/dispatchReceiptId/messageDeliveryReceiptId`。
- `dispatchReceipt` 与 `deliveryReceipt` 的 ID、消息 ID、接收会话、尝试、派工 ID 必须与 `binding` 逐项一致。
- `response.deliveryReceiptId` 只指向**本次交回显式绑定该消息**的回执（`handback --message-ref <msg>`）；
  无显式绑定则 `response=null`，只展示传输态，不借用分支最新交回。
- 无逐消息送达回执的消息不进入 `messages[]`，只在 `exceptions[]` 标待核。

## 哈希与工件

- 交回时对可读证据/工件实算 SHA-256 并落库；工件 `sha256` 为契约允许的完整值（设计验收比对需要）。
- `receiptHash.registeredSha256` 是交回时登记的内容摘要，`actualSha256` 是投影时从已存证据/工件重算的摘要；
  两者不一致或任一工件不可读→不输出 `receiptHash`（该项待核），其余卡片保持可读。
- 最终验收前重算评审绑定的工件；字节漂移→撤销评审、任务回 `collecting/pending`。

## 空库 / 取消 / 真实来源

- **空库**：返回合法空任务快照；窗口渲染空状态，不报错。
- **取消中**：任务状态 `cancel_requested` 不因迟到交回/读回被覆盖；`U-CANCEL` 带合法 `branch`。
- **真实来源/夹具**：冻结 2.1 前端只接受合成 Demo 形状；`synthetic=false` 或形状不兼容时，
  窗口输出明确降级页（标注「夹具/真实来源未接入冻结设计」，展示任务与参与者状态），不 0 卡。

## 安全规则

1. 不返回消息正文、原始会话 ID、凭据；会话只给 `MSK-…` 脱敏引用。
2. 不返回回执原文；编号、状态、脱敏时间为契约允许字段。
3. 字段缺失/冲突一律降级为待核；不得由前端或投影补造证据。
4. 看板只读连接、缺库 503 且不建目录；token 只在受控进程与回环请求中使用。
