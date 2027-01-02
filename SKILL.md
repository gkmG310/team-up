# Team Up 派单与协作规范（SKILL）

- **对齐版本**：`v0.9.4`
- **单一真相源**：仓库根目录 `SKILL.md`（随版本发布；`teamup --skill` 直接输出本文原文）
- **适用角色**：外部主控 Agent（通过 `teamup` CLI 调度 Team Up 多端并发执行）
- **配套门禁**：`src/teamupd/cli_versions.py`（`CLI_MIN_VERSIONS` 最低兼容版本基线 / `CLI_UPGRADE_HINTS` 升级提示）

> 本文只描述当前版本 `v0.9.4` 的稳定派单与协作契约。项目、任务、额度、diff 与审批状态一律以 CLI 返回的 JSON 为准，禁止凭记忆猜测。

## 1. 一行拉取规范（`teamup --skill`）

```bash
teamup --skill
```

进入新会话、更换主控端或升级 Team Up 后，先执行一次 `teamup --skill` 拉取与当前版本绑定的最新派单/协作规范，不再手工维护口口相传的提示词。若拉取内容与本会话模板不一致，先确认守护进程版本（`teamup status` 中的 `deploymentId`）与本地 CLI 版本，再按本文第 7 节升级或换版。

## 2. 状态与额度预检（`teamup status` / `teamup quota`）

```bash
teamup status
teamup quota refresh
```

- `teamup status`：派单前确认 `deploymentId`、`servicesOk`、`approvalReady`、`approvalPolicy`、`controlRole`、各端 `cli` 健康与版本门禁、`activeTasks`、`runningRoles` 以及 `quotaSummary`。
- `teamup quota refresh`：需要最新配额数据时主动刷新配额池，再读取返回的 `quotaSummary`；普通只读查看直接使用 `teamup status` 的额度摘要即可。
- `servicesOk` 异常或 `approvalReady` 不为真时不要派单；`cli` 中缺失、禁用、熔断、版本过旧被拦截的端不要写入 `eligibleRoles` 的首选位置。
- 确认目标项目已注册（`teamup projects list`），后续派单固定使用返回的 `projectId`。

## 3. 多卡正交 `paths` 拆单规范

先写 `cards.json` 并用 `--dry-run` 预检，再正式提交：

```bash
teamup dispatch --project <PROJECT_ID> --spec-file ./cards.json --approval-mode auto --dry-run
teamup dispatch --project <PROJECT_ID> --spec-file ./cards.json --approval-mode auto
```

拆单硬性约束：

- `code` 卡片必须声明正交写域 `paths`（禁止并写重叠路径）；`consult` / `research` 只读卡片允许省略或声明重叠的只读焦点 `paths`。
- 若将明显只读审查/诊断请求派为 `artifactType: "code"`，CLI `--dry-run` 与正式派单会返回非阻塞 `warnings`（`readonly_intent_on_code_card`），提示改用 `consult` / `research`。
- 桌面端 MCP 接单提交 `teamup_submit_card` 支持可选 `model` 与精确 `usage`（未知切勿填 `0`）。

