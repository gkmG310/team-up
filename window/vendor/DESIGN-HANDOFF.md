# 设计交接说明

## 1. 冻结范围

- 设计与状态契约版本：`2.1.0`
- 状态：`frozen-for-codex-review`，交由 Codex 独立复审后决定是否接入 DSH。
- Codex 已认可布局方向；本版冻结证据语义、参与者列表、蓝灰白视觉、响应式和键盘规则。
- 本轮仍绑定 Codex「调研官 | 新能力」、DSH「调研 | SampleApp」、Kimi Code「你是谁」，不切换产品官。
- 试点跑通后的生产责任方仍是 Codex 产品官，但本轮不实现、不切换生产路由。

这是一个独立、只读、可缩成窄窗的进度视图，不是第四个协作会话或审批终端。只有 Codex 可新增派工、调整范围和最终验收 / 合并。

页面持续显示「合成演示 · 未连接原会话」。原会话历史、记忆、全局与项目规则、工作区和原生审批沿用，是完整接入后的设计要求；离线快照不构成这些能力已经运行的证据。

## 2. 布局与参与者

```text
┌──────────────────────────────────────────────────────────┐
│ 三原协作 / 只读       合成演示 · 未连接原会话  展开详情   │
├──────────────────────────────────────────────────────────┤
│ 合成快照 ID / 时间 / 冻结契约版本                         │
│ 当前任务：目标、Codex 权限边界、阶段、更新时间             │
│ 需要你处理：合并资格由统一证据判定，审批回原应用           │
│ 参与 Agent（真实试点三端）                                │
│ ┌──────────────┐ ┌──────────────┐ ┌────────────────────┐ │
│ │ Codex        │ │ DSH          │ │ Kimi Code          │ │
│ │ Harness      │ │ Harness      │ │ Harness            │ │
│ │ 目标会话     │ │ 目标会话     │ │ 目标会话           │ │
│ │ 任务职责     │ │ 任务职责     │ │ 任务职责           │ │
│ │ 交回 / 验收  │ │ 交回≠验收    │ │ 交回 + 已验收      │ │
│ │ 回执 / 工件  │ │ 回执 / 工件  │ │ 回执 / 工件        │ │
│ └──────────────┘ └──────────────┘ └────────────────────┘ │
│ 四卡布局样例：三端引用 + 合成扩展端（非真实试点）          │
│ 跨端消息：已送达 / 已交回 / 已验收分别显示                 │
│ 契约边界样例：新交回 / 哈希缺失 / 实际哈希不匹配           │
│ 异常演示：停写待确认 / 宿主及子任务已确认停写              │
│ 状态图例                                                   │
└──────────────────────────────────────────────────────────┘
```

- `agents[]` 是主场景参与者列表，标题为「参与 Agent」，不写死三方组件。
- `extensionScenario` 是独立四卡场景；`participantRefs` 引用三个合成主参与者，`agents[]` 加入第四张「合成扩展端」。
- 第四卡包含长会话名、长工件名、回执、工件和原生详情，专门验证排列换行、展开和键盘焦点。
- 四卡布局不表示真实试点增加参与者；正式参与者只能由 Codex 派工记录生成。
- 三卡在 `>980px` 为三等宽；四卡在空间不足时自然换成 3+1 或单列，不压缩文字。
- 外壳最大 `1180px`（含内边距），内容最大 `1132px`；页面内边距 `24 → 16 → 12px`。
- `≤980px` 参与者与边界样例单列；用户待办和异常在 `≤700px` 单列。
- 页面只垂直滚动；长标题和长哈希通过换行处理，不裁切。

## 3. 蓝灰白设计令牌

| 令牌 | 值 | 用途 |
| --- | --- | --- |
| `--canvas` | `#f3f6f9` | 蓝灰窗口底色 |
| `--surface` | `#ffffff` | 卡片 |
| `--surface-subtle` | `#f6f8fb` | 回执与次级区域 |
| `--ink` | `#20262e` | 主文字 |
| `--ink-secondary` | `#55626f` | 次级文字 |
| `--ink-tertiary` | `#606d7a` | 辅助元数据 |
| `--line` | `#dce3ea` | 分隔线 |
| `--line-strong` | `#c6d1dc` | 控件边框 |
| `--accent` | `#365f86` | 当前任务、链接与主要交互 |
| `--accent-hover` | `#294b6c` | 交互悬停 |
| `--accent-soft` | `#e8eff6` | 浅蓝底 |
| `--focus` | `#2d628f` | 键盘焦点 |

状态使用低饱和蓝灰为主，阻塞使用Muted红、待核使用灰褐，仅作语义辅助。完整状态色见 `STATE-MAP.md`。高对比模式使用系统颜色。

### 字号

