---
name: teamup-worker
description: Team Up 远程 MCP（geminiweb）全自动拉单执行协议：0 秒领单、无单秒退、按写域编辑与心跳续租、验证门禁热自修并循环清空队列。
---

# Team Up `geminiweb` 拉单执行协议（`teamup-worker`）

本技能用于驱动 Gemini Web 远程 MCP 连接器（服务地址形如 `https://<your-funnel-host>/mcp`）以标准协议领取并交付 Team Up 卡片。

## 核心执行流程

1. **立即领单与无单秒退**
   - 每次触发先调用 `teamup_wait_for_card(timeout_sec=0, auto_claim=True)`。
   - 若返回 `claimed` 为 `false`，立即回复“无单退出”并结束本次执行，禁止等待、轮询或重试。

2. **严格遵守卡片契约与写域边界**
   - 读取并核对 `card.dispatchId`、`card.artifactType`、`card.issueVersion`、`card.confirmedDecisions`、`card.artifactSpec`、`card.summary`、`card.paths` 与 `card.verifyCommands`，所有后续工具调用均传入 `dispatch_id = card.dispatchId`。
   - **`code` 卡片**：仅在 `card.paths` 批准写域内通过 `teamup_list_files`、`teamup_read_file`、`teamup_edit_file` 读取与修改代码。`teamup_edit_file` 的 `replace` 模式支持最大 `2 MiB` 的目标文件，单次编辑净增长上限为 `512 KiB`；严禁修改 `card.paths` 之外的文件。
   - **`consult` / `research` 卡片**：仅使用 `teamup_list_files`、`teamup_read_file` 只读核验并产出结论，严禁改写任何代码文件。
   - **`file` / `controlled_op` 卡片**：严格按 `card.artifactSpec` 交付目标产物，并留存可复核的回读依据。

3. **长步骤心跳续租**
   - 在多文件读取、复杂改造或反复验证等耗时步骤中，穿插调用 `teamup_heartbeat(dispatch_id, message)` 汇报阶段进度并顺延租约，防止租约过期回收。

4. **客观门禁验证与原地热自修**
   - 修改完成后调用 `teamup_run_verify(dispatch_id)` 执行卡片预设 `verifyCommands`。
   - 若验证失败或提交返回 `retryInPlace: true`，根据 `outOfScopePaths` 或 `verifyFailure` 在同一工作区内原地修复并重新验证提交（最多 3 次提交机会）；若确无法完成，调用 `teamup_release_card(dispatch_id, reason)` 主动释放卡片。

5. **全绿提交与循环清队**
   - 验证全部通过后，调用 `teamup_submit_card(dispatch_id, summary, passed=True)` 提交成果并写明清晰的交付摘要。
   - 每次提交成功后，再次调用 `teamup_wait_for_card(timeout_sec=0, auto_claim=True)` 领取并处理下一张排队卡片，循环执行步骤 2 至步骤 5，直到返回 `claimed` 为 `false` 时回复“无单退出”并结束。

## 安全红线

- 严禁在技能正文、提示词、代码改动或交付摘要中硬编码或泄露任何真实本机域名、OAuth Token、Client Secret、授权 PIN、私密文件路径或个人信息；需要举例时统一使用 `<your-funnel-host>` 等占位符。
- 严禁绕过 `card.paths` 写域限制或尝试读取 `.env`、密钥文件与符号链接目标。
