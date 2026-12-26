# Team Up CLI 与多端支持矩阵（`v0.9.3`）

Team Up 通过统一的 `CliAdapter` 抽象（`src/teamupd/adapters/`）驱动本机已安装的 AI CLI，所有端在工作台与调度层均由 `/api/hosts` 动态下发元数据，无需硬编码路径或角色列表。

---

## 一、内置 8 个 CLI 适配器

| 角色 ID | 显示名称 | 模块文件 | 主控讨论 (`lead`) | 并行执行 (`worker`) | 只读会诊 / 评审 (`advisor` / `review`) | 流式观测 (`stream_json`) | 热会话续接 (`resume`) |
| --- | --- | --- | :---: | :---: | :---: | :---: | :---: |
| `codex` | Codex | `adapters/codex.py` | 支持 | 支持 | 支持 | 支持 (`exec --json`) | 支持 |
| `antigravity` | Antigravity | `adapters/antigravity.py` | 支持 | 支持 | 支持 | 支持 (`--output-format stream-json`) | 支持 |
| `gemini` | Gemini CLI | `adapters/gemini_cli.py` | — | 支持 | — | 支持 (`stream-json`) | 支持 |
| `opencode` | OpenCode | `adapters/opencode.py` | — | 支持 | — | 支持 | 支持 |
| `kimicode` | Kimi Code | `adapters/kimicode.py` | — | 支持 | — | 支持 | 支持 |
| `codebuddy` | CodeBuddy | `adapters/codebuddy.py` | — | 支持 | — | 支持 (`stream-json`) | 支持 |
| `dsh` | DSH | `adapters/dsh.py` | — | 支持 | — | 支持 | 支持 |
| `zcode` | Z-Code | `adapters/zcode.py` | — | 支持 | — | 支持 | 支持 |

> **桌面端与网页端成员（10 端完整矩阵）**：除上述 8 个内置 CLI 适配器外，Team Up 还原生支持 **Kimi Work**（桌面端 Stdio MCP 插件，`kimiwork`）与 **Gemini Web**（HTTPS 远程 MCP 网关，`geminiweb`，见 `docs/GEMINI-WEB-MCP.md`）。

> **发现顺序**：环境变量 `TEAMUP_HOST_<ROLE>_EXE` → `~/.teamup/hosts.json` 显式配置 → 系统 `PATH` 与平台默认安装位置。发现阶段只校验可执行文件是否存在与可调用（不做预登录探针）：未安装的端不会阻断启动，会在 `/api/hosts` 标为不可用并跳过；已安装但运行期因登录/配额失败的端由调度器短期熔断并自动切池。

---

## 二、声明式自定义 CLI 适配器

任何支持命令行非交互执行的 AI CLI，均可在 `~/.teamup/hosts.json` 中通过 `DeclarativeCliAdapter`（`adapters/custom.py`）接入：

- **允许占位符**：`{workspace}`、`{prompt}`、`{model}`、`{effort}`、`{resume_session_id}`、`{timeout_seconds}`（严禁 shell 拼接，直接以 `argv` 数组执行，且支持 `--` 选项终止符与命名标志邻接保护）。
- **安全护栏**：
  - 配置文件经无重解析点（Windows 句柄校验 / POSIX `O_NOFOLLOW`）安全读取；
  - `extra` 中的受信任系统保留字段（`publisher`、`verified`、`sha256`、`pinned_sha256`、`pin_sha256`、`pin`、`trust_mode`、`attested`）自动剥离，防止提权伪造；
  - 保留 ID（如 `kimiwork`）不允许被自定义条目覆写。
- **能力与模型声明**：通过 `supportedModels`、`defaultModel`、`supportedEfforts`、`defaultEffort` 配置模型/推理档位；内置主控端支持通过 `"lead": false` 降级关闭主控资格，自定义适配器默认固定 `worker=true`、`lead=false`。

---

## 三、配额与模型列表 Provider

- **可选 `cc-switch` Provider**：检测到本机只读 `cc-switch.db` 时，自动聚合各端可用配额、近 7 天可靠性权重与缓存指标。
- **无插件降级模式（No-op Provider）**：未安装 `cc-switch` 时自动降级，仍支持各端原生模型列表、手动配置模型与完整 DAG 调度。
