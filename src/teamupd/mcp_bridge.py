"""Desktop MCP pull-worker lease bridge for Team Up v0.7.3.

Provides exact per-role isolation (default `kimiwork`; optionally extended via
`TEAMUP_MCP_PULL_ROLES`), long-poll card waiting without idle token burn, lease
heartbeats, and Option A in-place hot self-repair (up to 3 submit attempts) that
preserves readonly mounts and the repository worktree across retries.
"""
from __future__ import annotations

from contextlib import contextmanager
import contextvars
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Sequence

from trisession.headless_job import JobDrainUnverified, JobLaunchUnstarted
from trisession.readable_diff import _redact_document_checked, redact_secrets_only

from . import BUILTIN_PULL_ROLES, SUPPORTED_ROLES
from .adapters import get_registry
from .artifacts import normalize_artifact_type
from .context_budget import extract_first_line_conclusion
from .docker_verify import (
    REMOTE_ISOLATED_VERIFY_ROLES,
    REMOTE_VERIFY_MODE_DOCKER,
    REMOTE_VERIFY_MODE_HOST,
    call_isolated_verify_checker,
    commands_have_node_git_requirement,
    commands_need_git_binary,
    configured_remote_verify_mode,
    probe_docker_verify_for_commands,
    probe_docker_verify_runtime,
    probe_remote_verify_readiness,
    required_docker_verify_images,
)
from .mcp_bridge_fs_ops import McpWorkspaceToolsMixin, preflight_remote_card
from .mcp_bridge_submit import McpSubmitMixin, _UNSET
from .mcp_fs import (
    _FP_SKIP_DIRS,
    _WIN_RESERVED_DEVICE_RE,
    _WS_SENSITIVE_DIRS,
    _WS_SENSITIVE_NAMES,
    _WS_SENSITIVE_PREFIXES,
    _WS_SENSITIVE_SUFFIXES,
    _fingerprint_scoped_worktree,
    _git_allows_crlf_normalization,
    _git_blob_sha1,
    _git_hash_object_bytes,
    _is_link_or_reparse_stat,
    _is_sensitive_workspace_path,
    _resolve_jailed_relpath,
)
from .project_memory import VerifiedMemoryStore
from .runtime import (
    VerifyResult,
    _has_link_or_reparse_in_tree,
    _path_within_allowed,
    _strip_dot_slash,
    classify_out_of_scope_path,
    format_scope_mismatch_summary,
)
from .store import StoreError
from .worker_protocol import (
    RESERVED_PUSH_ROLES,
    load_custom_pull_workers as _load_custom_pull_workers_uncached,
)


_PULL_ROLE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_RESERVED_PULL_ROLES = frozenset((
    "user", "lead", "coordinator", "system", "all", "default", "none", "worker", "advisor",
))
_DEFAULT_PULL_ROLES = frozenset(BUILTIN_PULL_ROLES)
GEMINIWEB_MAX_PROJECTS = 10
GEMINIWEB_PER_PROJECT_CONCURRENCY = 10
GEMINIWEB_MAX_CONCURRENCY = 100
DEFAULT_PULL_ROLE_CONCURRENCY = 1
_MAX_SUBMIT_ATTEMPTS = 3
_LEASE_EXTEND_CAP_SEC = 5400.0
_ROLE_CONNECT_WINDOW_SEC = 90.0
_HANDOFF_MAX_CHARS = 1800
_SUMMARY_MAX_CHARS = 600
_POLICY_SCAN_SUMMARY_MAX_CHARS = 8000
_MCP_VERIFY_TOTAL_TIMEOUT_SEC = 540.0
_SETTLEMENT_RETRY_INTERVAL_SEC = 2.0
_WS_MAX_LIST_ENTRIES = 500
_WS_MAX_SCAN_ENTRIES = 20_000
_WS_MAX_READ_BYTES = 2 * 1024 * 1024
_WS_MAX_READ_LINES = 800
_WS_MAX_OUTPUT_BYTES = 48 * 1024
_WS_MAX_EDIT_BYTES = 512 * 1024
_WS_MAX_EDIT_FILE_BYTES = 2 * 1024 * 1024
_WS_SKIP_DIRS = frozenset((".git", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache"))
_WAIT_PROBE_CACHE: contextvars.ContextVar[dict[tuple[str, ...], tuple[bool, str]] | None] = contextvars.ContextVar(
    "_WAIT_PROBE_CACHE",
    default=None,
)
_REMOTE_POLICY_EXCLUDE_CODES = frozenset((
    "ambiguous_redaction_denied",
    "sensitive_path_denied",
    "symlink_path_denied",
    "binary_file_denied",
    "verify_sandbox_missing_git",
    "remote_env_blocked",
))
_STRUCTURED_REASON_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")
_REMOTE_POLICY_CODE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])("
    + "|".join(re.escape(c) for c in sorted(_REMOTE_POLICY_EXCLUDE_CODES))
    + r")(?![A-Za-z0-9_])"
)
_REMOTE_ENV_BLOCK_RE = re.compile(
    r"(?:lacks?\s+['\"`]?git\b"
    r"|no such file or directory:\s*['\"`]?git"
    r"|unfixable\s+environment"
    r"|missing_git"
    r"|git\s+(?:binary\s+)?(?:is\s+)?(?:missing|not\s+found|unavailable)"
    r"|command\s+not\s+found[^\n]{0,40}\bgit\b)",
    re.IGNORECASE,
)
_REMOTE_VERIFY_FAIL_RE = re.compile(
    r"(?:verifyCommands|verify_hook|pytest|unittest|CR\s+byte)",
    re.IGNORECASE,
)

_SETTLEMENT_RETRY_MAX_INTERVAL_SEC = 30.0
_USAGE_RETRY_MAX_ATTEMPTS = 10
_MAX_PENDING_USAGE_RECORDS = 256
_FS_SAMPLE_INTERVAL_SEC = 15.0
_FS_PROGRESS_REPEAT_SEC = 60.0
_MCP_MODEL_MAX_CHARS = 96
_SQLITE_INT64_MAX = 9_223_372_036_854_775_807
_MCP_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff]")
_MCP_USAGE_INT_KEYS = frozenset((
    "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens",
))
_MCP_USAGE_ALLOWED_KEYS = _MCP_USAGE_INT_KEYS | frozenset(("input_includes_cache",))
_CUSTOM_PULL_WORKERS_CACHE_TTL_SEC = 2.0
_CUSTOM_PULL_WORKERS_CACHE_MAX_ENTRIES = 64
_CUSTOM_PULL_WORKERS_CACHE_LOCK = threading.Lock()
_CUSTOM_PULL_WORKERS_CACHE: dict[
    tuple[str, int | None, int | None, int | None],
    tuple[float, dict[str, dict[str, Any]], list[str]],
] = {}


