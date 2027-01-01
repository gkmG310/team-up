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
from .store_discussions import StoreDiscussionsMixin
from .store_dispatches import DEFAULT_PER_ROLE_CONCURRENCY, StoreDispatchesMixin
from .store_messages import StoreMessagesMixin
from .store_projects import StoreProjectsMixin
from .store_telemetry import StoreTelemetryMixin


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
CREATE INDEX IF NOT EXISTS idx_events_kind_task ON events(kind, task_ref);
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


class TeamUpStore(
    StoreProjectsMixin,
    StoreTelemetryMixin,
    StoreDiscussionsMixin,
    StoreDispatchesMixin,
    StoreMessagesMixin,
):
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
            self.prune_terminal_worktrees(
                runtime or LocalWorktreeRuntime(worktrees_root=self.db_path.parent / "worktrees"),
                task_ref,
            )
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
                return self._task_state_row_conn(conn, updated)


    # ── Projections matching window/kimi_vendor & scripts/teamup_cli.py ────────

    @staticmethod
    def _classify_needs_human(
        r: sqlite3.Row,
        *,
        project_hidden: bool,
        run_tasks: list[sqlite3.Row],
        has_queued_approval: bool,
        confirmed_decision_ids: set[str],
        auto_review_unavailable_fp: str = "",
    ) -> tuple[bool, str, list[str]]:
        status = str(r["status"] or "")
        if bool(r["archived"]) or bool(r["deleted"]) or project_hidden or status in ("accepted", "cancelled"):
            return False, "", []

        reasons: list[str] = []
        if status == "pending_approval" or has_queued_approval:
            reasons.append("pending_approval")

        spec_obj = _json_loads(r["spec_json"], {})
        if isinstance(spec_obj, dict) and isinstance(spec_obj.get("decisions"), list):
            for idx, item in enumerate(spec_obj["decisions"]):
                if not isinstance(item, dict):
                    continue
                if item.get("blocking") is False:
                    continue
                did = str(item.get("decisionId") or item.get("id") or f"dec-{idx + 1}").strip()
                if did and did not in confirmed_decision_ids:
                    reasons.append("pending_decision")
                    break

        raw_rev = _json_loads(r["review_result_json"], None) if "review_result_json" in r.keys() else None
        cur_fp = ""
        if isinstance(raw_rev, dict) or auto_review_unavailable_fp:
            from .review_committee import compute_diff_fingerprint

            cards_for_fp = [
                {
                    "cardId": t["card_id"],
                    "commitSha": t["commit_sha"],
                    "paths": _json_loads(t["paths_json"], []),
                }
                for t in run_tasks
            ]
            cur_fp = compute_diff_fingerprint({
                "projectId": r["project_id"],
                "baseCommit": r["base_commit"],
                "cards": cards_for_fp,
            })

        matched_fresh_review = False
        if isinstance(raw_rev, dict):
            saved_fp = str(raw_rev.get("diffFingerprint") or "").strip()
            if saved_fp and cur_fp and saved_fp == cur_fp:
                matched_fresh_review = True
                verdict = str(raw_rev.get("verdict") or "").strip().lower()
                blocks_release = raw_rev.get("blocksRelease") is True or (
                    verdict == "blocker" and raw_rev.get("blocksRelease") is not False
                )
                reviewers = raw_rev.get("reviewers") if isinstance(raw_rev.get("reviewers"), list) else []
                findings = raw_rev.get("findings") if isinstance(raw_rev.get("findings"), list) else []
                has_blocker_finding = any(
                    isinstance(f, dict) and str(f.get("severity") or "").strip().lower() == "blocker"
                    for f in findings
                )
                has_completed_blocker = any(
                    isinstance(rv, dict)
                    and str(rv.get("status") or "").strip().lower() == "completed"
                    and str(rv.get("verdict") or "").strip().lower() == "blocker"
                    for rv in reviewers
                )
                review_source = str(raw_rev.get("reviewSource") or "").strip().lower()
                all_reviewers_unavailable = bool(reviewers) and all(
                    isinstance(rv, dict)
                    and str(rv.get("status") or "").strip().lower()
                    in ("unavailable", "skipped", "timeout", "timed_out", "invalid_output", "error", "cooldown")
                    for rv in reviewers
                )
                is_unavailable = (
                    verdict == "unavailable"
                    or (
                        blocks_release
                        and not has_blocker_finding
                        and not has_completed_blocker
                        and (
                            all_reviewers_unavailable
                            or not reviewers
                            or raw_rev.get("incomplete") is True
                            or review_source == "unavailable"
                            or raw_rev.get("advisoryOnly") is True
                        )
                    )
                )
                if is_unavailable:
                    reasons.append("review_unavailable")
                elif blocks_release:
                    reasons.append("review_blocked")

        if (
            not matched_fresh_review
            and status == "ready_to_accept"
            and auto_review_unavailable_fp
            and cur_fp
            and auto_review_unavailable_fp == cur_fp
        ):
            reasons.append("review_unavailable")

        if status == "ready_to_accept":
            reasons.append("ready_to_accept")

        if status == "failed":
            reasons.append("run_failed")
        elif status in ("running", "ready_to_accept"):
            has_failed_card = any(t["status"] in ("failed_exhausted", "blocked_failed") for t in run_tasks)
            has_active_or_retrying = any(t["status"] in ("queued", "running", "verifying") for t in run_tasks)
            if has_failed_card and not has_active_or_retrying:
                reasons.append("card_failed")

        if not reasons:
            return False, "", []
        if "pending_approval" in reasons or "pending_decision" in reasons:
            group = "approval"
        elif "review_blocked" in reasons or "review_unavailable" in reasons:
            group = "review_blocked"
        elif "ready_to_accept" in reasons:
            group = "ready_to_accept"
        else:
            group = "failed"
        return True, group, reasons

    def _task_state_row_conn(self, conn: sqlite3.Connection, r: sqlite3.Row) -> dict[str, Any]:
        proj = conn.execute(
            "SELECT archived, deleted FROM projects WHERE project_id = ?",
            (r["project_id"],),
        ).fetchone()
        project_hidden = (proj is None) or bool(proj["archived"]) or bool(proj["deleted"])
        status = str(r["status"] or "")
        if bool(r["archived"]) or bool(r["deleted"]) or project_hidden or status in ("accepted", "cancelled"):
            return self._task_state_row(r)
        run_tasks = conn.execute(
            "SELECT run_id, card_id, status, commit_sha, paths_json FROM tasks WHERE run_id = ?",
            (r["run_id"],),
        ).fetchall()
        ref = str(r["task_ref"])
        has_queued_approval = conn.execute(
            "SELECT 1 FROM approvals WHERE outcome = 'queued' AND task_ref = ? LIMIT 1",
            (ref,),
        ).fetchone() is not None
        confirmed_ids: set[str] = set()
        for ev in conn.execute(
            "SELECT meta_json FROM events WHERE kind = 'decision_confirmed' AND task_ref = ?",
            (ref,),
        ).fetchall():
            meta = _json_loads(ev["meta_json"], {})
            if isinstance(meta, dict) and meta.get("decisionId"):
                confirmed_ids.add(str(meta["decisionId"]).strip())
        auto_rev_fp = ""
        for ev in conn.execute(
            "SELECT meta_json FROM events WHERE kind = 'review_blocked' AND task_ref = ? ORDER BY seq DESC LIMIT 1",
            (ref,),
        ).fetchall():
            meta = _json_loads(ev["meta_json"], {})
            if isinstance(meta, dict) and meta.get("autoReviewError") and meta.get("diffFingerprint"):
                auto_rev_fp = str(meta["diffFingerprint"]).strip()
        nh, nh_group, nh_reasons = self._classify_needs_human(
            r,
            project_hidden=project_hidden,
            run_tasks=run_tasks,
            has_queued_approval=has_queued_approval,
            confirmed_decision_ids=confirmed_ids,
            auto_review_unavailable_fp=auto_rev_fp,
        )
        return self._task_state_row(
            r,
            needs_human=nh,
            needs_human_group=nh_group,
            needs_human_reasons=nh_reasons,
        )

    def _task_state_row(
        self,
        r: sqlite3.Row,
        *,
        needs_human: bool = False,
        needs_human_group: str = "",
        needs_human_reasons: list[str] | None = None,
    ) -> dict[str, Any]:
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
            "status": r["status"],
            "archived": bool(r["archived"]),
            "deleted": bool(r["deleted"]),
            "request_id": r["request_id"] or "",
            "start_state": start_state_map.get(r["status"], "committed"),
            "terminal_state": term,
            "updated_at": r["updated_at"],
            "last_activity_at": r["updated_at"],
            "needs_human": bool(needs_human),
            "needs_human_group": str(needs_human_group or ""),
            "needs_human_reasons": list(needs_human_reasons or []),
            # v0.3.0 local workbench owns every task; an empty origin keeps the UI
            # from treating local tasks as historical read-only deployments.
            "origin_deployment": "",
            "has_snapshot": True,
        }

    def _task_states_map_conn(self, conn: sqlite3.Connection, *, include_archived: bool = True) -> dict[str, dict[str, Any]]:
        sql = "SELECT * FROM runs WHERE deleted = 0"
        if not include_archived:
            sql += " AND archived = 0"
        sql += " ORDER BY updated_at DESC"
        runs = conn.execute(sql).fetchall()
        if not runs:
            return {}

        visible_proj_ids = {
            str(p["project_id"])
            for p in conn.execute("SELECT project_id, archived, deleted FROM projects").fetchall()
            if not bool(p["archived"]) and not bool(p["deleted"])
        }
        tasks_by_run: dict[str, list[sqlite3.Row]] = {}
        for t in conn.execute(
            "SELECT t.run_id, t.card_id, t.status, t.commit_sha, t.paths_json "
            "FROM tasks t JOIN runs r ON r.run_id = t.run_id "
            "WHERE r.deleted = 0 AND r.archived = 0 AND r.status NOT IN ('accepted', 'cancelled')"
        ).fetchall():
            tasks_by_run.setdefault(str(t["run_id"]), []).append(t)

        queued_approval_refs: set[str] = {
            str(a["task_ref"])
            for a in conn.execute(
                "SELECT DISTINCT task_ref FROM approvals WHERE outcome = 'queued' AND task_ref IS NOT NULL"
            ).fetchall()
            if a["task_ref"]
        }
        confirmed_decisions_by_ref: dict[str, set[str]] = {}
        for ev in conn.execute(
            "SELECT task_ref, meta_json FROM events WHERE kind = 'decision_confirmed' AND task_ref IS NOT NULL"
        ).fetchall():
            meta = _json_loads(ev["meta_json"], {})
            if isinstance(meta, dict) and meta.get("decisionId"):
                confirmed_decisions_by_ref.setdefault(str(ev["task_ref"]), set()).add(str(meta["decisionId"]).strip())

        auto_review_err_fp_by_ref: dict[str, str] = {}
        for ev in conn.execute(
            "SELECT task_ref, meta_json FROM events WHERE kind = 'review_blocked' AND task_ref IS NOT NULL ORDER BY seq ASC"
        ).fetchall():
            meta = _json_loads(ev["meta_json"], {})
            if isinstance(meta, dict) and meta.get("autoReviewError") and meta.get("diffFingerprint"):
                auto_review_err_fp_by_ref[str(ev["task_ref"])] = str(meta["diffFingerprint"]).strip()

        out: dict[str, dict[str, Any]] = {}
        for r in runs:
            ref = str(r["task_ref"])
            nh, nh_group, nh_reasons = self._classify_needs_human(
                r,
                project_hidden=(str(r["project_id"]) not in visible_proj_ids),
                run_tasks=tasks_by_run.get(str(r["run_id"]), []),
                has_queued_approval=(ref in queued_approval_refs),
                confirmed_decision_ids=confirmed_decisions_by_ref.get(ref, set()),
                auto_review_unavailable_fp=auto_review_err_fp_by_ref.get(ref, ""),
            )
            out[ref] = self._task_state_row(
                r,
                needs_human=nh,
                needs_human_group=nh_group,
                needs_human_reasons=nh_reasons,
            )
        return out

    def task_states_map(self, *, include_archived: bool = True) -> dict[str, dict[str, Any]]:
        with self._read() as conn:
            return self._task_states_map_conn(conn, include_archived=include_archived)

    def get_projects_snapshot(self, *, include_archived: bool = False) -> dict[str, Any]:
        """Return projects, batch taskStates (with needs_human summary), and deleted drafts in one WAL read snapshot."""
        with self._read() as conn:
            sql = "SELECT * FROM projects WHERE deleted = 0"
            if not include_archived:
                sql += " AND archived = 0"
            sql += " ORDER BY updated_at DESC, created_at DESC"
            projects_list = [self._project_dict(r) for r in conn.execute(sql).fetchall()]
            task_states = self._task_states_map_conn(conn, include_archived=True)
            row_del = conn.execute(
                "SELECT value_json FROM settings WHERE key = ?",
                ("deleted_draft_discussions",),
            ).fetchone()
            raw_del = _json_loads(row_del["value_json"], []) if row_del else []
            deleted_drafts = [str(x) for x in raw_del if isinstance(x, str) and x.strip()] if isinstance(raw_del, list) else []
            row_snap = conn.execute(
                "SELECT MAX(ts) FROM ("
                "SELECT MAX(updated_at) AS ts FROM projects "
                "UNION ALL SELECT MAX(updated_at) AS ts FROM runs"
                ")"
            ).fetchone()
            snap_at = str(row_snap[0] or "") if row_snap else ""
            return {
                "projects": projects_list,
                "taskStates": task_states,
                "deletedDraftDiscussions": deleted_drafts,
                "snapshotAt": snap_at,
            }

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
