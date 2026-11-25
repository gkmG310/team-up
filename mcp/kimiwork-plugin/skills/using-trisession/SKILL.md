---
name: using-trisession
description: 使用三原试点 MCP 工具领取并交回一个已授权任务
---

当用户要求领取三原试点任务时：

1. 调用 `trisession_list_tasks` 查看当前接入端有权领取的任务；只选择用户明确指定的任务。
2. 调用 `trisession_claim_task` 领取任务。若返回 `duplicate=true`，说明同一回执已存在，
   不要重复执行，也不要新建第二个任务。
3. 执行任务时只访问任务返回的范围；不读取或上传与本任务无关的文件。
4. 完成后调用 `trisession_submit_result`，传入：
   - `taskId`、`claimReceiptId`（第 2 步返回值）
   - `summary`、`assertions`
   - `evidence`/`artifacts`：每项必须包含真实可读的 `path`，服务端会实算 SHA-256
5. 返回的 `receiptId` 与 `state` 是可读回凭据；最终验收由 Codex 在试点侧独立完成，
   插件不代替审批，也不修改任务/令牌/工作区。
