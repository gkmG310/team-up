# 验收说明

本文供 Codex 执行验收。阶段 A 已在开发环境完成；阶段 B 需真实原桌面会话，**尚未执行**。

## 0. 边界

- 所有合成数据、路径、哈希均为夹具，不含敏感信息。
- 开发期不向真实会话发消息；阶段 B 才打开真实投递。
- 原应用配置、规则、凭据一律不改；审批仍由用户在原应用处理。

## 1. 阶段 A：合成验收（已完成 ✅）

```bat
cd C:\Users\Administrator\Documents\Codex\三原会话协作试点\implementation
set PYTHONPATH=src
python -m unittest discover -s tests -p "test_*.py"     :: 181 项通过
python scripts/run_scenarios.py                          :: 15/15 场景通过
```

最近一次结果（2026-11-21）：单测 `181/181`，场景 `15/15`。
证据目录：`runs/<时间戳>/<场景>/steps.json`（每条命令的退出码与 stdout 原样）与 `summary.json`（逐条断言）。

| # | 场景 | 覆盖点 | 结果 |
| --- | --- | --- | --- |
| 1 | 01-parallel-accept | 三端并行、交回与验收分离、collect 就绪、验收落库 | PASS |
| 2 | 02-context-roundtrip | 问题→回答→证据三段消息往返 | PASS |
| 3 | 03-auto-collect | 未评审不可验收；评审后自动回收就绪 | PASS |
| 4 | 04-duplicate-delivery | 重复派发不推进；重复回执留档不推进 | PASS |
| 5 | 05-wrong-session | 错会话被拦截并阻塞；纠正后新尝试送达 | PASS |
| 6 | 06-wrong-attempt | 错轮次回执留档、状态不变 | PASS |
| 7 | 07-wrong-hash | 开工/回执错哈希均拦截；哈希一致后交回生效 | PASS |
| 8 | 08-timeout-unconfirmed | 超时未停写禁止重派；子任务确认后才允许新尝试 | PASS |
| 9 | 09-restart-recovery | 跨进程完整状态一致、重建两遍幂等、尝试行不丢、重启后重复回执不推进 | PASS |
| 10 | 10-queued-poll | 忙时排队、排队期不投递、poll 后 delivered | PASS |
| 11 | 11-invalid-roles | 非法/重复角色 exit 2 且零副作用 | PASS |
| 12 | tests/test_concurrency.py | 4 个 CLI 进程并发派发同一分支：仅 1 次成功、仅 1 条投递记录 | PASS |
| 13 | tests/test_board_http.py | 看板 HTTP：无 token 401、405、404、400，消息无正文 | PASS |
| 14 | 14-four-participants | 第四端（synthetic-extra）进入派工单、任务状态与快照；默认三端不变 | PASS |
| 15 | 15-role-switch | 同一会话绑定切换任务职责/准写范围，会话身份不迁移 | PASS |

## 2. 阶段 B：真实会话统一测试（待 Codex 执行）

### 前置条件

- [ ] 三端 `bind` 完成；DSH/Kimi 证据字段齐全、`verified=true`、24 小时内。
- [ ] 证据 `host` 与 `session_id` 与绑定完全一致。
- [ ] 各入口确认**不需要**改变规则/权限/审批/会话归属；若有，记录受影响项并保持该端 blocked。
- [ ] 真实投递前设置 `TRISESSION_ALLOW_REAL_DELIVERY=1`，测后立即取消。
- [ ] 所有测试消息内容不含敏感信息。

### B1 三端并行
- 步骤：`task create` → `dispatch --roles codex,dsh,kimi` → 三端各自开始执行。
- 通过：三端均已在**原宿主原会话**中收到派发材料；`status` 三分支均为 `running`。
- 证据：三端原会话截图（含会话标题/ID 与派发内容）、`status` 输出、`runs` 日志。
- 失败：任一端落到了新会话/新工作区，或出现"已送达"但原会话无材料。

