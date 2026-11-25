# 宿主支持矩阵（六端）

版本依据：本机 DSH Desktop `0.2.2-rc.5`；OpenCode、ZCode 未安装/未接入真实实例，只核对官方文档与公开协议，不把文档当成本机实证。Kimi Code / Kimi Work 使用本轮前序证据。

| 宿主 | 版本/依据 | 配置作用域 | 指定会话身份来源 | 旧会话加载 | 自动开工 | 统一 5 工具 | 真实写权 |
|---|---|---|---|---|---|---|---|
| Codex | 本试点 Codex；R10 协调器 | 协调器/本机脚本 | Codex 最终验收身份 `actor=codex` | 本进程 | 不适用（Codex 派工） | 5/5 | 仅 Codex 派工/验收 |
| DSH | 0.2.2-rc.5（安装包） | 插件配置 + 本机 stdio；端点文件 | `ToolExecution.agent.id`（宿主 Agent.id: SessionId） | live agent 已隔离验证；持久化恢复未接真实入口 | 有 `followup()`/`turn/start` 源码路径，但无授权协调器→宿主入口，**BLOCKED** | 5/5 | 合成 PASS；真实 BLOCKED |
| Kimi Code | 前序 Kimi Code 报告（Desktop 1.4.2） | KAP/宿主配置 | KAP 候选/事件协议；可信调用者身份待证 | 未取得同版本隔离开工事件 | **BLOCKED** | 5/5 合成端点 | 合成 PASS；真实 FAIL/BLOCKED |
| Kimi Work | 前序 Kimi Work 报告 | 宿主个人插件/共享端点 | 共享静态端点，不能证明目标会话 | 共享端点合成反例 | **BLOCKED** | 5/5 合成端点 | 合成端点 PASS；独占写权 BLOCKED |
| OpenCode | 官方 MCP 文档（当前）；本机未安装 | 用户/项目 `mcp.servers`；stdio local | `ai.opencode/sessionID` 文档仅作关联信息；不能当可信身份 | 未验证 | 未验证；程序化发起轮次未证 | 5/5 合成端点 | 合成仅端点注册；真实关闭 |
| ZCode | 官方文档（当前下载页 3.19.1）；本机未安装 | 用户 `~/.zcode/cli/config.json` 或工作区 `.zcode/config.json`；stdio | 工作区级 scope 不能证明单个旧会话；会话协议/ app-server 配置仅为线索 | 未验证 | 未验证；原 Desktop 旧会话加载未证 | 5/5 合成端点 | 合成仅端点注册；真实关闭 |

## 共同结论

- 协调器只把**已登记端点**视为接入者；端点/绑定只是进入共享门禁的入口，不是可信宿主身份。
- 合成端点 PASS 不表示真实宿主身份或真实写权；真实 OpenCode/ZCode 唤醒和写权保持 **BLOCKED**。
- 六端配置均只使用同一份 `mcp/tools.json` 和同一协调器；没有新增专用任务协议或服务端工具逻辑。
- 真实安装、真实 profile、真实会话读取、真实唤醒/投递/取消/审批：**0**。

## 依据

- OpenCode MCP：https://opencode.ai/docs/mcp-servers/
- OpenCode API：https://opencode.ai/docs/api
- ZCode MCP：https://zcode.z.ai/cn/docs/mcp-services
- ZCode protocol：https://github.com/zai-org/ZCode/blob/main/docs/zcode-protocol.md
- ZCode app-server MCP：https://github.com/zai-org/ZCode/blob/main/apps/zcode-cli/docs/design/v2/mcp.md
- DSH 前序：`acceptance/四端旧会话接入核查-20261123/evidence-dsh/CHECK-REPORT.md`
- Kimi Code：`acceptance/四端旧会话接入核查-20261123/evidence-kimi-code/...`
- Kimi Work：`acceptance/四端旧会话接入核查-20261123/evidence-kimi-work/...`
