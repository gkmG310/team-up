# 第二轮返修 F01–F10 对照与证据

本轮针对 `acceptance\codex-dsh-retest-20261120-145154-556927\review-report.md` 的
F01–F10 逐项修复；每条都有可复跑的回归断言。

## 五项自检复跑

```bat
cd implementation
set PYTHONPATH=src
python -m unittest discover -s tests -p "test_*.py"     :: 159 tests
python scripts/run_scenarios.py                        :: 15/15
python -m trisession.cli --source synthetic window-check
python -m trisession.cli --source synthetic window --demo --no-launch
python scripts/window_smoke.py                         :: 正常/空库/取消三种形状
python scripts/retest_evidence.py                      :: 一键归档命令、退出码、日志
```

最近一次证据：`runs/` 下最新 `retest-*/evidence.json`（以生成时间戳目录为准）（命令、退出码、日志绝对路径、
候选清单哈希、FROZEN 哈希、Kimi manifest 哈希）。

## F01–F10 对照

| ID | 复验发现 | 修复 | 回归测试 | 判定 |
| --- | --- | --- | --- | --- |
| F01 | 取消后迟到交回/读回可冲掉取消；排队轮询与新消息仍投递；unknown→failed 无停写即释放；只传布尔即确认子任务停写 | 所有写入口统一 `_cancel_locked`；迟到交回/评审只留档不改取消；poll 跳过取消任务；新消息返回 `cancel_locked`；读回 not_delivered 保持 `write_state=unknown` 且必须停写；`--children-evidence` 必填 | `tests/test_retest.py::F01CancelGateTest`（4 条） | PASS |
| F02 | 错 delivery_id/host/session 的首次回执内部降级但 CLI 报 ok/delivered；读回错误回执仍记 delivered；换绑后新消息仍登记旧尝试 | 初次投递与读回复用 `_receipt_matches`；结果码按尝试终态；读回不匹配→`needs_verification`；换绑后消息要求新尝试 | `F02AttributionTest`（2 条） | PASS |
| F03 | 两个配置键指向同一宿主/会话仍可进同一派工单 | 派工单按实际 `(host, session_id)` 身份判重 | `F03IdentityTest` | PASS |
| F04 | 消息回复用目标分支最新交回填充，缺逐消息因果绑定 | 交回可 `--message-ref` 绑定消息；快照 `binding/dispatchReceipt/deliveryReceipt` 与回执 `messageBinding` 逐项一致；无显式绑定不展示 Agent 回执 | `F04MessageBindingTest`（2 条） | PASS |
| F05 | 证据仅给路径也可接受，回执未保存实算摘要 | 交回时对可读证据/工件实算 SHA-256 并落库（`hashSource=computed`）；不可读→待核 | `F05EvidenceBindingTest` | PASS |
| F06 | 取消状态 U-CANCEL 无 branch 导致窗口 0 卡；空库/真实来源形状崩溃；代理字符串补丁失效 | 快照 2.1 合法形状：取消 action 带 branch、空库返回空任务对象、真实来源/夹具走明确降级页；新冻结 2.1 前端不再需要代理补丁；Headless Edge 冒烟覆盖正常/空库/取消 | `F06ProjectionShapesTest`、`scripts/window_smoke.py` | PASS |
| F07 | 普通投影含完整哈希；工件不可读时快照 500 | 快照按项降级：不可读/漂移工件省略 `receiptHash`，其余卡片保持；`receiptHash` 仅在登记摘要与重算摘要一致且工件可读时输出；`SNAPSHOT-CONTRACT.md` 纳入候选清单 | `F07ProjectionDegradeTest` | PASS |
| F08 | probe 不校验 account/workspace；缺 token 仍发请求；路径字符串判断可绕；未限制重定向 | `/health` 必须返回 host/session/account/workspace 并逐项与绑定核对；token 必填并解析到 config 真实路径内；禁止重定向；回环校验 | `F08BridgeGateTest`（2 条） | PASS |
| F09 | board-serve 在缺 config 时创建 config 与 token 文件 | `config 目录必须已存在`，否则 exit 2；不再创建目录；缺状态库仍 503 且原样 | `F09BoardStartupTest` | PASS |
| F10 | 评审后同路径工件字节变化仍可最终验收 | 评审/最终验收前重算评审绑定工件；漂移→撤销评审、分支回工作态、任务回 collecting/pending，拒绝验收 | `F10ArtifactDriftTest` | PASS |

## 边界说明

- 真实宿主桥、真实三会话投递与四项原会话能力继续 **BLOCKED**（本轮未开启真实投递）。
- Kimi 设计已更新到 `2.1.0 / frozen-for-codex-review`；其 `delivery-manifest.json` 仍为 2.0.0
  旧件，本轮 FROZEN 记录逐文件哈希并注明待 Kimi 重新生成后复核。
- commit 仍为冻结声明字段；actor 仍为自报身份（信任边界见 `docs/SECURITY.md`）。
