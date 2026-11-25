# 原桌面桥接传输（HostBridge v1）

`src/trisession/adapters.py:HostBridgeAdapter` 实现了 DSH / Kimi 原桌面的定向投递、
该消息自己的送达回执、读回与停写确认。本轮**验证的是线协议与适配器逻辑**；
真实宿主侧的桥接进程尚未接入，因此真实投递仍保持 blocked（见 docs/ADAPTER_STATUS.md）。

## 协议（仅回环 HTTP）

清单：`config/<role>.bridge.json`

```json
{
  "host": "dsh-desktop",
  "account": "<登录账户>",
  "workspace": "<工作区>",
  "session_id": "<原会话 ID>",
  "base_url": "http://127.0.0.1:39001",
  "token_file": "config/<role>.token",
  "capabilities": ["deliver", "readback", "stop"]
}
```

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 返回 host/account/workspace/session_id/capabilities，用于开跑前核对 |
| POST | `/deliver` | 投递派发或消息；应答必须带 `delivery_id`；送达时附 `receipt{receipt_id,delivery_id,host,session_id,observed_at,evidence}` |
| GET | `/receipt/<delivery_id>` | 读回该 delivery 的送达状态与回执 |
| POST | `/stop` | 读回指定任务、尝试的停写状态。真实模式的确认须附经授权观察者签名的独立读回证据。 |

认证与门控：所有端点（含 health/receipt/stop）都要求 `TRISESSION_ALLOW_REAL_DELIVERY=1` 且 `base_url` 为回环地址；`token_file` 必须位于 config 目录内。`Authorization: Bearer <token>`；token 从 `token_file`（优先）或
`TRISESSION_<ROLE>_BRIDGE_TOKEN` 读取，不写入代码或日志。

## 适配器行为

- `probe`：绑定已核验 + 清单字段/能力齐全 + `/health` 可达且会话一致，才视为入口可用。
- `deliver`：未设置 `TRISESSION_ALLOW_REAL_DELIVERY=1` → blocked；桥接拒绝连接 → blocked；
  连接后超时/中断 → **unknown**（可能已送达，只能读回，不重派）。
- `verify` 按 `delivery_id` 读回。`stop` 的 `confirmed` 是第一项条件。真实模式还校验任务、尝试、冻结宿主、会话和代次、完整子任务停写，以及最后停写后的独立零待写证明。签发者必须在受保护部署中登记该宿主与来源类型。证据不足时保留原写锁。
- 消息回执必须与消息自己的 `delivery_id/host/session_id` 逐项匹配，分支派发记录不能代替。

## 仿真器（本轮验证用）

`bridges/host_bridge_sim.py` 实现同一协议的宿主侧仿真，供测试与人工联调：

```bat
python bridges\host_bridge_sim.py --role dsh --host dsh-desktop \
  --session-id <SID> --account <A> --workspace <W> --port 39001 \
  --state-file state\bridge-dsh.json --token <TOKEN>
```

`tests/test_rework.py:BridgeTransportTest` 用该仿真器验证了投递 → 回执 → 读回 → 停写全链路。
仿真器不是合成捷径：适配器走的是与真实桥完全相同的 HTTP 与回执校验路径。

## 真实宿主接入待办（由 Codex 统一测试阶段完成）

1. 在 DSH / Kimi 原桌面侧实现上述四个端点，并保证投递进入**指定原会话**（不是新会话）。
2. 填写清单与 token 文件（ACL 仅当前用户），采集 `config/<role>.evidence.json` 证据（宿主/账户/工作区/会话/版本/时间）。
3. 先只读任务验证 `/health`、`/deliver` 与 `/receipt`，再验证 `/stop`。
4. 若宿主入口要求改变规则/权限/审批/会话归属，按 `docs/ADAPTER_STATUS.md` 记录受影响项并保持 blocked。

