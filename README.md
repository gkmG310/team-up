# 统一 MCP Windows 测试候选

## Team Up 本机命令行

工作台启动后，在当前 Windows 桌面用户的 PowerShell 中调用固定入口。
所有命令返回一段 UTF-8 JSON。可通过 `--help` 查看语法。

```powershell
$teamup = Join-Path $env:LOCALAPPDATA 'TeamUp\teamup.cmd'
& $teamup status
& $teamup projects list
& $teamup models list --role opencode
& $teamup task list --project proj-default
& $teamup dispatch --project proj-default --prompt-file .\request.md --dry-run
```

使用 `dispatch --spec-file` 时，JSON 需要提供 `title`、`goal`、`scope` 和
`participants`。每个成员指定 `role`、独占 `paths` 和 `summary`。可选传入
`modelOverrides`、`effortOverrides` 和 `executionModes`。有多行内容时使用 UTF-8 文件。

正式提交时可指定 `--idempotency-key`。结果待确认时使用同一键和同一输入读回，
避免重复起跑请求。起跑仍需在桌面审批窗确认。项目、CLI 会话和本地备注会同步到工作台。
`task say --task <ID> --message <文本>` 用于给会话添加工作台备注。
`diff --task <TASK-ID> --role <角色> --text` 在 JSON 的 `text` 字段返回脱敏统一 Diff。

一个协调器、一个 SQLite 账本、五项 MCP 工具。Codex 派工和终验，外部端从绑定会话领单、交回和收取消息。看板只读。宿主接入、实际唤醒、审批、真实写权和停写读回仍需单端授权与核验。

本包验收 Codex、DSH、Kimi Code、Kimi Work、OpenCode、Z-Code 和 Antigravity 的合成协作，并保留四端和六端回归。真实端点须固定原生会话 ID，DSH 启动桥随包禁用。原生送达读回和 MCP 领单使用同一次尝试，队列中或投递待核期间保持封闭。接入配置见 [DSH 薄宿主插件](hosts/dsh/plugin/README.md)。

## Windows 验收

1. 先用外置 `.sha256.txt` 核对 ZIP，再解包到独立空目录。
2. 保留包内 `docs/CANDIDATE.sha256`、`BUNDLE-MANIFEST.json`、`dist` 和 `design`。
3. 使用已登记 Python 3.12.10、Microsoft Edge，以及 DSH 0.2.2-rc.5 的安装包组件。验收 Python 依赖 Playwright 与 websocket-client。子进程使用隔离临时目录和合成账本。

```powershell
$TestWork = Join-Path $env:TEMP ("unified-mcp-" + [guid]::NewGuid().ToString("N"))
powershell -NoProfile -File .\Run-Acceptance.ps1 -Work $TestWork
python -B scripts/run_unified_acceptance.py --verify-evidence --work $TestWork
```

第一条入口核对冻结字节和 112 项固定设计，再执行 12 个步骤和 1 次终检。成功时在 Work 中生成 `EVIDENCE.sha256`。独立复核命令会重新校验终检的 stdout、stderr 与退出文件。七端账本证据位于 `seven/evidence/`，七卡实时更新与断连恢复计时位于 `window-timing/evidence/`。正常退出为 0，任何未闭条件由证据中的对应步骤定位。

实时只读看板从环境变量 `TRISESSION_BOARD_TOKEN` 取得回环 API 令牌。首次演示与启动方式见 [window/README.md](window/README.md)。

本候选基于上一版合成验收包 `2418AA2211D76D7BA7B77A1CE134D5F289B42B961A47881FB1D69B73611500AA`。随包二层 ZIP 是同一候选源码的发布门禁输入。外层 Windows ZIP 是交付入口。
