# 设计说明

## 1. 约束从哪来

- 投递与执行必须由目标应用**原桌面宿主**承接：同一会话、账户、工作区、上下文；
  同一会话 ID 只是校验条件之一，还要确认实际执行发生在正确宿主。
- 原会话的记忆、全局/项目规则、沙箱与原生审批照常生效；跨端消息只是材料或建议。
- 转发工具只转发材料与状态，**审批由用户在原应用处理**。
- 开发期只用合成数据，不改原应用配置，不开发远控/调试端口。

## 2. 数据模型

| 表 | 关键字段 | 说明 |
| --- | --- | --- |
| `tasks` | task_id、status、candidate_json、acceptance_state | 首版只允许一条活动主任务 |
| `branches` | task_id+role、branch_id、status、handback_state、review_state、current_attempt、blocker | 固定三角色 |
| `attempts` | attempt_no、dispatch_id、state、target_host、target_session_id、stop_state、children_stop_state | 每次派发一行，目标宿主与会话落库 |
| `messages` | msg_id、from_role、to_role、kind、refs、state | 只传材料与状态 |
| `receipts` | receipt_id、kind（handback/review）、payload_sha256、state | 接受与拒绝都留档 |
| `bindings` | role、host、session_id、evidence_json、verified | 入口证据门控 |
| `events` | seq、type、payload | 唯一事实源；投影可重建 |

## 3. 状态机（关键不变量）

- 分支尝试：`delivering → delivered/queued/unknown/failed`；`delivered → timed_out/handed_back`；
  `timed_out → stopped`（必须停写确认+子任务确认）。
- **同一分支同时最多一个活动尝试**；`current_attempt` 单调递增；建任务时 task 与三个 branch 在**一个事务**里写入。
- 新尝试的允许条件：分支状态属于「可重开」（`pending` / `blocked` / `rework`）；上一尝试为终态；
  若上一尝试 `timed_out`/`stopped`，其 `stop_state` 与 `children_stop_state` 都必须为 `confirmed`。
  已 `handed_back`/`reviewed` 的分支不能直接重派，必须先 `review --decision reject` 或 `task cancel`。
- 投递 `unknown`：分支 `blocked`，只能 `verify-delivery` 读回；确认已送达才恢复，确认未送达转 `failed` 后才可重派。
  `timeout` 对 `unknown`/`delivering` 一律要求先读回，避免"读回失效 + 停写无法确认 + 不能重派"的死锁。
- 交回：仅当前轮次、仅 `delivered` 状态、仅本人角色可提交；`handback_state ∈ {final, draft, failed}`。
- 评审：仅 Codex；只接受 **当前轮次最近一次交回**（回执 `attempt_no == current_attempt`，且分支处于 `handed_back`）。
- 验收：仅 Codex；要求三分支 `review_state=accepted`、评审回执属于当前轮次、当前尝试为 `handed_back`，与交回状态独立。
- 停写：`stop-confirm` 必须同时满足子任务已确认 + 适配器 `stop()` 读回 `confirmed`；投递未知/中断态必须先 `verify-delivery`。

## 4. 幂等、并发与留档

**跨进程写锁**：CLI 每条命令先取 `state/hub.lock` 文件锁（Windows `msvcrt` / 其它 `flock`，等待上限 30 秒），
再执行「读当前状态 → 判断 → 写事件与投影」。没有这把锁时，两个进程可能同时读到 `current_attempt=0`
而各投递一次——已用 4 进程并发回归用例锁死该行为。只读看板不持有写锁。

| 情况 | 行为 |
| --- | --- |
| 重复派发（活动尝试仍在） | `already_dispatched`，不新建尝试 |
| 重复回执（同 ID 同内容） | `applied=false, duplicate=true`，返回原回执 |
| 同 ID 不同内容 | `receipt_conflict`，另存一条 rejected 留档 |
| 错轮次 / 迟到回执 | 不推进；写一条 `state=rejected` 回执留档 |
| 重复消息 ID 且内容不同 | `message_conflict`，不静默当重复 |
| 重复消息 ID 且内容相同但未送达 | 返回 `message_not_delivered`（非 0 退出），排队/阻塞消息可用 `poll` 推进或重发 |
| 回答不属于本任务的消息 | `task_mismatch`，不跨任务挂回答 |
| 已取消任务 | `task_closed`，不能验收/派发；`cancel` 会终止活动尝试并释放单任务名额 |
| 投递结果未知 | 禁止重派与停写确认，只允许读回（参照 Agent Talk MCP 的"结果未知不重发"） |

## 5. 冻结候选核对

- 任务可带 `commit / exe_sha256 / asar_sha256`。
- **开工**：`dispatch --candidate-dir` 现场计算 EXE 与 ASAR 哈希，与冻结值逐项比对；
  不一致或缺少核对证据 → 该端 `blocked`，不新尝试。
- **回执**：`handback --observed`（或 `--candidate-dir`）带实际哈希；不一致 → 回执 rejected + 分支 blocked。
- **收据留痕**：回执里的 `refs`（证据路径/引用）随 receipt 落库，`collect` 原样返回。
- 实际运行轮次（attempt_no）、命令退出码、断言结果、证据路径由 `runs/` 归档。

## 6. 适配器契约

```
probe(binding)                        -> 缺口列表（空=可用）
deliver(envelope)                     -> {state: delivered|queued|unknown|blocked|failed, detail}
poll(envelope)                        -> 同上（排队推进）
verify(envelope)                      -> {state: delivered|not_delivered|...}
stop(envelope)                        -> {state: confirmed|unconfirmed}
```

- `SelfAdapter`（codex）：不跨进程，只做状态确认。
- `SyntheticAdapter`（开发默认）：文件驱动假宿主；可注入忙/离线/未知/错宿主/错会话/停写确认。
- `HostBridgeAdapter`：真实桥接传输。要求绑定已核验 + 桥接清单/ token / 能力齐全（含 **host**、**session_id**、**account**、**workspace**），所有端点受真实投递开关与回环约束
  + `verified=true` + 24 小时内；即便全部满足，真实传输未接入仍返回 `blocked`，并受
  `TRISESSION_ALLOW_REAL_DELIVERY=1` 二次开关约束。

## 7. 与参考项目的关系

- Agent Talk MCP：借鉴"精确会话绑定、requestId 幂等、结果未知时只读回不重派、发送前落盘"。
- Agent AutoLoop：借鉴"任务状态持久化、忙时排队、超时与待核"。
- 本实现为独立 Python 标准库代码，**未复制**上述项目源码；许可与提交见 `THIRD_PARTY_NOTICES.md`。

## 8. 安全边界（摘要）

- 防误操作：门控、哈希、轮次绑定、停写读回、重复回执留档。
- 防看板泄露：token 必填、消息只给元数据、会话 ID 脱敏、库缺失 503 不建库、只读方法。
- **不防**：同用户进程改库/证据、自报 `--actor`、伪造本地证据文件。完整威胁模型与真实阶段加固清单见 [SECURITY.md](SECURITY.md)。


## 三类配置（本轮）

- Harness 配置 `config/harnesses.json`：决定 self / synthetic / bridge 适配器；`--mode synthetic` 会强制非 self 适配器为合成（开发自检），native 才使用桥接。
- 会话绑定：`bind` 记录已核实宿主、会话、账户、工作区与 Harness；换职责不迁移会话。
- 派工单：`task create --plan` 记录参与者、Harness、会话引用、任务职责、准写范围；默认三端，第四端只用合成适配器演示。

