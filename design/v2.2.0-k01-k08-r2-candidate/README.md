# 三原桌面会话协作试点 · Windows 进度窗

原创、只读、蓝灰白风格的离线设计返修候选。所有参与者、任务、消息、回执、验收、摘要、停写事件和时间均为合成内容，未连接原会话。

## 当前状态

- 契约版本：`2.2.0`
- 候选目录：`design/v2.2.0-k01-k08-r2-candidate`
- 契约状态：`candidate-awaiting-dsh-confirmation`
- DSH 确认：`pending`
- 集成批准：`false`
- Codex 独立复审：`pending`

**本目录不是已对齐或已批准集成的冻结版本。** DSH 字段、状态和夹具确认单已准备，但当前没有 DSH 实际回复。不得把候选源码、合成自测或子 Agent 审查当作 DSH 确认或 Codex 复审。旧 `design/v2.2.0-candidate` 与既有 acceptance 证据保留不动。

## 打开与复跑

双击 `index.html`。无需安装、构建、本地服务器或网络。

- 入口加载 `snapshot.js`；该文件是 `sample-scenario.json` 经 `public-projection.js` 生成的公开投影。
- `sample-scenario.json` 与 `sample-data.js` 是原始合成测试输入，不是生产公开响应，不得由真实适配器直接发布。
- 公开响应不透传任务/会话标题、消息或回复正文、回执摘要、工件名称、完整哈希、路径和私有字段。事件、工件及非公开 Agent 引用使用快照内伪标识，只保留关联关系。
- CSP 为 `script-src 'self'`、`connect-src 'none'`；无外部字体、脚本、图片或遥测。
- 支持原生 HTML `<details>` 的现代浏览器。真实 WebView2 尚未验证。

在本目录运行完整门禁：

```bash
PYTHONUTF8=1 python run-checks.py
```

需要时使用带 Playwright 的 Python 3.12 显式路径。Node 由 `SANYUAN_NODE` 或 `PATH` 发现；Edge 可由 `SANYUAN_EDGE` 指定。`run-checks.py` 写入日志、退出码、机器证据、截图和 DOM，并汇总到 `verification-runs.json`。

## 合成场景

1. **三端主场景**：Codex 执行中，DSH 已交回待验收，Kimi 当前交回与验收证据完整。
2. **四卡布局场景**：三个合成主参与者加“合成扩展端”，验证长名称、3+1 排列、窄屏换行、详情和键盘焦点。扩展端头部和详情均显示验收不适用，不能进入试点验收或合并。
3. **逐消息证据**：派工与送达事件彼此独立且全快照唯一；传输、Agent 交回、发送方收证和 Codex 汇总分别按消息、宿主、会话、当前尝试和显式链校验。
4. **边界样例**：新交回使旧验收失效、摘要缺失待核、登记与当前摘要不一致待核。
5. **取消与异常**：取消不是超时；旧任务/会话作用域、事件 ID 复用、停写清单或独立回读不完整均待核。

所有详情默认收起。右上角按钮可批量展开或收起；手动改变单项后按钮文字同步。审批、取消确认、合并和恢复写入均回原应用，看板不提供写操作。

## 文件

