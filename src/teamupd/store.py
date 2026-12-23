"""Single canonical SQLite store for Team Up v0.3.0 (Run -> Task -> Dispatch).

Design invariant:
Every dispatch completion, cancellation, retry, or crash recovery updates
`dispatches`, `tasks`, downstream DAG dependencies, `runs.status`, and `events`
inside ONE SQLite transaction. It is structurally impossible for UI status and
underlying pool terminal status to diverge.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Iterable
import uuid

from trisession.dispatch_spec import normalize_exclusive_path, paths_overlap
from trisession.readable_diff import redact_secrets_only

from . import BUILTIN_PULL_ROLES, SUPPORTED_ROLES
from .adapters import get_registry
from .artifacts import evaluate_artifact_acceptance, normalize_artifact_type, requires_git_workspace
from .diagnostics import DiagnosticsTracker
from .docker_verify import REMOTE_ISOLATED_VERIFY_ROLES
from .runtime import ALLOWED_VERIFY_EXECUTABLES, LocalWorktreeRuntime, validate_verify_commands
from .store_telemetry import StoreTelemetryMixin


DEFAULT_PER_ROLE_CONCURRENCY = 4


def _active_roles() -> tuple[str, ...]:
    return get_registry().valid_roles(include_disabled=False)


def _pull_worker_roles() -> frozenset[str]:
    try:
        from .mcp_bridge import pull_worker_roles
        return frozenset(pull_worker_roles())
    except Exception:
        return frozenset(BUILTIN_PULL_ROLES)


def _known_roles() -> tuple[str, ...]:
    return tuple(dict.fromkeys((*SUPPORTED_ROLES, *get_registry().valid_roles(include_disabled=True))))

TERMINAL_TASK_STATES = frozenset(("passed", "failed_exhausted", "blocked_failed", "cancelled"))
TERMINAL_RUN_STATES = frozenset(("accepted", "failed", "cancelled"))
NON_RETRYABLE_REASONS = frozenset((
    "verify_hook_config_invalid",
    "upstream_dependency_failed",
    "task_cancelled",
    "orphan_process_drain_unverified",
    "readback_required_before_retry",
    "prompt_budget_exceeded",
))
REMOTE_POLICY_EXCLUDE_ROLE_REASONS = frozenset((
    "ambiguous_redaction_denied",
    "sensitive_path_denied",
    "symlink_path_denied",
    "binary_file_denied",
    "verify_sandbox_missing_git",
    "remote_env_blocked",
))
_WORKTREE_RETAINED_REASON_CODES = frozenset(("mcp_verify_mount_restore_failed",))
MAX_INFRA_RETRIES = 3

REASON_ZH: dict[str, str] = {
    "completed": "已完成",
    "verify_hook_failed": "验收命令未通过",
    "verify_hook_timeout": "验收命令超时",
    "verify_hook_config_invalid": "验收配置无效",
    "headless_write_scope_mismatch": "改动超出卡片批准路径",
    "headless_no_project_changes": "未产生有效代码改动",
    "headless_timed_out": "执行超时",
    "headless_quota_exceeded": "额度或速率受限 (429)",
    "headless_auth_failed": "认证或凭据失效",
    "headless_launch_failed": "CLI 启动失败",
    "cli_version_outdated": "候选 CLI 版本低于最低兼容版本，请升级后重试",
    "headless_cli_failed": "CLI 执行失败",
    "headless_bad_model_override": "模型或推理档位无效",
    "headless_tool_permission_denied": "宿主拒绝执行工具命令",
    "headless_sandbox_failed": "宿主沙箱启动失败",
    "headless_stalled": "执行长时间无活动",
    "headless_zero_progress_stalled": "长时间零文件改动早退",
    "headless_output_limit": "输出超过上限",
    "headless_output_parse": "CLI 输出解析失败",
    "headless_runner_interrupted": "守护进程重启中断，自动续跑",
    "orphan_process_drain_unverified": "旧进程排空未核实，已暂停续派待核查",
    "readback_required_before_retry": "受控操作重试前需逐卡完成未生效回读核验",
    "prompt_budget_exceeded": "强制输入超出提示词预算",
    "pool_card_retry_requested": "人工单卡重试切池",
    "upstream_dependency_failed": "上游依赖卡未通过",
    "task_cancelled": "已取消",
    "merge_conflict": "合入主仓冲突",
    "worktree_prepare_failed": "工作树创建失败",
    "mcp_worker_released": "桌面端 MCP 主动释放卡片",
    "mcp_summary_required": "MCP 交付缺少结论摘要",
    "headless_provider_turn_failed": "模型回合异常终止（将自动切池/按策略重试）",
    "ambiguous_redaction_denied": "远程安全脱敏策略拒绝读取目标文件（已排除该角色）",
    "sensitive_path_denied": "远程策略拒绝访问敏感文件或目录（已排除该角色）",
    "symlink_path_denied": "远程策略拒绝访问符号链接或重解析点路径（已排除该角色）",
    "binary_file_denied": "远程策略拒绝读取二进制文件（已排除该角色）",
    "verify_sandbox_missing_git": "远端验证沙箱缺少 git（已排除远端角色）",
    "remote_env_blocked": "远端运行环境缺少必要工具或受容器限制（已排除远端角色）",
    "remote_verify_failed": "远端验证未通过",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iso_to_epoch_ms(ts: str | None) -> int | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def _iso_to_epoch_sec(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        return round(dt.timestamp(), 3)
    except ValueError:
        return None


def _normalize_card_path(value: object) -> str:
    s = str(value or "").strip().replace("\\", "/")
    if s in ("*", ".", "./", "/**"):
        return "*"
    while s.startswith("./"):
        s = s[2:]
    try:
        return normalize_exclusive_path(s)
    except ValueError as exc:
        raise StoreError("invalid_cli_write_paths", f"无效的写域路径: {value}") from exc


def _error_detail(summary: str | None) -> dict[str, str]:
    from .worker_stream import is_diff_or_code_noise_line, strip_think_tags

    raw = strip_think_tags(redact_secrets_only(summary or ""))
    lines = [
        ln.strip()
        for ln in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if ln.strip() and not is_diff_or_code_noise_line(ln.strip())
    ]
    detail = " ".join(" ".join(lines).split())
    if detail.rstrip("。.!！") in ("", "非代码任务执行失败", "任务执行失败", "执行失败", "CLI 执行失败"):
        return {}
    return {"errorDetail": detail[:220]}


def reason_label(code: str | None) -> tuple[str | None, str | None]:
    if not code:
        return None, None
    c = str(code)
    if c in REASON_ZH:
        return c, REASON_ZH[c]
    if c.startswith("headless_cli_exit_"):
        return c, f"CLI 非零退出 ({c.rsplit('_', 1)[-1]})"
    return c, c


def _path_lists_overlap(left: list[str], right: list[str]) -> bool:
    return any(paths_overlap(a, b) for a in left for b in right)


def _json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _new_ref(prefix: str, n: int = 8) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:n].upper()}"


_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    workspace_path TEXT NOT NULL,
    repo_branch TEXT NOT NULL DEFAULT 'main',
    readonly_mounts_json TEXT NOT NULL DEFAULT '[]',
    archived INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    task_ref TEXT NOT NULL UNIQUE,
    request_id TEXT UNIQUE,
    project_id TEXT NOT NULL REFERENCES projects(project_id),
    title TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    lead_role TEXT NOT NULL DEFAULT 'codex',
    base_commit TEXT NOT NULL DEFAULT '',
    approval_mode TEXT NOT NULL DEFAULT 'auto',
    allow_partial INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL CHECK(status IN (
        'pending_approval','running','ready_to_accept','accepted','failed','cancelled'
    )),
    archived INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    spec_json TEXT NOT NULL DEFAULT '{}',
    final_request_id TEXT,
    merge_result_json TEXT,
    review_result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    card_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    paths_json TEXT NOT NULL DEFAULT '[]',
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    eligible_roles_json TEXT NOT NULL DEFAULT '[]',
    excluded_roles_json TEXT NOT NULL DEFAULT '[]',
    policy_excluded_roles_json TEXT NOT NULL DEFAULT '[]',
    verify_commands_json TEXT NOT NULL DEFAULT '[]',
    verify_python_path_json TEXT NOT NULL DEFAULT '[]',
    model_overrides_json TEXT NOT NULL DEFAULT '{}',
    effort_overrides_json TEXT NOT NULL DEFAULT '{}',
    timeout_seconds INTEGER NOT NULL DEFAULT 1200,
    max_attempts INTEGER NOT NULL DEFAULT 2,
    infra_retries INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK(status IN (
        'queued','running','verifying','passed','failed_exhausted','blocked_failed','cancelled'
    )),
    assigned_role TEXT,
    attempt INTEGER NOT NULL DEFAULT 0,
    active_dispatch_id TEXT,
    commit_sha TEXT,
    branch_name TEXT,
    worktree_path TEXT,
    reason_code TEXT,
    reason_zh TEXT,
    verify_failure_json TEXT,
    delivery_json TEXT,
    review_feedback TEXT,
    started_at TEXT,
    ended_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(run_id, card_id)
);

CREATE TABLE IF NOT EXISTS dispatches (
    dispatch_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    card_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'worker' CHECK(kind IN ('worker','rescue')),
    role TEXT NOT NULL,
    model_override TEXT,
    effort_override TEXT,
    worktree_path TEXT,
    branch_name TEXT,
    pid INTEGER,
    pgid INTEGER,
    proc_meta_json TEXT,
    incarnation_id TEXT,
    status TEXT NOT NULL CHECK(status IN ('running','verifying','passed','failed','cancelled')),
    exit_code INTEGER,
    session_id TEXT,
    actual_model TEXT,
    commit_sha TEXT,
    summary TEXT,
    reason_code TEXT,
    reason_zh TEXT,
    verify_failure_json TEXT,
    stats_json TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    FOREIGN KEY(run_id, card_id) REFERENCES tasks(run_id, card_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    ts TEXT NOT NULL,
    project_id TEXT NOT NULL DEFAULT '',
    task_ref TEXT NOT NULL DEFAULT '',
    sender_role TEXT NOT NULL DEFAULT 'system',
    kind TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL DEFAULT '',
    task_ref TEXT NOT NULL,
    sender_role TEXT NOT NULL,
    msg_kind TEXT NOT NULL DEFAULT 'user_followup',
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS approvals (
    request_id TEXT PRIMARY KEY,
    task_ref TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK(outcome IN ('queued','approved','used','rejected','expired','cancelled')),
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    decided_at TEXT
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telemetry_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    event_name TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'ok',
    role TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discussion_states (
    project_id TEXT NOT NULL,
    discussion_id TEXT NOT NULL,
    task_ref TEXT NOT NULL DEFAULT '',
    is_explicit INTEGER NOT NULL DEFAULT 1,
    state_seq INTEGER NOT NULL DEFAULT 0,
    state_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL,
    PRIMARY KEY(project_id, discussion_id)
);

CREATE TABLE IF NOT EXISTS blueprints (
    blueprint_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    blueprint_digest TEXT NOT NULL,
    blueprint_json TEXT NOT NULL,
    committed_task_ref TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL DEFAULT '',
    task_ref TEXT NOT NULL DEFAULT '',
    dispatch_id TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 0,
    turn INTEGER NOT NULL DEFAULT 1,
    call_id TEXT NOT NULL DEFAULT 'call-1',
    role TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT 'implement',
    input_tokens INTEGER,
    cache_read_tokens INTEGER,
    cache_write_tokens INTEGER,
    output_tokens INTEGER,
    input_includes_cache INTEGER,
    is_cumulative INTEGER NOT NULL DEFAULT 0,
    granularity TEXT NOT NULL DEFAULT 'call',
    source TEXT NOT NULL DEFAULT 'unknown',
    precision TEXT NOT NULL DEFAULT 'unknown',
    cost_amount REAL,
    cost_currency TEXT NOT NULL DEFAULT '',
    forward_bytes INTEGER,
    unknown_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    UNIQUE(project_id, task_ref, dispatch_id, attempt, turn, call_id, role, model, purpose)
);

CREATE INDEX IF NOT EXISTS idx_runs_project ON runs(project_id, archived, deleted);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, run_id);
CREATE INDEX IF NOT EXISTS idx_dispatches_task ON dispatches(run_id, card_id, attempt);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_ref, seq);
CREATE INDEX IF NOT EXISTS idx_messages_task ON messages(task_ref, id);
CREATE INDEX IF NOT EXISTS idx_telemetry_events_created_at ON telemetry_events(created_at);
CREATE INDEX IF NOT EXISTS idx_discussion_states_disc_id ON discussion_states(discussion_id);
CREATE INDEX IF NOT EXISTS idx_discussion_states_updated ON discussion_states(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_blueprints_project ON blueprints(project_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_dispatches_reliability ON dispatches(kind, status, ended_at);
CREATE INDEX IF NOT EXISTS idx_usage_records_created ON usage_records(created_at);
CREATE INDEX IF NOT EXISTS idx_usage_records_task ON usage_records(task_ref, created_at);

CREATE TABLE IF NOT EXISTS terminal_notify_dedup (
    task_ref TEXT NOT NULL,
    status TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (task_ref, status)
);
"""


class StoreError(ValueError):
    def __init__(self, code: str, message: str = "", *, status: int = 400, details: dict[str, Any] | None = None):
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status
        self.details = details or {}


class TeamUpStore(StoreTelemetryMixin):
    """Thread-safe canonical SQLite state store for Team Up v0.3.0."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        diagnostics: DiagnosticsTracker | None = None,
    ):
        self.db_path = Path(db_path)
        self.diagnostics = diagnostics if diagnostics is not None else DiagnosticsTracker()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._accept_locks_guard = threading.Lock()
        self._accept_locks: dict[str, threading.Lock] = {}
        self._on_event = on_event
        self._on_live_progress: Callable[[], None] | None = None
        self._live_progress: dict[str, dict[str, Any]] = {}
        self._reliability_cache: dict[tuple[int, float, float], tuple[float, dict[str, dict[str, Any]]]] = {}
        self._reliability_gen: int = 0
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA_SQL)
                bp_cols = {r[1] for r in conn.execute("PRAGMA table_info(blueprints)").fetchall()}
                if "committed_task_ref" not in bp_cols:
                    conn.execute("ALTER TABLE blueprints ADD COLUMN committed_task_ref TEXT NOT NULL DEFAULT ''")
                run_cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
                if "review_result_json" not in run_cols:
                    conn.execute("ALTER TABLE runs ADD COLUMN review_result_json TEXT")
                if "artifact_type" not in run_cols:
                    conn.execute("ALTER TABLE runs ADD COLUMN artifact_type TEXT NOT NULL DEFAULT 'code'")
                if "artifact_spec_json" not in run_cols:
                    conn.execute("ALTER TABLE runs ADD COLUMN artifact_spec_json TEXT NOT NULL DEFAULT '{}'")
                if "acceptance_evidence_json" not in run_cols:
                    conn.execute("ALTER TABLE runs ADD COLUMN acceptance_evidence_json TEXT NOT NULL DEFAULT '{}'")
                if "issue_version" not in run_cols:
                    conn.execute("ALTER TABLE runs ADD COLUMN issue_version INTEGER NOT NULL DEFAULT 1")
                if "notify_epoch" not in run_cols:
                    conn.execute("ALTER TABLE runs ADD COLUMN notify_epoch INTEGER NOT NULL DEFAULT 1")
                if "notify_config_json" not in run_cols:
                    conn.execute("ALTER TABLE runs ADD COLUMN notify_config_json TEXT NOT NULL DEFAULT '{}'")
                msg_cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
                if "recipient_role" not in msg_cols:
                    conn.execute("ALTER TABLE messages ADD COLUMN recipient_role TEXT NOT NULL DEFAULT ''")
                if "reply_to_id" not in msg_cols:
                    conn.execute("ALTER TABLE messages ADD COLUMN reply_to_id INTEGER")
                if "delivery_state" not in msg_cols:
                    conn.execute("ALTER TABLE messages ADD COLUMN delivery_state TEXT NOT NULL DEFAULT 'local_note'")
                if "delivery_reason" not in msg_cols:
                    conn.execute("ALTER TABLE messages ADD COLUMN delivery_reason TEXT NOT NULL DEFAULT ''")
                if "delivered_at" not in msg_cols:
                    conn.execute("ALTER TABLE messages ADD COLUMN delivered_at TEXT")
                if "source_kind" not in msg_cols:
                    conn.execute("ALTER TABLE messages ADD COLUMN source_kind TEXT NOT NULL DEFAULT 'user'")
                if "meta_json" not in msg_cols:
                    conn.execute("ALTER TABLE messages ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}'")
                task_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
                if "review_feedback" not in task_cols:
                    conn.execute("ALTER TABLE tasks ADD COLUMN review_feedback TEXT")
                if "policy_excluded_roles_json" not in task_cols:
                    conn.execute("ALTER TABLE tasks ADD COLUMN policy_excluded_roles_json TEXT NOT NULL DEFAULT '[]'")
                dispatch_cols = {r[1] for r in conn.execute("PRAGMA table_info(dispatches)").fetchall()}
                if "pgid" not in dispatch_cols:
                    conn.execute("ALTER TABLE dispatches ADD COLUMN pgid INTEGER")
                if "proc_meta_json" not in dispatch_cols:
                    conn.execute("ALTER TABLE dispatches ADD COLUMN proc_meta_json TEXT")
                # Ensure default settings exist
                defaults = {
                    "approval_policy": "auto",
                    "control_role": "codex",
                    "model_defaults": {},
                    "host_modes": {r: "cli" for r in SUPPORTED_ROLES},
                    "runtime_mode": "local_worktree",
                }
                now = utcnow()
                conn.execute("BEGIN IMMEDIATE")
                proj_cols = {r[1] for r in conn.execute("PRAGMA table_info(projects)").fetchall()}
                if "deleted" not in proj_cols:
                    conn.execute("ALTER TABLE projects ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0")
                    conn.execute("UPDATE projects SET deleted = 1 WHERE archived = 1")
                for k, v in defaults.items():
                    conn.execute(
                        "INSERT OR IGNORE INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                        (k, _json_dumps(v), now),
                    )
                conn.execute(
                    "INSERT OR IGNORE INTO projects(project_id, name, workspace_path, repo_branch, "
                    "readonly_mounts_json, archived, created_at, updated_at) "
                    "VALUES ('proj-default', '默认项目', ?, 'main', '[]', 0, ?, ?)",
                    (str(self.db_path.parent), now, now),
                )
                conn.execute("COMMIT")
            finally:
                conn.close()

    @contextmanager
    def _tx(self):
        started = time.perf_counter()
        ok = False
        try:
            with self._lock:
                conn = self._connect()
                pending_events: list[dict[str, Any]] = []
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn, pending_events
                    conn.execute("COMMIT")
                    ok = True
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    conn.close()
            if self._on_event:
                for ev in pending_events:
                    try:
                        self._on_event(ev)
                    except Exception:
                        pass
        finally:
            try:
                self.diagnostics.record_slow_op(
                    kind="sqlite",
                    op="tx",
                    duration_ms=(time.perf_counter() - started) * 1000.0,
                    ok=ok,
                )
            except Exception:
                pass

    @contextmanager
    def _read(self):
        conn = self._connect()
        try:
            # Pin a single consistent WAL MVCC read snapshot across all SELECTs in the block
            # (runs + tasks + dispatches + per-task MAX(events.seq) never mix across commits).
            conn.execute("BEGIN DEFERRED")
            yield conn
        finally:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            conn.close()

    # ── Live progress (in-memory, non-persistent) ──────────────────────────────

    def update_live_progress(self, dispatch_id: str, progress: dict[str, Any], *, notify: bool = False) -> None:
        with self._lock:
            self._live_progress[dispatch_id] = dict(progress)
        if notify and self._on_live_progress:
            try:
                self._on_live_progress()
            except Exception:
                pass

    def update_dispatch_live_progress(
        self,
        dispatch_id: str,
        progress: dict[str, Any],
        *,
        notify: bool = False,
    ) -> None:
        self.update_live_progress(dispatch_id, progress, notify=notify)

    def clear_live_progress(self, dispatch_id: str) -> None:
        with self._lock:
            self._live_progress.pop(dispatch_id, None)

    def get_live_progress(self, dispatch_id: str | None) -> dict[str, Any] | None:
        if not dispatch_id:
            return None
        with self._lock:
            val = self._live_progress.get(dispatch_id)
            return dict(val) if val else None

    # ── Events ─────────────────────────────────────────────────────────────────

    def _append_event(
        self,
        conn: sqlite3.Connection,
        pending: list[dict[str, Any]],
        *,
        kind: str,
        project_id: str = "",
        task_ref: str = "",
        sender_role: str = "system",
        text: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ev_id = "evt-" + uuid.uuid4().hex[:16]
        ts = utcnow()
        meta_obj = dict(meta or {})
        if task_ref and kind in (
            "workbench_sync",
            "review_blocked",
            "approval_decided",
            "artifact_accepted",
            "run_completed",
            "run_failed",
            "run_cancelled",
            "task_terminal",
            "final_approval",
        ):
            if "notifyEpoch" not in meta_obj or "roundSeq" not in meta_obj:
                run_ep = conn.execute(
                    "SELECT COALESCE(notify_epoch, 1) AS notify_epoch FROM runs WHERE task_ref = ?",
                    (task_ref,),
                ).fetchone()
                if run_ep is not None:
                    ep_val = max(1, int(run_ep["notify_epoch"] or 1))
                    meta_obj.setdefault("notifyEpoch", ep_val)
                    meta_obj.setdefault("roundSeq", ep_val)
        cur = conn.execute(
            "INSERT INTO events(event_id, ts, project_id, task_ref, sender_role, kind, text, meta_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ev_id, ts, project_id, task_ref, sender_role, kind, text, _json_dumps(meta_obj)),
        )
        seq = int(cur.lastrowid)
        ev = {
            "id": ev_id,
            "seq": seq,
            "ts": ts,
            "projectId": project_id,
            "taskId": task_ref,
            "senderRole": sender_role,
            "kind": kind,
            "text": text,
            "meta": meta_obj,
        }
        pending.append(ev)
        return ev

    def emit_event(
        self,
        *,
        kind: str,
        project_id: str = "",
        task_ref: str = "",
        sender_role: str = "system",
        text: str = "",
        meta: dict[str, Any] | None = None,
        only_if_status: str | tuple[str, ...] | None = None,
        require_active: bool = False,
        expected_fingerprint: str = "",
    ) -> dict[str, Any] | None:
        with self._tx() as (conn, pending):
            if task_ref and (only_if_status is not None or require_active or expected_fingerprint):
                row = conn.execute(
                    "SELECT run_id, task_ref, status, archived, deleted FROM runs WHERE task_ref = ?",
                    (task_ref,),
                ).fetchone()
                if row is None:
                    return None
                if require_active and (row["archived"] or row["deleted"]):
                    return None
                if only_if_status is not None:
                    allowed = (only_if_status,) if isinstance(only_if_status, str) else tuple(only_if_status)
                    if str(row["status"]) not in allowed:
                        return None
                if expected_fingerprint:
                    cur_fp = str(self._project_run_detail_conn(conn, str(row["task_ref"])).get("diffFingerprint") or "")
                    if cur_fp != expected_fingerprint:
                        return None
            return self._append_event(
                conn, pending,
                kind=kind, project_id=project_id, task_ref=task_ref,
                sender_role=sender_role, text=text, meta=meta,
            )

    def list_events_page(
        self, *, since: int = 0, limit: int = 200, project_id: str = ""
    ) -> tuple[list[dict[str, Any]], int, int, bool]:
        with self._read() as conn:
            latest = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0])
            page_limit = int(limit)
            if project_id:
                rows = conn.execute(
                    "SELECT seq, event_id, ts, project_id, task_ref, sender_role, kind, text, meta_json "
                    "FROM events WHERE seq > ? AND (project_id = ? OR project_id = '') ORDER BY seq ASC LIMIT ?",
                    (int(since), project_id, page_limit + 1),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT seq, event_id, ts, project_id, task_ref, sender_role, kind, text, meta_json "
                    "FROM events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                    (int(since), page_limit + 1),
                ).fetchall()
            has_more = len(rows) > page_limit
            if has_more:
                rows = rows[:page_limit]
            out = [
                {
                    "id": r["event_id"],
                    "seq": int(r["seq"]),
                    "ts": r["ts"],
                    "projectId": r["project_id"],
                    "taskId": r["task_ref"],
                    "senderRole": r["sender_role"],
                    "kind": r["kind"],
                    "text": r["text"],
                    "meta": _json_loads(r["meta_json"], {}),
                }
                for r in rows
            ]
            page_cursor = int(out[-1]["seq"]) if has_more else latest
            return out, latest, page_cursor, has_more

    def list_events(self, *, since: int = 0, limit: int = 200, project_id: str = "") -> tuple[list[dict[str, Any]], int]:
        events, latest, _page_cursor, _has_more = self.list_events_page(
            since=since, limit=limit, project_id=project_id
        )
        return events, latest

    # ── Settings ───────────────────────────────────────────────────────────────

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._read() as conn:
            row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
            return _json_loads(row["value_json"], default) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        with self._tx() as (conn, _):
            conn.execute(
                "INSERT INTO settings(key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (key, _json_dumps(value), utcnow()),
            )

    def set_run_notify_config(self, task_ref: str, config: dict[str, Any]) -> None:
        ref = str(task_ref or "").strip()
        if not ref:
            return
        payload = _json_dumps(dict(config or {}))
        with self._tx() as (conn, _):
            conn.execute(
                "UPDATE runs SET notify_config_json = ?, updated_at = ? WHERE task_ref = ?",
                (payload, utcnow(), ref),
            )

    def get_run_notify_config(self, task_ref: str) -> dict[str, Any]:
        ref = str(task_ref or "").strip()
        if not ref:
            return {}
        with self._read() as conn:
            row = conn.execute(
                "SELECT notify_config_json FROM runs WHERE task_ref = ?",
                (ref,),
            ).fetchone()
            if not row:
                return {}
            val = _json_loads(row["notify_config_json"], {})
            return dict(val) if isinstance(val, dict) else {}

    @staticmethod
    def _clear_retryable_terminal_notify_dedup_conn(conn: sqlite3.Connection, task_ref: str) -> None:
        ref = str(task_ref or "").strip()
        if not ref:
            return
        conn.execute(
            "DELETE FROM terminal_notify_dedup WHERE task_ref = ? AND ("
            "status IN ('ready_to_accept', 'review_blocked', 'failed') "
            "OR status LIKE 'ready_to_accept:%' "
            "OR status LIKE 'review_blocked:%' "
            "OR status LIKE 'failed:%'"
            ")",
            (ref,),
        )

    def claim_terminal_notify_slot(
        self,
        task_ref: str,
        status_key: str,
        *,
        expected_epoch: int | None = None,
        expected_status: str | None = None,
    ) -> bool:
        ref = str(task_ref or "").strip()
        st = str(status_key or "").strip().lower()
        if not ref or not st:
            return False
        exp_epoch: int | None = None
        if expected_epoch is not None:
            try:
                exp_epoch = max(1, int(expected_epoch))
            except (TypeError, ValueError):
                return False
        exp_status = str(expected_status or "").strip().lower() if expected_status is not None else ""
        with self._tx() as (conn, _):
            if exp_epoch is not None or exp_status:
                run_row = conn.execute(
                    "SELECT status, COALESCE(notify_epoch, 1) AS notify_epoch FROM runs WHERE task_ref = ?",
                    (ref,),
                ).fetchone()
                if run_row is None:
                    return False
                cur_epoch = max(1, int(run_row["notify_epoch"] or 1))
                cur_status = str(run_row["status"] or "").strip().lower()
                if exp_epoch is not None and cur_epoch != exp_epoch:
                    return False
                status_map = {
                    "ready_to_accept": "ready_to_accept",
                    "review_blocked": "ready_to_accept",
                    "failed": "failed",
                    "accepted": "accepted",
                    "cancelled": "cancelled",
                }
                if exp_status in status_map and cur_status != status_map[exp_status]:
                    return False
            cur = conn.execute(
                "INSERT OR IGNORE INTO terminal_notify_dedup(task_ref, status, sent_at) VALUES (?, ?, ?)",
                (ref, st, utcnow()),
            )
            return bool(cur.rowcount == 1)

    def release_terminal_notify_slot(self, task_ref: str, status_key: str) -> None:
        ref = str(task_ref or "").strip()
        st = str(status_key or "").strip().lower()
        if not ref or not st:
            return
        with self._tx() as (conn, _):
            conn.execute(
                "DELETE FROM terminal_notify_dedup WHERE task_ref = ? AND status = ?",
                (ref, st),
            )

    # ── Discussion State Persistence (leadDiscuss / lock enforcement) ─────────

    def begin_discussion_ingress(
        self,
        *,
        project_id: str,
        task_ref: str,
        discussion_id: str,
        messages: list[dict[str, str]],
        client_state: dict[str, Any] | None = None,
        has_explicit_disc_id: bool = False,
    ) -> tuple[int, dict[str, Any] | None, dict[str, Any], bool]:
        """Atomically fold and persist discussion lock/constraints before invoking slow Lead CLI."""
        from trisession.lead_router import advance_discussion_state

        pid = str(project_id or "proj-default").strip() or "proj-default"
        tref = str(task_ref or "").strip()
        did = str(discussion_id or "").strip()
        explicit_flag = 1 if has_explicit_disc_id else 0
        now = utcnow()
        with self._tx() as (conn, _):
            if has_explicit_disc_id and did:
                owner = conn.execute(
                    "SELECT project_id FROM discussion_states WHERE discussion_id = ? AND is_explicit = 1 LIMIT 1",
                    (did,),
                ).fetchone()
                if owner and str(owner["project_id"]) != pid:
                    raise StoreError("project_id_mismatch", "讨论标识与所属项目不匹配", status=409)
            row = conn.execute(
                "SELECT task_ref, is_explicit, state_seq, state_json FROM discussion_states "
                "WHERE project_id = ? AND discussion_id = ?",
                (pid, did),
            ).fetchone()
            prev_seq = int(row["state_seq"]) if row else 0
            prev_tref = str(row["task_ref"] or "") if row else ""
            prev_explicit = int(row["is_explicit"]) if row else 0
            stored_state = _json_loads(row["state_json"], None) if row else None
            prev_locked = bool(stored_state.get("dispatchLocked")) if isinstance(stored_state, dict) else False

            effective_prior: dict[str, Any] | None = None
            if isinstance(stored_state, dict):
                effective_prior = {
                    "dispatchLocked": bool(stored_state.get("dispatchLocked")),
                    "constraints": list(stored_state.get("constraints") or []),
                    "pinnedGoal": str(stored_state.get("pinnedGoal") or ""),
                }
                if isinstance(client_state, dict):
                    if client_state.get("dispatchLocked") is True:
                        effective_prior["dispatchLocked"] = True
                    for c in client_state.get("constraints") or []:
                        if isinstance(c, str) and c and c not in effective_prior["constraints"] and len(effective_prior["constraints"]) < 24:
                            effective_prior["constraints"].append(c)
                    if not effective_prior["pinnedGoal"] and isinstance(client_state.get("pinnedGoal"), str):
                        effective_prior["pinnedGoal"] = client_state["pinnedGoal"][:120]
            elif isinstance(client_state, dict):
                # Without a persisted server state, a client may only strengthen lock (True),
                # NEVER pass dispatchLocked=False to skip scanning earlier turns in messages.
                prior_seed: dict[str, Any] = {
                    "constraints": list(client_state.get("constraints") or [])[:24],
                    "pinnedGoal": str(client_state.get("pinnedGoal") or "")[:120],
                }
                if client_state.get("dispatchLocked") is True:
                    prior_seed["dispatchLocked"] = True
                if prior_seed["constraints"] or prior_seed["pinnedGoal"] or prior_seed.get("dispatchLocked"):
                    effective_prior = prior_seed

            folded = advance_discussion_state(effective_prior, messages)
            next_seq = prev_seq + 1
            next_tref = tref or prev_tref
            next_explicit = 1 if (explicit_flag or prev_explicit) else 0
            conn.execute(
                "INSERT INTO discussion_states(project_id, discussion_id, task_ref, is_explicit, state_seq, state_json, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(project_id, discussion_id) DO UPDATE SET "
                "task_ref=excluded.task_ref, is_explicit=excluded.is_explicit, "
                "state_seq=excluded.state_seq, state_json=excluded.state_json, updated_at=excluded.updated_at",
                (pid, did, next_tref, next_explicit, next_seq, _json_dumps(folded), now),
            )
            return next_seq, effective_prior, folded, prev_locked

    def finalize_discussion_state(
        self,
        *,
        project_id: str,
        task_ref: str,
        discussion_id: str,
        ingress_seq: int,
        folded_state: dict[str, Any],
        has_explicit_disc_id: bool = False,
    ) -> tuple[int, dict[str, Any], bool]:
        """Reconcile against any newer concurrent turn so stale replies never overwrite newer lock state."""
        pid = str(project_id or "proj-default").strip() or "proj-default"
        did = str(discussion_id or "").strip()
        with self._read() as conn:
            if has_explicit_disc_id and did:
                owner = conn.execute(
                    "SELECT project_id FROM discussion_states WHERE discussion_id = ? AND is_explicit = 1 LIMIT 1",
                    (did,),
                ).fetchone()
                if owner and str(owner["project_id"]) != pid:
                    raise StoreError("project_id_mismatch", "讨论标识与所属项目不匹配", status=409)
            row = conn.execute(
                "SELECT state_seq, state_json FROM discussion_states "
                "WHERE project_id = ? AND discussion_id = ?",
                (pid, did),
            ).fetchone()
            if row and int(row["state_seq"]) > int(ingress_seq):
                cur_state = _json_loads(row["state_json"], folded_state)
                if not isinstance(cur_state, dict):
                    cur_state = dict(folded_state)
                return int(row["state_seq"]), cur_state, True
            return int(ingress_seq), dict(folded_state), False

    def has_discussion_state(self, project_id: str, discussion_id: str) -> bool:
        """Return True if (project_id, discussion_id) has a persisted row in discussion_states."""
        pid = str(project_id or "").strip()
        did = str(discussion_id or "").strip()
        if not pid or not did:
            return False
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM discussion_states WHERE project_id = ? AND discussion_id = ? LIMIT 1",
                (pid, did),
            ).fetchone()
            return row is not None

    def resolve_explicit_discussion_owner(self, discussion_id: str) -> str:
        """Return the globally unique owning project_id when discussion_id has exactly ONE row
        in discussion_states and that row is explicit (is_explicit=1). Returns '' whenever the ID
        is implicit, unknown, or shared across multiple projects (mixed implicit/explicit)."""
        did = str(discussion_id or "").strip()
        if not did:
            return ""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT project_id, is_explicit FROM discussion_states WHERE discussion_id = ? LIMIT 2",
                (did,),
            ).fetchall()
            if len(rows) == 1 and int(rows[0]["is_explicit"] or 0) == 1:
                return str(rows[0]["project_id"] or "")
            return ""

    def _assert_discussion_unlocked_conn(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        discussion_ids: Iterable[str],
        *,
        expected_state_seq: int | None = None,
    ) -> None:
        pid = str(project_id or "proj-default").strip() or "proj-default"
        clean_ids = list(dict.fromkeys(str(d or "").strip() for d in discussion_ids if str(d or "").strip()))
        if not clean_ids:
            return
        primary_did = clean_ids[0]
        for did in clean_ids:
            foreign = conn.execute(
                "SELECT project_id FROM discussion_states "
                "WHERE discussion_id = ? AND is_explicit = 1 AND project_id != ? LIMIT 1",
                (did, pid),
            ).fetchone()
            if foreign:
                raise StoreError("project_id_mismatch", "讨论标识与所属项目不匹配", status=409)
            row = conn.execute(
                "SELECT state_seq, state_json FROM discussion_states WHERE project_id = ? AND discussion_id = ?",
                (pid, did),
            ).fetchone()
            if row:
                st = _json_loads(row["state_json"], {})
                if isinstance(st, dict) and st.get("dispatchLocked") is True:
                    raise StoreError(
                        "discussion_dispatch_locked",
                        "当前讨论已锁定暂不派工，请先在讨论中解除限制后再提交",
                        status=409,
                        details={"discussionId": did},
                    )
                if expected_state_seq is not None and did == primary_did:
                    cur_seq = int(row["state_seq"])
                    if cur_seq != int(expected_state_seq):
                        raise StoreError(
                            "discussion_state_stale",
                            "讨论已有较新轮次或约束更新，请基于最新讨论回复重新派工",
                            status=409,
                            details={
                                "discussionId": did,
                                "expectedStateSeq": int(expected_state_seq),
                                "currentStateSeq": cur_seq,
                            },
                        )
            elif expected_state_seq is not None and did == primary_did:
                raise StoreError(
                    "discussion_state_stale",
                    "未找到对应的来源讨论状态，请基于最新讨论回复重新派工",
                    status=409,
                    details={
                        "discussionId": did,
                        "expectedStateSeq": int(expected_state_seq),
                        "currentStateSeq": 0,
                    },
                )

    def assert_discussion_unlocked(
        self,
        project_id: str,
        discussion_ids: Iterable[str],
        *,
        expected_state_seq: int | None = None,
    ) -> None:
        """Fail closed if any referenced discussion belongs to another project, is locked, or is stale."""
        clean_ids = [str(d or "").strip() for d in discussion_ids if str(d or "").strip()]
        if not clean_ids:
            return
        with self._read() as conn:
            self._assert_discussion_unlocked_conn(
                conn, project_id, clean_ids, expected_state_seq=expected_state_seq,
            )

    def list_discussion_states(self, *, project_id: str = "", limit: int = 100) -> list[dict[str, Any]]:
        pid = str(project_id or "").strip()
        with self._read() as conn:
            if pid:
                rows = conn.execute(
                    "SELECT project_id, task_ref, discussion_id, state_seq, state_json "
                    "FROM discussion_states WHERE project_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (pid, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT project_id, task_ref, discussion_id, state_seq, state_json "
                    "FROM discussion_states ORDER BY updated_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                st = _json_loads(r["state_json"], {})
                if not isinstance(st, dict):
                    continue
                did = str(r["discussion_id"])
                seq = int(r["state_seq"])
                out.append({
                    "projectId": str(r["project_id"]),
                    "taskId": str(r["task_ref"]),
                    "discussionId": did,
                    "stateSeq": seq,
                    "discussionState": {**st, "discussionId": did, "stateSeq": seq},
                })
            return out

    # ── Blueprints (Auto-Complexity Lead Blueprint Persistence & Locking) ──────

    def save_blueprint(self, blueprint: dict[str, Any]) -> dict[str, Any]:
        bp_id = str(blueprint.get("blueprintId") or "").strip()
        pid = str(blueprint.get("projectId") or "proj-default").strip() or "proj-default"
        rev = int(blueprint.get("revision") or 1)
        digest = str(blueprint.get("blueprintDigest") or "").strip()
        if not bp_id or not digest:
            raise StoreError("invalid_blueprint", "蓝图缺少必要标识或摘要", status=400)
        now = utcnow()
        payload = _json_dumps(blueprint)
        with self._tx() as (conn, _):
            conn.execute(
                "INSERT INTO blueprints(blueprint_id, project_id, revision, blueprint_digest, blueprint_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(blueprint_id) DO UPDATE SET "
                "project_id=excluded.project_id, revision=excluded.revision, "
                "blueprint_digest=excluded.blueprint_digest, blueprint_json=excluded.blueprint_json, "
                "updated_at=excluded.updated_at",
                (bp_id, pid, rev, digest, payload, now, now),
            )
        return dict(blueprint)

    def get_blueprint(self, blueprint_id: str) -> dict[str, Any] | None:
        bp_id = str(blueprint_id or "").strip()
        if not bp_id:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT blueprint_json FROM blueprints WHERE blueprint_id = ?",
                (bp_id,),
            ).fetchone()
            if not row:
                return None
            obj = _json_loads(row["blueprint_json"], None)
            return obj if isinstance(obj, dict) else None

    def revise_blueprint_atomic(
        self,
        blueprint_id: str,
        *,
        expected_revision: int,
        updater: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Atomically read, validate expected_revision, apply updater, and persist in one SQLite TX."""
        bp_id = str(blueprint_id or "").strip()
        if not bp_id:
            raise StoreError("blueprint_not_found", "未找到蓝图", status=404)
        now = utcnow()
        with self._tx() as (conn, _):
            row = conn.execute(
                "SELECT project_id, revision, blueprint_json, committed_task_ref FROM blueprints WHERE blueprint_id = ?",
                (bp_id,),
            ).fetchone()
            if not row:
                raise StoreError("blueprint_not_found", f"未找到蓝图: {bp_id}", status=404)
            if str(row["committed_task_ref"] or "").strip():
                raise StoreError(
                    "blueprint_already_submitted",
                    "该蓝图已提交执行，无法再修改",
                    status=409,
                    details={"taskRef": str(row["committed_task_ref"]), "currentRevision": int(row["revision"])},
                )
            cur_rev = int(row["revision"])
            if type(expected_revision) is not int or expected_revision != cur_rev:
                raise StoreError(
                    "blueprint_revision_conflict",
                    "蓝图版本已更新，请刷新后再调整",
                    status=409,
                    details={"currentRevision": cur_rev, "expectedRevision": expected_revision},
                )
            cur_bp = _json_loads(row["blueprint_json"], None)
            if not isinstance(cur_bp, dict):
                raise StoreError("invalid_blueprint", "蓝图记录损坏", status=500)
            updated = updater(cur_bp)
            new_rev = int(updated.get("revision") or (cur_rev + 1))
            new_digest = str(updated.get("blueprintDigest") or "").strip()
            if not new_digest:
                raise StoreError("invalid_blueprint", "蓝图更新后缺少摘要", status=500)
            cur = conn.execute(
                "UPDATE blueprints SET revision = ?, blueprint_digest = ?, blueprint_json = ?, updated_at = ? "
                "WHERE blueprint_id = ? AND revision = ? AND committed_task_ref = ''",
                (new_rev, new_digest, _json_dumps(updated), now, bp_id, cur_rev),
            )
            if cur.rowcount != 1:
                raise StoreError(
                    "blueprint_revision_conflict",
                    "蓝图并发更新冲突，请重试",
                    status=409,
                    details={"currentRevision": cur_rev},
                )
            return dict(updated)

    def _assert_blueprint_matches_conn(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        blueprint_id: str,
        expected_revision: int,
        blueprint_digest: str,
    ) -> dict[str, Any]:
        bp_id = str(blueprint_id or "").strip()
        row = conn.execute(
            "SELECT project_id, revision, blueprint_digest, blueprint_json, committed_task_ref FROM blueprints WHERE blueprint_id = ?",
            (bp_id,),
        ).fetchone()
        if not row:
            raise StoreError("blueprint_not_found", f"未找到蓝图: {bp_id}", status=404)
        if str(row["project_id"]) != str(project_id):
            raise StoreError("project_id_mismatch", "蓝图与所属项目不匹配", status=409)
        if str(row["committed_task_ref"] or "").strip():
            raise StoreError(
                "blueprint_already_submitted",
                "该蓝图已提交，请勿重复使用同一蓝图",
                status=409,
                details={"taskRef": str(row["committed_task_ref"]), "currentRevision": int(row["revision"])},
            )
        cur_rev = int(row["revision"])
        cur_digest = str(row["blueprint_digest"] or "").strip().lower()
        if type(expected_revision) is not int or expected_revision != cur_rev or str(blueprint_digest or "").strip().lower() != cur_digest:
            raise StoreError(
                "blueprint_revision_conflict",
                "蓝图已有更新或摘要不匹配，请重新核对后提交",
                status=409,
                details={"currentRevision": cur_rev, "expectedRevision": expected_revision},
            )
        obj = _json_loads(row["blueprint_json"], None)
        if not isinstance(obj, dict):
            raise StoreError("invalid_blueprint", "蓝图记录损坏", status=500)
        return obj

    def get_run_by_request_id(self, request_id: str) -> dict[str, Any] | None:
        req_id = str(request_id or "").strip()
        if not req_id:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT task_ref, project_id, spec_json FROM runs WHERE request_id = ?",
                (req_id,),
            ).fetchone()
            if not row:
                return None
            detail = self._project_run_detail_conn(conn, row["task_ref"])
            return {
                "taskRef": row["task_ref"],
                "projectId": row["project_id"],
                "spec": _json_loads(row["spec_json"], {}),
                "detail": detail,
            }

    # ── Projects ───────────────────────────────────────────────────────────────

    def _project_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        mounts = _json_loads(row["readonly_mounts_json"], [])
        return {
            "project_id": row["project_id"],
            "id": row["project_id"],
            "name": row["name"],
            "workspace_path": row["workspace_path"],
            "repo_branch": row["repo_branch"],
            "readonlyMounts": mounts,
            "archived": bool(row["archived"]),
            "deleted": bool(row["deleted"]) if "deleted" in row.keys() else False,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_projects(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        with self._read() as conn:
            sql = "SELECT * FROM projects"
            if not include_archived:
                sql += " WHERE deleted = 0 AND archived = 0"
            else:
                sql += " WHERE deleted = 0"
            sql += " ORDER BY updated_at DESC, created_at DESC"
            return [self._project_dict(r) for r in conn.execute(sql).fetchall()]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            return self._project_dict(row) if row else None

    def create_project(
        self,
        *,
        name: str,
        workspace_path: str,
        repo_branch: str = "main",
        project_id: str = "",
        readonly_mounts: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        clean_ws = str(workspace_path or "").strip()
        if not clean_name:
            raise StoreError("project_name_required", "项目名称不能为空")
        if not clean_ws or not Path(clean_ws).is_absolute():
            raise StoreError("project_repo_invalid", "项目路径必须是绝对路径")
        pid = str(project_id or "").strip() or f"proj-{uuid.uuid4().hex[:12]}"
        mounts = self._normalize_mounts(readonly_mounts or [])
        now = utcnow()
        with self._tx() as (conn, pending):
            existing = conn.execute("SELECT project_id FROM projects WHERE project_id = ?", (pid,)).fetchone()
            if existing:
                raise StoreError("project_already_exists", f"项目已存在: {pid}", status=409)
            conn.execute(
                "INSERT INTO projects(project_id, name, workspace_path, repo_branch, readonly_mounts_json, archived, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
                (pid, clean_name, clean_ws, str(repo_branch or "main").strip() or "main", _json_dumps(mounts), now, now),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=pid, text=f"创建项目 {clean_name}")
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (pid,)).fetchone()
            return self._project_dict(row)

    def rename_project(self, project_id: str, name: str) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise StoreError("project_name_required", "项目名称不能为空")
        with self._tx() as (conn, pending):
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row or row["deleted"]:
                raise StoreError("project_not_found", "项目不存在", status=404)
            conn.execute(
                "UPDATE projects SET name = ?, updated_at = ? WHERE project_id = ?",
                (clean_name, utcnow(), project_id),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=project_id, text=f"重命名项目 {clean_name}")
            return self._project_dict(conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone())

    def archive_project(self, project_id: str) -> dict[str, Any]:
        if project_id == "proj-default":
            raise StoreError("cannot_archive_default_project", "默认项目不可归档", status=409)
        with self._tx() as (conn, pending):
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row or row["deleted"]:
                raise StoreError("project_not_found", "项目不存在", status=404)
            if row["archived"]:
                return self._project_dict(row)
            active = conn.execute(
                "SELECT task_ref FROM runs WHERE project_id = ? AND status IN ('pending_approval', 'running', 'ready_to_accept') AND deleted = 0",
                (project_id,),
            ).fetchone()
            if active:
                raise StoreError(
                    "project_has_active_tasks",
                    f"项目仍有进行中任务，暂不可归档: {active['task_ref']}",
                    status=409,
                )
            conn.execute(
                "UPDATE projects SET archived = 1, updated_at = ? WHERE project_id = ?",
                (utcnow(), project_id),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=project_id, text="已归档项目文件夹")
            return self._project_dict(conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone())

    def unarchive_project(self, project_id: str) -> dict[str, Any]:
        with self._tx() as (conn, pending):
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row or row["deleted"]:
                raise StoreError("project_not_found", "项目不存在", status=404)
            if not row["archived"]:
                return self._project_dict(row)
            conn.execute(
                "UPDATE projects SET archived = 0, updated_at = ? WHERE project_id = ?",
                (utcnow(), project_id),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=project_id, text="已恢复项目文件夹")
            return self._project_dict(conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone())

    def delete_project(self, project_id: str) -> dict[str, Any]:
        if project_id == "proj-default":
            raise StoreError("cannot_delete_default_project", "默认项目不可删除", status=409)
        with self._tx() as (conn, pending):
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row or row["deleted"]:
                raise StoreError("project_not_found", "项目不存在", status=404)
            active = conn.execute(
                "SELECT task_ref FROM runs WHERE project_id = ? AND status IN ('pending_approval', 'running', 'ready_to_accept') AND deleted = 0",
                (project_id,),
            ).fetchone()
            if active:
                raise StoreError("project_has_active_tasks", f"项目仍有进行中任务: {active['task_ref']}", status=409)
            conn.execute(
                "UPDATE projects SET deleted = 1, archived = 1, updated_at = ? WHERE project_id = ?",
                (utcnow(), project_id),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=project_id, text="已删除项目文件夹")
            return self._project_dict(conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone())

    def set_project_readonly_mounts(self, project_id: str, mounts: list[dict[str, str]]) -> list[dict[str, str]]:
        cleaned = self._normalize_mounts(mounts)
        with self._tx() as (conn, pending):
            row = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not row or row["deleted"]:
                raise StoreError("project_not_found", "项目不存在", status=404)
            conn.execute(
                "UPDATE projects SET readonly_mounts_json = ?, updated_at = ? WHERE project_id = ?",
                (_json_dumps(cleaned), utcnow(), project_id),
            )
            self._append_event(conn, pending, kind="workbench_sync", project_id=project_id, text="更新只读依赖目录配置")
        return cleaned

    @staticmethod
    def _normalize_mounts(raw_mounts: list[Any]) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        seen_targets: set[str] = set()
        for item in raw_mounts:
            if isinstance(item, str):
                target = source = item.strip()
            elif isinstance(item, dict):
                target = str(item.get("target") or "").strip()
                source = str(item.get("source") or target).strip()
            else:
                raise StoreError("invalid_readonly_mounts", "无效的挂载配置")
            if not target or not source:
                raise StoreError("invalid_readonly_mounts", "挂载目标和源路径不能为空")
            try:
                norm_t = normalize_exclusive_path(target.replace("\\", "/"))
            except ValueError as exc:
                raise StoreError("invalid_readonly_mounts", f"无效的挂载目标: {target}") from exc
            if norm_t.casefold() in seen_targets:
                raise StoreError("invalid_readonly_mounts", f"重复挂载目标: {norm_t}")
            seen_targets.add(norm_t.casefold())
            out.append({"target": norm_t, "source": source})
        return out

    # ── Runs & Tasks (DAG + exclusive_paths) ───────────────────────────────────

    def _validate_dag_and_paths(
        self,
        cards: list[dict[str, Any]],
        *,
        is_bakeoff: bool = False,
        bakeoff_lead_role: str = "codex",
        allow_empty_paths: bool = False,
        allow_overlapping_paths: bool = False,
    ) -> list[dict[str, Any]]:
        if not isinstance(cards, list) or not cards:
            raise StoreError("invalid_cards", "至少需要 1 张工作卡")
        normalized: list[dict[str, Any]] = []
        ids: list[str] = []
        id_set: set[str] = set()
        for idx, raw in enumerate(cards):
            if not isinstance(raw, dict):
                raise StoreError("invalid_cards", f"第 {idx + 1} 张卡格式无效")
            cid = str(raw.get("cardId") or raw.get("id") or f"card-{idx + 1}").strip()
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", cid) or cid in id_set:
                raise StoreError("invalid_card_id", f"无效或重复的 cardId: {cid}")
            id_set.add(cid)
            ids.append(cid)
            title = str(raw.get("title") or cid).strip()[:160]
            summary = str(raw.get("summary") or raw.get("prompt") or title).strip()
            raw_paths = raw.get("paths") or raw.get("exclusivePaths") or []
            if not isinstance(raw_paths, list) or (not raw_paths and not allow_empty_paths):
                raise StoreError("invalid_cli_write_paths", f"卡片 {cid} 必须声明至少一个写域路径 (paths)")
            norm_paths = [_normalize_card_path(p) for p in raw_paths]
            active_roles = _active_roles()
            raw_eligible = raw.get("eligibleRoles")
            if raw_eligible is None or raw_eligible == []:
                if not active_roles:
                    err_code = "invalid_bakeoff_participants" if is_bakeoff else "invalid_eligible_roles"
                    raise StoreError(err_code, "当前没有已启用的执行角色", status=400)
                eligible = list(active_roles)
            else:
                if not isinstance(raw_eligible, list):
                    err_code = "invalid_bakeoff_participants" if is_bakeoff else "invalid_eligible_roles"
                    raise StoreError(err_code, f"卡片 {cid} 的 eligibleRoles 必须为角色数组", status=400)
                parsed_req: list[str] = []
                for item in raw_eligible:
                    if not isinstance(item, str) or not item.strip():
                        err_code = "invalid_bakeoff_participants" if is_bakeoff else "invalid_eligible_roles"
                        raise StoreError(
                            err_code,
                            f"卡片 {cid} 的 eligibleRoles 包含无效项",
                            status=400,
                            details={"cardId": cid},
                        )
                    parsed_req.append(item.strip().lower())
                allowed_explicit_roles = set(active_roles) | set(_pull_worker_roles())
                invalid_req = [r for r in parsed_req if r not in allowed_explicit_roles]
                if invalid_req:
                    err_code = "invalid_bakeoff_participants" if is_bakeoff else "invalid_eligible_roles"
                    raise StoreError(
                        err_code,
                        f"卡片 {cid} 包含无效或已禁用的执行角色: {', '.join(dict.fromkeys(invalid_req))}",
                        status=400,
                        details={"cardId": cid, "invalidRoles": list(dict.fromkeys(invalid_req))},
                    )
                eligible = list(dict.fromkeys(parsed_req))
            deps = [str(d).strip() for d in (raw.get("dependsOn") or []) if str(d).strip()]
            v_cmds = raw["verifyCommands"] if "verifyCommands" in raw else []
            try:
                v_cmds = validate_verify_commands(v_cmds)
            except ValueError as exc:
                raise StoreError(
                    "invalid_cli_card_verify_commands",
                    f"卡片 {cid} 的 verifyCommands 配置无效: {exc}",
                    details={"cardId": cid, "allowedExecutables": sorted(ALLOWED_VERIFY_EXECUTABLES)},
                ) from exc
            v_py = raw.get("verifyPythonPath") or []
            if isinstance(v_py, str):
                v_py = [v_py]
            timeout_s = max(60, min(3600, int(raw.get("timeoutSeconds") or 1200)))
            max_att = max(1, min(4, int(raw.get("maxAttempts") or 2)))
            normalized.append({
                "cardId": cid,
                "ordinal": idx,
                "title": title,
                "summary": summary,
                "paths": norm_paths,
                "dependsOn": deps,
                "eligibleRoles": eligible,
                "verifyCommands": v_cmds,
                "verifyPythonPath": [str(x).strip() for x in v_py if str(x).strip()],
                "modelOverrides": dict(raw.get("modelOverrides") or {}),
                "effortOverrides": dict(raw.get("effortOverrides") or {}),
                "timeoutSeconds": timeout_s,
                "maxAttempts": max_att,
            })

        if is_bakeoff:
            self._validate_bakeoff_cards(normalized, lead_role=bakeoff_lead_role)

        # Check dependsOn references + cycle detection (Kahn's algorithm)
        indeg: dict[str, int] = {c["cardId"]: 0 for c in normalized}
        adj: dict[str, list[str]] = {c["cardId"]: [] for c in normalized}
        for c in normalized:
            for dep in c["dependsOn"]:
                if dep not in id_set or dep == c["cardId"]:
                    raise StoreError("invalid_cli_card_depends_on", f"卡片 {c['cardId']} 依赖无效: {dep}")
                adj[dep].append(c["cardId"])
                indeg[c["cardId"]] += 1
        queue = [cid for cid in ids if indeg[cid] == 0]
        visited = 0
        while queue:
            cur = queue.pop(0)
            visited += 1
            for nxt in adj[cur]:
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    queue.append(nxt)
        if visited != len(normalized):
            raise StoreError("invalid_cli_card_depends_on_cycle", "卡片 dependsOn 存在循环依赖")

        # Check non-dependent cards do not have overlapping exclusive_paths
        ancestors: dict[str, set[str]] = {}
        for cid in ids:
            seen: set[str] = set()
            stack = list(next(c["dependsOn"] for c in normalized if c["cardId"] == cid))
            while stack:
                d = stack.pop()
                if d not in seen:
                    seen.add(d)
                    stack.extend(next(c["dependsOn"] for c in normalized if c["cardId"] == d))
            ancestors[cid] = seen

        if not allow_overlapping_paths:
            for i in range(len(normalized)):
                for j in range(i + 1, len(normalized)):
                    a, b = normalized[i], normalized[j]
                    if a["cardId"] in ancestors[b["cardId"]] or b["cardId"] in ancestors[a["cardId"]]:
                        continue  # serialized via dependsOn — allowed to touch overlapping files
                    if _path_lists_overlap(a["paths"], b["paths"]):
                        raise StoreError(
                            "cli_write_paths_overlap",
                        f"并发卡片 {a['cardId']} 与 {b['cardId']} 的 paths 存在重叠，请拆分路径或声明 dependsOn",
                        status=409,
                        details={"cards": [a["cardId"], b["cardId"]]},
                    )
        return normalized

    def _validate_bakeoff_cards(
        self,
        norm_cards: list[dict[str, Any]],
        *,
        lead_role: str = "codex",
    ) -> dict[str, Any]:
        """Validate strict cross-role independence, non-overlapping paths, and zero dependencies for bakeoff runs."""
        eff_lead = str(lead_role or "codex").strip().lower()
        allowed_roles = set(_active_roles()) | set(_pull_worker_roles())
        if len(norm_cards) < 2:
            raise StoreError("bakeoff_requires_at_least_two_participants", "多端比稿至少需要 2 个参与端", status=400)
        participants: list[str] = []
        proposal_paths: dict[str, list[str]] = {}
        for c in norm_cards:
            if c["dependsOn"]:
                raise StoreError(
                    "invalid_bakeoff_dependencies",
                    f"比稿卡片 {c['cardId']} 必须相互独立，禁止声明 dependsOn 依赖",
                    status=400,
                    details={"cardId": c["cardId"], "dependsOn": c["dependsOn"]},
                )
            if not c["paths"] or any(p == "*" for p in c["paths"]):
                raise StoreError("invalid_bakeoff_paths", "比稿任务每个参与端必须声明独立的提案文件路径", status=400)
            c_roles = c.get("eligibleRoles") or []
            if len(c_roles) != 1:
                raise StoreError("invalid_bakeoff_participants", "比稿任务每张卡必须对应唯一且受支持的执行端", status=400)
            r0 = str(c_roles[0]).strip().lower()
            if r0 not in allowed_roles or r0 == eff_lead or r0 in participants:
                raise StoreError("invalid_bakeoff_participants", f"无效或重复的比稿参与端: {r0}", status=400)
            participants.append(r0)
            proposal_paths[r0] = list(c["paths"])
        if len(participants) < 2:
            raise StoreError("bakeoff_requires_at_least_two_participants", "多端比稿至少需要 2 个不同的参与端", status=400)
        for i in range(len(norm_cards)):
            for j in range(i + 1, len(norm_cards)):
                if _path_lists_overlap(norm_cards[i]["paths"], norm_cards[j]["paths"]):
                    raise StoreError(
                        "bakeoff_write_paths_overlap",
                        f"比稿卡片 {norm_cards[i]['cardId']} 与 {norm_cards[j]['cardId']} 的提案路径存在重叠",
                        status=409,
                        details={"cards": [norm_cards[i]["cardId"], norm_cards[j]["cardId"]]},
                    )
        return {
            "enabled": True,
            "participants": participants,
            "proposalPaths": proposal_paths,
        }

    @staticmethod
    def _normalize_spec_decisions(
        raw_decisions: Any,
        *,
        valid_card_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Validate & normalize `spec.decisions`: unique decisionId, non-empty valid options, valid cardIds."""
        if raw_decisions is None:
            return []
        if not isinstance(raw_decisions, list):
            raise StoreError("invalid_decisions", "decisions 必须为数组", status=400)
        out: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for idx, item in enumerate(raw_decisions):
            if not isinstance(item, dict):
                raise StoreError("invalid_decisions", f"第 {idx + 1} 项决定格式无效", status=400)
            did = str(item.get("decisionId") or item.get("id") or f"dec-{idx + 1}").strip()
            if not did or did.startswith("approval:"):
                raise StoreError("invalid_decision_id", f"无效的决定标识: {did}", status=400)
            if did in seen_ids:
                raise StoreError("duplicate_decision_id", f"存在重复的决定标识: {did}", status=400)
            seen_ids.add(did)
            raw_opts = item.get("options")
            if not isinstance(raw_opts, list) or len(raw_opts) == 0:
                raise StoreError("invalid_decision_options", f"决定 {did} 必须包含至少一个有效选项", status=400)
            norm_opts: list[dict[str, Any]] = []
            seen_opt_ids: set[str] = set()
            for raw_opt in raw_opts:
                if isinstance(raw_opt, str):
                    oid = raw_opt.strip()
                    olabel = oid
                    oimpact = ""
                    oreason = ""
                    oevid: list[Any] = []
                elif isinstance(raw_opt, dict):
                    oid = str(raw_opt.get("id") or raw_opt.get("label") or "").strip()
                    olabel = str(raw_opt.get("label") or oid).strip()
                    oimpact = str(raw_opt.get("impact") or "").strip()
                    oreason = str(raw_opt.get("reason") or raw_opt.get("rationale") or "").strip()
                    oevid = list(raw_opt.get("evidenceRefs") or []) if isinstance(raw_opt.get("evidenceRefs"), list) else []
                else:
                    raise StoreError("invalid_decision_options", f"决定 {did} 含无效选项格式", status=400)
                if not oid or oid in seen_opt_ids:
                    raise StoreError("invalid_decision_options", f"决定 {did} 含空选项或重复选项 ID: {oid}", status=400)
                seen_opt_ids.add(oid)
                norm_opts.append({
                    "id": oid,
                    "label": olabel,
                    **({"impact": oimpact} if oimpact else {}),
                    **({"reason": oreason} if oreason else {}),
                    **({"evidenceRefs": oevid} if oevid else {}),
                })
            rec_opt = str(item.get("recommendedOption") or "").strip()
            if rec_opt and rec_opt not in seen_opt_ids:
                raise StoreError("invalid_decision_options", f"决定 {did} 的推荐选项 {rec_opt} 不在选项列表内", status=400)
            raw_cids = (
                item["cardIds"] if "cardIds" in item
                else (item["blocksCards"] if "blocksCards" in item
                else ([item["cardId"]] if "cardId" in item and item["cardId"] is not None else []))
            )
            if raw_cids is None:
                raw_cids = []
            if not isinstance(raw_cids, list):
                raise StoreError("invalid_decision_target_card", f"决定 {did} 的 cardIds 必须是数组", status=400)
            card_ids: list[str] = []
            for raw_c in raw_cids:
                if not isinstance(raw_c, str) or not raw_c.strip():
                    raise StoreError("invalid_decision_target_card", f"决定 {did} 含无效目标卡片标识", status=400)
                cid_clean = raw_c.strip()
                if valid_card_ids is not None and cid_clean not in valid_card_ids:
                    raise StoreError(
                        "invalid_decision_target_card",
                        f"决定 {did} 引用了不存在的卡片: {cid_clean}",
                        status=400,
                        details={"decisionId": did, "invalidCardId": cid_clean, "validCardIds": sorted(valid_card_ids)},
                    )
                if cid_clean not in card_ids:
                    card_ids.append(cid_clean)
            if "blocking" in item and not isinstance(item.get("blocking"), bool):
                raise StoreError("invalid_decisions", f"决定 {did} 的 blocking 字段必须是布尔值", status=400)
            out.append({
                "decisionId": did,
                "title": str(item.get("title") or "待确认决定").strip()[:200],
                "impact": str(item.get("impact") or "").strip()[:500],
                "reason": str(item.get("reason") or item.get("rationale") or "").strip()[:500],
                "options": norm_opts,
                "recommendedOption": rec_opt,
                "blocking": False if item.get("blocking") is False else True,
                "cardIds": card_ids,
                "evidenceRefs": list(item.get("evidenceRefs") or []) if isinstance(item.get("evidenceRefs"), list) else [],
            })
        return out

    def _decisions_state_conn(
        self,
        conn: sqlite3.Connection,
        run_row: sqlite3.Row,
        *,
        card_id: str = "",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return `(pending_blocking_decisions, confirmed_decisions)` for `run_row` (optionally scoped to `card_id`)."""
        spec_obj = _json_loads(run_row["spec_json"], {})
        if not isinstance(spec_obj, dict):
            return [], []
        raw_decs = spec_obj.get("decisions")
        if not isinstance(raw_decs, list) or not raw_decs:
            return [], []
        conf_rows = conn.execute(
            "SELECT ts, meta_json FROM events WHERE task_ref = ? AND kind = 'decision_confirmed' ORDER BY seq ASC",
            (run_row["task_ref"],),
        ).fetchall()
        confirmed_map: dict[str, dict[str, Any]] = {}
        for cr in conf_rows:
            m = _json_loads(cr["meta_json"], {})
            if isinstance(m, dict) and m.get("decisionId"):
                confirmed_map[str(m["decisionId"])] = {
                    "selectedOption": str(m.get("selectedOption") or ""),
                    "issueVersion": int(m.get("issueVersion") or run_row["issue_version"] or 1),
                    "confirmedAt": cr["ts"],
                    "note": str(m.get("note") or ""),
                }
        pending_blocking: list[dict[str, Any]] = []
        confirmed_out: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_decs):
            if not isinstance(item, dict):
                continue
            did = str(item.get("decisionId") or item.get("id") or f"dec-{idx + 1}").strip()
            cids = [str(c).strip() for c in (item.get("cardIds") or item.get("blocksCards") or []) if str(c).strip()]
            applies = (not card_id) or (not cids) or (card_id in cids)
            conf = confirmed_map.get(did)
            if conf:
                if applies:
                    # Resolve human label if available
                    sel_label = conf["selectedOption"]
                    for o in (item.get("options") or []):
                        if isinstance(o, dict) and str(o.get("id") or "") == conf["selectedOption"]:
                            sel_label = str(o.get("label") or sel_label)
                            break
                    confirmed_out.append({
                        "decisionId": did,
                        "title": str(item.get("title") or did),
                        "selectedOption": conf["selectedOption"],
                        "selectedLabel": sel_label,
                        "issueVersion": conf["issueVersion"],
                        "note": conf["note"],
                    })
            elif item.get("blocking") is not False and applies:
                pending_blocking.append({
                    "decisionId": did,
                    "title": str(item.get("title") or did),
                    "cardIds": cids,
                })
        return pending_blocking, confirmed_out

    def create_run(
        self,
        *,
        project_id: str,
        title: str,
        scope: str = "",
        lead_role: str = "codex",
        base_commit: str = "",
        cards: list[dict[str, Any]],
        request_id: str = "",
        approval_mode: str | None = None,
        allow_partial: bool = True,
        spec: dict[str, Any] | None = None,
        model_overrides: dict[str, str] | None = None,
        effort_overrides: dict[str, str] | None = None,
        discussion_ids: Iterable[str] | None = None,
        expected_discussion_seq: int | None = None,
        blueprint_ref: dict[str, Any] | None = None,
        artifact_type: str | None = None,
        artifact_spec: dict[str, Any] | None = None,
        notify_config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raw_atype = artifact_type if artifact_type is not None else (
            spec.get("artifactType") if isinstance(spec, dict) else "code"
        )
        eff_artifact_type = normalize_artifact_type(raw_atype)
        eff_artifact_spec = dict(artifact_spec or (spec.get("artifactSpec") if isinstance(spec, dict) and isinstance(spec.get("artifactSpec"), dict) else {}))
        is_bakeoff = isinstance(spec, dict) and (
            str(spec.get("taskKind") or "").strip().lower() == "bakeoff"
            or (isinstance(spec.get("bakeoff"), dict) and spec["bakeoff"].get("enabled") is True)
        )
        norm_cards = self._validate_dag_and_paths(
            cards,
            is_bakeoff=is_bakeoff,
            bakeoff_lead_role=lead_role,
            allow_empty_paths=(not requires_git_workspace(eff_artifact_type) and not is_bakeoff),
            allow_overlapping_paths=(eff_artifact_type in ("consult", "research") and not is_bakeoff),
        )
        if isinstance(spec, dict) and "decisions" in spec and spec.get("decisions") is not None:
            valid_cids = {str(c["cardId"]) for c in norm_cards}
            norm_decs = self._normalize_spec_decisions(spec.get("decisions"), valid_card_ids=valid_cids)
            spec = {**spec, "decisions": norm_decs}
        if is_bakeoff:
            validated_bakeoff = self._validate_bakeoff_cards(norm_cards, lead_role=lead_role)
            spec = {**(spec or {}), "taskKind": "bakeoff", "bakeoff": validated_bakeoff}
        top_models = dict(model_overrides or {})
        top_efforts = dict(effort_overrides or {})
        if top_models or top_efforts:
            for c in norm_cards:
                c["modelOverrides"] = {**top_models, **c["modelOverrides"]}
                c["effortOverrides"] = {**top_efforts, **c["effortOverrides"]}
        req_id = str(request_id or "").strip() or f"start-{uuid.uuid4().hex}"
        run_id = uuid.uuid4().hex
        task_ref = _new_ref("TASK", 8)
        now = utcnow()
        raw_policy = approval_mode if (approval_mode is not None and str(approval_mode).strip()) else (
            self.get_setting("approval_policy", "auto") or "auto"
        )
        policy = str(raw_policy).strip().lower()
        if policy == "default":
            policy = "auto"
        if policy not in ("auto", "strict", "turbo"):
            raise StoreError("invalid_policy", f"无效的审批策略: {raw_policy}")
        initial_status = "pending_approval" if policy == "strict" else "running"

        with self._tx() as (conn, pending):
            proj = conn.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,)).fetchone()
            if not proj or proj["deleted"]:
                raise StoreError("project_not_found", f"项目不存在: {project_id}", status=404)
            if proj["archived"]:
                raise StoreError("project_archived", "项目已归档，请先在「任务管理」中恢复后再操作", status=409)

            # Idempotent replay on identical request_id (scoped to same project & blueprint version)
            existing = conn.execute(
                "SELECT task_ref, project_id, spec_json FROM runs WHERE request_id = ?",
                (req_id,),
            ).fetchone()
            if existing:
                if str(existing["project_id"]) != str(project_id):
                    raise StoreError("request_id_conflict", "request_id 已被其他项目占用", status=409)
                if blueprint_ref:
                    ex_spec = _json_loads(existing["spec_json"], {})
                    if not isinstance(ex_spec, dict) or (
                        str(ex_spec.get("blueprintId") or "") != str(blueprint_ref.get("blueprintId") or "")
                        or ex_spec.get("blueprintRevision") != blueprint_ref.get("expectedRevision")
                        or str(ex_spec.get("blueprintDigest") or "").lower() != str(blueprint_ref.get("blueprintDigest") or "").lower()
                    ):
                        raise StoreError("request_id_conflict", "request_id 对应的蓝图版本不一致", status=409)
                return self._project_run_detail_conn(conn, existing["task_ref"])

            # Atomic discussion lock, project ownership & stateSeq freshness check in the same write transaction
            if discussion_ids:
                self._assert_discussion_unlocked_conn(
                    conn, project_id, discussion_ids, expected_state_seq=expected_discussion_seq,
                )

            # Atomic blueprint project ownership, revision & digest freshness check in the same write transaction
            if blueprint_ref:
                self._assert_blueprint_matches_conn(
                    conn,
                    project_id=project_id,
                    blueprint_id=str(blueprint_ref.get("blueprintId") or ""),
                    expected_revision=blueprint_ref.get("expectedRevision"),
                    blueprint_digest=str(blueprint_ref.get("blueprintDigest") or ""),
                )

            # Cross-run exclusive_paths conflict check (includes unmerged passed cards in ready_to_accept/running).
            # Non-bakeoff consult/research runs are strictly read-only focus hints and never block or get blocked by paths.
            new_is_readonly = eff_artifact_type in ("consult", "research") and not is_bakeoff
            if not new_is_readonly:
                active_tasks = conn.execute(
                    "SELECT r.task_ref, r.artifact_type, r.spec_json, t.card_id, t.paths_json FROM tasks t JOIN runs r ON r.run_id = t.run_id "
                    "WHERE r.project_id = ? AND r.status IN ('pending_approval','running','ready_to_accept') AND r.deleted = 0 "
                    "AND t.status IN ('queued','running','verifying','passed')",
                    (project_id,),
                ).fetchall()
                new_all_paths = [p for c in norm_cards for p in c["paths"]]
                for at in active_tasks:
                    at_spec = _json_loads(at["spec_json"], {})
                    at_is_bakeoff = isinstance(at_spec, dict) and (
                        str(at_spec.get("taskKind") or "").strip().lower() == "bakeoff"
                        or (isinstance(at_spec.get("bakeoff"), dict) and at_spec["bakeoff"].get("enabled") is True)
                    )
                    at_is_readonly = (
                        normalize_artifact_type(at["artifact_type"]) in ("consult", "research")
                        and not at_is_bakeoff
                    )
                    if at_is_readonly:
                        continue
                    other_paths = _json_loads(at["paths_json"], [])
                    if _path_lists_overlap(new_all_paths, other_paths):
                        raise StoreError(
                            "active_write_paths_conflict",
                            f"与在跑/待验收任务 {at['task_ref']} ({at['card_id']}) 存在写域冲突",
                            status=409,
                            details={"conflictingTaskRefs": [at["task_ref"]], "cardId": at["card_id"]},
                        )

            conn.execute(
                "INSERT INTO runs(run_id, task_ref, request_id, project_id, title, scope, lead_role, base_commit, "
                "approval_mode, allow_partial, status, archived, deleted, spec_json, artifact_type, artifact_spec_json, "
                "acceptance_evidence_json, issue_version, notify_config_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, '{}', 1, ?, ?, ?)",
                (
                    run_id, task_ref, req_id, project_id, str(title or task_ref).strip()[:160],
                    str(scope or "").strip(), str(lead_role or "codex").strip().lower(),
                    str(base_commit or "").strip(), policy, 1 if allow_partial else 0,
                    initial_status, _json_dumps(spec or {}), eff_artifact_type, _json_dumps(eff_artifact_spec),
                    _json_dumps(dict(notify_config or {})), now, now,
                ),
            )
            for c in norm_cards:
                conn.execute(
                    "INSERT INTO tasks(run_id, card_id, ordinal, title, summary, paths_json, depends_on_json, "
                    "eligible_roles_json, excluded_roles_json, verify_commands_json, verify_python_path_json, "
                    "model_overrides_json, effort_overrides_json, timeout_seconds, max_attempts, infra_retries, "
                    "status, attempt, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, 0, 'queued', 0, ?)",
                    (
                        run_id, c["cardId"], c["ordinal"], c["title"], c["summary"],
                        _json_dumps(c["paths"]), _json_dumps(c["dependsOn"]),
                        _json_dumps(c["eligibleRoles"]), _json_dumps(c["verifyCommands"]),
                        _json_dumps(c["verifyPythonPath"]), _json_dumps(c["modelOverrides"]),
                        _json_dumps(c["effortOverrides"]), c["timeoutSeconds"], c["maxAttempts"], now,
                    ),
                )
            conn.execute(
                "INSERT INTO approvals(request_id, task_ref, project_id, kind, title, outcome, summary, payload_json, created_at, decided_at) "
                "VALUES (?, ?, ?, 'dispatch', ?, ?, ?, '{}', ?, ?)",
                (
                    req_id, task_ref, project_id, str(title or task_ref)[:160],
                    "queued" if initial_status == "pending_approval" else "approved",
                    f"{len(norm_cards)} 张工作卡", now,
                    None if initial_status == "pending_approval" else now,
                ),
            )
            if blueprint_ref:
                cur_bp_lock = conn.execute(
                    "UPDATE blueprints SET committed_task_ref = ?, updated_at = ? "
                    "WHERE blueprint_id = ? AND committed_task_ref = ''",
                    (task_ref, now, str(blueprint_ref.get("blueprintId") or "")),
                )
                if cur_bp_lock.rowcount != 1:
                    raise StoreError("blueprint_already_submitted", "该蓝图已提交，无法重复创建任务", status=409)
            conn.execute("UPDATE projects SET updated_at = ? WHERE project_id = ?", (now, project_id))
            self._append_event(
                conn, pending,
                kind="lead_plan", project_id=project_id, task_ref=task_ref,
                sender_role=lead_role, text=f"已创建任务 {task_ref}（{len(norm_cards)} 张卡）",
                meta={"requestId": req_id, "status": initial_status, "cardCount": len(norm_cards)},
            )
            return self._project_run_detail_conn(conn, task_ref)

    def approve_run(self, ref: str, *, expected_status: str | None = None) -> dict[str, Any]:
        now = utcnow()
        with self._tx() as (conn, pending):
            row = self._resolve_run_row(conn, ref)
            if not row:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            if expected_status is not None and row["status"] != expected_status:
                raise StoreError(
                    "invalid_run_state",
                    f"任务当前状态 {row['status']} 与预期 {expected_status} 不符",
                    status=409,
                )
            if row["status"] == "pending_approval":
                conn.execute("UPDATE runs SET status = 'running', updated_at = ? WHERE run_id = ?", (now, row["run_id"]))
                if row["request_id"]:
                    conn.execute(
                        "UPDATE approvals SET outcome = 'approved', decided_at = ? WHERE request_id = ?",
                        (now, row["request_id"]),
                    )
                self._append_event(
                    conn, pending,
                    kind="approval_decided", project_id=row["project_id"], task_ref=row["task_ref"],
                    text="已批准开工", meta={"decision": "approved", "outcome": "approved"},
                )
            return self._project_run_detail_conn(conn, row["task_ref"])

    # ── Dispatch lifecycle (Single-Transaction State Machine) ──────────────────

    def _card_inherits_isolated_verify_conn(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        task: sqlite3.Row,
        *,
        task_by_id: dict[str, sqlite3.Row],
    ) -> bool:
        if not REMOTE_ISOLATED_VERIFY_ROLES:
            return False
        iso_roles = tuple(sorted(REMOTE_ISOLATED_VERIFY_ROLES))
        placeholders = ",".join("?" for _ in iso_roles)
        deps = _json_loads(task["depends_on_json"], [])
        upstream_cids: set[str] = set()
        stack_deps = list(deps)
        while stack_deps:
            d_cid = str(stack_deps.pop())
            if d_cid in upstream_cids:
                continue
            upstream_cids.add(d_cid)
            t_row = task_by_id.get(d_cid)
            if t_row is not None:
                stack_deps.extend(_json_loads(t_row["depends_on_json"], []))
        if upstream_cids:
            up_list = tuple(sorted(upstream_cids))
            up_ph = ",".join("?" for _ in up_list)
            hit_up = conn.execute(
                f"SELECT 1 FROM dispatches WHERE run_id = ? AND card_id IN ({up_ph}) "
                f"AND role IN ({placeholders}) AND (status = 'passed' OR COALESCE(commit_sha, '') != '') LIMIT 1",
                (run_id, *up_list, *iso_roles),
            ).fetchone()
            if hit_up is not None:
                return True
        hit_self = conn.execute(
            f"SELECT 1 FROM dispatches WHERE run_id = ? AND card_id = ? "
            f"AND role IN ({placeholders}) AND (COALESCE(commit_sha, '') != '' OR COALESCE(worktree_path, '') != '') LIMIT 1",
            (run_id, task["card_id"], *iso_roles),
        ).fetchone()
        return hit_self is not None

    def list_claimable_ready_candidates(
        self,
        *,
        available_roles: set[str],
        per_role_concurrency: int = DEFAULT_PER_ROLE_CONCURRENCY,
        max_concurrency: int | None = None,
        extra_active_dispatches: dict[str, str] | None = None,
        exclude_artifact_types: Any = None,
        per_project_concurrency: int | None = None,
        max_active_projects: int | None = None,
        exclude_global_cap_roles: set[str] | frozenset[str] | None = None,
        skip_card_keys: set[tuple[str, str]] | frozenset[tuple[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        """Read-only queue-ordered list of claimable ready candidates for pre-claim admission probing."""
        if not available_roles:
            return []
        excluded_global = {
            str(item).strip().lower()
            for item in (exclude_global_cap_roles or ())
            if str(item or "").strip()
        }
        excluded_artifacts = {
            normalize_artifact_type(a)
            for a in (exclude_artifact_types or ())
            if str(a or "").strip()
        }
        proj_cap = max(1, int(per_project_concurrency)) if per_project_concurrency is not None else None
        active_proj_cap = max(1, int(max_active_projects)) if max_active_projects is not None else None
        skip_keys = {(str(rid), str(cid)) for (rid, cid) in (skip_card_keys or ())}
        with self._read() as conn:
            active_rows = conn.execute(
                "SELECT d.dispatch_id, d.role, d.status, d.reason_code, d.proc_meta_json, d.pid, d.pgid, "
                "r.project_id "
                "FROM dispatches d "
                "JOIN runs r ON r.run_id = d.run_id "
                "WHERE d.status IN ('running','verifying') "
                f"   OR (d.status IN ('cancelled','failed') AND {self._drain_held_sql_predicate('d.')})"
            ).fetchall()
            counted_ids: set[str] = set()
            global_counted_ids: set[str] = set()
            role_active_counts: dict[str, int] = {}
            role_proj_counts: dict[str, dict[str, int]] = {}
            for r in active_rows:
                did = str(r["dispatch_id"])
                if did in counted_ids:
                    continue
                if r["status"] in ("cancelled", "failed") and not self._is_dispatch_drain_held(r):
                    continue
                counted_ids.add(did)
                role = str(r["role"])
                if role.strip().lower() not in excluded_global:
                    global_counted_ids.add(did)
                role_active_counts[role] = role_active_counts.get(role, 0) + 1
                proj_id = str(r["project_id"] or "")
                if proj_id:
                    by_proj = role_proj_counts.setdefault(role, {})
                    by_proj[proj_id] = by_proj.get(proj_id, 0) + 1
            for did_raw, role_raw in (extra_active_dispatches or {}).items():
                did = str(did_raw)
                role = str(role_raw)
                if not did or not role or did in counted_ids:
                    continue
                counted_ids.add(did)
                if role.strip().lower() not in excluded_global:
                    global_counted_ids.add(did)
                role_active_counts[role] = role_active_counts.get(role, 0) + 1
                if proj_cap is not None or active_proj_cap is not None:
                    extra_proj_row = conn.execute(
                        "SELECT r.project_id FROM dispatches d JOIN runs r ON r.run_id = d.run_id "
                        "WHERE d.dispatch_id = ?",
                        (did,),
                    ).fetchone()
                    if extra_proj_row and extra_proj_row["project_id"]:
                        proj_id = str(extra_proj_row["project_id"])
                        by_proj = role_proj_counts.setdefault(role, {})
                        by_proj[proj_id] = by_proj.get(proj_id, 0) + 1

            if max_concurrency is not None and len(global_counted_ids) >= max(1, int(max_concurrency)):
                return []
            role_limit = max(1, int(per_role_concurrency))
            free_roles = {
                r for r in available_roles
                if role_active_counts.get(r, 0) < role_limit
            }
            if not free_roles:
                return []

            def _role_allowed_for_project(role_name: str, project_id: str) -> bool:
                by_proj = role_proj_counts.get(role_name) or {}
                cur_in_proj = int(by_proj.get(project_id, 0) or 0)
                if proj_cap is not None and cur_in_proj >= proj_cap:
                    return False
                if active_proj_cap is not None and cur_in_proj <= 0:
                    active_proj_num = sum(1 for cnt in by_proj.values() if int(cnt or 0) > 0)
                    if active_proj_num >= active_proj_cap:
                        return False
                return True

            running_runs = list(conn.execute(
                "SELECT * FROM runs WHERE status = 'running' AND deleted = 0 ORDER BY created_at ASC, rowid ASC"
            ).fetchall())
            if (proj_cap is not None or active_proj_cap is not None) and len(available_roles) == 1:
                sole_role = next(iter(available_roles))
                sole_by_proj = role_proj_counts.get(sole_role) or {}
                running_runs.sort(
                    key=lambda r: (
                        int(sole_by_proj.get(str(r["project_id"]), 0) or 0),
                        str(r["created_at"]),
                    )
                )

            out: list[dict[str, Any]] = []
            for run in running_runs:
                run_artifact_type = normalize_artifact_type(
                    run["artifact_type"] if "artifact_type" in run.keys() else "code"
                )
                if excluded_artifacts and run_artifact_type in excluded_artifacts:
                    continue
                run_project_id = str(run["project_id"] or "")
                if (proj_cap is not None or active_proj_cap is not None) and not any(
                    _role_allowed_for_project(r, run_project_id) for r in free_roles
                ):
                    continue
                run_id = run["run_id"]
                all_tasks = conn.execute(
                    "SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)
                ).fetchall()
                status_by_id = {t["card_id"]: t["status"] for t in all_tasks}
                task_by_id = {t["card_id"]: t for t in all_tasks}
                run_held_rows = conn.execute(
                    "SELECT card_id, status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
                    f"WHERE run_id = ? AND {self._drain_held_sql_predicate()}",
                    (run_id,),
                ).fetchall()
                held_card_ids = {str(hr["card_id"]) for hr in run_held_rows if self._is_dispatch_drain_held(hr)}

                for task in all_tasks:
                    if task["status"] != "queued":
                        continue
                    task_cid = str(task["card_id"])
                    if skip_keys and (str(run_id), task_cid) in skip_keys:
                        continue
                    pending_decs_for_card, _ = self._decisions_state_conn(
                        conn, run, card_id=task_cid,
                    )
                    if pending_decs_for_card:
                        continue
                    if held_card_ids:
                        dep_cids = {str(dr["card_id"]) for dr in self._collect_transitive_dependents(all_tasks, {task_cid})}
                        if task_cid in held_card_ids or (dep_cids & held_card_ids):
                            continue
                    deps = _json_loads(task["depends_on_json"], [])
                    if any(status_by_id.get(d) != "passed" for d in deps):
                        continue
                    eligible = _json_loads(task["eligible_roles_json"], list(_active_roles()))
                    excluded = set(_json_loads(task["excluded_roles_json"], []))
                    candidates = [
                        r for r in eligible
                        if r in free_roles
                        and r not in excluded
                        and _role_allowed_for_project(r, run_project_id)
                    ]
                    if not candidates:
                        continue
                    failed_roles = {
                        d["role"]
                        for d in conn.execute(
                            "SELECT role FROM dispatches WHERE run_id = ? AND card_id = ? "
                            "AND status = 'failed' AND COALESCE(reason_code, '') != 'headless_runner_interrupted'",
                            (run_id, task["card_id"]),
                        ).fetchall()
                    }
                    fresh_candidates = [r for r in candidates if r not in failed_roles]
                    if fresh_candidates:
                        pool_candidates = fresh_candidates
                    else:
                        has_busy_fresh = any(
                            r in available_roles and r not in excluded and r not in failed_roles
                            for r in eligible
                        )
                        if has_busy_fresh:
                            continue
                        pool_candidates = candidates
                    inherited_isolated = (
                        run_artifact_type == "code"
                        and self._card_inherits_isolated_verify_conn(conn, run_id, task, task_by_id=task_by_id)
                    )
                    if run_artifact_type == "code":
                        isolated_roles = [
                            r for r in pool_candidates
                            if (r in REMOTE_ISOLATED_VERIFY_ROLES) or inherited_isolated
                        ]
                        non_isolated_roles = [
                            r for r in pool_candidates
                            if not ((r in REMOTE_ISOLATED_VERIFY_ROLES) or inherited_isolated)
                        ]
                    else:
                        isolated_roles = []
                        non_isolated_roles = list(pool_candidates)
                    out.append({
                        "runId": str(run_id),
                        "cardId": task_cid,
                        "artifactType": run_artifact_type,
                        "verifyCommands": _json_loads(task["verify_commands_json"], []),
                        "isolatedRoles": isolated_roles,
                        "nonIsolatedRoles": non_isolated_roles,
                        "inheritedIsolated": bool(inherited_isolated),
                    })
            return out

    def claim_next_dispatch(
        self,
        *,
        available_roles: set[str],
        role_priority: Callable[[str], tuple[Any, ...]] | None = None,
        incarnation_id: str = "",
        tx_fence: Callable[[], Any] | None = None,
        per_role_concurrency: int = DEFAULT_PER_ROLE_CONCURRENCY,
        max_concurrency: int | None = None,
        extra_active_dispatches: dict[str, str] | None = None,
        exclude_artifact_types: Any = None,
        per_project_concurrency: int | None = None,
        max_active_projects: int | None = None,
        exclude_global_cap_roles: set[str] | frozenset[str] | None = None,
        card_filter: Callable[[sqlite3.Row, sqlite3.Row], bool] | None = None,
        isolated_verify_filter: Callable[[sqlite3.Row, sqlite3.Row], bool] | None = None,
    ) -> dict[str, Any] | None:
        """Atomically pick one ready DAG task and the least-active eligible role."""
        now = utcnow()
        excluded_global = {
            str(item).strip().lower()
            for item in (exclude_global_cap_roles or ())
            if str(item or "").strip()
        }
        with self._tx() as (conn, pending):
            with (tx_fence() if tx_fence is not None else nullcontext(True)) as fence_ok:
                if not fence_ok:
                    return None
                active_rows = conn.execute(
                    "SELECT d.dispatch_id, d.role, d.status, d.reason_code, d.proc_meta_json, d.pid, d.pgid, "
                    "r.project_id "
                    "FROM dispatches d "
                    "JOIN runs r ON r.run_id = d.run_id "
                    "WHERE d.status IN ('running','verifying') "
                    f"   OR (d.status IN ('cancelled','failed') AND {self._drain_held_sql_predicate('d.')})"
                ).fetchall()
                counted_ids: set[str] = set()
                global_counted_ids: set[str] = set()
                role_active_counts: dict[str, int] = {}
                role_project_active_counts: dict[str, dict[str, int]] = {}
                for r in active_rows:
                    did = str(r["dispatch_id"])
                    if did in counted_ids:
                        continue
                    if r["status"] in ("cancelled", "failed") and not self._is_dispatch_drain_held(r):
                        continue
                    counted_ids.add(did)
                    role = str(r["role"])
                    if role.strip().lower() not in excluded_global:
                        global_counted_ids.add(did)
                    role_active_counts[role] = role_active_counts.get(role, 0) + 1
                    proj_id = str(r["project_id"] or "")
                    if proj_id:
                        by_proj = role_project_active_counts.setdefault(role, {})
                        by_proj[proj_id] = by_proj.get(proj_id, 0) + 1
                for did_raw, role_raw in (extra_active_dispatches or {}).items():
                    did = str(did_raw)
                    role = str(role_raw)
                    if not did or not role or did in counted_ids:
                        continue
                    counted_ids.add(did)
                    if role.strip().lower() not in excluded_global:
                        global_counted_ids.add(did)
                    role_active_counts[role] = role_active_counts.get(role, 0) + 1
                    if per_project_concurrency is not None or max_active_projects is not None:
                        extra_proj_row = conn.execute(
                            "SELECT r.project_id FROM dispatches d JOIN runs r ON r.run_id = d.run_id "
                            "WHERE d.dispatch_id = ?",
                            (did,),
                        ).fetchone()
                        if extra_proj_row and extra_proj_row["project_id"]:
                            proj_id = str(extra_proj_row["project_id"])
                            by_proj = role_project_active_counts.setdefault(role, {})
                            by_proj[proj_id] = by_proj.get(proj_id, 0) + 1
                if max_concurrency is not None and len(global_counted_ids) >= max(1, int(max_concurrency)):
                    return None
                role_limit = max(1, int(per_role_concurrency))
                free_roles = {
                    r for r in available_roles
                    if role_active_counts.get(r, 0) < role_limit
                }
                if not free_roles:
                    return None
                return self._claim_next_dispatch_locked(
                    conn,
                    pending,
                    now=now,
                    available_roles=available_roles,
                    free_roles=free_roles,
                    role_active_counts=role_active_counts,
                    role_priority=role_priority,
                    incarnation_id=incarnation_id,
                    exclude_artifact_types=exclude_artifact_types,
                    role_project_active_counts=role_project_active_counts,
                    per_project_concurrency=per_project_concurrency,
                    max_active_projects=max_active_projects,
                    card_filter=card_filter,
                    isolated_verify_filter=isolated_verify_filter,
                )

    def _claim_next_dispatch_locked(
        self,
        conn: sqlite3.Connection,
        pending: list[dict[str, Any]],
        *,
        now: str,
        available_roles: set[str],
        free_roles: set[str],
        role_active_counts: dict[str, int],
        role_priority: Callable[[str], tuple[Any, ...]] | None,
        incarnation_id: str,
        exclude_artifact_types: Any = None,
        role_project_active_counts: dict[str, dict[str, int]] | None = None,
        per_project_concurrency: int | None = None,
        max_active_projects: int | None = None,
        card_filter: Callable[[sqlite3.Row, sqlite3.Row], bool] | None = None,
        isolated_verify_filter: Callable[[sqlite3.Row, sqlite3.Row], bool] | None = None,
    ) -> dict[str, Any] | None:
            excluded_artifacts = {
                normalize_artifact_type(a) for a in (exclude_artifact_types or ()) if str(a or "").strip()
            }
            role_proj_counts = role_project_active_counts or {}
            proj_cap = max(1, int(per_project_concurrency)) if per_project_concurrency is not None else None
            active_proj_cap = max(1, int(max_active_projects)) if max_active_projects is not None else None

            def _role_allowed_for_project(role_name: str, project_id: str) -> bool:
                by_proj = role_proj_counts.get(role_name) or {}
                cur_in_proj = int(by_proj.get(project_id, 0) or 0)
                if proj_cap is not None and cur_in_proj >= proj_cap:
                    return False
                if active_proj_cap is not None and cur_in_proj <= 0:
                    active_proj_num = sum(1 for cnt in by_proj.values() if int(cnt or 0) > 0)
                    if active_proj_num >= active_proj_cap:
                        return False
                return True

            running_runs = list(conn.execute(
                "SELECT * FROM runs WHERE status = 'running' AND deleted = 0 ORDER BY created_at ASC, rowid ASC"
            ).fetchall())
            if (proj_cap is not None or active_proj_cap is not None) and len(available_roles) == 1:
                sole_role = next(iter(available_roles))
                sole_by_proj = role_proj_counts.get(sole_role) or {}
                running_runs.sort(
                    key=lambda r: (
                        int(sole_by_proj.get(str(r["project_id"]), 0) or 0),
                        str(r["created_at"]),
                    )
                )
            for run in running_runs:
                run_artifact_type = normalize_artifact_type(
                    run["artifact_type"] if "artifact_type" in run.keys() else "code"
                )
                if excluded_artifacts and run_artifact_type in excluded_artifacts:
                    continue
                run_project_id = str(run["project_id"] or "")
                if (proj_cap is not None or active_proj_cap is not None) and not any(
                    _role_allowed_for_project(r, run_project_id) for r in free_roles
                ):
                    continue
                run_id = run["run_id"]
                all_tasks = conn.execute(
                    "SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)
                ).fetchall()
                status_by_id = {t["card_id"]: t["status"] for t in all_tasks}
                task_by_id = {t["card_id"]: t for t in all_tasks}

                def _upstream_commits(card_deps: list[str]) -> list[str]:
                    ordered: list[str] = []
                    visited: set[str] = set()
                    def _dfs(cid: str) -> None:
                        if cid in visited:
                            return
                        visited.add(cid)
                        t_row = task_by_id.get(cid)
                        if not t_row:
                            return
                        for parent in _json_loads(t_row["depends_on_json"], []):
                            _dfs(parent)
                        sha = str(t_row["commit_sha"] or "").strip()
                        if sha and sha not in ordered:
                            ordered.append(sha)
                    for d in card_deps:
                        _dfs(d)
                    return ordered

                run_held_rows = conn.execute(
                    "SELECT card_id, status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
                    f"WHERE run_id = ? AND {self._drain_held_sql_predicate()}",
                    (run_id,),
                ).fetchall()
                held_card_ids = {str(hr["card_id"]) for hr in run_held_rows if self._is_dispatch_drain_held(hr)}

                for task in all_tasks:
                    if task["status"] != "queued":
                        continue
                    pending_decs_for_card, confirmed_decs_for_card = self._decisions_state_conn(
                        conn, run, card_id=str(task["card_id"]),
                    )
                    if pending_decs_for_card:
                        continue
                    if held_card_ids:
                        task_cid = str(task["card_id"])
                        dep_cids = {str(dr["card_id"]) for dr in self._collect_transitive_dependents(all_tasks, {task_cid})}
                        if task_cid in held_card_ids or (dep_cids & held_card_ids):
                            continue
                    deps = _json_loads(task["depends_on_json"], [])
                    if any(status_by_id.get(d) != "passed" for d in deps):
                        continue
                    eligible = _json_loads(task["eligible_roles_json"], list(_active_roles()))
                    excluded = set(_json_loads(task["excluded_roles_json"], []))
                    candidates = [
                        r for r in eligible
                        if r in free_roles
                        and r not in excluded
                        and _role_allowed_for_project(r, run_project_id)
                    ]
                    if not candidates:
                        continue
                    if card_filter is not None and not card_filter(run, task):
                        continue
                    run_atype = run_artifact_type
                    inherited_isolated = (
                        run_atype == "code"
                        and self._card_inherits_isolated_verify_conn(conn, run_id, task, task_by_id=task_by_id)
                    )
                    isolation_blocked_roles: set[str] = set()
                    if (
                        isolated_verify_filter is not None
                        and run_atype == "code"
                        and any((r in REMOTE_ISOLATED_VERIFY_ROLES) or inherited_isolated for r in candidates)
                    ):
                        if not isolated_verify_filter(run, task):
                            isolation_blocked_roles = {
                                r for r in candidates
                                if (r in REMOTE_ISOLATED_VERIFY_ROLES) or inherited_isolated
                            }
                            candidates = [
                                r for r in candidates
                                if r not in isolation_blocked_roles
                            ]
                            if not candidates:
                                continue

                    # Role rotation: strongly prefer roles that haven't failed on this card yet.
                    # If fresh eligible roles exist in available_roles (just currently busy), wait instead of
                    # immediately re-feeding the card back to the role that just failed on it.
                    failed_roles = {
                        d["role"]
                        for d in conn.execute(
                            "SELECT role FROM dispatches WHERE run_id = ? AND card_id = ? "
                            "AND status = 'failed' AND COALESCE(reason_code, '') != 'headless_runner_interrupted'",
                            (run_id, task["card_id"]),
                        ).fetchall()
                    }
                    fresh_candidates = [r for r in candidates if r not in failed_roles]
                    if fresh_candidates:
                        pool = fresh_candidates
                    else:
                        has_busy_fresh = any(
                            r in available_roles
                            and r not in excluded
                            and r not in failed_roles
                            and r not in isolation_blocked_roles
                            for r in eligible
                        )
                        if has_busy_fresh:
                            continue
                        pool = candidates
                    if role_priority:
                        pool.sort(key=lambda r: (role_active_counts.get(r, 0), role_priority(r)))
                    else:
                        pool.sort(key=lambda r: role_active_counts.get(r, 0))
                    chosen_role = pool[0]

                    next_attempt = int(task["attempt"]) + 1
                    dispatch_id = f"dsp-{uuid.uuid4().hex[:16]}"
                    branch_name = f"teamup/{run['task_ref'].lower()}/{task['card_id']}/a{next_attempt}-{dispatch_id[-6:]}"

                    conn.execute(
                        "INSERT INTO dispatches(dispatch_id, run_id, card_id, attempt, kind, role, "
                        "model_override, effort_override, branch_name, incarnation_id, status, started_at) "
                        "VALUES (?, ?, ?, ?, 'worker', ?, ?, ?, ?, ?, 'running', ?)",
                        (
                            dispatch_id, run_id, task["card_id"], next_attempt, chosen_role,
                            _json_loads(task["model_overrides_json"], {}).get(chosen_role),
                            _json_loads(task["effort_overrides_json"], {}).get(chosen_role),
                            branch_name, incarnation_id, now,
                        ),
                    )
                    conn.execute(
                        "UPDATE tasks SET status = 'running', assigned_role = ?, attempt = ?, "
                        "active_dispatch_id = ?, branch_name = ?, reason_code = NULL, reason_zh = NULL, "
                        "started_at = COALESCE(started_at, ?), ended_at = NULL, updated_at = ? "
                        "WHERE run_id = ? AND card_id = ?",
                        (chosen_role, next_attempt, dispatch_id, branch_name, now, now, run_id, task["card_id"]),
                    )
                    conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (now, run_id))
                    proj = conn.execute("SELECT * FROM projects WHERE project_id = ?", (run["project_id"],)).fetchone()
                    self._append_event(
                        conn, pending,
                        kind="worker_claimed", project_id=run["project_id"], task_ref=run["task_ref"],
                        sender_role=chosen_role,
                        text=f"{chosen_role} 开始执行 {task['card_id']} (Attempt {next_attempt})",
                        meta={"cardId": task["card_id"], "dispatchId": dispatch_id, "attempt": next_attempt},
                    )
                    # Settle any queued @mentions whose target role lost its chance on this card and has no other eligible queued/active cards!
                    self._settle_unreachable_queued_mentions_conn(
                        conn, pending, run_id, run["task_ref"], now=now, reason_override="role_not_selected_for_card",
                    )
                    isolated_verify_required = (
                        (chosen_role in REMOTE_ISOLATED_VERIFY_ROLES)
                        or inherited_isolated
                    )
                    return {
                        "dispatchId": dispatch_id,
                        "runId": run_id,
                        "taskRef": run["task_ref"],
                        "projectId": run["project_id"],
                        "project": self._project_dict(proj),
                        "runTitle": run["title"],
                        "runScope": run["scope"],
                        "leadRole": run["lead_role"],
                        "baseCommit": run["base_commit"],
                        "artifactType": normalize_artifact_type(run["artifact_type"] if "artifact_type" in run.keys() else "code"),
                        "artifactSpec": _json_loads(run["artifact_spec_json"], {}) if "artifact_spec_json" in run.keys() else {},
                        "issueVersion": int(run["issue_version"] or 1) if "issue_version" in run.keys() else 1,
                        "confirmedDecisions": confirmed_decs_for_card,
                        "cardId": task["card_id"],
                        "cardTitle": task["title"],
                        "cardSummary": task["summary"],
                        "paths": _json_loads(task["paths_json"], []),
                        "dependsOn": deps,
                        "upstreamCommits": _upstream_commits(deps),
                        "verifyCommands": _json_loads(task["verify_commands_json"], []),
                        "verifyPythonPath": _json_loads(task["verify_python_path_json"], []),
                        "timeoutSeconds": int(task["timeout_seconds"]),
                        "maxAttempts": int(task["max_attempts"]),
                        "eligibleRoles": _json_loads(task["eligible_roles_json"], []),
                        "attempt": next_attempt,
                        "role": chosen_role,
                        "branchName": branch_name,
                        "modelOverride": _json_loads(task["model_overrides_json"], {}).get(chosen_role),
                        "effortOverride": _json_loads(task["effort_overrides_json"], {}).get(chosen_role),
                        "reviewFeedback": str(task["review_feedback"] or ""),
                        "isolatedVerifyRequired": isolated_verify_required,
                    }
            return None

    def mark_dispatch_runtime(
        self,
        dispatch_id: str,
        *,
        worktree_path: str = "",
        pid: int | None = None,
        pgid: int | None = None,
        proc_meta: dict[str, Any] | None = None,
        clear_pid: bool = False,
        status: str = "",
    ) -> None:
        now = utcnow()
        with self._tx() as (conn, _):
            row = conn.execute(
                "SELECT run_id, card_id, status, pid, pgid, reason_code, proc_meta_json "
                "FROM dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
            if not row or row["status"] == "passed":
                return
            incoming_meta = proc_meta if isinstance(proc_meta, dict) else {}
            incoming_state = str(incoming_meta.get("state") or "")
            existing_meta = _json_loads(row["proc_meta_json"], {})
            if not isinstance(existing_meta, dict):
                existing_meta = {}
            existing_held = self._is_dispatch_drain_held(row)
            incoming_hold = (
                incoming_state == "cleanup_pending"
                or incoming_meta.get("drainHeld") is True
                or incoming_meta.get("procDrainUnverified") is True
                or incoming_meta.get("identityConflict") is True
            )
            if row["status"] == "failed":
                if incoming_hold and not self._is_dispatch_confirmed_drained(row):
                    _, zh_held = reason_label("orphan_process_drain_unverified")
                    same_gen = self._identity_matches_for_merge(existing_meta, incoming_meta)
                    sql_json_conflict = self._has_sql_json_proc_conflict(existing_meta, pid=row["pid"], pgid=row["pgid"])
                    incoming_proc_conflict = (
                        self._has_sql_json_proc_conflict(incoming_meta, pid=row["pid"], pgid=row["pgid"])
                        or self._has_sql_json_proc_conflict(existing_meta, pid=pid, pgid=pgid)
                    )
                    if sql_json_conflict or incoming_proc_conflict:
                        merged_meta = self._merge_hold_meta(existing_meta, {})
                        merged_meta["identityConflict"] = True
                        if incoming_meta.get("procDrainUnverified") is True:
                            merged_meta["procDrainUnverified"] = True
                        if incoming_state == "cleanup_pending":
                            merged_meta["state"] = "cleanup_pending"
                        conn.execute(
                            "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                            ("orphan_process_drain_unverified", zh_held, _json_dumps(merged_meta), dispatch_id),
                        )
                        return
                    merged_meta = self._merge_hold_meta(existing_meta, incoming_meta)
                    f_updates = [
                        "reason_code = ?",
                        "reason_zh = ?",
                        "proc_meta_json = ?",
                    ]
                    f_params: list[Any] = [
                        "orphan_process_drain_unverified",
                        zh_held,
                        _json_dumps(merged_meta),
                    ]
                    if worktree_path and same_gen:
                        f_updates.append("worktree_path = ?")
                        f_params.append(worktree_path)
                    if same_gen and not merged_meta.get("identityConflict"):
                        if row["pid"] is None and pid is not None:
                            f_updates.append("pid = ?")
                            f_params.append(int(pid))
                        if row["pgid"] is None and pgid is not None:
                            f_updates.append("pgid = ?")
                            f_params.append(int(pgid))
                    f_params.append(dispatch_id)
                    conn.execute(f"UPDATE dispatches SET {', '.join(f_updates)} WHERE dispatch_id = ?", f_params)
                return
            if row["status"] == "cancelled":
                if incoming_state == "launching":
                    if (
                        not self._is_dispatch_confirmed_drained(row)
                        and (
                            str(existing_meta.get("state") or "") == "cleanup_pending"
                            or existing_meta.get("procDrainUnverified") is True
                            or existing_meta.get("identityConflict") is True
                        )
                    ):
                        raise StoreError(
                            "orphan_process_drain_unverified",
                            "旧执行容器或进程排空未确认，禁止启动新验证或覆盖现场",
                            status=409,
                        )
                    raise StoreError("dispatch_already_cancelled", "执行记录已取消，禁止启动新子进程", status=409)
                if incoming_hold and not self._is_dispatch_confirmed_drained(row):
                    _, zh_held = reason_label("orphan_process_drain_unverified")
                    sql_json_conflict = self._has_sql_json_proc_conflict(existing_meta, pid=row["pid"], pgid=row["pgid"])
                    incoming_proc_conflict = (
                        self._has_sql_json_proc_conflict(incoming_meta, pid=row["pid"], pgid=row["pgid"])
                        or self._has_sql_json_proc_conflict(existing_meta, pid=pid, pgid=pgid)
                    )
                    if sql_json_conflict or incoming_proc_conflict:
                        merged_meta = self._merge_hold_meta(existing_meta, {})
                        merged_meta["identityConflict"] = True
                        if incoming_meta.get("procDrainUnverified") is True:
                            merged_meta["procDrainUnverified"] = True
                        if incoming_state == "cleanup_pending":
                            merged_meta["state"] = "cleanup_pending"
                        conn.execute(
                            "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                            ("orphan_process_drain_unverified", zh_held, _json_dumps(merged_meta), dispatch_id),
                        )
                        return
                    c_updates: list[str] = ["reason_code = ?", "reason_zh = ?"]
                    c_params: list[Any] = ["orphan_process_drain_unverified", zh_held]
                    same_gen = self._identity_matches_for_merge(existing_meta, incoming_meta)
                    merged_meta = self._merge_hold_meta(existing_meta, incoming_meta)
                    if merged_meta.get("state") == "drained":
                        merged_meta["state"] = "running"
                    if existing_meta.get("procDrainUnverified") is True or incoming_meta.get("procDrainUnverified") is True:
                        merged_meta["procDrainUnverified"] = True
                    if worktree_path and (not existing_held or same_gen):
                        c_updates.append("worktree_path = ?")
                        c_params.append(worktree_path)
                    if same_gen and not merged_meta.get("identityConflict"):
                        # Fill missing PID/PGID columns ONLY when execution token & container match.
                        if row["pid"] is None and pid is not None:
                            c_updates.append("pid = ?")
                            c_params.append(int(pid))
                        if row["pgid"] is None and pgid is not None:
                            c_updates.append("pgid = ?")
                            c_params.append(int(pgid))
                    c_updates.append("proc_meta_json = ?")
                    c_params.append(_json_dumps(merged_meta))
                    c_params.append(dispatch_id)
                    conn.execute(f"UPDATE dispatches SET {', '.join(c_updates)} WHERE dispatch_id = ?", c_params)
                    return
                if not existing_held:
                    # prepare_worktree may return after cancellation and even after a new claim.
                    if worktree_path and worktree_path.strip():
                        conn.execute(
                            "UPDATE dispatches SET worktree_path = ? WHERE dispatch_id = ? "
                            "AND status = 'cancelled' AND COALESCE(worktree_path, '') = ''",
                            (worktree_path, dispatch_id),
                        )
                    return
                # Late same-generation runtime registration or drain completion on a cancelled drain-held dispatch:
                # update ONLY this dispatch row (never overwrite `tasks` or any newer attempt!).
                same_gen = self._identity_matches_for_merge(existing_meta, incoming_meta)
                if incoming_state == "drained":
                    if (
                        str(existing_meta.get("state") or "") == "cleanup_pending"
                        or existing_meta.get("procDrainUnverified") is True
                        or existing_meta.get("identityConflict") is True
                    ):
                        # Only authoritative drain_dispatches / recover_orphaned_dispatches may clear these holds.
                        return
                    if not self._identity_matches_for_drain_clear(
                        existing_meta,
                        incoming_meta,
                        existing_pid=row["pid"],
                        existing_pgid=row["pgid"],
                    ):
                        return
                if incoming_state != "drained":
                    sql_json_conflict = self._has_sql_json_proc_conflict(existing_meta, pid=row["pid"], pgid=row["pgid"])
                    incoming_proc_conflict = (
                        self._has_sql_json_proc_conflict(incoming_meta, pid=row["pid"], pgid=row["pgid"])
                        or self._has_sql_json_proc_conflict(existing_meta, pid=pid, pgid=pgid)
                    )
                    if sql_json_conflict or incoming_proc_conflict:
                        merged_meta = self._merge_hold_meta(existing_meta, {})
                        merged_meta["identityConflict"] = True
                        if incoming_meta.get("procDrainUnverified") is True:
                            merged_meta["procDrainUnverified"] = True
                        if incoming_state == "cleanup_pending":
                            merged_meta["state"] = "cleanup_pending"
                        conn.execute(
                            "UPDATE dispatches SET proc_meta_json = ? WHERE dispatch_id = ?",
                            (_json_dumps(merged_meta), dispatch_id),
                        )
                        return
                    # Always freeze held identity monotonically; never overwrite or clear SQL pid/pgid.
                    merged_meta = self._merge_hold_meta(existing_meta, incoming_meta)
                else:
                    merged_meta = {**existing_meta, **incoming_meta}
                    for id_key in ("isolated", "containerName", "runToken"):
                        if id_key in existing_meta and existing_meta.get(id_key) not in (None, ""):
                            merged_meta[id_key] = existing_meta[id_key]
                c_updates = []
                c_params = []
                if worktree_path and same_gen:
                    c_updates.append("worktree_path = ?")
                    c_params.append(worktree_path)
                if incoming_state == "drained":
                    merged_meta["state"] = "drained"
                    merged_meta["drainHeld"] = False
                    merged_meta["procDrainUnverified"] = False
                    merged_meta["identityConflict"] = False
                    c_updates.extend(["pid = NULL", "pgid = NULL", "proc_meta_json = ?"])
                    c_params.append(_json_dumps(merged_meta))
                else:
                    merged_meta["drainHeld"] = True
                    if merged_meta.get("state") == "drained":
                        merged_meta["state"] = "running"
                    if same_gen and not merged_meta.get("identityConflict"):
                        if pid is not None and row["pid"] is None:
                            c_updates.append("pid = ?")
                            c_params.append(int(pid))
                        if pgid is not None and row["pgid"] is None:
                            c_updates.append("pgid = ?")
                            c_params.append(int(pgid))
                    c_updates.append("proc_meta_json = ?")
                    c_params.append(_json_dumps(merged_meta))
                if c_updates:
                    c_params.append(dispatch_id)
                    conn.execute(f"UPDATE dispatches SET {', '.join(c_updates)} WHERE dispatch_id = ?", c_params)
                return
            if existing_held:
                if incoming_state == "launching":
                    raise StoreError(
                        "orphan_process_drain_unverified",
                        "旧执行容器或进程排空未确认，禁止启动新验证或覆盖现场",
                        status=409,
                    )
                if incoming_hold and not self._is_dispatch_confirmed_drained(row):
                    _, zh_held = reason_label("orphan_process_drain_unverified")
                    sql_json_conflict = self._has_sql_json_proc_conflict(existing_meta, pid=row["pid"], pgid=row["pgid"])
                    incoming_proc_conflict = (
                        self._has_sql_json_proc_conflict(incoming_meta, pid=row["pid"], pgid=row["pgid"])
                        or self._has_sql_json_proc_conflict(existing_meta, pid=pid, pgid=pgid)
                    )
                    if sql_json_conflict or incoming_proc_conflict:
                        merged_meta = self._merge_hold_meta(existing_meta, {})
                        merged_meta["identityConflict"] = True
                        if incoming_meta.get("procDrainUnverified") is True:
                            merged_meta["procDrainUnverified"] = True
                        if incoming_state == "cleanup_pending":
                            merged_meta["state"] = "cleanup_pending"
                        conn.execute(
                            "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                            ("orphan_process_drain_unverified", zh_held, _json_dumps(merged_meta), dispatch_id),
                        )
                        return
                    same_gen = self._identity_matches_for_merge(existing_meta, incoming_meta)
                    merged_meta = self._merge_hold_meta(existing_meta, incoming_meta)
                    h_updates = ["reason_code = ?", "reason_zh = ?", "proc_meta_json = ?"]
                    h_params = ["orphan_process_drain_unverified", zh_held, _json_dumps(merged_meta)]
                    if same_gen and not merged_meta.get("identityConflict"):
                        if row["pid"] is None and pid is not None:
                            h_updates.append("pid = ?")
                            h_params.append(int(pid))
                        if row["pgid"] is None and pgid is not None:
                            h_updates.append("pgid = ?")
                            h_params.append(int(pgid))
                    h_params.append(dispatch_id)
                    conn.execute(f"UPDATE dispatches SET {', '.join(h_updates)} WHERE dispatch_id = ?", h_params)
                return
            if incoming_hold:
                _, zh_held = reason_label("orphan_process_drain_unverified")
                sql_json_conflict = self._has_sql_json_proc_conflict(existing_meta, pid=row["pid"], pgid=row["pgid"])
                incoming_proc_conflict = (
                    self._has_sql_json_proc_conflict(incoming_meta, pid=row["pid"], pgid=row["pgid"])
                    or self._has_sql_json_proc_conflict(existing_meta, pid=pid, pgid=pgid)
                )
                if sql_json_conflict or incoming_proc_conflict:
                    merged_meta = self._merge_hold_meta(existing_meta, {})
                    merged_meta["identityConflict"] = True
                    if incoming_meta.get("procDrainUnverified") is True:
                        merged_meta["procDrainUnverified"] = True
                    if incoming_state == "cleanup_pending":
                        merged_meta["state"] = "cleanup_pending"
                    conn.execute(
                        "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ? WHERE dispatch_id = ?",
                        ("orphan_process_drain_unverified", zh_held, _json_dumps(merged_meta), dispatch_id),
                    )
                    return
                same_gen = self._identity_matches_for_merge(existing_meta, incoming_meta)
                merged_meta = self._merge_hold_meta(existing_meta, incoming_meta)
                h_updates = ["reason_code = ?", "reason_zh = ?", "proc_meta_json = ?"]
                h_params: list[Any] = [
                    "orphan_process_drain_unverified",
                    zh_held,
                    _json_dumps(merged_meta),
                ]
                if worktree_path and same_gen:
                    h_updates.append("worktree_path = ?")
                    h_params.append(worktree_path)
                if same_gen and not merged_meta.get("identityConflict"):
                    if row["pid"] is None and pid is not None:
                        h_updates.append("pid = ?")
                        h_params.append(int(pid))
                    if row["pgid"] is None and pgid is not None:
                        h_updates.append("pgid = ?")
                        h_params.append(int(pgid))
                h_params.append(dispatch_id)
                conn.execute(f"UPDATE dispatches SET {', '.join(h_updates)} WHERE dispatch_id = ?", h_params)
                return
            if incoming_state == "drained":
                if not self._identity_matches_for_drain_clear(
                    existing_meta,
                    incoming_meta,
                    existing_pid=row["pid"],
                    existing_pgid=row["pgid"],
                ):
                    return
                active_drained_meta = {**existing_meta, **incoming_meta}
                for id_key in ("isolated", "containerName", "runToken"):
                    if id_key in existing_meta and existing_meta.get(id_key) not in (None, ""):
                        active_drained_meta[id_key] = existing_meta[id_key]
                active_drained_meta["state"] = "drained"
                active_drained_meta["drainHeld"] = False
                active_drained_meta["procDrainUnverified"] = False
                active_drained_meta["identityConflict"] = False
            updates = []
            params: list[Any] = []
            if worktree_path:
                updates.append("worktree_path = ?")
                params.append(worktree_path)
            if clear_pid:
                updates.append("pid = NULL")
                updates.append("pgid = NULL")
            else:
                if pid is not None:
                    updates.append("pid = ?")
                    params.append(int(pid))
                if pgid is not None:
                    updates.append("pgid = ?")
                    params.append(int(pgid))
            if incoming_state == "drained":
                updates.append("proc_meta_json = ?")
                params.append(_json_dumps(active_drained_meta))
            elif isinstance(proc_meta, dict) and proc_meta:
                updates.append("proc_meta_json = ?")
                params.append(_json_dumps(proc_meta))
            if status in ("running", "verifying"):
                updates.append("status = ?")
                params.append(status)
            if updates:
                params.append(dispatch_id)
                conn.execute(f"UPDATE dispatches SET {', '.join(updates)} WHERE dispatch_id = ?", params)
            t_updates = ["updated_at = ?"]
            t_params: list[Any] = [now]
            if worktree_path:
                t_updates.append("worktree_path = ?")
                t_params.append(worktree_path)
            if status in ("running", "verifying"):
                t_updates.append("status = ?")
                t_params.append(status)
            t_params.extend([row["run_id"], row["card_id"]])
            conn.execute(f"UPDATE tasks SET {', '.join(t_updates)} WHERE run_id = ? AND card_id = ?", t_params)

    def finish_dispatch(
        self,
        dispatch_id: str,
        *,
        passed: bool,
        reason_code: str = "",
        exit_code: int | None = None,
        commit_sha: str = "",
        session_id: str = "",
        actual_model: str = "",
        summary: str = "",
        verify_failure: dict[str, Any] | None = None,
        delivery: dict[str, Any] | None = None,
        stats: dict[str, Any] | None = None,
        is_infra_crash: bool = False,
        proc_meta: dict[str, Any] | None = None,
        _verified_drain_cas: tuple[str, Any, Any, Any] | None = None,
    ) -> dict[str, Any]:
        """Single-transaction settlement of dispatch -> task -> downstream DAG -> run."""
        self.clear_live_progress(dispatch_id)
        now = utcnow()
        with self._tx() as (conn, pending):
            disp = conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)).fetchone()
            if not disp:
                raise StoreError("dispatch_not_found", f"未找到执行记录: {dispatch_id}", status=404)
            run_id, card_id = disp["run_id"], disp["card_id"]
            run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            task = conn.execute("SELECT * FROM tasks WHERE run_id = ? AND card_id = ?", (run_id, card_id)).fetchone()
            if not run or not task:
                raise StoreError("task_not_found", "任务记录缺失", status=404)

            if disp["status"] in ("passed", "failed", "cancelled"):
                if disp["status"] == "cancelled" and stats:
                    existing = _json_loads(disp["stats_json"], {})
                    if not isinstance(existing, dict):
                        existing = {}
                    merged = {**existing, **stats}
                    conn.execute(
                        "UPDATE dispatches SET stats_json = ? WHERE dispatch_id = ?",
                        (_json_dumps(merged), dispatch_id),
                    )
                # Reverse-timing guard (P1-1 / P1-2): even if cancel_run or retry_card logically
                # cancelled this dispatch before JobDrainUnverified arrived, record physical drainHeld
                # so restart recovery still re-verifies drain, pruning skips its worktree, and any
                # racing re-queued task is blocked until drain is confirmed.
                # Monotonic guard (R7 P1): never flip an already-confirmed-drained dispatch back to held!
                if disp["status"] in ("cancelled", "failed") and str(reason_code or "") == "orphan_process_drain_unverified":
                    if self._is_dispatch_confirmed_drained(disp):
                        return self._project_run_detail_conn(conn, run["task_ref"])
                    existing_meta = _json_loads(disp["proc_meta_json"], {})
                    if not isinstance(existing_meta, dict):
                        existing_meta = {}
                    if isinstance(proc_meta, dict) and proc_meta:
                        held_meta = self._merge_hold_meta(existing_meta, proc_meta)
                    else:
                        held_meta = {**existing_meta, "drainHeld": True}
                        if held_meta.get("state") == "drained":
                            held_meta["state"] = "running"
                    _, zh_held = reason_label("orphan_process_drain_unverified")
                    conn.execute(
                        "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ?, "
                        "summary = COALESCE(?, summary) WHERE dispatch_id = ?",
                        ("orphan_process_drain_unverified", zh_held, _json_dumps(held_meta), summary or None, dispatch_id),
                    )
                    if task["status"] == "queued":
                        conn.execute(
                            "UPDATE tasks SET status = 'blocked_failed', active_dispatch_id = NULL, "
                            "reason_code = ?, reason_zh = ?, ended_at = ?, updated_at = ? "
                            "WHERE run_id = ? AND card_id = ?",
                            ("orphan_process_drain_unverified", zh_held, now, now, run_id, card_id),
                        )
                        self._cascade_upstream_failure(conn, run_id, now)
                        self._recompute_run_status(conn, pending, run_id, now)
                return self._project_run_detail_conn(conn, run["task_ref"])

            existing_held = self._is_dispatch_drain_held(disp)
            verified_clear_now = False
            cas_conflict = False
            if _verified_drain_cas is not None and disp["status"] in ("running", "verifying"):
                cur_cas = (disp["status"], disp["pid"], disp["pgid"], disp["proc_meta_json"])
                if cur_cas == _verified_drain_cas:
                    verified_clear_now = True
                    existing_held = False
                else:
                    cas_conflict = True
                    existing_held = True
            if existing_held and passed:
                raise StoreError(
                    "orphan_process_drain_unverified",
                    "旧执行容器或进程排空未确认，禁止结算为通过",
                    status=409,
                )
            code_norm, zh_norm = reason_label("completed" if passed else (reason_code or "headless_cli_failed"))
            if existing_held or cas_conflict:
                code_norm, zh_norm = reason_label("orphan_process_drain_unverified")
            if run["status"] == "cancelled" or (not passed and code_norm == "task_cancelled"):
                disp_status = "cancelled"
                if code_norm != "orphan_process_drain_unverified":
                    code_norm, zh_norm = reason_label("task_cancelled")
            else:
                disp_status = "passed" if passed else "failed"

            proc_meta_upd = disp["proc_meta_json"]
            if verified_clear_now:
                existing_meta = _json_loads(disp["proc_meta_json"], {})
                if not isinstance(existing_meta, dict):
                    existing_meta = {}
                cleared_meta = {
                    **existing_meta,
                    "state": "drained",
                    "drainHeld": False,
                    "procDrainUnverified": False,
                    "identityConflict": False,
                }
                proc_meta_upd = _json_dumps(cleared_meta)
                conn.execute(
                    "UPDATE dispatches SET status = ?, exit_code = ?, session_id = ?, actual_model = ?, "
                    "commit_sha = ?, summary = ?, reason_code = ?, reason_zh = ?, verify_failure_json = ?, "
                    "stats_json = ?, pid = NULL, pgid = NULL, proc_meta_json = ?, ended_at = ? WHERE dispatch_id = ?",
                    (
                        disp_status, exit_code, session_id or None, actual_model or None,
                        commit_sha or None, summary or None, code_norm, zh_norm,
                        _json_dumps(verify_failure) if verify_failure else None,
                        _json_dumps(stats) if stats else None, proc_meta_upd, now, dispatch_id,
                    ),
                )
            else:
                if code_norm == "orphan_process_drain_unverified" or existing_held:
                    existing_meta = _json_loads(disp["proc_meta_json"], {})
                    if not isinstance(existing_meta, dict):
                        existing_meta = {}
                    if isinstance(proc_meta, dict) and proc_meta:
                        held_meta = self._merge_hold_meta(existing_meta, proc_meta)
                    else:
                        held_meta = {**existing_meta, "drainHeld": True}
                        if held_meta.get("state") == "drained":
                            held_meta["state"] = "running"
                    proc_meta_upd = _json_dumps(held_meta)

                conn.execute(
                    "UPDATE dispatches SET status = ?, exit_code = ?, session_id = ?, actual_model = ?, "
                    "commit_sha = ?, summary = ?, reason_code = ?, reason_zh = ?, verify_failure_json = ?, "
                    "stats_json = ?, proc_meta_json = ?, ended_at = ? WHERE dispatch_id = ?",
                    (
                        disp_status, exit_code, session_id or None, actual_model or None,
                        commit_sha or None, summary or None, code_norm, zh_norm,
                        _json_dumps(verify_failure) if verify_failure else None,
                        _json_dumps(stats) if stats else None, proc_meta_upd, now, dispatch_id,
                    ),
                )

            # Only advance task state if this dispatch is still the active dispatch
            if task["active_dispatch_id"] == dispatch_id:
                if run["status"] == "cancelled" or (not passed and code_norm == "task_cancelled"):
                    conn.execute(
                        "UPDATE tasks SET status = 'cancelled', active_dispatch_id = NULL, "
                        "reason_code = 'task_cancelled', reason_zh = '已取消', ended_at = ?, updated_at = ? "
                        "WHERE run_id = ? AND card_id = ?",
                        (now, now, run_id, card_id),
                    )
                    self._cascade_upstream_failure(conn, run_id, now)
                elif passed:
                    conn.execute(
                        "UPDATE tasks SET status = 'passed', active_dispatch_id = NULL, commit_sha = ?, "
                        "reason_code = 'completed', reason_zh = '已完成', verify_failure_json = NULL, "
                        "review_feedback = NULL, delivery_json = ?, ended_at = ?, updated_at = ? WHERE run_id = ? AND card_id = ?",
                        (
                            commit_sha or None,
                            _json_dumps(delivery) if delivery else None,
                            now, now, run_id, card_id,
                        ),
                    )
                    conn.execute(
                        "UPDATE runs SET review_result_json = NULL, updated_at = ? WHERE run_id = ?",
                        (now, run_id),
                    )
                    self._append_event(
                        conn, pending,
                        kind="worker_handback", project_id=run["project_id"], task_ref=run["task_ref"],
                        sender_role=disp["role"], text=f"{disp['role']} 完成 {card_id}",
                        meta={"cardId": card_id, "dispatchId": dispatch_id, "commitSha": commit_sha},
                    )
                else:
                    run_atype = normalize_artifact_type(run["artifact_type"] if "artifact_type" in run.keys() else "code")
                    if run_atype == "controlled_op" and code_norm not in ("task_cancelled", "orphan_process_drain_unverified"):
                        # Fail-closed: once a controlled_op dispatch is claimed/entered, ANY failure/exception/restart
                        # leaves external state unknown -> force non-retryable readback_required_before_retry!
                        code_norm = "readback_required_before_retry"
                        zh_norm = "受控外部操作结果未知（异常/中断/超时），须先回读确认未生效才可显式人工重试"
                        conn.execute(
                            "UPDATE dispatches SET reason_code = ?, reason_zh = ? WHERE dispatch_id = ?",
                            (code_norm, zh_norm, dispatch_id),
                        )
                    if code_norm in REMOTE_POLICY_EXCLUDE_ROLE_REASONS:
                        excluded = {
                            str(r).strip().lower()
                            for r in _json_loads(task["excluded_roles_json"], [])
                            if str(r).strip()
                        }
                        policy_excluded = {
                            str(r).strip().lower()
                            for r in _json_loads(
                                task["policy_excluded_roles_json"] if "policy_excluded_roles_json" in task.keys() else "[]",
                                [],
                            )
                            if str(r).strip()
                        }
                        disp_role = str(disp["role"] or "").strip().lower()
                        if disp_role:
                            excluded.add(disp_role)
                            policy_excluded.add(disp_role)
                        excluded_sorted = sorted(excluded)
                        policy_excluded_sorted = sorted(policy_excluded)
                        eligible = {
                            str(r).strip().lower()
                            for r in _json_loads(task["eligible_roles_json"], list(_active_roles()))
                            if str(r).strip()
                        }
                        valid_targets = set(_active_roles()) | set(_pull_worker_roles())
                        remaining = (eligible & valid_targets) - excluded
                        if remaining and int(task["attempt"]) < int(task["max_attempts"]):
                            conn.execute(
                                "UPDATE tasks SET status = 'queued', active_dispatch_id = NULL, "
                                "excluded_roles_json = ?, policy_excluded_roles_json = ?, reason_code = ?, reason_zh = ?, "
                                "verify_failure_json = ?, updated_at = ? "
                                "WHERE run_id = ? AND card_id = ?",
                                (
                                    _json_dumps(excluded_sorted),
                                    _json_dumps(policy_excluded_sorted),
                                    code_norm, zh_norm,
                                    _json_dumps(verify_failure) if verify_failure else None,
                                    now, run_id, card_id,
                                ),
                            )
                        else:
                            conn.execute(
                                "UPDATE tasks SET status = 'blocked_failed', active_dispatch_id = NULL, "
                                "excluded_roles_json = ?, policy_excluded_roles_json = ?, reason_code = ?, reason_zh = ?, "
                                "verify_failure_json = ?, ended_at = ?, updated_at = ? "
                                "WHERE run_id = ? AND card_id = ?",
                                (
                                    _json_dumps(excluded_sorted),
                                    _json_dumps(policy_excluded_sorted),
                                    code_norm, zh_norm,
                                    _json_dumps(verify_failure) if verify_failure else None,
                                    now, now, run_id, card_id,
                                ),
                            )
                            self._cascade_upstream_failure(conn, run_id, now)
                    else:
                        infra = (
                            (code_norm == "headless_runner_interrupted" or is_infra_crash)
                            and code_norm not in NON_RETRYABLE_REASONS
                            and int(task["infra_retries"]) < MAX_INFRA_RETRIES
                        )
                        can_retry = (
                            code_norm not in NON_RETRYABLE_REASONS
                            and int(task["attempt"]) < int(task["max_attempts"])
                        )
                        if infra:
                            # Do not burn a worker attempt on daemon restart or <30s fast host infra crash
                            conn.execute(
                                "UPDATE tasks SET status = 'queued', active_dispatch_id = NULL, "
                                "attempt = MAX(0, attempt - 1), infra_retries = infra_retries + 1, "
                                "reason_code = ?, reason_zh = ?, verify_failure_json = ?, updated_at = ? "
                                "WHERE run_id = ? AND card_id = ?",
                                (
                                    code_norm, zh_norm,
                                    _json_dumps(verify_failure) if verify_failure else None,
                                    now, run_id, card_id,
                                ),
                            )
                        elif can_retry:
                            conn.execute(
                                "UPDATE tasks SET status = 'queued', active_dispatch_id = NULL, "
                                "reason_code = ?, reason_zh = ?, verify_failure_json = ?, updated_at = ? "
                                "WHERE run_id = ? AND card_id = ?",
                                (
                                    code_norm, zh_norm,
                                    _json_dumps(verify_failure) if verify_failure else None,
                                    now, run_id, card_id,
                                ),
                            )
                        else:
                            term_state = "blocked_failed" if code_norm in NON_RETRYABLE_REASONS else "failed_exhausted"
                            conn.execute(
                                "UPDATE tasks SET status = ?, active_dispatch_id = NULL, "
                                "reason_code = ?, reason_zh = ?, verify_failure_json = ?, ended_at = ?, updated_at = ? "
                                "WHERE run_id = ? AND card_id = ?",
                                (
                                    term_state, code_norm, zh_norm,
                                    _json_dumps(verify_failure) if verify_failure else None,
                                    now, now, run_id, card_id,
                                ),
                            )
                            self._cascade_upstream_failure(conn, run_id, now)
                    self._append_event(
                        conn, pending,
                        kind="worker_blocked", project_id=run["project_id"], task_ref=run["task_ref"],
                        sender_role=disp["role"], text=f"{disp['role']} 在 {card_id} 失败：{zh_norm}",
                        meta={
                            "cardId": card_id, "dispatchId": dispatch_id, "reasonCode": code_norm,
                            "reasonZh": zh_norm, "timeoutSeconds": int(task["timeout_seconds"]),
                            **_error_detail(summary),
                        },
                    )

            self._recompute_run_status(conn, pending, run_id, now)
            self._settle_unreachable_queued_mentions_conn(conn, pending, run_id, run["task_ref"], now=now)
            # Advance generation inside the _tx() lock before COMMIT so concurrent pre-commit readers cannot repopulate stale cache
            self._reliability_gen += 1
            self._reliability_cache.clear()
            return self._project_run_detail_conn(conn, run["task_ref"])

    def requeue_undelivered_dispatch(
        self,
        dispatch_id: str,
        *,
        summary: str = "",
        worktree_path: str | None = None,
    ) -> dict[str, Any]:
        """Atomically roll back a server-proven undelivered MCP claim without burning attempts or forcing controlled_op readback."""
        self.clear_live_progress(dispatch_id)
        now = utcnow()
        with self._tx() as (conn, pending):
            disp = conn.execute("SELECT * FROM dispatches WHERE dispatch_id = ?", (dispatch_id,)).fetchone()
            if not disp:
                raise StoreError("dispatch_not_found", f"未找到执行记录: {dispatch_id}", status=404)
            run_id, card_id = disp["run_id"], disp["card_id"]
            run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            task = conn.execute("SELECT * FROM tasks WHERE run_id = ? AND card_id = ?", (run_id, card_id)).fetchone()
            if not run or not task:
                raise StoreError("task_not_found", "任务记录缺失", status=404)

            if disp["status"] in ("passed", "failed", "cancelled"):
                if disp["status"] == "cancelled" and worktree_path is not None:
                    clean_wt = str(worktree_path or "").strip()
                    if clean_wt:
                        conn.execute(
                            "UPDATE dispatches SET worktree_path = ? WHERE dispatch_id = ? "
                            "AND status = 'cancelled' AND COALESCE(worktree_path, '') = ''",
                            (clean_wt, dispatch_id),
                        )
                return self._project_run_detail_conn(conn, run["task_ref"])

            if worktree_path is None:
                disp_wt = disp["worktree_path"]
            else:
                clean_wt = str(worktree_path or "").strip()
                disp_wt = clean_wt or None

            if run["status"] == "cancelled" or task["status"] == "cancelled":
                _, zh_cancel = reason_label("task_cancelled")
                conn.execute(
                    "UPDATE dispatches SET status = 'cancelled', reason_code = 'task_cancelled', "
                    "reason_zh = ?, summary = ?, worktree_path = ?, ended_at = ? WHERE dispatch_id = ?",
                    (zh_cancel, summary or "任务已取消", disp_wt, now, dispatch_id),
                )
                return self._project_run_detail_conn(conn, run["task_ref"])

            requeue_zh = "未交付待核实领单已原子撤回队列"
            conn.execute(
                "UPDATE dispatches SET status = 'cancelled', reason_code = 'mcp_undelivered_requeued', "
                "reason_zh = ?, summary = ?, worktree_path = ?, ended_at = ? WHERE dispatch_id = ?",
                (requeue_zh, summary or requeue_zh, disp_wt, now, dispatch_id),
            )
            if task["active_dispatch_id"] == dispatch_id and task["status"] in ("running", "verifying"):
                conn.execute(
                    "UPDATE tasks SET status = 'queued', assigned_role = NULL, active_dispatch_id = NULL, "
                    "branch_name = NULL, worktree_path = NULL, attempt = MAX(0, attempt - 1), "
                    "reason_code = NULL, reason_zh = NULL, verify_failure_json = NULL, "
                    "started_at = CASE WHEN attempt <= 1 THEN NULL ELSE started_at END, "
                    "ended_at = NULL, updated_at = ? WHERE run_id = ? AND card_id = ?",
                    (now, run_id, card_id),
                )
            self._recompute_run_status(conn, pending, run_id, now)
            self._reliability_gen += 1
            self._reliability_cache.clear()
            return self._project_run_detail_conn(conn, run["task_ref"])

    def _cascade_upstream_failure(self, conn: sqlite3.Connection, run_id: str, now: str) -> None:
        while True:
            rows = conn.execute("SELECT card_id, status, depends_on_json FROM tasks WHERE run_id = ?", (run_id,)).fetchall()
            failed_ids = {r["card_id"] for r in rows if r["status"] in ("failed_exhausted", "blocked_failed", "cancelled")}
            changed = False
            for r in rows:
                if r["status"] != "queued":
                    continue
                deps = _json_loads(r["depends_on_json"], [])
                if any(d in failed_ids for d in deps):
                    conn.execute(
                        "UPDATE tasks SET status = 'blocked_failed', reason_code = 'upstream_dependency_failed', "
                        "reason_zh = '上游依赖卡未通过', ended_at = ?, updated_at = ? WHERE run_id = ? AND card_id = ?",
                        (now, now, run_id, r["card_id"]),
                    )
                    changed = True
            if not changed:
                break

    def _recompute_run_status(
        self,
        conn: sqlite3.Connection,
        pending: list[dict[str, Any]],
        run_id: str,
        now: str,
    ) -> None:
        run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if not run or run["status"] in ("pending_approval", "accepted", "cancelled"):
            return
        tasks = conn.execute("SELECT status FROM tasks WHERE run_id = ?", (run_id,)).fetchall()
        states = [t["status"] for t in tasks]
        if any(s in ("queued", "running", "verifying") for s in states):
            new_status = "running"
        else:
            passed_cnt = sum(1 for s in states if s == "passed")
            if passed_cnt == len(states) and len(states) > 0:
                new_status = "ready_to_accept"
            elif passed_cnt > 0 and bool(run["allow_partial"]):
                new_status = "ready_to_accept"
            else:
                new_status = "failed"
        if new_status != run["status"]:
            conn.execute("UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?", (new_status, now, run_id))
            conn.execute("UPDATE projects SET updated_at = ? WHERE project_id = ?", (now, run["project_id"]))
            self._append_event(
                conn, pending,
                kind="workbench_sync", project_id=run["project_id"], task_ref=run["task_ref"],
                text=f"任务状态更新为 {new_status}", meta={"status": new_status},
            )

    def is_dispatch_cancelled(self, dispatch_id: str) -> bool:
        """Lightweight single-row check used by worker threads."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT d.status AS d_status, r.status AS r_status FROM dispatches d "
                "JOIN runs r ON r.run_id = d.run_id WHERE d.dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
            if not row:
                return True
            return row["d_status"] == "cancelled" or row["r_status"] == "cancelled"

    def is_dispatch_drain_held(self, dispatch_id: str) -> bool:
        """Lightweight single-row check for unverified process/container drain holds."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT status, pid, pgid, reason_code, proc_meta_json "
                "FROM dispatches WHERE dispatch_id = ?",
                (dispatch_id,),
            ).fetchone()
            return bool(row and self._is_dispatch_drain_held(row))

    def fail_unclaimable_tasks(
        self,
        available_roles: set[str],
        *,
        tx_fence: Callable[[], Any] | None = None,
        outdated_roles: set[str] | None = None,
    ) -> int:
        """Mark queued cards whose remaining eligible roles have zero ready CLIs so runs never stall forever."""
        now = utcnow()
        changed_count = 0
        with self._tx() as (conn, pending):
            with (tx_fence() if tx_fence is not None else nullcontext(True)) as fence_ok:
                if not fence_ok:
                    return 0
                runs = conn.execute("SELECT * FROM runs WHERE status = 'running' AND deleted = 0").fetchall()
                for run in runs:
                    run_id = run["run_id"]
                    tasks = conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)).fetchall()
                    status_by_id = {t["card_id"]: t["status"] for t in tasks}
                    run_touched = False
                    for t in tasks:
                        if t["status"] != "queued":
                            continue
                        deps = _json_loads(t["depends_on_json"], [])
                        if any(status_by_id.get(d) != "passed" for d in deps):
                            continue
                        eligible = set(_json_loads(t["eligible_roles_json"], list(_active_roles())))
                        excluded = set(_json_loads(t["excluded_roles_json"], []))
                        remaining = eligible - excluded
                        if not (remaining & available_roles):
                            version_blocked = bool(remaining & (outdated_roles or set()))
                            reason_code = "cli_version_outdated" if version_blocked else "headless_launch_failed"
                            reason_zh = (
                                "候选 CLI 版本低于最低兼容版本，请升级后重试"
                                if version_blocked else "无可用就绪 CLI 角色可执行该卡片"
                            )
                            conn.execute(
                                "UPDATE tasks SET status = 'blocked_failed', active_dispatch_id = NULL, "
                                "reason_code = ?, reason_zh = ?, "
                                "ended_at = ?, updated_at = ? WHERE run_id = ? AND card_id = ?",
                                (reason_code, reason_zh, now, now, run_id, t["card_id"]),
                            )
                            self._append_event(
                                conn, pending,
                                kind="worker_blocked", project_id=run["project_id"], task_ref=run["task_ref"],
                                text=(
                                    f"卡片 {t['card_id']} 的候选 CLI 版本过旧，已阻止认领"
                                    if version_blocked else f"卡片 {t['card_id']} 无可用 CLI 角色，已标记失败"
                                ),
                                meta={"cardId": t["card_id"], "reasonCode": reason_code},
                            )
                            run_touched = True
                            changed_count += 1
                    if run_touched:
                        self._cascade_upstream_failure(conn, run_id, now)
                        self._recompute_run_status(conn, pending, run_id, now)
        return changed_count

    def list_orphaned_dispatches(self, *, current_incarnation_id: str = "") -> list[dict[str, Any]]:
        """Inspect prior-incarnation active dispatches so scheduler can preserve worktree handoff diffs."""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT d.dispatch_id, d.run_id, d.card_id, d.attempt, d.role, d.incarnation_id, "
                "d.pid, d.pgid, d.proc_meta_json, "
                "d.worktree_path, d.branch_name, r.task_ref, r.base_commit, t.paths_json, "
                "p.workspace_path, p.readonly_mounts_json "
                "FROM dispatches d "
                "JOIN runs r ON r.run_id = d.run_id "
                "JOIN tasks t ON t.run_id = d.run_id AND t.card_id = d.card_id "
                "JOIN projects p ON p.project_id = r.project_id "
                "WHERE d.status IN ('running','verifying') AND r.deleted = 0 AND r.status = 'running'"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            inc = str(row["incarnation_id"] or "")
            if current_incarnation_id and inc == current_incarnation_id:
                continue
            mounts = [
                str(m.get("target") or "")
                for m in _json_loads(row["readonly_mounts_json"], [])
                if isinstance(m, dict) and m.get("target")
            ]
            out.append({
                "dispatchId": str(row["dispatch_id"]),
                "runId": str(row["run_id"]),
                "taskRef": str(row["task_ref"]),
                "cardId": str(row["card_id"]),
                "attempt": int(row["attempt"] or 1),
                "role": str(row["role"] or ""),
                "pid": int(row["pid"]) if row["pid"] is not None else None,
                "pgid": int(row["pgid"]) if row["pgid"] is not None else None,
                "procMeta": _json_loads(row["proc_meta_json"], {}),
                "repoPath": str(row["workspace_path"] or ""),
                "baseCommit": str(row["base_commit"] or "HEAD"),
                "paths": _json_loads(row["paths_json"], []),
                "worktreePath": str(row["worktree_path"] or ""),
                "branchName": str(row["branch_name"] or ""),
                "mountTargets": mounts,
            })
        return out

    @staticmethod
    def _identity_matches_for_merge(existing_meta: dict[str, Any], incoming_meta: dict[str, Any]) -> bool:
        """True iff incoming metadata belongs to the same execution token & container identity.

        Identity-less flag updates (no runToken, containerName, pid, pgid, startTicks) are allowed
        as non-conflicting updates; any asymmetric or mismatched identity fails closed.
        """
        ex_tok = str(existing_meta.get("runToken") or "").strip()
        in_tok = str(incoming_meta.get("runToken") or "").strip()
        ex_cn = str(existing_meta.get("containerName") or "").strip()
        in_cn = str(incoming_meta.get("containerName") or "").strip()
        ex_has_proc = any(existing_meta.get(k) not in (None, "") for k in ("pid", "pgid", "startTicks"))
        in_has_proc = any(incoming_meta.get(k) not in (None, "") for k in ("pid", "pgid", "startTicks"))
        in_has_id = bool(in_tok or in_cn or in_has_proc)
        if not in_has_id:
            return True
        if ex_tok and in_tok:
            if ex_tok != in_tok:
                return False
        elif ex_tok and (in_cn or in_has_proc):
            return False
        elif in_tok and (ex_cn or ex_has_proc or existing_meta.get("isolated") is True):
            return False
        if ex_cn and in_cn:
            if ex_cn != in_cn:
                return False
        elif ex_cn and (in_tok or in_has_proc):
            return False
        elif in_cn and (ex_tok or ex_has_proc):
            return False
        if ex_has_proc and in_has_proc:
            for k in ("pid", "pgid", "startTicks"):
                ev = existing_meta.get(k)
                iv = incoming_meta.get(k)
                if ev not in (None, "") and iv not in (None, "") and str(ev) != str(iv):
                    return False
        return True

    @staticmethod
    def _has_sql_json_proc_conflict(
        proc_meta: dict[str, Any],
        *,
        pid: int | None,
        pgid: int | None,
    ) -> bool:
        """True iff SQL pid/pgid conflicts with a recorded JSON proc_meta pid/pgid."""
        if not isinstance(proc_meta, dict):
            return False
        json_pid = proc_meta.get("pid")
        if pid is not None and json_pid not in (None, "") and str(json_pid) != str(pid):
            return True
        json_pgid = proc_meta.get("pgid")
        if pgid is not None and json_pgid not in (None, "") and str(json_pgid) != str(pgid):
            return True
        return False

    @staticmethod
    def _identity_matches_for_drain_clear(
        existing_meta: dict[str, Any],
        incoming_meta: dict[str, Any],
        *,
        existing_pid: int | None = None,
        existing_pgid: int | None = None,
    ) -> bool:
        """Strict authorization check before a `state='drained'` callback may clear a hold.

        Unlike `_identity_matches_for_merge` (which allows anonymous hold-flag additions),
        completion clearing MUST present matching identity proof whenever any token, container,
        isolation flag, or process identity (JSON or SQL pid/pgid) is recorded.
        """
        # P2-1: Reject if SQL pid/pgid conflicts with JSON proc_meta pid/pgid or incoming pid/pgid.
        if TeamUpStore._has_sql_json_proc_conflict(existing_meta, pid=existing_pid, pgid=existing_pgid):
            return False
        in_pid = incoming_meta.get("pid")
        if existing_pid is not None and in_pid not in (None, "") and str(in_pid) != str(existing_pid):
            return False
        in_pgid = incoming_meta.get("pgid")
        if existing_pgid is not None and in_pgid not in (None, "") and str(in_pgid) != str(existing_pgid):
            return False
        ex_tok = str(existing_meta.get("runToken") or "").strip()
        in_tok = str(incoming_meta.get("runToken") or "").strip()
        if ex_tok and in_tok != ex_tok:
            return False
        ex_cn = str(existing_meta.get("containerName") or "").strip()
        in_cn = str(incoming_meta.get("containerName") or "").strip()
        if existing_meta.get("isolated") is True and not ex_cn:
            return False
        if ex_cn and in_cn != ex_cn:
            return False
        if not ex_tok and not ex_cn:
            # Legacy or process-only record: require every recorded pid/pgid/startTicks to match exactly.
            required_proc: dict[str, Any] = {}
            for k in ("pid", "pgid", "startTicks"):
                ev = existing_meta.get(k)
                if ev not in (None, ""):
                    required_proc[k] = ev
            if "pid" not in required_proc and existing_pid is not None:
                required_proc["pid"] = existing_pid
            if "pgid" not in required_proc and existing_pgid is not None:
                required_proc["pgid"] = existing_pgid
            if required_proc:
                for k, ev in required_proc.items():
                    iv = incoming_meta.get(k)
                    if iv in (None, "") or str(iv) != str(ev):
                        return False
        return TeamUpStore._identity_matches_for_merge(existing_meta, incoming_meta)

    @staticmethod
    def _merge_hold_meta(existing_meta: dict[str, Any], incoming_meta: dict[str, Any]) -> dict[str, Any]:
        """Monotonically merge hold metadata while freezing the first container/process identity."""
        merged = dict(existing_meta)
        same_gen = TeamUpStore._identity_matches_for_merge(existing_meta, incoming_meta)
        frozen_keys = ("containerName", "workspace", "runToken", "isolated", "phase", "checkName", "pid", "pgid", "sid", "startTicks")
        if same_gen:
            for k, v in incoming_meta.items():
                if k in frozen_keys and v in (None, ""):
                    continue
                if k in frozen_keys and k in merged and merged.get(k) not in (None, ""):
                    continue
                if k == "state" and merged.get("state") == "cleanup_pending":
                    continue
                if k == "procDrainUnverified":
                    merged[k] = bool(merged.get(k) is True or v is True)
                    continue
                if k == "identityConflict":
                    merged[k] = bool(merged.get(k) is True or v is True)
                    continue
                merged[k] = v
        else:
            # Cross-generation conflict: never splice PID/PGID/container/token identity from another run.
            merged["identityConflict"] = True
            if incoming_meta.get("state") == "cleanup_pending" and merged.get("state") != "cleanup_pending":
                merged["state"] = "cleanup_pending"
        merged["drainHeld"] = True
        if merged.get("state") == "drained":
            merged["state"] = "running"
        if existing_meta.get("procDrainUnverified") is True or incoming_meta.get("procDrainUnverified") is True:
            merged["procDrainUnverified"] = True
        if existing_meta.get("identityConflict") is True:
            merged["identityConflict"] = True
        return merged

    @staticmethod
    def _is_dispatch_drain_held(row: sqlite3.Row) -> bool:
        """True iff this dispatch row represents a physically unverified process drain
        (including legacy pre-v0.5.0 cancelled rows that still carry a PID/PGID with no drain proof)."""
        meta = _json_loads(row["proc_meta_json"], {})
        if not isinstance(meta, dict):
            meta = {}
        if (
            meta.get("drainHeld") is True
            or str(meta.get("state") or "") == "cleanup_pending"
            or meta.get("procDrainUnverified") is True
            or meta.get("identityConflict") is True
        ):
            return True
        keys = row.keys()
        if "status" in keys and str(row["status"] or "") == "cancelled":
            has_pid = "pid" in keys and row["pid"] is not None
            has_pgid = "pgid" in keys and row["pgid"] is not None
            if has_pid or has_pgid:
                return True
        if str(meta.get("state") or "") == "drained":
            return False
        if str(row["reason_code"] or "") == "orphan_process_drain_unverified":
            return True
        return False

    @staticmethod
    def _drain_held_sql_predicate(alias: str = "") -> str:
        """Canonical SQL pre-filter matching `_is_dispatch_drain_held` across all store queries."""
        p = str(alias or "")
        return (
            f"({p}reason_code = 'orphan_process_drain_unverified' "
            f"OR {p}proc_meta_json LIKE '%\"drainHeld\":true%' "
            f"OR {p}proc_meta_json LIKE '%\"state\":\"cleanup_pending\"%' "
            f"OR {p}proc_meta_json LIKE '%\"procDrainUnverified\":true%' "
            f"OR {p}proc_meta_json LIKE '%\"identityConflict\":true%' "
            f"OR ({p}status = 'cancelled' AND ({p}pid IS NOT NULL OR {p}pgid IS NOT NULL)))"
        )

    @staticmethod
    def _normalize_wt_key(path_str: Any) -> str:
        raw = str(path_str or "").strip()
        if not raw:
            return ""
        if os.name == "nt" and raw.startswith("\\\\?\\"):
            raw = raw[4:]
        return os.path.normcase(os.path.normpath(raw))

    def _collect_retained_worktree_sets(self, conn: sqlite3.Connection) -> tuple[set[tuple[str, str]], set[str]]:
        """Collect cards/worktrees that must be retained on disk (e.g. failed mount restore) without faking drainHeld."""
        codes = tuple(sorted(_WORKTREE_RETAINED_REASON_CODES))
        if not codes:
            return set(), set()
        placeholders = ",".join("?" for _ in codes)
        retained_cards: set[tuple[str, str]] = set()
        retained_wts: set[str] = set()
        disp_rows = conn.execute(
            f"SELECT run_id, card_id, worktree_path FROM dispatches WHERE reason_code IN ({placeholders})",
            codes,
        ).fetchall()
        for dr in disp_rows:
            wt_raw = str(dr["worktree_path"] or "").strip()
            if wt_raw:
                retained_wts.add(wt_raw)
                norm_wt = self._normalize_wt_key(wt_raw)
                if norm_wt:
                    retained_wts.add(norm_wt)
            else:
                retained_cards.add((str(dr["run_id"]), str(dr["card_id"])))
        task_rows = conn.execute(
            f"SELECT run_id, card_id, worktree_path FROM tasks WHERE reason_code IN ({placeholders})",
            codes,
        ).fetchall()
        for tr in task_rows:
            retained_cards.add((str(tr["run_id"]), str(tr["card_id"])))
            wt_raw = str(tr["worktree_path"] or "").strip()
            if wt_raw:
                retained_wts.add(wt_raw)
                norm_wt = self._normalize_wt_key(wt_raw)
                if norm_wt:
                    retained_wts.add(norm_wt)
        return retained_cards, retained_wts

    def _collect_drain_held_sets(self, conn: sqlite3.Connection) -> tuple[set[tuple[str, str]], set[str]]:
        """Single shared source of truth for unverified drain holds across startup recovery and terminal pruning."""
        held_rows = conn.execute(
            "SELECT run_id, card_id, status, pid, pgid, worktree_path, reason_code, proc_meta_json "
            "FROM dispatches "
            f"WHERE {self._drain_held_sql_predicate()}"
        ).fetchall()
        held_cards: set[tuple[str, str]] = set()
        held_wts: set[str] = set()
        for hr in held_rows:
            if not self._is_dispatch_drain_held(hr):
                continue
            held_cards.add((str(hr["run_id"]), str(hr["card_id"])))
            if hr["worktree_path"]:
                held_wts.add(str(hr["worktree_path"]))
        return held_cards, held_wts

    @staticmethod
    def _is_dispatch_confirmed_drained(row: sqlite3.Row) -> bool:
        """True iff this dispatch has already been authoritatively confirmed physically drained."""
        meta = _json_loads(row["proc_meta_json"], {})
        if not isinstance(meta, dict):
            meta = {}
        return (
            str(meta.get("state") or "") == "drained"
            and not meta.get("drainHeld")
            and not meta.get("procDrainUnverified")
            and not meta.get("identityConflict")
            and row["pid"] is None
            and row["pgid"] is None
        )

    def _card_has_unverified_drain(self, conn: sqlite3.Connection, run_id: str, card_id: str) -> bool:
        rows = conn.execute(
            "SELECT status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
            f"WHERE run_id = ? AND card_id = ? AND {self._drain_held_sql_predicate()}",
            (run_id, card_id),
        ).fetchall()
        return any(self._is_dispatch_drain_held(r) for r in rows)

    def _verify_and_clear_card_drain_holds(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        card_ids: Iterable[str],
        drain_orphan: Callable[[dict[str, Any]], tuple[bool, list[int]]] | None = None,
    ) -> None:
        """Fail-closed check: refuse re-queueing any card whose prior generation has an unverified drain.

        If `drain_orphan` is supplied and confirms the held dispatch is now drained, clears the hold.
        """
        cids = list(dict.fromkeys(str(c) for c in card_ids if c))
        if not cids:
            return
        placeholders = ",".join("?" for _ in cids)
        rows = conn.execute(
            f"SELECT dispatch_id, card_id, status, pid, pgid, reason_code, proc_meta_json, worktree_path "
            f"FROM dispatches WHERE run_id = ? AND card_id IN ({placeholders}) "
            f"AND {self._drain_held_sql_predicate()}",
            [run_id, *cids],
        ).fetchall()
        for r in rows:
            if not self._is_dispatch_drain_held(r):
                continue
            pid = int(r["pid"]) if r["pid"] is not None else None
            pgid = int(r["pgid"]) if r["pgid"] is not None else None
            meta = _json_loads(r["proc_meta_json"], {})
            if not isinstance(meta, dict):
                meta = {}
            drained = False
            if self._has_sql_json_proc_conflict(meta, pid=pid, pgid=pgid):
                drained = False
            elif drain_orphan is not None:
                drained, _ = drain_orphan({
                    "dispatchId": str(r["dispatch_id"]),
                    "pid": pid,
                    "pgid": pgid,
                    "procMeta": meta,
                    "worktreePath": str(r["worktree_path"] or ""),
                })
            if not drained:
                raise StoreError(
                    "orphan_process_drain_unverified",
                    f"卡片 {r['card_id']} 的旧执行进程组排空尚未核实，禁止重派，请先确认旧进程已退出。",
                    status=409,
                    details={"cardId": str(r["card_id"]), "dispatchId": str(r["dispatch_id"])},
                )
            conn.execute(
                "UPDATE dispatches SET pid = NULL, pgid = NULL, proc_meta_json = ? WHERE dispatch_id = ?",
                (_json_dumps({**meta, "state": "drained", "drainHeld": False, "procDrainUnverified": False, "identityConflict": False}), r["dispatch_id"]),
            )

    def _cancel_active_dispatch_locked(
        self,
        conn: sqlite3.Connection,
        dispatch_id: str,
        *,
        reason_code: str,
        reason_zh: str,
        now: str,
    ) -> tuple[int | None, bool]:
        """Atomically cancel an active dispatch inside `_tx()`, stamping `drainHeld: true` whenever
        a subprocess was launched (`launching`/`running`) or registered (`pid`/`pgid`).

        Any concurrent scheduler claim, duplicate cancel/prune, or daemon restart immediately sees
        `drainHeld: true` in the same SQLite transaction until `drain_dispatches` or restart recovery
        verifies physical process-group drain.
        """
        row = conn.execute(
            "SELECT dispatch_id, status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
            "WHERE dispatch_id = ? AND status IN ('running','verifying')",
            (dispatch_id,),
        ).fetchone()
        if not row:
            return None, False
        self.clear_live_progress(dispatch_id)
        meta = _json_loads(row["proc_meta_json"], {})
        if not isinstance(meta, dict):
            meta = {}
        meta_state = str(meta.get("state") or "")
        already_held = self._is_dispatch_drain_held(row)
        needs_hold = (
            already_held
            or row["pid"] is not None
            or row["pgid"] is not None
            or meta_state in ("launching", "running", "cleanup_pending")
            or meta.get("workerEntered") is True
            or meta.get("drainHeld") is True
            or meta.get("procDrainUnverified") is True
            or str(row["reason_code"] or "") == "orphan_process_drain_unverified"
        )
        eff_rc, eff_zh = (
            reason_label("orphan_process_drain_unverified")
            if already_held
            else (reason_code, reason_zh)
        )
        if needs_hold:
            held_meta = {**meta, "drainHeld": True}
            if held_meta.get("state") == "drained":
                held_meta["state"] = "running"
            proc_meta_sql = _json_dumps(held_meta)
        else:
            proc_meta_sql = row["proc_meta_json"]
        conn.execute(
            "UPDATE dispatches SET status = 'cancelled', reason_code = ?, reason_zh = ?, "
            "proc_meta_json = ?, ended_at = ? WHERE dispatch_id = ?",
            (eff_rc, eff_zh, proc_meta_sql, now, dispatch_id),
        )
        return (int(row["pid"]) if row["pid"] else None), needs_hold

    def _apply_drain_held_locked(
        self,
        conn: sqlite3.Connection,
        pending: list[dict[str, Any]],
        row: sqlite3.Row,
        *,
        now: str,
    ) -> bool:
        """Atomically persist unverified drain-hold on `row` and block any still-queued task for that card.

        Monotonic: never overwrites a dispatch already authoritatively confirmed `drained`.
        Returns True if the hold was applied, False if the dispatch was already confirmed drained.
        """
        if self._is_dispatch_confirmed_drained(row):
            return False
        _, zh_held = reason_label("orphan_process_drain_unverified")
        meta = _json_loads(row["proc_meta_json"], {})
        if not isinstance(meta, dict):
            meta = {}
        held_meta = {**meta, "drainHeld": True}
        if held_meta.get("state") == "drained":
            held_meta["state"] = "running"
        conn.execute(
            "UPDATE dispatches SET reason_code = ?, reason_zh = ?, proc_meta_json = ? WHERE dispatch_id = ?",
            ("orphan_process_drain_unverified", zh_held, _json_dumps(held_meta), row["dispatch_id"]),
        )
        task = conn.execute(
            "SELECT status FROM tasks WHERE run_id = ? AND card_id = ?",
            (row["run_id"], row["card_id"]),
        ).fetchone()
        if task and task["status"] == "queued":
            conn.execute(
                "UPDATE tasks SET status = 'blocked_failed', active_dispatch_id = NULL, "
                "reason_code = ?, reason_zh = ?, ended_at = ?, updated_at = ? "
                "WHERE run_id = ? AND card_id = ?",
                ("orphan_process_drain_unverified", zh_held, now, now, row["run_id"], row["card_id"]),
            )
            self._cascade_upstream_failure(conn, str(row["run_id"]), now)
            self._recompute_run_status(conn, pending, str(row["run_id"]), now)
        return True

    def drain_dispatches(
        self,
        dispatch_ids: Iterable[str],
        *,
        drain_orphan: Callable[[dict[str, Any]], tuple[bool, list[int]]],
    ) -> tuple[bool, list[str]]:
        """Verify physical drain of cancelled dispatches using full persisted identity (pid/pgid/procMeta/worktree).

        Symmetric CAS on BOTH success and failure:
        - Clears `drainHeld` ONLY on the exact verified generation.
        - On failure, re-checks current DB state inside `_tx()`: if the dispatch was already
          confirmed `drained` concurrently (by worker or another request), never overwrites it;
          if its identity updated (e.g., `launching` gained a real PID/PGID), re-probes it.
        """
        ids = list(dict.fromkeys(str(d) for d in dispatch_ids if d))
        if not ids:
            return True, []
        unverified: list[str] = []
        for did in ids:
            verified_clean = False
            recorded_unverified = False
            for _attempt in range(3):
                with self._read() as conn:
                    row = conn.execute(
                        "SELECT dispatch_id, run_id, card_id, status, pid, pgid, reason_code, proc_meta_json, worktree_path "
                        "FROM dispatches WHERE dispatch_id = ?",
                        (did,),
                    ).fetchone()
                if not row or not self._is_dispatch_drain_held(row):
                    verified_clean = True
                    break
                snap_pid = row["pid"]
                snap_pgid = row["pgid"]
                snap_meta_raw = row["proc_meta_json"]
                meta = _json_loads(snap_meta_raw, {})
                if not isinstance(meta, dict):
                    meta = {}
                snap_pid_int = int(snap_pid) if snap_pid is not None else None
                snap_pgid_int = int(snap_pgid) if snap_pgid is not None else None
                if self._has_sql_json_proc_conflict(meta, pid=snap_pid_int, pgid=snap_pgid_int):
                    drained = False
                else:
                    drained, _ = drain_orphan({
                        "dispatchId": did,
                        "pid": snap_pid_int,
                        "pgid": snap_pgid_int,
                        "procMeta": meta,
                        "worktreePath": str(row["worktree_path"] or ""),
                    })
                with self._tx() as (conn, pending):
                    cur = conn.execute(
                        "SELECT dispatch_id, run_id, card_id, status, pid, pgid, reason_code, proc_meta_json "
                        "FROM dispatches WHERE dispatch_id = ?",
                        (did,),
                    ).fetchone()
                    if not cur or not self._is_dispatch_drain_held(cur):
                        # Already authoritatively drained by worker or concurrent request — monotonic!
                        verified_clean = True
                        break
                    if (cur["pid"], cur["pgid"], cur["proc_meta_json"]) != (snap_pid, snap_pgid, snap_meta_raw):
                        # Late registration updated this dispatch while probing -> re-probe updated identity!
                        continue
                    if drained:
                        conn.execute(
                            "UPDATE dispatches SET pid = NULL, pgid = NULL, proc_meta_json = ? WHERE dispatch_id = ?",
                            (_json_dumps({**meta, "state": "drained", "drainHeld": False, "procDrainUnverified": False, "identityConflict": False}), did),
                        )
                        verified_clean = True
                        break
                    # Same unverified held generation: persist fail-closed hold atomically inside this tx.
                    self._apply_drain_held_locked(conn, pending, cur, now=utcnow())
                    recorded_unverified = True
                    verified_clean = False
                    break
            if not verified_clean:
                if not recorded_unverified:
                    with self._tx() as (conn, pending):
                        cur = conn.execute(
                            "SELECT dispatch_id, run_id, card_id, status, pid, pgid, reason_code, proc_meta_json "
                            "FROM dispatches WHERE dispatch_id = ?",
                            (did,),
                        ).fetchone()
                        if not cur or not self._is_dispatch_drain_held(cur):
                            verified_clean = True
                        else:
                            self._apply_drain_held_locked(conn, pending, cur, now=utcnow())
                if not verified_clean:
                    unverified.append(did)
        if unverified:
            return False, unverified
        return True, []

    def mark_dispatches_drain_held(self, dispatch_ids: Iterable[str]) -> None:
        """Mark cancelled dispatches physically drain-held when drain could not be verified (monotonic: never flips confirmed drained)."""
        ids = [str(d) for d in dispatch_ids if d]
        if not ids:
            return
        now = utcnow()
        with self._tx() as (conn, pending):
            for did in ids:
                row = conn.execute(
                    "SELECT dispatch_id, run_id, card_id, status, pid, pgid, reason_code, proc_meta_json "
                    "FROM dispatches WHERE dispatch_id = ?",
                    (did,),
                ).fetchone()
                if not row:
                    continue
                self._apply_drain_held_locked(conn, pending, row, now=now)

    def recover_orphaned_dispatches(
        self,
        *,
        is_pid_alive: Callable[[int], bool] | None = None,
        drain_orphan: Callable[[dict[str, Any]], tuple[bool, list[int]]] | None = None,
        current_incarnation_id: str = "",
        runtime: Any | None = None,
    ) -> tuple[int, list[int]]:
        """On daemon startup, drain & verify prior-incarnation active or drain-held dispatches before settling."""
        with self._read() as conn:
            stale = conn.execute(
                "SELECT d.dispatch_id, d.status, d.reason_code, d.pid, d.pgid, d.proc_meta_json, "
                "d.worktree_path, d.incarnation_id, r.task_ref "
                "FROM dispatches d "
                "LEFT JOIN runs r ON r.run_id = d.run_id "
                "WHERE d.status IN ('running','verifying') "
                f"   OR {self._drain_held_sql_predicate('d.')}"
            ).fetchall()
        recovered = 0
        orphan_pids: list[int] = []
        cleared_task_refs: list[str] = []
        for row in stale:
            inc = str(row["incarnation_id"] or "")
            if current_incarnation_id and inc == current_incarnation_id:
                continue
            pid = int(row["pid"]) if row["pid"] is not None else None
            pgid = int(row["pgid"]) if row["pgid"] is not None else None
            proc_meta = _json_loads(row["proc_meta_json"], {})
            if not isinstance(proc_meta, dict):
                proc_meta = {}
            was_settled_held = str(row["status"] or "") in ("failed", "cancelled")
            if was_settled_held and not self._is_dispatch_drain_held(row):
                continue
            if drain_orphan is not None:
                if self._has_sql_json_proc_conflict(proc_meta, pid=pid, pgid=pgid):
                    drained, killed_ids = False, []
                else:
                    drained, killed_ids = drain_orphan({
                        "dispatchId": str(row["dispatch_id"]),
                        "pid": pid,
                        "pgid": pgid,
                        "procMeta": proc_meta,
                        "worktreePath": str(row["worktree_path"] or ""),
                    })
                orphan_pids.extend(int(x) for x in killed_ids if type(x) is int and x > 0)
                if was_settled_held:
                    if drained:
                        cleared_ok = False
                        with self._tx() as (conn, _):
                            cur = conn.execute(
                                "SELECT status, pid, pgid, reason_code, proc_meta_json FROM dispatches WHERE dispatch_id = ?",
                                (row["dispatch_id"],),
                            ).fetchone()
                            if (
                                cur
                                and self._is_dispatch_drain_held(cur)
                                and (cur["pid"], cur["pgid"], cur["proc_meta_json"])
                                == (row["pid"], row["pgid"], row["proc_meta_json"])
                            ):
                                cur_meta = _json_loads(cur["proc_meta_json"], {})
                                if not isinstance(cur_meta, dict):
                                    cur_meta = {}
                                conn.execute(
                                    "UPDATE dispatches SET pid = NULL, pgid = NULL, proc_meta_json = ? WHERE dispatch_id = ?",
                                    (_json_dumps({**cur_meta, "state": "drained", "drainHeld": False, "procDrainUnverified": False, "identityConflict": False}), row["dispatch_id"]),
                                )
                                cleared_ok = True
                        if cleared_ok:
                            recovered += 1
                            if row["task_ref"] and str(row["task_ref"]) not in cleared_task_refs:
                                cleared_task_refs.append(str(row["task_ref"]))
                    else:
                        self.mark_dispatches_drain_held([str(row["dispatch_id"])])
                    continue
                if not drained:
                    self.finish_dispatch(
                        row["dispatch_id"],
                        passed=False,
                        reason_code="orphan_process_drain_unverified",
                        summary="重启恢复时无法确认旧执行进程组已排空，已阻断自动续派，请人工核查后再重试。",
                    )
                    recovered += 1
                    continue
            else:
                if was_settled_held:
                    continue
                if pid and (is_pid_alive is None or is_pid_alive(pid)):
                    orphan_pids.append(pid)
            if drain_orphan is not None:
                self.finish_dispatch(
                    row["dispatch_id"],
                    passed=False,
                    reason_code="headless_runner_interrupted",
                    _verified_drain_cas=(row["status"], row["pid"], row["pgid"], row["proc_meta_json"]),
                )
                if (
                    not self.is_dispatch_drain_held(str(row["dispatch_id"]))
                    and row["task_ref"]
                    and str(row["task_ref"]) not in cleared_task_refs
                ):
                    cleared_task_refs.append(str(row["task_ref"]))
            else:
                self.finish_dispatch(row["dispatch_id"], passed=False, reason_code="headless_runner_interrupted")
            recovered += 1
        if runtime is not None:
            # Also catch terminal non-held worktrees whose drain was confirmed & persisted right before
            # an abrupt exit skipped scheduler._execute_job's finally cleanup (R8 P2). Uses the shared
            # `_collect_drain_held_sets` (protecting both v0.5.0 holds and legacy v0.4.0 cancelled rows
            # with unverified PID/PGID) and `existing_only=True` so already-removed paths never re-run Git.
            with self._read() as conn:
                terminal_wt_rows = conn.execute(
                    "SELECT DISTINCT r.run_id, r.task_ref, t.card_id, "
                    "t.worktree_path AS task_wt, d.worktree_path AS disp_wt "
                    "FROM runs r "
                    "JOIN tasks t ON t.run_id = r.run_id "
                    "LEFT JOIN dispatches d ON d.run_id = t.run_id AND d.card_id = t.card_id "
                    "WHERE r.status IN ('accepted','failed','cancelled') "
                    "AND t.status IN ('passed','failed_exhausted','blocked_failed','cancelled') "
                    "AND (r.status = 'accepted' OR t.status != 'passed') "
                    "AND (COALESCE(t.worktree_path, '') != '' OR COALESCE(d.worktree_path, '') != '')"
                ).fetchall()
                held_cards, held_wts = self._collect_drain_held_sets(conn)
                retained_cards, retained_wts = self._collect_retained_worktree_sets(conn)
            protected_cards = held_cards | retained_cards
            protected_wts = set(held_wts) | set(retained_wts)
            for wt_item in list(held_wts):
                norm_wt = self._normalize_wt_key(wt_item)
                if norm_wt:
                    protected_wts.add(norm_wt)
            for tr in terminal_wt_rows:
                tref = str(tr["task_ref"] or "")
                if not tref or tref in cleared_task_refs:
                    continue
                if (str(tr["run_id"]), str(tr["card_id"])) in protected_cards:
                    continue
                for wt_cand in (tr["task_wt"], tr["disp_wt"]):
                    if not wt_cand:
                        continue
                    wt_str = str(wt_cand)
                    if wt_str in protected_wts or self._normalize_wt_key(wt_str) in protected_wts:
                        continue
                    if Path(wt_str).exists():
                        cleared_task_refs.append(tref)
                        break
            for tref in cleared_task_refs:
                self.prune_terminal_worktrees(runtime, tref, existing_only=True)
        return recovered, orphan_pids

    # ── Task management actions (cancel / retry_card / accept / archive / rename / delete / move) ──

    def _resolve_run_row(self, conn: sqlite3.Connection, ref: str) -> sqlite3.Row | None:
        clean = str(ref or "").strip()
        if not clean:
            return None
        return conn.execute(
            "SELECT * FROM runs WHERE (task_ref = ? OR request_id = ? OR run_id = ?) AND deleted = 0",
            (clean, clean, clean),
        ).fetchone()

    def prune_terminal_worktrees(self, runtime: Any, ref: str = "", *, existing_only: bool = False) -> None:
        params: list[Any] = []
        ref_clause = ""
        if ref:
            ref_clause = " AND (r.task_ref = ? OR r.request_id = ? OR r.run_id = ?)"
            params.extend((ref, ref, ref))
        with self._read() as conn:
            rows = conn.execute(
                "SELECT r.run_id AS run_id, t.card_id AS card_id, "
                "p.workspace_path AS repo_path, t.worktree_path AS task_worktree_path, "
                "t.branch_name AS task_branch_name, d.worktree_path AS dispatch_worktree_path, "
                "d.branch_name AS dispatch_branch_name "
                "FROM runs r "
                "JOIN projects p ON p.project_id = r.project_id "
                "JOIN tasks t ON t.run_id = r.run_id "
                "LEFT JOIN dispatches d ON d.run_id = t.run_id AND d.card_id = t.card_id "
                "WHERE r.status IN ('accepted','failed','cancelled') "
                "AND t.status IN ('passed','failed_exhausted','blocked_failed','cancelled') "
                "AND (r.status = 'accepted' OR t.status != 'passed')" + ref_clause,
                params,
            ).fetchall()
            held_cards, held_worktrees = self._collect_drain_held_sets(conn)
            retained_cards, retained_worktrees = self._collect_retained_worktree_sets(conn)

        protected_cards = held_cards | retained_cards
        protected_worktrees = set(held_worktrees) | set(retained_worktrees)
        for wt_item in list(held_worktrees):
            norm_wt = self._normalize_wt_key(wt_item)
            if norm_wt:
                protected_worktrees.add(norm_wt)

        candidates: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            card_key = (str(row["run_id"]), str(row["card_id"]))
            for worktree_path, branch_name in (
                (row["task_worktree_path"], row["task_branch_name"]),
                (row["dispatch_worktree_path"], row["dispatch_branch_name"]),
            ):
                if not worktree_path:
                    continue
                wt_str = str(worktree_path)
                if (
                    card_key in protected_cards
                    or wt_str in protected_worktrees
                    or self._normalize_wt_key(wt_str) in protected_worktrees
                ):
                    continue
                if existing_only and not Path(str(worktree_path)).exists():
                    continue
                key = (str(row["repo_path"]), str(worktree_path))
                if key in seen:
                    continue
                seen.add(key)
                candidates.append({
                    "repo_path": row["repo_path"],
                    "worktree_path": worktree_path,
                    "branch_name": branch_name or "",
                })
        if not candidates:
            return

        try:
            prune_many = getattr(runtime, "prune_terminal_worktrees", None)
        except (AttributeError, NotImplementedError):
            prune_many = None
        if prune_many is not None:
            try:
                prune_many(candidates)
            except Exception:
                pass
            return
        try:
            prune_one = getattr(runtime, "prune_worktree", None)
        except (AttributeError, NotImplementedError):
            return
        if prune_one is None:
            return
        for item in candidates:
            try:
                prune_one(**item)
            except Exception:
                pass

    def _resolve_task_ref_unlocked(self, ref: str) -> str:
        with self._read() as conn:
            row = self._resolve_run_row(conn, ref)
            return str(row["task_ref"]) if row else ""

    def cancel_run(
        self,
        ref: str,
        runtime: Any | None = None,
        *,
        reason: str = "task_cancelled",
        prune: bool = True,
        expected_status: str | None = None,
    ) -> tuple[dict[str, Any], list[int], list[str]]:
        """Cancel a run atomically (serialized with accept/merge) and return (detail, active_pids, cancelled_ids)."""
        resolved_ref = self._resolve_task_ref_unlocked(ref)
        if not resolved_ref:
            raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
        now = utcnow()
        pids: list[int] = []
        cancelled_ids: list[str] = []
        with self._get_accept_lock(resolved_ref):
            with self._tx() as (conn, pending):
                row = self._resolve_run_row(conn, resolved_ref)
                if not row:
                    raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
                if expected_status is not None and row["status"] != expected_status:
                    raise StoreError(
                        "invalid_run_state",
                        f"任务当前状态 {row['status']} 与预期 {expected_status} 不符",
                        status=409,
                    )
                if row["status"] == "accepted":
                    raise StoreError("cannot_cancel_accepted", "已验收合入的任务不能取消", status=409)
                if row["status"] == "cancelled":
                    detail = self._project_run_detail_conn(conn, row["task_ref"])
                    task_ref = row["task_ref"]
                else:
                    run_id = row["run_id"]
                    for d in conn.execute(
                        "SELECT dispatch_id FROM dispatches WHERE run_id = ? AND status IN ('running','verifying')",
                        (run_id,),
                    ).fetchall():
                        did = str(d["dispatch_id"])
                        cancelled_ids.append(did)
                        d_pid, _ = self._cancel_active_dispatch_locked(
                            conn,
                            did,
                            reason_code="task_cancelled",
                            reason_zh="已取消",
                            now=now,
                        )
                        if d_pid is not None:
                            pids.append(d_pid)
                    conn.execute(
                        "UPDATE tasks SET status = 'cancelled', active_dispatch_id = NULL, "
                        "reason_code = 'task_cancelled', reason_zh = '已取消', ended_at = ?, updated_at = ? "
                        "WHERE run_id = ? AND status IN ('queued','running','verifying')",
                        (now, now, run_id),
                    )
                    conn.execute("UPDATE runs SET status = 'cancelled', updated_at = ? WHERE run_id = ?", (now, run_id))
                    if row["request_id"]:
                        conn.execute(
                            "UPDATE approvals SET outcome = 'cancelled', decided_at = COALESCE(decided_at, ?) WHERE request_id = ?",
                            (now, row["request_id"]),
                        )
                    self._append_event(
                        conn, pending,
                        kind="workbench_sync", project_id=row["project_id"], task_ref=row["task_ref"],
                        text=f"任务已取消 ({reason})", meta={"status": "cancelled", "reason": reason},
                    )
                    self._settle_unreachable_queued_mentions_conn(
                        conn, pending, run_id, row["task_ref"], now=now, reason_override="task_cancelled", force_all=True,
                    )
                    detail = self._project_run_detail_conn(conn, row["task_ref"])
                    task_ref = row["task_ref"]
        if prune:
            self.prune_terminal_worktrees(runtime or LocalWorktreeRuntime(), task_ref)
        return detail, pids, cancelled_ids

    @staticmethod
    def _collect_transitive_dependents(all_rows: list[sqlite3.Row], root_ids: set[str]) -> list[sqlite3.Row]:
        affected = set(root_ids)
        while True:
            added = False
            for r in all_rows:
                cid = str(r["card_id"])
                if cid in affected:
                    continue
                deps = _json_loads(r["depends_on_json"], [])
                if any(str(d) in affected for d in deps):
                    affected.add(cid)
                    added = True
            if not added:
                break
        return [r for r in all_rows if str(r["card_id"]) in affected and str(r["card_id"]) not in root_ids]

    @staticmethod
    def _collect_reacquired_paths(
        all_rows: list[sqlite3.Row],
        root_ids: set[str],
        downstream_rows: list[sqlite3.Row],
    ) -> list[str]:
        """Collect write paths for all cards that will be active/requeued (roots + reset/reopened dependents)."""
        by_id = {str(r["card_id"]): r for r in all_rows}
        sim_status: dict[str, str] = {str(r["card_id"]): str(r["status"]) for r in all_rows}
        sim_reason: dict[str, str] = {str(r["card_id"]): str(r["reason_code"] or "") for r in all_rows}
        active_ids: set[str] = set()
        for cid in root_ids:
            if cid in by_id:
                sim_status[cid] = "queued"
                sim_reason[cid] = "rework"
                active_ids.add(cid)
        for dr in downstream_rows:
            dcid = str(dr["card_id"])
            if sim_status.get(dcid) in ("queued", "running", "verifying", "passed"):
                sim_status[dcid] = "queued"
                sim_reason[dcid] = "upstream_rework_reset"
                active_ids.add(dcid)
        # Simulate reopening blocked_failed cards whose upstream_dependency_failed block clears
        while True:
            bad_ids = {cid for cid, st in sim_status.items() if st in ("failed_exhausted", "blocked_failed", "cancelled")}
            reopened = False
            for r in all_rows:
                cid = str(r["card_id"])
                if sim_status.get(cid) == "blocked_failed" and sim_reason.get(cid) == "upstream_dependency_failed":
                    deps = _json_loads(r["depends_on_json"], [])
                    if not any(d in bad_ids for d in deps):
                        sim_status[cid] = "queued"
                        sim_reason[cid] = ""
                        active_ids.add(cid)
                        reopened = True
            if not reopened:
                break
        paths: list[str] = []
        for cid in active_ids:
            r = by_id.get(cid)
            if r is not None:
                paths.extend(_json_loads(r["paths_json"], []))
        return paths

    def retry_card(
        self,
        ref: str,
        *,
        card_id: str,
        exclude_role: str = "",
        expected_dispatch_id: str = "",
        drain_orphan: Callable[[dict[str, Any]], tuple[bool, list[int]]] | None = None,
    ) -> tuple[dict[str, Any], list[int], list[str]]:
        resolved_ref = self._resolve_task_ref_unlocked(ref)
        if not resolved_ref:
            raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
        now = utcnow()
        pids: list[int] = []
        cancelled_ids: list[str] = []
        with self._get_accept_lock(resolved_ref):
            with self._tx() as (conn, pending):
                row = self._resolve_run_row(conn, resolved_ref)
                if not row:
                    raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
                if row["status"] == "pending_approval":
                    raise StoreError("cannot_retry_unapproved", "待批准任务请先批准开工", status=409)
                if row["status"] in ("accepted", "cancelled"):
                    raise StoreError("run_already_terminal", "已验收或已取消的任务无法重试单卡", status=409)
                run_id = row["run_id"]
                task = conn.execute("SELECT * FROM tasks WHERE run_id = ? AND card_id = ?", (run_id, card_id)).fetchone()
                if not task:
                    raise StoreError("card_not_found", f"未找到卡片: {card_id}", status=404)
                if expected_dispatch_id:
                    current_dispatch_id = str(task["active_dispatch_id"] or "")
                    if not current_dispatch_id:
                        latest_dispatch = conn.execute(
                            "SELECT dispatch_id FROM dispatches WHERE run_id = ? AND card_id = ? "
                            "ORDER BY attempt DESC, rowid DESC LIMIT 1",
                            (run_id, card_id),
                        ).fetchone()
                        current_dispatch_id = str(latest_dispatch["dispatch_id"] or "") if latest_dispatch else ""
                    if not current_dispatch_id or current_dispatch_id != expected_dispatch_id:
                        raise StoreError(
                            "dispatch_mismatch",
                            "卡片执行批次已变化，请刷新后重试",
                            status=409,
                            details={
                                "cardId": card_id,
                                "expectedDispatchId": expected_dispatch_id,
                                "currentDispatchId": current_dispatch_id or None,
                            },
                        )
                all_rows = conn.execute("SELECT * FROM tasks WHERE run_id = ?", (run_id,)).fetchall()
                downstream_rows = self._collect_transitive_dependents(all_rows, {card_id})
                # Fail-closed physical drain check on root card and all reopened downstream cards (P1-2)
                self._verify_and_clear_card_drain_holds(
                    conn,
                    run_id,
                    [card_id, *(str(dr["card_id"]) for dr in downstream_rows)],
                    drain_orphan=drain_orphan,
                )

                # Always check cross-run write-path conflict for all reacquired root + reset/reopened dependent paths
                # (never exempt `running` parent runs — failed cards may have been legitimately claimed by another run!)
                check_paths = self._collect_reacquired_paths(all_rows, {card_id}, downstream_rows)
                if check_paths:
                    other_active = conn.execute(
                        "SELECT r.task_ref, t.card_id, t.paths_json FROM tasks t JOIN runs r ON r.run_id = t.run_id "
                        "WHERE r.project_id = ? AND r.run_id != ? AND r.deleted = 0 "
                        "AND r.status IN ('pending_approval','running','ready_to_accept') "
                        "AND t.status IN ('queued','running','verifying','passed')",
                        (row["project_id"], run_id),
                    ).fetchall()
                    for at in other_active:
                        if _path_lists_overlap(check_paths, _json_loads(at["paths_json"], [])):
                            raise StoreError(
                                "active_write_paths_conflict",
                                f"重试路径与任务 {at['task_ref']} ({at['card_id']}) 冲突",
                                status=409,
                                details={"conflictingTaskRefs": [at["task_ref"]]},
                            )

                # P1-2: Compute the EXACT set of tasks that will actually be reopened, and verify/consume
                # controlled_op readback grants ONLY for cards in that exact reopen set!
                reopen_tasks = self._compute_reopened_tasks_locked(conn, run_id, [task], downstream_rows)
                reopen_ids = {str(rt["card_id"]) for rt in reopen_tasks}
                self._verify_and_consume_controlled_op_grants_locked(
                    conn,
                    row,
                    reopen_tasks,
                    now=now,
                )

                if task["active_dispatch_id"]:
                    did = str(task["active_dispatch_id"])
                    cancelled_ids.append(did)
                    d_pid, _ = self._cancel_active_dispatch_locked(
                        conn,
                        did,
                        reason_code="pool_card_retry_requested",
                        reason_zh="人工单卡重试切池",
                        now=now,
                    )
                    if d_pid is not None:
                        pids.append(d_pid)
                excluded = {
                    str(r).strip().lower()
                    for r in _json_loads(task["excluded_roles_json"], [])
                    if str(r).strip()
                }
                policy_excluded = {
                    str(r).strip().lower()
                    for r in _json_loads(
                        task["policy_excluded_roles_json"] if "policy_excluded_roles_json" in task.keys() else "[]",
                        [],
                    )
                    if str(r).strip()
                }
                if not policy_excluded and str(task["reason_code"] or "") in REMOTE_POLICY_EXCLUDE_ROLE_REASONS:
                    policy_excluded = set(excluded)
                excluded |= policy_excluded
                if exclude_role:
                    excluded.add(exclude_role.strip().lower())
                elif task["assigned_role"]:
                    excluded.add(str(task["assigned_role"]).lower())
                eligible = {
                    str(r).strip().lower()
                    for r in _json_loads(task["eligible_roles_json"], list(_active_roles()))
                    if str(r).strip()
                }
                valid_targets = set(_active_roles()) | set(_pull_worker_roles())
                valid_eligible = eligible & valid_targets
                if not (valid_eligible - policy_excluded):
                    raise StoreError(
                        "rework_no_eligible_roles",
                        f"卡片 {card_id} 无剩余可认领角色（已被策略排除或无可用执行端），请先调整可用角色后再重试",
                        status=409,
                    )
                if not (valid_eligible - excluded):
                    excluded = set(policy_excluded)  # reset soft exclusions only; never clear policy exclusions
                new_max = max(int(task["max_attempts"]), int(task["attempt"]) + 1)
                conn.execute(
                    "UPDATE tasks SET status = 'queued', active_dispatch_id = NULL, commit_sha = NULL, "
                    "delivery_json = NULL, verify_failure_json = NULL, excluded_roles_json = ?, "
                    "policy_excluded_roles_json = ?, "
                    "max_attempts = ?, infra_retries = 0, reason_code = 'pool_card_retry_requested', reason_zh = '人工单卡重试切池', "
                    "ended_at = NULL, updated_at = ? WHERE run_id = ? AND card_id = ?",
                    (_json_dumps(sorted(excluded)), _json_dumps(sorted(policy_excluded)), new_max, now, run_id, card_id),
                )
                # Reset ONLY downstream cards belonging to the verified `reopen_ids` set!
                for dr in downstream_rows:
                    dr_cid = str(dr["card_id"])
                    if dr_cid not in reopen_ids:
                        continue
                    if dr["active_dispatch_id"]:
                        dr_did = str(dr["active_dispatch_id"])
                        cancelled_ids.append(dr_did)
                        dr_pid, _ = self._cancel_active_dispatch_locked(
                            conn,
                            dr_did,
                            reason_code="upstream_rework_reset",
                            reason_zh="上游卡片重试，重新排队",
                            now=now,
                        )
                        if dr_pid is not None:
                            pids.append(dr_pid)
                    if dr["status"] in ("passed", "running", "verifying"):
                        dr_max = max(int(dr["max_attempts"]), int(dr["attempt"]) + 1)
                        conn.execute(
                            "UPDATE tasks SET status = 'queued', active_dispatch_id = NULL, commit_sha = NULL, "
                            "delivery_json = NULL, verify_failure_json = NULL, max_attempts = ?, infra_retries = 0, "
                            "reason_code = 'upstream_rework_reset', reason_zh = '上游卡片重试，重新排队', "
                            "ended_at = NULL, updated_at = ? WHERE run_id = ? AND card_id = ?",
                            (dr_max, now, run_id, dr_cid),
                        )
                    elif dr["status"] == "blocked_failed" and dr["reason_code"] == "upstream_dependency_failed":
                        conn.execute(
                            "UPDATE tasks SET status = 'queued', reason_code = NULL, reason_zh = NULL, "
                            "ended_at = NULL, updated_at = ? WHERE run_id = ? AND card_id = ?",
                            (now, run_id, dr_cid),
                        )
                conn.execute(
                    "UPDATE runs SET status = 'running', review_result_json = NULL, "
                    "notify_epoch = COALESCE(notify_epoch, 1) + 1, updated_at = ? WHERE run_id = ?",
                    (now, run_id),
                )
                self._clear_retryable_terminal_notify_dedup_conn(conn, row["task_ref"])
                self._append_event(
                    conn, pending,
                    kind="workbench_sync", project_id=row["project_id"], task_ref=row["task_ref"],
                    text=f"重新排队卡片 {card_id}", meta={"cardId": card_id, "excludedRoles": sorted(excluded)},
                )
                detail = self._project_run_detail_conn(conn, row["task_ref"])
        return detail, pids, cancelled_ids

    def save_run_review_result(
        self,
        ref: str,
        review_result: dict[str, Any],
        *,
        expected_fingerprint: str = "",
    ) -> dict[str, Any]:
        """Atomically persist a read-only committee review bound to `expected_fingerprint`."""
        resolved_ref = self._resolve_task_ref_unlocked(ref)
        if not resolved_ref:
            raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
        now = utcnow()
        with self._get_accept_lock(resolved_ref):
            with self._tx() as (conn, pending):
                row = self._resolve_run_row(conn, resolved_ref)
                if not row:
                    raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
                if row["archived"]:
                    raise StoreError("task_archived", "归档任务不可写入新的审查结果", status=409)
                if row["status"] in ("accepted", "cancelled"):
                    raise StoreError("run_already_terminal", "已验收或已取消的任务不可写入新的审查结果", status=409)
                cur_detail = self._project_run_detail_conn(conn, row["task_ref"])
                cur_fp = str(cur_detail.get("diffFingerprint") or "")
                if expected_fingerprint and cur_fp != expected_fingerprint:
                    raise StoreError("review_diff_stale", "代码提交在审查期间已变化，本次审查结果已失效，请重新审查", status=409)
                stored = dict(review_result)
                review_id = f"rev-{uuid.uuid4().hex[:16]}"
                stored["reviewId"] = review_id
                stored["taskRef"] = row["task_ref"]
                stored["projectId"] = row["project_id"]
                stored["diffFingerprint"] = cur_fp
                stored.setdefault("createdAt", now)
                ev_kind = "review_blocked" if stored.get("blocksRelease") else "review_committee"
                ev = self._append_event(
                    conn, pending,
                    kind=ev_kind,
                    project_id=row["project_id"],
                    task_ref=row["task_ref"],
                    sender_role=row["lead_role"] or "codex",
                    text=str(stored.get("summary") or "只读对抗审查已完成"),
                    meta={
                        "reviewId": review_id,
                        "taskRef": row["task_ref"],
                        "projectId": row["project_id"],
                        "createdAt": stored["createdAt"],
                        "mode": stored.get("mode", "committee"),
                        "verdict": stored.get("verdict", "concern"),
                        "blocksRelease": bool(stored.get("blocksRelease")),
                        "independentReview": True,
                        "advisoryOnly": False,
                        "reviewSource": stored.get("reviewSource", "local_readonly_committee"),
                        "triggeredBy": stored.get("triggeredBy", "manual"),
                        "diffFingerprint": stored.get("diffFingerprint", ""),
                        "incomplete": bool(stored.get("incomplete")),
                        "degradedSingleReviewer": bool(stored.get("degradedSingleReviewer")),
                        "blockerCount": int(stored.get("blockerCount") or 0),
                        "concernCount": int(stored.get("concernCount") or 0),
                        "findings": stored.get("findings") or [],
                        "reviewers": stored.get("reviewers") or [],
                    },
                )
                review_seq = int(ev["seq"])
                stored["reviewSeq"] = review_seq
                ev["meta"]["reviewSeq"] = review_seq
                conn.execute(
                    "UPDATE events SET meta_json = ? WHERE seq = ?",
                    (_json_dumps(ev["meta"]), review_seq),
                )
                conn.execute(
                    "UPDATE runs SET review_result_json = ?, updated_at = ? WHERE run_id = ?",
                    (_json_dumps(stored), now, row["run_id"]),
                )
                return self._project_run_detail_conn(conn, row["task_ref"])

    def rework_cards_from_review(
        self,
        ref: str,
        *,
        feedback_by_card: dict[str, str] | None = None,
        requested_card_ids: list[str] | None = None,
        expected_review_id: str = "",
        expected_review_fingerprint: str = "",
        require_review_identity: bool = False,
        exclude_previous_role: bool = False,
        drain_orphan: Callable[[dict[str, Any]], tuple[bool, list[int]]] | None = None,
    ) -> tuple[dict[str, Any], list[int], list[str], list[str]]:
        """Re-queue targeted cards (plus transitive downstream DAG dependents) with `[REVIEW_COMMITTEE_FEEDBACK]`.

        Verifies client-bound `(expected_review_id, expected_review_fingerprint)` and computes rework feedback
        atomically inside `_get_accept_lock` + `_tx()` so stale tabs can never act on an unseen review/diff.
        """
        if require_review_identity and (not expected_review_id or not expected_review_fingerprint):
            raise StoreError("review_identity_required", "缺少评审标识（reviewId / diffFingerprint），请刷新页面后重试", status=400)
        if feedback_by_card is not None and not feedback_by_card:
            raise StoreError("review_no_rework_targets", "没有可转返工的卡片", status=400)
        resolved_ref = self._resolve_task_ref_unlocked(ref)
        if not resolved_ref:
            raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
        now = utcnow()
        pids: list[int] = []
        cancelled_ids: list[str] = []
        reworked: list[str] = []
        with self._get_accept_lock(resolved_ref):
            with self._tx() as (conn, pending):
                row = self._resolve_run_row(conn, resolved_ref)
                if not row:
                    raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
                if row["archived"]:
                    raise StoreError("task_archived", "归档任务不可按评审意见转返工", status=409)
                if row["status"] in ("accepted", "cancelled", "pending_approval"):
                    raise StoreError("run_not_reworkable", f"当前任务状态 ({row['status']}) 不可按评审意见返工", status=409)
                if expected_review_id or expected_review_fingerprint or feedback_by_card is None:
                    cur_detail = self._project_run_detail_conn(conn, row["task_ref"])
                    cur_fp = str(cur_detail.get("diffFingerprint") or "")
                    cur_rev = cur_detail.get("reviewResult") if isinstance(cur_detail.get("reviewResult"), dict) else None
                    if not cur_rev:
                        raise StoreError("review_not_found", "当前任务暂无可转返工的只读评审记录", status=409)
                    if cur_rev.get("stale") is True:
                        raise StoreError("review_diff_stale", "评审记录已过期或已触发返工，请先重新审查", status=409)
                    if expected_review_fingerprint and (
                        cur_fp != expected_review_fingerprint
                        or str(cur_rev.get("diffFingerprint") or "") != expected_review_fingerprint
                    ):
                        raise StoreError("review_diff_stale", "代码提交已变化，评审记录已过期，请刷新后重新审查", status=409)
                    if expected_review_id and str(cur_rev.get("reviewId") or "") != expected_review_id:
                        raise StoreError("review_identity_mismatch", "当前页面展示的评审记录已更新，请刷新核对后再转返工", status=409)
                    if feedback_by_card is None:
                        from .review_committee import build_rework_plan_from_review
                        feedback_by_card = build_rework_plan_from_review(
                            cur_detail,
                            cur_rev,
                            requested_card_ids=requested_card_ids,
                        )
                        if not feedback_by_card:
                            raise StoreError("review_no_rework_targets", "评审意见未命中可返工的卡片", status=409)
                run_id = row["run_id"]

                all_rows = conn.execute("SELECT * FROM tasks WHERE run_id = ?", (run_id,)).fetchall()
                by_id = {str(r["card_id"]): r for r in all_rows}
                target_rows: list[tuple[sqlite3.Row, str]] = []
                root_ids: set[str] = set()
                for cid, fb_text in feedback_by_card.items():
                    t = by_id.get(cid)
                    if not t:
                        raise StoreError("card_not_found", f"未找到卡片: {cid}", status=404)
                    target_rows.append((t, str(fb_text or "")[:2000]))
                    root_ids.add(cid)

                downstream_rows = self._collect_transitive_dependents(all_rows, root_ids)
                # Fail-closed physical drain check on all reworked root + reopened downstream cards (P1-2)
                self._verify_and_clear_card_drain_holds(
                    conn,
                    run_id,
                    [*root_ids, *(str(dr["card_id"]) for dr in downstream_rows)],
                    drain_orphan=drain_orphan,
                )
                # Always check cross-run write-path conflicts transactionally for all reacquired root + dependent paths
                # (never exempt `running` parent runs — failed cards may have been legitimately claimed by another run!)
                all_target_paths = self._collect_reacquired_paths(all_rows, root_ids, downstream_rows)
                if all_target_paths:
                    other_active = conn.execute(
                        "SELECT r.task_ref, t.card_id, t.paths_json FROM tasks t JOIN runs r ON r.run_id = t.run_id "
                        "WHERE r.project_id = ? AND r.run_id != ? AND r.deleted = 0 "
                        "AND r.status IN ('pending_approval','running','ready_to_accept') "
                        "AND t.status IN ('queued','running','verifying','passed')",
                        (row["project_id"], run_id),
                    ).fetchall()
                    for at in other_active:
                        if _path_lists_overlap(all_target_paths, _json_loads(at["paths_json"], [])):
                            raise StoreError(
                                "active_write_paths_conflict",
                                f"返工路径与任务 {at['task_ref']} ({at['card_id']}) 冲突",
                                status=409,
                                details={"conflictingTaskRefs": [at["task_ref"]]},
                            )

                # P2-3: Refuse re-queuing target OR reopened downstream cards that have zero remaining
                # claimable roles (e.g. excluded by remote-policy denial) so rework never turns a
                # policy-blocked card into an unclaimable task that later fails with headless_launch_failed.
                reopen_tasks = self._compute_reopened_tasks_locked(
                    conn, run_id, [t for t, _ in target_rows], downstream_rows
                )
                reopen_ids = {str(rt["card_id"]) for rt in reopen_tasks}
                valid_targets = set(_active_roles()) | set(_pull_worker_roles())
                unclaimable_cards: list[dict[str, Any]] = []
                resolved_exclusions: dict[str, set[str]] = {}
                resolved_policy_exclusions: dict[str, set[str]] = {}
                target_id_set = {str(t["card_id"]) for t, _ in target_rows}
                for t in reopen_tasks:
                    cid = str(t["card_id"])
                    prior_excluded = {
                        str(r).strip().lower()
                        for r in _json_loads(t["excluded_roles_json"], [])
                        if str(r).strip()
                    }
                    policy_excluded = {
                        str(r).strip().lower()
                        for r in _json_loads(
                            t["policy_excluded_roles_json"] if "policy_excluded_roles_json" in t.keys() else "[]",
                            [],
                        )
                        if str(r).strip()
                    }
                    if not policy_excluded and str(t["reason_code"] or "") in REMOTE_POLICY_EXCLUDE_ROLE_REASONS:
                        policy_excluded = set(prior_excluded)
                    eligible = {
                        str(r).strip().lower()
                        for r in _json_loads(t["eligible_roles_json"], list(_active_roles()))
                        if str(r).strip()
                    }
                    valid_eligible = eligible & valid_targets
                    if not (valid_eligible - policy_excluded):
                        unclaimable_cards.append({
                            "cardId": cid,
                            "reasonCode": str(t["reason_code"] or ""),
                            "eligibleRoles": sorted(eligible),
                            "excludedRoles": sorted(policy_excluded),
                        })
                        continue
                    if cid not in target_id_set and not (valid_eligible - prior_excluded):
                        unclaimable_cards.append({
                            "cardId": cid,
                            "reasonCode": str(t["reason_code"] or ""),
                            "eligibleRoles": sorted(eligible),
                            "excludedRoles": sorted(prior_excluded),
                        })
                        continue
                    excluded = set(prior_excluded) | set(policy_excluded)
                    if cid in target_id_set and exclude_previous_role and t["assigned_role"]:
                        prev = str(t["assigned_role"]).strip().lower()
                        cand = excluded | {prev}
                        if valid_eligible - cand:
                            excluded = cand
                        else:
                            rot = set(policy_excluded) | {prev}
                            if valid_eligible - rot:
                                excluded = rot
                            else:
                                excluded = set(policy_excluded)
                    elif cid in target_id_set and not (valid_eligible - excluded):
                        unclaimable_cards.append({
                            "cardId": cid,
                            "reasonCode": str(t["reason_code"] or ""),
                            "eligibleRoles": sorted(eligible),
                            "excludedRoles": sorted(prior_excluded),
                        })
                        continue
                    if not (valid_eligible - excluded):
                        unclaimable_cards.append({
                            "cardId": cid,
                            "reasonCode": str(t["reason_code"] or ""),
                            "eligibleRoles": sorted(eligible),
                            "excludedRoles": sorted(excluded),
                        })
                    if cid in target_id_set:
                        resolved_exclusions[cid] = excluded
                        resolved_policy_exclusions[cid] = policy_excluded
                if unclaimable_cards:
                    bad_ids = ", ".join(item["cardId"] for item in unclaimable_cards)
                    raise StoreError(
                        "rework_no_eligible_roles",
                        f"卡片 {bad_ids} 无剩余可认领角色（已被策略排除或无可用执行端），请先调整可用角色后再转返工",
                        status=409,
                        details={"unclaimableCards": unclaimable_cards},
                    )

                # P1-2: Verify/consume controlled_op readback grants ONLY for cards in that exact reopen set!
                self._verify_and_consume_controlled_op_grants_locked(
                    conn,
                    row,
                    reopen_tasks,
                    now=now,
                )

                for t, fb_text in target_rows:
                    cid = str(t["card_id"])
                    if t["active_dispatch_id"]:
                        did = str(t["active_dispatch_id"])
                        cancelled_ids.append(did)
                        d_pid, _ = self._cancel_active_dispatch_locked(
                            conn,
                            did,
                            reason_code="review_rework_requested",
                            reason_zh="按评审意见转返工",
                            now=now,
                        )
                        if d_pid is not None:
                            pids.append(d_pid)
                    excluded = resolved_exclusions[cid]
                    policy_excluded = resolved_policy_exclusions[cid]
                    new_max = max(int(t["max_attempts"]), int(t["attempt"]) + 1)
                    conn.execute(
                        "UPDATE tasks SET status = 'queued', active_dispatch_id = NULL, commit_sha = NULL, "
                        "delivery_json = NULL, verify_failure_json = NULL, review_feedback = ?, "
                        "excluded_roles_json = ?, policy_excluded_roles_json = ?, max_attempts = ?, infra_retries = 0, "
                        "reason_code = 'review_rework_requested', reason_zh = '按评审意见转返工', "
                        "ended_at = NULL, updated_at = ? WHERE run_id = ? AND card_id = ?",
                        (fb_text, _json_dumps(sorted(excluded)), _json_dumps(sorted(policy_excluded)), new_max, now, run_id, cid),
                    )
                    reworked.append(cid)

                # Reset ONLY downstream DAG cards belonging to the verified `reopen_ids` set!
                for dr in downstream_rows:
                    dr_cid = str(dr["card_id"])
                    if dr_cid not in reopen_ids:
                        continue
                    if dr["active_dispatch_id"]:
                        dr_did = str(dr["active_dispatch_id"])
                        cancelled_ids.append(dr_did)
                        dr_pid, _ = self._cancel_active_dispatch_locked(
                            conn,
                            dr_did,
                            reason_code="upstream_rework_reset",
                            reason_zh="上游卡片返工，等待重新执行",
                            now=now,
                        )
                        if dr_pid is not None:
                            pids.append(dr_pid)
                    if dr["status"] in ("passed", "running", "verifying"):
                        dr_max = max(int(dr["max_attempts"]), int(dr["attempt"]) + 1)
                        conn.execute(
                            "UPDATE tasks SET status = 'queued', active_dispatch_id = NULL, commit_sha = NULL, "
                            "delivery_json = NULL, verify_failure_json = NULL, review_feedback = NULL, "
                            "max_attempts = ?, infra_retries = 0, reason_code = 'upstream_rework_reset', "
                            "reason_zh = '上游卡片返工，等待重新执行', ended_at = NULL, updated_at = ? "
                            "WHERE run_id = ? AND card_id = ?",
                            (dr_max, now, run_id, dr_cid),
                        )
                    elif dr["status"] == "blocked_failed" and dr["reason_code"] == "upstream_dependency_failed":
                        conn.execute(
                            "UPDATE tasks SET status = 'queued', reason_code = NULL, reason_zh = NULL, "
                            "ended_at = NULL, updated_at = ? WHERE run_id = ? AND card_id = ?",
                            (now, run_id, dr_cid),
                        )

                conn.execute(
                    "UPDATE runs SET status = 'running', review_result_json = NULL, "
                    "notify_epoch = COALESCE(notify_epoch, 1) + 1, updated_at = ? WHERE run_id = ?",
                    (now, run_id),
                )
                self._clear_retryable_terminal_notify_dedup_conn(conn, row["task_ref"])
                self._append_event(
                    conn, pending,
                    kind="workbench_sync",
                    project_id=row["project_id"],
                    task_ref=row["task_ref"],
                    text=f"已按只读对抗评审意见重新排队 {len(reworked)} 张卡片（{', '.join(reworked)}）",
                    meta={"reworkedCards": reworked, "source": "review_committee"},
                )
                detail = self._project_run_detail_conn(conn, row["task_ref"])
        return detail, pids, cancelled_ids, reworked

    def _get_accept_lock(self, task_ref: str) -> threading.Lock:
        with self._accept_locks_guard:
            lk = self._accept_locks.get(task_ref)
            if lk is None:
                lk = threading.Lock()
                self._accept_locks[task_ref] = lk
            return lk

    def accept_run_safely(
        self,
        ref: str,
        runtime: Any,
        *,
        require_turbo_all_green: bool = False,
        force_override_review: bool = False,
        expected_fingerprint: str = "",
        expected_review_id: str = "",
        require_override_identity: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, bool]:
        """Serialized, race-free accept + merge shared by manual Accept and turbo auto-accept.

        Returns (detail, merge_result_or_none, newly_accepted).
        """
        if force_override_review and require_override_identity and (not expected_review_id or not expected_fingerprint):
            raise StoreError(
                "review_identity_required",
                "人工复核放行必须绑定当前展示的评审标识（reviewId 与 diffFingerprint），请刷新页面后重试。",
                status=400,
            )
        initial = self.get_run_detail(ref)
        if not initial:
            raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
        lk = self._get_accept_lock(initial["taskRef"])
        with lk:
            detail = self.get_run_detail(initial["taskRef"])
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            if detail["status"] == "accepted":
                self.prune_terminal_worktrees(runtime, detail["taskRef"])
                return detail, detail.get("mergeResult"), False
            if detail["status"] != "ready_to_accept":
                if require_turbo_all_green:
                    return detail, None, False
                raise StoreError("task_not_collect_ready", "任务尚未就绪，无法验收合入", status=409)
            cur_fp = str(detail.get("diffFingerprint") or "")
            if expected_fingerprint and cur_fp != expected_fingerprint:
                if require_turbo_all_green:
                    return detail, None, False
                raise StoreError("review_diff_stale", "代码提交已变化，请重新核对后再验收合入", status=409)
            if require_turbo_all_green:
                if (
                    detail.get("approvalMode") != "turbo"
                    or int(detail.get("failedCount") or 0) != 0
                    or int(detail.get("passedCount") or 0) <= 0
                    or int(detail.get("passedCount") or 0) != int(detail.get("totalCards") or 0)
                ):
                    return detail, None, False
            # Enforce active non-stale review blocker gate and client-bound review identity under the acceptance lock
            rev = detail.get("reviewResult") if isinstance(detail.get("reviewResult"), dict) else None
            review_override_used = False
            if force_override_review and expected_review_id:
                if not rev or rev.get("stale") is True or str(rev.get("reviewId") or "") != expected_review_id:
                    raise StoreError(
                        "review_identity_mismatch",
                        "评审记录已更新或已失效，请刷新页面复核最新评审意见后再放行合入。",
                        status=409,
                    )
                if expected_fingerprint and str(rev.get("diffFingerprint") or "") != expected_fingerprint:
                    raise StoreError(
                        "review_diff_stale",
                        "评审记录与当前代码提交不匹配，请刷新页面后重新核对。",
                        status=409,
                    )
            if rev and not rev.get("stale") and rev.get("blocksRelease") is True:
                if require_turbo_all_green:
                    return detail, None, False
                if not force_override_review:
                    raise StoreError(
                        "review_blocker_requires_override",
                        "只读对抗评审存在阻断项，请先按意见转返工，或在确认风险后点击「人工复核放行合入」。",
                        status=409,
                        details={"verdict": rev.get("verdict"), "blockerCount": rev.get("blockerCount", 0)},
                    )
                review_override_used = True
            proj = self.get_project(detail["projectId"])
            if not proj:
                raise StoreError("project_not_found", f"项目不存在: {detail['projectId']}", status=404)
            with self._read() as conn:
                run_row_acc = self._resolve_run_row(conn, detail["taskRef"])
                if run_row_acc is not None:
                    pend_decs, _ = self._decisions_state_conn(conn, run_row_acc)
                    if pend_decs:
                        if require_turbo_all_green:
                            return detail, None, False
                        raise StoreError(
                            "pending_decisions_unresolved",
                            f"尚有 {len(pend_decs)} 项待拍板决定未确认，无法完成最终验收",
                            status=409,
                            details={"pendingDecisionIds": [d["decisionId"] for d in pend_decs]},
                        )
            if detail.get("artifactType", "code") != "code":
                raise StoreError(
                    "non_code_use_artifact_accept",
                    "非代码产物任务请走产物验收接口 (/artifact-accept)，不执行 Git 合入",
                    status=409,
                )
            repo_path = Path(proj["workspace_path"])
            base_commit = detail.get("baseCommit") or runtime.resolve_head_commit(repo_path)
            passed_cards = [c for c in detail["cards"] if c["status"] == "passed" and c.get("commitSha")]
            if not passed_cards:
                if require_turbo_all_green:
                    return detail, None, False
                raise StoreError("task_not_collect_ready", "没有可合入的通过卡片", status=409)
            merge_res = runtime.merge_commits(repo_path, base_commit, passed_cards)
            if review_override_used and isinstance(merge_res, dict):
                merge_res = {
                    **merge_res,
                    "reviewBlockerOverridden": True,
                    "overriddenReviewId": str((rev or {}).get("reviewId") or ""),
                    "overriddenDiffFingerprint": cur_fp,
                }
            updated = self.mark_run_accepted(
                detail["taskRef"],
                merge_result=merge_res,
                force_override_review=force_override_review,
                expected_fingerprint=expected_fingerprint or cur_fp,
                expected_review_id=expected_review_id if force_override_review else "",
            )
            self.prune_terminal_worktrees(runtime, detail["taskRef"])
            return updated, merge_res, True

    def mark_run_accepted(
        self,
        ref: str,
        *,
        merge_result: dict[str, Any],
        force_override_review: bool = False,
        expected_fingerprint: str = "",
        expected_review_id: str = "",
    ) -> dict[str, Any]:
        now = utcnow()
        final_req = f"final-{uuid.uuid4().hex[:24]}"
        with self._tx() as (conn, pending):
            row = self._resolve_run_row(conn, ref)
            if not row:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            if row["status"] == "accepted":
                return self._project_run_detail_conn(conn, row["task_ref"])
            if row["status"] != "ready_to_accept":
                raise StoreError("task_not_collect_ready", f"任务当前状态 ({row['status']}) 不可验收合入", status=409)
            cur_detail = self._project_run_detail_conn(conn, row["task_ref"])
            cur_fp = str(cur_detail.get("diffFingerprint") or "")
            if expected_fingerprint and cur_fp != expected_fingerprint:
                raise StoreError("review_diff_stale", "代码提交已变化，请重新核对后再验收合入", status=409)
            cur_rev = cur_detail.get("reviewResult") if isinstance(cur_detail.get("reviewResult"), dict) else None
            if force_override_review and expected_review_id:
                if not cur_rev or cur_rev.get("stale") is True or str(cur_rev.get("reviewId") or "") != expected_review_id:
                    raise StoreError("review_identity_mismatch", "评审记录在合入期间已变化，请刷新后复核", status=409)
            if cur_rev and not cur_rev.get("stale") and cur_rev.get("blocksRelease") is True and not force_override_review:
                raise StoreError(
                    "review_blocker_requires_override",
                    "只读对抗评审存在阻断项，请先按意见转返工，或在确认风险后点击「人工复核放行合入」。",
                    status=409,
                )
            conn.execute(
                "UPDATE runs SET status = 'accepted', final_request_id = ?, merge_result_json = ?, updated_at = ? "
                "WHERE run_id = ?",
                (final_req, _json_dumps(merge_result), now, row["run_id"]),
            )
            conn.execute(
                "INSERT INTO approvals(request_id, task_ref, project_id, kind, title, outcome, summary, payload_json, created_at, decided_at) "
                "VALUES (?, ?, ?, 'final_accept', ?, 'approved', ?, ?, ?, ?)",
                (
                    final_req, row["task_ref"], row["project_id"], row["title"],
                    f"已合入 {len(merge_result.get('mergedCards') or [])} 张通过卡",
                    _json_dumps(merge_result), now, now,
                ),
            )
            self._append_event(
                conn, pending,
                kind="approval_decided", project_id=row["project_id"], task_ref=row["task_ref"],
                text=f"任务 {row['task_ref']} 验收合入完成",
                meta={
                    "finalRequestId": final_req, "status": "accepted", "outcome": "approved",
                    "approvalMode": str(row["approval_mode"] or ""),
                    "autoAccepted": str(row["approval_mode"] or "") == "turbo",
                },
            )
            self._settle_unreachable_queued_mentions_conn(
                conn, pending, row["run_id"], row["task_ref"], now=now, reason_override="task_accepted", force_all=True,
            )
            return self._project_run_detail_conn(conn, row["task_ref"])

    def update_run_meta(
        self,
        ref: str,
        *,
        action: str,
        title: str = "",
        target_project_id: str = "",
    ) -> dict[str, Any]:
        resolved_ref = self._resolve_task_ref_unlocked(ref)
        if not resolved_ref:
            raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
        now = utcnow()
        # Serialize move / delete / archive under the acceptance lock so a pending merge or
        # review acceptance can never race with project reassignment or archiving.
        with self._get_accept_lock(resolved_ref):
            with self._tx() as (conn, pending):
                row = self._resolve_run_row(conn, resolved_ref)
                if not row:
                    raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
                run_id = row["run_id"]
                if action == "rename":
                    if not title.strip():
                        raise StoreError("title_required", "标题不能为空")
                    conn.execute("UPDATE runs SET title = ?, updated_at = ? WHERE run_id = ?", (title.strip()[:160], now, run_id))
                elif action == "archive":
                    conn.execute("UPDATE runs SET archived = 1, updated_at = ? WHERE run_id = ?", (now, run_id))
                elif action == "unarchive":
                    conn.execute("UPDATE runs SET archived = 0, updated_at = ? WHERE run_id = ?", (now, run_id))
                elif action == "delete":
                    if row["status"] in ("pending_approval", "running"):
                        raise StoreError("cannot_delete_active_task", "进行中的任务请先取消", status=409)
                    conn.execute("UPDATE runs SET deleted = 1, updated_at = ? WHERE run_id = ?", (now, run_id))
                elif action == "move":
                    if row["status"] in ("pending_approval", "running", "ready_to_accept"):
                        raise StoreError("cannot_move_active_task", "进行中或待验收合入的任务不能移动项目", status=409)
                    proj = conn.execute("SELECT * FROM projects WHERE project_id = ?", (target_project_id,)).fetchone()
                    if not proj or proj["deleted"]:
                        raise StoreError("project_not_found", "目标项目不存在", status=404)
                    if proj["archived"]:
                        raise StoreError("project_archived", "项目已归档，请先在「任务管理」中恢复后再操作", status=409)
                    if target_project_id != row["project_id"]:
                        conn.execute(
                            "UPDATE runs SET project_id = ?, review_result_json = NULL, updated_at = ? WHERE run_id = ?",
                            (target_project_id, now, run_id),
                        )
                    else:
                        conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (now, run_id))
                else:
                    raise StoreError("unsupported_action", f"不支持的操作: {action}")
                self._append_event(
                    conn, pending,
                    kind="workbench_sync", project_id=row["project_id"], task_ref=row["task_ref"],
                    text=f"任务操作 {action}", meta={"action": action},
                )
                updated = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
                return self._task_state_row(updated)

    # ── Messages & Approvals ───────────────────────────────────────────────────

    def add_message(
        self,
        task_ref: str,
        *,
        project_id: str = "",
        sender_role: str = "user",
        msg_kind: str = "user_followup",
        body: str,
        recipient_role: str = "",
        reply_to_id: int | None = None,
        delivery_state: str = "local_note",
        delivery_reason: str = "",
        source_kind: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean = str(body or "").strip()[:4000]
        if not clean:
            raise StoreError("message_empty", "消息不能为空")
        eff_recipient = str(recipient_role or "").strip().lower()
        eff_delivery = str(delivery_state or "local_note").strip().lower()
        if eff_delivery not in ("local_note", "queued", "delivered", "undelivered"):
            eff_delivery = "local_note"
        eff_reason = str(delivery_reason or ("local_workbench_note" if eff_delivery == "local_note" else "")).strip()
        eff_source = str(source_kind or ("user" if sender_role == "user" else "member")).strip().lower()
        if eff_source not in ("user", "member", "lead_summary", "system", "decision"):
            eff_source = "user"
        now = utcnow()
        delivered_at = now if eff_delivery == "delivered" else None
        meta_obj = dict(meta or {})
        with self._tx() as (conn, pending):
            row = self._resolve_run_row(conn, task_ref)
            if row and project_id and str(row["project_id"]) != str(project_id):
                raise StoreError("project_mismatch", "任务不属于指定项目，禁止跨项目写入消息", status=403)
            pid = project_id or (row["project_id"] if row else "")
            ref = row["task_ref"] if row else task_ref
            eff_reply_id: int | None = None
            if reply_to_id is not None:
                if isinstance(reply_to_id, bool) or not isinstance(reply_to_id, int) or reply_to_id <= 0:
                    raise StoreError("invalid_reply_target", "replyToId 必须为正整数", status=400)
                parent_row = conn.execute(
                    "SELECT id, task_ref, project_id FROM messages WHERE id = ?",
                    (reply_to_id,),
                ).fetchone()
                if not parent_row or str(parent_row["task_ref"]) != str(ref) or (pid and parent_row["project_id"] and str(parent_row["project_id"]) != str(pid)):
                    raise StoreError("invalid_reply_target", "引用的消息不存在或属于其他会话", status=400)
                eff_reply_id = int(parent_row["id"])
            # P1-5: Re-verify run status & recipient reachability atomically inside the write transaction!
            downgraded_undelivered = False
            if eff_delivery == "queued" and row is not None:
                run_st = str(row["status"] or "")
                if run_st in ("accepted", "failed", "cancelled", "ready_to_accept"):
                    eff_delivery = "undelivered"
                    eff_reason = f"task_{run_st}"
                    downgraded_undelivered = True
                elif eff_recipient:
                    t_rows = conn.execute(
                        "SELECT status, assigned_role, eligible_roles_json FROM tasks WHERE run_id = ?",
                        (row["run_id"],),
                    ).fetchall()
                    reachable: set[str] = set()
                    for tr in t_rows:
                        tst = str(tr["status"] or "")
                        if tst in ("running", "verifying") and tr["assigned_role"]:
                            reachable.add(str(tr["assigned_role"]).strip().lower())
                        elif tst == "queued":
                            for er in _json_loads(tr["eligible_roles_json"], []):
                                if str(er).strip():
                                    reachable.add(str(er).strip().lower())
                    if eff_recipient not in reachable:
                        eff_delivery = "undelivered"
                        eff_reason = "no_remaining_turn_for_role"
                        downgraded_undelivered = True
            cur = conn.execute(
                "INSERT INTO messages(project_id, task_ref, sender_role, msg_kind, body, recipient_role, "
                "reply_to_id, delivery_state, delivery_reason, delivered_at, source_kind, meta_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pid, ref, sender_role, msg_kind, clean, eff_recipient,
                    eff_reply_id, eff_delivery, eff_reason, delivered_at, eff_source, _json_dumps(meta_obj), now,
                ),
            )
            msg = {
                "id": int(cur.lastrowid),
                "messageId": int(cur.lastrowid),
                "projectId": pid,
                "taskRef": ref,
                "senderRole": sender_role,
                "sender_role": sender_role,
                "msgKind": msg_kind,
                "msg_kind": msg_kind,
                "kind": msg_kind,
                "body": clean,
                "recipientRole": eff_recipient,
                "recipient_role": eff_recipient,
                "replyToId": eff_reply_id,
                "reply_to_id": eff_reply_id,
                "deliveryState": eff_delivery,
                "delivery_state": eff_delivery,
                "deliveryReason": eff_reason,
                "delivery_reason": eff_reason,
                "deliveredAt": delivered_at,
                "delivered_at": delivered_at,
                "sourceKind": eff_source,
                "source_kind": eff_source,
                "meta": meta_obj,
                "createdAt": now,
                "created_at": now,
            }
            if row:
                conn.execute("UPDATE runs SET updated_at = ? WHERE run_id = ?", (now, row["run_id"]))
            self._append_event(
                conn, pending,
                kind="user_followup" if sender_role == "user" else "lead_summary",
                project_id=pid, task_ref=ref, sender_role=sender_role, text=clean[:400],
                meta={
                    "messageId": msg["id"],
                    "recipientRole": eff_recipient,
                    "replyToId": eff_reply_id,
                    "deliveryState": eff_delivery,
                    "deliveryReason": eff_reason,
                    "deliveryMode": "local_workbench_note" if eff_delivery == "local_note" else eff_delivery,
                    "deliveredToHosts": eff_delivery == "delivered",
                    "sourceKind": eff_source,
                    "truncated": len(clean) > 400,
                    "fullLength": len(clean),
                },
            )
            if downgraded_undelivered:
                self._append_event(
                    conn, pending,
                    kind="mention_undelivered",
                    project_id=pid,
                    task_ref=ref,
                    sender_role="system",
                    text=f"@{eff_recipient or '目标端'} 定向消息 #{msg['id']} 未送达（{eff_reason}）",
                    meta={
                        "messageId": msg["id"],
                        "recipientRole": eff_recipient,
                        "deliveryState": "undelivered",
                        "deliveryReason": eff_reason,
                    },
                )
            return msg

    def list_messages(self, task_ref: str, *, since_id: int = 0, limit: int = 100, project_id: str = "") -> list[dict[str, Any]]:
        with self._read() as conn:
            row = self._resolve_run_row(conn, task_ref)
            if row and project_id and str(row["project_id"]) != str(project_id):
                raise StoreError("project_mismatch", "任务不属于指定项目，禁止跨项目读取消息", status=403)
            ref = row["task_ref"] if row else task_ref
            if project_id:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE task_ref = ? AND project_id = ? AND id > ? ORDER BY id ASC LIMIT ?",
                    (ref, project_id, int(since_id), int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE task_ref = ? AND id > ? ORDER BY id ASC LIMIT ?",
                    (ref, int(since_id), int(limit)),
                ).fetchall()
            out = []
            for r in rows:
                keys = set(r.keys())
                rec_role = str(r["recipient_role"] or "") if "recipient_role" in keys else ""
                rep_id = r["reply_to_id"] if "reply_to_id" in keys else None
                d_state = str(r["delivery_state"] or "local_note") if "delivery_state" in keys else "local_note"
                d_reason = str(r["delivery_reason"] or "") if "delivery_reason" in keys else ""
                d_at = r["delivered_at"] if "delivered_at" in keys else None
                s_kind = str(r["source_kind"] or ("user" if r["sender_role"] == "user" else "member")) if "source_kind" in keys else "user"
                meta_val = _json_loads(r["meta_json"], {}) if "meta_json" in keys else {}
                out.append({
                    "id": int(r["id"]),
                    "messageId": int(r["id"]),
                    "projectId": r["project_id"],
                    "taskRef": r["task_ref"],
                    "senderRole": r["sender_role"],
                    "sender_role": r["sender_role"],
                    "msgKind": r["msg_kind"],
                    "msg_kind": r["msg_kind"],
                    "kind": r["msg_kind"],
                    "body": r["body"],
                    "recipientRole": rec_role,
                    "recipient_role": rec_role,
                    "replyToId": int(rep_id) if rep_id is not None else None,
                    "reply_to_id": int(rep_id) if rep_id is not None else None,
                    "deliveryState": d_state,
                    "delivery_state": d_state,
                    "deliveryReason": d_reason,
                    "delivery_reason": d_reason,
                    "deliveredAt": d_at,
                    "delivered_at": d_at,
                    "sourceKind": s_kind,
                    "source_kind": s_kind,
                    "meta": meta_val if isinstance(meta_val, dict) else {},
                    "createdAt": r["created_at"],
                    "created_at": r["created_at"],
                })
            return out

    def peek_queued_messages_for_role(self, task_ref: str, role: str) -> list[dict[str, Any]]:
        """Read-only peek of queued `@mention` messages for `(task_ref, role)` without mutating delivery state."""
        target_role = str(role or "").strip().lower()
        if not task_ref or not target_role:
            return []
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE task_ref = ? AND LOWER(recipient_role) = ? AND delivery_state = 'queued' ORDER BY id ASC",
                (task_ref, target_role),
            ).fetchall()
            return [
                {
                    "id": int(r["id"]),
                    "messageId": int(r["id"]),
                    "projectId": r["project_id"],
                    "taskRef": r["task_ref"],
                    "senderRole": r["sender_role"],
                    "recipientRole": target_role,
                    "body": r["body"],
                    "deliveryState": "queued",
                }
                for r in rows
            ]

    def confirm_messages_delivered(self, message_ids: Iterable[int], *, role: str) -> list[dict[str, Any]]:
        """Atomically mark ONLY actually-sent message IDs as `delivered` and emit `mention_delivered` events."""
        target_role = str(role or "").strip().lower()
        ids = [int(x) for x in message_ids if isinstance(x, int) and x > 0]
        if not ids or not target_role:
            return []
        now = utcnow()
        with self._tx() as (conn, pending):
            delivered: list[dict[str, Any]] = []
            for mid in ids:
                r = conn.execute(
                    "SELECT * FROM messages WHERE id = ? AND LOWER(recipient_role) = ? AND delivery_state = 'queued'",
                    (mid, target_role),
                ).fetchone()
                if not r:
                    continue
                cur = conn.execute(
                    "UPDATE messages SET delivery_state = 'delivered', delivery_reason = 'delivered_at_safe_boundary', delivered_at = ? "
                    "WHERE id = ? AND delivery_state = 'queued'",
                    (now, mid),
                )
                if cur.rowcount != 1:
                    continue
                delivered.append({
                    "id": mid,
                    "messageId": mid,
                    "projectId": r["project_id"],
                    "taskRef": r["task_ref"],
                    "senderRole": r["sender_role"],
                    "recipientRole": target_role,
                    "body": r["body"],
                    "deliveryState": "delivered",
                    "deliveryReason": "delivered_at_safe_boundary",
                    "deliveredAt": now,
                })
                self._append_event(
                    conn, pending,
                    kind="mention_delivered",
                    project_id=r["project_id"],
                    task_ref=r["task_ref"],
                    sender_role=target_role,
                    text=f"@{target_role} 已在安全边界接收定向消息 #{mid}",
                    meta={"messageId": mid, "recipientRole": target_role, "deliveryState": "delivered", "deliveredAt": now},
                )
            return delivered

    def consume_queued_messages_for_role(self, task_ref: str, role: str) -> list[dict[str, Any]]:
        """Atomically deliver queued @mention messages for `(task_ref, role)` at a safe turn boundary."""
        peeked = self.peek_queued_messages_for_role(task_ref, role)
        if not peeked:
            return []
        return self.confirm_messages_delivered([m["messageId"] for m in peeked], role=role)

    def _settle_unreachable_queued_mentions_conn(
        self,
        conn: sqlite3.Connection,
        pending: list[dict[str, Any]],
        run_id: str,
        task_ref: str,
        *,
        now: str,
        reason_override: str = "",
        force_all: bool = False,
    ) -> None:
        """Settle queued @mentions that can no longer be received (lost election, task ready_to_accept/terminal/cancelled)."""
        q_rows = conn.execute(
            "SELECT * FROM messages WHERE task_ref = ? AND delivery_state = 'queued' ORDER BY id ASC",
            (task_ref,),
        ).fetchall()
        if not q_rows:
            return
        run_row = conn.execute("SELECT status, project_id FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        run_status = str(run_row["status"] or "") if run_row else "cancelled"
        terminal_or_ready = force_all or run_status in ("ready_to_accept", "accepted", "failed", "cancelled")
        reachable_roles: set[str] = set()
        if not terminal_or_ready:
            t_rows = conn.execute(
                "SELECT status, assigned_role, eligible_roles_json FROM tasks WHERE run_id = ?",
                (run_id,),
            ).fetchall()
            for tr in t_rows:
                st = str(tr["status"] or "")
                if st in ("running", "verifying") and tr["assigned_role"]:
                    reachable_roles.add(str(tr["assigned_role"]).strip().lower())
                elif st == "queued":
                    for er in _json_loads(tr["eligible_roles_json"], []):
                        if str(er).strip():
                            reachable_roles.add(str(er).strip().lower())
        for mr in q_rows:
            rec_role = str(mr["recipient_role"] or "").strip().lower()
            if not terminal_or_ready and rec_role in reachable_roles:
                continue
            reason = reason_override or (f"task_{run_status}" if terminal_or_ready else "no_remaining_turn_for_role")
            mid = int(mr["id"])
            conn.execute(
                "UPDATE messages SET delivery_state = 'undelivered', delivery_reason = ? WHERE id = ? AND delivery_state = 'queued'",
                (reason, mid),
            )
            self._append_event(
                conn, pending,
                kind="mention_undelivered",
                project_id=mr["project_id"],
                task_ref=mr["task_ref"],
                sender_role="system",
                text=f"@{rec_role or '目标端'} 定向消息 #{mid} 未送达（{reason}）",
                meta={"messageId": mid, "recipientRole": rec_role, "deliveryState": "undelivered", "deliveryReason": reason},
            )

    def requeue_delivered_messages(self, message_ids: Iterable[int]) -> None:
        """Roll back `delivered` mentions to `queued` when worker spawn failed before executing."""
        ids = [int(x) for x in message_ids if isinstance(x, int) and x > 0]
        if not ids:
            return
        with self._tx() as (conn, _):
            for mid in ids:
                conn.execute(
                    "UPDATE messages SET delivery_state = 'queued', delivery_reason = 'requeued_after_launch_failure', delivered_at = NULL "
                    "WHERE id = ? AND delivery_state = 'delivered'",
                    (mid,),
                )

    def get_task_conclusions(self, task_ref: str, *, project_id: str = "") -> dict[str, Any]:
        """Project persisted run cards, dispatches, reviews, approvals, and events into conclusions, versioned decisions, and a zero-model brief."""
        with self._read() as conn:
            row = self._resolve_run_row(conn, task_ref)
            if not row:
                return {
                    "conclusions": [],
                    "decisions": [],
                    "gateStates": {},
                    "issueVersion": 1,
                    "artifactType": "code",
                    "artifactAcceptance": None,
                    "brief": {
                        "changed": [],
                        "pendingDecisions": [],
                        "blocked": [],
                        "nextSteps": [],
                        "issueVersion": 1,
                        "generatedFromSeq": 0,
                        "modelCalls": 0,
                    },
                }
            if project_id and str(row["project_id"]) != str(project_id):
                raise StoreError("project_mismatch", "任务不属于指定项目", status=403)
            run_id = row["run_id"]
            ref = row["task_ref"]
            row_keys = set(row.keys())
            issue_version = int(row["issue_version"] or 1) if "issue_version" in row_keys else 1
            artifact_type = normalize_artifact_type(row["artifact_type"] if "artifact_type" in row_keys else "code")
            artifact_spec = _json_loads(row["artifact_spec_json"], {}) if "artifact_spec_json" in row_keys else {}
            artifact_acceptance = _json_loads(row["acceptance_evidence_json"], None) if "acceptance_evidence_json" in row_keys else None
            if artifact_acceptance == {}:
                artifact_acceptance = None
            spec_obj = _json_loads(row["spec_json"], {})
            if not isinstance(spec_obj, dict):
                spec_obj = {}

            tasks = conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)).fetchall()
            approvals = conn.execute(
                "SELECT * FROM approvals WHERE task_ref = ? ORDER BY created_at ASC",
                (ref,),
            ).fetchall()
            decision_events = conn.execute(
                "SELECT seq, ts, meta_json FROM events WHERE task_ref = ? AND kind = 'decision_confirmed' ORDER BY seq ASC",
                (ref,),
            ).fetchall()
            max_seq_row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM events WHERE task_ref = ?",
                (ref,),
            ).fetchone()
            max_seq = int(max_seq_row["max_seq"]) if max_seq_row else 0

            conclusions: list[dict[str, Any]] = []
            changed_lines: list[str] = []
            blocked_lines: list[str] = []
            next_steps: list[str] = []

            for t in tasks:
                disp = conn.execute(
                    "SELECT * FROM dispatches WHERE run_id = ? AND card_id = ? ORDER BY rowid DESC LIMIT 1",
                    (run_id, t["card_id"]),
                ).fetchone()
                delivery = _json_loads(t["delivery_json"], {}) if t["delivery_json"] else {}
                vf = _json_loads(t["verify_failure_json"], None) if t["verify_failure_json"] else None
                files = list(delivery.get("changedFiles") or []) if isinstance(delivery, dict) else []
                summary = ""
                if disp and disp["summary"]:
                    summary = str(disp["summary"]).strip()
                elif t["reason_zh"]:
                    summary = str(t["reason_zh"]).strip()
                elif t["status"] == "passed":
                    summary = f"已完成 {t['title']}"
                if t["status"] in ("passed", "failed_exhausted", "blocked_failed") or summary:
                    badge = (
                        "已交回成果" if t["status"] == "passed"
                        else ("需协助 / 受阻" if t["status"] in ("failed_exhausted", "blocked_failed") else "执行中")
                    )
                    conclusions.append({
                        "receiptId": f"card:{ref}:{t['card_id']}:att:{int(t['attempt'])}",
                        "cardId": t["card_id"],
                        "roleId": str(t["assigned_role"] or (disp["role"] if disp else "") or row["lead_role"]),
                        "title": t["title"],
                        "summary": summary or t["title"],
                        "conclusion": summary or t["title"],
                        "files": files,
                        "checkPassed": t["status"] == "passed",
                        "checkText": (
                            "验证通过" if t["status"] == "passed"
                            else (str(vf.get("summary") or t["reason_zh"] or t["reason_code"] or "验证未通过") if isinstance(vf, dict) else str(t["reason_zh"] or t["reason_code"] or ""))
                        ),
                        "modelLabel": str(disp["actual_model"] or "") if disp else "",
                        "badgeText": badge,
                        "sourceKind": "member",
                        "ts": str(t["ended_at"] or t["updated_at"] or row["updated_at"]),
                    })
                if t["status"] == "passed":
                    changed_lines.append(f"{t['card_id']}（{t['assigned_role'] or '执行端'}）已通过验证")
                elif t["status"] in ("failed_exhausted", "blocked_failed"):
                    blocked_lines.append(f"{t['card_id']} 受阻：{t['reason_zh'] or t['reason_code'] or t['status']}")

            review_obj = _json_loads(row["review_result_json"], None)
            raw_reviewers = (
                review_obj.get("reviewers") or review_obj.get("reviews")
                if isinstance(review_obj, dict) else None
            )
            if isinstance(review_obj, dict) and isinstance(raw_reviewers, list) and raw_reviewers:
                rev_ts = str(review_obj.get("createdAt") or review_obj.get("completedAt") or row["updated_at"])
                overall_v = str(review_obj.get("verdict") or review_obj.get("overallVerdict") or "done")
                for rev in raw_reviewers:
                    if not isinstance(rev, dict):
                        continue
                    r_role = str(rev.get("role") or "reviewer")
                    verdict = str(rev.get("verdict") or overall_v or "comment")
                    r_sum = str(rev.get("summary") or review_obj.get("summary") or "").strip()
                    conclusions.append({
                        "receiptId": f"review:{ref}:{r_role}:{review_obj.get('reviewId') or rev_ts}",
                        "roleId": r_role,
                        "title": f"独立复核 · {r_role}",
                        "summary": r_sum or f"复核结论：{verdict}",
                        "conclusion": r_sum or f"复核结论：{verdict}",
                        "files": [],
                        "checkPassed": verdict in ("pass", "clean", "ok"),
                        "checkText": f"复核结果：{verdict}",
                        "badgeText": "独立复核",
                        "sourceKind": "review",
                        "ts": rev_ts,
                    })
                changed_lines.append(f"独立复核完成（状态：{overall_v}）")

            # Build version-bound decisions from spec.decisions + ALL confirmed decision events + pending approvals
            confirmed_map: dict[str, dict[str, Any]] = {}
            for ev in decision_events:
                m = _json_loads(ev["meta_json"], {})
                if isinstance(m, dict) and m.get("decisionId"):
                    confirmed_map[str(m["decisionId"])] = {
                        "selectedOption": str(m.get("selectedOption") or ""),
                        "issueVersion": int(m.get("issueVersion") or issue_version),
                        "confirmedAt": ev["ts"],
                        "note": str(m.get("note") or ""),
                    }

            decisions: list[dict[str, Any]] = []
            raw_spec_decisions = spec_obj.get("decisions") if isinstance(spec_obj.get("decisions"), list) else []
            for idx, item in enumerate(raw_spec_decisions):
                if not isinstance(item, dict):
                    continue
                did = str(item.get("decisionId") or item.get("id") or f"dec-{idx + 1}").strip()
                conf = confirmed_map.get(did)
                decisions.append({
                    "decisionId": did,
                    "title": str(item.get("title") or "待确认决定"),
                    "impact": str(item.get("impact") or ""),
                    "options": list(item.get("options") or []),
                    "recommendedOption": str(item.get("recommendedOption") or ""),
                    "blocking": bool(item.get("blocking", True)),
                    "cardIds": list(item.get("cardIds") or []),
                    "status": "confirmed" if conf else "pending",
                    "selectedOption": conf["selectedOption"] if conf else "",
                    "confirmedAt": conf["confirmedAt"] if conf else None,
                    "issueVersion": issue_version,
                    "evidenceRefs": list(item.get("evidenceRefs") or []),
                })

            pending_req_ids: list[str] = []
            for ap in approvals:
                if ap["outcome"] == "queued":
                    pending_req_ids.append(ap["request_id"])
                    decisions.append({
                        "decisionId": f"approval:{ap['request_id']}",
                        "title": ap["title"] or f"待审批：{ap['kind']}",
                        "impact": ap["summary"] or "",
                        "options": [{"id": "approve", "label": "批准"}, {"id": "reject", "label": "拒绝"}],
                        "recommendedOption": "approve",
                        "blocking": True,
                        "status": "pending",
                        "approvalKind": ap["kind"],
                        "requestId": ap["request_id"],
                        "issueVersion": issue_version,
                        "evidenceRefs": [],
                    })

            pending_decisions = [d for d in decisions if d.get("status") == "pending"]
            if row["status"] == "pending_approval":
                next_steps.append("等待你确认开工审批")
            elif row["status"] == "ready_to_accept":
                next_steps.append("所有卡片已收敛，可查看产物并确认验收")
            elif row["status"] == "running":
                next_steps.append("执行端推进中，无需干预")
            elif row["status"] == "accepted":
                next_steps.append("任务已完成验收")
            if pending_decisions:
                next_steps.insert(0, f"有 {len(pending_decisions)} 项待拍板决定需确认")

            gate_states = {
                "status": row["status"],
                "waitingApproval": row["status"] in ("pending_approval", "ready_to_accept") or bool(pending_req_ids),
                "pendingRequestIds": pending_req_ids,
                "artifactType": artifact_type,
                "issueVersion": issue_version,
            }
            return {
                "conclusions": conclusions,
                "decisions": decisions,
                "gateStates": gate_states,
                "issueVersion": issue_version,
                "artifactType": artifact_type,
                "artifactSpec": artifact_spec,
                "artifactAcceptance": artifact_acceptance,
                "brief": {
                    "changed": changed_lines[:8],
                    "pendingDecisions": [
                        {"decisionId": d["decisionId"], "title": d["title"], "impact": d.get("impact", "")}
                        for d in pending_decisions[:6]
                    ],
                    "blocked": blocked_lines[:6],
                    "nextSteps": next_steps[:4],
                    "issueVersion": issue_version,
                    "generatedFromSeq": max_seq,
                    "modelCalls": 0,
                },
            }

    def confirm_task_decision(
        self,
        task_ref: str,
        *,
        project_id: str = "",
        decision_id: str,
        selected_option: str,
        expected_issue_version: int,
        note: str = "",
    ) -> dict[str, Any]:
        """Confirm a decision strictly bound to `expected_issue_version` (rejects stale replies with 409)."""
        did = str(decision_id or "").strip()
        opt = str(selected_option or "").strip()
        if not did or not opt:
            raise StoreError("invalid_decision_payload", "decisionId 与 selectedOption 不能为空", status=400)
        if did.startswith("approval:"):
            raise StoreError("use_approval_endpoint", "审批单请通过原审批入口处理，不经由讨论拍板接口", status=400)
        if isinstance(expected_issue_version, bool) or not isinstance(expected_issue_version, int) or expected_issue_version < 1:
            raise StoreError("invalid_issue_version", "expectedIssueVersion 必须为正整数", status=400)
        now = utcnow()
        with self._tx() as (conn, pending):
            row = self._resolve_run_row(conn, task_ref)
            if not row:
                raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
            if project_id and str(row["project_id"]) != str(project_id):
                raise StoreError("project_mismatch", "任务不属于指定项目", status=403)
            if row["archived"] or row["status"] in TERMINAL_RUN_STATES:
                raise StoreError("run_already_terminal", "已结束或已归档的任务无法再确认决定", status=409)
            cur_ver = int(row["issue_version"] or 1)
            if cur_ver != expected_issue_version:
                raise StoreError(
                    "stale_issue_version",
                    f"议题版本已更新（当前 v{cur_ver}，提交为 v{expected_issue_version}），旧选择已自动失效",
                    status=409,
                    details={"currentIssueVersion": cur_ver, "expectedIssueVersion": expected_issue_version},
                )
            spec_obj = _json_loads(row["spec_json"], {})
            raw_decs = spec_obj.get("decisions") if isinstance(spec_obj, dict) and isinstance(spec_obj.get("decisions"), list) else []
            target_dec = None
            for idx, item in enumerate(raw_decs):
                if isinstance(item, dict):
                    item_id = str(item.get("decisionId") or item.get("id") or f"dec-{idx + 1}").strip()
                    if item_id == did:
                        target_dec = item
                        break
            if target_dec is None:
                raise StoreError("decision_not_found", f"未找到待确认决定: {did}", status=404)
            # Check not already confirmed
            prev_decs = conn.execute(
                "SELECT meta_json FROM events WHERE task_ref = ? AND kind = 'decision_confirmed'",
                (row["task_ref"],),
            ).fetchall()
            for pe in prev_decs:
                pm = _json_loads(pe["meta_json"], {})
                if isinstance(pm, dict) and str(pm.get("decisionId") or "") == did:
                    raise StoreError("decision_already_confirmed", f"决定 {did} 已确认，不可重复覆盖", status=409)
            # P1-3: Always require non-empty declared options and verify selectedOption belongs to them!
            raw_opts = target_dec.get("options") if isinstance(target_dec.get("options"), list) else []
            allowed_opts = [
                (o.strip() if isinstance(o, str) else str(o.get("id") or o.get("label") or "").strip())
                for o in raw_opts
                if (isinstance(o, str) and o.strip()) or (isinstance(o, dict) and str(o.get("id") or o.get("label") or "").strip())
            ]
            if not allowed_opts:
                raise StoreError("invalid_decision_options", f"决定 {did} 缺少有效选项，禁止任意确认", status=400)
            if opt not in allowed_opts:
                raise StoreError("invalid_decision_option", f"无效的决定选项: {opt}", status=400, details={"allowedOptions": allowed_opts})
            next_ver = cur_ver + 1
            cur_upd = conn.execute(
                "UPDATE runs SET issue_version = ?, updated_at = ? WHERE run_id = ? AND issue_version = ?",
                (next_ver, now, row["run_id"], cur_ver),
            )
            if cur_upd.rowcount != 1:
                raise StoreError("stale_issue_version", "并发更新导致议题版本已变化，请刷新重试", status=409)
            clean_note = str(note or "").strip()[:300]
            body = f"已确认决定 [{did}]：{opt}" + (f"（{clean_note}）" if clean_note else "")
            conn.execute(
                "INSERT INTO messages(project_id, task_ref, sender_role, msg_kind, body, recipient_role, "
                "delivery_state, delivery_reason, delivered_at, source_kind, meta_json, created_at) "
                "VALUES (?, ?, 'user', 'decision_confirmed', ?, '', 'delivered', 'decision_confirmed', ?, 'decision', ?, ?)",
                (
                    row["project_id"], row["task_ref"], body, now,
                    _json_dumps({"decisionId": did, "selectedOption": opt, "issueVersion": next_ver, "note": clean_note}),
                    now,
                ),
            )
            self._append_event(
                conn, pending,
                kind="decision_confirmed",
                project_id=row["project_id"],
                task_ref=row["task_ref"],
                sender_role="user",
                text=body,
                meta={"decisionId": did, "selectedOption": opt, "issueVersion": next_ver, "note": clean_note},
            )
            return {
                "taskRef": row["task_ref"],
                "projectId": row["project_id"],
                "decisionId": did,
                "selectedOption": opt,
                "issueVersion": next_ver,
                "confirmedAt": now,
            }

    def _compute_reopened_tasks_locked(
        self,
        conn: sqlite3.Connection,
        run_id: str,
        root_tasks: list[sqlite3.Row],
        downstream_rows: list[sqlite3.Row],
    ) -> list[sqlite3.Row]:
        """Single source of truth for the exact set of tasks that will transition to `queued` on retry/rework.

        A failed downstream card (e.g. `blocked_failed` with `readback_required_before_retry`, NOT
        `upstream_dependency_failed`) will NOT be reopened by retrying an upstream card, so it MUST NOT
        appear here and its single-use readback grant MUST NOT be consumed.
        """
        all_rows = conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run_id,)).fetchall()
        by_cid = {str(r["card_id"]): r for r in all_rows}
        sim_status: dict[str, str] = {str(r["card_id"]): str(r["status"] or "") for r in all_rows}
        reopen_set: set[str] = set()

        for rt in root_tasks:
            cid = str(rt["card_id"])
            reopen_set.add(cid)
            sim_status[cid] = "queued"

        for dr in downstream_rows:
            cid = str(dr["card_id"])
            if sim_status.get(cid) in ("passed", "running", "verifying"):
                reopen_set.add(cid)
                sim_status[cid] = "queued"

        while True:
            bad_ids = {cid for cid, st in sim_status.items() if st in ("failed_exhausted", "blocked_failed", "cancelled")}
            changed = False
            for r in all_rows:
                cid = str(r["card_id"])
                if sim_status.get(cid) == "blocked_failed" and str(r["reason_code"] or "") == "upstream_dependency_failed":
                    deps = _json_loads(r["depends_on_json"], [])
                    if not any(str(d) in bad_ids for d in deps):
                        sim_status[cid] = "queued"
                        reopen_set.add(cid)
                        changed = True
            if not changed:
                break

        return [by_cid[str(r["card_id"])] for r in all_rows if str(r["card_id"]) in reopen_set]

    def _verify_and_consume_controlled_op_grants_locked(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        candidate_tasks: Iterable[sqlite3.Row],
        *,
        now: str,
    ) -> None:
        """All-or-nothing readback grant verification & consumption for controlled_op re-open (root + executed dependents)."""
        if "artifact_type" not in row.keys() or normalize_artifact_type(row["artifact_type"]) != "controlled_op":
            return
        run_id = row["run_id"]
        acc_ev = _json_loads(row["acceptance_evidence_json"], {}) if "acceptance_evidence_json" in row.keys() else {}
        if not isinstance(acc_ev, dict):
            acc_ev = {}
        grants = acc_ev.get("readbackGrants") if isinstance(acc_ev.get("readbackGrants"), dict) else {}

        seen_cids: set[str] = set()
        to_consume: list[tuple[str, dict[str, Any]]] = []
        missing: list[dict[str, Any]] = []
        for t in candidate_tasks:
            cid = str(t["card_id"])
            if cid in seen_cids:
                continue
            seen_cids.add(cid)
            att = int(t["attempt"] or 0)
            latest_disp = conn.execute(
                "SELECT dispatch_id, attempt, status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
                "WHERE run_id = ? AND card_id = ? ORDER BY rowid DESC LIMIT 1",
                (run_id, cid),
            ).fetchone()
            # Never-executed downstream cards (attempt == 0 and no dispatch row) need no readback grant.
            if att <= 0 and latest_disp is None:
                continue
            if (
                t["active_dispatch_id"] is not None
                or str(t["status"] or "") in ("running", "verifying")
                or latest_disp is None
                or str(latest_disp["status"] or "") in ("running", "verifying")
                or self._is_dispatch_drain_held(latest_disp)
            ):
                missing.append({"cardId": cid, "attempt": att, "reason": "card_still_running_or_unsettled"})
                continue
            latest_did = str(latest_disp["dispatch_id"])
            grant_key = f"{cid}:{att}"
            grant = grants.get(grant_key) if isinstance(grants.get(grant_key), dict) else None
            if (
                not grant
                or grant.get("readbackVerified") is not True
                or str(grant.get("readbackState") or "").strip().lower() != "confirmed_not_applied"
                or grant.get("used") is True
                or str(grant.get("dispatchId") or "") != latest_did
            ):
                missing.append({"cardId": cid, "attempt": att, "dispatchId": latest_did, "reason": "readback_missing_or_used"})
                continue
            to_consume.append((grant_key, grant))

        if missing:
            missing_desc = ", ".join(f"{m['cardId']}:attempt={m['attempt']}" for m in missing)
            raise StoreError(
                "readback_required_before_retry",
                f"受控外部操作重排涉及的已执行卡片缺少有效未消费回读授权（{missing_desc}），已整体拒绝且未消耗任何已有授权",
                status=409,
                details={"missingCards": missing},
            )
        if not to_consume:
            return
        for gk, g_obj in to_consume:
            g_copy = dict(g_obj)
            g_copy["used"] = True
            g_copy["usedAt"] = now
            grants[gk] = g_copy
        acc_ev["readbackGrants"] = grants
        conn.execute(
            "UPDATE runs SET acceptance_evidence_json = ?, updated_at = ? WHERE run_id = ?",
            (_json_dumps(acc_ev), now, run_id),
        )

    def record_controlled_op_readback(
        self,
        task_ref: str,
        *,
        project_id: str = "",
        card_id: str = "",
        attempt: int | None = None,
        dispatch_id: str = "",
        readback_verified: bool,
        readback_state: str,
        readback_summary: str = "",
        expected_readback_rev: int | None = None,
        outcome: str = "",
    ) -> dict[str, Any]:
        """Register explicit versioned operator readback bound to `(task_ref, card_id, attempt, dispatch_id)`."""
        resolved_ref = self._resolve_task_ref_unlocked(task_ref)
        if not resolved_ref:
            raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
        raw_rb = str(readback_state or "").strip().lower()
        rb_state = "confirmed" if raw_rb == "confirmed_applied" else raw_rb
        if rb_state not in ("confirmed_not_applied", "confirmed", "unknown"):
            raise StoreError("invalid_readback_state", f"无效的回读状态: {readback_state}", status=400)
        now = utcnow()
        with self._get_accept_lock(resolved_ref):
            return self._record_controlled_op_readback_locked(
                resolved_ref,
                task_ref_raw=task_ref,
                project_id=project_id,
                card_id=card_id,
                attempt=attempt,
                dispatch_id=dispatch_id,
                readback_verified=readback_verified,
                rb_state=rb_state,
                readback_summary=readback_summary,
                expected_readback_rev=expected_readback_rev,
                outcome=outcome,
                try_finalize_accept=False,
                now=now,
            )

    def _record_controlled_op_readback_locked(
        self,
        resolved_ref: str,
        *,
        task_ref_raw: str,
        project_id: str,
        card_id: str,
        attempt: int | None,
        dispatch_id: str = "",
        readback_verified: bool,
        rb_state: str,
        readback_summary: str,
        expected_readback_rev: int | None = None,
        outcome: str = "",
        try_finalize_accept: bool = False,
        accept_verdict: dict[str, Any] | None = None,
        now: str,
    ) -> dict[str, Any]:
        clean_cid = str(card_id or "").strip()
        clean_did = str(dispatch_id or "").strip()
        if not clean_cid or (attempt is None and not clean_did):
            raise StoreError(
                "readback_identity_required",
                "登记回读或验收必须显式携带观察时的 cardId 以及 attempt 或 dispatchId，禁止自动绑定到最新尝试",
                status=400,
            )
        if attempt is not None and (isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1):
            raise StoreError("invalid_readback_attempt", f"无效的 attempt 值: {attempt}", status=400)
        if expected_readback_rev is not None and (
            isinstance(expected_readback_rev, bool) or not isinstance(expected_readback_rev, int) or expected_readback_rev < 0
        ):
            raise StoreError("invalid_readback_rev", f"无效的 expectedReadbackRev: {expected_readback_rev}", status=400)
        eff_expected_rev = 0 if expected_readback_rev is None else int(expected_readback_rev)
        clean_summary = redact_secrets_only(str(readback_summary or "").strip())[:500]
        norm_outcome = str(outcome or "").strip().lower()
        if rb_state == "confirmed" and bool(readback_verified) and not norm_outcome and not try_finalize_accept:
            norm_outcome = "applied"
        _ok_outcomes = frozenset(("ok", "success", "succeeded", "completed", "applied"))

        with self._tx() as (conn, pending):
            row = self._resolve_run_row(conn, resolved_ref)
            if not row:
                raise StoreError("task_not_found", f"未找到任务: {task_ref_raw}", status=404)
            if project_id and str(row["project_id"]) != str(project_id):
                raise StoreError("project_mismatch", "任务不属于指定项目", status=403)
            atype = normalize_artifact_type(row["artifact_type"] if "artifact_type" in row.keys() else "code")
            if atype != "controlled_op":
                raise StoreError("not_controlled_op", "仅 controlled_op 任务支持登记外部回读状态", status=400)
            if row["archived"] or row["status"] in ("accepted", "cancelled"):
                raise StoreError("run_already_terminal", "已验收、已取消或已归档的任务无法登记回读", status=409)
            if try_finalize_accept:
                if row["status"] != "ready_to_accept":
                    raise StoreError(
                        "invalid_task_state_for_acceptance",
                        f"当前任务状态 ({row['status']}) 不可执行产物验收，仅 ready_to_accept 且未归档任务可验收",
                        status=409,
                    )
                pend_decs, _ = self._decisions_state_conn(conn, row)
                if pend_decs:
                    raise StoreError(
                        "pending_decisions_unresolved",
                        f"尚有 {len(pend_decs)} 项待拍板决定未确认，无法完成最终验收",
                        status=409,
                        details={"pendingDecisionIds": [d["decisionId"] for d in pend_decs]},
                    )

            tasks = conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (row["run_id"],)).fetchall()
            target_task = next((t for t in tasks if str(t["card_id"]) == clean_cid), None)
            if not target_task:
                raise StoreError("card_not_found", f"未找到指定卡片: {clean_cid}", status=404)
            eff_cid = str(target_task["card_id"])
            cur_att = int(target_task["attempt"] or 0)
            if cur_att < 1:
                raise StoreError("readback_card_not_executed", f"卡片 {eff_cid} 尚未执行，无法登记回读", status=409)
            if target_task["active_dispatch_id"] is not None or str(target_task["status"] or "") in ("queued", "running", "verifying"):
                raise StoreError(
                    "readback_card_still_running",
                    f"卡片 {eff_cid} 仍在执行或尚未结算，禁止预先登记回读",
                    status=409,
                )
            if try_finalize_accept and str(target_task["status"] or "") != "passed":
                raise StoreError(
                    "readback_card_not_passed",
                    f"卡片 {eff_cid} 当前状态 ({target_task['status']}) 未交回通过，不可确认生效验收",
                    status=409,
                )
            latest_disp = conn.execute(
                "SELECT dispatch_id, attempt, status, pid, pgid, reason_code, proc_meta_json FROM dispatches "
                "WHERE run_id = ? AND card_id = ? ORDER BY rowid DESC LIMIT 1",
                (row["run_id"], eff_cid),
            ).fetchone()
            if (
                latest_disp is None
                or str(latest_disp["status"] or "") in ("running", "verifying")
                or self._is_dispatch_drain_held(latest_disp)
            ):
                raise StoreError(
                    "readback_card_still_running",
                    f"卡片 {eff_cid} 的执行进程尚未完全排空或结算，禁止登记回读",
                    status=409,
                )
            latest_did = str(latest_disp["dispatch_id"])
            if attempt is not None and attempt != cur_att:
                raise StoreError(
                    "readback_attempt_mismatch",
                    f"回读尝试号过期或不匹配（当前 attempt={cur_att}，提交 attempt={attempt}）",
                    status=409,
                    details={"cardId": eff_cid, "currentAttempt": cur_att, "submittedAttempt": attempt},
                )
            if clean_did and clean_did != latest_did:
                raise StoreError(
                    "readback_dispatch_mismatch",
                    f"回读派发标识过期或不匹配（当前 dispatchId={latest_did}，提交={clean_did}）",
                    status=409,
                    details={"cardId": eff_cid, "currentDispatchId": latest_did, "submittedDispatchId": clean_did},
                )
            eff_att = cur_att
            acc_ev = _json_loads(row["acceptance_evidence_json"], {}) if "acceptance_evidence_json" in row.keys() else {}
            if not isinstance(acc_ev, dict):
                acc_ev = {}
            grants = dict(acc_ev.get("readbackGrants")) if isinstance(acc_ev.get("readbackGrants"), dict) else {}
            grant_key = f"{eff_cid}:{eff_att}"
            existing_grant = grants.get(grant_key) if isinstance(grants.get(grant_key), dict) else None
            if existing_grant is not None and existing_grant.get("used") is True:
                raise StoreError(
                    "readback_grant_already_used",
                    f"{eff_cid} (attempt {eff_att}) 的回读授权已被消费，禁止重放或重置",
                    status=409,
                    details={"cardId": eff_cid, "attempt": eff_att, "dispatchId": latest_did},
                )

            # P0-1 & P2-1: Optimistic version check on EVERY write (including initial rev=0 -> rejects non-zero expectedReadbackRev!)
            cur_rev = int(existing_grant.get("readbackRev") or 0) if existing_grant is not None else 0
            idempotent_replay = False
            if eff_expected_rev != cur_rev:
                same_payload = False
                prev_rev = existing_grant.get("prevRev") if existing_grant is not None else None
                if existing_grant is not None:
                    same_payload = (
                        existing_grant.get("readbackVerified") is bool(readback_verified)
                        and str(existing_grant.get("readbackState") or "").strip().lower() == rb_state
                        and str(existing_grant.get("readbackSummary") or "") == clean_summary
                        and str(existing_grant.get("dispatchId") or "") == latest_did
                        and (not norm_outcome or str(existing_grant.get("outcome") or "").strip().lower() == norm_outcome)
                    )
                if existing_grant is not None and prev_rev is not None and int(prev_rev) == eff_expected_rev and same_payload:
                    idempotent_replay = True
                    grant_obj = dict(existing_grant)
                else:
                    raise StoreError(
                        "readback_stale_version",
                        f"{eff_cid} (attempt {eff_att}) 回读版本不匹配（当前 readbackRev={cur_rev}，提交={eff_expected_rev}），拒绝旧观察或错版本写入",
                        status=409,
                        details={
                            "cardId": eff_cid,
                            "attempt": eff_att,
                            "dispatchId": latest_did,
                            "currentReadbackRev": cur_rev,
                            "expectedReadbackRev": eff_expected_rev,
                            "currentReadbackState": str(existing_grant.get("readbackState") or "") if existing_grant is not None else "",
                        },
                    )
            else:
                new_rev = cur_rev + 1
                grant_obj = {
                    "cardId": eff_cid,
                    "attempt": eff_att,
                    "dispatchId": latest_did,
                    "readbackVerified": bool(readback_verified),
                    "readbackState": rb_state,
                    "readbackSummary": clean_summary,
                    "outcome": norm_outcome,
                    "readbackRev": new_rev,
                    "prevRev": cur_rev,
                    "used": False,
                    "recordedAt": now,
                }
                grants[grant_key] = grant_obj
                acc_ev["readbackGrants"] = grants
                acc_ev["lastReadback"] = grant_obj
                conn.execute(
                    "UPDATE runs SET acceptance_evidence_json = ?, updated_at = ? WHERE run_id = ?",
                    (_json_dumps(acc_ev), now, row["run_id"]),
                )
                self._append_event(
                    conn, pending,
                    kind="controlled_op_readback",
                    project_id=row["project_id"],
                    task_ref=row["task_ref"],
                    sender_role="user",
                    text=f"已登记 {eff_cid} (attempt {eff_att}, {latest_did}, r{new_rev}) 回读状态：{rb_state}",
                    meta={
                        "cardId": eff_cid,
                        "attempt": eff_att,
                        "dispatchId": latest_did,
                        "readbackState": rb_state,
                        "readbackVerified": bool(readback_verified),
                        "readbackRev": new_rev,
                    },
                )

            if not try_finalize_accept:
                return {
                    "taskRef": row["task_ref"],
                    "projectId": row["project_id"],
                    "artifactType": "controlled_op",
                    "readbackRecorded": True,
                    "idempotentReplay": idempotent_replay,
                    "accepted": False,
                    "readback": grant_obj,
                    "run": self._project_run_detail_conn(conn, row["task_ref"]),
                }

            # P1-1: Per-card confirmation check — NEVER mark whole run accepted while ANY executed/passed card lacks current confirmed readback!
            remaining_cards: list[dict[str, Any]] = []
            for t_row in tasks:
                t_cid = str(t_row["card_id"])
                t_att = int(t_row["attempt"] or 0)
                t_status = str(t_row["status"] or "")
                t_disp = conn.execute(
                    "SELECT dispatch_id, status FROM dispatches WHERE run_id = ? AND card_id = ? ORDER BY rowid DESC LIMIT 1",
                    (row["run_id"], t_cid),
                ).fetchone()
                # Never-executed card on partial-allowed run needs no external readback
                if t_att <= 0 and t_disp is None and t_status != "passed":
                    continue
                t_did = str(t_disp["dispatch_id"]) if t_disp is not None else ""
                g_key = f"{t_cid}:{t_att}"
                g_row = grants.get(g_key) if isinstance(grants.get(g_key), dict) else None
                g_state = str((g_row or {}).get("readbackState") or "").strip().lower()
                g_out = str((g_row or {}).get("outcome") or "").strip().lower()
                g_ok_disp = bool(g_row and t_did and str(g_row.get("dispatchId") or "") == t_did and g_row.get("used") is not True)
                if t_status == "passed":
                    card_confirmed = (
                        g_ok_disp
                        and g_row.get("readbackVerified") is True
                        and g_state == "confirmed"
                        and g_out in _ok_outcomes
                    )
                    if not card_confirmed:
                        remaining_cards.append({
                            "cardId": t_cid,
                            "attempt": t_att,
                            "dispatchId": t_did,
                            "readbackState": g_state or "pending",
                            "readbackRev": int((g_row or {}).get("readbackRev") or 0),
                        })
                else:
                    # Executed non-passed card (e.g. partial-allowed run): must be explicitly confirmed_not_applied before accepting whole run!
                    card_accounted = (
                        g_ok_disp
                        and g_row.get("readbackVerified") is True
                        and g_state == "confirmed_not_applied"
                    )
                    if not card_accounted:
                        remaining_cards.append({
                            "cardId": t_cid,
                            "attempt": t_att,
                            "dispatchId": t_did,
                            "readbackState": g_state or "pending",
                            "readbackRev": int((g_row or {}).get("readbackRev") or 0),
                        })

            if remaining_cards:
                rem_names = ", ".join(c["cardId"] for c in remaining_cards)
                partial_verdict = {
                    "passed": False,
                    "code": "controlled_op_partial_readback",
                    "reasonZh": f"已确认 {eff_cid} 生效；仍有 {len(remaining_cards)} 张卡待确认回读（{rem_names}），整单暂未验收",
                    "artifactType": "controlled_op",
                    "verifiedAt": now,
                    "missingCapabilities": [],
                    "checks": [{"kind": "readback_confirmed", "ok": True, "cardId": eff_cid, "attempt": eff_att, "dispatchId": latest_did}],
                    "preview": (accept_verdict or {}).get("preview"),
                }
                return {
                    "taskRef": row["task_ref"],
                    "projectId": row["project_id"],
                    "artifactType": "controlled_op",
                    "readbackRecorded": True,
                    "idempotentReplay": idempotent_replay,
                    "accepted": False,
                    "readback": grant_obj,
                    "remainingCards": remaining_cards,
                    "verdict": partial_verdict,
                    "run": self._project_run_detail_conn(conn, row["task_ref"]),
                }

            # All executed cards verified on their current attempts -> accept the whole run atomically!
            final_verdict = dict(accept_verdict or {
                "passed": True,
                "code": "accepted",
                "reasonZh": "受控操作全部卡片已回读确认并通过验收",
                "artifactType": "controlled_op",
                "verifiedAt": now,
                "missingCapabilities": [],
                "checks": [{"kind": "readback_confirmed", "ok": True, "outcome": norm_outcome, "readbackState": "confirmed"}],
                "preview": None,
            })
            stored_verdict = {**final_verdict, "readbackGrants": grants, "lastReadback": grant_obj}
            conn.execute(
                "UPDATE runs SET status = 'accepted', acceptance_evidence_json = ?, updated_at = ? WHERE run_id = ?",
                (_json_dumps(stored_verdict), now, row["run_id"]),
            )
            self._append_event(
                conn, pending,
                kind="artifact_accepted",
                project_id=row["project_id"],
                task_ref=row["task_ref"],
                sender_role="system",
                text=final_verdict["reasonZh"],
                meta={"artifactType": "controlled_op", "code": final_verdict["code"], "status": "accepted"},
            )
            self._settle_unreachable_queued_mentions_conn(
                conn, pending, row["run_id"], row["task_ref"], now=now, reason_override="task_accepted", force_all=True,
            )
            return {
                "taskRef": row["task_ref"],
                "projectId": row["project_id"],
                "artifactType": "controlled_op",
                "readbackRecorded": True,
                "idempotentReplay": idempotent_replay,
                "accepted": True,
                "readback": grant_obj,
                "remainingCards": [],
                "verdict": final_verdict,
                "run": self._project_run_detail_conn(conn, row["task_ref"]),
            }

    def _verify_expected_dispatches_conn(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        expected_dispatches: dict[str, tuple[int, str]],
    ) -> None:
        """Fail closed unless every card is still passed at the exact non-salvaged dispatch generation."""
        if str(row["approval_mode"] or "") != "turbo":
            raise StoreError(
                "approval_mode_changed_for_acceptance",
                "任务审批策略已变更，已中止自动验收",
                status=409,
            )
        pend_decs, _ = self._decisions_state_conn(conn, row)
        if pend_decs:
            raise StoreError(
                "pending_decisions_unresolved",
                f"尚有 {len(pend_decs)} 项待拍板决定未确认，无法完成最终验收",
                status=409,
                details={"pendingDecisionIds": [d["decisionId"] for d in pend_decs]},
            )
        if not expected_dispatches:
            raise StoreError("stale_dispatch_for_acceptance", "缺少逐卡派发代际校验信息，已中止自动验收", status=409)
        task_rows = conn.execute(
            "SELECT card_id, status, attempt, delivery_json FROM tasks WHERE run_id = ?",
            (row["run_id"],),
        ).fetchall()
        by_cid = {str(t["card_id"]): t for t in task_rows}
        if not by_cid or set(by_cid.keys()) != set(expected_dispatches.keys()):
            raise StoreError(
                "stale_dispatch_for_acceptance",
                "任务卡片集合已变更，已中止自动验收",
                status=409,
            )
        for cid, (exp_attempt_raw, exp_did_raw) in expected_dispatches.items():
            try:
                exp_attempt = int(exp_attempt_raw)
            except (TypeError, ValueError):
                raise StoreError("stale_dispatch_for_acceptance", f"卡片 {cid} 派发轮次无效", status=409)
            exp_did = str(exp_did_raw or "").strip()
            if exp_attempt <= 0 or not exp_did:
                raise StoreError("stale_dispatch_for_acceptance", f"卡片 {cid} 缺少派发代际标识", status=409)
            t = by_cid[cid]
            if str(t["status"]) != "passed" or int(t["attempt"] or 0) != exp_attempt:
                raise StoreError(
                    "stale_dispatch_for_acceptance",
                    f"卡片 {cid} 状态或轮次已变更，已中止自动验收",
                    status=409,
                )
            delivery_obj = _json_loads(t["delivery_json"], {})
            if isinstance(delivery_obj, dict) and delivery_obj.get("salvaged") is True:
                raise StoreError(
                    "salvaged_delivery_requires_manual_acceptance",
                    f"卡片 {cid} 为兜底回收产物，需人工确认验收",
                    status=409,
                )
            latest_disp = conn.execute(
                "SELECT dispatch_id, attempt, status, stats_json FROM dispatches "
                "WHERE run_id = ? AND card_id = ? ORDER BY attempt DESC, rowid DESC LIMIT 1",
                (row["run_id"], cid),
            ).fetchone()
            if (
                not latest_disp
                or str(latest_disp["dispatch_id"]) != exp_did
                or int(latest_disp["attempt"] or 0) != exp_attempt
                or str(latest_disp["status"]) != "passed"
            ):
                raise StoreError(
                    "stale_dispatch_for_acceptance",
                    f"卡片 {cid} 最新派发代际不匹配，已中止自动验收",
                    status=409,
                )
            stats_obj = _json_loads(latest_disp["stats_json"], {})
            if isinstance(stats_obj, dict) and stats_obj.get("salvaged") is True:
                raise StoreError(
                    "salvaged_delivery_requires_manual_acceptance",
                    f"卡片 {cid} 派发统计标记为兜底回收，需人工确认验收",
                    status=409,
                )

    def record_artifact_acceptance(
        self,
        task_ref: str,
        *,
        project_id: str = "",
        evidence: dict[str, Any],
        workspace: Path | None = None,
        declared_capabilities: dict[str, Any] | set[str] | list[str] | None = None,
        expected_dispatches: dict[str, tuple[int, str]] | None = None,
    ) -> dict[str, Any]:
        """Evaluate & record non-code artifact acceptance outside SQLite write lock, strictly serialized per task."""
        resolved_ref = self._resolve_task_ref_unlocked(task_ref)
        if not resolved_ref:
            raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
        with self._get_accept_lock(resolved_ref):
            # P0-1 & P1-1: ALL controlled_op acceptance & readback registration go through the unified
            # per-card identity + status + optimistic readbackRev path!
            ev_dict = evidence if isinstance(evidence, dict) else {}
            raw_rb_in = str(ev_dict.get("readbackState") or ev_dict.get("readback_state") or "").strip().lower()
            rb_state_in = "confirmed" if raw_rb_in == "confirmed_applied" else raw_rb_in
            rb_verified_in = ev_dict.get("readbackVerified") is True or ev_dict.get("readback_verified") is True
            exp_rb_rev = (
                ev_dict.get("expectedReadbackRev")
                if "expectedReadbackRev" in ev_dict
                else ev_dict.get("expected_readback_rev")
            )
            with self._read() as conn:
                row_chk = self._resolve_run_row(conn, resolved_ref)
                is_ctrl_op = bool(
                    row_chk
                    and normalize_artifact_type(row_chk["artifact_type"] if "artifact_type" in row_chk.keys() else "code")
                    == "controlled_op"
                )
                ctrl_aspec = _json_loads(row_chk["artifact_spec_json"], {}) if (row_chk and "artifact_spec_json" in row_chk.keys()) else {}
            if is_ctrl_op:
                if rb_state_in == "confirmed_not_applied" and rb_verified_in:
                    rb_res = self._record_controlled_op_readback_locked(
                        resolved_ref,
                        task_ref_raw=task_ref,
                        project_id=project_id,
                        card_id=str(ev_dict.get("cardId") or ev_dict.get("card_id") or ""),
                        attempt=ev_dict.get("attempt"),
                        dispatch_id=str(ev_dict.get("dispatchId") or ev_dict.get("dispatch_id") or ""),
                        readback_verified=True,
                        rb_state="confirmed_not_applied",
                        readback_summary=str(ev_dict.get("readbackSummary") or ev_dict.get("summary") or ""),
                        expected_readback_rev=exp_rb_rev,
                        try_finalize_accept=False,
                        now=utcnow(),
                    )
                    verdict_rb = {
                        "passed": False,
                        "code": "readback_confirmed_not_applied",
                        "reasonZh": "已登记回读确认（外部操作未生效），现允许对该卡执行一次显式人工重试",
                        "artifactType": "controlled_op",
                        "verifiedAt": utcnow(),
                        "readbackState": "confirmed_not_applied",
                        "readback": rb_res["readback"],
                        "missingCapabilities": [],
                        "checks": [{"kind": "readback_confirmed_not_applied", "ok": True, "cardId": rb_res["readback"]["cardId"], "attempt": rb_res["readback"]["attempt"], "dispatchId": rb_res["readback"]["dispatchId"]}],
                        "preview": None,
                    }
                    return {
                        "taskRef": rb_res["taskRef"],
                        "projectId": rb_res["projectId"],
                        "artifactType": "controlled_op",
                        "readbackRecorded": True,
                        "idempotentReplay": rb_res.get("idempotentReplay", False),
                        "accepted": False,
                        "readback": rb_res["readback"],
                        "verdict": verdict_rb,
                        "run": rb_res["run"],
                    }

                # Positive controlled_op acceptance: validate evidence structure first, then run unified per-card identity & version check!
                verdict_ctrl = evaluate_artifact_acceptance(
                    "controlled_op",
                    spec=ctrl_aspec if isinstance(ctrl_aspec, dict) else {},
                    evidence=ev_dict,
                    workspace=workspace,
                    declared_capabilities=declared_capabilities,
                )
                if verdict_ctrl["passed"]:
                    return self._record_controlled_op_readback_locked(
                        resolved_ref,
                        task_ref_raw=task_ref,
                        project_id=project_id,
                        card_id=str(ev_dict.get("cardId") or ev_dict.get("card_id") or ""),
                        attempt=ev_dict.get("attempt"),
                        dispatch_id=str(ev_dict.get("dispatchId") or ev_dict.get("dispatch_id") or ""),
                        readback_verified=True,
                        rb_state="confirmed",
                        readback_summary=str(ev_dict.get("readbackSummary") or ev_dict.get("summary") or ""),
                        expected_readback_rev=exp_rb_rev,
                        outcome=str(ev_dict.get("outcome") or ""),
                        try_finalize_accept=True,
                        accept_verdict=verdict_ctrl,
                        now=utcnow(),
                    )

            # Phase 1 (read-only): validate state, project, artifact_type, and load spec/workspace
            with self._read() as conn:
                row = self._resolve_run_row(conn, resolved_ref)
                if not row:
                    raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
                if project_id and str(row["project_id"]) != str(project_id):
                    raise StoreError("project_mismatch", "任务不属于指定项目", status=403)
                atype = normalize_artifact_type(row["artifact_type"] if "artifact_type" in row.keys() else "code")
                if atype == "code":
                    raise StoreError(
                        "code_acceptance_via_verify_and_merge",
                        "代码任务必须走独立工作树验证与合入验收路径",
                        status=409,
                    )
                if row["archived"] or row["status"] != "ready_to_accept":
                    raise StoreError(
                        "invalid_task_state_for_acceptance",
                        f"当前任务状态 ({row['status']}) 不可执行产物验收，仅 ready_to_accept 且未归档任务可验收",
                        status=409,
                    )
                if expected_dispatches is not None:
                    self._verify_expected_dispatches_conn(conn, row, expected_dispatches)
                pend_decs, _ = self._decisions_state_conn(conn, row)
                if pend_decs:
                    raise StoreError(
                        "pending_decisions_unresolved",
                        f"尚有 {len(pend_decs)} 项待拍板决定未确认，无法完成最终验收",
                        status=409,
                        details={"pendingDecisionIds": [d["decisionId"] for d in pend_decs]},
                    )
                aspec = _json_loads(row["artifact_spec_json"], {}) if "artifact_spec_json" in row.keys() else {}
                ws_path = workspace
                if ws_path is None:
                    proj = conn.execute("SELECT workspace_path FROM projects WHERE project_id = ?", (row["project_id"],)).fetchone()
                    if proj and proj["workspace_path"]:
                        ws_path = Path(proj["workspace_path"])

            # Phase 2 (no DB lock held!): run streaming file/artifact inspection
            verdict = evaluate_artifact_acceptance(
                atype,
                spec=aspec if isinstance(aspec, dict) else {},
                evidence=evidence if isinstance(evidence, dict) else {},
                workspace=ws_path,
                declared_capabilities=declared_capabilities,
            )

            # Phase 3 (atomic write tx): re-verify status & persist verdict
            now = utcnow()
            with self._tx() as (conn, pending):
                row = self._resolve_run_row(conn, resolved_ref)
                if not row:
                    raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
                if row["archived"] or row["status"] != "ready_to_accept":
                    raise StoreError(
                        "invalid_task_state_for_acceptance",
                        f"任务状态已变更 ({row['status']})，已中止验收写入",
                        status=409,
                    )
                if expected_dispatches is not None:
                    self._verify_expected_dispatches_conn(conn, row, expected_dispatches)
                # Preserve any existing readbackGrants alongside latest acceptance verdict
                prev_acc = _json_loads(row["acceptance_evidence_json"], {}) if "acceptance_evidence_json" in row.keys() else {}
                stored_verdict = dict(verdict)
                if isinstance(prev_acc, dict) and isinstance(prev_acc.get("readbackGrants"), dict):
                    stored_verdict["readbackGrants"] = prev_acc["readbackGrants"]
                conn.execute(
                    "UPDATE runs SET acceptance_evidence_json = ?, updated_at = ? WHERE run_id = ?",
                    (_json_dumps(stored_verdict), now, row["run_id"]),
                )
                if verdict["passed"]:
                    conn.execute(
                        "UPDATE runs SET status = 'accepted', updated_at = ? WHERE run_id = ?",
                        (now, row["run_id"]),
                    )
                    self._append_event(
                        conn, pending,
                        kind="artifact_accepted",
                        project_id=row["project_id"],
                        task_ref=row["task_ref"],
                        sender_role="system",
                        text=verdict["reasonZh"],
                        meta={
                            "artifactType": atype, "code": verdict["code"], "status": "accepted",
                            "approvalMode": str(row["approval_mode"] or ""),
                            "autoAccepted": str(row["approval_mode"] or "") == "turbo",
                        },
                    )
                    self._settle_unreachable_queued_mentions_conn(
                        conn, pending, row["run_id"], row["task_ref"], now=now, reason_override="task_accepted", force_all=True,
                    )
                else:
                    self._append_event(
                        conn, pending,
                        kind="artifact_acceptance_blocked",
                        project_id=row["project_id"],
                        task_ref=row["task_ref"],
                        sender_role="system",
                        text=verdict["reasonZh"],
                        meta={"artifactType": atype, "code": verdict["code"], "missingCapabilities": verdict.get("missingCapabilities", [])},
                    )
                return {
                    "taskRef": row["task_ref"],
                    "projectId": row["project_id"],
                    "artifactType": atype,
                    "verdict": verdict,
                    "run": self._project_run_detail_conn(conn, row["task_ref"]),
                }

    def record_admin_approval(
        self,
        *,
        request_id: str,
        kind: str,
        title: str,
        summary: str = "",
        outcome: str = "approved",
        payload: dict[str, Any] | None = None,
    ) -> None:
        now = utcnow()
        with self._tx() as (conn, _):
            conn.execute(
                "INSERT OR REPLACE INTO approvals(request_id, task_ref, project_id, kind, title, outcome, summary, payload_json, created_at, decided_at) "
                "VALUES (?, '', '', ?, ?, ?, ?, ?, ?, ?)",
                (request_id, kind, title[:160], outcome, summary[:400], _json_dumps(payload or {}), now, now),
            )

    def list_approvals(self, *, limit: int = 30, outcome: str = "all", project_id: str = "", task_ref: str = "") -> list[dict[str, Any]]:
        with self._read() as conn:
            clauses = ["1=1"]
            params: list[Any] = []
            if outcome and outcome != "all":
                clauses.append("outcome = ?")
                params.append(outcome)
            if project_id:
                clauses.append("project_id = ?")
                params.append(project_id)
            if task_ref:
                clauses.append("(task_ref = ? OR request_id = ?)")
                params.extend([task_ref, task_ref])
            params.append(max(1, min(50, int(limit))))
            rows = conn.execute(
                f"SELECT * FROM approvals WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            kind_labels = {"dispatch": "开工审批", "final_accept": "终验合入", "policy": "策略变更"}
            out_labels = {"queued": "待确认", "approved": "已通过", "used": "已使用", "rejected": "已拒绝", "expired": "已过期", "cancelled": "已取消"}
            return [
                {
                    "request_id": r["request_id"],
                    "requestId": r["request_id"],
                    "id": r["request_id"],
                    "taskRef": r["task_ref"],
                    "projectId": r["project_id"],
                    "title": r["title"],
                    "kind": r["kind"],
                    "kind_label": kind_labels.get(r["kind"], r["kind"]),
                    "outcome": r["outcome"],
                    "outcome_label": out_labels.get(r["outcome"], r["outcome"]),
                    "decided_at": _iso_to_epoch_sec(r["decided_at"] or r["created_at"]),
                    "decidedAt": r["decided_at"] or r["created_at"],
                    "summary": r["summary"],
                }
                for r in rows
            ]

    # ── Projections matching window/kimi_vendor & scripts/teamup_cli.py ────────

    def _task_state_row(self, r: sqlite3.Row) -> dict[str, Any]:
        start_state_map = {
            "pending_approval": "pending",
            "running": "committed",
            "ready_to_accept": "committed",
            "accepted": "committed",
            "failed": "committed",
            "cancelled": "cancelled",
        }
        term = r["status"] if r["status"] in ("accepted", "failed", "cancelled") else None
        return {
            "task_id": r["task_ref"],
            "project_id": r["project_id"],
            "title": r["title"],
            "display_title": r["title"],
            "archived": bool(r["archived"]),
            "deleted": bool(r["deleted"]),
            "request_id": r["request_id"] or "",
            "start_state": start_state_map.get(r["status"], "committed"),
            "terminal_state": term,
            "updated_at": r["updated_at"],
            "last_activity_at": r["updated_at"],
            # v0.3.0 local workbench owns every task; an empty origin keeps the UI
            # from treating local tasks as historical read-only deployments.
            "origin_deployment": "",
            "has_snapshot": True,
        }

    def task_states_map(self, *, include_archived: bool = True) -> dict[str, dict[str, Any]]:
        with self._read() as conn:
            sql = "SELECT * FROM runs WHERE deleted = 0"
            if not include_archived:
                sql += " AND archived = 0"
            sql += " ORDER BY updated_at DESC"
            return {r["task_ref"]: self._task_state_row(r) for r in conn.execute(sql).fetchall()}

    def list_runs(self, *, archived: bool = False, project_id: str = "") -> list[dict[str, Any]]:
        with self._read() as conn:
            clauses = ["deleted = 0", "archived = ?"]
            params: list[Any] = [1 if archived else 0]
            if project_id:
                clauses.append("project_id = ?")
                params.append(project_id)
            rows = conn.execute(
                f"SELECT * FROM runs WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC",
                params,
            ).fetchall()
            out = []
            for r in rows:
                tasks = conn.execute("SELECT status FROM tasks WHERE run_id = ?", (r["run_id"],)).fetchall()
                counts = self._counts_from_states([t["status"] for t in tasks])
                out.append({
                    "taskRef": r["task_ref"],
                    "projectId": r["project_id"],
                    "title": r["title"],
                    "startRequestId": r["request_id"],
                    "startState": "pending" if r["status"] == "pending_approval" else "committed",
                    "archived": bool(r["archived"]),
                    "originDeployment": "",
                    "active": r["status"] in ("pending_approval", "running", "ready_to_accept"),
                    "phase": self._run_phase(r["status"]),
                    "collectReady": r["status"] == "ready_to_accept",
                    "counts": counts,
                })
            return out

    def get_active_summary(
        self,
        *,
        per_role_concurrency: int = DEFAULT_PER_ROLE_CONCURRENCY,
        role_max_concurrency: dict[str, int] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        role_caps: dict[str, int] = {}
        if isinstance(role_max_concurrency, dict):
            for raw_role, raw_cap in role_max_concurrency.items():
                r_key = str(raw_role or "").strip().lower()
                if not r_key or raw_cap is None or isinstance(raw_cap, bool):
                    continue
                try:
                    cap_val = int(raw_cap)
                except (TypeError, ValueError, OverflowError):
                    continue
                if cap_val >= 1:
                    role_caps[r_key] = cap_val
        with self._read() as conn:
            runs = conn.execute(
                "SELECT * FROM runs WHERE deleted = 0 AND archived = 0 "
                "AND status IN ('pending_approval','running','ready_to_accept') ORDER BY updated_at DESC"
            ).fetchall()
            active_tasks = []
            for r in runs:
                tasks = conn.execute("SELECT status FROM tasks WHERE run_id = ?", (r["run_id"],)).fetchall()
                counts = self._counts_from_states([t["status"] for t in tasks])
                stage_map = {
                    "pending_approval": "待批准",
                    "running": "执行中",
                    "ready_to_accept": "待验收",
                }
                active_tasks.append({
                    "taskRef": r["task_ref"],
                    "projectId": r["project_id"],
                    "title": r["title"],
                    "phase": self._run_phase(r["status"]),
                    "stageLabel": stage_map.get(r["status"], r["status"]),
                    "leadRole": r["lead_role"],
                    "collectReady": r["status"] == "ready_to_accept",
                    "hasPendingFinal": r["status"] == "ready_to_accept",
                    "counts": counts,
                })
            running_roles: dict[str, dict[str, Any]] = {}
            for d in conn.execute(
                "SELECT d.role, d.card_id, d.status, d.started_at, d.dispatch_id, r.task_ref FROM dispatches d "
                "JOIN runs r ON r.run_id = d.run_id WHERE d.status IN ('running','verifying') "
                "ORDER BY d.started_at ASC, d.dispatch_id ASC"
            ).fetchall():
                item = {
                    "taskRef": d["task_ref"],
                    "cardId": d["card_id"],
                    "state": "verifying" if d["status"] == "verifying" else "executing",
                }
                role = str(d["role"])
                if role not in running_roles:
                    override_cap = role_caps.get(role.strip().lower())
                    eff_cap = (
                        override_cap
                        if (override_cap is not None and override_cap >= 1)
                        else max(1, int(per_role_concurrency))
                    )
                    running_roles[role] = {
                        "count": 0,
                        "maxConcurrency": eff_cap,
                        "items": [],
                    }
                running_roles[role]["count"] += 1
                running_roles[role]["items"].append(item)
            for entry in running_roles.values():
                items = entry["items"]
                representative = next(
                    (it for it in items if it["state"] == "verifying"),
                    items[0],
                )
                entry["taskRef"] = representative["taskRef"]
                entry["cardId"] = representative["cardId"]
                entry["state"] = representative["state"]
            return active_tasks, running_roles

    @staticmethod
    def _counts_from_states(states: list[str]) -> dict[str, int]:
        return {
            "total": len(states),
            "green": sum(1 for s in states if s == "passed"),
            "red": sum(1 for s in states if s in ("failed_exhausted", "blocked_failed", "cancelled")),
            "running": sum(1 for s in states if s in ("running", "verifying")),
            "queued": sum(1 for s in states if s == "queued"),
        }

    @staticmethod
    def _run_phase(status: str) -> str:
        return {
            "pending_approval": "pending_approval",
            "running": "open",
            "ready_to_accept": "collect_ready",
            "accepted": "accepted",
            "failed": "failed",
            "cancelled": "cancelled",
        }.get(status, status)

    def get_run_detail(self, ref: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = self._resolve_run_row(conn, ref)
            if not row:
                return None
            return self._project_run_detail_conn(conn, row["task_ref"])

    def _project_run_detail_conn(self, conn: sqlite3.Connection, task_ref: str) -> dict[str, Any]:
        run = conn.execute("SELECT * FROM runs WHERE task_ref = ?", (task_ref,)).fetchone()
        tasks = conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run["run_id"],)).fetchall()
        cards_out = []
        branches_out = []
        states = []
        for t in tasks:
            states.append(t["status"])
            dispatches = conn.execute(
                "SELECT * FROM dispatches WHERE run_id = ? AND card_id = ? ORDER BY rowid ASC",
                (run["run_id"], t["card_id"]),
            ).fetchall()
            ui_status = {
                "queued": "queued",
                "running": "executing",
                "verifying": "verifying",
                "passed": "passed",
                "failed_exhausted": "failed_exhausted",
                "blocked_failed": "blocked_non_retryable",
                "cancelled": "blocked_non_retryable",
            }.get(t["status"], t["status"])
            runs_list = []
            for d in dispatches:
                d_vf = _json_loads(d["verify_failure_json"], None)
                runs_list.append({
                    "dispatchId": d["dispatch_id"],
                    "attempt": int(d["attempt"]),
                    "kind": d["kind"],
                    "role": d["role"],
                    "status": "executing" if d["status"] == "running" else d["status"],
                    "startedAt": _iso_to_epoch_ms(d["started_at"]),
                    "endedAt": _iso_to_epoch_ms(d["ended_at"]),
                    "startedAtIso": d["started_at"],
                    "endedAtIso": d["ended_at"],
                    "commitSha": d["commit_sha"],
                    "actualModel": d["actual_model"],
                    "reasonCode": d["reason_code"],
                    "reasonZh": d["reason_zh"],
                    **(_error_detail(d["summary"]) if d["status"] == "failed" else {}),
                    **({"verifyFailure": d_vf} if d_vf else {}),
                })
            live_prog = self.get_live_progress(t["active_dispatch_id"]) if t["status"] in ("running", "verifying") else None
            vf = _json_loads(t["verify_failure_json"], None)
            delivery = _json_loads(t["delivery_json"], None)
            card_obj = {
                "cardId": t["card_id"],
                "title": t["title"],
                "summary": t["summary"],
                "paths": _json_loads(t["paths_json"], []),
                "dependsOn": _json_loads(t["depends_on_json"], []),
                "status": ui_status,
                "assignedRole": t["assigned_role"],
                "eligibleRoles": _json_loads(t["eligible_roles_json"], []),
                "attempt": int(t["attempt"]),
                "maxAttempts": int(t["max_attempts"]),
                "timeoutSeconds": int(t["timeout_seconds"]),
                "startedAt": _iso_to_epoch_ms(t["started_at"]),
                "endedAt": _iso_to_epoch_ms(t["ended_at"]),
                "commitSha": t["commit_sha"],
                "branchName": t["branch_name"],
                "worktreePath": t["worktree_path"],
                "reasonCode": t["reason_code"],
                "reasonZh": t["reason_zh"],
                "latestDispatchId": runs_list[-1]["dispatchId"] if runs_list else "",
                "runs": runs_list,
                **({"verifyFailure": vf} if vf else {}),
                **({"delivery": delivery} if delivery else {}),
                **({"liveProgress": live_prog} if live_prog else {}),
            }
            if (runs_list and t["status"] in ("failed_exhausted", "blocked_failed", "queued")
                    and t["reason_code"] == runs_list[-1]["reasonCode"] and "errorDetail" in runs_list[-1]):
                card_obj["errorDetail"] = runs_list[-1]["errorDetail"]
            cards_out.append(card_obj)
            branches_out.append({
                "role": t["assigned_role"] or t["card_id"],
                "cardId": t["card_id"],
                "state": ui_status,
                "writeRequired": True,
                "handedBack": t["status"] == "passed",
                "commitSha": t["commit_sha"],
                "receipts": [],
            })

        counts = self._counts_from_states(states)
        pool_terminal = all(s in TERMINAL_TASK_STATES for s in states) and len(states) > 0
        passed_cnt = counts["green"]
        failed_cnt = counts["red"]
        partial_success = pool_terminal and passed_cnt > 0 and failed_cnt > 0
        collect_ready = run["status"] == "ready_to_accept"
        final_approval = None
        if run["status"] in ("ready_to_accept", "accepted"):
            exp_iso = (datetime.now(timezone.utc) + timedelta(hours=24)).replace(microsecond=0).isoformat()
            final_approval = {
                "requestId": run["final_request_id"] or f"final-{run['run_id'][:24]}",
                "state": "approved" if run["status"] == "accepted" else "pending_human_approval",
                "canReapply": run["status"] == "ready_to_accept",
                "expiresAt": exp_iso,
            }
        by_role: dict[str, dict[str, Any]] = {}
        for c in cards_out:
            r_name = c.get("assignedRole")
            if r_name:
                by_role[r_name] = {
                    "cardId": c["cardId"],
                    "status": c["status"],
                    "attempt": c["attempt"],
                }
        spec_obj = _json_loads(run["spec_json"], {})
        if not isinstance(spec_obj, dict):
            spec_obj = {}
        bakeoff_meta = spec_obj.get("bakeoff") if isinstance(spec_obj.get("bakeoff"), dict) else None
        acc_ev_raw = _json_loads(run["acceptance_evidence_json"], None) if "acceptance_evidence_json" in run.keys() else None
        acc_ev_out = acc_ev_raw if acc_ev_raw else None
        rb_grants_out = (
            dict(acc_ev_raw["readbackGrants"])
            if isinstance(acc_ev_raw, dict) and isinstance(acc_ev_raw.get("readbackGrants"), dict)
            else {}
        )
        out_detail: dict[str, Any] = {
            "runId": run["run_id"],
            "taskRef": run["task_ref"],
            "projectId": run["project_id"],
            "title": run["title"],
            "scope": run["scope"],
            "leadRole": run["lead_role"],
            "baseCommit": run["base_commit"],
            "archived": bool(run["archived"]),
            "startRequestId": run["request_id"],
            "startState": "pending" if run["status"] == "pending_approval" else (
                "cancelled" if run["status"] == "cancelled" else "committed"
            ),
            "terminalState": run["status"] if run["status"] in TERMINAL_RUN_STATES else None,
            "originDeployment": "",
            "approvalMode": run["approval_mode"],
            "status": run["status"],
            "phase": self._run_phase(run["status"]),
            "collectReady": collect_ready,
            "poolTerminal": pool_terminal,
            "poolAllowsPartial": bool(run["allow_partial"]),
            "partialSuccess": partial_success,
            "passedCount": passed_cnt,
            "failedCount": failed_cnt,
            "totalCards": counts["total"],
            "cards": cards_out,
            "branches": branches_out,
            "finalApproval": final_approval,
            "dispatchPool": {
                "mode": "dynamic_pool",
                "terminal": pool_terminal,
                "counts": {
                    **counts,
                    "claimed": counts["running"] + counts["green"] + counts["red"],
                    "unclaimed": counts["queued"],
                    "rework": 0,
                },
                "byRole": by_role,
                "cards": cards_out,
            },
            "mergeResult": _json_loads(run["merge_result_json"], None),
            "artifactType": normalize_artifact_type(run["artifact_type"] if "artifact_type" in run.keys() else "code"),
            "artifactSpec": _json_loads(run["artifact_spec_json"], {}) if "artifact_spec_json" in run.keys() else {},
            "artifactAcceptance": acc_ev_out,
            "readbackGrants": rb_grants_out,
            "issueVersion": int(run["issue_version"] or 1) if "issue_version" in run.keys() else 1,
            "notifyEpoch": int(run["notify_epoch"] or 1) if "notify_epoch" in run.keys() else 1,
            "createdAt": run["created_at"],
            "updatedAt": run["updated_at"],
        }
        from .review_committee import compute_diff_fingerprint
        cur_fp = compute_diff_fingerprint(out_detail)
        out_detail["diffFingerprint"] = cur_fp
        ev_seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM events WHERE task_ref = ?",
            (run["task_ref"],),
        ).fetchone()
        out_detail["eventSeq"] = int(ev_seq_row[0]) if ev_seq_row else 0
        raw_rev = _json_loads(run["review_result_json"], None) if "review_result_json" in run.keys() else None
        if isinstance(raw_rev, dict):
            saved_fp = str(raw_rev.get("diffFingerprint") or "")
            rev_copy = dict(raw_rev)
            rev_copy["stale"] = (not saved_fp) or (saved_fp != cur_fp)
            out_detail["reviewResult"] = rev_copy
        else:
            out_detail["reviewResult"] = None
        if bakeoff_meta and bakeoff_meta.get("enabled") is True:
            out_detail["taskKind"] = "bakeoff"
            out_detail["bakeoff"] = bakeoff_meta
        return out_detail

    def get_retry_failed_spec(self, ref: str) -> dict[str, Any]:
        with self._read() as conn:
            row = self._resolve_run_row(conn, ref)
            if not row:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            failed_rows = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? AND status IN ('failed_exhausted','blocked_failed') ORDER BY ordinal ASC",
                (row["run_id"],),
            ).fetchall()
            if not failed_rows:
                raise StoreError("no_failed_cards", "该任务没有失败卡片可重试", status=409)
            cards = [
                {
                    "cardId": t["card_id"],
                    "title": t["title"],
                    "summary": t["summary"],
                    "paths": _json_loads(t["paths_json"], []),
                    "dependsOn": [d for d in _json_loads(t["depends_on_json"], []) if any(f["card_id"] == d for f in failed_rows)],
                    "eligibleRoles": _json_loads(t["eligible_roles_json"], list(_active_roles())),
                    "verifyCommands": _json_loads(t["verify_commands_json"], []),
                    "verifyPythonPath": _json_loads(t["verify_python_path_json"], []),
                    "timeoutSeconds": int(t["timeout_seconds"]),
                    "maxAttempts": int(t["max_attempts"]),
                }
                for t in failed_rows
            ]
            return {
                "ok": True,
                "taskRef": row["task_ref"],
                "projectId": row["project_id"],
                "leadRole": row["lead_role"],
                "spec": {
                    "title": f"{row['title']}（失败卡重跑）",
                    "scope": row["scope"],
                    "cards": cards,
                },
            }

    def get_card_record(self, ref: str, *, card_id: str = "", role: str = "") -> tuple[dict[str, Any], dict[str, Any]]:
        with self._read() as conn:
            run = self._resolve_run_row(conn, ref)
            if not run:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            proj = conn.execute("SELECT * FROM projects WHERE project_id = ?", (run["project_id"],)).fetchone()
            tasks = conn.execute("SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC", (run["run_id"],)).fetchall()
            matched = []
            for t in tasks:
                if card_id and t["card_id"] == card_id:
                    matched.append(t)
                elif not card_id and role and t["assigned_role"] == role:
                    matched.append(t)
                elif not card_id and not role:
                    matched.append(t)
            if not matched:
                raise StoreError("diff_unavailable", "未找到对应卡片记录", status=404)
            if len(matched) > 1 and not card_id:
                raise StoreError(
                    "diff_card_selector_required",
                    "存在多张卡片，请指定 cardId",
                    status=409,
                    details={"cards": [m["card_id"] for m in matched]},
                )
            t = matched[0]
            return (
                {
                    "runId": run["run_id"],
                    "taskRef": run["task_ref"],
                    "baseCommit": run["base_commit"],
                    "project": self._project_dict(proj),
                },
                dict(t),
            )

    def get_run_inspect(self, ref: str, *, card_id: str = "") -> dict[str, Any]:
        """Rich per-card diagnostic dump including verifyCommands, verifyFailure, worktreePath, and dispatch log tails."""
        clean_card = str(card_id or "").strip()
        if clean_card and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", clean_card):
            raise StoreError("bad_task_query", f"无效的卡片 ID: {clean_card}", status=400)
        ui_status_map = {
            "queued": "queued",
            "running": "executing",
            "verifying": "verifying",
            "passed": "passed",
            "failed_exhausted": "failed_exhausted",
            "blocked_failed": "blocked_non_retryable",
            "cancelled": "blocked_non_retryable",
        }
        with self._read() as conn:
            run = self._resolve_run_row(conn, ref)
            if not run:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            proj = conn.execute("SELECT readonly_mounts_json FROM projects WHERE project_id = ?", (run["project_id"],)).fetchone()
            mount_targets = [
                str(m.get("target") or "")
                for m in (_json_loads(proj["readonly_mounts_json"], []) if proj else [])
                if isinstance(m, dict) and m.get("target")
            ]
            tasks = conn.execute(
                "SELECT * FROM tasks WHERE run_id = ? ORDER BY ordinal ASC",
                (run["run_id"],),
            ).fetchall()
            cards_out: list[dict[str, Any]] = []
            for t in tasks:
                if clean_card and t["card_id"] != clean_card:
                    continue
                disps = conn.execute(
                    "SELECT * FROM dispatches WHERE run_id = ? AND card_id = ? ORDER BY rowid DESC LIMIT 10",
                    (run["run_id"], t["card_id"]),
                ).fetchall()
                disps.reverse()
                disp_list = []
                for d in disps:
                    st = _json_loads(d["stats_json"], {}) or {}
                    raw_sum = str(d["summary"] or "")
                    disp_list.append({
                        "dispatchId": d["dispatch_id"],
                        "attempt": int(d["attempt"]),
                        "role": d["role"],
                        "status": "executing" if d["status"] == "running" else d["status"],
                        "exitCode": d["exit_code"],
                        "reasonCode": d["reason_code"],
                        "reasonZh": d["reason_zh"],
                        "startedAt": _iso_to_epoch_ms(d["started_at"]),
                        "endedAt": _iso_to_epoch_ms(d["ended_at"]),
                        "startedAtIso": d["started_at"],
                        "endedAtIso": d["ended_at"],
                        "actualModel": d["actual_model"],
                        "commitSha": d["commit_sha"],
                        "summary": redact_secrets_only(raw_sum)[:600] if raw_sum else "",
                        "elapsedSec": st.get("elapsedSec"),
                        "cpuSeconds": st.get("cpuSeconds"),
                        "outputBytes": st.get("outputBytes"),
                        "fsChanges": st.get("fsChanges"),
                        "salvaged": bool(st.get("salvaged")),
                        "stdoutTail": str(st.get("stdoutTail") or "")[-2048:],
                        "stderrTail": str(st.get("stderrTail") or "")[-2048:],
                        "verifyFailure": _json_loads(d["verify_failure_json"], None),
                    })
                cards_out.append({
                    "cardId": t["card_id"],
                    "title": t["title"],
                    "status": ui_status_map.get(t["status"], t["status"]),
                    "dbStatus": t["status"],
                    "assignedRole": t["assigned_role"],
                    "attempt": int(t["attempt"]),
                    "maxAttempts": int(t["max_attempts"]),
                    "infraRetries": int(t["infra_retries"]),
                    "paths": _json_loads(t["paths_json"], []),
                    "dependsOn": _json_loads(t["depends_on_json"], []),
                    "verifyCommands": _json_loads(t["verify_commands_json"], []),
                    "reasonCode": t["reason_code"],
                    "reasonZh": t["reason_zh"],
                    "commitSha": t["commit_sha"],
                    "worktreePath": t["worktree_path"] or "",
                    "verifyFailure": _json_loads(t["verify_failure_json"], None),
                    "delivery": _json_loads(t["delivery_json"], None),
                    "dispatches": disp_list,
                })
            if clean_card and not cards_out:
                raise StoreError("card_not_found", f"未找到卡片: {clean_card}", status=404)
            return {
                "ok": True,
                "taskRef": run["task_ref"],
                "projectId": run["project_id"],
                "title": run["title"],
                "status": run["status"],
                "approvalMode": run["approval_mode"],
                "readonlyMountTargets": mount_targets,
                "cards": cards_out,
            }

    # ── Legacy R9 Workbench SQLite Migration (Idempotent, Read-Only Source) ────

    def import_legacy_workbench(self, legacy_db_path: Path | str) -> dict[str, int]:
        """Losslessly import projects, mounts, historical tasks/cards, messages, and role models from R9 SQLite."""
        src_path = Path(legacy_db_path)
        if not src_path.is_file():
            return {"projects": 0, "tasks": 0, "messages": 0, "models": 0}

        src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=5.0)
        src.row_factory = sqlite3.Row
        counts = {"projects": 0, "tasks": 0, "messages": 0, "models": 0}
        now = utcnow()
        try:
            tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            mounts_by_proj: dict[str, list[dict[str, str]]] = {}
            if "project_readonly_mounts" in tables:
                for mr in src.execute("SELECT project_id, mounts FROM project_readonly_mounts").fetchall():
                    raw_m = _json_loads(mr["mounts"], [])
                    if isinstance(raw_m, list) and raw_m:
                        mounts_by_proj[str(mr["project_id"])] = raw_m

            proj_rows = src.execute("SELECT * FROM projects").fetchall() if "projects" in tables else []
            task_rows = src.execute("SELECT * FROM workbench_task_state").fetchall() if "workbench_task_state" in tables else []
            msg_rows = src.execute("SELECT * FROM task_messages ORDER BY id ASC").fetchall() if "task_messages" in tables else []
            model_rows = src.execute("SELECT * FROM workbench_role_models").fetchall() if "workbench_role_models" in tables else []
        finally:
            src.close()

        with self._tx() as (conn, _):
            # 1) Projects & readonly mounts
            for pr in proj_rows:
                pid = str(pr["project_id"] or "").strip()
                if not pid:
                    continue
                mounts = mounts_by_proj.get(pid, [])
                existing = conn.execute("SELECT project_id, readonly_mounts_json FROM projects WHERE project_id = ?", (pid,)).fetchone()
                created_at = str(pr["created_at"] or now)
                if not existing:
                    deleted_val = (1 if pr["deleted"] else 0) if "deleted" in pr.keys() else (1 if pr["archived"] else 0)
                    conn.execute(
                        "INSERT INTO projects(project_id, name, workspace_path, repo_branch, readonly_mounts_json, archived, deleted, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            pid,
                            str(pr["name"] or pid),
                            str(pr["workspace_path"] or ""),
                            str(pr["repo_branch"] or "main") or "main",
                            _json_dumps(mounts),
                            1 if pr["archived"] else 0,
                            deleted_val,
                            created_at,
                            created_at,
                        ),
                    )
                    counts["projects"] += 1
                elif mounts and _json_loads(existing["readonly_mounts_json"], []) == []:
                    conn.execute(
                        "UPDATE projects SET readonly_mounts_json = ? WHERE project_id = ?",
                        (_json_dumps(mounts), pid),
                    )

            # Ensure all referenced project_ids exist
            known_pids = {r[0] for r in conn.execute("SELECT project_id FROM projects").fetchall()}

            # 2) Historical tasks & cards (always imported as terminal so they never re-dispatch)
            for tr in task_rows:
                task_ref = str(tr["task_id"] or "").strip()
                if not task_ref:
                    continue
                if conn.execute("SELECT 1 FROM runs WHERE task_ref = ?", (task_ref,)).fetchone():
                    continue
                pid = str(tr["project_id"] or "proj-default").strip() or "proj-default"
                if pid not in known_pids:
                    pid = "proj-default"
                snap = _json_loads(tr["snapshot_json"], {}) if "snapshot_json" in tr.keys() else {}
                disp = _json_loads(tr["dispatch_json"], {}) if "dispatch_json" in tr.keys() else {}
                snap_task = snap.get("task") if isinstance(snap, dict) and isinstance(snap.get("task"), dict) else {}
                draft = disp.get("draft") if isinstance(disp, dict) and isinstance(disp.get("draft"), dict) else {}

                stage_label = str(((snap_task.get("stage") or {}) if isinstance(snap_task.get("stage"), dict) else {}).get("label") or "")
                start_state = str(tr["start_state"] or "")
                if "已验收" in stage_label:
                    run_status = "accepted"
                elif "已取消" in stage_label or start_state == "cancelled":
                    run_status = "cancelled"
                elif "未验收" in stage_label or "失败" in stage_label:
                    run_status = "failed"
                else:
                    # Legacy completed historical tasks without snapshot default to accepted for clean green history
                    run_status = "accepted" if start_state == "historical" else "cancelled"

                title = str(tr["display_title"] or tr["title"] or snap_task.get("title") or draft.get("title") or task_ref).strip()[:160]
                scope = str(snap_task.get("goal") or draft.get("scope") or "").strip()
                known_roles = _known_roles()
                lead_role = str(snap_task.get("leadRole") or draft.get("leadRole") or "codex").strip().lower()
                if lead_role not in known_roles:
                    lead_role = "codex"
                updated_at = str(tr["updated_at"] or snap_task.get("updatedAt") or now)
                req_id = str(tr["request_id"] or "").strip() or None
                if req_id and conn.execute("SELECT 1 FROM runs WHERE request_id = ?", (req_id,)).fetchone():
                    req_id = None
                run_id = uuid.uuid4().hex

                conn.execute(
                    "INSERT INTO runs(run_id, task_ref, request_id, project_id, title, scope, lead_role, base_commit, "
                    "approval_mode, allow_partial, status, archived, deleted, spec_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, '', 'auto', 1, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id, task_ref, req_id, pid, title, scope, lead_role,
                        run_status, 1 if tr["archived"] else 0, 1 if tr["deleted"] else 0,
                        _json_dumps({"legacyImport": True, "originDeployment": str(tr["origin_deployment"] or "")}),
                        updated_at, updated_at,
                    ),
                )

                # Import historical cards if present in snapshot dispatchPool
                pool_cards = ((snap_task.get("dispatchPool") or {}).get("cards") if isinstance(snap_task.get("dispatchPool"), dict) else None) or []
                if isinstance(pool_cards, list):
                    for idx, c in enumerate(pool_cards):
                        if not isinstance(c, dict):
                            continue
                        cid = str(c.get("cardId") or f"card-{idx + 1}")[:64]
                        raw_st = str(c.get("status") or "")
                        c_status = {
                            "passed": "passed",
                            "failed_exhausted": "failed_exhausted",
                            "blocked_non_retryable": "blocked_failed",
                            "blocked_failed": "blocked_failed",
                        }.get(raw_st, "passed" if run_status == "accepted" else "cancelled")
                        conn.execute(
                            "INSERT OR IGNORE INTO tasks(run_id, card_id, ordinal, title, summary, paths_json, depends_on_json, "
                            "eligible_roles_json, excluded_roles_json, verify_commands_json, verify_python_path_json, "
                            "model_overrides_json, effort_overrides_json, timeout_seconds, max_attempts, infra_retries, "
                            "status, assigned_role, attempt, reason_code, reason_zh, ended_at, updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', '[]', '{}', '{}', 1200, 2, 0, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                run_id, cid, idx, str(c.get("title") or cid)[:160], str(c.get("summary") or ""),
                                _json_dumps(c.get("paths") or ["*"]), _json_dumps(c.get("dependsOn") or []),
                                _json_dumps(c.get("eligibleRoles") or list(_active_roles())),
                                c_status, c.get("assignedRole"), int(c.get("attempt") or 1),
                                c.get("reasonCode"), c.get("reasonZh"), updated_at, updated_at,
                            ),
                        )
                counts["tasks"] += 1

            # 3) Recompute each project's updated_at from latest run activity (keeps sidebar order accurate)
            conn.execute(
                "UPDATE projects SET updated_at = COALESCE("
                "(SELECT MAX(updated_at) FROM runs WHERE runs.project_id = projects.project_id AND runs.deleted = 0), "
                "updated_at)"
            )

            # 4) Messages (deduplicated)
            for mr in msg_rows:
                t_ref = str(mr["task_id"] or "").strip()
                body = str(mr["body"] or "").strip()
                if not t_ref or not body:
                    continue
                sender = str(mr["sender_role"] or "user")
                created = str(mr["created_at"] or now)
                dup = conn.execute(
                    "SELECT 1 FROM messages WHERE task_ref = ? AND sender_role = ? AND created_at = ? AND body = ? LIMIT 1",
                    (t_ref, sender, created, body),
                ).fetchone()
                if dup:
                    continue
                conn.execute(
                    "INSERT INTO messages(project_id, task_ref, sender_role, msg_kind, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (str(mr["project_id"] or ""), t_ref, sender, str(mr["msg_kind"] or "user_followup"), body, created),
                )
                counts["messages"] += 1

            # 5) Role model defaults
            if model_rows:
                cur_row = conn.execute("SELECT value_json FROM settings WHERE key = 'model_defaults'").fetchone()
                defaults = _json_loads(cur_row["value_json"], {}) if cur_row else {}
                if not isinstance(defaults, dict):
                    defaults = {}
                changed_models = False
                for m in model_rows:
                    role = str(m["role"] or "").strip().lower()
                    if role in _known_roles() and role not in defaults:
                        defaults[role] = {"model": m["model_id"], "effort": m["effort"]}
                        counts["models"] += 1
                        changed_models = True
                if changed_models:
                    conn.execute(
                        "INSERT INTO settings(key, value_json, updated_at) VALUES ('model_defaults', ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                        (_json_dumps(defaults), now),
                    )
        return counts