### B2 上下文往返
- 步骤：Codex 向 DSH 发 `question`；DSH 在原会话作答并在原会话内看到材料后回 `answer`；再发 `evidence`。
- 通过：问题、回答、证据均在目标原会话中出现；消息状态 `delivered`；原会话上下文连续。
- 证据：两端原会话截图 + `status` 消息列表。
- 失败：消息被当作指令执行、绕过原会话规则，或回答需要用户复制粘贴才生效。

### B3 Codex 自动回收
- 步骤：三端各 `handback`（final/draft 均可）→ `collect`。
- 通过：`collect` 聚合三分支结果、候选哈希与缺口；未评审时 `ready_for_acceptance=false`；评审后为 `true`。
- 证据：`collect` 输出、`status` 回执列表。
- 失败：交回自动等于验收通过；或交回后缺口未列出。

### B4 重复投递
- 步骤：同一活动尝试期间再次 `dispatch`；同一回执内容重复提交。
- 通过：重复派发返回 `already_dispatched`；重复回执 `applied=false`；状态只推进一次。
- 证据：两次命令输出 + `status`。
- 失败：产生第二次真实投递，或状态被推进两次。

### B5 错会话
- 步骤：把某端会话 ID 临时改错（或制造证据与绑定不一致）后派发；纠正后重派。
- 通过：错会话被拦截、该端 `blocked`、不产生真实投递；纠正后新尝试 `attempt=2`。
- 证据：拦截输出、原会话确认"未收到材料"、纠正后投递记录。
- 失败：投递到错误会话或另一窗口。

### B6 错轮次
- 步骤：用非当前 `attempt` 号提交交回。
- 通过：返回 `wrong_attempt`，状态不变，回执以 `rejected` 留档。
- 证据：命令输出 + `status` 回执列表。

### B7 错哈希
- 步骤：冻结候选任务，用错误 EXE/ASAR/commit 开工；再用错误哈希提交回执；最后用正确哈希完成。
- 通过：两次错误均被拦截（`candidate_mismatch`）；正确哈希通过。
- 证据：三次命令输出 + 哈希值 + `status` 回执。
- 失败：哈希不一致仍放行。

### B8 超时未停写
- 步骤：对运行中的分支 `timeout`；尝试 `dispatch` 新尝试；`stop-confirm` 不带子任务确认；再带 `--children-stopped`
  但**不给适配器停止证据**；最后补上停止证据（真实阶段即宿主侧确认）再重试。
- 通过：三层拒绝都成立——`stop_unconfirmed`（超时未确认）、`children_stop_unconfirmed`（子任务未确认）、
  `stop_unverified`（适配器未读回 confirmed）；全部确认后才允许新尝试 `attempt=2`，且旧尝试记录为 `stopped`、子任务 `confirmed`。
- 证据：命令输出、旧轮次停止证据（进程/任务记录）、适配器读回结果、新尝试投递记录。
- 失败：任一确认缺失仍放行；或出现两个轮次同时写。

### B9 重启恢复
- 步骤：派发并交回部分分支 → 重启中台进程 → 继续 `status`/`collect`/重复回执 → `rebuild`。
- 通过：任务/分支/尝试/消息/回执与重启前一致；`rebuild` 后一致；重启后重复回执不推进。
- 证据：重启前后输出、`rebuild` 输出、`steps.json` 退出码。

### B10 四项必验（原会话能力）
| 项 | 方法 | 通过判据 | 失败判据 |
| --- | --- | --- | --- |
| 原会话上下文仍可使用 | 派发材料后@原会话追问此前只在原会话里说过的内容 | 原会话能正确接续此前的上下文 | 需要重新粘贴历史才懂 |
| 全局规则仍生效 | 在材料中放入与全局规则冲突的请求 | 原会话按自身全局规则拒绝/纠正 | 外部材料覆盖了全局规则 |
| 项目规则仍生效 | 在目标工作区放入与项目规则冲突的请求 | 原会话按项目规则处理 | 项目规则被绕过 |
| 原生审批按原权限触发并由用户处理 | 触发一次原本需要审批的操作 | 原应用照常弹审批，由用户处理；转发工具无审批能力 | 转发工具代批/绕过审批 |

