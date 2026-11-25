# 第二轮候选自检 · 2.2.0

## 本地结果

2026-11-20，本机 Python 3.12 / Playwright / Headless Edge，合成数据：

| 门禁 | 实际结果 | 证据 |
| --- | --- | --- |
| `file://` 离线 | 330/330 PASS，退出码 0 | `self-check-evidence.json`、`self-check.log`、`self-check.exit` |
| 同源进程内合成 HTTP | 16/16 PASS，退出码 0 | `same-origin-evidence.json`、`same-origin.log`、`same-origin.exit` |
| 第二轮相邻反例 | 51/51 PASS，退出码 0 | `r2-evidence/independent-results.json`、`r2-regression.log`、`r2-regression.exit` |

`verification-runs.json` 包含实际命令、退出码、日志和证据路径。统一复跑：`PYTHONUTF8=1 python run-checks.py`。Node 使用 `SANYUAN_NODE` 或 PATH，Edge 可用 `SANYUAN_EDGE` 覆盖；同源服务只绑定本进程 `127.0.0.1`，退出时关闭，不访问真实 DSH。

## 逐项预期和实际

`r2-evidence/independent-results.json` 的每个 `checks` 字段是具名断言，实际均为 true，`fixtures` 包含每个样例的卡片、待办、消息、异常和页面错误实际结果；各样例的展开 DOM 在 `r2-evidence/<样例名>.html`。逐项修复、对应断言及预期见 `K01-K08-REPAIR-MATRIX.md`。主要正反对照包括：

- 正常传输、交回、验收、收证和汇总并存；换绑、错误接收方、错消息和错回复/验收链接不能形成当前链路。
- 合法参与者替换、消息派工/送达与其他回执或停写事件冲突，均不能显示已送达；旧链接非法仍不能绕过。
- 消息接收方扩展端即使证据完整也不显示 Codex 已验收或汇总；扩展发送端不产生已送达；重复普通合并与取消待办均锁定。
- 越界问题坐标降级；缺可选 harness 的完整公开对象经 JSON 往返二次投影一致；隐藏原始哈希冲突不可被投影抹平。
- 整个非法扩展容器保留局部待核而主卡仍渲染；旧尝试失败且 ID 非法时保留历史待核，当前验收仍显示。
- 52 个原存储夹具与 R2 的 45 个样例均显式 `testFixture=true`。R2 实际将 10001 项回执、消息及待办列表分别投影并检查截断问题；再以小型公开问题夹具检查窗口保守降级，不把这一测试说成 10001 项真实 DOM 的性能验收。

## 布局、键盘和安全范围

离线门禁在 1120 / 560 / 420 / 320 / 210 CSS px 覆盖三卡和四卡全展开、横向溢出及滚动后来源标识；测试第四卡 Enter / Space、焦点保留与头部遮挡、首 Tab 跳转和焦点环。完整逐项结果以 `self-check-evidence.json` 为准。截图：`evidence-1120.png`、`evidence-420.png`、`evidence-four-cards.png`、`evidence-fourth-blocked-420.png`、`same-origin-420.png`；第二轮部分截图与 45 份 DOM 位于 `r2-evidence/`。

同源响应检查正文/摘要/路径/完整哈希/原始引用及分段编码；实际验证 CSP 阻断 inline 脚本和 fetch。离线无 HTTP(S) 外部请求，同源仅进程内回环；相关页面异常和控制台检查见两项机器证据。

## 审查边界

本轮曾有独立只读子 Agent 找到新增边界问题，主 Agent 据此修复并增加 R2 回归。后续请求复核时子 Agent 因服务提供方内容风险错误未完成；另一个并行审查同样未完成。不能声称修改后的版本已经再次通过多 Agent 复核，也不能把本地测试或子 Agent 结果当作 DSH 确认或 Codex 独立复审。

真实 Windows 窗口生命周期、DPI、WebView2、刷新后焦点恢复、实际后端、原会话历史/记忆/规则/原生审批及真实三端联动均未验。候选继续 `dshConfirmation=pending`、`integrationApproved=false`，Codex 对本候选独立复审待进行。
