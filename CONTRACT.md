# Team up 并行开发冻结契约（CONTRACT.md）

> 多端并行开发共享的**冻结签名与独占文件边界**。任何执行分支不得修改共享冻结签名文件；需要新能力时先由主控端更新本契约后再派发。

---

## 1. 共享核心入口（唯一写入口，严禁旁路）

- `src/trisession/core.py`：`Service` 是任务、绑定、尝试、交回、消息、主控代次（SQLite 事务内强校验）和计划确认闸门（`confirm_plan`）的唯一写入口。
- `src/trisession/mcp_server.py`：`ToolServer` 固定五工具清单（`trisession_list_tasks`、`trisession_claim_task`、`trisession_submit_result`、`trisession_send_message`、`trisession_read_inbox`）。`source="real"` 强制开启逐调用证明准入（默认封闭）。
- `src/trisession/board.py`：只读 HTTP 看板服务，暴露 `/api/snapshot`、`/api/board`、`/api/needs-you`（人工介入聚合路由）。
- `src/trisession/scheduler.py`：只读建议型调度器（`schedule_plan`、`list_templates`、`sync_quotas_from_ccswitch`、`probe_presence`），**仅输出建议，绝不自动切换主控权**。

## 2. 职责与独占文件边界（防并发踩文件）

| 角色 / 分支 | 默认承担端 | 独占可写范围（`exclusive_paths`） | 禁区 |
| --- | --- | --- | --- |
| **项目主控** | Codex / Antigravity（唯一写者，事务代次锁） | `CONTRACT.md`、总表、计划确认与终验（终验权默认保留 Codex） | 不与执行分支并写同一业务文件 |
| **前端主力 / DEMO** | Kimi Code（主）/ Kimi Work（替补） | `window/kimi_vendor/**`、前端规范与 DEMO 目录 | 不改 `src/trisession/**`、`mcp/tools.json` |
| **后端核心框架** | Codex（主）/ Antigravity（协助） | `src/trisession/core.py`、`src/trisession/mcp_server.py`、`src/trisession/board.py` | 不改 `window/kimi_vendor/**` |
| **后端简单任务并发** | OpenCode（免费主力）/ DSH（大额并发）/ Z-Code（免费替补） | 派工单指定的独立模块文件与对应 `tests/test_*.py` | 不改共享核心签名与其他分支独占文件 |

## 3. 并发防错铁律

1. **Plan-First 双闸门**：高难度或多分支并发任务启用 `require_plan_confirm=True`，主控确认独占文件表后方允许 `dispatch`。
2. **退出码 0 不算成功**：宿主动作为 `send_failed` 或 `unknown` 时，重放必须保持非零/待核，绝不伪造成功回执。
3. **写锁连续性**：存在未确认停写（`write_state="writing"`）或活动主任务时，禁止切换主控与复用写域。
