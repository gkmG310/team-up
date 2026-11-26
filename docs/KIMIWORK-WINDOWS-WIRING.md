# Kimi Work 路线 1 · Windows 单端接线检查

## 本轮已接入的入口

- Kimi Work 3.2.29.38 钩子命名与 stdin 适配，覆盖 PreToolUse、PostToolUse、PostToolUseFailure。
- 插件 0.3.2 的 MCP 入口通过 Windows cmd.exe 启动固定的试点 Python，Daimon 官方隔离登记显示 tasks 服务及三类钩子。共享 stdio MCP 提供两项暂存工具与回执固定拒绝入口。固定拒绝不访问管道。写工具只能返回限定字段的暂存响应。
- 钩子客户端通过 Windows 现有管道 API 验证专用协调器 TokenUser SID 后才发送。本轮没有安装插件或启动真实服务。
- 使用 0 ms 回执读回与单次 3 秒管道预算。协调器现用同步串行管道，避免等待回执阻塞 Post 和 High IL 审批。钩子可用稍后短查询重试，业务请求不得自动重发。

## 手动工作树隔离验收

- 手动预留从固定基线创建工作树，当前尝试进入 manual_awaiting_claim，宿主唤醒与原生投递为 0。
- T1 原子记一条领取、消费审批并置 claim_activating/unknown。T2 独立复核当前绑定、分支、取消与物理身份后落 claimed/writing。T2 不重复使用旧审批快照，也不再消费凭证。
- 激活中崩溃默认收权保锁。先核冻结目录身份，核验失败不触碰替换目录。恢复发现写句柄、ACL 或 Git 固定分支未核实时，保持 needs_verification/unknown。
- 重连只读核实已打开的目录权限和同一领取。隔离夹具使用真实 Git 与账本，ACL 授写与崩溃由测试替身注入。原生 NTFS 的双令牌写入与继承仍待实测。当前恢复通过显式调用验证，尚未接真实协调器启动。

## 原审批与回执断连恢复

- 隔离联调持久关联已确认的原审批卡与意图 ID。协调器执行后的回执从已消费凭证与原业务回执读出。签名发布只写意图库，业务账本和证明库只读。通用共享读取不会输出已关联签名；服务侧重新确认绑定代次及连接凭证后返回。
- 签发前审批进程丢失时返回待核，原业务写入为 0；已提交业务后的断连允许从同一记录补签，重复领单及凭证消费为 0。恢复过程中签名失败保留原业务记录并拒绝假回执。测试使用 DSH 协调器夹具与临时 Windows CNG 签名。
- Windows 已登记签名器只打开指定服务账号的命名密钥并核对固定公钥和不可导出策略。缺键、错账号或登记不符拒绝。Windows 当前用户的独立临时命名密钥已正向验证，重开和验签 2/2，改内容拒绝 1/1，夹具密钥已删除。没有登记试点服务账号持久钥，也没有给原会话启用。服务启动回调内不得打开密钥，待服务初始化完成后由受保护工作进程加载。

## 真实 Windows 夹具进度

- 服务账号签名夹具独立复核发证者为已登记的非管理员令牌。临时不可导出 P-256 命名密钥重复打开及验签，试验后删除临时密钥。没有读取旧密钥或生产凭据。
- 双令牌 ACL 夹具在全新 Git 目录核对授写前拒绝、Medium 新建文件与子目录、High 独立核验继承、存活写句柄拦截、固定 commit 与收权后拒绝。
- Windows UAC 重发后，高权限进程成功启动。首轮夹具把 Git 标准错误流中的普通提示误报为失败。修正后复跑创建了隔离 Git 工作树并取得 Medium 对旧测试目录的初次写入，但启动时的交换目录等待逻辑超时。复跑前等待逻辑已修正并验证，随后重发的 UAC 返回操作取消。该次记录中两项真实夹具均未完整通过。真实 Kimi Work 服务端端点未启用，原会话业务测试未开始。

## Windows NTFS 双令牌通过 · 2026-11-26

- High 与独立 Medium 进程均退出 0。Medium 为未提权、管理员组 DENY_ONLY 的实际桌面令牌。
- 授写前新建拒绝 1/1（Windows 5）。活跃时新建文件、子目录和嵌套文件 3/3。旧尝试、主仓和 Git 管理元数据的越界写入或删除 12/12 拒绝。
- High 逐树对照 Medium 新建的实际继承 ACL；仍存在写句柄时阻断交回。句柄关闭后 ACL 封存读回通过，固定提交 `065f52be01488124072321d27ae8df5295efcb52`。收权后创建与删除均拒绝 2/2。
- 夹具证据为 `C:/ProgramData/TeamUpKimiworkAcl-1a2182e5332/exchange/from-desktop/closed-probe.json`，SHA-256 `172353623DF93A01E92ADE10AA640E9484F4D3FD3F7BD4E0DD4347C1C5E8F30B`。授写前读回见同目录 `sealed-before-active.json`。只操作隔离 Git 仓；无 Kimi Work 原会话行为。