1. **可写卡写域正交（只读焦点不互斥）**：对于可写卡片（`code` / `file` / `controlled_op`）及比稿任务，同批次任意两张卡与跨在跑任务的 `paths` 均不得重叠（禁止同一文件或目录前缀/父子目录并写）；非比稿的 `consult` / `research` 只读卡片声明的 `paths` 仅为只读焦点路径，允许同批与跨任务重叠，且不与可写任务互斥。路径可为单文件（如 `src/teamupd/store.py`）或目录前缀（`dir/`、`dir/**` 均规范化为目录前缀），规范化后每条不超过 128 字符，每卡最多 8 条。
2. **声明完整写域**：卡片会改动的每个文件都必须落在自身 `paths` 内；越界写入会被写域门禁拦截。只读依赖或参考目录不要伪装成写域。
3. **卡片数量与字段**：每批 1 至 16 张卡；`cards` 与 `participants` 互斥。每张卡至少声明 `cardId`、`title`、`eligibleRoles`、`paths`、`summary`，并尽量提供可重复、确定性的 `verifyCommands` 作为验收门禁。
4. **执行顺序用 DAG 表达**：同批次需严格先后时用 `dependsOn` 声明前置 `cardId`；下游仍基于 `baseCommit` 工作并保持写域独占，不能依赖上游未合并改动。
5. **按端择优而非堆单**：`eligibleRoles` 按优先级排序并保留合理后备端（例如 `["dsh", "opencode"]`），不要把全部卡片首选都填成同一端；`maxAttempts` 默认 3、`timeoutSeconds` 默认 1800，不应靠无限放大超时掩盖问题。
6. **写清目标与边界**：`title`/`goal`/`scope`/`summary` 描述清楚交付物、禁止改动范围与验收标准，避免歧义导致返工。高风险或需要人工拍板前，先 `--dry-run` 核对规范化后的卡片与写域。
7. **桌面端与远程 MCP 接单**：如需派给 Kimi Work 等桌面端 MCP 接单，在 `eligibleRoles` 中显式写 `["kimiwork"]`（按端精确归属，默认池不包含 `kimiwork`）；派给 Gemini Web 远程 MCP 端则显式写 `["geminiweb"]`（**Docker 现为可选项**：默认 `TEAMUP_REMOTE_VERIFY_MODE=auto`，本机 Docker 就绪时自动在断网容器内验测，未装 Docker 时自动回退到在卡片独立 Git worktree 内仅执行预批准 `verifyCommands`；需要严格容器隔离可设 `TEAMUP_REMOTE_VERIFY_MODE=docker`，设 `host` 可跳过 Docker 探测；配套接入指南见 `docs/GEMINI-WEB-MCP.md`）。

### `--approval-mode` 策略说明

| 策略 | 行为 | 适用场景 |
| --- | --- | --- |
| `turbo` | 自动起跑并在全部通过后自动结单：`code` 卡达到 Option A 阈值（≥2 卡 或 ≥3 文件 或 ≥150 行）时自动触发只读对抗评审门禁，阻断或无可用评审端时 fail-closed 暂停合入；非比稿 `consult`/`research` 只读卡全部非回收通过且满足证据门禁（`research` 须含可核验引用）时自动验收结单，`file`/`controlled_op`、兜底回收、部分通过或缺引用的 `research` 保持 `ready_to_accept` 待人工确认 | 边界清晰、验收命令强、风险低的明确小卡或只读审查 |
| `auto` | 自动起跑，多卡完成并通过验证后停在 `collect_ready`，由主控检查 diff 后验收 | 常规多卡并行开发（默认常用策略） |
| `strict` | 批次先停在 `pending_approval`，必须在桌面确认窗人工批准后才起跑 | 高风险、跨权限、范围尚不明确或影响面大的改动 |

- `default` 等价于 `auto`，新派单一律显式写明 `--approval-mode`。
- 不要把 `turbo` 当作绕过评审与写域门禁的捷径；需要人工把关时使用 `strict`。

## 4. 阻塞等待完成（`teamup wait --until collect_ready`）

```bash
teamup wait --task TASK-XXXXXXXX --until collect_ready --timeout 1800
```

- 派单成功后拿到 `taskRef`（`TASK-XXXXXXXX`），用 `teamup wait --until collect_ready` 阻塞等待，直到任务可进入验收或已验收；命令命中即输出一行 JSON 并退出，适合放在后台命令中等待，禁止高频轮询 `teamup task status` 消耗上下文。
- `--until collect_ready` 同时覆盖验收就绪与已验收状态；如需等待审批结果用 `--until approved`，等待整单终态用 `--until terminal`。
- 也支持 `teamup dispatch --wait` 一步派单并同步等待至 `collect_ready`（如需等待至终态可显式加 `--wait-until terminal`）；守护进程终态主动通知回调按数据库默认配置及任务级配置生效（可通过 CLI `--notify-url` / `--notify-bridge-alias` 为单次任务传入通知回调，防漏单）。
- 超时或失败时返回 `ok: false` 与对应 `code`（如 `wait_timeout`、`pool_failed`），按返回的失败卡片与 `reason` 处理，不要盲目重派整批。
- 收到 `collect_ready` 后查看脱敏 diff（`teamup diff --task TASK-XXXXXXXX --card <CARD_ID> --text`，可用 `--role <ROLE>` 替代 `--card <CARD_ID>`），确认无误再执行 `teamup task accept --task TASK-XXXXXXXX`（`turbo` 已自动合入的批次无需重复验收）。

## 5. 失败诊断与按需展开（`teamup task inspect`）

```bash
teamup task inspect --task <REF>
teamup task inspect --task <REF> --full
```

