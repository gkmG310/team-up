# DSH 薄宿主插件

本地合成验收使用 DSH Desktop `0.2.2-rc.5` 安装包中的 ToolsService、ToolExecutionPipeline 和官方 MCP 客户端。插件独占挂载统一清单的五项工具。

- 首次进入宿主 pre-execute 时记录本次挂载的执行对象，guard 校验指定 Agent.id、根调用和公开工具白名单。
- 保护调用必须持有宿主为该模型步骤预选的 `ResolvedToolSet`。真实执行位置会复核原工具注册仍有效。重挂后的新定义不能被旧调用使用。
- 撤销先关闭当前挂载准入，处置客户端后再撤 guard。已排队、已 prepare、等待 stdio、在下游执行钩子等待的旧调用都经过同版组件合成回归。

合成配置见 [plugin.config.example.json](../plugin.config.example.json)。`targetSessionId` 由宿主配置提供。当前候选未安装到真实 DSH profile。测试钩子只供隔离验证。

真实接入需要让桌面 guard 的 `targetSessionId`、启动桥的
`session_id` 和统一 MCP 接入注册的 `sessionId` 使用同一个经宿主核验的原会话 ID。
用以下命令登记。工件根使用本次测试专用目录。

```powershell
python scripts/mcp_endpoint_init.py --endpoint dsh --session-key dsh --host-type dsh --host dsh-desktop --account "<宿主账号>" --workspace "<工作区路径>" --session-id "<原会话 ID>" --config-dir "<验收配置目录>" --root "<测试工件目录>"
```

启动桥随包禁用。部署时在同一真实桌面宿主加载目标守卫和启动桥。桥配置填写
`host`、`session_id`、`host_version`、`account`、`workspace`、测试专用回环端口 `port`、
`token_file` 和 `state_file`。MCP stdio 启动参数使用 `--source real --mode native`。
真实协调器进程和启动桥所在宿主进程各自检查 `TRISESSION_ALLOW_REAL_DELIVERY`。
注册只固定目标。宿主 guard 仍须在实际调用时核对原生调用者。

协调器采用 `harness=dsh` 和 `transport=mcp-claim` 登记绑定。正式派工记录一次尝试并通知
旧会话。核对宿主送达后，目标会话领取该尝试并得到独立领取回执。交回仍走原 MCP 工具。
同一次尝试保留原 `DEL-` 投递 ID，领单重放使用已有 `CLM-` 回执。


## 人工确认试点

approvalPilot: true 使用 0.2.2-rc.5 官方 createMcpToolDefinition 工具工厂和同版本 MCP SDK。只在官方执行回调内通过已选工具与指定 Agent.id 校验后，才向同一 Team up stdio 子进程申请逐次审批。真实部署由 R9 协调器显式注册独立确认账号并保护数据目录。普通五工具模式继续用于原合成回归。

确认试点配置将 mcp.command 指向受控 Python，启动现有 trisession.mcp_server（--transport stdio --endpoint dsh --source real --mode native 及审核后的 config/state 参数），mcp.env 包含 TRISESSION_CONNECTION_ID 与 TRISESSION_CONNECTION_PROOF。后者是审批注册对应的随机凭证，留在宿主和该连接进程，禁止写进范例文件、记录或模型工具参数。凭证由授权部署阶段配置，文档样例的默认 approvalPilot 为关闭。

相关拒绝、ACL 和部署约束见 docs/SECURITY.md。tests/dsh_approval.mjs 通过安装包的真实 ToolsService、ToolExecutionPipeline 和官方 MCP SDK 验证适配，签发者与宿主读回是隔离夹具。完整运行须保留该步骤证据。实际原生审批 UI、旧会话和现场三权限隔离在另行授权的真实试点中验证。
