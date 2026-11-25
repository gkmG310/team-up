# 三原会话进度窗 · 2.2.0 K01–K08 第二轮返修交接

日期：2026-11-20。候选目录：`C:\Users\Administrator\Documents\Codex\三原会话协作试点\design\v2.2.0-k01-k08-r2-candidate`。入口：`index.html`。

## 当前状态

- `contractVersion=2.2.0`；`contractStatus=candidate-awaiting-dsh-confirmation`。
- `dshConfirmation=pending`；DSH 实际确认人、含时区时间、可核回复引用均无，确认项为 0。
- `codexIndependentReview=pending`；`integrationApproved=false`。
- 对本候选的本地自检和子 Agent 审查不等于 DSH 确认或 Codex 独立复审，也不批准集成。上一 55 文件候选的 Codex 第二轮复审为 FAIL，本候选的关闭与否由 Codex 决定。

## 来龙去脉与范围

用户只在 Codex 发起一次任务，Codex、DSH、Kimi 分别在各自原会话并行，三端可直接交换问题和证据；新增派工、范围调整和最终验收/合并由 Codex 决定。试点绑定 Codex「调研官 | 新能力」、DSH「调研 | SampleApp」、Kimi Code「你是谁」。页面是蓝灰白、只读离线设计；第四卡仅为合成布局，不是试点第四端。原会话历史、记忆、规则和原生审批是在完整实现交付后验证的设计目标，不是本离线快照证据。

本候选从 `design/v2.2.0-k01-k08-candidate` 的 55 文件清单复制而来；该旧清单 SHA-256 为 `83fe829d7226abcdd09548ed7b8b1b8eba67a4a007024bcc3d76a1ecf2482482`。原 55 文件候选保持不动；更早的 `design/v2.2.0-candidate` 及 acceptance 也不动。Codex 本轮 FAIL 报告：`C:\Users\Administrator\Documents\Codex\三原会话协作试点\acceptance\codex-dsh-20261120-224214-13e26d\kimi-independent\kimi-review-report.md`。

## 本轮修订

详见 `K01-K08-REPAIR-MATRIX.md`、`STATE-MAP.md` 和 `CHANGELOG.md`。主要为消息双端冻结及实际收证/汇总绑定、事件 ID 冲突、当前分支绑定、验收隐藏内容冲突、投影坐标与完整对象幂等、扩展容器与扩展端、普通及取消待办判重、旧尝试失败且 ID 非法的历史隔离。原 52 个夹具保留，另有 45 个 R2 合成样例。入口由 `snapshot.js` 提供公开合成投影；`sample-scenario.json` / `sample-data.js` 仅为原始合成测试输入，不是生产公开响应。

## 本地门禁与证据

在本目录执行 `PYTHONUTF8=1 python run-checks.py`：

- `file://` 离线：330/330 PASS，退出码 0。
- 进程内同源合成 HTTP：16/16 PASS，退出码 0。
- 本轮相邻反例：51/51 PASS，退出码 0。

具体命令、结果、日志、DOM 和截图在 `verification-runs.json`、`SELF-CHECK.md`、`self-check-evidence.json`、`same-origin-evidence.json` 和 `r2-evidence/independent-results.json`。视口检查为 1120 / 560 / 420 / 320 / 210 CSS px；离线测试含三卡/四卡全展开、来源标识及第四卡键盘。Node 从 `SANYUAN_NODE` 或 PATH 发现，Edge 可由 `SANYUAN_EDGE` 指定；同源服务仅使用临时合成回环服务。

只读子 Agent 曾报告边界问题，主 Agent 修复并补回归；之后请求复核时服务提供方返回内容风险错误，最终多 Agent 复核未完成，详见 `SELF-CHECK.md`。不得声称本次变更通过该复核。

## DSH 与 Codex 的下一步

1. 请用户或 Codex 通过授权渠道转交 `DSH-CONFIRMATION-REQUEST.md`，连同**本候选** `delivery-manifest.json` 的独立实算 SHA-256。旧 28 文件候选的回复不适用于本版。
2. DSH 须核对线上版本、双端冻结会话/尝试/派工、实际收证/汇总回执、`branchBinding`、`artifactIds` 和公开核验状态、重复投递同内容证明、完整子任务清单及独立停写回读。若无可信证据，窗口按待核处理。
3. 实际回复必须记录确认人/原会话、含时区时间、渠道和可核引用、候选目录及 manifest SHA-256、已接受/需修改/无法实现/未确认字段和夹具。无回复的项保持 pending。
4. 转交 `CODEX-REVIEW-REQUEST.md`、矩阵、机器证据及 manifest，请 Codex 独立逐项裁定；不要将复审请求或旧报告当成本版通过。取得 DSH 实际回复和 Codex 明确批准前，不得供集成。

## 未验证和禁令

未验证真实 Windows DPI、WebView2、桌面生命周期、刷新焦点恢复、实际 DSH 后端、原会话历史/记忆/规则/审批及三端联动。不得接触真实原会话、状态库、日志、bridge 凭据或 token，不启动真实联动，不切换产品官。DSH 实现及既有验收、旧候选保持不动。

`delivery-manifest.json` 逐文件记录相对路径、byte size 和 SHA-256，自身不包含在清单内；自身哈希在交接文本中单独提供，避免循环。一次性 `_*.py` 工作脚本及缓存不纳清单，复核现场保留；清理须用户明确确认。
