"""Single-process HTTP/1.1 + SSE server for Team Up v0.3.0.

Serves the existing `window/kimi_vendor` workbench UI and implements the exact
HTTP/SSE + CLI HMAC-proof contract used by `window/kimi_vendor/workbench.js`
and `scripts/teamup_cli.py` on `127.0.0.1:8766`.
"""
from __future__ import annotations

from datetime import datetime, timezone
import copy
import gzip
import hashlib
import hmac
import inspect
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import mimetypes
import os
from pathlib import Path
import queue
import re
import secrets
import select
import stat
import socket
import sys
import threading
import time
import traceback
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse
import uuid

from . import ALL_ROLES, DEPLOYMENT_ID, SUPPORTED_ROLES, VERSION, resolve_runtime_root
from .adapters import get_registry, reload_registry
from .advisor import get_cached_advisor_readiness
from .artifacts import normalize_artifact_type, requires_git_workspace, summarize_run_evidence
from .cli_versions import evaluate_all_cli_versions
from .context_budget import compact_task_inspect_payload
from .diagnostics import DiagnosticsTracker
from .feishu_bot import FeishuBotService, SUBSCRIBED_EVENTS, _normalize_event
from .github_pr import create_or_update_github_pr, run_deduped_pr_review
from .kimi_auth import KimiRenewalManager
from .mcp_bridge import (
    McpLeaseManager,
    load_custom_pull_workers,
    parse_mcp_usage,
    pull_worker_roles,
    sanitize_mcp_model,
)
from .notify_hooks import validate_notify_config
from .pr_review_loop import PrReviewLedger, fetch_pr_metadata
from .project_memory import VerifiedMemoryStore, _validate_project_id as _validate_memory_project_id
from .quota_bridge import QuotaAndModelBridge
from .remote_access import (
    COOKIE_NAME as REMOTE_COOKIE_NAME,
    RemoteAccessManager,
    clear_lan_ip_cache,
    discover_lan_ipv4_addresses,
    is_direct_lan_request,
    is_remote_request,
)
from .reloader import read_release_state, validate_snapshot_dir
from .review_committee import (
    AUTO_REVIEW_MIN_CARDS,
    AUTO_REVIEW_MIN_FILES,
    AUTO_REVIEW_MIN_LINES,
)
from .runtime import RuntimeAdapter, _path_within_allowed
from .server_helpers import (
    EventBroadcaster,
    _GZIP_CACHE_MAX_ITEMS,
    _GZIP_COMPRESSIBLE_SUFFIXES,
    _SERVER_REPO_ROOT,
    _accepts_gzip,
    _canonical_idempotency_fingerprint,
    _extract_compact_exception_frames,
    _idempotency_token,
    _normalize_exclusive_paths,
    _parse_client_discussion_state,
    _parse_optional_bool,
    _pick_alias,
)
from .server_lead_routes import ServerLeadRoutesMixin
from .server_ops_routes import ServerOpsRoutesMixin
from .server_task_routes import ServerTaskRoutesMixin
from .scheduler import DispatchScheduler, drain_orphaned_dispatch_process
from .sound_notify import SystemSoundNotifier
from .store import DEFAULT_PER_ROLE_CONCURRENCY, StoreError, TeamUpStore, utcnow
from .telemetry import build_telemetry_summary, build_usage_ledger, record_telemetry_event, render_telemetry_report
from .worker_protocol import export_worker_protocol_spec
from trisession import lead_router
from trisession.readable_diff import redact_secrets_only

_READONLY_INTENT_RE = re.compile(
    r"(?:只读(?:诊断|审查|分析|检查|审计|排查|复核)|对抗(?:性)?审查|"
    r"(?:禁止|不要|不得|无需|不)改代码|(?:禁止|不要|不得)修改(?:任何)?文件|"
    r"\bread[- ]?only\s+(?:audit|review|analysis|diagnosis|diagnostic|check)\b|"
    r"\bdo\s+not\s+modify\s+(?:any\s+)?files?\b)",
    re.I,
)
_EXPLICIT_WRITE_INTENT_RE = re.compile(
    r"(?:直接修复|修复并|落地改动|修改并提交|提交补丁|实现(?:功能|接口|逻辑|缓存)?|调整|修改(?!任何文件)|新增(?:文件|模块|接口|测试)|编写(?:代码|测试)|refactor\s+and\s+commit|implement\s+and\s+test)",
    re.I,
)
_NEGATION_PREFIX_RE = re.compile(r"(?:不要|禁止|不得|无需|切勿|do\s+not|don't|never)", re.I)
_CLAUSE_SEP_RE = re.compile(r"[，。；,.;!\n]")
_LOCAL_WIN_ABS_PATH_RE = re.compile(r"(?i)(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'<>|]*")
_LOCAL_UNC_PATH_RE = re.compile(r"\\\\[^\s\"'<>|]+")
_LOCAL_FILE_URL_RE = re.compile(r"(?i)file://[^\s\"'<>|]+")
_LOCAL_POSIX_ABS_PATH_RE = re.compile(r"(?<![\w:/.])/(?:[^\s\"'<>|]+)")


def _redact_local_absolute_paths(text: str) -> str:
    cleaned = _LOCAL_FILE_URL_RE.sub("<local-path>", str(text or ""))
    cleaned = _LOCAL_UNC_PATH_RE.sub("<local-path>", cleaned)
    cleaned = _LOCAL_WIN_ABS_PATH_RE.sub("<local-path>", cleaned)
    cleaned = _LOCAL_POSIX_ABS_PATH_RE.sub("<local-path>", cleaned)
    return cleaned


def _sanitize_worker_protocol_warnings(
    warnings: Any,
    *,
    is_remote: bool,
    local_roots: Any = (),
) -> list[str]:
    roots = sorted(
        {str(r) for r in (local_roots or ()) if str(r or "").strip()},
        key=len,
        reverse=True,
    )
    out: list[str] = []
    for raw in list(warnings or []):
        text = redact_secrets_only(str(raw or ""))
        if is_remote:
            for root in roots:
                if len(root) >= 3:
                    text = text.replace(root, "<local-path>")
            text = _redact_local_absolute_paths(text)
        out.append(text[:400])
    return out


def _has_unnegated_write_intent(text: str) -> bool:
    for m in _EXPLICIT_WRITE_INTENT_RE.finditer(text or ""):
        lookback = text[max(0, m.start() - 16):m.start()]
        # Limit negation scope to the current clause.
        parts = _CLAUSE_SEP_RE.split(lookback)
        clause_prefix = parts[-1] if parts else ""
        if _NEGATION_PREFIX_RE.search(clause_prefix):
            continue
        return True
    return False


def _detect_readonly_code_mismatch_warnings(
    artifact_type: str,
    title: str,
    scope: str,
    cards: list[Any],
) -> list[dict[str, str]]:
    """Non-blocking warning (Option A) when a read-only/audit request is dispatched as `artifactType='code'`."""
    if artifact_type != "code" or not isinstance(cards, list):
        return []
    warnings: list[dict[str, str]] = []
    top_text = f"{title}\n{scope}"
    top_readonly = bool(_READONLY_INTENT_RE.search(top_text)) and not _has_unnegated_write_intent(top_text)
    for idx, card in enumerate(cards):
        if not isinstance(card, dict):
            continue
        cid = str(card.get("cardId") or card.get("id") or f"card-{idx + 1}")
        ctext = f"{card.get('title') or ''}\n{card.get('summary') or ''}\n{card.get('prompt') or ''}"
        card_has_write = _has_unnegated_write_intent(ctext)
        card_has_ro = bool(_READONLY_INTENT_RE.search(ctext))
        if card_has_write:
            continue
        if not card_has_ro and not top_readonly:
            continue
        warnings.append({
            "code": "readonly_intent_on_code_card",
            "cardId": cid,
            "message": (
                f"卡片 {cid} 包含只读审查/诊断意图，但当前 artifactType 为 code；"
                "若无需改仓请改用 artifactType='consult' 或 'research'（避免误报 headless_no_project_changes）。"
            ),
        })
    return warnings


_HEX64 = re.compile(r"^[a-f0-9]{64}$", re.I)

_COMMIT_SHA_RE = re.compile(r"^[a-f0-9]{7,64}$", re.I)
_CLI_PROOF_PREFIX = "teamup.cli_session.v1:"
_DISC_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,64}$")
_TASK_REF_LIKE_RE = re.compile(r"^(?:TASK-[0-9A-F]{8}|T-[0-9]{8}-[0-9]{6}-[a-f0-9]{6})$")
_MAX_DISCUSS_TURNS = 24
_MAX_DISCUSS_PAYLOAD_BYTES = 32 * 1024
_COORDINATOR_PLACEHOLDER_RE = re.compile(
    r"^(?:主控汇总|统筹复核|汇总各方产出|由主控统筹|担任\s*(?:codex|antigravity)\s*主控)"
)
_BLUEPRINT_CREATE_KEYS = frozenset({
    "prompt", "project_id", "projectId", "task_ref", "taskRef",
    "lead_role", "leadRole", "strategy_id", "strategyId", "base_commit", "baseCommit",
})
_BLUEPRINT_REVISE_KEYS = frozenset({
    "blueprintId", "blueprint_id", "expectedRevision", "expected_revision",
    "strategyId", "strategy_id", "leadRole", "lead_role",
    "inlineComments", "inline_comments", "mutations",
})
_DRAIN_ERROR_MESSAGES = {
    "invalid_drain_request": "无效的排空请求",
    "unknown_field": "包含不支持的字段",
    "invalid_drain_action": "无效的排空操作",
    "invalid_drain_timeout": "无效的排空超时时间",
    "reload_already_in_progress": "正在原地换版重启，无法取消排空",
}
_MAX_DRAIN_REASON_CHARS = 160
_IDEMPOTENCY_TTL_SEC = 60.0
_IDEMPOTENCY_MAX_ENTRIES = 256
_IDEMPOTENCY_WAIT_TIMEOUT_SEC = 25.0