## 已登记服务账号签名 · Windows 隔离验收通过

- 服务账号用无配置进程启动和 Microsoft Software Key Storage Provider 的 Machine KSP 密钥。重开并验签 2/2，篡改拒绝 2/2，ECCPRIVATEBLOB 导出拒绝 2/2。签名器复核不可导出、密钥范围、固定公钥、受保护 DACL 和三个明确主体。
- 独立桌面 Medium IL 打开同一仍存在的密钥被拒绝 1/1。High IL 读回公钥取证后删钥。退出时密钥缺失，账号禁用，无加载 hive 或新配置登记。两处旧配置残留保留。
- 最终读回在 `C:/ProgramData/TeamUpMachineKey-5c43af8c916cc/result.json`，SHA-256 `6DCF711FA3B81AB4B638026B4A32DA6E1F2E143941CF722FA9D07ABE07F2EB17`。临时密钥已清理。真实端点安装需要单独登记的新密钥。

## 受保护协调器接线与单端放行

1. 显式配置私有部署的 `kimiwork_manual`。登记项为 `key_name`、`public_key_hex`、`connection_id` 和私有的 `connection_proof`。受保护 `mcp/kimiwork.json` 登记同一目标会话、客户端 SID、工作区及同卷证明库。现有同桌面 High IL 和 Medium IL 实际令牌校验继续生效。宿主会话字段由登记的桌面钩子提供，同 Windows 账号恶意进程超出试点信任模型。
2. 私有运行时只接受暂存、Pre、Post、失败和原会话读回。共享 stdio 的回执入口保持拒绝，High IL 批准在同一处理链内先持久关联才签发。凭证只在服务进程内流转，业务与消费原子提交，重复批准和读回只读原记录。登记型钩子在审批卡摘要和窗口显示「宿主完成未核实」。
3. 手动预留仅用于首次尝试。真实投递开关可保持关闭，受保护的 Kimi Work 内部入口仍保留每项授权。目录初始封存，领取通过后授写。交回固定 commit 并收回写权。协调器重启时，已领取尝试经过活跃绑定、冻结物理身份、固定基线与只读 ACL 核验后继续提供原目录。核验失败时保锁并尝试封存。已交回的历史回执可读。
4. 隔离接线夹具使用真实 Git、SQLite 和 CNG 签名，Windows 调用方身份与 NTFS 操作在该夹具注入。真实 Windows 双令牌和 Machine KSP 分别已有独立证据。原会话总体仍待实际安装，手动触发领单、原生写入、交回固定 commit 和签名回执读回。自动定向唤醒继续标记 BLOCKED。

### 「SampleAppworkspace / 测试对话」试点操作

1. 从已核验的原会话来源取得 `sessionId`、绝对 `workspace`、`account` 和 `hostVersion`，写入受控本地目标 JSON。脚本核对原会话 ID 的 SHA-256 和已验证客户端版本 `3.2.29.38`。交接材料保留摘要即可。
2. 在同一用户桌面打开一次 64 位管理员 Windows PowerShell。使用试点包的固定 SHA-256 运行 `Start-KimiWorkPilot.ps1`，传入 `-Tag`、`-Target`、`-Bundle`、`-ManifestSha256`。启动器先核对可见 Kimi Work 主窗口的进程映像、文件版本和 SHA-256，再核对桌面 ASAR 与 Daimon 内核 SHA-256。任一项漂移即中止试点启动。脚本启动专用协调器与 High IL 审批窗，并在 `pilot-ready.json` 给出任务 ID、工件内容、摘要和个人插件路径。
3. 使用 Daimon 官方个人插件登记入口。将 `pilot-ready.json` 的 `market` 原样传给 `--market`，核对安装 ID 为 `teamup-kw@<market>`，在「插件 → 个人」安装 `Team up 试点 0.3.2`。回到原测试对话，通过斜杠选择插件。 [Kimi 个人插件说明](https://www.kimi.com/help/plugins-and-skills/create)
4. 对 `pilot-ready.json` 给出的任务调用一次 `trisession_claim_task`，在 High IL 窗确认对应任务并批准。用 `trisession_get_intent_result` 读回这次意图，使用返回的工作树路径。
5. 在该工作树用原生文件工具创建 `pilot-proof.txt`，字节与 `payload` 完全一致，文件尾没有换行。调用一次 `trisession_submit_result`，填写任务、领取回执、工件绝对路径和 `sha256`，然后在 High IL 窗批准交回。用 `trisession_get_intent_result` 读回并本地保存完整签名信封。
6. 关闭审批窗结束试点。脚本核对 Git 固定提交、工件字节和 ACL 收权，并在私有 `diagnostics/close.json` 写入结果。用试点脚本的 `verify` 子命令传入公开目录、`close.json` 和从原会话保存的回执 JSON，复核签名、会话、任务、尝试和提交。

验收覆盖插件加载、原会话领单、原生写入、两次 High IL 批准、固定提交、收权与原会话回执。脚本准备阶段的隔离证据记录在共享台账。
