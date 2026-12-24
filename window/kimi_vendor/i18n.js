(function () {
  "use strict";

  var STORAGE_KEY = "teamup_locale";
  var ZH_TO_EN = {
    "新建会话": "New Session",
    "搜索项目或会话...": "Search projects or sessions...",
    "搜索项目或会话…": "Search projects or sessions…",
    "搜索项目或会话": "Search projects or sessions",
    "项目": "Projects",
    "任务管理": "Tasks",
    "工作台设置": "Workbench Settings",
    "我的空间": "My Space",
    "历史与归档": "History & Archive",
    "默认项目": "Default Project",
    "新任务": "New Task",
    "重命名文件夹": "Rename Folder",
    "归档文件夹": "Archive Folder",
    "删除文件夹": "Delete Folder",
    "已归档项目": "Archived Projects",
    "今天，想和团队做点什么？": "What shall we build today?",
    "输入目标或 @成员，主控会按复杂度自动路由或先只读讨论": "State a goal or @mention a member — the lead routes by complexity or starts a read-only discussion",
    "输入目标或 ": "State a goal or ",
    "，主控会按复杂度自动路由或先只读讨论": " — the lead routes by complexity or starts a read-only discussion",
    "@成员": "@member",
    "准备就绪": "Ready",
    "看简报": "Brief",
    "分工": "Assignments",
    "重命名": "Rename",
    "重命名任务": "Rename task",
    "代码改动": "Code Changes",
    "技术会诊": "Tech Consult",
    "调研": "Research",
    "资料调研": "Research",
    "尽量自动": "Mostly Auto",
    "自动": "Auto",
    "严格": "Strict",
    "各端模型": "Models",
    "待你确认": "Needs Your OK",
    "实时流": "Live Stream",
    "终止任务": "Stop Task",
    "查看改动": "View Changes",
    "重新发起终验": "Re-run Final Review",
    "说下想做什么，主控会按复杂度自动规划分工（说「先讨论」可先只读探讨）...": "Describe your goal — the lead plans assignments by complexity (say \"discuss first\" for read-only brainstorming)...",
    "说下想做什么，主控会按复杂度自动规划分工（说「先讨论」可先只读探讨）…": "Describe your goal — the lead plans assignments by complexity (say \"discuss first\" for read-only brainstorming)…",
    "成果": "Results",
    "看板": "Board",
    "甘特图": "Gantt",
    "改动": "Changes",
    "深色": "Dark",
    "浅色": "Light",
    "全屏": "Full Screen",
    "全部": "All",
    "桌面": "Desktop",
    "CLI": "CLI",
    "待开始": "To Do",
    "进行中": "In Progress",
    "待确认": "Pending",
    "暂无派工": "No assignments yet",
    "暂无待开始分工": "No queued assignments",
    "暂无进行中任务": "No active tasks",
    "暂无待确认事项": "Nothing to confirm",
    "拍板": "Decide",
    "执行": "Execute",
    "复核": "Review",
    "验收": "Accept",
    "缓存": "Cache",
    "代码改动与审查": "Code Changes & Review",
    "独立审查": "Independent Review",
    "多视角委员会": "Committee",
    "审查通过": "Review Passed",
    "发起只读审查": "Start Read-only Review",
    "绿灯通过": "Passed",
    "看改动": "Diff",
    "已完成": "Done",
    "执行中": "Running",
    "待验收": "To Verify",
    "需要你确认": "Needs Your Confirmation",
    "查看详情": "Details",
    "稍后再说": "Later",
    "验收并合入代码": "Accept & Merge",
    "返回": "Back",
    "成员与额度": "Members & Quota",
    "用量与缓存": "Usage & Cache",
    "手机与飞书": "Mobile & Feishu",
    "系统": "System",
    "刷新": "Refresh",
    "重新引导": "Run Setup",
    "进行中的任务": "Active Tasks",
    "新建项目": "New Project",
    "暂无已归档项目": "No archived projects",
    "恢复": "Restore",
    "删除": "Delete",
    "归档": "Archive",
    "取消归档": "Unarchive",
    "审批历史记录": "Approval History",
    "手机扫码访问": "Scan to Access on Mobile",
    "飞书通知": "Feishu Notifications",
    "减弱动效": "Reduce Motion",
    "界面语言": "Language",
    "运行信息与排障": "Runtime & Diagnostics",
    "正在连接工作台…": "Connecting to workbench…",
    "正在连接工作台...": "Connecting to workbench...",
    "工作台正在准备中": "Preparing Workbench",
    "重新连接": "Reconnect",
    "跳到主要内容": "Skip to main content",
    "工作台": "Workbench",
    "Team up · 工作台": "Team Up · Workbench",
    "项目与任务": "Projects & Tasks",
    "项目与任务列表": "Projects and tasks list",
    "工作台常用入口": "Workbench shortcuts",
    "工作台设置与管理": "Workbench settings and management",
    "收起侧栏": "Collapse sidebar",
    "展开侧栏": "Expand sidebar",
    "清除搜索": "Clear search",
    "关闭": "Close",
    "关闭引导": "Close setup",
    "关闭确认窗": "Close dialog",
    "关闭新建项目窗口": "Close new project dialog",
    "发送": "Send",
    "保存": "Save",
    "取消": "Cancel",
    "确认": "Confirm",
    "重试": "Retry",
    "复制": "Copy",
    "已复制": "Copied",
    "下载": "Download",
    "打开": "Open",
    "编辑": "Edit",
    "移动": "Move",
    "更多": "More",
    "全部记录": "All records",
    "审批": "Approvals",
    "会话": "Chats",
    "任务": "Tasks",
    "状态": "Status",
    "设置": "Settings",
    "成员": "Members",
    "连接": "Connections",
    "成员与连接": "Members & Connections",
    "任务与设置": "Tasks & Settings",
    "任务对话": "Task Chat",
    "任务记录": "Task History",
    "任务进度": "Task Progress",
    "任务成果": "Deliverables",
    "任务成果与结论": "Deliverables & Summary",
    "任务已取消": "Task cancelled",
    "任务已终止": "Task stopped",
    "任务已结束": "Task ended",
    "任务已完成终验": "Final review completed",
    "任务已完成验收": "Task accepted",
    "任务已验收合入": "Accepted & merged",
    "任务已验收并合入代码。": "Task accepted and merged.",
    "任务已验收，可查看实时记录": "Task accepted — view live log",
    "任务已建立，等待成员回报进展": "Task created — waiting for member updates",
    "任务已产出可合入代码，等待确认。": "Task produced mergeable changes, awaiting confirmation.",
    "交付成果": "Deliverables",
    "交付卡片": "Delivery Card",
    "交付物类型": "Deliverable Type",
    "交付结论": "Delivery Summary",
    "确认方式": "Approval Mode",
    "关键确认": "Key Confirmations",
    "每步都问我": "Ask Every Step",
    "直接派工": "Dispatch",
    "方案讨论": "Discuss",
    "多端比稿": "Bake-off",
    "只读咨询": "Read-only Consult",
    "文件交付": "File Deliverable",
    "受控操作": "Controlled Action",
    "先讨论": "Discuss First",
    "先聊聊": "Chat First",
    "再讨论": "Discuss Again",
    "重新发起": "Re-run",
    "再跑一次": "Run Again",
    "发起比稿": "Start Bake-off",
    "按此派工": "Dispatch This Plan",
    "确认分工": "Confirm Assignments",
    "比稿成员": "Bake-off Members",
    "派工成员": "Assignees",
    "全体成员": "All Members",
    "主控": "Lead",
    "主控把关": "Lead Review",
    "主控终验": "Lead Final Review",
    "主控讨论": "Lead Discussion",
    "主控方案讨论": "Lead Plan Discussion",
    "主控比稿汇总": "Lead Bake-off Summary",
    "主控未就绪": "Lead not ready",
    "主控正在思考拆单…": "Lead is breaking down the task…",
    "主控正在思考讨论…": "Lead is thinking…",
    "主控正在规划多端比稿…": "Lead is planning a multi-agent bake-off…",
    "主控已拆解需求": "Lead broke down requirements",
    "主控已整理待确认点，请补充目标或约束后再发起派工": "Lead listed open questions — add details or constraints before dispatching",
    "主控已生成行动方案，可调整分工后点击「确认分工」": "Lead drafted an action plan — adjust assignments and click \"Confirm Assignments\"",
    "查看零模型调用进展简报": "View zero-token progress brief",
    "任务进展简报": "Task Brief",
    "查看任务进展简报": "View task brief",
    "任务进展": "Progress",
    "查看与切换各端默认模型": "View and switch default models",
    "各端默认模型切换": "Default model per agent",
    "查看用量明细": "Usage details",
    "补充想法，或 @ 一位成员": "Add details, or @mention a member",
    "补充想法，或 @ 一位成员…": "Add details, or @mention a member…",
    "发布需求或补充要求": "Post a request or add details",
    "提及成员 (@)": "Mention a member (@)",
    "提及成员": "Mention a member",
    "由谁统筹全局": "Who leads overall",
    "总负责": "Lead",
    "总负责端": "Lead agent",
    "切换深浅色": "Toggle theme",
    "切换深浅色主题": "Toggle color theme",
    "切换为浅色主题": "Switch to light theme",
    "切换为深色主题": "Switch to dark theme",
    "全屏查看": "View full screen",
    "退出全屏": "Exit full screen",
    "运行环境筛选": "Filter runtime",
    "项目甘特图": "Project Gantt",
    "本轮改动概览": "Round changes overview",
    "查看真实逐调用缓存账本": "View per-call cache ledger",
    "对比视图": "Compare view",
    "任务工作区视图": "Task workspace view",
    "调整侧边栏宽度（双击恢复默认）": "Drag to resize sidebar (double-click to reset)",
    "调整对话与看板宽度（双击恢复默认）": "Drag to resize chat and board (double-click to reset)",
    "局域网网卡地址": "LAN address",
    "配对 PIN": "Pairing PIN",
    "手机扫码访问 Team Up": "Scan QR code to open Team Up",
    "审批历史": "Approvals",
    "待拍板事项": "Decisions Needed",
    "待拍板": "To Decide",
    "当前无待拍板或受阻事项": "No decisions or blockers right now",
    "有事项等你拍板，点击查看": "Items need your decision — click to review",
    "需要你拍板": "Decision needed",
    "待你拍板": "Awaiting your decision",
    "待确认新事项": "New items to confirm",
    "待确认开始": "Confirm start",
    "确认放行": "Approve",
    "批准": "Approve",
    "拒绝": "Reject",
    "驳回": "Reject",
    "同意": "Approve",
    "人工确认": "Manual Confirm",
    "人工确认窗": "Confirmation Dialog",
    "人工复核放行合入": "Manual Review & Merge",
    "人工审批已通过": "Approved manually",
    "人工审批未通过": "Rejected manually",
    "已人工复核放行合入。": "Manually reviewed, approved, and merged.",
    "已人工复核放行并合入代码": "Manually reviewed and merged",
    "正在人工复核放行并合入代码…": "Manually reviewing and merging…",
    "人工放行合入失败": "Manual merge failed",
    "人工窗有待确认的新事项": "Pending items in confirmation dialog",
    "批准请在系统确认窗操作": "Approve in the system confirmation dialog",
    "Team up 工作台": "Team Up Workbench",
    "移动端主导航": "Mobile navigation",
    "请在系统确认窗批准": "Confirm in system dialog",
    "请启用 JavaScript 以加载本地工作台。": "Please enable JavaScript to load the local workbench.",
    "远端访问配对验证": "Remote Access Pairing",
    "当前通过非回环或代理网络访问 Team Up，请输入配对 PIN 完成设备认证。": "You are accessing Team Up over a non-local or proxied network. Enter the pairing PIN to verify this device.",
    "输入配对 PIN": "Enter pairing PIN",
    "配对登录": "Pair & Sign In",
    "退出登录": "Sign Out",
    "加载中…": "Loading…",
    "加载中...": "Loading...",
    "加载失败": "Load failed",
    "下一步": "Next",
    "上一步": "Previous",
    "完成": "Done",
    "开始": "Start",
    "停止": "Stop",
    "暂停": "Pause",
    "继续": "Resume",
    "运行": "Run",
    "检查": "Check",
    "诊断": "Diagnostics",
    "自检": "Self-check",
    "运行自检": "Run Self-check",
    "导出": "Export",
    "导入": "Import",
    "筛选": "Filter",
    "排序": "Sort",
    "搜索": "Search",
    "清空": "Clear",
    "重置": "Reset",
    "默认": "Default",
    "自定义": "Custom",
    "其他": "Other",
    "全部项目": "All Projects",
    "未分组": "Ungrouped",
    "已归档": "Archived",
    "已归档会话": "Archived Sessions",
    "已归档任务": "Archived Tasks",
    "归档会话": "Archive Session",
    "删除会话": "Delete Session",
    "会话操作": "Session Actions",
    "会话操作（归档/移动/删除）": "Session actions (archive/move/delete)",
    "已归档 · 取消归档后可继续对话": "Archived — unarchive to continue",
    "已归档 · 已取消": "Archived · Cancelled",
    "已归档 · 已验收": "Archived · Accepted",
    "已归档 · 未验收": "Archived · Not accepted",
    "归档文件夹失败": "Failed to archive folder",
    "删除文件夹失败": "Failed to delete folder",
    "恢复项目文件夹失败": "Failed to restore project folder",
    "已重命名文件夹": "Folder renamed",
    "已恢复项目文件夹": "Project folder restored",
    "已删除文件夹，历史会话保留在外层列表": "Folder deleted; past sessions kept in the outer list",
    "已归档文件夹，可在「任务管理」中恢复": "Folder archived — restore it in Tasks",
    "文件夹名称未保存": "Folder name not saved",
    "文件夹操作": "Folder Actions",
    "其历史会话将移至外层列表保留，不会删除本地目录。": "Past sessions move to the outer list; local directory is kept.",
    "暂无已归档任务": "No archived tasks",
    "恢复归档": "Unarchive",
    "新建文件夹": "New Folder",
    "文件夹名称": "Folder name",
    "创建项目": "Create Project",
    "创建项目失败，请检查输入后重试。": "Failed to create project — check input and retry.",
    "项目名称": "Project name",
    "工作目录": "Working directory",
    "例如：七端工作台联调": "e.g. Workbench integration",
    "例如：main": "e.g. main",
    "分支": "Branch",
    "原会话分支": "Original branch",
    "目标分支": "Target branch",
    "基线分支": "Base branch",
    "合并": "Merge",
    "合并冲突": "Merge conflict",
    "冲突": "Conflict",
    "代码基线已变化，请重新发送": "Code baseline changed — please resend",
    "独立工作区": "Worktree",
    "改动文件": "Changed Files",
    "文件": "Files",
    "查看文件": "View file",
    "加载此文件": "Load this file",
    "暂无改动": "No changes",
    "无代码改动": "No code changes",
    "尚未有成员交回代码改动": "No member changes delivered yet",
    "当前任务尚无已提交代码改动，待卡片完成后可审查。": "No committed changes yet — review is available once cards are delivered.",
    "打开完整对比与审查": "Open full compare & review",
    "并排对比": "Side-by-side",
    "统一视图": "Unified",
    "统一对比": "Unified diff",
    "仅查看": "Read-only",
    "仅讨论": "Discuss only",
    "只读": "Read-only",
    "只读审查": "Read-only review",
    "只读讨论": "Read-only discussion",
    "发起审查": "Start Review",
    "重新发起审查": "Re-run Review",
    "查看审查记录": "Review History",
    "查看审查详情": "Review Details",
    "查看审查": "View Review",
    "单端顾问": "Single Advisor",
    "单端顾问审查": "Single Advisor Review",
    "多视角委员会审查": "Multi-perspective Committee Review",
    "独立对抗审查": "Independent Adversarial Review",
    "正在并行运行多端只读对抗审查…": "Running multi-agent read-only review…",
    "正在运行单端只读对抗审查…": "Running single-agent read-only review…",
    "审查未能完成，请稍后重试。": "Review did not complete — please retry later.",
    "审查接口暂未启用或当前为离线预览模式。": "Review API is disabled or in offline preview mode.",
    "当前版本未接入只读审查接口": "Read-only review API not connected in this version",
    "当前版本暂未接入独立审查引擎。": "Independent review engine is not connected in this version.",
    "审查结论": "Review Verdict",
    "审查意见": "Review Comments",
    "审查摘要": "Review Summary",
    "阻断项": "Blockers",
    "红灯": "Red Light",
    "黄灯": "Yellow Light",
    "绿灯": "Green Light",
    "未通过": "Failed",
    "通过": "Passed",
    "部分通过": "Partially Passed",
    "待复核": "Pending Review",
    "兜底通过": "Fallback Passed",
    "兜底未过 · 红灯": "Fallback Failed · Red",
    "兜底执行中": "Fallback Running",
    "兜底交付": "Fallback Delivery",
    "兜底受阻": "Fallback Blocked",
    "兜底接手": "Fallback Takeover",
    "兜底中": "Fallback Active",
    "产物已交回 · 待按类型验收": "Delivered · Pending type-based acceptance",
    "产物已验收": "Deliverable Accepted",
    "已交回": "Delivered",
    "交回": "Deliver",
    "已交回成果": "Delivered Outputs",
    "已交回 · 待核验收": "Delivered · Pending verification",
    "已验收": "Accepted",
    "已验收并合入代码": "Accepted & merged",
    "已完成产物验收": "Deliverables accepted",
    "已完成改动并已终验": "Changes completed and reviewed",
    "已完成统筹汇总与最终验收": "Summary and final acceptance completed",
    "已完成验收 · 成果已就绪": "Accepted · Deliverables ready",
    "已完成验收，全部产物已就绪": "Accepted — all deliverables ready",
    "已自动完成验收 · 成果已就绪": "Auto-accepted · Deliverables ready",
    "已自动完成验收，全部产物已就绪": "Auto-accepted — all deliverables ready",
    "未验收": "Not accepted",
    "待按类型验收": "Pending acceptance",
    "已结束 · 未验收": "Ended · Not accepted",
    "工单已结束 · 未验收": "Ticket closed · Not accepted",
    "历史已验收": "Previously accepted",
    "交付核对与独立审查": "Delivery Check & Independent Review",
    "代码改动与独立审查": "Code Changes & Independent Review",
    "额度": "Quota",
    "剩余额度": "Remaining Quota",
    "平均剩余额度": "Avg. Remaining Quota",
    "本地额度": "Local Quota",
    "5 小时额度": "5-hour Quota",
    "周额度": "Weekly Quota",
    "今日": "Today",
    "今日耗费": "Today's Spend",
    "今日本地花费": "Today's Local Spend",
    "上次额度": "Last Quota",
    "使用上次额度快照": "Using last quota snapshot",
    "暂无额度": "No quota data",
    "刷新额度": "Refresh Quota",
    "刷新额度中…": "Refreshing quota…",
    "暂时无法刷新额度": "Cannot refresh quota right now",
    "查看官方额度页": "Open official quota page",
    "共享订阅池": "Shared Subscription Pool",
    "供应商池 / 账号": "Provider Pool / Account",
    "供应商账号池": "Provider Account Pool",
    "账号": "Account",
    "个账号": "accounts",
    "个备用账号": "backup accounts",
    "余量": "Remaining",
    "充足": "Ample",
    "偏低": "Low",
    "低": "Low",
    "中": "Medium",
    "高": "High",
    "用量": "Usage",
    "上下文占用": "Context Usage",
    "缓存命中": "Cache Hits",
    "缓存未命中": "Cache Misses",
    "缓存读取": "Cache Reads",
    "缓存写入": "Cache Writes",
    "命中率": "Hit Rate",
    "覆盖率": "Coverage",
    "覆盖": "Coverage",
    "令牌": "Tokens",
    "输入": "Input",
    "输出": "Output",
    "调用": "Calls",
    "次调用": "calls",
    "估算": "Estimated",
    "实际": "Actual",
    "免费": "Free",
    "额度已刷新": "Quota refreshed",
    "凭据已续期，额度已刷新": "Credentials renewed, quota refreshed",
    "当前凭据仍有效，额度已刷新": "Credentials still valid, quota refreshed",
    "授权已完成，额度读取待确认，请稍后刷新。": "Authorized — quota pending, refresh shortly.",
    "授权已确认，正在读取额度…": "Authorization confirmed — reading quota…",
    "登录": "Sign In",
    "已登录": "Signed In",
    "未登录": "Signed Out",
    "连接中": "Connecting",
    "已连接": "Connected",
    "未连接": "Disconnected",
    "连接断开": "Disconnected",
    "在线": "Online",
    "离线": "Offline",
    "空闲": "Idle",
    "忙碌": "Busy",
    "可用": "Available",
    "不可用": "Unavailable",
    "就绪": "Ready",
    "未就绪": "Not Ready",
    "启用": "Enabled",
    "已禁用": "Disabled",
    "成员已禁用": "Member disabled",
    "优先使用": "Preferred",
    "已禁用成员": "Disabled members",
    "模型": "Model",
    "默认模型": "Default Model",
    "模型内置": "Built-in Model",
    "模型与 Effort": "Model & Effort",
    "正在读取本机模型…": "Loading local models…",
    "暂无可用模型记录": "No available models",
    "暂无法读取本机模型": "Cannot read local models",
    "模型由桌面端决定": "Model set by desktop app",
    "查看模型": "View models",
    "查看成员分工与连接": "View member assignments and connections",
    "查看拟派工或比稿成员": "View proposed assignees or bake-off members",
    "成员分工": "Assignments",
    "成员分工与模型档位": "Assignments & Model Tiers",
    "成员分工：": "Assignments: ",
    "成员分工：由空闲成员协作推进": "Assignments: handled by available members",
    "成员数": "Member Count",
    "位成员": "members",
    "已上报成员": "Reporting Members",
    "绑定模型": "Bind Model",
    "执行方式": "Runtime Mode",
    "检查成员执行方式": "Check member runtimes",
    "切换执行方式": "Switch Runtime Mode",
    "仅手动切换": "Manual switch only",
    "自动切换": "Auto switch",
    "自动安排": "Auto-assign",
    "已交由系统自动安排助手": "Automatically assigned by system",
    "动态任务池待命": "Dynamic Pool Standby",
    "待领取 · 动态任务池": "Unclaimed · Dynamic Pool",
    "尚未领取，空闲兼容端将自动接入。": "Unclaimed — an idle compatible agent will pick it up.",
    "动态任务池": "Dynamic Pool",
    "动态任务": "Dynamic Tasks",
    "静态分工": "Static Split",
    "任务池": "Task Pool",
    "已领": "Claimed",
    "待领": "Open",
    "候补待命": "Standby",
    "锁": "Lock",
    "写域": "Write Scope",
    "写域：": "Write scope: ",
    "写域待核对": "Write scope unverified",
    "读域": "Read Scope",
    "语言与地区": "Language & Region",
    "手机扫码": "Mobile QR",
    "扫码访问": "Scan to Open",
    "飞书": "Feishu",
    "飞书机器人": "Feishu Bot",
    "飞书连接": "Feishu Connection",
    "飞书未配置": "Feishu not configured",
    "已配置": "Configured",
    "未配置": "Not configured",
    "在服务端配置飞书应用凭证后，机器人会自动连接并推送待办与结果。": "Configure Feishu app credentials on the server and the bot connects automatically to push todos and results.",
    "暂未读取到飞书连接状态，点击右上角「刷新」重试。": "Feishu status unavailable — click \"Refresh\" at top right to retry.",
    "手机与通知": "Mobile & Notifications",
    "局域网访问": "LAN Access",
    "开启局域网访问": "Enable LAN Access",
    "关闭局域网访问": "Disable LAN Access",
    "扫码或复制链接在手机浏览器打开": "Scan QR or copy link to open in mobile browser",
    "复制链接": "Copy Link",
    "链接已复制": "Link copied",
    "新窗口打开": "Open in New Window",
    "引导": "Setup",
    "稍后设置": "Set Up Later",
    "开始使用": "Get Started",
    "选择参与任务的助手": "Choose assistants for tasks",
    "勾选优先参与新任务的助手，其余交给团队自动推进。": "Pick preferred assistants for new tasks; the team handles the rest automatically.",
    "重新运行引导": "Run Onboarding Again",
    "安全边界": "Security Boundary",
    "运行信息与日志": "Runtime & Logs",
    "日志": "Logs",
    "版本": "Version",
    "进程": "Process",
    "端口": "Port",
    "地址": "Address",
    "路径": "Path",
    "保存路径": "Save Path",
    "时间": "Time",
    "耗时": "Duration",
    "时长": "Duration",
    "开始时间": "Started At",
    "结束时间": "Ended At",
    "交回时间": "Delivered At",
    "修改时间": "Modified At",
    "刚刚": "Just now",
    "今天": "Today",
    "昨天": "Yesterday",
    "分钟": "min",
    "秒": "sec",
    "小时": "hours",
    "天": "days",
    "暂无": "N/A",
    "覆盖 0/0": "Coverage 0/0",
    "无可计算": "No data",
    "未知": "Unknown",
    "汇总": "Summary",
    "漏报": "Unreported",
    "我": "Me",
    "后续任务的执行方式": "Execution mode for future tasks",
    "额度统计": "Quota Stats",
    "实时统计": "Live Stats",
    "使用与断点分析": "Usage & Breakpoint Analysis",
    "24 小时": "24 Hours",
    "7 天": "7 Days",
    "30 天": "30 Days",
    "重置基线": "Reset Baseline",
    "恢复全量": "Restore Full",
    "复制报告": "Copy Report",
    "当前没有进行中的任务": "No active tasks right now",
    "已批准（含已使用）": "Approved (incl. used)",
    "已拒绝": "Rejected",
    "已过期": "Expired",
    "已失效": "Stale",
    "重载生效": "Reload to Apply",
    "网卡地址": "Network Interface",
    "复制地址": "Copy Address",
    "生成新 PIN": "Generate New PIN",
    "已连接手机": "Connected Phones",
    " 台": "",
    "踢掉全部手机": "Disconnect All Phones",
    "已开启": "Enabled",
    "未开启": "Disabled",
    "已保存，需重载生效": "Saved; reload required",
    "正在开启局域网访问…": "Enabling LAN access…",
    "正在关闭局域网访问…": "Disabling LAN access…",
    "已开启局域网访问": "LAN access enabled",
    "已关闭局域网访问": "LAN access disabled",
    "更新局域网访问失败": "Failed to update LAN access",
    "正在生成新 PIN…": "Generating new PIN…",
    "已生成新 PIN，仅显示一次": "New PIN generated (shown once)",
    "已生成新 PIN": "New PIN generated",
    "生成新 PIN 失败": "Failed to generate new PIN",
    "正在断开全部手机…": "Disconnecting all phones…",
    "已断开全部手机连接": "All phones disconnected",
    "断开手机连接失败": "Failed to disconnect phones",
    "正在发起重载…": "Starting reload…",
    "正在重载，等待新进程就绪…": "Reloading, waiting for new process…",
    "发起重载失败": "Failed to start reload",
    "已复制访问地址": "Access URL copied",
    "复制失败，请手动复制": "Copy failed, please copy manually",
    "读取局域网访问状态失败": "Failed to read LAN access status",
    "当前环境不支持局域网访问": "LAN access is not supported in this environment",
    "连接状态": "Connection Status",
    "已关闭": "Closed",
    "运行状态自检": "Runtime Self-check",
    "发起受控管理变更（需桌面确认窗批准）": "Request Controlled Admin Change (Desktop Approval Required)",
    "申请切换主控": "Request Lead Switch",
    "申请会话换绑": "Request Session Rebind",
    "注销远端": "Sign Out Remote",
    "方案对比": "Compare Plans",
    "比稿汇总": "Bake-off Summary",
    "待系统确认": "Pending System Approval",
    "对话": "Chat",
    "返回对话": "Back to Chat",
    "改动对比": "Diff Compare",
    "并排": "Split",
    "统一": "Unified",
    "分工摘要": "Assignment Summary",
    "去系统确认窗批准": "Approve in System Dialog",
    "工作区路径": "Workspace Path",
    "默认分支（可选）": "Default Branch (Optional)",
    "只读概览": "Read-only Overview",
    "展开详情": "Expand Details",
    "在线 · 最后成功": "Online · Last Success",
    "离线 · 缓存最后成功": "Offline · Cached Last Success",
    "成员与模型": "Members & Models",
    "运行状态": "Runtime Status",
    "审批记录": "Approval Log",
    "返回任务": "Back to Task",
    "返回工作台": "Back to Workbench",
    "待你确认的新安排": "New Plans to Confirm",
    "方案与分工调整": "Plan & Assignment Adjustments",
    "提醒记录": "Notification Log",
    "开启桌面通知": "Enable Desktop Notifications",
    "模式": "Mode",
    "目标主控": "Target Lead",
    "换绑成员": "Member to Rebind",
    "统计周期": "Time Range",
    "审批状态筛选": "Filter Approval Status",
    "多端额度统计": "Multi-Agent Quota Stats",
    "管理分段": "Settings Sections",
    "协作模式": "Collaboration Mode",
    "单次验收成本": "Cost / Accepted",
    "已验收任务": "Accepted Runs",
    "严格缓存命中率": "Strict Cache Hit",
    "创建 PR": "Create PR",
    "PR 创建成功": "PR Created",
    "PR 已更新": "PR Updated",
    "证据等级": "Evidence",
    "出于安全保护，最终放行需在桌面的 Team up 确认窗中点击「批准」。": "For safety, final approval must be confirmed in the desktop Team Up dialog.",
    "核心服务在线": "Core services online",
    "服务异常": "Service issue",
    "运行正常": "Running normally",
    "已更新只读运行状态（敏感字段已脱敏）": "Read-only runtime status updated (sensitive fields redacted)",
    "实测与待核验分项": "Measured & Pending Verification",
    "CLI · 已固定 SHA-256": "CLI · SHA-256 pinned",
    "桌面协作端": "Desktop collaboration agent",
    "MCP 看门狗待连接": "MCP watchdog waiting to connect",
    "远程 MCP 协作端": "Remote MCP collaboration agent",
    "只读诊断": "Read-only Diagnostics",
    "运行态接线与真实来源": "Runtime Wiring & Sources",
    "配置同步与升级状态": "Config Sync & Upgrade Status",
    "宿主配置同步": "Host Config Sync",
    "版本升级状态": "Version Upgrade Status",
    "优雅换版重启": "Graceful Reload Restart",
    "CLI 插件注册表": "CLI Plugin Registry",
    "重载 CLI 注册表": "Reload CLI Registry",
    "可读 Diff": "Readable Diff",
    "改档通道": "Policy Change Channel",
    "对抗评审会": "Adversarial Review Committee",
    "声明式验证钩子": "Declarative Verification Hooks",
    "本地断点埋点": "Local Telemetry",
    "配额来源": "Quota Source",
    "桌面通知": "Desktop Notifications",
    "Worker 会话复用": "Worker Session Reuse",
    "只读比稿汇总": "Read-only Bake-off Summary",
    "原生验证隔离": "Native Verification Isolation",
    "桌面端": "Desktop",
    "Kimi Work 由桌面端托管": "Kimi Work is hosted by the desktop app",
    "正在读取执行方式…": "Loading runtime modes…",
    "执行方式暂无法读取": "Runtime modes unavailable",
    "已启动": "Started",
    "运行中": "Running",
    "正常": "Normal",
    "已停止": "Stopped",
    "已关闭": "Disabled",
    "连接中": "Connecting",
    "缺少依赖": "Missing Dependency",
    "连接异常": "Connection Error",
    "待核验": "Unverified",
    "已在配置中关闭": "Disabled in config",
    "尚未配置飞书应用凭证": "Feishu credentials not configured",
    "缺少飞书 SDK 依赖": "Feishu SDK dependency missing",
    "飞书长连接通道异常": "Feishu long-connection error",
    "飞书机器人启动失败": "Feishu bot failed to start",
    "正在建立飞书连接": "Establishing Feishu connection",
    "High IL 审批窗聚焦": "High-IL Approval Window Focus",
    "协调器入队 · 桌面确认": "Coordinator queue · Desktop approval",
    "浏览器后台提醒已接线": "Browser background alerts wired",
    "覆盖未知": "Coverage unknown",
    "桌面端未连接，请先换绑或切回 CLI": "Desktop disconnected; rebind or switch back to CLI",
    "去换绑": "Rebind",
    "CLI 未就绪，暂无法按此方式派工": "CLI not ready for dispatch in this mode",
    "应用凭证：已配置 · 安全白名单：已设置": "Credentials: Configured · Allowlist: Set",
    "应用凭证：已配置 · 安全白名单：未设置": "Credentials: Configured · Allowlist: Not set",
    "应用凭证：未配置 · 安全白名单：已设置": "Credentials: Not configured · Allowlist: Set",
    "应用凭证：未配置 · 安全白名单：未设置": "Credentials: Not configured · Allowlist: Not set",
    "进行中任务：待读取": "Active tasks: Loading",
    "本地服务": "Local service",
    "本机服务": "Local service",
    "取消排空": "Cancel drain",
    "正在原地换版重启…": "Restarting in place…",
    "local_worktree · 独立低权": "local_worktree · Isolated low-privilege"
  };

  var ZH_EN_RULES = [
    ["^(\\d+) 可用$", "$1 ready"],
    ["^已交回 (\\d+)/(\\d+) · 进行中 (\\d+) · 受阻 (\\d+)$", "Delivered $1/$2 · Active $3 · Blocked $4"],
    ["^已交回 (\\d+)/(\\d+) · 进行中 (\\d+)$", "Delivered $1/$2 · Active $3"],
    ["^已交回 (\\d+)/(\\d+) · 受阻 (\\d+)$", "Delivered $1/$2 · Blocked $3"],
    ["^已交回 (\\d+)/(\\d+)$", "Delivered $1/$2"],
    ["^· 受阻 (\\d+)$", "· Blocked $1"],
    ["^覆盖 (\\d+)/(\\d+)$", "Coverage $1/$2"],
    ["^缓存 (\\S+) 覆盖 (\\d+)/(\\d+)$", "Cache $1 · $2/$3"],
    ["^缓存 (\\S+) · 覆盖 (\\d+)/(\\d+)$", "Cache $1 · $2/$3"],
    ["^动态任务池 · 已领 (\\d+)/(\\d+) · 绿灯 (\\d+) · 进行中 (\\d+)$", "Pool · Claimed $1/$2 · Passed $3 · Active $4"],
    ["^项目（(\\d+)）$", "Projects ($1)"],
    ["^项目\\((\\d+)\\)$", "Projects ($1)"],
    ["^已交回 (\\d+)$", "Delivered $1"],
    ["^已交回 (\\d+) 项$", "$1 delivered"],
    ["^进行中 (\\d+)$", "Active $1"],
    ["^待确认 (\\d+)$", "Pending $1"],
    ["^待开始 (\\d+)$", "To do $1"],
    ["^已完成 (\\d+)$", "Done $1"],
    ["^待验收 (\\d+)$", "To verify $1"],
    ["^(\\d+) 个任务$", "$1 tasks"],
    ["^(\\d+) 个会话$", "$1 sessions"],
    ["^(\\d+) 位成员$", "$1 members"],
    ["^(\\d+) 个文件$", "$1 files"],
    ["^(\\d+) 个账号$", "$1 accounts"],
    ["^(\\d+) 个备用账号$", "$1 backup accounts"],
    ["^(\\d+) 个活跃端$", "$1 active agents"],
    ["^(\\d+) 端当前绑定映射$", "$1-Agent Binding Map"],
    ["^(\\d+) 分钟$", "$1 min"],
    ["^(\\d+) 小时$", "$1 hr"],
    ["^(\\d+) 秒$", "$1s"],
    ["^剩余 (\\d+)%$", "$1% left"],
    ["^剩余 (\\d+) 分钟$", "$1 min left"],
    ["^覆盖率 (\\d+)%$", "Coverage $1%"],
    ["^命中率 (\\d+)%$", "Hit rate $1%"],
    ["^缓存命中率 (\\d+(?:\\.\\d+)?)%$", "Cache hit rate $1%"],
    ["^缓存命中率 (\\S+)$", "Cache hit rate $1"],
    ["^动态任务池 · 已领 (\\d+)/(\\d+)$", "Pool · Claimed $1/$2"],
    ["^已领 (\\d+)/(\\d+)$", "Claimed $1/$2"],
    ["^绿灯 (\\d+)$", "Passed $1"],
    ["^候选 (\\d+)$", "$1 candidates"],
    ["^第 (\\d+) 轮$", "Round $1"],
    ["^修订 v(\\d+)$", "Rev v$1"],
    ["^耗时 (\\d+(?:\\.\\d+)?)s$", "Took $1s"],
    ["^耗时 (\\d+)ms$", "Took $1ms"],
    ["^删除文件夹「(.+)」$", "Delete folder \"$1\""],
    ["^重命名文件夹「(.+)」$", "Rename folder \"$1\""],
    ["^归档文件夹「(.+)」$", "Archive folder \"$1\""],
    ["^归档「(.+)」$", "Archive \"$1\""],
    ["^恢复「(.+)」$", "Restore \"$1\""],
    ["^主控：(.+)$", "Lead: $1"],
    ["^主控 · (.+)$", "Lead · $1"],
    ["^主控（(.+)）$", "Lead ($1)"],
    ["^由 (.+) 统筹$", "Led by $1"],
    ["^已选 (\\d+) 位成员$", "$1 members selected"],
    ["^(\\d+) 份成员改动可对比$", "$1 member change sets to compare"],
    ["^候补待命 \\((\\d+)卡\\)$", "Standby ($1 cards)"],
    ["^共 (\\d+) 项$", "$1 items total"],
    ["^共 (\\d+) 条$", "$1 records total"],
    ["^(\\d+) 条记录$", "$1 records"],
    ["^在线 · 最后成功 (.+)$", "Online · Last success $1"],
    ["^离线 · 缓存最后成功 (.+)$", "Offline · Cached last success $1"],
    ["^已保存 (.+)$", "Saved $1"],
    ["^更新于 (.+)$", "Updated $1"],
    ["^最后更新 (.+)$", "Last updated $1"],
    ["^版本 (.+)$", "Version $1"],
    ["^工作区 (.+)$", "Workspace $1"],
    ["^分支 (.+)$", "Branch $1"],
    ["^独立复核\\s*·\\s*(.+)$", "Independent Review · $1"],
    ["^复核结果[:：]\\s*(.+)$", "Review Verdict: $1"],
    ["^CLI\\s*·\\s*主控统筹\\s*·\\s*(\\d+/\\d+)\\s*绿灯$", "CLI · Lead Orchestration · $1 passed"],
    ["^正在统筹\\s*(\\d+)\\s*张卡片：已绿灯交付\\s*(\\d+)\\s*张，执行中\\s*(\\d+)\\s*张。?$", "Coordinating $1 cards: $2 passed, $3 active."],
    ["^我把「(.+)」拆给下面几位成员同步推进：$", "Split \"$1\" across these agents in parallel:"],
    ["^已交付\\s*「(.+)」$", "Delivered \"$1\""],
    ["^执行中\\s*「(.+)」$", "Running \"$1\""],
    ["^当前项目共\\s*(\\d+)\\s*条记录（敏感字段已脱敏）$", "$1 record(s) in current project (secrets redacted)"],
    ["^开工审批\\s*·\\s*(.+)$", "Start Approval · $1"],
    ["^(\\d+)\\s*张工作卡$", "$1 cards"],
    ["^(.+)\\s*·\\s*(\\d+)\\s*个会话$", "$1 · $2 sessions"],
    ["^看改动\\s*→$", "View Diff →"],
    ["^本次推进需要你确认后继续放行$", "Approval required to continue"],
    ["^等待你确认$", "Awaiting your OK"],
    ["^主协调提醒$", "Lead Reminder"],
    ["^已通过$", "Approved"],
    ["^说下想做什么，主控会按复杂度自动规划分工（说「先讨论」可先只读探讨）\\s*(?:\\.\\.\\.|…)$", "Describe what to build — the lead plans & routes by complexity (say 'discuss first' for read-only)..."],
    ["^已加载改动预览$", "Diff preview loaded"],
    ["^修改\\s*·\\s*(.+)$", "Modified · $1"],
    ["^新增\\s*·\\s*(.+)$", "Added · $1"],
    ["^删除\\s*·\\s*(.+)$", "Deleted · $1"],
    ["^PR 创建成功[:：]\\s*(.+)$", "PR Created: $1"],
    ["^PR 已更新[:：]\\s*(.+)$", "PR Updated: $1"],
    ["^创建 PR 失败[:：]\\s*(.+)$", "PR creation failed: $1"],
    ["^证据等级\\s+(L[0-4].*)$", "Evidence $1"],
    ["^(L[0-4])\\s*·\\s*无有效证据$", "$1 · No Valid Evidence"],
    ["^(L[0-4])\\s*·\\s*静态/编译$", "$1 · Static / Build"],
    ["^(L[0-4])\\s*·\\s*单测通过$", "$1 · Unit Tests Passed"],
    ["^(L[0-4])\\s*·\\s*隔离/实机验证$", "$1 · Isolated / Live Verified"],
    ["^(L[0-4])\\s*·\\s*终审放行$", "$1 · Final Review Approved"],
    ["^部署标识[:：]\\s*(.+)$", "Deployment ID: $1"],
    ["^服务地址[:：]\\s*(.+)$", "Service address: $1"],
    ["^运行自检[:：]\\s*(.+)$", "Self-check: $1"],
    ["^已接入能力[:：]\\s*(\\d+)\\s*项$", "Capabilities: $1"],
    ["^进行中任务[:：]\\s*(\\d+)\\s*个$", "Active tasks: $1"],
    ["^(.+) 执行方式$", "$1 runtime mode"],
    ["^v([0-9.]+) 统一使用 CLI 引擎$", "v$1 uses the CLI engine by default"],
    ["^CLI · 已固定 (.+) · 已固定 SHA-256$", "CLI · Pinned $1 · SHA-256 pinned"],
    ["^CLI · (.+) · 已固定 SHA-256$", "CLI · $1 · SHA-256 pinned"],
    ["^已接线（内置 (\\d+) · 自定义 (\\d+)） · (.+)$", "Wired (built-in $1 · custom $2) · $3"],
    ["^已接线（仅无头 CLI 轨道 · 原生沿用旧钩子） · 与协调器隔离$", "Wired (headless CLI track · native keeps legacy hooks) · Isolated from coordinator"],
    ["^已接线 · 固定 pin 本机 CLI \\+ 规则回退$", "Wired · Pinned local CLI + rule fallback"],
    ["^已接线 · 本机主控\\+规则回退$", "Wired · Local lead + rule fallback"],
    ["^已接线 · (.+)$", "Wired · $1"],
    ["^仅手动切换 · (.+)$", "Manual only · $1"],
    ["^已就绪（(.+)） · 只读$", "Ready ($1) · Read-only"],
    ["^已采集 · (.+)$", "Collected · $1"],
    ["^单租约内自动返工复用（<= (\\d+) 轮 · >=(\\d+)% 重置）· 跨尝试仅 (.+)$", "Auto-rework session reuse (<= $1 rounds · reset >=$2%) · cross-attempt $3 only"],
    ["^(\\S+) · (\\d+) 次 · p95 ([0-9.]+) ms · 最大 ([0-9.]+) ms$", "$1 · $2 calls · p95 $3 ms · max $4 ms"],
    ["^(.+) · 已实测正常$", "$1 · Verified OK"],
    ["^(.+) · 待核验$", "$1 · Unverified"],
    ["^冲突 (\\d+) 处 · 漏报 (\\d+) 笔$", "$1 conflicts · $2 unreported"],
    ["^冲突 (\\d+) 处$", "$1 conflicts"],
    ["^覆盖未知 · 漏报 (\\d+) 笔$", "Coverage unknown · $1 unreported"],
    ["^漏报 (\\d+) 笔$", "$1 unreported"],
    ["^缓存账本[:：]\\s*(.+)$", "Cache ledger: $1"],
    ["^MCP 看门狗在线（监听 (\\d+) · 执行中 (\\d+)）$", "MCP watchdog online (listening $1 · active $2)"],
    ["^远程 MCP 网关在线（监听 (\\d+) · 执行中 (\\d+)）$", "Remote MCP gateway online (listening $1 · active $2)"],
    ["^远程 MCP 网关待连接$", "Remote MCP gateway waiting to connect"],
    ["^外部故障 (\\d+) · 内部故障 (\\d+) · 慢操作 (\\d+)$", "External errors $1 · Internal errors $2 · Slow ops $3"],
    ["^指纹 (.+) · 内部 · (\\d+) 次$", "Fingerprint $1 · Internal · $2 times"],
    ["^指纹 (.+) · 外部 · (\\d+) 次$", "Fingerprint $1 · External · $2 times"],
    ["^已同步 (\\d+)/(\\d+) · 漂移 (\\d+) · 缺失 (\\d+)$", "Synced $1/$2 · Drifted $3 · Missing $4"],
    ["^运行正常（v([^）]*)） · 回滚快照就绪$", "Running normally (v$1) · Rollback snapshot ready"],
    ["^运行正常（v([^）]*)）$", "Running normally (v$1)"],
    ["^覆盖 (\\d+)/(\\d+) \\+ 汇总 (\\d+) · 漏报 (\\d+)$", "Coverage $1/$2 + Summary $3 · Unreported $4"],
    ["^覆盖 (\\d+)/(\\d+) · 漏报 (\\d+)$", "Coverage $1/$2 · Unreported $3"],
    ["^覆盖 (\\d+)/(\\d+) \\+ 汇总 (\\d+)$", "Coverage $1/$2 + Summary $3"]
  ];

  var COMPILED_RULES = ZH_EN_RULES.map(function (pair) {
    return [new RegExp(pair[0]), pair[1]];
  });

  var SKIP_TAGS = {
    SCRIPT: true,
    STYLE: true,
    CODE: true,
    PRE: true,
    NOSCRIPT: true,
    TEXTAREA: true
  };
  var SKIP_CLASSES = [
    "diff-code",
    "diff-line",
    "chat-user-bubble",
    "chat-text",
    "task-nav-label",
    "project-group-name",
    "project-folder-name",
    "kanban-card-title"
  ];
  var SKIP_IDS = { "chat-task-title": true };
  var ATTRS = ["placeholder", "title", "aria-label"];
  var textCache = (typeof WeakMap === "function") ? new WeakMap() : null;
  var attrCache = (typeof WeakMap === "function") ? new WeakMap() : null;

  var currentLocale = "zh";
  var origDocTitle = null;
  var appliedDocTitle = null;
  var observer = null;
  var observerActive = false;
  var pendingNodes = new Set();
  var pendingAttrNodes = new Set();
  var flushScheduled = false;
  var started = false;

  function readStorage(key) {
    try {
      if (window.localStorage) return window.localStorage.getItem(key);
    } catch (err) {}
    return null;
  }

  function writeStorage(key, val) {
    try {
      if (window.localStorage) window.localStorage.setItem(key, val);
    } catch (err) {}
  }

  function detectLocale() {
    var search = (window.location && typeof window.location.search === "string") ? window.location.search : "";
    var m = /[?&]lang=([^&#]+)/.exec(search);
    if (m) {
      var q = m[1].replace(/\+/g, " ").toLowerCase();
      if (q === "en") return "en";
      if (q === "zh") return "zh";
    }
    var saved = readStorage(STORAGE_KEY);
    if (saved === "en" || saved === "zh") return saved;
    var nav = (typeof navigator !== "undefined" && (navigator.language || navigator.userLanguage)) || "";
    if (/^en/i.test(nav)) return "en";
    return "zh";
  }

  function hasCJK(s) {
    return /[一-鿿]/.test(s);
  }

  function translateText(value) {
    if (typeof value !== "string" || !value) return value;
    if (Object.prototype.hasOwnProperty.call(ZH_TO_EN, value)) return ZH_TO_EN[value];
    var m = /^(\s*)([\s\S]*?)(\s*)$/.exec(value);
    var lead = m ? m[1] : "";
    var trail = m ? m[3] : "";
    var core = m ? m[2] : value;
    if (!core || !hasCJK(core)) return value;
    if (Object.prototype.hasOwnProperty.call(ZH_TO_EN, core)) {
      return lead + ZH_TO_EN[core] + trail;
    }
    for (var i = 0; i < COMPILED_RULES.length; i++) {
      var pair = COMPILED_RULES[i];
      if (pair[0].test(core)) {
        return lead + core.replace(pair[0], pair[1]) + trail;
      }
    }
    return value;
  }

  function getAttr(el, name) {
    return typeof el.getAttribute === "function" ? el.getAttribute(name) : null;
  }

  function setAttr(el, name, value) {
    if (typeof el.setAttribute === "function") el.setAttribute(name, value);
  }

  function removeAttr(el, name) {
    if (typeof el.removeAttribute === "function") el.removeAttribute(name);
  }

  function isBuiltInSentinelText(el) {
    var txt = (el && typeof el.textContent === "string") ? el.textContent.trim() : "";
    return txt === "新任务" || txt === "默认项目" || txt === "New Task" || txt === "Default Project";
  }

  function isSkippedElement(el) {
    if (!el || el.nodeType !== 1) return false;
    var tag = (el.tagName || el.nodeName || "").toUpperCase();
    if (SKIP_TAGS[tag]) return true;
    if (typeof el.hasAttribute === "function") {
      if (el.hasAttribute("data-i18n-skip")) return true;
    } else if (getAttr(el, "data-i18n-skip") !== null) {
      return true;
    }
    var ce = getAttr(el, "contenteditable");
    if (ce !== null && String(ce).toLowerCase() !== "false") return true;
    if (el.isContentEditable) return true;
    if (isBuiltInSentinelText(el)) return false;
    var id = el.id || getAttr(el, "id") || "";
    if (id && SKIP_IDS[id]) return true;
    if (el.classList && typeof el.classList.contains === "function") {
      for (var i = 0; i < SKIP_CLASSES.length; i++) {
        if (el.classList.contains(SKIP_CLASSES[i])) return true;
      }
    } else {
      var cls = typeof el.className === "string" ? (" " + el.className + " ") : "";
      for (var j = 0; j < SKIP_CLASSES.length; j++) {
        if (cls.indexOf(" " + SKIP_CLASSES[j] + " ") !== -1) return true;
      }
    }
    return false;
  }

  function hasSkippedAncestor(node) {
    var p = node && node.parentNode;
    while (p && p !== document.body) {
      if (isSkippedElement(p)) return true;
      p = p.parentNode;
    }
    return false;
  }

  function syncTextNode(node) {
    var cur = node.nodeValue;
    if (cur == null) return;
    var rec = textCache ? textCache.get(node) : null;
    if (!rec) {
      rec = { orig: cur, applied: cur };
      if (textCache) textCache.set(node, rec);
    } else if (cur !== rec.applied) {
      rec.orig = cur;
    }
    if (currentLocale === "en") {
      var next = translateText(rec.orig);
      if (next !== cur) node.nodeValue = next;
      rec.applied = next;
    } else {
      if (textCache) {
        if (cur === rec.applied || cur === translateText(rec.orig)) node.nodeValue = rec.orig;
        textCache.delete(node);
      } else if (hasCJK(cur) === false) {
        node.nodeValue = rec.orig;
      }
    }
  }

  function syncElementAttrs(el) {
    if (currentLocale === "en") {
      var store = attrCache ? attrCache.get(el) : null;
      if (!store) {
        store = {};
        if (attrCache) attrCache.set(el, store);
      }
      for (var i = 0; i < ATTRS.length; i++) {
        var attr = ATTRS[i];
        var cacheName = "data-i18n-orig-" + attr;
        var val = getAttr(el, attr);
        var orig = getAttr(el, cacheName);
        if (val === null) {
          if (orig !== null) removeAttr(el, cacheName);
          delete store[attr];
          continue;
        }
        if (orig === null || (store[attr] !== undefined && val !== store[attr] && val !== translateText(orig))) {
          orig = val;
          setAttr(el, cacheName, orig);
        }
        var translated = translateText(orig);
        if (val !== translated) setAttr(el, attr, translated);
        store[attr] = translated;
      }
    } else {
      for (var j = 0; j < ATTRS.length; j++) {
        var a = ATTRS[j];
        var cn = "data-i18n-orig-" + a;
        var saved = getAttr(el, cn);
        if (saved !== null) {
          var cur = getAttr(el, a);
          var lastApplied = (attrCache && attrCache.get(el)) ? attrCache.get(el)[a] : undefined;
          if (lastApplied === undefined || cur === lastApplied || cur === translateText(saved)) {
            setAttr(el, a, saved);
          }
          removeAttr(el, cn);
        }
      }
      if (attrCache) attrCache.delete(el);
    }
  }

  function syncDocumentTitle() {
    if (typeof document.title !== "string") return;
    var cur = document.title;
    if (origDocTitle === null) {
      origDocTitle = cur;
      appliedDocTitle = cur;
    } else if (cur !== appliedDocTitle) {
      origDocTitle = cur;
    }
    if (currentLocale === "en") {
      var next = translateText(origDocTitle);
      if (next !== cur) document.title = next;
      appliedDocTitle = next;
    } else {
      if (cur === appliedDocTitle || cur === translateText(origDocTitle)) {
        if (cur !== origDocTitle) document.title = origDocTitle;
      }
      origDocTitle = null;
      appliedDocTitle = null;
    }
  }

  function walk(node) {
    if (!node) return;
    if (node.nodeType === 3) {
      if (!hasSkippedAncestor(node)) syncTextNode(node);
      return;
    }
    if (node.nodeType === 1) {
      var tagName = (node.tagName || node.nodeName || "").toUpperCase();
      if (tagName === "TEXTAREA") {
        if (!hasSkippedAncestor(node)) syncElementAttrs(node);
        return;
      }
      if (isSkippedElement(node) || hasSkippedAncestor(node)) return;
      syncElementAttrs(node);
    }
    var children = node.childNodes;
    if (!children) return;
    var list = Array.prototype.slice.call(children);
    for (var i = 0; i < list.length; i++) walk(list[i]);
  }

  function syncLocaleChrome() {
    if (document.documentElement) {
      document.documentElement.lang = currentLocale === "en" ? "en" : "zh-CN";
    }
    if (document.body) {
      if (document.body.dataset) document.body.dataset.locale = currentLocale;
      else setAttr(document.body, "data-locale", currentLocale);
    }
    if (typeof document.querySelectorAll === "function") {
      var btns = document.querySelectorAll("#v5-locale-seg [data-set-locale]");
      for (var i = 0; i < btns.length; i++) {
        var btn = btns[i];
        var active = getAttr(btn, "data-set-locale") === currentLocale;
        if (btn.classList && typeof btn.classList.toggle === "function") {
          btn.classList.toggle("is-active", active);
        }
        setAttr(btn, "aria-pressed", active ? "true" : "false");
      }
    }
  }

  function startObserver() {
    if (!observer || observerActive || currentLocale !== "en" || !document.body) return;
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      characterData: true,
      attributes: true,
      attributeFilter: ATTRS
    });
    observerActive = true;
  }

  function stopObserver() {
    if (observer && observerActive) {
      observer.disconnect();
      observerActive = false;
    }
  }

  function applyDom(root) {
    stopObserver();
    try {
      var target = root || document;
      if (target === document) {
        if (document.body) walk(document.body);
        if (document.documentElement && document.documentElement !== document.body) {
          syncElementAttrs(document.documentElement);
        }
        syncDocumentTitle();
      } else {
        walk(target);
      }
      syncLocaleChrome();
    } finally {
      if (currentLocale === "en") startObserver();
    }
  }

  function flushPending() {
    flushScheduled = false;
    var nodeBatch = pendingNodes;
    var attrBatch = pendingAttrNodes;
    pendingNodes = new Set();
    pendingAttrNodes = new Set();
    if (currentLocale !== "en" || (!nodeBatch.size && !attrBatch.size)) return;
    stopObserver();
    try {
      nodeBatch.forEach(function (n) {
        if (!n || hasSkippedAncestor(n)) return;
        if (n.nodeType === 1 && !isSkippedElement(n)) walk(n);
        else if (n.nodeType === 3) syncTextNode(n);
      });
      attrBatch.forEach(function (el) {
        if (!el || el.nodeType !== 1 || isSkippedElement(el) || hasSkippedAncestor(el)) return;
        syncElementAttrs(el);
      });
    } finally {
      if (currentLocale === "en") startObserver();
    }
  }

  function enqueueFlush() {
    if (!flushScheduled) {
      flushScheduled = true;
      if (typeof window.queueMicrotask === "function") window.queueMicrotask(flushPending);
      else Promise.resolve().then(flushPending);
    }
  }

  function scheduleFlush(node) {
    pendingNodes.add(node);
    enqueueFlush();
  }

  function scheduleAttrFlush(el) {
    pendingAttrNodes.add(el);
    enqueueFlush();
  }

  function onMutations(mutations) {
    if (currentLocale !== "en") return;
    for (var i = 0; i < mutations.length; i++) {
      var m = mutations[i];
      if (m.type === "attributes") {
        if (m.target && m.target.nodeType === 1 && !isSkippedElement(m.target) && !hasSkippedAncestor(m.target)) {
          scheduleAttrFlush(m.target);
        }
      } else if (m.type === "characterData") {
        if (m.target && !hasSkippedAncestor(m.target)) scheduleFlush(m.target);
      } else if (m.type === "childList" && m.addedNodes) {
        if (m.target && (isSkippedElement(m.target) || hasSkippedAncestor(m.target))) continue;
        for (var j = 0; j < m.addedNodes.length; j++) {
          var added = m.addedNodes[j];
          if (added && !hasSkippedAncestor(added)) scheduleFlush(added);
        }
      }
    }
  }

  function findLocaleButton(node) {
    var cur = node;
    while (cur && cur.nodeType !== 9) {
      if (cur.nodeType === 1 && getAttr(cur, "data-set-locale") !== null) {
        var seg = getAttr(cur, "data-set-locale");
        if (seg === "en" || seg === "zh") return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  }

  function onDocumentClick(e) {
    var btn = findLocaleButton(e.target);
    if (btn) setLocale(getAttr(btn, "data-set-locale"));
  }

  function getLocale() {
    return currentLocale;
  }

  function setLocale(next) {
    currentLocale = next === "en" ? "en" : "zh";
    writeStorage(STORAGE_KEY, currentLocale);
    applyDom(document);
    if (typeof window.dispatchEvent === "function" && typeof Event === "function") {
      try {
        window.dispatchEvent(new Event("resize"));
      } catch (err) {}
    }
  }

  function start() {
    if (started) return;
    started = true;
    currentLocale = detectLocale();
    if (typeof MutationObserver === "function") {
      observer = new MutationObserver(onMutations);
    }
    applyDom(document);
    if (typeof document.addEventListener === "function") {
      document.addEventListener("click", onDocumentClick, false);
    }
  }

  window.TeamUpI18n = {
    getLocale: getLocale,
    setLocale: setLocale,
    translateText: translateText,
    applyDom: applyDom,
    ZH_TO_EN: ZH_TO_EN
  };

  if (document.readyState === "loading" && typeof document.addEventListener === "function") {
    document.addEventListener("DOMContentLoaded", start, { once: true });
  } else {
    start();
  }
})();