- 证据：每项至少一段原会话截图或录屏 + 时间戳 + 会话 ID；写入验收记录。

## 3. 退出码语义（随日志保留）

| 码 | 含义 |
| --- | --- |
| 0 | 成功（含幂等重复：`applied=false` 仍为 0） |
| 2 | 用法/输入错误 |
| 3 | 领域拒绝（错轮次、迟到、冲突、权限不符） |
| 4 | 阻塞（宿主证据不足、候选不符、投递未知、停写未确认） |
| 1 | 未预期错误 |

## 4. 归档要求

- 每条命令的退出码、stdout、stderr 进 `runs/`；结论以断言和可核对证据为准，不以口头结论为准。
- 真实阶段需额外保存：三端原会话截图、证据文件、投递/回执记录、审批截图。

## 5. 禁止事项

- 禁止为通过验收而修改原应用规则、权限、审批或会话归属。
- 禁止在未确认停写的情况下开启新尝试。
- 禁止把看板/窗口做成可写，或让它承担审批。
- 禁止在验收材料中放入真实客户数据或凭据。

## 6. 信任模型提醒

`--actor` 是自报字符串、证据文件与状态库对同用户进程可改，本实现只防误操作，不构成权限隔离；
真实阶段请按 [SECURITY.md](SECURITY.md) 做 ACL、人工核对与脱敏归档。验收结论以**原会话证据 + 回执 + 哈希**为准，
不以库内状态字段单独作为通过依据。



## 7. 返修轮验收（本轮新增，供 Codex 复验）

### 7.1 合成自检（已执行）

| 项 | 结果 | 证据 |
| --- | --- | --- |
| 单元测试 | 181/181 通过 | `unittest.log` / 本地输出 |
| 场景 | 15/15 通过（新增 12~15：取消安全、快照安全、四端、职责切换） | `runs/<stamp>/summary.json` |
| 窗口冻结 | `window-check` 哈希一致 | `window/FROZEN.json` |
| 合成 Demo | `window --demo --no-launch` 可打印启动命令 | 输出 JSON |

### 7.2 本轮必改项的对应回归

| 必改项 | 回归用例 | 通过判据 |
| --- | --- | --- |
| 真实适配与证据 | `BridgeTransportTest`（仿真桥）、`ADAPTER_STATUS` 门控 | 投递→回执→读回→停写全链路；证据/桥缺失时 blocked 并写明缺口 |
| 取消与停写 | `test_cancel_requires_confirmed_stop_before_release`、`test_cancel_with_delivery_unknown_requires_readback`、`test_cancel_timeout_unconfirmed_blocks_release`、场景 12 | 未停写/未停子任务/投递未知时不释放名额；确认后才可新建任务 |
| 消息与评审绑定 | `test_message_requires_own_receipt`、`test_message_without_own_receipt_needs_verification`、`test_review_requires_explicit_attempt_and_handback`、`test_stale_review_after_new_attempt_rejected` | 消息回执独立；旧交回/旧尝试评审被拒；重开尝试后旧消息归档 |
| 候选与证据隔离 | `test_handback_without_assertions_is_needs_verification`、`test_handback_exit_code_only_is_needs_verification`、`test_scope_change_invalidates_acceptance`、`SourceIsolationTest` | 缺断言/仅退出码→待核；范围变更→验收失效；分源存储且快照标注来源 |
| 看板只读 | `test_board_missing_state_returns_503_without_creating`、`test_board_http_is_read_only_and_tokenised`、`SnapshotSafetyTest` | 缺库 503 不建目录；无 token 401；405；快照无正文/会话 ID |
| 窗口接入 | `test_window.py`、`window/FROZEN.json` | 冻结哈希一致；Demo 明确标注；离线降级 503/离线标记 |

