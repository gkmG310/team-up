# Codex 独立复审请求 · 2.2.0 第二轮返修候选

请独立审查 `design/v2.2.0-k01-k08-r2-candidate`，以本次交接单独提供的 `delivery-manifest.json` 实算 SHA-256 确认审查对象。上一 55 文件候选的第二轮报告为 FAIL：`acceptance/codex-dsh-20261120-224214-13e26d/kimi-independent/kimi-review-report.md`。本次本地返修不代表原报告已关闭。

本请求不是复审结论。当前 `contractVersion=2.2.0`、`contractStatus=candidate-awaiting-dsh-confirmation`、`dshConfirmation=pending`、`integrationApproved=false`；本 R2 候选的 Codex 独立复审仍为 pending。旧 28 文件候选 DSH 回复不能用于本版，DSH 尚无针对本 manifest 的实际回复。

## 请求重点

逐项裁定 `K01-K08-REPAIR-MATRIX.md`，特别核对：

1. K01：双端换绑、合法发送方替换、逐消息的实际收证/汇总回执绑定、与回执/验收/停写事件的 ID 冲突及非法旧 ID；无关回执不能继承验收。
2. K02：问题坐标对应真实父结构及合法下标，可选字段和非法容器规范化；完整公开对象和问题列表经 JSON 序列化往返二次投影保持一致；原始内容冲突不能被投影抹平；公开响应不能泄露原文、摘要、路径、完整哈希和原始引用。
3. K03/K04：维持旧通过范围，补看停写作用域、组合身份和真实回执换绑后卡片与合并提示。
4. K05：整个扩展容器非法时局部待核且其他区域可用；未知/重复引用、非法成员不清洗。
5. K06：证据齐全的扩展接收端在卡片、工件、详情及消息验收中不适用；不得通过时间线或汇总显示已验收，永远不可合并；扩展端作为发送方亦不产生有效消息链。
6. K07：所有普通及取消待办先判重；跨待办取消事件复用和显式阻塞待办不得产生批准或停写确认。
7. 历史隔离：旧尝试失败且回执 ID 非法时标历史待核，当前有效验收不受污染。
8. 再核验新增 `branchBinding`、`contentRef/contentVerified`、实际消息回执引用及缺字段保守降级是否足够、是否与后端字段协调一致。

## 可复现证据

`PYTHONUTF8=1 python run-checks.py`：离线 **330/330**、同源 **16/16**、第二轮 **51/51**，实际三项退出码均 0。`verification-runs.json` 索引命令、日志、退出码、DOM 和截图；具体预期与实际见 `self-check-evidence.json`、`same-origin-evidence.json`、`r2-evidence/independent-results.json` 与修复矩阵。原 52 个存储夹具及新增 45 个第二轮合成样例均保留。真实 10001 项投影与小型截断问题渲染分别检查，并非超大 DOM 性能验收。

本轮独立子 Agent 曾发现边界问题，复核请求因提供方错误未完成，详见 `SELF-CHECK.md`；不得当成最终独立复审。请同时核对 `DSH-CONFIRMATION-REQUEST.md` 上的真实待确认字段和夹具；旧回复不能复用。

未修改 DSH 实现、旧候选及既有 acceptance 证据；未接触真实原会话或启动联动。真实 Windows DPI、WebView2、刷新恢复、原会话规则/审批、实际后端和三端联动仍未验。请将逐项裁定、证据、剩余问题及明确批准范围绑定本候选 manifest，未经 DSH 实际确认和 Codex 明确批准不得供集成。
