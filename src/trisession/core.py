"""三原会话协作试点：本地任务 / 上下文消息 / 回执 / 状态投影核心。

只依赖 Python 标准库（sqlite3 / json / hashlib / uuid / datetime）。
所有状态变更都是「追加一条事件 + 事务内更新投影」；投影可随时由事件重建。
"""
from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import hmac
import ctypes
import sqlite3
import tempfile
import threading
import unicodedata
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

ROLES = ("codex", "dsh", "kimi")
DEFAULT_ROLES = ROLES
DEFAULT_PLAN: tuple[dict[str, str], ...] = (
    {"participant": "codex", "harness": "codex", "session": "codex",
     "task_role": "派工与合并", "write_scope": "scope:merge"},
    {"participant": "dsh", "harness": "dsh", "session": "dsh",
     "task_role": "原会话并行执行、提问、交回", "write_scope": "scope:branch"},
    {"participant": "kimi", "harness": "kimi", "session": "kimi",
     "task_role": "原会话并行执行、回复问题、交回证据", "write_scope": "scope:branch"},
)
ROLE_TITLES = {
    "codex": "调研官 | 新能力",
    "dsh": "调研 | SampleApp",
    "kimi": "你是谁",
}
ROLE_HOSTS = {"codex": "codex-desktop", "dsh": "dsh-desktop", "kimi": "kimi-desktop"}

TERMINAL_TASK_STATES = ("accepted", "cancelled", "pool_closed")
TASK_STATUS = ("open", "dispatched", "collecting", "blocked", "cancel_requested", "paused", *TERMINAL_TASK_STATES)
BRANCH_STATUS = ("pending", "delivering", "queued", "running", "handed_back", "rework", "reviewed", "blocked", "cancelled")
ATTEMPT_STATE = ("delivering", "queued", "delivered", "unknown", "failed", "timed_out", "stopped", "handed_back", "cancelled")
ATTEMPT_TERMINAL = ("failed", "stopped", "handed_back", "cancelled")
WRITE_STATE = ("unknown", "writing", "stopped", "not_delivered", "closed")
HAND_BACK_STATE = ("final", "draft", "failed")
REVIEW_STATE = ("pending", "accepted", "rejected", "superseded")
ACCEPTANCE_STATE = ("pending", "accepted")
DELIVERY_STATE = ("delivered", "queued", "unknown", "blocked", "failed", "not_delivered")
MESSAGE_KINDS = ("question", "answer", "evidence", "summary", "note")
MESSAGE_STATE = ("queued", "delivering", "delivered", "unknown", "blocked", "failed", "archived", "needs_verification")
WAKE_STATES = ("not_required", "pending", "started", "unknown", "blocked")
RECEIPT_STATE = ("accepted", "rejected", "needs_verification", "superseded")
SOURCES = ("real", "synthetic")

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_REJECTED = 3
EXIT_BLOCKED = 4

MAX_ATTEMPTS_PER_BRANCH = 12
CANDIDATE_KEYS = ("commit", "exe_sha256", "asar_sha256")


class DomainError(Exception):
    """可预期的领域拒绝：调用方应据此返回非零退出码并保留原因。"""

    def __init__(self, code: str, message: str, *, exit_code: int = EXIT_REJECTED, gaps: Iterable[str] = ()):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.gaps = list(gaps)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "error": self.message, "gaps": self.gaps}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def parse_time(value: str) -> datetime | None:
    """严格解析时间：不可解析或明显未来时间都返回 None（门控必须 fail-closed）。"""
    text = str(value or "").strip().replace("Z", "+00:00")
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed > datetime.now(timezone.utc) + timedelta(minutes=5):
        return None
    return parsed


def parse_timestamp(value: str) -> datetime | None:
    """Parse an absolute UTC timestamp for validity checks; future values are legal."""
    text = str(value or "").strip().replace("Z", "+00:00")
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def digest_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def project_staging_path(deployment: dict, project_id: str) -> Path:
    from .project_store import _PROJECT_ID_RE

    if (not isinstance(project_id, str) or not _PROJECT_ID_RE.fullmatch(project_id)
            or project_id == "proj-default"):
        raise DomainError("project_repo_invalid", "项目标识无效")
    # Hex preserves case distinctions on NTFS. Hash longer IDs to bound Git paths.
    encoded = project_id.encode("ascii")
    directory = ("p-" + encoded.hex() if len(encoded) < 32
                 else "h-" + hashlib.sha256(encoded).hexdigest())
    return (Path(deployment["attempt_worktree"]["staging_repo"]).parent / "projects"
            / directory / "staging.git")


def digest_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"), None)


def canonical_identity(host: Any, session_id: Any) -> tuple[str, str]:
    """宿主/会话身份规范化：NFKC、去零宽、去首尾空白；宿主大小写不敏感。"""
    host_text = unicodedata.normalize("NFKC", str(host or "")).translate(_ZERO_WIDTH)
    session_text = unicodedata.normalize("NFKC", str(session_id or "")).translate(_ZERO_WIDTH)
    return host_text.strip().casefold(), session_text.strip()


def safe_file_digest(path: Path) -> tuple[str, str]:
    """只对普通文件实算摘要；目录/不可读返回 (空, 原因)，不抛异常。"""
    try:
        if not path.is_file():
            return "", "不是可读普通文件"
        return digest_file(path), ""
    except OSError as exc:
        return "", f"不可读（{exc.__class__.__name__}）"


def valid_sha256(text: Any) -> bool:
    value = str(text or "").strip()
    return len(value) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in value)


def validate_candidate(candidate: dict[str, Any]) -> None:
    """冻结候选必须同时登记 commit / EXE / ASAR，缺一项即拒绝，避免只冻结 commit 绕过核对。"""
    missing = [key for key in CANDIDATE_KEYS if not str(candidate.get(key) or "").strip()]
    if missing:
        raise DomainError("incomplete_candidate",
                          f"冻结候选缺少字段：{','.join(missing)}（需 commit/exe_sha256/asar_sha256）",
                          exit_code=EXIT_USAGE)
    for key in ("exe_sha256", "asar_sha256"):
        if not valid_sha256(candidate.get(key)):
            raise DomainError("bad_candidate", f"{key} 不是合法 SHA-256", exit_code=EXIT_USAGE)


def candidate_mismatches(expected: dict[str, str], observed: dict[str, str]) -> list[str]:
    """返回期望值与实际值不一致的字段说明；空列表表示一致。"""
    problems: list[str] = []
    for key in CANDIDATE_KEYS:
        want = str(expected.get(key) or "").strip().lower()
        got = str(observed.get(key) or "").strip().lower()
        if not want:
            continue
        if not got:
            problems.append(f"{key} 缺失")
        elif got != want:
            problems.append(f"{key} 期望 {want[:12]}… 实际 {got[:12]}…")
    return problems


# ---------------------------------------------------------------------------
# 存储：事件日志 + 投影
# ---------------------------------------------------------------------------

TABLES: dict[str, tuple[str, ...]] = {
    "tasks": ("task_id", "title", "created_at", "status", "scope", "candidate_json",
              "acceptance_state", "accepted_at", "blocker", "source", "cancel_state",
              "cancel_reason", "plan_json", "updated_at"),
    "branches": ("task_id", "role", "branch_id", "title", "status", "handback_state",
                 "review_state", "current_attempt", "blocker", "harness", "session_key",
                 "task_role", "write_scope", "pause_state", "pause_reason",
                 "pause_attempt", "pause_at", "wake_state", "wake_detail",
                 "wake_attempts", "updated_at"),
    "attempts": ("task_id", "role", "attempt_no", "dispatch_id", "state", "detail",
                 "target_host", "target_session_id", "target_workspace", "binding_generation",
                 "target_workspace_real", "target_workspace_dev", "target_workspace_ino",
                 "stop_state", "children_stop_state",
                 "host_stop_evidence", "children_evidence", "stop_evidence_json",
                 "last_confirmed_at", "timeout_after_seconds", "worktree_json",
                 "write_state", "delivery_id", "native_delivery_json",
                 "receipt_id", "run_no", "created_at", "updated_at"),
    "messages": ("msg_id", "task_id", "from_role", "to_role", "kind", "body", "refs",
                 "target_host", "target_session_id", "attempt_no", "delivery_id", "receipt_id",
                 "state", "queued_reason", "detail", "source", "created_at", "updated_at",
                 "from_scope", "to_scope"),
    "message_receipts": ("receipt_id", "message_id", "task_id", "role", "attempt_no", "host",
                         "session_id", "delivery_id", "observed_at", "evidence_json", "source"),
    "receipts": ("receipt_id", "task_id", "role", "attempt_no", "kind", "payload_sha256",
                 "state", "detail", "refs", "assertions_json", "evidence_json", "artifacts_json",
                 "content_sha256", "run_no", "handback_id", "source", "created_at"),
    "bindings": ("role", "harness", "host", "session_id", "title", "account", "workspace",
                 "host_version", "transport", "evidence_json", "evidence_path",
                 "capabilities_json", "manifest_hash", "verified", "verified_at",
                 "valid_until", "revoked_at", "affected_json", "blocked_reason", "updated_at", "generation"),
}


def mask_session(session_id: str) -> str:
    """看板只展示脱敏会话 ID（保留可人工比对的头尾）。"""
    text = str(session_id or "")
    if len(text) <= 8:
        return "…" if text else ""
    return f"{text[:4]}…{text[-4:]}"


_STATE_LOCK_REGISTRY: dict[str, threading.RLock] = {}
_STATE_LOCK_GUARD = threading.Lock()


def _state_lock(key: str) -> threading.RLock:
    with _STATE_LOCK_GUARD:
        return _STATE_LOCK_REGISTRY.setdefault(key, threading.RLock())


def _serialized(method: Any) -> Any:
    """同一状态库的公开变更入口在同一进程内按进入顺序串行化，退出/回滚时清理单次授权作用域。"""
    @functools.wraps(method)
    def wrapper(self: "Service", *args: Any, **kwargs: Any) -> Any:
        with self.op_lock:
            depth = int(getattr(self, "_serialized_depth", 0))
            self._serialized_depth = depth + 1
            try:
                return method(self, *args, **kwargs)
            finally:
                self._serialized_depth = depth
                if depth == 0:
                    self._active_grant_scope_nonce = ""
                    self._active_call_action = ""
                    self._active_operation_grant = None
                    self._pending_proof_consumer = None
                    self._pending_op_state_guard = None
    return wrapper


class Store:
    """SQLite 存储。写操作用 BEGIN IMMEDIATE；跨进程串行化由 hub.lock 负责。

    只支持 CLI 作为唯一写入口：直接调用 Service/Store 的脚本必须自行持有
    `Service.store.lock()`，否则并发读-改-写会重复投递。
    """

    def __init__(self, root: Path, source: str = "synthetic", create: bool = True,
                 read_only: bool = False):
        if source not in SOURCES:
            raise DomainError("bad_source", f"来源只能是 {SOURCES}", exit_code=EXIT_USAGE)
        self.source = source
        self.root = Path(root) / source
        self.read_only = read_only
        self._lifecycle_guard = None
        self._lifecycle_connection = None
        self._lifecycle_close_failed = None
        self._lifecycle_opening = threading.local()
        self._lock_owner = threading.local()
        if create and not read_only:
            self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "hub.sqlite3"
        if create and not read_only:
            with self.lock():
                self._init_db()

    @contextmanager
    def lock(self):
        """跨进程写锁：CLI 的读-改-写必须在同一把锁内完成，否则并发派发会重复投递。

        Windows 用 msvcrt 字节锁，其余平台用 flock；等待上限 30 秒。
        """
        if self._lifecycle_guard is not None and not self._lifecycle_guard():
            raise DomainError("shared_lifecycle_unlocked", "共享账本生命周期已结束", exit_code=EXIT_BLOCKED)
        if getattr(self._lock_owner, "active", False):
            yield
            return
        lock_path = self.root.parent / "hub.global.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        acquired = False
        deadline = time.monotonic() + 30.0
        try:
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise DomainError("lock_timeout", "等待其它进程释放状态锁超时", exit_code=EXIT_BLOCKED)
                    time.sleep(0.05)
            if self._lifecycle_guard is not None and not self._lifecycle_guard():
                raise DomainError("shared_lifecycle_unlocked", "等待状态锁期间生命周期已结束", exit_code=EXIT_BLOCKED)
            self._lock_owner.active = True
            yield
        finally:
            self._lock_owner.active = False
            if acquired:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)

    def _open(self) -> sqlite3.Connection:
        if self._lifecycle_connection is not None and not getattr(self._lifecycle_opening, "active", False):
            raise DomainError("shared_lifecycle_unlocked", "共享账本连接必须经生命周期登记", exit_code=EXIT_BLOCKED)
        if self._lifecycle_guard is not None and not self._lifecycle_guard():
            raise DomainError("shared_lifecycle_unlocked", "共享账本生命周期已结束", exit_code=EXIT_BLOCKED)
        uri = (f"{self.db_path.resolve().as_uri()}?mode=ro" if self.read_only
               else self.db_path.resolve().as_uri())
        conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            # 用 DELETE 日志而非 WAL，避免只读看板创建辅助文件。
            if not self.read_only:
                conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA busy_timeout=5000")
            if not self.read_only:
                conn.execute("PRAGMA synchronous=FULL")
            return conn
        except BaseException:
            try:
                conn.close()
            except BaseException:
                if self._lifecycle_close_failed is not None:
                    self._lifecycle_close_failed()
            raise

    @contextmanager
    def connect(self):
        """每次操作独立连接，用完即关（Windows 上避免文件句柄滞留）。"""
        scope = self._lifecycle_connection() if self._lifecycle_connection is not None else nullcontext()
        with scope:
            self._lifecycle_opening.active = True
            try:
                conn = self._open()
            finally:
                self._lifecycle_opening.active = False
            try:
                yield conn
            finally:
                try:
                    conn.close()
                except BaseException:
                    if self._lifecycle_close_failed is not None:
                        self._lifecycle_close_failed()
                    raise

    def _init_db(self) -> None:
        with self.connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL,"
                " type TEXT NOT NULL, task_id TEXT, role TEXT, actor TEXT, payload TEXT NOT NULL)"
            )
            for table, columns in TABLES.items():
                conn.execute(f"CREATE TABLE IF NOT EXISTS {table}({self._columns_sql(table, columns, primary=True)})")
                existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                for column in columns:
                    if column not in existing:
                        # 旧库升级：事件日志是权威事实源，补列后可用 rebuild 重放。
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, seq)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS opencode_wakes("
                "delivery_id TEXT PRIMARY KEY, host TEXT NOT NULL, session_id TEXT NOT NULL,"
                "state TEXT NOT NULL, record_json TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_opencode_pending ON opencode_wakes(host, session_id)"
                " WHERE state = 'unknown'"
            )
            from .verifier_runner import ensure_table as ensure_native_verify_table

            ensure_native_verify_table(conn)

    @staticmethod
    def _columns_sql(table: str, columns: tuple[str, ...], *, primary: bool) -> str:
        pk = {
            "tasks": "task_id",
            "branches": "task_id, role",
            "attempts": "task_id, role, attempt_no",
            "messages": "msg_id",
            "message_receipts": "receipt_id",
            "receipts": "receipt_id",
            "bindings": "role",
        }[table]
        return ", ".join(f"{c} TEXT" for c in columns) + (f", PRIMARY KEY({pk})" if primary else "")

    def apply_rows(self, conn: sqlite3.Connection, rows: dict[str, Any]) -> None:
        for table, row in rows.items():
            if table not in TABLES:
                raise DomainError("bad_table", f"未知投影表：{table}", exit_code=EXIT_ERROR)
            columns = TABLES[table]
            placeholders = ", ".join("?" for _ in columns)
            # 同一表可传一行（dict）或多行（list），多行用于任务创建等原子写入。
            items = row if isinstance(row, list) else [row]
            for item in items:
                values = [None if item.get(c) is None else str(item.get(c)) for c in columns]
                conn.execute(f"INSERT OR REPLACE INTO {table}({', '.join(columns)}) VALUES({placeholders})",
                             values)

    def record(self, etype: str, *, rows: dict[str, Any], task_id: str | None = None,
               role: str | None = None, actor: str | None = None,
               before_commit: Any = None, after_apply: Any = None, after_event: Any = None,
               before_final_commit: Any = None) -> int:
        payload = canonical(rows)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if before_commit is not None:
                    before_commit(conn)
                cur = conn.execute(
                    "INSERT INTO events(ts, type, task_id, role, actor, payload) VALUES(?,?,?,?,?,?)",
                    (utcnow(), etype, task_id, role, actor, payload),
                )
                event_seq = int(cur.lastrowid)
                self.apply_rows(conn, rows)
                if after_apply is not None:
                    after_apply(conn)
                if after_event is not None:
                    after_event(conn, event_seq)
                if before_final_commit is not None:
                    # A reader must not delay COMMIT beyond the deadline just checked.
                    conn.execute("PRAGMA busy_timeout = 0")
                    before_final_commit(conn)
                conn.execute("COMMIT")
                return event_seq
            except Exception:
                conn.execute("ROLLBACK")
                raise

    # ---- 读取 ----
    def row(self, table: str, **where: Any) -> dict[str, Any] | None:
        columns = TABLES[table]
        clause = " AND ".join(f"{k}=?" for k in where)
        with self.connect() as conn:
            got = conn.execute(f"SELECT * FROM {table} WHERE {clause}", list(where.values())).fetchone()
        return dict(got) if got else None

    def rows(self, table: str, **where: Any) -> list[dict[str, Any]]:
        clause = " AND ".join(f"{k}=?" for k in where)
        sql = f"SELECT * FROM {table}" + (f" WHERE {clause}" if clause else "")
        with self.connect() as conn:
            got = conn.execute(sql, list(where.values())).fetchall()
        return [dict(item) for item in got]

    def events(self, *, task_id: str | None = None, since: int = 0) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events WHERE seq>?"
        params: list[Any] = [int(since)]
        if task_id:
            sql += " AND task_id=?"
            params.append(task_id)
        with self.connect() as conn:
            got = conn.execute(sql + " ORDER BY seq", params).fetchall()
        return [dict(item) for item in got]

    def last_seq(self) -> int:
        with self.connect() as conn:
            got = conn.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()
        return int(got[0] if got else 0)

    def rebuild(self) -> int:
        """按事件日志重建全部投影；返回重放的事件数。"""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for table in TABLES:
                    conn.execute(f"DELETE FROM {table}")
                rows = conn.execute("SELECT payload FROM events ORDER BY seq").fetchall()
                for item in rows:
                    self.apply_rows(conn, json.loads(item[0]))
                conn.execute("COMMIT")
                return len(rows)
            except Exception:
                conn.execute("ROLLBACK")
                raise


def _state_locked(method: Any) -> Any:
    @functools.wraps(method)
    def wrapper(self: "Service", *args: Any, **kwargs: Any) -> Any:
        with self.store.lock():
            return method(self, *args, **kwargs)
    return wrapper


# ---------------------------------------------------------------------------
# 服务：状态机
# ---------------------------------------------------------------------------

class Service:
    def __init__(self, root: Path, adapters: Any | None = None, create: bool = True,
                 source: str = "synthetic", read_only: bool = False,
                 control_role: str = "", deployment_config: Path | str | None = None,
                 service_token: Any = None, coordinator_service: bool = False,
                 trusted_config_owners: Iterable[str] | None = None):
        self.root = Path(root)
        self.source = source
        self.read_only = read_only
        self._coordinator_service = bool(coordinator_service)
        self._service_token = service_token
        self._trusted_config_owners: tuple[str, ...] | None = (
            tuple(str(s).strip() for s in trusted_config_owners if str(s).strip())
            if trusted_config_owners is not None else None
        )
        self._deployment_config_path: Path | None = None
        shared_lifecycle = None
        if deployment_config:
            self._deployment_config_path = Path(deployment_config)
        elif self.source != "real" and os.environ.get("TRISESSION_DEPLOYMENT_CONFIG", "").strip():
            self._deployment_config_path = Path(os.environ["TRISESSION_DEPLOYMENT_CONFIG"].strip())
        elif adapters is not None and hasattr(adapters, "config_dir") and getattr(adapters, "config_dir"):
            cand = Path(getattr(adapters, "config_dir")) / "deployment.json"
            if cand.is_file():
                self._deployment_config_path = cand
        elif adapters is None:
            cand = self.root / "config" / "deployment.json"
            if cand.is_file():
                self._deployment_config_path = cand
        # 真实模式写操作前无条件 fail-closed 核验受保护部署源、state_root 硬绑定与唯一服务 SID（未通过前绝不建目录、绝不建 SQLite、绝不写 control_state）
        if self.source == "real" and not self.read_only:
            from .admin_auth import verify_deployment_source, verify_service_identity

            dep_pre, dep_err = self._load_deployment()
            if dep_pre is None:
                raise DomainError(
                    "deployment_config_missing",
                    f"真实模式打开可写账本必须具备可验证受控部署配置（{dep_err}）",
                    exit_code=EXIT_BLOCKED,
                )
            ok_svc, svc_code, svc_msg = verify_service_identity(dep_pre, service_token)
            if not ok_svc:
                raise DomainError(svc_code, svc_msg, exit_code=EXIT_BLOCKED)
            ok_src, src_code, src_msg = verify_deployment_source(
                self._deployment_config_path,
                self.root,
                dep_pre,
                enforce_owner_check=(
                    self._trusted_config_owners is not None
                    or bool(dep_pre.get("protected_config_owner_sids"))
                    or service_token is None
                ),
                trusted_config_owners=self._trusted_config_owners,
            )
            if not ok_src:
                raise DomainError(src_code, src_msg, exit_code=EXIT_BLOCKED)
            if str(dep_pre.get("deployment_id") or "").startswith(("DEP-SIX-TEST-", "DEP-SIX-PROD-")):
                from .lifecycle import (capture_coordinator_lifecycle, coordinator_lifecycle_is_live,
                                        coordinator_lifecycle_connection, poison_coordinator_lifecycle)
                shared_lifecycle = capture_coordinator_lifecycle(dep_pre, require_phase=True)
                if shared_lifecycle is None:
                    raise DomainError("shared_lifecycle_unlocked", "共享账本要求持有当前进程的生命周期锁",
                                      exit_code=EXIT_BLOCKED)
        self.store = Store(self.root, source=source, create=create, read_only=read_only)
        if shared_lifecycle is not None:
            self.store._lifecycle_guard = lambda: coordinator_lifecycle_is_live(dep_pre, shared_lifecycle)
            self.store._lifecycle_connection = lambda: coordinator_lifecycle_connection(dep_pre, shared_lifecycle)
            self.store._lifecycle_close_failed = lambda: poison_coordinator_lifecycle(shared_lifecycle)
        if adapters is None:
            from .adapters import build_registry

            adapters = build_registry(self.store.root)
        self.adapters = adapters
        if self._deployment_config_path is None and hasattr(self.adapters, "config_dir") and getattr(self.adapters, "config_dir"):
            cand = Path(getattr(self.adapters, "config_dir")) / "deployment.json"
            if cand.is_file():
                self._deployment_config_path = cand
        self._active_operation_grant: dict[str, Any] | None = None
        self._active_grant_scope_nonce: str = ""
        self._active_call_action: str = ""
        self._pending_proof_consumer: Any = None
        self._pending_op_state_guard: Any = None
        self._serialized_depth: int = 0
        self.op_lock = _state_lock(str(self.root.resolve()))
        self._approval_sid = ""
        self._approval_desktop_mode = "separate_session"
        self._medium_dsh_sid = ""
        self._medium_dsh_session = None
        self._production_mode = False
        self._production_task_preauth = False
        self._desktop_anchor: int | None = None
        self._approval_queue = None
        self._kimiwork_runtime = None
        self._manual_runtimes = {}
        self._shared_ledger_test = False
        self._shared_setup_active = False
        self._shared_pilot_step_context = None
        self._shared_targets_sha256 = ""
        self._dsh_session_sha256 = ""
        self._shared_identity = None
        self._opencode_pilot = None
        self._opencode_health = None
        if self.source == "real" and not self.read_only:
            self._opencode_pilot = dep_pre.get("opencode_pilot")
            self._production_mode = dep_pre.get("production_mode") is True
            self._production_task_preauth = dep_pre.get("production_task_preauth") is True
            self._shared_ledger_test = dep_pre.get("shared_ledger_test") is True
            if self._shared_ledger_test:
                if not hasattr(self.adapters, "require_dsh_tls"):
                    raise DomainError("shared_dsh_tls_unavailable", "共享试点要求 DSH 受认证桥接", exit_code=EXIT_BLOCKED)
                self.adapters.require_dsh_tls = True
                self._shared_targets_sha256 = dep_pre["shared_targets_sha256"]
                self._dsh_session_sha256 = dep_pre.get("dsh_session_sha256", "")
                self._shared_identity = tuple(dep_pre.get(k) for k in (
                    "deployment_id", "ledger_instance_id", "service_sid", "acceptor_client_sid"))
            self._approval_sid = str(dep_pre.get("approval_client_sid") or "")
            self._approval_desktop_mode = dep_pre["approval_desktop_mode"]
            self._medium_dsh_sid = str(dep_pre.get("dsh_medium_client_sid") or "")
            self._medium_dsh_session = dep_pre.get("dsh_windows_session_id")
            if self._approval_sid:
                from .approval import ApprovalQueue

                self._approval_queue = ApprovalQueue()
        self.control_role, self._bound_control_gen = self._init_control_state(control_role)
        self._bound_control_role = self.control_role

    ALLOWED_CONTROLLERS = ("codex", "antigravity")

    @staticmethod
    def codex_session_digest(host: str, session_id: str) -> str:
        """计算 Codex 原会话稳定摘要（供终验单次授权绑定原会话身份）。"""
        h, s = canonical_identity(host, session_id)
        return hashlib.sha256(f"{h}|{s}".encode("utf-8")).hexdigest()[:16]

    @contextmanager
    def _with_proof_consumer(self, consumer: Any, *, state_guard: Any = None):
        prev_c = self._pending_proof_consumer
        prev_g = self._pending_op_state_guard
        self._pending_proof_consumer = consumer
        if state_guard is not None:
            self._pending_op_state_guard = state_guard
        try:
            yield
        finally:
            self._pending_proof_consumer = prev_c
            self._pending_op_state_guard = prev_g

    def _check_pending_op_guard_now(self) -> None:
        """在进入任何适配器副作用前复核当前进行中协调器操作的代次与绑定活性。"""
        guard = getattr(self, "_pending_op_state_guard", None)
        if guard is None:
            return
        with self.store.connect() as conn:
            guard(conn)

    def set_operation_grant(self, grant: dict[str, Any] | None) -> None:
        """设置本次主控写操作的可信授权凭证（不持久化，仅用于当次受控调用）。"""
        self._active_operation_grant = dict(grant) if isinstance(grant, dict) else None

    def _load_deployment(self) -> tuple[dict[str, Any] | None, str]:
        from .admin_auth import load_deployment_config
        return load_deployment_config(self._deployment_config_path)

    def _ensure_control_tables(self, conn: sqlite3.Connection) -> None:
        if getattr(self, '_shared_ledger_test', False):
            from .shared_final_approvals import ensure_table
            from .shared_pilot_steps import ensure_tables
            ensure_table(conn)
            ensure_tables(conn)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS control_state ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "control_role TEXT NOT NULL, "
            "generation INTEGER NOT NULL DEFAULT 1, "
            "updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS ledger_meta ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "ledger_instance_id TEXT NOT NULL, "
            "deployment_id TEXT NOT NULL DEFAULT '', "
            "initialized_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS consumed_grants ("
            "nonce TEXT PRIMARY KEY, "
            "action TEXT NOT NULL, "
            "role TEXT NOT NULL, "
            "consumed_at TEXT NOT NULL)"
        )
        grant_cols = {r[1] for r in conn.execute("PRAGMA table_info(consumed_grants)").fetchall()}
        if "proof_json" not in grant_cols:
            conn.execute("ALTER TABLE consumed_grants ADD COLUMN proof_json TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS revoked_acceptor_materials ("
            "token_sha256 TEXT PRIMARY KEY, "
            "revoked_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS plan_confirmations ("
            "task_id TEXT PRIMARY KEY, "
            "confirmed INTEGER NOT NULL DEFAULT 0, "
            "confirmed_by TEXT NOT NULL DEFAULT '', "
            "confirmed_at TEXT NOT NULL DEFAULT '', "
            "plan_version INTEGER NOT NULL DEFAULT 1, "
            "plan_digest TEXT NOT NULL DEFAULT '')"
        )
        cols = {r[1] for r in conn.execute("PRAGMA table_info(plan_confirmations)").fetchall()}
        if "plan_version" not in cols:
            conn.execute("ALTER TABLE plan_confirmations ADD COLUMN plan_version INTEGER NOT NULL DEFAULT 1")
        if "plan_digest" not in cols:
            conn.execute("ALTER TABLE plan_confirmations ADD COLUMN plan_digest TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS acceptor_trust_root ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), "
            "subject TEXT NOT NULL DEFAULT 'codex', "
            "token_sha256 TEXT NOT NULL, "
            "valid_until TEXT NOT NULL DEFAULT '', "
            "revoked_at TEXT NOT NULL DEFAULT '', "
            "generation INTEGER NOT NULL DEFAULT 1, "
            "updated_at TEXT NOT NULL, "
            "issuer_id TEXT NOT NULL DEFAULT '', "
            "deployment_id TEXT NOT NULL DEFAULT '', "
            "ledger_instance_id TEXT NOT NULL DEFAULT '', "
            "request_id TEXT NOT NULL DEFAULT '', "
            "enrolled_by_sid_digest TEXT NOT NULL DEFAULT '')"
        )
        ar_cols = {r[1] for r in conn.execute("PRAGMA table_info(acceptor_trust_root)").fetchall()}
        for col_name in ("issuer_id", "deployment_id", "ledger_instance_id", "request_id",
                         "enrolled_by_sid_digest", "public_session_sha256"):
            if col_name not in ar_cols:
                conn.execute(f"ALTER TABLE acceptor_trust_root ADD COLUMN {col_name} TEXT NOT NULL DEFAULT ''")
        if getattr(self, "_production_task_preauth", False):
            from .shared_task_start import ensure_tables
            ensure_tables(conn)

    def ledger_instance_id(self, *, create_if_missing: bool = False) -> str:
        """只读返回当前账本已持久化的唯一实例标识；认证通过前绝不自动写入 ledger_meta。"""
        if not self.store.db_path.exists():
            return ""
        with self.store.connect() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='ledger_meta'"
            ).fetchone()
            if tbl:
                row = conn.execute("SELECT ledger_instance_id FROM ledger_meta WHERE id = 1").fetchone()
                if row and str(row[0] or "").strip():
                    return str(row[0]).strip()
            if not create_if_missing or self.read_only:
                return ""
            self._ensure_control_tables(conn)
            dep, _ = self._load_deployment()
            lid = str((dep or {}).get("ledger_instance_id") or "").strip() or f"LED-{uuid.uuid4().hex[:16]}"
            conn.execute(
                "INSERT OR IGNORE INTO ledger_meta(id, ledger_instance_id, deployment_id, initialized_at) "
                "VALUES (1, ?, ?, ?)",
                (lid, str((dep or {}).get("deployment_id") or ""), utcnow()),
            )
            return lid

    def _legacy_control_role(self) -> str:
        """若存在旧版 control_role.json，严格迁移其主控角色；损坏或非法时拒绝启动。"""
        for candidate in (self.store.root / "control_role.json", self.root / "control_role.json"):
            if candidate.is_file():
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise DomainError("control_migration_failed",
                                      f"旧版主控配置文件损坏，拒绝静默初始化：{exc}",
                                      exit_code=EXIT_BLOCKED)
                if not isinstance(data, dict):
                    raise DomainError("control_migration_failed",
                                      "旧版主控配置顶层必须为对象，拒绝静默初始化",
                                      exit_code=EXIT_BLOCKED)
                legacy = str(data.get("control_role") or "").strip().lower()
                if legacy not in self.ALLOWED_CONTROLLERS:
                    raise DomainError("control_migration_failed",
                                      f"旧版主控配置角色非法：{legacy}，拒绝静默初始化",
                                      exit_code=EXIT_BLOCKED)
                return legacy
        return ""

    def _read_live_control_state(self) -> tuple[str, int]:
        if not self.store.db_path.exists():
            legacy = self._legacy_control_role()
            return (legacy or "codex"), 1
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='control_state'"
            ).fetchone()
            if not row:
                legacy = self._legacy_control_role()
                return (legacy or "codex"), 1
            got = conn.execute("SELECT control_role, generation FROM control_state WHERE id = 1").fetchone()
            if not got:
                legacy = self._legacy_control_role()
                return (legacy or "codex"), 1
            return str(got[0]).strip().lower(), int(got[1])

    def _controller_binding_problem(self, role: str, conn: sqlite3.Connection | None = None) -> tuple[str, str]:
        """按统一合格绑定规则校验主控角色（存在、未撤销、未过期；真实来源下非 self 须已核验）。"""
        row: dict[str, Any] | None = None
        if conn is not None:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='bindings'"
            ).fetchone()
            if tbl:
                got = conn.execute("SELECT * FROM bindings WHERE role = ?", (role,)).fetchone()
                row = dict(got) if got else None
        elif self.store.db_path.exists():
            row = self.binding(role)
        if not row or str(row.get("revoked_at") or "").strip():
            return "target_binding_required", f"主控 {role} 尚未登记有效会话绑定（或已撤销）"
        exp = parse_timestamp(str(row.get("valid_until") or ""))
        if exp is not None and datetime.now(timezone.utc) > exp:
            return "target_binding_expired", f"主控 {role} 会话绑定已过期"
        if self.source == "real":
            if role == "codex" and row.get("transport") != "self":
                return "target_binding_unverified", "真实来源下 Codex 主控要求 transport=self 绑定"
            if row.get("transport") != "self" and str(row.get("verified") or "") != "1":
                return "target_binding_unverified", f"真实来源下主控 {role} 绑定未核验"
        return "", ""

    def _init_control_state(self, explicit: str = "") -> tuple[str, int]:
        req = str(explicit or "").strip().lower()
        if req == "auto":
            raise DomainError("bad_role", "运行态主控端不能设为字面值 auto；请显式指定角色名", exit_code=EXIT_USAGE)
        if req and req not in self.ALLOWED_CONTROLLERS:
            raise DomainError("bad_role", f"主控端仅允许：{', '.join(self.ALLOWED_CONTROLLERS)}", exit_code=EXIT_USAGE)
        if self.read_only or not self.store.db_path.exists():
            live_role, live_gen = self._read_live_control_state()
            if req and req != live_role:
                raise DomainError("controller_mismatch",
                                  f"显式主控端 {req} 与账本持久主控端 {live_role}（代次 {live_gen}）不一致",
                                  exit_code=EXIT_BLOCKED)
            return live_role, live_gen
        with self.store.connect() as conn:
            self._ensure_control_tables(conn)
            got = conn.execute("SELECT control_role, generation FROM control_state WHERE id = 1").fetchone()
            if got:
                live_role, live_gen = str(got[0]).strip().lower(), int(got[1])
                if req and req != live_role:
                    raise DomainError("controller_mismatch",
                                      f"显式主控端 {req} 不能覆盖账本持久主控端 {live_role}（代次 {live_gen}）",
                                      exit_code=EXIT_BLOCKED)
                return live_role, live_gen
            legacy = self._legacy_control_role()
            if legacy and req and req != legacy:
                raise DomainError("controller_mismatch",
                                  f"显式主控端 {req} 与迁移中的旧主控端 {legacy} 不一致",
                                  exit_code=EXIT_BLOCKED)
            initial = legacy or req or "codex"
            # 显式指定或旧配置迁移为非默认主控（或在真实模式下显式指定任意主控）时，
            # 初始化前必须满足与普通换权一致的合格绑定规则；未就绪时拒绝写入 control_state。
            if req or legacy:
                code, msg = self._controller_binding_problem(initial, conn)
                if code:
                    if legacy:
                        raise DomainError("control_migration_failed",
                                          f"旧版主控配置指向未就绪绑定，拒绝迁移：{msg}",
                                          exit_code=EXIT_BLOCKED)
                    raise DomainError(code, f"初始化主控 {initial} 失败：{msg}", exit_code=EXIT_BLOCKED)
            conn.execute(
                "INSERT INTO control_state(id, control_role, generation, updated_at) VALUES (1, ?, 1, ?)",
                (initial, utcnow()),
            )
            return initial, 1

    @staticmethod
    def _workspaces_overlap(ws_a: str, ws_b: str) -> bool:
        if not ws_a or not ws_b:
            return True
        try:
            pa = Path(os.path.realpath(ws_a).casefold())
            pb = Path(os.path.realpath(ws_b).casefold())
            return pa == pb or pa in pb.parents or pb in pa.parents
        except OSError:
            return True

    @staticmethod
    def _physical_ids_overlap(
        id_a: dict[str, Any],
        id_b: dict[str, Any],
        raw_a: str = "",
        raw_b: str = "",
    ) -> bool:
        """比较两个目录的冻结物理身份与当前真实路径，发现任何重叠、同设备节点或无法核实时 fail-closed。"""
        if not id_a.get("ok") or not id_b.get("ok"):
            return True
        dev_a, ino_a = int(id_a.get("device") or 0), int(id_a.get("inode") or 0)
        dev_b, ino_b = int(id_b.get("device") or 0), int(id_b.get("inode") or 0)
        if dev_a and ino_a and dev_a == dev_b and ino_a == ino_b:
            return True
        real_a = str(id_a.get("realPath") or raw_a).strip()
        real_b = str(id_b.get("realPath") or raw_b).strip()
        if Service._workspaces_overlap(real_a, real_b):
            return True
        if raw_a and raw_b and Service._workspaces_overlap(raw_a, raw_b):
            return True
        return False

    def _require_workspace_physical_identity(self, ws_path: str) -> dict[str, Any]:
        """采集工作区物理目录身份（realPath + dev/ino）；真实模式或含重解析点/可验证父目录时采集失败立即拒绝。"""
        from .admin_auth import directory_physical_identity

        raw = str(ws_path or "").strip()
        if not raw:
            if self.source == "real":
                raise DomainError(
                    "workspace_physical_identity_unverified",
                    "真实模式下工作区路径为空，无法冻结物理目录身份，拒绝授予写权",
                    exit_code=EXIT_BLOCKED,
                )
            return {"ok": False, "realPath": "", "device": 0, "inode": 0, "hasReparseAncestor": False}
        info = directory_physical_identity(raw)
        if not info.get("ok") or not info.get("device") or not info.get("inode"):
            p = Path(raw)
            is_broken_link = bool(info.get("hasReparseAncestor")) or self._is_reparse_or_link(p)
            if self.source == "real" or is_broken_link:
                raise DomainError(
                    "workspace_physical_identity_unverified",
                    f"无法核验工作区物理目录身份（dev/ino 不可采集或目录/联接已失效）：{raw}，拒绝授予写权",
                    exit_code=EXIT_BLOCKED,
                )
        return info

    def _assert_frozen_workspace_identity(self, attempt: dict[str, Any], workspace: str) -> None:
        current = self._require_workspace_physical_identity(workspace)
        frozen_path = str(attempt.get("target_workspace_real") or "").strip()
        frozen_dev = str(attempt.get("target_workspace_dev") or "").strip()
        frozen_ino = str(attempt.get("target_workspace_ino") or "").strip()
        if not frozen_path and self.source != "real":
            return  # 兼容原先未分配物理目录的纯合成尝试。
        if (not current.get("ok")
                or os.path.normcase(str(current.get("realPath") or "")) != os.path.normcase(frozen_path)
                or str(current.get("device") or "") != frozen_dev
                or str(current.get("inode") or "") != frozen_ino):
            raise DomainError(
                "workspace_physical_identity_unverified",
                "当前工作区与尝试冻结的物理目录不一致，保持原写锁",
                exit_code=EXIT_BLOCKED,
            )

    @staticmethod
    def _healthy_isolated_writer(row, parent, physical_identity, current_session):
        if (row["write_state"] not in ("writing", "not_delivered")
                or any(row[key] not in (None, "", "none") for key in ("stop_state", "children_stop_state"))):
            return False
        state = row["state"]
        if state == "claimed":
            try:
                lease = json.loads(row["native_delivery_json"])
                if (not isinstance(lease, dict) or lease.get("source") != "headless_cli_job"
                        or lease.get("state") != "issued" or type(current_session) is not int
                        or type(lease.get("desktopSession")) is not int or lease["desktopSession"] != current_session
                        or type(lease.get("deadline")) not in (float, int)
                        or not math.isfinite(lease["deadline"]) or lease["deadline"] <= time.time()
                        or row["write_state"] != "writing"):
                    return False
            except (TypeError, ValueError):
                return False
        elif state not in ("delivered", "delivering", "queued"):
            return False
        target = Path(row["target_workspace"] or "")
        if target.parent != parent or not re.fullmatch(r"[a-f0-9]{32}", target.name):
            return False
        current = physical_identity(str(target))
        return bool(current.get("ok") and not current.get("hasReparseAncestor")
                    and Path(current.get("realPath") or "") == target == Path(row["target_workspace_real"] or "")
                    and current.get("device") and current.get("inode")
                    and str(current["device"]) == str(row["target_workspace_dev"])
                    and str(current["inode"]) == str(row["target_workspace_ino"]))

    def _unconfirmed_write_locks(
        self,
        workspace: str | None = None,
        *,
        workspaces: Iterable[str] | None = None,
        exclude_task_id: str | None = None,
        same_task_role: str = "",
        conn_override: sqlite3.Connection | None = None,
        binding_session_key: str | None = None,
        exclude_attempt: tuple[str, str, str] | None = None,
        ignore_healthy_active_worktrees: bool = False,
    ) -> list[str]:
        """扫描当前账本及同 root 下其它 source 账本中未确认停写的 writing 尝试。

        同账本与跨命名空间采用完全同一判断（不按 accepted/cancelled 排除；旧版终态仍留 writing 同样纳入）。
        同一任务内的其他分支同样纳入物理目录写锁核验（仅允许未改向且同逻辑工作区根的计划内合法并行分支，
        凡冻结物理目录发生祖先联接改向/换主、不同逻辑路径指向同一物理目录、或目标物理身份不明一律阻断）。
        """
        from .admin_auth import directory_physical_identity

        target_ws_list: list[str] = []
        if workspace:
            target_ws_list.append(str(workspace).strip())
        if workspaces:
            for item in workspaces:
                s = str(item or "").strip()
                if s and s not in target_ws_list:
                    target_ws_list.append(s)
        target_ids: list[tuple[str, dict[str, Any]]] = [
            (tw, directory_physical_identity(tw)) for tw in target_ws_list
        ]

        isolated_parent = None
        if ignore_healthy_active_worktrees and self.source == "real" and self._production_mode:
            from .worktree_acl import WindowsWorktreeAcl

            dep, _ = self._load_deployment()
            policy = (dep or {}).get("attempt_worktree") or {}
            if policy.get("worktree_parent"):
                try:
                    parent = Path(policy["worktree_parent"])
                    identity = directory_physical_identity(str(parent))
                    if identity.get("ok") and not identity.get("hasReparseAncestor"):
                        WindowsWorktreeAcl(dep["service_sid"], dep["dsh_medium_client_sid"]).require_protected(parent)
                        isolated_parent = Path(identity["realPath"])
                except (OSError, KeyError, ValueError):
                    pass

        current_session = self._current_desktop_session() if isolated_parent is not None else None
        locks: list[str] = []
        dbs: list[tuple[str, Path]] = []
        for src in SOURCES:
            p = self.root / src / "hub.sqlite3"
            if p.is_file():
                dbs.append((src, p))
        for src, dbp in dbs:
            try:
                use_existing = conn_override is not None and src == self.source
                if use_existing:
                    conn_ctx = None
                    conn = conn_override
                else:
                    uri = f"file:{dbp.resolve().as_posix()}?mode=ro"
                    conn_ctx = closing(sqlite3.connect(uri, uri=True, timeout=5.0))
                    conn = conn_ctx.__enter__()
                    conn.row_factory = sqlite3.Row
                try:
                    tbls = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    if "attempts" not in tbls:
                        continue
                    att_cols = {r[1] for r in conn.execute("PRAGMA table_info(attempts)").fetchall()}
                    tws_expr = "COALESCE(target_workspace, '')" if "target_workspace" in att_cols else "''"
                    real_expr = "COALESCE(target_workspace_real, '')" if "target_workspace_real" in att_cols else "''"
                    dev_expr = "COALESCE(target_workspace_dev, '')" if "target_workspace_dev" in att_cols else "''"
                    ino_expr = "COALESCE(target_workspace_ino, '')" if "target_workspace_ino" in att_cols else "''"
                    native_expr = "COALESCE(native_delivery_json, '')" if "native_delivery_json" in att_cols else "''"
                    rows = conn.execute(
                        f"SELECT task_id, role, attempt_no, state, write_state, stop_state, children_stop_state, "
                        f"{native_expr} AS native_delivery_json, "
                        f"{tws_expr} AS target_workspace, {real_expr} AS target_workspace_real, "
                        f"{dev_expr} AS target_workspace_dev, {ino_expr} AS target_workspace_ino "
                        "FROM attempts "
                        "WHERE (COALESCE(stop_state, '') != 'confirmed' OR COALESCE(children_stop_state, '') != 'confirmed') "
                        "AND (write_state IN ('writing', 'unknown') "
                        "     OR state IN ('timed_out', 'unknown', 'needs_verification', 'queued', 'delivering')) "
                        "AND NOT (state = 'failed' AND write_state = 'not_delivered')"
                    ).fetchall()
                    ws_by_session: dict[str, str] = {}
                    if "bindings" in tbls:
                        for b in conn.execute("SELECT role, workspace FROM bindings").fetchall():
                            if b["workspace"]:
                                ws_by_session[b["role"]] = str(b["workspace"])
                    session_by_branch: dict[tuple[str, str], str] = {}
                    healthy_branches = set()
                    if "branches" in tbls:
                        for br in conn.execute("SELECT * FROM branches"):
                            key = (br["task_id"], br["role"])
                            session_by_branch[key] = str(br["session_key"] or br["role"])
                            if (isolated_parent is not None and src == self.source
                                    and br["status"] not in ("blocked", "cancelled")
                                    and dict(br).get("pause_state") != "pending"):
                                healthy_branches.add((*key, br["current_attempt"]))
                    healthy_tasks = set()
                    if isolated_parent is not None and src == self.source:
                        valid = {row[0] for row in conn.execute(
                            f"SELECT task_id FROM tasks WHERE source='real' AND status NOT IN {TERMINAL_TASK_STATES} "
                            "AND status NOT IN ('paused','cancel_requested','blocked') "
                            "AND coalesce(cancel_state,'none') IN ('','none')"
                        )}
                        if "dispatch_pool_runs" in tbls:
                            for child, parent, outcome in conn.execute(
                                "SELECT execution_task_id,task_id,outcome_state FROM dispatch_pool_runs "
                                "WHERE execution_task_id IS NOT NULL"
                            ):
                                if parent not in valid or outcome is not None:
                                    valid.discard(child)
                        healthy_tasks = valid
                    for r in rows:
                        if (r["task_id"] in healthy_tasks and r["task_id"] != exclude_task_id
                                and (r["task_id"], r["role"], r["attempt_no"]) in healthy_branches
                                and self._dispatch_step_state(conn, r["task_id"], r["role"]) in (None, "committed")
                                and self._healthy_isolated_writer(r, isolated_parent, directory_physical_identity,
                                                                  current_session)):
                            continue
                        if src == self.source and (r["task_id"], r["role"], r["attempt_no"]) == exclude_attempt:
                            continue
                        is_same_task = bool(exclude_task_id and src == self.source and r["task_id"] == exclude_task_id)
                        if is_same_task:
                            if not same_task_role or str(r["role"] or "") == same_task_role:
                                continue
                        session_key = session_by_branch.get((r["task_id"], r["role"]))
                        if binding_session_key and session_key and session_key != binding_session_key:
                            continue
                        if target_ids:
                            frozen_ws = str(r["target_workspace"] or "").strip()
                            if not frozen_ws:
                                frozen_ws = ws_by_session.get(session_key or r["role"], "")
                            frozen_real = str(r["target_workspace_real"] or "").strip()
                            frozen_dev = int(r["target_workspace_dev"] or 0) if str(r["target_workspace_dev"] or "").isdigit() else 0
                            frozen_ino = int(r["target_workspace_ino"] or 0) if str(r["target_workspace_ino"] or "").isdigit() else 0
                            if not frozen_ws and not frozen_real:
                                # 归属工作区不明时按 fail-closed 视为重叠阻塞
                                locks.append(f"{src}:{r['task_id']}/{r['role']}/a{r['attempt_no']}")
                                continue
                            cur_id = directory_physical_identity(frozen_ws) if frozen_ws else {"ok": False}
                            frozen_id = {
                                "ok": bool(frozen_real or frozen_ws),
                                "realPath": frozen_real or frozen_ws,
                                "device": frozen_dev,
                                "inode": frozen_ino,
                            }
                            redirected = False
                            if frozen_real and cur_id.get("ok"):
                                if str(cur_id.get("realPath") or "").casefold() != frozen_real.casefold():
                                    redirected = True
                                elif frozen_dev and frozen_ino and (
                                    int(cur_id.get("device") or 0) != frozen_dev
                                    or int(cur_id.get("inode") or 0) != frozen_ino
                                ):
                                    redirected = True
                            elif frozen_real and not cur_id.get("ok"):
                                redirected = True
                            # 同任务内计划允许共享同一逻辑工作区根且未发生物理目录改向/失效时，交由独占路径规则细粒度裁决；
                            # 一旦发生改向/失效、或不同逻辑路径指向同一物理目录、或目录归属不明，则同任务跨分支同样保锁！
                            same_logical_ws = all(
                                str(tw).strip().casefold() == frozen_ws.casefold()
                                for tw, _ in target_ids
                            )
                            same_task_virtual_ok = (
                                self.source != "real"
                                and same_logical_ws
                                and not any(tid.get("hasReparseAncestor") for _, tid in target_ids)
                                and not cur_id.get("hasReparseAncestor")
                                and not Path(frozen_ws).exists()
                            )
                            if is_same_task and not redirected and (
                                (cur_id.get("ok") and all(tid.get("ok") for _, tid in target_ids) and same_logical_ws)
                                or same_task_virtual_ok
                            ):
                                continue
                            overlaps_any = False
                            for tw, tid in target_ids:
                                # 目标工作区本身无法解析物理身份，或经祖先重解析点无法证明独立
                                if not tid.get("ok"):
                                    # 兼容纯字符串虚拟工作区（仅限 synthetic 模式且双方均无重解析点/损坏联接的未落盘路径）
                                    if (self.source != "real"
                                            and not tid.get("hasReparseAncestor")
                                            and not cur_id.get("hasReparseAncestor")
                                            and not Path(tw).exists() and not Path(tw).is_symlink()
                                            and (not frozen_ws or (not Path(frozen_ws).exists() and not Path(frozen_ws).is_symlink()))):
                                        if self._workspaces_overlap(frozen_ws or frozen_real, tw):
                                            overlaps_any = True
                                            break
                                        continue
                                    overlaps_any = True
                                    break
                                # 1. 检查是否与原冻结物理目录重叠（保留原物理范围锁定）
                                if frozen_real:
                                    if self._physical_ids_overlap(frozen_id, tid, frozen_real, tw):
                                        overlaps_any = True
                                        break
                                # 2. 检查是否与当前路径（含联接改向后的新目标目录）重叠
                                if cur_id.get("ok"):
                                    if self._physical_ids_overlap(cur_id, tid, frozen_ws, tw):
                                        overlaps_any = True
                                        break
                                elif frozen_ws and self._workspaces_overlap(frozen_ws, tw):
                                    overlaps_any = True
                                    break
                                # 3. 若发生祖先联接改向且当前路径已失效/归属不明，仅对物理上确定独立且无重解析点歧义的目录放行
                                if redirected and tid.get("hasReparseAncestor"):
                                    overlaps_any = True
                                    break
                            if not overlaps_any:
                                continue
                        locks.append(f"{src}:{r['task_id']}/{r['role']}/a{r['attempt_no']}")
                finally:
                    if conn_ctx is not None:
                        conn_ctx.__exit__(None, None, None)
            except (sqlite3.Error, OSError) as exc:
                raise DomainError("write_lock_unreadable",
                                  f"写锁扫描失败（fail-closed）：{src}（{exc}）",
                                  exit_code=EXIT_BLOCKED)
        return locks

    _CANONICAL_CONTROLLER_ACTIONS: dict[str, str] = {
        "变更主控端": "switch_controller",
        "确认执行计划": "confirm_plan",
        "登记/变更绑定": "bind",
        "撤销绑定": "revoke_binding",
        "新增任务": "create_task",
        "调整范围": "update_scope",
        "调整候选": "update_candidate",
        "取消任务": "cancel_request",
        "确认取消停写": "cancel_stop",
        "确认取消": "cancel_confirm",
        "派发": "dispatch",
        "协调汇总交回": "codex_handback",
        "标记超时": "timeout",
        "确认恢复/停写": "stop_confirm",
        "评审/验收": "review",
        "记录唤醒状态": "record_wake",
    }
    _EVENT_ALLOWED_ACTIONS: dict[str, tuple[str, ...]] = {
        "task.created": ("create_task",),
        "task.scope_updated": ("update_scope",),
        "task.candidate_updated": ("update_candidate",),
        "acceptance.invalidated": ("update_scope", "update_candidate"),
        "task.cancel_requested": ("cancel_request",),
        "cancel.stopped": ("cancel_stop",),
        "task.cancelled": ("cancel_confirm",),
        "attempt.created": ("dispatch",),
        "worktree.reserved": ("dispatch",),
        "task.dispatched": ("dispatch",),
        "attempt.stop_confirmed": ("stop_confirm", "cancel_stop"),
        "attempt.stopped": ("stop_confirm", "cancel_stop"),
        "review.recorded": ("review",),
        "review.artifact_drift": ("review",),
        "binding.updated": ("bind",),
        "binding.revoked": ("revoke_binding",),
        "control.role_switched": ("switch_controller",),
        "plan.confirmed": ("confirm_plan",),
        "attempt.timed_out": ("timeout",),
        "wake.recorded": ("record_wake",),
        "wake.state": ("record_wake",),
    }

    _TASK_SCOPED_ACTIONS: frozenset[str] = frozenset({
        "confirm_plan", "update_scope", "update_candidate",
        "cancel_request", "cancel_stop", "cancel_confirm",
        "dispatch", "timeout", "stop_confirm", "review", "record_wake", "codex_handback",
    })
    _GLOBAL_ACTIONS: frozenset[str] = frozenset({
        "create_task", "bind", "revoke_binding", "switch_controller",
    })

    def _verify_controller_operation_grant(
        self,
        conn: sqlite3.Connection | None,
        live_role: str,
        live_gen: int,
        action: str,
        *,
        consume_nonce: bool = False,
        task_id: str = "",
        allow_unready_bind: bool = False,
    ) -> None:
        """真实模式或受控部署启用（或账本已绑定受控部署）时，主控写操作必须持有动作与目标任务严格匹配的可信授权。"""
        dep, dep_err = self._load_deployment()
        persisted_dep_id = ""
        if conn is not None:
            tbl = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ledger_meta'").fetchone()
            if tbl:
                mrow = conn.execute("SELECT deployment_id FROM ledger_meta WHERE id = 1").fetchone()
                persisted_dep_id = str(mrow[0] or "").strip() if mrow else ""
        elif self.store.db_path.exists():
            with self.store.connect() as c_meta:
                tbl = c_meta.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ledger_meta'").fetchone()
                if tbl:
                    mrow = c_meta.execute("SELECT deployment_id FROM ledger_meta WHERE id = 1").fetchone()
                    persisted_dep_id = str(mrow[0] or "").strip() if mrow else ""
        if dep is None:
            if self.source == "real" or persisted_dep_id:
                raise DomainError(
                    "deployment_config_missing",
                    f"真实模式或受控账本缺少可验证部署配置（{dep_err}），拒绝未就绪主控写入（{action}）",
                    exit_code=EXIT_BLOCKED,
                )
            return
        if persisted_dep_id and dep["deployment_id"] != persisted_dep_id:
            raise DomainError(
                "deployment_scope_mismatch",
                f"受控部署 ID 不匹配（账本 {persisted_dep_id}，配置 {dep['deployment_id']}），拒绝{action}",
                exit_code=EXIT_BLOCKED,
            )
        from .admin_auth import verify_operation_grant

        grant = self._active_operation_grant
        if not isinstance(grant, dict):
            raise DomainError(
                "controller_grant_required",
                f"受控部署下主控 {live_role} 执行{action}必须提供可信签发的操作授权，禁止凭角色标签或默认身份写入",
                exit_code=EXIT_BLOCKED,
            )
        binding_row = None
        if conn is not None:
            got_b = conn.execute("SELECT generation FROM bindings WHERE role = ?", (live_role,)).fetchone()
            binding_gen = str(got_b[0] or "0") if got_b else "0"
        else:
            binding_row = self.binding(live_role) or {}
            binding_gen = str(binding_row.get("generation") or "0") if binding_row else "0"
        issuers_map = dep.get("trusted_issuers") or {}
        if action in self._CANONICAL_CONTROLLER_ACTIONS:
            expected_act = self._CANONICAL_CONTROLLER_ACTIONS[action]
        elif action in self._EVENT_ALLOWED_ACTIONS:
            allowed_acts = self._EVENT_ALLOWED_ACTIONS[action]
            call_act = str(getattr(self, "_active_call_action", "") or "").strip()
            expected_act = call_act if call_act in allowed_acts else allowed_acts[0]
        else:
            raise DomainError(
                "operation_grant_action_mismatch",
                f"未识别的主控写操作动作：{action}",
                exit_code=EXIT_BLOCKED,
            )
        if self._shared_ledger_test and grant.get("issuer_id") == "shared-setup":
            ctx = getattr(self, '_shared_pilot_step_context', None)
            setup_allowed = self._shared_setup_active is True and expected_act in ("bind", "create_task")
            step_allowed = (isinstance(ctx, dict) and expected_act in ('confirm_plan', 'dispatch', 'review', 'codex_handback')
                            and ctx.get('action') == expected_act and ctx.get('task_id') == str(task_id or '')
                            and hmac.compare_digest(str(grant.get('args_sha256') or ''), str(ctx.get('args_sha256') or ''))
                            and re.fullmatch(r'[a-f0-9]{64}', str(ctx.get('args_sha256') or '')) is not None)
            switch_allowed = (self._production_mode and expected_act == 'switch_controller'
                              and isinstance(ctx, dict) and ctx.get('action') == expected_act
                              and ctx.get('args_sha256') == grant.get('args_sha256'))
            if not setup_allowed and not step_allowed and not switch_allowed:
                raise DomainError("shared_setup_scope_denied", "初始化签发者仅可执行当前受控步骤",
                                  exit_code=EXIT_BLOCKED)
        eff_task_id = str(task_id or "").strip()
        is_task_scoped = expected_act in self._TASK_SCOPED_ACTIONS
        if is_task_scoped and not eff_task_id:
            raise DomainError(
                "operation_grant_task_mismatch",
                f"任务级主控操作 {expected_act} 缺少目标 task_id，拒绝放行",
                exit_code=EXIT_BLOCKED,
            )
        ok, code, msg = verify_operation_grant(
            grant,
            secret_lookup=lambda iid: str((issuers_map.get(iid) or {}).get("key_material") or ""),
            allowed_roles_lookup=lambda iid: list((issuers_map.get(iid) or {}).get("allowed_roles") or []),
            expected_role=live_role,
            expected_action=expected_act,
            expected_ledger_id=dep["ledger_instance_id"],
            expected_deployment_id=(dep['deployment_id'] if self._shared_ledger_test
                                    and isinstance(getattr(self, '_shared_pilot_step_context', None), dict) else ''),
            expected_control_gen=live_gen,
            expected_binding_gen=None if (allow_unready_bind and expected_act == "bind") else binding_gen,
            expected_task_id=eff_task_id if is_task_scoped else "",
            forbid_task_id=(expected_act in self._GLOBAL_ACTIONS),
        )
        if not ok:
            raise DomainError(code, f"主控操作授权校验失败（{action}）：{msg}", exit_code=EXIT_BLOCKED)
        nonce = str(grant.get("nonce") or "").strip()
        cur_scope_nonce = getattr(self, "_active_grant_scope_nonce", "")
        if conn is not None and nonce:
            self._ensure_control_tables(conn)
            seen = conn.execute("SELECT 1 FROM consumed_grants WHERE nonce = ?", (nonce,)).fetchone()
            if seen and nonce != cur_scope_nonce:
                raise DomainError("grant_replayed", f"主控操作授权 nonce 已被消费，拒绝重放（{action}）", exit_code=EXIT_BLOCKED)
            if consume_nonce and not seen:
                conn.execute(
                    "INSERT INTO consumed_grants(nonce, action, role, consumed_at) "
                    "VALUES (?, ?, ?, ?)",
                    (nonce, expected_act, live_role, utcnow()),
                )
                self._active_grant_scope_nonce = nonce
        elif nonce and self.store.db_path.exists():
            with self.store.connect() as c_ng:
                tbl = c_ng.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='consumed_grants'"
                ).fetchone()
                if tbl:
                    seen = c_ng.execute("SELECT 1 FROM consumed_grants WHERE nonce = ?", (nonce,)).fetchone()
                    if seen and nonce != cur_scope_nonce:
                        raise DomainError("grant_replayed", f"主控操作授权 nonce 已被消费，拒绝重放（{action}）", exit_code=EXIT_BLOCKED)

    def _assert_live_controller_in_tx(self, conn: sqlite3.Connection, action: str = "主控写操作",
                                      *, allow_unready_bind: bool = False,
                                      task_id: str = "") -> None:
        """在 BEGIN IMMEDIATE 同事务内原子核对持久主控代次、主控绑定就绪状态及受控操作授权。"""
        self._ensure_control_tables(conn)
        got = conn.execute("SELECT control_role, generation FROM control_state WHERE id = 1").fetchone()
        if not got:
            live_role, live_gen = "codex", 1
        else:
            live_role, live_gen = str(got[0]).strip().lower(), int(got[1])
        if live_gen != self._bound_control_gen or live_role != self._bound_control_role:
            raise DomainError(
                "controller_stale",
                f"事务提交前检测到主控已移交（本地 {self._bound_control_role}#g{self._bound_control_gen}，"
                f"账本 {live_role}#g{live_gen}），原子拒绝{action}",
                exit_code=EXIT_BLOCKED,
            )
        if self.source == "real" and not allow_unready_bind:
            code, msg = self._controller_binding_problem(live_role, conn)
            if code:
                raise DomainError(
                    "controller_binding_required",
                    f"主控 {live_role} 尚未具备合格可信绑定（{msg}），拒绝{action}",
                    exit_code=EXIT_BLOCKED,
                )
        # 无论是否冷启动首次绑定，均执行受控部署操作授权核验（冷启动仅允许绑定行尚未存在）
        self._verify_controller_operation_grant(
            conn, live_role, live_gen, action,
            consume_nonce=True, task_id=task_id, allow_unready_bind=allow_unready_bind,
        )

    def _is_controller(self, role: str | None) -> bool:
        live_role, _ = self._read_live_control_state()
        return str(role or "").strip().lower() == live_role

    def _resolve_controller_actor(self, actor: str | None, action: str,
                                  *, allow_unready_bind: bool = False,
                                  task_id: str = "") -> str:
        live_role, live_gen = self._read_live_control_state()
        if live_gen != self._bound_control_gen or live_role != self._bound_control_role:
            raise DomainError(
                "controller_stale",
                f"当前实例持有的主控状态已过期（本地 {self._bound_control_role}#g{self._bound_control_gen}，"
                f"账本已移交至 {live_role}#g{live_gen}），拒绝执行{action}",
                exit_code=EXIT_BLOCKED,
            )
        effective = live_role if actor is None else str(actor).strip().lower()
        if effective != live_role:
            raise DomainError("only_codex", f"只有主控端（{live_role}）可以{action}")
        if self.source == "real" and not allow_unready_bind:
            code, msg = self._controller_binding_problem(live_role)
            if code:
                raise DomainError(
                    "controller_binding_required",
                    f"主控 {live_role} 尚未具备合格可信绑定（{msg}），拒绝{action}",
                    exit_code=EXIT_BLOCKED,
                )
        self._active_grant_scope_nonce = ""
        self._active_call_action = self._CANONICAL_CONTROLLER_ACTIONS.get(action, "")
        self._verify_controller_operation_grant(
            None, live_role, live_gen, action,
            consume_nonce=False, task_id=task_id, allow_unready_bind=allow_unready_bind,
        )
        return effective

    def acceptor_trust_root(self) -> dict[str, Any] | None:
        if not self.store.db_path.exists():
            return None
        with self.store.connect() as conn:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='acceptor_trust_root'"
            ).fetchone()
            if not tbl:
                return None
            existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(acceptor_trust_root)").fetchall()}
            want_cols = [
                "subject", "token_sha256", "valid_until", "revoked_at", "generation", "updated_at",
                "issuer_id", "deployment_id", "ledger_instance_id", "request_id", "enrolled_by_sid_digest",
            ]
            select_exprs = [c if c in existing_cols else f"'' AS {c}" for c in want_cols]
            row = conn.execute(
                f"SELECT {', '.join(select_exprs)} FROM acceptor_trust_root WHERE id = 1"
            ).fetchone()
            return dict(row) if row else None

    def _require_admin_and_deployment(
        self,
        caller_token: Any,
        *,
        deployment_id: str = "",
        ledger_instance_id: str = "",
    ) -> tuple[dict[str, Any], Any]:
        from .admin_auth import AdminTokenContext, get_current_windows_token_identity, verify_admin_caller

        dep, dep_err = self._load_deployment()
        if dep is None:
            raise DomainError("deployment_config_missing", dep_err, exit_code=EXIT_BLOCKED)
        eff_caller = caller_token if isinstance(caller_token, AdminTokenContext) else get_current_windows_token_identity()
        live_lid = self.ledger_instance_id()
        ok, code, msg = verify_admin_caller(
            eff_caller,
            dep,
            expected_state_root=self.root,
            expected_ledger_id=live_lid,
            requested_deployment_id=deployment_id,
            requested_ledger_id=ledger_instance_id,
        )
        if not ok:
            raise DomainError(code, msg, exit_code=EXIT_BLOCKED)
        return dep, eff_caller

    @staticmethod
    def _validate_material_against_deployment(
        dep: dict[str, Any],
        *,
        issuer_id: str,
        material_sha256: str,
    ) -> str:
        iid = str(issuer_id or "").strip()
        issuers = dep.get("trusted_issuers") or {}
        if not iid or iid not in issuers:
            raise DomainError(
                "untrusted_issuer",
                f"签发者 {iid or '<empty>'} 不在受控部署认可名单内",
                exit_code=EXIT_BLOCKED,
            )
        allowed_roles = issuers[iid].get("allowed_roles") or []
        if not allowed_roles or "codex" not in allowed_roles:
            raise DomainError(
                "untrusted_issuer",
                f"签发者 {iid} 无权签发 Codex 终验验证材料",
                exit_code=EXIT_BLOCKED,
            )
        allowed_fps = dep.get("allowed_material_fingerprints") or []
        if not allowed_fps or material_sha256.lower() not in allowed_fps:
            raise DomainError(
                "material_fingerprint_mismatch",
                "验证材料指纹与受控部署白名单不匹配，拒绝登记",
                exit_code=EXIT_BLOCKED,
            )
        public_key = issuers[iid].get("acceptor_p256")
        if public_key and hashlib.sha256(bytes.fromhex(public_key)).hexdigest() != material_sha256.lower():
            raise DomainError("material_fingerprint_mismatch", "终验材料指纹与登记公钥不匹配", exit_code=EXIT_BLOCKED)
        return iid

    @staticmethod
    def _acceptor_session_pin(dep: dict[str, Any], issuer_id: str, current_pin: str = "") -> str:
        issuers = dep["trusted_issuers"]
        pin = issuers[issuer_id].get("acceptor_session_sha256") or ""
        if not pin and (current_pin or any(record.get("acceptor_p256") for record in issuers.values())):
            raise DomainError("acceptor_p256_required", "终验信任根已要求指定原会话的独立公钥", exit_code=EXIT_BLOCKED)
        return pin

    @_state_locked
    @_serialized
    def enroll_acceptor_trust_root(
        self,
        *,
        token_sha256: str = "",
        token: str = "",
        issuer_id: str = "",
        deployment_id: str = "",
        ledger_instance_id: str = "",
        request_id: str = "",
        valid_until: str = "",
        caller_token: Any = None,
    ) -> dict[str, Any]:
        """显式首次登记独立 Codex 终验信任根（仅经 Windows 令牌核验的授权管理员可执行）。"""
        dep, eff_caller = self._require_admin_and_deployment(
            caller_token, deployment_id=deployment_id, ledger_instance_id=ledger_instance_id
        )
        new_hash = str(token_sha256 or "").strip().lower()
        if token.strip():
            new_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest().lower()
        if not valid_sha256(new_hash):
            raise DomainError("bad_acceptor_root", "必须提供合法 64 位验证材料 SHA-256 指纹", exit_code=EXIT_USAGE)
        vu = str(valid_until or "").strip()
        if vu and parse_timestamp(vu) is None:
            raise DomainError("bad_acceptor_root", "valid_until 必须是可解析时间", exit_code=EXIT_USAGE)
        iid = self._validate_material_against_deployment(dep, issuer_id=issuer_id, material_sha256=new_hash)
        req_id = str(request_id or "").strip()
        now = utcnow()
        sid_digest = eff_caller.redacted().get("sidDigest", "")
        live_lid = dep["ledger_instance_id"]
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_control_tables(conn)
                existing = conn.execute(
                    "SELECT token_sha256, revoked_at, generation, issuer_id, request_id, "
                    "deployment_id, ledger_instance_id, valid_until, public_session_sha256 "
                    "FROM acceptor_trust_root WHERE id = 1"
                ).fetchone()
                if existing:
                    ex_hash = str(existing[0] or "").strip().lower()
                    ex_rev = str(existing[1] or "").strip()
                    ex_gen = int(existing[2] or 1)
                    ex_iid = str(existing[3] or "").strip()
                    ex_req = str(existing[4] or "").strip()
                    if req_id and ex_req and req_id == ex_req and not ex_rev:
                        pin = self._acceptor_session_pin(dep, iid, existing[8])
                        if ex_hash == new_hash and ex_iid == iid and pin == existing[8]:
                            conn.execute("COMMIT")
                            return {
                                "ok": True, "applied": False, "duplicate": True,
                                "subject": "codex", "generation": ex_gen,
                                "fingerprint_prefix": ex_hash[:12],
                                "issuer_id": ex_iid, "deployment_id": dep["deployment_id"],
                                "ledger_instance_id": live_lid,
                            }
                        raise DomainError(
                            "acceptor_root_conflict",
                            "首次登记重放请求 ID 相同但验证材料不一致，拒绝覆盖",
                            exit_code=EXIT_BLOCKED,
                        )
                    raise DomainError(
                        "acceptor_root_already_enrolled",
                        "终验信任根已完成首次登记（或已撤销），禁止重复首次登记",
                        exit_code=EXIT_BLOCKED,
                    )
                pin = self._acceptor_session_pin(dep, iid)
                conn.execute(
                    "INSERT OR REPLACE INTO ledger_meta(id, ledger_instance_id, deployment_id, initialized_at) "
                    "VALUES (1, ?, ?, ?)",
                    (live_lid, dep["deployment_id"], now),
                )
                conn.execute(
                    "INSERT INTO acceptor_trust_root("
                    "id, subject, token_sha256, valid_until, revoked_at, generation, updated_at, "
                    "issuer_id, deployment_id, ledger_instance_id, request_id, enrolled_by_sid_digest, public_session_sha256"
                    ") VALUES (1, 'codex', ?, ?, '', 1, ?, ?, ?, ?, ?, ?, ?)",
                    (new_hash, vu, now, iid, dep["deployment_id"], live_lid, req_id, sid_digest, pin),
                )
                conn.execute(
                    "INSERT INTO events(ts, type, task_id, role, actor, payload) VALUES (?, ?, '', 'codex', ?, ?)",
                    (now, "acceptor_root.enrolled", f"win-admin:{sid_digest}", canonical({
                        "generation": 1, "issuer_id": iid, "fingerprint_prefix": new_hash[:12],
                        "deployment_id": dep["deployment_id"], "ledger_instance_id": live_lid,
                        "request_id": req_id, "admin": eff_caller.redacted(),
                    })),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {
            "ok": True, "applied": True, "duplicate": False,
            "subject": "codex", "generation": 1, "fingerprint_prefix": new_hash[:12],
            "issuer_id": iid, "deployment_id": dep["deployment_id"],
            "ledger_instance_id": live_lid, "updated_at": now,
        }

    @_state_locked
    @_serialized
    def rotate_acceptor_trust_root(
        self,
        *,
        token_sha256: str = "",
        token: str = "",
        issuer_id: str = "",
        deployment_id: str = "",
        ledger_instance_id: str = "",
        valid_until: str = "",
        caller_token: Any = None,
    ) -> dict[str, Any]:
        """授权管理员显式轮换当前活跃终验信任根（推进代次并写审计事件）。"""
        dep, eff_caller = self._require_admin_and_deployment(
            caller_token, deployment_id=deployment_id, ledger_instance_id=ledger_instance_id
        )
        new_hash = str(token_sha256 or "").strip().lower()
        if token.strip():
            new_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest().lower()
        if not valid_sha256(new_hash):
            raise DomainError("bad_acceptor_root", "必须提供合法 64 位验证材料 SHA-256 指纹", exit_code=EXIT_USAGE)
        vu = str(valid_until or "").strip()
        if vu and parse_timestamp(vu) is None:
            raise DomainError("bad_acceptor_root", "valid_until 必须是可解析时间", exit_code=EXIT_USAGE)
        iid = self._validate_material_against_deployment(dep, issuer_id=issuer_id, material_sha256=new_hash)
        now = utcnow()
        sid_digest = eff_caller.redacted().get("sidDigest", "")
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_control_tables(conn)
                existing = conn.execute(
                    "SELECT token_sha256, revoked_at, generation, valid_until, public_session_sha256 "
                    "FROM acceptor_trust_root WHERE id = 1"
                ).fetchone()
                if not existing:
                    raise DomainError("acceptor_root_missing", "终验信任根尚未首次登记，不能轮换", exit_code=EXIT_BLOCKED)
                if str(existing[1] or "").strip():
                    raise DomainError("acceptor_root_revoked", "终验信任根已撤销，必须走显式恢复流程", exit_code=EXIT_BLOCKED)
                cur_hash = str(existing[0] or "").strip().lower()
                if cur_hash == new_hash:
                    raise DomainError("rotate_must_change_material", "轮换必须更换新的验证材料，禁止复用当前材料", exit_code=EXIT_BLOCKED)
                if conn.execute("SELECT 1 FROM revoked_acceptor_materials WHERE token_sha256 = ?", (new_hash,)).fetchone():
                    raise DomainError("acceptor_material_revoked", "该验证材料曾被撤销，禁止通过轮换复活", exit_code=EXIT_BLOCKED)
                cur_vu = str(existing[3] or "").strip()
                if cur_vu:
                    exp_vu = parse_timestamp(cur_vu)
                    if exp_vu is None or datetime.now(timezone.utc) > exp_vu:
                        raise DomainError("acceptor_root_expired", "当前终验信任根已过期，必须走显式恢复流程", exit_code=EXIT_BLOCKED)
                next_gen = int(existing[2] or 1) + 1
                pin = self._acceptor_session_pin(dep, iid, existing[4])
                conn.execute(
                    "UPDATE acceptor_trust_root SET token_sha256=?, valid_until=?, generation=?, "
                    "issuer_id=?, updated_at=?, enrolled_by_sid_digest=?, public_session_sha256=? WHERE id=1",
                    (new_hash, vu, next_gen, iid, now, sid_digest, pin),
                )
                conn.execute(
                    "INSERT INTO events(ts, type, task_id, role, actor, payload) VALUES (?, ?, '', 'codex', ?, ?)",
                    (now, "acceptor_root.rotated", f"win-admin:{sid_digest}", canonical({
                        "generation": next_gen, "issuer_id": iid, "fingerprint_prefix": new_hash[:12],
                        "deployment_id": dep["deployment_id"], "ledger_instance_id": dep["ledger_instance_id"],
                    })),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {
            "ok": True, "applied": True, "subject": "codex", "generation": next_gen,
            "fingerprint_prefix": new_hash[:12], "issuer_id": iid, "updated_at": now,
        }

    @_state_locked
    @_serialized
    def recover_acceptor_trust_root(
        self,
        *,
        token_sha256: str = "",
        token: str = "",
        issuer_id: str = "",
        reason: str = "",
        deployment_id: str = "",
        ledger_instance_id: str = "",
        valid_until: str = "",
        caller_token: Any = None,
    ) -> dict[str, Any]:
        """授权管理员显式恢复已撤销/已过期终验信任根（推进新代次并生成独立审计事件与回执）。"""
        if not str(reason or "").strip():
            raise DomainError("recovery_reason_required", "显式恢复终验信任根必须填写审计原因", exit_code=EXIT_USAGE)
        dep, eff_caller = self._require_admin_and_deployment(
            caller_token, deployment_id=deployment_id, ledger_instance_id=ledger_instance_id
        )
        new_hash = str(token_sha256 or "").strip().lower()
        if token.strip():
            new_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest().lower()
        if not valid_sha256(new_hash):
            raise DomainError("bad_acceptor_root", "必须提供合法 64 位验证材料 SHA-256 指纹", exit_code=EXIT_USAGE)
        vu = str(valid_until or "").strip()
        if vu and parse_timestamp(vu) is None:
            raise DomainError("bad_acceptor_root", "valid_until 必须是可解析时间", exit_code=EXIT_USAGE)
        iid = self._validate_material_against_deployment(dep, issuer_id=issuer_id, material_sha256=new_hash)
        now = utcnow()
        sid_digest = eff_caller.redacted().get("sidDigest", "")
        recovery_receipt_id = f"RECOVER-{digest({'ts': now, 'fp': new_hash, 'reason': reason})[:16]}"
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_control_tables(conn)
                existing = conn.execute(
                    "SELECT token_sha256, revoked_at, generation, valid_until, public_session_sha256 "
                    "FROM acceptor_trust_root WHERE id = 1"
                ).fetchone()
                if not existing:
                    raise DomainError("acceptor_root_missing", "空库未首次登记，禁止通过恢复绕过首次登记", exit_code=EXIT_BLOCKED)
                old_hash = str(existing[0] or "").strip().lower()
                is_revoked = bool(str(existing[1] or "").strip())
                vu_cur = str(existing[3] or "").strip()
                is_expired = False
                if vu_cur:
                    exp_cur = parse_timestamp(vu_cur)
                    is_expired = (exp_cur is None) or (datetime.now(timezone.utc) > exp_cur)
                if not is_revoked and not is_expired:
                    raise DomainError("recovery_not_applicable", "当前终验信任根仍处于活跃状态，请使用轮换而非恢复", exit_code=EXIT_BLOCKED)
                if old_hash == new_hash or conn.execute(
                    "SELECT 1 FROM revoked_acceptor_materials WHERE token_sha256 = ?", (new_hash,)
                ).fetchone():
                    raise DomainError("recovery_must_rotate_material", "显式恢复必须更换全新的未撤销验证材料，禁止复活已撤销旧凭证", exit_code=EXIT_BLOCKED)
                next_gen = int(existing[2] or 1) + 1
                pin = self._acceptor_session_pin(dep, iid, existing[4])
                conn.execute(
                    "UPDATE acceptor_trust_root SET token_sha256=?, valid_until=?, revoked_at='', "
                    "generation=?, issuer_id=?, updated_at=?, enrolled_by_sid_digest=?, public_session_sha256=? WHERE id=1",
                    (new_hash, vu, next_gen, iid, now, sid_digest, pin),
                )
                conn.execute(
                    "INSERT INTO events(ts, type, task_id, role, actor, payload) VALUES (?, ?, '', 'codex', ?, ?)",
                    (now, "acceptor_root.recovered", f"win-admin:{sid_digest}", canonical({
                        "generation": next_gen, "issuer_id": iid, "fingerprint_prefix": new_hash[:12],
                        "reason": reason.strip(), "receipt_id": recovery_receipt_id,
                        "deployment_id": dep["deployment_id"], "ledger_instance_id": dep["ledger_instance_id"],
                    })),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {
            "ok": True, "applied": True, "subject": "codex", "generation": next_gen,
            "receipt_id": recovery_receipt_id, "fingerprint_prefix": new_hash[:12],
            "issuer_id": iid, "reason": reason.strip(), "updated_at": now,
        }

    def handle_admin_pipe_request(self, req: dict[str, Any], caller_token: Any) -> dict[str, Any]:
        """Windows 受保护本地命名管道管理入口请求分发（强制使用 OS 模拟令牌）。"""
        op = str(req.get("op") or "").strip().lower()
        try:
            if op == "enroll":
                return self.enroll_acceptor_trust_root(
                    token_sha256=str(req.get("token_sha256") or ""),
                    issuer_id=str(req.get("issuer_id") or ""),
                    deployment_id=str(req.get("deployment_id") or ""),
                    ledger_instance_id=str(req.get("ledger_instance_id") or ""),
                    request_id=str(req.get("request_id") or ""),
                    valid_until=str(req.get("valid_until") or ""),
                    caller_token=caller_token,
                )
            if op == "rotate":
                return self.rotate_acceptor_trust_root(
                    token_sha256=str(req.get("token_sha256") or ""),
                    issuer_id=str(req.get("issuer_id") or ""),
                    deployment_id=str(req.get("deployment_id") or ""),
                    ledger_instance_id=str(req.get("ledger_instance_id") or ""),
                    valid_until=str(req.get("valid_until") or ""),
                    caller_token=caller_token,
                )
            if op == "revoke":
                return self.revoke_acceptor_trust_root(
                    reason=str(req.get("reason") or "admin-pipe-revoke"),
                    deployment_id=str(req.get("deployment_id") or ""),
                    ledger_instance_id=str(req.get("ledger_instance_id") or ""),
                    caller_token=caller_token,
                )
            if op == "recover":
                return self.recover_acceptor_trust_root(
                    token_sha256=str(req.get("token_sha256") or ""),
                    issuer_id=str(req.get("issuer_id") or ""),
                    reason=str(req.get("reason") or ""),
                    deployment_id=str(req.get("deployment_id") or ""),
                    ledger_instance_id=str(req.get("ledger_instance_id") or ""),
                    valid_until=str(req.get("valid_until") or ""),
                    caller_token=caller_token,
                )
            return {"ok": False, "code": "unknown_admin_op", "error": f"不支持的管理操作：{op}"}
        except DomainError as exc:
            return exc.as_dict()

    _ALLOWED_MCP_PIPE_KEYS: frozenset[str] = frozenset({
        "op", "endpoint_id", "tool_name", "tool_args", "connection_id", "connection_proof",
        "proof_nonce", "approval_request_id",
    })

    COORDINATOR_AUTH_MATRIX: dict[str, dict[str, Any]] = {
        # 提权管理员维护（4 类）：Windows OS 模拟令牌高完整性 + allowed_admin_sids
        "enroll": {"category": "admin", "enabled": True, "auth": "windows_elevated_admin_token", "task_scoped": False},
        "rotate": {"category": "admin", "enabled": True, "auth": "windows_elevated_admin_token", "task_scoped": False},
        "revoke": {"category": "admin", "enabled": True, "auth": "windows_elevated_admin_token", "task_scoped": False},
        "recover": {"category": "admin", "enabled": True, "auth": "windows_elevated_admin_token", "task_scoped": False},
        # MCP 工具（5 类）：服务端受保护本地注册 + Windows 客户端 SID + 受信连接 + 服务端权威证明库
        "list_mcp_tasks": {"category": "mcp", "enabled": True, "auth": "server_endpoint_and_per_call_proof", "task_scoped": "optional"},
        "claim_mcp_task": {"category": "mcp", "enabled": True, "auth": "server_endpoint_and_per_call_proof", "task_scoped": True},
        "submit_mcp_result": {"category": "mcp", "enabled": True, "auth": "server_endpoint_and_per_call_proof", "task_scoped": True},
        "send_mcp_message": {"category": "mcp", "enabled": True, "auth": "server_endpoint_and_per_call_proof", "task_scoped": True},
        "read_mcp_inbox": {"category": "mcp", "enabled": True, "auth": "server_endpoint_and_per_call_proof", "task_scoped": "optional"},
        "approval_request": {"category": "approval", "enabled": True, "auth": "pilot_endpoint", "task_scoped": True},
        "approval_status": {"category": "approval", "enabled": True, "auth": "pilot_endpoint", "task_scoped": True},
        "approval_pending": {"category": "approval", "enabled": True, "auth": "windows_approval_sid", "task_scoped": True},
        "approval_history": {"category": "readonly", "enabled": True, "auth": "windows_approval_sid", "task_scoped": False},
        "approval_history_summary": {"category": "readonly", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": False},
        "enqueue_controller_switch": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": False},
        "enqueue_rebind_request": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": False},
        "enqueue_cli_repin": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": False},
        "enqueue_policy_request": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": False},
        "approval_switch_controller": {"category": "approval", "enabled": True, "auth": "windows_approval_sid", "task_scoped": False},
        "approval_set_policy": {"category": "approval", "enabled": True, "auth": "windows_approval_sid", "task_scoped": False},
        "propose_task": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": False},
        "task_draft_status": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": False},
        "pending_drafts_summary": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": False},
        "task_conclusions_summary": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": True},
        "export_project_bundle": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": True},
        "cancel_managed_task": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": True},
        "retry_pool_card": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": True},
        "task_final_reapply": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": True},
        "blueprint_context": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": False},
        "register_blueprint_revision": {"category": "approval", "enabled": True, "auth": "windows_desktop_medium_draft", "task_scoped": False},
        "rebind_session": {"category": "approval", "enabled": True, "auth": "windows_approval_sid", "task_scoped": False},
        "approval_decide": {"category": "approval", "enabled": True, "auth": "windows_approval_sid", "task_scoped": True},
        "shared_pilot_step": {"category": "approval", "enabled": True, "auth": "windows_approval_sid", "task_scoped": True},
        "approval_register": {"category": "approval", "enabled": True, "auth": "windows_elevated_admin_token", "task_scoped": False},
        **{op: {"category": "kimiwork", "enabled": True, "auth": "registered_kimiwork_medium_token", "task_scoped": True}
           for op in ("kimiwork_stage", "kimiwork_pre", "kimiwork_post", "kimiwork_failure", "kimiwork_receipt", "kimiwork_inbox", "kimiwork_verify_binding")},
        **{op: {"category": "opencode", "enabled": True, "auth": "registered_opencode_medium_token", "task_scoped": True}
           for op in ("opencode_health", "opencode_take_wake", "opencode_complete_wake")},
        **{op: {"category": "native_rebind", "enabled": True, "auth": "windows_medium_dsh_sid", "task_scoped": False}
           for op in ("opencode_binding", "opencode_rebind", "dsh_binding")},
        **{op: {"category": "headless", "enabled": True, "auth": "registered_desktop_cli_broker", "task_scoped": True}
           for op in ("headless_take", "headless_status", "headless_finish", "headless_cli_pin")},
        # 主控写操作（15 类）：单次签名主控授权 + 主控代次/绑定代次/任务作用域
        "bind": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": False},
        "revoke_binding": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": False},
        "switch_controller": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": False},
        "create_task": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": False},
        "confirm_plan": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        "update_scope": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        "update_candidate": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        "dispatch": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        "timeout": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        "stop_confirm": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        "cancel_request": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        "cancel_stop": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        "cancel_confirm": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        "review": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        "set_wake_state": {"category": "controller", "enabled": True, "auth": "single_use_controller_grant", "task_scoped": True},
        # 独立终验（1 类）：单次可撤销 Codex 终验授权（含任务/原会话/Codex 绑定代次/主控代次/根代次/材料指纹）
        "accept_task": {"category": "acceptor", "enabled": True, "auth": "single_use_codex_acceptor_grant", "task_scoped": True},
        "accept_intent": {"category": "readonly", "enabled": True, "auth": "windows_acceptor_signer_sid", "task_scoped": True},
        "accept_ready": {"category": "readonly", "enabled": True, "auth": "windows_acceptor_signer_sid", "task_scoped": False},
        # 保留的受控协调器运行操作（4 类）：单次签名操作授权 + 角色/动作/任务作用域 + 提交前代次复核
        "poll": {"category": "coordinator_ops", "enabled": True, "auth": "single_use_coordinator_op_grant", "allowed_roles": ("live_controller", "scheduler"), "task_scoped": "optional"},
        "verify_delivery": {"category": "coordinator_ops", "enabled": True, "auth": "single_use_coordinator_op_grant", "allowed_roles": ("live_controller", "scheduler"), "task_scoped": True},
        "answer_message": {"category": "coordinator_ops", "enabled": True, "auth": "single_use_coordinator_op_grant", "allowed_roles": ("live_controller",), "task_scoped": True},
        "verify_message": {"category": "coordinator_ops", "enabled": True, "auth": "single_use_coordinator_op_grant", "allowed_roles": ("live_controller", "scheduler"), "task_scoped": True},
        # 关闭的原始共享管道操作（2 类）：无独立授权需求，执行端必须经受控 MCP 工具通道提交
        "handback": {"category": "disabled", "enabled": False, "auth": "disabled", "disabled_code": "raw_pipe_op_disabled", "reason": "执行端交回必须经受控 MCP submit_mcp_result 通道执行，禁止原始管道 handback"},
        "send_message": {"category": "disabled", "enabled": False, "auth": "disabled", "disabled_code": "raw_pipe_op_disabled", "reason": "跨端消息必须经受控 MCP send_mcp_message 通道执行，禁止原始管道 send_message"},
        # 只读状态查询（1 类，仅限管理员/服务 SID，脱敏输出不含跨端消息明文正文）
        "status": {"category": "readonly", "enabled": True, "auth": "admin_or_service_sid_redacted", "task_scoped": "optional"},
        "board_snapshot": {"category": "readonly", "enabled": True,
                           "auth": "registered_medium_desktop_public_snapshot", "task_scoped": False},
        "board_diff": {"category": "readonly", "enabled": True,
                       "auth": "registered_medium_desktop_sealed_diff", "task_scoped": True},
        "board_bakeoff_proposals": {"category": "readonly", "enabled": True,
                                    "auth": "registered_medium_desktop_bakeoff_proposals", "task_scoped": True},
        # 独立低权限原生验证（3 类）：仅限 TeamUpVerifier SID 读取 verifyMaterial 并在封存后归还结果
        "verify_take": {"category": "verifier", "enabled": True, "auth": "windows_verifier_sid", "task_scoped": True},
        "verify_status": {"category": "verifier", "enabled": True, "auth": "windows_verifier_sid", "task_scoped": False},
        "verify_finish": {"category": "verifier", "enabled": True, "auth": "windows_verifier_sid", "task_scoped": True},
    }

    @classmethod
    def coordinator_auth_matrix(cls) -> dict[str, dict[str, Any]]:
        """返回协调器完整授权矩阵的深拷贝快照（用于审计与验收证据）。"""
        return json.loads(json.dumps(cls.COORDINATOR_AUTH_MATRIX, ensure_ascii=False))

    def _verify_coordinator_op_grant(
        self,
        op: str,
        args: dict[str, Any],
        grant: Any,
    ) -> tuple[str, Any]:
        """对保留协调器运行操作（poll/verify_delivery/answer_message/verify_message）在任何副作用前鉴权，并返回事务内代次复核与 nonce 消费回调。"""
        from .admin_auth import verify_operation_grant

        dep, dep_err = self._load_deployment()
        if dep is None:
            raise DomainError(
                "deployment_config_missing",
                f"协调器运行操作 {op} 缺少可验证受控部署配置（{dep_err}），拒绝执行",
                exit_code=EXIT_BLOCKED,
            )
        if not isinstance(grant, dict):
            raise DomainError(
                "operation_grant_required",
                f"协调器操作 {op} 必须提供受控签发的单次操作授权",
                exit_code=EXIT_BLOCKED,
            )
        live_role, live_gen = self._read_live_control_state()
        if live_role != self._bound_control_role or live_gen != self._bound_control_gen:
            # 协调器守护进程同步到实时控制代次，防止移交后自身僵死；仍按最新 live_gen 严格校对 grant
            self.control_role = live_role
            self._bound_control_role = live_role
            self._bound_control_gen = live_gen
        entry = self.COORDINATOR_AUTH_MATRIX[op]
        allowed_roles: set[str] = set()
        for r in entry.get("allowed_roles") or ():
            allowed_roles.add(live_role if r == "live_controller" else str(r))
        grant_role = str(grant.get("role") or "").strip().lower()
        if not grant_role or grant_role not in allowed_roles:
            raise DomainError(
                "operation_grant_role_mismatch",
                f"操作 {op} 仅允许角色 {sorted(allowed_roles)}，拒绝角色 {grant_role or '<empty>'}",
                exit_code=EXIT_BLOCKED,
            )
        if op == "answer_message":
            req_from = str(args.get("from_role") or "").strip().lower()
            if req_from and req_from != live_role:
                raise DomainError(
                    "operation_grant_role_mismatch",
                    f"协调器管道 answer_message 仅允许当前主控 {live_role} 以自身身份答复，拒绝 from_role={req_from}",
                    exit_code=EXIT_BLOCKED,
                )
            req_actor = str(args.get("actor") or "").strip().lower()
            if req_actor and req_actor != live_role:
                raise DomainError(
                    "operation_grant_role_mismatch",
                    f"协调器管道 answer_message 拒绝非当前主控 actor={req_actor}",
                    exit_code=EXIT_BLOCKED,
                )
        task_scope_mode = entry.get("task_scoped")
        eff_task_id = str(args.get("task_id") or "").strip()
        if task_scope_mode is True:
            if not eff_task_id:
                raise DomainError(
                    "operation_grant_task_mismatch",
                    f"任务级协调器操作 {op} 必须显式指定目标 task_id",
                    exit_code=EXIT_BLOCKED,
                )
        if op in ("answer_message", "verify_message"):
            msg_id = str(args.get("msg_id") or args.get("message_id") or "").strip()
            if not msg_id:
                raise DomainError("message_not_found", f"操作 {op} 缺少 msg_id", exit_code=EXIT_USAGE)
            msg_row = self.store.row("messages", msg_id=msg_id) if self.store.db_path.exists() else None
            if msg_row and str(msg_row.get("task_id") or "") != eff_task_id:
                raise DomainError(
                    "operation_grant_task_mismatch",
                    f"消息 {msg_id} 属于任务 {msg_row.get('task_id')}，与请求任务 {eff_task_id} 不符",
                    exit_code=EXIT_BLOCKED,
                )
        expected_bgen: str | None = None
        if grant_role == live_role:
            b_row = self.binding(live_role) or {}
            if self.source == "real":
                code_b, msg_b = self._controller_binding_problem(live_role)
                if code_b:
                    raise DomainError("controller_binding_required", msg_b, exit_code=EXIT_BLOCKED)
            expected_bgen = str(b_row.get("generation") or "0")
        issuers_map = dep.get("trusted_issuers") or {}
        ok, code, msg = verify_operation_grant(
            grant,
            secret_lookup=lambda iid: str((issuers_map.get(iid) or {}).get("key_material") or ""),
            allowed_roles_lookup=lambda iid: list((issuers_map.get(iid) or {}).get("allowed_roles") or []),
            expected_role=grant_role,
            expected_action=op,
            expected_ledger_id=dep["ledger_instance_id"],
            expected_control_gen=live_gen,
            expected_binding_gen=expected_bgen,
            expected_task_id=eff_task_id if eff_task_id else "",
            forbid_task_id=(task_scope_mode == "optional" and not eff_task_id),
        )
        if not ok:
            raise DomainError(code, f"协调器操作授权校验失败（{op}）：{msg}", exit_code=EXIT_BLOCKED)
        nonce = str(grant.get("nonce") or "").strip()
        if nonce and self.store.db_path.exists():
            with self.store.connect() as c_ng:
                tbl = c_ng.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='consumed_grants'"
                ).fetchone()
                if tbl and c_ng.execute("SELECT 1 FROM consumed_grants WHERE nonce = ?", (nonce,)).fetchone():
                    raise DomainError("grant_replayed", f"协调器操作授权 nonce 已被消费，拒绝重放（{op}）", exit_code=EXIT_BLOCKED)
        state = {"consumed": False}

        def _check_state_in_tx(conn: sqlite3.Connection) -> None:
            self._ensure_control_tables(conn)
            got = conn.execute("SELECT control_role, generation FROM control_state WHERE id = 1").fetchone()
            tx_role = str(got[0]).strip().lower() if got else "codex"
            tx_gen = int(got[1]) if got else 1
            if tx_role != live_role or tx_gen != live_gen:
                raise DomainError(
                    "controller_stale",
                    f"执行或提交前检测到主控代次已变更（请求 {live_role}#g{live_gen}，账本 {tx_role}#g{tx_gen}），拒绝继续 {op}",
                    exit_code=EXIT_BLOCKED,
                )
            if grant_role == live_role and expected_bgen is not None:
                self._assert_binding_active_in_tx(conn, live_role, expected_bgen)

        def _consume_in_tx(conn: sqlite3.Connection) -> None:
            _check_state_in_tx(conn)
            if state["consumed"]:
                return
            if nonce:
                seen = conn.execute("SELECT 1 FROM consumed_grants WHERE nonce = ?", (nonce,)).fetchone()
                if seen:
                    raise DomainError("grant_replayed", f"协调器操作授权 nonce 已被消费（{op}）", exit_code=EXIT_BLOCKED)
                conn.execute(
                    "INSERT INTO consumed_grants(nonce, action, role, consumed_at) VALUES (?, ?, ?, ?)",
                    (nonce, op, grant_role, utcnow()),
                )
            state["consumed"] = True

        return grant_role, (_check_state_in_tx, _consume_in_tx, state)

    def _load_coordinator_mcp_tool(self, op: str, req: dict[str, Any], caller_token: Any,
                                   *, approval_setup: bool = False,
                                   kimiwork_internal: bool = False,
                                   codex_worker_internal: bool = False,
                                   zcode_worker_internal: bool = False,
                                   native_installed: bool = False) -> tuple[Any, str, dict[str, Any], str]:
        """在受保护协调器服务端权威加载本地 MCP 注册、分层核验 Windows 进程 SID/受信连接/逐调用 proof 与 roots 边界后执行 MCP 业务。"""
        from .admin_auth import PROTECTED_CONFIG_ANCHOR_SIDS, read_path_security_info, verify_protected_path
        from .mcp_server import EndpointError, ToolServer, load_endpoint

        # 严格顶层键白名单：严禁客户端在管道请求中夹带任何额外字段（包括任意大小写/驼峰变体覆盖证明源、会话、工作区或授权根）
        extra_keys = sorted(set(req.keys()) - self._ALLOWED_MCP_PIPE_KEYS)
        if extra_keys:
            raise DomainError(
                "untrusted_proof_source",
                f"禁止客户端通过管道传递非白名单字段覆盖受保护服务端配置：{','.join(extra_keys)}",
                exit_code=EXIT_BLOCKED,
            )
        endpoint_id = str(req.get("endpoint_id") or "").strip()
        runtime = self._manual_runtime_for(endpoint_id) if kimiwork_internal else None
        expected_host = (
            endpoint_id if runtime
            else "" if kimiwork_internal
            else "opencode" if endpoint_id == "opencode" and self._opencode_enabled()
            else "zcode" if zcode_worker_internal and approval_setup and endpoint_id == "zcode"
            and self._zcode_registered()
            else "codex" if codex_worker_internal and approval_setup and endpoint_id == "codex"
            and self._production_mode and "codex" in getattr(self, "_headless_runner_roles", ())
            else "dsh"
        )
        if kimiwork_internal and runtime is None:
            raise DomainError("approval_endpoint_disabled", "原会话钩子受保护端点未启用", exit_code=EXIT_BLOCKED)
        if (self._approval_queue is not None or endpoint_id == "zcode") and endpoint_id != expected_host:
            raise DomainError("approval_endpoint_disabled", "当前受保护部署未登记该审批端点", exit_code=EXIT_BLOCKED)
        if not endpoint_id or "/" in endpoint_id or "\\" in endpoint_id or ".." in endpoint_id:
            raise DomainError(
                "endpoint_id_required",
                "协调器 MCP 管道请求必须提供合法的受保护本地注册 endpoint_id",
                exit_code=EXIT_BLOCKED,
            )
        tool_name = str(req.get("tool_name") or "").strip()
        tool_args = req.get("tool_args")
        if not isinstance(tool_args, dict):
            raise DomainError("bad_mcp_args", "协调器 MCP 请求缺少合法 tool_args", exit_code=EXIT_USAGE)
        connection_id = str(req.get("connection_id") or "").strip()
        cfg_dir = getattr(self.adapters, "config_dir", None)
        if not cfg_dir:
            raise DomainError("config_dir_missing", "协调器缺少受保护 config_dir，无法权威加载 MCP 注册", exit_code=EXIT_BLOCKED)
        cfg_path = Path(cfg_dir)
        ep_file = cfg_path / "mcp" / f"{endpoint_id}.json"
        for check_p in (cfg_path, cfg_path / "mcp", ep_file):
            if os.path.lexists(str(check_p)):
                pinfo = read_path_security_info(check_p)
                if pinfo["isReparse"] or pinfo["reparseAncestors"]:
                    raise DomainError(
                        "untrusted_proof_source",
                        f"受保护 MCP 注册路径含联接/重解析点，拒绝信任：{check_p.name}",
                        exit_code=EXIT_BLOCKED,
                    )
        dep, dep_err = self._load_deployment()
        if self.source == "real" and not self._approval_deployment_matches(dep):
            raise DomainError("approval_unavailable", "审批部署变更后须重新审核启动", exit_code=EXIT_BLOCKED)
        if self._medium_dsh_sid:
            from .admin_auth import verify_medium_dsh_layout
            if not verify_medium_dsh_layout(dep, self._deployment_config_path, self.root):
                raise DomainError("approval_private_acl_unverified", "DSH 私有部署 ACL 已变化", exit_code=EXIT_BLOCKED)
        if self.source == "real" and dep is None:
            raise DomainError(
                "deployment_config_missing",
                f"真实模式协调器 MCP 入口缺少可验证部署配置（{dep_err}），拒绝执行",
                exit_code=EXIT_BLOCKED,
            )

        def _assert_protected_file_owner(target_p: Path, label: str) -> None:
            if os.name != "nt" or not target_p.exists():
                return
            anchor = (
                set(self._trusted_config_owners)
                if self._trusted_config_owners is not None
                else set(PROTECTED_CONFIG_ANCHOR_SIDS)
            )
            explicit_dep = set((dep or {}).get("protected_config_owner_sids") or [])
            must_check = (
                self._trusted_config_owners is not None
                or bool(explicit_dep)
                or self._service_token is None
            )
            if not must_check:
                return
            allowed_owners = (anchor & explicit_dep) if explicit_dep else anchor
            sec = read_path_security_info(target_p)
            if not allowed_owners or not sec.get("ownerSid") or sec["ownerSid"] not in allowed_owners:
                raise DomainError(
                    "untrusted_proof_source",
                    f"{label}所有者不在受保护系统归属锚点内，拒绝信任",
                    exit_code=EXIT_BLOCKED,
                )

        if dep is not None and ep_file.exists():
            _assert_protected_file_owner(ep_file, "MCP 注册文件")
            if self.source == "real" and (
                self._approval_queue is not None
                or (self._trusted_config_owners is None and self._service_token is None)
            ):
                registered = (ep_file,) if not self._medium_dsh_sid else (ep_file.parent, ep_file)
                if not all(verify_protected_path(
                    path, service_sid=dep["service_sid"], private=bool(self._medium_dsh_sid),
                    exact_trust=bool(self._medium_dsh_sid),
                ) for path in registered):
                    raise DomainError("untrusted_proof_source", "MCP 注册未通过 Windows ACL 验证", exit_code=EXIT_BLOCKED)
        op_to_tool = {
            "list_mcp_tasks": "trisession_list_tasks",
            "claim_mcp_task": "trisession_claim_task",
            "submit_mcp_result": "trisession_submit_result",
            "send_mcp_message": "trisession_send_message",
            "read_mcp_inbox": "trisession_read_inbox",
        }
        expected_tool = op_to_tool.get(op, "")
        if not expected_tool or (tool_name and tool_name != expected_tool):
            raise DomainError("unknown_coordinator_op", f"非法的 MCP 协调器工具映射：{op}/{tool_name}", exit_code=EXIT_BLOCKED)
        try:
            endpoint_cfg = load_endpoint(cfg_path, endpoint_id, require_session_id=(self.source == "real"))
        except EndpointError as exc:
            raise DomainError(exc.code, str(exc), exit_code=EXIT_BLOCKED) from exc
        if endpoint_id == "zcode":
            from .headless_coordinator import zcode_endpoint

            if {key: value for key, value in endpoint_cfg.items() if key != "_configDir"} != zcode_endpoint(
                    dep, self._headless_zcode_pin):
                raise DomainError("mcp_binding_unverified", "Z-Code CLI 端点登记已变化", exit_code=EXIT_BLOCKED)
        # 分层核验 1：Windows 进程身份层（校验管道模拟令牌 SID 是否在受保护允许列表内）
        caller_sid = str(getattr(caller_token, "user_sid", "") or "").strip() if caller_token is not None else ""
        ep_allowed_sids = [str(s).strip() for s in (endpoint_cfg.get("allowedClientSids") or []) if str(s).strip()]
        if self._approval_queue is not None:
            from .approval import require_client_token, require_medium_dsh

            ordinary = set((dep or {}).get("allowed_mcp_client_sids") or [])
            reserved = {(dep or {}).get("service_sid"), (dep or {}).get("acceptor_client_sid")}
            if self._approval_desktop_mode != "same_desktop_high":
                reserved.add(self._approval_sid)
            if not self._medium_dsh_sid:
                reserved.update((dep or {}).get("allowed_admin_sids") or [])
            if (len(ep_allowed_sids) != 1 or ep_allowed_sids[0] not in ordinary
                    or ep_allowed_sids[0] in reserved or endpoint_cfg.get("hostType") != expected_host
                    or (expected_host == "opencode" and not self._opencode_matches({
                        "session_id": endpoint_cfg.get("sessionId"),
                        "host_version": self._opencode_pilot["host_version"],
                        "host": endpoint_cfg.get("host"),
                        "harness": endpoint_cfg.get("hostType"),
                    }))
                    or (self._medium_dsh_sid and ep_allowed_sids[0] != self._medium_dsh_sid)):
                raise DomainError("approval_endpoint_untrusted", "试点须固定 DSH 和一个专用端点 SID",
                                  exit_code=EXIT_BLOCKED)
            if not approval_setup:
                if self._medium_dsh_sid:
                    require_medium_dsh(caller_token, self._medium_dsh_sid, self._current_desktop_session(),
                                       no_ui_access=self._approval_desktop_mode == "same_desktop_high")
                else:
                    require_client_token(caller_token, ep_allowed_sids[0])
        if not ep_allowed_sids and dep is not None:
            cand_sids: list[str] = []
            for s in list(dep.get("allowed_mcp_client_sids") or []) + list(dep.get("allowed_admin_sids") or []):
                st = str(s).strip()
                if st and st not in cand_sids:
                    cand_sids.append(st)
            svc_s = str(dep.get("service_sid") or "").strip()
            if svc_s and svc_s not in cand_sids:
                cand_sids.append(svc_s)
            ep_allowed_sids = cand_sids
        if not approval_setup and ep_allowed_sids and caller_token is not None:
            if not caller_sid or caller_sid not in ep_allowed_sids:
                raise DomainError(
                    "mcp_client_sid_denied",
                    f"管道调用进程 Windows SID 不在端点 {endpoint_id} 授权客户端白名单内",
                    exit_code=EXIT_BLOCKED,
                )
        elif self.source == "real" and caller_token is None and ep_allowed_sids:
            raise DomainError(
                "mcp_client_sid_denied",
                "真实模式协调器 MCP 入口缺少经过 OS 管道模拟的客户端进程身份",
                exit_code=EXIT_BLOCKED,
            )
        # 服务端权威决定 proof_db 与 expected_conv_digest（只信任受保护本地注册，绝不信任客户端传参）
        raw_proof_db = str(endpoint_cfg.get("proofDb") or "").strip()
        server_proof_db: Path | None = None
        if raw_proof_db:
            p_cand = Path(raw_proof_db)
            if not p_cand.is_absolute():
                p_cand = cfg_path / p_cand
            if self._medium_dsh_sid:
                trusted_roots = (self.root.absolute(), Path(dep["protected_config_root_raw"]))
                candidates = [root for root in trusted_roots if p_cand != root and p_cand.is_relative_to(root)]
                if not candidates or ".." in p_cand.parts:
                    raise DomainError("untrusted_proof_source", "审批证明库必须在受控私有根内", exit_code=EXIT_BLOCKED)
                proof_root = max(candidates, key=lambda root: len(root.parts))
                cursor = p_cand.parent
                while cursor != proof_root:
                    if not verify_protected_path(cursor, service_sid=dep["service_sid"], private=True,
                                                 exact_trust=True):
                        raise DomainError("untrusted_proof_source", "证明库祖先 ACL 不符合私有主体白名单",
                                          exit_code=EXIT_BLOCKED)
                    cursor = cursor.parent
            for cp in (p_cand.parent, p_cand):
                if os.path.lexists(str(cp)):
                    pinfo = read_path_security_info(cp)
                    if pinfo["isReparse"] or pinfo["reparseAncestors"]:
                        raise DomainError(
                            "untrusted_proof_source",
                            "服务端登记的证明库路径含联接/重解析点，拒绝信任",
                            exit_code=EXIT_BLOCKED,
                        )
            if dep is not None and p_cand.exists():
                _assert_protected_file_owner(p_cand, "受保护服务端证明库")
                if self.source == "real" and (
                    self._approval_queue is not None
                    or (self._trusted_config_owners is None and self._service_token is None)
                ):
                    for item in (p_cand.parent, p_cand, *(Path(str(p_cand) + suffix) for suffix in ("-journal", "-wal", "-shm"))):
                        if os.path.lexists(str(item)) and not verify_protected_path(
                            item, service_sid=dep["service_sid"], private=True, exact_trust=bool(self._medium_dsh_sid),
                        ):
                            raise DomainError("untrusted_proof_source", "证明存储未通过 Windows ACL 验证", exit_code=EXIT_BLOCKED)
            server_proof_db = p_cand
        if self.source == "real" and (server_proof_db is None or not server_proof_db.is_file()):
            raise DomainError(
                "untrusted_proof_source",
                f"受保护端点注册 {endpoint_id} 未配置有效的服务端 proofDb，拒绝使用客户端自报证明源",
                exit_code=EXIT_BLOCKED,
            )
        server_conv_digest = str(endpoint_cfg.get("expectedConvDigest") or "").strip().lower()
        if server_proof_db is not None and not server_conv_digest:
            sid_cfg = str(endpoint_cfg.get("sessionId") or "").strip()
            if sid_cfg:
                server_conv_digest = hashlib.sha256(sid_cfg.encode("utf-8")).hexdigest()[:12]
        if server_proof_db is not None and not server_conv_digest:
            raise DomainError(
                "untrusted_proof_source",
                f"受保护端点注册 {endpoint_id} 缺少可核验的原会话摘要（expectedConvDigest/sessionId）",
                exit_code=EXIT_BLOCKED,
            )
        try:
            srv = ToolServer(
                self.root,
                cfg_path,
                endpoint_id,
                source=self.source,
                mode="native" if self.source == "real" else "synthetic",
                expected_session_id=str(endpoint_cfg.get("sessionId") or "") if self.source == "real" else "",
                expected_workspace=str(endpoint_cfg.get("workspace") or "") if self.source == "real" else "",
                proof_db=server_proof_db,
                expected_conv_digest=server_conv_digest,
                _coordinator_service=self,
                _caller_token=caller_token,
                _kimiwork_runtime=runtime,
                _codex_worker_internal=codex_worker_internal,
                _zcode_worker_internal=zcode_worker_internal,
            )
        except EndpointError as exc:
            raise DomainError(exc.code, str(exc), exit_code=EXIT_BLOCKED) from exc
        dsh_rebind = endpoint_id == "dsh" and (dep or {}).get("dsh_session_sha256")
        if ((runtime or endpoint_id == "opencode" or dsh_rebind) and dep and dep.get("production_mode") is True
                and not native_installed):
            from .shared_rebind import _configured_sha, effective_session_sha

            binding = self.binding(endpoint_id)
            installed = srv.endpoint.get("sessionId") or ""
            pin = hashlib.sha256(installed.encode("utf-8")).hexdigest()
            effective = effective_session_sha(self, dep, endpoint_id, binding)
            if pin != _configured_sha(dep, endpoint_id) or not effective:
                raise DomainError("mcp_binding_unverified", "端点会话登记或换绑记录不符", exit_code=EXIT_BLOCKED)
            if effective != pin:
                srv.endpoint["sessionId"] = srv.expected_session_id = binding["session_id"]
                srv.endpoint["expectedConvDigest"] = srv.expected_conv_digest = effective[:12]
        return srv, expected_tool, tool_args, connection_id

    def _handle_coordinator_mcp_tool(self, op: str, req: dict[str, Any], caller_token: Any = None) -> dict[str, Any]:
        srv, expected_tool, tool_args, connection_id = self._load_coordinator_mcp_tool(op, req, caller_token)
        result = srv.call(
            expected_tool, tool_args, connection_id=connection_id,
            connection_proof=req.get("connection_proof", ""),
            proof_nonce=req.get("proof_nonce", ""), approval_request_id=req.get("approval_request_id", ""),
        )
        if result.get("isError"):
            meta = result.get("_meta") or {}
            text_err = ""
            content = result.get("content") or []
            if content and isinstance(content[0], dict):
                text_err = str(content[0].get("text") or "")
            return {
                "ok": False,
                "code": str(meta.get("errorCode") or "mcp_tool_error"),
                "error": text_err or str(meta.get("errorCode") or "mcp_tool_error"),
                "mcp_result": result,
            }
        return {"ok": True, "mcp_result": result, **(result.get("structuredContent") or {})}

    def _approval_deployment_matches(self, deployment: dict[str, Any] | None) -> bool:
        deployment = deployment or {}
        return (str(deployment.get("approval_client_sid") or "") == self._approval_sid
                and deployment.get("approval_desktop_mode", "separate_session") == self._approval_desktop_mode
                and str(deployment.get("dsh_medium_client_sid") or "") == self._medium_dsh_sid
                and deployment.get("dsh_windows_session_id") == self._medium_dsh_session
                and (deployment.get("production_mode") is True) == getattr(self, "_production_mode", False)
                and (deployment.get("production_task_preauth") is True) == getattr(self, "_production_task_preauth", False)
                and deployment.get("opencode_pilot") == getattr(self, "_opencode_pilot", None)
                and (deployment.get("shared_ledger_test") is True) == getattr(self, "_shared_ledger_test", False)
                and (not getattr(self, "_shared_ledger_test", False)
                     or deployment.get("shared_targets_sha256") == getattr(self, "_shared_targets_sha256", ""))
                and deployment.get("dsh_session_sha256", "") == getattr(self, "_dsh_session_sha256", "")
                and (not getattr(self, "_shared_ledger_test", False) or tuple(deployment.get(k) for k in (
                    "deployment_id", "ledger_instance_id", "service_sid", "acceptor_client_sid")) == self._shared_identity)
                and (self._kimiwork_runtime is None or self._kimiwork_runtime.matches_deployment(deployment))
                and (not getattr(self, "_shared_ledger_test", False) or (
                    self._manual_runtimes.keys() == {"kimiwork", "kimicode", "antigravity"}
                    and all(r.matches_deployment(deployment) for r in self._manual_runtimes.values()))))

    def _verify_shared_live_binding(self, role: str, endpoint: dict[str, Any], *, method: str,
                                    readback: bool = False) -> dict[str, Any]:
        """Accept scoped live evidence for an initial verification or installed binding refresh."""
        from .admin_auth import sign_operation_grant

        methods = {'dsh': 'tls13-pinned-dsh-health', 'opencode': 'protected-opencode-health-callback',
                   'kimiwork': 'protected-original-session-hook', 'kimicode': 'protected-original-session-hook',
                   'antigravity': 'protected-original-session-hook'}
        hosts = {'dsh': 'dsh-desktop', 'opencode': 'opencode-desktop', 'kimiwork': 'kimi-work-desktop',
                 'kimicode': 'kimi-code-desktop', 'antigravity': 'antigravity-desktop'}
        headless = (method == 'protected-desktop-cli-broker' and self._production_mode
                    and role in getattr(self, '_headless_runner_roles', ()))
        codex_worker = headless and role == 'codex'
        zcode_worker = headless and role == 'zcode' and self._zcode_registered()
        if zcode_worker:
            methods['zcode'] = method
            hosts['zcode'] = 'zcode-cli'
        if codex_worker:
            methods['codex'] = method
            hosts['codex'] = 'codex-desktop'
        if (not self._shared_ledger_test or self.source != 'real' or role not in methods
                or (not headless and methods[role] != method) or not isinstance(endpoint, dict)):
            raise DomainError('mcp_binding_unverified', '实时绑定核验入口不可用', exit_code=EXIT_BLOCKED)
        with self.store.lock(), self.op_lock:
            deployment, _ = self._load_deployment()
            if not self._approval_deployment_matches(deployment):
                raise DomainError('approval_unavailable', '共享试点配置已变化', exit_code=EXIT_BLOCKED)
            binding = self.binding(role) or {}
            verified = str(binding.get('verified') or '')
            refresh = getattr(self, '_production_mode', False) and verified == '1' and not readback
            if readback and str(binding.get('verified') or '') != '1':
                raise DomainError('mcp_binding_unverified', '只读回执要求已验证绑定', exit_code=EXIT_BLOCKED)
            active_attempts = (any(int(branch.get('current_attempt') or 0) != 0
                                   for branch in self.store.rows('branches', session_key=role))
                               or bool(self.store.rows('attempts', role=role)))
            if codex_worker and verified == '0' and active_attempts:
                # A controller can have completed summary-only tasks before the
                # first worker heartbeat. Do not treat archived summaries as live work.
                with self.store.connect() as db:
                    unfinished = db.execute(
                        "SELECT 1 FROM branches b LEFT JOIN tasks t ON t.task_id=b.task_id "
                        "WHERE b.session_key=? AND CAST(b.current_attempt AS INTEGER)>0 "
                        f"AND (t.status IS NULL OR t.status NOT IN {TERMINAL_TASK_STATES}) LIMIT 1", (role,),
                    ).fetchone()
                active_attempts = bool(unfinished or self._unconfirmed_write_locks(binding_session_key=role))
            if (endpoint.get('endpointId') != role or endpoint.get('hostType') != role
                    or endpoint.get('sessionKey') != role or binding.get('harness') != role
                    or binding.get('host') != hosts[role]
                    or binding.get('transport') != ('self' if codex_worker else 'mcp-claim')
                    or binding.get('revoked_at') or not binding.get('generation')
                    or any(str(binding.get(k) or '') != str(endpoint.get(ek) or '') or not binding.get(k)
                           for k, ek in (('host', 'host'), ('session_id', 'sessionId'),
                                         ('account', 'account'), ('workspace', 'workspace')))
                    or (active_attempts and not (readback or refresh))):
                raise DomainError('mcp_binding_unverified', '绑定身份已变化或已有尝试', exit_code=EXIT_BLOCKED)
            expires = parse_timestamp(str(binding.get('valid_until') or ''))
            if expires is not None and datetime.now(timezone.utc) > expires:
                raise DomainError('mcp_binding_expired', '绑定已过期', exit_code=EXIT_BLOCKED)
            cfg = (deployment.get('opencode_pilot') if role == 'opencode'
                   else deployment.get(role + '_manual') if role != 'dsh' else None)
            if codex_worker:
                acceptor = deployment['trusted_issuers'].get('codex-independent', {})
                host, session = canonical_identity(binding['host'], binding['session_id'])
                if (self._controller_binding_problem('codex')[0]
                        or digest({'host': host, 'session_id': session}) != acceptor.get('acceptor_session_sha256')):
                    raise DomainError('mcp_binding_unverified', '主控会话与登记摘要不符', exit_code=EXIT_BLOCKED)
            elif zcode_worker:
                from .headless_coordinator import zcode_endpoint

                registered = zcode_endpoint(deployment, self._headless_zcode_pin)
                if ({key: value for key, value in endpoint.items() if key != "_configDir"} != registered
                        or binding.get("host_version") != self._headless_zcode_pin["version"]):
                    raise DomainError('mcp_binding_unverified', 'Z-Code CLI 登记与固定版本不符', exit_code=EXIT_BLOCKED)
            elif role != "dsh" and deployment.get("production_mode") is True:
                from .shared_rebind import effective_session_sha

                session_sha = effective_session_sha(self, deployment, role, binding)
            else:
                session_sha = cfg.get("session_sha256") if isinstance(cfg, dict) else None
            if role != 'dsh' and not (codex_worker or zcode_worker) and (not isinstance(cfg, dict)
                    or cfg.get('host_version') != binding.get('host_version')
                    or session_sha != hashlib.sha256(binding['session_id'].encode('utf-8')).hexdigest()):
                raise DomainError('mcp_binding_unverified', '宿主版本或会话摘要不一致', exit_code=EXIT_BLOCKED)
            if role == 'dsh' and binding.get('host_version') != '0.2.2-rc.5':
                raise DomainError('mcp_binding_unverified', 'DSH 版本不匹配', exit_code=EXIT_BLOCKED)
            if json.loads(binding.get('affected_json') or '[]') or binding.get('blocked_reason'):
                raise DomainError('mcp_binding_unverified', '绑定存在待处理变更', exit_code=EXIT_BLOCKED)
            if verified == '1' and not refresh:
                return {'ok': True, 'state': 'binding_verified', 'endpoint': role, 'hostCompletion': 'not_verified'}
            if verified != '0' and not refresh:
                raise DomainError('mcp_binding_unverified', '绑定状态无效', exit_code=EXIT_BLOCKED)
            issuer = (deployment.get('trusted_issuers') or {}).get('shared-setup') or {}
            secret = issuer.get('key_material')
            if (not isinstance(secret, str) or not secret or
                    hashlib.sha256(secret.encode()).hexdigest() != issuer.get('fingerprint_sha256')):
                raise DomainError('approval_unavailable', '共享签发配置无效', exit_code=EXIT_BLOCKED)
            live_role, generation = self._read_live_control_state()
            if live_role not in self.ALLOWED_CONTROLLERS or self._shared_setup_active or self._active_operation_grant is not None:
                raise DomainError('shared_setup_scope_denied', '实时绑定核验无法进入受控作用域', exit_code=EXIT_BLOCKED)
            grant = sign_operation_grant(secret=secret, issuer_id='shared-setup', role=live_role, action='bind',
                                         ledger_id=deployment['ledger_instance_id'], deployment_id=deployment['deployment_id'],
                                         control_generation=generation,
                                         binding_generation=str((self.binding(live_role) or {}).get('generation') or '0'))
            evidence = {'method': method, 'checked_at': utcnow(), 'host_version': binding['host_version'],
                        'host': binding['host'], 'session_id': binding['session_id'],
                        'verificationStage': 'scoped_callback', 'hostCompletion': 'not_verified'}
            self._shared_setup_active = True
            self.set_operation_grant(grant)
            try:
                if codex_worker and live_role != 'codex':
                    # A worker heartbeat proves availability of the enrolled self binding.
                    # Keep identity, lifecycle, generation and independent signer material frozen.
                    refreshed = dict(binding, verified='1', verified_at=evidence['checked_at'],
                                     evidence_json=canonical(evidence))
                    def same_enrolled_binding(conn):
                        row = conn.execute("SELECT * FROM bindings WHERE role='codex'").fetchone()
                        if not row or dict(row) != binding:
                            raise DomainError('mcp_binding_stale', 'Codex 绑定已变化', exit_code=EXIT_BLOCKED)
                        self._assert_binding_active_in_tx(conn, 'codex', str(binding['generation']))
                    self._record('binding.updated', rows={'bindings': refreshed}, role='codex', actor=live_role,
                                 check_controller=True, extra_tx=same_enrolled_binding)
                    result = {'binding': refreshed}
                else:
                    result = self.bind(role=role, harness=binding['harness'], host=binding['host'],
                        session_id=binding['session_id'], title=binding.get('title') or '', account=binding['account'],
                        workspace=binding['workspace'], host_version=binding['host_version'], transport=binding['transport'],
                        evidence=evidence, verified=True, evidence_path=binding.get('evidence_path') or '',
                        capabilities=json.loads(binding.get('capabilities_json') or '[]'),
                        manifest_hash=binding.get('manifest_hash') or '', valid_until=binding.get('valid_until') or '', actor=live_role)
            finally:
                self.set_operation_grant(None)
                self._shared_setup_active = False
            row = result.get('binding') or {}
            if row.get('verified') != '1' or str(row.get('generation')) != str(binding['generation']):
                raise DomainError('mcp_binding_unverified', '实时绑定核验未保持原代次', exit_code=EXIT_BLOCKED)
            return {'ok': True, 'state': 'binding_verified', 'endpoint': role, 'hostCompletion': 'not_verified'}

    @staticmethod
    def _shared_codex_summary_root(deployment: dict[str, Any]) -> Path:
        from .admin_auth import verify_protected_path

        directory = Path(deployment['state_root']) / 'codex-summary'
        if not verify_protected_path(directory, service_sid=deployment['service_sid'], private=True, exact_trust=True):
            raise DomainError('summary_root_unverified', '隔离汇总目录未通过保护校验', exit_code=EXIT_BLOCKED)
        return directory

    def _committed_pool(self, task_id: str, *, conn=None) -> bool:
        from .shared_task_start import approved_card

        if not self._production_mode or not task_id:
            return False
        if conn is None:
            with self.store.connect() as read_conn:
                return self._committed_pool(task_id, conn=read_conn)
        card = approved_card(conn, task_id)
        return bool(card and "cards" in card["draft"])

    def _committed_lead(self, task_id: str) -> str:
        from .shared_task_start import approved_card

        if self._production_mode and task_id:
            with self.store.connect() as conn:
                card = approved_card(conn, task_id)
                if card:
                    return card['draft'].get('leadRole', 'codex')
        return 'codex'

    def _shared_codex_handback(self, task_id: str, attempt_no: int, step_id: str,
                               deployment: dict[str, Any]) -> dict[str, Any]:
        """Aggregate the selected executors' reviewed handbacks."""
        if (not re.fullmatch(r'T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}', task_id)
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,96}', step_id)):
            raise DomainError('bad_handback', '汇总任务或步骤标识无效', exit_code=EXIT_USAGE)
        lead = self._committed_lead(task_id)
        own = self.branch(task_id, lead)
        own_attempt = self.attempt(task_id, lead, attempt_no)
        binding = self.binding(own.get('session_key') or lead) or {}
        if (int(own.get('current_attempt') or 0) != attempt_no or own_attempt.get('state') not in ('delivered', 'claimed')
                or self._controller_binding_problem(lead)[0] or not self._same_attempt_target(own_attempt, binding)):
            raise DomainError('stale_attempt', '主控当前尝试或绑定不可交回', exit_code=EXIT_BLOCKED)
        parts = []
        for role in self.participants(task_id):
            if role == lead:
                continue
            branch = self.branch(task_id, role)
            if branch.get('write_scope') == 'scope:readonly':
                continue
            if (branch.get('status'), branch.get('review_state'), branch.get('handback_state')) != ('reviewed', 'accepted', 'final'):
                raise DomainError('branches_not_accepted', '所选执行端尚未完成评审', exit_code=EXIT_BLOCKED)
            number = int(branch.get('current_attempt') or 0)
            attempt = self.attempt(task_id, role, number)
            hb = self._latest_receipt(task_id, role, 'handback', 'accepted')
            review = self._latest_receipt(task_id, role, 'review', 'accepted')
            if (not hb or not review or str(hb.get('attempt_no')) != str(number)
                    or str(review.get('attempt_no')) != str(number)
                    or review.get('handback_id') != hb.get('receipt_id') or attempt.get('state') != 'handed_back'):
                raise DomainError('branches_not_accepted', '执行端交回和评审不匹配', exit_code=EXIT_BLOCKED)
            self._assert_pinned_worktree(attempt, hb)
            if self._historical_digest_gaps(hb) or self._historical_artifact_gaps(hb):
                raise DomainError('needs_verification', '执行端历史证据或工件待核', exit_code=EXIT_BLOCKED)
            meta, artifacts = json.loads(attempt.get('worktree_json') or '{}'), json.loads(hb.get('artifacts_json') or '[]')
            if (not isinstance(meta, dict) or not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', str(meta.get('commit') or ''))
                    or not isinstance(artifacts, list) or len(artifacts) != 1 or not isinstance(artifacts[0], dict)
                    or not re.fullmatch(r'[a-f0-9]{64}', str(artifacts[0].get('sha256') or ''))):
                raise DomainError('needs_verification', '执行端提交或工件摘要无效', exit_code=EXIT_BLOCKED)
            parts.append({'role': role, 'attempt': number, 'handback': hb['receipt_id'],
                          'review': review['receipt_id'], 'commit': meta['commit'],
                          'artifact_sha256': artifacts[0]['sha256']})
        summary = {'task_id': task_id, 'origin': f'coordinator_aggregate_not_{lead}_session', 'branches': parts}
        assertions = [{'name': 'selected_handbacks_reviewed', 'passed': True}]
        if self._production_mode:
            from .dispatch_pool import final_material
            from .shared_task_start import approved_card

            with self.store.connect() as conn:
                conn.execute("BEGIN")
                card = approved_card(conn, task_id)
                if card and "cards" in card["draft"]:
                    summary["poolFinal"] = final_material(conn, task_id, card["draft"])
                    assertions.append({"name": "pool_digest_" + digest(summary["poolFinal"]), "passed": True})
        body = canonical(summary).encode('utf-8')
        directory = self._shared_codex_summary_root(deployment)
        self._assert_frozen_workspace_identity(own_attempt, str(directory))
        path = directory / (task_id + '-' + step_id + '.json')
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        with os.fdopen(fd, 'wb') as out:
            out.write(body)
            out.flush()
            os.fsync(out.fileno())
        checksum = hashlib.sha256(body).hexdigest()
        return self.handback(task_id=task_id, role=lead, attempt_no=attempt_no, handback_state='final',
                             summary='协调器汇总已评审交回：' + ', '.join(part['role'] for part in parts), run_no=1,
                             assertions=assertions,
                             evidence=[{'name': 'coordinator_summary', 'path': str(path), 'sha256': checksum}],
                             artifacts=[{'name': 'coordinator_summary', 'path': str(path), 'sha256': checksum}],
                             authorized_roots=[str(directory)], actor='coordinator')

    def _execute_shared_pilot_step(self, req: dict[str, Any], deployment: dict[str, Any]) -> dict[str, Any]:
        """High-only isolated pilot operation; an unknown result is never resent."""
        from .admin_auth import sign_operation_grant, canonical_json
        from . import shared_pilot_steps as steps

        if set(req) != {'op', 'step_id', 'task_id', 'action', 'payload'} or not isinstance(req.get('payload'), dict):
            return {'ok': False, 'code': 'approval_bad_request'}
        action, task_id, step_id = req.get('action'), req.get('task_id'), req.get('step_id')
        payload = json.loads(canonical(req['payload']))
        production_challenge = self._production_mode and action == 'issue_binding_challenge'
        if isinstance(step_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,96}', step_id):
            with self.store.connect() as conn:
                table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_pilot_steps'").fetchone()
                row = conn.execute('SELECT task_id,action,args_sha256,state,result_json FROM shared_pilot_steps WHERE step_id=?',
                                   (step_id,)).fetchone() if table else None
                fingerprint = hashlib.sha256(canonical_json({'task_id': task_id, 'action': action,
                                                               'args': payload}).encode('utf-8')).hexdigest()
                if row:
                    if tuple(row[:3]) != (task_id, action, fingerprint):
                        return {'ok': False, 'code': 'step_args_changed'}
                    return {'ok': row[3] == 'committed', 'state': row[3], 'stepId': step_id,
                            'result': json.loads(row[4])}
        if action == 'discover_task':
            valid = payload == {} and task_id == ''
        elif action == 'task_status':
            valid = payload == {}
        elif action == 'binding_status':
            valid = set(payload) == {'role'} and payload['role'] in ('dsh', 'opencode', 'kimiwork', 'kimicode', 'antigravity')
        elif action == 'issue_binding_challenge':
            valid = set(payload) == {'role'} and payload['role'] in ('kimiwork', 'kimicode', 'antigravity')
        elif action in ('register_opencode', 'register_dsh'):
            valid = (set(payload) == {'connection_id', 'credential_sha'}
                     and isinstance(payload.get('connection_id'), str)
                     and re.fullmatch((r'OC-' if action == 'register_opencode' else r'DSH-') + r'[a-f0-9]{24}', payload['connection_id']) is not None
                     and isinstance(payload.get('credential_sha'), str)
                     and re.fullmatch(r'[a-f0-9]{64}', payload['credential_sha']) is not None)
        elif action == 'verify_binding':
            valid = payload == {'role': 'dsh'}
        elif action == 'verify_delivery':
            valid = set(payload) == {'role'} and payload.get('role') in ('dsh', 'opencode')
        elif action == 'confirm_plan':
            valid = (set(payload) <= {'expected_version', 'expected_digest'} and bool(payload)
                     and ('expected_version' not in payload or type(payload['expected_version']) is int)
                     and ('expected_digest' not in payload or isinstance(payload['expected_digest'], str)))
        elif action == 'dispatch':
            roles = payload.get('roles')
            valid = isinstance(roles, list) and len(roles) == 1 and isinstance(roles[0], str)
            if valid and roles[0] in self.ALLOWED_CONTROLLERS and 'isolated_retry' not in payload:
                valid = set(payload) == {'roles'}
            elif valid:
                spec = payload.get('isolated_retry')
                if not isinstance(spec, dict):
                    return {'ok': False, 'code': 'worktree_dispatch_not_ready'}
                manual = roles[0] in ('kimiwork', 'kimicode', 'antigravity')
                headless_native = not manual and roles[0] in getattr(self, '_headless_runner_roles', ())
                required = {'expected_attempt', 'base'} | ({'manual_wake'} if manual else set())
                zcode = roles[0] == 'zcode'
                valid = ((roles[0] in ('codex', 'dsh', 'opencode', 'kimiwork', 'kimicode', 'antigravity')
                          or (zcode and self._zcode_registered() and spec.get('manual_wake') is True))
                         and set(payload) == {'roles', 'isolated_retry'} and isinstance(spec, dict)
                         and (set(spec) == required or (headless_native and set(spec) == {'expected_attempt', 'base', 'manual_wake'}))
                         and type(spec.get('expected_attempt')) is int
                         and spec['expected_attempt'] == 0 and isinstance(spec.get('base'), str)
                         and re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', spec['base']) is not None
                         and ((spec.get('manual_wake') is True) if 'manual_wake' in spec else not manual))
        elif action == 'review':
            valid = (set(payload) <= {'role', 'decision', 'note', 'attempt_no', 'handback_id'}
                     and {'role', 'decision', 'attempt_no', 'handback_id'} <= set(payload)
                     and (payload['role'] in ('codex', 'dsh', 'kimiwork', 'kimicode', 'opencode', 'antigravity')
                          or (payload['role'] == 'zcode' and self._zcode_registered()))
                     and payload['decision'] in ('accept', 'reject') and type(payload['attempt_no']) is int
                     and isinstance(payload['handback_id'], str) and isinstance(payload.get('note', ''), str))
        elif action == 'codex_handback':
            valid = (set(payload) == {'attempt_no'} and type(payload.get('attempt_no')) is int
                     and payload['attempt_no'] > 0)
        else:
            valid = False
        if not valid:
            return {'ok': False, 'code': 'approval_bad_request'}
        with self.store.lock(), self.op_lock:
            lead = self._committed_lead(task_id) if isinstance(task_id, str) else 'codex'
            tasks = self.store.rows('tasks')
            pool_parent = False
            if self._production_mode:
                from .pool_runtime import task_ids
                from .shared_task_start import approved_card

                with self.store.connect() as conn:
                    internal = task_ids(conn)
                    approval = approved_card(conn, task_id) if task_id and task_id not in internal else None
                    pool_parent = bool(approval and "cards" in approval["draft"])
                tasks = [task for task in tasks if task['status'] not in TERMINAL_TASK_STATES
                         and task["task_id"] not in internal]
            if action == 'discover_task':
                if len(tasks) != 1 or tasks[0].get('source') != 'real':
                    return {'ok': False, 'code': 'shared_task_mismatch'}
                self._require_six_host_plan(
                    self.plan(tasks[0]['task_id']), lead_role=self._committed_lead(tasks[0]['task_id']),
                    allow_pool_solo=self._committed_pool(tasks[0]['task_id']),
                    allow_subset=self._production_mode,
                    allow_codex_solo='codex' in getattr(self, '_headless_runner_roles', ()),
                    allow_zcode=self._zcode_registered(),
                )
                return {'ok': True, 'taskId': tasks[0]['task_id']}
            if not (production_challenge and task_id == ''):
                selected = next((task for task in tasks if task.get('task_id') == task_id), None)
                if (selected is None or selected.get('source') != 'real'
                        or (not self._production_mode and len(tasks) != 1)):
                    return {'ok': False, 'code': 'shared_task_mismatch'}
                self._require_six_host_plan(
                    self.plan(task_id), lead_role=lead, allow_pool_solo=pool_parent,
                    allow_subset=self._production_mode,
                    allow_codex_solo='codex' in getattr(self, '_headless_runner_roles', ()),
                    allow_zcode=self._zcode_registered(),
                )
            if action == 'task_status':
                branches = []
                for branch in self.store.rows('branches', task_id=task_id):
                    receipt = self._latest_receipt(task_id, branch['role'], 'handback', 'accepted')
                    branches.append({'role': branch['role'], 'status': branch['status'],
                                     'attempt': int(branch.get('current_attempt') or 0),
                                     'handback': branch.get('handback_state') or '',
                                     'review': branch.get('review_state') or '',
                                     'handbackId': receipt['receipt_id'] if receipt else ''})
                delivered = {row['msg_id']: row for row in self.store.rows('messages', task_id=task_id)
                             if row['state'] == 'delivered'}
                exchanges = set()
                for answer in delivered.values():
                    if answer['kind'] != 'answer' or answer['from_role'] == answer['to_role']:
                        continue
                    refs = json.loads(answer['refs'] or '[]')
                    question = delivered.get(refs[0][len('reply-to:'):]) if refs and refs[0].startswith('reply-to:') else None
                    if (question and question['kind'] == 'question'
                            and (question['from_role'], question['to_role']) == (answer['to_role'], answer['from_role'])):
                        exchanges.add(question['msg_id'])
                return {'ok': True, 'taskId': task_id, 'planConfirmed': self._plan_confirmed(task_id),
                        'branches': branches, 'deliveredExchangeCount': len(exchanges)}
            if action == 'binding_status':
                binding = self.binding(payload['role']) or {}
                verified_at = parse_timestamp(str(binding.get('verified_at') or ''))
                current = (str(binding.get('verified') or '') == '1' and not binding.get('revoked_at')
                           and verified_at is not None
                           and datetime.now(timezone.utc) - verified_at <= timedelta(hours=24))
                return {'ok': True, 'role': payload['role'], 'verified': current,
                        'bindingGeneration': str(binding.get('generation') or '')}
            if action in ('verify_binding', 'register_opencode', 'register_dsh'):
                from .admin_auth import get_current_windows_token_identity
                endpoint_id = 'opencode' if action == 'register_opencode' else 'dsh'
                server, _, _, _ = self._load_coordinator_mcp_tool(
                    'list_mcp_tasks', {'op': 'list_mcp_tasks', 'endpoint_id': endpoint_id, 'tool_args': {}},
                    get_current_windows_token_identity(), approval_setup=True)
                if action == 'verify_binding':
                    adapter = self.adapters._get('dsh', 'dsh')
                    probe = getattr(adapter, 'probe_live_health', None)
                    if not callable(probe) or probe(self.binding('dsh') or {}):
                        return {'ok': False, 'code': 'mcp_binding_unverified'}
            summary_dispatch = action == 'dispatch' and 'isolated_retry' not in payload
            if summary_dispatch and payload['roles'] != [lead]:
                return {'ok': False, 'code': 'task_preauthorization_required'}
            if pool_parent and action in ('dispatch', 'codex_handback'):
                if action == 'dispatch' and not summary_dispatch:
                    return {'ok': False, 'code': 'task_preauthorization_required'}
                from .dispatch_pool import final_material

                with self.store.connect() as conn:
                    conn.execute("BEGIN")
                    final_material(conn, task_id, approval["draft"])
            if (self._production_mode and (lead != 'codex' or 'codex' in getattr(self, '_headless_runner_roles', ())
                                           or (action == 'dispatch' and payload['roles'] == ['zcode']))
                    and not pool_parent
                    and action in ('dispatch', 'codex_handback')):
                from .shared_task_start import _require_approved_plan
                with self.store.connect() as conn:
                    approved_roles, _ = _require_approved_plan(conn, self, deployment, task_id)
                target_role = payload['roles'][0] if action == 'dispatch' else lead
                if (target_role in approved_roles) != (action == 'dispatch' and not summary_dispatch):
                    return {'ok': False, 'code': 'task_preauthorization_required'}
            if action == 'dispatch' and not summary_dispatch:
                from .attempt_worktree import _git
                target = self.binding(payload['roles'][0]) or {}
                verified_at = parse_timestamp(str(target.get('verified_at') or ''))
                if (str(target.get('verified') or '') != '1' or target.get('revoked_at') or verified_at is None
                        or datetime.now(timezone.utc) - verified_at > timedelta(hours=24)):
                    return {'ok': False, 'code': 'mcp_binding_unverified'}
                if payload['roles'][0] == 'codex' and self._controller_binding_problem('codex')[0]:
                    return {'ok': False, 'code': 'controller_binding_required'}
                from .shared_task_start import approved_card
                with self.store.connect() as conn:
                    approved = approved_card(conn, task_id)
                external = approved if (approved or {}).get("projectWorkspace") else None
                frozen_base = (external["baseCommit"] if external else
                               (deployment.get('attempt_worktree') or {}).get('pilot_base'))
                if not isinstance(frozen_base, str) or not re.fullmatch(r'[a-f0-9]{40}|[a-f0-9]{64}', frozen_base):
                    return {'ok': False, 'code': 'worktree_base_unpinned'}
                if payload['isolated_retry']['base'] != frozen_base:
                    return {'ok': False, 'code': 'worktree_base_mismatch'}
                policy, _ = self._worktree_policy(payload['isolated_retry'], approved=external)
                base = _git(Path(policy['staging_repo']), 'rev-parse', '--verify',
                            frozen_base if external else 'refs/heads/pilot-base').decode('ascii').strip()
                if (not hmac.compare_digest(base, frozen_base)
                        or not hmac.compare_digest(payload['isolated_retry']['base'], frozen_base)):
                    return {'ok': False, 'code': 'worktree_base_mismatch'}
                if (getattr(self, "_production_task_preauth", False) and payload['roles'][0] in ('dsh', 'opencode')
                        and payload['isolated_retry'].get('manual_wake') is not True):
                    if payload['roles'][0] == 'opencode':
                        from .opencode_pilot import idle_confirmed
                        idle = idle_confirmed(self, target)
                    else:
                        idle = self.adapters.worktree_idle('dsh', 'dsh', target)
                    if not idle:
                        return {'ok': False, 'code': 'worktree_session_busy'}
            role, generation = self._read_live_control_state()
            if (task_id and role != lead) or role not in self.ALLOWED_CONTROLLERS or self._controller_binding_problem(role)[0]:
                return {'ok': False, 'code': 'controller_binding_required'}
            issuer = (deployment.get('trusted_issuers') or {}).get('shared-setup') or {}
            secret = issuer.get('key_material')
            if (not isinstance(secret, str) or not secret or
                    hashlib.sha256(secret.encode()).hexdigest() != issuer.get('fingerprint_sha256')):
                return {'ok': False, 'code': 'approval_unavailable'}
            if action == 'issue_binding_challenge':
                target = self.binding(payload['role']) or {}
                verified = target.get('verified')
                checked = parse_timestamp(str(target.get('verified_at') or ''))
                attempts = self.store.rows('attempts', role=payload['role'])
                if (not target.get('generation') or target.get('revoked_at')
                        or verified not in (('0', '1') if production_challenge else ('0',))):
                    return {'ok': False, 'code': 'mcp_binding_unverified'}
                if production_challenge:
                    if any(a['write_state'] == 'writing' and
                           (a['stop_state'], a['children_stop_state']) != ('confirmed', 'confirmed') for a in attempts):
                        return {'ok': False, 'code': 'binding_challenge_write_locked'}
                    if (verified == '1' and checked and datetime.now(timezone.utc) - checked <= timedelta(hours=24)
                            and json.loads(target.get('evidence_json') or '{}').get('method')
                            != 'protected-desktop-cli-broker'):
                        return {'ok': False, 'code': 'binding_already_verified'}
                elif attempts or any(int(b.get('current_attempt') or 0)
                                     for b in self.store.rows('branches', session_key=payload['role'])):
                    return {'ok': False, 'code': 'mcp_binding_unverified'}
            try:
                with self.store.connect() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    self._ensure_control_tables(conn)
                    record = steps.begin(conn, step_id=step_id, task_id=task_id, action=action, args=payload,
                                         allow_zcode=self._zcode_registered())
                    if action != 'issue_binding_challenge':
                        conn.execute('COMMIT')
                    elif not record['new']:
                        return {'ok': record['state'] == 'committed', 'state': record['state'],
                                'stepId': step_id, 'result': record['result']}
                    else:
                        import secrets

                        role = payload['role']
                        challenge = secrets.token_hex(32)
                        now = time.time()
                        safe = {'ok': True, 'taskId': task_id, 'action': action, 'role': role,
                                'challenge': challenge, 'expiresAt': now + 600}
                        conn.execute('CREATE TABLE IF NOT EXISTS shared_binding_challenges ('
                                     'role TEXT PRIMARY KEY, deployment_id TEXT NOT NULL, ledger_id TEXT NOT NULL, '
                                     'generation TEXT NOT NULL, challenge_sha TEXT NOT NULL, expires_at REAL NOT NULL, '
                                     'call_id TEXT NOT NULL, signed_json TEXT NOT NULL, used INTEGER NOT NULL)')
                        previous = conn.execute('SELECT expires_at,used FROM shared_binding_challenges WHERE role=?',
                                                (role,)).fetchone()
                        if previous and (previous[0] > now or (previous[1] and not production_challenge)):
                            return {'ok': False, 'code': 'binding_challenge_active'}
                        conn.execute('DELETE FROM shared_binding_challenges WHERE role=?', (role,))
                        conn.execute('INSERT INTO shared_binding_challenges VALUES(?,?,?,?,?,?,?,?,?)',
                                     (role, deployment['deployment_id'], deployment['ledger_instance_id'],
                                      str(target['generation']), hashlib.sha256(challenge.encode('ascii')).hexdigest(),
                                      safe['expiresAt'], '', '', 0))
                        steps.finish(conn, step_id=step_id, fingerprint=record['argsSha256'], state='committed', result=safe)
                        conn.execute('COMMIT')
                        return {'ok': True, 'state': 'committed', 'stepId': step_id, 'result': safe}
            except ValueError as exc:
                return {'ok': False, 'code': 'step_args_changed' if str(exc) == 'step_args_changed' else 'approval_bad_request'}
            except PermissionError:
                return {'ok': False, 'code': 'dispatch_already_reserved'}
            if not record['new']:
                return {'ok': record['state'] == 'committed', 'state': record['state'],
                        'stepId': step_id, 'result': record['result']}
            if action == 'verify_binding':
                safe = {'ok': True, 'taskId': task_id, 'action': action, 'role': 'dsh'}
                allowed = ('0', '1') if self._production_mode else ('0',)
                if str((self.binding('dsh') or {}).get('verified') or '') not in allowed:
                    return {'ok': False, 'state': 'unknown', 'stepId': step_id}
                def finish_verification(conn):
                    steps.finish(conn, step_id=step_id, fingerprint=record['argsSha256'],
                                 state='committed', result=safe)
                with self._with_proof_consumer(finish_verification):
                    self._verify_shared_live_binding('dsh', server.endpoint, method='tls13-pinned-dsh-health')
                return {'ok': True, 'state': 'committed', 'stepId': step_id, 'result': safe}
            if action == 'verify_delivery':
                role_target = payload['role']
                binding_generation = str((self.binding(lead) or {}).get('generation') or '0')
                grant = sign_operation_grant(
                    secret=secret, issuer_id='shared-setup', role=lead, action='verify_delivery',
                    ledger_id=deployment['ledger_instance_id'],
                    deployment_id=deployment['deployment_id'], control_generation=generation,
                    binding_generation=binding_generation, task_id=task_id,
                    args_sha256=record['argsSha256'],
                )
                tx_result: dict[str, Any] = {}

                def finish_verify_in_tx(conn: sqlite3.Connection) -> None:
                    consume_cb(conn)
                    branch_row = conn.execute(
                        'SELECT current_attempt,status FROM branches WHERE task_id=? AND role=?',
                        (task_id, role_target),
                    ).fetchone()
                    attempt_no = int(branch_row[0] or 1) if branch_row else 1
                    cur_attempt = conn.execute(
                        'SELECT state,write_state,delivery_id FROM attempts '
                        'WHERE task_id=? AND role=? AND attempt_no=?',
                        (task_id, role_target, attempt_no),
                    ).fetchone()
                    if (cur_attempt and cur_attempt[0] == 'delivered'
                            and cur_attempt[1] == 'writing' and str(cur_attempt[2] or '')):
                        safe = {
                            'ok': True, 'taskId': task_id, 'action': action, 'role': role_target,
                            'deliveryState': 'delivered', 'attempt': attempt_no,
                            'deliveryId': str(cur_attempt[2]),
                        }
                        steps.finish(conn, step_id=step_id, fingerprint=record['argsSha256'],
                                     state='committed', result=safe)
                        role_row = conn.execute(
                            'SELECT step_id FROM shared_pilot_dispatch_roles WHERE task_id=? AND role=?',
                            (task_id, role_target),
                        ).fetchone()
                        dispatch_step_id = str(role_row[0]) if role_row else f'run-{task_id}-dispatch-{role_target}'
                        disp_row = conn.execute(
                            'SELECT args_sha256,state,result_json FROM shared_pilot_steps '
                            'WHERE step_id=? AND task_id=? AND action=?',
                            (dispatch_step_id, task_id, 'dispatch'),
                        ).fetchone()
                        if disp_row and disp_row[1] == 'unknown':
                            disp_result = json.loads(disp_row[2] or '{}')
                            if not isinstance(disp_result, dict):
                                disp_result = {}
                            disp_result.update(
                                phase='delivered', wakeConfirmed=True, verifiedByStep=step_id,
                                deliveryId=str(cur_attempt[2]), attempt=attempt_no,
                            )
                            steps.finish(conn, step_id=dispatch_step_id, fingerprint=disp_row[0],
                                         state='committed', result=disp_result)
                        tx_result['committed'] = True
                        tx_result['safe'] = safe
                    else:
                        delivery_state = str(cur_attempt[0]) if cur_attempt and cur_attempt[0] else 'unknown'
                        note = {'ok': False, 'taskId': task_id, 'action': action, 'role': role_target,
                                'deliveryState': delivery_state}
                        steps.note_unknown(conn, step_id=step_id, fingerprint=record['argsSha256'], result=note)
                        tx_result['committed'] = False
                        tx_result['note'] = note

                try:
                    _, (check_state_cb, consume_cb, _consume_state) = self._verify_coordinator_op_grant(
                        'verify_delivery', {'task_id': task_id, 'role': role_target}, grant,
                    )
                    with self._with_proof_consumer(finish_verify_in_tx, state_guard=check_state_cb):
                        result = self.verify_delivery(task_id=task_id, role=role_target, actor=lead)
                except (DomainError, sqlite3.Error) as exc:
                    err_code = exc.code if isinstance(exc, DomainError) else 'verify_tx_failed'
                    note = {'ok': False, 'taskId': task_id, 'action': action, 'role': role_target, 'code': err_code}
                    with self.store.connect() as conn:
                        conn.execute('BEGIN IMMEDIATE')
                        steps.note_unknown(conn, step_id=step_id, fingerprint=record['argsSha256'], result=note)
                        conn.execute('COMMIT')
                    return {'ok': False, 'state': 'unknown', 'stepId': step_id, 'code': err_code, 'result': note}
                if tx_result.get('committed') and isinstance(tx_result.get('safe'), dict):
                    return {'ok': True, 'state': 'committed', 'stepId': step_id, 'result': tx_result['safe']}
                note = tx_result.get('note') if isinstance(tx_result.get('note'), dict) else {
                    'ok': False, 'taskId': task_id, 'action': action, 'role': role_target,
                    'deliveryState': str((result or {}).get('state') or 'unknown') if isinstance(result, dict) else 'unknown',
                }
                return {'ok': False, 'state': 'unknown', 'stepId': step_id,
                        'code': note.get('deliveryState', 'unknown'), 'result': note}
            if action in ('register_opencode', 'register_dsh'):
                from .approval import register_connection
                endpoint_id = 'opencode' if action == 'register_opencode' else 'dsh'
                safe = {'ok': True, 'taskId': task_id, 'action': action,
                        'bindingGeneration': str((self.binding(endpoint_id) or {}).get('generation') or '')}
                def finish_registration(conn):
                    steps.finish(conn, step_id=step_id, fingerprint=record['argsSha256'], state='committed', result=safe)
                register_connection(server, connection_id=payload['connection_id'],
                                    credential_sha=payload['credential_sha'], _shared_preflight=action == 'register_opencode',
                                    _after_insert=finish_registration)
                return {'ok': True, 'state': 'committed', 'stepId': step_id, 'result': safe}
            binding_generation = str((self.binding(lead) or {}).get('generation') or '0')
            grant = sign_operation_grant(secret=secret, issuer_id='shared-setup', role=lead, action=action,
                                         ledger_id=deployment['ledger_instance_id'],
                                         deployment_id=deployment['deployment_id'], control_generation=generation,
                                         binding_generation=binding_generation, task_id=task_id,
                                         args_sha256=record['argsSha256'])
            self._shared_pilot_step_context = {
                'action': action,
                'task_id': task_id,
                'args_sha256': record['argsSha256'],
                'step_id': step_id,
                'role': (payload['roles'][0] if action == 'dispatch' and payload.get('roles') else ''),
            }
            self.set_operation_grant(grant)
            safe = {'ok': True, 'taskId': task_id, 'action': action}
            if action == 'codex_handback':
                safe.update(origin=f'coordinator_aggregate_not_{lead}_session', attempt=payload['attempt_no'])

            def finish_in_business_transaction(conn):
                outcome, detail = 'committed', safe
                if action in ('review', 'codex_handback'):
                    event = conn.execute('SELECT type FROM events WHERE task_id=? AND role=? ORDER BY seq DESC LIMIT 1',
                                         (task_id, payload['role'] if action == 'review' else lead)).fetchone()
                    expected_events = (('review.recorded', 'review.artifact_drift') if action == 'review'
                                       else ('handback.received', 'handback.needs_verification'))
                    if not event or event[0] not in expected_events:
                        raise PermissionError('shared operation outcome was not recorded')
                    if event[0] in ('review.artifact_drift', 'handback.needs_verification'):
                        outcome, detail = 'rejected', {'ok': False, 'code': 'artifact_drift'}
                steps.finish(conn, step_id=step_id, fingerprint=record['argsSha256'], state=outcome, result=detail)

            try:
                if summary_dispatch:
                    self._shared_pilot_step_context['summary_root'] = str(self._shared_codex_summary_root(deployment))
                if action in ('confirm_plan', 'review', 'codex_handback'):
                    if self._pending_proof_consumer is not None:
                        raise PermissionError('another operation proof is active')
                    guard = (lambda conn: self._assert_live_controller_in_tx(conn, '协调汇总交回', task_id=task_id)) if action == 'codex_handback' else None
                    with self._with_proof_consumer(finish_in_business_transaction, state_guard=guard):
                        if action == 'codex_handback':
                            result = self._shared_codex_handback(task_id, payload['attempt_no'], step_id, deployment)
                        else:
                            result = getattr(self, action)(task_id=task_id, actor=lead, **payload)
                else:
                    result = getattr(self, action)(task_id=task_id, actor=lead, **payload)
            except (DomainError, OSError, ValueError, sqlite3.Error) as exc:
                if action not in ('dispatch', 'codex_handback'):
                    raise
                code = exc.code if isinstance(exc, DomainError) else f'{action}_storage_unavailable'
                if not isinstance(code, str) or not re.fullmatch(r'[a-z][a-z0-9_]{0,63}', code):
                    code = f'{action}_unverified'
                # The host may have received the dispatch or the summary may already exist.
                # Preserve the reservation and record only a bounded reason code.
                with self.store.connect() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    current = conn.execute('SELECT state FROM shared_pilot_steps WHERE step_id=?',
                                           (step_id,)).fetchone()
                    if current and current[0] == 'unknown':
                        steps.note_unknown(conn, step_id=step_id, fingerprint=record['argsSha256'],
                                           result={'ok': False, 'role': payload['roles'][0] if action == 'dispatch' else lead,
                                                   'phase': 'unknown', 'code': code})
                    conn.execute('COMMIT')
                raise
            finally:
                self.set_operation_grant(None)
                self._shared_pilot_step_context = None
            if not isinstance(result, dict):
                return {'ok': False, 'state': 'unknown', 'stepId': step_id}
            if action == 'dispatch':
                outcomes = result.get('outcomes')
                item = outcomes[0] if isinstance(outcomes, list) and len(outcomes) == 1 and isinstance(outcomes[0], dict) else {}
                phase = item.get('code') if item.get('code') in ('manual_awaiting_claim', 'opencode_wake_pending') else 'awaiting_readback'
                safe.update(role=payload['roles'][0], phase=phase, wakeConfirmed=False, claimConfirmed=False)
                if type(item.get('attempt')) is int and item['attempt'] > 0:
                    safe['attempt'] = item['attempt']
                if isinstance(item.get('delivery_id'), str) and item['delivery_id']:
                    safe['deliveryIdSha256'] = hashlib.sha256(item['delivery_id'].encode()).hexdigest()
            if action == 'dispatch' and (not result.get('ok') or re.search(r'"(?:unknown|queued|unsure)"', canonical(result))):
                safe['phase'] = 'unknown'
                code = item.get('code', '')
                if isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', code):
                    safe['code'] = code
                with self.store.connect() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    steps.note_unknown(conn, step_id=step_id, fingerprint=record['argsSha256'], result=safe)
                    conn.execute('COMMIT')
                return {'ok': False, 'state': 'unknown', 'stepId': step_id, 'result': safe,
                        **({'code': safe['code']} if 'code' in safe else {})}
            if not result.get('ok'):
                return {'ok': False, 'state': 'unknown', 'stepId': step_id}
            with self.store.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                current = conn.execute('SELECT state,result_json FROM shared_pilot_steps WHERE step_id=?', (step_id,)).fetchone()
                if current and current[0] == 'unknown':
                    steps.finish(conn, step_id=step_id, fingerprint=record['argsSha256'], state='committed', result=safe)
                    committed_result = safe
                elif current and current[0] == 'committed':
                    parsed_committed = json.loads(current[1] or '{}')
                    committed_result = parsed_committed if isinstance(parsed_committed, dict) and parsed_committed else safe
                else:
                    raise PermissionError('shared step outcome is not committed')
                conn.execute('COMMIT')
            return {'ok': True, 'state': 'committed', 'stepId': step_id, 'result': committed_result}

    def _current_desktop_session(self) -> int | None:
        if not getattr(self, "_production_mode", False):
            return self._medium_dsh_session
        from .admin_auth import active_console_session_id

        anchor = self._desktop_anchor
        if anchor and active_console_session_id() == anchor:
            return anchor
        self._desktop_anchor = None
        return None

    def _pending_drafts_summary(self, req: dict[str, Any], session: int) -> dict[str, Any]:
        from . import project_store, shared_task_start
        from .readable_diff import redact_secrets_only

        project = req.get("project_id")
        if (set(req) - {"op", "project_id"} or "project_id" in req and (
                not isinstance(project, str) or not project_store._PROJECT_ID_RE.fullmatch(project))):
            raise DomainError("bad_task_draft", "无效项目")
        with self.store.connect() as conn:
            if not shared_task_start._has_table(conn, "shared_task_drafts"):
                return {"ok": True, "drafts": []}
            rows = conn.execute(
                "SELECT card_json,args_sha FROM shared_task_drafts WHERE desktop_session=? "
                "AND state='pending' AND expires_at>? AND "
                "(? IS NULL OR coalesce(json_extract(card_json,'$.draft.projectId'), 'proj-default')=?) "
                "ORDER BY expires_at,request_id LIMIT 16", (session, time.time(), project, project),
            ).fetchall()
        drafts = []
        for raw, args_sha in rows:
            card = shared_task_start._verified_card(raw, args_sha)
            draft = card["draft"]
            plan = draft["plan"]
            drafts.append({
                "requestId": card["requestId"], "projectId": draft.get("projectId", project_store.DEFAULT_PROJECT_ID),
                "expiresAt": card["expiresAt"],
                "title": redact_secrets_only(draft["title"])[:160],
                "scope": redact_secrets_only(draft["scope"])[:600],
                "leadRole": draft.get("leadRole", "codex"),
                "planSummary": {p["participant"]: redact_secrets_only(p["task_role"])[:200] for p in plan},
                "exclusivePaths": {p["participant"]: [redact_secrets_only(path) for path in p["exclusive_paths"]]
                                   for p in plan if p.get("exclusive_paths")},
                "modelOverrides": {role: redact_secrets_only(model) for role, model in
                                   draft.get("modelOverrides", {}).items()},
                "effortOverrides": draft.get("effortOverrides", {}),
                **({"executionModes": shared_task_start.frozen_execution_modes(card)}
                   if shared_task_start.frozen_execution_modes(card) else {}),
                "blueprintDigest": draft.get("blueprintDigest", ""), "sourceOrigin": "desktop",
            })
        return {"ok": True, "drafts": drafts}

    def _task_conclusions_summary(self, req: dict[str, Any], session: int, deployment: dict) -> dict[str, Any]:
        from . import headless_coordinator, project_store, shared_task_start
        from .readable_diff import redact_secrets_only
        from .snapshot import _public_ref, SHARED_ROLE_NAMES

        project, ref, since = req.get("project_id"), req.get("task_ref"), req.get("since_seq")
        if (set(req) != {"op", "project_id", "task_ref", "since_seq"}
                or not isinstance(project, str) or not project_store._PROJECT_ID_RE.fullmatch(project)
                or not isinstance(ref, str) or not re.fullmatch(r"TASK-[0-9A-F]{8}", ref)
                or type(since) is not int or not 0 <= since <= 9_999_999_999):
            raise DomainError("bad_conclusions_request", "无效结论查询")
        with self.store.connect() as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            if not shared_task_start._has_table(conn, "shared_task_drafts"):
                raise DomainError("conclusions_not_found", "该项目下没有可读取的任务")
            conn.create_function("task_public_ref", 1, lambda key: _public_ref("TASK", key))
            tasks = conn.execute(
                "SELECT task_id,card_json,args_sha FROM shared_task_drafts WHERE state='committed' "
                "AND desktop_session=? AND coalesce(json_extract(card_json,'$.draft.projectId'),?)=? "
                "AND task_public_ref(task_id)=? LIMIT 2",
                (session, project_store.DEFAULT_PROJECT_ID, project, ref),
            ).fetchall()
            if len(tasks) != 1:
                raise DomainError("conclusions_not_found", "该项目下没有可读取的任务")
            task_id, raw_card, args_sha = tasks[0]
            card = shared_task_start._verified_card(raw_card, args_sha)
            if (card["draft"].get("projectId", project_store.DEFAULT_PROJECT_ID) != project
                    or card["deploymentId"] != deployment["deployment_id"]
                    or card["ledgerId"] != deployment["ledger_instance_id"]):
                raise DomainError("conclusions_not_found", "任务项目已变化")
            rows = conn.execute(
                "SELECT e.seq,e.payload FROM events e "
                "JOIN receipts r ON r.receipt_id=json_extract(e.payload,'$.receipts.receipt_id') "
                "AND r.task_id=e.task_id AND r.role=e.role AND r.kind='handback' AND r.state='accepted' "
                "JOIN branches b ON b.task_id=r.task_id AND b.role=r.role AND b.current_attempt=r.attempt_no "
                "WHERE e.task_id=? AND e.type='handback.received' AND b.handback_state='final' AND e.seq>? "
                "ORDER BY e.seq LIMIT 8", (task_id, since),
            ).fetchall()
        conclusions = []
        for seq, payload in rows:
            event = json.loads(payload)
            receipt, attempt = event["receipts"], event["attempts"]
            role = receipt["role"]
            if ((role not in SHARED_ROLE_NAMES and not (
                    role == "zcode" and self._zcode_registered() and card.get("zcodePinDigest")))
                    or attempt["state"] != "handed_back"
                    or (task_id, role, receipt["attempt_no"]) != (
                        attempt["task_id"], attempt["role"], attempt["attempt_no"])):
                continue
            item = {"receiptId": _public_ref("RCP", receipt["receipt_id"]), "seq": seq, "role": role,
                    "summary": redact_secrets_only(receipt["detail"])[:800], "ts": receipt["created_at"]}
            files = []
            if headless_coordinator._is_headless(attempt):
                headless_coordinator.require_completed(attempt)
                lease = headless_coordinator._lease(attempt)
                model = lease["result"].get("actualModel")
                requested = card["draft"].get("modelOverrides", {}).get(role)
                if model:
                    item["actualModel"] = model
                if requested and requested == lease.get("requestedModel") and redact_secrets_only(requested) == requested:
                    item["requestedModel"] = requested
                    effort = card["draft"].get("effortOverrides", {}).get(role)
                    if effort is not None and effort == lease.get("requestedEffort"):
                        item["requestedEffort"] = effort
                files = lease.get("changedPaths", [])
            else:
                root = Path(attempt["target_workspace"])
                for artifact in json.loads(receipt["artifacts_json"] or "[]")[:20]:
                    path = Path(artifact.get("path") or "")
                    if root.is_absolute() and path.is_relative_to(root):
                        files.append(path.relative_to(root).as_posix())
            item["files"] = [redact_secrets_only(path)[:256] for path in files[:20]
                             if isinstance(path, str) and not Path(path).anchor and ".." not in Path(path).parts]
            checks = json.loads(receipt["assertions_json"] or "[]")
            if checks:
                item["checkPassed"] = all(chk.get("passed") is True for chk in checks)
                item["checkText"] = redact_secrets_only("、".join(str(chk.get("name") or "") for chk in checks[:4]))[:240]
            receipts = json.loads(receipt["refs"] or "{}")
            item["citations"] = [_public_ref("MSG", msg) for msg in receipts.get("messageIds", [])[:8]]
            conclusions.append(item)
        return {"ok": True, "conclusions": conclusions}

    def _handle_approval_history_readonly(self, op: str, req: dict[str, Any], caller_token: Any) -> dict[str, Any]:
        from .admin_auth import active_console_session_id
        from .approval import denied, require_approver, require_medium_dsh
        from . import approval_history, project_store

        try:
            with self.op_lock:
                deployment, _ = self._load_deployment()
                if deployment is None or not self._approval_deployment_matches(deployment):
                    raise denied("approval_unavailable", "本机尚未启用该审批试点")
                production = getattr(self, "_production_mode", False)
                task_ref = None
                limit_raw = req.get("limit", approval_history.DEFAULT_HISTORY_LIMIT)
                if isinstance(limit_raw, bool) or not isinstance(limit_raw, int) or limit_raw <= 0:
                    raise denied("approval_bad_request", "历史查询数量无效")
                outcome = str(req.get("outcome") or "all").strip().lower()
                if outcome not in ("all", *approval_history.VALID_OUTCOMES):
                    raise denied("approval_bad_request", "历史筛选状态无效")
                if op == "approval_history":
                    if set(req) - {"op", "limit", "outcome"}:
                        raise denied("approval_bad_request", "历史查询参数不符")
                    desktop_session = active_console_session_id() if production else self._current_desktop_session()
                    require_approver(
                        caller_token,
                        self._approval_sid,
                        desktop_session,
                        desktop_mode=self._approval_desktop_mode,
                    )
                    project_id = None
                    high_detail = True
                    sess_filter = None
                else:
                    if not getattr(self, "_production_task_preauth", False):
                        raise denied("task_start_disabled", "当前部署未启用任务起跑审批")
                    if set(req) - {"op", "limit", "outcome", "project_id", "task_ref"}:
                        raise denied("approval_bad_request", "历史摘要查询参数不符")
                    desktop_session = self._current_desktop_session()
                    require_medium_dsh(caller_token, self._medium_dsh_sid, desktop_session, no_ui_access=True)
                    proj = req.get("project_id")
                    project_id = project_store.DEFAULT_PROJECT_ID if proj is None else proj
                    if not isinstance(project_id, str) or not project_store._PROJECT_ID_RE.fullmatch(project_id):
                        raise denied("bad_task_draft", "无效项目标识")
                    task_ref = req.get("task_ref")
                    if task_ref is not None and (not isinstance(task_ref, str)
                            or not re.fullmatch(r"TASK-[0-9A-F]{8}|start-[0-9a-f]{32}|adminreq-[0-9a-f]{32}", task_ref)):
                        raise denied("approval_bad_request", "无效任务标识")
                    high_detail = False
                    sess_filter = desktop_session
                ro_store = Store(self.root, source=self.store.source, create=False, read_only=True)
                ro_store._lifecycle_guard = self.store._lifecycle_guard
                ro_store._lifecycle_connection = self.store._lifecycle_connection
                ro_store._lifecycle_close_failed = self.store._lifecycle_close_failed
                with ro_store.connect() as conn:
                    conn.execute("PRAGMA query_only=ON")
                    conn.execute("BEGIN")
                    result = approval_history.query_history_with_conn(
                        conn,
                        high_detail=high_detail,
                        limit=limit_raw,
                        outcome=outcome,
                        project_id=project_id,
                        desktop_session=sess_filter,
                        task_ref=task_ref,
                    )
                    conn.execute("COMMIT")
                    return result
        except DomainError as exc:
            return exc.as_dict()
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return {"ok": False, "code": "approval_history_unavailable", "error": "读取审批历史失败"}

    def _pending_admin_requests(self, conn: sqlite3.Connection, desktop_session: int | None) -> list[dict[str, Any]]:
        from . import approval_history

        if desktop_session is None:
            return []
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_admin_requests'"
        ).fetchone():
            return []
        now = time.time()
        rows = conn.execute(
            "SELECT * FROM pending_admin_requests WHERE state='pending' AND desktop_session=? AND expires_at>? "
            "ORDER BY created_at ASC, request_id ASC",
            (int(desktop_session), now),
        ).fetchall()
        return [approval_history.make_admin_card(row) for row in rows]

    def _enqueue_admin_request(
        self,
        op: str,
        req: dict[str, Any],
        deployment: dict[str, Any],
        session: int | None,
    ) -> dict[str, Any]:
        import secrets
        from . import approval_history, project_store, shared_rebind, shared_task_start
        from .approval import denied

        if session is None:
            raise denied("approval_session_unavailable", "缺少受保护桌面会话")
        kind_map = {
            "enqueue_controller_switch": "switch_lead",
            "enqueue_rebind_request": "rebind_session",
            "enqueue_policy_request": "policy",
        }
        kind = kind_map[op]
        idem = str(req.get("idempotency_key") or "").strip()
        if not idem or not re.fullmatch(r"[A-Za-z0-9._:-]{4,128}", idem):
            raise denied("approval_bad_request", "缺少合法幂等键")
        proj = req.get("project_id")
        project_id = project_store.DEFAULT_PROJECT_ID if proj is None else proj
        if not isinstance(project_id, str) or not project_store._PROJECT_ID_RE.fullmatch(project_id):
            raise denied("bad_task_draft", "无效项目标识")

        target: dict[str, Any] = {}
        if kind == "switch_lead":
            if set(req) - {"op", "target_role", "idempotency_key", "project_id"}:
                raise denied("approval_bad_request", "主控切换请求字段无效")
            new_role = str(req.get("target_role") or "").strip().lower()
            if new_role not in self.ALLOWED_CONTROLLERS:
                raise denied("bad_role", "目标主控端无效")
            target = {"target_role": new_role}
        elif kind == "policy":
            if set(req) - {"op", "policy", "requested_by", "reason", "idempotency_key", "project_id"}:
                raise denied("approval_bad_request", "审批策略请求字段无效")
            policy = str(req.get("policy") or "").strip().lower()
            if policy not in shared_task_start.APPROVAL_POLICIES:
                raise denied("approval_policy_invalid", "无效审批策略档位")
            target = {
                "policy": policy,
                "requested_by": str(req.get("requested_by") or "workbench")[:64],
                "reason": approval_history.redact_short(str(req.get("reason") or ""), 160),
            }
        else:
            if set(req) - {"op", "role", "target_id", "idempotency_key", "project_id"}:
                raise denied("approval_bad_request", "会话换绑请求字段无效")
            r_role = str(req.get("role") or "").strip().lower()
            if r_role not in shared_rebind.ROLES:
                raise denied("rebind_bad_request", "不支持的换绑角色")
            target_id = req.get("target_id")
            if r_role in shared_rebind.NATIVE_ROLES:
                if not isinstance(target_id, str) or not shared_rebind.SESSION.fullmatch(target_id):
                    raise denied("rebind_bad_request", "原生换绑必须提供合法目标会话标识")
            elif target_id is not None:
                raise denied("rebind_bad_request", "手动端换绑无需传入会话标识")
            target = {"role": r_role, **({"target_id": target_id} if target_id else {})}

        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            approval_history.ensure_tables(conn)
            existing = conn.execute(
                "SELECT * FROM pending_admin_requests WHERE idempotency_key=?", (idem,),
            ).fetchone()
            if existing:
                existing_target = json.loads(existing["target_json"])
                existing_target.pop("expected_role", None)
                existing_target.pop("target_generation", None)
                if (existing["kind"] != kind or existing["project_id"] != project_id
                        or existing["deployment_id"] != deployment["deployment_id"]
                        or existing["ledger_id"] != deployment["ledger_instance_id"]
                        or int(existing["desktop_session"]) != session
                        or existing_target != target):
                    conn.execute("ROLLBACK")
                    raise DomainError("idempotency_conflict", "相同幂等键提交了不同请求内容", exit_code=EXIT_BLOCKED)
                conn.execute("COMMIT")
                state = existing["state"]
                if state == "pending" and float(existing["expires_at"]) <= time.time():
                    state = "expired"
                return {"ok": True, "requestId": existing["request_id"], "state": state, "replayed": True}
            live_role, live_gen = self._read_live_control_state()
            binding_gen = str((self.binding(live_role) or {}).get("generation") or "0")
            if kind == "switch_lead":
                if target["target_role"] == live_role:
                    raise denied("bad_role", "目标主控端未发生变化")
                prob_code, prob_msg = self._controller_binding_problem(target["target_role"], conn)
                if prob_code:
                    raise DomainError(prob_code, prob_msg, exit_code=EXIT_BLOCKED)
                target["expected_role"] = live_role
            target_role = target.get("target_role") if kind == "switch_lead" else target.get("role")
            if target_role:
                target["target_generation"] = str((self.binding(target_role) or {}).get("generation") or "0")
            payload_sha = digest({"kind": kind, "project_id": project_id, "target": target})
            req_id = "adminreq-" + secrets.token_hex(16)
            now = time.time()
            expires_at = now + 600.0
            target_digest = digest({
                "deployment": deployment["deployment_id"],
                "ledger": deployment["ledger_instance_id"],
                "desktop": session,
                "kind": kind,
                "generation": live_gen,
                "binding": binding_gen,
                "target": target,
                "expiresAt": expires_at,
            })
            conn.execute(
                "INSERT INTO pending_admin_requests("
                "request_id, idempotency_key, payload_sha256, kind, project_id, desktop_session, "
                "deployment_id, ledger_id, target_json, control_generation, binding_generation, "
                "digest, displayed_digest, state, expires_at, created_at, decided_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,NULL)",
                (
                    req_id,
                    idem,
                    payload_sha,
                    kind,
                    project_id,
                    int(session),
                    deployment["deployment_id"],
                    deployment["ledger_instance_id"],
                    canonical(target),
                    int(live_gen),
                    binding_gen,
                    target_digest,
                    payload_sha,
                    expires_at,
                    now,
                ),
            )
            conn.execute("COMMIT")
        return {"ok": True, "requestId": req_id, "state": "pending", "replayed": False}

    def _decide_admin_request(self, deployment: dict[str, Any], req: dict[str, Any], caller: Any) -> dict[str, Any]:
        from . import approval_history, shared_rebind, shared_task_start
        from .approval import denied

        request_id = req["request_id"]
        decision = req["decision"]
        if not re.fullmatch(r"adminreq-[a-f0-9]{32}", request_id) or decision not in ("status", "reject", "approve"):
            raise denied("approval_bad_request", "管理确认标识或动作无效")
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            approval_history.ensure_tables(conn)
            row = conn.execute("SELECT * FROM pending_admin_requests WHERE request_id=?", (request_id,)).fetchone()
            if (not row or int(row["desktop_session"]) != int(caller.session_id)
                    or row["deployment_id"] != deployment["deployment_id"]
                    or row["ledger_id"] != deployment["ledger_instance_id"]):
                raise denied("approval_admin_scope_denied", "管理请求不属于当前受保护会话或已经变化")
            card = approval_history.make_admin_card(row)
            if not hmac.compare_digest(card["displayedDigest"], req["displayed_digest"]):
                raise denied("admin_request_changed", "管理确认卡已发生变化")
            now = time.time()
            state = "expired" if row["state"] == "pending" and float(row["expires_at"]) <= now else str(row["state"])
            if state != "pending" or decision == "status":
                details = (shared_rebind.admin_issue_status(conn, deployment, request_id, int(caller.session_id))
                           if state == "approved" and row["kind"] == "rebind_session" else {})
                conn.execute("COMMIT")
                return {"ok": True, "requestId": request_id,
                        "state": "committed" if state == "approved" else state, **details}
            kind = str(row["kind"])
            target = json.loads(row["target_json"] or "{}")
            title_map = {
                "switch_lead": f"切换主控至 {target.get('target_role', '')}",
                "policy": f"调整审批策略为 {target.get('policy', '')}",
                "rebind_session": f"申请更换 {target.get('role', '')} 会话绑定",
            }
            if decision == "reject":
                if conn.execute(
                    "UPDATE pending_admin_requests SET state='rejected', decided_at=? WHERE request_id=? AND state='pending' AND expires_at>?",
                    (now, request_id, now),
                ).rowcount != 1:
                    raise denied("approval_admin_scope_denied", "管理请求不属于当前受保护会话或已经变化")
                approval_history.record_history_in_tx(
                    conn,
                    kind=kind,
                    request_id=request_id,
                    title=title_map.get(kind, "管理请求"),
                    summary="用户在确认窗手动拒绝",
                    outcome="rejected",
                    project_id="",
                    desktop_session=int(row["desktop_session"]),
                    meta={"request_id": request_id},
                    created_at=float(row["created_at"]),
                    decided_at=now,
                )
                conn.execute("COMMIT")
                return {"ok": True, "requestId": request_id, "state": "rejected"}

            if (
                row["deployment_id"] != deployment["deployment_id"]
                or row["ledger_id"] != deployment["ledger_instance_id"]
                or self._current_desktop_session() != caller.session_id
            ):
                raise denied("approval_admin_scope_denied", "管理请求不属于当前受保护会话或已经变化")
            if kind == "policy":
                shared_task_start.set_approval_policy(conn, target["policy"])
                if conn.execute(
                    "UPDATE pending_admin_requests SET state='approved', decided_at=? WHERE request_id=? AND state='pending' AND expires_at>?",
                    (now, request_id, now),
                ).rowcount != 1:
                    raise denied("approval_admin_scope_denied", "管理请求不属于当前受保护会话或已经变化")
                approval_history.record_history_in_tx(
                    conn,
                    kind="policy",
                    request_id=request_id,
                    title=title_map["policy"],
                    summary=target.get("reason") or "工作台发起的审批档位变更已物理确认",
                    outcome="used",
                    project_id="",
                    desktop_session=int(row["desktop_session"]),
                    meta={"request_id": request_id, "policy": target["policy"]},
                    created_at=float(row["created_at"]),
                    decided_at=now,
                )
                conn.execute("COMMIT")
                return {"ok": True, "requestId": request_id, "state": "committed", "approvalPolicy": target["policy"]}

            if kind in ("switch_lead", "rebind_session"):
                role_to_check = target.get("target_role") or target.get("role")
                bound = conn.execute("SELECT generation FROM bindings WHERE role=?", (role_to_check,)).fetchone()
                if str(bound[0] or "0" if bound else "0") != target.get("target_generation"):
                    raise DomainError("stale", "原审批绑定的目标会话代次已变更", exit_code=EXIT_BLOCKED)
            if kind == "switch_lead":
                got = conn.execute("SELECT control_role, generation FROM control_state WHERE id = 1").fetchone()
                live_role = str(got[0]).strip().lower() if got else self.control_role
                live_gen = int(got[1]) if got else int(self._bound_control_gen)
                live_binding = conn.execute("SELECT generation FROM bindings WHERE role=?", (live_role,)).fetchone()
                live_binding_gen = str(live_binding[0] or "0" if live_binding else "0")
                if (live_role != target["expected_role"] or live_gen != int(row["control_generation"])
                        or live_binding_gen != row["binding_generation"]):
                    conn.execute(
                        "UPDATE pending_admin_requests SET state='stale', decided_at=? WHERE request_id=? AND state='pending'",
                        (now, request_id),
                    )
                    approval_history.record_history_in_tx(
                        conn,
                        kind="switch_lead",
                        request_id=request_id,
                        title=title_map["switch_lead"],
                        summary="主控代次已发生变化，原切换请求失效",
                        outcome="stale",
                        project_id="",
                        desktop_session=int(row["desktop_session"]),
                        meta={"request_id": request_id},
                        created_at=float(row["created_at"]),
                        decided_at=now,
                    )
                    conn.execute("COMMIT")
                    raise DomainError("stale", "主控代次已变更", exit_code=EXIT_BLOCKED)
                if conn.execute(f"SELECT 1 FROM tasks WHERE status NOT IN {TERMINAL_TASK_STATES} LIMIT 1").fetchone():
                    raise DomainError("active_task_exists", "存在未结束任务，禁止中途切换主控", exit_code=EXIT_BLOCKED)
                if self._unconfirmed_write_locks(conn_override=conn):
                    raise DomainError("unconfirmed_write_lock", "存在未确认停写写锁，禁止切换主控", exit_code=EXIT_BLOCKED)
                new_role = target["target_role"]
                prob_code, prob_msg = self._controller_binding_problem(new_role, conn)
                if prob_code:
                    raise DomainError(prob_code, prob_msg, exit_code=EXIT_BLOCKED)
                next_gen = live_gen + 1
                now_iso = utcnow()
                conn.execute(
                    "INSERT INTO control_state(id, control_role, generation, updated_at) VALUES (1, ?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET control_role=excluded.control_role, "
                    "generation=excluded.generation, updated_at=excluded.updated_at",
                    (new_role, next_gen, now_iso),
                )
                conn.execute(
                    "INSERT INTO events(ts, type, task_id, role, actor, payload) VALUES (?, ?, '', ?, ?, ?)",
                    (
                        now_iso,
                        "control.role_switched",
                        new_role,
                        live_role,
                        canonical({"previous": live_role, "control_role": new_role, "generation": next_gen}),
                    ),
                )
                if conn.execute(
                    "UPDATE pending_admin_requests SET state='approved', decided_at=? WHERE request_id=? AND state='pending' AND expires_at>?",
                    (now, request_id, now),
                ).rowcount != 1:
                    raise denied("approval_admin_scope_denied", "管理请求不属于当前受保护会话或已经变化")
                approval_history.record_history_in_tx(
                    conn,
                    kind="switch_lead",
                    request_id=request_id,
                    title=title_map["switch_lead"],
                    summary=f"已将主控从 {live_role}（第 {live_gen} 代）切换为 {new_role}（第 {next_gen} 代）",
                    outcome="used",
                    project_id="",
                    desktop_session=int(row["desktop_session"]),
                    roles=[{"name": live_role, "is_lead": False}, {"name": new_role, "is_lead": True}],
                    meta={"request_id": request_id, "generation": str(next_gen)},
                    created_at=float(row["created_at"]),
                    decided_at=now,
                )
                conn.execute("COMMIT")
                self.control_role = new_role
                self._bound_control_role, self._bound_control_gen = new_role, next_gen
                return {"ok": True, "requestId": request_id, "state": "committed", "control_role": new_role, "generation": next_gen}

            live_role, live_gen = self._read_live_control_state()
            live_binding = self.binding(live_role) or {}
            if (live_role != "codex" or live_gen != int(row["control_generation"])
                    or str(live_binding.get("generation") or "0") != row["binding_generation"]):
                raise DomainError("stale", "主控代次已变更", exit_code=EXIT_BLOCKED)
            rebind_req = {"op": "rebind_session", "role": target["role"]}
            if "target_id" in target:
                rebind_req["target_id"] = target["target_id"]
            issued = shared_rebind.issue(self, deployment, rebind_req, int(caller.session_id),
                                         transaction=conn, admin_id=request_id)
            decided_at = time.time()
            if conn.execute(
                "UPDATE pending_admin_requests SET state='approved', decided_at=? "
                "WHERE request_id=? AND state='pending' AND expires_at>?",
                (decided_at, request_id, decided_at),
            ).rowcount != 1:
                raise denied("admin_request_changed", "管理确认卡已发生变化")
            conn.execute("INSERT INTO admin_rebind_links (admin_id,rebind_id) VALUES (?,?)",
                         (request_id, issued["requestId"]))
            approval_history.record_history_in_tx(
                conn, kind="rebind_session", request_id=request_id, title=title_map["rebind_session"],
                summary="已在确认窗授权发起会话换绑流程", outcome="approved", project_id="",
                desktop_session=int(row["desktop_session"]),
                roles=[{"name": target["role"], "is_lead": False}], meta={"request_id": request_id},
                created_at=float(row["created_at"]), decided_at=decided_at,
            )
            conn.execute("COMMIT")
        return {**issued, "requestId": request_id, "state": "committed", "rebindRequestId": issued["requestId"]}

    def _handle_approval(self, op: str, req: dict[str, Any], caller: Any) -> dict[str, Any]:
        from .admin_auth import AdminTokenContext
        from .approval import denied, register_connection, require_approver, require_medium_dsh
        from .mcp_server import EndpointError
        from . import cli_repin, shared_rebind, shared_task_start

        serialized_store = (getattr(self, "_production_mode", False)
                            or getattr(self, "_kimiwork_runtime", None) is not None
                            or bool(getattr(self, "_manual_runtimes", None)))
        try:
            with (self.store.lock() if serialized_store else nullcontext()), self.op_lock:
                queue = self._approval_queue
                deployment, _ = self._load_deployment()
                if (queue is None or deployment is None
                        or not self._approval_deployment_matches(deployment)):
                    raise denied("approval_unavailable", "本机尚未启用该审批试点")
                starts_enabled = shared_task_start.enabled(self, deployment)
                production = getattr(self, "_production_mode", False)
                if op == "approval_switch_controller":
                    require_approver(caller, self._approval_sid, self._current_desktop_session(),
                                     desktop_mode=self._approval_desktop_mode)
                    if (not starts_enabled or set(req) != {"op", "expected_role", "expected_generation", "new_role"}
                            or req["expected_role"] not in self.ALLOWED_CONTROLLERS
                            or req["new_role"] not in self.ALLOWED_CONTROLLERS or req["new_role"] == req["expected_role"]
                            or type(req["expected_generation"]) is not int):
                        raise denied("approval_bad_request", "主控切换请求无效")
                    return self._switch_shared_controller(req, deployment)
                if op == "approval_set_policy":
                    if not starts_enabled or set(req) != {"op", "policy"} or not isinstance(req["policy"], str):
                        raise denied("approval_bad_request", "生产审批策略请求无效")
                    require_approver(caller, self._approval_sid, self._current_desktop_session(),
                                     desktop_mode=self._approval_desktop_mode)
                    with self.store.connect() as conn:
                        conn.execute("BEGIN IMMEDIATE")
                        shared_task_start.set_approval_policy(conn, req["policy"])
                        conn.execute("COMMIT")
                    return {"ok": True, "approvalPolicy": req["policy"]}
                if op in ("propose_task", "task_draft_status", "pending_drafts_summary", "task_conclusions_summary",
                          "blueprint_context", "export_project_bundle", "register_blueprint_revision", "cancel_managed_task",
                          "retry_pool_card", "task_final_reapply"):
                    if not starts_enabled:
                        raise denied("task_start_disabled", "当前部署未启用任务起跑审批")
                    session = self._current_desktop_session()
                    require_medium_dsh(caller, self._medium_dsh_sid, session, no_ui_access=True)
                    if op == "pending_drafts_summary":
                        return self._pending_drafts_summary(req, session)
                    if op == "task_conclusions_summary":
                        return self._task_conclusions_summary(req, session, deployment)
                    if op == "export_project_bundle":
                        from .project_export import export_project_bundle

                        return export_project_bundle(self, req, session, deployment)
                    if op == "cancel_managed_task":
                        from .task_stop_closeout import cancel

                        return cancel(self, deployment, req, session)
                    if op == "retry_pool_card":
                        from .task_stop_closeout import retry_card

                        return retry_card(self, deployment, req, session)
                    if op == "task_final_reapply":
                        from .shared_final_approvals import prepare_desktop_reapply

                        return prepare_desktop_reapply(self, deployment, req, session)
                    if op == "blueprint_context":
                        project = req.get("projectId", "proj-default")
                        pool = req.get("includePool", False)
                        if type(pool) is not bool:
                            raise denied("blueprint_context_unavailable", "工单池预览请求格式无效")
                        keys = set(req) - {"includePool"}
                        if project == "proj-default":
                            base = (deployment.get("attempt_worktree") or {}).get("pilot_base", "")
                            if (keys - {"op", "projectId"} or not isinstance(base, str)
                                    or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", base)):
                                raise denied("blueprint_context_unavailable", "无法核对项目基准")
                            context = {"ok": True, "baseCommit": base}
                        else:
                            from .project_repository import ProjectRepositoryError, inspect_deployment_repository

                            if (not isinstance(project, str) or not shared_task_start.SCOPED_ID.fullmatch(project)
                                    or keys != {"op", "projectId", "projectWorkspace"}):
                                raise denied("project_repo_invalid", "缺少项目工作区")
                            try:
                                physical, base = inspect_deployment_repository(deployment, req["projectWorkspace"])
                            except ProjectRepositoryError as exc:
                                raise denied(str(exc), "无法核对项目 Git 工作区或提交") from None
                            context = {"ok": True, "projectWorkspace": physical, "workspacePath": physical, "baseCommit": base}
                        with self.store.connect() as conn:
                            policy = shared_task_start.approval_policy(conn)
                            if pool:
                                context["approvalPolicy"] = policy
                                context["controlRole"] = self._read_live_control_state()[0]
                            if policy != "strict":
                                from .headless_coordinator import dsh_sandbox_degraded, registered_model_efforts, registered_models
                                from .model_probe import ROLE_MODEL_CATALOG_ROLES

                                context["modelOverrideCatalog"] = {
                                    role: sorted(registered_models(self, role))
                                    for role in getattr(self, "_headless_runner_roles", ())
                                    if role in ROLE_MODEL_CATALOG_ROLES
                                }
                                context["modelEffortCatalog"] = {
                                    role: {model: sorted(efforts) for model, efforts in registered_model_efforts(self, role).items()}
                                    for role in context["modelOverrideCatalog"]
                                }
                                if pool:
                                    if dsh_sandbox_degraded(self):
                                        context["dshSandboxDegraded"] = True
                                    context["cliReadyRoles"] = [
                                        role for role in sorted(getattr(self, "_headless_runner_roles", ()))
                                        if shared_task_start.execution_capabilities(self, role, policy)["cliReady"]
                                    ]
                                if self._zcode_registered():
                                    context["zcodeCliEnrolled"] = True
                        return context
                    if op == "register_blueprint_revision":
                        return shared_task_start.register_blueprint_revision(self, req, session)
                    if op == "task_draft_status":
                        return shared_task_start.draft_status(self, req, session)
                    return shared_task_start.propose(self, deployment, req, session)
                if op in ("enqueue_controller_switch", "enqueue_rebind_request", "enqueue_policy_request"):
                    if not starts_enabled:
                        raise denied("task_start_disabled", "当前部署未启用审批队列")
                    session = self._current_desktop_session()
                    require_medium_dsh(caller, self._medium_dsh_sid, session, no_ui_access=True)
                    return self._enqueue_admin_request(op, req, deployment, session)
                if op == "enqueue_cli_repin":
                    if not (starts_enabled and production) or set(req) != {"op", "role"}:
                        raise denied("repin_invalid_request", "CLI 重新固定请求无效")
                    session = self._current_desktop_session()
                    require_medium_dsh(caller, self._medium_dsh_sid, session, no_ui_access=True)
                    role = req["role"]
                    if not isinstance(role, str):
                        raise denied("repin_invalid_request", "CLI 角色无效")
                    try:
                        card = cli_repin.propose(
                            self, deployment, role=role, initial_pin=cli_repin.enrolled_pin(self, role),
                            desktop_session=session, observe=lambda target: cli_repin.observe_candidate(self, target),
                            verify_idle=cli_repin.runtime_idle, reuse_pending=True,
                        )
                    except (OSError, ValueError) as exc:
                        code = str(exc)
                        if not re.fullmatch(r"repin_[a-z_]{1,40}", code):
                            code = "repin_candidate_unverified"
                        raise denied(code, "CLI 重新固定未提交") from None
                    return {"ok": True, "state": "pending", "requestId": card["requestId"]}
                if op == "rebind_session":
                    if not starts_enabled:
                        raise denied("rebind_endpoint_unavailable", "当前部署未启用会话换绑")
                    session = self._current_desktop_session()
                    require_approver(caller, self._approval_sid, session,
                                     desktop_mode=self._approval_desktop_mode)
                    return shared_rebind.issue(self, deployment, req, session)
                if op == 'shared_pilot_step':
                    if not self._shared_ledger_test:
                        raise denied('approval_endpoint_disabled', '仅共享试点允许此入口')
                    require_approver(caller, self._approval_sid, self._current_desktop_session(),
                                     desktop_mode=self._approval_desktop_mode)
                    if starts_enabled and req.get("action") in ("confirm_plan", "dispatch", "review", "codex_handback"):
                        raise denied("task_start_required", "生产任务由起跑审批后自动推进")
                    return self._execute_shared_pilot_step(req, deployment)
                allowed = {
                    "approval_pending": set(),
                    "approval_decide": {"request_id", "displayed_digest", "decision"},
                    "approval_register": {"endpoint_id", "connection_id", "credential_sha"},
                    "approval_request": {"endpoint_id", "connection_id", "connection_proof",
                                         "tool_name", "tool_args", "host_call_id"},
                    "approval_status": {"endpoint_id", "connection_id", "connection_proof", "request_id", "cancel"},
                }[op]
                if set(req) != {"op", *allowed}:
                    raise denied("approval_bad_request", "审批请求字段不符")
                for field in allowed - {"tool_args", "cancel"}:
                    if not isinstance(req[field], str) or len(req[field]) > 256:
                        raise denied("approval_bad_request", "审批标识字段无效")
                if op in ("approval_pending", "approval_decide"):
                    desktop_session = self._current_desktop_session()
                    if production and op == "approval_pending":
                        from .admin_auth import active_console_session_id

                        desktop_session = active_console_session_id()
                    require_approver(caller, self._approval_sid, desktop_session,
                                     desktop_mode=self._approval_desktop_mode)
                    if op == "approval_pending":
                        result = queue.pending()
                        if getattr(self, '_shared_ledger_test', False):
                            from .shared_final_approvals import pending_cards
                            with self.store.connect() as conn:
                                conn.execute('PRAGMA query_only=ON')
                                conn.execute('BEGIN')
                                result['requests'].extend(pending_cards(conn))
                                if starts_enabled:
                                    result['requests'].extend(shared_task_start.pending(conn, desktop_session))
                                    result['requests'].extend(shared_rebind.pending(conn, desktop_session))
                                    if production:
                                        result['requests'].extend(cli_repin.pending(conn, deployment, desktop_session))
                                    result['requests'].extend(self._pending_admin_requests(conn, desktop_session))
                                    result['rebindChallenges'] = shared_rebind.active_admin_challenges(
                                        conn, deployment, desktop_session,
                                    )
                                    controller = conn.execute("SELECT control_role,generation FROM control_state WHERE id=1").fetchone()
                                    if controller:
                                        result['controller'] = {'role': controller[0], 'generation': controller[1]}
                                    result['approvalPolicy'] = shared_task_start.approval_policy(conn)
                                    result['startWillQueue'] = shared_task_start.start_will_queue(self, conn)
                        if production and result.get("ok") is True:
                            self._desktop_anchor = desktop_session
                        return result
                    if req["request_id"].startswith("adminreq-"):
                        if not starts_enabled:
                            raise denied("task_start_disabled", "当前部署未启用审批队列")
                        return self._decide_admin_request(deployment, req, caller)
                    if req["request_id"].startswith("rebind-"):
                        if not starts_enabled:
                            raise denied("rebind_endpoint_unavailable", "当前部署未启用会话换绑")
                        return shared_rebind.decide(self, deployment, req, caller)
                    if req["request_id"].startswith("repin-"):
                        if not (starts_enabled and production):
                            raise denied("repin_role_unavailable", "CLI 重新固定不可用")
                        try:
                            with self.store.connect() as conn:
                                conn.execute("PRAGMA query_only=ON")
                                item = cli_repin.read_request(
                                    conn, deployment, request_id=req["request_id"], desktop_session=desktop_session,
                                )
                            if item["card"]["displayedDigest"] != req["displayed_digest"]:
                                raise ValueError("repin_request_mismatch")
                            if req["decision"] == "status":
                                return {"ok": True, "state": item["state"], "receipt": item["receipt"]}
                            role = item["card"]["role"]
                            result = cli_repin.decide(
                                self, deployment, request_id=req["request_id"], displayed_digest=req["displayed_digest"],
                                decision=req["decision"], desktop_session=desktop_session, approver_sid=caller.user_sid,
                                initial_pin=cli_repin.enrolled_pin(self, role),
                                observe=lambda target: cli_repin.observe_candidate(self, target),
                                verify_idle=cli_repin.runtime_idle,
                            )
                        except (OSError, ValueError, sqlite3.Error) as exc:
                            code = str(exc)
                            if not re.fullmatch(r"repin_[a-z_]{1,40}", code):
                                code = "repin_candidate_unverified"
                            raise denied(code, "CLI 重新固定未生效") from None
                        if result["state"] == "approved":
                            getattr(self, "_headless_cli_identities", {}).pop(role, None)
                        return {"ok": True, **result}
                    if req["request_id"].startswith("start-"):
                        if not starts_enabled:
                            raise denied("task_start_disabled", "当前部署未启用任务起跑审批")
                        return shared_task_start.decide(self, deployment, req, caller)
                    if getattr(self, '_shared_ledger_test', False) and req['request_id'].startswith('final-'):
                        from .shared_final_approvals import decide as decide_final, decision_status
                        with self.store.connect() as conn:
                            if req['decision'] == 'status':
                                conn.execute('PRAGMA query_only=ON')
                                conn.execute('BEGIN')
                                return {'state': decision_status(conn, req['request_id'], req['displayed_digest'])}
                            conn.execute('BEGIN IMMEDIATE')
                            state = decide_final(conn, req['request_id'], req['displayed_digest'], req['decision'])
                            conn.execute('COMMIT')
                            return {'state': state}
                    intent = queue.intents.get(req["request_id"])
                    if intent is not None:
                        if (production
                                and getattr(intent.server._caller_token, "session_id", None) != desktop_session):
                            raise denied("approval_session_changed", "宿主调用来自此前的桌面会话")
                        endpoint = intent.server.endpoint_id
                        runtime = self._manual_runtime_for(endpoint)
                        if runtime is not None:
                            if not intent.server._protected_manual:
                                raise denied("approval_endpoint_disabled", "原会话钩子受保护端点未启用")
                            return runtime.decide(req, intent)
                        if endpoint in ("kimiwork", "kimicode", "antigravity"):
                            raise denied("approval_endpoint_disabled", "原会话钩子受保护端点未启用")
                    server = None
                    if intent is not None and intent.state == "pending" and req["decision"] == "approve":
                        server, _, _, _ = self._load_coordinator_mcp_tool(
                            "list_mcp_tasks", {"op": "list_mcp_tasks", "endpoint_id": intent.server.endpoint_id,
                                               "tool_args": {}}, intent.server._caller_token,
                        )
                    return queue.decide(req["request_id"], req["displayed_digest"], req["decision"], server=server)
                if op == "approval_register":
                    if not isinstance(caller, AdminTokenContext) or caller.source != "windows_named_pipe_client_token":
                        raise denied("approval_identity_denied", "连接登记需要本机 Windows 管道管理员身份")
                    self._require_admin_and_deployment(caller)
                mapped = {
                    "trisession_claim_task": "claim_mcp_task", "trisession_submit_result": "submit_mcp_result",
                    "trisession_list_tasks": "list_mcp_tasks", "trisession_read_inbox": "read_mcp_inbox",
                }
                if self._shared_ledger_test:
                    mapped["trisession_send_message"] = "send_mcp_message"
                registration = op == "approval_register"
                tool = req["tool_name"] if op == "approval_request" else "trisession_list_tasks"
                args = req["tool_args"] if op == "approval_request" else {}
                if tool not in mapped:
                    raise denied("approval_tool_disabled", "试点只开放指定任务的查单、收件、领取和交回")
                fields = {"op": mapped[tool], "endpoint_id": req["endpoint_id"],
                          "tool_name": tool, "tool_args": args, "connection_id": req["connection_id"]}
                server, _, _, connection_id = self._load_coordinator_mcp_tool(
                    mapped[tool], fields, caller, approval_setup=registration,
                )
                if registration:
                    return register_connection(server, connection_id=connection_id,
                                               credential_sha=req["credential_sha"])
                if op == "approval_status":
                    if type(req["cancel"]) is not bool:
                        raise denied("approval_bad_request", "取消字段无效")
                    return queue.status(server, request_id=req["request_id"], connection_id=connection_id,
                                        connection_proof=req["connection_proof"], cancel=req["cancel"])
                return queue.request(server, tool=tool, args=args, call_id=req["host_call_id"],
                                     connection_id=connection_id, connection_proof=req["connection_proof"])
        except DomainError as exc:
            return exc.as_dict()
        except EndpointError as exc:
            return {"ok": False, "code": exc.code, "error": exc.message}
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return {"ok": False, "code": "approval_ledger_busy", "error": "审批账本正忙，请先查询本次审批状态"}
            return {"ok": False, "code": "approval_ledger_unavailable", "error": "审批账本不可用"}
        except OSError:
            return {"ok": False, "code": "approval_storage_unavailable", "error": "受保护的审批存储不可用"}
        except (ValueError, TypeError):
            return {"ok": False, "code": "approval_material_invalid", "error": "审批材料或部署配置无效"}

    def _shared_board_snapshot(self, req: dict[str, Any], caller_token: Any) -> dict[str, Any]:
        from .admin_auth import active_console_session_id
        from .approval import require_medium_dsh
        from .bakeoff_projection import read_sealed_bakeoff_proposals
        from .kimi_contract import to_kimi_2_2
        from .shared_diff import ROLES, TASK_REF, read_sealed_diff
        from .snapshot import SHARED_ROLE_NAMES, build_shared_snapshot

        op_name = req.get("op")
        diff = op_name == "board_diff"
        bakeoff = op_name == "board_bakeoff_proposals"
        unavailable = (
            "board_bakeoff_unavailable" if bakeoff
            else ("board_diff_unavailable" if diff else "board_snapshot_unavailable")
        )
        if self.source != "real" or not self._shared_ledger_test or not self._coordinator_service:
            return {"ok": False, "code": unavailable}
        if op_name == "board_diff":
            from .dispatch_spec import CARD_ID

            from .readable_diff import validate_file_selector

            selector = set(req) & {"role", "card"}
            try:
                if "file" in req:
                    validate_file_selector(req["file"])
                    if req.get("readable") is not True:
                        raise ValueError
            except ValueError:
                return {"ok": False, "code": "board_bad_request"}
            valid_fields = (len(selector) == 1 and set(req) - {"readable", "file"} ==
                            {"op", "deployment_id", "task_ref"} | selector
                            and ("readable" not in req or req["readable"] is True)
                            and ("card" not in req or isinstance(req["card"], str) and CARD_ID.fullmatch(req["card"])))
        elif op_name == "board_bakeoff_proposals":
            valid_fields = {"op", "deployment_id", "task_ref"} <= set(req) <= {"op", "deployment_id", "task_ref", "roles"}
        elif op_name == "board_snapshot":
            valid_fields = {"op", "deployment_id"} <= set(req) <= {"op", "deployment_id", "task_ref"}
        else:
            valid_fields = False
        if (not valid_fields
                or ("task_ref" in req and (not isinstance(req["task_ref"], str) or not TASK_REF.fullmatch(req["task_ref"])))
                or ((diff or bakeoff) and (not isinstance(req.get("task_ref"), str) or not TASK_REF.fullmatch(req["task_ref"])))
                or (diff and "role" in req and (not isinstance(req["role"], str) or (req["role"] not in ROLES
                           and not (req["role"] == "codex" and req.get("readable") is True)
                           and not (req["role"] == "zcode" and self._zcode_registered()))))
                or (bakeoff and "roles" in req and (
                    not isinstance(req["roles"], list) or not req["roles"]
                    or any(not isinstance(r, str) or r not in SHARED_ROLE_NAMES for r in req["roles"])
                ))):
            return {"ok": False, "code": "board_bad_request"}
        try:
            session = active_console_session_id() if self._production_mode else self._current_desktop_session()
            require_medium_dsh(caller_token, self._medium_dsh_sid, session, no_ui_access=True)
        except DomainError:
            return {"ok": False, "code": "board_identity_denied"}
        try:
            with self.op_lock:
                deployment, _ = self._load_deployment()
                if (not deployment or deployment.get("deployment_id") != req["deployment_id"]
                        or not self._approval_deployment_matches(deployment)
                        or not self.store._lifecycle_guard or not self.store._lifecycle_guard()):
                    return {"ok": False, "code": unavailable}
                view = Service(self.root, self.adapters, create=False, source=self.source, read_only=True,
                               deployment_config=self._deployment_config_path)
                if diff:
                    with view.store.connect() as conn:
                        conn.execute("BEGIN")
                        from .pool_runtime import task_ids
                        from .snapshot import _public_ref

                        if any(_public_ref("TASK", leaf) == req["task_ref"] for leaf in task_ids(conn)):
                            return {"ok": False, "code": "board_diff_not_ready"}
                        if "card" not in req and "readable" not in req:
                            return read_sealed_diff(self, conn, req["task_ref"], req["role"])
                        return read_sealed_diff(self, conn, req["task_ref"], req.get("role"),
                                                card_id=req.get("card"), readable=req.get("readable") is True,
                                                **({"file": req["file"]} if "file" in req else {}))
                if bakeoff:
                    with view.store.connect() as conn:
                        conn.execute("BEGIN")
                        return read_sealed_bakeoff_proposals(
                            self, conn, req["task_ref"], roles=req.get("roles"),
                        )
                awaiting_approval = False
                runner_states = {}
                quota = {}
                task_queue = None
                selected_task_id = None
                if self._production_mode:
                    from .headless_coordinator import public_runner_states
                    from .im_notify import approval_waiting
                    from .quota_telemetry import read_protected_quota
                    from .shared_task_start import _has_table, queue_projection

                    runner_states = public_runner_states(self)
                    quota = read_protected_quota(deployment)
                    with view.store.connect() as conn:
                        conn.execute("PRAGMA query_only=ON")
                        conn.execute("BEGIN")
                        awaiting_approval = approval_waiting(conn, session, self._approval_queue)
                        task_queue = queue_projection(conn, session)
                        if "task_ref" in req:
                            from .snapshot import _public_ref

                            if not _has_table(conn, "shared_task_drafts"):
                                return {"ok": False, "code": "board_task_not_found"}
                            matches = [row[0] for row in conn.execute(
                                "SELECT task_id FROM shared_task_drafts WHERE desktop_session=? AND state='committed' "
                                "AND task_id IS NOT NULL", (session,),
                            ) if _public_ref("TASK", row[0]) == req["task_ref"]]
                            if len(matches) != 1:
                                return {"ok": False, "code": "board_task_not_found"}
                            selected_task_id = matches[0]
                elif "task_ref" in req:
                    return {"ok": False, "code": "board_bad_request"}
                # Zero-drift read-through snapshot cache keyed by the 20-byte SQLite header
                # (file change counter at offset 24..27 + size + schema cookie at 40..43) plus
                # dynamic runtime state. Holds zero persistent SQLite handles.
                cache_key = None
                try:
                    db_path = self.store.db_path
                    journal_active = db_path.with_name(db_path.name + "-journal").exists()
                    if not journal_active and db_path.is_file():
                        st = db_path.stat()
                        with db_path.open("rb") as fh:
                            fh.seek(24)
                            sql_hdr = fh.read(20)
                        if len(sql_hdr) == 20:
                            from .headless_coordinator import dsh_sandbox_status, public_live_progress

                            dyn = json.dumps(
                                [
                                    runner_states, quota, awaiting_approval, task_queue, self._zcode_registered(),
                                    public_live_progress(self), dsh_sandbox_status(self, "dsh"),
                                    int(time.monotonic() // 2),
                                ],
                                sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                            )
                            cache_key = (
                                deployment["deployment_id"], session, selected_task_id,
                                st.st_ino, st.st_size, sql_hdr, dyn,
                            )
                except OSError:
                    cache_key = None
                cached = getattr(self, "_board_snapshot_cache", None)
                if cache_key is not None and cached is not None and cached[0] == cache_key:
                    snapshot = json.loads(cached[1])
                else:
                    snapshot = to_kimi_2_2(build_shared_snapshot(
                        view, production=self._production_mode, runner_states=runner_states,
                        awaiting_approval=awaiting_approval, quota=quota, zcode_enrolled=self._zcode_registered(),
                        runtime_service=self, task_id=selected_task_id))
                    if task_queue is not None:
                        snapshot["taskQueue"] = task_queue
                    if cache_key is not None:
                        self._board_snapshot_cache = (cache_key, json.dumps(snapshot, ensure_ascii=False))
        except (DomainError, OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            return {"ok": False, "code": unavailable}
        return {"ok": True, "deploymentId": deployment["deployment_id"], "snapshot": snapshot}

    def handle_coordinator_pipe_request(self, req: dict[str, Any], caller_token: Any) -> dict[str, Any]:
        """受保护协调器唯一写入进程命名管道分发：按完整授权矩阵默认拒绝未登记操作，统一承载受控业务、权威 MCP 与提权管理操作。"""
        op = str(req.get("op") or "").strip().lower()
        matrix_entry = self.COORDINATOR_AUTH_MATRIX.get(op)
        if matrix_entry is None:
            return {"ok": False, "code": "unknown_coordinator_op", "error": f"未列入协调器授权矩阵的操作，默认拒绝：{op}"}
        if not matrix_entry.get("enabled", False):
            return {
                "ok": False,
                "code": str(matrix_entry.get("disabled_code") or "raw_pipe_op_disabled"),
                "error": str(matrix_entry.get("reason") or f"协调器已关闭原始管道操作：{op}"),
            }
        if op == 'shared_pilot_step' and not self._shared_ledger_test:
            return {'ok': False, 'code': 'approval_endpoint_disabled'}
        if matrix_entry["category"] == "verifier":
            from .verifier_runner import handle_rpc as handle_verifier_rpc

            with self.store.lock(), self.op_lock:
                return handle_verifier_rpc(self, req, caller_token)
        if caller_token is not None:
            dep_v = getattr(self, "__dict__", {}).get("_deployment")
            if not isinstance(dep_v, dict) and getattr(self, "_deployment_config_path", None) is not None:
                try:
                    dep_v, _ = self._load_deployment()
                except (DomainError, OSError, ValueError):
                    dep_v = None
            v_sid = (dep_v or {}).get("verifier_client_sid") if isinstance(dep_v, dict) else None
            if isinstance(v_sid, str) and v_sid and v_sid == getattr(caller_token, "user_sid", None):
                return {"ok": False, "code": "verifier_scope_denied", "error": "独立核验账号仅限原生验证通道"}
        if op in ("board_snapshot", "board_diff", "board_bakeoff_proposals"):
            return self._shared_board_snapshot(req, caller_token)
        if matrix_entry["category"] == "headless":
            from .headless_coordinator import handle

            return handle(self, req, caller_token)
        if op == "accept_ready":
            return self._production_accept_ready(req, caller_token)
        if matrix_entry["category"] == "native_rebind":
            from .native_rebind import handle_binding

            role = "dsh" if op == "dsh_binding" else "opencode"
            if req.get("op") != op or (role == "opencode" and not self._opencode_enabled()):
                return {"ok": False, "code": "rebind_endpoint_unavailable"}
            return handle_binding(self, req, caller_token, role)
        if matrix_entry["category"] == "opencode":
            from .opencode_pilot import handle_wake

            if not self._opencode_enabled() or req.get("op") != op:
                return {"ok": False, "code": "approval_endpoint_disabled"}
            return handle_wake(self, req, caller_token)
        if matrix_entry["category"] == "kimiwork":
            requested = req.get("endpoint_id")
            if requested is None and not self._shared_ledger_test:
                requested = self._manual_hook_endpoint()
            runtime = self._manual_runtime_for(requested)
            if runtime is None or req.get("op") != op:
                return {"ok": False, "code": "approval_endpoint_disabled"}
            deployment, _ = self._load_deployment()
            if self._shared_ledger_test and not self._approval_deployment_matches(deployment):
                return {"ok": False, "code": "approval_unavailable"}
            wire = {key: value for key, value in req.items() if key != "endpoint_id"}
            return runtime.handle(wire, caller_token)
        if self._medium_dsh_sid:
            from .admin_auth import AdminTokenContext
            if (not isinstance(caller_token, AdminTokenContext) or not caller_token.identity_complete
                    or not caller_token.user_sid or caller_token.source != "windows_named_pipe_client_token"):
                return {"ok": False, "code": "approval_os_identity_required", "error": "需要已核验的管道 Windows 令牌"}
            if caller_token.user_sid == self._medium_dsh_sid:
                allowed = ("list_mcp_tasks", "read_mcp_inbox", "claim_mcp_task", "submit_mcp_result",
                           "approval_request", "approval_status")
                if getattr(self, "_shared_ledger_test", False):
                    allowed += ("send_mcp_message",)
                if getattr(self, "_production_task_preauth", False):
                    allowed += ("propose_task", "task_draft_status", "pending_drafts_summary", "task_conclusions_summary",
                                "blueprint_context", "export_project_bundle", "register_blueprint_revision", "cancel_managed_task",
                                "retry_pool_card", "task_final_reapply", "approval_history_summary", "enqueue_controller_switch",
                                "enqueue_rebind_request", "enqueue_policy_request", "enqueue_cli_repin")
                high_decision_path = (
                    getattr(self, "_approval_desktop_mode", "separate_session") == "same_desktop_high"
                    and (op in ("approval_pending", "approval_decide", "approval_history",
                                "approval_set_policy", "approval_switch_controller", "rebind_session") or
                         (op == 'shared_pilot_step' and self._shared_ledger_test))
                )
                if op not in allowed and not high_decision_path:
                    return {"ok": False, "code": "approval_dsh_scope_denied", "error": "指定 DSH SID 只允许专用调用"}
        if op in ("approval_history", "approval_history_summary"):
            return self._handle_approval_history_readonly(op, req, caller_token)
        if matrix_entry["category"] == "approval":
            return self._handle_approval(op, req, caller_token)
        if self.source == "real" and op in ("accept_intent", "accept_task"):
            approval_dep, _ = self._load_deployment()
            if self._approval_sid or (approval_dep or {}).get("approval_client_sid"):
                if (not self._shared_ledger_test or not approval_dep
                        or not self._approval_deployment_matches(approval_dep)):
                    return {"ok": False, "code": "approval_accept_disabled", "error": "第①项试点不开放终验"}
                try:
                    self._require_acceptor_signer(approval_dep, caller_token)
                except DomainError as exc:
                    return exc.as_dict()
        if self._approval_sid:
            if (getattr(caller_token, "user_sid", None) == self._approval_sid
                    and self._approval_desktop_mode != "same_desktop_high"):
                return {"ok": False, "code": "approval_identity_denied", "error": "确认账号仅限本机审批"}
        if caller_token is not None and op not in ("accept_intent", "accept_task"):
            dep, _ = self._load_deployment()
            signer_sid = (dep or {}).get("acceptor_client_sid")
            if signer_sid and signer_sid == getattr(caller_token, "user_sid", None):
                return {"ok": False, "code": "acceptor_signer_scope", "error": "独立签发账号只允许读签发材料和提交终验"}
        category = matrix_entry["category"]
        if category == "admin":
            return self.handle_admin_pipe_request(req, caller_token)
        if category == "mcp":
            try:
                if self._opencode_enabled():
                    with self.store.lock(), self.op_lock:
                        return self._handle_coordinator_mcp_tool(op, req, caller_token=caller_token)
                with self.op_lock:
                    return self._handle_coordinator_mcp_tool(op, req, caller_token=caller_token)
            except DomainError as exc:
                return exc.as_dict()
        grant = req.get("grant")
        args = req.get("args") if isinstance(req.get("args"), dict) else {}
        if category == "readonly":
            try:
                if op == "accept_intent":
                    if (set(args) not in ({"task_id"}, {"task_id", "reapply"},
                                          {"task_id", "reapply", "abandon_request_id"})
                            or not isinstance(args["task_id"], str)
                            or ("reapply" in args and args["reapply"] is not True)
                            or ("abandon_request_id" in args and
                                (not isinstance(args["abandon_request_id"], str) or
                                 not re.fullmatch(r"final-[a-f0-9]{24}", args["abandon_request_id"])))):
                        raise DomainError("bad_accept_intent", "终验签发材料只接受指定任务 ID", exit_code=EXIT_USAGE)
                    if self.source == 'real' and self._shared_ledger_test:
                        return self._shared_final_intent(args['task_id'], caller_token, reapply=args.get('reapply', False),
                                                         abandon_request_id=args.get('abandon_request_id', ''))
                    if 'reapply' in args:
                        raise DomainError("bad_accept_intent", "仅共享试点支持重新申请", exit_code=EXIT_USAGE)
                    return self._public_acceptor_intent(args["task_id"], caller_token)
                if op == "status":
                    dep_st, _ = self._load_deployment()
                    if self.source == "real" and dep_st is None:
                        return {
                            "ok": False,
                            "code": "deployment_config_missing",
                            "error": "无法读取可验证部署配置，拒绝返回协调器状态",
                        }
                    caller_sid = str(getattr(caller_token, "user_sid", "") or "").strip() if caller_token is not None else ""
                    if dep_st is not None:
                        privileged_sids = set(dep_st.get("allowed_admin_sids") or [])
                        if dep_st.get("service_sid"):
                            privileged_sids.add(str(dep_st["service_sid"]))
                        if not caller_sid or caller_sid not in privileged_sids:
                            return {
                                "ok": False,
                                "code": "status_unauthorized",
                                "error": "普通客户端禁止通过共享管道读取全任务状态（请使用受控 MCP 自身作用域视图）",
                            }
                    raw_st = self.status(task_id=args.get("task_id"))
                    # 管道状态视图脱敏：绝不跨端泄露明文消息正文与完整原会话 ID
                    safe_branches = []
                    for br in raw_st.get("branches") or []:
                        b_copy = dict(br)
                        if isinstance(b_copy.get("target"), dict):
                            b_copy["target"] = {
                                "host": b_copy["target"].get("host") or "",
                                "session_id": mask_session(str(b_copy["target"].get("session_id") or "")),
                            }
                        safe_branches.append(b_copy)
                    safe_msgs = [
                        {
                            "msg_id": m.get("msg_id"), "task_id": m.get("task_id"),
                            "from_role": m.get("from_role"), "to_role": m.get("to_role"),
                            "kind": m.get("kind"), "state": m.get("state"),
                            "attempt_no": m.get("attempt_no"), "created_at": m.get("created_at"),
                        }
                        for m in (raw_st.get("messages") or [])
                    ]
                    return {
                        "ok": True,
                        "task": raw_st.get("task"),
                        "branches": safe_branches,
                        "messages": safe_msgs,
                        "receipts": [{"receipt_id": r.get("receipt_id"), "role": r.get("role"),
                                      "kind": r.get("kind"), "state": r.get("state")}
                                     for r in (raw_st.get("receipts") or [])],
                        "candidate": raw_st.get("candidate") or {},
                    }
                return {"ok": False, "code": "unknown_coordinator_op", "error": f"不支持的只读操作：{op}"}
            except DomainError as exc:
                return exc.as_dict()
        if category == "coordinator_ops":
            try:
                grant_role, (check_state_cb, consume_cb, consume_state) = self._verify_coordinator_op_grant(op, args, grant)
                # 对 answer_message 前置核验目标任务/分支可投递性，避免不可投递目标提前写 message.created 或消费合法 nonce
                if op == "answer_message":
                    tid_ans = str(args.get("task_id") or "").strip()
                    mid_ans = str(args.get("msg_id") or args.get("message_id") or "").strip()
                    orig_m = self.store.row("messages", msg_id=mid_ans)
                    if not orig_m:
                        raise DomainError("message_not_found", f"消息不存在：{mid_ans}")
                    task_ans = self.task(tid_ans)
                    if self._cancel_locked(task_ans):
                        raise DomainError("cancel_locked", "任务处于取消流程，拒绝答复投递", exit_code=EXIT_BLOCKED)
                    recv_branch = self.branch(tid_ans, str(orig_m["from_role"]))
                    recv_att_no = int(recv_branch.get("current_attempt") or 0)
                    if recv_att_no <= 0 or recv_branch["status"] not in ("running", "queued", "claimed"):
                        raise DomainError("target_not_ready", f"接收端当前不可投递：{recv_branch['status']}", exit_code=EXIT_BLOCKED)
                    recv_att = self.attempt(tid_ans, str(orig_m["from_role"]), recv_att_no)
                    recv_bind = self.binding(recv_branch.get("session_key") or str(orig_m["from_role"])) or {}
                    if not self._same_attempt_target(recv_att, recv_bind):
                        raise DomainError("rebound_requires_new_attempt", "接收端会话已换绑，拒绝答复投递", exit_code=EXIT_BLOCKED)
                with self._with_proof_consumer(consume_cb, state_guard=check_state_cb):
                    if op == "poll":
                        tid = str(args.get("task_id") or "").strip() or None
                        res = self.poll(task_id=tid)
                    elif op == "verify_delivery":
                        res = self.verify_delivery(
                            task_id=str(args.get("task_id") or "").strip(),
                            role=str(args.get("role") or "").strip(),
                            actor=args.get("actor") or grant_role,
                        )
                    elif op == "answer_message":
                        res = self.answer_message(
                            task_id=str(args.get("task_id") or "").strip(),
                            msg_id=str(args.get("msg_id") or args.get("message_id") or "").strip(),
                            from_role=str(args.get("from_role") or grant_role).strip(),
                            body=str(args.get("body") or ""),
                            refs=args.get("refs") if isinstance(args.get("refs"), list) else (),
                            msg_id_new=str(args.get("msg_id_new") or ""),
                            actor=args.get("actor") or grant_role,
                        )
                    elif op == "verify_message":
                        res = self.verify_message(
                            task_id=str(args.get("task_id") or "").strip(),
                            msg_id=str(args.get("msg_id") or args.get("message_id") or "").strip(),
                            actor=args.get("actor") or grant_role,
                        )
                    else:
                        return {"ok": False, "code": "unknown_coordinator_op", "error": f"不支持的协调器运行操作：{op}"}
                # 仅当业务成功（res.get("ok")）且未触发写库（例如 poll 无排队项）时，在独立 BEGIN IMMEDIATE 事务中复核代次并消费 nonce
                if res.get("ok") and not consume_state["consumed"]:
                    with self.store.connect() as conn_fin:
                        conn_fin.execute("BEGIN IMMEDIATE")
                        try:
                            consume_cb(conn_fin)
                            conn_fin.execute("COMMIT")
                        except Exception:
                            conn_fin.execute("ROLLBACK")
                            raise
                return res
            except DomainError as exc:
                return exc.as_dict()
        self.set_operation_grant(grant if isinstance(grant, dict) else None)
        try:
            if op == "bind":
                return self.bind(
                    role=str(args.get("role") or ""),
                    host=str(args.get("host") or ""),
                    session_id=str(args.get("session_id") or ""),
                    title=str(args.get("title") or ""),
                    evidence=args.get("evidence") if isinstance(args.get("evidence"), dict) else None,
                    verified=bool(args.get("verified", False)),
                    affected=args.get("affected") if isinstance(args.get("affected"), (list, tuple)) else ([str(args.get("affected"))] if str(args.get("affected") or "").strip() else ()),
                    blocked_reason=str(args.get("blocked_reason") or ""),
                    account=str(args.get("account") or ""),
                    workspace=str(args.get("workspace") or ""),
                    host_version=str(args.get("host_version") or ""),
                    transport=str(args.get("transport") or "synthetic"),
                    evidence_path=str(args.get("evidence_path") or ""),
                    capabilities=args.get("capabilities") if isinstance(args.get("capabilities"), list) else (),
                    manifest_hash=str(args.get("manifest_hash") or ""),
                    harness=str(args.get("harness") or ""),
                    actor=args.get("actor"),
                )
            if op == "revoke_binding":
                return self.revoke_binding(
                    role=str(args.get("role") or ""),
                    reason=str(args.get("reason") or "revoked"),
                    actor=args.get("actor"),
                )
            if op == "switch_controller":
                res = self.set_control_role(str(args.get("new_role") or ""), actor=args.get("actor"))
                # 常驻唯一协调器进程在合法移交主控后同步自身控制态，避免后续合法请求永久 controller_stale
                self.control_role, self._bound_control_gen = self._read_live_control_state()
                self._bound_control_role = self.control_role
                return res
            if op == "create_task":
                return self.create_task(
                    title=str(args.get("title") or ""),
                    scope=str(args.get("scope") or ""),
                    candidate=args.get("candidate") if isinstance(args.get("candidate"), dict) else None,
                    plan=args.get("plan") if isinstance(args.get("plan"), list) else None,
                    actor=args.get("actor"),
                    allow_multiple=bool(args.get("allow_multiple", False)),
                    require_plan_confirm=bool(args.get("require_plan_confirm", False)),
                )
            if op == "confirm_plan":
                exp_v = args.get("expected_version")
                return self.confirm_plan(
                    task_id=str(args.get("task_id") or ""),
                    actor=args.get("actor"),
                    expected_version=int(exp_v) if exp_v is not None else None,
                    expected_digest=str(args.get("expected_digest") or ""),
                )
            if op == "update_scope":
                return self.update_scope(
                    task_id=str(args.get("task_id") or ""),
                    scope=str(args.get("scope") or ""),
                    actor=args.get("actor"),
                )
            if op == "update_candidate":
                return self.update_candidate(
                    task_id=str(args.get("task_id") or ""),
                    candidate=args.get("candidate") if isinstance(args.get("candidate"), dict) else {},
                    observed=args.get("observed") if isinstance(args.get("observed"), dict) else None,
                    actor=args.get("actor"),
                )
            if op == "dispatch":
                return self.dispatch(
                    task_id=str(args.get("task_id") or ""),
                    roles=args.get("roles") if isinstance(args.get("roles"), list) else None,
                    actor=args.get("actor"),
                    observed_candidate=args.get("observed_candidate") if isinstance(args.get("observed_candidate"), dict) else None,
                    isolated_retry=args.get("isolated_retry"),
                )
            if op == "timeout":
                att_no = args.get("attempt_no")
                return self.timeout(
                    task_id=str(args.get("task_id") or ""),
                    role=str(args.get("role") or ""),
                    attempt_no=int(att_no) if att_no is not None else None,
                    note=str(args.get("note") or ""),
                    actor=args.get("actor"),
                )
            if op == "stop_confirm":
                att_no = args.get("attempt_no")
                return self.stop_confirm(
                    task_id=str(args.get("task_id") or ""),
                    role=str(args.get("role") or ""),
                    attempt_no=int(att_no) if att_no is not None else None,
                    evidence=str(args.get("evidence") or ""),
                    children_stopped=bool(args.get("children_stopped", False)),
                    children_evidence=str(args.get("children_evidence") or ""),
                    actor=args.get("actor"),
                )
            if op == "cancel_request":
                return self.cancel_request(
                    task_id=str(args.get("task_id") or ""),
                    reason=str(args.get("reason") or ""),
                    actor=args.get("actor"),
                )
            if op == "cancel_stop":
                att_no = args.get("attempt_no")
                return self.cancel_stop(
                    task_id=str(args.get("task_id") or ""),
                    role=str(args.get("role") or ""),
                    attempt_no=int(att_no) if att_no is not None else None,
                    evidence=str(args.get("evidence") or ""),
                    children_stopped=bool(args.get("children_stopped", False)),
                    children_evidence=str(args.get("children_evidence") or ""),
                    actor=args.get("actor"),
                )
            if op == "cancel_confirm":
                return self.cancel_confirm(
                    task_id=str(args.get("task_id") or ""),
                    reason=str(args.get("reason") or ""),
                    actor=args.get("actor"),
                )
            if op == "review":
                att_no = args.get("attempt_no")
                return self.review(
                    task_id=str(args.get("task_id") or ""),
                    role=str(args.get("role") or ""),
                    decision=str(args.get("decision") or ""),
                    note=str(args.get("note") or ""),
                    attempt_no=int(att_no) if att_no is not None else None,
                    handback_id=str(args.get("handback_id") or ""),
                    receipt_id=str(args.get("receipt_id") or ""),
                    actor=args.get("actor"),
                )
            if op == "set_wake_state":
                return self.set_wake_state(
                    task_id=str(args.get("task_id") or ""),
                    role=str(args.get("role") or ""),
                    state=str(args.get("state") or ""),
                    detail=str(args.get("detail") or ""),
                    count_attempt=bool(args.get("count_attempt", False)),
                    actor=args.get("actor"),
                )
            if op == "accept_task":
                signed = args.get("acceptor_grant") if isinstance(args.get("acceptor_grant"), dict) else None
                result = self.accept_task(
                    task_id=str(args.get("task_id") or ""),
                    note=str(args.get("note") or ""),
                    actor=args.get("actor"),
                    acceptor_token=str(args.get("acceptor_token") or ""),
                    acceptor_grant=signed,
                    pipe_caller_token=caller_token,
                )
                if signed and "evidence_sha256" in signed:
                    applied = bool(result.get("applied"))
                    return {"ok": True, "applied": applied, "duplicate": not applied,
                            "task_id": result["task"]["task_id"],
                            "grant_sha256": digest(signed) if applied else None}
                return result
            return {"ok": False, "code": "unknown_coordinator_op", "error": f"不支持的协调器操作：{op}"}
        except DomainError as exc:
            return exc.as_dict()
        finally:
            self.set_operation_grant(None)

    @_state_locked
    @_serialized
    def configure_acceptor_trust_root(
        self,
        *,
        token: str = "",
        token_sha256: str = "",
        valid_until: str = "",
        admin_token: str = "",
        subject: str = "codex",
        issuer_id: str = "",
        request_id: str = "",
        caller_token: Any = None,
    ) -> dict[str, Any]:
        """独立配置或轮换 Codex 终验信任根。

        - 若存在受控部署配置（deployment.json），强制走经 Windows 访问令牌核验的显式首次登记/轮换；
        - 真实模式（source='real'）下缺失受控部署配置时，拒绝未核验的首次登记（保持未就绪）；
        - 仅纯合成无部署夹具保留向下兼容状态机测试路径。
        """
        dep, _ = self._load_deployment()
        if dep is not None:
            cur = self.acceptor_trust_root()
            if cur is None:
                return self.enroll_acceptor_trust_root(
                    token=token, token_sha256=token_sha256, issuer_id=issuer_id,
                    request_id=request_id, valid_until=valid_until, caller_token=caller_token,
                )
            return self.rotate_acceptor_trust_root(
                token=token, token_sha256=token_sha256, issuer_id=issuer_id,
                valid_until=valid_until, caller_token=caller_token,
            )
        if self.source == "real" or self._deployment_config_path is not None:
            raise DomainError(
                "deployment_config_missing",
                "真实模式下首次登记或维护终验信任根必须通过受控部署配置与 Windows 提权管理员入口（禁止无配置自动/TOFU 登记）",
                exit_code=EXIT_BLOCKED,
            )
        import hmac

        subj = str(subject or "codex").strip().lower()
        if subj != "codex":
            raise DomainError("bad_subject", "终验信任根主体仅允许 codex", exit_code=EXIT_USAGE)
        new_hash = str(token_sha256 or "").strip().lower()
        if token.strip():
            new_hash = hashlib.sha256(token.strip().encode("utf-8")).hexdigest().lower()
        if not valid_sha256(new_hash):
            raise DomainError("bad_acceptor_root", "必须提供有效终验令牌或其 64 位 SHA-256 摘要", exit_code=EXIT_USAGE)
        vu = str(valid_until or "").strip()
        if vu and parse_timestamp(vu) is None:
            raise DomainError("bad_acceptor_root", "valid_until 必须是可解析时间", exit_code=EXIT_USAGE)
        now = utcnow()
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_control_tables(conn)
                self._require_unbound_acceptor_fixture(conn)
                existing = conn.execute(
                    "SELECT token_sha256, revoked_at, generation, valid_until FROM acceptor_trust_root WHERE id = 1"
                ).fetchone()
                if existing:
                    cur_hash = str(existing[0] or "").strip().lower()
                    cur_revoked = str(existing[1] or "").strip()
                    cur_gen = int(existing[2] or 1)
                    cur_vu = str(existing[3] or "").strip()
                    if cur_revoked:
                        raise DomainError(
                            "acceptor_root_revoked",
                            "当前终验信任根已撤销，禁止凭已撤销旧凭证原地复活或覆盖",
                            exit_code=EXIT_BLOCKED,
                        )
                    if cur_vu:
                        exp_vu = parse_timestamp(cur_vu)
                        if exp_vu is None or datetime.now(timezone.utc) > exp_vu:
                            raise DomainError(
                                "acceptor_root_expired",
                                "当前终验信任根已过期，禁止凭过期旧凭证轮换续期",
                                exit_code=EXIT_BLOCKED,
                            )
                    supplied_admin = (admin_token or os.environ.get("TRISESSION_CODEX_ACCEPT_TOKEN", "")).strip()
                    if not supplied_admin:
                        raise DomainError("acceptor_root_unauthorized",
                                          "轮换或重设终验信任根必须提供当前可信终验凭证",
                                          exit_code=EXIT_BLOCKED)
                    supplied_hash = hashlib.sha256(supplied_admin.encode("utf-8")).hexdigest().lower()
                    if not hmac.compare_digest(supplied_hash, cur_hash):
                        raise DomainError("acceptor_root_unauthorized",
                                          "当前终验凭证校验失败，拒绝修改终验信任根",
                                          exit_code=EXIT_BLOCKED)
                    next_gen = cur_gen + 1
                else:
                    ctrl_row = conn.execute("SELECT control_role FROM control_state WHERE id = 1").fetchone()
                    live_ctrl_tx = str(ctrl_row[0]).strip().lower() if ctrl_row else "codex"
                    if live_ctrl_tx != "codex" or self._bound_control_role != "codex":
                        raise DomainError(
                            "acceptor_root_unauthorized",
                            f"当前主控 {live_ctrl_tx} 无权首次初始化独立 Codex 终验信任根（防止 TOFU 抢注）",
                            exit_code=EXIT_BLOCKED,
                        )
                    next_gen = 1
                conn.execute(
                    "INSERT INTO acceptor_trust_root(id, subject, token_sha256, valid_until, revoked_at, generation, updated_at) "
                    "VALUES (1, ?, ?, ?, '', ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET subject=excluded.subject, token_sha256=excluded.token_sha256, "
                    "valid_until=excluded.valid_until, revoked_at='', generation=excluded.generation, "
                    "updated_at=excluded.updated_at",
                    (subj, new_hash, vu, next_gen, now),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {
            "ok": True, "subject": subj, "generation": next_gen,
            "valid_until": vu, "revoked_at": "", "updated_at": now,
        }

    @staticmethod
    def _require_unbound_acceptor_fixture(conn: sqlite3.Connection) -> None:
        ledger = conn.execute("SELECT deployment_id FROM ledger_meta WHERE id = 1").fetchone()
        root = conn.execute(
            "SELECT deployment_id, public_session_sha256 FROM acceptor_trust_root WHERE id = 1"
        ).fetchone()
        if (ledger and ledger[0]) or (root and (root[0] or root[1])):
            raise DomainError("deployment_config_missing", "受控账本的终验信任根维护要求有效部署配置",
                              exit_code=EXIT_BLOCKED)

    @_state_locked
    @_serialized
    def revoke_acceptor_trust_root(
        self,
        *,
        reason: str = "revoked",
        admin_token: str = "",
        deployment_id: str = "",
        ledger_instance_id: str = "",
        caller_token: Any = None,
    ) -> dict[str, Any]:
        """独立撤销终验信任根；有受控部署配置或真实模式下强制核验 Windows 管理员令牌，撤销后旧凭证永久拉黑。"""
        import hmac

        dep, _ = self._load_deployment()
        eff_caller = None
        if dep is not None:
            dep, eff_caller = self._require_admin_and_deployment(
                caller_token, deployment_id=deployment_id, ledger_instance_id=ledger_instance_id
            )
        elif self.source == "real" or self._deployment_config_path is not None:
            raise DomainError(
                "deployment_config_missing",
                "真实模式下撤销终验信任根必须通过受控部署配置与 Windows 提权管理员入口",
                exit_code=EXIT_BLOCKED,
            )
        now = utcnow()
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_control_tables(conn)
                if dep is None:
                    self._require_unbound_acceptor_fixture(conn)
                existing = conn.execute(
                    "SELECT token_sha256, revoked_at, generation FROM acceptor_trust_root WHERE id = 1"
                ).fetchone()
                if not existing:
                    raise DomainError("acceptor_root_missing", "终验信任根尚未配置", exit_code=EXIT_BLOCKED)
                cur_hash = str(existing[0] or "").strip().lower()
                cur_gen = int(existing[2] or 1)
                if dep is None:
                    supplied_admin = (admin_token or os.environ.get("TRISESSION_CODEX_ACCEPT_TOKEN", "")).strip()
                    if not supplied_admin:
                        raise DomainError("acceptor_root_unauthorized",
                                          "撤销终验信任根必须提供当前可信终验凭证",
                                          exit_code=EXIT_BLOCKED)
                    supplied_hash = hashlib.sha256(supplied_admin.encode("utf-8")).hexdigest().lower()
                    if not hmac.compare_digest(supplied_hash, cur_hash):
                        raise DomainError("acceptor_root_unauthorized",
                                          "当前终验凭证校验失败，拒绝撤销终验信任根",
                                          exit_code=EXIT_BLOCKED)
                next_gen = cur_gen + 1
                conn.execute(
                    "UPDATE acceptor_trust_root SET revoked_at=?, generation=?, updated_at=? WHERE id=1",
                    (now, next_gen, now),
                )
                if cur_hash:
                    conn.execute(
                        "INSERT OR REPLACE INTO revoked_acceptor_materials(token_sha256, revoked_at) VALUES (?, ?)",
                        (cur_hash, now),
                    )
                actor_label = (
                    f"win-admin:{eff_caller.redacted().get('sidDigest', '')}"
                    if eff_caller is not None else "acceptor-admin"
                )
                conn.execute(
                    "INSERT INTO events(ts, type, task_id, role, actor, payload) VALUES (?, ?, '', 'codex', ?, ?)",
                    (now, "acceptor_root.revoked", actor_label, canonical({
                        "generation": next_gen, "reason": reason,
                    })),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {"ok": True, "revoked_at": now, "generation": next_gen, "reason": reason}

    @staticmethod
    def _acceptance_evidence_digest(conn: sqlite3.Connection, task_id: str, *, accepted_history: bool = False) -> str:
        """Freeze task scope, current branches, and accepted evidence for an independent signature."""
        task = conn.execute(
            "SELECT scope, candidate_json, plan_json FROM tasks WHERE task_id = ?", (task_id,),
        ).fetchone()
        if task is None:
            raise DomainError("task_not_found", "终验授权的任务不存在", exit_code=EXIT_BLOCKED)
        plan = conn.execute(
            "SELECT plan_version, plan_digest FROM plan_confirmations WHERE task_id = ?", (task_id,),
        ).fetchone()
        branches = conn.execute(
            "SELECT b.role, b.session_key, b.current_attempt, a.binding_generation, a.receipt_id, a.worktree_json "
            "FROM branches AS b LEFT JOIN attempts AS a ON a.task_id = b.task_id AND a.role = b.role "
            "AND a.attempt_no = b.current_attempt WHERE b.task_id = ? ORDER BY b.role", (task_id,),
        )
        receipts = conn.execute(
            "SELECT role, attempt_no, kind, receipt_id, handback_id, payload_sha256, content_sha256 "
            "FROM receipts WHERE task_id = ? AND state = 'accepted' AND kind IN ('handback', 'review') "
            "ORDER BY role, attempt_no, kind, receipt_id", (task_id,),
        )
        evidence = {
            "task": list(task),
            "plan": list(plan) if plan else [],
            "branches": [list(row) for row in branches],
            "receipts": [list(row) for row in receipts],
        }
        from .shared_final import task_routing
        lead, read_only, blueprint_digest = task_routing(conn, task_id, accepted_history=accepted_history)
        if lead != "codex":
            evidence["leadRole"] = lead
        if read_only:
            evidence["readOnlyRoles"] = sorted(read_only)
        if blueprint_digest:
            evidence["blueprintDigest"] = blueprint_digest
        has_zcode = any(row[0] == "zcode" for row in evidence["branches"])
        if blueprint_digest or has_zcode:
            from .shared_task_start import approved_card

            card = approved_card(conn, task_id)
            if card and "cards" in card["draft"]:
                from .dispatch_pool import final_material

                evidence["poolFinal"] = final_material(conn, task_id, card["draft"])
            if has_zcode and card and card.get("zcodePinDigest"):
                evidence["zcodePinDigest"] = card["zcodePinDigest"]
        return digest(evidence)

    @staticmethod
    def _require_acceptor_signer(dep: dict[str, Any], caller_token: Any) -> None:
        from .admin_auth import AdminTokenContext, matches_service_worker_identity

        expected_sid = dep.get("acceptor_client_sid")
        source = "windows_named_pipe_client_token"
        if isinstance(caller_token, AdminTokenContext):
            if dep.get("production_mode") is True:
                if matches_service_worker_identity(caller_token, expected_sid, production=True, source=source):
                    return
            elif (expected_sid and caller_token.source == source and caller_token.user_sid == expected_sid
                  and caller_token.identity_complete and not (caller_token.admin_group_present
                                                             or caller_token.is_admin or caller_token.elevated)):
                return
        raise DomainError("acceptor_signer_unauthorized", "终验签发只允许登记的独立 Windows 签发账号",
                          exit_code=EXIT_BLOCKED)

    def _production_accept_ready(self, req: dict[str, Any], caller_token: Any) -> dict[str, Any]:
        from .shared_final import shared_final_summary_from_snapshot

        if not self._production_mode or not self._shared_ledger_test or set(req) not in ({"op"}, {"op", "task_id"}):
            return {"ok": False, "code": "production_accept_discovery_disabled"}
        task_id = req.get("task_id", "")
        if "task_id" in req and (not isinstance(task_id, str) or not re.fullmatch(r"T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6}", task_id)):
            return {"ok": False, "code": "bad_accept_intent"}
        try:
            dep, _ = self._load_deployment()
            if not self._approval_deployment_matches(dep):
                return {"ok": False, "code": "approval_unavailable"}
            self._require_acceptor_signer(dep, caller_token)
            with self.store.connect() as conn:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
                if task_id:
                    committed = conn.execute("SELECT 1 FROM tasks WHERE task_id=? AND source='real' "
                                             "AND acceptance_state='accepted'", (task_id,)).fetchone()
                    return {"ok": True, "committed": committed is not None}
                now = time.time()
                has_pool = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='dispatch_pool_runs'").fetchone()
                ignore = ("AND NOT EXISTS (SELECT 1 FROM dispatch_pool_runs r WHERE r.execution_task_id=t.task_id) "
                          if has_pool else "")
                rows = conn.execute(
                    "SELECT t.task_id FROM tasks t LEFT JOIN final_acceptance_approvals a ON a.request_id=("
                    "SELECT request_id FROM final_acceptance_approvals WHERE task_id=t.task_id AND used=0 "
                    "ORDER BY created_at DESC LIMIT 1) WHERE t.source='real' "
                    f"AND coalesce(t.acceptance_state,'')<>'accepted' AND t.status NOT IN {TERMINAL_TASK_STATES} AND t.status<>'paused' "
                    + ignore +
                    "AND coalesce(t.cancel_state,'none') IN ('','none') "
                    "AND (a.request_id IS NULL OR (a.state IN ('pending','approved') AND a.expires_at>? "
                    "AND (a.statement_expires_at IS NULL OR a.statement_expires_at>?))) "
                    "AND (SELECT count(*) FROM branches b WHERE b.task_id=t.task_id "
                    "AND b.status='reviewed' AND b.review_state='accepted' AND b.handback_state='final')="
                    "(SELECT count(*) FROM branches b WHERE b.task_id=t.task_id AND coalesce(b.write_scope,'')<>'scope:readonly') "
                    "ORDER BY CASE WHEN a.state='approved' THEN 0 WHEN a.request_id IS NULL THEN 1 ELSE 2 END, "
                    "t.task_id", (now, now),
                ).fetchall()
                task_ids = []
                for (candidate_id,) in rows:
                    try:
                        shared_final_summary_from_snapshot(conn, candidate_id, deployment_id=dep["deployment_id"],
                                                           ledger_id=dep["ledger_instance_id"], now=now)
                    except (DomainError, KeyError, TypeError, ValueError):
                        continue
                    task_ids.append(candidate_id)
            return {"ok": True, "taskId": task_ids[0] if task_ids else "", "taskIds": task_ids}
        except DomainError as exc:
            return {"ok": False, "code": exc.code}
        except (OSError, sqlite3.Error):
            return {"ok": False, "code": "approval_unavailable"}

    def _shared_final_intent(self, task_id: str, caller_token: Any, *, reapply: bool = False,
                             abandon_request_id: str = '') -> dict[str, Any]:
        """Prepare a persisted card or return its single frozen statement."""
        import base64
        from . import shared_final_approvals as gate
        from .shared_final import shared_final_summary_from_snapshot

        dep, why = self._load_deployment()
        if not dep or not self._approval_deployment_matches(dep):
            raise DomainError('approval_unavailable', '共享终验部署不可用', exit_code=EXIT_BLOCKED)
        self._require_acceptor_signer(dep, caller_token)
        if not isinstance(task_id, str) or not task_id or len(task_id) > 128:
            raise DomainError('bad_accept_intent', '终验任务 ID 无效', exit_code=EXIT_USAGE)
        try:
            # A lost response is recovered from the committed event; never sign again.
            with self.store.connect() as read_conn:
                read_conn.execute('PRAGMA query_only=ON')
                read_conn.execute('BEGIN')
                task = read_conn.execute('SELECT acceptance_state FROM tasks WHERE task_id=?', (task_id,)).fetchone()
                if task and task[0] == 'accepted':
                    rows = read_conn.execute(
                        "SELECT request_id,card_json,consumed_nonce FROM final_acceptance_approvals "
                        "WHERE task_id=? AND used=1 AND result_kind='accepted'", (task_id,),
                    ).fetchall()
                    if len(rows) != 1:
                        return {'ok': False, 'state': 'needs_verification'}
                    request_id, card_json, consumed_nonce = rows[0]
                    card = json.loads(card_json)
                    state = gate.decision_status(read_conn, request_id, card['displayedDigest'])
                    if state != 'committed':
                        return {'ok': False, 'state': 'needs_verification'}
                    return {'ok': True, 'state': 'historical_committed', 'currentVerification': 'needs_verification',
                            'requestId': request_id,
                            'consumedNonceSha256': hashlib.sha256(consumed_nonce.encode('utf-8')).hexdigest()}
            with self.store.lock(), self.op_lock, self.store.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                self._ensure_control_tables(conn)
                task = conn.execute(
                    "SELECT status,cancel_state,acceptance_state FROM tasks WHERE task_id=? AND source='real'",
                    (task_id,),
                ).fetchone()
                if not reapply and task and task[2] != 'accepted' and (
                        task[0] in TERMINAL_TASK_STATES or task[0] == 'paused'
                        or task[1] not in (None, '', 'none')):
                    conn.commit()
                    return {'ok': False, 'code': 'approval_task_inactive'}
                now = time.time()
                latest = gate._latest(conn, task_id)
                superseded = False
                if reapply:
                    explicit_abandon = bool(latest and abandon_request_id and latest[0] == abandon_request_id
                                            and latest[1] == 'approved' and latest[3] is not None)
                    if abandon_request_id and not explicit_abandon:
                        raise PermissionError('final approval to abandon does not match')
                    if not (gate._reapplyable(latest, now) or explicit_abandon and not latest[4]):
                        raise PermissionError('final approval cannot be explicitly renewed')
                    superseded = gate._stale_for_reapply(conn, latest)
                elif latest and not latest[4] and (latest[1] == 'rejected' or gate._expired(latest, now)):
                    conn.commit()
                    return {'ok': False, 'code': 'approval_rejected' if latest[1] == 'rejected' else 'approval_expired'}
                active = conn.execute(
                    "SELECT request_id,summary_json,card_json,state,expires_at,statement_json "
                    "FROM final_acceptance_approvals WHERE task_id=? AND state IN ('pending','approved') "
                    "AND used=0 AND expires_at>? ORDER BY created_at DESC", (task_id, now),
                ).fetchall()
                if len(active) > 1:
                    raise PermissionError('multiple active final approvals')
                if active:
                    request_id, summary_json, card_json, state, _, statement_json = active[0]
                    try:
                        current = gate._same_live_summary(conn, json.loads(summary_json), now) == json.loads(card_json)
                    except (ValueError, PermissionError):
                        current = False
                    if current and state == 'pending':
                        conn.execute('COMMIT')
                        return {'ok': True, 'state': 'pending_human_approval', 'requestId': request_id}
                    if current and state == 'approved':
                        if statement_json:
                            statement = json.loads(statement_json)
                        else:
                            statement = self._public_acceptor_intent(task_id, caller_token, _shared_internal=True,
                                                                     _conn_override=conn)['statement']
                        try:
                            statement = gate.freeze_statement(conn, request_id, statement)
                        except PermissionError:
                            if min(active[0][4], statement['expires_at']) > time.time():
                                raise
                            conn.rollback()
                            return {'ok': False, 'code': 'approval_expired'}
                        conn.execute('COMMIT')
                        return {'ok': True, 'state': 'approved', 'requestId': request_id, 'statement': statement,
                                'canonical_b64': base64.b64encode(canonical(statement).encode('utf-8')).decode('ascii')}
                summary = shared_final_summary_from_snapshot(conn, task_id, deployment_id=dep['deployment_id'],
                                                              ledger_id=dep['ledger_instance_id'], now=now,
                                                              _internal_write_transaction=True)
                card = gate.prepare(conn, summary)
                if superseded:
                    from .approval_history import _has_table

                    origin = (conn.execute(
                        "SELECT desktop_session, json_extract(card_json,'$.draft.projectId') "
                        "FROM shared_task_drafts WHERE task_id=? AND state='committed'",
                        (task_id,),
                    ).fetchone() if _has_table(conn, "shared_task_drafts") else None)
                    gate.record_replaced_final(
                        conn, latest, card["requestId"], task_id=task_id,
                        desktop_session=origin[0] if origin else 0,
                        draft={"projectId": (origin[1] if origin else None) or "proj-default",
                               "leadRole": summary.get("leadRole") or summary.get("lead_role") or "codex"},
                        now=now,
                    )
                conn.execute('COMMIT')
                return {'ok': True, 'state': 'pending_human_approval', 'requestId': card['requestId']}
        except (sqlite3.Error, OSError, ValueError, PermissionError, KeyError, TypeError) as exc:
            raise DomainError('approval_decision_required', '共享终验审批或账本快照未通过核验', exit_code=EXIT_BLOCKED) from exc

    def _public_acceptor_intent(self, task_id: str, caller_token: Any, *,
                                _shared_internal: bool = False, _conn_override=None) -> dict[str, Any]:
        """Read one task's signing statement; final live checks remain in accept_task."""
        import base64

        if self.source == "real" and self._shared_ledger_test and not _shared_internal:
            raise DomainError("shared_codex_origin_not_ready", "六端原会话终验证明尚未接入，拒绝签发陈述",
                              exit_code=EXIT_BLOCKED)

        dep, why = self._load_deployment()
        if dep is None:
            raise DomainError("deployment_config_missing", why, exit_code=EXIT_BLOCKED)
        self._require_acceptor_signer(dep, caller_token)
        if not task_id or len(task_id) > 128:
            raise DomainError("bad_accept_intent", "任务 ID 为空或过长", exit_code=EXIT_USAGE)
        if self.source == 'real' and self._shared_ledger_test and _shared_internal:
            if _conn_override is None or not _conn_override.in_transaction:
                raise DomainError('approval_decision_required', '共享签发必须在审批事务内执行', exit_code=EXIT_BLOCKED)
            matches = _conn_override.execute(
                "SELECT request_id FROM final_acceptance_approvals WHERE task_id=? AND state='approved' "
                "AND used=0 AND expires_at>?", (task_id, time.time()),
            ).fetchall()
            if len(matches) != 1:
                raise DomainError('approval_decision_required', '缺少唯一有效的终验人工批准', exit_code=EXIT_BLOCKED)
        with (nullcontext(_conn_override) if _conn_override is not None else self.store.connect()) as conn:
            if _conn_override is None:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
            root = conn.execute(
                "SELECT token_sha256, generation, issuer_id, deployment_id, ledger_instance_id, "
                "public_session_sha256, revoked_at, valid_until FROM acceptor_trust_root WHERE id = 1"
            ).fetchone()
            if not root or not root[5] or root[6] or tuple(root[3:5]) != (dep["deployment_id"], dep["ledger_instance_id"]):
                raise DomainError("acceptor_p256_required", "缺少当前部署有效的独立终验信任根", exit_code=EXIT_BLOCKED)
            expires = parse_timestamp(root[7]) if root[7] else None
            if root[7] and (expires is None or expires <= datetime.now(timezone.utc)):
                raise DomainError("codex_identity_unverified", "终验信任根已过期", exit_code=EXIT_BLOCKED)
            issuer = dep["trusted_issuers"].get(root[2], {})
            public_key = issuer.get("acceptor_p256")
            if (not public_key or issuer.get("acceptor_session_sha256") != root[5]
                    or hashlib.sha256(bytes.fromhex(public_key)).hexdigest() != root[0]):
                raise DomainError("codex_identity_unverified", "终验公钥或原会话与已登记信任根不符",
                                  exit_code=EXIT_BLOCKED)
            binding = conn.execute(
                "SELECT host, session_id, generation, transport FROM bindings WHERE role = 'codex'"
            ).fetchone()
            if not binding or not all(binding[:3]) or binding[2] == "0" or binding[3] != "self":
                raise DomainError("codex_identity_unverified", "当前 Codex 原会话绑定不可用", exit_code=EXIT_BLOCKED)
            host, session = canonical_identity(binding[0], binding[1])
            if digest({"host": host, "session_id": session}) != root[5]:
                raise DomainError("codex_identity_unverified", "当前 Codex 绑定不是签发材料指定的原会话",
                                  exit_code=EXIT_BLOCKED)
            self._assert_binding_active_in_tx(conn, "codex", str(binding[2]))
            control = conn.execute("SELECT generation FROM control_state WHERE id = 1").fetchone()
            task = conn.execute(
                "SELECT source, cancel_state, acceptance_state, plan_json, status FROM tasks WHERE task_id = ?", (task_id,),
            ).fetchone()
            plan = conn.execute("SELECT confirmed FROM plan_confirmations WHERE task_id = ?", (task_id,)).fetchone()
            branches = conn.execute(
                "SELECT b.status, b.review_state, b.handback_state, a.state,b.role FROM branches AS b "
                "LEFT JOIN attempts AS a ON a.task_id = b.task_id AND a.role = b.role "
                "AND a.attempt_no = b.current_attempt WHERE b.task_id = ?", (task_id,),
            ).fetchall()
            unresolved = conn.execute(
                "SELECT 1 FROM messages WHERE task_id = ? AND state IN ('queued', 'delivering', 'unknown') LIMIT 1",
                (task_id,),
            ).fetchone()
            lead, read_only = "codex", frozenset()
            if self._shared_ledger_test:
                from .shared_final import task_routing, validate_read_only_branch
                lead, read_only, _ = task_routing(conn, task_id)
                for role in read_only:
                    validate_read_only_branch(conn, task_id, role)
            if (not control or not task or task[0] != self.source or (task[1] or "none") != "none"
                    or task[2] == "accepted" or task[4] in TERMINAL_TASK_STATES or (plan is not None and not plan[0])
                    or (self._shared_ledger_test and (plan is None or type(plan[0]) is not int or plan[0] != 1)) or unresolved
                    or not branches or any(tuple(row[:4]) != ("reviewed", "accepted", "final", "handed_back")
                                           for row in branches if row[4] not in read_only)):
                raise DomainError("accept_intent_not_ready", "任务或现行评审尚未达到终验签发条件",
                                  exit_code=EXIT_BLOCKED)
            if self._shared_ledger_test:
                try:
                    plan_entries = self.normalize_plan(json.loads(task[3]))
                    self._require_six_host_plan(
                        plan_entries, lead_role=lead, allow_pool_solo=self._committed_pool(task_id, conn=conn),
                        allow_subset=self._production_mode,
                        allow_codex_solo='codex' in getattr(self, '_headless_runner_roles', ()),
                        allow_zcode=self._zcode_registered(),
                    )
                    roles = conn.execute("SELECT role FROM branches WHERE task_id=?", (task_id,)).fetchall()
                    if len(roles) != len(plan_entries) or {row[0] for row in roles} != {row["participant"] for row in plan_entries}:
                        raise ValueError("incomplete shared branches")
                except (TypeError, ValueError, DomainError):
                    raise DomainError("accept_intent_not_ready", "六端计划或分支不完整，拒绝终验签发",
                                      exit_code=EXIT_BLOCKED) from None
            now = time.time()
            statement = {
                "issuer_id": root[2], "role": "codex", "action": "accept_task",
                "ledger_id": dep["ledger_instance_id"], "deployment_id": dep["deployment_id"],
                "control_generation": int(control[0]), "binding_generation": str(binding[2]),
                "task_id": task_id, "root_generation": int(root[1]), "nonce": uuid.uuid4().hex,
                "issued_at": now, "expires_at": now + 60,
                "material_sha256": root[0], "session_digest": root[5],
                "evidence_sha256": self._acceptance_evidence_digest(conn, task_id),
            }
        return {"ok": True, "statement": statement,
                "canonical_b64": base64.b64encode(canonical(statement).encode("utf-8")).decode("ascii")}

    def _verify_acceptor_trust_root_in_tx(
        self,
        conn: sqlite3.Connection,
        *,
        live_role: str,
        live_gen: int = 0,
        acceptor_token: str,
        acceptor_grant: dict[str, Any] | None = None,
        pipe_caller_token: Any = None,
        task_id: str = "",
        consume_nonce: bool = False,
    ) -> str | None:
        """在提交事务边界内核验独立 Codex 终验信任根及本次任务全代次授权（不信任通用 bindings.manifest_hash）。"""
        import hmac

        self._ensure_control_tables(conn)
        ctrl_row = conn.execute("SELECT control_role, generation FROM control_state WHERE id = 1").fetchone()
        tx_live_role = str(ctrl_row[0]).strip().lower() if ctrl_row else str(live_role or "codex").strip().lower()
        tx_live_gen = int(ctrl_row[1]) if ctrl_row else (int(live_gen) if int(live_gen or 0) > 0 else 1)
        root_row = conn.execute(
            "SELECT subject, token_sha256, valid_until, revoked_at, generation, issuer_id, "
            "ledger_instance_id, deployment_id, public_session_sha256 "
            "FROM acceptor_trust_root WHERE id = 1"
        ).fetchone()
        ledger_row = conn.execute("SELECT deployment_id, ledger_instance_id FROM ledger_meta WHERE id = 1").fetchone()
        persisted_dep = str(ledger_row[0] or "").strip() if ledger_row else ""
        persisted_lid = str(ledger_row[1] or "").strip() if ledger_row else ""
        root_dep = str(root_row[7] or "").strip() if root_row else ""
        require_single_use_grant = (
            self.source == "real" or self._deployment_config_path is not None or bool(persisted_dep or root_dep)
        )
        must_verify = require_single_use_grant or tx_live_role != "codex" or root_row is not None
        if not must_verify:
            return
        if root_row is None:
            raise DomainError(
                "codex_identity_unverified",
                "未配置独立 Codex 终验信任根（受控部署、真实模式或轮换主控下禁止仅凭角色标签/通用绑定完成终验）",
                exit_code=EXIT_BLOCKED,
            )
        subj, expected_hash, valid_until, revoked_at, root_gen, root_issuer, root_lid = (
            str(root_row[0] or "").strip().lower(),
            str(root_row[1] or "").strip().lower(),
            str(root_row[2] or "").strip(),
            str(root_row[3] or "").strip(),
            int(root_row[4] or 1),
            str(root_row[5] or "").strip(),
            str(root_row[6] or "").strip(),
        )
        if subj != "codex":
            raise DomainError("codex_identity_unverified", "终验信任根主体异常", exit_code=EXIT_BLOCKED)
        if revoked_at:
            raise DomainError("codex_identity_unverified", "Codex 终验信任根已撤销，拒绝终验", exit_code=EXIT_BLOCKED)
        if valid_until:
            exp = parse_timestamp(valid_until)
            if exp is None or datetime.now(timezone.utc) > exp:
                raise DomainError("codex_identity_unverified", "Codex 终验信任根已过期，拒绝终验", exit_code=EXIT_BLOCKED)
        # 真实模式或受控部署启用（含账本曾绑定受控 deployment_id）时，终验统一强制单次、可撤销签名授权（禁止静态凭证直通）
        dep_acc, dep_acc_err = self._load_deployment()
        if require_single_use_grant and dep_acc is None:
            raise DomainError(
                "deployment_config_missing",
                f"受控账本或真实模式缺少可验证部署配置（{dep_acc_err}），拒绝终验且禁止降级为静态凭证",
                exit_code=EXIT_BLOCKED,
            )
        if dep_acc is not None:
            if persisted_dep and persisted_dep != dep_acc["deployment_id"]:
                raise DomainError(
                    "deployment_scope_mismatch",
                    f"受控部署 ID 不匹配（账本 {persisted_dep}，配置 {dep_acc['deployment_id']}），拒绝终验",
                    exit_code=EXIT_BLOCKED,
                )
            if root_dep and root_dep != dep_acc["deployment_id"]:
                raise DomainError(
                    "deployment_scope_mismatch",
                    f"终验信任根部署 ID 不匹配（根 {root_dep}，配置 {dep_acc['deployment_id']}），拒绝终验",
                    exit_code=EXIT_BLOCKED,
                )
            cfg_lid = str(dep_acc.get("ledger_instance_id") or "").strip()
            if root_lid and cfg_lid and root_lid != cfg_lid:
                raise DomainError(
                    "ledger_scope_mismatch",
                    f"终验信任根账本 ID（{root_lid}）与部署配置（{cfg_lid}）不一致，拒绝终验",
                    exit_code=EXIT_BLOCKED,
                )
            if persisted_lid and cfg_lid and persisted_lid != cfg_lid:
                raise DomainError(
                    "ledger_scope_mismatch",
                    f"持久化账本 ID（{persisted_lid}）与部署配置（{cfg_lid}）不一致，拒绝终验",
                    exit_code=EXIT_BLOCKED,
                )
        if require_single_use_grant and acceptor_grant is None:
            raise DomainError(
                "acceptor_grant_required",
                "真实模式或受控部署下终验必须提供绑定本次任务、部署、主控代次、Codex 绑定代次、原会话摘要、根代次与一次性 nonce 的单次 Codex 终验授权（禁止静态凭证直通）",
                exit_code=EXIT_BLOCKED,
            )
        if acceptor_grant is not None:
            from .admin_auth import verify_operation_grant

            # 在同事务内实时重读 Codex 绑定、原会话摘要与绑定代次，防止换绑/撤销与终验提交竞争
            cb_row = conn.execute(
                "SELECT host, session_id, generation, revoked_at, valid_until, transport "
                "FROM bindings WHERE role = 'codex'"
            ).fetchone()
            if not cb_row:
                raise DomainError("codex_identity_unverified", "事务内未找到有效 Codex 绑定，拒绝终验", exit_code=EXIT_BLOCKED)
            cb_host, cb_sid, cb_gen_raw, cb_rev, cb_vu, cb_tr = (
                str(cb_row[0] or "").strip(),
                str(cb_row[1] or "").strip(),
                str(cb_row[2] or "").strip(),
                str(cb_row[3] or "").strip(),
                str(cb_row[4] or "").strip(),
                str(cb_row[5] or "").strip(),
            )
            if cb_rev or cb_tr != "self" or not cb_host or not cb_sid:
                raise DomainError("codex_identity_unverified", "事务内 Codex self 绑定已撤销或无效，拒绝终验", exit_code=EXIT_BLOCKED)
            if cb_vu:
                cb_exp = parse_timestamp(cb_vu)
                if cb_exp is not None and datetime.now(timezone.utc) > cb_exp:
                    raise DomainError("codex_identity_unverified", "事务内 Codex 绑定已过期，拒绝终验", exit_code=EXIT_BLOCKED)
            if not cb_gen_raw or cb_gen_raw == "0":
                raise DomainError("codex_identity_unverified", "Codex 绑定代次缺失，拒绝终验", exit_code=EXIT_BLOCKED)
            codex_sess_digest = self.codex_session_digest(cb_host, cb_sid)

            issuers = (dep_acc or {}).get("trusted_issuers") or {}
            public_key = issuers.get(root_issuer, {}).get("acceptor_p256")
            evidence_sha256 = ""
            public_key_lookup = None
            session_pin = str(root_row[8] or "")
            use_public_key = (session_pin or (dep_acc or {}).get("acceptor_client_sid")
                              or any(record.get("acceptor_p256") for record in issuers.values()))
            if use_public_key:
                if self.source == "real" or (dep_acc or {}).get("acceptor_client_sid"):
                    self._require_acceptor_signer(dep_acc or {}, pipe_caller_token)
                if not public_key or hashlib.sha256(bytes.fromhex(public_key)).hexdigest() != expected_hash:
                    raise DomainError("codex_identity_unverified", "终验根未绑定当前登记公钥", exit_code=EXIT_BLOCKED)
                host, session = canonical_identity(cb_host, cb_sid)
                codex_sess_digest = digest({"host": host, "session_id": session})
                if session_pin != codex_sess_digest or issuers[root_issuer].get("acceptor_session_sha256") != session_pin:
                    raise DomainError("codex_identity_unverified", "当前 Codex 绑定与终验公钥登记的原会话不符",
                                      exit_code=EXIT_BLOCKED)
                try:
                    evidence_sha256 = self._acceptance_evidence_digest(conn, task_id)
                except (ValueError, KeyError, TypeError) as exc:
                    raise DomainError("approval_decision_required", "已批准的终验依据发生变化",
                                      exit_code=EXIT_BLOCKED) from exc
                public_key_lookup = lambda iid: public_key if iid == root_issuer else ""
            live_lid = root_lid or str((dep_acc or {}).get("ledger_instance_id") or "")
            expected_dep_id = str((dep_acc or {}).get("deployment_id") or "").strip() if require_single_use_grant else ""
            ok, gcode, gmsg = verify_operation_grant(
                acceptor_grant,
                secret_lookup=lambda iid: (
                    str(issuers.get(iid, {}).get("key_material") or "")
                    if (not root_issuer or iid == root_issuer) else ""
                ),
                allowed_roles_lookup=lambda iid: list(issuers.get(iid, {}).get("allowed_roles") or []),
                expected_role="codex",
                expected_action="accept_task",
                expected_ledger_id=live_lid,
                expected_deployment_id=expected_dep_id,
                expected_control_gen=tx_live_gen,
                expected_binding_gen=cb_gen_raw,
                expected_task_id=task_id,
                expected_root_gen=root_gen,
                expected_material_sha256=expected_hash,
                expected_session_digest=codex_sess_digest,
                expected_evidence_sha256=evidence_sha256,
                public_key_lookup=public_key_lookup,
            )
            if not ok:
                raise DomainError("codex_identity_unverified", gmsg, exit_code=EXIT_BLOCKED)
            approval_request_id = ''
            if self.source == 'real' and self._shared_ledger_test:
                from .shared_final_approvals import verify_candidate, consume
                statement = {key: value for key, value in acceptor_grant.items() if key != 'signature'}
                try:
                    approval_request_id = verify_candidate(conn, statement)
                    if consume_nonce:
                        consume(conn, approval_request_id, statement)
                except (PermissionError, ValueError, KeyError, sqlite3.Error) as exc:
                    raise DomainError('approval_decision_required', '终验人工批准缺失、过期或与当前证据不符',
                                      exit_code=EXIT_BLOCKED) from exc
            if acceptor_token.strip() and expected_hash:
                tok_h = hashlib.sha256(acceptor_token.strip().encode("utf-8")).hexdigest().lower()
                if not hmac.compare_digest(tok_h, expected_hash):
                    raise DomainError("codex_identity_unverified", "终验令牌与当前终验信任根不匹配", exit_code=EXIT_BLOCKED)
            nonce = str(acceptor_grant.get("nonce") or "").strip()
            if nonce:
                seen = conn.execute("SELECT 1 FROM consumed_grants WHERE nonce = ?", (nonce,)).fetchone()
                if seen:
                    raise DomainError("codex_identity_unverified", "终验授权 nonce 已被消费，拒绝重放", exit_code=EXIT_BLOCKED)
                if consume_nonce:
                    proof_json = canonical({"public_key": public_key, "grant": acceptor_grant}) if use_public_key else ""
                    conn.execute(
                        "INSERT INTO consumed_grants(nonce, action, role, consumed_at, proof_json) "
                        "VALUES (?, 'accept_task', 'codex', ?, ?)",
                        (nonce, utcnow(), proof_json),
                    )
            return approval_request_id or None
        # 若使用令牌凭证模式：仅纯合成无部署夹具允许静态凭证路径
        supplied_tok = (acceptor_token or os.environ.get("TRISESSION_CODEX_ACCEPT_TOKEN", "")).strip()
        if not expected_hash or not supplied_tok:
            raise DomainError(
                "codex_identity_unverified",
                "缺少独立可信终验凭证，拒绝仅凭角色标签或默认值完成终验",
                exit_code=EXIT_BLOCKED,
            )
        supplied_hash = hashlib.sha256(supplied_tok.encode("utf-8")).hexdigest().lower()
        if not hmac.compare_digest(supplied_hash, expected_hash):
            raise DomainError("codex_identity_unverified", "Codex 独立终验凭证校验失败", exit_code=EXIT_BLOCKED)

    @staticmethod
    def _task_plan_digest(task_row: dict[str, Any]) -> str:
        return digest({
            "scope": str(task_row.get("scope") or ""),
            "plan_json": str(task_row.get("plan_json") or ""),
            "candidate_json": str(task_row.get("candidate_json") or ""),
        })

    def _switch_shared_controller(self, request, deployment):
        from .admin_auth import sign_operation_grant

        with self.store.lock(), self.op_lock:
            role, generation = self._read_live_control_state()
            if (role, generation) != (request["expected_role"], request["expected_generation"]):
                raise DomainError("stale", "主控代次已变更", exit_code=EXIT_BLOCKED)
            if self._active_operation_grant or self._shared_pilot_step_context:
                raise DomainError("task_queue_busy", "已有受保护操作在途", exit_code=EXIT_BLOCKED)
            issuer = deployment["trusted_issuers"]["shared-setup"]
            args_sha = digest(request)
            grant = sign_operation_grant(secret=issuer['key_material'], issuer_id='shared-setup', role=role,
                                         action='switch_controller', ledger_id=deployment['ledger_instance_id'],
                                         deployment_id=deployment['deployment_id'], control_generation=generation,
                                         binding_generation=str((self.binding(role) or {}).get('generation') or '0'),
                                         args_sha256=args_sha)
            self._shared_pilot_step_context = {'action': 'switch_controller', 'args_sha256': args_sha}
            self.set_operation_grant(grant)
            try:
                result = self.set_control_role(request["new_role"], actor=role)
                self._bound_control_role, self._bound_control_gen = result["control_role"], result["generation"]
                return result
            finally:
                self.set_operation_grant(None)
                self._shared_pilot_step_context = None

    @_state_locked
    @_serialized
    def set_control_role(self, new_role: str, *, actor: str | None = None) -> dict[str, Any]:
        self._resolve_controller_actor(actor, "变更主控端")
        target = str(new_role or "").strip().lower()
        if target not in self.ALLOWED_CONTROLLERS:
            raise DomainError("bad_role", f"主控端仅允许切换为：{', '.join(self.ALLOWED_CONTROLLERS)}", exit_code=EXIT_USAGE)
        code, msg = self._controller_binding_problem(target)
        if code:
            raise DomainError(code, f"拒绝切换主控：{msg}", exit_code=EXIT_BLOCKED)
        active = [t["task_id"] for t in self.store.rows("tasks")
                  if t.get("status") not in TERMINAL_TASK_STATES]
        if active:
            raise DomainError("active_task_exists",
                              f"存在未结束主任务（{active[-1]}），禁止中途切换主控端",
                              exit_code=EXIT_BLOCKED)
        unconfirmed_writes = self._unconfirmed_write_locks()
        if unconfirmed_writes:
            raise DomainError(
                "unconfirmed_write_lock",
                f"存在未确认停写的写锁（{', '.join(unconfirmed_writes[:3])}），禁止切换主控端",
                exit_code=EXIT_BLOCKED,
            )
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._assert_live_controller_in_tx(conn, "变更主控端")
                if conn.execute(f"SELECT 1 FROM tasks WHERE status NOT IN {TERMINAL_TASK_STATES} LIMIT 1").fetchone():
                    raise DomainError("active_task_exists", "有活动任务，无法切换主控", exit_code=EXIT_BLOCKED)
                if self._unconfirmed_write_locks(conn_override=conn):
                    raise DomainError("unconfirmed_write_lock", "存在未确认停写的写锁", exit_code=EXIT_BLOCKED)
                code_tx, msg_tx = self._controller_binding_problem(target, conn)
                if code_tx:
                    raise DomainError(code_tx, f"事务内复核拒绝切换主控：{msg_tx}", exit_code=EXIT_BLOCKED)
                got = conn.execute("SELECT control_role, generation FROM control_state WHERE id = 1").fetchone()
                prev = str(got[0]) if got else self.control_role
                next_gen = (int(got[1]) if got else self._bound_control_gen) + 1
                now_sw = utcnow()
                conn.execute(
                    "INSERT INTO control_state(id, control_role, generation, updated_at) VALUES (1, ?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET control_role=excluded.control_role, "
                    "generation=excluded.generation, updated_at=excluded.updated_at",
                    (target, next_gen, now_sw),
                )
                conn.execute(
                    "INSERT INTO events(ts, type, task_id, role, actor, payload) VALUES (?, ?, '', ?, ?, ?)",
                    (now_sw, "control.role_switched", target, str(actor or prev),
                     canonical({"previous": prev, "control_role": target, "generation": next_gen})),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        self.control_role = target
        return {"ok": True, "previous": prev, "control_role": target, "generation": next_gen}

    @_state_locked
    @_serialized
    def confirm_plan(self, *, task_id: str, actor: str | None = None,
                     expected_version: int | None = None,
                     expected_digest: str = "") -> dict[str, Any]:
        eff = self._resolve_controller_actor(actor, "确认执行计划", task_id=task_id)
        task_row = self.task(task_id)
        exp_digest = str(expected_digest or "").strip().lower()
        if expected_version is None and not exp_digest:
            raise DomainError(
                "plan_version_required",
                "确认计划必须显式指定已审阅的 expected_version 或 expected_digest，防止迟到确认放行新版计划",
                exit_code=EXIT_USAGE,
            )
        live_digest = self._task_plan_digest(task_row)
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._assert_live_controller_in_tx(conn, "确认执行计划", task_id=task_id)
                if self._pending_op_state_guard is not None:
                    self._pending_op_state_guard(conn)
                row = conn.execute(
                    "SELECT plan_version, plan_digest FROM plan_confirmations WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                cur_ver = int(row[0]) if row else 1
                cur_dig = str(row[1] or live_digest).strip().lower() if row else live_digest
                if expected_version is not None and int(expected_version) != cur_ver:
                    raise DomainError(
                        "plan_version_mismatch",
                        f"计划版本已变更（审阅版本 v{expected_version}，当前版本 v{cur_ver}），拒绝迟到确认",
                        exit_code=EXIT_BLOCKED,
                    )
                if exp_digest and exp_digest != cur_dig:
                    raise DomainError(
                        "plan_digest_mismatch",
                        "计划摘要与当前任务版本不匹配，拒绝迟到确认",
                        exit_code=EXIT_BLOCKED,
                    )
                conn.execute(
                    "INSERT INTO plan_confirmations(task_id, confirmed, confirmed_by, confirmed_at, plan_version, plan_digest) "
                    "VALUES (?, 1, ?, ?, ?, ?) ON CONFLICT(task_id) DO UPDATE SET "
                    "confirmed=1, confirmed_by=excluded.confirmed_by, confirmed_at=excluded.confirmed_at, "
                    "plan_digest=excluded.plan_digest",
                    (task_id, eff, utcnow(), cur_ver, cur_dig),
                )
                if self._pending_proof_consumer is not None:
                    self._pending_proof_consumer(conn)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return {
            "ok": True, "task_id": task_id, "confirmed": True,
            "confirmed_by": eff, "plan_version": cur_ver, "plan_digest": cur_dig,
        }

    def _plan_confirmed(self, task_id: str) -> bool:
        if not self.store.db_path.exists():
            return not self._shared_ledger_test
        with self.store.connect() as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='plan_confirmations'"
            ).fetchone()
            if not row:
                return not self._shared_ledger_test
            got = conn.execute(
                "SELECT confirmed FROM plan_confirmations WHERE task_id = ?", (task_id,),
            ).fetchone()
            if self._shared_ledger_test:
                return got is not None and type(got[0]) is int and got[0] == 1
            return True if got is None else bool(got[0])

    # ---- 基础 ----
    def task(self, task_id: str) -> dict[str, Any]:
        got = self.store.row("tasks", task_id=task_id)
        if not got:
            raise DomainError("task_not_found", f"任务不存在：{task_id}")
        return got

    def branch(self, task_id: str, role: str) -> dict[str, Any]:
        got = self.store.row("branches", task_id=task_id, role=role)
        if not got:
            raise DomainError("branch_not_found", f"分支不存在：{task_id}/{role}")
        return got

    def attempt(self, task_id: str, role: str, attempt_no: int) -> dict[str, Any]:
        got = self.store.row("attempts", task_id=task_id, role=role, attempt_no=str(attempt_no))
        if not got:
            raise DomainError("attempt_not_found", f"尝试不存在：{task_id}/{role}/a{attempt_no}")
        return got

    def binding(self, role: str) -> dict[str, Any] | None:
        return self.store.row("bindings", role=role)

    def _record(self, etype: str, *, rows: dict[str, Any], task_id: str | None = None,
                role: str | None = None, actor: str | None = None,
                check_controller: bool = False, extra_tx: Any = None,
                allow_unready_bind: bool = False,
                consume_proof: bool = True, after_event: Any = None,
                before_final_commit: Any = None, check_op_guard: bool = True) -> int:
        state_guard = getattr(self, "_pending_op_state_guard", None) if check_op_guard else None
        proof_cb = self._pending_proof_consumer if consume_proof else None

        def _before_commit(conn: sqlite3.Connection) -> None:
            if check_controller:
                self._assert_live_controller_in_tx(
                    conn, etype, allow_unready_bind=allow_unready_bind,
                    task_id=str(task_id or ""),
                )
            if state_guard is not None:
                state_guard(conn)
            if extra_tx is not None:
                extra_tx(conn)

        cb_before = _before_commit if (check_controller or state_guard is not None or extra_tx is not None) else None
        return self.store.record(etype, rows=rows, task_id=task_id, role=role,
                                 actor=actor or self.control_role,
                                 before_commit=cb_before, after_apply=proof_cb,
                                 after_event=after_event,
                                 before_final_commit=before_final_commit)

    def _branch_put(self, task_id: str, role: str, **changes: Any) -> dict[str, Any]:
        row = dict(self.branch(task_id, role))
        row.update(changes)
        row["updated_at"] = utcnow()
        return row

    def _task_put(self, task_id: str, **changes: Any) -> dict[str, Any]:
        row = dict(self.task(task_id))
        row.update(changes)
        row["updated_at"] = utcnow()
        return row

    # ---- 绑定 ----
    @_state_locked
    @_serialized
    def bind(self, *, role: str, host: str, session_id: str, title: str = "",
             evidence: dict[str, Any] | None = None, verified: bool = False,
             affected: Iterable[str] = (), blocked_reason: str = "",
             account: str = "", workspace: str = "", host_version: str = "",
             transport: str = "synthetic", evidence_path: str = "",
             capabilities: Iterable[str] = (), manifest_hash: str = "",
             valid_until: str = "",
             harness: str = "", actor: str | None = None) -> dict[str, Any]:
        if not role.strip():
            raise DomainError("bad_role", "会话绑定键必填", exit_code=EXIT_USAGE)
        live_ctrl, _ = self._read_live_control_state()
        # 仅冷启动主控尚未登记自身绑定行且本次绑定目标正是该主控时允许初始化准备；严禁无授权篡改其他角色绑定
        cur_ctrl_binding = self.binding(live_ctrl)
        allow_bootstrap = (cur_ctrl_binding is None and role.strip().lower() == live_ctrl)
        actor = self._resolve_controller_actor(actor, "登记/变更绑定", allow_unready_bind=allow_bootstrap)
        if role.strip().lower() == "codex" and live_ctrl != "codex":
            raise DomainError(
                "codex_binding_protected",
                f"当前主控 {live_ctrl} 无权修改受保护的 Codex 绑定（终验主体身份独立受控）",
                exit_code=EXIT_BLOCKED,
            )
        if not host.strip() or not session_id.strip():
            raise DomainError("bad_binding", "host 与 session_id 均为必填", exit_code=EXIT_USAGE)
        if transport not in ("self", "synthetic", "bridge", "mcp-claim", "antigravity-wake"):
            raise DomainError("bad_transport",
                              "transport 只能是 self/synthetic/bridge/mcp-claim/antigravity-wake",
                              exit_code=EXIT_USAGE)
        valid_until_text = str(valid_until or "").strip()
        if valid_until_text and parse_timestamp(valid_until_text) is None:
            raise DomainError("bad_binding", "valid_until 必须是可解析时间", exit_code=EXIT_USAGE)
        evidence = dict(evidence or {})
        affected_items = [str(item).strip() for item in affected if str(item).strip()]
        capabilities_list = [str(item).strip() for item in capabilities if str(item).strip()]
        gaps: list[str] = []
        if verified:
            for key in ("method", "checked_at", "host_version", "host"):
                if not str(evidence.get(key) or "").strip():
                    gaps.append(f"缺少 {key}")
            if str(evidence.get("session_id") or "").strip() != session_id:
                gaps.append("evidence.session_id 与绑定不一致")
            if str(evidence.get("host") or "").strip() != host:
                gaps.append("evidence.host 与绑定不一致")
            for label, value in (("account", account), ("workspace", workspace),
                                 ("host_version", host_version)):
                if not str(value).strip():
                    gaps.append(f"缺少 {label}")
            if transport == "bridge":
                missing = [cap for cap in ("deliver", "readback", "stop") if cap not in capabilities_list]
                if missing:
                    gaps.append("桥接缺少能力：" + "、".join(missing))
                if not evidence_path.strip():
                    gaps.append("桥接缺少证据路径")
            checked = parse_time(str(evidence.get("checked_at") or ""))
            if checked is None:
                gaps.append("checked_at 不可解析或为未来时间")
            elif checked < datetime.now(timezone.utc) - timedelta(hours=24):
                gaps.append("证据超过 24 小时")
        if affected_items:
            gaps.append("入口要求改变：" + "、".join(affected_items))
            blocked_reason = blocked_reason.strip() or "入口要求改变规则/权限/审批/会话归属，需 Codex 评估"
        if gaps:
            verified = False
        row = {
            "role": role,
            "harness": harness.strip(),
            "host": host.strip(),
            "session_id": session_id.strip(),
            "title": title.strip() or ROLE_TITLES.get(role, role),
            "account": account.strip(),
            "workspace": workspace.strip(),
            "host_version": host_version.strip(),
            "transport": transport,
            "evidence_json": canonical(evidence),
            "evidence_path": evidence_path.strip(),
            "capabilities_json": canonical(capabilities_list),
            "manifest_hash": manifest_hash.strip(),
            "verified": "1" if verified else "0",
            "verified_at": utcnow() if verified else "",
            "valid_until": valid_until_text,
            "revoked_at": "",
            "affected_json": canonical(affected_items),
            "blocked_reason": blocked_reason.strip() if (not verified and blocked_reason.strip()) else "",
            "updated_at": utcnow(),
        }
        own_identity = canonical_identity(row.get("host"), row.get("session_id"))
        for other in self.store.rows("bindings"):
            if other["role"] == role:
                continue
            if canonical_identity(other.get("host"), other.get("session_id")) == own_identity:
                raise DomainError("duplicate_binding_identity",
                                  f"绑定 {role} 与已有绑定 {other['role']} 指向同一宿主/会话身份",
                                  exit_code=EXIT_USAGE)
        for active in self.store.rows("tasks"):
            if active["status"] in TERMINAL_TASK_STATES:
                continue
            seen: set[tuple[str, str]] = set()
            for entry in self.normalize_plan(
                    json.loads(active["plan_json"]) if active.get("plan_json") else None):
                bound = row if entry["session"] == role else (self.binding(entry["session"]) or {})
                if not bound.get("host") or not bound.get("session_id"):
                    continue
                ident = canonical_identity(bound["host"], bound["session_id"])
                if ident in seen:
                    raise DomainError(
                        "duplicate_identity_in_plan",
                        f"换绑会使任务 {active['task_id']} 的两条分支指向同一宿主/会话身份",
                        exit_code=EXIT_USAGE)
                seen.add(ident)
        old = self.binding(role)
        identity_fields = ("host", "session_id", "account", "workspace", "transport", "harness")
        moved = bool(old and any(old.get(field) != row.get(field) for field in identity_fields))
        workspace_changed = bool(old and str(old.get("workspace") or "").strip() != str(row.get("workspace") or "").strip())
        was_revoked = bool(old and str(old.get("revoked_at") or "").strip())
        generation = int((old or {}).get("generation") or 0)
        # 首次绑定、关键身份迁移或撤销后重新注册同一会话，均强制推进绑定代次，令旧代次证明彻底失效
        row["generation"] = str(generation + int(moved or old is None or was_revoked))
        # 重绑必须重新校验所有受影响未终态任务的物理独占目录（含冻结尝试工作区）
        affected_plan_task_ids: list[str] = []
        for active in self.store.rows("tasks"):
            if active["status"] in TERMINAL_TASK_STATES:
                continue
            plan_entries = self.normalize_plan(
                json.loads(active["plan_json"]) if active.get("plan_json") else None
            )
            touches_role = any(entry.get("session") == role for entry in plan_entries)
            if not touches_role:
                continue
            self._validate_physical_exclusive_overlaps(
                plan_entries, task_id=active["task_id"], override_bindings={role: row}
            )
            if workspace_changed:
                affected_plan_task_ids.append(active["task_id"])
        updates: dict[str, Any] = {"bindings": row}
        archived_messages = []
        changed_branches = []
        if moved:
            # 换绑前统一核验本角色在所有命名空间与终态任务中是否遗留未确认写锁
            old_ws = str((old or {}).get("workspace") or "").strip()
            own_locks = self._unconfirmed_write_locks(
                workspace=old_ws or None, binding_session_key=role,
            )
            if own_locks:
                raise DomainError("claim_active_owner",
                                  f"本角色仍存在未确认停写的写锁（{', '.join(own_locks[:3])}），禁止换绑",
                                  exit_code=EXIT_BLOCKED)
            for branch in self.store.rows("branches", session_key=role):
                task = self.task(branch["task_id"])
                if task["status"] in TERMINAL_TASK_STATES:
                    continue
                branch_attempts = self.store.rows("attempts", task_id=task["task_id"], role=branch["role"])
                if not branch_attempts:
                    continue
                for attempt in branch_attempts:
                    safely_stopped = (attempt["state"] == "stopped"
                                      and attempt["stop_state"] == "confirmed"
                                      and attempt["children_stop_state"] == "confirmed"
                                      and attempt["write_state"] == "stopped")
                    not_delivered = (attempt["state"] == "failed"
                                     and attempt["write_state"] == "not_delivered")
                    writing_locked = (
                        attempt.get("write_state") == "writing"
                        and attempt.get("stop_state") != "confirmed"
                    )
                    handed_back = (
                        attempt["state"] == "handed_back"
                        and not writing_locked
                        and bool(self._attempt_receipt(task["task_id"], branch["role"], int(attempt["attempt_no"]),
                                                       "handback", "accepted"))
                    )
                    if (branch.get("pause_state") == "pending" or self._cancel_locked(task)
                            or not (safely_stopped or not_delivered or handed_back)):
                        raise DomainError("claim_active_owner",
                                          "旧尝试仍持写权或停写待核，保留当前会话绑定",
                                          exit_code=EXIT_BLOCKED)
                changed_branches.append(dict(branch, status="rework", review_state="pending",
                                             handback_state="", blocker="换绑后需重新交回",
                                             updated_at=utcnow()))
                for message in self.store.rows("messages", task_id=task["task_id"],
                                               to_role=branch["role"]):
                    if message["state"] in ("queued", "delivering", "unknown", "delivered"):
                        archived_messages.append(dict(message, state="archived",
                                                      detail="会话换绑，旧消息留档",
                                                      updated_at=utcnow()))
        if changed_branches:
            updates["branches"] = changed_branches
        if archived_messages:
            updates["messages"] = archived_messages

        def _invalidate_rebound_plans(conn: sqlite3.Connection) -> None:
            if not affected_plan_task_ids:
                return
            self._ensure_control_tables(conn)
            for tid in affected_plan_task_ids:
                got = conn.execute(
                    "SELECT plan_version FROM plan_confirmations WHERE task_id = ?", (tid,)
                ).fetchone()
                new_ver = (int(got[0] or 1) + 1) if got is not None else 2
                t_row = conn.execute(
                    "SELECT scope, plan_json, candidate_json FROM tasks WHERE task_id = ?", (tid,)
                ).fetchone()
                t_dig = self._task_plan_digest(dict(t_row)) if t_row else ""
                if got is not None:
                    conn.execute(
                        "UPDATE plan_confirmations SET confirmed = 0, confirmed_by = '', confirmed_at = '', "
                        "plan_version = ?, plan_digest = ? WHERE task_id = ?",
                        (new_ver, t_dig, tid),
                    )
                else:
                    conn.execute(
                        "INSERT INTO plan_confirmations(task_id, confirmed, confirmed_by, confirmed_at, "
                        "plan_version, plan_digest) VALUES (?, 0, '', '', ?, ?)",
                        (tid, new_ver, t_dig),
                    )

        self._record("binding.updated", rows=updates, role=role, actor=actor or self.control_role,
                     check_controller=True, allow_unready_bind=allow_bootstrap,
                     extra_tx=_invalidate_rebound_plans if affected_plan_task_ids else None)
        archived = len(archived_messages)
        return {"ok": verified or (self._is_controller(role) and not affected_items and not blocked_reason),
                "binding": row, "verified": verified, "gaps": gaps,
                "affected": affected_items, "blocked_reason": row["blocked_reason"] or None,
                "archived_messages": archived}

    @_state_locked
    @_serialized
    def revoke_binding(self, *, role: str, reason: str = "revoked", actor: str | None = None) -> dict[str, Any]:
        actor = self._resolve_controller_actor(actor, "撤销绑定")
        live_ctrl, _ = self._read_live_control_state()
        if role.strip().lower() == "codex" and live_ctrl != "codex":
            raise DomainError("codex_binding_protected",
                              f"当前主控 {live_ctrl} 无权撤销受保护的 Codex 绑定",
                              exit_code=EXIT_BLOCKED)
        binding = self.binding(role)
        if not binding:
            raise DomainError("binding_missing", f"绑定不存在：{role}", exit_code=EXIT_BLOCKED)
        row = dict(binding)
        # 撤销提交即推进绑定代次，确保旧代次证明在撤销后及后续同会话重注册后均永久失效
        next_gen = int(row.get("generation") or 0) + 1
        row.update(verified="0", revoked_at=utcnow(), blocked_reason=reason,
                   generation=str(next_gen), updated_at=utcnow())
        self._record("binding.revoked", rows={"bindings": row}, role=role, actor=actor or self.control_role,
                     check_controller=True)
        return {"ok": True, "binding": row}

    @staticmethod
    def normalize_plan(plan: Iterable[Any] | None) -> list[dict[str, str]]:
        """派工单：参与者、Harness、会话绑定引用、任务职责、准写范围。"""
        if not plan:
            return [dict(item) for item in DEFAULT_PLAN]
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for raw in plan:
            if isinstance(raw, str):
                entry = {"participant": raw}
            elif isinstance(raw, dict):
                entry = dict(raw)
            else:
                raise DomainError("bad_plan", "派工单条目必须是对象或参与者 ID", exit_code=EXIT_USAGE)
            participant = str(entry.get("participant") or entry.get("id") or "").strip()
            if not participant or participant in seen:
                raise DomainError("bad_plan", f"参与者缺失或重复：{participant}", exit_code=EXIT_USAGE)
            write_scope = str(entry.get("write_scope") or "scope:branch").strip()
            if write_scope not in ("scope:merge", "scope:branch", "scope:readonly",
                                   "scope:evidence", "scope:demo"):
                raise DomainError("bad_plan", f"未知 write_scope：{write_scope}",
                                  exit_code=EXIT_USAGE)
            seen.add(participant)
            item: dict[str, Any] = {
                "participant": participant,
                "harness": str(entry.get("harness") or participant).strip(),
                "session": str(entry.get("session") or participant).strip(),
                "task_role": str(entry.get("task_role") or entry.get("role") or "").strip(),
                "write_scope": write_scope,
            }
            raw_paths = entry.get("exclusive_paths")
            if raw_paths:
                if isinstance(raw_paths, str):
                    raw_paths = [raw_paths]
                if not isinstance(raw_paths, (list, tuple)):
                    raise DomainError("bad_plan", "exclusive_paths 必须是路径列表", exit_code=EXIT_USAGE)
                cleaned: list[str] = []
                for p in raw_paths:
                    s = str(p).strip().replace("\\", "/")
                    if not s:
                        continue
                    if s.startswith("/") or re.match(r"^[A-Za-z]:", s):
                        raise DomainError("bad_plan", f"exclusive_paths 必须是相对工作区路径：{s}", exit_code=EXIT_USAGE)
                    parts = [part for part in PurePosixPath(s).parts if part not in ("", ".")]
                    if not parts or any(part == ".." for part in parts):
                        raise DomainError("bad_plan", f"exclusive_paths 非法或含越界上级目录：{s}", exit_code=EXIT_USAGE)
                    cleaned.append("/".join(parts))
                if cleaned:
                    item["exclusive_paths"] = list(dict.fromkeys(cleaned))
            out.append(item)
        # 检测同一计划内不同分支的 exclusive_paths 是否存在交叠（大小写不敏感，兼容 Windows 文件系统）
        claimed_paths: list[tuple[str, PurePosixPath]] = []
        for entry in out:
            owner = entry["participant"]
            for p_str in entry.get("exclusive_paths") or ():
                p_obj = PurePosixPath(p_str.casefold())
                for prev_owner, prev_obj in claimed_paths:
                    if prev_owner == owner:
                        continue
                    if p_obj == prev_obj or prev_obj in p_obj.parents or p_obj in prev_obj.parents:
                        raise DomainError(
                            "exclusive_path_overlap",
                            f"分支 {owner}({p_str}) 与 {prev_owner}({prev_obj.as_posix()}) 的独占路径重叠",
                            exit_code=EXIT_USAGE,
                        )
                claimed_paths.append((owner, p_obj))
        return out

    @staticmethod
    def _is_reparse_or_link(path: Path) -> bool:
        try:
            if path.is_symlink():
                return True
        except OSError:
            return True
        is_junction = getattr(os.path, "isjunction", None)
        if callable(is_junction):
            try:
                if is_junction(str(path)):
                    return True
            except OSError:
                return True
        if os.name == "nt":
            try:
                st = os.lstat(str(path))
                if getattr(st, "st_file_attributes", 0) & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT
                    return True
            except FileNotFoundError:
                return False
            except OSError:
                return True
        return False

    def _resolve_owner_exclusive_root(self, ws_raw: str, rule: str) -> Path:
        raw_ws = str(ws_raw or "").strip()
        if not raw_ws:
            raise DomainError("exclusive_path_unverified", "缺少工作区路径，无法确定独占物理目录归属", exit_code=EXIT_BLOCKED)
        try:
            ws_path = Path(raw_ws)
            ws_real = Path(os.path.realpath(ws_path))
        except OSError as exc:
            raise DomainError("exclusive_path_unverified", f"工作区路径无法解析：{exc}", exit_code=EXIT_BLOCKED)
        ws_cf = Path(str(ws_real).casefold())
        # 逐段检查 rule 是否经过符号链接 / Windows 目录联接 / 重解析点
        cur = ws_real
        for part in PurePosixPath(rule).parts:
            cur = cur / part
            if self._is_reparse_or_link(cur):
                try:
                    link_real = Path(os.path.realpath(cur))
                    link_cf = Path(str(link_real).casefold())
                except OSError:
                    raise DomainError("exclusive_path_unverified",
                                      f"独占路径重解析点目标不可判定，保守拒绝：{rule}",
                                      exit_code=EXIT_BLOCKED)
                if not link_real.exists():
                    raise DomainError("exclusive_path_unverified",
                                      f"独占路径重解析点目标不存在，保守拒绝：{rule}",
                                      exit_code=EXIT_BLOCKED)
                # 指向工作区外部的重解析点 / 联接一律按越界/归属不明阻断
                if link_cf != ws_cf and ws_cf not in link_cf.parents:
                    raise DomainError("exclusive_path_unverified",
                                      f"独占路径含逃逸出工作区的目录联接或符号链接，拒绝校验绕过：{rule}",
                                      exit_code=EXIT_BLOCKED)
                raise DomainError("exclusive_path_unverified",
                                  f"独占路径含符号链接或目录联接，拒绝校验绕过：{rule}",
                                  exit_code=EXIT_BLOCKED)
        norm_parts = [p.rstrip(" .") for p in PurePosixPath(rule).parts if p not in ("", ".")]
        if any(not p for p in norm_parts):
            raise DomainError("exclusive_path_unverified", f"独占路径包含非法空段或仅尾随点/空格：{rule}", exit_code=EXIT_BLOCKED)
        norm_rule = "/".join(norm_parts)
        try:
            resolved = Path(os.path.realpath(ws_real / norm_rule))
        except OSError as exc:
            raise DomainError("exclusive_path_unverified", f"独占路径无法解析：{exc}", exit_code=EXIT_BLOCKED)
        res_parts = [p.rstrip(" .") if i > 0 else p for i, p in enumerate(resolved.parts)]
        res_cf = Path(*res_parts)
        res_cf = Path(str(res_cf).casefold())
        if res_cf != ws_cf and ws_cf not in res_cf.parents:
            raise DomainError("exclusive_path_unverified",
                              f"独占路径解析后越出工作区根目录：{rule}",
                              exit_code=EXIT_BLOCKED)
        return res_cf

    def _frozen_branch_workspace_roots(
        self, task_id: str, role: str, conn: sqlite3.Connection | None = None
    ) -> list[str]:
        """若该分支存在活跃或未确认停写的冻结尝试，同时返回其冻结原物理目录（target_workspace_real）与原始路径。"""
        if not task_id:
            return []
        roots: list[str] = []
        if conn is not None:
            att_cols = {r[1] for r in conn.execute("PRAGMA table_info(attempts)").fetchall()}
            if "target_workspace" not in att_cols:
                return []
            real_expr = "COALESCE(target_workspace_real, '')" if "target_workspace_real" in att_cols else "''"
            rows = conn.execute(
                f"SELECT target_workspace, {real_expr} AS target_workspace_real, state, write_state, stop_state "
                "FROM attempts WHERE task_id = ? AND role = ? ORDER BY CAST(attempt_no AS INTEGER) DESC",
                (task_id, role),
            ).fetchall()
            for r in rows:
                if (r["write_state"] in ("writing", "unknown")
                        or r["state"] in ("claimed", "delivered", "delivering", "running",
                                          "queued", "unknown", "needs_verification", "timed_out")):
                    for cand in (str(r["target_workspace_real"] or "").strip(),
                                 str(r["target_workspace"] or "").strip()):
                        if cand and cand not in roots:
                            roots.append(cand)
                    if roots:
                        return roots
            return []
        attempts = self.store.rows("attempts", task_id=task_id, role=role)
        attempts.sort(key=lambda a: int(a.get("attempt_no") or 0), reverse=True)
        for a in attempts:
            if (a.get("write_state") in ("writing", "unknown")
                    or a.get("state") in ("claimed", "delivered", "delivering", "running",
                                          "queued", "unknown", "needs_verification", "timed_out")):
                for cand in (str(a.get("target_workspace_real") or "").strip(),
                             str(a.get("target_workspace") or "").strip()):
                    if cand and cand not in roots:
                        roots.append(cand)
                if roots:
                    return roots
        return []

    def _frozen_branch_workspace(self, task_id: str, role: str,
                                 conn: sqlite3.Connection | None = None) -> str:
        roots = self._frozen_branch_workspace_roots(task_id, role, conn=conn)
        return roots[0] if roots else ""

    def _validate_physical_exclusive_overlaps(
        self,
        plan_entries: list[dict[str, Any]],
        *,
        task_id: str = "",
        override_bindings: dict[str, dict[str, Any]] | None = None,
        require_verified_workspace: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """按各分支冻结原物理根/当前根或已核验绑定工作区解析物理绝对目录，阻断等价/父子/大小写/联接改向冲突。"""
        claimed: list[tuple[str, Path, str]] = []
        overrides = override_bindings or {}
        for entry in plan_entries:
            paths = list(entry.get("exclusive_paths") or [])
            if not paths:
                continue
            owner = entry["participant"]
            skey = entry["session"]
            frozen_roots = self._frozen_branch_workspace_roots(task_id, owner, conn=conn)
            ws_candidates: list[str] = list(frozen_roots)
            if not ws_candidates:
                if skey in overrides:
                    binding_row = overrides[skey]
                elif conn is not None:
                    got = conn.execute("SELECT * FROM bindings WHERE role = ?", (skey,)).fetchone()
                    binding_row = dict(got) if got else {}
                else:
                    binding_row = self.binding(skey) or {}
                ws_raw = str(binding_row.get("workspace") or "").strip()
                if require_verified_workspace:
                    if not binding_row or str(binding_row.get("revoked_at") or "").strip() or not ws_raw:
                        raise DomainError(
                            "exclusive_path_unverified",
                            f"分支 {owner} 声明了独占路径但缺少有效工作区绑定，拒绝授予写权",
                            exit_code=EXIT_BLOCKED,
                        )
                if ws_raw:
                    ws_candidates.append(ws_raw)
            if not ws_candidates:
                continue
            for ws_raw in ws_candidates:
                for rule in paths:
                    abs_cf = self._resolve_owner_exclusive_root(ws_raw, rule)
                    for prev_owner, prev_cf, prev_rule in claimed:
                        if prev_owner == owner:
                            continue
                        if abs_cf == prev_cf or prev_cf in abs_cf.parents or abs_cf in prev_cf.parents:
                            raise DomainError(
                                "exclusive_path_overlap",
                                f"分支 {owner}({rule}) 与 {prev_owner}({prev_rule}) 在物理绝对目录上重叠",
                                exit_code=EXIT_BLOCKED,
                            )
                    claimed.append((owner, abs_cf, rule))

    @staticmethod
    def _protected_headless_artifact_paths(
        attempt: Mapping[str, Any] | None,
        work_root: str,
    ) -> set[Path] | None:
        if not attempt or not work_root:
            return None
        try:
            meta = json.loads(attempt.get("worktree_json") or "{}")
        except (TypeError, ValueError):
            return None
        if not isinstance(meta, dict) or meta.get("execution_origin") != "headless_cli":
            return None
        try:
            from .headless_coordinator import pin_material

            pin_name, _ = pin_material(attempt)
        except Exception:
            return None
        try:
            resolved = (Path(work_root) / pin_name).resolve()
        except OSError:
            return None
        return {Path(str(resolved).casefold())}

    def _check_exclusive_paths(
        self,
        task_id: str,
        role: str,
        artifacts: Iterable[Any],
        workspace: str,
        *,
        protected_exact_paths: set[Path] | None = None,
    ) -> None:
        """双向校验独占路径：按各自所有者绑定工作区解析物理绝对路径，禁写他人独占物理目录。"""
        plan_entries = self.plan(task_id)
        own_rules: list[str] = []
        other_rules: list[tuple[str, str, str]] = []
        for p in plan_entries:
            paths = list(p.get("exclusive_paths") or [])
            if p.get("participant") == role:
                own_rules = paths
            else:
                owner_ws = self._frozen_branch_workspace(task_id, str(p.get("participant") or ""))
                if not owner_ws:
                    owner_binding = self.binding(p["session"]) or {}
                    owner_ws = str(owner_binding.get("workspace") or "").strip()
                for rule in paths:
                    other_rules.append((p["participant"], rule, owner_ws))
        if not own_rules and not other_rules:
            return
        art_list = list(artifacts)
        if not art_list:
            return
        ws_raw = str(workspace or "").strip()
        if not ws_raw:
            raise DomainError("exclusive_path_violation", "缺少工作区根路径，无法校验独占路径", exit_code=EXIT_BLOCKED)
        ws_root = Path(ws_raw).resolve()

        own_roots = [self._resolve_owner_exclusive_root(ws_raw, r) for r in own_rules]
        other_roots = [
            (owner, self._resolve_owner_exclusive_root(o_ws or ws_raw, r))
            for owner, r, o_ws in other_rules
        ]

        for art in art_list:
            raw_path = str(art.get("path") or "") if isinstance(art, dict) else str(art or "")
            if not raw_path.strip():
                continue
            art_path = Path(raw_path)
            if not art_path.is_absolute():
                art_path = ws_root / art_path
            art_resolved = art_path.resolve()
            try:
                art_resolved.relative_to(ws_root)
            except ValueError:
                raise DomainError("exclusive_path_violation",
                                  f"分支 {role} 提交工件越出工作区根目录",
                                  exit_code=EXIT_BLOCKED)
            art_cf = Path(str(art_resolved).casefold())
            if protected_exact_paths and art_cf in protected_exact_paths:
                continue
            if own_roots and not any(art_cf == r or r in art_cf.parents for r in own_roots):
                raise DomainError("exclusive_path_violation",
                                  f"分支 {role} 提交工件不在自身独占路径白名单内",
                                  exit_code=EXIT_BLOCKED)
            for owner, o_root in other_roots:
                if art_cf == o_root or o_root in art_cf.parents:
                    raise DomainError("exclusive_path_violation",
                                      f"分支 {role} 越权提交了 {owner} 独占路径下的工件",
                                      exit_code=EXIT_BLOCKED)


    # ---- MCP 领单接入（Kimi Work 等拉取式宿主） ----
    def _mcp_branch(self, task_id: str, endpoint: dict[str, Any]) -> dict[str, Any]:
        session_key = str(endpoint.get("sessionKey") or "")
        for branch in self.store.rows("branches", task_id=task_id):
            if branch.get("session_key") == session_key:
                return branch
        raise DomainError("mcp_branch_missing",
                          f"任务没有 {endpoint.get('endpointId')} 的参与分支",
                          exit_code=EXIT_USAGE)

    def _manual_hook_endpoint(self) -> str:
        runtime = self._kimiwork_runtime
        return getattr(runtime, "endpoint_id", "kimiwork") if runtime is not None else ""

    def _manual_runtime_for(self, endpoint: Any):
        if not isinstance(endpoint, str) or not endpoint:
            return None
        if self._shared_ledger_test:
            return self._manual_runtimes.get(endpoint)
        return self._kimiwork_runtime if endpoint == self._manual_hook_endpoint() else None

    def _opencode_enabled(self) -> bool:
        return (self.source == "real" and self._coordinator_service and
                self._approval_queue is not None and getattr(self, "_opencode_pilot", None) is not None
                and os.environ.get("TRISESSION_ALLOW_REAL_DELIVERY") == "1")

    def _opencode_matches(self, binding: dict[str, Any], *, read_store=None) -> bool:
        if not self._opencode_enabled():
            return False
        actual = hashlib.sha256(str(binding.get("session_id") or "").encode()).hexdigest()
        expected = self._opencode_pilot["session_sha256"]
        if actual != expected and getattr(self, "_production_mode", False):
            from .shared_rebind import effective_session_sha

            deployment, _ = self._load_deployment()
            expected = effective_session_sha(self, deployment or {}, "opencode", binding, read_store=read_store)
        return (binding.get("harness") == "opencode" and binding.get("host") == "opencode-desktop"
                and binding.get("host_version") == self._opencode_pilot["host_version"]
                and actual == expected)

    def _mcp_binding(self, endpoint: dict[str, Any]) -> dict[str, Any]:
        binding = self.binding(str(endpoint.get("sessionKey") or "")) or {}
        if not binding:
            raise DomainError("mcp_binding_missing", "接入端未在试点登记会话绑定",
                              exit_code=EXIT_BLOCKED)
        if (self.source == "real" and "opencode" in (binding.get("harness"), endpoint.get("hostType"))
                and not (endpoint.get("endpointId") == endpoint.get("hostType") == "opencode"
                         and self._opencode_matches(binding))):
            raise DomainError("host_dispatch_unavailable",
                              "OpenCode native dispatch and readback are not connected",
                              exit_code=EXIT_BLOCKED)
        if str(binding.get("revoked_at") or "").strip():
            raise DomainError("mcp_binding_revoked", "接入端绑定已撤销", exit_code=EXIT_BLOCKED)
        if str(binding.get("verified") or "") != "1":
            raise DomainError("mcp_binding_unverified",
                              "接入端绑定未通过宿主核验", exit_code=EXIT_BLOCKED)
        expires = parse_timestamp(str(binding.get("valid_until") or ""))
        if expires is not None and datetime.now(timezone.utc) > expires:
            raise DomainError("mcp_binding_expired", "接入端绑定已过期", exit_code=EXIT_BLOCKED)
        verified_at = parse_timestamp(str(binding.get("verified_at") or ""))
        if verified_at is None or datetime.now(timezone.utc) - verified_at > timedelta(hours=24):
            raise DomainError("mcp_binding_unverified",
                              "接入端绑定核验时间无效或超过 24 小时", exit_code=EXIT_BLOCKED)
        if str(binding.get("workspace") or "") != str(endpoint.get("workspace") or ""):
            raise DomainError("mcp_workspace_mismatch",
                              "接入端工作区与会话绑定工作区不一致", exit_code=EXIT_BLOCKED)
        if str(binding.get("host") or "") != str(endpoint.get("host") or ""):
            raise DomainError("mcp_host_mismatch",
                              "接入端宿主与会话绑定宿主不一致", exit_code=EXIT_BLOCKED)
        expected_session = str(endpoint.get("sessionId") or "").strip()
        if expected_session and expected_session != str(binding.get("session_id") or ""):
            raise DomainError("mcp_session_mismatch",
                              "接入端原会话与会话绑定不一致", exit_code=EXIT_BLOCKED)
        return binding

    def _claim_receipt_id(self, task_id: str, endpoint_id: str, attempt_no: int) -> str:
        return "CLM-" + digest({"task": task_id, "endpoint": endpoint_id,
                                "attempt": attempt_no})[:20]

    @staticmethod
    def _same_attempt_target(attempt: dict[str, Any], binding: dict[str, Any]) -> bool:
        return ((attempt.get("target_host"), attempt.get("target_session_id")) ==
                (binding.get("host"), binding.get("session_id"))
                and (attempt.get("binding_generation") or "0") == (binding.get("generation") or "0"))

    def _uses_mcp_dispatch(self, binding: dict[str, Any]) -> bool:
        if binding.get("transport") != "mcp-claim":
            return False
        harness = binding.get("harness")
        return ((self.source == "real" and (harness == "dsh" or self._opencode_matches(binding)))
                or (self.source == "synthetic" and harness == "opencode"
                    and (self.adapters.config_dir / "opencode.bridge.json").is_file()))

    def _native_mcp_dispatch(self, attempt: dict[str, Any], binding: dict[str, Any]) -> bool:
        if self.source == "real" and binding.get("harness") == "opencode":
            if not self._opencode_matches(binding):
                return False
            evidence = json.loads(attempt.get("native_delivery_json") or "{}")
            if evidence.get("state") != "verified" or not evidence.get("native_message_id"):
                return False
        elif self.source == "synthetic" and binding.get("harness") == "opencode":
            if binding.get("transport") != "mcp-claim":
                return False
            with self.store.connect() as conn:
                proof = conn.execute(
                    "SELECT 1 FROM opencode_wakes WHERE delivery_id = ? AND state = 'submitted'",
                    (attempt["delivery_id"],),
                ).fetchone()
            if not proof:
                return False
        elif not self._uses_mcp_dispatch(binding):
            return False
        dispatch_id = f"{attempt['task_id']}/{attempt['role']}/a{attempt['attempt_no']}"
        return (attempt["dispatch_id"] == dispatch_id
                and attempt["delivery_id"] == f"DEL-{digest({'dispatch': dispatch_id})[:24]}"
                and self._same_attempt_target(attempt, binding))

    @staticmethod
    def _attach_shared_proof_for_acceptance(conn, path: Path) -> str:
        """Keep a rollback-journal read lock until the acceptance transaction ends."""
        if not conn.in_transaction:
            raise DomainError("proof_transaction_required", "终验证明必须在事务内检查", exit_code=EXIT_BLOCKED)
        actual = path.resolve(strict=True)
        databases = conn.execute("PRAGMA database_list").fetchall()
        for _, alias, filename in databases:
            if filename and Path(filename).samefile(actual):
                if not str(alias).startswith("shared_proof_"):
                    raise DomainError("proof_store_invalid", "证明库不得与账本重合", exit_code=EXIT_BLOCKED)
                if conn.execute(f"PRAGMA {alias}.journal_mode").fetchone()[0].lower() != "delete":
                    raise DomainError("proof_store_invalid", "终验证明库必须使用 DELETE 日志", exit_code=EXIT_BLOCKED)
                if int(conn.execute(f"PRAGMA {alias}.synchronous").fetchone()[0]) < 2:
                    raise DomainError("proof_store_invalid", "终验证明库必须使用 FULL 同步", exit_code=EXIT_BLOCKED)
                return str(alias)
        alias = f"shared_proof_{sum(str(row[1]).startswith('shared_proof_') for row in databases)}"
        conn.execute(f"ATTACH DATABASE ? AS {alias}", (actual.as_uri() + "?mode=ro",))
        if conn.execute(f"PRAGMA {alias}.journal_mode").fetchone()[0].lower() != "delete":
            raise DomainError("proof_store_invalid", "终验证明库必须使用 DELETE 日志", exit_code=EXIT_BLOCKED)
        if int(conn.execute(f"PRAGMA {alias}.synchronous").fetchone()[0]) < 2:
            raise DomainError("proof_store_invalid", "终验证明库必须使用 FULL 同步", exit_code=EXIT_BLOCKED)
        return alias

    def _verify_shared_handback(self, conn, task_id, role, binding, attempt, receipt, *, closed_pool=False) -> None:
        """Recheck the shared test ledger's protected approval, binding and sealed commit."""
        from .admin_auth import get_current_windows_token_identity

        deployment, _ = self._load_deployment()
        if not self._shared_ledger_test or not self._approval_deployment_matches(deployment):
            raise DomainError("approval_unavailable", "同账本试点部署已变化", exit_code=EXIT_BLOCKED)
        manual = self._manual_runtime_for(role)
        metadata = json.loads(attempt.get("worktree_json") or "{}")
        codex_headless = (
            role == "codex"
            and metadata.get("execution_origin") == "headless_cli"
            and binding.get("harness") == "codex"
            and binding.get("transport") == "self"
        )
        zcode_headless = (role == "zcode" and self._zcode_registered()
                          and metadata.get("execution_origin") == "headless_cli")
        worker_valid = ((role in ("dsh", "opencode", "kimiwork", "kimicode", "antigravity") or zcode_headless)
                        and binding.get("harness") == role and binding.get("transport") == "mcp-claim")
        if (not (worker_valid or codex_headless)
                or attempt["state"] != "handed_back" or not self._same_attempt_target(attempt, binding)):
            raise DomainError("branches_not_accepted", "交回与原宿主绑定不一致", exit_code=EXIT_BLOCKED)
        mode = metadata.get("dispatch_mode")
        if metadata.get("execution_origin") == "headless_cli":
            from .headless_coordinator import require_completed

            require_completed(attempt)
        if (manual and mode != "manual_wake"
                or (not manual and metadata.get("execution_origin") == "headless_cli" and mode != "manual_wake")
                or (not manual and metadata.get("execution_origin") != "headless_cli"
                    and (not self._native_mcp_dispatch(attempt, binding)
                         or (role == "opencode" and mode != "opencode_native")))):
            raise DomainError("branches_not_accepted", "交回缺少该端的真实派工证据", exit_code=EXIT_BLOCKED)
        server, _, _, _ = self._load_coordinator_mcp_tool(
            "list_mcp_tasks", {"endpoint_id": role, "tool_args": {}},
            get_current_windows_token_identity(), approval_setup=True, kimiwork_internal=manual is not None,
            codex_worker_internal=codex_headless, zcode_worker_internal=zcode_headless,
        )
        if (server.endpoint["sessionKey"] != role or server.endpoint.get("hostType") != role
                or not self._same_attempt_target(attempt, self._mcp_binding(server.endpoint))):
            raise DomainError("branches_not_accepted", "终验端点归属变化", exit_code=EXIT_BLOCKED)
        claim = conn.execute(
            "SELECT * FROM receipts WHERE task_id=? AND role=? AND attempt_no=? AND kind='claim' AND state='accepted'",
            (task_id, role, attempt["attempt_no"]),
        ).fetchall()
        if len(claim) != 1 or not self._claim_matches(dict(claim[0]), task_id, attempt, server.endpoint, binding):
            raise DomainError("branches_not_accepted", "交回缺少同一当前尝试的领取", exit_code=EXIT_BLOCKED)
        try:
            alias = self._attach_shared_proof_for_acceptance(conn, server.proof_db)
            from .shared_task_start import has_policy, require_use
            policy = has_policy(conn, task_id)
            for tool, receipt_id in (("trisession_claim_task", claim[0]["receipt_id"]),
                                     ("trisession_submit_result", receipt["receipt_id"])):
                uses = conn.execute(
                    f"SELECT approval_request_id,approval_mode FROM {alias}.proofs WHERE task_id=? AND attempt_no=? AND binding_generation=? "
                    "AND lower(conv_digest)=? AND approval_receipt_id=? AND tool_name=? AND used=1 "
                    "AND approval_mode IN (?,?) AND length(approval_request_id)>0 AND length(host_call_id)>0",
                    (task_id, int(attempt["attempt_no"]), str(attempt["binding_generation"]),
                     server.expected_conv_digest, receipt_id, tool,
                     "human_confirmed", "policy_preauthorized" if policy else "human_confirmed"),
                ).fetchall()
                if len(uses) != 1:
                    raise DomainError("branches_not_accepted", "领取或交回缺少独立批准证据", exit_code=EXIT_BLOCKED)
                if policy:
                    kwargs = {"closed_pool": True} if closed_pool else {}
                    require_use(conn, self, task_id, role, tool, int(attempt["attempt_no"]), *uses[0], **kwargs)
            self._assert_pinned_worktree(attempt, receipt)
            workspace, acl, frozen = self._manual_worktree_acl(attempt)
            acl.verify(workspace, writable=False, expected_root=frozen)
        except (OSError, sqlite3.Error, ValueError) as error:
            raise DomainError("branches_not_accepted", "交回批准或工作树收权待核", exit_code=EXIT_BLOCKED) from error

    def _claim_matches(self, row: dict[str, Any] | None, task_id: str,
                       attempt: dict[str, Any] | None, endpoint: dict[str, Any],
                       binding: dict[str, Any]) -> bool:
        if not row or not attempt or row.get("kind") != "claim" or row.get("state") != "accepted":
            return False
        claim_id = attempt["delivery_id"]
        if attempt.get("worktree_json") or self._native_mcp_dispatch(attempt, binding):
            claim_id = self._claim_receipt_id(task_id, str(endpoint["endpointId"]),
                                              int(attempt["attempt_no"]))
        if row["receipt_id"] != claim_id or row["role"] != attempt["role"]:
            return False
        frozen = json.loads(row.get("refs") or "{}")
        current = {"endpointId": endpoint["endpointId"], "sessionKey": endpoint["sessionKey"],
                   "host": endpoint["host"], "workspace": endpoint["workspace"],
                   "taskId": task_id, "attempt": attempt["attempt_no"],
                   "targetHost": binding.get("host"), "targetSession": binding.get("session_id")}
        return (all(str(frozen.get(key)) == str(value) for key, value in current.items())
                and str(frozen.get("bindingGeneration") or "0") == str(binding.get("generation") or "0")
                and self._same_attempt_target(attempt, binding))

    def _worktree_claim_readback_state(self, task_id: str, attempt: dict[str, Any] | None,
                                      endpoint: dict[str, Any], binding: dict[str, Any],
                                      claim: dict[str, Any] | None) -> str:
        """Return active_writable | unclaimed | activation_pending | needs_verification | historical | stale_claim."""
        if attempt is None:
            return "unclaimed"
        if claim is None:
            if attempt["state"] == "claim_activating":
                return "activation_pending"
            if attempt["state"] in ("needs_verification", "needs-verification"):
                return "needs_verification"
            return "unclaimed"
        if not self._claim_matches(claim, task_id, attempt, endpoint, binding):
            return "stale_claim"
        handback = self._attempt_receipt(task_id, attempt["role"], int(attempt["attempt_no"]), "handback", "accepted")
        if attempt["state"] == "handed_back" or handback is not None:
            return "historical"
        if attempt["state"] == "claim_activating":
            return "activation_pending"
        if attempt["state"] in ("needs_verification", "needs-verification") or attempt.get("write_state") == "unknown":
            return "needs_verification"
        try:
            meta = json.loads(attempt.get("worktree_json") or "{}")
            if not isinstance(meta, dict):
                return "needs_verification"
        except (TypeError, ValueError):
            return "needs_verification"
        if meta.get("dispatch_mode") == "manual_wake":
            if (attempt["state"], attempt.get("write_state")) != ("claimed", "writing"):
                return "needs_verification"
        elif attempt["state"] not in ("delivered", "claimed"):
            return "needs_verification"
        if meta and self.source == "real":
            try:
                root, acl, frozen = self._manual_worktree_acl(attempt)
                self._worktree_validate(attempt)
                self._assert_isolated_lock(attempt)
                acl.verify(root, writable=True, expected_root=frozen)
            except (DomainError, PermissionError, OSError, ValueError):
                return "needs_verification"
        return "active_writable"

    def list_mcp_tasks(self, *, endpoint: dict[str, Any],
                       task_id: str | None = None) -> list[dict[str, Any]]:
        """列出该接入端有权领取/已领取的任务；不返回其他工作区或未授权任务。"""
        binding = self._mcp_binding(endpoint)
        out: list[dict[str, Any]] = []
        tasks = [self.task(task_id)] if task_id else self.store.rows("tasks")
        hidden = frozenset()
        if self._production_mode:
            from .pool_runtime import task_ids
            from .shared_task_start import _has_table

            with self.store.connect() as conn:
                hidden = task_ids(conn)
                if _has_table(conn, "dispatch_pool_approvals"):
                    hidden |= frozenset(row[0] for row in conn.execute("SELECT task_id FROM dispatch_pool_approvals"))
        for task in tasks:
            if task["status"] in TERMINAL_TASK_STATES or task["task_id"] in hidden:
                continue
            try:
                branch = self._mcp_branch(task["task_id"], endpoint)
            except DomainError:
                continue
            attempt_no = int(branch["current_attempt"] or 0)
            attempt = (self.attempt(task["task_id"], branch["role"], attempt_no)
                       if attempt_no > 0 else None)
            state = "claimable" if branch["status"] == "pending" and attempt is None else (
                "claimed" if attempt and attempt["state"] == "claimed" else (
                    "handed_back" if attempt and attempt["state"] == "handed_back" else
                    branch["status"]))
            handback = self._attempt_receipt(task["task_id"], branch["role"], attempt_no,
                                             "handback", "accepted") if attempt_no else None
            claim_id = (attempt or {}).get("delivery_id", "")
            claim = self.store.row("receipts", receipt_id=claim_id) if claim_id else None
            owns_claim = self._claim_matches(claim, task["task_id"], attempt, endpoint, binding)
            usable_claim_id = claim_id if owns_claim else ""
            usable_handback_id = (handback or {}).get("receipt_id", "") if owns_claim else ""
            if attempt and (attempt.get("worktree_json") or self._native_mcp_dispatch(attempt, binding)):
                claim = self._attempt_receipt(task["task_id"], branch["role"], attempt_no,
                                               "claim", "accepted")
                claim_id = (claim or {}).get("receipt_id", "")
                readback_state = self._worktree_claim_readback_state(
                    task["task_id"], attempt, endpoint, binding, claim,
                )
                owns_claim = readback_state in ("active_writable", "historical", "activation_pending", "needs_verification")
                if readback_state == "active_writable":
                    state = "claimed"
                    usable_claim_id = claim_id
                    usable_handback_id = ""
                elif readback_state == "historical":
                    state = "handed_back"
                    usable_claim_id = ""
                    usable_handback_id = (handback or {}).get("receipt_id", "")
                elif readback_state in ("activation_pending", "needs_verification"):
                    state = "needs_verification"
                    usable_claim_id = ""
                    usable_handback_id = ""
                elif readback_state == "stale_claim":
                    state = "stale_claim"
                    usable_claim_id = ""
                    usable_handback_id = ""
                else:
                    state = "claimable" if attempt["state"] == "delivered" else branch["status"]
                    usable_claim_id = ""
                    usable_handback_id = ""
            elif claim_id and not owns_claim:
                state = "stale_claim"
                usable_claim_id = ""
                usable_handback_id = ""
            if self._uses_mcp_dispatch(binding):
                if self._cancel_locked(task):
                    state = task["status"]
                elif not attempt:
                    state = "awaiting_host_delivery"
            out.append({"taskId": task["task_id"], "title": task["title"],
                        "scope": task["scope"], "state": state,
                        "taskStatus": task["status"], "attempt": attempt_no,
                        "claimReceiptId": usable_claim_id,
                        "handbackReceiptId": usable_handback_id})
        return out

    def _mcp_claim_receipt(self, task_id: str, branch: dict[str, Any],
                           endpoint: dict[str, Any], binding: dict[str, Any],
                           attempt_no: int, claim_id: str) -> dict[str, Any]:
        frozen = {"endpointId": str(endpoint["endpointId"]),
                  "sessionKey": str(endpoint["sessionKey"]),
                  "host": str(endpoint["host"]),
                  "workspace": str(endpoint["workspace"]),
                  "taskId": task_id, "attempt": attempt_no,
                  "targetHost": str(binding.get("host") or ""),
                  "targetSession": str(binding.get("session_id") or ""),
                  "bindingGeneration": str(binding.get("generation") or "0")}
        return {"receipt_id": claim_id, "task_id": task_id, "role": branch["role"],
                "attempt_no": str(attempt_no), "kind": "claim",
                "payload_sha256": digest(frozen), "state": "accepted",
                "detail": "MCP 领单绑定", "refs": canonical(frozen),
                "assertions_json": "[]", "evidence_json": "[]", "artifacts_json": "[]",
                "content_sha256": "", "run_no": "0", "handback_id": "",
                "source": self.source, "created_at": utcnow()}

    def _assert_binding_active_in_tx(self, conn: sqlite3.Connection, session_key: str,
                                     expected_generation: str) -> None:
        got = conn.execute(
            "SELECT revoked_at, verified, valid_until, generation, transport FROM bindings WHERE role = ?",
            (session_key,),
        ).fetchone()
        if not got:
            raise DomainError("mcp_binding_missing", f"事务内未找到绑定：{session_key}", exit_code=EXIT_BLOCKED)
        if str(got[0] or "").strip():
            raise DomainError("mcp_binding_revoked", f"事务提交前检测到绑定 {session_key} 已撤销", exit_code=EXIT_BLOCKED)
        if self.source == "real" and str(got[4] or "").strip() != "self" and str(got[1] or "") != "1":
            raise DomainError("mcp_binding_unverified", f"事务提交前检测到绑定 {session_key} 未通过核验", exit_code=EXIT_BLOCKED)
        if expected_generation and str(got[3] or "0") != str(expected_generation):
            raise DomainError("mcp_binding_stale",
                              f"事务提交前检测到绑定代次已变更（期望 {expected_generation}，当前 {got[3]}）",
                              exit_code=EXIT_BLOCKED)
        exp = parse_timestamp(str(got[2] or ""))
        if exp is not None and datetime.now(timezone.utc) > exp:
            raise DomainError("mcp_binding_expired", f"事务提交前检测到绑定 {session_key} 已过期", exit_code=EXIT_BLOCKED)

    def _delivery_destination_guard(
        self, task_id: str, role: str, number: int, binding: dict[str, Any],
        host: str, session_id: str, *, frozen_scope: str = "", allow_controller: bool = False,
    ) -> Any:
        if self.source != "real":
            return None
        generation = str(binding.get("generation") or "")
        expected = (host, session_id, generation)

        def guard(conn: sqlite3.Connection) -> None:
            branch = conn.execute(
                "SELECT current_attempt, session_key, pause_state FROM branches WHERE task_id=? AND role=?",
                (task_id, role),
            ).fetchone()
            if (not branch or int(branch[0] or 0) != number or not all(expected)
                    or frozen_scope and branch[2] == "pending"):
                raise DomainError("stale_delivery_target", "目标尝试已失效，保留原交付记录", exit_code=EXIT_BLOCKED)
            key = str(branch[1] or role)
            self._assert_binding_active_in_tx(conn, key, generation)
            actual = conn.execute(
                "SELECT host, session_id, generation, account, workspace FROM bindings WHERE role=?",
                (key,),
            ).fetchone()
            identity = (*expected, binding.get("account"), binding.get("workspace"))
            if tuple(actual) != identity:
                raise DomainError("stale_delivery_target", "目标绑定已变化，保留原交付记录", exit_code=EXIT_BLOCKED)
            attempt = conn.execute(
                "SELECT target_host, target_session_id, binding_generation "
                "FROM attempts WHERE task_id=? AND role=? AND attempt_no=?",
                (task_id, role, number),
            ).fetchone()
            controller_inbox = (
                allow_controller and number == 0 and frozen_scope
                and binding.get("transport") == "self" and self._is_controller(role)
            )
            if not controller_inbox and (not attempt or tuple(attempt) != expected):
                raise DomainError("stale_delivery_target", "当前尝试与冻结目标不符", exit_code=EXIT_BLOCKED)
            if frozen_scope:
                try:
                    scope = json.loads(frozen_scope)
                except ValueError:
                    scope = None
                if not isinstance(scope, dict) or (
                    scope.get("attempt"), scope.get("host"), scope.get("sessionId"),
                    str(scope.get("generation") or ""), scope.get("account"), scope.get("workspace"),
                ) != (number, *identity):
                    raise DomainError("stale_delivery_target", "消息超出冻结尝试作用域", exit_code=EXIT_BLOCKED)

        return guard

    def _check_delivery_destination_now(self, guard: Any) -> None:
        self._check_pending_op_guard_now()
        if guard is not None:
            with self.store.connect() as conn:
                guard(conn)

    def _claim_native_mcp_dispatch(self, task_id: str, branch: dict[str, Any],
                                endpoint: dict[str, Any], binding: dict[str, Any],
                                *, expected_binding_generation: str = "") -> dict[str, Any]:
        no = int(branch["current_attempt"] or 0)
        attempt = self.attempt(task_id, branch["role"], no) if no else None
        blocked_code = f"{binding['harness']}_dispatch_not_ready"
        if (not attempt or not self._native_mcp_dispatch(attempt, binding)
                or attempt["state"] not in ("delivered", "handed_back")):
            raise DomainError(blocked_code, "等待 Codex 派工和原会话的宿主送达读回",
                              exit_code=EXIT_BLOCKED)
        existing = self._attempt_receipt(task_id, branch["role"], no, "claim", "accepted")
        if existing:
            if not self._claim_matches(existing, task_id, attempt, endpoint, binding):
                raise DomainError("claim_active_owner", "此尝试已归属另一登记端点",
                                  exit_code=EXIT_BLOCKED)
            handback = self._attempt_receipt(task_id, branch["role"], no, "handback", "accepted")
            return {"ok": True, "duplicate": True, "taskId": task_id, "attempt": no,
                    "claimReceiptId": existing["receipt_id"],
                    "handbackReceiptId": (handback or {}).get("receipt_id", ""),
                    "state": "handed_back" if handback else "claimed"}
        if attempt["state"] != "delivered":
            raise DomainError(blocked_code, "已交回尝试缺少领取凭证", exit_code=EXIT_BLOCKED)
        # 签发新 claim 前核对同分支历史尝试写锁、同账本/跨账本写锁以及物理独占目录
        prior_writing = [
            a for a in self.store.rows("attempts", task_id=task_id, role=branch["role"])
            if int(a["attempt_no"]) != no and a.get("write_state") == "writing" and a.get("stop_state") != "confirmed"
        ]
        if prior_writing:
            raise DomainError("stop_unconfirmed",
                              f"历史尝试 a{prior_writing[-1]['attempt_no']} 仍持 writing 写锁未确认停写，拒绝签发新 claim",
                              exit_code=EXIT_BLOCKED)
        ws_cur = str(binding.get("workspace") or endpoint.get("workspace") or "")
        ws_phys = self._require_workspace_physical_identity(ws_cur)
        frozen_real = str(attempt.get("target_workspace_real") or "").strip()
        frozen_dev = str(attempt.get("target_workspace_dev") or "").strip()
        frozen_ino = str(attempt.get("target_workspace_ino") or "").strip()
        if frozen_real and ws_phys.get("ok"):
            if (os.path.normcase(str(ws_phys.get("realPath") or "")) != os.path.normcase(frozen_real)
                    or (frozen_dev and str(ws_phys.get("device") or "") != frozen_dev)
                    or (frozen_ino and str(ws_phys.get("inode") or "") != frozen_ino)):
                raise DomainError(
                    "workspace_physical_identity_unverified",
                    "领单时目标工作区物理身份已偏离派工时冻结目录，拒绝签发 claim",
                    exit_code=EXIT_BLOCKED,
                )
        all_locks = self._unconfirmed_write_locks(
            workspace=ws_cur, exclude_task_id=task_id, same_task_role=branch["role"]
        )
        if all_locks:
            raise DomainError("stop_unconfirmed",
                              f"存在未确认停写写锁（{', '.join(all_locks[:3])}），拒绝签发新 claim",
                              exit_code=EXIT_BLOCKED)
        plan_entries = self.plan(task_id)
        self._validate_physical_exclusive_overlaps(
            plan_entries, task_id=task_id, require_verified_workspace=True
        )
        claim_id = self._claim_receipt_id(task_id, str(endpoint["endpointId"]), no)
        receipt = self._mcp_claim_receipt(task_id, branch, endpoint, binding, no, claim_id)
        skey = str(endpoint["sessionKey"])
        exp_gen = expected_binding_generation or str(binding.get("generation") or "0")

        def _tx_guard(conn: sqlite3.Connection) -> None:
            self._assert_binding_active_in_tx(conn, skey, exp_gen)
            ws_phys_tx = self._require_workspace_physical_identity(ws_cur)
            if frozen_real and ws_phys_tx.get("ok"):
                if (os.path.normcase(str(ws_phys_tx.get("realPath") or "")) != os.path.normcase(frozen_real)
                        or (frozen_dev and str(ws_phys_tx.get("device") or "") != frozen_dev)
                        or (frozen_ino and str(ws_phys_tx.get("inode") or "") != frozen_ino)):
                    raise DomainError(
                        "workspace_physical_identity_unverified",
                        "事务提交前检测到目标工作区物理身份发生漂移，拒绝签发 claim",
                        exit_code=EXIT_BLOCKED,
                    )
            locks_tx = self._unconfirmed_write_locks(
                workspace=ws_cur, exclude_task_id=task_id, same_task_role=branch["role"], conn_override=conn
            )
            if locks_tx:
                raise DomainError("stop_unconfirmed",
                                  f"事务提交前检测到未确认停写写锁（{', '.join(locks_tx[:3])}），拒绝签发 claim",
                                  exit_code=EXIT_BLOCKED)
            self._validate_physical_exclusive_overlaps(
                plan_entries, task_id=task_id, require_verified_workspace=True, conn=conn
            )

        self._record("task.claimed", rows={"receipts": receipt}, task_id=task_id,
                     role=branch["role"], actor=str(endpoint["endpointId"]), extra_tx=_tx_guard)
        return {"ok": True, "duplicate": False, "taskId": task_id, "attempt": no,
                "claimReceiptId": claim_id, "state": "claimed", "workspace": binding.get("workspace", "")}

    @_state_locked
    @_serialized
    def claim_mcp_task(self, *, endpoint: dict[str, Any], task_id: str,
                       expected_binding_generation: str = "") -> dict[str, Any]:
        """锁内重新读取并核验当前绑定、代次、独占路径与停写保锁；换绑后旧 claim 不作为当前领取。"""
        binding = self._mcp_binding(endpoint)
        skey = str(endpoint["sessionKey"])
        exp_gen = expected_binding_generation or str(binding.get("generation") or "0")
        if expected_binding_generation and str(binding.get("generation") or "0") != str(expected_binding_generation):
            raise DomainError("mcp_binding_stale",
                              f"绑定代次已变更（请求 {expected_binding_generation}，当前 {binding.get('generation')}）",
                              exit_code=EXIT_BLOCKED)
        task = self.task(task_id)
        if self._cancel_locked(task) or task["status"] in TERMINAL_TASK_STATES:
            raise DomainError("claim_closed", "任务已取消/关闭，不能再领单",
                              exit_code=EXIT_BLOCKED)
        if not self._plan_confirmed(task_id):
            raise DomainError("plan_unconfirmed", "任务计划尚未确认，禁止 MCP 领单",
                              exit_code=EXIT_BLOCKED)
        branch = self._mcp_branch(task_id, endpoint)
        no = int(branch["current_attempt"] or 0)
        existing = self.attempt(task_id, branch["role"], no) if no else None
        if self._production_mode and self._shared_ledger_test:
            if branch.get('write_scope') == 'scope:readonly':
                raise DomainError('worktree_role_read_only', '该职责无执行端写权', exit_code=EXIT_BLOCKED)
            if branch['role'] == 'antigravity' and self._committed_lead(task_id) == 'antigravity':
                from .headless_coordinator import _lease
                from .pool_runtime import linked_run

                with self.store.connect() as conn:
                    child = linked_run(conn, task_id)
                if (branch.get('write_scope') != 'scope:branch' or not child or child[2] != 'antigravity'
                        or child[5] is not None or not existing or _lease(existing).get('run') != child[3]):
                    raise DomainError('worktree_role_read_only', '该主控职责无独立工卡写权', exit_code=EXIT_BLOCKED)
        if existing and existing.get("worktree_json"):
            return self._claim_worktree(task_id, branch, existing, endpoint, binding)
        if self._uses_mcp_dispatch(binding) or (existing and self._native_mcp_dispatch(existing, binding)):
            return self._claim_native_mcp_dispatch(
                task_id, branch, endpoint, binding, expected_binding_generation=exp_gen
            )
        if no > 0:
            attempt = self.attempt(task_id, branch["role"], no)
            claim_id = self._claim_receipt_id(task_id, str(endpoint["endpointId"]), no)
            claim = self.store.row("receipts", receipt_id=claim_id)
            same_frozen = self._claim_matches(claim, task_id, attempt, endpoint, binding)
            # 同冻结身份/同尝试的幂等重放放行只读返回；其余凡上一轮仍持 writing 未确认停写一律阻断
            if same_frozen and attempt["state"] in ("claimed", "delivered", "handed_back"):
                handback = self._attempt_receipt(task_id, branch["role"], no,
                                                 "handback", "accepted")
                return {"ok": True, "duplicate": True, "taskId": task_id,
                        "attempt": no, "claimReceiptId": claim_id,
                        "handbackReceiptId": (handback or {}).get("receipt_id", ""),
                        "state": attempt["state"]}
            writing_locked = (
                attempt.get("write_state") == "writing"
                and attempt.get("stop_state") != "confirmed"
            )
            if attempt["state"] != "claimed" and writing_locked:
                raise DomainError("stop_unconfirmed",
                                  f"上一轮 a{no} 仍标记 writing 且未确认停写，拒绝 MCP 新领单",
                                  exit_code=EXIT_BLOCKED)
            if attempt["state"] == "timed_out" and (
                    attempt["stop_state"] != "confirmed"
                    or attempt["children_stop_state"] != "confirmed"):
                raise DomainError("stop_unconfirmed",
                                  f"上一轮 a{no} 超时停写/子任务未确认，拒绝 MCP 新领单",
                                  exit_code=EXIT_BLOCKED)
            if attempt["state"] == "stopped" and attempt["children_stop_state"] != "confirmed":
                raise DomainError("stop_unconfirmed",
                                  f"上一轮 a{no} 子任务停写未确认，拒绝 MCP 新领单",
                                  exit_code=EXIT_BLOCKED)
            if attempt["state"] in ("delivering", "queued", "delivered",
                                         "unknown", "needs_verification"):
                raise DomainError("previous_active",
                                  f"上一轮 a{no} 状态 {attempt['state']}，不可 MCP 新领单",
                                  exit_code=EXIT_BLOCKED)
            if attempt["state"] == "failed" and attempt["write_state"] != "not_delivered":
                raise DomainError("stop_unconfirmed",
                                  f"上一轮 a{no} 未确认未送达，拒绝 MCP 新领单",
                                  exit_code=EXIT_BLOCKED)
            if (attempt["state"] in ("claimed", "delivered", "running", "unknown")
                    and not same_frozen):
                raise DomainError(
                    "claim_active_owner",
                    "当前尝试仍绑定原端点/会话/工作区，活跃或停写未知时禁止换绑后覆盖领取",
                    exit_code=EXIT_BLOCKED)
            if (attempt["state"] == "handed_back" and not same_frozen
                    and not self._attempt_receipt(task_id, branch["role"], no,
                                                  "handback", "accepted")):
                raise DomainError(
                    "claim_active_owner",
                    "交回尚未安全终验，旧尝试仍持有原归属，禁止换绑后覆盖领取",
                    exit_code=EXIT_BLOCKED)
            new_no = no + 1
        else:
            new_no = 1
        if self.store.row("attempts", task_id=task_id, role=branch["role"], attempt_no=str(new_no)):
            raise DomainError("worktree_reservation_conflict", "下一尝试号已预留，拒绝覆盖", exit_code=EXIT_BLOCKED)
        ws_cur = str(binding.get("workspace") or endpoint.get("workspace") or "")
        ws_phys = self._require_workspace_physical_identity(ws_cur)
        # 签发全新写权前：统一检查同任务其他分支、同账本/跨命名空间重叠物理目录未确认写锁 + 物理独占目录冲突
        all_locks = self._unconfirmed_write_locks(
            workspace=ws_cur, exclude_task_id=task_id, same_task_role=branch["role"]
        )
        if all_locks:
            raise DomainError("stop_unconfirmed",
                              f"存在未确认停写的写锁（{', '.join(all_locks[:3])}），拒绝开启新尝试",
                              exit_code=EXIT_BLOCKED)
        plan_entries = self.plan(task_id)
        self._validate_physical_exclusive_overlaps(
            plan_entries, task_id=task_id, require_verified_workspace=True
        )
        claim_id = self._claim_receipt_id(task_id, str(endpoint["endpointId"]), new_no)
        attempt = {
            "task_id": task_id, "role": branch["role"], "attempt_no": str(new_no),
            "dispatch_id": f"{task_id}/{branch['role']}/mcp-claim/{new_no}",
            "state": "claimed", "detail": f"MCP 领单：{endpoint['endpointId']}",
            "target_host": binding.get("host", ""),
            "target_session_id": binding.get("session_id", ""),
            "target_workspace": ws_cur,
            "target_workspace_real": str(ws_phys.get("realPath") or "") if ws_phys.get("ok") else "",
            "target_workspace_dev": str(ws_phys.get("device") or "") if ws_phys.get("ok") else "",
            "target_workspace_ino": str(ws_phys.get("inode") or "") if ws_phys.get("ok") else "",
            "binding_generation": binding.get("generation") or "0",
            "stop_state": "", "children_stop_state": "",
            "host_stop_evidence": "", "children_evidence": "",
            "write_state": "writing", "delivery_id": claim_id, "receipt_id": "",
            "run_no": "0", "created_at": utcnow(), "updated_at": utcnow(),
        }
        branch_row = self._branch_put(task_id, branch["role"], status="running",
                                      current_attempt=str(new_no), blocker="")
        task_row = self._task_status_after(task_id, "dispatched")
        claim_receipt = self._mcp_claim_receipt(task_id, branch, endpoint, binding,
                                                new_no, claim_id)

        def _claim_tx_guard(conn: sqlite3.Connection) -> None:
            self._assert_binding_active_in_tx(conn, skey, exp_gen)
            ws_phys_tx = self._require_workspace_physical_identity(ws_cur)
            if attempt["target_workspace_real"] and ws_phys_tx.get("ok"):
                if (os.path.normcase(str(ws_phys_tx.get("realPath") or "")) != os.path.normcase(attempt["target_workspace_real"])
                        or (attempt["target_workspace_dev"] and str(ws_phys_tx.get("device") or "") != attempt["target_workspace_dev"])
                        or (attempt["target_workspace_ino"] and str(ws_phys_tx.get("inode") or "") != attempt["target_workspace_ino"])):
                    raise DomainError(
                        "workspace_physical_identity_unverified",
                        "事务提交前检测到目标工作区物理身份发生漂移，拒绝 MCP 领单",
                        exit_code=EXIT_BLOCKED,
                    )
            self._ensure_control_tables(conn)
            prow = conn.execute("SELECT confirmed FROM plan_confirmations WHERE task_id = ?", (task_id,)).fetchone()
            if ((prow is not None and not bool(prow[0]))
                    or (self._shared_ledger_test and (prow is None or type(prow[0]) is not int or prow[0] != 1))):
                raise DomainError("plan_unconfirmed", "事务提交前检测到计划尚未确认，禁止 MCP 领单", exit_code=EXIT_BLOCKED)
            locks_tx = self._unconfirmed_write_locks(
                workspace=ws_cur, exclude_task_id=task_id, same_task_role=branch["role"], conn_override=conn
            )
            if locks_tx:
                raise DomainError("stop_unconfirmed",
                                  f"事务提交前检测到未确认停写写锁（{', '.join(locks_tx[:3])}），拒绝开启新尝试",
                                  exit_code=EXIT_BLOCKED)
            self._validate_physical_exclusive_overlaps(
                plan_entries, task_id=task_id, require_verified_workspace=True, conn=conn
            )

        self._record("task.claimed",
                     rows={"attempts": attempt, "branches": branch_row, "tasks": task_row,
                           "receipts": claim_receipt},
                     task_id=task_id, role=branch["role"], actor=str(endpoint["endpointId"]),
                     extra_tx=_claim_tx_guard)
        return {"ok": True, "duplicate": False, "taskId": task_id, "attempt": new_no,
                "claimReceiptId": claim_id, "state": "claimed",
                "workspace": binding.get("workspace", "")}

    def submit_mcp_result(self, *, endpoint: dict[str, Any], task_id: str,
                          claim_receipt_id: str, summary: str,
                          assertions: Iterable[Any] = (), evidence: Iterable[Any] = (),
                          artifacts: Iterable[Any] = (), run_no: int = 1,
                          message_refs: Iterable[str] = (),
                          expected_binding_generation: str = "") -> dict[str, Any]:
        with self.store.lock():
            return self._submit_mcp_result_locked(
                endpoint=endpoint, task_id=task_id, claim_receipt_id=claim_receipt_id,
                summary=summary, assertions=assertions, evidence=evidence,
                artifacts=artifacts, run_no=run_no, message_refs=message_refs,
                expected_binding_generation=expected_binding_generation)

    def _submit_mcp_result_locked(self, *, endpoint: dict[str, Any], task_id: str,
                          claim_receipt_id: str, summary: str,
                          assertions: Iterable[Any] = (), evidence: Iterable[Any] = (),
                          artifacts: Iterable[Any] = (), run_no: int = 1,
                          message_refs: Iterable[str] = (),
                          expected_binding_generation: str = "") -> dict[str, Any]:
        """校验接入端/工作区/认领回执/当前尝试/绑定代次后，复用现有 handback 记录交回。"""
        binding = self._mcp_binding(endpoint)
        if expected_binding_generation and str(binding.get("generation") or "0") != str(expected_binding_generation):
            raise DomainError("mcp_binding_stale",
                              f"绑定代次已变更（请求 {expected_binding_generation}，当前 {binding.get('generation')}）",
                              exit_code=EXIT_BLOCKED)
        task = self.task(task_id)
        branch = self._mcp_branch(task_id, endpoint)
        no = int(branch["current_attempt"] or 0)
        attempt = self.attempt(task_id, branch["role"], no) if no > 0 else None
        claim = self.store.row("receipts", receipt_id=str(claim_receipt_id)) \
            if claim_receipt_id else None
        if not self._claim_matches(claim, task_id, attempt, endpoint, binding):
            if (claim and attempt and attempt.get("worktree_json") and claim.get("task_id") == task_id
                    and claim.get("role") == branch["role"] and claim.get("kind") == "claim"
                    and claim.get("attempt_no") != str(no)):
                self._record("handback.stale_claim", rows={}, task_id=task_id, role=branch["role"],
                             actor=str(endpoint["endpointId"]), consume_proof=False)
            raise DomainError("claim_mismatch",
                              "认领回执/认证接入端/冻结目标与当前请求不一致",
                              exit_code=EXIT_BLOCKED)
        if self._cancel_locked(task):
            existing = self._latest_receipt(task_id, branch["role"], "handback", "accepted")
            if existing and str(existing.get("attempt_no")) == str(no):
                expected = self._handback_payload_sha(
                    task_id=task_id, role=branch["role"], attempt_no=no,
                    handback_state="final", summary=summary, refs=[],
                    observed={}, assertions=list(assertions), evidence=list(evidence),
                    artifacts=list(artifacts), run_no=int(run_no),
                    message_refs=list(message_refs))
                if existing.get("payload_sha256") == expected:
                    return {"ok": True, "applied": False, "duplicate": True,
                            "receipt": existing,
                            "readback": {"taskId": task_id, "attempt": no,
                                         "claimReceiptId": claim_receipt_id,
                                         "receiptId": existing["receipt_id"],
                                         "state": existing["state"],
                                         "workspace": binding.get("workspace", "")}}
            raise DomainError("claim_closed", "任务处于取消流程，拒绝 MCP 交回",
                              exit_code=EXIT_BLOCKED)
        if no <= 0:
            raise DomainError("not_claimed", "任务尚未被领取", exit_code=EXIT_BLOCKED)
        if attempt is None or attempt["state"] not in ("claimed", "delivered", "handed_back"):
            raise DomainError("submit_state_invalid",
                              "任务当前状态不允许交回", exit_code=EXIT_BLOCKED)
        if not self._plan_confirmed(task_id):
            raise DomainError("plan_unconfirmed", "任务计划尚未确认（或范围已变更待重审），禁止交回",
                              exit_code=EXIT_BLOCKED)
        worktree = json.loads(attempt["worktree_json"]) if attempt.get("worktree_json") else None
        work_root = attempt["target_workspace"] if worktree else str(binding.get("workspace") or endpoint.get("workspace") or "")
        self._check_exclusive_paths(
            task_id,
            branch["role"],
            artifacts,
            work_root,
            protected_exact_paths=self._protected_headless_artifact_paths(attempt, work_root),
        )
        result = self.handback(
            task_id=task_id, role=branch["role"], attempt_no=no, handback_state="final",
            summary=summary, assertions=list(assertions), evidence=list(evidence),
            artifacts=list(artifacts), run_no=run_no, message_refs=list(message_refs),
            actor=branch["role"], authorized_roots=[work_root] if worktree else endpoint.get("roots") or [],
            expected_binding_generation=expected_binding_generation or str(binding.get("generation") or "0"))
        receipt = result["receipt"]
        readback = {"taskId": task_id, "attempt": no,
                    "claimReceiptId": claim_receipt_id,
                    "receiptId": receipt["receipt_id"], "state": receipt["state"],
                    "workspace": work_root}
        return {"ok": receipt["state"] == "accepted", "applied": result.get("applied", False),
                "duplicate": bool(result.get("duplicate", False)),
                "receipt": receipt, "readback": readback}

    # ---- 任务 ----
    def _zcode_registered(self) -> bool:
        from .headless_coordinator import zcode_registered

        return zcode_registered(self)

    @staticmethod
    def _require_six_host_plan(
        entries: list[dict[str, Any]],
        *,
        allow_subset: bool = False,
        allow_codex_solo: bool = False,
        allow_pool_solo: bool = False,
        allow_zcode: bool = False,
        lead_role: str = "codex",
    ) -> None:
        from .shared_task_start import ROLES

        expected = {"codex", *ROLES}
        if allow_subset and allow_zcode:
            expected.add("zcode")
        participants = {row.get("participant") for row in entries}
        allow_solo = allow_subset and (allow_pool_solo or allow_codex_solo and lead_role == "codex")
        min_len = 1 if allow_solo else 2
        if (lead_role not in Service.ALLOWED_CONTROLLERS or lead_role not in participants
                or len(entries) != len(participants) or len(participants) < min_len
                or not participants <= expected or (not allow_subset and participants != expected)
                or any(row.get("participant") != row.get("harness")
                       or row.get("participant") != row.get("session") for row in entries)):
            raise DomainError("bad_plan", "同账本计划须使用精确对应的角色、Harness 和会话", exit_code=EXIT_BLOCKED)

    # ---- MCP 消息/收件箱（发送身份由 endpoint 绑定推导） ----
    def _message_scope(self, task_id: str, branch: dict[str, Any]) -> dict[str, Any] | None:
        role = str(branch["role"])
        session_key = str(branch.get("session_key") or role)
        binding = self.binding(session_key) or {}
        no = int(branch.get("current_attempt") or 0)
        if not binding or str(binding.get("revoked_at") or "").strip():
            return None
        if no == 0 and self._is_controller(role) and binding.get("transport") == "self":
            return {"role": role, "attempt": no, "endpointId": "",
                    "host": binding.get("host"), "sessionId": binding.get("session_id"),
                    "workspace": binding.get("workspace"), "account": binding.get("account"),
                    "generation": binding.get("generation") or "0"}
        if no == 0:
            return None
        attempt = self.attempt(task_id, role, no)
        if not self._same_attempt_target(attempt, binding):
            return None
        if (self._shared_ledger_test and self._manual_runtime_for(binding.get("harness")) is not None
                and json.loads(attempt.get("worktree_json") or "{}").get("dispatch_mode") == "manual_wake"
                and attempt.get("state") not in ("claimed", "handed_back")):
            return None
        endpoint = ""
        claim = self.store.row("receipts", receipt_id=str(attempt.get("delivery_id") or ""))
        if self._native_mcp_dispatch(attempt, binding) or (
                self._shared_ledger_test and self._manual_runtime_for(binding.get("harness")) is not None
                and json.loads(attempt.get("worktree_json") or "{}").get("dispatch_mode") == "manual_wake"):
            claim = self._attempt_receipt(task_id, role, no, "claim", "accepted")
        if claim and claim.get("kind") == "claim" and claim.get("state") == "accepted":
            frozen = json.loads(claim.get("refs") or "{}")
            checks = {"taskId": task_id, "attempt": no, "sessionKey": session_key,
                      "host": binding.get("host"), "targetHost": binding.get("host"),
                      "targetSession": binding.get("session_id"),
                      "workspace": binding.get("workspace")}
            if (any(str(frozen.get(key)) != str(value) for key, value in checks.items())
                    or str(frozen.get("bindingGeneration") or "0") != str(binding.get("generation") or "0")):
                return None
            endpoint = str(frozen.get("endpointId") or "")
        if binding.get("transport") == "mcp-claim" and not endpoint:
            return None
        return {"role": role, "attempt": no, "endpointId": endpoint,
                "host": binding.get("host"), "sessionId": binding.get("session_id"),
                "workspace": binding.get("workspace"), "account": binding.get("account"),
                    "generation": binding.get("generation") or "0"}

    @staticmethod
    def _visible_mcp_message(message: dict[str, Any] | None) -> dict[str, Any] | None:
        if not message:
            return None
        return {key: value for key, value in message.items()
                if key not in ("from_scope", "to_scope", "target_host", "target_session_id")}

    @_state_locked
    def send_mcp_message(self, *, endpoint: dict[str, Any], task_id: str, to_role: str,
                         kind: str, body: str, reply_to: str = "",
                         refs: Iterable[str] = (),
                         expected_binding_generation: str = "", _verified_call_id: str = "") -> dict[str, Any]:
        binding = self._mcp_binding(endpoint)
        skey = str(endpoint["sessionKey"])
        exp_gen = expected_binding_generation or str(binding.get("generation") or "0")
        if expected_binding_generation and str(binding.get("generation") or "0") != str(expected_binding_generation):
            raise DomainError("mcp_binding_stale",
                              f"绑定代次已变更（请求 {expected_binding_generation}，当前 {binding.get('generation')}）",
                              exit_code=EXIT_BLOCKED)
        task = self.task(task_id)
        if self._cancel_locked(task) or task["status"] in TERMINAL_TASK_STATES:
            raise DomainError("task_closed", "任务已关闭或正取消，消息不再投递",
                              exit_code=EXIT_BLOCKED)
        branch = self._mcp_branch(task_id, endpoint)
        target = self.branch(task_id, to_role)
        sender = self._message_scope(task_id, branch)
        recipient = self._message_scope(task_id, target)
        if (not sender or sender["endpointId"] != endpoint.get("endpointId") or not recipient
                or branch.get("pause_state") == "pending" or target.get("pause_state") == "pending"):
            raise DomainError("message_scope_denied", "消息双方需持有当前冻结尝试",
                              exit_code=EXIT_BLOCKED)
        if bool(reply_to) != (kind == "answer"):
            raise DomainError("answer_binding_required", "答复须绑定一条原消息",
                              exit_code=EXIT_USAGE)
        scopes = (canonical(sender), canonical(recipient))
        from_role = str(branch["role"])
        if _verified_call_id and not re.fullmatch(r"[0-9a-f]{64}", _verified_call_id):
            raise DomainError("message_call_invalid", "消息调用身份无效", exit_code=EXIT_BLOCKED)
        message_id = ("M-" + digest({"endpoint": endpoint["endpointId"], "task": task_id,
                                     "attempt": sender["attempt"], "generation": exp_gen,
                                     "call": _verified_call_id})[:32]) if _verified_call_id else ""
        target_binding = self.binding(str(target.get("session_key") or to_role)) or {}
        sender_guard = self._delivery_destination_guard(
            task_id, from_role, sender["attempt"], binding, sender["host"], sender["sessionId"],
            frozen_scope=scopes[0],
        )
        recipient_guard = self._delivery_destination_guard(
            task_id, to_role, recipient["attempt"], target_binding,
            recipient["host"], recipient["sessionId"], frozen_scope=scopes[1], allow_controller=True,
        )

        def tx_guard(conn: sqlite3.Connection) -> None:
            self._assert_binding_active_in_tx(conn, skey, exp_gen)
            for check in (sender_guard, recipient_guard):
                if check is not None:
                    check(conn)

        self._check_delivery_destination_now(tx_guard)
        if reply_to:
            result = self.answer_message(task_id=task_id, msg_id=reply_to, from_role=from_role,
                                         body=body, refs=refs, pull_scopes=scopes,
                                         msg_id_new=message_id, extra_tx=tx_guard)
            message = result.get("reply")
        else:
            result = self.send_message(task_id=task_id, from_role=from_role,
                                       to_role=to_role, kind=kind, body=body, refs=refs,
                                       msg_id=message_id, pull_scopes=scopes, extra_tx=tx_guard)
            message = result.get("message")
        if result.get("duplicate") and _verified_call_id and self._pending_proof_consumer is not None:
            # A replay cannot return an old receipt after either participant is rebound.
            # Consume its proof only in the transaction that rechecks both scopes.
            with self.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    tx_guard(conn)
                    current = conn.execute(
                        "SELECT state,from_scope,to_scope FROM messages WHERE msg_id=? AND task_id=?",
                        (message_id, task_id),
                    ).fetchone()
                    if not current or tuple(current) != ("delivered", *scopes):
                        raise DomainError("message_scope_denied", "旧消息的接收范围已变化", exit_code=EXIT_BLOCKED)
                    self._pending_proof_consumer(conn)
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        return {"ok": result.get("ok", False), "fromRole": from_role, "toRole": to_role,
                "duplicate": bool(result.get("duplicate")), "code": result.get("code"),
                "message": self._visible_mcp_message(message)}

    @_state_locked
    def read_mcp_inbox(self, *, endpoint: dict[str, Any], task_id: str | None = None,
                       include_archived: bool = False) -> list[dict[str, Any]]:
        self._mcp_binding(endpoint)
        allowed: dict[str, tuple[dict[str, Any], str]] = {}
        for task in ([self.task(task_id)] if task_id is not None else self.store.rows("tasks")):
            try:
                branch = self._mcp_branch(task["task_id"], endpoint)
            except DomainError:
                if task_id is not None:
                    raise
                continue
            scope = self._message_scope(task["task_id"], branch)
            if scope and scope["endpointId"] == endpoint.get("endpointId"):
                allowed[task["task_id"]] = branch, canonical(scope)
        if task_id is not None and task_id not in allowed:
            raise DomainError("message_scope_denied", "收件箱限当前冻结端点和尝试",
                              exit_code=EXIT_BLOCKED)
        rows = []
        for message in self.store.rows("messages"):
            if message["task_id"] not in allowed:
                continue
            branch, scope = allowed[message["task_id"]]
            if message["to_role"] != branch["role"] or message.get("to_scope") != scope:
                continue
            sender = self.branch(message["task_id"], message["from_role"])
            sender_scope = self._message_scope(message["task_id"], sender)
            if not sender_scope or message.get("from_scope") != canonical(sender_scope):
                continue
            if message["state"] != "delivered" and not (
                    include_archived and message["state"] == "archived"):
                continue
            rows.append({
                "msgId": message["msg_id"], "taskId": message["task_id"],
                "fromRole": message["from_role"], "toRole": message["to_role"],
                "kind": message["kind"], "body": message["body"],
                "refs": json.loads(message.get("refs") or "[]"),
                "state": message["state"], "attempt": int(message.get("attempt_no") or 0),
                "createdAt": message.get("created_at") or "",
            })
        return rows

    @_state_locked
    @_serialized
    def create_task(self, *, title: str, scope: str = "", candidate: dict[str, Any] | None = None,
                    plan: Iterable[Any] | None = None,
                    actor: str | None = None, allow_multiple: bool = False,
                    require_plan_confirm: bool = False, _dispatch_pool: bool = False,
                    _shared_start_commit: Any = None) -> dict[str, Any]:
        actor = self._resolve_controller_actor(actor, "新增任务")
        if not title.strip():
            raise DomainError("bad_task", "任务标题必填", exit_code=EXIT_USAGE)
        protected_start = self.source == "real" and self._production_mode and self._shared_setup_active
        if _shared_start_commit is not None and not protected_start:
            raise DomainError("task_start_scope_denied", "任务起跑只能使用受保护的审批入口", exit_code=EXIT_BLOCKED)
        concurrent_start = bool(protected_start and allow_multiple and _shared_start_commit)
        tasks = self.store.rows("tasks") if protected_start or not allow_multiple else []
        closed = {task["task_id"] for task in tasks if task["status"] in TERMINAL_TASK_STATES} if protected_start else set()
        if any(branch["task_id"] not in closed and self.branch_pause_reason(branch)
               for branch in self.store.rows("branches")):
            raise DomainError("task_paused", "已有任务暂停待核对，禁止新建任务", exit_code=EXIT_BLOCKED)
        if not allow_multiple:
            active = [t for t in tasks if t["status"] not in TERMINAL_TASK_STATES]
            if active:
                raise DomainError("active_task_exists",
                                  f"首版只支持一条主任务，当前活动任务：{active[0]['task_id']}")
        plan_entries = self.normalize_plan(plan)
        if self._shared_ledger_test:
            self._require_six_host_plan(
                plan_entries, lead_role=actor if protected_start else "codex",
                allow_pool_solo=protected_start and _dispatch_pool,
                allow_subset=self._production_mode,
                allow_codex_solo='codex' in getattr(self, '_headless_runner_roles', ()),
                allow_zcode=self._zcode_registered(),
            )
            if require_plan_confirm is not True:
                raise DomainError("plan_confirmation_required", "共享试点必须显式要求确认计划", exit_code=EXIT_BLOCKED)
        plan_workspaces: list[str] = []
        for entry in plan_entries:
            b_ws = str((self.binding(entry["session"]) or {}).get("workspace") or "").strip()
            if b_ws and b_ws not in plan_workspaces:
                plan_workspaces.append(b_ws)
        unconfirmed_locks = self._unconfirmed_write_locks(
            workspaces=plan_workspaces or None, ignore_healthy_active_worktrees=concurrent_start,
        )
        if unconfirmed_locks:
            raise DomainError("unconfirmed_write_lock",
                              f"存在未确认停写的写锁（{', '.join(unconfirmed_locks[:3])}），禁止新建任务",
                              exit_code=EXIT_BLOCKED)
        task_id = f"T-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        now = utcnow()
        candidate = dict(candidate or {})
        if candidate:
            validate_candidate(candidate)
        task_row = {
            "task_id": task_id, "title": title.strip(), "created_at": now, "status": "open",
            "scope": scope.strip(), "candidate_json": canonical(candidate) if candidate else "",
            "acceptance_state": "pending", "accepted_at": "", "blocker": "",
            "source": self.source, "cancel_state": "none", "cancel_reason": "", "updated_at": now,
        }
        sessions = [entry["session"] for entry in plan_entries]
        if len(sessions) != len(set(sessions)):
            raise DomainError("bad_plan", "同一派工单不能有两条分支引用同一会话",
                              exit_code=EXIT_USAGE)
        identities: list[tuple[str, str]] = []
        for entry in plan_entries:
            binding_row = self.binding(entry["session"]) or {}
            if binding_row.get("host") and binding_row.get("session_id"):
                identities.append(canonical_identity(binding_row["host"],
                                                     binding_row["session_id"]))
        if len(identities) != len(set(identities)):
            raise DomainError("bad_plan", "同一派工单不能有两条分支指向同一宿主/会话身份",
                              exit_code=EXIT_USAGE)
        for entry in plan_entries:
            binding_row = self.binding(entry["session"]) or {}
            bound_harness = str(binding_row.get("harness") or "")
            if bound_harness and bound_harness != entry["harness"]:
                raise DomainError(
                    "bad_plan",
                    f"{entry['participant']} 的 Harness {entry['harness']} 与会话绑定 "
                    f"{entry['session']} 的 Harness {bound_harness} 不一致",
                    exit_code=EXIT_USAGE)
        task_row["plan_json"] = canonical(plan_entries)
        self._validate_physical_exclusive_overlaps(plan_entries)
        plan_digest = self._task_plan_digest(task_row)
        branch_rows = {}
        for entry in plan_entries:
            binding = self.binding(entry["session"]) or {}
            branch_rows[entry["participant"]] = {
                "task_id": task_id, "role": entry["participant"],
                "branch_id": f"{task_id}/{entry['participant']}",
                "title": binding.get("title") or ROLE_TITLES.get(entry["participant"],
                                                                 entry["participant"]),
                "status": "pending", "handback_state": "", "review_state": "pending",
                "current_attempt": "0",
                "blocker": "" if binding else f"未绑定会话：{entry['session']}",
                "harness": entry["harness"], "session_key": entry["session"],
                "task_role": entry["task_role"], "write_scope": entry["write_scope"],
                "wake_state": "not_required" if self._is_controller(entry["participant"]) else "blocked",
                "wake_detail": "" if self._is_controller(entry["participant"]) else "宿主唤醒入口未获授权/未验证",
                "wake_attempts": "0",
                "updated_at": now,
            }
        rows: dict[str, Any] = {"tasks": task_row, "branches": list(branch_rows.values())}

        def _seed_plan_confirm(conn: sqlite3.Connection) -> None:
            locks_tx = self._unconfirmed_write_locks(
                workspaces=plan_workspaces or None, conn_override=conn,
                ignore_healthy_active_worktrees=concurrent_start,
            )
            if locks_tx:
                raise DomainError("unconfirmed_write_lock",
                                  f"事务提交前检测到未确认停写写锁（{', '.join(locks_tx[:3])}），禁止新建任务",
                                  exit_code=EXIT_BLOCKED)
            self._validate_physical_exclusive_overlaps(plan_entries, conn=conn)
            if require_plan_confirm:
                self._ensure_control_tables(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO plan_confirmations "
                    "(task_id, confirmed, confirmed_by, confirmed_at, plan_version, plan_digest) "
                    "VALUES (?, 0, '', '', 1, ?)",
                    (task_id, plan_digest),
                )

        def record_creation():
            self._record("task.created", rows=rows, task_id=task_id, actor=actor or self.control_role,
                         check_controller=True, extra_tx=_seed_plan_confirm)

        if _shared_start_commit is not None:
            with self._with_proof_consumer(lambda conn: _shared_start_commit(conn, task_id)):
                record_creation()
        else:
            record_creation()
        return {"ok": True, "task": task_row, "branches": list(branch_rows.values()),
                "require_plan_confirm": bool(require_plan_confirm),
                "plan_version": 1, "plan_digest": plan_digest}

    def _invalidate_acceptance(self, task_id: str, reason: str, actor: str) -> None:
        """范围或工件变更后，旧评审/验收结论一律失效，需重新核对。"""
        task = self.task(task_id)
        changes: dict[str, Any] = {"acceptance_state": "pending", "accepted_at": ""}
        if task["status"] in ("accepted", "collecting"):
            changes["status"] = "collecting"
        task_row = self._task_put(task_id, **changes)
        branch_rows = []
        for branch in self.store.rows("branches", task_id=task_id):
            if branch["review_state"] in ("accepted", "rejected") or branch["status"] in ("reviewed", "handed_back"):
                branch_rows.append(self._branch_put(task_id, branch["role"], status="rework",
                                                    review_state="pending",
                                                    blocker=f"范围/工件变更需重新核对：{reason}"))
        rows: dict[str, Any] = {"tasks": task_row}
        if branch_rows:
            rows["branches"] = branch_rows
        self._record("acceptance.invalidated", rows=rows, task_id=task_id, actor=actor or self.control_role,
                     check_controller=True)

    def _reset_plan_confirm_in_tx(self, conn: sqlite3.Connection, task_id: str,
                                  new_task_row: dict[str, Any]) -> None:
        self._ensure_control_tables(conn)
        got = conn.execute("SELECT plan_version FROM plan_confirmations WHERE task_id = ?", (task_id,)).fetchone()
        if got is not None:
            next_ver = int(got[0] or 1) + 1
            new_digest = self._task_plan_digest(new_task_row)
            conn.execute(
                "UPDATE plan_confirmations SET confirmed=0, confirmed_by='', confirmed_at=?, "
                "plan_version=?, plan_digest=? WHERE task_id=?",
                ("", next_ver, new_digest, task_id),
            )

    @_state_locked
    @_serialized
    def update_scope(self, *, task_id: str, scope: str, actor: str | None = None) -> dict[str, Any]:
        actor = self._resolve_controller_actor(actor, "调整范围", task_id=task_id)
        row = self._task_put(task_id, scope=scope.strip())
        self._record("task.scope_updated", rows={"tasks": row}, task_id=task_id, actor=actor or self.control_role,
                     check_controller=True, extra_tx=lambda conn: self._reset_plan_confirm_in_tx(conn, task_id, row))
        self._invalidate_acceptance(task_id, "范围变更", actor)
        return {"ok": True, "task": self.task(task_id)}

    @_state_locked
    @_serialized
    def update_candidate(self, *, task_id: str, candidate: dict[str, Any],
                         observed: dict[str, str] | None = None,
                         actor: str | None = None) -> dict[str, Any]:
        """冻结候选更新：先核对实际工件哈希，再替换并失效旧审批。"""
        actor = self._resolve_controller_actor(actor, "调整候选", task_id=task_id)
        candidate = dict(candidate or {})
        validate_candidate(candidate)
        mismatches = candidate_mismatches(candidate, observed or {})
        if mismatches:
            raise DomainError("candidate_mismatch", "候选核对失败", exit_code=EXIT_BLOCKED,
                              gaps=mismatches or ["缺少实际工件核对证据"])
        row = self._task_put(task_id, candidate_json=canonical(candidate))
        self._record("task.candidate_updated", rows={"tasks": row}, task_id=task_id, actor=actor or self.control_role,
                     check_controller=True, extra_tx=lambda conn: self._reset_plan_confirm_in_tx(conn, task_id, row))
        self._invalidate_acceptance(task_id, "工件变更", actor)
        return {"ok": True, "task": self.task(task_id)}

    def _pause_for_stop(self, task_id: str, role: str, no: int, reason: str,
                        actor: str | None = None) -> dict[str, Any]:
        """缺原生停写证据时持久化暂停：保留尝试、绑定和写锁，停止后续派工。"""
        task = self.task(task_id)
        if task.get("status") in TERMINAL_TASK_STATES:
            return task
        attempt = dict(self.attempt(task_id, role, no))
        branch = self.branch(task_id, role)
        if branch.get("pause_state") == "pending" and str(branch.get("pause_attempt")) == str(no):
            paused_at = branch.get("pause_at") or utcnow()
        elif attempt["state"] == "timed_out":
            paused_at = attempt["updated_at"]
        else:
            paused_at = utcnow()
        attempt.update(
            state=("timed_out" if attempt.get("state") not in ("stopped",) else "stopped"),
            stop_state="unconfirmed",
            detail=f"已暂停派工，等待核对：{reason}",
            updated_at=utcnow(),
        )
        # 写入状态必须显式保留（尤其 writing），不得因暂停释放旧轮写锁。
        branch_row = self._branch_put(task_id, role, status="blocked",
                                      blocker=f"已暂停派工：{reason}",
                                      pause_state="pending", pause_reason=reason,
                                      pause_attempt=str(no), pause_at=paused_at)
        task_row = self._task_put(task_id, blocker=f"已暂停派工：{reason}")
        rows = {"attempts": attempt, "branches": branch_row, "tasks": task_row}
        self._record("attempt.paused", rows=rows, task_id=task_id, role=role, actor=actor or self.control_role)
        return {"ok": False, "paused": True, "attempt": attempt, "task": task_row,
                "reason": reason}

    @_state_locked
    @_serialized
    def cancel_request(self, *, task_id: str, reason: str = "", actor: str | None = None) -> dict[str, Any]:
        """取消第一步：只登记请求；不释放单主任务名额。"""
        actor = self._resolve_controller_actor(actor, "取消任务", task_id=task_id)
        task = self.task(task_id)
        if task["acceptance_state"] == "accepted":
            raise DomainError("task_closed", "已验收的任务不能取消")
        if task["status"] == "cancelled":
            return {"ok": True, "applied": False, "duplicate": True, "task": task}
        if task["status"] in TERMINAL_TASK_STATES:
            raise DomainError("task_closed", "任务已结束，不能取消", exit_code=EXIT_BLOCKED)
        pending: list[dict[str, Any]] = []
        for branch in self.store.rows("branches", task_id=task_id):
            if int(branch["current_attempt"] or 0) <= 0:
                continue
            attempt = self.attempt(task_id, branch["role"], int(branch["current_attempt"]))
            stopped = (attempt["state"] == "stopped"
                       and attempt["stop_state"] == "confirmed"
                       and attempt["children_stop_state"] == "confirmed"
                       and bool(attempt.get("host_stop_evidence"))
                       and bool(attempt.get("children_evidence")))
            not_delivered = (attempt["state"] == "failed"
                             and attempt["write_state"] == "not_delivered")
            if not stopped and not not_delivered:
                pending.append({"role": branch["role"], "attempt": int(attempt["attempt_no"]),
                                "state": attempt["state"]})
        row = self._task_put(task_id, status="cancel_requested", cancel_state="requested",
                             cancel_reason=reason.strip() or "人工取消")
        self._record("task.cancel_requested", rows={"tasks": row}, task_id=task_id, actor=actor or self.control_role,
                     check_controller=True)
        return {"ok": True, "applied": True, "task": row, "needs_stop": pending}

    @_state_locked
    @_serialized
    def cancel_stop(self, *, task_id: str, role: str, attempt_no: int | None = None,
                    evidence: str = "", children_stopped: bool = False,
                    children_evidence: str = "", actor: str | None = None) -> dict[str, Any]:
        """取消第二步：与超时停写共用同一完整证据判定（保持 cancel_stop 独立授权隔离，不触发 stop_confirm 二次鉴权）；失败即暂停保锁。"""
        actor = self._resolve_controller_actor(actor, "确认取消停写", task_id=task_id)
        task = self.task(task_id)
        if task["status"] in TERMINAL_TASK_STATES:
            raise DomainError("task_closed", "任务已终态，迟到的停止回调不能改写",
                              exit_code=EXIT_BLOCKED)
        if task["status"] != "cancel_requested" and not self._cancel_locked(task):
            raise DomainError("cancel_not_requested", "任务未处于取消请求状态")
        branch = self.branch(task_id, role)
        no = int(attempt_no or branch["current_attempt"])
        if no != int(branch["current_attempt"] or 0):
            raise DomainError("stale_attempt", f"a{no} 不是当前轮次")
        attempt = self.attempt(task_id, role, no)
        if (attempt["state"] == "stopped" and attempt["stop_state"] == "confirmed"
                and attempt["children_stop_state"] == "confirmed"
                and branch.get("blocker") == "取消待收尾"):
            return {"ok": True, "attempt": attempt, "applied": False, "duplicate": True}
        never_delivered = (attempt["state"] == "failed"
                           and attempt["write_state"] == "not_delivered")
        if never_delivered:
            updated = dict(attempt)
            updated.update(state="stopped", write_state="stopped", stop_state="confirmed",
                           children_stop_state="confirmed",
                           host_stop_evidence="not-applicable: 未送达",
                           children_evidence="not-applicable: 未送达",
                           detail="取消：适配器已确证未送达，无需停写",
                           updated_at=utcnow())
            row = self._branch_put(task_id, role, blocker="取消待收尾")
            self._record("cancel.stopped", rows={"attempts": updated, "branches": row},
                         task_id=task_id, role=role, actor=actor or self.control_role, check_controller=True)
            return {"ok": True, "attempt": updated}
        if attempt["state"] in ("unknown", "delivering"):
            raise DomainError("verify_first", "投递结果未知：先 verify-delivery 读回，再确认取消停写",
                              exit_code=EXIT_BLOCKED)
        # 在已通过 cancel_stop 授权的上下文内直接复用私有停写证据判定与暂停保锁逻辑，不二次校验 stop_confirm 动作
        result = self._stop_confirm_with_pause(
            task_id=task_id, role=role, attempt_no=no, evidence=evidence,
            children_stopped=children_stopped, children_evidence=children_evidence,
            actor=actor, verified_actor=actor,
            allow_states=("queued", "delivered", "timed_out", "failed", "stopped",
                          "handed_back", "claimed"))
        updated = result["attempt"]
        row = self._branch_put(task_id, role, status="blocked", blocker="取消待收尾")
        self._record("cancel.stopped", rows={"attempts": updated, "branches": row},
                     task_id=task_id, role=role, actor=actor or self.control_role, check_controller=True)
        return {"ok": True, "attempt": updated}

    @_state_locked
    @_serialized
    def cancel_confirm(self, *, task_id: str, reason: str = "", actor: str | None = None) -> dict[str, Any]:
        """取消第三步：核对所有尝试已停止后才释放名额并归档消息。"""
        actor = self._resolve_controller_actor(actor, "确认取消", task_id=task_id)
        task = self.task(task_id)
        if task["status"] == "cancelled":
            return {"ok": True, "applied": False, "duplicate": True, "task": task}
        if task["status"] != "cancel_requested":
            raise DomainError("cancel_not_requested", "任务未处于取消请求状态")
        gaps: list[str] = []
        for branch in self.store.rows("branches", task_id=task_id):
            no = int(branch["current_attempt"] or 0)
            if no <= 0:
                continue
            attempt = self.attempt(task_id, branch["role"], no)
            never_delivered = (attempt["state"] == "failed"
                               and attempt["write_state"] == "not_delivered")
            if never_delivered:
                continue
            confirmed = (attempt["state"] in ("stopped", "handed_back")
                         and attempt["stop_state"] == "confirmed"
                         and attempt["children_stop_state"] == "confirmed"
                         and attempt["write_state"] == "stopped"
                         and bool(attempt.get("host_stop_evidence"))
                         and bool(attempt.get("children_evidence")))
            if not confirmed:
                gaps.append(f"{branch['role']} a{no} 状态 {attempt['state']}，停写/子任务证据未确认")
        if gaps:
            raise DomainError("cancel_stop_unconfirmed", "仍有尝试未确认停止", gaps=gaps,
                              exit_code=EXIT_BLOCKED)
        rows: dict[str, Any] = {}
        task_row = self._task_put(task_id, status="cancelled", cancel_state="confirmed",
                                  blocker=reason.strip() or task["cancel_reason"] or "人工取消")
        rows["tasks"] = task_row
        rows["branches"] = [self._branch_put(task_id, branch["role"], status="cancelled",
                                             blocker="已取消")
                            for branch in self.store.rows("branches", task_id=task_id)]
        archived = []
        for message in self.store.rows("messages", task_id=task_id):
            if message["state"] in ("queued", "delivering", "unknown"):
                updated = dict(message)
                updated.update(state="archived", detail="任务取消归档", updated_at=utcnow())
                archived.append(updated)
        if archived:
            rows["messages"] = archived
        self._record("task.cancelled", rows=rows, task_id=task_id, actor=actor or self.control_role,
                     check_controller=True)
        return {"ok": True, "applied": True, "task": task_row,
                "archived_messages": len(archived)}

    # ---- 派发 ----
    def plan(self, task_id: str) -> list[dict[str, str]]:
        task = self.task(task_id)
        return self.normalize_plan(json.loads(task["plan_json"]) if task.get("plan_json") else None)

    def participants(self, task_id: str) -> list[str]:
        return [entry["participant"] for entry in self.plan(task_id)]

    def _binding_problem(self, task_id: str, participant: str) -> tuple[dict[str, Any] | None,
                                                                        list[str], str, str]:
        branch = self.branch(task_id, participant)
        session_key = branch.get("session_key") or participant
        harness = branch.get("harness") or participant
        binding = self.binding(session_key)
        if not binding:
            return None, [f"{participant} 未绑定会话：{session_key}"], session_key, harness
        if self.source == "real" and "opencode" in (harness, binding.get("harness")):
            return binding, ["OpenCode native dispatch and readback are not connected"], session_key, harness
        if binding.get("transport") == "self":
            return binding, [], session_key, harness
        if self.source == "real" and self.adapters.transport(harness) not in ("bridge", "antigravity-wake"):
            return binding, [f"{harness} 在真实来源下必须使用 bridge 或 antigravity-wake 适配器"], session_key, harness
        if binding["verified"] != "1":
            return binding, [f"{session_key} 宿主证据未核验"], session_key, harness
        checked = parse_time(str(binding.get("verified_at") or ""))
        if not checked or (datetime.now(timezone.utc) - checked).total_seconds() > 86400:
            return binding, [f"{session_key} 宿主证据已过期（>24h），需重新核验"], session_key, harness
        gaps = self.adapters.probe(harness, session_key, binding)
        return binding, gaps, session_key, harness

    def _worktree_policy(self, spec: dict[str, Any], *, saved: bool = False,
                         approved: dict | None = None, import_approved: bool = False) -> tuple[dict[str, Any], Any]:
        from .admin_auth import directory_physical_identity, verify_protected_path
        from .worktree_acl import WindowsWorktreeAcl

        names = ("staging_repo", "worktree_parent", "main_repo")
        acl = None
        project_id = None
        if self.source == "real":
            deployment, _ = self._load_deployment()
            if (not deployment or not deployment.get("dsh_medium_client_sid")
                    or not verify_protected_path(Path(deployment["config_path"]),
                                                 service_sid=deployment["service_sid"], private=True)):
                raise DomainError("worktree_deployment_unverified", "缺少受保护的工作树部署配置",
                                  exit_code=EXIT_BLOCKED)
            policy = deployment.get("attempt_worktree")
            if not isinstance(policy, dict):
                raise DomainError("worktree_deployment_unverified", "工作树路径未登记或已变化", exit_code=EXIT_BLOCKED)
            acl = WindowsWorktreeAcl(deployment["service_sid"], deployment["dsh_medium_client_sid"])
            if approved:
                project_id = approved["draft"]["projectId"]
            elif saved:
                project_id = spec.get("project_id")
            if project_id is not None:
                repo = project_staging_path(deployment, project_id)
                try:
                    acl.require_protected(repo.parent.parent)
                    if approved:
                        self._prepare_project_staging(acl, repo, approved, spec["base"], import_approved=import_approved)
                    else:
                        acl.require_protected(repo, tree=True)
                except PermissionError as exc:
                    raise DomainError("project_staging_acl_unverified", "受保护的项目暂存目录权限未通过校验") from exc
                except OSError as exc:
                    raise DomainError("project_staging_unavailable", "受保护的项目暂存目录不可用") from exc
                policy = {**policy, "staging_repo": str(repo)}
        else:
            policy = spec
        result = {}
        for key in names:
            value = policy.get(key)
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise DomainError("worktree_path_invalid", f"{key} 须为已存在的绝对目录", exit_code=EXIT_BLOCKED)
            identity = directory_physical_identity(value)
            if not identity.get("ok") or identity.get("hasReparseAncestor") or ".." in Path(value).parts:
                raise DomainError("worktree_path_invalid", f"{key} 物理身份或祖先不合法", exit_code=EXIT_BLOCKED)
            result[key] = str(identity["realPath"])
        if self.source == "real" and saved and any(spec.get(key) != result[key] for key in names):
            raise DomainError("worktree_deployment_unverified", "工作树登记的物理路径已变化", exit_code=EXIT_BLOCKED)
        for index, name in enumerate(names):
            for other in names[index + 1:]:
                if self._workspaces_overlap(result[name], result[other]):
                    raise DomainError("worktree_path_overlap", f"{name} 与 {other} 重叠", exit_code=EXIT_BLOCKED)
        if acl:
            acl.require_protected(Path(result["main_repo"]), tree=True)
            if project_id is None:
                acl.require_protected(Path(result["staging_repo"]), tree=True)
            acl.require_protected(Path(result["worktree_parent"]))
        if project_id is not None:
            result["project_id"] = project_id
        if acl and (approved or saved):
            from .readonly_mounts import mirror_paths

            draft = approved["draft"] if approved else {}
            frozen_mounts = draft.get("readonlyMounts") if approved else spec.get("readonly_mounts")
            if frozen_mounts:
                if not project_id or not self._production_mode:
                    raise DomainError("readonly_mount_source_unverified", "只读挂载需要独立生产项目", exit_code=EXIT_BLOCKED)
                pool = Path(deployment["attempt_worktree"]["staging_repo"]).parent / "readonly_mounts"
                result["readonly_mounts"] = frozen_mounts
                acl.readonly_mounts = mirror_paths(pool, project_id, frozen_mounts)
                if saved:
                    pins = spec.get("readonly_mount_pins")
                    if (not isinstance(pins, dict) or set(pins) != set(acl.readonly_mounts)
                            or any(not isinstance(pair, list) or len(pair) != 2
                                   or not all(type(value) is int and value > 0 for value in pair)
                                   for pair in pins.values())):
                        raise DomainError("readonly_mount_mirror_changed", "只读镜像身份记录无效", exit_code=EXIT_BLOCKED)
                else:
                    pins = {}
                    for target, mirror in acl.readonly_mounts.items():
                        mirror_path = Path(mirror)
                        acl.require_protected(mirror_path)
                        info = mirror_path.lstat()
                        pins[target] = [info.st_dev, info.st_ino]
                result["readonly_mount_pins"] = pins
                acl.mirror_pins = pins
        return result, acl

    def _staging_worktrees_sealed(self, repo: Path) -> bool:
        """Verify that every linked Git directory belongs to a stopped historical attempt."""
        worktrees = repo / "worktrees"
        pointers = {
            Path((item / "gitdir").read_text(encoding="utf-8").strip())
            for item in worktrees.iterdir()
        } if worktrees.exists() else set()
        sealed = set()
        for attempt in self.store.rows("attempts"):
            meta = json.loads(attempt.get("worktree_json") or "{}")
            if not meta.get("staging_repo") or Path(meta["staging_repo"]) != repo:
                continue
            if (attempt["state"] not in {"stopped", "handed_back", "cancelled"}
                    or attempt["write_state"] not in {"stopped", "closed"}):
                return False
            workspace = Path(attempt["target_workspace"])
            self._assert_frozen_workspace_identity(attempt, str(workspace))
            sealed.add(workspace / ".git")
        return pointers <= sealed

    def _prepare_project_staging(self, acl, repo: Path, card: dict, expected_base: str, *, import_approved: bool) -> None:
        from .attempt_worktree import _git, enable_worktree_config, worktree_config_enabled
        from .project_repository import ProjectRepositoryError, import_project_repository

        workspace = card["projectWorkspace"]
        if (card["baseCommit"] != expected_base or card["draft"].get("baseCommit") != expected_base
                or card["draft"].get("projectWorkspace") != workspace):
            raise DomainError("worktree_base_mismatch", "工作树与批准的项目基线不一致")
        if import_approved:
            repo.parent.mkdir(exist_ok=True)
        acl.require_protected(repo.parent)
        ref = "refs/bases/" + digest([workspace, expected_base])
        if os.path.lexists(repo):
            acl.require_protected(repo, tree=True)
            if card["draft"].get("readonlyMounts"):
                try:
                    if import_approved:
                        with self.store.lock(), self.op_lock:
                            if not worktree_config_enabled(repo):
                                if not self._staging_worktrees_sealed(repo):
                                    raise ValueError("readonly_mount_staging_in_use")
                                enable_worktree_config(repo, linked_worktrees_sealed=True)
                    elif not worktree_config_enabled(repo):
                        raise ValueError("readonly_mount_staging_unprepared")
                except (ValueError, OSError) as exc:
                    code = str(exc) if str(exc) in {
                        "readonly_mount_staging_in_use", "readonly_mount_staging_unprepared",
                    } else "readonly_mount_staging_unprepared"
                    raise DomainError(code, "只读挂载要求暂存仓启用工作树配置，现有工作树须先安全收尾") from exc
                acl.require_protected(repo, tree=True)
            try:
                existing = _git(repo, "for-each-ref", "--format=%(objectname)", ref, output_limit=128).strip()
            except (OSError, ValueError) as exc:
                raise DomainError("project_base_pin_unreadable", "无法读取受保护的项目基线引用") from exc
            if existing:
                if existing != expected_base.encode("ascii"):
                    raise DomainError("worktree_base_mismatch", "受保护的项目基线已变化")
                return
            if not import_approved:
                raise DomainError("project_base_pin_missing", "受保护的项目仓缺少获批基线引用")
        if not import_approved:
            raise DomainError("project_base_unavailable", "缺少批准时封存的项目基线")
        try:
            import_project_repository(workspace, expected_base, repo, scratch_parent=repo.parent.parent)
        except ProjectRepositoryError as exc:
            raise DomainError(str(exc), "无法只读导入已批准的项目基线") from None
        acl.require_protected(repo, tree=True)
        try:
            _git(repo, "update-ref", ref, expected_base)
        except (OSError, ValueError) as exc:
            raise DomainError("project_base_pin_failed", "无法固定已批准的项目基线") from exc

    def _worktree_validate(self, attempt: dict[str, Any], *, pinned: bool = False,
                           at_base: bool = False) -> dict[str, Any]:
        from .admin_auth import directory_physical_identity
        from .attempt_worktree import validate_worktree

        meta = json.loads(attempt["worktree_json"])
        root = attempt["target_workspace"]
        info = directory_physical_identity(root)
        if info.get("hasReparseAncestor"):
            raise DomainError("worktree_identity_drift", "独立工作树经过重解析点", exit_code=EXIT_BLOCKED)
        self._assert_frozen_workspace_identity(attempt, root)
        try:
            validate_worktree(Path(meta["staging_repo"]), Path(root), meta["branch"], meta["base"],
                              meta["base"] if at_base else meta.get("commit") if pinned else None)
        except (OSError, ValueError) as exc:
            raise DomainError("worktree_identity_drift", str(exc), exit_code=EXIT_BLOCKED) from exc
        return meta

    def _dispatch_in_worktree(self, task: dict[str, Any], role: str, spec: dict[str, Any],
                              actor: str) -> dict[str, Any]:
        from .admin_auth import directory_physical_identity
        from .attempt_worktree import create_worktree, validate_worktree

        task_id = task["task_id"]
        keys = {"expected_attempt", "base"}
        manual_wake = isinstance(spec, dict) and spec.get("manual_wake") is True
        if manual_wake and (self.source == "synthetic" or self._kimiwork_runtime is not None or self._manual_runtimes
                           or role in getattr(self, "_headless_runner_roles", ())):
            keys.add("manual_wake")
        if self.source == "synthetic":
            keys.update(("staging_repo", "worktree_parent", "main_repo"))
        if (not isinstance(spec, dict) or set(spec) != keys
                or type(spec.get("expected_attempt")) is not int
                or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", str(spec.get("base") or ""))):
            raise DomainError("worktree_request_invalid", "独立重试需要旧尝试号和固定基线", exit_code=EXIT_USAGE)
        old_no = spec["expected_attempt"]
        branch = self.branch(task_id, role)
        current = int(branch["current_attempt"] or 0)
        if task["status"] in (*TERMINAL_TASK_STATES, "cancel_requested") or task.get("cancel_state") in ("requested", "confirmed"):
            raise DomainError("task_closed", "任务已取消或结束", exit_code=EXIT_BLOCKED)
        if (not self._plan_confirmed(task_id) or
                any(b["role"] != role and self.branch_pause_reason(b)
                    for b in self.store.rows("branches", task_id=task_id))):
            raise DomainError("worktree_branch_blocked", "计划待确认或其他分支仍暂停", exit_code=EXIT_BLOCKED)
        if branch.get("write_scope") in ("scope:readonly", "scope:evidence"):
            raise DomainError("worktree_role_read_only", "只读或证据核对分支不可分配写工作树", exit_code=EXIT_BLOCKED)
        if old_no < 0 or old_no >= MAX_ATTEMPTS_PER_BRANCH or current != old_no:
            raise DomainError("worktree_retry_stale", "重试所指定的旧尝试已不是当前尝试", exit_code=EXIT_BLOCKED)
        old = self.attempt(task_id, role, old_no) if old_no else None
        if old is None:
            if branch["status"] != "pending" or self._cancel_locked(task):
                raise DomainError("worktree_initial_not_applicable", "首次工作树派工只允许待派工分支",
                                  exit_code=EXIT_BLOCKED)
        elif (
            old.get("stop_state") == old.get("children_stop_state") == "confirmed"
            or branch.get("status") in ("handed_back", "reviewed", "cancelled")
            or not (
                old.get("write_state") == "writing"
                or (
                    branch.get("status") == "rework"
                    and old.get("state") == "handed_back"
                    and old.get("write_state") == "stopped"
                )
            )
        ):
            raise DomainError("worktree_retry_not_applicable", "当前尝试没有可保留的旧写锁", exit_code=EXIT_BLOCKED)
        if role == "zcode" and self.source == "real" and not (self._zcode_registered() and manual_wake):
            raise DomainError("worktree_dispatch_not_ready", "Z-Code 只支持已登记的无头派工", exit_code=EXIT_BLOCKED)
        approved_mode = None
        card = None
        if self.source == "real" and self._production_mode:
            from .shared_task_start import approved_card, execution_capabilities, frozen_execution_modes

            with self.store.connect() as conn:
                card = approved_card(conn, task_id)
            approved_mode = frozen_execution_modes(card or {}).get(role)
            if approved_mode:
                expected_manual = approved_mode == "cli" or role in ("kimicode", "antigravity")
                if manual_wake != expected_manual or not execution_capabilities(
                    self, role, card["approvalPolicy"],
                )[approved_mode + "Ready"]:
                    raise DomainError("execution_mode_unavailable", "批准的执行方式不可用，请核对绑定",
                                      exit_code=EXIT_BLOCKED)
        if manual_wake and self.source == "real":
            session_key = branch["session_key"]
            harness = branch["harness"]
            runtime = self._manual_runtime_for(harness)
            if runtime is None and harness in getattr(self, "_headless_runner_roles", ()):
                from .admin_auth import get_current_windows_token_identity, matches_service_worker_identity

                service_caller = get_current_windows_token_identity()
                deployment, _ = self._load_deployment()
                if not deployment or not matches_service_worker_identity(
                    service_caller, deployment["service_sid"], production=self._production_mode,
                ):
                    raise DomainError("service_identity_required", "无法核实无头派工协调器进程身份",
                                      exit_code=EXIT_BLOCKED)
                endpoint = self._load_coordinator_mcp_tool(
                    "list_mcp_tasks",
                    {"endpoint_id": harness, "tool_args": {}},
                    service_caller,
                    approval_setup=True,
                    kimiwork_internal=False,
                    codex_worker_internal=harness == "codex", zcode_worker_internal=harness == "zcode",
                )[0].endpoint
                binding = self._mcp_binding(endpoint)
                gaps = [] if (self._mcp_branch(task_id, endpoint)["role"] == role
                              and session_key == endpoint["sessionKey"]
                              and harness == endpoint["endpointId"] == binding.get("harness")) else ["wrong headless endpoint"]
            elif runtime is None:
                raise DomainError("manual_worktree_scope", "手动端点未登记", exit_code=EXIT_BLOCKED)
            else:
                endpoint = runtime.server(self._service_token, setup=True).endpoint
                binding = self._mcp_binding(endpoint)
                gaps = [] if (self._mcp_branch(task_id, endpoint)["role"] == role
                              and session_key == endpoint["sessionKey"]
                              and harness == endpoint["endpointId"] == binding.get("harness")) else ["wrong manual endpoint"]
        else:
            session_key = branch.get("session_key") or role
            harness = branch.get("harness") or role
            bound = self.binding(session_key) or {}
            if (self.source == "real" and harness == "opencode" and session_key == "opencode"
                    and self._opencode_matches(bound)):
                binding = bound
                gaps = [] if old_no == 0 else ["OpenCode 单端试点只发首次尝试"]
            else:
                binding, gaps, session_key, harness = self._binding_problem(task_id, role)
        if gaps or not binding or (old and not self._same_attempt_target(old, binding)):
            raise DomainError("worktree_binding_stale", "原宿主绑定不可用或已变更", exit_code=EXIT_BLOCKED)
        manual_allowed = (harness == "kimiwork" if self.source == "synthetic"
                          else (self._manual_runtime_for(harness) is not None
                                or harness in getattr(self, "_headless_runner_roles", ())))
        if manual_wake and (not manual_allowed or old_no != 0):
            raise DomainError("manual_worktree_scope", "手动工作树只开放已登记端点的首次尝试", exit_code=EXIT_BLOCKED)
        if self.source == "real" and not manual_wake and not self._uses_mcp_dispatch(binding):
            raise DomainError("worktree_host_unsupported", "现有真实适配器尚无独立重试验证", exit_code=EXIT_BLOCKED)
        if self.source == "real" and not manual_wake and os.environ.get("TRISESSION_ALLOW_REAL_DELIVERY") != "1":
            raise DomainError("worktree_real_delivery_disabled", "真实投递开关关闭，保持现有目录权限",
                              exit_code=EXIT_BLOCKED)
        candidate = json.loads(task["candidate_json"] or "{}")
        if candidate:
            raise DomainError("worktree_binary_candidate_unsupported",
                              "独立重试的现有 MCP 合约只支持 Git 基线和固定交回提交，带 EXE/ASAR 冻结候选沿用原验收入口",
                              exit_code=EXIT_BLOCKED)
        old_root = Path(str(old.get("target_workspace") or "")) if old else None
        if old_root is not None:
            self._assert_frozen_workspace_identity(old, str(old_root))
            if directory_physical_identity(str(old_root)).get("hasReparseAncestor") or not old.get("target_workspace_real"):
                raise DomainError("worktree_old_root_unverified", "旧目录无法验证，保留写锁",
                                  exit_code=EXIT_BLOCKED)

        opencode_wake = self.source == "real" and harness == "opencode" and self._opencode_matches(binding)

        def ensure_idle() -> None:
            if opencode_wake:
                from .opencode_pilot import idle_confirmed

                idle = idle_confirmed(self, binding)
            else:
                idle = self.adapters.worktree_idle(harness, session_key, binding)
            if not idle:
                raise DomainError("worktree_session_busy", "指定旧会话忙或空闲未知", exit_code=EXIT_BLOCKED)

        if not manual_wake:
            ensure_idle()
        self._check_pending_op_guard_now()
        try:
            if (card or {}).get("projectWorkspace"):
                policy, acl = self._worktree_policy(spec, approved=card)
            else:
                policy, acl = self._worktree_policy(spec)
            old_in_main = False
            if old_root is not None:
                previous = json.loads(old.get("worktree_json") or "{}")
                allowed_previous = bool(previous and old_root.parent == Path(policy["worktree_parent"]))
                if (self._workspaces_overlap(str(old_root), policy["staging_repo"])
                        or (not allowed_previous and self._workspaces_overlap(str(old_root), policy["worktree_parent"]))):
                    raise DomainError("worktree_path_overlap", "旧目录与暂存仓或工作树父级重叠", exit_code=EXIT_BLOCKED)
                old_in_main = old_root.is_relative_to(Path(policy["main_repo"]))
                if acl and not old_in_main:
                    dep, _ = self._load_deployment()
                    registered = (dep.get("attempt_worktree") or {}).get("legacy_roots", [])
                    if not allowed_previous and (not isinstance(registered, list) or str(old_root) not in registered):
                        raise DomainError("worktree_old_root_unverified", "旧目录未获保护配置授权收紧 ACL",
                                          exit_code=EXIT_BLOCKED)
            no = old_no + 1
            target = (task_id, role, str(no))
            dispatch_id = f"{task_id}/{role}/a{no}"
            delivery_id = f"DEL-{digest({'dispatch': dispatch_id})[:24]}"
            generation = str(binding.get("generation") or "0")
            meta = {**policy, "base": spec["base"], "branch": f"teamup/{dispatch_id}",
                    "host_workspace": binding.get("workspace", ""), "old_attempt": old_no}
            if manual_wake:
                meta["dispatch_mode"] = "manual_wake"
                if approved_mode == "cli":
                    meta["execution_origin"] = "headless_cli"
                elif approved_mode is None and harness in getattr(self, "_headless_runner_roles", ()):
                    from .shared_task_start import _require_approved_plan

                    deployment, _ = self._load_deployment()
                    with self.store.connect() as conn:
                        _, policy_mode = _require_approved_plan(conn, self, deployment, task_id)
                    if policy_mode != "strict":
                        meta["execution_origin"] = "headless_cli"
            elif opencode_wake:
                meta["dispatch_mode"] = "opencode_native"
            if approved_mode == "desktop":
                meta["execution_origin"] = "native_desktop"
            row = self.store.row("attempts", task_id=task_id, role=role, attempt_no=str(no))
            if row:
                if (row["state"] != "worktree_reserved" or json.loads(row.get("worktree_json") or "{}") != meta
                        or not self._same_attempt_target(row, binding)):
                    raise DomainError("worktree_reservation_conflict", "独立重试预留不匹配", exit_code=EXIT_BLOCKED)
                root = Path(row["target_workspace"])
                if root.parent != Path(policy["worktree_parent"]):
                    raise DomainError("worktree_reservation_conflict", "预留目录不在受保护父级内", exit_code=EXIT_BLOCKED)
            else:
                root = Path(policy["worktree_parent"]) / uuid.uuid4().hex
                row = {"task_id": task_id, "role": role, "attempt_no": str(no), "dispatch_id": dispatch_id,
                       "state": "worktree_reserved", "write_state": "not_delivered", "delivery_id": delivery_id,
                       "target_host": binding["host"], "target_session_id": binding["session_id"],
                       "binding_generation": generation, "target_workspace": str(root),
                       "worktree_json": canonical(meta), "created_at": utcnow(), "updated_at": utcnow()}
                self._record("worktree.reserved", rows={"attempts": row}, task_id=task_id, role=role,
                             actor=actor, check_controller=True, consume_proof=False)
            if os.path.lexists(root):
                validate_worktree(Path(meta["staging_repo"]), root, meta["branch"], meta["base"], meta["base"])
            else:
                create_worktree(Path(meta["staging_repo"]), root, meta["branch"], meta["base"])
            if meta.get("readonly_mounts"):
                from .attempt_worktree import install_mount_excludes

                install_mount_excludes(Path(meta["staging_repo"]), root, meta["branch"], meta["base"],
                                      [mount["target"] for mount in meta["readonly_mounts"]])
            info = directory_physical_identity(str(root))
            if not info.get("ok") or info.get("hasReparseAncestor"):
                raise DomainError("worktree_identity_drift", "新目录物理身份未核实", exit_code=EXIT_BLOCKED)
            if self._unconfirmed_write_locks(workspace=str(root), exclude_attempt=target):
                raise DomainError("stop_unconfirmed", "新目录仍与未确认写锁重叠", exit_code=EXIT_BLOCKED)
            row.update(target_workspace_real=str(info["realPath"]), target_workspace_dev=str(info["device"]),
                       target_workspace_ino=str(info["inode"]), state="delivering", write_state="unknown",
                       updated_at=utcnow())
            if acl and old_root is not None and not old_in_main:
                acl.seal(old_root)
            if acl:
                acl.seal(root)
            if manual_wake:
                row.update(state="manual_awaiting_claim", write_state="not_delivered")
            elif not opencode_wake:
                ensure_idle()
            try:
                next_branch = self._branch_put(task_id, role, status=row["state"], current_attempt=str(no),
                                               pause_state="", pause_reason="", pause_attempt="", pause_at="",
                                               blocker="")
                messages = [dict(m, state="archived", detail="旧尝试消息已归档", updated_at=utcnow())
                            for m in self.store.rows("messages", task_id=task_id)
                            if role in (m["to_role"], m["from_role"])
                            and m["state"] in ("queued", "delivering", "unknown", "delivered")]
                others_blocked = any(b["role"] != role and b["status"] == "blocked"
                                     for b in self.store.rows("branches", task_id=task_id))
                next_task = self._task_put(task_id, status="blocked" if others_blocked else "dispatched")

                def guard(conn: sqlite3.Connection) -> None:
                    self._assert_binding_active_in_tx(conn, session_key, generation)
                    self._assert_frozen_workspace_identity(row, str(root))
                    if self._unconfirmed_write_locks(workspace=str(root), exclude_attempt=target, conn_override=conn):
                        raise DomainError("stop_unconfirmed", "事务内发现写锁重叠", exit_code=EXIT_BLOCKED)

                self._record("attempt.created", rows={"attempts": row, "branches": next_branch,
                             "tasks": next_task, "messages": messages}, task_id=task_id, role=role,
                             actor=actor, check_controller=True, extra_tx=guard)
            except Exception:
                if acl:
                    acl.seal(root)
                raise
            if manual_wake:
                return {"ok": True, "task_id": task_id, "blocked": [],
                        "outcomes": [{"ok": True, "role": role, "attempt": no,
                                      "code": "manual_awaiting_claim",
                                      "branch_status": next_branch["status"]}]}
            if opencode_wake:
                return {"ok": True, "task_id": task_id, "blocked": [],
                        "outcomes": [{"ok": True, "role": role, "attempt": no,
                                      "code": "opencode_wake_pending", "branch_status": "delivering"}]}
            if acl:
                try:
                    acl.activate(root)
                    ensure_idle()
                except Exception:
                    acl.seal(root)
                    raise
            envelope = {
                "task_id": task_id, "role": role, "attempt_no": no, "dispatch_id": dispatch_id,
                "delivery_id": delivery_id, "harness": harness, "session_key": session_key,
                "host": binding["host"], "session_id": binding["session_id"], "account": binding.get("account", ""),
                "workspace": meta["host_workspace"], "execution_workspace": str(root), "source": self.source,
                "host_version": binding.get("host_version", ""), "transport": binding.get("transport", ""),
                "capabilities": json.loads(binding.get("capabilities_json") or "[]"),
                "kind": "dispatch", "title": branch["title"], "task_title": task["title"], "scope": task["scope"],
                "task_role": branch.get("task_role", ""), "write_scope": branch.get("write_scope", ""),
                "candidate": candidate, "binding_verified": binding["verified"],
            }
            self._check_pending_op_guard_now()
            result = self.adapters.deliver(harness, session_key, envelope)
            if result.get("state") in ("queued", "unsure"):
                result = {**result, "state": "unknown", "detail": "只读核对原投递 ID，不自动补发"}
            if result.get("state") == "not_delivered":
                result = {**result, "state": "blocked"}
            if acl and result.get("state") in ("failed", "blocked"):
                acl.seal(root)
            attempt, updated_branch = self._apply_delivery(task_id, role, no, result, actor)
        except (OSError, ValueError) as exc:
            raise DomainError("worktree_io_blocked", str(exc), exit_code=EXIT_BLOCKED) from exc
        ok = attempt["state"] == "delivered"
        return {"ok": ok, "task_id": task_id, "blocked": [] if ok else [role],
                "outcomes": [{"ok": ok, "role": role, "attempt": no, "code": attempt["state"],
                              "branch_status": updated_branch["status"]}]}

    def _manual_worktree_acl(self, attempt: dict[str, Any]):
        from .admin_auth import directory_physical_identity

        root = Path(attempt["target_workspace"])
        self._assert_frozen_workspace_identity(attempt, str(root))
        if directory_physical_identity(str(root)).get("hasReparseAncestor"):
            raise DomainError("worktree_identity_drift", "手动工作树祖先发生漂移", exit_code=EXIT_BLOCKED)
        meta = json.loads(attempt["worktree_json"])
        _, acl = self._worktree_policy(meta, saved=True)
        if acl is None:
            raise DomainError("manual_acl_unavailable", "缺少手动工作树 ACL 检查", exit_code=EXIT_BLOCKED)
        frozen = int(attempt["target_workspace_dev"]), int(attempt["target_workspace_ino"])
        if meta.get("readonly_mounts"):
            lease = json.loads(attempt.get("native_delivery_json") or "{}")
            acl.expect_mounted = (attempt.get("state") == "claimed" and attempt.get("write_state") == "writing"
                                  and not lease.get("salvageVerifierLeaseId")
                                  and lease.get("readonlyMountsDetached") is not True)
        return root, acl, frozen

    def _hold_manual_worktree(self, attempt: dict[str, Any], *, reason_code: str = "",
                              mounts_already_detached: bool = False) -> bool:
        """Seal only the verified directory. In either case persist an unknown write lock."""
        from .readonly_mounts import MountError

        try:
            wt_meta = json.loads(attempt.get("worktree_json") or "{}")
        except (ValueError, TypeError):
            wt_meta = {}
        has_readonly_mounts = bool(isinstance(wt_meta, dict) and wt_meta.get("readonly_mounts"))
        acl_detached = bool(mounts_already_detached and has_readonly_mounts)
        acl = None
        try:
            root, acl, frozen = self._manual_worktree_acl(attempt)
            if mounts_already_detached:
                acl.expect_mounted = False
            acl.seal(root, require_no_write_handles=True, expected_root=frozen)
            if has_readonly_mounts and not acl.expect_mounted:
                acl_detached = True
            acl.verify(root, writable=False, expected_root=frozen)
            sealed = True
        except (DomainError, OSError, ValueError, TypeError) as exc:
            if has_readonly_mounts and acl is not None and not acl.expect_mounted:
                acl_detached = True
            if isinstance(exc, MountError) and str(exc) == "readonly_mount_tampered":
                reason_code = str(exc)
            sealed = False
        task_id, role = attempt["task_id"], attempt["role"]
        reason = "手动领取中断，目录已封存并保锁" if sealed else "手动领取中断，目录或写权未核实，保锁"
        frozen_attempt = dict(attempt, state="needs_verification", write_state="unknown",
                              detail=reason, updated_at=utcnow())
        if reason_code == "readonly_mount_tampered" or acl_detached:
            try:
                lease = json.loads(attempt.get("native_delivery_json") or "{}")
            except (ValueError, TypeError):
                lease = {}
            if isinstance(lease, dict) and lease.get("run"):
                updated_lease = dict(lease)
                if acl_detached:
                    updated_lease["readonlyMountsDetached"] = True
                if reason_code == "readonly_mount_tampered":
                    updated_lease["diagnostic"] = {"reasonCode": reason_code}
                frozen_attempt["native_delivery_json"] = canonical(updated_lease)
        rows = {"attempts": frozen_attempt}
        if str(self.branch(task_id, role)["current_attempt"]) == str(attempt["attempt_no"]):
            rows["branches"] = self._branch_put(task_id, role, status="blocked", blocker=reason_code or reason)
        self.store.record("worktree.manual_held", rows=rows, task_id=task_id, role=role, actor=self.control_role)
        return sealed

    @_state_locked
    @_serialized
    def recover_manual_worktrees(self) -> dict[str, int]:
        """Recover interrupted ACL activation conservatively; never issue proof or grant access."""
        if (self.source != "synthetic" and self._kimiwork_runtime is None
                and not self._manual_runtimes and not getattr(self, "_headless_runner_roles", ())):
            raise DomainError("manual_recovery_unavailable", "手动领取恢复仅在隔离验收启用", exit_code=EXIT_BLOCKED)
        from .headless_coordinator import _lease, _record as record_headless

        held = sealed = 0
        for attempt in self.store.rows("attempts"):
            phase = attempt["state"]
            try:
                lease = _lease(attempt) if phase in ("claimed", "needs_verification") else {}
            except (ValueError, TypeError):
                lease = {}
            if lease.get("state") == "issued" and lease.get("salvageVerifierLeaseId"):
                with self.store.connect() as conn:
                    bound_verifier = conn.execute(
                        "SELECT 1 FROM native_verify_leases WHERE lease_id=? AND task_id=? AND role=? AND attempt_no=?",
                        (lease["salvageVerifierLeaseId"], attempt["task_id"], attempt["role"], attempt["attempt_no"]),
                    ).fetchone()
                if bound_verifier:
                    # The worker stopped before the read-only grant. Leave its
                    # verifier ACL to the named-job stop/finish handshake.
                    if not lease.get("salvageCoordinatorInterrupted"):
                        record_headless(self, attempt, {**lease, "salvageCoordinatorInterrupted": True},
                                        "headless.salvage_recovery")
                    continue
            if phase in ("claimed", "needs_verification"):
                meta = json.loads(attempt.get("worktree_json") or "{}")
                if meta.get("readonly_mounts"):
                    with self.store.connect() as conn:
                        verifier_table = conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='native_verify_leases' AND type='table'"
                        ).fetchone()
                        active_mount_verifier = verifier_table and conn.execute(
                            "SELECT 1 FROM native_verify_leases WHERE task_id=? AND role=? AND attempt_no=? "
                            "AND worktree_root=? AND expected_dev=? AND expected_ino=? "
                            "AND state IN ('preparing','pending','claimed')",
                            (attempt["task_id"], attempt["role"], attempt["attempt_no"], attempt["target_workspace"],
                             attempt["target_workspace_dev"], attempt["target_workspace_ino"]),
                        ).fetchone()
                    if active_mount_verifier:
                        continue
            if phase == "needs_verification":
                try:
                    wt_nv = json.loads(attempt.get("worktree_json") or "{}")
                except (ValueError, TypeError):
                    wt_nv = {}
                if isinstance(wt_nv, dict) and wt_nv.get("execution_origin") == "headless_cli" and not wt_nv.get("commit"):
                    self._reconcile_uncommitted_headless_worktree(attempt)
                    try:
                        root_nv, acl_nv, frozen_nv = self._manual_worktree_acl(attempt)
                        acl_nv.seal(root_nv, require_no_write_handles=True, expected_root=frozen_nv)
                    except (DomainError, OSError, ValueError):
                        pass
                continue
            if phase not in ("manual_awaiting_claim", "claim_activating", "claimed"):
                continue
            if json.loads(attempt.get("worktree_json") or "{}").get("dispatch_mode") != "manual_wake":
                continue
            if (json.loads(attempt["worktree_json"]).get("execution_origin") == "headless_cli"
                    and (phase != "manual_awaiting_claim" or (attempt.get("native_delivery_json") or "") not in ("", "{}"))):
                from .headless_coordinator import public_reason

                lease = _lease(attempt)
                reason = (lease.get("diagnostic") or {}).get("reasonCode")
                if not public_reason(reason):
                    reason = "headless_coordinator_interrupted"
                    if lease.get("state") in ("failed", "finished"):
                        attempt = {**attempt, "native_delivery_json": canonical({
                            **lease, "diagnostic": {"reasonCode": reason},
                        })}
                self._reconcile_uncommitted_headless_worktree(attempt)
                sealed += int(self._hold_manual_worktree(attempt, reason_code=reason))
                held += 1
                continue
            if phase in ("manual_awaiting_claim", "claimed"):
                try:
                    task_id, role = attempt["task_id"], attempt["role"]
                    branch = self.branch(task_id, role)
                    binding = self.binding(branch["session_key"])
                    if (not binding or not self._same_attempt_target(attempt, binding)
                            or branch["current_attempt"] != attempt["attempt_no"]
                            or self.branch_pause_reason(branch) or self._cancel_locked(self.task(task_id))):
                        raise DomainError("manual_claim_state_changed", "手动尝试绑定或状态已变化")
                    with self.store.connect() as conn:
                        self._assert_binding_active_in_tx(conn, branch["session_key"], str(binding["generation"]))
                    root, acl, frozen = self._manual_worktree_acl(attempt)
                    self._worktree_validate(attempt, at_base=True)
                    acl.verify(root, writable=(phase == "claimed"), expected_root=frozen)
                    continue
                except (DomainError, OSError, ValueError):
                    pass
            sealed += int(self._hold_manual_worktree(attempt))
            held += 1
        return {"held": held, "sealed": sealed}

    def _claim_manual_worktree(self, task_id: str, branch: dict[str, Any], attempt: dict[str, Any],
                               endpoint: dict[str, Any], binding: dict[str, Any]) -> dict[str, Any]:
        manual_host = endpoint.get("hostType")
        meta = json.loads(attempt.get("worktree_json") or "{}")
        headless = meta.get("execution_origin") == "headless_cli"
        native = manual_host == "opencode" and not headless
        manual = manual_host == "kimiwork" if self.source == "synthetic" else self._manual_runtime_for(manual_host) is not None
        headless_native = (
            headless and not manual and self.source == "real" and self._production_mode
            and meta.get("dispatch_mode") == "manual_wake"
            and manual_host == endpoint.get("endpointId") == branch["role"]
            and manual_host in getattr(self, "_headless_runner_roles", ())
        )
        eligible = self._native_mcp_dispatch(attempt, binding) if native else (manual or headless_native)
        expected = "delivered" if native else "manual_awaiting_claim"
        if not eligible or not self._same_attempt_target(attempt, binding):
            raise DomainError("manual_claim_unavailable", "独立工作树领取入口未放行", exit_code=EXIT_BLOCKED)
        if attempt["state"] != expected or self._pending_proof_consumer is None:
            raise DomainError("manual_claim_not_ready", "等待原尝试的独立审批或恢复核验", exit_code=EXIT_BLOCKED)
        role, no = branch["role"], int(attempt["attempt_no"])
        try:
            root, acl, frozen = self._manual_worktree_acl(attempt)
            self._worktree_validate(attempt, at_base=True)
            self._assert_isolated_lock(attempt)
            acl.verify(root, writable=False, expected_root=frozen)
        except (DomainError, OSError, ValueError):
            self._hold_manual_worktree(attempt)
            raise DomainError("manual_claim_workspace_unverified", "手动领取目录或写权未核实，保持写锁",
                              exit_code=EXIT_BLOCKED) from None
        claim_id = self._claim_receipt_id(task_id, str(endpoint["endpointId"]), no)
        receipt = self._mcp_claim_receipt(task_id, branch, endpoint, binding, no, claim_id)

        def guard(conn: sqlite3.Connection, expected_state: str) -> None:
            self._assert_binding_active_in_tx(conn, str(endpoint["sessionKey"]), str(attempt["binding_generation"]))
            current = conn.execute(
                "SELECT b.current_attempt,a.state,b.pause_state,t.cancel_state,t.status "
                "FROM branches b JOIN attempts a ON a.task_id=b.task_id "
                "AND a.role=b.role AND a.attempt_no=b.current_attempt JOIN tasks t ON t.task_id=b.task_id "
                "WHERE b.task_id=? AND b.role=?",
                (task_id, role),
            ).fetchone()
            if (current is None or tuple(current)[:2] != (str(no), expected_state)
                    or current[2] not in (None, "", "none") or current[3] not in (None, "", "none")
                    or current[4] in (*TERMINAL_TASK_STATES, "cancel_requested")):
                raise DomainError("manual_claim_state_changed", "手动领取状态已变化", exit_code=EXIT_BLOCKED)
            self._assert_frozen_workspace_identity(attempt, str(root))
            self._assert_isolated_lock(attempt, conn)

        activating = dict(attempt, state="claim_activating", write_state="unknown", updated_at=utcnow())
        self._record("worktree.claim_activating", rows={
            "attempts": activating, "receipts": receipt,
            "branches": self._branch_put(task_id, role, status="claim_activating"),
        }, task_id=task_id, role=role, actor=str(endpoint["endpointId"]),
            extra_tx=lambda conn: guard(conn, expected))
        try:
            # T1 has committed the only accepted claim and consumed the proof.
            # Hold the state lock until T2 or the conservative hold has completed.
            self._worktree_validate(activating, at_base=True)
            with self.store.connect() as conn:
                guard(conn, "claim_activating")
            acl.activate(root, expected_root=frozen)
            acl.verify(root, writable=True, expected_root=frozen)
            active = dict(activating, state="claimed", write_state="writing", updated_at=utcnow())
            # T2 validates the new state. The approval guard for the pre-T1
            # snapshot and the consumed proof cannot be applied again.
            self.store.record("worktree.claim_active", rows={
                "attempts": active, "branches": self._branch_put(task_id, role, status="claimed"),
            }, task_id=task_id, role=role, actor=str(endpoint["endpointId"]),
                before_commit=lambda conn: guard(conn, "claim_activating"))
        except (DomainError, OSError, ValueError, sqlite3.Error):
            self._hold_manual_worktree(activating)
            raise DomainError("manual_claim_activation_unverified", "手动领取写权未核实，保持写锁",
                              exit_code=EXIT_BLOCKED) from None
        return {"ok": True, "duplicate": False, "taskId": task_id, "attempt": no,
                "claimReceiptId": claim_id, "state": "claimed", "workspace": str(root)}

    @_state_locked
    @_serialized
    def _read_manual_worktree(self, *, endpoint: dict[str, Any], task_id: str, attempt_no: int,
                              receipt_id: str, generation: str) -> str:
        """Read current workspace for a trusted, independently checked committed claim."""
        manual_host = endpoint.get("hostType")
        manual = manual_host == "kimiwork" if self.source == "synthetic" else self._manual_runtime_for(manual_host) is not None
        if not manual or type(attempt_no) is not int or attempt_no < 1:
            raise DomainError("manual_workspace_unavailable", "未开放手动工作树读回", exit_code=EXIT_BLOCKED)
        binding = self._mcp_binding(endpoint)
        branch = self._mcp_branch(task_id, endpoint)
        task = self.task(task_id)
        if (str(binding["generation"]) != generation or int(branch["current_attempt"] or 0) != attempt_no
                or self.branch_pause_reason(branch) or self._cancel_locked(task)
                or task["status"] in (*TERMINAL_TASK_STATES, "cancel_requested")):
            raise DomainError("manual_workspace_unavailable", "当前绑定或尝试不能读回可用目录", exit_code=EXIT_BLOCKED)
        role = branch["role"]
        attempt = self.attempt(task_id, role, attempt_no)
        claim = self._attempt_receipt(task_id, role, attempt_no, "claim", "accepted")
        if (json.loads(attempt.get("worktree_json") or "{}").get("dispatch_mode") != "manual_wake"
                or (attempt["state"], attempt["write_state"]) != ("claimed", "writing")
                or not self._same_attempt_target(attempt, binding)
                or not self._claim_matches(claim, task_id, attempt, endpoint, binding)
                or claim["receipt_id"] != receipt_id
                or self._attempt_receipt(task_id, role, attempt_no, "handback", "accepted")):
            raise DomainError("manual_workspace_unavailable", "领取回执当前不能提供可用目录", exit_code=EXIT_BLOCKED)
        try:
            root, acl, frozen = self._manual_worktree_acl(attempt)
            self._worktree_validate(attempt, at_base=True)
            self._assert_isolated_lock(attempt)
            acl.verify(root, writable=True, expected_root=frozen)
        except (DomainError, OSError, ValueError):
            raise DomainError("manual_workspace_unavailable", "工作树写权或物理身份未核实", exit_code=EXIT_BLOCKED) from None
        return str(root)

    def _claim_worktree(self, task_id: str, branch: dict[str, Any], attempt: dict[str, Any],
                       endpoint: dict[str, Any], binding: dict[str, Any]) -> dict[str, Any]:
        if json.loads(attempt["worktree_json"]).get("dispatch_mode") in ("manual_wake", "opencode_native"):
            return self._claim_manual_worktree(task_id, branch, attempt, endpoint, binding)
        no = int(attempt["attempt_no"])
        role = branch["role"]
        if not self._same_attempt_target(attempt, binding) or attempt["state"] not in ("delivered", "handed_back"):
            raise DomainError("worktree_claim_not_ready", "独立尝试未确认送达或目标变更", exit_code=EXIT_BLOCKED)
        self._worktree_validate(attempt)
        self._assert_isolated_lock(attempt)
        if self.source == "real":
            root, acl, frozen = self._manual_worktree_acl(attempt)
        else:
            root, acl, frozen = Path(attempt["target_workspace"]), None, None
        current = self._attempt_receipt(task_id, role, no, "claim", "accepted")
        response = {"ok": True, "duplicate": bool(current), "taskId": task_id, "attempt": no,
                    "claimReceiptId": self._claim_receipt_id(task_id, str(endpoint["endpointId"]), no),
                    "state": "claimed", "workspace": attempt["target_workspace"]}
        if current:
            if not self._claim_matches(current, task_id, attempt, endpoint, binding):
                raise DomainError("claim_active_owner", "独立尝试已归属另一登记端点", exit_code=EXIT_BLOCKED)
            handback = self._attempt_receipt(task_id, role, no, "handback", "accepted")
            response["handbackReceiptId"] = (handback or {}).get("receipt_id", "")
            if handback:
                response["state"] = "handed_back"
                return response
            if acl is not None:
                try:
                    acl.verify(root, writable=True, expected_root=frozen)
                except (PermissionError, OSError, ValueError):
                    raise DomainError("worktree_acl_sealed", "独立工作树写权已封存并保持写锁，拒绝续领",
                                      exit_code=EXIT_BLOCKED) from None
            return response
        if attempt["state"] != "delivered":
            raise DomainError("worktree_claim_not_ready", "已交回尝试缺少领取凭证", exit_code=EXIT_BLOCKED)
        receipt = self._mcp_claim_receipt(task_id, branch, endpoint, binding, no, response["claimReceiptId"])

        def guard(conn: sqlite3.Connection, expected_state: str = "delivered") -> None:
            self._assert_binding_active_in_tx(conn, str(endpoint["sessionKey"]), str(attempt["binding_generation"]))
            live = conn.execute(
                "SELECT b.current_attempt,a.state,b.pause_state,t.cancel_state,t.status "
                "FROM branches b JOIN attempts a ON a.task_id=b.task_id "
                "AND a.role=b.role AND a.attempt_no=b.current_attempt JOIN tasks t ON t.task_id=b.task_id "
                "WHERE b.task_id=? AND b.role=?",
                (task_id, role),
            ).fetchone()
            if (live is None or tuple(live)[:2] != (str(no), expected_state)
                    or live[2] not in (None, "", "none") or live[3] not in (None, "", "none")
                    or live[4] in (*TERMINAL_TASK_STATES, "cancel_requested")):
                raise DomainError("worktree_claim_not_ready", "独立尝试状态已变化，拒绝领取", exit_code=EXIT_BLOCKED)
            self._assert_frozen_workspace_identity(attempt, attempt["target_workspace"])
            self._assert_isolated_lock(attempt, conn)

        if acl is not None:
            try:
                acl.verify(root, writable=True, expected_root=frozen)
            except (PermissionError, OSError, ValueError):
                try:
                    acl.verify(root, writable=False, expected_root=frozen)
                except (PermissionError, OSError, ValueError):
                    raise DomainError("worktree_acl_unverified", "独立工作树 ACL 未核实，拒绝领取并保持写锁",
                                      exit_code=EXIT_BLOCKED) from None
                if self._pending_proof_consumer is None:
                    raise DomainError("worktree_acl_sealed", "独立工作树已封存，缺少受保护领取授权证明，拒绝恢复写权",
                                      exit_code=EXIT_BLOCKED)
                activating = dict(attempt, state="claim_activating", write_state="unknown", updated_at=utcnow())
                self._record(
                    "worktree.claim_activating",
                    rows={
                        "attempts": activating,
                        "receipts": receipt,
                        "branches": self._branch_put(task_id, role, status="claim_activating"),
                    },
                    task_id=task_id,
                    role=role,
                    actor=str(endpoint["endpointId"]),
                    extra_tx=lambda conn: guard(conn, "delivered"),
                )
                try:
                    # T1 has committed the only accepted claim and consumed the proof.
                    # Hold the state lock until T2 or the conservative hold has completed.
                    self._worktree_validate(activating)
                    with self.store.connect() as conn:
                        guard(conn, "claim_activating")
                    acl.activate(root, expected_root=frozen)
                    acl.verify(root, writable=True, expected_root=frozen)
                    active = dict(activating, state="delivered", write_state="writing", updated_at=utcnow())
                    self.store.record(
                        "task.claimed",
                        rows={"attempts": active, "branches": self._branch_put(task_id, role, status="running", blocker="")},
                        task_id=task_id,
                        role=role,
                        actor=str(endpoint["endpointId"]),
                        before_commit=lambda conn: guard(conn, "claim_activating"),
                    )
                except (DomainError, OSError, ValueError, sqlite3.Error):
                    self._hold_manual_worktree(activating, reason_code="worktree_claim_activation_unverified")
                    raise DomainError("worktree_claim_activation_unverified", "独立工作树写权恢复未核实，保持封存与写锁",
                                      exit_code=EXIT_BLOCKED) from None
                return response

        self._record("task.claimed", rows={"receipts": receipt}, task_id=task_id, role=role,
                     actor=str(endpoint["endpointId"]), extra_tx=lambda conn: guard(conn, "delivered"))
        return response

    def _assert_isolated_lock(self, attempt: dict[str, Any], conn: sqlite3.Connection | None = None) -> None:
        if self._unconfirmed_write_locks(workspace=attempt["target_workspace"], conn_override=conn,
                                         exclude_attempt=(attempt["task_id"], attempt["role"], attempt["attempt_no"])):
            raise DomainError("stop_unconfirmed", "独立尝试目录与其他未停写工作区重叠", exit_code=EXIT_BLOCKED)

    def _headless_commit_guard(self, attempt: dict[str, Any], inner_guard: Any) -> Any:
        try:
            wt = json.loads(attempt.get("worktree_json") or "{}")
        except (ValueError, TypeError):
            wt = {}
        is_headless = isinstance(wt, dict) and wt.get("execution_origin") == "headless_cli"
        if not is_headless:
            return inner_guard

        def _guard(conn: sqlite3.Connection) -> None:
            if callable(inner_guard):
                inner_guard(conn)
            row = conn.execute(
                "SELECT state, native_delivery_json FROM attempts WHERE task_id=? AND role=? AND attempt_no=?",
                (attempt["task_id"], attempt["role"], str(attempt["attempt_no"])),
            ).fetchone()
            if not row or row[0] not in ("delivered", "claimed"):
                raise DomainError(
                    "stale_attempt",
                    f"a{attempt['attempt_no']} 状态已变更（{row[0] if row else 'missing'}），拒绝交回",
                    exit_code=EXIT_BLOCKED,
                )
            try:
                lease = json.loads(row[1] or "{}")
            except (ValueError, TypeError):
                lease = {}
            if (
                getattr(self, "source", "") == "real"
                or (isinstance(lease, dict) and ("deadline" in lease or "desktopSession" in lease))
            ):
                raw_dl = lease.get("deadline") if isinstance(lease, dict) else None
                if (
                    not isinstance(raw_dl, (int, float))
                    or isinstance(raw_dl, bool)
                    or not math.isfinite(float(raw_dl))
                    or time.time() >= float(raw_dl)
                ):
                    raise DomainError(
                        "headless_result_overdue",
                        "无头执行租约在提交入账前已过期",
                        exit_code=EXIT_BLOCKED,
                    )

        return _guard

    def _headless_final_commit_guard(self, attempt: dict[str, Any]) -> Any:
        try:
            wt = json.loads(attempt.get("worktree_json") or "{}")
        except (ValueError, TypeError):
            wt = {}
        is_headless = isinstance(wt, dict) and wt.get("execution_origin") == "headless_cli"
        if not is_headless:
            return None

        def _final_guard(conn: sqlite3.Connection) -> None:
            row = conn.execute(
                "SELECT state, native_delivery_json FROM attempts WHERE task_id=? AND role=? AND attempt_no=?",
                (attempt["task_id"], attempt["role"], str(attempt["attempt_no"])),
            ).fetchone()
            if not row or row[0] != "handed_back":
                raise DomainError(
                    "stale_attempt",
                    f"a{attempt['attempt_no']} 在提交前状态异常（{row[0] if row else 'missing'}）",
                    exit_code=EXIT_BLOCKED,
                )
            try:
                lease = json.loads(row[1] or "{}")
            except (ValueError, TypeError):
                lease = {}
            if isinstance(lease, dict) and (
                getattr(self, "source", "") == "real"
                or "deadline" in lease
                or "desktopSession" in lease
            ):
                raw_dl = lease.get("deadline")
                if (
                    not isinstance(raw_dl, (int, float))
                    or isinstance(raw_dl, bool)
                    or not math.isfinite(float(raw_dl))
                    or time.time() >= float(raw_dl)
                ):
                    raise DomainError(
                        "headless_result_overdue",
                        "无头执行租约在最终事务提交边界已过期",
                        exit_code=EXIT_BLOCKED,
                    )

        return _final_guard

    def _reconcile_uncommitted_headless_worktree(
        self,
        attempt: dict[str, Any],
        *,
        expected_commit: str | None = None,
    ) -> None:
        from .attempt_worktree import unpin_worktree_ref
        from .headless_coordinator import pin_material

        try:
            latest = self.store.row(
                "attempts",
                task_id=attempt["task_id"],
                role=attempt["role"],
                attempt_no=str(attempt["attempt_no"]),
            )
            if not latest or latest["state"] not in ("claimed", "needs_verification"):
                return
            wt = json.loads(latest.get("worktree_json") or "{}")
            if not isinstance(wt, dict) or wt.get("execution_origin") != "headless_cli" or wt.get("commit"):
                return
            receipt, _ = pin_material(latest)
            root = Path(latest["target_workspace"])
            if self.source == "real":
                root, acl, frozen = self._manual_worktree_acl(latest)
                acl.seal(root, require_no_write_handles=True, expected_root=frozen)
                acl.verify(root, writable=False, expected_root=frozen)
            else:
                self._assert_frozen_workspace_identity(latest, str(root))
            unpin_worktree_ref(
                Path(wt["staging_repo"]), root, wt["branch"], wt["base"],
                expected_commit=expected_commit, broker_receipt=receipt,
            )
            lease = json.loads(latest.get("native_delivery_json") or "{}")
            receipt_path = root / receipt
            expected_sha = lease.get("receiptSha256")
            if isinstance(expected_sha, str) and re.fullmatch(r"[a-f0-9]{64}", expected_sha):
                from .attempt_worktree import _plain
                _plain(receipt_path, directory=False)
                with receipt_path.open("rb") as stream:
                    actual_sha = hashlib.sha256(stream.read(1024 * 1024 + 1)).hexdigest()
                if hmac.compare_digest(actual_sha, expected_sha):
                    receipt_path.unlink()
        except (DomainError, sqlite3.Error, OSError, ValueError, KeyError, TypeError):
            return

    def _pin_attempt_worktree(self, attempt: dict[str, Any], items: Iterable[dict[str, Any]]) -> dict[str, Any]:
        from .attempt_worktree import pin_worktree, pinned_file_sha256
        from .verify_hooks import (
            VerifyHookError,
            compute_worktree_content_sha256,
            declarative_config_info,
            export_frozen_declarative_material,
            merge_verify_material_info,
            verify_handback,
        )

        from .verifier_runner import recover_pin, reserve_pin

        if self.source == "real" and isinstance(getattr(self, "store", None), Store):
            recover_pin(self, attempt)
        meta = self._worktree_validate(attempt)
        root = Path(attempt["target_workspace"])
        repo = Path(meta["staging_repo"])
        headless_lease_deadline: float | None = None
        try:
            _, acl = self._worktree_policy(meta, saved=True)
            if self.source == "real" and not self._attempt_receipt(
                    attempt["task_id"], attempt["role"], int(attempt["attempt_no"]), "claim", "accepted"):
                raise DomainError("worktree_claim_not_ready", "独立尝试缺少领取回执", exit_code=EXIT_BLOCKED)
            self._assert_isolated_lock(attempt)
            files = []
            for item in items:
                if item.get("path"):
                    path = Path(item["path"])
                    rel = path.relative_to(root).as_posix()
                    if not path.is_absolute() or any(part.casefold() == ".git" for part in Path(rel).parts):
                        raise ValueError("工件或证据指向 Git 管理目录")
                    files.append((rel, item.get("sha256")))
            native_verify_lease = None
            sealed_by_verifier_gate = False
            if self._production_mode and meta.get("execution_origin") == "headless_cli":
                from .headless_coordinator import _lease
                from .verifier_runner import get_finished_lease

                worker_lease = _lease(attempt)
                result = worker_lease.get("result") or {}
                if result.get("salvagedAfterTimeout") is True or worker_lease.get("salvageVerifierLeaseId"):
                    with self.store.connect() as conn:
                        native_verify_lease = get_finished_lease(
                            conn, task_id=attempt["task_id"], role=attempt["role"], attempt_no=attempt["attempt_no"],
                            worktree_sha256=result["verifyWorktreeSha256"], config_sha256=result["verifyConfigSha256"],
                        )
                    if (not native_verify_lease
                            or native_verify_lease["lease_id"] != worker_lease.get("salvageVerifierLeaseId")):
                        raise VerifyHookError("verify_hook_failed")
            if self._production_mode and meta.get("execution_origin") != "headless_cli":
                # Native submitters share the desktop identity. Their assertions (and the
                # desktop broker credential) cannot attest to independent scoped execution.
                try:
                    native_checks = declarative_config_info(repo, meta["base"])
                except VerifyHookError as exc:
                    self._hold_manual_worktree(attempt, reason_code=exc.code)
                    raise
                if native_checks is not None:
                    from .verifier_runner import (
                        enqueue_pending_lease,
                        ensure_table as ensure_native_verify_table,
                        get_finished_lease,
                        recover_expired_leases,
                        verifier_sid_from_deployment,
                    )

                    dep_v = getattr(self, "__dict__", {}).get("_deployment")
                    has_real_store = type(getattr(self, "store", None)).__name__ == "Store"
                    if dep_v is None and has_real_store and self.source == "real":
                        try:
                            dep_v, _ = self._load_deployment()
                        except (DomainError, OSError, ValueError):
                            dep_v = None
                    verifier_sid = verifier_sid_from_deployment(dep_v) if has_real_store else ""
                    if not verifier_sid:
                        self._hold_manual_worktree(attempt, reason_code="native_verifier_unavailable")
                        raise DomainError(
                            "native_verifier_unavailable",
                            "冻结基线要求声明式检查，当前原生轨道缺少独立低权限验证凭证，已拒绝交回",
                            exit_code=EXIT_BLOCKED,
                        )
                    recover_expired_leases(self, verifier_sid)
                    decl_sha, _min_req = native_checks
                    with self.store.connect() as conn:
                        ensure_native_verify_table(conn)
                        active_pending = conn.execute(
                            "SELECT lease_id, worktree_sha256, config_sha256, state FROM native_verify_leases "
                            "WHERE task_id=? AND role=? AND attempt_no=? AND config_sha256=? "
                            "AND state IN ('preparing', 'pending', 'claimed') ORDER BY created_at DESC LIMIT 1",
                            (attempt["task_id"], attempt["role"], str(attempt["attempt_no"]), decl_sha),
                        ).fetchone()
                    if active_pending is not None:
                        raise DomainError(
                            "native_verify_pending",
                            "已封存工作树正在等待独立低权限验证器 TeamUpVerifier 完成核验",
                            exit_code=EXIT_BLOCKED,
                        )
                    exp_root: tuple[int, int] | None = None
                    if acl:
                        if (
                            self.source == "real"
                            and attempt.get("target_workspace_dev") is not None
                            and attempt.get("target_workspace_ino") is not None
                        ):
                            _, acl, exp_root = self._manual_worktree_acl(attempt)
                            if meta.get("readonly_mounts"):
                                with self.store.connect() as conn:
                                    previously_sealed = conn.execute(
                                        "SELECT 1 FROM native_verify_leases WHERE task_id=? AND role=? AND attempt_no=? "
                                        "AND config_sha256=? AND state='finished'",
                                        (attempt["task_id"], attempt["role"], attempt["attempt_no"], decl_sha),
                                    ).fetchone()
                                if previously_sealed:
                                    acl.expect_mounted = False
                            acl.seal(root, require_no_write_handles=True, expected_root=exp_root)
                            acl.verify(root, writable=False, expected_root=exp_root)
                        else:
                            acl.seal(root, require_no_write_handles=True)
                            if self.source == "real" and hasattr(acl, "verify"):
                                acl.verify(root, writable=False)
                        sealed_by_verifier_gate = True
                    if exp_root is None:
                        from .admin_auth import directory_physical_identity

                        ident_nv = directory_physical_identity(str(root))
                        exp_root = (int(ident_nv["dev"]), int(ident_nv["ino"]))
                    sealed_wt_sha = compute_worktree_content_sha256(root)
                    with self.store.connect() as conn:
                        finished_lease = get_finished_lease(
                            conn,
                            task_id=attempt["task_id"],
                            role=attempt["role"],
                            attempt_no=str(attempt["attempt_no"]),
                            worktree_sha256=sealed_wt_sha,
                            config_sha256=decl_sha,
                        )
                    if finished_lease is None:
                        decl_material = export_frozen_declarative_material(repo, meta["base"])
                        if decl_material is None:
                            raise VerifyHookError("verify_hook_config_invalid")
                        from .verifier_runner import validate_native_verify_material
                        from .verifier_sandbox import lease_package_sid

                        try:
                            validate_native_verify_material(decl_material)
                        except VerifyHookError as exc:
                            self._hold_manual_worktree(
                                attempt, reason_code=exc.code,
                                **({"mounts_already_detached": True} if sealed_by_verifier_gate and meta.get("readonly_mounts") else {}),
                            )
                            raise

                        if acl is None:
                            raise PermissionError("verifier_worktree_acl_unavailable")
                        if isinstance(getattr(acl, "readonly_mounts", None), dict) and acl.readonly_mounts:
                            decl_material = {**decl_material, "readonlyMounts": acl.readonly_mounts}

                        def grant_verifier(run_id):
                            acl.grant_read_only(root, verifier_sid, expected_root=exp_root,
                                                package_sid=lease_package_sid(run_id))

                        enqueue_pending_lease(
                            self, task_id=attempt["task_id"], role=attempt["role"],
                            attempt_no=str(attempt["attempt_no"]), worktree_root=str(root),
                            worktree_sha256=sealed_wt_sha, material=decl_material,
                            expected_root=exp_root, prepare_acl=grant_verifier,
                        )
                        raise DomainError(
                            "native_verify_pending",
                            "已封存工作树并入队等待 TeamUpVerifier 独立核验",
                            exit_code=EXIT_BLOCKED,
                        )
                    native_verify_lease = finished_lease
            if acl and not sealed_by_verifier_gate:
                if (
                    self.source == "real"
                    and attempt.get("target_workspace_dev") is not None
                    and attempt.get("target_workspace_ino") is not None
                ):
                    _, acl, frozen_root = self._manual_worktree_acl(attempt)
                    acl.seal(root, require_no_write_handles=True, expected_root=frozen_root)
                    acl.verify(root, writable=False, expected_root=frozen_root)
                else:
                    acl.seal(root, require_no_write_handles=True)
                    if self.source == "real" and hasattr(acl, "verify"):
                        acl.verify(root, writable=False)
            broker_receipt, paths_sha = "", ""
            if meta.get("execution_origin") == "headless_cli":
                from .headless_coordinator import pin_material

                broker_receipt, paths_sha = pin_material(attempt)
                if broker_receipt not in {path for path, _ in files}:
                    raise ValueError("headless handback must reference the broker receipt")
                try:
                    _hl_lease = json.loads(attempt.get("native_delivery_json") or "{}")
                except (ValueError, TypeError):
                    _hl_lease = {}
                if isinstance(_hl_lease, dict) and (
                    getattr(self, "source", "") == "real"
                    or "deadline" in _hl_lease
                    or "desktopSession" in _hl_lease
                ):
                    _raw_dl = _hl_lease.get("deadline")
                    if (
                        not isinstance(_raw_dl, (int, float))
                        or isinstance(_raw_dl, bool)
                        or not math.isfinite(float(_raw_dl))
                        or time.time() >= float(_raw_dl)
                    ):
                        raise DomainError(
                            "headless_result_overdue",
                            "无头执行租约已过期，拒绝固定工作树提交",
                            exit_code=EXIT_BLOCKED,
                        )
                    headless_lease_deadline = float(_raw_dl)

            hook_summary = None
            pending_commit = ""

            def verify(commit: str, changed: list[str]) -> None:
                nonlocal hook_summary, pending_commit
                pending_commit = commit
                if headless_lease_deadline is not None and time.time() >= headless_lease_deadline:
                    raise DomainError(
                        "headless_result_overdue",
                        "无头执行租约在提交核验阶段已过期",
                        exit_code=EXIT_BLOCKED,
                    )
                if broker_receipt and (broker_receipt not in changed or
                                       digest(sorted(set(changed) - {broker_receipt})) != paths_sha):
                    raise ValueError("fixed commit does not match the headless job diff")
                self._check_exclusive_paths(
                    attempt["task_id"],
                    attempt["role"],
                    [{"path": str(root / path)} for path in changed],
                    str(root),
                    protected_exact_paths=self._protected_headless_artifact_paths(attempt, str(root)),
                )
                for rel, expected in files:
                    if not expected or pinned_file_sha256(repo, commit, rel) != expected:
                        raise ValueError("固定提交的文件字节与已核验工件或证据不一致")
                if self._production_mode and self._shared_ledger_test:
                    hook_summary = verify_handback(repo, meta["base"], commit,
                                                   [path for path in changed if path != broker_receipt])
                    _decl_mono = (
                        time.monotonic() + max(0.0, headless_lease_deadline - time.time())
                        if headless_lease_deadline is not None
                        else None
                    )
                    if headless_lease_deadline is not None and time.time() >= headless_lease_deadline:
                        raise DomainError(
                            "headless_result_overdue",
                            "无头执行租约在声明式验算前已过期",
                            exit_code=EXIT_BLOCKED,
                        )
                    decl_info = None
                    if meta.get("execution_origin") == "headless_cli" and native_verify_lease is None:
                        lease = worker_lease if self._production_mode else {}
                        decl_info = merge_verify_material_info(
                            declarative_config_info(repo, meta["base"], deadline_mono=_decl_mono),
                            lease.get("poolVerifyCommands"), lease.get("poolVerifyPythonPath"),
                        )
                    if decl_info is not None:
                        decl_sha, min_required = decl_info
                        res = lease.get("result") if isinstance(lease, dict) and isinstance(lease.get("result"), dict) else {}
                        passed_cnt = res.get("verifyPassedCount")
                        req_passed = res.get("verifyRequiredPassed")
                        run_id = res.get("verifyRunId")
                        wt_sha = res.get("verifyWorktreeSha256")
                        if headless_lease_deadline is not None:
                            _rem_hash = headless_lease_deadline - time.time()
                            if _rem_hash <= 0.0:
                                raise DomainError(
                                    "headless_result_overdue",
                                    "封存验算期间无头租约已过期",
                                    exit_code=EXIT_BLOCKED,
                                )
                            _hash_mono = time.monotonic() + _rem_hash
                        else:
                            _hash_mono = None
                        actual_wt_sha = compute_worktree_content_sha256(
                            root,
                            exclude_rel={broker_receipt} if broker_receipt else None,
                            deadline_mono=_hash_mono,
                            deadline_epoch=headless_lease_deadline,
                        )
                        if headless_lease_deadline is not None and time.time() >= headless_lease_deadline:
                            raise DomainError(
                                "headless_result_overdue",
                                "封存验算完成后无头租约已跨过截止点",
                                exit_code=EXIT_BLOCKED,
                            )
                        if (res.get("verifyConfigSha256") != decl_sha
                                or run_id != lease.get("run")
                                or not isinstance(wt_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", wt_sha)
                                or wt_sha != actual_wt_sha
                                or type(req_passed) is not int or req_passed != min_required
                                or type(passed_cnt) is not int or passed_cnt < min_required):
                            raise VerifyHookError("verify_hook_failed")
                        hook_summary = {
                            **(hook_summary or {}),
                            "declarativeState": "passed",
                            "declarativeChecked": passed_cnt,
                            "declarativeRequiredChecked": req_passed,
                            "declarativeConfigSha256": decl_sha,
                            "declarativeRunId": run_id,
                            "declarativeWorktreeSha256": wt_sha,
                            "declarativeAttestation": "authorized_medium_il_runner_bound",
                        }
                    elif native_verify_lease is not None:
                        from .verifier_sandbox import lease_package_sid

                        nv_res = json.loads(native_verify_lease["result_json"])
                        if nv_res.get("sandboxSid") != lease_package_sid(native_verify_lease["run_id"]):
                            raise VerifyHookError("verify_hook_failed")
                        actual_wt_sha = compute_worktree_content_sha256(
                            root, exclude_rel={broker_receipt} if broker_receipt else None,
                            deadline_mono=_decl_mono, deadline_epoch=headless_lease_deadline,
                        )
                        if actual_wt_sha != native_verify_lease["worktree_sha256"]:
                            raise VerifyHookError("verify_hook_failed")
                        hook_summary = {
                            **(hook_summary or {}),
                            "declarativeState": "passed",
                            "declarativeChecked": int(nv_res.get("verifyPassedCount") or 0),
                            "declarativeRequiredChecked": int(nv_res.get("verifyRequiredPassed") or 0),
                            "declarativeConfigSha256": native_verify_lease["config_sha256"],
                            "declarativeRunId": native_verify_lease["run_id"],
                            "declarativeWorktreeSha256": native_verify_lease["worktree_sha256"],
                            "declarativeAttestation": "independent_low_priv_verifier_bound",
                        }

            def _before_ref() -> None:
                if headless_lease_deadline is not None and time.time() >= headless_lease_deadline:
                    raise DomainError(
                        "headless_result_overdue",
                        "无头执行租约在更新分支引用前已过期",
                        exit_code=EXIT_BLOCKED,
                    )
                if native_verify_lease is not None:
                    reserve_pin(self, native_verify_lease, pending_commit)

            commit = pin_worktree(
                repo,
                root,
                meta["branch"],
                meta["base"],
                verify=verify,
                broker_receipt=broker_receipt,
                before_ref_update=_before_ref if (headless_lease_deadline is not None or native_verify_lease is not None) else None,
            )
            if headless_lease_deadline is not None and time.time() >= headless_lease_deadline:
                self._reconcile_uncommitted_headless_worktree(attempt, expected_commit=commit)
                raise DomainError(
                    "headless_result_overdue",
                    "工作树固定提交完成后无头租约已过期",
                    exit_code=EXIT_BLOCKED,
                )
            return {**meta, "commit": commit, **({"verificationHooks": hook_summary} if hook_summary else {})}
        except VerifyHookError as exc:
            task_id, role = attempt["task_id"], attempt["role"]
            if headless_lease_deadline is not None and exc.code == "verify_hook_timeout" and time.time() >= headless_lease_deadline:
                try:
                    self._record("handback.verify_hook_blocked",
                                 rows={"branches": self._branch_put(task_id, role, status="blocked", blocker="headless_result_overdue")},
                                 task_id=task_id, role=role, actor=self.control_role, consume_proof=False, check_op_guard=False)
                except (DomainError, sqlite3.Error):
                    pass
                raise DomainError("headless_result_overdue", "无头执行租约在封存验算期间超时，工作树保留待核", exit_code=EXIT_BLOCKED) from None
            try:
                self._record("handback.verify_hook_blocked",
                             rows={"branches": self._branch_put(task_id, role, status="blocked", blocker=exc.code)},
                             task_id=task_id, role=role, actor=self.control_role, consume_proof=False, check_op_guard=False)
            except (DomainError, sqlite3.Error):
                pass
            raise DomainError(exc.code, "项目验证钩子未通过，工作树保留待核", exit_code=EXIT_BLOCKED) from None
        except (OSError, ValueError) as exc:
            raise DomainError("worktree_pin_blocked", str(exc), exit_code=EXIT_BLOCKED) from exc

    def _assert_pinned_worktree(self, attempt: dict[str, Any], receipt: dict[str, Any]) -> None:
        meta = self._worktree_validate(attempt, pinned=True)
        if not meta.get("commit") or json.loads(receipt["refs"]).get("worktree") != meta:
            raise DomainError("worktree_receipt_mismatch", "终验回执与固定工作树提交不一致", exit_code=EXIT_BLOCKED)

    @_state_locked
    @_serialized
    def dispatch(self, *, task_id: str, roles: Iterable[str] | None = None,
                 observed_candidate: dict[str, str] | None = None,
                 actor: str | None = None,
                 isolated_retry: dict[str, Any] | None = None) -> dict[str, Any]:
        actor = self._resolve_controller_actor(actor, "派发", task_id=task_id)
        task = self.task(task_id)
        if self._shared_ledger_test:
            self._require_six_host_plan(
                self.plan(task_id), lead_role=self._committed_lead(task_id),
                allow_pool_solo=self._committed_pool(task_id),
                allow_subset=self._production_mode,
                allow_codex_solo='codex' in getattr(self, '_headless_runner_roles', ()),
                allow_zcode=self._zcode_registered(),
            )
        participants = self.participants(task_id)
        role_list = list(roles) if roles is not None else participants
        if not role_list:
            raise DomainError("bad_roles", "roles 不能为空", exit_code=EXIT_USAGE)
        if len(set(role_list)) != len(role_list):
            raise DomainError("bad_roles", "roles 不能重复", exit_code=EXIT_USAGE)
        unknown_roles = [role for role in role_list if role not in participants]
        if unknown_roles:
            raise DomainError("bad_role", f"未知参与者：{','.join(unknown_roles)}", exit_code=EXIT_USAGE)
        if self._production_mode and self._shared_ledger_test and any(
                self.branch(task_id, role).get('write_scope') == 'scope:readonly' for role in role_list):
            raise DomainError('worktree_role_read_only', '只读审查职责不可领取写权', exit_code=EXIT_BLOCKED)
        if isolated_retry is not None:
            if len(role_list) != 1:
                raise DomainError("worktree_retry_role", "独立重试必须且只能指定一个角色", exit_code=EXIT_USAGE)
            return self._dispatch_in_worktree(task, role_list[0], isolated_retry, actor)
        if self._cancel_locked(task) or task["status"] in TERMINAL_TASK_STATES:
            raise DomainError("task_closed", "任务处于暂停/取消/结束状态，拒绝派工",
                              exit_code=EXIT_BLOCKED)
        if not self._plan_confirmed(task_id):
            raise DomainError("plan_unconfirmed", "任务计划尚未确认，禁止派工（请先执行 confirm-plan）",
                              exit_code=EXIT_BLOCKED)
        seen_identities: set[tuple[str, str]] = set()
        for entry in self.plan(task_id):
            bound = self.binding(entry["session"]) or {}
            if not bound.get("host") or not bound.get("session_id"):
                continue
            ident = canonical_identity(bound["host"], bound["session_id"])
            if ident in seen_identities:
                raise DomainError("bad_plan", "派工单两条分支指向同一宿主/会话身份",
                                  exit_code=EXIT_USAGE)
            seen_identities.add(ident)
        candidate = json.loads(task["candidate_json"]) if task["candidate_json"] else {}
        outcomes: list[dict[str, Any]] = []
        blocked: list[str] = []
        for role in role_list:
            branch = self.branch(task_id, role)
            current = int(branch["current_attempt"] or 0)
            if branch["status"] in ("delivering", "queued", "running"):
                outcomes.append({"role": role, "ok": False, "code": "already_dispatched",
                                 "error": f"当前尝试 a{current} 仍在进行"})
                blocked.append(role)
                continue
            if branch["status"] in ("handed_back", "reviewed", "cancelled"):
                outcomes.append({"role": role, "ok": False, "code": "branch_state_not_dispatchable",
                                 "error": f"分支状态 {branch['status']}，需先评审/取消后才能重开"})
                blocked.append(role)
                continue
            if current >= MAX_ATTEMPTS_PER_BRANCH:
                outcomes.append({"role": role, "ok": False, "code": "attempts_exhausted",
                                 "error": f"已达最大尝试次数 {MAX_ATTEMPTS_PER_BRANCH}"})
                blocked.append(role)
                continue
            if current > 0:
                prev = self.attempt(task_id, role, current)
                if prev["state"] == "timed_out" and (prev["stop_state"] != "confirmed"
                                                     or prev["children_stop_state"] != "confirmed"):
                    outcomes.append({"role": role, "ok": False, "code": "stop_unconfirmed",
                                     "error": f"上一轮 a{current} 超时停写/子任务未确认，拒绝开新尝试"})
                    blocked.append(role)
                    continue
                if prev["state"] == "stopped" and prev["children_stop_state"] != "confirmed":
                    outcomes.append({"role": role, "ok": False, "code": "stop_unconfirmed",
                                     "error": f"上一轮 a{current} 子任务停写未确认，拒绝开新尝试"})
                    blocked.append(role)
                    continue
                if prev["state"] in ("delivering", "queued", "delivered",
                                         "unknown", "needs_verification"):
                    outcomes.append({"role": role, "ok": False, "code": "previous_active",
                                     "error": f"上一轮 a{current} 状态 {prev['state']}，不可重派"})
                    blocked.append(role)
                    continue
                if prev["state"] == "failed" and prev["write_state"] != "not_delivered":
                    outcomes.append({"role": role, "ok": False, "code": "stop_unconfirmed",
                                     "error": f"上一轮 a{current} 未确认停写，拒绝开新尝试"})
                    blocked.append(role)
                    continue
                if prev["state"] == "claimed":
                    outcomes.append({"role": role, "ok": False, "code": "stop_unconfirmed",
                                     "error": f"上一轮 a{current} 仍处于 claimed 活跃写权状态，拒绝开新尝试"})
                    blocked.append(role)
                    continue
                if (prev.get("write_state") == "writing"
                        and (prev.get("stop_state") != "confirmed"
                             or prev.get("children_stop_state") != "confirmed")):
                    outcomes.append({"role": role, "ok": False, "code": "stop_unconfirmed",
                                     "error": f"上一轮 a{current} 仍持 writing 写锁且未确认停写，拒绝开新尝试"})
                    blocked.append(role)
                    continue
            # 检查本分支全部历史尝试：禁止在任何历史尝试仍持未确认 writing 写锁时开新尝试
            unclosed_hist = [
                a for a in self.store.rows("attempts", task_id=task_id, role=role)
                if a.get("write_state") == "writing"
                and (a.get("stop_state") != "confirmed" or a.get("children_stop_state") != "confirmed")
            ]
            if unclosed_hist:
                outcomes.append({"role": role, "ok": False, "code": "stop_unconfirmed",
                                 "error": f"历史尝试 a{unclosed_hist[-1]['attempt_no']} 仍持 writing 写锁，拒绝开新尝试"})
                blocked.append(role)
                continue
            # 新尝试前归档旧消息：旧消息/旧回执只能留档，不能用于新轮次。
            for message in self.store.rows("messages", task_id=task_id):
                if message["to_role"] != role:
                    continue
                if message["state"] in ("queued", "delivering", "unknown", "delivered"):
                    archived = dict(message)
                    archived.update(state="archived", detail=f"新尝试 a{current + 1} 前归档",
                                    updated_at=utcnow())
                    self._record("message.archived", rows={"messages": archived},
                                 task_id=task_id, role=role, actor=actor or self.control_role)
            step_context = self._shared_pilot_step_context or {}
            local_summary = (self._shared_ledger_test and step_context.get('action') == 'dispatch'
                             and step_context.get('task_id') == task_id and step_context.get('role') == role
                             and 'summary_root' in step_context)
            if local_summary:
                binding, session_key, harness = self.binding(role), role, role
                code, msg = self._controller_binding_problem(role)
                gaps = [msg] if code else []
            else:
                binding, gaps, session_key, harness = self._binding_problem(task_id, role)
            if gaps:
                row = self._branch_put(task_id, role, status="blocked", blocker="；".join(gaps))
                self._record("branch.blocked", rows={"branches": row}, task_id=task_id, role=role, actor=actor or self.control_role)
                outcomes.append({"role": role, "ok": False, "code": "binding_blocked",
                                 "error": "宿主入口证据不足", "gaps": gaps})
                blocked.append(role)
                continue
            if candidate:
                mismatches = candidate_mismatches(candidate, observed_candidate or {})
                if not observed_candidate:
                    mismatches = ["缺少开工候选核对证据（commit/exe_sha256/asar_sha256）"]
                if mismatches:
                    row = self._branch_put(task_id, role, status="blocked",
                                           blocker="候选核对失败：" + "；".join(mismatches))
                    self._record("branch.blocked", rows={"branches": row}, task_id=task_id, role=role, actor=actor or self.control_role)
                    outcomes.append({"role": role, "ok": False, "code": "candidate_mismatch",
                                     "error": "冻结候选核对失败", "gaps": mismatches})
                    blocked.append(role)
                    continue
            attempt_no = current + 1
            if self.store.row("attempts", task_id=task_id, role=role, attempt_no=str(attempt_no)):
                raise DomainError("worktree_reservation_conflict", "下一尝试号已预留，拒绝覆盖", exit_code=EXIT_BLOCKED)
            dispatch_id = f"{task_id}/{role}/a{attempt_no}"
            formal_delivery_id = f"DEL-{digest({'dispatch': dispatch_id})[:24]}"
            now = utcnow()
            target_ws = str(binding.get("workspace") or "")
            if local_summary:
                target_ws = step_context['summary_root']
            try:
                ws_phys = self._require_workspace_physical_identity(target_ws)
            except DomainError as exc:
                outcomes.append({"role": role, "ok": False, "code": exc.code, "error": str(exc)})
                blocked.append(role)
                continue
            plan_entries_live = self.plan(task_id)
            try:
                self._validate_physical_exclusive_overlaps(
                    plan_entries_live, task_id=task_id, require_verified_workspace=True
                )
            except DomainError as exc:
                outcomes.append({"role": role, "ok": False, "code": exc.code, "error": str(exc)})
                blocked.append(role)
                continue
            ws_locks = self._unconfirmed_write_locks(
                workspace=target_ws, exclude_task_id=task_id, same_task_role=role
            )
            if ws_locks:
                outcomes.append({"role": role, "ok": False, "code": "stop_unconfirmed",
                                 "error": f"存在未确认停写写锁（{', '.join(ws_locks[:3])}），拒绝派工"})
                blocked.append(role)
                continue
            attempt_row = {
                "task_id": task_id, "role": role, "attempt_no": str(attempt_no),
                "dispatch_id": dispatch_id, "state": "delivering", "detail": "",
                "target_host": binding["host"], "target_session_id": binding["session_id"],
                "target_workspace": target_ws,
                "target_workspace_real": str(ws_phys.get("realPath") or "") if ws_phys.get("ok") else "",
                "target_workspace_dev": str(ws_phys.get("device") or "") if ws_phys.get("ok") else "",
                "target_workspace_ino": str(ws_phys.get("inode") or "") if ws_phys.get("ok") else "",
                "binding_generation": binding.get("generation") or "0",
                "stop_state": "", "children_stop_state": "", "write_state": "unknown",
                "delivery_id": formal_delivery_id, "receipt_id": "", "run_no": "",
                "created_at": now, "updated_at": now,
            }
            branch_row = self._branch_put(task_id, role, status="delivering",
                                          current_attempt=str(attempt_no), blocker="")
            expected_gen = str(binding.get("generation") or "0")

            def _assert_dispatch_tx(conn: sqlite3.Connection) -> None:
                self._ensure_control_tables(conn)
                got = conn.execute(
                    "SELECT confirmed FROM plan_confirmations WHERE task_id = ?", (task_id,),
                ).fetchone()
                if got is not None and not bool(got[0]):
                    raise DomainError("plan_unconfirmed", "事务提交前检测到任务计划尚未确认，禁止派工",
                                      exit_code=EXIT_BLOCKED)
                self._assert_binding_active_in_tx(conn, session_key, expected_gen)
                ws_phys_tx = self._require_workspace_physical_identity(target_ws)
                if attempt_row["target_workspace_real"] and ws_phys_tx.get("ok"):
                    if (os.path.normcase(str(ws_phys_tx.get("realPath") or "")) != os.path.normcase(attempt_row["target_workspace_real"])
                            or (attempt_row["target_workspace_dev"] and str(ws_phys_tx.get("device") or "") != attempt_row["target_workspace_dev"])
                            or (attempt_row["target_workspace_ino"] and str(ws_phys_tx.get("inode") or "") != attempt_row["target_workspace_ino"])):
                        raise DomainError(
                            "workspace_physical_identity_unverified",
                            "事务提交前检测到目标工作区物理身份发生漂移，禁止派工",
                            exit_code=EXIT_BLOCKED,
                        )
                self._validate_physical_exclusive_overlaps(
                    plan_entries_live, task_id=task_id, require_verified_workspace=True, conn=conn
                )
                locks_tx = self._unconfirmed_write_locks(
                    workspace=target_ws, exclude_task_id=task_id, same_task_role=role, conn_override=conn
                )
                if locks_tx:
                    raise DomainError("stop_unconfirmed",
                                      f"事务提交前检测到未确认停写写锁（{', '.join(locks_tx[:3])}），禁止派工",
                                      exit_code=EXIT_BLOCKED)

            if local_summary:
                # Only the coordinator writes the summary. No desktop delivery or worker claim exists.
                from . import shared_pilot_steps
                attempt_row.update(state='delivered', write_state='not_delivered',
                                   detail='coordinator_aggregate', delivery_id='')
                branch_row.update(status='running')
                def reserve_summary(conn):
                    _assert_dispatch_tx(conn)
                    if step_context.get('step_id') and step_context.get('args_sha256'):
                        shared_pilot_steps.finish(conn, step_id=step_context['step_id'],
                                                  fingerprint=step_context['args_sha256'], state='committed',
                                                  result={'ok': True, 'action': 'dispatch', 'role': role,
                                                          'taskId': task_id, 'phase': 'coordinator_aggregate'})
                self._record("attempt.created", rows={"attempts": attempt_row, "branches": branch_row},
                             task_id=task_id, role=role, actor=actor, check_controller=True, extra_tx=reserve_summary)
                outcomes.append({'ok': True, 'role': role, 'attempt': attempt_no, 'code': 'coordinator_aggregate'})
                continue
            try:
                self._record("attempt.created", rows={"attempts": attempt_row, "branches": branch_row},
                             task_id=task_id, role=role, actor=actor or self.control_role,
                             check_controller=True, extra_tx=_assert_dispatch_tx)
            except DomainError as exc:
                if exc.code in ("exclusive_path_overlap", "exclusive_path_unverified",
                                "workspace_physical_identity_unverified",
                                "stop_unconfirmed", "mcp_binding_revoked", "mcp_binding_stale",
                                "mcp_binding_expired", "mcp_binding_missing"):
                    outcomes.append({"role": role, "ok": False, "code": exc.code, "error": str(exc)})
                    blocked.append(role)
                    continue
                raise
            envelope = {
                "task_id": task_id, "role": role, "attempt_no": attempt_no,
                "dispatch_id": dispatch_id, "delivery_id": formal_delivery_id,
                "title": branch["title"],
                "harness": harness, "session_key": session_key,
                "host": binding["host"], "session_id": binding["session_id"],
                "account": binding.get("account", ""), "workspace": target_ws,
                "host_version": binding.get("host_version", ""),
                "transport": binding.get("transport", "synthetic"),
                "capabilities": json.loads(binding.get("capabilities_json") or "[]"),
                "kind": "dispatch", "task_title": task["title"], "scope": task["scope"],
                "task_role": branch.get("task_role", ""),
                "write_scope": branch.get("write_scope", ""),
                "candidate": candidate, "binding_verified": binding["verified"],
                "source": self.source,
            }
            self._check_pending_op_guard_now()
            result = self.adapters.deliver(harness, session_key, envelope)
            attempt_row, branch_row = self._apply_delivery(task_id, role, attempt_no, result, actor)
            outcome_ok = (attempt_row["state"] in ("delivered", "queued")
                          and branch_row["status"] in ("running", "queued"))
            result_state = str(result.get("state") or "")
            code = result_state if result_state in ("blocked", "failed") else attempt_row["state"]
            outcomes.append({"role": role, "ok": outcome_ok,
                             "code": code if not outcome_ok else result.get("state"),
                             "attempt": attempt_no,
                             "detail": attempt_row.get("detail") or result.get("detail", ""),
                             "branch_status": branch_row["status"]})
        any_attempted = any("attempt" in o for o in outcomes)
        any_branch_blocked = any(b["status"] == "blocked" for b in self.store.rows("branches", task_id=task_id))
        if any_attempted or any_branch_blocked:
            next_status = "blocked" if any_branch_blocked else "dispatched"
            if task["status"] == "cancel_requested":
                next_status = "cancel_requested"  # 取消请求是冻结点，不被派工覆盖
            task_row = self._task_put(task_id, status=next_status)
            self._record("task.dispatched", rows={"tasks": task_row}, task_id=task_id, actor=actor or self.control_role,
                         check_controller=True)
        ok = bool(outcomes) and all(bool(o.get("ok")) for o in outcomes)
        failed_roles = [o["role"] for o in outcomes if not o.get("ok")]
        return {"ok": ok, "task_id": task_id, "outcomes": outcomes, "blocked": failed_roles}

    def _apply_delivery(self, task_id: str, role: str, attempt_no: int,
                        result: dict[str, Any], actor: str,
                        from_poll: bool = False, extra_tx: Any = None) -> tuple[dict[str, Any], dict[str, Any]]:
        state = str(result.get("state") or "failed")
        reported_delivery_id = str(result.get("delivery_id") or "")
        attempt = self.attempt(task_id, role, attempt_no)
        frozen_delivery_id = str(attempt.get("delivery_id") or "")
        delivery_id = reported_delivery_id or frozen_delivery_id
        branch = self.branch(task_id, role)
        if state == "delivered":
            receipt_ok = self._receipt_matches(attempt, result.get("receipt"), delivery_id)
            if not reported_delivery_id or reported_delivery_id != frozen_delivery_id:
                attempt.update(state="needs_verification",
                               delivery_id=frozen_delivery_id,
                               detail="适配器未回显正式 delivery_id，保持待核可只读核验",
                               write_state="unknown", updated_at=utcnow())
                branch.update(status="blocked", blocker="送达回执待核：缺少正式 delivery_id",
                              updated_at=utcnow())
            elif not receipt_ok:
                attempt.update(state="needs_verification", delivery_id=frozen_delivery_id,
                               detail="送达回执与冻结宿主/会话或 delivery_id 不匹配，需只读核验",
                               write_state="unknown", updated_at=utcnow())
                branch.update(status="blocked", blocker="送达回执待核：归属不匹配",
                              updated_at=utcnow())
            else:
                attempt.update(state="delivered", detail=str(result.get("detail") or ""),
                               delivery_id=delivery_id, write_state="writing", updated_at=utcnow())
                branch.update(status="running", blocker="", updated_at=utcnow())
        elif state in ("queued", "unsure"):
            attempt.update(state="queued", detail=str(result.get("detail") or "宿主忙，已排队"),
                           delivery_id=frozen_delivery_id, updated_at=utcnow())
            branch.update(status="queued", updated_at=utcnow())
        elif state == "unknown":
            attempt.update(state="unknown", detail=str(result.get("detail") or "投递结果未知"),
                           delivery_id=frozen_delivery_id, write_state="unknown", updated_at=utcnow())
            branch.update(status="blocked", blocker="投递结果未知，需读回原会话核实", updated_at=utcnow())
        else:
            detail = str(result.get("detail") or result.get("state") or "投递结果未知")
            if from_poll:
                attempt.update(state="unknown", detail=f"排队后状态未知：{detail}",
                               delivery_id=frozen_delivery_id, write_state="unknown",
                               updated_at=utcnow())
                branch.update(status="blocked",
                              blocker="排队后状态未知，必须读回核实", updated_at=utcnow())
            elif str(result.get("state") or "") in ("failed", "blocked"):
                attempt.update(state="failed", detail=detail, delivery_id=delivery_id,
                               write_state="not_delivered", updated_at=utcnow())
                branch.update(status="blocked", blocker=f"投递失败：{detail}", updated_at=utcnow())
            else:
                attempt.update(state="unknown", detail=f"投递结果未知：{detail}",
                               delivery_id=frozen_delivery_id, write_state="unknown",
                               updated_at=utcnow())
                branch.update(status="blocked",
                              blocker="投递结果未知，必须读回核实", updated_at=utcnow())
        tx_guard = extra_tx
        step_ctx = getattr(self, "_shared_pilot_step_context", None)
        if (isinstance(step_ctx, dict) and step_ctx.get("action") == "dispatch"
                and step_ctx.get("task_id") == task_id and step_ctx.get("role") == role
                and step_ctx.get("step_id") and step_ctx.get("args_sha256")):
            from . import shared_pilot_steps as _steps

            prior_guard = extra_tx
            step_id_ctx = str(step_ctx["step_id"])
            fp_ctx = str(step_ctx["args_sha256"])

            def _with_dispatch_step_tx(conn: sqlite3.Connection) -> None:
                if prior_guard is not None:
                    prior_guard(conn)
                row = conn.execute(
                    "SELECT state FROM shared_pilot_steps WHERE step_id=? AND task_id=? AND action='dispatch'",
                    (step_id_ctx, task_id),
                ).fetchone()
                if not row or row[0] != "unknown":
                    return
                att_state = str(attempt.get("state") or "")
                if att_state == "delivered":
                    step_safe = {
                        "ok": True,
                        "taskId": task_id,
                        "action": "dispatch",
                        "role": role,
                        "phase": "awaiting_readback",
                        "wakeConfirmed": False,
                        "claimConfirmed": False,
                        "attempt": int(attempt_no),
                    }
                    if attempt.get("delivery_id"):
                        step_safe["deliveryIdSha256"] = hashlib.sha256(str(attempt["delivery_id"]).encode()).hexdigest()
                    _steps.finish(conn, step_id=step_id_ctx, fingerprint=fp_ctx, state="committed", result=step_safe)
                elif att_state in ("unknown", "needs_verification", "queued"):
                    _steps.note_unknown(
                        conn, step_id=step_id_ctx, fingerprint=fp_ctx,
                        result={"ok": False, "taskId": task_id, "action": "dispatch", "role": role,
                                "phase": "unknown", "code": att_state, "attempt": int(attempt_no)},
                    )

            tx_guard = _with_dispatch_step_tx
        self._record("attempt.delivery", rows={"attempts": attempt, "branches": branch},
                     task_id=task_id, role=role, actor=actor or self.control_role, extra_tx=tx_guard)
        return attempt, branch

    @_state_locked
    @_serialized
    def poll(self, task_id: str | None = None) -> dict[str, Any]:
        tasks = [self.task(task_id)] if task_id else self.store.rows("tasks")
        advanced: list[dict[str, Any]] = []
        for task in tasks:
            if self._cancel_locked(task):
                continue
            for branch in self.store.rows("branches", task_id=task["task_id"]):
                if branch["status"] != "queued":
                    continue
                attempt = self.attempt(task["task_id"], branch["role"], int(branch["current_attempt"]))
                ws_poll = str(attempt.get("target_workspace") or (self.binding(branch.get("session_key") or branch["role"]) or {}).get("workspace") or "")
                # 轮询推进 queued 尝试为 writing 前，同样须遵守物理身份、同/跨任务未确认写锁与物理独占目录约束
                try:
                    self._assert_frozen_workspace_identity(attempt, ws_poll)
                except DomainError:
                    continue
                isolated = json.loads(attempt.get("worktree_json") or "{}")
                if isolated:
                    # No second upstream delivery on an isolated attempt. Only verify the original ID.
                    continue
                if self._unconfirmed_write_locks(
                    workspace=ws_poll, exclude_task_id=task["task_id"], same_task_role=branch["role"]
                ):
                    continue
                try:
                    self._validate_physical_exclusive_overlaps(
                        self.plan(task["task_id"]), task_id=task["task_id"],
                    )
                except DomainError:
                    continue
                candidate = json.loads(task["candidate_json"]) if task["candidate_json"] else {}
                harness = branch.get("harness") or branch["role"]
                session_key = branch.get("session_key") or branch["role"]
                binding = self.binding(session_key) or {}
                envelope = {
                    "task_id": task["task_id"], "role": branch["role"],
                    "attempt_no": int(attempt["attempt_no"]),
                    "dispatch_id": attempt["dispatch_id"],
                    "delivery_id": str(attempt.get("delivery_id") or ""),
                    "host": attempt["target_host"], "session_id": attempt["target_session_id"],
                    "account": binding.get("account", ""), "workspace": ws_poll,
                    "harness": harness, "session_key": session_key,
                    "kind": "dispatch", "task_title": task["title"], "scope": task["scope"],
                    "candidate": candidate, "source": self.source,
                }
                guard = self._delivery_destination_guard(
                    task["task_id"], branch["role"], int(attempt["attempt_no"]), binding,
                    attempt["target_host"], attempt["target_session_id"],
                )
                self._check_delivery_destination_now(guard)
                result = self.adapters.poll(harness, session_key, envelope)
                if result.get("state") == "delivered":
                    try:
                        self._assert_frozen_workspace_identity(attempt, ws_poll)
                    except DomainError:
                        continue
                if result.get("state") in ("delivered", "queued", "unknown", "blocked", "failed"):
                    final_attempt, _ = self._apply_delivery(
                        task["task_id"], branch["role"], int(attempt["attempt_no"]),
                        result, "system", from_poll=True, extra_tx=guard)
                    advanced.append({"task_id": task["task_id"], "role": branch["role"],
                                     "state": final_attempt["state"]})
            # 排队中的消息同样需要推进，否则会永久停在 queued。
            for message in self.store.rows("messages", task_id=task["task_id"]):
                if message["state"] != "queued":
                    continue
                if self._cancel_locked(task):
                    continue
                to_role = message["to_role"]
                branch = self.branch(task["task_id"], to_role)
                if branch["status"] not in ("running", "queued"):
                    continue
                binding = self.binding(branch.get("session_key") or to_role) or {}
                harness = branch.get("harness") or to_role
                session_key = branch.get("session_key") or to_role
                envelope = {"task_id": task["task_id"], "role": to_role,
                            "attempt_no": int(message["attempt_no"]),
                            "dispatch_id": f"{task['task_id']}/{to_role}/a{message['attempt_no']}",
                            "kind": "message", "msg_id": message["msg_id"],
                            "delivery_id": message["delivery_id"],
                            "from_role": message["from_role"], "body": message["body"],
                            "refs": json.loads(message["refs"] or "[]"),
                            "host": message["target_host"],
                            "session_id": message["target_session_id"],
                            "harness": harness, "session_key": session_key,
                            "account": binding.get("account", ""),
                            "workspace": binding.get("workspace", ""),
                            "binding_verified": binding.get("verified", "0"),
                            "source": self.source}
                guard = self._delivery_destination_guard(
                    task["task_id"], to_role, int(message["attempt_no"]), binding,
                    message["target_host"], message["target_session_id"],
                    frozen_scope=message.get("to_scope") or "",
                )
                self._check_delivery_destination_now(guard)
                result = self.adapters.poll(harness, session_key, envelope)
                if result.get("state") in ("delivered", "blocked", "failed", "unknown"):
                    updated = self._apply_message_delivery(task_id=task["task_id"], message=message,
                                                           result=result, actor="system", extra_tx=guard)
                    advanced.append({"task_id": task["task_id"], "role": to_role,
                                     "kind": "message", "msg_id": message["msg_id"],
                                     "state": updated["state"]})
        return {"ok": True, "advanced": advanced}

    def _cancel_locked(self, task: dict[str, Any]) -> bool:
        if (task.get("status") in ("cancel_requested", "cancelled", "paused", "pool_closed")
                or task.get("cancel_state") in ("requested", "confirmed")):
            return True
        try:
            branches = self.store.rows("branches", task_id=task["task_id"])
        except (KeyError, TypeError):
            return False
        return any(self.branch_pause_reason(branch) for branch in branches)

    def branch_pause_reason(self, branch: dict[str, Any]) -> str:
        blocker = str(branch.get("blocker") or "")
        if branch.get("pause_state") == "pending":
            return str(branch.get("pause_reason") or blocker or "缺少原生停写证据")
        if branch.get("status") != "blocked":
            return ""
        if "已暂停派工" in blocker:
            return blocker
        # Before durable pause markers existed, a timeout only blocked its own branch.
        attempt = self.store.row("attempts", task_id=branch["task_id"], role=branch["role"],
                                 attempt_no=str(branch.get("current_attempt") or "0"))
        if attempt and attempt["state"] == "timed_out" and attempt["stop_state"] != "confirmed":
            return blocker or "旧轮次已超时，停写仍待核验"
        return ""

    def _task_status_after(self, task_id: str, status: str) -> dict[str, Any]:
        task = self.task(task_id)
        if self._cancel_locked(task):
            return task
        return self._task_put(task_id, status=status)

    def _receipt_matches(self, attempt: dict[str, Any], receipt: Any,
                         delivery_id: str = "") -> bool:
        if not isinstance(receipt, dict):
            return False
        expected = delivery_id or str(attempt.get("delivery_id") or "")
        if not expected:
            return False  # 没有正式 delivery_id 就是待核，不得用内部 dispatch_id 自证
        if attempt.get("worktree_json") and self.source == "real" and receipt.get("execution_workspace") != attempt["target_workspace"]:
            return False
        return (str(receipt.get("delivery_id") or "") == expected
                and str(receipt.get("host") or "") == str(attempt["target_host"] or "")
                and str(receipt.get("session_id") or "")
                == str(attempt["target_session_id"] or ""))

    @staticmethod
    def _long_path(path: Path) -> Path:
        """把 Windows 8.3 短路径展开为长路径，避免同一授权根因写法不同被误拒。"""
        text = str(path)
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            if ctypes.windll.kernel32.GetLongPathNameW(text, buffer, 32768):
                return Path(buffer.value)
        except (AttributeError, OSError):
            pass
        return path

    def _approved_roots(self) -> list[Path]:
        base = self._long_path(self.store.root.parent)
        project = self._long_path(Path(__file__).resolve().parents[2])
        items = [base, project]
        if self.source == "synthetic":
            items.append(self._long_path(Path(tempfile.gettempdir())))
        roots: list[Path] = []
        for item in items:
            roots.append(item)
            roots.append(item.resolve())
        return roots

    def _resolve_authorized_path(self, value: str,
                                 roots_override: Iterable[str] | None = None) -> tuple[Path | None, str]:
        raw = str(value or "").strip()
        if not raw:
            return None, "路径为空"
        if roots_override:
            raw_roots = [self._long_path(Path(str(item))) for item in roots_override
                         if str(item).strip()]
            roots = raw_roots or [self._long_path(item) for item in self._approved_roots()]
        else:
            roots = [self._long_path(item) for item in self._approved_roots()]
        resolved_roots = []
        for root in roots:
            try:
                resolved_roots.append(root.resolve(strict=False))
            except OSError:
                resolved_roots.append(root)
        base = resolved_roots[0]
        candidate = Path(raw)
        if not candidate.is_absolute():
            candidate = base / candidate  # 相对路径只按服务端基准解析，绝不使用调用者 CWD
        candidate = self._long_path(candidate)
        try:
            target = candidate.resolve(strict=False)  # 先解析实际目标，再判断归属
        except OSError:
            return None, "路径无法解析"
        try:
            real = Path(os.path.realpath(candidate))
        except OSError:
            real = target
        for root in resolved_roots:
            root_real = Path(os.path.realpath(root))
            try:
                target.relative_to(root)
                real.relative_to(root_real)
                return target, ""
            except ValueError:
                continue
        return None, "路径实际目标不在服务端授权基准内"

    def _artifact_drift(self, task_id: str, role: str, attempt_no: int,
                        handback_id: str = "") -> list[str]:
        receipt = self.store.row("receipts", receipt_id=handback_id) if handback_id else None
        if receipt is None:
            receipt = self._latest_receipt(task_id, role, "handback", "accepted")
        if not receipt:
            return [f"{role} 缺少可复核的交回回执"]
        return self._receipt_artifact_drift(role, receipt)

    def _receipt_artifact_drift(self, role: str, receipt: dict[str, Any]) -> list[str]:
        try:
            artifacts = json.loads(receipt.get("artifacts_json") or "[]")
            evidence = json.loads(receipt.get("evidence_json") or "[]")
        except ValueError:
            return [f"{role} 交回工件/证据记录无法解析"]
        receipt_roots, roots_error = self._authorization_roots_from_receipt(receipt)
        gaps: list[str] = [roots_error] if roots_error else []
        for item in artifacts:
            if not isinstance(item, dict):
                gaps.append(f"{role} 工件条目格式不合法")
                continue
            name = str(item.get("name") or item.get("path") or "工件")
            path_value = str(item.get("path") or "")
            stored = str(item.get("sha256") or "").lower()
            if item.get("hashMismatch"):
                gaps.append(f"{role} 工件声明摘要与实际内容不一致：{name}")
                continue
            if not path_value or not valid_sha256(stored):
                gaps.append(f"{role} 工件缺少可复核路径或哈希：{name}")
                continue
            path, path_error = self._resolve_authorized_path(path_value, receipt_roots)
            if path_error or path is None:
                gaps.append(f"{role} 工件实际目标越出授权根：{name}")
                continue
            actual, error = safe_file_digest(path)
            if error:
                gaps.append(f"{role} 工件不可读：{name}（{error}）")
            elif actual != stored:
                gaps.append(f"{role} 工件内容已变化（评审失效）：{name}")
        for item in evidence:
            if not isinstance(item, dict):
                gaps.append(f"{role} 证据条目格式不合法")
                continue
            name = str(item.get("path") or "证据")
            path_value = str(item.get("path") or "")
            stored = str(item.get("sha256") or "").lower()
            if item.get("hashMismatch"):
                gaps.append(f"{role} 证据声明摘要与实际内容不一致：{name}")
                continue
            if not path_value or not valid_sha256(stored):
                gaps.append(f"{role} 证据缺少可复核路径或哈希：{name}")
                continue
            path, path_error = self._resolve_authorized_path(path_value, receipt_roots)
            if path_error or path is None:
                gaps.append(f"{role} 证据实际目标越出授权根：{name}")
                continue
            actual, error = safe_file_digest(path)
            if error:
                gaps.append(f"{role} 证据不可读：{name}（{error}）")
            elif actual != stored:
                gaps.append(f"{role} 证据内容已变化（评审失效）：{name}")
        try:
            assertions = json.loads(receipt.get("assertions_json") or "[]")
        except ValueError:
            return gaps + [f"{role} 断言记录无法解析"]
        for assertion in assertions if isinstance(assertions, list) else []:
            if not isinstance(assertion, dict):
                gaps.append(f"{role} 断言条目格式不合法")
                continue
            for ev in assertion.get("evidence") or []:
                if not isinstance(ev, dict):
                    gaps.append(f"{role} 嵌套断言证据格式不合法")
                    continue
                path_value = str(ev.get("path") or "")
                stored = str(ev.get("sha256") or "").lower()
                if not path_value:
                    continue
                path, path_error = self._resolve_authorized_path(path_value, receipt_roots)
                if path_error or path is None:
                    gaps.append(f"{role} 嵌套断言证据实际目标越出授权根")
                    continue
                actual, error = safe_file_digest(path)
                if error:
                    gaps.append(f"{role} 嵌套断言证据不可读")
                elif ev.get("hashMismatch") or (stored and (not valid_sha256(stored) or actual != stored)):
                    gaps.append(f"{role} 嵌套断言证据声明摘要与实际内容不一致")
        return gaps

    def _refresh_task_status(self, task_id: str) -> dict[str, Any]:
        """按分支状态重算任务投影状态，避免 verify/poll 后任务仍停在 blocked。"""
        task = self.task(task_id)
        if task["acceptance_state"] == "accepted":
            return task
        branches = self.store.rows("branches", task_id=task_id)
        if any(b["status"] == "blocked" for b in branches):
            status = "blocked"
        elif any(b["status"] in ("handed_back", "reviewed") for b in branches):
            status = "collecting"
        else:
            status = "dispatched"
        if self._cancel_locked(task):
            return task
        if status == task["status"]:
            return task
        row = self._task_put(task_id, status=status)
        self._record("task.status_refreshed", rows={"tasks": row}, task_id=task_id, actor="system", consume_proof=False)
        return row

    @staticmethod
    def _dispatch_step_state(conn: sqlite3.Connection, task_id: str, role: str) -> str | None:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_pilot_steps'"
        ).fetchone():
            return None
        role_row = None
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shared_pilot_dispatch_roles'"
        ).fetchone():
            role_row = conn.execute(
                "SELECT step_id FROM shared_pilot_dispatch_roles WHERE task_id=? AND role=?",
                (task_id, role),
            ).fetchone()
        dispatch_step_id = str(role_row[0]) if role_row else f"run-{task_id}-dispatch-{role}"
        step_row = conn.execute(
            "SELECT state FROM shared_pilot_steps WHERE step_id=? AND task_id=? AND action='dispatch'",
            (dispatch_step_id, task_id),
        ).fetchone()
        if step_row:
            return step_row[0]
        # A dangling reservation offers no evidence that dispatch committed.
        return "missing" if role_row else None

    def _has_unknown_dispatch_step(self, task_id: str, role: str) -> bool:
        with self.store.connect() as conn:
            conn.execute("PRAGMA query_only=ON")
            return self._dispatch_step_state(conn, task_id, role) == "unknown"

    @_state_locked
    @_serialized
    def verify_delivery(self, *, task_id: str, role: str, actor: str | None = None) -> dict[str, Any]:
        self._check_pending_op_guard_now()
        branch = self.branch(task_id, role)
        attempt = self.attempt(task_id, role, int(branch["current_attempt"]))
        interrupted_delivered = (
            branch["status"] == "running"
            and attempt["state"] == "delivered"
            and self._has_unknown_dispatch_step(task_id, role)
        )
        if not interrupted_delivered:
            if branch["status"] not in ("blocked", "delivering"):
                raise DomainError("not_blocked", f"{role} 分支当前不是待核状态：{branch['status']}")
            if attempt["state"] not in ("unknown", "delivering", "needs_verification"):
                raise DomainError("not_unknown",
                                  f"{role} 当前尝试不是投递未知/待核：{attempt['state']}")
        harness = branch.get("harness") or role
        session_key = branch.get("session_key") or role
        binding = self.binding(session_key) or {}
        isolated = json.loads(attempt.get("worktree_json") or "{}")
        if isolated:
            self._worktree_validate(attempt)
            self._assert_isolated_lock(attempt)
        envelope = {
            "task_id": task_id, "role": role, "attempt_no": int(attempt["attempt_no"]),
            "dispatch_id": attempt["dispatch_id"],
            "delivery_id": str(attempt.get("delivery_id") or ""),
            "host": attempt["target_host"],
            "session_id": attempt["target_session_id"], "kind": "dispatch",
            "harness": harness, "session_key": session_key,
            "account": binding.get("account", ""), "workspace": binding.get("workspace", ""),
            "binding_verified": binding.get("verified", "0"), "source": self.source,
        }
        if isolated:
            envelope["execution_workspace"] = attempt["target_workspace"]
        guard = self._delivery_destination_guard(
            task_id, role, int(attempt["attempt_no"]), binding,
            attempt["target_host"], attempt["target_session_id"],
        )
        self._check_delivery_destination_now(guard)
        result = self.adapters.verify(harness, session_key, envelope)
        state = result.get("state")
        if state == "delivered" and (not attempt.get("delivery_id")
                                     or not self._receipt_matches(attempt, result.get("receipt"))):
            attempt.update(state="needs_verification",
                           detail="读回回执与冻结投递/宿主/会话不匹配，需人工核对",
                           write_state="unknown", updated_at=utcnow())
            branch_row = self._branch_put(task_id, role, status="blocked",
                                          blocker="读回回执归属待核，保持只读核对")
            self._record("attempt.verified", rows={"attempts": attempt, "branches": branch_row},
                         task_id=task_id, role=role, actor=actor or self.control_role, extra_tx=guard)
            self._refresh_task_status(task_id)
            return {"ok": False, "state": "needs_verification", "attempt": attempt}
        if state == "delivered":
            workspace = str(attempt.get("target_workspace") or binding.get("workspace") or "")
            self._assert_frozen_workspace_identity(attempt, workspace)
            attempt.update(state="delivered", detail="读回确认已送达",
                           write_state="writing", updated_at=utcnow())
            branch_row = self._branch_put(task_id, role, status="running", blocker="")
            self._record("attempt.verified", rows={"attempts": attempt, "branches": branch_row},
                         task_id=task_id, role=role, actor=actor or self.control_role, extra_tx=guard)
            self._refresh_task_status(task_id)
            return {"ok": True, "state": "delivered", "attempt": attempt}
        if state == "not_delivered":
            attempt.update(state="failed", detail="读回确认未送达，仍需停写确认后才可释放",
                           write_state="unknown", updated_at=utcnow())
            branch_row = self._branch_put(task_id, role, status="blocked",
                                          blocker="读回确认未送达，仍需停写确认")
            self._record("attempt.verified", rows={"attempts": attempt, "branches": branch_row},
                         task_id=task_id, role=role, actor=actor or self.control_role, extra_tx=guard)
            self._refresh_task_status(task_id)
            return {"ok": True, "state": "not_delivered", "attempt": attempt}
        raise DomainError("verify_inconclusive", f"读回仍无法确认送达：{result.get('detail', '')}",
                          exit_code=EXIT_BLOCKED)

    # ---- 超时 / 停写 ----
    @_state_locked
    @_serialized
    def timeout(self, *, task_id: str, role: str, attempt_no: int | None = None,
                note: str = "", actor: str | None = None) -> dict[str, Any]:
        actor = self._resolve_controller_actor(actor, "标记超时", task_id=task_id)
        branch = self.branch(task_id, role)
        no = int(attempt_no or branch["current_attempt"])
        if no <= 0:
            raise DomainError("no_attempt", f"{role} 尚无尝试")
        attempt = self.attempt(task_id, role, no)
        if attempt["state"] in ("unknown", "delivering"):
            raise DomainError("verify_first",
                              "投递结果未知：先 verify-delivery 读回，再决定是否超时/停写",
                              exit_code=EXIT_BLOCKED)
        if attempt["state"] in ATTEMPT_TERMINAL:
            raise DomainError("attempt_terminal", f"a{no} 已终态：{attempt['state']}")
        if no != int(branch["current_attempt"]):
            raise DomainError("stale_attempt", f"a{no} 不是当前轮次")
        if (attempt["state"] == "timed_out" and branch.get("pause_state") == "pending"
                and str(branch.get("pause_attempt")) == str(no)):
            return {"ok": True, "duplicate": True, "attempt": attempt, "branch": branch,
                    "next": "确认旧轮次停止后运行 stop-confirm"}
        paused_at = utcnow()
        reason = f"{role} a{no} 超时且停写未确认"
        attempt.update(state="timed_out", stop_state="unconfirmed",
                       timeout_after_seconds="60",
                       last_confirmed_at=str(attempt.get("created_at") or attempt["updated_at"]),
                       detail=note or "超时，等待确认旧轮次停写", updated_at=paused_at)
        branch_row = self._branch_put(task_id, role, status="blocked",
                                      blocker=f"已暂停派工：{reason}", pause_state="pending",
                                      pause_reason=reason, pause_attempt=str(no), pause_at=paused_at)
        task_row = self._task_put(task_id, blocker=f"已暂停派工：{reason}")
        self._record("attempt.timed_out",
                     rows={"attempts": attempt, "branches": branch_row, "tasks": task_row},
                     task_id=task_id, role=role, actor=actor or self.control_role,
                     check_controller=True)
        return {"ok": True, "duplicate": False, "attempt": attempt, "branch": branch_row,
                "next": "确认旧轮次停止后运行 stop-confirm"}

    @_state_locked
    @_serialized
    def stop_confirm(self, *, task_id: str, role: str, attempt_no: int | None = None,
                     evidence: str = "", children_stopped: bool = False,
                     children_evidence: str = "", actor: str | None = None,
                     allow_states: tuple[str, ...] | None = None) -> dict[str, Any]:
        return self._stop_confirm_with_pause(
            task_id=task_id, role=role, attempt_no=attempt_no,
            evidence=evidence, children_stopped=children_stopped,
            children_evidence=children_evidence, actor=actor,
            verified_actor=None, allow_states=allow_states,
        )

    def _stop_confirm_with_pause(self, *, task_id: str, role: str, attempt_no: int | None = None,
                                 evidence: str = "", children_stopped: bool = False,
                                 children_evidence: str = "", actor: str | None = None,
                                 verified_actor: str | None = None,
                                 allow_states: tuple[str, ...] | None = None) -> dict[str, Any]:
        try:
            return self._stop_confirm_inner(task_id=task_id, role=role, attempt_no=attempt_no,
                                            evidence=evidence, children_stopped=children_stopped,
                                            children_evidence=children_evidence, actor=actor,
                                            verified_actor=verified_actor,
                                            allow_states=allow_states)
        except DomainError as exc:
            pause_codes = {"stop_unverified", "stop_readback_missing", "stop_evidence_invalid",
                           "stop_evidence_missing", "children_stop_unconfirmed",
                           "children_evidence_missing"}
            if exc.code in pause_codes:
                task_cur = self.task(task_id)
                if task_cur.get("status") not in TERMINAL_TASK_STATES:
                    branch = self.branch(task_id, role)
                    no = int(attempt_no or branch["current_attempt"] or 0)
                    att_cur = self.attempt(task_id, role, no) if no > 0 else None
                    if (no > 0 and no == int(branch["current_attempt"] or 0)
                            and (att_cur or {}).get("state") != "handed_back"):
                        self._pause_for_stop(task_id, role, no, f"{exc.code}: {exc}", actor=actor or self.control_role)
            raise
        except (TypeError, ValueError) as exc:
            task_cur = self.task(task_id)
            if task_cur.get("status") not in TERMINAL_TASK_STATES:
                branch = self.branch(task_id, role)
                no = int(attempt_no or branch["current_attempt"] or 0)
                att_cur = self.attempt(task_id, role, no) if no > 0 else None
                if (no > 0 and no == int(branch["current_attempt"] or 0)
                        and (att_cur or {}).get("state") != "handed_back"):
                    self._pause_for_stop(task_id, role, no,
                                         f"stop_evidence_invalid: {type(exc).__name__}: {exc}",
                                         actor=actor or self.control_role)
            raise DomainError("stop_evidence_invalid",
                              f"停写证据字段异常，已暂停：{type(exc).__name__}: {exc}",
                              exit_code=EXIT_BLOCKED)

    def _stop_confirm_inner(self, *, task_id: str, role: str, attempt_no: int | None = None,
                            evidence: str = "", children_stopped: bool = False,
                            children_evidence: str = "", actor: str | None = None,
                            verified_actor: str | None = None,
                            allow_states: tuple[str, ...] | None = None) -> dict[str, Any]:
        if verified_actor is not None:
            actor = verified_actor
        else:
            actor = self._resolve_controller_actor(actor, "确认恢复/停写", task_id=task_id)
        task = self.task(task_id)
        terminal_task = task.get("status") in TERMINAL_TASK_STATES
        branch = self.branch(task_id, role)
        no = int(attempt_no or branch["current_attempt"])
        if no != int(branch["current_attempt"] or 0):
            raise DomainError("stale_attempt",
                              f"a{no} 不是当前轮次 a{branch['current_attempt']}，不能停写确认")
        attempt = self.attempt(task_id, role, no)
        if attempt["state"] in ("unknown", "delivering"):
            raise DomainError("verify_first",
                              "投递结果未知：必须先 verify-delivery 读回核实，不能直接确认停写",
                              exit_code=EXIT_BLOCKED)
        if (attempt["stop_state"] == "confirmed"
                and attempt["children_stop_state"] == "confirmed"
                and attempt["write_state"] == "stopped"):
            if terminal_task or attempt["state"] in ("stopped", "handed_back"):
                existing_stop_rcp = self._attempt_receipt(task_id, role, no, "stop_confirm", "accepted")
                return {"ok": True, "attempt": attempt, "applied": False, "duplicate": True,
                        "receipt": existing_stop_rcp}
        terminal_lock_recovery = (
            terminal_task
            and (attempt.get("write_state") in ("writing", "unknown")
                 or attempt.get("state") in ("timed_out", "needs_verification", "queued", "delivering"))
            and not (attempt.get("state") == "failed" and attempt.get("write_state") == "not_delivered")
            and (attempt.get("stop_state") != "confirmed"
                 or attempt.get("children_stop_state") != "confirmed")
        )
        handed_back_lock_release = (
            not terminal_task
            and attempt["state"] == "handed_back"
            and attempt.get("write_state") == "writing"
            and (attempt.get("stop_state") != "confirmed"
                 or attempt.get("children_stop_state") != "confirmed")
        )
        preserve_state_recovery = terminal_lock_recovery or handed_back_lock_release
        if terminal_task and not terminal_lock_recovery:
            raise DomainError("task_closed", "任务已终态，迟到的停止回调不能改写",
                              exit_code=EXIT_BLOCKED)
        re_confirm_children = attempt["state"] == "stopped" and attempt["children_stop_state"] != "confirmed"
        allowed_states = allow_states or (
            ("handed_back", "timed_out", "failed", "claimed", "delivered", "running", "stopped")
            if terminal_lock_recovery else
            (("handed_back", "timed_out", "failed") if handed_back_lock_release else ("timed_out", "failed"))
        )
        if attempt["state"] not in allowed_states and not re_confirm_children:
            raise DomainError("stop_not_applicable", f"a{no} 状态 {attempt['state']} 不需要停写确认")
        if not evidence.strip():
            raise DomainError("stop_evidence_missing", "停写确认必须附证据说明", exit_code=EXIT_USAGE)
        if not children_stopped:
            raise DomainError("children_stop_unconfirmed",
                              "旧轮次的子任务尚未确认停止写入，不能开新尝试", exit_code=EXIT_BLOCKED)
        if not children_evidence.strip():
            raise DomainError("children_evidence_missing",
                              "子任务停写必须提供独立证据，布尔声明不能完成确认",
                              exit_code=EXIT_USAGE)
        harness = branch.get("harness") or role
        session_key = branch.get("session_key") or role
        binding = self.binding(session_key) or {}
        meta = json.loads(attempt.get("worktree_json") or "{}")
        frozen_ws = str(meta.get("host_workspace") if meta else
                        attempt.get("target_workspace") or binding.get("workspace") or "")
        frozen_gen = str(attempt.get("binding_generation") or "0")
        envelope = {"task_id": task_id, "role": role, "attempt_no": no,
                    "dispatch_id": attempt["dispatch_id"], "kind": "stop",
                    "harness": harness, "session_key": session_key,
                    "account": binding.get("account", ""), "workspace": frozen_ws,
                    "binding_generation": frozen_gen,
                    "binding_verified": binding.get("verified", "0"), "source": self.source,
                    "host": attempt["target_host"], "session_id": attempt["target_session_id"]}
        stopped = self.adapters.stop(harness, session_key, envelope)
        if stopped.get("state") != "confirmed":
            raise DomainError("stop_unverified",
                              f"停写未获适配器确认：{stopped.get('detail', '无读回证据')}",
                              exit_code=EXIT_BLOCKED)
        readback = stopped.get("evidence")
        if not isinstance(readback, dict):
            raise DomainError("stop_readback_missing",
                              "停写缺少独立读回证据；不得用本地说明生成已确认事件",
                              exit_code=EXIT_BLOCKED)
        scope = {"taskId": task_id, "role": role, "attemptId": str(no),
                 "host": str(attempt.get("target_host") or ""),
                 "sessionId": str(attempt.get("target_session_id") or "")}

        def bad(message: str) -> None:
            raise DomainError("stop_evidence_invalid", message, exit_code=EXIT_BLOCKED)

        # 必须显式携带绑定代次，且与该尝试冻结的 binding_generation 精确一致
        rb_gen = readback.get("bindingGeneration") if "bindingGeneration" in readback else readback.get("binding_generation")
        if rb_gen is None or str(rb_gen).strip() == "":
            bad("停写证据缺少绑定代次（bindingGeneration），禁止解除旧写锁")
        if str(rb_gen).strip() != frozen_gen:
            bad(f"停写证据绑定代次不匹配（期望 {frozen_gen}，实际 {rb_gen}）")

        # 真实模式下强制拒绝本地自证/合成/手工估算观察者，并核验独立可信观察者签名
        if self.source == "real":
            obs_type = str(readback.get("observerType") or readback.get("observer_type") or "").strip().lower()
            if not obs_type or obs_type in (
                "local_self", "self", "synthetic", "synthetic_adapter", "manual_note", "local_estimate"
            ):
                bad(f"真实模式拒绝非独立宿主观察者来源（observerType={obs_type or '<empty>'}），保留旧写锁")
            dep_stop, dep_err = self._load_deployment()
            if dep_stop is None:
                bad(f"真实模式缺少受控部署可信观察者配置（{dep_err}），拒绝解除旧写锁")
            obs_issuer = str(readback.get("observerIssuerId") or "").strip()
            obs_sig = str(readback.get("observerSignature") or "").strip().lower()
            issuers_map = dep_stop.get("trusted_issuers") or {}
            issuer_rec = issuers_map.get(obs_issuer) if obs_issuer else None
            if not issuer_rec or ("stop_observer" not in (issuer_rec.get("allowed_roles") or [])):
                bad("真实模式停写证据签发者未获受控部署授权，保留旧写锁")
            frozen_host = str(attempt.get("target_host") or "")
            if issuer_rec.get("stop_observer") != {"host": frozen_host, "type": obs_type}:
                bad("真实模式停写观察者与冻结宿主或来源类型不匹配，保留旧写锁")
            if not obs_sig:
                bad("真实模式停写证据缺少独立可信观察者签名，保留旧写锁")
            import hmac as _hmac
            pwe_raw = readback.get("pendingWritesEvidence")
            children_raw = readback.get("children")
            obs_payload = canonical({
                "taskId": task_id,
                "role": role,
                "attemptId": str(no),
                "host": frozen_host,
                "sessionId": str(attempt.get("target_session_id") or ""),
                "bindingGeneration": frozen_gen,
                "hostEventId": str(readback.get("hostEventId") or "").strip(),
                "stoppedAt": str(readback.get("stoppedAt") or ""),
                "childrenEventId": str(readback.get("childrenEventId") or "").strip(),
                "childrenStoppedAt": str(readback.get("childrenStoppedAt") or ""),
                "pendingWritesEvidence": pwe_raw if isinstance(pwe_raw, dict) else {},
                "expectedSubtaskIds": list(readback.get("expectedSubtaskIds") or [])
                if isinstance(readback.get("expectedSubtaskIds"), list) else [],
                "children": sorted(
                    [c for c in children_raw if isinstance(c, dict)],
                    key=lambda x: str(x.get("id") or ""),
                ) if isinstance(children_raw, list) else [],
                "ledgerInstanceId": dep_stop["ledger_instance_id"],
                "observerType": obs_type,
                "observerIssuerId": obs_issuer,
            })
            if readback.get("expectedSubtaskIds") == []:
                obs_payload = canonical({**json.loads(obs_payload),
                                         "childrenInventoryComplete": readback.get("childrenInventoryComplete")})
            obs_secret = str(issuer_rec.get("key_material") or "")
            if not obs_secret:
                bad("真实模式停写证据签发者缺少可核验签名材料，保留旧写锁")
            expected_obs_sig = _hmac.new(
                obs_secret.encode("utf-8"),
                obs_payload.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest().lower()
            if not _hmac.compare_digest(obs_sig, expected_obs_sig):
                bad("真实模式停写证据观察者签名校验失败，保留旧写锁")

        tz_modes: set[str] = set()

        def parse_ts(value: Any) -> datetime | None:
            try:
                parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                return None
            if parsed.tzinfo is None:
                tz_modes.add("naive")
                return parsed.replace(tzinfo=timezone.utc)
            tz_modes.add("aware")
            return parsed

        host_event = str(readback.get("hostEventId") or "").strip()
        host_time_raw = readback.get("stoppedAt")
        host_time = parse_ts(host_time_raw)
        if not host_event or host_time is None:
            bad("宿主停写事件或时间缺失")
        for key, expected in scope.items():
            if str(readback.get(key) or "") != expected:
                bad(f"宿主停写作用域不匹配：{key}")
        child_event = str(readback.get("childrenEventId") or "").strip()
        child_time_raw = readback.get("childrenStoppedAt")
        child_time = parse_ts(child_time_raw)
        if not child_event or child_time is None:
            bad("子任务停写事件或时间缺失")
        pwe = readback.get("pendingWritesEvidence")
        pending_writes = pwe.get("pendingWrites") if isinstance(pwe, dict) else None
        if (not isinstance(pwe, dict) or not isinstance(pending_writes, int)
                or isinstance(pending_writes, bool) or pending_writes != 0):
            bad("停写读回证据未给出整数 pendingWrites=0")
        read_event = str(pwe.get("eventId") or "").strip()
        read_time = parse_ts(pwe.get("checkedAt"))
        if not read_event or read_time is None:
            bad("pendingWrites 独立读回事件或时间缺失")
        for key, expected in scope.items():
            if str(pwe.get(key) or "") != expected:
                bad(f"pendingWrites 读回作用域不匹配：{key}")
        if len({host_event, child_event, read_event}) != 3:
            bad("宿主、子任务与读回事件必须各自独立")
        expected_subtasks = readback.get("expectedSubtaskIds")
        if not isinstance(expected_subtasks, list):
            bad("缺少独立预期子任务清单")
        expected_ids = [str(item).strip() for item in expected_subtasks]
        zero_children = not expected_ids and readback.get("childrenInventoryComplete") is True
        if (not expected_ids and not zero_children) or any(not item for item in expected_ids) \
                or len(set(expected_ids)) != len(expected_ids):
            bad("预期子任务清单为空、重复或格式不合法")
        children = readback.get("children")
        if not isinstance(children, list) or (not children and not zero_children):
            bad("子任务停写证据不能为空数组")
        child_ids: set[str] = set()
        child_event_ids: set[str] = set()
        child_times: list[datetime] = []
        terminal_states = {
            "stopped", "done", "completed", "finished", "succeeded", "exited",
            "aborted", "terminated", "failed", "cancelled", "canceled",
        }
        for child in children:
            if not isinstance(child, dict) or not child.get("id") or not child.get("eventId"):
                bad("子任务停写证据缺 id/事件")
            child_id = str(child["id"])
            if child_id in child_ids:
                bad("停写证据包含重复子任务 ID")
            if any(field in child and str(child[field]).strip().lower() not in terminal_states
                   for field in ("state", "status")):
                bad("子任务显式状态非停写终态")
            child_at = parse_ts(child.get("stoppedAt"))
            if child_at is None:
                bad("子任务停写证据缺时间")
            child_times.append(child_at)
            for key, expected in scope.items():
                if str(child.get(key) or "") != expected:
                    bad(f"子任务停写作用域不匹配：{key}")
            child_ids.add(child_id)
            child_event_ids.add(str(child["eventId"]))
        if len(child_event_ids) != len(children):
            bad("子任务停写事件必须各自独立")
        if child_event_ids & {host_event, child_event, read_event}:
            bad("子任务停写事件不得复用宿主、汇总或读回事件")
        if child_ids != set(expected_ids):
            bad("子任务停写证据与预期子任务清单不一致")
        if child_times and child_time < max(child_times):
            bad("子任务汇总停写时间早于最后一个子任务停写")
        if child_times and read_time <= max(child_times):
            bad("pendingWrites 读回必须严格晚于最后一个子任务停写")
        if len(tz_modes) > 1:
            bad("停写证据时区混合，无法建立无歧义时间轴")
        if child_time <= host_time:
            bad("子任务停写必须严格晚于宿主停写")
        if read_time <= host_time:
            bad("pendingWrites 读回必须严格晚于宿主停写")
        if read_time <= child_time:
            bad("pendingWrites 读回必须严格晚于子任务汇总停写时间")
        if child_times and read_time <= max(child_times):
            bad("pendingWrites 读回必须严格晚于最后一个子任务停写")
        explicit_pause = (branch.get("pause_state") == "pending"
                          and str(branch.get("pause_attempt") or "") == str(no))
        legacy_timeout = branch.get("pause_state") != "pending" and attempt["state"] == "timed_out"
        if explicit_pause or legacy_timeout:
            pause_at = parse_ts(branch.get("pause_at") if explicit_pause else attempt.get("updated_at"))
            if pause_at is None:
                bad("暂停时间缺失，不能确认恢复")
            if not (host_time > pause_at and child_time > pause_at and read_time > pause_at):
                bad("停写证据早于暂停时刻，不是暂停后的新鲜完整读回")
        detail = (f"停写已确认：{evidence.strip()}；子任务：{children_evidence.strip() or '随父任务停止'}；"
                  f"读回：{stopped.get('detail', 'confirmed')}")
        if preserve_state_recovery:
            # 终态补记或交回后释放写权：只更新停写证据与写权，严禁反转业务终态、验收状态、分支状态或历史回执
            preserved_state = attempt["state"] if attempt["state"] == "handed_back" else "stopped"
            attempt.update(state=preserved_state, stop_state="confirmed", children_stop_state="confirmed",
                           host_stop_evidence=evidence.strip(),
                           children_evidence=children_evidence.strip(),
                           stop_evidence_json=canonical(readback),
                           write_state="stopped", detail=detail, updated_at=utcnow())
            stop_rcp_id = f"STOP-{digest({'task': task_id, 'role': role, 'attempt': no, 'kind': 'stop_confirm'})[:16]}"
            stop_receipt = {
                "receipt_id": stop_rcp_id, "task_id": task_id, "role": role,
                "attempt_no": str(no), "kind": "stop_confirm",
                "payload_sha256": digest(readback), "state": "accepted",
                "detail": detail[:500],
                "refs": canonical({
                    "bindingGeneration": frozen_gen,
                    "hostEventId": host_event,
                    "childrenEventId": child_event,
                    "readbackEventId": read_event,
                }),
                "assertions_json": "[]", "evidence_json": "[]", "artifacts_json": "[]",
                "content_sha256": digest(readback), "run_no": "", "handback_id": "",
                "source": self.source, "created_at": utcnow(),
            }
            def _stop_preserve_tx_guard(conn: sqlite3.Connection) -> None:
                cur_row = conn.execute(
                    "SELECT binding_generation, stop_state FROM attempts WHERE task_id = ? AND role = ? AND attempt_no = ?",
                    (task_id, role, str(no)),
                ).fetchone()
                if not cur_row or str(cur_row[0] or "0") != frozen_gen:
                    raise DomainError("stop_evidence_invalid", "事务提交前检测到尝试绑定代次变化，拒绝确认停写", exit_code=EXIT_BLOCKED)

            self._record("attempt.stop_confirmed",
                         rows={"attempts": attempt, "receipts": stop_receipt},
                         task_id=task_id, role=role, actor=actor or self.control_role,
                         check_controller=True, extra_tx=_stop_preserve_tx_guard)
            return {"ok": True, "applied": True, "duplicate": False,
                    "attempt": attempt, "branch": branch, "receipt": stop_receipt}
        attempt.update(state="stopped", stop_state="confirmed", children_stop_state="confirmed",
                       host_stop_evidence=evidence.strip(),
                       children_evidence=children_evidence.strip(),
                       stop_evidence_json=canonical(readback),
                       write_state="stopped", detail=detail, updated_at=utcnow())
        branch_row = self._branch_put(task_id, role, status="rework", blocker="",
                                      pause_state="", pause_reason="", pause_attempt="")
        rows: dict[str, Any] = {"attempts": attempt, "branches": branch_row}
        if any(str(branch.get("pause_state") or "") == "pending"
               or "已暂停派工" in str(branch.get("blocker") or "")
               for branch in self.store.rows("branches", task_id=task_id)):
            rows["tasks"] = self._task_put(task_id, blocker="")

        def _stop_tx_guard(conn: sqlite3.Connection) -> None:
            cur_row = conn.execute(
                "SELECT binding_generation FROM attempts WHERE task_id = ? AND role = ? AND attempt_no = ?",
                (task_id, role, str(no)),
            ).fetchone()
            if not cur_row or str(cur_row[0] or "0") != frozen_gen:
                raise DomainError("stop_evidence_invalid", "事务提交前检测到尝试绑定代次变化，拒绝确认停写", exit_code=EXIT_BLOCKED)

        self._record("attempt.stopped", rows=rows,
                     task_id=task_id, role=role, actor=actor or self.control_role,
                     check_controller=True, extra_tx=_stop_tx_guard)
        return {"ok": True, "attempt": attempt, "branch": branch_row}

    # ---- 交回 / 评审 / 验收 ----
    def _reject_receipt(self, *, task_id: str, role: str, attempt_no: int, rid: str,
                        payload_sha: str, detail: str, actor: str,
                        extra_tx: Any = None) -> dict[str, Any]:
        """拒绝的回执只留档，不推进任何状态，且绝不消耗未用合法证明。"""
        final_id = rid
        suffix = 1
        while self.store.row("receipts", receipt_id=final_id):
            suffix += 1
            final_id = f"{rid}-rej{suffix}"
        receipt = {"receipt_id": final_id, "task_id": task_id, "role": role,
                   "attempt_no": str(attempt_no), "kind": "handback", "payload_sha256": payload_sha,
                   "state": "rejected", "detail": detail, "refs": "", "created_at": utcnow()}
        self._record("handback.rejected", rows={"receipts": receipt}, task_id=task_id,
                     role=role, actor=actor or self.control_role,
                     extra_tx=extra_tx, consume_proof=False)
        return receipt

    def _authorization_records(self, roots: Iterable[str]) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for item in roots:
            raw = Path(str(item))
            try:
                real = Path(os.path.realpath(raw))
                stat = os.stat(real)
            except OSError:
                records.append({"path": str(raw), "realPath": "", "device": 0, "inode": 0})
                continue
            records.append({"path": str(raw), "realPath": str(real),
                            "device": int(getattr(stat, "st_dev", 0) or 0),
                            "inode": int(getattr(stat, "st_ino", 0) or 0)})
        return records

    def _authorization_roots_from_receipt(self, receipt: dict[str, Any]) -> tuple[list[str], str]:
        try:
            records = json.loads(receipt.get("refs") or "{}").get("authorizationRoots") or []
        except ValueError:
            records = []
        if not records:
            return [], ""
        paths: list[str] = []
        for record in records:
            if not isinstance(record, dict):
                return [], "授权根记录格式异常"
            real = str(record.get("realPath") or "")
            path = str(record.get("path") or "")
            try:
                stat = os.stat(real)
            except OSError:
                return [], "授权根已不可读取"
            if int(getattr(stat, "st_dev", 0) or 0) != int(record.get("device") or 0) \
                    or int(getattr(stat, "st_ino", 0) or 0) != int(record.get("inode") or 0):
                return [], "授权根本身已变化"
            paths.append(real)
            if path:
                try:
                    if os.path.realpath(path) != real:
                        return [], "授权根指向已变化"
                except OSError:
                    return [], "授权根路径无法解析"
        return paths, ""

    def _normalize_assertions(self, assertions: list[Any],
                              roots: Iterable[str] | None = None) -> list[Any]:
        normalized: list[Any] = []
        for assertion in assertions:
            if not isinstance(assertion, dict):
                normalized.append(assertion)
                continue
            item = dict(assertion)
            ev_list = item.get("evidence")
            if isinstance(ev_list, list):
                normalized_ev: list[Any] = []
                for ev in ev_list:
                    if not isinstance(ev, dict):
                        normalized_ev.append(ev)
                        continue
                    entry = dict(ev)
                    path_value = str(entry.get("path") or "").strip()
                    if path_value:
                        resolved, error = self._resolve_authorized_path(path_value, roots)
                        if error or resolved is None:
                            entry["authorization"] = "denied"
                        else:
                            entry["path"] = str(resolved)
                            entry["authorization"] = "allowed"
                            computed, digest_error = safe_file_digest(resolved)
                            if digest_error:
                                entry.setdefault("sha256", "")
                            else:
                                claimed = str(entry.get("sha256") or "").strip()
                                if "sha256" in entry:
                                    entry["declaredSha256"] = claimed
                                if "sha256" in entry and not valid_sha256(claimed):
                                    entry["invalidDigest"] = True
                                entry["sha256"] = computed
                                entry["algorithm"] = "sha256"
                                entry["hashSource"] = "computed"
                                if claimed and valid_sha256(claimed) and claimed.lower() != computed:
                                    entry["hashMismatch"] = True
                    normalized_ev.append(entry)
                item["evidence"] = normalized_ev
            normalized.append(item)
        return normalized

    @staticmethod
    def _handback_payload_sha(*, task_id: str, role: str, attempt_no: int,
                              handback_state: str, summary: str, refs: list[Any],
                              observed: dict[str, Any], assertions: list[Any],
                              evidence: list[Any], artifacts: list[Any], run_no: int,
                              message_refs: Iterable[str]) -> str:
        return digest({"task_id": task_id, "role": role, "attempt_no": int(attempt_no),
                       "state": handback_state, "summary": summary, "refs": list(refs),
                       "message_refs": sorted({str(item) for item in message_refs}),
                       "observed": observed or {}, "assertions": assertions,
                       "evidence": evidence, "artifacts": artifacts, "run_no": int(run_no)})

    @_serialized
    def handback(self, *, task_id: str, role: str, attempt_no: int, handback_state: str,
                 summary: str, refs: Iterable[str] = (), observed_candidate: dict[str, str] | None = None,
                 assertions: Iterable[Any] = (), evidence: Iterable[Any] = (),
                 artifacts: Iterable[Any] = (), run_no: int = 0,
                 message_refs: Iterable[str] = (), receipt_id: str = "",
                 actor: str | None = None,
                 authorized_roots: Iterable[str] = (),
                 expected_binding_generation: str = "") -> dict[str, Any]:
        actor = actor or role
        if handback_state not in HAND_BACK_STATE:
            raise DomainError("bad_handback", f"交回状态只能是 {HAND_BACK_STATE}", exit_code=EXIT_USAGE)
        refs_list = [str(item) for item in refs]
        isolated_attempt = self.store.row("attempts", task_id=task_id, role=role, attempt_no=str(attempt_no)) or {}
        if isolated_attempt.get("worktree_json"):
            authorized_roots = [isolated_attempt["target_workspace"]]
        authorization_records = self._authorization_records(authorized_roots)
        roots_list = [str(record["realPath"]) for record in authorization_records
                      if record.get("realPath")]
        assertions_list = self._normalize_assertions(list(assertions), roots_list)
        evidence_list = list(evidence)
        artifacts_list = list(artifacts)
        message_refs_list = [str(item) for item in message_refs]
        payload_sha = self._handback_payload_sha(
            task_id=task_id, role=role, attempt_no=int(attempt_no),
            handback_state=handback_state, summary=summary, refs=refs_list,
            observed=observed_candidate or {}, assertions=assertions_list,
            evidence=evidence_list, artifacts=artifacts_list, run_no=int(run_no),
            message_refs=message_refs_list)
        rid = receipt_id.strip() or f"R-{payload_sha[:16]}"
        coordinator_summary = (self._shared_ledger_test and actor == 'coordinator' and role == self._committed_lead(task_id)
                             and isinstance(self._shared_pilot_step_context, dict)
                             and self._shared_pilot_step_context.get('action') == 'codex_handback'
                             and self._shared_pilot_step_context.get('task_id') == task_id)
        if actor != role and not coordinator_summary:
            self._reject_receipt(task_id=task_id, role=role, attempt_no=attempt_no, rid=rid,
                                 payload_sha=payload_sha, detail="发送身份与分支角色不一致", actor=actor or self.control_role)
            raise DomainError("actor_mismatch", f"{role} 的交回必须由 {role} 发起")
        existing = self.store.row("receipts", receipt_id=rid)
        if existing:
            if existing["payload_sha256"] != payload_sha:
                replay_gaps = self._historical_digest_gaps(existing)
                replay_gaps.extend(self._historical_artifact_gaps(existing))
                if replay_gaps:
                    raise DomainError("needs_verification",
                                      "历史交回已验收，但当前工件/证据待核：" +
                                      "；".join(replay_gaps),
                                      exit_code=EXIT_BLOCKED, gaps=replay_gaps)
                self._reject_receipt(task_id=task_id, role=role, attempt_no=attempt_no,
                                     rid=f"{rid}-conflict", payload_sha=payload_sha,
                                     detail="同回执 ID 内容不一致", actor=actor or self.control_role)
                raise DomainError("receipt_conflict", f"回执 {rid} 已存在且内容不同")
            if existing["state"] == "accepted":
                replay_gaps = self._historical_digest_gaps(existing)
                replay_gaps.extend(self._historical_artifact_gaps(existing))
                if replay_gaps:
                    raise DomainError("needs_verification",
                                      "历史交回已验收，但当前工件/证据待核：" +
                                      "；".join(replay_gaps),
                                      exit_code=EXIT_BLOCKED, gaps=replay_gaps)
            ok_state = existing["state"] == "accepted"
            return {"ok": ok_state, "applied": False, "duplicate": True,
                    "code": existing["state"], "receipt": existing}
        branch = self.branch(task_id, role)
        skey_hb = str(branch.get("session_key") or role)

        def _hb_tx_guard(conn: sqlite3.Connection) -> None:
            if expected_binding_generation:
                self._assert_binding_active_in_tx(conn, skey_hb, expected_binding_generation)
            if coordinator_summary:
                self._assert_frozen_workspace_identity(isolated_attempt, isolated_attempt["target_workspace"])

        hb_guard = _hb_tx_guard if expected_binding_generation or coordinator_summary else None
        if not self._plan_confirmed(task_id):
            raise DomainError("plan_unconfirmed", "任务计划尚未确认（或范围已变更待重审），禁止交回",
                              exit_code=EXIT_BLOCKED)
        binding_for_excl = self.binding(skey_hb) or {}
        excl_root = str(
            isolated_attempt["target_workspace"] if coordinator_summary or isolated_attempt.get("worktree_json")
            else binding_for_excl.get("workspace") or (roots_list[0] if roots_list else "")
        )
        self._check_exclusive_paths(
            task_id,
            role,
            artifacts_list,
            excl_root,
            protected_exact_paths=self._protected_headless_artifact_paths(isolated_attempt, excl_root),
        )
        if int(branch["current_attempt"]) != int(attempt_no):
            receipt = self._reject_receipt(task_id=task_id, role=role, attempt_no=attempt_no, rid=rid,
                                           payload_sha=payload_sha,
                                           detail=f"错轮次：当前 a{branch['current_attempt']}", actor=actor or self.control_role,
                                           extra_tx=hb_guard)
            raise DomainError("wrong_attempt",
                              f"回执轮次 a{attempt_no} 不是当前轮次 a{branch['current_attempt']}",
                              gaps=[f"已留档：{receipt['receipt_id']}"])
        attempt = self.attempt(task_id, role, attempt_no)
        if attempt["state"] not in ("delivered", "claimed"):
            receipt = self._reject_receipt(task_id=task_id, role=role, attempt_no=attempt_no, rid=rid,
                                           payload_sha=payload_sha,
                                           detail=f"迟到回执：a{attempt_no} 状态 {attempt['state']}", actor=actor or self.control_role,
                                           extra_tx=hb_guard)
            raise DomainError("stale_attempt", f"a{attempt_no} 当前状态 {attempt['state']}，不接受回执",
                              gaps=[f"已留档：{receipt['receipt_id']}"])
        task = self.task(task_id)
        candidate = json.loads(task["candidate_json"]) if task["candidate_json"] else {}
        if candidate:
            mismatches = candidate_mismatches(candidate, observed_candidate or {})
            if mismatches:
                detail = "回执候选哈希不符：" + "；".join(mismatches)
                receipt = self._reject_receipt(task_id=task_id, role=role, attempt_no=attempt_no, rid=rid,
                                               payload_sha=payload_sha, detail=detail, actor=actor or self.control_role,
                                               extra_tx=hb_guard)
                branch_row = self._branch_put(task_id, role, status="blocked", blocker=detail)
                self._record("branch.blocked", rows={"branches": branch_row}, task_id=task_id,
                             role=role, actor=actor or self.control_role,
                             extra_tx=hb_guard, consume_proof=False)
                raise DomainError("candidate_mismatch", detail, exit_code=EXIT_BLOCKED, gaps=mismatches)
        quality: list[str] = []
        if run_no <= 0:
            quality.append("缺少实际运行轮次")
        if not assertions_list:
            quality.append("缺少断言结果")
        if not evidence_list:
            quality.append("缺少证据路径或哈希")
        else:
            usable = [item for item in evidence_list
                      if isinstance(item, dict)
                      and (item.get("path") or item.get("sha256") or item.get("file"))]
            only_exit_codes = all(
                isinstance(item, dict) and set(item.keys()) <= {"exit_code", "exitCode", "code"}
                for item in evidence_list
            )
            if only_exit_codes:
                quality.append("仅有退出码，不能作为证据")
            elif not usable:
                quality.append("证据缺少路径或哈希")
        for item in evidence_list:
            if not isinstance(item, dict):
                quality.append("证据条目必须是对象")
                continue
            if set(item) - {"path", "sha256", "value", "name", "file", "algorithm",
                            "hashSource", "authorization"}:
                quality.append("证据条目含未声明字段")
                continue
            if "name" in item and not isinstance(item.get("name"), str):
                quality.append("证据 name 必须是字符串")
                continue
            if isinstance(item.get("value"), (dict, list)):
                quality.append("证据 value 必须是标量")
                continue
            path_value = str(item.get("path") or "").strip()
            if "sha256" in item:
                raw_digest = item.get("sha256")
                if (not isinstance(raw_digest, str)
                        or not valid_sha256(raw_digest.strip())):
                    quality.append("证据 sha256 必须是非空 64 位十六进制")
                    continue
            claimed = str(item.get("sha256") or "").strip()
            if not path_value:
                quality.append("证据缺少路径，无法核对实际内容")
                continue
            path, path_error = self._resolve_authorized_path(path_value, roots_list)
            if path_error:
                quality.append(f"证据路径未授权（{path_error}）：{path_value}")
                continue
            actual, error = safe_file_digest(path)
            if error:
                quality.append(f"证据文件不可读（{error}）：{path_value}")
            elif claimed:
                if claimed.lower() != actual:
                    quality.append(f"证据哈希不匹配：{path_value}")
        for item in assertions_list:
            if not isinstance(item, dict):
                quality.append("断言条目必须是对象")
                continue
            raw_name = item.get("name")
            if not isinstance(raw_name, str) or not raw_name.strip():
                quality.append("断言 name 必须是字符串且非空")
                name = ""
            else:
                name = raw_name.strip()
            if not isinstance(item.get("passed"), bool):
                quality.append(f"断言 {name or '未命名'} 的 passed 必须是布尔值")
            elif item["passed"] is False:
                quality.append(f"断言未通过：{name or '未命名断言'}")
            assertion_evidence = item.get("evidence")
            if assertion_evidence is not None:
                if not isinstance(assertion_evidence, list) or not assertion_evidence:
                    quality.append(f"断言 {name or '未命名'} 的 evidence 必须是非空数组")
                else:
                    for ev in assertion_evidence:
                        if not isinstance(ev, dict) or set(ev) - {"path", "sha256", "value",
                                                                  "algorithm", "hashSource",
                                                                  "authorization", "hashMismatch", "invalidDigest",
                                                                "declaredSha256"}:
                            quality.append(f"断言 {name or '未命名'} 的 evidence 成员非法")
                            break
                        if not (ev.get("path") or ev.get("sha256") or ev.get("value")):
                            quality.append(f"断言 {name or '未命名'} 的 evidence 缺少可核字段")
                            break
                        value = ev.get("value")
                        if value is not None and isinstance(value, (dict, list)):
                            quality.append(f"断言 {name or '未命名'} 的 evidence value 必须是标量")
                            break
                        if ev.get("invalidDigest") or ev.get("hashMismatch"):
                            quality.append(f"断言 {name or '未命名'} 的 evidence 声明摘要与实际内容不一致")
                            break
                        if "sha256" in ev:
                            claimed_digest = ev.get("sha256")
                            if (not isinstance(claimed_digest, str)
                                    or not valid_sha256(claimed_digest.strip())):
                                quality.append(f"断言 {name or '未命名'} 的 evidence 摘要格式无效")
                                break
                        if ev.get("path"):
                            ev_path, ev_error = self._resolve_authorized_path(
                                str(ev["path"]), roots_list)
                            if ev_error:
                                quality.append(f"断言证据路径未授权：{ev['path']}")
                            else:
                                actual, err = safe_file_digest(ev_path)
                                claimed = str(ev.get("sha256") or "")
                                if err:
                                    quality.append(f"断言证据不可读：{ev['path']}")
                                elif claimed and (not valid_sha256(claimed)
                                                  or claimed.lower() != actual):
                                    quality.append(f"断言证据哈希不匹配：{ev['path']}")
        if branch.get("write_scope") not in ("", "scope:merge", "scope:branch",
                                              "scope:readonly", "scope:evidence", "scope:demo"):
            quality.append(f"未知 write_scope：{branch.get('write_scope')}")
        if branch.get("write_scope") == "scope:evidence" and artifacts_list:
            quality.append("证据核对职责（scope:evidence）不允许提交写工件")
        if branch.get("write_scope") == "scope:readonly" and (artifacts_list or any(
                isinstance(item, dict) and item.get("path") for item in evidence_list)):
            quality.append("只读职责（scope:readonly）不允许提交写工件/证据文件")
        if artifacts_list:
            for item in artifacts_list:
                if not isinstance(item, dict):
                    quality.append("工件条目必须是对象")
                    continue
                if set(item) - {"id", "name", "path", "sha256", "value", "algorithm",
                                "hashSource", "authorization"}:
                    quality.append("工件条目含未声明字段")
                    continue
                if not isinstance(item.get("name", ""), str):
                    quality.append("工件 name 必须是字符串")
                    continue
                if isinstance(item.get("value"), (dict, list)):
                    quality.append("工件 value 必须是标量")
                    continue
                if "sha256" in item:
                    raw_digest = item.get("sha256")
                    if (not isinstance(raw_digest, str)
                            or not valid_sha256(raw_digest.strip())):
                        quality.append(f"工件 sha256 必须是非空 64 位十六进制：{item.get('name', '工件')}")
                        continue
                claimed = str(item.get("sha256") or "").strip()
                path_value = str(item.get("path") or "").strip()
                name = str(item.get("name") or path_value or "工件")
                if not path_value:
                    quality.append(f"工件缺少路径，无法实算哈希：{name}")
                    continue
                path, path_error = self._resolve_authorized_path(path_value, roots_list)
                if path_error:
                    quality.append(f"工件路径未授权（{path_error}）：{name}")
                    continue
                actual, error = safe_file_digest(path)
                if error:
                    quality.append(f"工件文件不可读（{error}）：{name}")
                else:
                    if not claimed:
                        pass  # 路径可读时由归一化步骤实算并落库 sha256
                    elif not valid_sha256(claimed):
                        quality.append(f"工件 sha256 格式不合法：{name}")
                    elif claimed.lower() != actual:
                        quality.append(f"工件哈希不匹配：{name}")
        elif candidate:
            quality.append("缺少工件哈希（冻结候选任务）")
        # 保存本次交回绑定的实算摘要；路径可读即计算并落库，不能只留路径。
        normalized_evidence: list[dict[str, Any]] = []
        for item in evidence_list:
            entry = dict(item) if isinstance(item, dict) else {"value": item}
            path_value = str(entry.get("path") or "").strip()
            if path_value:
                resolved, path_error = self._resolve_authorized_path(path_value, roots_list)
                if path_error or resolved is None:
                    quality.append(f"证据路径未授权（{path_error}）：{path_value}")
                    entry["authorization"] = "denied"
                else:
                    entry["path"] = str(resolved)
                    entry["authorization"] = "allowed"
                    computed, error = safe_file_digest(resolved)
                    if error:
                        quality.append(f"证据不可读（{error}）：{path_value}")
                    else:
                        entry["sha256"] = computed
                        entry["algorithm"] = "sha256"
                        entry["hashSource"] = "computed"
            normalized_evidence.append(entry)
        normalized_artifacts: list[dict[str, Any]] = []
        for index, item in enumerate(artifacts_list):
            entry = dict(item) if isinstance(item, dict) else {"value": item}
            path_value = str(entry.get("path") or "").strip()
            entry.setdefault("id", str(entry.get("name") or f"a{index + 1}"))
            if path_value:
                resolved, path_error = self._resolve_authorized_path(path_value, roots_list)
                if path_error or resolved is None:
                    quality.append(f"工件路径未授权（{path_error}）：{path_value}")
                    entry["authorization"] = "denied"
                else:
                    entry["path"] = str(resolved)
                    entry["authorization"] = "allowed"
                    computed, error = safe_file_digest(resolved)
                    if error:
                        quality.append(f"工件不可读（{error}）：{path_value}")
                    else:
                        entry.setdefault("sha256", computed)
                        entry["algorithm"] = "sha256"
                        entry["hashSource"] = "computed"
            normalized_artifacts.append(entry)
        bound_messages: list[str] = []
        for msg in message_refs_list:
            message = self.store.row("messages", msg_id=str(msg))
            if not message or message["task_id"] != task_id:
                raise DomainError("message_not_found", f"交回绑定的消息不存在：{msg}",
                                  exit_code=EXIT_USAGE)
            if message["to_role"] != role:
                raise DomainError("message_binding_mismatch",
                                  f"消息 {msg} 的接收方不是 {role}", exit_code=EXIT_USAGE)
            if str(message["attempt_no"]) != str(attempt_no):
                raise DomainError("message_binding_mismatch",
                                  f"消息 {msg} 绑定 a{message['attempt_no']}，不是 a{attempt_no}",
                                  exit_code=EXIT_USAGE)
            if message["state"] != "delivered" or not message.get("receipt_id"):
                raise DomainError("message_not_delivered",
                                  f"消息 {msg} 未确认送达，不能作为交回绑定",
                                  exit_code=EXIT_BLOCKED)
            msg_receipt = self.store.row("message_receipts",
                                         receipt_id=message["receipt_id"]) or {}
            if (msg_receipt.get("message_id") != msg
                    or msg_receipt.get("host") != message["target_host"]
                    or msg_receipt.get("session_id") != message["target_session_id"]):
                raise DomainError("message_binding_mismatch",
                                  f"消息 {msg} 的送达回执归属不匹配", exit_code=EXIT_BLOCKED)
            bound_messages.append(str(msg))
        refs_payload = {"refs": refs_list, "messageIds": bound_messages,
                        "authorizationRoots": authorization_records}
        pinned_meta: dict[str, Any] | None = None
        if not quality and isolated_attempt.get("worktree_json"):
            if handback_state != "final":
                raise DomainError("worktree_final_required", "独立工作树只接受最终交回", exit_code=EXIT_BLOCKED)
            try:
                pinned_meta = self._pin_attempt_worktree(
                    attempt, [*normalized_artifacts, *normalized_evidence,
                              *(ev for row in assertions_list for ev in row.get("evidence", []))])
                refs_payload["worktree"] = pinned_meta
            except BaseException as exc:
                try:
                    self._reconcile_uncommitted_headless_worktree(isolated_attempt)
                except Exception:
                    pass
                try:
                    wt_meta = json.loads(isolated_attempt.get("worktree_json") or "{}")
                except (ValueError, TypeError):
                    wt_meta = {}
                if isinstance(wt_meta, dict) and wt_meta.get("execution_origin") == "headless_cli":
                    rc = exc.code if isinstance(exc, DomainError) else "worktree_pin_blocked"
                    try:
                        self._hold_manual_worktree(isolated_attempt, reason_code=rc)
                    except Exception:
                        pass
                raise
        content_sha = digest({"evidence": normalized_evidence,
                              "artifacts": normalized_artifacts,
                              "assertions": assertions_list, "refs": refs_payload})
        if quality:
            detail = "待核：" + "；".join(quality)
            receipt = {"receipt_id": rid, "task_id": task_id, "role": role,
                       "attempt_no": str(attempt_no), "kind": "handback",
                       "payload_sha256": payload_sha, "state": "needs_verification",
                       "detail": detail, "refs": canonical(refs_payload),
                       "assertions_json": canonical(assertions_list),
                       "evidence_json": canonical(normalized_evidence),
                       "artifacts_json": canonical(normalized_artifacts),
                       "content_sha256": content_sha,
                       "run_no": str(run_no), "handback_id": rid, "source": self.source,
                       "created_at": utcnow()}
            branch_row = self._branch_put(task_id, role, status="blocked", blocker=detail)
            self._record("handback.needs_verification",
                         rows={"receipts": receipt, "branches": branch_row},
                         task_id=task_id, role=role, actor=actor or self.control_role,
                         extra_tx=hb_guard, consume_proof=False)
            raise DomainError("needs_verification", detail, exit_code=EXIT_BLOCKED, gaps=quality)
        receipt = {"receipt_id": rid, "task_id": task_id, "role": role, "attempt_no": str(attempt_no),
                   "kind": "handback", "payload_sha256": payload_sha, "state": "accepted",
                   "detail": summary[:500], "refs": canonical(refs_payload),
                   "assertions_json": canonical(assertions_list),
                   "evidence_json": canonical(normalized_evidence),
                   "artifacts_json": canonical(normalized_artifacts),
                   "content_sha256": content_sha,
                   "run_no": str(run_no), "handback_id": rid, "source": self.source,
                   "created_at": utcnow()}
        attempt_updates: dict[str, Any] = {
            "state": "handed_back",
            "detail": f"交回：{handback_state}",
            "updated_at": utcnow(),
        }
        if attempt.get("detail") == "coordinator_aggregate":
            attempt_updates["write_state"] = "not_delivered"
        elif pinned_meta is not None and self.source == "real":
            attempt_updates["write_state"] = "stopped"
        attempt.update(attempt_updates)
        if "worktree" in refs_payload:
            attempt["worktree_json"] = canonical(refs_payload["worktree"])
        branch_row = self._branch_put(task_id, role, status="handed_back",
                                      handback_state=handback_state, blocker="")
        task_row = self._task_status_after(task_id, "collecting")

        def handback_guard(conn):
            if hb_guard is not None:
                hb_guard(conn)
            if pinned_meta and self.source == "real":
                from .verifier_runner import consume_pin

                consume_pin(conn, attempt, pinned_meta, utcnow())

        try:
            self._record("handback.received",
                         rows={"receipts": receipt, "attempts": attempt, "branches": branch_row, "tasks": task_row},
                         task_id=task_id, role=role, actor=actor or self.control_role,
                         extra_tx=self._headless_commit_guard(isolated_attempt, handback_guard),
                         before_final_commit=self._headless_final_commit_guard(isolated_attempt))
        except BaseException as exc:
            try:
                latest_att = self.store.row("attempts", task_id=task_id, role=role, attempt_no=str(attempt_no))
            except Exception:
                latest_att = None
            if latest_att and latest_att.get("state") != "handed_back":
                if pinned_meta:
                    try:
                        self._reconcile_uncommitted_headless_worktree(
                            isolated_attempt,
                            expected_commit=pinned_meta.get("commit"),
                        )
                        if self.source == "real":
                            from .verifier_runner import recover_pin

                            recover_pin(self, latest_att)
                    except Exception:
                        pass
                try:
                    wt_meta = json.loads(isolated_attempt.get("worktree_json") or "{}")
                except (ValueError, TypeError):
                    wt_meta = {}
                if isinstance(wt_meta, dict) and wt_meta.get("execution_origin") == "headless_cli" and (
                    pinned_meta or (isinstance(exc, DomainError) and exc.code == "headless_result_overdue")
                ):
                    rc = exc.code if isinstance(exc, DomainError) else "headless_handback_unverified"
                    try:
                        self._hold_manual_worktree(latest_att, reason_code=rc)
                    except Exception:
                        pass
            raise
        return {"ok": True, "applied": True, "receipt": receipt}


    def _historical_artifact_gaps(self, receipt: dict[str, Any]) -> list[str]:
        """历史验收后当前文件字节漂移/不可读，重复终验必须待核。"""
        gaps: list[str] = []
        sections: list[tuple[str, list[Any]]] = []
        for key in ("evidence_json", "artifacts_json"):
            try:
                value = json.loads(receipt.get(key) or "[]")
            except ValueError:
                gaps.append(f"历史{key}不可解析")
                continue
            if not isinstance(value, list):
                gaps.append(f"历史{key}不是数组")
                continue
            sections.append((key, value))
        try:
            assertions = json.loads(receipt.get("assertions_json") or "[]")
        except ValueError:
            gaps.append("历史assertions_json不可解析")
            assertions = []
        for assertion in assertions if isinstance(assertions, list) else []:
            if isinstance(assertion, dict) and isinstance(assertion.get("evidence"), list):
                sections.append(("assertions.evidence", assertion["evidence"]))
        for section, items in sections:
            for item in items:
                if not isinstance(item, dict):
                    gaps.append(f"{section}条目格式异常")
                    continue
                if item.get("hashMismatch") is True:
                    gaps.append(f"{section}历史摘要冲突")
                    continue
                path = str(item.get("path") or "")
                digest = str(item.get("sha256") or "")
                if not path:
                    continue
                try:
                    data = Path(path).read_bytes()
                except OSError:
                    gaps.append(f"{section}文件不可读：{Path(path).name}")
                    continue
                if not valid_sha256(digest) or hashlib.sha256(data).hexdigest() != digest.lower():
                    gaps.append(f"{section}文件字节已变化：{Path(path).name}")
        return gaps

    def _historical_digest_gaps(self, receipt: dict[str, Any]) -> list[str]:
        """历史已接受的交回若摘要为空/null/非法，必须待核，不能沿用验收。"""
        gaps: list[str] = []
        content = str(receipt.get("content_sha256") or "")
        if not valid_sha256(content):
            gaps.append("历史交回缺少有效内容摘要")
        for key in ("evidence_json", "artifacts_json"):
            try:
                items = json.loads(receipt.get(key) or "[]")
            except ValueError:
                gaps.append(f"历史交回 {key} 无法解析")
                continue
            for index, item in enumerate(items if isinstance(items, list) else []):
                if not isinstance(item, dict):
                    gaps.append(f"历史交回 {key}[{index}] 格式不合法")
                    continue
                if item.get("hashMismatch"):
                    gaps.append(f"历史交回 {key}[{index}] 声明摘要与实际内容不一致")
                if "sha256" in item and not valid_sha256(str(item.get("sha256") or "")):
                    gaps.append(f"历史交回 {key}[{index}] 摘要为空/null/非法")
        try:
            assertions = json.loads(receipt.get("assertions_json") or "[]")
        except ValueError:
            gaps.append("历史交回断言无法解析")
        else:
            for assertion in assertions if isinstance(assertions, list) else []:
                if not isinstance(assertion, dict):
                    continue
                for ev in assertion.get("evidence") or []:
                    if not isinstance(ev, dict):
                        continue
                    if ev.get("hashMismatch"):
                        gaps.append("历史交回嵌套证据声明摘要与实际内容不一致")
                    if "sha256" in ev and not valid_sha256(str(ev.get("sha256") or "")):
                        gaps.append("历史交回嵌套证据摘要为空/null/非法")
                        break
        return gaps

    def _attempt_receipt(self, task_id: str, role: str, attempt_no: int, kind: str,
                         state: str | None = None) -> dict[str, Any] | None:
        rows = [row for row in self.store.rows("receipts", task_id=task_id, role=role)
                if row.get("kind") == kind
                and str(row.get("attempt_no")) == str(attempt_no)
                and (state is None or row.get("state") == state)]
        return max(rows, key=lambda row: (row.get("created_at", ""), row.get("receipt_id", ""))) \
            if rows else None

    def _latest_receipt(self, task_id: str, role: str, kind: str, state: str | None = None) -> dict[str, Any] | None:
        rows = [r for r in self.store.rows("receipts", task_id=task_id, role=role)
                if r["kind"] == kind and (state is None or r["state"] == state)]
        rows.sort(key=lambda item: item["created_at"])
        return rows[-1] if rows else None

    @_state_locked
    @_serialized
    def review(self, *, task_id: str, role: str, decision: str, note: str = "",
               attempt_no: int | None = None, handback_id: str = "",
               receipt_id: str = "", actor: str | None = None) -> dict[str, Any]:
        actor = self._resolve_controller_actor(actor, "评审/验收", task_id=task_id)
        if not self._plan_confirmed(task_id):
            raise DomainError("plan_unconfirmed", "任务计划尚未确认（或范围已变更待重审），禁止评审",
                              exit_code=EXIT_BLOCKED)
        if decision not in ("accept", "reject"):
            raise DomainError("bad_review", "decision 只能是 accept 或 reject", exit_code=EXIT_USAGE)
        if attempt_no is None or not str(handback_id).strip():
            raise DomainError("review_binding_required",
                              "评审必须指定实际看过的尝试号（--attempt）和交回回执（--handback-id）",
                              exit_code=EXIT_USAGE)
        branch = self.branch(task_id, role)
        if int(attempt_no) != int(branch["current_attempt"] or 0):
            raise DomainError("stale_attempt",
                              f"评审轮次 a{attempt_no} 不是当前轮次 a{branch['current_attempt']}")
        if self.task(task_id)["status"] not in TERMINAL_TASK_STATES:
            attempt = self.attempt(task_id, role, int(attempt_no))
            binding = self.binding(branch.get("session_key") or role) or {}
            if not self._same_attempt_target(attempt, binding):
                raise DomainError("rebound_requires_new_attempt", "当前绑定已变化，旧评审只留档",
                                  exit_code=EXIT_BLOCKED)
        # 幂等检查先于状态检查：同回执重试应返回 duplicate，而不是把成功误判为失败。
        payload = {"task_id": task_id, "role": role, "decision": decision, "note": note,
                   "attempt_no": int(attempt_no), "handback_id": str(handback_id).strip()}
        payload_sha = digest(payload)
        rid = receipt_id.strip() or f"V-{payload_sha[:16]}"
        existing = self.store.row("receipts", receipt_id=rid)
        if existing:
            if existing["payload_sha256"] != payload_sha:
                self._reject_receipt(task_id=task_id, role=role,
                                     attempt_no=int(attempt_no),
                                     rid=f"{rid}-conflict", payload_sha=payload_sha,
                                     detail="同评审回执 ID 内容不一致", actor=actor or self.control_role)
                raise DomainError("receipt_conflict", f"评审回执 {rid} 已存在且内容不同")
            ok_state = existing["state"] == "accepted"
            if ok_state and decision == "accept":
                handback = self._latest_receipt(task_id, role, "handback", "accepted")
                if handback:
                    gaps = self._historical_digest_gaps(handback)
                    gaps.extend(self._historical_artifact_gaps(handback))
                    if gaps:
                        raise DomainError("needs_verification",
                                          "历史交回摘要待核，不能确认评审：" + "；".join(gaps),
                                          exit_code=EXIT_BLOCKED, gaps=gaps)
            return {"ok": ok_state, "applied": False, "duplicate": True,
                    "code": existing["state"], "receipt": existing}
        if self.task(task_id)["status"] == "pool_closed":
            raise DomainError("task_closed", "任务已结束，不能添加评审", exit_code=EXIT_BLOCKED)
        if branch["status"] != "handed_back":
            raise DomainError("not_awaiting_review",
                              f"{role} 分支状态 {branch['status']}，不在待评审状态")
        if branch.get("handback_state") != "final":
            raise DomainError("handback_not_final",
                              f"{role} 交回状态 {branch.get('handback_state') or '未记录'}，"
                              "只有最终交回可评审")
        latest_handback = self._latest_receipt(task_id, role, "handback", "accepted")
        if (not latest_handback or latest_handback["attempt_no"] != branch["current_attempt"]
                or latest_handback["receipt_id"] != str(handback_id).strip()):
            raise DomainError("handback_mismatch",
                              f"{role} 指定的交回 {handback_id} 不是当前轮次最近一次交回，拒绝评审")
        review_attempt = self.attempt(task_id, role, int(attempt_no))
        if review_attempt.get("worktree_json"):
            self._assert_pinned_worktree(review_attempt, latest_handback)
        historical = self._historical_digest_gaps(latest_handback)
        if historical:
            raise DomainError("needs_verification",
                              f"{role} 历史交回摘要待核：" + "；".join(historical),
                              exit_code=EXIT_BLOCKED, gaps=historical)
        drift = self._artifact_drift(task_id, role, int(attempt_no), str(handback_id).strip())
        if drift:
            stale = {"receipt_id": rid, "task_id": task_id, "role": role,
                     "attempt_no": str(attempt_no), "kind": "review",
                     "payload_sha256": payload_sha, "state": "rejected",
                     "detail": "工件漂移，评审失效：" + "；".join(drift),
                     "refs": "", "assertions_json": "", "evidence_json": "",
                     "artifacts_json": "", "content_sha256": "", "run_no": "",
                     "handback_id": str(handback_id).strip(), "source": self.source,
                     "created_at": utcnow()}
            branch_row = self._branch_put(task_id, role, status="rework",
                                          review_state="rejected",
                                          blocker="工件内容变化，需重新交回")
            task_row = self._task_status_after(task_id, "collecting")
            self._record("review.artifact_drift",
                         rows={"receipts": stale, "branches": branch_row, "tasks": task_row},
                         task_id=task_id, role=role, actor=actor or self.control_role,
                         check_controller=True)
            raise DomainError("artifact_drift", "工件内容变化，评审依据失效",
                              exit_code=EXIT_BLOCKED, gaps=drift)
        state = "accepted" if decision == "accept" else "rejected"
        receipt = {"receipt_id": rid, "task_id": task_id, "role": role,
                   "attempt_no": str(branch["current_attempt"]), "kind": "review",
                   "payload_sha256": payload_sha, "state": state, "detail": note[:500],
                   "refs": "", "assertions_json": "", "evidence_json": "", "artifacts_json": "",
                   "run_no": "", "handback_id": str(handback_id).strip(), "source": self.source,
                   "created_at": utcnow()}
        if decision == "accept":
            branch_row = self._branch_put(task_id, role, status="reviewed", review_state="accepted", blocker="")
        else:
            branch_row = self._branch_put(task_id, role, status="rework", review_state="rejected",
                                          blocker=note or "评审未通过，等待返工")
        task_row = self._task_status_after(task_id, "collecting")
        self._record("review.recorded", rows={"receipts": receipt, "branches": branch_row, "tasks": task_row},
                     task_id=task_id, role=role, actor=actor or self.control_role,
                     check_controller=True)
        return {"ok": True, "applied": True, "receipt": receipt}

    @_serialized
    def accept_task(self, *, task_id: str, note: str = "", actor: str | None = None,
                    acceptor_token: str = "",
                    acceptor_grant: dict[str, Any] | None = None,
                    pipe_caller_token: Any = None) -> dict[str, Any]:
        # 最终验收权严格保留由 Codex 独立执行（与轮换派工主控解耦）
        # 省略 --actor 时继承账本当前主控身份，绝不静默伪装为 codex！
        live_role, live_gen = self._read_live_control_state()
        if live_role == "codex" and (self._bound_control_role != "codex" or self._bound_control_gen != live_gen):
            raise DomainError("controller_stale", "当前实例持有的主控代次已过期，拒绝执行终验", exit_code=EXIT_BLOCKED)
        eff = live_role if actor is None else str(actor).strip().lower()
        if eff != "codex":
            raise DomainError("only_codex", f"只有 Codex 可以执行最终验收合并（当前调用身份：{eff}）")
        eff_grant = acceptor_grant
        if eff_grant is None and isinstance(self._active_operation_grant, dict):
            if str(self._active_operation_grant.get("action") or "").strip() == "accept_task":
                eff_grant = self._active_operation_grant
        # 无论当前主控是 Codex 还是 Antigravity，真实模式、轮换主控或已配置独立终验信任根时，
        # 均强制核验独立 acceptor_trust_root（与通用 bindings.manifest_hash 彻底分权）。
        with self.store.connect() as conn_check:
            if self.source == 'real' and self._shared_ledger_test:
                conn_check.execute('BEGIN')
            final_approval_id = self._verify_acceptor_trust_root_in_tx(
                conn_check, live_role=live_role, live_gen=live_gen,
                acceptor_token=acceptor_token,
                acceptor_grant=eff_grant, task_id=task_id, consume_nonce=False,
                pipe_caller_token=pipe_caller_token,
            )
        def final_event_row(task_row, kind):
            if self.source != 'real' or not self._shared_ledger_test:
                return task_row, None
            if not final_approval_id or not isinstance(eff_grant, dict):
                raise DomainError('approval_decision_required', '共享终验缺少本次批准', exit_code=EXIT_BLOCKED)
            nonce = str(eff_grant.get('nonce') or '')
            stamped = {**task_row, '_final_approval': {'request_id': final_approval_id,
                       'nonce_sha256': hashlib.sha256(nonce.encode('utf-8')).hexdigest()}}
            def link(conn, event_seq):
                from .shared_final_approvals import link_result
                link_result(conn, final_approval_id, event_seq, task_id=task_id, kind=kind)
            return stamped, link
        if live_role != "codex" or self.source == "real":
            codex_binding = self.binding("codex") or {}
            err_code = "codex_identity_unverified" if live_role != "codex" else "only_codex"
            if (not codex_binding
                    or codex_binding.get("transport") != "self"
                    or str(codex_binding.get("revoked_at") or "").strip()):
                raise DomainError(err_code, "最终验收要求有效且未撤销的 Codex self 绑定", exit_code=EXIT_BLOCKED)
            exp = parse_timestamp(str(codex_binding.get("valid_until") or ""))
            if exp is not None and datetime.now(timezone.utc) > exp:
                raise DomainError(err_code, "Codex 绑定已过期，拒绝最终验收", exit_code=EXIT_BLOCKED)
        if not self._plan_confirmed(task_id):
            raise DomainError("plan_unconfirmed", "任务计划尚未确认（或范围已变更待重审），禁止最终验收",
                              exit_code=EXIT_BLOCKED)
        actor = eff
        task = self.task(task_id)
        if task["acceptance_state"] == "accepted":
            accepted_gaps: list[str] = []
            for branch in self.store.rows("branches", task_id=task_id):
                handback = self._latest_receipt(task_id, branch["role"], "handback", "accepted")
                if handback:
                    accepted_gaps.extend(self._historical_digest_gaps(handback))
                    accepted_gaps.extend(self._historical_artifact_gaps(handback))
                    accepted_attempt = self.attempt(task_id, branch["role"], int(branch["current_attempt"]))
                    if accepted_attempt.get("worktree_json"):
                        try:
                            self._assert_pinned_worktree(accepted_attempt, handback)
                        except DomainError as exc:
                            accepted_gaps.append(str(exc))
            if accepted_gaps:
                raise DomainError("needs_verification",
                                  "历史交回摘要待核，不能确认已接受：" + "；".join(accepted_gaps),
                                  exit_code=EXIT_BLOCKED, gaps=accepted_gaps)
            return {"ok": True, "applied": False, "duplicate": True, "task": task}
        if self._cancel_locked(task):
            raise DomainError("task_closed", "取消中的任务不能验收", exit_code=EXIT_BLOCKED)
        seen_accept_identities: set[tuple[str, str]] = set()
        for entry in self.plan(task_id):
            bound = self.binding(entry["session"]) or {}
            if not bound.get("host") or not bound.get("session_id"):
                continue
            ident = canonical_identity(bound["host"], bound["session_id"])
            if ident in seen_accept_identities:
                raise DomainError("bad_plan", "验收时发现两条分支指向同一宿主/会话身份",
                                  exit_code=EXIT_BLOCKED)
            seen_accept_identities.add(ident)
        historical_gaps: list[str] = []
        for branch in self.store.rows("branches", task_id=task_id):
            handback = self._latest_receipt(task_id, branch["role"], "handback", "accepted")
            if handback:
                historical_gaps.extend(self._historical_digest_gaps(handback))
        if historical_gaps:
            raise DomainError("needs_verification",
                              "历史交回摘要待核，不能最终验收：" + "；".join(historical_gaps),
                              exit_code=EXIT_BLOCKED, gaps=historical_gaps)
        drift: list[str] = []
        for branch in self.store.rows("branches", task_id=task_id):
            review_receipt = self._latest_receipt(task_id, branch["role"], "review", "accepted")
            if not review_receipt:
                continue
            drift.extend(self._artifact_drift(task_id, branch["role"],
                                              int(review_receipt["attempt_no"]),
                                              str(review_receipt.get("handback_id") or "")))
        if drift:
            superseded = []
            reset_branches = []
            for branch in self.store.rows("branches", task_id=task_id):
                review_receipt = self._latest_receipt(task_id, branch["role"], "review", "accepted")
                if not review_receipt:
                    continue
                stale = dict(review_receipt)
                stale.update(state="superseded", detail="最终验收前工件漂移，评审失效",
                             updated_at=utcnow())
                superseded.append(stale)
                reset_branches.append(self._branch_put(
                    task_id, branch["role"], status="rework", review_state="pending",
                    handback_state="", blocker="工件内容变化，需重新交回"))
            row = self._task_put(task_id, acceptance_state="pending", accepted_at="",
                                 status="collecting", blocker="工件漂移，验收依据失效")
            def _drift_tx_guard(conn: sqlite3.Connection) -> None:
                self._ensure_control_tables(conn)
                got_ctrl = conn.execute("SELECT control_role, generation FROM control_state WHERE id = 1").fetchone()
                tx_live_role = str(got_ctrl[0]).strip().lower() if got_ctrl else live_role
                tx_live_gen = int(got_ctrl[1]) if got_ctrl else live_gen
                approval_id = self._verify_acceptor_trust_root_in_tx(
                    conn, live_role=tx_live_role, live_gen=tx_live_gen,
                    acceptor_token=acceptor_token,
                    acceptor_grant=eff_grant, task_id=task_id,
                    consume_nonce=self.source == "real" and self._shared_ledger_test,
                    pipe_caller_token=pipe_caller_token,
                )
                if self.source == "real" and self._shared_ledger_test and approval_id != final_approval_id:
                    raise DomainError("approval_decision_required", "终验批准已变更", exit_code=EXIT_BLOCKED)

            event_row, event_link = final_event_row(row, "drift")
            self._record("task.artifact_drift",
                         rows={"receipts": superseded, "tasks": event_row,
                               "branches": reset_branches},
                         task_id=task_id, actor=actor or self.control_role,
                         extra_tx=_drift_tx_guard, after_event=event_link)
            raise DomainError("artifact_drift", "最终验收前工件内容变化，旧评审失效",
                              exit_code=EXIT_BLOCKED, gaps=drift)
        if self._cancel_locked(task):
            raise DomainError("task_closed", "取消中的任务不能验收", exit_code=EXIT_BLOCKED)
        branches = self.store.rows("branches", task_id=task_id)
        lead, read_only = 'codex', frozenset()
        if self._shared_ledger_test:
            from .shared_final import task_routing, validate_read_only_branch
            with self.store.connect() as conn:
                conn.execute('BEGIN')
                lead, read_only, _ = task_routing(conn, task_id)
                for role in read_only:
                    validate_read_only_branch(conn, task_id, role)
            branches = [branch for branch in branches if branch['role'] not in read_only]
        gaps = [f"{b['role']} 评审={b['review_state']}" for b in branches if b["review_state"] != "accepted"]
        for branch in branches:
            role = branch["role"]
            if branch["status"] != "reviewed":
                gaps.append(f"{role} 当前状态 {branch['status']}，不是已评审")
            review_receipt = self._latest_receipt(task_id, role, "review", "accepted")
            if not review_receipt or review_receipt["attempt_no"] != branch["current_attempt"]:
                gaps.append(f"{role} 评审回执不属于当前轮次 a{branch['current_attempt']}")
            attempt = self.attempt(task_id, role, int(branch["current_attempt"] or 0)) \
                if int(branch["current_attempt"] or 0) > 0 else None
            if not attempt or attempt["state"] != "handed_back":
                gaps.append(f"{role} 当前轮次未处于已交回状态")
            if branch["status"] == "blocked":
                gaps.append(f"{role} 分支阻塞：{branch['blocker']}")
            if branch.get("handback_state") != "final":
                gaps.append(f"{role} 交回状态不是最终交回")
            if attempt:
                binding = self.binding(branch.get("session_key") or role) or {}
                if not self._same_attempt_target(attempt, binding):
                    gaps.append(f"{role} 尝试冻结的宿主/会话与当前绑定不一致，需重新交回")
        active_messages = [m for m in self.store.rows("messages", task_id=task_id)
                           if m["state"] in ("queued", "delivering", "unknown")]
        if active_messages:
            gaps.append(f"仍有 {len(active_messages)} 条消息未送达/未读回，不能验收")
        if self.source == "real":
            entries = self.plan(task_id)
            if self._shared_ledger_test:
                try:
                    self._require_six_host_plan(
                        entries, lead_role=lead, allow_pool_solo=self._committed_pool(task_id),
                        allow_subset=self._production_mode,
                        allow_codex_solo='codex' in getattr(self, '_headless_runner_roles', ()),
                        allow_zcode=self._zcode_registered(),
                    )
                except DomainError:
                    gaps.append("同账本计划角色无效")
            for entry in entries:
                binding = self.binding(entry["session"]) or {}
                if (not self._shared_ledger_test and self._is_controller(entry["participant"])) or (
                    entry["participant"] == "codex"
                    and entry["session"] == "codex"
                    and binding.get("transport") == "self"
                    and not str(binding.get("revoked_at") or "").strip()
                ):
                    continue
                if self._shared_ledger_test:
                    if (entry["participant"] != entry["harness"] or entry["session"] != entry["harness"]
                            or (entry["harness"] not in ("dsh", "opencode", "kimiwork", "kimicode", "antigravity")
                                and not (entry["harness"] == "zcode" and self._zcode_registered()))
                            or binding.get("transport") != "mcp-claim"):
                        gaps.append(f"{entry['participant']} 不属于已登记的同账本试点端点")
                    continue  # Approval and sealed-worktree evidence is checked in the commit transaction.
                bridge_binding = binding.get("transport") in ("bridge", "antigravity-wake")
                if entry["harness"] == "dsh" and binding.get("transport") == "mcp-claim":
                    branch = self.branch(task_id, entry["participant"])
                    attempt_no = int(branch["current_attempt"] or 0)
                    if attempt_no:
                        attempt = self.attempt(task_id, branch["role"], attempt_no)
                        bridge_binding = bool(self._native_mcp_dispatch(attempt, binding)
                                              and self._message_scope(task_id, branch))
                if not bridge_binding or self.adapters.transport(entry["harness"]) not in ("bridge", "antigravity-wake"):
                    gaps.append(f"{entry['participant']} 真实来源要求桥接或原生唤醒适配器"
                                f"（绑定 {binding.get('transport') or '未绑定'}）")
        if gaps:
            raise DomainError("branches_not_accepted", "仍有分支未通过评审", gaps=gaps, exit_code=EXIT_BLOCKED)
        row = self._task_put(task_id, acceptance_state="accepted", status="accepted",
                             accepted_at=utcnow(), blocker="")

        def _accept_tx_guard(conn: sqlite3.Connection) -> None:
            self._ensure_control_tables(conn)
            trow = conn.execute(
                "SELECT cancel_state, status, acceptance_state FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if trow and (str(trow[0] or "none") != "none"
                         or str(trow[1] or "") in ("cancel_requested", "cancelled", "pool_closed")):
                raise DomainError("task_closed", "事务提交前检测到任务进入取消流程，拒绝终验", exit_code=EXIT_BLOCKED)
            if trow and str(trow[2] or "") == "accepted":
                raise DomainError("already_accepted", "事务提交前检测到任务已完成终验，拒绝重复写入", exit_code=EXIT_BLOCKED)
            prow = conn.execute("SELECT confirmed FROM plan_confirmations WHERE task_id = ?", (task_id,)).fetchone()
            if ((prow is not None and not bool(prow[0]))
                    or (self._shared_ledger_test and (prow is None or type(prow[0]) is not int or prow[0] != 1))):
                raise DomainError("plan_unconfirmed", "事务提交前检测到任务计划尚未确认，拒绝终验", exit_code=EXIT_BLOCKED)
            # 同事务实时复核所有分支评审状态、当前尝试冻结目标与绑定一致性，以及无未完结消息
            tx_branches = conn.execute(
                "SELECT role, status, review_state, current_attempt, session_key, handback_state "
                "FROM branches WHERE task_id = ?", (task_id,),
            ).fetchall()
            if self._shared_ledger_test:
                plan_row = conn.execute("SELECT plan_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                tx_plan = self.normalize_plan(json.loads(plan_row[0])) if plan_row and plan_row[0] else []
                self._require_six_host_plan(
                    tx_plan, lead_role=lead, allow_pool_solo=self._committed_pool(task_id, conn=conn),
                    allow_subset=self._production_mode,
                    allow_codex_solo='codex' in getattr(self, '_headless_runner_roles', ()),
                    allow_zcode=self._zcode_registered(),
                )
                if (len(tx_branches) != len(tx_plan)
                        or {row[0] for row in tx_branches} != {row["participant"] for row in tx_plan}):
                    raise DomainError("branches_not_accepted", "事务中计划或分支不完整", exit_code=EXIT_BLOCKED)
            for tb in tx_branches:
                if tb[0] in read_only:
                    validate_read_only_branch(conn, task_id, tb[0])
                    continue
                if str(tb[1] or "") != "reviewed" or str(tb[2] or "") != "accepted" or str(tb[5] or "") != "final":
                    raise DomainError("branches_not_accepted", f"事务提交前分支 {tb[0]} 状态已变化，拒绝终验", exit_code=EXIT_BLOCKED)
                att_no_tx = str(tb[3] or "0")
                ta = conn.execute(
                    "SELECT state, target_host, target_session_id, binding_generation, worktree_json "
                    "FROM attempts WHERE task_id = ? AND role = ? AND attempt_no = ?",
                    (task_id, tb[0], att_no_tx),
                ).fetchone()
                if not ta or str(ta[0] or "") != "handed_back":
                    raise DomainError("branches_not_accepted", f"事务提交前分支 {tb[0]} 尝试非已交回态，拒绝终验", exit_code=EXIT_BLOCKED)
                skey_tx = str(tb[4] or tb[0])
                tb_bind = conn.execute(
                    "SELECT host, session_id, generation, revoked_at FROM bindings WHERE role = ?", (skey_tx,)
                ).fetchone()
                if tb_bind:
                    if (str(ta[1] or "") != str(tb_bind[0] or "")
                            or str(ta[2] or "") != str(tb_bind[1] or "")
                            or str(ta[3] or "0") != str(tb_bind[2] or "0")):
                        raise DomainError("branches_not_accepted", f"事务提交前分支 {tb[0]} 绑定已变更，拒绝终验", exit_code=EXIT_BLOCKED)
                if self.source == "real" or ta[4]:
                    self._assert_binding_active_in_tx(conn, skey_tx, str(ta[3] or "0"))
                    reviewed = conn.execute(
                        "SELECT handback_id FROM receipts WHERE task_id=? AND role=? AND attempt_no=? "
                        "AND kind='review' AND state='accepted' ORDER BY created_at DESC, receipt_id DESC LIMIT 1",
                        (task_id, tb[0], att_no_tx),
                    ).fetchone()
                    receipt = conn.execute(
                        "SELECT * FROM receipts WHERE receipt_id=? AND task_id=? AND role=? AND attempt_no=? "
                        "AND kind='handback' AND state='accepted'",
                        (reviewed[0] if reviewed else "", task_id, tb[0], att_no_tx),
                    ).fetchone()
                    if receipt is None:
                        raise DomainError("branches_not_accepted", "事务提交前找不到当前评审对应的交回", exit_code=EXIT_BLOCKED)
                    pinned = dict(receipt)
                    if self._shared_ledger_test:
                        attempt_row = conn.execute(
                            "SELECT * FROM attempts WHERE task_id=? AND role=? AND attempt_no=?",
                            (task_id, tb[0], att_no_tx),
                        ).fetchone()
                        attempt_meta_tx = json.loads(attempt_row["worktree_json"] or "{}") if attempt_row else {}
                        codex_headless_tx = tb[0] == "codex" and attempt_meta_tx.get("execution_origin") == "headless_cli"
                        if tb[0] != lead or codex_headless_tx:
                            bound_row = conn.execute("SELECT * FROM bindings WHERE role=?", (skey_tx,)).fetchone()
                            if not attempt_row or not bound_row:
                                raise DomainError("branches_not_accepted", "终验端点或尝试缺失", exit_code=EXIT_BLOCKED)
                            self._verify_shared_handback(conn, task_id, tb[0], dict(bound_row), dict(attempt_row), pinned)
                        elif ta[4]:
                            self._assert_pinned_worktree(dict(attempt_row) if attempt_row else None, pinned)
                    elif ta[4]:
                        attempt_row = self.attempt(task_id, tb[0], int(att_no_tx))
                        self._assert_pinned_worktree(attempt_row, pinned)
                    byte_gaps = self._historical_digest_gaps(pinned) + self._receipt_artifact_drift(tb[0], pinned)
                    if byte_gaps:
                        raise DomainError("artifact_drift", "终验提交前复核工件失败",
                                          exit_code=EXIT_BLOCKED, gaps=byte_gaps)
            pending_msg = conn.execute(
                "SELECT count(*) FROM messages WHERE task_id = ? AND state IN ('queued', 'delivering', 'unknown')",
                (task_id,),
            ).fetchone()
            if pending_msg and int(pending_msg[0]) > 0:
                raise DomainError("branches_not_accepted", "事务提交前存在未完结消息，拒绝终验", exit_code=EXIT_BLOCKED)
            if self._production_mode:
                from .pool_runtime import verify_final_worktrees
                from .shared_task_start import approved_card

                card = approved_card(conn, task_id)
                if card and "cards" in card["draft"]:
                    verify_final_worktrees(self, conn, task_id, card["draft"])
            got_ctrl = conn.execute("SELECT control_role, generation FROM control_state WHERE id = 1").fetchone()
            tx_live_role = str(got_ctrl[0]).strip().lower() if got_ctrl else live_role
            tx_live_gen = int(got_ctrl[1]) if got_ctrl else live_gen
            approval_id = self._verify_acceptor_trust_root_in_tx(
                conn, live_role=tx_live_role, live_gen=tx_live_gen,
                acceptor_token=acceptor_token,
                acceptor_grant=eff_grant, task_id=task_id, consume_nonce=True,
                pipe_caller_token=pipe_caller_token,
            )
            if self.source == "real" and self._shared_ledger_test and approval_id != final_approval_id:
                raise DomainError("approval_decision_required", "终验批准已变更", exit_code=EXIT_BLOCKED)

        event_row, event_link = final_event_row(row, "accepted")
        self._record("task.accepted", rows={"tasks": event_row}, task_id=task_id, actor=actor or self.control_role,
                     extra_tx=_accept_tx_guard, after_event=event_link)
        return {"ok": True, "applied": True, "task": row}

    # ---- 消息 ----
    def _message_receipt(self, *, message: dict[str, Any], result: dict[str, Any],
                         task_id: str, role: str) -> dict[str, Any] | None:
        """只接受该消息自己的回执：delivery_id / host / session 必须逐项匹配。"""
        receipt = result.get("receipt")
        if not isinstance(receipt, dict):
            return None
        if str(receipt.get("delivery_id") or "") != str(message["delivery_id"] or ""):
            return None
        if str(receipt.get("host") or "") != str(message["target_host"] or ""):
            return None
        if str(receipt.get("session_id") or "") != str(message["target_session_id"] or ""):
            return None
        return {
            "receipt_id": str(receipt.get("receipt_id") or f"MR-{message['msg_id']}"),
            "message_id": message["msg_id"], "task_id": task_id, "role": role,
            "attempt_no": str(message["attempt_no"]), "host": message["target_host"],
            "session_id": message["target_session_id"],
            "delivery_id": message["delivery_id"],
            "observed_at": str(receipt.get("observed_at") or utcnow()),
            "evidence_json": canonical(receipt.get("evidence") or {}),
            "source": self.source,
        }

    def _apply_message_delivery(self, *, task_id: str, message: dict[str, Any], result: dict[str, Any],
                                actor: str, extra_tx: Any = None) -> dict[str, Any]:
        state = str(result.get("state") or "failed")
        row = dict(message)
        receipt_row: dict[str, Any] | None = None
        if state == "delivered":
            receipt_row = self._message_receipt(message=row, result=result, task_id=task_id,
                                                role=row["to_role"])
            if receipt_row:
                row.update(state="delivered", receipt_id=receipt_row["receipt_id"],
                           detail=str(result.get("detail") or "已送达"), queued_reason="",
                           updated_at=utcnow())
            else:
                row.update(state="needs_verification", detail="缺少该消息自己的送达回执",
                           updated_at=utcnow())
        elif state == "queued":
            row.update(state="queued", queued_reason=str(result.get("detail") or "宿主忙，已排队"),
                       detail="", updated_at=utcnow())
        elif state == "unknown":
            row.update(state="unknown", detail=str(result.get("detail") or "投递结果未知"),
                       updated_at=utcnow())
        else:
            row.update(state="blocked", detail=str(result.get("detail") or "消息投递失败"),
                       updated_at=utcnow())
        rows: dict[str, Any] = {"messages": row}
        if receipt_row:
            rows["message_receipts"] = receipt_row
        self._record("message.delivery", rows=rows, task_id=task_id, role=row["to_role"],
                     actor=actor or self.control_role, extra_tx=extra_tx)
        return row

    def send_message(self, *, task_id: str, from_role: str, to_role: str, kind: str, body: str,
                     refs: Iterable[str] = (), msg_id: str = "", actor: str | None = None,
                     pull_scopes: tuple[str, str] | None = None,
                     extra_tx: Any = None) -> dict[str, Any]:
        actor = actor or from_role
        if actor != from_role:
            raise DomainError("actor_mismatch", "消息的发送者与执行身份不一致")
        participants = self.participants(task_id)
        if (from_role not in participants or to_role not in participants
                or from_role == to_role):
            raise DomainError("bad_route", "发送方/接收方必须是派工单里的两个不同参与者",
                              exit_code=EXIT_USAGE)
        if kind not in MESSAGE_KINDS:
            raise DomainError("bad_kind", f"消息类型只能是 {MESSAGE_KINDS}", exit_code=EXIT_USAGE)
        if not body.strip():
            raise DomainError("empty_message", "消息正文不能为空", exit_code=EXIT_USAGE)
        ref_list = list(refs)
        reply_refs = [str(ref) for ref in ref_list if str(ref).startswith("reply-to:")]
        if kind == "answer" and len(reply_refs) != 1:
            raise DomainError("answer_binding_required",
                              "answer 必须且只能显式绑定一条原消息 reply-to:<msg_id>",
                              exit_code=EXIT_USAGE)
        if len(reply_refs) > 1:
            raise DomainError("reserved_ref", "一条答复只能绑定一个问题", exit_code=EXIT_USAGE)
        for ref in reply_refs:
            original_id = str(ref).split(":", 1)[1]
            original = self.store.row("messages", msg_id=original_id)
            if kind != "answer" or not original:
                raise DomainError("reserved_ref", "reply-to: 只能由 answer 通道绑定已存在消息",
                                  exit_code=EXIT_USAGE)
            if original["kind"] == "answer":
                raise DomainError("cannot_answer_answer", "不能回答一条回答", exit_code=EXIT_USAGE)
            if original["state"] != "delivered":
                raise DomainError("message_not_delivered",
                                  f"消息 {original_id} 尚未确认送达，不能回答",
                                  exit_code=EXIT_BLOCKED)
            if (original["task_id"] != task_id or original["to_role"] != from_role
                    or original["from_role"] != to_role):
                raise DomainError("bad_route", "回答的发送/接收方与原消息不一致",
                                  exit_code=EXIT_USAGE)
            branch = self.branch(task_id, from_role)
            if str(original["attempt_no"]) != str(branch["current_attempt"]):
                raise DomainError("stale_message",
                                  "消息绑定轮次与当前尝试不一致，旧消息只能留档",
                                  exit_code=EXIT_BLOCKED)
            binding = self.binding(branch.get("session_key") or from_role) or {}
            if (original["target_session_id"] != binding.get("session_id")
                    or original["target_host"] != binding.get("host")):
                raise DomainError("stale_message",
                                  "消息目标会话与当前绑定不一致，旧消息只能留档",
                                  exit_code=EXIT_BLOCKED)
            for message in self.store.rows("messages", task_id=task_id):
                if ref in json.loads(message["refs"] or "[]"):
                    raise DomainError("already_answered",
                                      f"消息 {original_id} 已被回答", exit_code=EXIT_BLOCKED)
        payload = {"task_id": task_id, "from": from_role, "to": to_role,
                   "kind": kind, "body": body, "refs": ref_list}
        if pull_scopes:
            payload["scopes"] = pull_scopes
        payload_sha = digest(payload)
        mid = msg_id.strip() or f"M-{payload_sha[:16]}"
        existing = self.store.row("messages", msg_id=mid)
        if existing:
            if (existing["body"] != body or existing["to_role"] != to_role
                    or existing["from_role"] != from_role or existing["kind"] != kind
                    or existing["task_id"] != task_id or existing["refs"] != canonical(ref_list)
                    or (pull_scopes and (existing.get("from_scope"), existing.get("to_scope")) != pull_scopes)):
                raise DomainError("message_conflict", f"消息 ID {mid} 已存在且内容不同")
            delivered = existing["state"] == "delivered"
            return {"ok": delivered, "applied": False, "duplicate": True,
                    "code": None if delivered else "message_not_delivered",
                    "message": existing}
        branch = self.branch(task_id, to_role)
        attempt_no = int(branch["current_attempt"])
        harness = branch.get("harness") or to_role
        session_key = branch.get("session_key") or to_role
        binding = self.binding(session_key) or {}
        now = utcnow()
        delivery_id = f"{task_id}/{to_role}/a{attempt_no}/{mid}"
        row = {"msg_id": mid, "task_id": task_id, "from_role": from_role, "to_role": to_role,
               "kind": kind, "body": body, "refs": canonical(ref_list),
               "target_host": binding.get("host", ""),
               "target_session_id": binding.get("session_id", ""),
               "attempt_no": str(attempt_no), "delivery_id": delivery_id, "receipt_id": "",
               "state": "delivering", "queued_reason": "", "detail": "",
               "source": self.source, "created_at": now, "updated_at": now}
        if pull_scopes:
            # This receipt proves the atomic insertion into the intended inbox.
            # It is not evidence of a native prompt or Desktop delivery.
            local = self._message_receipt(
                message=row, task_id=task_id, role=to_role,
                result={"receipt": {"delivery_id": delivery_id, "host": row["target_host"],
                                    "session_id": row["target_session_id"],
                                    "evidence": {"method": "coordinator-inbox"}}})
            assert local is not None
            row.update(from_scope=pull_scopes[0], to_scope=pull_scopes[1],
                       state="delivered", detail="已进入接收端收件箱",
                       receipt_id=local["receipt_id"])
            self._record("message.inbox", rows={"messages": row, "message_receipts": local},
                         task_id=task_id, role=from_role, actor=actor or self.control_role,
                         extra_tx=extra_tx)
            return {"ok": True, "applied": True, "message": row}
        sender_scope = self._message_scope(task_id, self.branch(task_id, from_role))
        target_scope = self._message_scope(task_id, branch)
        if sender_scope and target_scope:
            row.update(from_scope=canonical(sender_scope), to_scope=canonical(target_scope))
        target_guard = self._delivery_destination_guard(
            task_id, to_role, attempt_no, binding, row["target_host"], row["target_session_id"],
            frozen_scope=row.get("to_scope") or "",
        )

        def send_guard(conn: sqlite3.Connection) -> None:
            if extra_tx is not None:
                extra_tx(conn)
            if target_guard is not None:
                target_guard(conn)

        written_guard = send_guard if extra_tx is not None or target_guard is not None else None
        # 投递前先持久化：崩溃后只能按这条消息自己的 delivery_id 读回，不能重派。
        self._record("message.created", rows={"messages": row}, task_id=task_id,
                     role=from_role, actor=actor or self.control_role, extra_tx=written_guard)
        task_now = self.task(task_id)
        if self._cancel_locked(task_now):
            row.update(state="blocked", detail="任务处于取消流程，消息不再投递",
                       updated_at=utcnow())
            self._record("message.delivery", rows={"messages": row}, task_id=task_id,
                         role=to_role, actor="system")
            return {"ok": False, "code": "cancel_locked", "message": row}
        attempt_row = self.attempt(task_id, to_role, attempt_no) if attempt_no > 0 else None
        if attempt_row and not self._same_attempt_target(attempt_row, binding):
            row.update(state="blocked",
                       detail="会话已换绑，旧消息只能留档；新目标必须走新尝试",
                       updated_at=utcnow())
            self._record("message.delivery", rows={"messages": row}, task_id=task_id,
                         role=to_role, actor="system")
            return {"ok": False, "code": "rebound_requires_new_attempt", "message": row}
        if attempt_no <= 0 or branch["status"] not in ("running", "queued", "claimed"):
            row.update(state="blocked", detail=f"接收端当前不可投递：{branch['status']}",
                       updated_at=utcnow())
            self._record("message.delivery", rows={"messages": row}, task_id=task_id,
                         role=to_role, actor="system")
            return {"ok": False, "code": "target_not_ready", "message": row}
        envelope = {"task_id": task_id, "role": to_role, "attempt_no": attempt_no,
                    "dispatch_id": f"{task_id}/{to_role}/a{attempt_no}", "kind": "message",
                    "msg_id": mid, "delivery_id": delivery_id, "from_role": from_role,
                    "body": body, "refs": list(refs),
                    "harness": harness, "session_key": session_key,
                    "host": binding.get("host", ""), "session_id": binding.get("session_id", ""),
                    "account": binding.get("account", ""), "workspace": binding.get("workspace", ""),
                    "binding_verified": binding.get("verified", "0"), "source": self.source}
        self._check_delivery_destination_now(written_guard)
        result = self.adapters.deliver(harness, session_key, envelope)
        row = self._apply_message_delivery(task_id=task_id, message=row, result=result,
                                           actor="system", extra_tx=written_guard)
        return {"ok": row["state"] == "delivered", "message": row,
                "code": None if row["state"] == "delivered" else row["state"]}

    @_state_locked
    @_serialized
    def verify_message(self, *, task_id: str, msg_id: str, actor: str | None = None) -> dict[str, Any]:
        self._check_pending_op_guard_now()
        message = self.store.row("messages", msg_id=msg_id)
        if not message or message["task_id"] != task_id:
            raise DomainError("message_not_found", f"消息不存在：{msg_id}")
        if message["state"] not in ("unknown", "needs_verification", "delivering", "queued"):
            raise DomainError("not_verifiable", f"消息状态 {message['state']} 不需要读回")
        branch = self.branch(task_id, message["to_role"])
        harness = branch.get("harness") or message["to_role"]
        session_key = branch.get("session_key") or message["to_role"]
        binding = self.binding(session_key) or {}
        envelope = {"task_id": task_id, "role": message["to_role"],
                    "attempt_no": int(message["attempt_no"]),
                    "dispatch_id": f"{task_id}/{message['to_role']}/a{message['attempt_no']}",
                    "kind": "message", "msg_id": msg_id,
                    "delivery_id": message["delivery_id"],
                    "harness": harness, "session_key": session_key,
                    "host": message["target_host"], "session_id": message["target_session_id"],
                    "account": binding.get("account", ""), "workspace": binding.get("workspace", ""),
                    "binding_verified": binding.get("verified", "0"), "source": self.source}
        guard = self._delivery_destination_guard(
            task_id, message["to_role"], int(message["attempt_no"]), binding,
            message["target_host"], message["target_session_id"], frozen_scope=message.get("to_scope") or "",
        )
        self._check_delivery_destination_now(guard)
        result = self.adapters.verify(harness, session_key, envelope)
        state = str(result.get("state") or "")
        updated = dict(message)
        receipt_row = None
        if state == "delivered":
            receipt_row = self._message_receipt(message=updated, result=result, task_id=task_id,
                                                role=message["to_role"])
            if receipt_row:
                updated.update(state="delivered", receipt_id=receipt_row["receipt_id"],
                               detail="读回确认已送达", updated_at=utcnow())
            else:
                raise DomainError("receipt_mismatch", "读回缺少该消息自己的回执", exit_code=EXIT_BLOCKED)
        elif state == "not_delivered":
            updated.update(state="failed", detail="读回确认未送达", updated_at=utcnow())
        else:
            raise DomainError("verify_inconclusive", f"读回仍无法确认：{result.get('detail', '')}",
                              exit_code=EXIT_BLOCKED)
        rows: dict[str, Any] = {"messages": updated}
        if receipt_row:
            rows["message_receipts"] = receipt_row
        self._record("message.verified", rows=rows, task_id=task_id,
                     role=message["to_role"], actor=actor or self.control_role, extra_tx=guard)
        return {"ok": True, "state": updated["state"], "message": updated}

    @_state_locked
    @_serialized
    def answer_message(self, *, task_id: str, msg_id: str, from_role: str, body: str,
                       refs: Iterable[str] = (), msg_id_new: str = "", actor: str | None = None,
                       pull_scopes: tuple[str, str] | None = None,
                       extra_tx: Any = None) -> dict[str, Any]:
        self._check_pending_op_guard_now()
        refs = tuple(refs)
        original = self.store.row("messages", msg_id=msg_id)
        if not original:
            raise DomainError("message_not_found", f"消息不存在：{msg_id}")
        if original["task_id"] != task_id:
            raise DomainError("task_mismatch", f"消息 {msg_id} 不属于任务 {task_id}")
        if original["to_role"] != from_role:
            raise DomainError("actor_mismatch", f"只有接收方 {original['to_role']} 可以回答该消息")
        if original["kind"] == "answer":
            raise DomainError("cannot_answer_answer", "不能回答一条回答")
        if original["state"] != "delivered":
            raise DomainError("message_not_delivered", f"消息 {msg_id} 尚未确认送达，不能回答")
        branch = self.branch(task_id, from_role)
        if str(original["attempt_no"]) != str(branch["current_attempt"]):
            raise DomainError("stale_message",
                              f"消息绑定 a{original['attempt_no']}，当前轮次 a{branch['current_attempt']}，"
                              "旧轮次消息只能留档")
        binding = self.binding(branch.get("session_key") or from_role) or {}
        if (original["target_session_id"] != binding.get("session_id")
                or original["target_host"] != binding.get("host")):
            raise DomainError("stale_message", "消息目标会话与当前绑定不一致，旧消息只能留档")
        if pull_scopes and (original.get("from_scope"), original.get("to_scope")) != pull_scopes[::-1]:
            raise DomainError("stale_message", "答复的原消息不属于双方当前冻结尝试",
                              exit_code=EXIT_BLOCKED)
        origin_guard = self._delivery_destination_guard(
            task_id, from_role, int(original["attempt_no"]), binding,
            original["target_host"], original["target_session_id"],
            frozen_scope=original.get("to_scope") or "", allow_controller=True,
        )
        self._check_delivery_destination_now(origin_guard)

        def reply_guard(conn: sqlite3.Connection) -> None:
            if extra_tx is not None:
                extra_tx(conn)
            if origin_guard is not None:
                origin_guard(conn)

        marker = f"reply-to:{msg_id}"
        existing_answers = [m for m in self.store.rows("messages", task_id=task_id)
                            if marker in json.loads(m["refs"] or "[]")]
        for message in existing_answers:
            if (message["from_role"] == from_role and message["kind"] == "answer"
                    and message["body"] == body and (not msg_id_new or message["msg_id"] == msg_id_new)
                    and json.loads(message["refs"] or "[]") == [marker] + list(refs)):
                if pull_scopes and (message.get("from_scope"), message.get("to_scope")) != pull_scopes:
                    raise DomainError("stale_message", "旧答复只留档", exit_code=EXIT_BLOCKED)
                return {"ok": message["state"] == "delivered", "applied": False,
                        "duplicate": True, "reply": message, "original": original}
        if existing_answers:
            raise DomainError("already_answered", f"消息 {msg_id} 已被回答")
        refs_list = [marker] + list(refs)
        result = self.send_message(task_id=original["task_id"], from_role=from_role,
                                   to_role=original["from_role"],
                                   kind="answer", body=body, refs=refs_list, msg_id=msg_id_new,
                                   actor=actor or from_role, pull_scopes=pull_scopes,
                                   extra_tx=reply_guard if origin_guard is not None else extra_tx)
        return {"ok": result.get("ok", False), "reply": result.get("message"), "original": original}

    # ---- 唤醒状态（仅协调器记账；不自动唤醒） ----
    @_serialized
    def wake_status(self, task_id: str) -> dict[str, Any]:
        task = self.task(task_id)
        rows = []
        for branch in self.store.rows("branches", task_id=task_id):
            rows.append({"role": branch["role"],
                         "state": branch.get("wake_state") or "not_required",
                         "detail": branch.get("wake_detail") or "",
                         "attempts": int(branch.get("wake_attempts") or 0),
                         "harness": branch.get("harness") or ""})
        return {"ok": True, "task_id": task_id,
                "states": ("not_required", "pending", "started", "unknown", "blocked"),
                "required": [row for row in rows if row["state"] != "not_required"],
                "branches": rows}

    @_serialized
    def set_wake_state(self, *, task_id: str, role: str, state: str, detail: str = "",
                       count_attempt: bool = False, actor: str | None = None) -> dict[str, Any]:
        """Record a wake state without performing a wake. Only controller may write it."""
        actor = self._resolve_controller_actor(actor, "记录唤醒状态", task_id=task_id)
        if state not in WAKE_STATES:
            raise DomainError("bad_wake_state", "未知唤醒状态", exit_code=EXIT_USAGE)
        branch = self.branch(task_id, role)
        updates = {"wake_state": state, "wake_detail": detail}
        if count_attempt:
            updates["wake_attempts"] = str(int(branch.get("wake_attempts") or 0) + 1)
        row = self._branch_put(task_id, role, **updates)
        self._record("wake.state", rows={"branches": row}, task_id=task_id, role=role,
                     actor=actor or self.control_role, check_controller=True)
        return {"ok": True, "branch": row}

    # ---- 视图 ----
    def status(self, task_id: str | None = None) -> dict[str, Any]:
        task = self.task(task_id) if task_id else (self.store.rows("tasks") or [None])[-1]
        if not task:
            return {"ok": True, "task": None, "branches": [], "messages": [], "receipts": []}
        branches = self.store.rows("branches", task_id=task["task_id"])
        out = []
        for branch in branches:
            attempt = None
            if int(branch["current_attempt"] or 0) > 0:
                attempt = self.store.row("attempts", task_id=task["task_id"], role=branch["role"],
                                         attempt_no=branch["current_attempt"])
            out.append({
                "role": branch["role"], "branch_id": branch["branch_id"], "title": branch["title"],
                "status": branch["status"], "handback": branch["handback_state"] or None,
                "review": branch["review_state"], "attempt": int(branch["current_attempt"] or 0),
                "attempt_state": attempt["state"] if attempt else None,
                "stop_state": attempt["stop_state"] if attempt else None,
                "children_stop_state": attempt["children_stop_state"] if attempt else None,
                "harness": branch.get("harness") or "",
                "session_key": branch.get("session_key") or "",
                "task_role": branch.get("task_role") or "",
                "write_scope": branch.get("write_scope") or "",
                "wake_state": branch.get("wake_state") or "not_required",
                "wake_detail": branch.get("wake_detail") or "",
                "wake_attempts": int(branch.get("wake_attempts") or 0),
                "blocker": branch["blocker"] or None,
                "target": {"host": attempt["target_host"], "session_id": attempt["target_session_id"]}
                if attempt else None,
            })
        return {
            "ok": True, "task": task, "branches": out,
            "messages": self.store.rows("messages", task_id=task["task_id"]),
            "receipts": self.store.rows("receipts", task_id=task["task_id"]),
            "candidate": json.loads(task["candidate_json"]) if task["candidate_json"] else {},
        }

    def collect(self, task_id: str) -> dict[str, Any]:
        """Codex 自动回收：聚合三端交回物、回执、哈希与缺口（只读，不改变状态）。"""
        data = self.status(task_id)
        receipt_rows = data["receipts"]
        collected = []
        artifacts: list[dict[str, Any]] = []
        gaps: list[str] = []
        for branch in data["branches"]:
            role = branch["role"]
            handbacks = [r for r in receipt_rows if r["role"] == role and r["kind"] == "handback"
                         and r["state"] == "accepted"]
            reviews = [r for r in receipt_rows if r["role"] == role and r["kind"] == "review"]
            if branch["status"] in ("pending", "blocked", "queued", "delivering", "running", "rework"):
                gaps.append(f"{role}: 状态 {branch['status']} / {branch['blocker'] or '无原因'}")
            if branch["attempt"] and branch["attempt_state"] != "handed_back":
                gaps.append(f"{role}: 当前轮次 a{branch['attempt']} 状态 {branch['attempt_state']}，未交回")
            if branch["handback"] is None:
                gaps.append(f"{role}: 尚未交回")
            if branch["review"] != "accepted":
                gaps.append(f"{role}: 评审 {branch['review']}")
            if handbacks:
                latest = handbacks[-1]
                historical = self._historical_digest_gaps(latest)
                historical.extend(self._historical_artifact_gaps(latest))
                if historical:
                    gaps.append(f"{role}: 历史交回当前待核：" + "；".join(historical))
                try:
                    refs = json.loads(latest.get("refs") or "[]")
                except ValueError:
                    refs = []
                artifacts.append({"role": role, "receipt_id": latest["receipt_id"],
                                  "payload_sha256": latest["payload_sha256"],
                                  "refs": refs, "detail": latest["detail"],
                                  "current": "needs_verification" if historical else "accepted"})
            collected.append({
                "role": role, "status": branch["status"], "attempt": branch["attempt"],
                "attempt_state": branch["attempt_state"], "handback": branch["handback"],
                "review": branch["review"], "blocker": branch["blocker"],
                "receipts": {"handback": len(handbacks), "review": len(reviews)},
            })
        return {
            "ok": True,
            "task": data["task"],
            "candidate": data["candidate"],
            "branches": collected,
            "artifacts": artifacts,
            "gaps": gaps,
            "ready_for_acceptance": not gaps,
            "collected_at": utcnow(),
        }

    def board(self, task_id: str | None = None) -> dict[str, Any]:
        data = self.status(task_id)
        task = data["task"]
        if not task:
            return {"task": None, "branches": [], "pending": [], "artifacts": {},
                    "cursor": self.store.last_seq()}
        messages = data["messages"]
        receipts = data["receipts"]
        pending: list[dict[str, Any]] = []
        for branch in data["branches"]:
            attempt = None
            if branch["attempt"]:
                attempt = self.store.row("attempts", task_id=task["task_id"], role=branch["role"],
                                         attempt_no=str(branch["attempt"]))
            if branch["blocker"]:
                kind = "branch_blocked"
                if attempt and attempt["state"] == "timed_out" and attempt["children_stop_state"] != "confirmed":
                    kind = "stop_unconfirmed"
                elif attempt and attempt["state"] == "unknown":
                    kind = "delivery_unknown"
                elif "审批" in (branch["blocker"] or "") or "approval" in (branch["blocker"] or "").lower():
                    kind = "native_approval"
                pending.append({"role": branch["role"], "type": kind,
                                "reason": branch["blocker"],
                                "note": "原生审批/权限由原应用处理，看板只提示"})
        for entry in self.plan(task_id):
            role = str(entry.get("participant") or "")
            binding = self.binding(entry.get("session") or role)
            if not self._is_controller(role) and (not binding or binding["verified"] != "1"):
                pending.append({"role": role, "type": "binding_unverified",
                                "reason": (binding or {}).get("blocked_reason") or "宿主/会话证据未核验",
                                "affected": json.loads((binding or {}).get("affected_json") or "[]"),
                                "note": "不得投递真实会话"})
        masked_branches: list[dict[str, Any]] = []
        for branch in data["branches"]:
            item = dict(branch)
            target = item.get("target")
            if target:
                item["target"] = {"host": target.get("host") or "",
                                  "session_id": mask_session(target.get("session_id") or "")}
            masked_branches.append(item)
        latest_messages = [{"msg_id": m["msg_id"], "from_role": m["from_role"],
                            "to_role": m["to_role"], "kind": m["kind"], "state": m["state"],
                            "attempt_no": m["attempt_no"], "created_at": m["created_at"],
                            "body_len": len(str(m.get("body") or ""))}
                           for m in sorted(messages, key=lambda m: m["created_at"])[-3:]]
        return {
            "task": {
                "task_id": task["task_id"], "title": task["title"], "status": task["status"],
                "scope": task.get("scope") or "", "acceptance": task["acceptance_state"],
                "blocker": task.get("blocker") or None,
                "candidate": data["candidate"],
            },
            "branches": masked_branches,
            "messages": {"total": len(messages),
                         "delivered": sum(1 for m in messages if m["state"] == "delivered"),
                         "queued": sum(1 for m in messages if m["state"] == "queued"),
                         "blocked": sum(1 for m in messages if m["state"] in ("blocked", "unknown")),
                         "latest": latest_messages},
            "receipts": {"total": len(receipts),
                         "accepted": sum(1 for r in receipts if r["state"] == "accepted"),
                         "rejected": sum(1 for r in receipts if r["state"] == "rejected"),
                         "reviewed": sum(1 for r in receipts if r["kind"] == "review")},
            "artifacts": {
                "candidate": data["candidate"],
                "handbacks": [{"role": r["role"], "receipt_id": r["receipt_id"],
                               "payload_sha256": r["payload_sha256"]}
                              for r in receipts if r["kind"] == "handback" and r["state"] == "accepted"],
            },
            "pending": pending,
            "cursor": self.store.last_seq(),
            "generated_at": utcnow(),
        }

    def rebuild(self) -> dict[str, Any]:
        count = self.store.rebuild()
        return {"ok": True, "replayed_events": count}










