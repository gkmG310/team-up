# Google Antigravity App 接入

Antigravity 使用同一个协调器、账本和五工具清单。此目录的 MCP 配置仅用于合成数据。当前 DSH Windows 测试包已冻结，Antigravity 配置供下一批使用。

| 项目 | 核查结论 |
| --- | --- |
| MCP 接入 | 官方桌面 App 可配置 MCP。示例使用统一 MCP 的 stdio 与专用测试账本。 |
| 原会话身份 | 官方 `PreToolUse` 提供当前 `conversationId`。插件命令钩子报错会被宿主忽略，真实写入需要服务端逐调用验证宿主来源、原会话和一次性授权。当前真实接入 BLOCKED。 |
| 自动开工 | 官方 `/schedule` 在创建它的原会话唤醒。协调器外部事件定向开工以及 Windows 桌面旧会话读回仍待核实。 |
| 真实验收 | 指定一个已有桌面测试会话。对齐项目、会话和当前宿主实例，读取新轮次以及领单、交回回执。 |

验收时目标会话查、领、交 3/3。重复派工最多 1 原生轮次，重复领单和交回各复用原回执，新增尝试 0。缺身份、目标不符、钩子挂载缺失或异常时，协调器业务写入 0。保留原会话权限和审批。

- [Antigravity MCP](https://antigravity.google/docs/mcp)
- [Antigravity Hooks](https://antigravity.google/docs/hooks)
- [Antigravity 插件钩子与异常行为](https://antigravity.google/docs/build-plugins)
- [Antigravity 原会话调度](https://antigravity.google/docs/commands/schedule)