def _copy_custom_pull_workers(
    workers: dict[str, dict[str, Any]] | None,
    warnings: list[str] | None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    clean_workers: dict[str, dict[str, Any]] = {}
    if isinstance(workers, dict):
        for role, cfg in workers.items():
            clean_workers[str(role)] = dict(cfg) if isinstance(cfg, dict) else cfg
    clean_warnings = [str(w) for w in (warnings or [])]
    return clean_workers, clean_warnings


def load_custom_pull_workers(
    config_path: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Cached wrapper over ``worker_protocol.load_custom_pull_workers``.

    Cache key: ``(path, mtime_ns, size, ino)``. Missing/unreadable files use a short
    2 second TTL so 1.5s scheduler ticks and every RPC never rescan disk needlessly.
    """
    target = Path.home() / ".teamup" / "hosts.json" if config_path is None else Path(config_path)
    raw_target = str(target)
    if raw_target.startswith(("\\\\", "//")) or "\x00" in raw_target:
        try:
            workers, warnings = _load_custom_pull_workers_uncached(config_path)
        except Exception:
            return {}, []
        return _copy_custom_pull_workers(workers, warnings)

    now = time.monotonic()
    try:
        st = os.lstat(target)
        fingerprint: tuple[int | None, int | None, int | None] = (
            int(getattr(st, "st_mtime_ns", 0) or 0),
            int(getattr(st, "st_size", 0) or 0),
            int(getattr(st, "st_ino", 0) or 0),
        )
        missing = False
    except OSError:
        fingerprint = (None, None, None)
        missing = True

    cache_key = (raw_target, fingerprint[0], fingerprint[1], fingerprint[2])
    with _CUSTOM_PULL_WORKERS_CACHE_LOCK:
        cached = _CUSTOM_PULL_WORKERS_CACHE.get(cache_key)
        if cached is not None:
            expires_at, cached_workers, cached_warnings = cached
            if not missing or now < expires_at:
                return _copy_custom_pull_workers(cached_workers, cached_warnings)

    try:
        workers, warnings = _load_custom_pull_workers_uncached(config_path)
    except Exception:
        workers, warnings = {}, []
    clean_workers, clean_warnings = _copy_custom_pull_workers(workers, warnings)
    expires_at = now + _CUSTOM_PULL_WORKERS_CACHE_TTL_SEC if missing else 0.0
    with _CUSTOM_PULL_WORKERS_CACHE_LOCK:
        _CUSTOM_PULL_WORKERS_CACHE[cache_key] = (expires_at, clean_workers, clean_warnings)
        if len(_CUSTOM_PULL_WORKERS_CACHE) > _CUSTOM_PULL_WORKERS_CACHE_MAX_ENTRIES:
            # Drop expired entries first, then oldest insertion order entries.
            expired_keys = [
                key for key, (exp, _w, _wn) in _CUSTOM_PULL_WORKERS_CACHE.items()
                if exp and exp <= now
            ]
            for key in expired_keys:
                _CUSTOM_PULL_WORKERS_CACHE.pop(key, None)
            while len(_CUSTOM_PULL_WORKERS_CACHE) > _CUSTOM_PULL_WORKERS_CACHE_MAX_ENTRIES:
                oldest = next(iter(_CUSTOM_PULL_WORKERS_CACHE))
                _CUSTOM_PULL_WORKERS_CACHE.pop(oldest, None)
        result = _copy_custom_pull_workers(clean_workers, clean_warnings)
    return result


def sanitize_mcp_model(value: Any) -> str:
    """Strictly validate and sanitize an optional MCP-reported model identifier."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise StoreError("invalid_mcp_model", "model 必须为字符串", status=400)
    if _MCP_CONTROL_RE.search(value):
        raise StoreError("invalid_mcp_model", "model 包含非法控制字符", status=400)
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) > _MCP_MODEL_MAX_CHARS:
        raise StoreError("invalid_mcp_model", f"model 长度不能超过 {_MCP_MODEL_MAX_CHARS} 个字符", status=400)
    return redact_secrets_only(cleaned)[:_MCP_MODEL_MAX_CHARS]


def parse_mcp_usage(value: Any) -> dict[str, Any] | None:
    """Strictly validate an optional MCP-reported token usage dict without coercing invalid values."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise StoreError("invalid_mcp_usage", "usage 必须为对象", status=400)
    unknown = sorted(str(k) for k in value.keys() if k not in _MCP_USAGE_ALLOWED_KEYS)
    if unknown:
        raise StoreError(
            "invalid_mcp_usage",
            f"usage 包含不支持的字段: {', '.join(unknown[:6])}",
            status=400,
        )
    out: dict[str, Any] = {}
    for key in _MCP_USAGE_INT_KEYS:
        if key not in value:
            continue
        raw = value[key]
        if type(raw) is not int or raw < 0 or raw > _SQLITE_INT64_MAX:
            raise StoreError("invalid_mcp_usage", f"usage.{key} 必须为 0..2^63-1 整数", status=400)
        out[key] = raw
    if "input_includes_cache" in value:
        raw_flag = value["input_includes_cache"]
        if type(raw_flag) is not bool:
            raise StoreError("invalid_mcp_usage", "usage.input_includes_cache 必须为布尔值", status=400)
        out["input_includes_cache"] = raw_flag
    return out or None


def pull_worker_roles() -> frozenset[str]:
    """Return roles allowed to pull cards through the desktop MCP bridge."""
    roles = set(_DEFAULT_PULL_ROLES)
    disallowed = set(_RESERVED_PULL_ROLES) | set(SUPPORTED_ROLES)
    try:
        disallowed.update(get_registry().valid_roles(include_disabled=True))
    except Exception:
        pass
    raw = str(os.environ.get("TEAMUP_MCP_PULL_ROLES") or "")
    for part in raw.split(","):
        role = part.strip().lower()
        if not role or not _PULL_ROLE_RE.fullmatch(role):
            continue
        if role in disallowed:
            continue
        roles.add(role)
    try:
        custom_workers, _warnings = load_custom_pull_workers()
        custom_roles = list(custom_workers.keys()) if isinstance(custom_workers, dict) else []
    except Exception:
        custom_roles = []
    for raw_role in custom_roles:
        role = str(raw_role or "").strip().lower()
        if not role or not _PULL_ROLE_RE.fullmatch(role):
            continue
        if role in disallowed or role in _RESERVED_PULL_ROLES or role in RESERVED_PUSH_ROLES or role in SUPPORTED_ROLES:
            continue
        roles.add(role)
    return frozenset(roles)


def pull_role_concurrency_limits(role: str) -> dict[str, int]:
    """Return canonical concurrency limits (`maxTotal`, `perProject`, `maxProjects`) for a pull role."""
    clean = str(role or "").strip().lower()
    if clean == "geminiweb":
        return {
            "maxTotal": GEMINIWEB_MAX_CONCURRENCY,
            "perProject": GEMINIWEB_PER_PROJECT_CONCURRENCY,
            "maxProjects": GEMINIWEB_MAX_PROJECTS,
        }
    try:
        custom_workers, _warnings = load_custom_pull_workers()
        cfg = custom_workers.get(clean) if isinstance(custom_workers, dict) else None
        if isinstance(cfg, dict):
            raw = cfg.get("maxConcurrency", 1)
            if isinstance(raw, int) and not isinstance(raw, bool):
                limit = max(1, min(4, raw))
                return {
                    "maxTotal": limit,
                    "perProject": limit,
                    "maxProjects": limit,
                }
    except Exception:
        pass
    return {
        "maxTotal": DEFAULT_PULL_ROLE_CONCURRENCY,
        "perProject": DEFAULT_PULL_ROLE_CONCURRENCY,
        "maxProjects": DEFAULT_PULL_ROLE_CONCURRENCY,
    }


def _utc_iso(ts: float | None) -> str | None:
    if ts is None or ts <= 0:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _json_list(raw: Any, default: list[Any] | None = None) -> list[Any]:
    if raw is None:
        return list(default or [])
    if isinstance(raw, list):
        return list(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return list(default or [])
        return parsed if isinstance(parsed, list) else list(default or [])
    return list(default or [])


def _redact_bounded(text: Any, limit: int = _SUMMARY_MAX_CHARS) -> str:
    clean = redact_secrets_only(str(text or "")).strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 3)].rstrip() + "..."


def _sanitize_verify_failure(raw: Any, *, fallback_reason: str = "") -> dict[str, Any]:
    if isinstance(raw, dict):
        out: dict[str, Any] = {}
        for key, value in raw.items():
            name = str(key)
            if name == "checkName":
                out[name] = _redact_bounded(value, 80)
            elif name == "exitCode":
                if isinstance(value, int) and not isinstance(value, bool):
                    out[name] = value
                elif value is None:
                    out[name] = None
                else:
                    out[name] = None
            elif isinstance(value, str):
                out[name] = _redact_bounded(value, 1200)
            elif isinstance(value, bool) or isinstance(value, (int, float)) or value is None:
                out[name] = value
            elif isinstance(value, list):
                out[name] = [_redact_bounded(item, 300) for item in value[:20]]
            elif isinstance(value, dict):
                out[name] = _sanitize_verify_failure(value)
            else:
                out[name] = _redact_bounded(value, 300)
        return out
    if raw is None:
        return {
            "checkName": "verify",
            "exitCode": None,
            "outputPreview": _redact_bounded(fallback_reason or "verification failed", 1200),
        }
    return {
        "checkName": "verify",
        "exitCode": None,
        "outputPreview": _redact_bounded(raw, 1200),
    }


def _finite_int(value: Any, default: int, *, code: str, label: str) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float) and not math.isfinite(value):
        raise StoreError(code, f"{label} 必须为有限数字", status=400)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(text)
        except ValueError:
            pass
        try:
            parsed = float(text)
        except ValueError:
            return default
        if not math.isfinite(parsed):
            raise StoreError(code, f"{label} 必须为有限数字", status=400)
        try:
            return int(parsed)
        except (OverflowError, ValueError) as exc:
            raise StoreError(code, f"{label} 超出数值范围", status=400) from exc
    try:
        return int(value)
    except OverflowError as exc:
        raise StoreError(code, f"{label} 超出数值范围", status=400) from exc
    except (TypeError, ValueError):
        return default


def _clamp_lease_sec(lease_sec: Any) -> int:
    value = _finite_int(lease_sec, 1800, code="invalid_lease_sec", label="leaseSec")
    return max(60, min(3600, value))


@dataclass
class McpLease:
    dispatch_id: str = ""
    role: str = ""
    card_id: str = ""
    task_ref: str = ""
    run_id: str = ""
    attempt: int = 1
    job: dict[str, Any] = field(default_factory=dict)
    handle: Any = None
    worktree_path: str = ""
    branch_name: str = ""
    artifact_type: str = "code"
    created_at: float = 0.0
    lease_expires_at: float = 0.0
    submit_attempts: int = 0
    max_submit_attempts: int = _MAX_SUBMIT_ATTEMPTS
    last_heartbeat_at: float = 0.0
    last_message: str = ""
    phase: str = "thinking"
    last_fs_sample_at: float = 0.0
    last_fs_changed_count: int = -1
    last_fs_progress_at: float = 0.0
    actual_model: str = ""
    reported_usage: dict[str, Any] | None = None
    usage_recorded: bool = False
    last_remote_policy_error: str = ""
    pending_usage_snapshot: dict[str, Any] | None = None
    pending_verify_result: dict[str, Any] | None = None
    pending_commit_result: dict[str, Any] | None = None
    submitting: bool = False
    submit_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)
    completed_edit_ops: dict[str, dict[str, Any]] = field(default_factory=dict)


class McpLeaseManager(McpSubmitMixin, McpWorkspaceToolsMixin):
    """Thread-safe lease manager for desktop MCP pull workers."""

    def __init__(
        self,
        store: Any,
        runtime: Any,
        scheduler: Any,
        broadcaster: Any,
        data_root: Path | str,
        sandbox_mode: bool = False,
        verify_total_timeout_sec: float = _MCP_VERIFY_TOTAL_TIMEOUT_SEC,
        settlement_retry_interval_sec: float = _SETTLEMENT_RETRY_INTERVAL_SEC,
        monotonic_fn: Callable[[], float] | None = None,
        role_limits: dict[str, dict[str, int]] | None = None,
    ) -> None:
        self.store = store
        self.runtime = runtime
        self.scheduler = scheduler
        self.broadcaster = broadcaster
        self.data_root = Path(data_root)
        self.sandbox_mode = bool(sandbox_mode)
        if verify_total_timeout_sec is None:
            self.verify_total_timeout_sec = _MCP_VERIFY_TOTAL_TIMEOUT_SEC
        else:
            self.verify_total_timeout_sec = float(verify_total_timeout_sec)
        if settlement_retry_interval_sec is None:
            self.settlement_retry_interval_sec = _SETTLEMENT_RETRY_INTERVAL_SEC
        else:
            self.settlement_retry_interval_sec = max(0.0, float(settlement_retry_interval_sec))
        self._monotonic: Callable[[], float] = monotonic_fn if callable(monotonic_fn) else time.monotonic
        self._role_limits: dict[str, dict[str, int]] = {}
        if isinstance(role_limits, dict):
            for raw_role, raw_cfg in role_limits.items():
                norm_role = self._normalize_role(raw_role)
                if not norm_role or not isinstance(raw_cfg, dict):
                    continue
                base = pull_role_concurrency_limits(norm_role)
                self._role_limits[norm_role] = {
                    key: (
                        max(1, int(raw_cfg[key]))
                        if key in raw_cfg and raw_cfg[key] is not None and not isinstance(raw_cfg[key], bool)
                        else int(base[key])
                    )
                    for key in ("maxTotal", "perProject", "maxProjects")
                }
        self._lock = threading.RLock()
        self._leases: dict[str, McpLease] = {}
        self._inflight_claims: int = 0
        self._pending_claim_verifications: dict[str, dict[str, Any]] = {}
        self._verifying_claims: set[str] = set()
        self._pending_settlements: dict[str, dict[str, Any]] = {}
        self._flushing_settlements: set[str] = set()
        self._pending_usage_records: dict[str, dict[str, Any]] = {}
        self._flushing_usage_records: set[str] = set()
        self._inflight_settlements: int = 0
        self._fs_sampler_running: bool = False
        self._stopped: bool = False
        self._watchers: dict[str, int] = {}
        self._last_seen: dict[str, float] = {}
        try:
            if getattr(scheduler, "_mcp_lease_manager", None) is None:
                scheduler._mcp_lease_manager = self
        except Exception:
            pass

    # ── Role / status helpers ────────────────────────────────────────────────

    @staticmethod
    def _normalize_role(role: Any) -> str:
        return str(role or "").strip().lower()

    def role_concurrency_limits(self, role: str) -> dict[str, int]:
        clean = self._normalize_role(role)
        custom = self._role_limits.get(clean)
        if custom is not None:
            return dict(custom)
        return pull_role_concurrency_limits(clean)

    def _require_pull_role(self, role: Any) -> str:
        clean = self._normalize_role(role)
        if clean not in pull_worker_roles():
            raise StoreError(
                "mcp_role_mismatch",
                f"角色 {clean or '(empty)'} 未启用 MCP 拉单权限",
                status=403,
                details={"role": clean, "allowedRoles": sorted(pull_worker_roles())},
            )
        return clean

    def _touch_role(self, role: str, *, ts: float | None = None) -> None:
        now = time.time() if ts is None else float(ts)
        with self._lock:
            self._last_seen[role] = now

    def active_count(self) -> int:
        with self._lock:
            return (
                len(self._leases)
                + int(self._inflight_claims or 0)
                + len(self._pending_claim_verifications)
                + len(self._pending_settlements)
                + int(self._inflight_settlements or 0)
            )

    def role_status(self, role: str) -> dict[str, Any]:
        clean = self._normalize_role(role)
        limits = self.role_concurrency_limits(clean)
        now = time.time()
        active_project_ids: set[str] = set()
        with self._lock:
            watchers = int(self._watchers.get(clean, 0) or 0)
            active_leases = 0
            for lease in self._leases.values():
                if lease.role == clean and float(lease.lease_expires_at or 0.0) > now:
                    active_leases += 1
                    job = lease.job if isinstance(lease.job, dict) else {}
                    proj = job.get("project") if isinstance(job.get("project"), dict) else {}
                    pid = str(
                        proj.get("project_id")
                        or proj.get("projectId")
                        or job.get("projectId")
                        or job.get("project_id")
                        or ""
                    ).strip()
                    if pid:
                        active_project_ids.add(pid)
            last_seen = self._last_seen.get(clean)
        connected = (
            watchers > 0
            or active_leases > 0
            or (last_seen is not None and (now - float(last_seen)) <= _ROLE_CONNECT_WINDOW_SEC)
        )
        return {
            "mcpConnected": bool(connected),
            "activeWatchers": watchers,
            "activeLeases": active_leases,
            "activeProjects": len(active_project_ids),
            "maxConcurrency": int(limits["maxTotal"]),
            "perProjectConcurrency": int(limits["perProject"]),
            "maxActiveProjects": int(limits["maxProjects"]),
            "lastSeenAt": _utc_iso(float(last_seen)) if last_seen is not None else None,
        }

    def _is_draining_or_paused(self) -> bool:
        sched = self.scheduler
        try:
            is_draining = getattr(sched, "is_draining", None)
            if callable(is_draining) and bool(is_draining()):
                return True
        except Exception:
            pass
        try:
            is_paused = getattr(sched, "is_admission_paused", None)
            if callable(is_paused) and bool(is_paused()):
                return True
        except Exception:
            pass
        return False

    def _is_scheduler_stopped(self) -> bool:
        stop_ev = getattr(self.scheduler, "_stop", None)
        if stop_ev is not None and hasattr(stop_ev, "is_set"):
            try:
                return bool(stop_ev.is_set())
            except Exception:
                return False
        return False

    def _query_dispatch_cancelled(self, dispatch_id: str) -> bool | None:
        """Tri-state cancel query: True=cancelled, False=active, None=unknown (store read failed)."""
        try:
            return bool(self.store.is_dispatch_cancelled(dispatch_id))
        except Exception:
            return None

    def _require_dispatch_cancel_state(self, lease: McpLease) -> bool:
        state = self._query_dispatch_cancelled(lease.dispatch_id)
        if state is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
        return state

    def _query_dispatch_drain_held(self, dispatch_id: str) -> bool | None:
        """Tri-state drain-hold query: True=held, False=clear, None=unknown (store read failed)."""
        checker = getattr(self.store, "is_dispatch_drain_held", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(dispatch_id))
        except Exception:
            return None

    def _guard_not_drain_held(
        self,
        lease: McpLease,
        *,
        settle_if_held: bool = False,
        usage_snapshot: Any = _UNSET,
    ) -> None:
        held = self._query_dispatch_drain_held(lease.dispatch_id)
        if held is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发排空状态，请稍后重试", status=503)
        if held is True:
            if settle_if_held:
                self._settle_drain_held(
                    lease,
                    summary="隔离验证进程或容器排空未确认，已冻结现场",
                    usage_snapshot=usage_snapshot,
                )
            raise StoreError(
                "orphan_process_drain_unverified",
                "旧执行容器或进程排空未确认，已冻结现场，禁止继续验证、修改或提交",
                status=409,
            )

    def _notify_scheduler_state(self) -> None:
        sched = self.scheduler
        cond = getattr(sched, "_drain_cond", None)
        if cond is not None:
            try:
                with cond:
                    cond.notify_all()
            except Exception:
                pass
        sync = getattr(sched, "_sync_keep_awake_from_state", None)
        if callable(sync):
            try:
                sync()
            except Exception:
                pass

    def _wake_scheduler(self) -> None:
        wake = getattr(self.scheduler, "wake", None)
        if callable(wake):
            try:
                wake()
            except Exception:
                pass

    def _broadcast_live(self) -> None:
        notify = getattr(self.broadcaster, "notify_live_progress", None)
        if callable(notify):
            try:
                notify()
            except Exception:
                pass

    def wake_waiters(self) -> None:
        """Wake long-polling wait_for_card callers on drain/stop/cancel transitions."""
        self._broadcast_live()

    # ── Card listing ─────────────────────────────────────────────────────────

    def _queued_cards(self, role: str) -> list[dict[str, Any]]:
        try:
            with self.store._read() as conn:
                rows = conn.execute(
                    "SELECT r.task_ref, r.run_id, r.project_id, r.title AS run_title, r.scope AS run_scope, "
                    "r.base_commit, r.artifact_type, r.approval_mode, "
                    "t.card_id, t.title AS card_title, t.summary AS card_summary, t.paths_json, "
                    "t.depends_on_json, t.eligible_roles_json, t.excluded_roles_json, "
                    "t.verify_commands_json, t.verify_python_path_json, t.timeout_seconds, "
                    "t.max_attempts, t.attempt "
                    "FROM tasks t JOIN runs r ON r.run_id = t.run_id "
                    "WHERE r.status = 'running' AND r.deleted = 0 AND t.status = 'queued' "
                    "ORDER BY r.created_at ASC, t.ordinal ASC"
                ).fetchall()
                try:
                    held_cards, _held_wts = self.store._collect_drain_held_sets(conn)
                except Exception:
                    held_cards = set()
                tasks_by_run: dict[str, list[Any]] = {}
                run_rows: dict[str, Any] = {}
                pending_dec_cache: dict[tuple[str, str], bool] = {}
                dec_fn = getattr(self.store, "_decisions_state_conn", None)

                def _run_tasks(run_id: str) -> list[Any]:
                    cached = tasks_by_run.get(run_id)
                    if cached is None:
                        cached = conn.execute(
                            "SELECT card_id, status, depends_on_json FROM tasks WHERE run_id = ?",
                            (run_id,),
                        ).fetchall()
                        tasks_by_run[run_id] = cached
                    return cached

                def _from_drain_held(run_id: str, card_id: str) -> bool:
                    held_in_run = {str(cid) for (rid, cid) in held_cards if str(rid) == run_id}
                    if not held_in_run:
                        return False
                    if card_id in held_in_run:
                        return True
                    run_tasks = _run_tasks(run_id)
                    affected = {card_id}
                    while True:
                        added = False
                        for tr in run_tasks:
                            tc = str(tr["card_id"])
                            if tc in affected:
                                continue
                            t_deps = [str(d) for d in _json_list(tr["depends_on_json"], [])]
                            if any(d in affected for d in t_deps):
                                affected.add(tc)
                                added = True
                        if not added:
                            break
                    affected.discard(card_id)
                    return bool(affected & held_in_run)

                def _has_pending_blocking(run_id: str, card_id: str) -> bool:
                    key = (run_id, card_id)
                    cached = pending_dec_cache.get(key)
                    if cached is not None:
                        return cached
                    result = False
                    try:
                        if run_id not in run_rows:
                            run_rows[run_id] = conn.execute(
                                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
                            ).fetchone()
                        run_row = run_rows.get(run_id)
                        if run_row is not None and callable(dec_fn):
                            pending, _confirmed = dec_fn(conn, run_row, card_id=card_id)
                            result = bool(pending)
                    except Exception:
                        result = False
                    pending_dec_cache[key] = result
                    return result

                inherits_fn = getattr(self.store, "_card_inherits_isolated_verify_conn", None)
                cards: list[dict[str, Any]] = []
                for row in rows:
                    eligible = _json_list(row["eligible_roles_json"], [])
                    excluded = _json_list(row["excluded_roles_json"], [])
                    if role not in eligible or role in excluded:
                        continue
                    run_id = str(row["run_id"] or "")
                    card_id = str(row["card_id"] or "")
                    deps = [str(d) for d in _json_list(row["depends_on_json"], [])]
                    run_tasks_list = _run_tasks(run_id)
                    status_by_id = {
                        str(tr["card_id"]): str(tr["status"]) for tr in run_tasks_list
                    }
                    if any(status_by_id.get(dep) != "passed" for dep in deps):
                        continue
                    if held_cards and _from_drain_held(run_id, card_id):
                        continue
                    if _has_pending_blocking(run_id, card_id):
                        continue
                    art_raw = row["artifact_type"] if "artifact_type" in row.keys() else "code"
                    artifact_type = normalize_artifact_type(art_raw)
                    inherited_iso = False
                    if artifact_type == "code" and callable(inherits_fn):
                        try:
                            task_by_id = {str(tr["card_id"]): tr for tr in run_tasks_list}
                            inherited_iso = bool(inherits_fn(conn, run_id, row, task_by_id=task_by_id))
                        except Exception:
                            inherited_iso = True
                    isolated_verify_required = (
                        artifact_type == "code"
                        and ((role in REMOTE_ISOLATED_VERIFY_ROLES) or inherited_iso)
                    )
                    cards.append({
                        "taskRef": str(row["task_ref"] or ""),
                        "runId": run_id,
                        "projectId": str(row["project_id"] or ""),
                        "runTitle": str(row["run_title"] or ""),
                        "runScope": str(row["run_scope"] or ""),
                        "baseCommit": str(row["base_commit"] or ""),
                        "artifactType": artifact_type,
                        "approvalMode": str(row["approval_mode"] or ""),
                        "cardId": card_id,
                        "title": str(row["card_title"] or ""),
                        "summary": str(row["card_summary"] or ""),
                        "paths": [str(p) for p in _json_list(row["paths_json"], [])],
                        "dependsOn": deps,
                        "eligibleRoles": [str(item) for item in eligible],
                        "verifyCommands": _json_list(row["verify_commands_json"], []),
                        "verifyPythonPath": [str(p) for p in _json_list(row["verify_python_path_json"], [])],
                        "timeoutSeconds": int(row["timeout_seconds"] or 1200),
                        "maxAttempts": int(row["max_attempts"] or 2),
                        "attempt": int(row["attempt"] or 0),
                        "status": "queued",
                        "isolatedVerifyRequired": isolated_verify_required,
                    })
                return cards
        except Exception:
            return self._queued_cards_fallback(role)

    @staticmethod
    def _detail_card_drain_held(
        card: dict[str, Any],
        detail: dict[str, Any],
        card_id: str,
        held_ids: set[str],
    ) -> bool:
        if card_id in held_ids:
            return True
        if card.get("drainHeld") is True:
            return True
        def _meta_is_held(m: Any) -> bool:
            return isinstance(m, dict) and (
                m.get("drainHeld") is True
                or str(m.get("state") or "") == "cleanup_pending"
                or m.get("procDrainUnverified") is True
                or m.get("identityConflict") is True
            )

        meta = card.get("procMeta")
        if _meta_is_held(meta):
            return True
        for key in ("drainHeldCardIds", "drainHeldCards"):
            val = card.get(key)
            if isinstance(val, list) and card_id in [str(x) for x in val]:
                return True
        for run in (card.get("runs") or []):
            if not isinstance(run, dict):
                continue
            if run.get("drainHeld") is True:
                return True
            rmeta = run.get("procMeta")
            if _meta_is_held(rmeta):
                return True
            if str(run.get("reasonCode") or "") == "orphan_process_drain_unverified":
                drained = (
                    isinstance(rmeta, dict)
                    and str(rmeta.get("state") or "") == "drained"
                    and not _meta_is_held(rmeta)
                )
                if not drained:
                    return True
        for key in ("drainHeld", "drainHeldCards"):
            val = detail.get(key)
            if val is True:
                return True
            if isinstance(val, list) and card_id in [str(x) for x in val]:
                return True
            if isinstance(val, dict):
                for dk, dv in val.items():
                    if str(dk) == card_id and dv:
                        return True
        return False

    @staticmethod
    def _detail_has_pending_blocking(detail: dict[str, Any], card_id: str) -> bool:
        for key in ("decisions", "pendingDecisions", "blockingDecisions"):
            items = detail.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                status = str(item.get("status") or "").lower()
                if status and status not in ("pending", "open", "unresolved", "blocking"):
                    continue
                if item.get("blocking") is False:
                    continue
                if item.get("resolved") is True or item.get("confirmed") is True:
                    continue
                cids_raw: Any = item.get("cardIds") or item.get("blocksCards") or []
                if isinstance(item.get("cardId"), str) and item.get("cardId"):
                    cids_raw = [*cids_raw, item["cardId"]] if isinstance(cids_raw, list) else [item["cardId"]]
                if isinstance(cids_raw, str):
                    cids_raw = [cids_raw]
                if isinstance(cids_raw, (list, tuple, set)):
                    cids = {str(x).strip() for x in cids_raw if str(x).strip()}
                else:
                    cids = set()
                if cids and card_id not in cids:
                    continue
                return True
        brief = detail.get("brief")
        if isinstance(brief, dict):
            pd = brief.get("pendingDecisions")
            if isinstance(pd, list) and pd:
                return True
        return False

    def _queued_cards_fallback(self, role: str) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        try:
            runs = self.store.list_runs()
        except Exception:
            return cards
        for run_summary in runs or []:
            if not isinstance(run_summary, dict):
                continue
            ref = str(run_summary.get("taskRef") or "")
            if not ref:
                continue
            try:
                detail = self.store.get_run_detail(ref)
            except Exception:
                continue
            if not isinstance(detail, dict) or detail.get("status") != "running":
                continue
            all_cards = [c for c in (detail.get("cards") or []) if isinstance(c, dict)]
            status_by_id = {
                str(c.get("cardId") or ""): str(c.get("status") or "") for c in all_cards
            }
            card_by_id = {str(c.get("cardId") or ""): c for c in all_cards}
            held_ids = {
                str(x) for x in (
                    detail.get("drainHeldCardIds")
                    or detail.get("heldCardIds")
                    or detail.get("drainHeldCards")
                    or []
                )
            }
            detail_artifact_type = normalize_artifact_type(detail.get("artifactType") or "code")

            def _fallback_inherits_isolated(card_obj: dict[str, Any], card_deps: list[str]) -> bool:
                if detail_artifact_type != "code" or not REMOTE_ISOLATED_VERIFY_ROLES:
                    return False
                if card_obj.get("isolatedVerifyRequired") is True:
                    return True
                upstream_cids: set[str] = set()
                stack_d = list(card_deps)
                while stack_d:
                    d_cid = str(stack_d.pop())
                    if d_cid in upstream_cids:
                        continue
                    upstream_cids.add(d_cid)
                    uc = card_by_id.get(d_cid)
                    if isinstance(uc, dict):
                        stack_d.extend(str(x) for x in (uc.get("dependsOn") or []))
                for u_cid in upstream_cids:
                    uc = card_by_id.get(u_cid)
                    if not isinstance(uc, dict):
                        continue
                    for r_entry in (uc.get("runs") or []):
                        if not isinstance(r_entry, dict):
                            continue
                        r_role = str(r_entry.get("role") or "").strip().lower()
                        if r_role in REMOTE_ISOLATED_VERIFY_ROLES and (
                            str(r_entry.get("status") or "") == "passed"
                            or bool(str(r_entry.get("commitSha") or "").strip())
                        ):
                            return True
                    u_assigned = str(uc.get("assignedRole") or "").strip().lower()
                    if u_assigned in REMOTE_ISOLATED_VERIFY_ROLES and (
                        str(uc.get("status") or "") == "passed"
                        or bool(str(uc.get("commitSha") or "").strip())
                    ):
                        return True
                for r_entry in (card_obj.get("runs") or []):
                    if not isinstance(r_entry, dict):
                        continue
                    r_role = str(r_entry.get("role") or "").strip().lower()
                    if r_role in REMOTE_ISOLATED_VERIFY_ROLES and (
                        bool(str(r_entry.get("commitSha") or "").strip())
                        or bool(str(r_entry.get("worktreePath") or "").strip())
                    ):
                        return True
                return False

            for card in all_cards:
                if card.get("status") != "queued":
                    continue
                card_id = str(card.get("cardId") or "")
                eligible = [str(r) for r in (card.get("eligibleRoles") or [])]
                if role not in eligible:
                    continue
                excluded = [
                    str(r).strip().lower()
                    for r in (card.get("excludedRoles") or card.get("excluded_roles") or [])
                ]
                if role in excluded:
                    continue
                deps = [str(d) for d in (card.get("dependsOn") or [])]
                if any(status_by_id.get(dep) != "passed" for dep in deps):
                    continue
                if self._detail_card_drain_held(card, detail, card_id, held_ids):
                    continue
                if self._detail_has_pending_blocking(detail, card_id):
                    continue
                isolated_verify_required = (
                    detail_artifact_type == "code"
                    and (
                        (role in REMOTE_ISOLATED_VERIFY_ROLES)
                        or _fallback_inherits_isolated(card, deps)
                    )
                )
                cards.append({
                    "taskRef": ref,
                    "runId": str(detail.get("runId") or ""),
                    "projectId": str(detail.get("projectId") or ""),
                    "runTitle": str(detail.get("title") or ""),
                    "runScope": str(detail.get("scope") or ""),
                    "baseCommit": str(detail.get("baseCommit") or ""),
                    "artifactType": detail_artifact_type,
                    "approvalMode": str(detail.get("approvalMode") or ""),
                    "cardId": card_id,
                    "title": str(card.get("title") or ""),
                    "summary": str(card.get("summary") or ""),
                    "paths": [str(p) for p in (card.get("paths") or [])],
                    "dependsOn": deps,
                    "eligibleRoles": eligible,
                    "verifyCommands": card.get("verifyCommands"),
                    "verifyCommandsKnown": ("verifyCommands" in card and card.get("verifyCommands") is not None),
                    "verifyPythonPath": card.get("verifyPythonPath") or [],
                    "timeoutSeconds": int(card.get("timeoutSeconds") or 1200),
                    "maxAttempts": int(card.get("maxAttempts") or 2),
                    "attempt": int(card.get("attempt") or 0),
                    "status": "queued",
                    "isolatedVerifyRequired": isolated_verify_required,
                })
        return cards

    @staticmethod
    def _lease_public(lease: McpLease) -> dict[str, Any]:
        return {
            "dispatchId": lease.dispatch_id,
            "taskRef": lease.task_ref,
            "cardId": lease.card_id,
            "role": lease.role,
            "attempt": int(lease.attempt),
            "artifactType": lease.artifact_type,
            "submitAttempts": int(lease.submit_attempts),
            "maxSubmitAttempts": int(lease.max_submit_attempts),
            "leaseExpiresAt": _utc_iso(lease.lease_expires_at),
            "worktreePath": lease.worktree_path,
        }

    def list_cards(self, role: str) -> dict[str, Any]:
        clean = self._require_pull_role(role)
        self._touch_role(clean)
        cards = self._queued_cards(clean)
        with self._lock:
            leases = [self._lease_public(lease) for lease in self._leases.values() if lease.role == clean]
        return {
            "ok": True,
            "role": clean,
            "cards": cards,
            "count": len(cards),
            "activeLeases": leases,
        }

    # ── Handoff / worktree helpers ───────────────────────────────────────────

    def _handoff_text(self, job: dict[str, Any]) -> str:
        ctx = getattr(self.scheduler, "_handoff_context", None)
        if not isinstance(ctx, dict):
            return ""
        key = (str(job.get("runId") or ""), str(job.get("cardId") or ""))
        raw: Any = None
        lock = getattr(self.scheduler, "_lock", None)
        try:
            if lock is not None:
                with lock:
                    raw = ctx.get(key)
            else:
                raw = ctx.get(key)
        except Exception:
            raw = None
        if not raw:
            return ""
        fmt = getattr(self.scheduler, "_format_handoff", None)
        text = ""
        if callable(fmt):
            try:
                text = str(fmt(dict(raw) if isinstance(raw, dict) else raw) or "")
            except Exception:
                text = ""
        if not text:
            if isinstance(raw, str):
                text = raw
            else:
                try:
                    text = json.dumps(raw, ensure_ascii=False, sort_keys=True)
                except (TypeError, ValueError):
                    text = str(raw)
        text = redact_secrets_only(text)
        if len(text) > _HANDOFF_MAX_CHARS:
            text = text[: max(0, _HANDOFF_MAX_CHARS - 3)].rstrip() + "..."
        return text

    def _cleanup_lease_worktree(self, lease: McpLease, *, check_drain_held: bool = True) -> bool:
        handle = lease.handle
        if handle is None:
            return True
        if check_drain_held and lease.dispatch_id and self._query_dispatch_drain_held(lease.dispatch_id) is not False:
            return False
        wt_raw = str(getattr(handle, "worktree_dir", "") or lease.worktree_path or "").strip()
        cleanup_failed = False
        detach = getattr(self.runtime, "detach_mounts", None)
        if callable(detach):
            try:
                detach(handle)
            except Exception:
                cleanup_failed = True
        cleanup = getattr(self.runtime, "cleanup_worktree", None)
        if callable(cleanup):
            try:
                cleanup(handle)
            except Exception:
                cleanup_failed = True
        if wt_raw:
            try:
                if Path(wt_raw).exists():
                    return False
            except OSError:
                return False
        return not cleanup_failed

    def _maybe_capture_handoff(
        self,
        lease: McpLease,
        *,
        reason_code: str,
        verify_failure: dict[str, Any] | None = None,
    ) -> None:
        handle = lease.handle
        if handle is None:
            return
        cap = getattr(self.scheduler, "_capture_handoff", None)
        if not callable(cap):
            return
        try:
            if hasattr(self.runtime, "has_worktree_changes") and not self.runtime.has_worktree_changes(handle):
                return
        except Exception:
            return
        job = dict(lease.job or {})
        job.setdefault("taskRef", lease.task_ref)
        job.setdefault("attempt", lease.attempt)
        job.setdefault("role", lease.role)
        job.setdefault("runId", lease.run_id)
        job.setdefault("cardId", lease.card_id)
        job.setdefault("paths", list((lease.job or {}).get("paths") or []))
        try:
            cap(job, handle, reason_code=reason_code, verify_failure=verify_failure)
        except Exception:
            pass

    def _clear_handoff(self, lease: McpLease) -> None:
        clear = getattr(self.scheduler, "_clear_handoff", None)
        if callable(clear):
            try:
                clear(lease.run_id, lease.card_id)
            except Exception:
                pass

    def _reattach_repo_map(self, handle: Any, paths: list[str]) -> None:
        if handle is None:
            return
        ensure = getattr(self.runtime, "ensure_repo_map_file", None)
        if callable(ensure):
            try:
                ensure(handle, paths)
            except Exception:
                pass

    def _write_live_progress(
        self,
        lease: McpLease,
        *,
        message: str = "",
        phase: str | None = None,
        current_action: str = "",
        notify: bool = True,
    ) -> None:
        now = time.time()
        text = _redact_bounded(message, 240)
        cur_phase = phase or lease.phase or "thinking"
        progress: dict[str, Any] = {
            "turn": int(lease.submit_attempts),
            "phase": cur_phase,
            "currentAction": _redact_bounded(current_action or text or "MCP 桌面端执行中", 240),
            "message": text,
            "elapsedSec": round(max(0.0, now - lease.created_at), 1),
            "mcpRole": lease.role,
            "submitAttempts": int(lease.submit_attempts),
            "maxSubmitAttempts": int(lease.max_submit_attempts),
            "leaseExpiresAt": _utc_iso(lease.lease_expires_at),
        }
        if lease.handle is not None:
            metrics_fn = getattr(self.runtime, "live_diff_metrics", None)
            if callable(metrics_fn):
                try:
                    metrics = metrics_fn(
                        lease.handle.worktree_dir,
                        list(getattr(lease.handle, "linked_mounts", []) or []),
                    )
                    progress["diffStats"] = {
                        "files": int(metrics.get("files", 0) or 0),
                        "insertions": int(metrics.get("insertions", 0) or 0),
                        "deletions": int(metrics.get("deletions", 0) or 0),
                    }
                    progress["changedFiles"] = int(metrics.get("files", 0) or 0)
                    progress["insertions"] = int(metrics.get("insertions", 0) or 0)
                    progress["deletions"] = int(metrics.get("deletions", 0) or 0)
                    progress["changedPaths"] = list(metrics.get("changedPaths") or [])
                except Exception:
                    pass
        updater = getattr(self.store, "update_dispatch_live_progress", None)
        if not callable(updater):
            updater = getattr(self.store, "update_live_progress", None)
        if not callable(updater):
            return
        try:
            updater(lease.dispatch_id, progress, notify=notify)
        except TypeError:
            try:
                updater(lease.dispatch_id, progress)
            except Exception:
                pass
        except Exception:
            pass

    # ── Claim ────────────────────────────────────────────────────────────────

    def _claim_card_payload(
        self,
        job: dict[str, Any],
        lease: McpLease,
        *,
        workspace_path: str,
        worktree_path: str,
        handoff: str,
    ) -> dict[str, Any]:
        card: dict[str, Any] = {
            "dispatchId": lease.dispatch_id,
            "taskRef": lease.task_ref,
            "runId": lease.run_id,
            "projectId": str(job.get("projectId") or ""),
            "runTitle": str(job.get("runTitle") or ""),
            "runScope": str(job.get("runScope") or ""),
            "cardId": lease.card_id,
            "title": str(job.get("cardTitle") or ""),
            "summary": str(job.get("cardSummary") or ""),
            "paths": [str(p) for p in (job.get("paths") or [])],
            "dependsOn": [str(d) for d in (job.get("dependsOn") or [])],
            "eligibleRoles": [str(r) for r in (job.get("eligibleRoles") or [lease.role])],
            "verifyCommands": job.get("verifyCommands") or [],
            "verifyPythonPath": [str(p) for p in (job.get("verifyPythonPath") or [])],
            "timeoutSeconds": int(job.get("timeoutSeconds") or 1200),
            "maxAttempts": int(job.get("maxAttempts") or 2),
            "attempt": int(lease.attempt),
            "role": lease.role,
            "branchName": lease.branch_name,
            "artifactType": lease.artifact_type,
            "baseCommit": str(job.get("baseCommit") or ""),
            "issueVersion": int(job.get("issueVersion") or 1),
            "confirmedDecisions": [
                dict(item) if isinstance(item, dict) else item
                for item in list(job.get("confirmedDecisions") or [])
            ],
            "reviewFeedback": str(job.get("reviewFeedback") or ""),
            "workspacePath": workspace_path,
            "worktreePath": worktree_path,
            "submitAttempt": 0,
            "maxSubmitAttempts": int(lease.max_submit_attempts),
            "leaseExpiresAt": _utc_iso(lease.lease_expires_at),
        }
        if isinstance(job.get("artifactSpec"), dict):
            card["artifactSpec"] = dict(job.get("artifactSpec") or {})
        if handoff:
            card["handoff"] = handoff
        project_id = str(job.get("projectId") or "").strip()
        if project_id:
            try:
                raw_db_path = getattr(self.store, "db_path", None)
                if raw_db_path:
                    mem_path = Path(raw_db_path).parent / "project-memory.sqlite3"
                else:
                    mem_path = Path(self.data_root) / "project-memory.sqlite3"
                if mem_path.is_file() and mem_path.stat().st_size > 0:
                    memory_block = VerifiedMemoryStore(mem_path).build_memory_context_block(
                        project_id,
                        target_paths=[str(p) for p in (job.get("paths") or [])],
                    )
                    if memory_block:
                        card["projectMemory"] = str(memory_block)
            except Exception:
                pass
        return card

    def _next_retry_delay(self, attempts: int) -> float:
        base = max(0.0, float(self.settlement_retry_interval_sec))
        if base <= 0.0:
            return 0.0
        exp = min(max(0, int(attempts) - 1), 4)
        return min(_SETTLEMENT_RETRY_MAX_INTERVAL_SEC, base * float(1 << exp))

    def _activate_claimed_lease(
        self,
        lease: McpLease,
        job: dict[str, Any],
        *,
        workspace_path: str,
        worktree_path: str,
        handoff: str,
        lease_seconds: int,
    ) -> dict[str, Any]:
        now = time.time()
        lease.created_at = now
        lease.lease_expires_at = now + lease_seconds
        lease.last_heartbeat_at = now
        with self._lock:
            self._leases[lease.dispatch_id] = lease
            self._last_seen[lease.role] = now
        self._notify_scheduler_state()
        self._write_live_progress(lease, current_action="MCP 桌面端已领单", phase="thinking", notify=True)
        card = self._claim_card_payload(
            job,
            lease,
            workspace_path=workspace_path,
            worktree_path=worktree_path,
            handoff=handoff,
        )
        return {"ok": True, "claimed": True, "card": card}

    def _resolve_pending_claim_for_role(self, role: str, *, lease_seconds: int) -> dict[str, Any] | None:
        """Resolve any pending claim verification owned by *role* before claiming a new card."""
        while True:
            with self._lock:
                candidates = [
                    did for did, entry in self._pending_claim_verifications.items()
                    if entry.get("role") == role and did not in self._verifying_claims
                ]
                in_progress = any(
                    entry.get("role") == role and did in self._verifying_claims
                    for did, entry in self._pending_claim_verifications.items()
                )
            if not candidates:
                if in_progress:
                    limits = self.role_concurrency_limits(role)
                    max_total = max(1, int(limits["maxTotal"]))
                    with self._lock:
                        unsettled_role_leases = sum(1 for l in self._leases.values() if l.role == role)
                        role_pending_claims = sum(
                            1 for e in self._pending_claim_verifications.values()
                            if e.get("role") == role
                        )
                    if (unsettled_role_leases + role_pending_claims) >= max_total:
                        raise StoreError("mcp_state_unavailable", "待核实领单正在确认状态，请稍后重试", status=503)
                    return None
                return None
            did = candidates[0]
            with self._lock:
                entry = self._pending_claim_verifications.get(did)
                if entry is None or did in self._verifying_claims:
                    continue
                self._verifying_claims.add(did)
                self._inflight_settlements = int(self._inflight_settlements or 0) + 1
            try:
                cancel_state = self._query_dispatch_cancelled(did)
                if cancel_state is None:
                    with self._lock:
                        cur = self._pending_claim_verifications.get(did)
                        if cur is not None:
                            cur["attempts"] = int(cur.get("attempts") or 0) + 1
                            cur["next_retry_at"] = self._monotonic() + self._next_retry_delay(cur["attempts"])
                    raise StoreError("mcp_state_unavailable", "暂无法确认待交付卡片的取消状态，请稍后重试", status=503)
                with self._lock:
                    popped = self._pending_claim_verifications.pop(did, None)
                if popped is None:
                    continue
                lease = popped["lease"]
                if cancel_state is True:
                    self._settle_cancelled(lease)
                    continue
                if time.time() >= float(popped.get("expires_at") or 0.0):
                    self._requeue_undelivered_claim(
                        lease, summary="未交付待核实领单已过期，已原子撤回队列",
                    )
                    continue
                if self._is_draining_or_paused():
                    with self._lock:
                        self._pending_claim_verifications[did] = popped
                    raise StoreError(
                        "draining_or_paused",
                        "守护进程正在排空换版或准入暂停，暂不接受新的 MCP 领单",
                        status=409,
                    )
                popped_job = popped["job"]
                if (
                    normalize_artifact_type(popped_job.get("artifactType") or "code") == "code"
                    and self._requires_isolated_verify(role, popped_job)
                ):
                    iso_ok, iso_reason = self._check_isolated_verify_ready(
                        _json_list(popped_job.get("verifyCommands"), [])
                    )
                    if not iso_ok:
                        self._requeue_undelivered_claim(
                            lease,
                            summary=f"Docker 隔离验证运行时不可用，待核实代码卡已撤回队列: {iso_reason}",
                        )
                        return {
                            "ok": False,
                            "claimed": False,
                            "code": "isolated_verify_unavailable",
                            "error": f"远端 code 卡需要可用的 Docker 隔离验证运行时: {iso_reason}",
                        }
                return self._activate_claimed_lease(
                    lease,
                    popped_job,
                    workspace_path=str(popped.get("workspace_path") or ""),
                    worktree_path=str(popped.get("worktree_path") or ""),
                    handoff=str(popped.get("handoff") or ""),
                    lease_seconds=lease_seconds,
                )
            finally:
                with self._lock:
                    self._verifying_claims.discard(did)
                    self._inflight_settlements = max(0, int(self._inflight_settlements or 0) - 1)
                self._notify_scheduler_state()

    def claim_next(
        self,
        role: str,
        *,
        lease_sec: int = 1800,
    ) -> dict[str, Any]:
        clean = self._require_pull_role(role)
        lease_seconds = _clamp_lease_sec(lease_sec)
        if self.sandbox_mode:
            raise StoreError(
                "sandbox_read_only",
                "当前处于只读沙箱预览模式（TEAMUP_SANDBOX=1），已禁止 MCP 领单与写操作",
                status=403,
            )
        if self._is_draining_or_paused():
            raise StoreError(
                "draining_or_paused",
                "守护进程正在排空换版或准入暂停，暂不接受新的 MCP 领单",
                status=409,
            )
        self._touch_role(clean)
        resolved = self._resolve_pending_claim_for_role(clean, lease_seconds=lease_seconds)
        if resolved is not None:
            return resolved
        sched = self.scheduler
        sched_lock = getattr(sched, "_lock", None)
        reserved = {"yes": False}

        @contextmanager
        def _claim_fence():
            def _check() -> bool:
                if bool(getattr(sched, "_draining", False)):
                    return False
                if bool(getattr(sched, "_admission_paused", False)):
                    return False
                stop_ev = getattr(sched, "_stop", None)
                if stop_ev is not None and hasattr(stop_ev, "is_set") and stop_ev.is_set():
                    return False
                with self._lock:
                    self._inflight_claims += 1
                reserved["yes"] = True
                return True

            if sched_lock is not None:
                with sched_lock:
                    ok = _check()
            else:
                with self._lock:
                    ok = _check()
            yield ok

        try:
            limits = self.role_concurrency_limits(clean)
            inherited_cache = _WAIT_PROBE_CACHE.get()
            probe_cache: dict[tuple[str, ...], tuple[bool, str]] = (
                dict(inherited_cache) if inherited_cache is not None else {}
            )

            # Pre-probe ONLY claimable ready candidates in queue order BEFORE entering
            # store._tx() so blocking subprocesses never hold TeamUpStore._lock
            # or SQLite BEGIN IMMEDIATE. Stop early on first candidate with
            # nonIsolatedRoles or probed-ok isolated image tuple.
            remote_verify_mode = configured_remote_verify_mode()
            skip_docker_probe = remote_verify_mode == REMOTE_VERIFY_MODE_HOST
            if not skip_docker_probe:
                list_ready_fn = getattr(self.store, "list_claimable_ready_candidates", None)
                if callable(list_ready_fn):
                    ready_cands = list_ready_fn(
                        available_roles={clean},
                        per_role_concurrency=int(limits["maxTotal"]),
                        max_concurrency=(
                            None
                            if clean in REMOTE_ISOLATED_VERIFY_ROLES
                            else int(getattr(self.scheduler, "max_concurrency", 12) or 12)
                        ),
                        per_project_concurrency=(
                            int(limits["perProject"]) if clean in REMOTE_ISOLATED_VERIFY_ROLES else None
                        ),
                        max_active_projects=(
                            int(limits["maxProjects"]) if clean in REMOTE_ISOLATED_VERIFY_ROLES else None
                        ),
                        exclude_global_cap_roles=(
                            None if clean in REMOTE_ISOLATED_VERIFY_ROLES else REMOTE_ISOLATED_VERIFY_ROLES
                        ),
                    )
                else:
                    ready_cands = []
                for cand in ready_cands:
                    if cand.get("nonIsolatedRoles"):
                        break
                    if not cand.get("isolatedRoles"):
                        continue
                    if normalize_artifact_type(cand.get("artifactType") or "code") != "code":
                        break
                    cmds = _json_list(cand.get("verifyCommands"), [])
                    try:
                        img_key = tuple(required_docker_verify_images(cmds))
                    except ValueError:
                        continue
                    cached_probe = probe_cache.get(img_key)
                    if cached_probe is None:
                        cached_probe = self._check_isolated_verify_ready(cmds)
                        probe_cache[img_key] = cached_probe
                    if cached_probe[0]:
                        break

            def _isolated_verify_filter(run_row: Any, task_row: Any) -> bool:
                run_atype = normalize_artifact_type(
                    run_row["artifact_type"] if "artifact_type" in run_row.keys() else "code"
                )
                if run_atype != "code":
                    return True
                if skip_docker_probe:
                    return True
                cmds = _json_list(task_row["verify_commands_json"], [])
                try:
                    img_key = tuple(required_docker_verify_images(cmds))
                except ValueError:
                    return False
                cached = probe_cache.get(img_key)
                if cached is None:
                    return False
                return bool(cached[0])

            if clean in REMOTE_ISOLATED_VERIFY_ROLES:
                claim_kwargs: dict[str, Any] = {
                    "available_roles": {clean},
                    "role_priority": lambda _r: (0.0, 0),
                    "incarnation_id": str(getattr(self.scheduler, "incarnation_id", "") or ""),
                    "tx_fence": _claim_fence,
                    "per_role_concurrency": int(limits["maxTotal"]),
                    "max_concurrency": None,
                    "per_project_concurrency": int(limits["perProject"]),
                    "max_active_projects": int(limits["maxProjects"]),
                    "isolated_verify_filter": _isolated_verify_filter,
                }
            else:
                claim_kwargs = {
                    "available_roles": {clean},
                    "role_priority": lambda _r: (0.0, 0),
                    "incarnation_id": str(getattr(self.scheduler, "incarnation_id", "") or ""),
                    "tx_fence": _claim_fence,
                    "per_role_concurrency": int(limits["maxTotal"]),
                    "max_concurrency": int(getattr(self.scheduler, "max_concurrency", 12) or 12),
                    "exclude_global_cap_roles": REMOTE_ISOLATED_VERIFY_ROLES,
                    "isolated_verify_filter": _isolated_verify_filter,
                }
            job = self.store.claim_next_dispatch(**claim_kwargs)
            if not job:
                return {"ok": True, "claimed": False, "card": None}
            if (
                not skip_docker_probe
                and normalize_artifact_type(job.get("artifactType") or "code") == "code"
                and self._requires_isolated_verify(clean, job)
            ):
                job_cmds = _json_list(job.get("verifyCommands"), [])
                cached_job_probe: tuple[bool, str] | None = None
                try:
                    cached_job_probe = probe_cache.get(tuple(required_docker_verify_images(job_cmds)))
                except ValueError as exc:
                    cached_job_probe = (False, str(exc))
                iso_ready, iso_reason = (
                    cached_job_probe
                    if cached_job_probe is not None
                    else self._check_isolated_verify_ready(job_cmds)
                )
                if not iso_ready:
                    did_refuse = str(job.get("dispatchId") or "")
                    self._requeue_undelivered_claim(
                        McpLease(
                            dispatch_id=did_refuse,
                            role=clean,
                            card_id=str(job.get("cardId") or ""),
                            task_ref=str(job.get("taskRef") or ""),
                            run_id=str(job.get("runId") or ""),
                        ),
                        summary=f"Docker 隔离验证运行时不可用，已拒绝领取需隔离的代码卡: {iso_reason}",
                    )
                    return {
                        "ok": False,
                        "claimed": False,
                        "code": "isolated_verify_unavailable",
                        "error": f"code 卡需要可用的 Docker 隔离验证运行时: {iso_reason}",
                    }

            dispatch_id = str(job.get("dispatchId") or "")
            task_ref = str(job.get("taskRef") or "")
            card_id = str(job.get("cardId") or "")
            attempt = int(job.get("attempt") or 1)
            paths = [str(p) for p in (job.get("paths") or [])]
            artifact_type = normalize_artifact_type(job.get("artifactType") or "code")
            handle: Any = None
            worktree_path = ""
            workspace_path = str((job.get("project") or {}).get("workspace_path") or "")

            if artifact_type == "code":
                repo_path = Path(workspace_path)
                try:
                    base_commit = str(job.get("baseCommit") or "") or self.runtime.resolve_head_commit(repo_path)
                    worktree_dir = (
                        self.data_root / "worktrees" / task_ref / card_id / f"a{attempt}-{dispatch_id[-6:]}"
                    )
                    shared_dirs = (job.get("project") or {}).get("readonlyMounts") or []
                    handle = self.runtime.prepare_worktree(
                        repo_path=repo_path,
                        base_commit=base_commit,
                        worktree_dir=worktree_dir,
                        branch_name=str(job.get("branchName") or ""),
                        shared_dirs=shared_dirs,
                        upstream_commits=job.get("upstreamCommits") or [],
                    )
                    if (job.get("verifyCommands") and self._requires_isolated_verify(clean, job)
                            and getattr(self.runtime, "name", "") == "local_worktree"
                            and not skip_docker_probe):
                        from .docker_verify import capture_checkout_pin

                        try:
                            handle.checkout_pin = capture_checkout_pin(
                                handle.worktree_dir, handle.effective_base or base_commit,
                            )
                        except (OSError, ValueError):
                            job_cmds_pin = _json_list(job.get("verifyCommands"), [])
                            pin_required = remote_verify_mode == REMOTE_VERIFY_MODE_DOCKER
                            if not pin_required:
                                pin_probe = probe_remote_verify_readiness(
                                    job_cmds_pin,
                                    mode=remote_verify_mode,
                                )
                                pin_required = (
                                    not pin_probe.get("ok")
                                    or pin_probe.get("verifyMode") == REMOTE_VERIFY_MODE_DOCKER
                                )
                            if pin_required:
                                self._requeue_undelivered_claim(
                                    McpLease(dispatch_id=dispatch_id, role=clean, card_id=card_id,
                                             task_ref=task_ref, run_id=str(job.get("runId") or ""),
                                             handle=handle, worktree_path=str(handle.worktree_dir)),
                                    summary="无法冻结隔离验测基线，未交付代码卡已退回",
                                )
                                return {"ok": False, "claimed": False, "code": "isolated_verify_unavailable",
                                        "error": "无法冻结隔离验测基线"}
                            handle.checkout_pin = None
                            handle.checkout_pin_deferred_fallback = True
                    ensure = getattr(self.runtime, "ensure_repo_map_file", None)
                    if callable(ensure):
                        try:
                            ensure(handle, paths)
                        except Exception:
                            pass
                    worktree_path = str(handle.worktree_dir)
                    workspace_path = worktree_path
                except Exception as exc:
                    if handle is not None:
                        self._cleanup_lease_worktree(
                            McpLease(dispatch_id=dispatch_id, role=clean, handle=handle)
                        )
                    err_text = _redact_bounded(str(exc) or "worktree_prepare_failed", 400)
                    settled_fail = self._persist_settlement(
                        dispatch_id,
                        passed=False,
                        reason_code="worktree_prepare_failed",
                        summary=err_text,
                    )
                    self._notify_scheduler_state()
                    if settled_fail is not None:
                        self._wake_scheduler()
                    return {
                        "ok": False,
                        "claimed": False,
                        "code": "worktree_prepare_failed",
                        "error": err_text,
                    }
                try:
                    self.store.mark_dispatch_runtime(
                        dispatch_id, worktree_path=worktree_path, status="running",
                    )
                except Exception as exc:
                    err_text = _redact_bounded(str(exc) or "mcp_state_unavailable", 400)
                    undelivered_lease = McpLease(
                        dispatch_id=dispatch_id,
                        role=clean,
                        card_id=card_id,
                        task_ref=task_ref,
                        run_id=str(job.get("runId") or ""),
                        handle=handle,
                        worktree_path=worktree_path,
                    )
                    self._requeue_undelivered_claim(
                        undelivered_lease,
                        summary=f"运行登记异常，未交付代码卡已原子撤回队列: {err_text}",
                    )
                    return {
                        "ok": False,
                        "claimed": False,
                        "code": "mcp_state_unavailable",
                        "error": err_text,
                    }
            else:
                try:
                    self.store.mark_dispatch_runtime(dispatch_id, worktree_path="", status="running")
                except Exception as exc:
                    err_text = _redact_bounded(str(exc), 400)
                    settled_fail = self._persist_settlement(
                        dispatch_id,
                        passed=False,
                        reason_code="mcp_undelivered_requeued",
                        summary=err_text,
                        undelivered_requeue=True,
                    )
                    self._notify_scheduler_state()
                    if settled_fail is not None:
                        self._wake_scheduler()
                    return {"ok": False, "claimed": False, "code": "headless_cli_failed", "error": err_text}

            handoff = self._handoff_text(job)
            now = time.time()
            lease = McpLease(
                dispatch_id=dispatch_id,
                role=clean,
                card_id=card_id,
                task_ref=task_ref,
                run_id=str(job.get("runId") or ""),
                attempt=attempt,
                job=dict(job),
                handle=handle,
                worktree_path=worktree_path,
                branch_name=str(job.get("branchName") or ""),
                artifact_type=artifact_type,
                created_at=now,
                lease_expires_at=now + lease_seconds,
                submit_attempts=0,
                max_submit_attempts=_MAX_SUBMIT_ATTEMPTS,
                last_heartbeat_at=now,
                last_message="",
                phase="thinking",
            )
            cancel_state = self._query_dispatch_cancelled(dispatch_id)
            if cancel_state is True:
                self._settle_cancelled(lease)
                return {"ok": True, "claimed": False, "card": None}
            if cancel_state is None:
                with self._lock:
                    self._pending_claim_verifications[dispatch_id] = {
                        "role": clean,
                        "lease": lease,
                        "job": dict(job),
                        "workspace_path": workspace_path,
                        "worktree_path": worktree_path,
                        "handoff": handoff,
                        "expires_at": now + lease_seconds,
                        "attempts": 1,
                        "next_retry_at": self._monotonic() + self._next_retry_delay(1),
                    }
                self._notify_scheduler_state()
                raise StoreError("mcp_state_unavailable", "暂无法确认卡片取消状态，已暂停交付，请稍后重试", status=503)

            return self._activate_claimed_lease(
                lease,
                job,
                workspace_path=workspace_path,
                worktree_path=worktree_path,
                handoff=handoff,
                lease_seconds=lease_seconds,
            )
        finally:
            if reserved["yes"]:
                with self._lock:
                    if self._inflight_claims > 0:
                        self._inflight_claims -= 1
                self._notify_scheduler_state()

    # ── Long-poll wait ───────────────────────────────────────────────────────

    def _wait_after(self, seq: int, tick: int, timeout: float) -> tuple[int, int]:
        waiter = getattr(self.broadcaster, "wait_after", None)
        if not callable(waiter):
            time.sleep(min(max(0.0, timeout), 0.2))
            return seq, tick
        try:
            result = waiter(seq, tick, timeout=timeout)
        except TypeError:
            result = waiter(seq, timeout=timeout)
        try:
            new_seq, new_tick = result
            return int(new_seq), int(new_tick)
        except (TypeError, ValueError):
            return seq, tick

    def _role_active_accounting(self, role: str) -> tuple[int, dict[str, int]]:
        """Return (total_active, project_active_counts) matching store.py without double-counting SQL and memory."""
        seen_dids: set[str] = set()
        total = 0
        counts: dict[str, int] = {}
        read_fn = getattr(self.store, "_read", None)
        if callable(read_fn):
            try:
                held_pred_fn = getattr(self.store, "_drain_held_sql_predicate", None)
                is_held_fn = getattr(self.store, "_is_dispatch_drain_held", None)
                held_pred = held_pred_fn("d.") if callable(held_pred_fn) else "0"
                with read_fn() as conn:
                    rows = conn.execute(
                        "SELECT d.dispatch_id, r.project_id, d.status, d.reason_code, d.proc_meta_json, d.pid, d.pgid "
                        "FROM dispatches d JOIN runs r ON r.run_id = d.run_id "
                        "WHERE d.role = ? "
                        "  AND (d.status IN ('running','verifying') "
                        f"   OR (d.status IN ('cancelled','failed') AND {held_pred}))",
                        (role,),
                    ).fetchall()
                sql_seen: set[str] = set()
                sql_total = 0
                sql_counts: dict[str, int] = {}
                for row in rows:
                    did = str(row["dispatch_id"])
                    if did in sql_seen:
                        continue
                    if row["status"] in ("cancelled", "failed") and (
                        not callable(is_held_fn) or not is_held_fn(row)
                    ):
                        continue
                    sql_seen.add(did)
                    sql_total += 1
                    pid = str(row["project_id"] or "")
                    if pid:
                        sql_counts[pid] = sql_counts.get(pid, 0) + 1
                seen_dids.update(sql_seen)
                total += sql_total
                for pid, cnt in sql_counts.items():
                    counts[pid] = counts.get(pid, 0) + cnt
            except Exception:
                pass
        with self._lock:
            for lease in self._leases.values():
                if lease.role != role or lease.dispatch_id in seen_dids:
                    continue
                seen_dids.add(lease.dispatch_id)
                total += 1
                job = lease.job if isinstance(lease.job, dict) else {}
                proj = job.get("project") if isinstance(job.get("project"), dict) else {}
                pid = str(proj.get("project_id") or job.get("projectId") or "")
                if pid:
                    counts[pid] = counts.get(pid, 0) + 1
            for did, entry in self._pending_claim_verifications.items():
                if entry.get("role") != role or did in seen_dids:
                    continue
                seen_dids.add(did)
                total += 1
                job = entry.get("job") if isinstance(entry.get("job"), dict) else {}
                proj = job.get("project") if isinstance(job.get("project"), dict) else {}
                pid = str(proj.get("project_id") or job.get("projectId") or "")
                if pid:
                    counts[pid] = counts.get(pid, 0) + 1
        return total, counts

    def _role_project_active_counts(self, role: str) -> dict[str, int]:
        return self._role_active_accounting(role)[1]

    def _filter_claimable_cards(
        self,
        role: str,
        cards: list[dict[str, Any]],
        limits: dict[str, int],
    ) -> list[dict[str, Any]]:
        if not cards:
            return cards
        max_total = max(1, int(limits["maxTotal"]))
        total_active, proj_counts = self._role_active_accounting(role)
        if total_active >= max_total:
            return []
        if role not in REMOTE_ISOLATED_VERIFY_ROLES:
            return cards
        per_proj = max(1, int(limits["perProject"]))
        max_projs = max(1, int(limits["maxProjects"]))
        active_projs = {p for p, c in proj_counts.items() if c > 0}
        out: list[dict[str, Any]] = []
        for card in cards:
            pid = str(card.get("projectId") or "")
            if proj_counts.get(pid, 0) >= per_proj:
                continue
            if pid not in active_projs and len(active_projs) >= max_projs:
                continue
            out.append(card)
        return out

    def wait_for_card(
        self,
        role: str,
        *,
        timeout_sec: int = 300,
        auto_claim: bool = True,
    ) -> dict[str, Any]:
        clean = self._require_pull_role(role)
        timeout = _finite_int(timeout_sec, 300, code="invalid_timeout_sec", label="timeoutSec")
        timeout = max(0, min(300, timeout))
        self._touch_role(clean)
        with self._lock:
            self._watchers[clean] = int(self._watchers.get(clean, 0) or 0) + 1
        try:
            deadline = time.monotonic() + float(timeout)
            seq = int(getattr(self.broadcaster, "_seq", 0) or 0)
            tick = int(getattr(self.broadcaster, "_live_tick", 0) or 0)
            first_pass = True
            wait_probe_cache: dict[tuple[str, ...], tuple[bool, str]] = {}
            wait_probe_cache_ts: float = 0.0
            wait_probe_ttl_sec = 2.0
            while True:
                self._touch_role(clean)
                if self._is_scheduler_stopped():
                    return {
                        "ok": True,
                        "claimed": False,
                        "timeout": False,
                        "stopped": True,
                        "role": clean,
                    }
                if self._is_draining_or_paused():
                    return {
                        "ok": True,
                        "claimed": False,
                        "timeout": False,
                        "draining": True,
                        "role": clean,
                    }
                remaining = deadline - time.monotonic()
                if not first_pass and remaining <= 0:
                    return {"ok": True, "claimed": False, "timeout": True, "role": clean}
                first_pass = False
                limits = self.role_concurrency_limits(clean)
                max_total = max(1, int(limits["maxTotal"]))
                with self._lock:
                    active_lease_count = sum(
                        1 for lease in self._leases.values()
                        if lease.role == clean
                    )
                    pending_claim_count = sum(
                        1 for entry in self._pending_claim_verifications.values()
                        if entry.get("role") == clean
                    )
                if auto_claim and pending_claim_count > 0 and active_lease_count < max_total:
                    try:
                        res = self.claim_next(clean)
                    except StoreError as exc:
                        if exc.code == "draining_or_paused":
                            return {
                                "ok": True,
                                "claimed": False,
                                "timeout": False,
                                "draining": True,
                                "role": clean,
                            }
                        raise
                    if isinstance(res, dict) and res.get("ok") is False:
                        return res
                    if isinstance(res, dict) and res.get("claimed"):
                        return res
                if (active_lease_count + pending_claim_count) < max_total:
                    cards = self._filter_claimable_cards(clean, self._queued_cards(clean), limits)
                    if cards:
                        if auto_claim:
                            if configured_remote_verify_mode() == REMOTE_VERIFY_MODE_HOST:
                                any_card_ready = True
                            else:
                                now_probe = time.monotonic()
                                if wait_probe_cache and (now_probe - wait_probe_cache_ts) >= wait_probe_ttl_sec:
                                    wait_probe_cache.clear()
                                any_card_ready = False
                                for cand_card in cards:
                                    if not cand_card.get("isolatedVerifyRequired"):
                                        any_card_ready = True
                                        break
                                    raw_cand_cmds = cand_card.get("verifyCommands")
                                    if raw_cand_cmds is None:
                                        matched_cmds: Any = None
                                        list_ready_fn = getattr(self.store, "list_claimable_ready_candidates", None)
                                        if callable(list_ready_fn):
                                            try:
                                                auth_cands = list_ready_fn(
                                                    available_roles={clean},
                                                    per_project_concurrency=int(limits["perProject"]),
                                                    max_active_projects=int(limits["maxProjects"]),
                                                )
                                            except Exception:
                                                auth_cands = []
                                            target_key = (str(cand_card.get("runId") or ""), str(cand_card.get("cardId") or ""))
                                            for auth_cand in auth_cands or []:
                                                if (
                                                    isinstance(auth_cand, dict)
                                                    and (str(auth_cand.get("runId") or ""), str(auth_cand.get("cardId") or "")) == target_key
                                                ):
                                                    matched_cmds = auth_cand.get("verifyCommands")
                                                    break
                                        if matched_cmds is None:
                                            any_card_ready = True
                                            break
                                        cand_cmds = _json_list(matched_cmds, [])
                                    else:
                                        cand_cmds = _json_list(raw_cand_cmds, [])
                                    try:
                                        img_key = tuple(required_docker_verify_images(cand_cmds))
                                    except ValueError:
                                        continue
                                    cached_probe = wait_probe_cache.get(img_key)
                                    if cached_probe is None:
                                        if not wait_probe_cache:
                                            wait_probe_cache_ts = time.monotonic()
                                        cached_probe = self._check_isolated_verify_ready(cand_cmds)
                                        wait_probe_cache[img_key] = cached_probe
                                    if cached_probe[0]:
                                        any_card_ready = True
                                        break
                            if not any_card_ready:
                                wait_timeout = min(2.0, max(0.0, deadline - time.monotonic()))
                                if timeout == 0 or wait_timeout <= 0:
                                    return {"ok": True, "claimed": False, "timeout": True, "role": clean}
                                seq, tick = self._wait_after(seq, tick, wait_timeout)
                                continue
                        if not auto_claim:
                            return {
                                "ok": True,
                                "claimed": False,
                                "available": True,
                                "card": cards[0],
                                "cards": cards,
                                "role": clean,
                            }
                        try:
                            cache_token = _WAIT_PROBE_CACHE.set(wait_probe_cache)
                            try:
                                res = self.claim_next(clean)
                            finally:
                                _WAIT_PROBE_CACHE.reset(cache_token)
                        except StoreError as exc:
                            if exc.code == "draining_or_paused":
                                return {
                                    "ok": True,
                                    "claimed": False,
                                    "timeout": False,
                                    "draining": True,
                                    "role": clean,
                                }
                            raise
                        if isinstance(res, dict) and res.get("ok") is False:
                            return res
                        if isinstance(res, dict) and res.get("claimed"):
                            return res
                wait_timeout = min(5.0, max(0.0, deadline - time.monotonic()))
                if timeout == 0 or wait_timeout <= 0:
                    return {"ok": True, "claimed": False, "timeout": True, "role": clean}
                seq, tick = self._wait_after(seq, tick, wait_timeout)
        finally:
            with self._lock:
                cur = int(self._watchers.get(clean, 1) or 1)
                if cur <= 1:
                    self._watchers.pop(clean, None)
                else:
                    self._watchers[clean] = cur - 1
            self._touch_role(clean)

    # ── Lease lookup / lifecycle ─────────────────────────────────────────────

    def _require_lease(self, dispatch_id: str, role: str) -> McpLease:
        clean = self._require_pull_role(role)
        did = str(dispatch_id or "").strip()
        with self._lock:
            lease = self._leases.get(did)
        if lease is None:
            raise StoreError(
                "mcp_lease_not_found",
                f"未找到 MCP 领单租约: {did or '(empty)'}",
                status=404,
                details={"dispatchId": did},
            )
        if lease.role != clean:
            raise StoreError(
                "mcp_role_mismatch",
                f"租约归属角色 {lease.role} 与当前角色 {clean} 不一致，无权操作",
                status=403,
                details={"dispatchId": did, "leaseRole": lease.role, "role": clean},
            )
        return lease

    def _drop_lease(self, lease: McpLease) -> bool:
        with self._lock:
            current = self._leases.get(lease.dispatch_id)
            if current is not lease:
                return False
            self._leases.pop(lease.dispatch_id, None)
        self._broadcast_live()
        self._notify_scheduler_state()
        return True

    def _extend_lease(self, lease: McpLease, extend_sec: int) -> float:
        now = time.time()
        delta = max(0, min(
            int(_LEASE_EXTEND_CAP_SEC),
            _finite_int(extend_sec, 600, code="invalid_extend_sec", label="extendSec"),
        ))
        with self._lock:
            base_created = lease.created_at if lease.created_at > 0 else now
            cap = base_created + _LEASE_EXTEND_CAP_SEC
            lease.lease_expires_at = min(cap, max(float(lease.lease_expires_at), now + delta))
            lease.last_heartbeat_at = now
            return lease.lease_expires_at

    def _mark_status(self, lease: McpLease, status: str) -> None:
        try:
            self.store.mark_dispatch_runtime(lease.dispatch_id, status=status)
        except Exception:
            pass

    @staticmethod
    def _inspect_settled_dispatch(
        settled: Any,
        dispatch_id: str,
        *,
        expected_commit_sha: str = "",
    ) -> tuple[str, dict[str, Any] | None]:
        """Inspect authoritative settlement state for *dispatch_id* from finish_dispatch detail."""
        if not isinstance(settled, dict):
            return "unknown", None
        target = str(dispatch_id or "").strip()
        if not target:
            return "unknown", None
        found: dict[str, Any] | None = None
        for card in settled.get("cards") or []:
            if not isinstance(card, dict):
                continue
            for run_entry in card.get("runs") or []:
                if isinstance(run_entry, dict) and str(run_entry.get("dispatchId") or "") == target:
                    found = run_entry
                    break
            if found is not None:
                break
        if found is None:
            if str(settled.get("status") or "").lower() == "cancelled":
                return "cancelled", None
            return "unknown", None
        disp_status = str(found.get("status") or "").lower()
        if disp_status == "cancelled":
            return "cancelled", found
        if disp_status == "passed":
            if expected_commit_sha:
                actual_sha = str(found.get("commitSha") or "")
                if actual_sha != str(expected_commit_sha):
                    return "failed", found
            return "accepted", found
        if disp_status == "failed":
            return "failed", found
        return "unknown", found

    @staticmethod
    def _build_usage_snapshot(
        lease: McpLease | None,
        *,
        call_id: str | None = None,
        model: str | None = None,
        reported_usage: Any = _UNSET,
    ) -> dict[str, Any] | None:
        if lease is None:
            return None
        job = lease.job if isinstance(lease.job, dict) else {}
        project_id = str(job.get("projectId") or "")
        task_ref = str(lease.task_ref or job.get("taskRef") or "")
        if not project_id or not task_ref:
            return None
        eff_call_id = (
            str(call_id).strip()
            if call_id is not None and str(call_id).strip()
            else f"mcp:submit-{max(1, int(lease.submit_attempts or 0) + 1)}"
        )
        eff_model = lease.actual_model if model is None else str(model)
        raw_usage = lease.reported_usage if reported_usage is _UNSET else reported_usage
        return {
            "project_id": project_id,
            "task_ref": task_ref,
            "dispatch_id": lease.dispatch_id,
            "attempt": int(lease.attempt or 1),
            "call_id": eff_call_id,
            "role": lease.role,
            "model": eff_model,
            "purpose": "discuss" if lease.artifact_type in ("consult", "research") else "implement",
            "reported_usage": dict(raw_usage) if isinstance(raw_usage, dict) else None,
        }

    @staticmethod
    def _usage_queue_key(snapshot: dict[str, Any]) -> str:
        return f"{snapshot.get('dispatch_id', '')}:{snapshot.get('call_id', '')}"

    def _enqueue_pending_usage(self, snapshot: dict[str, Any]) -> str:
        key = self._usage_queue_key(snapshot)
        delay = self._next_retry_delay(1)
        with self._lock:
            self._pending_usage_records[key] = {
                "snapshot": dict(snapshot),
                "attempts": 1,
                "next_retry_at": self._monotonic() + delay,
            }
            while len(self._pending_usage_records) > _MAX_PENDING_USAGE_RECORDS:
                oldest_key = next(iter(self._pending_usage_records))
                if oldest_key == key and len(self._pending_usage_records) == 1:
                    break
                self._pending_usage_records.pop(oldest_key, None)
        return key

    def _record_or_enqueue_usage(self, snapshot: dict[str, Any] | None) -> tuple[bool, str | None]:
        if not isinstance(snapshot, dict):
            return True, None
        key = self._usage_queue_key(snapshot)
        if self._record_mcp_usage_snapshot(snapshot):
            with self._lock:
                self._pending_usage_records.pop(key, None)
            return True, None
        return False, self._enqueue_pending_usage(snapshot)

    def _record_retry_attempt_usage(
        self,
        lease: McpLease,
        usage_snapshot: dict[str, Any] | None,
    ) -> None:
        if isinstance(usage_snapshot, dict) and usage_snapshot.get("reported_usage") is not None:
            self._record_or_enqueue_usage(usage_snapshot)
        with self._lock:
            lease.actual_model = ""
            lease.reported_usage = None

    def _record_mcp_usage_snapshot(self, snapshot: dict[str, Any] | None) -> bool:
        if not isinstance(snapshot, dict):
            return True
        rec_fn = getattr(self.store, "record_usage_call", None)
        if not callable(rec_fn):
            return True
        u = snapshot.get("reported_usage") if isinstance(snapshot.get("reported_usage"), dict) else None
        input_tokens: int | None = None
        cache_read: int | None = None
        cache_write: int | None = None
        output_tokens: int | None = None
        input_includes_cache: bool | None = None
        source = "unknown"
        precision = "unknown"
        unknown_reason = "usage_not_reported_by_mcp"
        if u is not None:
            raw_in = u.get("input_tokens")
            raw_cr = u.get("cache_read_tokens")
            raw_cw = u.get("cache_write_tokens")
            output_tokens = u.get("output_tokens")
            incl = u.get("input_includes_cache")
            if raw_in is not None and raw_cr is not None and incl is not None:
                if incl is True:
                    if raw_cr + (raw_cw or 0) > raw_in:
                        unknown_reason = "invalid_usage_bounds"
                    else:
                        input_tokens = raw_in
                        cache_read = raw_cr
                        cache_write = raw_cw
                        input_includes_cache = True
                        source = "api_receipt"
                        precision = "exact"
                        unknown_reason = ""
                else:
                    total_in = raw_in + raw_cr + (raw_cw or 0)
                    if total_in > _SQLITE_INT64_MAX:
                        unknown_reason = "invalid_usage_bounds"
                    else:
                        input_tokens = total_in
                        cache_read = raw_cr
                        cache_write = raw_cw
                        input_includes_cache = False
                        source = "api_receipt"
                        precision = "exact"
                        unknown_reason = ""
            elif raw_in is not None and raw_cr is None:
                input_tokens = raw_in
                cache_write = raw_cw
                input_includes_cache = incl
                unknown_reason = "cache_read_not_reported"
            else:
                cache_write = raw_cw
                input_includes_cache = incl
                unknown_reason = "ambiguous_cache_accounting"
        try:
            rec_fn(
                project_id=snapshot["project_id"],
                task_ref=snapshot["task_ref"],
                dispatch_id=snapshot["dispatch_id"],
                attempt=snapshot["attempt"],
                turn=1,
                call_id=snapshot["call_id"],
                role=snapshot["role"],
                model=snapshot["model"],
                purpose=snapshot["purpose"],
                input_tokens=input_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                output_tokens=output_tokens,
                input_includes_cache=input_includes_cache,
                is_cumulative=False,
                granularity="call",
                source=source,
                precision=precision,
                unknown_reason=unknown_reason,
            )
            return True
        except Exception:
            return False

    def _record_mcp_usage_once(self, lease: McpLease | None) -> None:
        if lease is None:
            return
        with self._lock:
            if lease.usage_recorded:
                return
            snap = self._build_usage_snapshot(lease)
        if self._record_mcp_usage_snapshot(snap):
            with self._lock:
                lease.usage_recorded = True

    def _sample_active_code_leases(self) -> int:
        """Throttled non-blocking git status progress sampler executed outside `_lock` and `submit_lock`."""
        now_mono = self._monotonic()
        now_wall = time.time()
        with self._lock:
            if self._stopped:
                return 0
            candidates = [
                (lease, str(getattr(lease.handle, "worktree_dir", "") or lease.worktree_path or "").strip())
                for lease in self._leases.values()
                if lease.artifact_type == "code"
                and not lease.submitting
                and float(lease.lease_expires_at or 0.0) > now_wall
                and (lease.last_fs_sample_at <= 0.0 or (now_mono - lease.last_fs_sample_at) >= _FS_SAMPLE_INTERVAL_SEC)
            ]
        sampled = 0
        git_env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
        for lease, wt_str in candidates:
            if not wt_str:
                continue
            wt_path = Path(wt_str)
            if not wt_path.is_dir():
                continue
            with self._lock:
                if (
                    self._stopped
                    or self._leases.get(lease.dispatch_id) is not lease
                    or lease.submitting
                    or time.time() >= float(lease.lease_expires_at or 0.0)
                ):
                    continue
            try:
                proc = subprocess.run(
                    [
                        "git", "--no-optional-locks", "-c", "core.quotepath=false",
                        "status", "--porcelain", "-z", "--untracked-files=all",
                    ],
                    cwd=str(wt_path),
                    stdin=subprocess.DEVNULL,
                    env=git_env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=2.0,
                    check=False,
                    **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
                )
            except Exception:
                with self._lock:
                    if not self._stopped and self._leases.get(lease.dispatch_id) is lease and not lease.submitting:
                        lease.last_fs_sample_at = self._monotonic()
                continue
            if proc.returncode != 0:
                with self._lock:
                    if not self._stopped and self._leases.get(lease.dispatch_id) is lease and not lease.submitting:
                        lease.last_fs_sample_at = self._monotonic()
                continue
            count = 0
            parts = (proc.stdout or "").split("\x00")
            idx = 0
            while idx < len(parts):
                entry = parts[idx]
                idx += 1
                if len(entry) < 4:
                    continue
                xy = entry[:2]
                rel = entry[3:].replace("\\", "/")
                if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
                    idx += 1  # Skip NUL-separated source path for renames/copies.
                if not rel or rel == ".teamup/repo-map.md" or rel == ".teamup/" or rel.startswith(".teamup/"):
                    continue
                count += 1
            now_after = self._monotonic()
            should_push = False
            phase = "thinking"
            with self._lock:
                if (
                    self._stopped
                    or self._leases.get(lease.dispatch_id) is not lease
                    or lease.submitting
                    or time.time() >= float(lease.lease_expires_at or 0.0)
                ):
                    continue
                lease.last_fs_sample_at = now_after
                prev = lease.last_fs_changed_count
                lease.last_fs_changed_count = count
                if count != prev and (count > 0 or prev > 0):
                    should_push = True
                elif count > 0 and (now_after - lease.last_fs_progress_at) >= _FS_PROGRESS_REPEAT_SEC:
                    should_push = True
                if should_push:
                    lease.last_fs_progress_at = now_after
                    phase = "editing" if count > 0 else (lease.phase or "thinking")
            sampled += 1
            if should_push:
                if self._query_dispatch_cancelled(lease.dispatch_id) is not False:
                    continue
                with self._lock:
                    if (
                        self._stopped
                        or self._leases.get(lease.dispatch_id) is not lease
                        or lease.submitting
                        or time.time() >= float(lease.lease_expires_at or 0.0)
                    ):
                        continue
                action = f"MCP 桌面端修改中（已变更 {count} 个文件）" if count > 0 else "MCP 桌面端执行中"
                try:
                    self._write_live_progress(
                        lease,
                        phase=phase,
                        current_action=action,
                        message=action,
                        notify=True,
                    )
                except Exception:
                    pass
        return sampled

    def _trigger_async_code_lease_sampling(self) -> bool:
        """Spawn at most one bounded daemon thread to sample active code leases without blocking callers."""
        now_mono = self._monotonic()
        now_wall = time.time()
        with self._lock:
            if self._stopped or self._fs_sampler_running:
                return False
            has_due = any(
                lease.artifact_type == "code"
                and not lease.submitting
                and float(lease.lease_expires_at or 0.0) > now_wall
                and (lease.last_fs_sample_at <= 0.0 or (now_mono - lease.last_fs_sample_at) >= _FS_SAMPLE_INTERVAL_SEC)
                for lease in self._leases.values()
            )
            if not has_due:
                return False
            self._fs_sampler_running = True

        def _runner() -> None:
            try:
                self._sample_active_code_leases()
            except Exception:
                pass
            finally:
                with self._lock:
                    self._fs_sampler_running = False

        thread = threading.Thread(target=_runner, name="teamup-mcp-fs-sampler", daemon=True)
        try:
            thread.start()
            return True
        except Exception:
            with self._lock:
                self._fs_sampler_running = False
            return False

    def _call_finish_dispatch(self, dispatch_id: str, fin_kw: dict[str, Any]) -> dict[str, Any]:
        return self.scheduler._finish_dispatch(dispatch_id, **fin_kw)

    def _persist_settlement(
        self,
        dispatch_id: str,
        *,
        passed: bool,
        reason_code: str = "",
        summary: str = "",
        commit_sha: str = "",
        actual_model: str = "",
        delivery: dict[str, Any] | None = None,
        verify_failure: dict[str, Any] | None = None,
        auto_accept_turbo: bool = False,
        undelivered_requeue: bool = False,
        lease: McpLease | None = None,
        clear_handoff: bool = False,
        cleanup_worktree: bool = True,
        usage_snapshot: Any = _UNSET,
        proc_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Persist terminal state; retain a rate-limited durable retry entry + drain placeholder on store failure."""
        if undelivered_requeue:
            usage_snap = None
        elif usage_snapshot is _UNSET:
            if lease is not None and isinstance(lease.pending_usage_snapshot, dict):
                usage_snap = dict(lease.pending_usage_snapshot)
            else:
                usage_snap = self._build_usage_snapshot(lease)
        else:
            usage_snap = dict(usage_snapshot) if isinstance(usage_snapshot, dict) else None
        frozen: dict[str, Any] = {
            "passed": bool(passed),
            "reason_code": str(reason_code or ""),
            "commit_sha": str(commit_sha or ""),
            "actual_model": str(actual_model or ""),
            "summary": str(summary or ""),
            "delivery": dict(delivery) if isinstance(delivery, dict) else None,
            "verify_failure": dict(verify_failure) if isinstance(verify_failure, dict) else None,
            "auto_accept_turbo": bool(auto_accept_turbo),
            "undelivered_requeue": bool(undelivered_requeue),
            "retained_worktree_path": "",
            "cleanup_after_settlement_handle": (
                lease.handle
                if (lease is not None and bool(auto_accept_turbo) and not cleanup_worktree and lease.handle is not None)
                else None
            ),
            "proc_meta": dict(proc_meta) if isinstance(proc_meta, dict) and proc_meta else None,
            "usage_snapshot": usage_snap,
            "usage_recorded": False,
            "attempts": 0,
            "next_retry_at": 0.0,
        }
        with self._lock:
            if lease is not None:
                lease.pending_verify_result = None
                lease.pending_commit_result = None
                lease.pending_usage_snapshot = None
            self._pending_settlements[dispatch_id] = frozen
            self._flushing_settlements.add(dispatch_id)
            self._inflight_settlements = int(self._inflight_settlements or 0) + 1
        settled: dict[str, Any] | None = None
        made_progress = False
        try:
            if lease is not None:
                trusted_wt = str(
                    getattr(lease.handle, "worktree_dir", "") or lease.worktree_path or ""
                ).strip()
                cleaned_wt = True
                if cleanup_worktree:
                    drain_now = self._query_dispatch_drain_held(dispatch_id)
                    if drain_now is False:
                        cleaned_wt = self._cleanup_lease_worktree(lease)
                    else:
                        cleaned_wt = False
                if frozen["undelivered_requeue"]:
                    retained_wt = "" if cleaned_wt else trusted_wt
                    frozen["retained_worktree_path"] = retained_wt
                    with self._lock:
                        cur = self._pending_settlements.get(dispatch_id)
                        if cur is not None:
                            cur["retained_worktree_path"] = retained_wt
                if clear_handoff:
                    self._clear_handoff(lease)
                self._drop_lease(lease)
            try:
                if frozen["undelivered_requeue"]:
                    settled = self.store.requeue_undelivered_dispatch(
                        dispatch_id,
                        summary=frozen["summary"],
                        worktree_path=frozen["retained_worktree_path"],
                    )
                else:
                    fin_kw: dict[str, Any] = {
                        "passed": frozen["passed"],
                        "reason_code": frozen["reason_code"],
                        "commit_sha": frozen["commit_sha"],
                        "actual_model": frozen["actual_model"],
                        "summary": frozen["summary"],
                        "delivery": frozen["delivery"],
                        "verify_failure": frozen["verify_failure"],
                    }
                    if frozen.get("proc_meta"):
                        fin_kw["proc_meta"] = frozen["proc_meta"]
                    settled = self._call_finish_dispatch(dispatch_id, fin_kw)
            except Exception:
                settled = None
                with self._lock:
                    cur = self._pending_settlements.get(dispatch_id)
                    if cur is not None:
                        cur["attempts"] = int(cur.get("attempts") or 0) + 1
                        cur["next_retry_at"] = self._monotonic() + self._next_retry_delay(cur["attempts"])
            else:
                made_progress = True
                if not frozen["undelivered_requeue"] and frozen.get("usage_snapshot") is not None:
                    ok_usage, _ = self._record_or_enqueue_usage(frozen["usage_snapshot"])
                    if ok_usage:
                        frozen["usage_recorded"] = True
                        if lease is not None:
                            with self._lock:
                                lease.usage_recorded = True
                with self._lock:
                    self._pending_settlements.pop(dispatch_id, None)
                if (
                    frozen["auto_accept_turbo"]
                    and isinstance(settled, dict)
                    and settled.get("status") != "accepted"
                ):
                    outcome, _ = self._inspect_settled_dispatch(
                        settled, dispatch_id, expected_commit_sha=frozen["commit_sha"],
                    )
                    if outcome == "accepted":
                        auto = getattr(self.scheduler, "_maybe_auto_accept_turbo", None)
                        if callable(auto):
                            try:
                                auto(settled, dispatch_id=dispatch_id)
                            except Exception:
                                pass
            return settled
        finally:
            with self._lock:
                self._flushing_settlements.discard(dispatch_id)
                self._inflight_settlements = max(0, int(self._inflight_settlements or 0) - 1)
            self._notify_scheduler_state()
            if made_progress:
                self._wake_scheduler()

    def flush_pending_usage_records(self, *, skip_keys: set[str] | None = None) -> int:
        """Idempotently retry due usage-only writes without re-running settlement, cleanup, or turbo gates."""
        now_mono = self._monotonic()
        excluded = set(skip_keys or ())
        with self._lock:
            due_keys = [
                key for key, entry in self._pending_usage_records.items()
                if key not in self._flushing_usage_records
                and key not in excluded
                and now_mono >= float(entry.get("next_retry_at") or 0.0)
            ]
        flushed = 0
        for key in due_keys:
            now_mono = self._monotonic()
            with self._lock:
                entry = self._pending_usage_records.get(key)
                if (
                    entry is None
                    or key in self._flushing_usage_records
                    or now_mono < float(entry.get("next_retry_at") or 0.0)
                ):
                    continue
                self._flushing_usage_records.add(key)
                snap = dict(entry.get("snapshot") or {})
            ok = False
            try:
                ok = self._record_mcp_usage_snapshot(snap)
            finally:
                with self._lock:
                    self._flushing_usage_records.discard(key)
                    cur = self._pending_usage_records.get(key)
                    if ok:
                        self._pending_usage_records.pop(key, None)
                        flushed += 1
                    elif cur is not None:
                        attempts = int(cur.get("attempts") or 0) + 1
                        if attempts >= _USAGE_RETRY_MAX_ATTEMPTS:
                            self._pending_usage_records.pop(key, None)
                        else:
                            cur["attempts"] = attempts
                            cur["next_retry_at"] = self._monotonic() + self._next_retry_delay(attempts)
        return flushed

    def flush_pending_settlements(self) -> int:
        """Idempotently retry due pending terminal settlements and decoupled usage-only records."""
        now_mono = self._monotonic()
        with self._lock:
            pending_ids = [
                did for did, entry in self._pending_settlements.items()
                if did not in self._flushing_settlements
                and now_mono >= float(entry.get("next_retry_at") or 0.0)
            ]
        flushed = 0
        newly_enqueued_usage_keys: set[str] = set()
        for dispatch_id in pending_ids:
            now_mono = self._monotonic()
            with self._lock:
                entry = self._pending_settlements.get(dispatch_id)
                if (
                    entry is None
                    or dispatch_id in self._flushing_settlements
                    or now_mono < float(entry.get("next_retry_at") or 0.0)
                ):
                    continue
                self._flushing_settlements.add(dispatch_id)
                self._inflight_settlements = int(self._inflight_settlements or 0) + 1
                frozen = dict(entry)
            made_progress = False
            try:
                try:
                    if frozen.get("undelivered_requeue"):
                        settled = self.store.requeue_undelivered_dispatch(
                            dispatch_id,
                            summary=str(frozen.get("summary") or ""),
                            worktree_path=str(frozen.get("retained_worktree_path") or ""),
                        )
                    else:
                        fin_kw = {
                            "passed": frozen.get("passed"),
                            "reason_code": frozen.get("reason_code", ""),
                            "commit_sha": frozen.get("commit_sha", ""),
                            "actual_model": frozen.get("actual_model", ""),
                            "summary": frozen.get("summary", ""),
                            "delivery": frozen.get("delivery"),
                            "verify_failure": frozen.get("verify_failure"),
                        }
                        if frozen.get("proc_meta"):
                            fin_kw["proc_meta"] = frozen["proc_meta"]
                        settled = self._call_finish_dispatch(dispatch_id, fin_kw)
                except Exception:
                    with self._lock:
                        cur = self._pending_settlements.get(dispatch_id)
                        if cur is not None:
                            cur["attempts"] = int(cur.get("attempts") or 0) + 1
                            cur["next_retry_at"] = self._monotonic() + self._next_retry_delay(cur["attempts"])
                    continue
                made_progress = True
                if (
                    not frozen.get("undelivered_requeue")
                    and not frozen.get("usage_recorded")
                    and frozen.get("usage_snapshot") is not None
                ):
                    ok_usage, enq_key = self._record_or_enqueue_usage(frozen.get("usage_snapshot"))
                    if not ok_usage and enq_key:
                        newly_enqueued_usage_keys.add(enq_key)
                with self._lock:
                    self._pending_settlements.pop(dispatch_id, None)
                if (
                    frozen.get("auto_accept_turbo")
                    and isinstance(settled, dict)
                ):
                    outcome, _ = self._inspect_settled_dispatch(
                        settled, dispatch_id, expected_commit_sha=str(frozen.get("commit_sha") or ""),
                    )
                    if outcome in ("accepted", "cancelled"):
                        pending_handle = frozen.get("cleanup_after_settlement_handle")
                        if pending_handle is not None and self._query_dispatch_drain_held(dispatch_id) is False:
                            try:
                                tmp_lease = McpLease(dispatch_id=dispatch_id, handle=pending_handle)
                                self._cleanup_lease_worktree(tmp_lease)
                            except Exception:
                                pass
                    if outcome == "accepted" and settled.get("status") != "accepted":
                        auto = getattr(self.scheduler, "_maybe_auto_accept_turbo", None)
                        if callable(auto):
                            try:
                                auto(settled, dispatch_id=dispatch_id)
                            except Exception:
                                pass
                flushed += 1
            finally:
                with self._lock:
                    self._flushing_settlements.discard(dispatch_id)
                    self._inflight_settlements = max(0, int(self._inflight_settlements or 0) - 1)
                if made_progress:
                    self._notify_scheduler_state()
                    self._wake_scheduler()
        flushed += self.flush_pending_usage_records(skip_keys=newly_enqueued_usage_keys)
        return flushed

    def _requeue_undelivered_claim(
        self,
        lease: McpLease,
        *,
        summary: str = "未交付待核实领单已原子撤回队列",
    ) -> dict[str, Any] | None:
        return self._persist_settlement(
            lease.dispatch_id,
            passed=False,
            reason_code="mcp_undelivered_requeued",
            summary=_redact_bounded(summary, _SUMMARY_MAX_CHARS),
            undelivered_requeue=True,
            lease=lease,
            clear_handoff=False,
            cleanup_worktree=True,
        )

    def _settle_cancelled(self, lease: McpLease, *, usage_snapshot: Any = _UNSET) -> dict[str, Any]:
        self._persist_settlement(
            lease.dispatch_id,
            passed=False,
            reason_code="task_cancelled",
            summary="MCP 桌面端卡片已取消",
            lease=lease,
            clear_handoff=True,
            cleanup_worktree=True,
            usage_snapshot=usage_snapshot,
        )
        return {"ok": False, "code": "dispatch_cancelled", "cancelled": True}

    def _settle_failure(
        self,
        lease: McpLease,
        *,
        reason_code: str,
        summary: str,
        verify_failure: dict[str, Any] | None = None,
        capture_handoff: bool = True,
        clear_handoff: bool = False,
        cleanup_worktree: bool = True,
        usage_snapshot: Any = _UNSET,
    ) -> dict[str, Any] | None:
        rc = redact_secrets_only(str(reason_code or "").strip())[:120] or "headless_cli_failed"
        summary_text = _redact_bounded(summary or rc, _SUMMARY_MAX_CHARS)
        if capture_handoff:
            self._maybe_capture_handoff(lease, reason_code=rc, verify_failure=verify_failure)
        return self._persist_settlement(
            lease.dispatch_id,
            passed=False,
            reason_code=rc,
            actual_model=lease.actual_model,
            summary=summary_text,
            verify_failure=verify_failure,
            lease=lease,
            clear_handoff=clear_handoff,
            cleanup_worktree=cleanup_worktree,
            usage_snapshot=usage_snapshot,
        )

    def _settle_expired(self, lease: McpLease, *, usage_snapshot: Any = _UNSET) -> dict[str, Any] | None:
        return self._settle_failure(
            lease,
            reason_code="headless_timed_out",
            summary="MCP 租约超时未续约，已回收隔离工作树",
            capture_handoff=True,
            usage_snapshot=usage_snapshot,
        )

    def _settle_drain_held(
        self,
        lease: McpLease,
        *,
        summary: str,
        verify_failure: dict[str, Any] | None = None,
        usage_snapshot: Any = _UNSET,
        proc_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        return self._persist_settlement(
            lease.dispatch_id,
            passed=False,
            reason_code="orphan_process_drain_unverified",
            actual_model=lease.actual_model,
            summary=_redact_bounded(summary or "隔离验证进程或容器排空未确认，已冻结现场", _SUMMARY_MAX_CHARS),
            verify_failure=verify_failure,
            lease=lease,
            clear_handoff=False,
            cleanup_worktree=False,
            usage_snapshot=usage_snapshot,
            proc_meta=proc_meta,
        )

    def _finish_success(
        self,
        lease: McpLease,
        *,
        summary: str,
        commit_sha: str,
        delivery: dict[str, Any],
        usage_snapshot: Any = _UNSET,
    ) -> dict[str, Any] | None:
        return self._persist_settlement(
            lease.dispatch_id,
            passed=True,
            reason_code="completed",
            commit_sha=commit_sha,
            actual_model=lease.actual_model,
            summary=summary,
            delivery=delivery,
            auto_accept_turbo=True,
            lease=lease,
            clear_handoff=True,
            cleanup_worktree=False,
            usage_snapshot=usage_snapshot,
        )

    # ── Heartbeat ────────────────────────────────────────────────────────────

    def heartbeat(
        self,
        dispatch_id: str,
        *,
        role: str,
        message: str = "",
        extend_sec: int = 600,
    ) -> dict[str, Any]:
        lease = self._require_lease(dispatch_id, role)
        self._guard_not_drain_held(lease, settle_if_held=False)
        cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
        if cancel_state is True:
            acquired = lease.submit_lock.acquire(blocking=False)
            if acquired:
                try:
                    with self._lock:
                        still_current = self._leases.get(lease.dispatch_id) is lease
                    if still_current:
                        return self._settle_cancelled(lease)
                finally:
                    lease.submit_lock.release()
            return {"ok": False, "code": "dispatch_cancelled", "cancelled": True}
        if cancel_state is None:
            raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
        text = _redact_bounded(message, 240)
        delta = max(0, min(
            int(_LEASE_EXTEND_CAP_SEC),
            _finite_int(extend_sec, 600, code="invalid_extend_sec", label="extendSec"),
        ))
        expired_now = False
        with self._lock:
            if self._leases.get(lease.dispatch_id) is not lease:
                raise StoreError(
                    "mcp_lease_not_found",
                    f"未找到 MCP 领单租约: {lease.dispatch_id}",
                    status=404,
                )
            now = time.time()
            if now >= float(lease.lease_expires_at or 0.0):
                expired_now = True
            else:
                base_created = lease.created_at if lease.created_at > 0 else now
                cap = base_created + _LEASE_EXTEND_CAP_SEC
                lease.lease_expires_at = min(cap, max(float(lease.lease_expires_at), now + max(0, delta)))
                lease.last_heartbeat_at = now
                lease.last_message = text
                self._last_seen[lease.role] = now
                expires_at = lease.lease_expires_at
                submit_attempt = lease.submit_attempts
                max_submit = lease.max_submit_attempts
        if expired_now:
            acquired = lease.submit_lock.acquire(blocking=False)
            if acquired:
                try:
                    with self._lock:
                        still_expired = (
                            self._leases.get(lease.dispatch_id) is lease
                            and time.time() >= float(lease.lease_expires_at or 0.0)
                        )
                    if still_expired:
                        held_exp = self._query_dispatch_drain_held(lease.dispatch_id)
                        if held_exp is True:
                            self._settle_drain_held(lease, summary="隔离验证进程或容器排空未确认，已冻结现场")
                            raise StoreError(
                                "orphan_process_drain_unverified",
                                "旧执行容器或进程排空未确认，已冻结现场，禁止回收工作树",
                                status=409,
                            )
                        if held_exp is None:
                            raise StoreError(
                                "mcp_state_unavailable",
                                "暂无法读取派发排空状态，请稍后重试",
                                status=503,
                            )
                        self._settle_expired(lease)
                finally:
                    lease.submit_lock.release()
            raise StoreError("mcp_lease_expired", "MCP 领单租约已过期", status=409)
        self._write_live_progress(
            lease,
            message=text,
            phase=lease.phase or "thinking",
            current_action=text or "MCP 桌面端执行中",
            notify=True,
        )
        return {
            "ok": True,
            "cancelled": False,
            "dispatchId": lease.dispatch_id,
            "role": lease.role,
            "leaseExpiresAt": _utc_iso(expires_at),
            "submitAttempt": submit_attempt,
            "maxSubmitAttempts": max_submit,
            "message": text,
        }


    # ── Release / sweep / shutdown ───────────────────────────────────────────

    def release(self, dispatch_id: str, *, role: str, reason: str = "") -> dict[str, Any]:
        lease = self._require_lease(dispatch_id, role)
        with lease.submit_lock:
            with self._lock:
                if self._leases.get(lease.dispatch_id) is not lease:
                    raise StoreError(
                        "mcp_lease_not_found",
                        f"未找到 MCP 领单租约: {lease.dispatch_id}",
                        status=404,
                    )
                expired_now = time.time() >= float(lease.lease_expires_at or 0.0)
            if expired_now:
                self._guard_not_drain_held(lease, settle_if_held=True)
                self._settle_expired(lease)
                raise StoreError("mcp_lease_expired", "MCP 领单租约已过期，无法主动释放", status=409)
            self._guard_not_drain_held(lease, settle_if_held=True)
            cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_state is True:
                return self._settle_cancelled(lease)
            if cancel_state is None:
                raise StoreError("mcp_state_unavailable", "暂无法读取派发状态，请稍后重试", status=503)
            with self._lock:
                last_policy_err = str(lease.last_remote_policy_error or "")
            reason_raw = str(reason or "").strip()
            reason_full = _redact_bounded(reason, 2000)
            summary = _redact_bounded(reason_full, _SUMMARY_MAX_CHARS) or "桌面端 MCP 主动释放卡片"
            rc = self._normalize_submit_failure_reason_code(
                reason_raw[:2000] if reason_raw else reason_full,
                summary if reason_raw else "",
                last_remote_policy_error=last_policy_err,
                default_code="mcp_worker_released",
            )
            settled_fail = self._settle_failure(
                lease,
                reason_code=rc,
                summary=summary,
                capture_handoff=True,
                clear_handoff=False,
            )
            resp: dict[str, Any] = {
                "ok": True,
                "accepted": False,
                "retryInPlace": False,
                "released": True,
                "settled": settled_fail is not None,
                "dispatchId": lease.dispatch_id,
                "role": lease.role,
                "reasonCode": rc,
            }
            if settled_fail is None:
                resp["settlementPending"] = True
            return resp

    def _sweep_pending_claim_verifications(self) -> int:
        now_mono = self._monotonic()
        with self._lock:
            candidates = [
                did for did, entry in self._pending_claim_verifications.items()
                if did not in self._verifying_claims
                and now_mono >= float(entry.get("next_retry_at") or 0.0)
            ]
        reclaimed = 0
        for did in candidates:
            now_mono = self._monotonic()
            with self._lock:
                entry = self._pending_claim_verifications.get(did)
                if (
                    entry is None
                    or did in self._verifying_claims
                    or now_mono < float(entry.get("next_retry_at") or 0.0)
                ):
                    continue
                self._verifying_claims.add(did)
                self._inflight_settlements = int(self._inflight_settlements or 0) + 1
            try:
                cancel_state = self._query_dispatch_cancelled(did)
                if cancel_state is None:
                    with self._lock:
                        cur = self._pending_claim_verifications.get(did)
                        if cur is not None:
                            cur["attempts"] = int(cur.get("attempts") or 0) + 1
                            cur["next_retry_at"] = self._monotonic() + self._next_retry_delay(cur["attempts"])
                    continue
                if cancel_state is True:
                    with self._lock:
                        popped = self._pending_claim_verifications.pop(did, None)
                    if popped is not None:
                        self._settle_cancelled(popped["lease"])
                        reclaimed += 1
                    continue
                expired = time.time() >= float(entry.get("expires_at") or 0.0)
                draining = self._is_draining_or_paused()
                if expired or draining:
                    with self._lock:
                        popped = self._pending_claim_verifications.pop(did, None)
                    if popped is not None:
                        requeue_summary = (
                            "未交付待核实领单已过期，已原子撤回队列"
                            if expired
                            else "排空换版前未交付的待核实领单已原子撤回队列"
                        )
                        self._requeue_undelivered_claim(popped["lease"], summary=requeue_summary)
                        reclaimed += 1
            finally:
                with self._lock:
                    self._verifying_claims.discard(did)
                    self._inflight_settlements = max(0, int(self._inflight_settlements or 0) - 1)
                if reclaimed:
                    self._notify_scheduler_state()
        return reclaimed

    def sweep_expired_leases(self) -> int:
        try:
            self.flush_pending_settlements()
        except Exception:
            pass
        reclaimed = 0
        try:
            reclaimed += self._sweep_pending_claim_verifications()
        except Exception:
            pass
        now = time.time()
        with self._lock:
            snapshot = list(self._leases.values())
        for lease in snapshot:
            cancel_state = self._query_dispatch_cancelled(lease.dispatch_id)
            if cancel_state is None:
                continue
            expired = now >= float(lease.lease_expires_at or 0.0)
            if cancel_state is False and not expired:
                continue
            if not lease.submit_lock.acquire(blocking=False):
                continue
            try:
                with self._lock:
                    if self._leases.get(lease.dispatch_id) is not lease:
                        continue
                state = self._query_dispatch_cancelled(lease.dispatch_id)
                if state is None:
                    continue
                held = self._query_dispatch_drain_held(lease.dispatch_id)
                if held is None:
                    continue
                if held is True:
                    self._settle_drain_held(lease, summary="隔离验证进程或容器排空未确认，已冻结现场")
                    reclaimed += 1
                    continue
                if state is True:
                    self._settle_cancelled(lease)
                    reclaimed += 1
                    continue
                if time.time() < float(lease.lease_expires_at or 0.0):
                    continue
                self._settle_expired(lease)
                reclaimed += 1
            except Exception:
                continue
            finally:
                lease.submit_lock.release()
        try:
            self._trigger_async_code_lease_sampling()
        except Exception:
            pass
        return reclaimed

    def shutdown_all(self) -> None:
        with self._lock:
            self._stopped = True
            pending_claims = list(self._pending_claim_verifications.items())
            self._pending_claim_verifications.clear()
        for _did, entry in pending_claims:
            try:
                self._requeue_undelivered_claim(
                    entry["lease"],
                    summary="守护进程停止，未交付的待核实领单已原子撤回队列",
                )
            except Exception:
                continue
        with self._lock:
            snapshot = list(self._leases.values())
        for lease in snapshot:
            acquired = False
            try:
                acquired = lease.submit_lock.acquire(blocking=False)
                if not acquired:
                    continue
                with self._lock:
                    if self._leases.get(lease.dispatch_id) is not lease:
                        continue
                held = self._query_dispatch_drain_held(lease.dispatch_id)
                if held is None:
                    continue
                if held is True:
                    self._settle_drain_held(lease, summary="守护进程停止，隔离验证排空未确认，已冻结现场")
                    continue
                self._settle_failure(
                    lease,
                    reason_code="headless_runner_interrupted",
                    summary="守护进程停止，MCP 领单租约已回收",
                    capture_handoff=True,
                )
            except Exception:
                continue
            finally:
                if acquired:
                    lease.submit_lock.release()
        try:
            self.flush_pending_usage_records()
        except Exception:
            pass