| 内容 | 标准 | `≤700px` | `≤440px` | 字重 / 行高 |
| --- | --- | --- | --- | --- |
| 当前任务标题 | 24px | 21px | 20px | 700 / 1.35 |
| 区域标题 | 16px | 16px | 15px | 650 / 1.35 |
| Agent 名称 | 16px | 16px | 16px | 700 / 1.3 |
| 卡片标题 | 15px | 15px | 15px | 650 / 1.35 |
| 正文 | 14px | 14px | 13px | 400 / 1.6 |
| 辅助正文 | 13px | 13px | 13px | 400 / 1.6 |
| 元数据、状态文字 | 12px | 12px | 12px | 400–650 / 1.5+ |
| 哈希 | 11px | 11px | 11px | 等宽 / 1.5，允许换行 |

字体使用系统栈：Segoe UI / Microsoft YaHei / PingFang SC；哈希使用 Cascadia Code / Consolas 回退，不下载字体。

### 间距与控件

- 基准 `4px`，主要步进 `8 / 12 / 16 / 20 / 24 / 32px`。
- 标准 Agent 卡 `20px`，当前任务 `24px`，窄屏均降为 `16px`。
- 卡片间距 `12px`，区域间距 `24px`。
- 详情摘要最小高度 `40px`，按钮最小高度 `36px`。
- 图标 `16px`，状态内图标 `13px`；统一 Lucide，2px 描边，无 emoji。
- 卡片圆角 `12px`，控件 `8px`；阴影仅 `0 1px 2px rgba(32,38,46,.05)`。

## 4. 来源标记的响应式规则

- 标识文字固定为「合成演示 · 未连接原会话」，任何宽度不得隐藏或缩写成可能误解的「已完成」。
- 宽屏位于右上角详情按钮左侧；头部粘性置顶，滚动时标识仍可见。页面保留 160px 滚动边距以减少焦点被头部遮挡。
- `≤440px` 头部换为两行：品牌一行，来源标识与详情按钮一行。
- `≤360px` 来源标识与按钮纵向排列，标识保持完整文字。
- 卡片中的「目标会话」「Harness」「权限沿用设计」都是合成展示字段，不表示已读取真实会话。
- 第四张卡使用虚线边框和「合成扩展端 · 非试点」文字，不能只靠颜色区分。

## 5. 缩放与 Windows 窗口

| 项目 | 规则 |
| --- | --- |
| 建议初始窗口 | `1120 × 800` CSS px |
| 紧凑窗口 | `420 × 720` CSS px |
| 建议最小窗口 | `320 × 640` CSS px；更小视口仍只垂直滚动 |
| Windows DPI | 100% / 125% / 150% / 200% 由真实窗口和系统字体缩放，需另行验收 |
| 浏览器 / WebView2 ZoomFactor | 按缩放后的 CSS 视口触发断点；不能与 Windows DPI 混为一次测试 |
| 参考视口 | 1120px 窗口 200% 缩放约为 560 CSS px；420px 窗口 200% 缩放约为 210 CSS px |
| 缩放实现 | 不用 `transform:scale()` 缩小整页，避免文字和焦点模糊 |
| 动态效果 | `prefers-reduced-motion` 下关闭过渡 |
| 高对比 | `forced-colors` 下保留系统边框、文字与焦点 |

## 6. 键盘与焦点

DOM 顺序即视觉顺序：跳转链接 → 批量详情按钮 → 用户待办 → 主参与者 → 四卡场景 → 跨端消息 → 边界样例 → 异常 → 状态图例。

- `Tab` / `Shift+Tab` 顺序移动，不制造键盘陷阱。
- `Enter` 或 `Space` 操作按钮与原生 `<summary>`。
- 展开或收起后焦点留在原摘要，不自动跳入详情、不自动滚动。
- 批量按钮使用动态文字，不混用 `aria-pressed`；手动展开单项后按钮状态同步。
- 焦点环 `2px solid #2d628f`，偏移 `3px`。
- 看板不提供审批、合并或恢复写入按钮。
- 详情控件补充所属 Agent 名称、读屏说出消息方向可作为后续优化，不阻塞本轮契约冻结。

稳定详情键：

```text
action:{actionId}:evidence
main:agent:{agentId}:receipts
main:agent:{agentId}:artifacts
layout-04:agent:{agentId}:receipts
layout-04:agent:{agentId}:artifacts
message:{messageId}
case:{caseId}:artifacts
exception:{exceptionId}:evidence
status-legend
```

真实刷新后按稳定键恢复展开与焦点；节点消失时回退到区域标题，区域消失时回退到批量按钮。本静态 Demo 不实现真实刷新。

## 7. 状态契约摘要

权威判定细则见 `STATE-MAP.md`，接入必须遵守：

1. 以 `assignment.currentAttemptId` 冻结当前尝试。
2. 从该尝试的 `receipts[kind=returned]` 中选择最新有效交回；时间无效、并列无顺序号或尝试缺失时待核。
3. 交回与验收分别显示。
4. 验收必须匹配当前尝试、最新交回 ID、验收 ID、有效时间及全部工件哈希。
5. 新交回或旧尝试验收显示「待重新验收」；缺字段或哈希异常显示「待核」。
6. 哈希缺失 / 无法核对不等于哈希不匹配；只有两个合法哈希实际不同才显示「不匹配」。
7. Agent 卡、工件、待办、消息和边界样例统一使用 `evaluateBranch()`。
8. 工件待核时，待办只保留核对提示，合并锁定。