class TeamUpApp:
    """Shared application state bound into the ThreadingHTTPServer."""

    def __init__(
        self,
        *,
        store: TeamUpStore,
        runtime: RuntimeAdapter,
        scheduler: DispatchScheduler,
        quota_bridge: QuotaAndModelBridge,
        static_dir: Path,
        port: int,
        bind_host: str = "127.0.0.1",
        cli_token: str | None = None,
        enable_local_lead_cli: bool = True,
        lead_discusser: Any = None,
        lead_synthesizer: Any = None,
        lead_request_budget_sec: float = 110.0,
        sound_notifier: SystemSoundNotifier | None = None,
        kimi_renewal_manager: KimiRenewalManager | None = None,
        data_root: Path | None = None,
        repo_root: Path | None = None,
        path_sync_info: dict | None = None,
        rollback_active: bool = False,
        drain_reload_handler: Callable[[dict], Any] | None = None,
        supervised_boot: bool = False,
        on_reload_accept: Callable[[], str | None] | None = None,
        keep_awake: Any | None = None,
        diagnostics: DiagnosticsTracker | None = None,
        sandbox_mode: bool | None = None,
        feishu_bot: FeishuBotService | None = None,
        terminal_notifier: Any = None,
    ) -> None:
        self.store = store
        self.diagnostics = diagnostics if diagnostics is not None else DiagnosticsTracker()
        self.sandbox_mode = (
            str(os.environ.get("TEAMUP_SANDBOX") or "").strip().lower() in ("1", "true", "yes")
            if sandbox_mode is None else bool(sandbox_mode)
        )
        self.runtime = runtime
        self.scheduler = scheduler
        self.quota_bridge = quota_bridge
        if kimi_renewal_manager is None:
            def _refresh_kimi_quota() -> Any:
                invalidate = getattr(quota_bridge, "invalidate_cache", None)
                if callable(invalidate):
                    invalidate()
                return quota_bridge.get_quota_pools(force_refresh=True)

            kimi_renewal_manager = KimiRenewalManager(refresh_quota_fn=_refresh_kimi_quota)
        self.kimi_renewal = kimi_renewal_manager
        self.static_dir = Path(static_dir)
        self.port = int(port)
        self.bind_host = bind_host
        self.cli_token = cli_token or secrets.token_hex(32)
        self.server_epoch = f"ep-{os.getpid()}-{uuid.uuid4().hex[:12]}"
        self.broadcaster = EventBroadcaster()
        self.sound_notifier = sound_notifier
        self.feishu_bot = feishu_bot
        self.terminal_notifier = terminal_notifier
        self.keep_awake = keep_awake if keep_awake is not None else getattr(scheduler, "_keep_awake", None)
        self.store._on_event = self._on_store_event
        self.store._on_live_progress = self.broadcaster.notify_live_progress
        self.enable_local_lead_cli = bool(enable_local_lead_cli)
        self.lead_discusser = lead_discusser
        self.lead_synthesizer = lead_synthesizer
        self.lead_request_budget_sec = float(lead_request_budget_sec) if lead_request_budget_sec > 0 else 110.0
        self._gzip_cache: dict[tuple[Any, ...], bytes] = {}
        self._gzip_cache_lock = threading.Lock()
        self._etag_cache: dict[tuple[str, bool], tuple[bytes, str]] = {}
        self._telemetry_summary_cache_lock = threading.Lock()
        self._telemetry_summary_cache: dict[tuple[int, str, tuple[int, int, int, int]], tuple[float, dict[str, Any]]] = {}
        self._telemetry_summary_cache_gen = 0
        self._telemetry_summary_cache_ttl_sec = 8.0
        self._lead_session_lock = threading.Lock()
        self._lead_session_cache: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        self._lead_session_gen: dict[tuple[str, str, str, str, str], int] = {}
        self._lead_session_inflight: dict[tuple[str, str, str, str, str], int] = {}
        self._lead_cli_pins_lock = threading.Lock()
        self._lead_cli_pins_cache: dict[str, tuple[str, int, int, str]] = {}
        self._inflight_propose_lock = threading.Lock()
        self._inflight_propose: dict[str, set[object]] = {}
        self.data_root = (
            Path(data_root).expanduser().resolve()
            if data_root is not None
            else Path(self.store.db_path).expanduser().resolve().parent
        )
        self.remote_access = RemoteAccessManager(self.data_root)
        self.mcp_leases = McpLeaseManager(
            store,
            runtime,
            scheduler,
            self.broadcaster,
            self.data_root,
            sandbox_mode=bool(self.sandbox_mode),
        )
        try:
            setattr(scheduler, "_mcp_lease_manager", self.mcp_leases)
        except Exception:
            pass
        self.repo_root = (
            Path(repo_root).expanduser().resolve()
            if repo_root is not None
            else resolve_runtime_root()
        )
        self.path_sync_info = dict(path_sync_info or {})
        self.rollback_active = bool(rollback_active)
        self.drain_reload_handler = drain_reload_handler
        self.supervised_boot = bool(supervised_boot)
        self._on_reload_accept = on_reload_accept
        self._reload_accepted = not bool(supervised_boot)
        self._last_snapshot_error = ""
        self._kimi_admitted_ops: int = 0
        self._drain_reload_lock = threading.RLock()
        self._drain_coordinator: threading.Thread | None = None
        self._drain_coordinator_gen: int = 0
        self._drain_coordinator_pending: bool = False
        self._drain_gen: int = 0
        self._deferred_post_send: Callable[[], None] | None = None
        self._upgrade_state = "idle"
        self._upgrade_reason = ""
        self._idempotency_lock = threading.Lock()
        self._idempotency_entries: dict[str, dict[str, Any]] = {}
        self._memory_store: VerifiedMemoryStore | None = None
        self._memory_store_lock = threading.Lock()

    @property
    def memory_store(self) -> VerifiedMemoryStore:
        """Lazily constructed single shared VerifiedMemoryStore for this app instance."""
        existing = self._memory_store
        if existing is not None:
            return existing
        with self._memory_store_lock:
            if self._memory_store is None:
                self._memory_store = VerifiedMemoryStore(
                    Path(self.store.db_path).parent / "project-memory.sqlite3"
                )
            return self._memory_store

    def build_idempotency_fingerprint(
        self,
        *,
        action: str,
        task_ref: str = "",
        card_id: str = "",
        expected_dispatch_id: str = "",
        client_request_id: str = "",
        extra: dict[str, Any] | None = None,
    ) -> str:
        return _canonical_idempotency_fingerprint(
            action=action,
            task_ref=task_ref,
            card_id=card_id,
            expected_dispatch_id=expected_dispatch_id,
            client_request_id=client_request_id,
            extra=extra,
        )

    def _prune_idempotency_locked(self, now: float) -> None:
        entries = self._idempotency_entries
        expired = [
            key
            for key, entry in entries.items()
            if (
                entry.get("done") is True
                and now - float(entry.get("completedAt", now)) >= _IDEMPOTENCY_TTL_SEC
            )
        ]
        for key in expired:
            entries.pop(key, None)

    def _evict_idempotency_locked(self) -> None:
        entries = self._idempotency_entries
        while len(entries) >= _IDEMPOTENCY_MAX_ENTRIES:
            completed = [key for key, entry in entries.items() if entry.get("done") is True]
            if not completed:
                raise StoreError("write_busy", "写操作并发已满，请稍后重试", status=503)
            oldest_key = min(
                completed,
                key=lambda key: float(entries[key].get("completedAt", entries[key].get("created", 0.0))),
            )
            entries.pop(oldest_key, None)

    def execute_idempotent_write(
        self,
        fingerprint: str,
        operation: Callable[[], tuple[int, dict[str, Any]]],
        persist_after_complete: bool = True,
    ) -> tuple[int, dict[str, Any], bool]:
        """Coalesce concurrent/short-window duplicate write actions by canonical input fingerprint."""
        now = time.monotonic()
        owner = False
        entry: dict[str, Any]
        with self._idempotency_lock:
            self._prune_idempotency_locked(now)
            existing = self._idempotency_entries.get(fingerprint)
            if existing is not None:
                if existing.get("done"):
                    payload = copy.deepcopy(existing.get("payload") or {})
                    return int(existing.get("status") or 200), payload, True
                entry = existing
            else:
                self._evict_idempotency_locked()
                entry = {
                    "created": now,
                    "createdWall": time.time(),
                    "ownerThread": threading.get_ident(),
                    "done": False,
                    "event": threading.Event(),
                    "status": 0,
                    "payload": None,
                    "error": None,
                }
                self._idempotency_entries[fingerprint] = entry
                owner = True
        if owner:
            try:
                status, payload = operation()
            except BaseException as exc:
                with self._idempotency_lock:
                    entry["error"] = exc
                    entry["completedAt"] = time.monotonic()
                    entry["done"] = True
                    if self._idempotency_entries.get(fingerprint) is entry:
                        self._idempotency_entries.pop(fingerprint, None)
                entry["event"].set()
                raise
            status_int = int(status)
            result_payload = payload if isinstance(payload, dict) else {"ok": False, "result": payload}
            with self._idempotency_lock:
                entry["status"] = status_int
                entry["payload"] = copy.deepcopy(result_payload)
                entry["completedAt"] = time.monotonic()
                entry["done"] = True
                if not persist_after_complete or not (status_int == 200 and result_payload.get("ok") is not False):
                    if self._idempotency_entries.get(fingerprint) is entry:
                        self._idempotency_entries.pop(fingerprint, None)
            entry["event"].set()
            return status_int, result_payload, False

        if entry.get("ownerThread") == threading.get_ident():
            status, payload = operation()
            status_int = int(status)
            result_payload = payload if isinstance(payload, dict) else {"ok": False, "result": payload}
            return status_int, result_payload, False
        entry["event"].wait(timeout=_IDEMPOTENCY_WAIT_TIMEOUT_SEC)
        with self._idempotency_lock:
            if not entry.get("done"):
                raise StoreError("write_in_progress", "相同写操作正在执行中，请稍候", status=409)
            stored_error = entry.get("error")
            if stored_error is None:
                return int(entry.get("status") or 200), copy.deepcopy(entry.get("payload") or {}), True
        if isinstance(stored_error, StoreError):
            raise StoreError(
                stored_error.code,
                stored_error.message,
                status=stored_error.status,
                details=dict(stored_error.details or {}),
            )
        raise stored_error

    def set_snapshot_error(self, err: str) -> None:
        with self._drain_reload_lock:
            self._last_snapshot_error = str(err or "")

    def handle_reload_accept(self, body: dict) -> tuple[int, dict[str, Any]]:
        expected_pid = body.get("expectedPid") if isinstance(body, dict) else None
        if expected_pid is not None and (
            type(expected_pid) is not int or expected_pid != os.getpid()
        ):
            return 409, {
                "ok": False,
                "code": "pid_mismatch",
                "error": "PID 与当前守护进程不一致，可能已换版重启",
                "pid": os.getpid(),
            }
        with self._drain_reload_lock:
            if not self._reload_accepted:
                self._reload_accepted = True
                result: str | None = None
                try:
                    if self._on_reload_accept is not None:
                        result = self._on_reload_accept()
                    else:
                        self.scheduler.resume_admission()
                except Exception as exc:
                    result = str(exc)
                    try:
                        self.scheduler.resume_admission()
                    except Exception:
                        pass
                if isinstance(result, str):
                    self._last_snapshot_error = result
            snapshot_error = self._last_snapshot_error
        return 200, {
            "ok": True,
            "accepted": True,
            "pid": os.getpid(),
            "snapshotError": snapshot_error,
        }

    def kimi_active(self) -> int:
        with self._drain_reload_lock:
            if self._kimi_admitted_ops > 0:
                return 1
        manager = self.kimi_renewal
        lock = getattr(manager, "_lock", None)
        if lock is not None:
            with lock:
                login = getattr(manager, "_login", {})
                worker = getattr(manager, "_worker_thread", None)
                if (
                    isinstance(login, dict) and login.get("state") in ("active", "refreshing")
                ) or (worker is not None and worker.is_alive()):
                    return 1
        peek = getattr(manager, "peek_status", None)
        if callable(peek):
            try:
                status = peek()
            except Exception:
                return 1
            if isinstance(status, dict) and status.get("state") in ("active", "refreshing"):
                return 1
        return 0

    def get_upgrade_status(self) -> dict[str, Any]:
        release = read_release_state(self.data_root)
        upgrade = release.get("upgrade") if isinstance(release.get("upgrade"), dict) else {}
        drain = self.scheduler.drain_status()
        with self._drain_reload_lock:
            local_state = self._upgrade_state
            local_reason = self._upgrade_reason
            snapshot_error = self._last_snapshot_error
            reload_accepted = bool(self._reload_accepted)
        persisted_state = str(upgrade.get("state") or "idle")
        if not reload_accepted or local_state == "reloading":
            state = "reloading"
        elif drain["draining"]:
            state = "draining"
        elif self.rollback_active:
            state = "rolled_back" if persisted_state == "rolled_back" else "reloading"
        elif persisted_state == "reloading":
            state = "reloading"
        elif local_state == "failed" or persisted_state == "failed":
            state = "failed"
        else:
            state = "idle"
        active = {
            **drain["active"],
            "kimiRenewal": self.kimi_active(),
        }
        active["total"] = sum(int(active.get(key, 0)) for key in ("workers", "reviews", "turboMerges", "kimiRenewal"))
        last_good_raw = release.get("lastGood")
        last_good = dict(last_good_raw) if isinstance(last_good_raw, dict) else None
        if last_good is not None:
            last_good["snapshotReady"] = validate_snapshot_dir(
                self.data_root,
                Path(str(last_good.get("snapshotDir") or "")),
            )
        last_rollback_raw = release.get("lastRollback")
        last_rollback = dict(last_rollback_raw) if isinstance(last_rollback_raw, dict) else None
        pending_rollback_raw = upgrade.get("pendingRollback")
        pending_rollback = dict(pending_rollback_raw) if isinstance(pending_rollback_raw, dict) else None
        if last_rollback is None and persisted_state == "rolled_back":
            rolled_back_version = str(upgrade.get("rolledBackToVersion") or "")
            rolled_back_sha = str(upgrade.get("rolledBackToSha") or "")
            if not rolled_back_version and last_good is not None:
                rolled_back_version = str(last_good.get("version") or "")
            if not rolled_back_sha and last_good is not None:
                rolled_back_sha = str(last_good.get("commitSha") or "")
            last_rollback = {
                "version": rolled_back_version,
                "commitSha": rolled_back_sha,
                "reason": str(upgrade.get("reason") or ""),
            }
        rolled_back_to_version = (
            str(last_rollback.get("version") or "") if isinstance(last_rollback, dict) else ""
        )
        if state == "draining":
            reason = str(drain.get("reason") or "")
        elif local_state in ("reloading", "failed"):
            reason = local_reason
        else:
            reason = str(upgrade.get("reason") or "")
        return {
            "ok": True,
            "state": state,
            "version": VERSION,
            "deploymentId": DEPLOYMENT_ID,
            "pid": os.getpid(),
            "rollbackActive": self.rollback_active,
            "snapshotError": snapshot_error,
            "supervisedAccepted": reload_accepted,
            "active": active,
            "drain": {
                "reason": drain["reason"],
                "startedAt": drain["startedAt"],
                "reload": drain["reload"],
            },
            "lastGood": last_good,
            "lastRollback": last_rollback,
            "pendingRollback": pending_rollback,
            "rolledBackToVersion": rolled_back_to_version,
            "reason": reason,
            "pathSync": dict(self.path_sync_info),
        }

    @staticmethod
    def _bad_drain_request(code: str = "invalid_drain_request") -> tuple[int, dict[str, Any]]:
        return 400, {
            "ok": False,
            "code": code,
            "error": _DRAIN_ERROR_MESSAGES.get(code, "无效的排空请求"),
        }

    def _mark_drain_timeout_if_current(self, gen: int) -> None:
        with self._drain_reload_lock:
            if gen != self._drain_gen:
                return
            drain = self.scheduler.drain_status()
            stop_ev = getattr(self.scheduler, "_stop", None)
            stopped = bool(
                stop_ev is not None
                and hasattr(stop_ev, "is_set")
                and stop_ev.is_set()
            )
            if drain.get("draining") and not stopped:
                self._upgrade_state = "failed"
                self._upgrade_reason = "drain_timeout"
                self.scheduler.cancel_drain()

    def _coordinate_drain_reload(self, gen: int, timeout: float | None) -> None:
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        try:
            while True:
                remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
                drained = self.scheduler.wait_until_drained(remaining, extra_active_fn=self.kimi_active)
                if not drained:
                    self._mark_drain_timeout_if_current(gen)
                    return
                handler: Callable[[dict], Any] | None = None
                reload_ready = False
                with self._drain_reload_lock:
                    if gen != self._drain_gen:
                        return
                    if self._upgrade_state == "reloading":
                        return
                    drain = self.scheduler.drain_status()
                    if not drain["draining"] or not drain["reload"]:
                        return
                    counts = self.scheduler.active_work_counts()
                    if int(counts.get("total", 0)) == 0 and self.kimi_active() == 0:
                        self._upgrade_state = "reloading"
                        self._upgrade_reason = str(drain["reason"] or "")
                        handler = self.drain_reload_handler
                        reload_ready = True
                if reload_ready:
                    if handler is not None:
                        try:
                            handler(self.get_upgrade_status())
                        except Exception:
                            with self._drain_reload_lock:
                                if gen != self._drain_gen:
                                    return
                                self._upgrade_state = "failed"
                                self._upgrade_reason = "reload_handler_failed"
                                self.scheduler.cancel_drain()
                    return
                if deadline is not None and time.monotonic() >= deadline:
                    self._mark_drain_timeout_if_current(gen)
                    return
        finally:
            with self._drain_reload_lock:
                if gen == self._drain_gen and self._drain_coordinator is threading.current_thread():
                    self._drain_coordinator = None
                    self._drain_coordinator_gen = 0
                    self._drain_coordinator_pending = False

    def _prepare_drain_request(self, body: dict) -> tuple[int, dict, Callable[[], None] | None]:
        if not isinstance(body, dict):
            status, payload = self._bad_drain_request()
            return status, payload, None
        allowed = {"action", "reload", "reason", "timeoutSeconds"}
        if set(body) - allowed:
            status, payload = self._bad_drain_request("unknown_field")
            return status, payload, None
        action = body.get("action")
        if action not in ("start", "cancel"):
            status, payload = self._bad_drain_request("invalid_drain_action")
            return status, payload, None
        reload_requested = body.get("reload", False)
        reason = body.get("reason", "")
        timeout = body.get("timeoutSeconds")
        if type(reload_requested) is not bool or not isinstance(reason, str):
            status, payload = self._bad_drain_request()
            return status, payload, None
        reason = reason[:_MAX_DRAIN_REASON_CHARS]
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                status, payload = self._bad_drain_request("invalid_drain_timeout")
                return status, payload, None
            timeout = float(timeout)
            if timeout < 0 or timeout != timeout or timeout in (float("inf"), float("-inf")):
                status, payload = self._bad_drain_request("invalid_drain_timeout")
                return status, payload, None
        if action == "cancel":
            with self._drain_reload_lock:
                if self._upgrade_state == "reloading":
                    return 409, {
                        "ok": False,
                        "code": "reload_already_in_progress",
                        "error": _DRAIN_ERROR_MESSAGES["reload_already_in_progress"],
                    }, None
                self._drain_gen += 1
                self._drain_coordinator = None
                self._drain_coordinator_gen = 0
                self._drain_coordinator_pending = False
                self._upgrade_state = "idle"
                self._upgrade_reason = ""
                self.scheduler.cancel_drain()
            return 200, self.get_upgrade_status(), None

        post_send: Callable[[], None] | None = None
        started_drain = False
        upgraded_reload = False
        owned_gen: int | None = None
        owned_coordinator: threading.Thread | None = None
        coordinator: threading.Thread | None = None
        with self._drain_reload_lock:
            if self._upgrade_state == "reloading":
                return 200, self.get_upgrade_status(), None
            previous_drain = self.scheduler.drain_status()
            started_drain = not bool(previous_drain.get("draining"))
            upgraded_reload = bool(reload_requested and not previous_drain.get("reload"))
            self._upgrade_state = "idle"
            self._upgrade_reason = ""
            self.scheduler.begin_drain(reason=reason, reload=reload_requested)
            if started_drain or upgraded_reload:
                self._drain_gen += 1
                owned_gen = self._drain_gen
            if reload_requested:
                coordinator = self._drain_coordinator
                coordinator_current = bool(
                    coordinator is not None
                    and self._drain_coordinator_gen == self._drain_gen
                    and (coordinator.is_alive() or self._drain_coordinator_pending)
                )
                if not coordinator_current:
                    if owned_gen is None:
                        self._drain_gen += 1
                        owned_gen = self._drain_gen
                    gen = self._drain_gen
                    coordinator = threading.Thread(
                        target=self._coordinate_drain_reload,
                        args=(gen, timeout),
                        name="teamupd-drain-reload",
                        daemon=True,
                    )
                    self._drain_coordinator = coordinator
                    self._drain_coordinator_gen = gen
                    self._drain_coordinator_pending = True

                    def _start_coordinator(
                        bound_gen: int = gen,
                        bound_coordinator: threading.Thread = coordinator,
                    ) -> None:
                        with self._drain_reload_lock:
                            if bound_gen != self._drain_gen:
                                return
                            if self._drain_coordinator is not bound_coordinator:
                                return
                            self._drain_coordinator_pending = False
                            try:
                                bound_coordinator.start()
                            except Exception:
                                self._drain_coordinator = None
                                self._drain_coordinator_gen = 0
                                self._upgrade_state = "failed"
                                self._upgrade_reason = "reload_coordinator_start_failed"
                                self.scheduler.cancel_drain()

                    post_send = _start_coordinator
            if owned_gen is not None:
                owned_coordinator = coordinator
        try:
            payload = self.get_upgrade_status()
        except Exception:
            with self._drain_reload_lock:
                if (
                    owned_gen is not None
                    and self._drain_gen == owned_gen
                    and (
                        not reload_requested
                        or self._drain_coordinator is owned_coordinator
                    )
                ):
                    self._drain_gen += 1
                    self._drain_coordinator = None
                    self._drain_coordinator_gen = 0
                    self._drain_coordinator_pending = False
                    if started_drain:
                        self.scheduler.cancel_drain()
                    elif upgraded_reload:
                        with self.scheduler._drain_cond:
                            self.scheduler._drain_reload = False
            raise
        return 200, payload, post_send

    def handle_drain_request(self, body: dict, *, defer_start: bool = False) -> tuple[int, dict]:
        status, payload, post_send = self._prepare_drain_request(body)
        if post_send is not None:
            if defer_start:
                with self._drain_reload_lock:
                    self._deferred_post_send = post_send
            else:
                post_send()
        return status, payload

    def run_deferred_post_send(self) -> None:
        with self._drain_reload_lock:
            post_send = self._deferred_post_send
            self._deferred_post_send = None
        if post_send is not None:
            post_send()

    def request_drain(
        self,
        *,
        action: str = "start",
        reload: bool = False,
        reason: str = "",
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"action": action, "reload": reload, "reason": reason}
        if timeout_seconds is not None:
            body["timeoutSeconds"] = timeout_seconds
        return self.handle_drain_request(body)[1]

    def invalidate_telemetry_summary_cache(self) -> None:
        with self._telemetry_summary_cache_lock:
            self._telemetry_summary_cache_gen += 1
            self._telemetry_summary_cache.clear()

    def _telemetry_db_watermark(self) -> tuple[int, int, int, int]:
        db_path = Path(self.store.db_path)
        wal_path = Path(f"{db_path}-wal")
        try:
            st_db = db_path.stat()
            db_sig = (int(st_db.st_mtime_ns), int(st_db.st_size))
        except OSError:
            db_sig = (0, 0)
        try:
            st_wal = wal_path.stat()
            wal_sig = (int(st_wal.st_mtime_ns), int(st_wal.st_size))
        except OSError:
            wal_sig = (0, 0)
        return (db_sig[0], db_sig[1], wal_sig[0], wal_sig[1])

    def _on_store_event(self, ev: dict[str, Any]) -> None:
        self.invalidate_telemetry_summary_cache()
        self.broadcaster.notify(ev)
        notifier = self.sound_notifier
        feishu = self.feishu_bot
        enriched_ev: dict[str, Any] | None = None
        sound_ev = ev
        meta = ev.get("meta") if isinstance(ev, dict) and isinstance(ev.get("meta"), dict) else {}
        if (
            notifier is not None
            and isinstance(ev, dict)
            and ev.get("kind") == "workbench_sync"
            and meta.get("status") == "ready_to_accept"
        ):
            try:
                enriched = self._enrich_feishu_event_context(dict(ev))
                enriched_meta = dict(meta)
                if enriched.get("approvalMode"):
                    enriched_meta["approvalMode"] = enriched["approvalMode"]
                if "turboAutoAcceptEligible" in enriched:
                    enriched_meta["turboAutoAcceptEligible"] = enriched["turboAutoAcceptEligible"]
                enriched["meta"] = enriched_meta
                enriched_ev = enriched
                sound_ev = enriched
            except Exception:
                pass
        if notifier is not None:
            try:
                notifier.on_event(sound_ev)
            except Exception:
                pass
        if feishu is not None:
            try:
                feishu_ev = enriched_ev if enriched_ev is not None else (dict(ev) if isinstance(ev, dict) else ev)
                if isinstance(feishu_ev, dict) and self._should_enrich_feishu_event(feishu, feishu_ev):
                    if enriched_ev is None:
                        try:
                            feishu_ev = self._enrich_feishu_event_context(feishu_ev)
                        except Exception:
                            pass
                feishu.handle_teamup_event(feishu_ev)
            except Exception:
                pass
        term_notifier = self.terminal_notifier
        if term_notifier is not None:
            try:
                term_notifier.handle_event(ev)
            except Exception:
                pass

    def _should_enrich_feishu_event(self, feishu: Any, ev: dict[str, Any]) -> bool:
        cfg = getattr(feishu, "_config", None)
        enabled = bool(getattr(cfg, "enabled", True)) if cfg is not None else True
        state = getattr(feishu, "_state", "running")
        if not enabled or state != "running":
            return False
        try:
            if _normalize_event(ev).kind in SUBSCRIBED_EVENTS:
                return True
        except Exception:
            pass
        meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
        return ev.get("kind") == "workbench_sync" and bool(
            ev.get("autoAcceptError") or meta.get("autoAcceptError")
        )

    def _enrich_feishu_event_context(self, ev: dict[str, Any]) -> dict[str, Any]:
        out = dict(ev)
        store = self.store
        if store is None:
            return out
        meta = ev.get("meta") if isinstance(ev.get("meta"), dict) else {}
        task_ref = str(
            ev.get("taskRef") or ev.get("taskId") or meta.get("taskRef") or meta.get("taskId") or ""
        ).strip()
        detail: dict[str, Any] = {}
        if task_ref and callable(getattr(store, "get_run_detail", None)):
            try:
                raw_detail = store.get_run_detail(task_ref)
                if isinstance(raw_detail, dict):
                    detail = raw_detail
            except Exception:
                detail = {}

        project_id = str(
            detail.get("projectId") or ev.get("projectId") or meta.get("projectId") or ""
        ).strip()
        project_name = str(ev.get("projectName") or "").strip()
        if project_id and callable(getattr(store, "get_project", None)):
            try:
                proj = store.get_project(project_id)
                if isinstance(proj, dict) and str(proj.get("name") or "").strip():
                    project_name = str(proj.get("name")).strip()
            except Exception:
                pass
        if project_name:
            out["projectName"] = project_name

        title = str(detail.get("title") or out.get("title") or "").strip()
        if title:
            out["title"] = title

        goal_raw = str(detail.get("scope") or out.get("goalSummary") or meta.get("goalSummary") or "")
        goal_summary = next((ln.strip() for ln in goal_raw.splitlines() if ln.strip()), "")
        if goal_summary:
            out["goalSummary"] = goal_summary[:200]

        approval_mode = str(
            detail.get("approvalMode") or out.get("approvalMode")
            or meta.get("approvalMode") or meta.get("approval_mode") or ""
        ).strip().lower()
        if approval_mode:
            out["approvalMode"] = approval_mode

        cards = detail.get("cards") if isinstance(detail.get("cards"), list) else []
        roles: list[str] = []
        files_total = 0
        adds_total = 0
        dels_total = 0
        for card in cards:
            if not isinstance(card, dict):
                continue
            role = str(card.get("assignedRole") or "").strip()
            if role and role not in roles:
                roles.append(role)
            delivery = card.get("delivery") if isinstance(card.get("delivery"), dict) else {}
            diff_stats = delivery.get("diffStats") if isinstance(delivery.get("diffStats"), dict) else {}
            try:
                adds_total += int(
                    diff_stats.get("insertions") or diff_stats.get("additions")
                    or delivery.get("additions") or 0
                )
                dels_total += int(diff_stats.get("deletions") or delivery.get("deletions") or 0)
            except (TypeError, ValueError):
                pass
            files_val = (
                delivery.get("changedCount") or delivery.get("changedFileCount")
                or diff_stats.get("files")
            )
            if files_val is None:
                changed = delivery.get("changedFiles") or delivery.get("changedPaths")
                if isinstance(changed, (list, tuple)):
                    files_val = len(changed)
                elif isinstance(changed, int):
                    files_val = changed
            try:
                files_total += max(0, int(files_val or 0))
            except (TypeError, ValueError):
                pass

        summary_parts: list[str] = []
        if roles:
            summary_parts.append("参与助手：" + "、".join(roles))
        passed_cnt = detail.get("passedCount")
        total_cnt = detail.get("totalCards")
        if type(passed_cnt) is int and type(total_cnt) is int and total_cnt > 0:
            summary_parts.append(f"完成卡数：{passed_cnt}/{total_cnt}")
        if files_total > 0 or adds_total > 0 or dels_total > 0:
            summary_parts.append(f"改动 {files_total} 个文件（+{adds_total}/-{dels_total}）")
        if summary_parts:
            out["participantsSummary"] = "；".join(summary_parts)

        artifact_type = str(
            detail.get("artifactType") or out.get("artifactType") or meta.get("artifactType") or "code"
        ).strip().lower() or "code"
        try:
            failed_zero = int(detail.get("failedCount") or 0) == 0
        except (TypeError, ValueError):
            failed_zero = False
        if cards:
            cards_all_passed = all(
                isinstance(c, dict) and c.get("status") == "passed" for c in cards
            )
        else:
            cards_all_passed = (
                type(passed_cnt) is int and type(total_cnt) is int
                and total_cnt > 0 and passed_cnt == total_cnt
            )
        if isinstance(detail.get("pendingDecisions"), list):
            has_pending_decisions = bool(detail["pendingDecisions"])
        elif callable(getattr(store, "_decisions_state_conn", None)) and callable(getattr(store, "_read", None)):
            has_pending_decisions = True
            try:
                with store._read() as conn:
                    run_row = store._resolve_run_row(conn, task_ref or str(detail.get("taskRef") or ""))
                    if run_row is not None:
                        pend_decs, _ = store._decisions_state_conn(conn, run_row)
                        has_pending_decisions = bool(pend_decs)
            except Exception:
                has_pending_decisions = True
        else:
            has_pending_decisions = bool(meta.get("pendingDecisions") or out.get("pendingDecisions") or [])
        salvaged = bool(detail.get("salvaged") or out.get("salvaged") or meta.get("salvaged"))
        for card in cards:
            if not isinstance(card, dict):
                continue
            delivery_info = card.get("delivery") if isinstance(card.get("delivery"), dict) else {}
            stats_info = card.get("stats") if isinstance(card.get("stats"), dict) else {}
            if card.get("salvaged") or delivery_info.get("salvaged") or stats_info.get("salvaged"):
                salvaged = True
                break
        out["turboAutoAcceptEligible"] = bool(
            approval_mode == "turbo"
            and cards_all_passed
            and failed_zero
            and not has_pending_decisions
            and artifact_type in ("code", "consult", "research")
            and not salvaged
        )
        return out

    def evict_idle_session_gens_locked(self, protected_key: tuple[str, str, str, str, str] | None = None, max_entries: int = 128) -> None:
        """Bound _lead_session_gen while preserving every key with an in-flight discuss turn."""
        if len(self._lead_session_gen) <= max_entries:
            return
        idle_keys = [
            k for k in self._lead_session_gen
            if k != protected_key and self._lead_session_inflight.get(k, 0) <= 0
        ]
        overflow = len(self._lead_session_gen) - max_entries
        for k in idle_keys[:overflow]:
            self._lead_session_gen.pop(k, None)
            self._lead_session_cache.pop(k, None)

    def lead_cli_pins(self) -> dict[str, dict[str, str]]:
        """Build verified SHA-256 pins for ready local Lead CLIs (codex / antigravity)."""
        clis = self.scheduler.clis()
        pins: dict[str, dict[str, str]] = {}
        with self._lead_cli_pins_lock:
            for ctrl in lead_router.CONTROLLERS:
                info = clis.get(ctrl)
                if not info or info.status != "ready" or not info.exe:
                    continue
                cand = Path(info.exe)
                if not lead_router._is_safe_regular_file(cand):
                    continue
                try:
                    st = cand.stat()
                except OSError:
                    continue
                key_path = str(cand)
                cached = self._lead_cli_pins_cache.get(ctrl)
                if cached and cached[0] == key_path and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
                    sha = cached[3]
                else:
                    try:
                        h = hashlib.sha256()
                        with cand.open("rb") as fh:
                            for chunk in iter(lambda: fh.read(65536), b""):
                                h.update(chunk)
                        sha = h.hexdigest().lower()
                    except OSError:
                        continue
                    self._lead_cli_pins_cache[ctrl] = (key_path, st.st_mtime_ns, st.st_size, sha)
                pins[ctrl] = {"path": key_path, "sha256": sha}
        return pins

    def live_lead_quotas(self) -> dict[str, dict[str, Any]]:
        """Project non-blocking cached quota_bridge pools into lead_router's per-role ratio format."""
        try:
            qdata = self.quota_bridge.get_cached_quota_pools()
        except Exception:
            return {}
        if not isinstance(qdata, dict) or not qdata:
            return {}
        cache_meta = qdata.get("cache")
        if isinstance(cache_meta, dict) and cache_meta.get("stale") is True:
            return {}
        bindings = qdata.get("bindings") if isinstance(qdata.get("bindings"), dict) else {}
        pools = qdata.get("pools") if isinstance(qdata.get("pools"), dict) else {}
        out: dict[str, dict[str, Any]] = {}
        for role, pool_id in bindings.items():
            if role not in lead_router.ROLES or not isinstance(pool_id, str):
                continue
            pool = pools.get(pool_id)
            if not isinstance(pool, dict) or pool.get("stale") is True:
                continue
            ratios: list[float] = []
            entry: dict[str, Any] = {"source": "native"}
            for sp in pool.get("subPools") or []:
                if not isinstance(sp, dict):
                    continue
                r = sp.get("remainingRatio")
                if isinstance(r, (int, float)) and not isinstance(r, bool) and 0.0 <= float(r) <= 1.0:
                    rv = round(float(r), 4)
                    ratios.append(rv)
                    sp_name = str(sp.get("name") or "")
                    if "5" in sp_name and ("小时" in sp_name or "hour" in sp_name.lower()):
                        entry["fiveHourRatio"] = min(rv, entry.get("fiveHourRatio", 1.0))
                    elif "周" in sp_name or "week" in sp_name.lower():
                        entry["weeklyRatio"] = min(rv, entry.get("weeklyRatio", 1.0))
            if ratios:
                entry["remainingRatio"] = min(ratios)
            chr_val = pool.get("cacheHitRatio")
            if isinstance(chr_val, (int, float)) and not isinstance(chr_val, bool) and 0.0 <= float(chr_val) <= 1.0:
                entry["cacheHitRatio"] = round(float(chr_val), 4)
            if "remainingRatio" in entry or "fiveHourRatio" in entry or "weeklyRatio" in entry:
                out[role] = entry
        return out

    def _keep_awake_capability(self) -> dict[str, Any]:
        controller = getattr(self, "keep_awake", None)
        if controller is None:
            return {
                "wired": False,
                "active": False,
                "enabled": False,
                "supported": os.name == "nt",
            }
        info: dict[str, Any] = {
            "wired": True,
            "supported": True,
        }
        for method_name in ("status", "capability_status", "snapshot", "state"):
            raw_attr = getattr(controller, method_name, None)
            raw = None
            if isinstance(raw_attr, dict):
                raw = raw_attr
            elif callable(raw_attr):
                try:
                    raw = raw_attr()
                except Exception:
                    raw = None
            if isinstance(raw, dict):
                for key, value in raw.items():
                    if not isinstance(key, str):
                        continue
                    if isinstance(value, (str, int, float, bool, list, dict)) or value is None:
                        info[key] = value
                break
        if not isinstance(info.get("active"), bool):
            active_attr = getattr(controller, "active", None)
            if isinstance(active_attr, bool):
                info["active"] = active_attr
            else:
                is_active_attr = getattr(controller, "is_active", None)
                if isinstance(is_active_attr, bool):
                    info["active"] = is_active_attr
                elif callable(is_active_attr):
                    try:
                        active_val = is_active_attr()
                    except Exception:
                        active_val = None
                    if isinstance(active_val, bool):
                        info["active"] = active_val
        info["active"] = bool(info.get("active", False))
        if not isinstance(info.get("enabled"), bool):
            enabled_attr = getattr(controller, "enabled", None)
            info["enabled"] = bool(enabled_attr) if isinstance(enabled_attr, bool) else info["active"]
        else:
            info["enabled"] = bool(info.get("enabled"))
        info["wired"] = True
        return info

    def build_status_card(self, *, for_cli: bool = False) -> dict[str, Any]:
        clis = self.scheduler.clis()
        try:
            reliability_7d = self.store.role_recent_reliability(window_days=7)
        except Exception:
            reliability_7d = {}
        active_tasks, running_roles = self.store.get_active_summary(
            per_role_concurrency=getattr(
                self.scheduler, "per_role_concurrency", DEFAULT_PER_ROLE_CONCURRENCY
            ),
            role_max_concurrency={
                r: self.mcp_leases.role_concurrency_limits(r)["maxTotal"]
                for r in pull_worker_roles()
            },
        )
        policy = self.store.get_setting("approval_policy", "auto") or "auto"
        ctrl = self.store.get_setting("control_role", "codex") or "codex"

        reg = get_registry()
        catalog = reg.hosts_catalog(clis=clis, reliability=reliability_7d)
        visible_roles = catalog["roles"]
        catalog_by_id = {h["id"]: h for h in catalog["hosts"]}
        quota_prov_status = self.quota_bridge.provider_status() if hasattr(self.quota_bridge, "provider_status") else {"name": "local_quota_pool", "available": True, "degraded": False}

        hosts: dict[str, Any] = {}
        cli_roles: dict[str, Any] = {}
        cred_hosts: list[dict[str, Any]] = []
        configured_count = 0
        ready_count = 0
        for role in visible_roles:
            info = clis.get(role)
            cat_row = catalog_by_id.get(role) or {}
            adapter = reg.get(role)
            st = str(cat_row.get("status") or (info.status if info else "missing"))
            is_cfg = bool(cat_row.get("configured") if "configured" in cat_row else (info and info.configured))
            reason_txt = str(cat_row.get("reason") if "reason" in cat_row else (info.reason if info else "未检测到 CLI"))
            if is_cfg:
                configured_count += 1
            if st == "ready":
                ready_count += 1
            action_hint = "none" if st == "ready" else ("wait_cooldown" if st == "cooldown" else "install_cli")
            rel_info = reliability_7d.get(role) or {"passed": 0, "failed": 0, "total": 0, "rawRate": None, "score": 0.6667, "windowDays": 7}
            has_override = bool(adapter and (adapter.exe_override or adapter.extra_override))
            trust_mode = (
                "hosts_json_override"
                if (adapter and adapter.builtin and has_override)
                else ("pinned_sha256" if (adapter and adapter.builtin) else "declarative_hosts_json")
            )
            hosts[role] = {
                "status": st,
                "label": adapter.label if adapter else role,
                "builtin": adapter.builtin if adapter else True,
                "reason": reason_txt,
                "suggestedAction": action_hint,
                "reliability7d": rel_info,
            }
            cli_roles[role] = {
                "configured": is_cfg,
                "pinVerified": bool(is_cfg and adapter and adapter.builtin and not has_override),
                "status": st,
                "label": adapter.label if adapter else role,
                "builtin": adapter.builtin if adapter else True,
                "reason": reason_txt,
                "trustMode": trust_mode,
                "availability": "cooldown" if st == "cooldown" else "on_demand",
                "mode": "headless_cli_on_demand",
                "cacheStrategy": "task_scoped_session_reuse",
                "version": (info.version if info and info.version else "local"),
                "pinnedVersion": (info.version if info and info.version else "local"),
                "reliability7d": rel_info,
            }
            cred_hosts.append({
                "role": role,
                "label": adapter.label if adapter else role,
                "configured": is_cfg,
                "verified": bool(is_cfg and st in ("ready", "cooldown")),
                "desktopAvailable": st == "ready",
            })
        hosts["kimiwork"] = {
            "status": "ready",
            "label": "Kimi Work",
            "builtin": True,
            "reason": "桌面协作端",
            "suggestedAction": "none",
            "mcp": self.mcp_leases.role_status("kimiwork"),
        }
        hosts["geminiweb"] = {
            "status": "ready",
            "label": "Gemini Web",
            "builtin": True,
            "reason": "远程 MCP 协作端",
            "suggestedAction": "none",
            "mcp": self.mcp_leases.role_status("geminiweb"),
        }
        if for_cli:
            cli_roles["geminiweb"] = dict(hosts["geminiweb"])

        overall_status = "degraded" if (configured_count > 0 and ready_count == 0) else "healthy"
        lead_pins = self.lead_cli_pins() if self.enable_local_lead_cli else {}
        lead_cli_ready = bool(lead_pins)
        advisor_verifier = getattr(self.scheduler, "_advisor_contract_verifier", None)
        refresh_fn = None if getattr(self.scheduler, "_custom_clis", False) else self.scheduler.refresh_clis
        advisor_verified_roles = get_cached_advisor_readiness(
            clis,
            contract_verifier=advisor_verifier,
            trigger_refresh=not self.sandbox_mode,
            refresh_clis_fn=(None if self.sandbox_mode else refresh_fn),
        )
        release = read_release_state(self.data_root)
        last_good_raw = release.get("lastGood")
        last_good_snapshot_dir = (
            str(last_good_raw.get("snapshotDir") or "").strip()
            if isinstance(last_good_raw, dict)
            else ""
        )
        rollback_snapshot = bool(last_good_snapshot_dir) and validate_snapshot_dir(
            self.data_root, Path(last_good_snapshot_dir)
        )
        card: dict[str, Any] = {
            "deploymentId": DEPLOYMENT_ID,
            "version": VERSION,
            "sandboxMode": bool(self.sandbox_mode),
            "runtime": self.runtime.name,
            "servicesOk": True,
            "servicesVerified": True,
            "overallStatus": overall_status,
            "recommendedAction": "none",
            "hosts": hosts,
            "cliHealth": {
                "schema": "teamup.cli_health.v1",
                "deploymentId": DEPLOYMENT_ID,
                "checkedAt": time.time(),
                "roles": cli_roles,
            },
            "credentialHosts": cred_hosts,
            "probes": {
                "daemon": {"status": "ok", "measured": True, "label": f"teamupd v{VERSION} ({self.runtime.name})"},
            },
            "capabilities": {
                "cliVersionGate": {"wired": True},
                "readableDiff": {"wired": True, "source": "local_git"},
                "approvalFocus": {"wired": False, "source": "workbench_inline_v030"},
                "policyChange": {"wired": True, "wiredToCoordinator": True},
                "reviewCommittee": {
                    "wired": True,
                    "ready": bool(advisor_verified_roles),
                    "readOnly": True,
                    "verifiedRoles": advisor_verified_roles,
                    "modes": ["committee", "advisor"],
                    "autoTurboGate": {
                        "enabled": True,
                        "minCards": AUTO_REVIEW_MIN_CARDS,
                        "minFiles": AUTO_REVIEW_MIN_FILES,
                        "minLines": AUTO_REVIEW_MIN_LINES,
                    },
                    "source": "local_readonly_committee",
                },
                "declarativeVerifyHooks": {"wired": True, "wiredToProduction": True, "isolatedFromCoordinator": True},
                "usageTelemetry": {"wired": True, "storage": "local_sqlite"},
                "quotaTelemetry": {
                    "wired": True,
                    "source": "local_quota_pool",
                    "provider": quota_prov_status.get("name", "none"),
                    "available": bool(quota_prov_status.get("available")),
                    "degraded": bool(quota_prov_status.get("degraded")),
                },
                "cliAdapters": {
                    "wired": True,
                    "source": "adapter_registry",
                    "builtinCount": catalog["builtinCount"],
                    "customCount": catalog["customCount"],
                    "configPath": catalog["configPath"],
                    "configLoaded": catalog["configLoaded"],
                    "configWarnings": catalog["configWarnings"],
                    "leadRoles": catalog["leadRoles"],
                },
                "providerSwitch": {"wired": False},
                "kimiRenewal": self.kimi_renewal.capability_status(),
                "notifySinks": {
                    "wired": True,
                    "wiredToProduction": True,
                    "mode": "browser_notification",
                    "systemSound": (
                        self.sound_notifier.status()
                        if self.sound_notifier is not None
                        else {"enabled": False, "supported": os.name == "nt", "mode": "system_sound"}
                    ),
                },
                "leadDiscuss": {
                    "wired": True,
                    "streaming": True,
                    "localCliEnabled": bool(self.enable_local_lead_cli),
                    "pinnedCliReady": lead_cli_ready,
                    "controllers": sorted(lead_pins.keys()),
                    "source": "local_cli" if (self.enable_local_lead_cli and lead_cli_ready) else "rules_fallback",
                },
                "leadBlueprint": {
                    "wired": True,
                    "complexityRouting": True,
                    "tiers": ["L0", "L1", "L2"],
                },
                "workerSessionReuse": {
                    "wired": True,
                    "withinLeaseRework": True,
                    "maxReworkTurns": 2,
                    "contextResetThreshold": 0.7,
                },
                "bakeoffSynthesis": {
                    "wired": True,
                    "localCliEnabled": bool(self.enable_local_lead_cli),
                    "source": "local_cli" if (self.enable_local_lead_cli and lead_cli_ready) else "rules_fallback",
                },
                "nativeVerifyHooks": {"wired": True, "isolatedIdentity": "local_worktree"},
                "advisorConsult": {
                    "wired": True,
                    "ready": bool(advisor_verified_roles),
                    "verifiedRoles": advisor_verified_roles,
                    "readOnly": True,
                    "contractAttested": True,
                    "maxPerAttempt": 1,
                    "timeoutSeconds": int(getattr(self.scheduler, "_advisor_timeout_sec", 60)),
                },
                "smartRouting": {"wired": True, "windowDays": 7, "bayesianPrior": [2, 3]},
                "repoMapCache": {"wired": True, "mode": "worktree_readonly_file"},
                "liveObservability": {"wired": True, "source": "jsonl_activity_stream"},
                "mcpPullWorkers": {"wired": True, "roles": sorted(pull_worker_roles())},
                "gracefulReload": {
                    "wired": True,
                    "drainSupported": True,
                    "rollbackSnapshot": bool(rollback_snapshot),
                    "rollbackActive": bool(self.rollback_active),
                    "pathSync": dict(self.path_sync_info),
                },
                "keepAwake": self._keep_awake_capability(),
                "remoteAccess": self.remote_access.redacted_status(),
                "feishuBot": (
                    self.feishu_bot.redacted_status()
                    if self.feishu_bot is not None
                    else {"enabled": False, "state": "disabled"}
                ),
            },
            "lockHolders": [],
            "activeTasks": active_tasks,
            "runningRoles": running_roles,
            "cliVersions": evaluate_all_cli_versions(clis),
            "diagnostics": self.diagnostics.snapshot(limit_incidents=5, limit_slow_ops=5),
        }
        if for_cli:
            card["approvalReady"] = True
            card["approvalReadinessSource"] = "local_daemon_v030"
            card["approvalPolicy"] = policy
            card["controlRole"] = ctrl
        return card

    def _build_binding_sessions(self) -> list[dict[str, Any]]:
        """Report all visible collaboration ends so the members drawer and rail badge show real state."""
        clis = self.scheduler.clis()
        visible_roles = get_registry().hosts_catalog(clis=clis)["roles"]
        ordered_roles = tuple(dict.fromkeys((*visible_roles, "kimiwork", "geminiweb")))
        sessions: list[dict[str, Any]] = []
        for role in ordered_roles:
            if role in ("kimiwork", "geminiweb"):
                sessions.append({
                    "id": role,
                    "role": role,
                    "state": "verified",
                    "executionMode": "desktop",
                })
                continue
            info = clis.get(role)
            cli_status = info.status if info else "missing"
            is_ready = bool(info and info.configured and cli_status == "ready")
            state = "verified" if is_ready else ("expired" if cli_status == "cooldown" else "unbound")
            sessions.append({
                "id": role,
                "role": role,
                "state": state,
                "executionMode": "cli",
            })
        return sessions

    def build_snapshot(self, task_ref: str = "") -> dict[str, Any]:
        active_tasks, running_roles = self.store.get_active_summary(
            per_role_concurrency=getattr(
                self.scheduler, "per_role_concurrency", DEFAULT_PER_ROLE_CONCURRENCY
            ),
            role_max_concurrency={
                r: self.mcp_leases.role_concurrency_limits(r)["maxTotal"]
                for r in pull_worker_roles()
            },
        )
        policy = self.store.get_setting("approval_policy", "auto") or "auto"
        ctrl = self.store.get_setting("control_role", "codex") or "codex"
        detail = self.store.get_run_detail(task_ref) if task_ref else None
        if detail is None and active_tasks:
            detail = self.store.get_run_detail(active_tasks[0]["taskRef"])
        stage_labels = {
            "pending_approval": "待批准",
            "running": "执行中",
            "ready_to_accept": "待验收",
            "accepted": "已验收",
            "failed": "已失败",
            "cancelled": "已取消",
        }
        task_view: dict[str, Any] | None = None
        agents: list[dict[str, Any]] = []
        activity_states = {
            "queued": "pending",
            "executing": "executing",
            "verifying": "needs-verification",
            "passed": "returned",
            "failed_exhausted": "blocked",
            "blocked_non_retryable": "blocked",
        }
        if detail:
            st = detail["status"]
            task_view = {
                **detail,
                "id": detail["taskRef"],
                "stage": {"code": detail["phase"], "label": stage_labels.get(st, st)},
            }
            try:
                task_view["evidenceSummary"] = summarize_run_evidence(detail)
            except Exception:
                pass
            activity_priority = {
                "executing": 0,
                "needs-verification": 1,
                "blocked": 2,
                "pending": 3,
                "returned": 4,
            }
            for c in detail.get("cards") or []:
                role = c.get("assignedRole") or (c.get("eligibleRoles") or ["worker"])[0]
                act_state = activity_states.get(c["status"], "pending")
                agents.append({
                    "id": role,
                    "role": role,
                    "cardId": c["cardId"],
                    "title": c["title"],
                    "status": c["status"],
                    "state": c["status"],
                    "executionMode": "cli",
                    "activity": {"state": act_state},
                    "attempt": c["attempt"],
                    "paths": c.get("paths") or [],
                    "commitSha": c.get("commitSha"),
                    "reasonCode": c.get("reasonCode"),
                    "reasonZh": c.get("reasonZh"),
                })
            # Ensure active/in-progress cards surface before completed cards when a role owns multiple cards
            agents.sort(key=lambda a: activity_priority.get((a.get("activity") or {}).get("state", "pending"), 5))
        return {
            "ok": True,
            "online": True,
            "stale": False,
            "scenarioId": "live" if task_view else "no-task",
            "deploymentId": DEPLOYMENT_ID,
            "version": VERSION,
            "serverEpoch": self.server_epoch,
            "approvalPolicy": policy,
            "controlRole": ctrl,
            "pilot": {"controlRole": ctrl, "approvalPolicy": policy, "deploymentId": DEPLOYMENT_ID},
            "updatedAt": utcnow(),
            "task": task_view,
            "agents": agents,
            "bindingSessions": self._build_binding_sessions(),
            "dispatchPool": (detail.get("dispatchPool") if detail else None),
            "activeTasks": active_tasks,
            "runningRoles": running_roles,
        }


class TeamUpHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, server_address: tuple[str, int], app: TeamUpApp):
        self.app = app
        super().__init__(server_address, TeamUpRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def _is_dir_no_link_or_reparse(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    if getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return False
    return stat.S_ISDIR(st.st_mode)


def _suggest_readonly_mounts(workspace_path: Any) -> list[str]:
    ws_str = str(workspace_path or "").strip()
    if not ws_str:
        return []
    ws = Path(ws_str)
    suggestions: list[str] = []
    try:
        if not _is_dir_no_link_or_reparse(ws):
            return []
        root_nm = ws / "node_modules"
        if _is_dir_no_link_or_reparse(root_nm):
            suggestions.append("node_modules")
        children = sorted(ws.iterdir(), key=lambda p: p.name)
        for child in children:
            if len(suggestions) >= 4:
                break
            if child.name == "node_modules":
                continue
            try:
                if not _is_dir_no_link_or_reparse(child):
                    continue
                nm = child / "node_modules"
                if _is_dir_no_link_or_reparse(nm):
                    suggestions.append(f"{child.name}/node_modules")
            except OSError:
                continue
    except OSError:
        pass
    return suggestions[:4]


class TeamUpRequestHandler(ServerLeadRoutesMixin, ServerTaskRoutesMixin, ServerOpsRoutesMixin, BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass  # Keep console/daemon clean; structured events live in SQLite

    @property
    def app(self) -> TeamUpApp:
        return self.server.app  # type: ignore[attr-defined]

    def send_response(self, code: int, message: str | None = None) -> None:
        self._teamup_response_status = int(code)
        super().send_response(code, message)

    def parse_request(self) -> bool:
        ok = super().parse_request()
        if ok:
            self._teamup_req_started = time.perf_counter()
        return ok

    def send_header(self, keyword: str, value: str) -> None:
        if str(keyword).lower() == "content-type" and "text/event-stream" in str(value).lower():
            self._teamup_is_stream = True
        super().send_header(keyword, value)

    def handle_one_request(self) -> None:
        self._teamup_req_started = None
        self._teamup_response_status = 0
        self._teamup_is_stream = False
        self._teamup_last_500_exc = None
        try:
            super().handle_one_request()
        finally:
            started = self._teamup_req_started
            status = int(getattr(self, "_teamup_response_status", 0) or 0)
            last_exc = getattr(self, "_teamup_last_500_exc", None)
            operation = f"{getattr(self, 'command', None) or 'HTTP'} {urlparse(getattr(self, 'path', '') or '').path}"
            try:
                if started is not None and status > 0 and not self._teamup_is_stream:
                    self.app.diagnostics.record_slow_op(
                        kind="http",
                        op=operation,
                        duration_ms=(time.perf_counter() - started) * 1000.0,
                        ok=status < 500,
                    )
                if started is not None and 500 <= status <= 599:
                    frames = _extract_compact_exception_frames(last_exc, limit=8)
                    ctx: dict[str, Any] = {
                        "method": getattr(self, "command", "") or "",
                        "statusCode": status,
                    }
                    msg = f"{operation} 返回 HTTP {status}"
                    if last_exc is not None:
                        exc_type = type(last_exc).__name__
                        exc_msg = " ".join(redact_secrets_only(str(last_exc)).split())[:200]
                        ctx["excType"] = exc_type
                        msg = f"{msg}: {exc_type}: {exc_msg}" if exc_msg else f"{msg}: {exc_type}"
                    self.app.diagnostics.record_incident(
                        scope="internal",
                        category="http_5xx",
                        message=msg,
                        stack_frames=frames,
                        status_code=status,
                        context=ctx,
                    )
            except Exception:
                pass

    def _local_host_ok(self) -> bool:
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1:
            return False
        return hosts[0].strip().lower() in (f"127.0.0.1:{self.app.port}", f"localhost:{self.app.port}")

    def _is_cli_request(self) -> bool:
        tokens = self.headers.get_all("X-TeamUp-CLI-Token") or []
        if len(tokens) != 1:
            return False
        if (self.headers.get_all("Origin") or []) or (self.headers.get_all("Sec-Fetch-Site") or []):
            return False
        tok = tokens[0].strip()
        return bool(_HEX64.fullmatch(tok) and hmac.compare_digest(tok.lower(), self.app.cli_token.lower()))

    def _browser_origin_ok(self, *, write: bool) -> bool:
        sec_sites = self.headers.get_all("Sec-Fetch-Site") or []
        if sec_sites and any(s.strip().lower() not in ("same-origin", "none") for s in sec_sites):
            return False
        origins = self.headers.get_all("Origin") or []
        allowed = {f"http://127.0.0.1:{self.app.port}", f"http://localhost:{self.app.port}"}
        if write:
            if sec_sites and any(s.strip().lower() != "same-origin" for s in sec_sites):
                return False
            return len(origins) == 1 and origins[0].strip().lower() in allowed
        if origins:
            return len(origins) == 1 and origins[0].strip().lower() in allowed
        return True

    def _parse_int_param(self, raw: str, default: int, *, min_val: int = 0, max_val: int = 1000000) -> int:
        s = str(raw or "").strip()
        if not s:
            return default
        try:
            val = int(s)
        except ValueError as exc:
            raise StoreError("invalid_query_param", f"无效的整数参数: {s}", status=400) from exc
        return max(min_val, min(max_val, val))

    def _unit_cost_summary(self, window_hours: int, since_ts: str | None) -> dict[str, Any]:
        fn = self.app.store.unit_cost_and_cache_summary
        kwargs: dict[str, Any] = {"window_hours": window_hours}
        params: dict[str, Any] = {}
        try:
            params = dict(inspect.signature(fn).parameters)
        except (TypeError, ValueError):
            params = {}
        if "since_ts" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        ):
            kwargs["since_ts"] = since_ts
        return fn(**kwargs)

    def _authorize(self, *, write: bool) -> tuple[bool, bool]:
        """Return (authorized, is_cli)."""
        if not self._local_host_ok():
            return False, False
        if self._is_cli_request():
            return True, True
        if self._browser_origin_ok(write=write):
            return True, False
        return False, False

    def _remote_headers_valid(self) -> bool:
        for hdr in (
            "Host",
            "Origin",
            "X-Forwarded-Host",
            "X-Forwarded-For",
            "Tailscale-User-Login",
            "X-Forwarded-Proto",
            "Forwarded",
            "X-Real-IP",
            "Cookie",
        ):
            vals = self.headers.get_all(hdr) or []
            if len(vals) > 1:
                return False
        return True

    def _is_remote(self) -> bool:
        if any(
            (self.headers.get_all(hdr) or [])
            for hdr in ("X-Forwarded-For", "X-Forwarded-Host", "Tailscale-User-Login", "X-Forwarded-Proto", "Forwarded", "X-Real-IP")
        ):
            return True
        return is_remote_request(self.client_address[0], self.headers)

    def _authorize_request(self, path: str, *, write: bool) -> tuple[bool, bool, int, str]:
        """Return (authorized, is_cli, http_status, reason_code)."""
        if not self._remote_headers_valid():
            return False, False, 403, "remote_origin_denied"
        if not self._is_remote():
            ok_local, is_cli = self._authorize(write=write)
            return ok_local, is_cli, (200 if ok_local else 403), ("ok" if ok_local else "unauthorized")
        peer_ip = str(self.client_address[0] or "").strip().lower()
        if peer_ip not in ("127.0.0.1", "::1", "::ffff:127.0.0.1") and not is_direct_lan_request(peer_ip, self.headers):
            return False, False, 403, "remote_origin_denied"
        if write:
            sec_sites = self.headers.get_all("Sec-Fetch-Site") or []
            if sec_sites and any(s.strip().lower() != "same-origin" for s in sec_sites):
                return False, False, 403, "remote_origin_denied"
            origins = self.headers.get_all("Origin") or []
            if not origins:
                ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                if ctype != "application/json":
                    return False, False, 403, "remote_origin_denied"
        ok_rem, status_rem, code_rem = self.app.remote_access.authorize_request(
            self.client_address[0], path, self.headers, server_port=self.app.port
        )
        return ok_rem, False, status_rem, code_rem

    def _is_https_request(self) -> bool:
        if is_direct_lan_request(self.client_address[0], self.headers):
            return False
        return bool(self._is_remote())

    def _lan_access_summary(self) -> dict[str, Any]:
        bind_host = getattr(self.app, "bind_host", "127.0.0.1")
        listening_on_lan = bind_host == "0.0.0.0"
        lan_enabled = bool(self.app.remote_access.lan_enabled)
        lan_hosts = list(self.app.remote_access.lan_hosts)
        port = int(self.app.port)
        candidates = discover_lan_ipv4_addresses(port)
        primary_url = (
            str(candidates[0]["url"])
            if candidates
            else (f"http://{lan_hosts[0]}/" if lan_hosts else "")
        )
        return {
            "lanEnabled": lan_enabled,
            "listeningOnLan": listening_on_lan,
            "bindHost": bind_host,
            "needsReload": lan_enabled != listening_on_lan,
            "port": port,
            "lanHosts": lan_hosts,
            "candidates": candidates,
            "primaryUrl": primary_url,
        }

    @staticmethod
    def _ensure_project_active(proj: dict[str, Any] | None, pid: str) -> None:
        if not proj or proj.get("deleted"):
            raise StoreError("project_not_found", f"项目不存在: {pid}", status=404)
        if proj.get("archived"):
            raise StoreError("project_archived", "项目已归档，请先在「任务管理」中恢复后再操作", status=409)

    def _send_json(
        self,
        payload: dict[str, Any],
        *,
        status: int = 200,
        close: bool = False,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        no_body = (100 <= status < 200) or status in (204, 304)
        is_head = str(getattr(self, "command", "") or "").upper() == "HEAD"
        body = b"" if no_body else raw
        use_gzip = False
        if not no_body and len(raw) >= 512 and _accepts_gzip(", ".join(self.headers.get_all("Accept-Encoding") or [])):
            gz = gzip.compress(raw, compresslevel=6)
            if len(gz) < len(raw):
                body = gz
                use_gzip = True
        self.send_response(status)
        if not no_body:
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if not no_body and len(raw) >= 512:
            self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        if extra_headers:
            for h_key, h_val in extra_headers:
                self.send_header(h_key, h_val)
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if not no_body and not is_head:
            self.wfile.write(body)
        try:
            self.wfile.flush()
        except (AttributeError, OSError):
            pass

    def _read_json_body(self) -> dict[str, Any]:
        if (self.headers.get("Transfer-Encoding") or "").strip():
            self.close_connection = True
            raise StoreError("unsupported_transfer_encoding", "不支持分块请求体", status=400)
        length_str = self.headers.get("Content-Length") or "0"
        try:
            length = int(length_str)
        except ValueError as exc:
            self.close_connection = True
            raise StoreError("invalid_content_length", "无效的 Content-Length") from exc
        if length < 0 or length > 4 * 1024 * 1024:
            self.close_connection = True
            raise StoreError("payload_too_large", "请求体过大", status=413)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if not raw.strip():
            return {}
        try:
            obj = json.loads(
                raw.decode("utf-8"),
                parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"non-finite JSON constant: {c}")),
            )
        except ValueError as exc:
            raise StoreError("invalid_json", "请求体不是有效 JSON") from exc
        if not isinstance(obj, dict):
            raise StoreError("invalid_json", "请求体必须是 JSON 对象")
        return obj

    def _static_etag(self, cache_key: tuple[str, bool], raw: bytes) -> str:
        with self.app._gzip_cache_lock:
            cached = self.app._etag_cache.get(cache_key)
            if cached is not None and cached[0] == raw:
                return cached[1]
        etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
        with self.app._gzip_cache_lock:
            cache = self.app._etag_cache
            if cache_key not in cache and len(cache) >= _GZIP_CACHE_MAX_ITEMS * 2:
                cache.pop(next(iter(cache)), None)
            cache[cache_key] = (raw, etag)
        return etag

    def _serve_static(self, rel_path: str) -> None:
        clean = rel_path.lstrip("/") or "index.html"
        if ".." in clean.split("/"):
            self._send_json({"ok": False, "code": "not_found"}, status=404)
            return
        target = (self.app.static_dir / clean).resolve()
        try:
            target.relative_to(self.app.static_dir.resolve())
        except ValueError:
            self._send_json({"ok": False, "code": "not_found"}, status=404)
            return
        if not target.is_file():
            self._send_json({"ok": False, "code": "not_found"}, status=404)
            return
        raw = target.read_bytes()
        if target.name.lower() == "index.html":
            # Boot full live Workbench UI instead of static read-only window-status.js
            html = raw.decode("utf-8").replace(
                '<script defer src="window-status.js"></script>',
                '<script defer src="workbench.js"></script>',
            )
            raw = html.encode("utf-8")
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        compressible = target.suffix.lower() in _GZIP_COMPRESSIBLE_SUFFIXES
        no_store_cache = target.name.lower() in ("sw.js", "remote-pair.html")
        etag = "" if no_store_cache else self._static_etag((str(target), target.name.lower() == "index.html"), raw)
        if etag:
            inm = ", ".join(self.headers.get_all("If-None-Match") or [])
            for part in inm.split(","):
                token = part.strip()
                if token[:2].upper() == "W/":
                    token = token[2:].strip()
                if token and (token == etag or token == "*"):
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Vary", "Accept-Encoding")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    return
        body = raw
        use_gzip = False
        if compressible and len(raw) >= 512 and _accepts_gzip(", ".join(self.headers.get_all("Accept-Encoding") or [])):
            key: tuple[Any, ...] | None = None
            if etag:
                key = (str(target), target.name.lower() == "index.html", etag)
            else:
                try:
                    st = target.stat()
                except OSError:
                    st = None
                if st is not None:
                    key = (str(target), target.name.lower() == "index.html", st.st_mtime_ns, len(raw))
            if key is not None:
                with self.app._gzip_cache_lock:
                    gz = self.app._gzip_cache.get(key)
                if gz is None:
                    gz = gzip.compress(raw, compresslevel=6)
                    with self.app._gzip_cache_lock:
                        cache = self.app._gzip_cache
                        if key not in cache and len(cache) >= _GZIP_CACHE_MAX_ITEMS:
                            cache.pop(next(iter(cache)), None)
                        cache[key] = gz
                if len(gz) < len(raw):
                    body = gz
                    use_gzip = True
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if no_store_cache else "no-cache")
        if etag:
            self.send_header("ETag", etag)
        if compressible or not no_store_cache:
            self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _handle_sse(self, since: int, project_id: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()

        def write_chunk(txt: str) -> bool:
            try:
                self.wfile.write(txt.encode("utf-8"))
                self.wfile.flush()
                return True
            except OSError:
                return False

        if not write_chunk(f"event: server_epoch\ndata: {json.dumps({'serverEpoch': self.app.server_epoch})}\n\n"):
            return
        init_disc = self.app.store.list_discussion_states(project_id=project_id)
        if init_disc:
            if not write_chunk(f"event: discussion_states\ndata: {json.dumps(init_disc, ensure_ascii=False)}\n\n"):
                return

        cursor = since
        _, initial_latest = self.app.store.list_events(since=0, limit=1, project_id=project_id)
        live_tick = self.app.broadcaster._live_tick
        is_remote_sse = self._is_remote()
        is_direct_lan_sse = is_direct_lan_request(self.client_address[0], self.headers)
        sse_cookie = "; ".join(self.headers.get_all("Cookie") or [])
        def _sse_session_ok() -> bool:
            if not is_remote_sse:
                return True
            st = self.app.remote_access.redacted_status()
            if is_direct_lan_sse:
                if not bool(st.get("lanEnabled")):
                    return False
            elif not bool(st.get("enabled")):
                return False
            return bool(self.app.remote_access.validate_session(sse_cookie))
        deadline = time.monotonic() + 300.0
        while time.monotonic() < deadline:
            if not _sse_session_ok():
                return
            events, latest = self.app.store.list_events(since=cursor, limit=100, project_id=project_id)
            for ev in events:
                if not _sse_session_ok():
                    return
                out_ev = {**ev, "replayed": True} if int(ev.get("seq") or 0) <= initial_latest else ev
                frame = (
                    f"retry: 3000\nid: {ev['seq']}\nevent: {ev['kind']}\n"
                    f"data: {json.dumps(out_ev, ensure_ascii=False)}\n\n"
                )
                if not write_chunk(frame):
                    return
                cursor = max(cursor, int(ev["seq"]))
            # Only jump cursor to latest when page is not full (avoid skipping events > 100)
            if len(events) < 100:
                cursor = max(cursor, latest)
            else:
                continue
            sse_wait = 2.0 if is_remote_sse else 15.0
            new_seq, new_tick = self.app.broadcaster.wait_after(cursor, live_tick, timeout=sse_wait)
            if not _sse_session_ok():
                return
            if new_seq <= cursor and new_tick > live_tick:
                live_tick = new_tick
                if not write_chunk('event: workbench_sync\ndata: {"kind":"workbench_sync","ephemeral":true}\n\n'):
                    return
            elif new_seq <= cursor:
                if not write_chunk("event: keepalive\ndata: {}\n\n"):
                    return

    # ── GET routing ────────────────────────────────────────────────────────────

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query, keep_blank_values=True)

        # CLI identity challenge-response proof (pre-auth on same keep-alive socket)
        if path == "/api/cli/proof":
            if (
                self._is_remote()
                or not self._remote_headers_valid()
                or not self._local_host_ok()
                or (self.headers.get_all("Origin") or [])
                or (self.headers.get_all("Sec-Fetch-Site") or [])
            ):
                self._send_json({"ok": False, "code": "cli_access_denied"}, status=403, close=True)
                return
            chal = (qs.get("challenge") or [""])[0].strip()
            if not _HEX64.fullmatch(chal):
                self._send_json({"ok": False, "code": "invalid_challenge"}, status=400, close=True)
                return
            proof = hmac.new(
                self.app.cli_token.encode("utf-8"),
                (_CLI_PROOF_PREFIX + chal).encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            self._cli_proof_seen = True
            self._send_json({"ok": True, "proof": proof}, close=False)
            return

        # Static workbench assets
        if not path.startswith("/api/") and path != "/snapshot.js":
            is_remote = self._is_remote()
            ok_rem = False
            if is_remote:
                ok_rem, _, st_rem, code_rem = self._authorize_request(path, write=False)
                if not ok_rem:
                    self._send_json({"ok": False, "code": code_rem}, status=st_rem, close=True)
                    return
            elif not self._local_host_ok():
                self._send_json({"ok": False, "code": "forbidden"}, status=403, close=True)
                return
            if is_remote and path in ("/", "/index.html") and ok_rem:
                if not self.app.remote_access.validate_session("; ".join(self.headers.get_all("Cookie") or [])):
                    self._serve_static("remote-pair.html")
                    return
            self._serve_static("index.html" if path == "/" else path)
            return

        ok_auth, is_cli, auth_status, auth_code = self._authorize_request(path, write=False)
        if not ok_auth:
            self._send_json({"ok": False, "code": auth_code}, status=auth_status, close=True)
            return

        if path == "/api/health":
            self._send_json({
                "ok": True,
                "status": "ok",
                "version": VERSION,
                "deploymentId": DEPLOYMENT_ID,
                "serverEpoch": self.app.server_epoch,
            }, close=is_cli)
            return

        try:
            self._dispatch_get(path, qs, is_cli=is_cli)
        except StoreError as exc:
            self._send_json(
                {"ok": False, "code": exc.code, "error": exc.message, **exc.details},
                status=exc.status,
                close=is_cli or self.close_connection or exc.status in (400, 413),
            )
        except Exception as exc:
            self._teamup_last_500_exc = exc
            self._send_json({"ok": False, "code": "internal_error", "error": redact_secrets_only(str(exc))[:300]}, status=500, close=True)

    def _active_roles(self) -> tuple[str, ...]:
        return get_registry().valid_roles(include_disabled=False)

    def _allowed_leads(self) -> tuple[str, ...]:
        return tuple(r for r in get_registry().lead_roles() if r in lead_router.CONTROLLERS)

    def _build_host_modes_map(self) -> dict[str, dict[str, Any]]:
        clis = self.app.scheduler.clis()
        visible_roles = get_registry().hosts_catalog(clis=clis)["roles"]
        return {
            r: {
                # v0.4.0 is CLI-only; project effective CLI mode even if legacy settings had "desktop"
                "mode": "cli",
                "cliReady": bool(clis.get(r) and clis[r].configured and clis[r].status == "ready"),
                "desktopReady": False,
                "desktopReason": f"v{VERSION} 统一使用 CLI 引擎",
            }
            for r in visible_roles
        }

    def _task_inspect_detail(self, ref: str, card_id: str = "") -> dict[str, Any]:
        detail = self.app.store.get_run_inspect(ref, card_id=card_id)
        mounts = detail.pop("readonlyMountTargets", [])
        budget_deadline = time.monotonic() + 8.0
        for card in detail.get("cards") or []:
            worktree = card.get("worktreePath") or ""
            if worktree and not self.app.sandbox_mode and time.monotonic() < budget_deadline:
                card["worktreeDiffStat"] = self.app.runtime.worktree_diff_stat(worktree, mounts)
            else:
                card["worktreeDiffStat"] = ""
        try:
            detail["evidenceSummary"] = summarize_run_evidence(detail)
        except Exception:
            pass
        return detail

    def _dispatch_get(self, path: str, qs: dict[str, list[str]], *, is_cli: bool) -> None:
        if path == "/api/ops/status":
            from .review_committee import configured_review_timeout_sec

            card = self.app.build_status_card(for_cli=is_cli)
            self._send_json({
                "ok": True,
                "sandboxMode": bool(self.app.sandbox_mode),
                "reviewTimeoutSec": configured_review_timeout_sec(),
                "statusCard": card,
                "card": card,
                "hosts": card["hosts"],
                "hostSelfCheck": card["hosts"],
                "cli": {
                    **card["cliHealth"]["roles"],
                    "kimiwork": card["hosts"]["kimiwork"],
                    "geminiweb": card["hosts"]["geminiweb"],
                },
                "capabilities": card["capabilities"],
                "credentialHosts": card["credentialHosts"],
            }, close=is_cli)
            return
        if TeamUpRequestHandler._dispatch_get_ops_routes(self, path, qs, is_cli=is_cli):
            return
        if TeamUpRequestHandler._dispatch_get_task_routes(self, path, qs, is_cli=is_cli):
            return
        self._send_json({"ok": False, "code": "not_found"}, status=404, close=is_cli)

    # ── POST routing ───────────────────────────────────────────────────────────

    def _reject_sandbox_write(self, *, is_cli: bool) -> bool:
        if not self.app.sandbox_mode:
            return False
        self._send_json({
            "ok": False,
            "code": "sandbox_read_only",
            "error": "当前处于只读沙箱预览模式（TEAMUP_SANDBOX=1），已禁止写操作与启动真实 CLI",
        }, status=403, close=True)
        return True

    def _do_other_write(self) -> None:
        parsed = urlparse(self.path)
        ok_auth, is_cli, auth_status, auth_code = self._authorize_request(parsed.path, write=True)
        if not ok_auth:
            self._send_json({"ok": False, "code": auth_code}, status=auth_status, close=True)
            return
        if self._reject_sandbox_write(is_cli=is_cli):
            return
        self.send_error(HTTPStatus.NOT_IMPLEMENTED, f"Unsupported method ({self.command!r})")

    def do_PUT(self) -> None:
        self._do_other_write()

    def do_DELETE(self) -> None:
        self._do_other_write()

    def do_PATCH(self) -> None:
        self._do_other_write()

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        ok_auth, is_cli, auth_status, auth_code = self._authorize_request(path, write=True)
        if not ok_auth:
            self._send_json({"ok": False, "code": auth_code}, status=auth_status, close=True)
            return
        if self._reject_sandbox_write(is_cli=is_cli):
            return
        try:
            body = self._read_json_body()
            self._dispatch_post(path, body, is_cli=is_cli)
        except StoreError as exc:
            self._send_json(
                {"ok": False, "code": exc.code, "error": exc.message, **exc.details},
                status=exc.status,
                close=is_cli or self.close_connection or exc.status in (400, 413),
            )
        except Exception as exc:
            self._teamup_last_500_exc = exc
            self._send_json({"ok": False, "code": "internal_error", "error": redact_secrets_only(str(exc))[:300]}, status=500, close=True)

    def _create_project_with_mount_hint(self, body: dict[str, Any], *, is_cli: bool) -> None:
        proj = self.app.store.create_project(
            name=body.get("name", ""),
            workspace_path=body.get("workspace_path") or body.get("workspace") or "",
            repo_branch=body.get("repo_branch") or "main",
            project_id=body.get("project_id") or "",
            readonly_mounts=body.get("readonlyMounts") or [],
        )
        payload: dict[str, Any] = {
            "ok": True,
            "project": proj,
            "scope": "workbench_project",
            "repositoryCheck": "at_dispatch",
        }
        if not body.get("readonlyMounts"):
            suggestions = _suggest_readonly_mounts(
                body.get("workspace_path") or body.get("workspace") or ""
            )
            if suggestions:
                payload["suggestedReadonlyMounts"] = suggestions
                payload["mountHint"] = (
                    "检测到 node_modules，可通过 teamup projects mounts set "
                    f"--project {proj['project_id']} --mount 目标路径=源目录 挂载；未自动修改 readonlyMounts。"
                )
        self._send_json(payload, status=201, close=is_cli)

    def _dispatch_post(self, path: str, body: dict[str, Any], *, is_cli: bool) -> None:
        if path == "/api/projects":
            self._create_project_with_mount_hint(body, is_cli=is_cli)
            return
        if path == "/api/ops/remote-access":
            action = str(body.get("action") or "").strip().lower()
            if action == "revoke_all":
                new_gen = self.app.remote_access.revoke_all_sessions()
                self.app.broadcaster.notify_live_progress()
                self._send_json(
                    {"ok": True, "deviceGeneration": new_gen, **self.app.remote_access.redacted_status()},
                    close=is_cli,
                )
                return
            if self._is_remote() or self.client_address[0] not in ("127.0.0.1", "::1"):
                raise StoreError("remote_admin_denied", "配置或重设配对 PIN 仅允许本机操作", status=403)
            if action == "configure":
                has_enabled = "enabled" in body and body.get("enabled") is not None
                enabled_arg = body.get("enabled") if has_enabled else None
                if has_enabled and not isinstance(enabled_arg, bool):
                    raise StoreError("invalid_remote_access_config", "enabled 必须为布尔值", status=400)
                has_hosts = "allowedHosts" in body and body.get("allowedHosts") is not None
                hosts_arg = body.get("allowedHosts") if has_hosts else None
                if has_hosts and not isinstance(hosts_arg, list):
                    raise StoreError("invalid_remote_access_config", "allowedHosts 必须为列表", status=400)
                has_lan_enabled = "lanEnabled" in body and body.get("lanEnabled") is not None
                lan_enabled_arg = body.get("lanEnabled") if has_lan_enabled else None
                if has_lan_enabled and not isinstance(lan_enabled_arg, bool):
                    raise StoreError("invalid_remote_access_config", "lanEnabled 必须为布尔值", status=400)
                has_lan_hosts = "lanHosts" in body and body.get("lanHosts") is not None
                lan_hosts_arg = body.get("lanHosts") if has_lan_hosts else None
                if has_lan_hosts and not isinstance(lan_hosts_arg, list):
                    raise StoreError("invalid_remote_access_config", "lanHosts 必须为列表", status=400)
                try:
                    self.app.remote_access.configure(
                        enabled=enabled_arg if has_enabled else None,
                        allowed_hosts=list(hosts_arg) if has_hosts else None,
                        lan_enabled=lan_enabled_arg if has_lan_enabled else None,
                        lan_hosts=list(lan_hosts_arg) if has_lan_hosts else None,
                    )
                except ValueError as exc:
                    raise StoreError("invalid_remote_access_config", str(exc), status=400) from exc
                clear_lan_ip_cache()
                if enabled_arg is False or lan_enabled_arg is False:
                    self.app.broadcaster.notify_live_progress()
                summary = self._lan_access_summary()
                self._send_json({
                    "ok": True,
                    **self.app.remote_access.redacted_status(),
                    "lanEnabled": summary["lanEnabled"],
                    "lanHosts": summary["lanHosts"],
                    "listeningOnLan": summary["listeningOnLan"],
                    "needsReload": summary["needsReload"],
                    "candidates": summary["candidates"],
                    "primaryUrl": summary["primaryUrl"],
                }, close=is_cli)
                return
            if action == "generate_pin":
                plain_pin, status = self.app.remote_access.generate_pin()
                self._send_json({"ok": True, "pin": plain_pin, **status}, close=is_cli)
                return
            if action == "set_pin":
                pin_val = str(body.get("pin") or "")
                try:
                    res = self.app.remote_access.set_pin(pin_val)
                except ValueError as exc:
                    raise StoreError("invalid_pin", str(exc), status=400) from exc
                self._send_json({"ok": True, **res, **self.app.remote_access.redacted_status()}, close=is_cli)
                return
            raise StoreError("invalid_remote_access_action", f"不支持的操作: {action}", status=400)
        if TeamUpRequestHandler._dispatch_post_ops_routes(self, path, body, is_cli=is_cli):
            return
        if TeamUpRequestHandler._dispatch_post_lead_routes(self, path, body, is_cli=is_cli):
            return
        if TeamUpRequestHandler._dispatch_post_task_routes(self, path, body, is_cli=is_cli):
            return
        self._send_json({"ok": False, "code": "not_found"}, status=404, close=is_cli)
