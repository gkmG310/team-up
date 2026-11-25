# 三端适配状态（返修后，2026-11-20）

## 配置来源

- Harness 适配器：`config/harnesses.json`（样例 `harnesses.example.json`），决定 self/synthetic/bridge。
- 会话绑定：`bind --role <session-key> --harness ...`，记录宿主、会话、账户、工作区与证据。
- 派工单：`task create --plan <json>`，记录参与者/Harness/会话引用/任务职责/准写范围；默认三端，可加第四端合成参与者。

## 总表

| 端 | 绑定标题 | 传输 | 定向投递 | 送达读回 | 停写确认 | 当前状态 |
| --- | --- | --- | --- | --- | --- | --- |
| Codex | 调研官 \| 新能力 | `self`（主会话自执行） | 不适用 | 状态自确认 | 无外部进程 | 可用 |
| DSH | 调研 \| SampleApp | `bridge`（HostBridge v1） | 已实现 | 已实现（按 delivery_id/消息回执） | 已实现（`/stop` 须 confirmed） | **真实宿主桥未接入 → blocked** |
| Kimi | 你是谁 | `bridge`（HostBridge v1） | 已实现 | 同上 | 同上 | **真实宿主桥未接入 → blocked** |

- 协议与仿真验证：`bridges/README.md`、`bridges/host_bridge_sim.py`、`tests/test_rework.py:BridgeTransportTest`。
- 真实投递还需：宿主侧实现 `/health` `/deliver` `/receipt/<id>` `/stop`；`config/<role>.bridge.json` + token 文件；
  绑定证据（host/account/workspace/session_id/host_version/method/checked_at，24h 内）；`TRISESSION_ALLOW_REAL_DELIVERY=1`。
- 证据或桥接任一缺失 → 该端 `blocked`，错误信息写明缺口（缺少哪一项），不会静默降级为新会话代跑。

## 开跑前核对（probe）

1. 绑定 `verified=1` 且证据未过期；
2. 桥接清单字段齐全、能力含 `deliver/readback/stop`；
3. `/health` 可达，且回报的 host/account/workspace/session 与绑定一致；
4. 消息回执必须携带该消息自己的 `delivery_id/host/session_id/observed_at`。

## 受影响项登记

入口若要求改变规则/权限/审批/会话归属，用 `bind --affected ... --blocked-reason ...` 登记，
绑定强制为未核验并保持 blocked；看板 `pending` 会展示该端与受影响项。

## 本轮未做（由 Codex 统一测试阶段完成）

- DSH/Kimi 真实桌面桥接进程；
- 真实会话中的上下文/记忆/规则/原生子 Agent/审批连续性四项必验；
- Windows WebView2 真实 DPI / 窗口验收（窗口实现已提供，见 `window/README.md`）。



## 第二轮复验 F08 门禁（2026-11-20）

- `/health` 必须完整返回 host、session_id、account、workspace；缺项或不匹配→probe 缺口，拒绝派工。
- 令牌必填：`token_file` 必须解析到 config 真实路径内（拒绝同名兄弟目录/绝对路径/`..` 逃逸），
  缺令牌时所有真实请求被拒绝。
- 桥接传输只允许回环端点（http/https、无凭据、hostname 为 127.0.0.1/localhost/::1）；
  默认跟随重定向被禁用，3xx 直接失败。
- 仍为 BLOCKED：DSH/Kimi 原桌面侧 `/health /deliver /receipt /stop` 与真实身份证据未接入。
