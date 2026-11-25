# Team up v2.4.0 候选 · CHANGELOG

## 控制台与交互

- 左侧仅展示用户 ↔ 当前唯一主控的指令流及 Worker 阶段摘要；右侧保留 Needs you 与四列 Worker 看板。
- 主控栏默认 360px，支持 280–520px 拖拽、方向键微调、`Alt+B` 折叠/展开，宽度持久化。
- 420px 窄窗改为顶部「主控 / 看板」分段 Tab；隐藏 Needs 顶栏文字，保留图标与计数，避免控件重叠。
- Steering 为纯本地队列，支持新增、编辑、撤回、复制、Ctrl/Cmd+Enter；输入不会自动确认计划或终验，也不伪造已下发。
- 队列按任务隔离，保留原始草稿用于编辑和复制，展示时脱敏；多标签新增、编辑、撤回采用 touched-ID 合并与冲突 ID 重分配，避免覆盖其他标签的更新。
- Worker 卡片详情按需展开 Changes / Messages；仅展示脱敏工件、证据和跨 Agent 元数据链路。

## 契约与轮询修复

- 快照支持直接结构与 `{ ok, snapshot, source }` 包壳；无效 `ok:false` 或结构异常不会覆盖最后成功快照。
- Needs you 五种 action 按题目指定映射生成只读命令提示，并保留 `reasonCategory`。这些字符串仅展示，未据此声明与当前 CLI 可执行兼容。
- `X-Board-Token` 仅从受控上下文注入并放入请求头，不进入 URL、localStorage 或页面文本。
- 快照与 Needs 同轮并发读取、一起接受或一起保留，避免跨轮拼接；404 清空已有待办，401/503/超时保留最后成功数据并显示离线。
- 每 3 秒轮询，页面不可见时降频，支持暂停/恢复；2.5 秒请求超时，恢复后自动回到在线。暂停前在途响应不会覆盖新状态。
- 原生、顶层及 Agent 自身健康字段均按 false 优先；缺字段不再补造在线、执行或核验成功。

## 脱敏与只读边界

- 除原有绝对路径、完整 SHA-256、session ID 外，增加裸 UUID、Bearer、实际 board token 回显及带空格路径掩码。
- 所有浏览器请求均为 GET；无 POST/PUT/DELETE、外部 CDN/字体/图片/遥测请求；不使用 `innerHTML` 拼接不受信任文本。
- 未修改 `window/kimi_vendor/`、`design/v2.2.0-k01-k08-r2-candidate/`、`design/v2.3.0-teamup-candidate/` 或既有验收证据，未启动真实宿主联动。

## 验证

运行：`PYTHONDONTWRITEBYTECODE=1 PYTHONUTF8=1 python self-check.py`

结果：**79/79 PASS，退出码 0**，详见 `self-check-evidence.json`。

- 1280×800：主控栏、四列看板、下排详情抽屉；计算后确为四列。
- 420px / DPR 2：主控/看板切换、详情展开、顶栏控件两两不相交。
- 分割线拖拽/键盘、Alt+B、队列新增/编辑/撤回/复制、空输入、快捷键、剪贴板失败、任务隔离及多标签并发。
- 包壳与直接快照、令牌 401、已有待办后 404、503、无效 200、原生与 Agent 健康冲突、挂起恢复、轮询暂停/恢复。
- 伪造 Bearer、UUID、SHA、Windows/POSIX 带空格路径及 session ID 均无渲染泄露；HTTP 方法集合严格为 GET，零外部请求，零应用控制台错误。
- `screenshot-1280.png`、`screenshot-420.png` 已生成并人工复核。

两组独立只读子 Agent 先进行对抗审查，指出无效 200、轮询挂起、状态补造、顶栏重叠、队列写冲突等问题；修复后再次复核，所提阻断均已关闭。该过程是辅助审查，不是 Codex 独立复审或真实后端验收。

## 独立复审返工修复

- 窄屏顶栏允许合理折行，实时长角色和轮询按钮不再重叠；健康徽标补充动态 `aria-label`。
- 脱敏改为定向路径与凭据匹配，保留 A/B、1/2、日期等正常斜线文案；覆盖绝对/相对、Unicode、dotfile、带空格路径及常见 token/api_key/client_secret/access_token、Basic、sk-、ghp_、github_pat。
- 队列键随当前生效 taskId 动态切换，支持无 `?task=` 的实时 A/B 隔离与恢复；条目增加不可变 `clientUid`，相同文本并发也分别保留。
- 离线消息统一英文状态键并兼容中文标准状态；Needs 全量使用五种 action 白名单，未知 action 回退安全提示。
- 实时模式隐藏场景选择，快照与 Needs 必须 taskId 一致才同轮接受，拒绝跨任务拼接。
- 新增实时 420 顶栏控件矩形检查、路径/凭据、动态任务恢复、相同文本并发、Needs 失败原子性、隐藏页 9 秒及恢复、420 GET 和控件边界断言。
- 最终对抗复核关闭全部已报告阻断；`screenshot-1280.png` 与实时 `screenshot-420.png` 已重新生成并人工查看。
