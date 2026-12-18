# Team Up UI 验收自查清单

用于工作台改动合入前的标准化核对。所有截图与错误清单均来自隔离沙箱和真实 Chrome，不接受手工省略。

## 取证流程

- [ ] 运行 `python scripts/preview_sandbox.py --source-db <teamup.sqlite3> --prepare-only`，确认生成脱敏副本且 `stats.fieldsSanitized` 与 `stats.vacuumed` 合理。
- [ ] 启动隔离预览（`--port` 留空自动选空闲回环端口），确认 `/api/ops/status` 返回 `sandboxMode: true`，页面不含真实凭据或本机用户目录。
- [ ] 运行 `python scripts/ui_snapshot.py --url <预览 URL> --out-dir <目录> --themes light,dark --viewports 1440x900,900x760`。
- [ ] 需要回归对比时追加 `--compare-before <改前目录>`，打开生成的 `comparison.html` 逐行核对前/后截图。
- [ ] 打开 `manifest.json`，确认 `pageErrors`、`consoleErrors` 与各视图 `error` 均为空。

## 视觉与布局

- [ ] 明、暗双主题分别有截图：正文、次要文本、边框、按钮、状态徽标对比度清晰，无残留硬编码亮色块。
- [ ] `1440x900` 与 `900x760` 均无横向滚动条、无内容截断、无按钮与文字重叠。
- [ ] 左侧项目/会话栏、中栏会话区、右栏成果/看板/甘特图/改动四标签与底部阶段条完整显示。
- [ ] 窄屏或收起侧栏后，主区仍可操作，分隔条与折叠按钮位置正确。
- [ ] 空态、加载态、错误态、长标题与长路径均不撑破容器。

## 交互与无障碍

- [ ] 切换主题、切换任务、切换右栏标签、发送消息、停止生成、刷新页面后状态与滚动位置保持正常。
- [ ] 键盘可达：Tab 顺序合理、焦点环可见、按钮有可读 `aria-label` 或文本。
- [ ] 失败/重试/阻塞/验收等关键状态颜色之外还有文字或图标区分。
- [ ] 浏览器控制台无未捕获异常与资源加载错误，截图内无脱敏残留。

## 提交记录

- [ ] 截图目录保留 `manifest.json`，对比结论写入交付说明。
- [ ] 未通过项标明视图、主题与复现步骤，修复后重新抓取全部组合。
