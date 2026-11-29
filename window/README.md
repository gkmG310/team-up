# 独立 Windows 只读进度窗

以 Kimi 冻结设计为渲染层，独立 Edge/WebView2 应用窗口展示只读快照。

## 生产工作台

在生产桌面运行 `TeamUp Board`，打开 `http://127.0.0.1:8766/`。

- 在「描述需求」输入目标与范围，点「整理草案」。可用「标题」「范围」和端点名称开头分行填写。工作台在本机整理草案建议，等待用户核对后单独提交。起跑和终验继续在 Team up 人工确认窗批准。
- 「工作树差异」显示当前任务执行端已封存交回的文件状态与脱敏 unified diff。仅已固定提交且通过封存校验的尝试可读。普通路径使用编号，源代码以脱敏占位符显示，二进制和超出上限的内容省略。
- 工作台使用本机同源请求。审批凭据、原会话 ID 和工作树绝对路径留在受保护协调器。轮询保留草案填写和当前任务的差异展开状态。
- 会话栏显示已核验的无头休眠、待唤醒、运行及交回钩子状态。任务通知在本机展示待审批、阻塞或终验完成的脱敏卡片。快照提供五段交接和只读审查包，供独立审查端使用。

### 生产交回验证

需要验证的项目在根目录保留一份 `teamup-hooks.json` 或 `orca.yaml`，先纳入任务的冻结 Git 基线。示例配置如下。

```json
{"version":1,"hooks":[{"command":"git-diff-check","timeoutSeconds":2},{"command":"python-syntax"}]}
```

支持的检查为 `git-diff-check`、`json-syntax`、`python-syntax`。整个检查共享 5 秒预算，单项可设 1 至 5 秒。协调器在收权后校验候选提交，失败保留工作树待核并拒绝固定引用。项目脚本与任意命令应在独立的可信执行环境中运行。

## 冻结基线

- 设计来源：`..\..\design`（Kimi 设计目录）
- 冻结资产：`window/vendor/`，逐文件 SHA256 记录在 `window/FROZEN.json`
- 契约版本：`contractVersion 2.1.0（contractStatus frozen-for-codex-review）`（见 `vendor/DESIGN-HANDOFF.md` §9、`vendor/STATE-MAP.md`）
- 校验：`python -m trisession.cli window-check`（哈希不符返回 3，窗口拒绝启动）

## Team up v2.4.0

从解包根目录打开两个 cmd 窗口。第一个生成合成看板令牌并启动上游：

```bat
tri.cmd --source synthetic board-init
tri.cmd --source synthetic board-serve --port 8765
```

第二个启动只读控制台：

```bat
set /p TRISESSION_BOARD_TOKEN=<config\board-token
window\run_teamup.cmd --board-url http://127.0.0.1:8765 --port 8768
```

浏览器访问 `http://127.0.0.1:8768/`。合成账本有任务时可查看参与者和待办。初次取数失败显示离线空看板，后续断连保留本页最后一次有效快照。控制台中的队列是浏览器本地草稿。结束演示时在两个窗口分别按 Ctrl+C。

## 冻结版启动

实时（先启动看板服务并拿到 token）：

```bat
:: 显式初始化 token（写入 config\board-token，不打印到终端）
python -m trisession.cli --source synthetic board-init
python -m trisession.cli --source synthetic board-serve --port 8765
:: 另一个受控终端：从文件读入环境变量后再开窗口
set /p TRISESSION_BOARD_TOKEN=<config\board-token
window\run_window.cmd --board-url http://127.0.0.1:8765
```

合成 Demo（不连接任何会话；页面左上标注「合成 Demo · 只读」）：

```bat
window\run_demo.cmd
```

依赖：Windows 自带 Microsoft Edge（WebView2 运行时）；无 Python 第三方包。

## 只读与安全

- 窗口只渲染快照；不提供任务、审批、合并、恢复写入等任何写操作。
- 快照由受控 Python 进程带 token 从回环看板 API 取得；**token 不进入浏览器**。
- 页面禁用外部导航与网络：只加载本机回环的 HTML/CSS/JS；快照通过同源 `/snapshot.js` 注入（兼容冻结页面 CSP，不使用内联脚本）。
- 看板不可用时保留最后有效快照并显示「离线」；无快照时返回 503，不伪造完成状态。
- 服务存活整个窗口生命周期；页面按刷新秒数重载；展开状态与焦点恢复未实现（与冻结设计说明一致）。

## 状态映射

窗口展示八状态：待接收、执行中、等待上下文、待审批、已交回、已验收、阻塞、待核。
字段一律来自 `docs/SNAPSHOT-CONTRACT.md` 定义的投影；缺少验收编号/回执/时间时降级为待核。

## 已知缺口

- 真实 Windows WebView2 DPI / 系统缩放未在真实窗口验收（设计文档已列明同一边界）。
- 实时刷新采用整页重载，不保留展开状态与焦点（设计声明由完整实现负责，本轮未做）。
- 真实会话桥接尚未接入宿主侧（见 `docs/ADAPTER_STATUS.md`）。




## 2.1.0 冻结件（第二轮复验）

- 契约：`2.1.0 / frozen-for-codex-review`；Kimi `delivery-manifest.json` 仍为 2.0.0 旧件，
  以 `window/FROZEN.json` 逐文件哈希为当前冻结记录，待 Kimi 重新生成后复核。
- 只读渲染：正常合成快照走冻结前端；真实来源/夹具/不兼容形状走明确降级页
  （标注「夹具/真实来源未接入冻结设计」，展示任务与参与者状态，不调用冻结渲染器，不 0 卡）。
- 空库：快照返回合法空任务对象；取消中：`U-CANCEL` 带 branch；Headless Edge 冒烟覆盖
  正常/空库/取消三种形状（`scripts/window_smoke.py`）。
- 真实 Edge 窗口生命周期、DPI、WebView2 仍待人工验收。

