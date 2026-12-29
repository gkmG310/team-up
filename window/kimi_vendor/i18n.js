(function () {
  "use strict";

  var STORAGE_KEY = "teamup_locale";
  var ZH_TO_EN = {
    "新建会话": "New Session",
    "待我处理": "Needs You",
    "待拍板 / 待批准": "To Decide / Approve",
    "审查阻断": "Review Blocked",
    "评审端暂不可用": "Reviewer Unavailable",
    "需介入失败": "Failed (Needs Attention)",
    "待批准": "Pending Approval",
    "任务失败": "Task Failed",
    "卡片失败": "Card Failed",
    "当前没有待你处理的任务": "No tasks need your attention right now",
    "显示全部项目": "Show All Projects",
    "基于任务基线至当前卡片提交": "Task baseline to current card commit",
    "筛选文件路径…": "Filter file paths…",
    "筛选文件路径": "Filter file paths",
    "无匹配文件": "No matching files",
    "二进制": "Binary",
    "已省略": "Omitted",
    "截断": "Truncated",
    "已脱敏": "Redacted",
    "新增": "Added",
    "修改": "Modified",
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
    "历史已验收 · 当前未核": "Previously accepted · Unchecked now",
    "已验收 · 未核": "Accepted · Unchecked",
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
    "最高": "Max",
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
    "已关闭": "Disabled",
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
    "local_worktree · 独立低权": "local_worktree · Isolated low-privilege",
    "收起": "Collapse",
    "进展简报": "Progress Brief",
    "变化": "Changes",
    "暂无新增里程碑变化": "No new milestone changes",
    "按当前计划继续推进": "Continue per the current plan",
    "推进中，可随时查看看板或发送 @追问": "In progress — check the board anytime or send an @follow-up",
    "收起详情": "Collapse details",
    "当前尚无可对比代码改动": "No code changes to compare yet",
    "代码卡片在独立 Git worktree 产生改动并交回后，将在此列出涉及成员并开放并排/统一对比。": "Once code cards produce changes in an isolated Git worktree and hand them back, involved members will be listed here with side-by-side/unified comparison enabled.",
    "代码卡片在独立 Git worktree 完成改动并交回后，将在此列出可对比的卡片与成员。": "Once code cards complete changes in an isolated Git worktree and hand them back, comparable cards and members will be listed here.",
    "尚未有代码卡片交回改动": "No code cards have returned changes yet",
    "成员在独立 Git worktree 产生改动并交回后，将在此列出并开放并排/统一对比。": "Once members produce changes in an isolated Git worktree and hand them back, they will be listed here with side-by-side/unified comparison enabled.",
    "查看该卡改动": "View this card's changes",
    "可点击下方单卡直接打开并排/统一 Diff，或点击右上角发起多视角只读评审会。": "Click an individual card below to open side-by-side/unified Diff, or use the top-right button to start a multi-perspective read-only review.",
    "点击右上角「打开完整对比与审查」可查看并排/统一 Diff、发起多视角只读评审会或一键转返工。": "Click \"Open full compare & review\" at top right to view side-by-side/unified Diff, start a multi-perspective read-only review, or send back for rework in one click.",
    "Kimi 授权已确认，额度读取待确认。": "Kimi authorization confirmed — quota pending confirmation.",
    "Kimi 授权已完成，额度读取待确认。": "Kimi authorization complete — quota pending confirmation.",
    "缓存 暂无": "Cache N/A",
    "未上报": "Unreported",
    "暂不可查": "Not available yet",
    "暂不支持查余额": "Balance check not supported",
    "可查池平均剩余": "Avg. remaining in queryable pools",
    "活跃绑定端": "Active bound agents",
    "桌面端协作托管": "Desktop-hosted collaboration",
    "远程 MCP 协作托管": "Remote MCP-hosted collaboration",
    "额度由桌面端管理": "Quota managed by the desktop app",
    "额度由 Gemini 官方页管理": "Quota managed on the official Gemini page",
    "ChatGPT · 官方订阅": "ChatGPT · Official Subscription",
    "Kimi Official · 官方订阅": "Kimi Official · Official Subscription",
    "备用账号": "Backup account",
    "每周额度": "Weekly quota",
    "每月额度": "Monthly quota",
    "平均上下文占用": "Avg. context usage",
    "平均缓存命中": "Avg. cache hits",
    "累计费用 / 今日": "Total spend / Today",
    "立即续期": "Renew now",
    "立即续期 Kimi Official": "Renew Kimi Official now",
    "换号 / 重新登录": "Switch account / Sign in again",
    "换号或重新登录 Kimi Official": "Switch account or sign in to Kimi Official again",
    "打开 Kimi 授权页": "Open Kimi authorization page",
    "打开连接器配置": "Open connector settings",
    "打开桌面客户端": "Open desktop client",
    "重新登录授权": "Sign in and authorize again",
    "继续换号": "Continue account switch",
    "查看官方订阅页": "View official subscription page",
    "打开 Gemini 自定义连接器": "Open Gemini custom connector",
    "Cockpit 近期本机样本": "Cockpit recent local samples",
    "Gemini 5 小时": "Gemini 5-hour",
    "Gemini 每周": "Gemini weekly",
    "Claude/GPT 5 小时": "Claude/GPT 5-hour",
    "Claude/GPT 每周": "Claude/GPT weekly",
    "额度池": "Quota pool",
    "账号池": "Account pool",
    "供应商配置切换": "Provider configuration switch",
    "申请切换": "Request switch",
    "切换账号请求待确认或未受理": "Account switch request pending or not accepted",
    "当前绑定账号 / 池": "Current bound account / pool",
    "实时剩余": "Live remaining",
    "紧缺": "Critical",
    "快照离线 · 未虚构数值": "Snapshot offline · No fabricated values",
    "暂无样本": "No samples yet",
    "月度总额度（Kimi / Code 拆分）无官方公开 API。": "Monthly total quota (Kimi / Code split) has no official public API.",
    "Gemini 网页端通过官方自定义远程 MCP 接入（Tailscale Funnel + OAuth 2.0）。": "Gemini web connects via the official custom remote MCP (Tailscale Funnel + OAuth 2.0).",
    "正在汇总本地行为日志与断点指标…": "Aggregating local behavior logs and breakpoint metrics…",
    "统计汇总超时，请点击刷新重试。": "Stats aggregation timed out. Click Refresh to retry.",
    "当前模式未连接统计接口（仅在线工作台服务可用）。": "Analytics API not connected in current mode (only available in the online workbench service).",
    "暂无法读取使用洞察数据。": "Unable to read usage insights right now.",
    "按用途核对": "Check by Purpose",
    "按执行端核对": "Check by Agent",
    "协作漏斗": "Collaboration Funnel",
    "产品断点识别": "Product Breakpoint Detection",
    "各端宿主稳定性": "Per-Agent Host Stability",
    "讨论 → 派工": "Discussion → Dispatch",
    "真实缓存命中（逐调用）": "Real Cache Hits (Per Call)",
    "真实缓存与协作开销账本": "Real Cache & Collaboration Cost Ledger",
    "会话连续性（前缀 / 续接）": "Session Continuity (Prefix / Reuse)",
    "验证门禁通过率": "Verification Gate Pass Rate",
    "主控耗时 P50 / P95": "Lead Latency P50 / P95",
    "当前摘要未包含逐调用缓存账本字段": "Current summary does not include per-call cache ledger fields",
    "当前数据源未返回逐调用缓存账本（旧版服务或历史快照）。": "Current data source did not return the per-call cache ledger (legacy service or historical snapshot).",
    "当前时间窗内暂未触发异常断点。": "No abnormal breakpoints triggered in the current time window.",
    "暂无已验收记录": "No accepted records yet",
    "暂无已取消记录": "No cancelled records yet",
    "暂无未验收记录": "No unaccepted records yet",
    "暂无待核记录": "No records pending verification",
    "旧版数据暂缺": "Legacy data unavailable",
    "暂无调用记录": "No calls recorded yet",
    "暂无验证样本": "No verification samples yet",
    "最近调用明细": "Recent call details",
    "未知（未上报）": "Unknown (unreported)",
    "更新统计基线失败，请稍后重试": "Failed to update stats baseline. Please retry later.",
    "已重置统计基线": "Stats baseline reset",
    "已恢复全量统计": "Full stats restored",
    "· 已验收": "· Accepted",
    "正在读取七端只读自检状态…": "Reading read-only self-check status for all seven agents…",
    "请输入电脑端 Team Up 显示的配对 PIN 完成连接。": "Enter the pairing PIN shown on Team Up on your computer to connect.",
    "请输入配对 PIN。": "Enter the pairing PIN.",
    "请启用 JavaScript 以完成远端配对。": "Please enable JavaScript to complete remote pairing.",
    "远端访问配对 · Team Up": "Remote Access Pairing · Team Up",
    "网络异常，请重试。": "Network error. Please try again.",
    "配对 PIN 错误，请重试。": "Incorrect pairing PIN. Please try again.",
    "PIN 已锁定，请稍后重试。": "PIN is locked. Please try again later.",
    "PIN 已暂时锁定。": "PIN is temporarily locked.",
    "服务端未配置配对 PIN。": "Pairing PIN is not configured on the server.",
    "状态读取中": "Reading status",
    "待处理": "Pending",
    "已停用": "Disabled",
    "已取消": "Cancelled",
    "需重新连接": "Reconnect required",
    "需处理": "Action needed",
    "阻断放行": "Release blocked",
    "部分待核验": "Partially unverified",
    "正在处理": "Processing",
    "待命中": "Standby",
    "存在关注项": "Items need attention",
    "存在占用锁": "Occupancy lock present",
    "已完成改动": "Changes completed",
    "已全部完成": "All completed",
    "常规自动 · 关键确认": "Standard Auto · Key Confirmations",
    "待连接": "Waiting to connect",
    "待审批": "Pending approval",
    "待接收": "Pending receipt",
    "待核": "Pending check",
    "未开始": "Not started",
    "阻塞": "Blocked",
    "阻塞待处理": "Blocked, pending action",
    "已暂停派工": "Dispatch paused",
    "已验收 · 当前待核": "Accepted · Pending current check",
    "未绑定": "Unbound",
    "未接入": "Not connected",
    "已上报": "Reported",
    "端": "agents",
    "实时同步": "Live sync",
    "cc-switch 实时同步": "cc-switch live sync",
    "申请切换配置": "Request Profile Switch",
    "供应商配置切换": "Provider Profile Switching",
    "OpenCode Go · 共享订阅池": "OpenCode Go · Shared Subscription Pool",
    "OpenCode Go · 订阅池": "OpenCode Go · Subscription Pool",
    "账号池": "Account Pool",
    "上次额度": "Previous quota",
    "月度总额度（Kimi / Code 拆分）无官方公开 API。": "Monthly total quota (Kimi / Code split) has no official public API.",
    "查看官方订阅页": "Open Official Subscription Page",
    "Gemini 网页端通过官方自定义远程 MCP 接入（Tailscale Funnel + OAuth 2.0）。": "Gemini Web connects via official custom remote MCP (Tailscale Funnel + OAuth 2.0).",
    "查看官方额度页": "Open Official Quota Page",
    "打开 Gemini 自定义连接器": "Open Gemini Custom Connectors",
    "打开连接器配置": "Open Connector Settings",
    "打开桌面客户端": "Open Desktop Client",
    "重新登录授权": "Re-authenticate",
    "继续换号": "Continue Switch",
    "已取消换号。": "Account switch cancelled.",
    "打开 Kimi 授权页": "Open Kimi Auth Page",
    "立即续期 Kimi Official": "Renew Kimi Official now",
    "换号或重新登录 Kimi Official": "Switch account or re-login Kimi Official",
    "额度数据已更新": "Quota data updated",
    "端侧接入与凭据": "Agent Connections & Credentials",
    "已就绪": "Ready",
    "待验证": "Pending verification",
    "配置连接": "Configure",
    "重新验证": "Re-verify",
    "已实测正常": "Verified OK",
    "快照通道在线（服务与锁待核验）": "Snapshot channel online (service & lock pending check)",
    "申请确认新版": "Request Version Approval",
    "待自检": "Pending self-check",
    "可立即参与任务": "Ready to join tasks immediately",
    "当前暂无阶段成果": "No stage results yet",
    "等待开始新协作": "Ready to start a new collaboration",
    "成员完成交回、记录短结论或产物验收后，将在此集中展示真实成果与依据。": "Once members deliver results, short conclusions, or accepted deliverables, verified outcomes and evidence will appear here.",
    "在左侧输入任务目标后，可在此直接查看交付成果、切换到看板追踪多卡进度，或在改动页核对 Diff。": "Enter a goal on the left to inspect deliverables here, switch to Board to track cards, or review diffs in Changes.",
    "交付核对与独立审查": "Deliverable Check & Independent Review",
    "查看审查记录": "View Review Log",
    "非代码类任务不会产生 Git worktree 代码改动；请切换到「成果」核对交回正文与依据，或点击右上角查看独立审查记录。": "Non-code tasks do not produce Git worktree diffs; switch to Results to review deliverables and evidence, or view the independent review log above.",
    "代码卡": "Code Card",
    "冲突": "Conflict",
    "旧版数据暂缺": "Unavailable in legacy data",
    "当前摘要未包含逐调用缓存账本字段": "Current summary does not include per-call cache ledger fields",
    "当前数据源未返回逐调用缓存账本（旧版服务或历史快照）。": "Current data source did not return a per-call cache ledger (legacy server or snapshot).",
    "暂无验证样本": "No verification samples",
    "查看真实逐调用缓存账本": "View real per-call cache ledger",
    "运行中主任务不可归档": "Active main task cannot be archived",
    "运行中的当前主任务不能删除": "Active main task cannot be deleted",
    "运行中的当前主任务不能归档": "Active main task cannot be archived",
    "未检测到局域网地址": "No LAN address detected",
    "受控管理发起": "Request Controlled Admin Action",
    "原生端填新会话 ID（手动端留空）": "Enter new session ID for native agents (leave blank for manual)",
    "收起待确认抽屉": "Close pending drawer",
    "收起方案抽屉": "Close plan drawer",
    "例如：D:\\Work\\my-project": "e.g. D:\\Work\\my-project",
    "保存结果待确认，请刷新核对": "Save result unconfirmed; please refresh to verify",
    "任务名称未保存": "Task name not saved",
    "保存结果待核对": "Save result pending check",
    "执行方式未保存": "Execution mode not saved",
    "已保存执行方式，适用于后续派工": "Execution mode saved for future dispatches",
    "该任务当前无待确认事项": "No pending confirmations for this task",
    "实时快照已过期或任务不一致，未能生成比稿汇总。": "Live snapshot expired or task mismatch; could not generate bake-off summary.",
    "比稿汇总请求失败，请稍后重试。": "Bake-off summary request failed; please retry later.",
    "PIN 已锁定，请稍后重试。": "PIN is locked; please retry later.",
    "PIN 已暂时锁定。": "PIN is temporarily locked.",
    "请输入配对 PIN。": "Please enter the pairing PIN.",
    "服务端未配置配对 PIN。": "Pairing PIN is not configured on the server.",
    "配对 PIN 错误，请重试。": "Incorrect pairing PIN; please retry.",
    "网络异常，请重试。": "Network error; please retry.",
    "去确认": "Confirm",
    "旧": "Old",
    "新": "New",
    "变更": "Change",
    "统计范围：仅包含 Worker 执行派发（不含主控讨论、只读顾问与独立复核调用）": "Scope: Worker execution dispatches only (excludes lead discussions, read-only advisors, and independent review calls)",
    "无可计算输入": "No computable input",
    "会话汇总，调用覆盖未知": "Session summary, call coverage unknown",
    "暂无样本 / 0%": "No samples yet / 0%",
    "暂无样本 / 暂无样本": "No samples yet / No samples yet",
    "创建任务": "Tasks Created",
    "派发卡片": "Cards Dispatched",
    "验证通过": "Verification Passed",
    "验收合入": "Accepted & Merged",
    "未设置": "Not set",
    "待读取": "Loading",
    "已实测": "Measured",
    "验证门禁拦截交回": "Verification gate blocked handback",
    "订阅额度或速率受限（429）": "Subscription quota or rate limited (429)",
    "宿主认证或凭据失效": "Host authentication or credentials expired",
    "安全门禁或预算上限拦截": "Blocked by safety guard or budget cap",
    "主控或执行端超时/静默": "Lead or worker timed out / stalled",
    "守护进程重启中断执行（非宿主故障）": "Daemon restart interrupted execution (non-host fault)",
    "执行端早崩或退出码非零": "Worker crashed early or exited non-zero",
    "超时/静默兜底验收被触发": "Timeout/stall salvage verification triggered",
    "失败单阻断协作流转": "Failed runs blocked collaboration flow",
    "存在主动取消任务（无失败终态）": "Manually cancelled tasks present (no terminal failures)",
    "讨论后未转化为正式派工": "Discussions rarely converted into formal dispatches",
    "提示词前缀抖动影响缓存命中": "Prompt prefix churn degraded cache hits",
    "把失败检查项写入返工上下文，并要求执行端交回前运行同一组验证命令。": "Include failed checks in the rework context and require the worker to run the same verification commands before handback.",
    "先运行 status 核对各订阅池余量，切池分流，并避免高倍率 -fast 模型。": "Run status to check pool balances, route traffic to another pool, and avoid high-multiplier -fast models.",
    "重新登录对应宿主或刷新 API Key，恢复认证后再派发任务。": "Re-authenticate the affected host or refresh its API key before dispatching new tasks.",
    "prompt_budget_exceeded：精简规格；readback_required_before_retry：先回读确认；orphan_process_drain_unverified：核实旧进程排空后再重试。": "prompt_budget_exceeded: trim spec; readback_required_before_retry: read back first; orphan_process_drain_unverified: verify old processes drained before retrying.",
    "多种超时并存：优先拆分卡片或调大 timeoutSeconds，同时排查宿主静默与主控响应链路。": "Mixed timeouts: split cards or raise timeoutSeconds first, while investigating host stalls and lead response latency.",
    "主控超时为主：检查主控宿主负载与响应链路，必要时缩短单次讨论范围。": "Mostly lead timeouts: check the lead host load and response path, and narrow each discussion turn if needed.",
    "执行超时为主：拆分卡片缩小执行范围，或调大 timeoutSeconds 后重试。": "Mostly execution timeouts: split cards to narrow scope, or raise timeoutSeconds and retry.",
    "静默假死为主：检查宿主进程与看门狗，排查长时间零进展原因。": "Mostly silent stalls: inspect host processes and watchdog logs to diagnose prolonged zero progress.",
    "检查宿主负载与执行链路，按具体 reasonCode 分流处理超时。": "Inspect host load and execution paths, and handle timeouts according to each specific reasonCode.",
    "确认通过桌面图标或 teamup.cmd 按需拉起独立常驻的 teamupd，避免任务执行中手动重启后台服务。": "Launch standalone teamupd via the desktop shortcut or teamup.cmd, and avoid restarting the daemon mid-task.",
    "优先检查 CLI 启动、沙箱和会话恢复链路；按退出码与 reasonCode 分流，避免盲目重试。": "Inspect CLI launch, sandbox, and session-resume paths first; triage by exit code and reasonCode instead of blind retries.",
    "保留兜底验证，同时排查正常完成信号缺失原因，避免把兜底通过当作宿主稳定。": "Keep salvage verification enabled, but investigate missing completion signals instead of treating salvage passes as host stability.",
    "先处理不可重试原因与上游依赖失败，再决定是否单卡重试。": "Resolve non-retryable errors and upstream dependency failures first before retrying individual cards.",
    "仅包含主动中止记录，未发现失败终态任务；确认是否需重新派发即可。": "Contains only manual cancellations with no terminal failures; confirm whether re-dispatch is needed.",
    "减少重复澄清，让主控更早给出可直接派发的结构化草案。": "Cut repetitive clarification loops so the lead produces a dispatch-ready structured draft sooner.",
    "固定静态指令与任务约束前部，只把新轮次和动态摘要追加到尾部。": "Keep static instructions and task constraints at the front; append only new turns and dynamic summaries at the end.",
    "额度/限流受限": "Quota / rate limited",
    "认证或凭据失效": "Auth or credentials expired",
    "提示预算超限": "Prompt budget exceeded",
    "重试前需回读确认": "Readback required before retry",
    "旧进程排空未核实": "Old process drain unverified",
    "执行超时": "Execution timed out",
    "验证超时": "Verification timed out",
    "主控超时": "Lead timed out",
    "静默假死": "Silent stall",
    "零进展静默假死": "Zero-progress stall",
    "验证门禁失败": "Verification gate failed",
    "验证配置无效": "Invalid verification config",
    "宿主启动失败": "Host launch failed",
    "沙箱启动失败": "Sandbox launch failed",
    "输出解析失败": "Output parse failed",
    "输出超过上限": "Output limit exceeded",
    "改动超出批准写域": "Changes exceeded write scope",
    "未产生有效代码改动": "No valid code changes produced",
    "模型或推理档位无效": "Invalid model or effort override",
    "宿主拒绝执行工具命令": "Host denied tool command",
    "执行租约已过期": "Execution lease expired",
    "只读依赖挂载目录异常": "Read-only mount tampered",
    "工作树创建失败": "Worktree creation failed",
    "合入主仓冲突": "Main-repo merge conflict",
    "上游依赖卡未通过": "Upstream dependency card failed",
    "CLI 异常退出": "CLI exited abnormally",
    "模型或档位校验未通过": "Model or effort check failed",
    "改动超出独占写域（含未忽略的临时/缓存文件）": "Changes exceeded exclusive write scope (incl. untracked temp/cache files)",
    "单次执行超时（建议拆分任务或调大超时）": "Single run timed out (split task or increase timeout)",
    "执行长时间无活动": "No execution activity for a long time",
    "360s 零文件进展早退": "Early exit after 360s with zero file progress",
    "未产生有效工作树改动": "No valid worktree changes produced",
    "无头 CLI 执行异常退出": "Headless CLI exited abnormally",
    "无头 CLI 启动失败": "Headless CLI launch failed",
    "订阅额度或速率受限 (429)（建议切换其他额度池）": "Subscription quota or rate limited (429) (switch quota pool)",
    "宿主沙箱启动失败": "Host sandbox launch failed",
    "强制输入超出提示词预算": "Required input exceeded prompt budget",
    "受控操作重试前需先回读确认": "Readback required before retrying controlled op",
    "旧进程排空未核实，已暂停续派": "Old process drain unverified; dispatch paused",
    "验证钩子执行失败": "Verify hook execution failed",
    "验证钩子执行超时": "Verify hook timed out",
    "验证钩子配置无效": "Invalid verify hook config",
    "本次执行待核验": "Execution pending verification",
    "CC-Switch 历史样本": "CC-Switch historical sample",
    "CC-Switch 近期本机样本": "CC-Switch recent local sample",
    "Cockpit 历史样本": "Cockpit historical sample",
    "即将重置": "Resetting soon",
    "偏紧": "Tight",
    "已耗尽": "Exhausted",
    "ChatGPT Pro · 官方订阅": "ChatGPT Pro · Official Subscription",
    "DSH 本机用量": "DSH local usage",
    "DeepSeek · 官方账号": "DeepSeek · Official Account",
    "DeepSeek API · 余额": "DeepSeek API · Balance",
    "Z-Code · 授权连接": "Z-Code · Authorized Connection",
    "当前配置": "Current profile",
    "每日额度": "Daily quota",
    "窗口额度": "Window quota",
    "Gemini Argon 每周": "Gemini Argon weekly",
    "充值": "Top-up",
    "赠送": "Bonus",
    "余额": "Balance",
    "安全拦截（非白名单或跨域重定向）": "Blocked by security guard (non-allowlisted or cross-origin redirect)",
    "请求超时": "Request timed out",
    "登录已过期，请重登": "Session expired — sign in again",
    "请求过于频繁": "Too many requests",
    "配额查询失败": "Quota query failed",
    "网络不可达": "Network unreachable",
    "配额查询异常": "Quota query error",
    "响应超过大小限制": "Response exceeded size limit",
    "暂无消费样本": "No usage samples yet",
    "响应格式异常": "Invalid response format",
    "未登记额度查询凭据": "No quota query credentials registered",
    "凭据待 Codex CLI 续期": "Credentials awaiting Codex CLI renewal",
    "暂无可验证的余额数据": "No verifiable balance data yet",
    "当前凭据无法读取 OpenCode Go 额度": "Current credentials cannot read OpenCode Go quota",
    "暂无额度样本": "No quota samples yet",
    "官方未开放查询": "No public official query API",
    "Kimi 凭据正在更新": "Updating Kimi credentials",
    "凭据待 Kimi CLI 续期": "Credentials awaiting Kimi CLI renewal",
    "尚未登录": "Not signed in",
    "暂无本机额度样本": "No local quota samples yet",
    "尚未连接授权": "Authorization not connected",
    "运行自检：待自检": "Self-check: Pending self-check",
    "未找到 CLI 程序": "CLI binary not found",
    "CLI SHA-256 校验未通过": "CLI SHA-256 check failed",
    "CLI 伴随文件 SHA-256 校验未通过": "CLI companion file SHA-256 check failed",
    "CLI 安装路径校验未通过": "CLI install path untrusted",
    "无法读取 CLI 以完成校验": "Cannot read CLI for verification",
    "CLI 校验暂不可用": "CLI verification unavailable",
    "CLI 官方签名校验未通过": "CLI official signature check failed",
    "官方签名校验未通过": "Official signature check failed",
    "CLI 缺少 Team up 所需参数": "CLI missing required Team Up flags",
    "缺少 Team up 所需参数": "Missing required Team Up flags",
    "CLI 伴随文件已变化，待确认信任": "CLI companion file changed — trust approval needed",
    "宿主沙箱预检未通过（已自动摘除）": "Host sandbox precheck failed (auto-removed)",
    "TeamUpSigner 状态待核验": "TeamUpSigner status pending verification",
    "未检测到 coordinator-client.json": "coordinator-client.json not detected",
    "本机 CLI 校验通过 · 无头+终验就绪": "Local CLI verified · Headless + final review ready",
    "终验配置在位 · 无头 CLI 探活未就绪": "Final-review config present · Headless CLI probe not ready",
    "桌面端已部署（人工协作交互）": "Desktop app deployed (interactive collaboration)",
    "未检测到 Kimi Work 桌面配置": "Kimi Work desktop config not detected",
    "本机 CLI 校验通过（按需无头待命）": "Local CLI verified (on-demand headless standby)",
    "隔离凭据待验证或需处理": "Isolated credentials pending verification or action",
    "状态未知": "Status unknown",
    "CLI · 待核验": "CLI · Pending check",
    "待确认信任": "Trust approval needed",
    "未通过核验": "Verification failed",
    "快照通道离线（服务待核验）": "Snapshot channel offline (services unverified)",
    "已写入隔离配置，等待完成连通性验证": "Isolated config saved; awaiting connectivity check",
    "检测到桌面已有配置，可一键单条导入到隔离目录": "Desktop config detected — import into isolated directory in one click",
    "尚未接入，点击配置完成本地连通校验": "Not connected yet — click Configure to run local connectivity check",
    "密钥仅在本地原生窗口使用，不经工作台传输": "Keys stay in the local native window and never pass through the workbench",
    "正在打开…": "Opening…",
    "CLI 版本过旧": "Outdated CLI version",
    "当前未接入协调器": "Not wired to coordinator",
    "未接线": "Not wired",
    "未启用": "Disabled",
    "受保护登记": "Protected registration",
    "规则汇总": "Rule-based summary",
    "未接入生产": "Not wired to production",
    "重载中…": "Reloading…",
  };

  var ZH_EN_PHRASES = {
    "正用于：{roles}": "Used for: {roles}",
    "正用于: {roles}": "Used for: {roles}",
    "v{version} · 零模型调用": "v{version} · Zero Model Calls",
    "任务 {taskId} 验收合入完成": "Task {taskId} accepted & merged",
    "已加载近 {hours} 小时真实使用数据（本地 SQLite）": "Loaded real usage data for the last {hours} hours (local SQLite)",
    "已从基线 {baseline} 起汇总（本地 SQLite）": "Aggregated from baseline {baseline} (local SQLite)",
    "已交回 {delivered}/{total} · 进行中 {active} · 受阻 {blocked}": "Delivered {delivered}/{total} · Active {active} · Blocked {blocked}",
    "已交回 {delivered}/{total} · 进行中 {active}": "Delivered {delivered}/{total} · Active {active}",
    "已交回 {delivered}/{total} · 受阻 {blocked}": "Delivered {delivered}/{total} · Blocked {blocked}",
    "已交回 {delivered}/{total}": "Delivered {delivered}/{total}",
    "当前共有 {count} 张代码卡已交回改动（涉及 {agents} 个成员）": "{count} code cards have returned changes ({agents} members involved)",
    "涉及成员：{roles}": "Involved members: {roles}",
    "有 {count} 项待拍板决定需确认": "{count} decisions need your confirmation",
    "其余 {count} 个备用账号 · 最高可用 {pct}%": "{count} backup accounts · Best available {pct}%",
    "其余 {count} 个备用账号": "{count} backup accounts",
    "{count} 个备用账号": "{count} backup accounts",
    "{pct}% · {days} 天 {hours} 小时后重置": "{pct}% · resets in {days}d {hours}h",
    "{pct}% · {hours} 小时 {minutes} 分钟后重置": "{pct}% · resets in {hours}h {minutes}m",
    "{pct}% · {hours} 小时后重置": "{pct}% · resets in {hours}h",
    "{pct}% · {minutes} 分钟后重置": "{pct}% · resets in {minutes}m",
    "设为 {role} 当前账号": "Set as current account for {role}",
    "查看 {role} 模型与推理等级": "View {role} model and reasoning effort",
    "选择 {role} 配置": "Choose {role} configuration",
    "{role} 供应商配置": "{role} provider configuration",
    "待确认：{provider}": "Pending confirmation: {provider}",
    "待确认窗批准：{provider}": "Pending confirmation dialog approval: {provider}",
    "当前共有 {count} 份成员改动可对比": "{count} member change sets to compare",
    "当前任务为「{type}」，不涉及代码 Diff": "This task is \"{type}\" and has no code diff",
    "缓存 {value}": "Cache {value}",
    "覆盖 {covered}/{total} + 汇总 {summary} · 漏报 {unreported}": "Coverage {covered}/{total} + Summary {summary} · Unreported {unreported}",
    "覆盖 {covered}/{total} · 漏报 {unreported}": "Coverage {covered}/{total} · Unreported {unreported}",
    "覆盖 {covered}/{total} + 汇总 {summary}": "Coverage {covered}/{total} + Summary {summary}",
    "覆盖 {covered}/{total}": "Coverage {covered}/{total}",
    "冲突 {count} 处 · 漏报 {unreported} 笔": "{count} conflicts · {unreported} unreported",
    "冲突 {count} 处 · 漏报 {unreported}": "{count} conflicts · {unreported} unreported",
    "冲突 {count} 处": "{count} conflicts",
    "漏报 {count} 笔": "{count} unreported",
    "运行正常（v{version}） · 回滚快照就绪": "Running normally (v{version}) · Rollback snapshot ready",
    "运行正常（v{version}）": "Running normally (v{version})",
    "外部故障 {external} · 内部故障 {internal} · 慢操作 {slow}": "External errors {external} · Internal errors {internal} · Slow ops {slow}",
    "指纹 {fingerprint} · 内部 · {count} 次": "Fingerprint {fingerprint} · Internal · {count} times",
    "指纹 {fingerprint} · 外部 · {count} 次": "Fingerprint {fingerprint} · External · {count} times",
    "已同步 {synced}/{total} · 漂移 {drift} · 缺失 {missing}": "Synced {synced}/{total} · Drifted {drift} · Missing {missing}",
    "服务地址：{address}": "Service address: {address}",
    "运行自检：待自检": "Self-check: Pending self-check",
    "运行自检：正常": "Self-check: Normal",
    "运行自检：已实测正常": "Self-check: Verified OK",
    "运行自检：服务异常": "Self-check: Service issue",
    "运行自检：{overall}": "Self-check: {overall}",
    "已接入能力：{count} 项": "Capabilities: {count}",
    "进行中任务：{count} 个": "Active tasks: {count}",
    "部署标识：{id}": "Deployment ID: {id}",
    "应用凭证：{credentials} · 安全白名单：{whitelist}": "Credentials: {credentials} · Allowlist: {whitelist}",
    "{count} 个账号": "{count} accounts",
    "{count} 个文件": "{count} files",
    "{count} 分钟": "{count} min",
    "{count} 小时": "{count} hr",
    "{count} 池": "{count} pools",
    "{count} 次请求": "{count} requests",
    "已提交 {role} 账号切换，待系统确认窗批准": "Submitted account switch for {role}; awaiting system confirmation dialog approval",
    "已选 {count} 位优先助手，其余按任务复杂度自动安排。": "{count} preferred assistants selected; the rest are arranged automatically by task complexity.",
    "已记住 {count} 位优先助手，新任务将自动推进": "Remembered {count} preferred assistants; new tasks will proceed automatically",
    "已选 {count} 位偏好，当前成员尚未就绪，可先去「成员与额度」检查连接。": "{count} preferences selected; current members are not ready yet — check connections in Members & Quota.",
    "第 {count} 轮": "Round {count}",
    "共 {count} 项": "{count} items total",
    "共 {count} 条": "{count} records total",
    "{count} 条记录": "{count} records",
    "项目（{count}）": "Projects ({count})",
    "{count} 分钟 ({seconds}s)": "{count} min ({seconds}s)",
    "待拍板 ({count})": "To decide ({count})",
    "待确认 ({count})": "Pending ({count})",
    "已选 {count} 位成员": "{count} members selected",
    "排队中 · {reason}": "Queued · {reason}",
    "已送达 {recipient}": "Delivered {recipient}",
    "未送达 {recipient} · {reason}": "Undelivered {recipient} · {reason}",
    "PIN 已锁定，请 {seconds} 秒后重试。": "PIN is locked; please retry in {seconds}s.",
    "配对失败（{status}），请重试。": "Pairing failed ({status}); please retry.",
    "已知缓存读 {read} / 输入 {input} · 未知 {unknown} 次": "Known cache read {read} / input {input} · {unknown} unknown",
    "缺报按未知不计零 · 未知 {unknown} 次": "Missing telemetry stays unknown (never 0) · {unknown} unknown",
    "整单 {tasks} · 分支 {branches}": "Tasks {tasks} · Branches {branches}",
    "{converted} / {total} 会话": "{converted} / {total} sessions",
    "共 {total} 次 · 拦截 {failed} 次": "{total} total · {failed} blocked",
    "超时 {count} 次": "{count} timeouts",
    "模型缓存口径：{text}（未知调用绝不计入分母，亦不折算为 0）": "Model cache metric: {text} (unknown calls are excluded from denominator and never counted as 0)",
    "编排转发字节：{bytes} B（仅传输字节，非 Token 亦非计费费用）": "Orchestration forwarded bytes: {bytes} B (transport bytes only, not tokens or billing)",
    "另有 {count} 条「会话汇总，调用覆盖未知」记录，不拆分为虚假逐次调用。": "{count} additional session-summary records with unknown call coverage (not split into synthetic calls).",
    "另有 {count} 笔已执行派发缺少用量回执（整笔漏报），在补齐前不报单件合格交付成本。": "{count} executed dispatches are missing usage receipts (unreported); unit cost is withheld until reconciled.",
    "已知费用小计：{detail}（覆盖 {covered} 次，缺报 {missing} 次）": "Known cost subtotal: {detail} ({covered} covered, {missing} unreported)",
    "已知费用小计：暂无（缺报 {missing} 次，不外推估算）": "Known cost subtotal: N/A ({missing} unreported, no extrapolation)",
    "单件合格交付成本：{currency} {amount}（{count} 件合格交付）": "Cost per qualified delivery: {currency} {amount} ({count} qualified deliveries)",
    "最近调用明细（展示前 {shown} / 共 {total} 条 · 可核对单次分子/分母）": "Recent call details (showing first {shown} of {total} · verifiable numerator/denominator)",
    "最近调用明细（共 {total} 条 · 可核对单次分子/分母）": "Recent call details ({total} total · verifiable numerator/denominator)",
    "调用 {calls}（覆 {covered}/未知 {unknown}）· 分子/分母 {read}/{input} · 命中 {hit} · 转发 {bytes} B": "Calls {calls} ({covered} cov / {unknown} unk) · {read}/{input} · Hit {hit} · Fwd {bytes} B",
    "覆 {covered}/未知 {unknown} · 读/入 {read}/{input} · 命中 {hit} · 转发 {bytes} B": "{covered} cov / {unknown} unk · Read/In {read}/{input} · Hit {hit} · Fwd {bytes} B",
    "cc-switch 实时 · 今日 {today} · 累计 {total}": "cc-switch live · Today {today} · Total {total}",
    "今日 {today}": "Today {today}",
    "累计 {total}": "Total {total}",
    "可观测输入命中 {pct}% · 覆盖 {covered}/{total} · 漏报派发 {unreported} 笔 · 汇总口径冲突 {conflicts} 处": "Observable input hit {pct}% · Coverage {covered}/{total} · {unreported} unreported dispatches · {conflicts} summary conflicts",
    "可观测输入命中 {pct}% · 覆盖 {covered}/{total} · 漏报派发 {unreported} 笔": "Observable input hit {pct}% · Coverage {covered}/{total} · {unreported} unreported dispatches",
    "可观测输入命中 {pct}% · 覆盖 {covered}/{total} · 汇总口径冲突 {conflicts} 处": "Observable input hit {pct}% · Coverage {covered}/{total} · {conflicts} summary conflicts",
    "可观测输入命中 {pct}% · 覆盖 {covered}/{total}": "Observable input hit {pct}% · Coverage {covered}/{total}",
    "可观测输入命中 {pct}%": "Observable input hit {pct}%",
    "未知 · 覆盖 0/{total} · 漏报派发 {unreported} 笔": "Unknown · Coverage 0/{total} · {unreported} unreported dispatches",
    "未知 · 覆盖 0/{total}": "Unknown · Coverage 0/{total}",
    "漏报派发 {count} 笔": "{count} unreported dispatches",
    "汇总口径冲突 {count} 处": "{count} summary conflicts",
    "未知 {count} 次": "{count} unknown",
    "未知 {count}": "Unknown {count}",
    "暂无样本 / {val}": "No samples yet / {val}",
    "{val} / 暂无样本": "{val} / No samples yet",
    "{count} ({pct}%) · {raw} 单": "{count} ({pct}%) · {raw} runs",
    "{count} ({pct}%) · {raw} 次派发": "{count} ({pct}%) · {raw} dispatches",
    "{count} ({pct}%) · {raw} 张绿卡": "{count} ({pct}%) · {raw} passed cards",
    "拦截 {failed} / {total} 次（通过率 {pct}%）": "Blocked {failed} / {total} ({pct}% pass rate)",
    "额度/限流受限 {count} 次（{roles}）": "Quota/rate limited {count} times ({roles})",
    "认证/凭据失效 {count} 次（{roles}）": "Auth/credential failures {count} times ({roles})",
    "安全门禁/预算拦截 {count} 次（{detail}）": "Guard/budget blocked {count} times ({detail})",
    "超时/静默 {total} 次（执行超时 {exec} · 静默假死 {stall} · 主控 {lead}）": "Timeouts/stalls {total} (exec {exec} · stall {stall} · lead {lead})",
    "重启中断 {count} 次（已从各端故障率中剔除）": "Restart interruptions {count} (excluded from host failure rates)",
    "异常退出 {count} 次": "{count} abnormal exits",
    "兜底验收通过 {count} 次": "Salvage verification passed {count} times",
    "失败卡 {failedCards} · 失败整单 {failedRuns}（另取消卡 {cancelCards} · 取消整单 {cancelRuns}）": "Failed cards {failedCards} · Failed runs {failedRuns} (also cancelled: {cancelCards} cards · {cancelRuns} runs)",
    "失败卡 {failedCards} · 失败整单 {failedRuns}": "Failed cards {failedCards} · Failed runs {failedRuns}",
    "取消卡 {cancelCards} · 取消整单 {cancelRuns}": "Cancelled cards {cancelCards} · Cancelled runs {cancelRuns}",
    "可派发会话 {converted}/{total}（{pct}%）": "Actionable sessions {converted}/{total} ({pct}%)",
    "前缀稳定率 {pct}%（{checks} 次检查）": "Prefix stability {pct}% ({checks} checks)",
    "{role} 端失败/阻断率偏高": "High failure/block rate on {role}",
    "{bad}/{total}（主因：{reason}）": "{bad}/{total} (Top reason: {reason})",
    "检查 {role} 宿主登录、配额与写域授权，恢复前将新卡片分流到健康端。": "Check {role} login, quota, and write-scope permissions; route new cards to healthy agents until recovered.",
    "总 {total} · 阻断 {blocked} · 超时 {timeout} · 复用 {reused}": "Total {total} · Blocked {blocked} · Timeouts {timeout} · Reused {reused}",
    "总 {count}": "Total {count}",
    "阻断 {count}": "Blocked {count}",
    "超时 {count}": "Timeouts {count}",
    "静默 {count}": "Stalls {count}",
    "复用 {count}": "Reused {count}",
    "额度受限 {count}": "Quota limited {count}",
    "主因 {reason}": "Top reason {reason}",
    "{pct}% · 即将重置": "{pct}% · Resetting soon",
    "{pct}% · 正常": "{pct}% · Normal",
    "{pct}% · 偏紧": "{pct}% · Tight",
    "{pct}% · 已耗尽": "{pct}% · Exhausted",
    "{pct}% · 充足": "{pct}% · Ample",
    "{days} 天 {hours} 小时后重置": "resets in {days}d {hours}h",
    "{hours} 小时 {minutes} 分钟后重置": "resets in {hours}h {minutes}m",
    "{hours} 小时后重置": "resets in {hours}h",
    "{minutes} 分钟后重置": "resets in {minutes}m",
    "按当前模型匹配：{detail}": "Matched for current model: {detail}",
    "TeamUpSigner 服务状态为 {state}": "TeamUpSigner service state is {state}",
    "未检测到 {host} 部署配置": "{host} deployment config not detected",
    "{host} 配置在位 · 无头 CLI 探活未就绪": "{host} config present · Headless CLI probe not ready",
    "Z-Code 凭据已验证（{model}） · 无头 CLI 探活未就绪": "Z-Code credentials verified ({model}) · Headless CLI probe not ready",
    "Z-Code 凭据已验证 · 无头 CLI 探活未就绪": "Z-Code credentials verified · Headless CLI probe not ready",
    "本机 CLI 校验通过 · 隔离凭据已就绪（{model}）": "Local CLI verified · Isolated credentials ready ({model})",
    "本机 CLI 校验通过 · 隔离凭据已就绪": "Local CLI verified · Isolated credentials ready",
    "建议：{action}": "Recommended: {action}",
  };

  var ZH_EN_RULES = [
    ["^1 个额度池偏低$", "1 quota pool low"],
    ["^(\\d+) 个额度池偏低$", "$1 quota pools low"],
    ["^文件 (\\d+)$", "Files $1"],
    ["^本卡上报文件 (\\d+)$", "Card reported files ($1)"],
    ["^还有 (\\d+) 个文件$", "+$1 more files"],
    ["^上次同步 (.+)$", "Last synced $1"],
    ["^未找到匹配「(.+)」的项目或会话$", "No projects or sessions matching \"$1\""],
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
    ["^正在统筹\\s*(\\d+)\\s*张卡片：已绿灯交付\\s*(\\d+)\\s*张，执行中\\s*(\\d+)\\s*张，待领\\s*(\\d+)\\s*张，受阻\\s*(\\d+)\\s*张。?$", "Coordinating $1 cards: $2 passed, $3 active, $4 queued, $5 blocked."],
    ["^正在统筹\\s*(\\d+)\\s*张卡片：已绿灯交付\\s*(\\d+)\\s*张，执行中\\s*(\\d+)\\s*张，待领\\s*(\\d+)\\s*张。?$", "Coordinating $1 cards: $2 passed, $3 active, $4 queued."],
    ["^正在统筹\\s*(\\d+)\\s*张卡片：已绿灯交付\\s*(\\d+)\\s*张，执行中\\s*(\\d+)\\s*张，受阻\\s*(\\d+)\\s*张。?$", "Coordinating $1 cards: $2 passed, $3 active, $4 blocked."],
    ["^正在统筹\\s*(\\d+)\\s*张卡片：已绿灯交付\\s*(\\d+)\\s*张，执行中\\s*(\\d+)\\s*张。?$", "Coordinating $1 cards: $2 passed, $3 active."],
    ["^本轮\\s*(\\d+)\\s*张卡片已收尾（(\\d+)\\s*绿），待确认最终验收。$", "$1 cards completed ($2 passed); ready for final confirmation."],
    ["^完成「(.+)」$", "Completed \"$1\""],
    ["^正在推进「(.+)」$", "Working on \"$1\""],
    ["^正在验收「(.+)」$", "Verifying \"$1\""],
    ["^正在推进这项开发改动$", "Working on this code change"],
    ["^改动\\s*(\\d+)\\s*个文件\\s*\\(\\+(\\d+)\\s*/\\s*-(\\d+)\\)$", "Changed $1 file(s) (+$2 / -$3)"],
    ["^改动\\s*(\\d+)\\s*个文件$", "Changed $1 file(s)"],
    ["^验证通过\\s*\\((\\d+)\\s*项\\)$", "Verified ($1 checks passed)"],
    ["^验证通过$", "Verified"],
    ["^封存核验通过$", "Verification passed"],
    ["^已完成改动并通过封存核验$", "Changes completed and passed verification"],
    ["^已完成改动，待你核对结果$", "Changes completed — ready for your review"],
    ["^桌面\\s*·\\s*已交付\\s*·\\s*(.+)$", "Desktop · Delivered · $1"],
    ["^桌面\\s*·\\s*执行中\\s*·\\s*(.+)$", "Desktop · Running · $1"],
    ["^桌面\\s*·\\s*(.+)$", "Desktop · $1"],
    ["^(.+?)\\s*·\\s*桌面$", "$1 · Desktop"],
    ["^(.+)\\s*·\\s*已交付\\s*·\\s*(.+)$", "$1 · Delivered · $2"],
    ["^(.+)\\s*·\\s*执行中\\s*·\\s*(.+)$", "$1 · Running · $2"],
    ["^已交付\\s*·\\s*待验收\\s*\\((\\d+)\\)$", "Delivered · To Verify ($1)"],
    ["^已交付\\s*·\\s*待验收$", "Delivered · To Verify"],
    ["^已交付\\s*·\\s*(.+)$", "Delivered · $1"],
    ["^执行中\\s*·\\s*(.+)$", "Running · $1"],
    ["^方式未记录\\s*·\\s*进展\\s*·\\s*(.+)$", "Mode unrecorded · Update · $1"],
    ["^方式未记录\\s*·\\s*(.+)$", "Mode unrecorded · $1"],
    ["^已拆解为\\s*(\\d+)\\s*张动态任务卡（主控[:：]\\s*(.+)）$", "Split into $1 dynamic task cards (Lead: $2)"],
    ["^思考过程$", "Reasoning"],
    ["^拆分目标[:：]\\s*拆分为核心改动、测试检查与结果汇总$", "Split goal: core changes, verification checks, and summary"],
    ["^推进顺序[:：]\\s*执行成员先并行落地改动并自查，完成后由主控汇总提交给你确认$", "Execution order: agents implement and self-check in parallel, then the lead summarizes for your confirmation"],
    ["^你$", "You"],
    ["^(.+?)\\s*·\\s*(\\d+)\\s*项并行$", "$1 · $2 parallel"],
    ["^待领取$", "Unclaimed"],
    ["^待领\\s*·\\s*(.+)$", "Open · $1"],
    ["^各成员已交回改动，待你核对后确认放行。?$", "All members have delivered their changes. Please review and approve."],
    ["^所有分卡均已完成，请核对后确认放行。?$", "All cards are complete. Please review and approve."],
    ["^等待你确认后?继续$", "Waiting for your confirmation to continue"],
    ["^点这里去确认$", "Click here to confirm"],
    ["^「(.+)」已完成阶段工作，请核对下方各成员产出后直接在本机工作台验收并合入代码[:：]?$", "\"$1\" has completed this stage. Review each member's output below to accept and merge locally:"],
    ["^「(.+)」已完成阶段工作，请核对下方各成员产出后再确认放行[:：]?$", "\"$1\" has completed this stage. Review each member's output below before approving:"],
    ["^/\\s*(\\d+)\\s*绿灯$", "/ $1 passed"],
    ["^总卡$", "Total"],
    ["^(\\d+)\\s*卡$", "$1 cards"],
    ["^(\\d+)\\s*张$", "$1 cards"],
    ["^(\\d+)\\s*绿$", "$1 passed"],
    ["^(\\d+)\\s*红$", "$1 failed"],
    ["^(\\d+)\\s*跑$", "$1 active"],
    ["^子任务卡\\s*·\\s*领取端$", "Cards · Assignee"],
    ["^现在$", "Now"],
    ["^进行中\\s*·\\s*含自动返工与兜底$", "In Progress · Incl. auto-rework & fallback"],
    ["^已通过\\s*·\\s*绿灯就绪$", "Passed · Ready"],
    ["^可领[:：]\\s*(.+)$", "Eligible: $1"],
    ["^排队等待空闲端领取$", "Queued for next idle agent"],
    ["^已认领$", "Claimed"],
    ["^返工$", "Rework"],
    ["^兜底$", "Fallback"],
    ["^暂无提醒$", "No notifications yet"],
    ["^(\\d{2}:\\d{2}(?::\\d{2})?)\\s*·\\s*待验收\\s*·\\s*(.+)$", "$1 · To Verify · $2"],
    ["^(\\d{2}:\\d{2}(?::\\d{2})?)\\s*·\\s*进行中\\s*·\\s*(.+)$", "$1 · In Progress · $2"],
    ["^(\\d{2}:\\d{2}(?::\\d{2})?)\\s*·\\s*已验收\\s*·\\s*(.+)$", "$1 · Accepted · $2"],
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
    ["^已接线 · 待核验只读端 · 只读$", "Wired · Read-only agent pending check · Read-only"],
    ["^已接线 · 待固定 pin（规则回退）$", "Wired · Pin pending (rule fallback)"],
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
    ["^覆盖 (\\d+)/(\\d+) \\+ 汇总 (\\d+)$", "Coverage $1/$2 + Summary $3"],
    ["^缓存 (.+) 覆盖 (\\d+)/(\\d+)$", "Cache $1 · $2/$3"],
    ["^v([0-9.]+) · 零模型调用$", "v$1 · Zero Model Calls"],
    ["^任务 (TASK-[A-Za-z0-9-]+) 验收合入完成$", "Task $1 accepted & merged"],
    ["^([0-9.]+)% · (\\d+) 天 (\\d+) 小时后重置$", "$1% · resets in $2d $3h"],
    ["^([0-9.]+)% · (\\d+) 小时 (\\d+) 分钟后重置$", "$1% · resets in $2h $3m"],
    ["^其余 (\\d+) 个备用账号 · 最高可用 (\\d+)%$", "$1 backup accounts · Best available $2%"],
    ["^当前共有 (\\d+) 张代码卡已交回改动（涉及 (\\d+) 个成员）$", "$1 code cards have returned changes ($2 members involved)"],
    ["^已加载近 (\\d+) 小时真实使用数据（本地 SQLite）$", "Loaded real usage data for the last $1 hours (local SQLite)"],
    ["^已从基线 (.+) 起汇总（本地 SQLite）$", "Aggregated from baseline $1 (local SQLite)"],
    ["^(\\d+) 分钟 \\((\\d+)s\\)$", "$1 min ($2s)"],
    ["^待拍板 \\((\\d+)\\)$", "To decide ($1)"],
    ["^待确认 \\((\\d+)\\)$", "Pending ($1)"],
    ["^PIN 已锁定，请 (\\d+) 秒后重试。$", "PIN is locked; please retry in $1s."],
    ["^配对失败（(\\d+)），请重试。$", "Pairing failed ($1); please retry."],
    ["^(\\d+) 池$", "$1 pools"],
    ["^(\\d+) 次请求$", "$1 requests"],
    ["^覆盖未知 · 冲突 (\\d+) · 漏报 (\\d+)$", "Coverage unknown · $1 conflicts · $2 unreported"],
    ["^覆盖未知 · 冲突 (\\d+)$", "Coverage unknown · $1 conflicts"],
    ["^覆盖未知 · 漏报 (\\d+)$", "Coverage unknown · $1 unreported"],
    ["^覆盖 (\\d+)/(\\d+) \\+ 汇总 (\\d+) · 冲突 (\\d+) · 漏报 (\\d+)$", "Coverage $1/$2 + Summary $3 · $4 conflicts · $5 unreported"],
    ["^覆盖 (\\d+)/(\\d+) · 冲突 (\\d+) · 漏报 (\\d+)$", "Coverage $1/$2 · $3 conflicts · $4 unreported"],
    ["^覆盖 (\\d+)/(\\d+) · 冲突 (\\d+)$", "Coverage $1/$2 · $3 conflicts"],
    ["^读 ([^/]+) / 入 ([^·]+) · 转发 ([^ ]+) B(.*)$", "Read $1 / In $2 · Fwd $3 B$4"],
    ["^未知（(.+)） · 转发 ([^ ]+) B(.*)$", "Unknown ($1) · Fwd $2 B$3"],
    ["^可观测输入命中 (\\d+)% · 覆盖 (\\d+)/(\\d+) · 漏报派发 (\\d+) 笔 · 汇总口径冲突 (\\d+) 处$", "Observable input hit $1% · Coverage $2/$3 · $4 unreported dispatches · $5 summary conflicts"],
    ["^可观测输入命中 (\\d+)% · 覆盖 (\\d+)/(\\d+) · 漏报派发 (\\d+) 笔$", "Observable input hit $1% · Coverage $2/$3 · $4 unreported dispatches"],
    ["^可观测输入命中 (\\d+)% · 覆盖 (\\d+)/(\\d+) · 汇总口径冲突 (\\d+) 处$", "Observable input hit $1% · Coverage $2/$3 · $4 summary conflicts"],
    ["^可观测输入命中 (\\d+)% · 覆盖 (\\d+)/(\\d+)$", "Observable input hit $1% · Coverage $2/$3"],
    ["^([0-9.]+)% · 即将重置$", "$1% · Resetting soon"],
    ["^([0-9.]+)% · (\\d+) 小时后重置$", "$1% · resets in $2h"],
    ["^([0-9.]+)% · (\\d+) 分钟后重置$", "$1% · resets in $2m"],
    ["^(.+?) \\(([a-z][a-z0-9_]+)\\)$", "$1 ($2)"],
    ["^(.+?)（([a-z][a-z0-9_]+)）$", "$1 ($2)"],
    ["^(Gemini 5 小时|Gemini 每周|Claude/GPT 5 小时|Claude/GPT 每周|Gemini Argon 每周|5 小时额度|每日额度|每周额度|每月额度|窗口额度) ([0-9.]+)%$", "$1 $2%"],
    ["^单次执行超时（达到 (.+) 上限，建议拆卡或调大超时）$", "Single run timed out (hit $1 limit; split card or raise timeout)"],
  ];
  var COMPILED_RULES = ZH_EN_RULES.map(function (pair) {
    return [new RegExp(pair[0]), pair[1]];
  });

  var LOCALE_CODES = ["zh-CN", "en", "ja", "ko", "es", "de"];
  var LOCALE_SCRIPTS = {
    "zh-CN": "/locales/zh-CN.js",
    en: "/locales/en.js",
    ja: "/locales/ja.js",
    ko: "/locales/ko.js",
    es: "/locales/es.js",
    de: "/locales/de.js"
  };
  var LOCALE_META = {
    "zh-CN": {
      code: "zh-CN", nativeName: "简体中文", htmlLang: "zh-CN", numberLocale: "zh-CN", direction: "ltr",
      thousands: ",", decimal: ".",
      justNow: "刚刚", minutesAgo: "{n} 分钟前", hoursAgo: "{n} 小时前", daysAgo: "{n} 天前",
      minutesLater: "{n} 分钟后", hoursLater: "{n} 小时后", daysLater: "{n} 天后"
    },
    en: {
      code: "en", nativeName: "English", htmlLang: "en", numberLocale: "en-US", direction: "ltr",
      thousands: ",", decimal: ".",
      justNow: "Just now", minutesAgo: "{n} minutes ago", hoursAgo: "{n} hours ago", daysAgo: "{n} days ago",
      minutesLater: "in {n} minutes", hoursLater: "in {n} hours", daysLater: "in {n} days"
    },
    ja: {
      code: "ja", nativeName: "日本語", htmlLang: "ja", numberLocale: "ja-JP", direction: "ltr",
      thousands: ",", decimal: ".",
      justNow: "たった今", minutesAgo: "{n} 分前", hoursAgo: "{n} 時間前", daysAgo: "{n} 日前",
      minutesLater: "{n} 分後", hoursLater: "{n} 時間後", daysLater: "{n} 日後"
    },
    ko: {
      code: "ko", nativeName: "한국어", htmlLang: "ko", numberLocale: "ko-KR", direction: "ltr",
      thousands: ",", decimal: ".",
      justNow: "방금 전", minutesAgo: "{n}분 전", hoursAgo: "{n}시간 전", daysAgo: "{n}일 전",
      minutesLater: "{n}분 후", hoursLater: "{n}시간 후", daysLater: "{n}일 후"
    },
    es: {
      code: "es", nativeName: "Español", htmlLang: "es", numberLocale: "es-ES", direction: "ltr",
      thousands: ".", decimal: ",",
      justNow: "Justo ahora", minutesAgo: "hace {n} minutos", hoursAgo: "hace {n} horas", daysAgo: "hace {n} días",
      minutesLater: "dentro de {n} minutos", hoursLater: "dentro de {n} horas", daysLater: "dentro de {n} días"
    },
    de: {
      code: "de", nativeName: "Deutsch", htmlLang: "de", numberLocale: "de-DE", direction: "ltr",
      thousands: ".", decimal: ",",
      justNow: "Gerade eben", minutesAgo: "vor {n} Minuten", hoursAgo: "vor {n} Stunden", daysAgo: "vor {n} Tagen",
      minutesLater: "in {n} Minuten", hoursLater: "in {n} Stunden", daysLater: "in {n} Tagen"
    }
  };

  function normalizeLocale(input) {
    if (typeof input !== "string") return "";
    var raw = input.trim().toLowerCase().replace(/_/g, "-");
    if (!raw) return "";
    if (raw === "zh" || raw.indexOf("zh-") === 0) return "zh-CN";
    if (raw === "en" || raw.indexOf("en-") === 0) return "en";
    if (raw === "ja" || raw.indexOf("ja-") === 0) return "ja";
    if (raw === "ko" || raw.indexOf("ko-") === 0) return "ko";
    if (raw === "es" || raw.indexOf("es-") === 0) return "es";
    if (raw === "de" || raw.indexOf("de-") === 0) return "de";
    return "";
  }

  function hasCJK(s) {
    return /[\u4e00-\u9fff]/.test(s);
  }

  function escapeRegExp(s) {
    return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function compilePhraseEntry(sourceZh, template) {
    var parts = String(sourceZh).split(/\{([A-Za-z0-9_]+)\}/g);
    var names = [];
    var pattern = "^";
    for (var i = 0; i < parts.length; i += 1) {
      if (i % 2 === 0) {
        pattern += escapeRegExp(parts[i]);
      } else {
        names.push(parts[i]);
        pattern += "(.+?)";
      }
    }
    pattern += "$";
    return {
      source: sourceZh,
      regex: new RegExp(pattern),
      names: names,
      template: String(template)
    };
  }

  function compileRuleEntry(pair) {
    var source = String(pair[0]);
    var replacement = String(pair[1]);
    return {
      source: source,
      regex: new RegExp(source),
      replacement: replacement
    };
  }

  function makeRecord(code, payload) {
    var payloadObj = payload && typeof payload === "object" ? payload : {};
    var baseMeta = LOCALE_META[code] || LOCALE_META.en;
    var extraMeta = payloadObj.meta && typeof payloadObj.meta === "object" ? payloadObj.meta : {};
    var mergedMeta = {};
    var key;
    for (key in baseMeta) {
      if (Object.prototype.hasOwnProperty.call(baseMeta, key)) mergedMeta[key] = baseMeta[key];
    }
    for (key in extraMeta) {
      if (Object.prototype.hasOwnProperty.call(extraMeta, key)) mergedMeta[key] = extraMeta[key];
    }
    var keys = payloadObj.keys && typeof payloadObj.keys === "object" ? payloadObj.keys : {};
    var phrases = payloadObj.phrases && typeof payloadObj.phrases === "object" ? payloadObj.phrases : {};
    var phraseList = [];
    var phraseKey;
    for (phraseKey in phrases) {
      if (Object.prototype.hasOwnProperty.call(phrases, phraseKey)) {
        phraseList.push(compilePhraseEntry(phraseKey, phrases[phraseKey]));
      }
    }
    var ruleList = [];
    var rawRules = Array.isArray(payloadObj.rules) ? payloadObj.rules : [];
    for (var i = 0; i < rawRules.length; i += 1) {
      if (Array.isArray(rawRules[i]) && rawRules[i].length >= 2) {
        ruleList.push(compileRuleEntry(rawRules[i]));
      }
    }
    return {
      meta: mergedMeta,
      keys: keys,
      phrases: phrases,
      rules: rawRules,
      phraseList: phraseList,
      ruleList: ruleList
    };
  }

  var locales = {
    "zh-CN": makeRecord("zh-CN", { meta: LOCALE_META["zh-CN"], keys: {}, phrases: {}, rules: [] }),
    en: makeRecord("en", { meta: LOCALE_META.en, keys: ZH_TO_EN, phrases: ZH_EN_PHRASES, rules: ZH_EN_RULES })
  };
  var loadingLocaleScripts = {};
  var SENTINEL_ORIG = { "新任务": true, "默认项目": true };
  var SENTINEL_TEXTS = {
    "新任务": true, "默认项目": true,
    "New Task": true, "Default Project": true,
    "新しいタスク": true, "デフォルトプロジェクト": true,
    "새 작업": true, "기본 프로젝트": true,
    "Nueva tarea": true, "Proyecto predeterminado": true,
    "Neue Aufgabe": true, "Standardprojekt": true
  };

  function translateCapturedValue(val, sourceCore, localeCode, depth) {
    if (depth >= 5 || !val || val === sourceCore || val.length >= sourceCore.length || !hasCJK(val)) return val;
    return translateCoreFor(val, localeCode, depth + 1);
  }

  function applyPhraseTemplate(template, names, match, localeCode, depth, sourceCore) {
    var map = {};
    for (var i = 0; i < names.length; i += 1) {
      map[names[i]] = translateCapturedValue(match[i + 1], sourceCore, localeCode, depth);
    }
    return String(template).replace(/\{([A-Za-z0-9_]+)\}/g, function (whole, name) {
      return Object.prototype.hasOwnProperty.call(map, name) ? map[name] : whole;
    });
  }

  function applyRuleReplacement(core, regex, replacement, localeCode, depth) {
    return core.replace(regex, function () {
      var args = arguments;
      var matchCount = args.length - 3;
      return String(replacement).replace(/\$([$&]|\d\d?)/g, function (tok, ref) {
        if (ref === "$") return "$";
        if (ref === "&") return args[0];
        var idx = parseInt(ref, 10);
        if (!idx || idx > matchCount) return tok;
        var val = args[idx] == null ? "" : String(args[idx]);
        return translateCapturedValue(val, core, localeCode, depth);
      });
    });
  }

  function matchRecord(rec, core, localeCode, depth) {
    if (!rec) return null;
    if (Object.prototype.hasOwnProperty.call(rec.keys, core)) return rec.keys[core];
    var i;
    var phraseList = rec.phraseList || [];
    for (i = 0; i < phraseList.length; i += 1) {
      var pm = phraseList[i].regex.exec(core);
      if (pm) return applyPhraseTemplate(phraseList[i].template, phraseList[i].names, pm, localeCode, depth, core);
    }
    var ruleList = rec.ruleList || [];
    for (i = 0; i < ruleList.length; i += 1) {
      if (ruleList[i].regex.test(core)) {
        return applyRuleReplacement(core, ruleList[i].regex, ruleList[i].replacement, localeCode, depth);
      }
    }
    return null;
  }

  function lookupEnglish(core, depth) {
    var d = depth || 0;
    if (Object.prototype.hasOwnProperty.call(ZH_TO_EN, core)) return ZH_TO_EN[core];
    for (var i = 0; i < COMPILED_RULES.length; i += 1) {
      var pair = COMPILED_RULES[i];
      if (pair[0].test(core)) return applyRuleReplacement(core, pair[0], pair[1], "en", d);
    }
    if (/^成员分工[:：]/.test(core)) {
      return core
        .replace(/^成员分工[:：]\s*/, "Assignments: ")
        .replace(/（桌面）/g, " (Desktop)")
        .replace(/（CLI）/g, " (CLI)")
        .replace(/负责动态任务池待命/g, " on dynamic pool standby")
        .replace(/负责执行中「/g, " running \"")
        .replace(/负责已交付「/g, " delivered \"")
        .replace(/负责已完成「/g, " completed \"")
        .replace(/负责待开始「/g, " queued \"")
        .replace(/负责「/g, " assigned \"")
        .replace(/」/g, "\"")
        .replace(/；\s*/g, "; ");
    }
    return null;
  }

  function translateBySegments(core, sep, localeCode, depth, allowFallbackEn) {
    if (depth >= 5 || core.indexOf(sep) === -1) return null;
    var parts = core.split(sep);
    if (parts.length < 2) return null;
    var changed = false;
    var out = [];
    for (var i = 0; i < parts.length; i += 1) {
      var part = parts[i];
      if (!hasCJK(part)) {
        out.push(part);
        continue;
      }
      var sub = allowFallbackEn
        ? translateCoreFor(part, localeCode, depth + 1)
        : translateOwnLocale(part, localeCode, depth + 1);
      if (sub === null || sub === undefined || sub === part) return null;
      changed = true;
      out.push(sub);
    }
    return changed ? out.join(sep) : null;
  }

  function translateOwnLocale(core, localeCode, depth) {
    var rec = locales[localeCode];
    if (!rec) return null;
    var hit = matchRecord(rec, core, localeCode, depth);
    if (hit !== null && hit !== undefined) return hit;
    if (depth < 5) {
      var dotHit = translateBySegments(core, " · ", localeCode, depth, false);
      if (dotHit !== null) return dotHit;
      var slashHit = translateBySegments(core, " / ", localeCode, depth, false);
      if (slashHit !== null) return slashHit;
    }
    return null;
  }

  function translateCoreFor(core, localeCode, depth) {
    if (localeCode === "zh-CN" || !core) return core;
    var d = depth || 0;
    var ownHit = translateOwnLocale(core, localeCode, d);
    if (ownHit !== null && ownHit !== undefined) return ownHit;
    if (localeCode !== "en" && locales.en) {
      var enHit = matchRecord(locales.en, core, "en", d);
      if (enHit !== null && enHit !== undefined) return enHit;
    }
    if (d < 5) {
      var fallbackDot = translateBySegments(core, " · ", localeCode, d, true);
      if (fallbackDot !== null) return fallbackDot;
      var fallbackSlash = translateBySegments(core, " / ", localeCode, d, true);
      if (fallbackSlash !== null) return fallbackSlash;
    }
    var eng = lookupEnglish(core, d);
    if (eng !== null && eng !== undefined) return eng;
    return core;
  }

  function translateText(value, localeCode) {
    if (typeof value !== "string" || !value) return value;
    var loc = localeCode ? (normalizeLocale(localeCode) || currentLocale) : currentLocale;
    if (loc === "zh-CN") return value;
    if (Object.prototype.hasOwnProperty.call(ZH_TO_EN, value)) {
      if (loc === "en") return ZH_TO_EN[value];
      var exactPack = locales[loc] && Object.prototype.hasOwnProperty.call(locales[loc].keys, value)
        ? locales[loc].keys[value] : null;
      if (exactPack !== null) return exactPack;
      return translateCoreFor(value, loc);
    }
    var m = /^(\s*)([\s\S]*?)(\s*)$/.exec(value);
    var lead = m ? m[1] : "";
    var trail = m ? m[3] : "";
    var core = m ? m[2] : value;
    if (!core || !hasCJK(core)) return value;
    var translated = translateCoreFor(core, loc);
    return lead + translated + trail;
  }

  function interpolate(template, params) {
    var out = String(template);
    if (params === null || params === undefined) return out;
    if (Array.isArray(params)) {
      for (var i = 0; i < params.length; i += 1) {
        out = out.split("{" + i + "}").join(String(params[i]));
      }
      var pos = 0;
      out = out.replace(/%[sd]/g, function () {
        var next = pos < params.length ? String(params[pos]) : "";
        pos += 1;
        return next;
      });
      return out;
    }
    if (typeof params === "object") {
      return out.replace(/\{\{?([A-Za-z0-9_]+)\}?\}/g, function (whole, name) {
        if (Object.prototype.hasOwnProperty.call(params, name)) return String(params[name]);
        return whole;
      });
    }
    return out.split("{0}").join(String(params));
  }

  function t(key, params) {
    if (typeof key !== "string" || !key) return key;
    var loc = currentLocale;
    if (loc === "zh-CN") return interpolate(key, params);
    var rec = locales[loc];
    if (rec && Object.prototype.hasOwnProperty.call(rec.phrases, key)) {
      return interpolate(rec.phrases[key], params);
    }
    if (rec && Object.prototype.hasOwnProperty.call(rec.keys, key)) {
      return interpolate(rec.keys[key], params);
    }
    var translated = translateCoreFor(key, loc);
    return interpolate(translated, params);
  }

  function getActiveMeta() {
    var rec = locales[currentLocale];
    if (rec && rec.meta) return rec.meta;
    return LOCALE_META[currentLocale] || LOCALE_META.en;
  }

  function formatNumber(value, options) {
    var num = Number(value);
    if (!Number.isFinite(num)) return String(value);
    var meta = getActiveMeta();
    var tag = meta.numberLocale || currentLocale;
    if (typeof Intl !== "undefined" && Intl && typeof Intl.NumberFormat === "function") {
      try {
        return new Intl.NumberFormat(tag, options || undefined).format(num);
      } catch (err) {}
    }
    var digits = options && typeof options.minimumFractionDigits === "number" ? options.minimumFractionDigits : 0;
    var maxDigits = options && typeof options.maximumFractionDigits === "number" ? options.maximumFractionDigits : Math.max(digits, 3);
    var fixed = num.toFixed(digits);
    var parts = fixed.split(".");
    var sign = parts[0].charAt(0) === "-" ? "-" : "";
    var whole = sign ? parts[0].slice(1) : parts[0];
    var grouped = whole.replace(/\B(?=(\d{3})+(?!\d))/g, meta.thousands || ",");
    if (parts.length > 1) {
      var frac = parts[1];
      if (maxDigits < frac.length) frac = frac.slice(0, Math.max(0, maxDigits));
      if (frac) grouped += (meta.decimal || ".") + frac;
    }
    return sign + grouped;
  }

  function formatRelativeTime(value, unit) {
    var meta = getActiveMeta();
    var now = Date.now();
    var diffSec;
    if (typeof value === "object" && value && typeof value.getTime === "function") {
      diffSec = (value.getTime() - now) / 1000;
    } else if (typeof value === "string" && value) {
      var parsed = Date.parse(value);
      diffSec = Number.isNaN(parsed) ? 0 : (parsed - now) / 1000;
    } else {
      var num = Number(value);
      if (!Number.isFinite(num)) return String(value);
      var u = String(unit || "second").toLowerCase();
      if (u === "ms" || u === "millisecond" || u === "milliseconds") diffSec = num / 1000;
      else if (u === "min" || u === "minute" || u === "minutes") diffSec = num * 60;
      else if (u === "h" || u === "hour" || u === "hours") diffSec = num * 3600;
      else if (u === "d" || u === "day" || u === "days") diffSec = num * 86400;
      else if (num > 1e11) diffSec = (num - now) / 1000;
      else diffSec = num;
    }
    var abs = Math.abs(diffSec);
    var future = diffSec > 0;
    if (abs < 60) return meta.justNow || "Just now";
    var mins = Math.round(abs / 60);
    if (mins < 60) return interpolate(future ? meta.minutesLater : meta.minutesAgo, { n: mins });
    var hours = Math.round(mins / 60);
    if (hours < 24) return interpolate(future ? meta.hoursLater : meta.hoursAgo, { n: hours });
    var days = Math.round(hours / 24);
    return interpolate(future ? meta.daysLater : meta.daysAgo, { n: days });
  }

  function getSupportedLocales() {
    return LOCALE_CODES.slice();
  }

  var started = false;
  var currentLocale = "zh-CN";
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
    "kanban-card-title",
    "needs-you-item-title",
    "needs-you-proj-tag",
    "diff-file-index-path",
    "u1-card-file-chip"
  ];
  var SKIP_IDS = { "chat-task-title": true };
  var ATTRS = ["placeholder", "title", "aria-label"];
  var textCache = (typeof WeakMap === "function") ? new WeakMap() : null;
  var attrCache = (typeof WeakMap === "function") ? new WeakMap() : null;
  var origDocTitle = null;
  var appliedDocTitle = null;
  var observer = null;
  var observerActive = false;
  var pendingNodes = new Set();
  var pendingAttrNodes = new Set();
  var flushScheduled = false;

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
      var q = "";
      try { q = decodeURIComponent(m[1].replace(/\+/g, " ")); } catch (err) { q = m[1]; }
      var fromQuery = normalizeLocale(q);
      if (fromQuery) return fromQuery;
    }
    var saved = normalizeLocale(readStorage(STORAGE_KEY) || "");
    if (saved) return saved;
    if (typeof navigator !== "undefined") {
      var navList = Array.isArray(navigator.languages) && navigator.languages.length
        ? navigator.languages
        : [navigator.language || navigator.userLanguage || ""];
      for (var i = 0; i < navList.length; i += 1) {
        var cand = String(navList[i] || "");
        var fromNav = normalizeLocale(cand);
        if (fromNav && /^(zh|ja|ko|es|de|en)/i.test(cand)) return fromNav;
      }
    }
    return "zh-CN";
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

  var SYSTEM_CHAT_PATTERNS = [
    /^正在推进「.+」$/,
    /^正在验收「.+」$/,
    /^完成「.+」$/,
    /^正在推进这项开发改动$/,
    /^各成员已交回改动，待你核对后确认放行。?$/,
    /^所有分卡均已完成，请核对后确认放行。?$/,
    /^\d{2}:\d{2}(?::\d{2})?\s*·\s*(?:待验收|进行中|已验收)\s*·\s*.+$/
  ];

  function matchesSystemChatTemplate(txt) {
    if (!txt) return false;
    for (var i = 0; i < SYSTEM_CHAT_PATTERNS.length; i += 1) {
      if (SYSTEM_CHAT_PATTERNS[i].test(txt)) return true;
    }
    return false;
  }

  function hasClassName(el, cls) {
    if (!el) return false;
    if (el.classList && typeof el.classList.contains === "function") {
      return el.classList.contains(cls);
    }
    return typeof el.className === "string" && (" " + el.className + " ").indexOf(" " + cls + " ") !== -1;
  }

  function isSystemChatText(el) {
    if (!el || !hasClassName(el, "chat-text")) return false;
    var children = el.childNodes;
    if (textCache && children && children.length) {
      for (var i = 0; i < children.length; i += 1) {
        var child = children[i];
        if (child && child.nodeType === 3) {
          var rec = textCache.get(child);
          if (rec && matchesSystemChatTemplate(String(rec.orig || "").trim())) return true;
        }
      }
    }
    var txt = typeof el.textContent === "string" ? el.textContent.trim() : "";
    return matchesSystemChatTemplate(txt);
  }

  function isBuiltInSentinelText(el) {
    if (!el) return false;
    var children = el.childNodes;
    if (textCache && children && children.length) {
      for (var i = 0; i < children.length; i += 1) {
        var child = children[i];
        if (child && child.nodeType === 3) {
          var rec = textCache.get(child);
          if (rec && SENTINEL_ORIG[String(rec.orig || "").trim()]) return true;
        }
      }
    }
    var txt = typeof el.textContent === "string" ? el.textContent.trim() : "";
    return Boolean(txt && SENTINEL_TEXTS[txt]);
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
    if (typeof el.hasAttribute === "function") {
      if (el.hasAttribute("data-i18n-system")) return false;
    } else if (getAttr(el, "data-i18n-system") !== null) {
      return false;
    }
    if (isBuiltInSentinelText(el) || isSystemChatText(el)) return false;
    var id = el.id || getAttr(el, "id") || "";
    if (id && SKIP_IDS[id]) return true;
    if (el.classList && typeof el.classList.contains === "function") {
      for (var i = 0; i < SKIP_CLASSES.length; i += 1) {
        if (el.classList.contains(SKIP_CLASSES[i])) return true;
      }
    } else {
      var cls = typeof el.className === "string" ? (" " + el.className + " ") : "";
      for (var j = 0; j < SKIP_CLASSES.length; j += 1) {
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
    if (currentLocale === "zh-CN") {
      if (cur !== rec.orig) node.nodeValue = rec.orig;
      rec.applied = rec.orig;
      return;
    }
    var next = translateText(rec.orig);
    if (next !== cur) node.nodeValue = next;
    rec.applied = next;
  }

  function syncElementAttrs(el) {
    if (currentLocale === "zh-CN") {
      var storeZh = attrCache ? attrCache.get(el) : null;
      for (var j = 0; j < ATTRS.length; j += 1) {
        var a = ATTRS[j];
        var cn = "data-i18n-orig-" + a;
        var saved = getAttr(el, cn);
        if (saved !== null) {
          var curVal = getAttr(el, a);
          var lastApplied = storeZh ? storeZh[a] : undefined;
          if (lastApplied === undefined || curVal === lastApplied || curVal === saved) {
            setAttr(el, a, saved);
          }
          removeAttr(el, cn);
        }
      }
      if (attrCache) attrCache.delete(el);
      return;
    }
    var store = attrCache ? attrCache.get(el) : null;
    if (!store) {
      store = {};
      if (attrCache) attrCache.set(el, store);
    }
    for (var i = 0; i < ATTRS.length; i += 1) {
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
    if (currentLocale === "zh-CN") {
      if (cur !== origDocTitle) document.title = origDocTitle;
      appliedDocTitle = origDocTitle;
      return;
    }
    var next = translateText(origDocTitle);
    if (next !== cur) document.title = next;
    appliedDocTitle = next;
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
    for (var i = 0; i < list.length; i += 1) walk(list[i]);
  }

  function syncLocaleChrome() {
    var meta = getActiveMeta();
    if (document.documentElement) {
      document.documentElement.lang = meta.htmlLang || currentLocale;
    }
    if (document.body) {
      if (document.body.dataset) document.body.dataset.locale = currentLocale;
      else setAttr(document.body, "data-locale", currentLocale);
    }
    if (typeof document.querySelectorAll === "function") {
      var btns = document.querySelectorAll("#v5-locale-seg [data-set-locale]");
      for (var i = 0; i < btns.length; i += 1) {
        var btn = btns[i];
        var wanted = normalizeLocale(getAttr(btn, "data-set-locale"));
        var active = wanted === currentLocale;
        if (btn.classList && typeof btn.classList.toggle === "function") {
          btn.classList.toggle("is-active", active);
        }
        setAttr(btn, "aria-pressed", active ? "true" : "false");
      }
    }
    var select = null;
    if (typeof document.getElementById === "function") {
      select = document.getElementById("v5-locale-select");
    }
    if (select) {
      var opts = select.options || (typeof select.querySelectorAll === "function" ? select.querySelectorAll("option") : []);
      var matched = false;
      for (var j = 0; j < opts.length; j += 1) {
        var opt = opts[j];
        if (opt && opt.value === currentLocale) {
          matched = true;
          break;
        }
      }
      if (matched && select.value !== currentLocale) {
        select.value = currentLocale;
      }
    }
  }

  function startObserver() {
    if (!observer || observerActive || currentLocale === "zh-CN" || !document.body) return;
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
      var target = root || (typeof document !== "undefined" ? document : null);
      if (!target) return;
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
      if (currentLocale !== "zh-CN") startObserver();
    }
  }

  function canSyncAttrsOnly(el) {
    return Boolean(el && el.nodeType === 1 && (el.tagName || el.nodeName || "").toUpperCase() === "TEXTAREA");
  }

  function flushPending() {
    flushScheduled = false;
    var nodeBatch = pendingNodes;
    var attrBatch = pendingAttrNodes;
    pendingNodes = new Set();
    pendingAttrNodes = new Set();
    if (currentLocale === "zh-CN" || (!nodeBatch.size && !attrBatch.size)) return;
    stopObserver();
    try {
      nodeBatch.forEach(function (n) {
        if (!n || hasSkippedAncestor(n)) return;
        if (n.nodeType === 1 && (!isSkippedElement(n) || canSyncAttrsOnly(n))) walk(n);
        else if (n.nodeType === 3) syncTextNode(n);
      });
      attrBatch.forEach(function (el) {
        if (!el || el.nodeType !== 1 || (isSkippedElement(el) && !canSyncAttrsOnly(el)) || hasSkippedAncestor(el)) return;
        syncElementAttrs(el);
      });
    } finally {
      if (currentLocale !== "zh-CN") startObserver();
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
    if (currentLocale === "zh-CN") return;
    for (var i = 0; i < mutations.length; i += 1) {
      var m = mutations[i];
      if (m.type === "attributes") {
        if (m.target && m.target.nodeType === 1 && (!isSkippedElement(m.target) || canSyncAttrsOnly(m.target)) && !hasSkippedAncestor(m.target)) {
          scheduleAttrFlush(m.target);
        }
      } else if (m.type === "characterData") {
        if (m.target && !hasSkippedAncestor(m.target)) scheduleFlush(m.target);
      } else if (m.type === "childList" && m.addedNodes) {
        if (m.target && (isSkippedElement(m.target) || hasSkippedAncestor(m.target))) continue;
        for (var j = 0; j < m.addedNodes.length; j += 1) {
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
        if (normalizeLocale(getAttr(cur, "data-set-locale"))) return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  }

  function onDocumentClick(e) {
    var btn = findLocaleButton(e.target);
    if (btn) setLocale(getAttr(btn, "data-set-locale"));
  }

  function onLocaleSelectChange(e) {
    var target = e && e.target ? e.target : null;
    if (target && typeof target.value === "string") setLocale(target.value);
  }

  function loadLocaleScript(code) {
    if (loadingLocaleScripts[code]) return;
    if (typeof document === "undefined" || !document || typeof document.createElement !== "function") return;
    loadingLocaleScripts[code] = true;
    var script = document.createElement("script");
    script.src = LOCALE_SCRIPTS[code] || ("/locales/" + code + ".js");
    script.async = true;
    var hadRecordBefore = Boolean(locales[code]);
    var onDone = function () {
      if (!hadRecordBefore && !locales[code] && started && currentLocale === code && typeof document !== "undefined" && document.body) {
        applyDom(document);
      }
    };
    if (typeof script.addEventListener === "function") {
      script.addEventListener("load", onDone, { once: true });
      script.addEventListener("error", function () { loadingLocaleScripts[code] = false; }, { once: true });
    }
    var mount = document.head || document.documentElement || document.body;
    if (mount && typeof mount.appendChild === "function") mount.appendChild(script);
  }

  function ensureLocale(code) {
    if (code === "zh-CN" || code === "en") return;
    if (!locales[code]) loadLocaleScript(code);
  }

  function registerLocale(code, payload) {
    var norm = normalizeLocale(code);
    if (!norm || !payload || typeof payload !== "object") return false;
    var existing = locales[norm];
    if (existing && (Object.keys(existing.keys || {}).length > 0 || Object.keys(existing.phrases || {}).length > 0 || (existing.rules || []).length > 0)) {
      var mergedKeys = {};
      var k;
      for (k in existing.keys) {
        if (Object.prototype.hasOwnProperty.call(existing.keys, k)) mergedKeys[k] = existing.keys[k];
      }
      if (payload.keys && typeof payload.keys === "object") {
        for (k in payload.keys) {
          if (Object.prototype.hasOwnProperty.call(payload.keys, k)) mergedKeys[k] = payload.keys[k];
        }
      }
      var mergedPhrases = {};
      for (k in existing.phrases) {
        if (Object.prototype.hasOwnProperty.call(existing.phrases, k)) mergedPhrases[k] = existing.phrases[k];
      }
      if (payload.phrases && typeof payload.phrases === "object") {
        for (k in payload.phrases) {
          if (Object.prototype.hasOwnProperty.call(payload.phrases, k)) mergedPhrases[k] = payload.phrases[k];
        }
      }
      var mergedRules = [];
      var seenRule = {};
      var addRule = function (pair) {
        if (!Array.isArray(pair) || pair.length < 2) return;
        var pat = String(pair[0]);
        if (seenRule[pat]) return;
        seenRule[pat] = true;
        mergedRules.push(pair);
      };
      if (Array.isArray(payload.rules)) payload.rules.forEach(addRule);
      if (Array.isArray(existing.rules)) existing.rules.forEach(addRule);
      locales[norm] = makeRecord(norm, {
        meta: payload.meta || existing.meta,
        keys: mergedKeys,
        phrases: mergedPhrases,
        rules: mergedRules
      });
    } else {
      locales[norm] = makeRecord(norm, payload);
    }
    if (started && norm === currentLocale && typeof document !== "undefined" && document.body) {
      applyDom(document);
      dispatchLocaleChanged(currentLocale);
    }
    return true;
  }

  function dispatchLocaleChanged(locale) {
    if (typeof window.dispatchEvent !== "function") return;
    if (typeof Event === "function") {
      try {
        window.dispatchEvent(new Event("resize"));
      } catch (err) {}
    }
    if (typeof CustomEvent === "function") {
      try {
        window.dispatchEvent(new CustomEvent("teamup:locale-changed", { detail: { locale: locale } }));
      } catch (err) {}
    } else if (typeof Event === "function") {
      try {
        var ev = new Event("teamup:locale-changed");
        ev.detail = { locale: locale };
        window.dispatchEvent(ev);
      } catch (err) {}
    }
  }

  function getLocale() {
    return currentLocale;
  }

  function setLocale(next) {
    var norm = normalizeLocale(next);
    if (!norm) norm = "zh-CN";
    currentLocale = norm;
    writeStorage(STORAGE_KEY, currentLocale);
    if (typeof document !== "undefined") applyDom(document);
    ensureLocale(currentLocale);
    dispatchLocaleChanged(currentLocale);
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
    var select = typeof document.getElementById === "function" ? document.getElementById("v5-locale-select") : null;
    if (select && typeof select.addEventListener === "function" && !select.__teamupI18nBound) {
      try {
        Object.defineProperty(select, "__teamupI18nBound", { value: true, configurable: true });
      } catch (err) {
        select.__teamupI18nBound = true;
      }
      select.addEventListener("change", onLocaleSelectChange, false);
    }
    ensureLocale(currentLocale);
  }

  window.TeamUpI18n = {
    getLocale: getLocale,
    setLocale: setLocale,
    getSupportedLocales: getSupportedLocales,
    registerLocale: registerLocale,
    t: t,
    formatNumber: formatNumber,
    formatRelativeTime: formatRelativeTime,
    translateText: translateText,
    applyDom: applyDom,
    ZH_TO_EN: ZH_TO_EN
  };

  if (typeof document !== "undefined" && document.readyState === "loading" && typeof document.addEventListener === "function") {
    document.addEventListener("DOMContentLoaded", start, { once: true });
  } else {
    start();
  }
})();
