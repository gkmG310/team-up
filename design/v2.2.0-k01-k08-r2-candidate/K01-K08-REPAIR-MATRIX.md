# K01–K08 第二轮返修矩阵 · 2.2.0 R2 候选

候选：`design/v2.2.0-k01-k08-r2-candidate`。上一 55 文件候选的 Codex 独立复审为 FAIL，原报告位于 `acceptance/codex-dsh-20261120-224214-13e26d/kimi-independent/kimi-review-report.md`；本矩阵是本地修复记录，不代表该报告已被 Codex 关闭。

| 项 | 本轮修复 | 预期与本地实际证据 |
| --- | --- | --- |
| K01 消息归属 | 对双端宿主、会话、当前尝试及派工做显式绑定；派工/送达 ID 检查与其他消息、回执、验收及停写事件冲突；收证与汇总的实际回执也须指向当前消息和回复，汇总还须指向当前验收。 | 换绑、合法发送方替换、实际收证错绑、事件冲突均不显示相关有效链；正常链继续显示，见 `r2-evidence/independent-results.json` 的 `K01_*` 与 `R2_*binding*`、`R2_transport_*`。 |
| K02 投影 | 仅保留指向现有父结构及有效数组下标的问题坐标；非法容器与可选 harness 投影规范化。原始重复验收内容冲突在投影前保留问题，不能因隐藏哈希变为相同；公开重复验收需可信同内容证明。 | 越界坐标降级、缺可选 harness 的 JSON 序列化往返公开对象幂等、摘要/路径/正文/引用脱敏；隐藏哈希冲突锁定，完全相同且有证明的重复为正对照。见 `R2_complete_public_objects_idempotent` 和 `R2_duplicate_acceptance_*`。 |
| K03 停写 | 保留宿主、会话、任务、尝试、完整子任务及独立回读校验。 | 外来会话超时/取消证据不得确认停写，合法取消正对照仍可待确认；详见 `K03_*` 和 `K07_cancel_positive_control`。Codex 上轮仅在合成范围判通过，本轮未外推。 |
| K04 身份 | 保留布局 ID 与宿主+会话组合判重，发送端和接收端均校验。 | 重复/未知身份、接收方换绑降级，见 `K04_*`、`R2_recipient_*`。Codex 上轮仅在合成范围判通过。 |
| K05 扩展容器 | 整个扩展容器非法保留局部待核；未知、重复引用及非法成员不清洗为合法子集，其他区域正常渲染。 | `K05_*`、`R2_malformed_extension_preserves_other_regions`，并见 `r2-evidence/malformed_extension_entire.html`。 |
| K06 扩展端 | 扩展卡、工件、详情、消息验收不适用，合并锁定；扩展端不能作为有效消息发送方。布尔标记或 `synthetic-extension` Harness 均识别。 | 完整证据的扩展接收端不产生验收或汇总；发送端也不得显示送达；阻塞扩展卡同时显示“阻塞 · 验收不适用”，见 `R2_extension_*`、`R2_blocked_extension_shows_both_facts`、`K06_*`。 |
| K07 待办 | 派生任何提示前检查普通和取消待办 ID 唯一性；跨待办取消请求事件复用、显式阻塞或待核均锁定合并。 | 重复普通待办不显示批准合并；重复取消/请求事件不重复确认停写；阻塞待办不产生批准，见 `K07_*`、`R2_blocked_action_no_merge_guidance`。 |
| K08 门禁 | 保留 Node 的 `SANYUAN_NODE`/PATH 发现、离线、同源、五档视口、第四卡键盘与 CSP，统一入口增加 R2 回归。 | `verification-runs.json`：离线 330/330、同源 16/16、R2 51/51，三项退出码 0；上轮 Codex 仅在合成范围判通过。 |
| 历史隔离 | 能确认属于旧尝试的旧失败回执，哪怕回执 ID 非法，也只保留历史待核，不污染当前有效验收。 | `history_bad_id_isolated` 与 `history_plain_isolated`；DOM：`r2-evidence/historical_failed_bad_id.html`。 |

R2 样例 45 个，输入及逐项 DOM 位于 `r2-evidence/`；原 52 个存储夹具保留在 `projection-fixtures.json`。R2 独立结果包括原始 10001 项列表确实产生截断问题，及以小型公开问题夹具验证截断后界面不误判；不是声称对 10001 项 DOM 完成性能验收。所有样例均是合成数据。

复跑：在本目录运行 `PYTHONUTF8=1 python run-checks.py`，需要 Playwright、Edge 及 Node。实际命令、结果、截图及 DOM 索引见 `verification-runs.json`。DSH 尚无实际回复，Codex 对本版尚未独立复审；真实 DPI、WebView2、原会话和真实联动均未验证。
