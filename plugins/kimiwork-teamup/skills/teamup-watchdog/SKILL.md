---
name: teamup-watchdog
description: 按端认领 Team Up 卡片、看门狗自动等待与原地热自修交付
---

# Team Up Kimi Work 接单与看门狗协议

本协议随 Kimi Work 插件清单 `kimi.plugin.json` 提供，供 Kimi Work 加载插件后开箱即用：通过内置 `teamup` MCP 服务等待、认领、交付并原地热自修 Team Up 卡片。

## 1. 按端归属原则

- 本插件仅处理 `eligibleRoles` 显式指派给 `<WORKER_ROLE>` 的卡片；绝不抢占无头 CLI 默认池卡片。
- 默认池不包含 `<WORKER_ROLE>`。只认领 `teamup_wait_for_card(auto_claim=True)` 返回的卡片；若拿到的卡片未显式包含 `<WORKER_ROLE>`，立即停止且不要修改任何文件。
- 不要使用 CLI、手工命令或其他端身份代领、抢单或改写不属于 `<WORKER_ROLE>` 的卡片。

## 2. 全自动看门狗循环（零空转 Token）

目标工具已在当前可调用列表时，按完整名称直接调用。仅当目标尚不可调用且列在有效 `<tools_added>` 公告中时，才用 `select_tools` 加载一次；收到 `Loaded` 或 `Already available` 后直接调用，不重复选择。两处均没有则报告未就绪，不猜名。

```text
teamup_wait_for_card(timeout_sec=300, auto_claim=True)
```

- 阻塞等待由 MCP 看门狗服务端完成，不轮询、不空转 Token。
- 有单：立即读取回包字段（驼峰命名）`card.dispatchId`、`card.worktreePath`、`card.paths`、`card.summary`、`card.verifyCommands`，并务必检查 `card.artifactType`、`card.issueVersion`、`card.confirmedDecisions`（用户已拍板决定与备注，必须严格遵守）与 `card.artifactSpec`（如文件交付目标路径），按 `card.artifactType` 进入下方对应工作目录。调用 `teamup_heartbeat` / `teamup_submit_card` / `teamup_release_card` 时，把 `card.dispatchId` 传给蛇形参数 `dispatch_id`。
- 按 `card.artifactType` 区分工作目录与交付方式：
  - `code` 卡片：进入 `card.worktreePath` 开发，仅修改 `card.paths` 批准路径下的文件。
  - `file` / `controlled_op` 卡片：按 `card.artifactSpec`（如目标输出路径）与 `card.workspacePath` / `card.worktreePath` 交付。
  - `consult` / `research` 非代码只读卡片：`card.worktreePath` 为空，仅在 `card.workspacePath` 只读查阅，不改写代码文件，并将结构化结论通过 `teamup_submit_card(dispatch_id, summary, passed=True)` 提交。
- 无单：长会话按需续等（再次调用 `teamup_wait_for_card(timeout_sec=300, auto_claim=True)`），否则直接退出，不做无意义探测。
- 字段示例：回包使用驼峰 `card.dispatchId`、`card.worktreePath`、`card.paths`、`card.summary`、`card.verifyCommands`；工具入参使用蛇形 `dispatch_id`，其值取 `card.dispatchId`。

## 3. 严格写域与进度心跳

- 领单后除 `card.dispatchId`、`card.paths`、`card.summary`、`card.verifyCommands` 外，务必检查 `card.artifactType`、`card.issueVersion`、`card.confirmedDecisions`（用户已拍板决定与备注，必须严格遵守）以及 `card.artifactSpec`（如文件交付目标路径），并严格遵守 `card.confirmedDecisions` 与 `card.issueVersion`。
- 按 `card.artifactType` 落位工作目录：`code` 卡片进入 `card.worktreePath` 开发，仅修改 `card.paths` 批准路径下的文件；`file` / `controlled_op` 卡片按 `card.artifactSpec` 与 `card.workspacePath` / `card.worktreePath` 交付；`consult` / `research` 非代码只读卡片 `card.worktreePath` 为空，仅在 `card.workspacePath` 只读查阅，不改写代码文件。
- 只修改 `card.paths` 批准路径下的文件；越界写入会被写域门禁拦截。
- 全部代码改动都在返回的 `card.worktreePath` 内完成（`consult` / `research` 只读卡片仅在 `card.workspacePath` 只读查阅），不要在 worktree 外修改主仓，不要切换分支、重置仓库或触碰 `.git` 内部文件。
- 长耗时步骤（安装依赖、长测试、批量修改等）调用 `teamup_heartbeat(dispatch_id, message)` 刷新看板进度并续约：其中 `dispatch_id` 传 `card.dispatchId`；`message` 写清当前步骤与下一步。

## 4. Option A 原地热自修（最多 3 次提交）

1. 在 `card.worktreePath` 内按卡片要求完成修改。
2. 先做本地自测：运行验收命令确认通过，并核对所有改动都落在 `card.paths` 批准写域内。
3. 调用 `teamup_submit_card(dispatch_id, summary, passed=True)` 提交：其中 `dispatch_id` 传 `card.dispatchId`；`summary` 简洁写明改动与自测结果（可选传入当前模型名 `model` 与已知精确 `usage`，未知切勿填 `0`）。
4. 检查返回：若返回 `retryInPlace: true`，严格按 `outOfScopePaths` 或 `verifyFailure` 在同一个 `card.worktreePath` 内原地修复后重新提交——`outOfScopePaths` 指出越界路径，需还原或移除越界改动；`verifyFailure` 指出失败检查项，需针对失败原因修复并重新自测。
5. 原地热自修最多 3 次提交；仍失败时停止并按返回失败信息上报，不要丢弃当前 `card.worktreePath` 或重新认领其他卡片。

## 5. 搭配 Kimi Work `automation` 定时接力

在 Kimi Work 的 `automation` 中新建定时任务，每 5-10 分钟触发一次，用于彻底解决长会话上下文膨胀与重启断线。任务指令直接复制：

```text
Team Up Kimi Work 定时接力：每次触发先调用一次 teamup_wait_for_card(timeout_sec=60, auto_claim=True)。无单立即结束本次任务（无单秒退不占上下文），不解释、不等待、不轮询。有单则按 teamup-watchdog 协议检查 card.artifactType、card.issueVersion、card.confirmedDecisions（必须严格遵守）与 card.artifactSpec，按 card.artifactType 落位：code 卡片进入返回的 card.worktreePath 且仅修改 card.paths 批准路径下的文件，file / controlled_op 卡片按 card.artifactSpec 与 card.workspacePath / card.worktreePath 交付，consult / research 非代码只读卡片仅在 card.workspacePath 只读查阅（card.worktreePath 为空，不改写代码文件）；回包驼峰字段 card.dispatchId 传给工具蛇形参数 dispatch_id（如长耗时步骤调用 teamup_heartbeat(dispatch_id, message) 刷新进度并续约）；本地自测核对 card.verifyCommands 通过后调用 teamup_submit_card(dispatch_id, summary, passed=True)，若返回 retryInPlace: true 则按 outOfScopePaths 或 verifyFailure 在同一 card.worktreePath 内原地热自修并重新提交（最多 3 次提交）。交付后继续调用 teamup_wait_for_card(timeout_sec=60, auto_claim=True) 自动做完并交回当前积压卡片，直到无单立即退出。
```