| 文件 | 用途 |
| --- | --- |
| `index.html` | 离线入口、语义结构、内联 SVG 图标与 CSP |
| `styles.css` | 蓝灰白视觉、参与者网格、响应式、焦点与高对比规则 |
| `app.js` | 统一证据判定、只读渲染、异常聚合与详情交互 |
| `public-projection.js` | 浏览器/Node 共用白名单公开投影、伪标识与结构问题保留 |
| `snapshot.js` | 实际入口使用的脱敏公开合成快照 |
| `sample-scenario.json` / `sample-data.js` | 原始合成测试输入及 JS parity 包装，不是公开响应 |
| `projection-fixtures.json` | 52 个显式 `testFixture=true` 的存储合成夹具 |
| `STATE-MAP.md` | 状态、证据、优先级、降级与稳定详情键 |
| `K01-K08-REPAIR-MATRIX.md` | 本轮 FAIL 项修复对照、反例与复跑入口 |
| `DESIGN-HANDOFF.md` | 布局、视觉、窗口、键盘、字段与后端缺口 |
| `DSH-CONFIRMATION-REQUEST.md` | 待 DSH 实际回复的字段、状态与夹具确认单 |
| `CODEX-REVIEW-REQUEST.md` | 交 Codex 独立复审的范围与证据索引 |
| `SELF-CHECK.md` | 自检范围、实际结果、对抗审查与未覆盖项 |
| `CHANGELOG.md` / `HANDOFF.md` | 版本变化和最终交接事实 |
| `run-checks.py` / `verification-runs.json` | 完整门禁入口及命令、退出码和证据索引 |
| `self-check.py` / `same-origin-check.py` / `r2-independent-check.py` | 离线、同源与第二轮合成回归 |
| `r2-evidence/` | 45 个第二轮样例输入与投影、逐项结果、DOM 和部分截图 |
| `self-check-evidence.json` / `same-origin-evidence.json` | 逐项机器证据 |
| `self-check.log/.exit` / `same-origin.log/.exit` | 最终运行日志和退出码 |
| `handoff-smoke.py` / `handoff-smoke.json` | 沿用的历史观察性冒烟；未在本轮重跑，不计入本轮结果 |
| `evidence-*.png` / `same-origin-420.png` | 合成截图 |
| `repair-dom/*.html` | 19 份 K 系列反例展开 DOM |
| `THIRD-PARTY-NOTICES.md` | 参考来源、固定图标提交和许可原文 |
| `delivery-manifest.json` | 候选文件清单、byte size 与 SHA-256；不含自身、临时脚本和缓存 |

修改原始合成场景时须同步 `sample-scenario.json`、`sample-data.js` 并重新生成公开 `snapshot.js`。任何变更都需要重跑验证并重算候选清单。

## 试点与权限设计目标

| 参与者 | Harness | 目标会话 | 本次任务职责 |
| --- | --- | --- | --- |
| Codex | `codex` | `调研官 \| 新能力` | 发起、执行一支、派工、范围控制、验收与最终合并 |
| DSH | `dsh` | `调研 \| SampleApp` | 并行执行、提问、交回窗口约束 |
| Kimi Code | `kimi-code` | `你是谁` | 并行执行、回复问题、交回证据 |
| 合成扩展端 | `synthetic-extension` | 长名称合成会话 | 仅四卡布局压力测试，不属于真实试点 |

三端历史、记忆、全局与项目规则、工作区和原生权限审批沿用，是完整接入后的验收目标。本候选不证明这些能力已经运行，本轮也不切换到 Codex 产品官。

## 自检结论

2026-11-20 使用本机 Headless Edge 149.0.4022.98：

- 离线自检 **330/330**、同源合成服务 **16/16**、第二轮回归 **51/51** 通过，退出码均为 `0`。
- 覆盖 52 个存储夹具、生成式 `null` 成员和 10001 项列表反例、全部夹具二次投影、K01–K07 主反例及相邻反例。
- 实际公开入口的三卡和独立四卡在 **1120 / 560 / 420 / 320 / 210 CSS px** 全展开后均无横向页面溢出。
- 首 Tab 跳转链接、焦点轮廓、第四卡 Enter / Space 和焦点保留通过；CSP 元标签及实际 inline/fetch 阻断通过。
- 无控制台错误、页面异常或 HTTP(S) 外部请求；同源测试仅访问进程内回环服务，结束后服务关闭。

详见 `SELF-CHECK.md`、`verification-runs.json`、`self-check-evidence.json` 和 `same-origin-evidence.json`。这些结果不等于真实 Windows DPI、WebView2、原会话能力、刷新恢复、实际后端或真实三端联动验收。
