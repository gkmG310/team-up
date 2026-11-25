# K07 证据（Kimi R2 设计窗 K01–K08 独立检查）

- 来源：`design/v2.2.0-k01-k08-r2-candidate/r2-independent-check.py`
- 结果：**51/51 PASS**，其中 K07 四项均 true：
  - `K07_cancel_positive_control`
  - `K07_duplicate_action_degraded`
  - `K07_duplicate_request_degraded`
  - `K07_duplicate_ordinary_merge_stays_locked`
- 原始结果：`implementation/runs/k07-r2-20261121/independent-results.json`
- 摘要：`implementation/runs/k07-r2-20261121/k07-evidence.json`
- R9 候选窗口以 R2 app 为基线，但已增加 DSH 公开投影适配与 K07 修复；因此 **app.js 已不再与设计候选字节一致**。修复内容和 raw 夹具结果见 `implementation/runs/r9-k07/k07-raw.json`：
  - 普通通知（含遗留 `U-CANCEL` ID）0 停写、0 取消确认；
  - 真实取消正例 1 条；
  - 旧回执类型/时间错误 2/2 只进入历史待核，当前有效验收保留。
- 说明：K07 的取消待办唯一性由窗口逻辑承担；DSH 后端当前只生成一条真实取消待办，不生成 K07 的反例夹具。第二道将该夹具检查记为 **PASS（窗口设计）**，不冒充后端反例。