- 默认 `teamup task inspect --task <REF>` 遵循「首行结论 + 按需展开」上下文预算协议：首行给出诊断结论与关键失败原因（`verifyFailure`/失败卡片/阻断点），后续字段按预算截断，避免一次塞入海量日志。
- 需要完整日志尾部、完整 diff `--stat`、全部卡片细节或历史记录时，再按需追加 `--full` 展开；可配合 `--card <CARD_ID>` 聚焦单张失败卡。不要对正常运行中的每张卡都无差别展开全文。
- 单卡失败或端点熔断时，优先 `teamup task retry-card --task <REF> --card <CARD_ID> --exclude-role <ROLE> --reason "<原因>"` 做单卡止损切池，而不是直接取消整单或重置全部卡片。

## 6. 无中断换版（`teamup reload --wait`）

```bash
teamup reload --wait
```

- 升级 Team Up 本体或切换版本后执行 `teamup reload --wait`：守护进程先排空当前任务、切换到新版本并通过握手就绪后才返回，不要手工强杀守护进程或中断运行中的 worker。
- 换版失败（`reload_failed` / `reload_wait_timeout`）时阅读返回的 `reason` 与 `oldPid`，确认新版本就绪后再重试；需要暂停认领新卡可先 `teamup reload --drain-only`，恢复用 `teamup reload --cancel`。
- 仅查看状态用 `teamup reload --status`。换版完成后再执行一次 `teamup --skill` 与 `teamup status`，确认规范版本与运行时版本一致。

## 7. CLI 最低兼容版本门禁与多端额度意识

### 7.1 最低兼容版本门禁

- 各内置端的最低兼容 SemVer 基线以 `src/teamupd/cli_versions.py` 的 `CLI_MIN_VERSIONS` 为准，升级命令提示见 `CLI_UPGRADE_HINTS`。`teamup status` 会返回各端健康与版本门禁结果；`status: "outdated"` 且 `blocked: true` 的端会被拦截不可用，Ops 面板同步标红并给出 `upgradeCommand`。
- 版本无法识别的本地包装脚本、自定义端或测试桩（如 `local`、`unknown`、空版本）标记为 `unverified` 并放行，不误伤；未声明最低版本的端同样不阻断。
- 遇到 `outdated` 时先按 `upgradeCommand` 升级对应 CLI，再刷新状态确认转为 `ok`；不要在门禁未通过时反复派单或绕过拦截。

### 7.2 多端额度意识与成本纪律

- 派单前查看 `teamup status` 的 `quotaSummary`、各端健康度与 `runningRoles`：优先把任务交给有剩余额度、健康且未被熔断的执行端；遇到限流/额度耗尽时主动降并发或换池，避免触发大面积失败。
- **禁止把高价主控端当杂工池**：`codex` / `antigravity` 等强模型主控端保留给主控规划、架构决策、关键只读评审、疑难诊断与兜底救援；批量格式修改、机械重构、样式微调、文档整理等低成本体力活优先路由给 `dsh`、`opencode`、`kimicode`、`codebuddy`、`zcode`、`gemini` 等执行端并按 `eligibleRoles` 优先顺序分发。
- 拆分多卡时评估各端额度与专长：前端/后端/测试/文档卡按能力路由，避免单端独占全部并发；当某端进入冷却、限流或版本门禁拦截时自动由其他合格端接管，不要求整批重派。
- 不把「主控端自己顺手改完」当作默认路径：跨多个写域或需要并行的任务应拆成正交卡片交给执行池，主控只做拆单、调度、验收与合入。

## 8. 派单闭环速查

```text
teamup --skill
  -> teamup status / teamup quota refresh
  -> 编写正交 cards.json（paths 无重叠）
  -> teamup dispatch --project <PROJECT_ID> --spec-file ./cards.json --approval-mode auto --dry-run
  -> teamup dispatch --project <PROJECT_ID> --spec-file ./cards.json --approval-mode auto
  -> teamup wait --task TASK-XXXXXXXX --until collect_ready --timeout 1800
  -> teamup diff --task TASK-XXXXXXXX --card <CARD_ID> --text
  -> 失败/阻断时 teamup task inspect --task <REF> [--full] 与 retry-card
  -> 通过后 teamup task accept --task TASK-XXXXXXXX（turbo 自动合入除外）
  -> 升级/换版后 teamup reload --wait 并重新 teamup --skill
```