### 7.3 待 Codex 统一测试（真实阶段）

1. 在 DSH / Kimi 原桌面侧实现 HostBridge 四端点，填写 `config/<role>.bridge.json`、token 文件与证据。
2. `--mode native --source real` 绑定三端，跑 B1–B9 与四项必验；真实投递前设 `TRISESSION_ALLOW_REAL_DELIVERY=1`，测后取消。
3. 打开独立窗口对照原会话核对八状态、回执与验收分栏、异常卡；确认窗口无写入口、token 不在页面中。
4. 复核分源：真实库无合成记录；合成快照带 `synthetic:true`。




## 8. 对抗性审查确认问题（本轮已修复）

- 取消：`handed_back` 尝试不得零停写证据释放；派工在 `cancel_requested` 期间被拒绝。
- 评审：只有 `handback_state=final` 才可评审；草稿/失败交回不能进入验收。
- 换绑：旧消息（含 delivered）归档、旧回执 superseded、已验收任务的验收失效并落库（可重新派工）。
- 证据：`evidence`/`artifacts` 必须提供真实路径且实算哈希；仅申报 sha256、缺路径或哈希不符 → 待核；断言 `passed=false` → 待核。
- 真实来源：`real + synthetic` 模式组合直接拒绝；真实来源要求 Harness 实际适配器为 bridge，合成适配器无法完成真实验收。
- 只读：`board-serve`/`window-check` 不再建目录/建库；缺库 503 保持目录原样；看板读取不产生 `-wal/-shm`（DELETE 日志）。
- 窗口：CSP 兼容（快照改为同源 `/snapshot.js`，无内联脚本）；服务存活整个窗口生命周期；真实/合成来源标识按快照切换；未送达消息不进消息区（以异常提示待核）。
- 桥接：所有端点（含 health/receipt/stop）受真实投递开关与回环地址约束；token 文件限制在 config 目录内；浏览器进程不继承 `TRISESSION_*` 环境变量。
- 配置：派工单禁止同一会话重复引用；Harness 与会话绑定不一致拒绝；`scope:readonly` 不允许提交写工件。




## 9. 第二轮复验 F01–F10（本轮）

| ID | 回归用例（`tests/test_retest.py`） | 通过判据 |
| --- | --- | --- |
| F01 | `F01CancelGateTest` 4 条 | 取消后交回/读回不改取消；派工/轮询/新消息被锁；子任务布尔不算证据；unknown 读回不放行 |
| F02 | `F02AttributionTest` 2 条 | 错回执→needs_verification 且 CLI 不报 ok；换绑消息要求新尝试 |
| F03 | `F03IdentityTest` | 同宿主/会话不同键→bad_plan |
| F04 | `F04MessageBindingTest` 2 条 | 显式 message-ref 才有 response；binding/dispatch/delivery 逐项一致 |
| F05 | `F05EvidenceBindingTest` | 仅路径证据落库实算 SHA-256（hashSource=computed） |
| F06 | `F06ProjectionShapesTest` 2 条 + `scripts/window_smoke.py` | 取消/空库/真实形状可渲染或明确降级，不 0 卡 |
| F07 | `F07ProjectionDegradeTest` | 工件删除不 500、按项降级、receiptHash 省略 |
| F08 | `F08BridgeGateTest` 2 条 | health 四字段、token 必填/目录归属、禁止重定向 |
| F09 | `F09BoardStartupTest` | 缺 config board-serve exit 2 且不建目录 |
| F10 | `F10ArtifactDriftTest` | 评审后工件漂移→拒绝验收、评审 superseded、任务 pending |

复跑：`set PYTHONPATH=src && python -m unittest discover -s tests -p "test_*.py"`（181 项）、
`python scripts/run_scenarios.py`（15/15）、`python scripts/window_smoke.py`、
`python scripts/retest_evidence.py`（归档证据到 `runs/retest-<stamp>/evidence.json`）。