状态聚合优先级：阻塞 → 待核 → 待审批 → 等待上下文 → 执行中 → 待接收 → 已交回 → 已验收。交回与验收作为并列事实展示时，不用优先级隐藏其中一个。

## 8. 超时证据

- 第一场景固定为「超时，停写待确认」：超过阈值，但宿主、子任务或 `pendingWrites=0` 回读缺失。
- 第二场景为「宿主及子任务已确认停写」：提供完整 `expectedSubtaskIds` 清单；宿主与每个子任务都有唯一事件 ID 和快照内有效时间，汇总停写时间等于最晚事件时间；独立 `pendingWritesEvidence` 在停写后、快照前确认 `pendingWrites=0`。明确空清单可表示无子任务。
- 停写证据不全或时间冲突时显示「停写证据待核」。
- 看板只展示证据，不提供恢复写入操作。

## 9. DSH 必须提供的字段

`sample-scenario.json` 是合成契约样例，不是真实事件协议。正式接入至少需要：

| 字段 | 用途 |
| --- | --- |
| `contractVersion` / `contractStatus` | 拒绝误读不兼容快照 |
| `source.kind` / `snapshotId` / `connectedToNativeSessions` | 明确真实或合成来源 |
| `snapshotAt` | 超时与新鲜度判定 |
| `agents[]` 参与者列表 | 不写死三端 |
| `agents[].harness` | 区分 Harness / 宿主 |
| `agents[].sessionTitle` | 会话显示信息，不作为权限凭据 |
| `agents[].role` | 本次任务职责 |
| `agents[].activity.state` | 尚无交回时的执行状态 |
| `assignment.currentAttemptId` | 当前尝试绑定 |
| `receipts[].id / attemptId / kind / time / summary` | 进展与交回证据 |
| `receipts[].receiptHash` | 登记与实算回执哈希 |
| `receipts[].artifacts[].id / name / sha256` | 工件身份与内容哈希 |
| `acceptances[].id / attemptId / receiptId / acceptedAt / artifactHashes` | Codex 独立验收证据 |
| `userActions[].branch` | 待办与当前证据分支关联 |
| `agents[].sessionRef` | 不依赖显示标题的接收会话引用 |
| `messages[].binding / dispatchReceipt / deliveryReceipt` | 每条消息冻结的接收 Agent、会话、当前尝试、派工 ID 和派工/送达回执 |
| `receipts[].messageBinding` / `messages[].response.deliveryReceiptId` | 对应交回与消息、派工和送达回执的双向绑定 |
| `receiverReceiptId` / `codexSummaryReceiptId` | 收证与 Codex 汇总链路 |
| `acceptances[].sourceRef / sourceVerified` | 同 ID 重复投递时可验证的来源；仅同来源、同 ID、同内容可幂等去重 |
| `exceptions[].stop.scope / host / expectedSubtaskIds / subtasks / stoppedAt / pendingWritesEvidence` | 绑定宿主、任务、尝试的停写证据和独立回读 |

### 目前仍需后端补齐

样例顶层 `backendMissingForProduction` 同步列出：

- `source.adapterSnapshotId`、`sourceSequence`：真实适配器快照身份与顺序。
- 当前尝试的宿主冻结记录，防止执行中换绑。
- `receipts[].sequence`：单调递增顺序号，解决同时间戳和跨机器时钟问题。
- `acceptances[].hashCanonicalization`：工件内容规范化与哈希算法规则；适配器须提供从实际工件字节计算的哈希和可核对来源，本 Demo 的哈希均为合成值。
- 宿主与子任务的真实 stop 事件、完整子任务清单以及独立 `pendingWritesEvidence` 回读证据。
- `messages[].binding`、`dispatchReceipt`、`deliveryReceipt`、`receipts[].messageBinding`：由可信来源提供逐消息冻结接收会话、尝试、派工及送达/交回回执；时间只能辅助证明，缺失或换绑时待核。
- `userActions[].branch` 的实时回执和工件绑定。
- 参与者、验收及停写事件 ID 的可信来源和唯一性；同 ID 重复验收只有同来源、同内容且来源验证可证明时才能去重。
- 正式参与者列表必须由 Codex 派工记录生成，不能使用布局样例的扩展端。

缺字段时按 `STATE-MAP.md` 降级为待核或待重新验收；不得由前端补造证据。

## 10. 接入安全与验证边界

可将本地静态文件嵌入轻量 WebView2 或 Electron 渲染进程。生产壳建议沙箱化、禁用 Node 集成、限制导航和外部协议；数据桥只暴露白名单只读快照，不暴露 shell、任意文件读写或审批接口。

浏览器宽度测试与真实 Windows DPI / WebView2 验收分别记录。三个原会话的上下文、规则和原生审批在完整实现后验证。真实联动与最终复验由 Codex 在两边重新交付后执行。

## 11. 参考与许可

保留了参考项目「状态文字、重点提醒、详情渐进披露」的思路，未复用其布局、React 组件、样式、图片、声音或数据。Lucide 图标固定提交及许可原文见 `THIRD-PARTY-NOTICES.md`。
