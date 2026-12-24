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


class TeamUpRequestHandler(BaseHTTPRequestHandler):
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
        q1 = lambda k, d="": (qs.get(k) or [d])[0]

        if path == "/api/auth/status":
            is_rem = self._is_remote()
            authenticated = (not is_rem) or self.app.remote_access.validate_session(
                self.headers.get("Cookie") or ""
            )
            full_st = self.app.remote_access.redacted_status()
            if is_rem and not authenticated:
                self._send_json({
                    "ok": True,
                    "isRemote": True,
                    "authenticated": False,
                    "enabled": bool(full_st.get("enabled")),
                    "hasPin": bool(full_st.get("hasPin")),
                    "lockedOut": bool(full_st.get("lockedOut")),
                }, close=is_cli)
                return
            self._send_json({
                "ok": True,
                "isRemote": is_rem,
                "authenticated": authenticated,
                **full_st,
            }, close=is_cli)
            return

        if path == "/api/ops/remote-access":
            self._send_json({
                "ok": True,
                **self.app.remote_access.redacted_status(),
                "lanEnabled": self.app.remote_access.lan_enabled,
                "lanHosts": self.app.remote_access.lan_hosts,
            }, close=is_cli)
            return

        if path == "/api/ops/lan-access":
            if self._is_remote() or self.client_address[0] not in ("127.0.0.1", "::1"):
                self._send_json({"ok": False, "code": "remote_admin_denied"}, status=403, close=True)
                return
            summary = self._lan_access_summary()
            st = self.app.remote_access.redacted_status()
            self._send_json({
                "ok": True,
                **summary,
                "hasPin": bool(st.get("hasPin")),
                "activeSessionCount": int(st.get("activeSessionCount") or 0),
                "lockedOut": bool(st.get("lockedOut")),
                "deviceGeneration": int(st.get("deviceGeneration") or 1),
            }, close=is_cli)
            return

        if path == "/api/ops/credential-dialog":
            receipts = qs.get("receipt")
            if set(qs) != {"receipt"} or not isinstance(receipts, list) or len(receipts) != 1:
                self._send_json(
                    {"ok": False, "code": "bad_credential_dialog_request"},
                    status=400,
                    close=True,
                )
                return
            status, payload = self.app.kimi_renewal.handle_get(receipts[0])
            self._send_json(payload, status=status, close=is_cli or status in (400, 413))
            return

        if path == "/snapshot.js":
            snap = self.app.build_snapshot(q1("task_ref"))
            meta = {
                "deploymentId": DEPLOYMENT_ID,
                "version": VERSION,
                "serverEpoch": self.app.server_epoch,
                "online": True,
                "stale": False,
                "source": "live",
            }
            body = (
                f"window.SANYUAN_WINDOW_META = {json.dumps(meta, ensure_ascii=False)};\n"
                f"window.SANYUAN_SAMPLE = {json.dumps(snap, ensure_ascii=False)};\n"
            ).encode("utf-8")
            raw_len = len(body)
            use_gzip = False
            if raw_len >= 512 and _accepts_gzip(", ".join(self.headers.get_all("Accept-Encoding") or [])):
                gz = gzip.compress(body, compresslevel=6)
                if len(gz) < len(body):
                    body = gz
                    use_gzip = True
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if raw_len >= 512:
                self.send_header("Vary", "Accept-Encoding")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/ops/worker-protocol":
            try:
                custom_workers, warnings = load_custom_pull_workers()
            except Exception as exc:
                custom_workers, warnings = {}, [str(exc)[:200]]
            self._send_json({
                "ok": True,
                "spec": export_worker_protocol_spec(),
                "customPullWorkers": custom_workers,
                "warnings": _sanitize_worker_protocol_warnings(
                    warnings,
                    is_remote=self._is_remote(),
                    local_roots=(
                        Path.home(),
                        self.app.data_root,
                        self.app.repo_root,
                        Path(self.app.store.db_path).parent,
                    ),
                ),
            }, close=is_cli)
            return

        if path == "/api/ops/diagnostics":
            diagnostics = self.app.diagnostics.snapshot()
            self._send_json({"ok": True, "diagnostics": diagnostics, **diagnostics}, close=is_cli)
            return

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
                "capabilities": card["capabilities"],
                "credentialHosts": card["credentialHosts"],
            }, close=is_cli)
            return

        if path == "/api/ops/rewire-status":
            total = len(self._active_roles())
            self._send_json({
                "ok": True,
                "summary": {"synced": total, "total": total, "drifted": 0, "missing": 0},
                "message": f"v{VERSION} 本地直连，无需重接线",
            }, close=is_cli)
            return

        if path == "/api/ops/upgrade-status":
            self._send_json(self.app.get_upgrade_status(), close=is_cli)
            return

        if path == "/api/snapshot":
            snap = self.app.build_snapshot(q1("task_ref"))
            self._send_json({
                **snap,
                "snapshot": snap,
            }, close=is_cli)
            return

        if path == "/api/projects":
            inc = q1("include_archived", "0").strip().lower() in ("1", "true", "yes")
            raw_del = self.app.store.get_setting("deleted_draft_discussions", []) or []
            deleted_drafts = [str(x) for x in raw_del if isinstance(x, str) and x.strip()]
            self._send_json({
                "ok": True,
                "projects": self.app.store.list_projects(include_archived=inc),
                "taskStates": self.app.store.task_states_map(include_archived=True),
                "deletedDraftDiscussions": deleted_drafts,
            }, close=is_cli)
            return

        if path == "/api/projects/readonly-mounts":
            pid = q1("project_id")
            proj = self.app.store.get_project(pid)
            if not proj or proj.get("deleted"):
                raise StoreError("project_not_found", f"项目不存在: {pid}", status=404)
            self._send_json({"ok": True, "projectId": pid, "readonlyMounts": proj["readonlyMounts"]}, close=is_cli)
            return

        m_memory = re.fullmatch(r"/api/projects/([^/]+)/memory", path)
        if m_memory:
            pid = unquote(m_memory.group(1))
            try:
                pid = _validate_memory_project_id(pid)
            except ValueError as exc:
                raise StoreError("invalid_project_id", str(exc)[:200], status=400) from exc
            include_invalidated = q1("include_invalidated", "0").strip().lower() in ("1", "true", "yes")
            mem_db = Path(self.app.store.db_path).parent / "project-memory.sqlite3"
            if not mem_db.is_file():
                # Zero-disk read: never create the SQLite file/WAL on a read-only list (sandbox-safe).
                self._send_json({"ok": True, "projectId": pid, "items": []}, close=is_cli)
                return
            try:
                items = self.app.memory_store.list_memories(
                    pid, include_invalidated=include_invalidated
                )
            except ValueError as exc:
                raise StoreError("invalid_project_id", str(exc)[:200], status=400) from exc
            self._send_json({"ok": True, "projectId": pid, "items": items}, close=is_cli)
            return

        if path == "/api/drafts/pending":
            pid = q1("project_id")
            runs = [r for r in self.app.store.list_runs(archived=False, project_id=pid) if r["phase"] == "pending_approval"]
            drafts = [{"requestId": r["startRequestId"], "taskRef": r["taskRef"], "title": r["title"]} for r in runs]
            self._send_json({"ok": True, "drafts": drafts, "count": len(drafts), "serverEpoch": self.app.server_epoch}, close=is_cli)
            return

        if path == "/api/drafts/status":
            req_id = q1("request_id")
            detail = self.app.store.get_run_detail(req_id)
            if not detail:
                with self.app._inflight_propose_lock:
                    has_inflight = bool(self.app._inflight_propose.get(req_id))
                if has_inflight:
                    self._send_json({
                        "ok": True,
                        "requestId": req_id,
                        "state": "submitting",
                        "inFlight": True,
                        "taskId": "",
                        "taskRef": "",
                        "taskAccepted": False,
                        "taskCancelled": False,
                    }, close=is_cli)
                    return
                raise StoreError("draft_not_found", f"未找到请求: {req_id}", status=404)
            self._send_json({
                "ok": True,
                "requestId": detail["startRequestId"],
                "state": detail["startState"],
                "taskId": detail["taskRef"],
                "taskRef": detail["taskRef"],
                "taskAccepted": detail["status"] == "accepted",
                "taskCancelled": detail["status"] == "cancelled",
            }, close=is_cli)
            return

        if path == "/api/mcp/worker/cards":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            role = q1("role", "kimiwork") or "kimiwork"
            self._send_json(self.app.mcp_leases.list_cards(role), close=is_cli)
            return

        if path == "/api/cli/tasks":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            if q1("list") in ("1", "true"):
                archived = q1("archived", "0") in ("1", "true")
                self._send_json({"ok": True, "tasks": self.app.store.list_runs(archived=archived, project_id=q1("project_id"))}, close=is_cli)
                return
            ref = q1("task") or q1("request")
            if q1("inspect") in ("1", "true"):
                if not ref:
                    raise StoreError("bad_task_query", "inspect 需要指定 --task")
                detail = self._task_inspect_detail(ref, q1("card"))
                if q1("full") in ("1", "true"):
                    detail = compact_task_inspect_payload(detail, full=True)
                elif q1("compact") in ("1", "true"):
                    detail = compact_task_inspect_payload(detail, full=False)
                self._send_json(detail, close=is_cli)
                return
            if q1("retry_failed") in ("1", "true"):
                self._send_json(self.app.store.get_retry_failed_spec(ref), close=is_cli)
                return
            if not ref:
                active, _ = self.app.store.get_active_summary()
                if len(active) == 1:
                    detail = self.app.store.get_run_detail(active[0]["taskRef"])
                    if detail is not None:
                        try:
                            detail["evidenceSummary"] = summarize_run_evidence(detail)
                        except Exception:
                            pass
                    self._send_json({"ok": True, "task": detail, "messages": self.app.store.list_messages(active[0]["taskRef"])}, close=is_cli)
                    return
                self._send_json({"ok": True, "activeTasks": active}, close=is_cli)
                return
            detail = self.app.store.get_run_detail(ref)
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            try:
                detail["evidenceSummary"] = summarize_run_evidence(detail)
            except Exception:
                pass
            _, latest_seq = self.app.store.list_events(since=0, limit=1)
            payload: dict[str, Any] = {
                "ok": True,
                "task": detail,
                "eventCursor": latest_seq,
            }
            if q1("wait") not in ("1", "true"):
                payload["messages"] = self.app.store.list_messages(detail["taskRef"])
            self._send_json(payload, close=is_cli)
            return

        if path == "/api/diff":
            if self.app.sandbox_mode:
                self._send_json({
                    "ok": False,
                    "code": "sandbox_read_only",
                    "error": "沙箱预览模式（TEAMUP_SANDBOX=1）禁止访问宿主机仓库 diff 或导出 bundle",
                }, status=403, close=is_cli)
                return
            ref = q1("task_ref") or q1("task")
            card_id = q1("card")
            role = q1("role")
            file_filter = q1("file")
            run_info, card = self.app.store.get_card_record(ref, card_id=card_id, role=role)
            sha = card.get("commit_sha") or ""
            if not sha:
                raise StoreError("diff_unavailable", "该卡片尚未产生已提交改动", status=404)
            repo_path = Path(run_info["project"]["workspace_path"])
            wt_path = Path(card["worktree_path"]) if card.get("worktree_path") else None
            diff_data = self.app.runtime.read_diff(
                repo_path, run_info["baseCommit"], sha, worktree_dir=wt_path, file_filter=file_filter,
            )
            self._send_json({
                "ok": True,
                "mode": q1("mode") or "readable",
                "taskRef": run_info["taskRef"],
                "role": card.get("assigned_role") or role,
                "cardId": card["card_id"],
                **diff_data,
            }, close=is_cli)
            return

        if path == "/api/cli/export":
            if self.app.sandbox_mode:
                self._send_json({
                    "ok": False,
                    "code": "sandbox_read_only",
                    "error": "沙箱预览模式（TEAMUP_SANDBOX=1）禁止访问宿主机仓库 diff 或导出 bundle",
                }, status=403, close=is_cli)
                return
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            ref = q1("task")
            detail = self.app.store.get_run_detail(ref)
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            proj = self.app.store.get_project(detail["projectId"])
            card_filter = q1("card")
            role_filter = q1("role")
            refs: dict[str, str] = {}
            for c in detail["cards"]:
                if c["status"] != "passed" or not c.get("commitSha"):
                    continue
                if card_filter and c["cardId"] != card_filter:
                    continue
                if role_filter and c.get("assignedRole") != role_filter:
                    continue
                ref_key = f"refs/heads/{c['branchName']}" if c.get("branchName") else c["cardId"]
                refs[ref_key] = c["commitSha"]
            bundle = self.app.runtime.export_bundle(Path(proj["workspace_path"]), detail["baseCommit"], refs)
            self._send_json({"ok": True, **bundle}, close=is_cli)
            return

        if path == "/api/quota-pools":
            data = self.app.quota_bridge.get_quota_pools(force_refresh=False)
            data["serverEpoch"] = self.app.server_epoch
            peek = getattr(self.app.kimi_renewal, "peek_status", None)
            renewal = peek() if callable(peek) else None
            if renewal:
                data["kimiRenewal"] = renewal
            self._send_json(data, close=is_cli)
            return

        if path == "/api/quotas":
            self._send_json({"ok": True, "quotas": {}, "dbAvailable": False, "source": "v030"}, close=is_cli)
            return

        if path == "/api/providers":
            self._send_json({"ok": True, "roles": {}, "pendingSwitches": [], "dbAvailable": False}, close=is_cli)
            return

        if path == "/api/models":
            defaults = self.app.store.get_setting("model_defaults", {}) or {}
            data = self.app.quota_bridge.get_models(force_refresh=False, defaults=defaults)
            data["serverEpoch"] = self.app.server_epoch
            self._send_json(data, close=is_cli)
            return

        if path == "/api/telemetry/baseline":
            baseline_at = str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            self._send_json({"ok": True, "baselineAt": baseline_at or None}, close=is_cli)
            return

        if path == "/api/hosts":
            clis = self.app.scheduler.clis()
            try:
                rel_7d = self.app.store.role_recent_reliability(window_days=7, use_cache=False)
            except Exception:
                rel_7d = {}
            cat = get_registry().hosts_catalog(clis=clis, reliability=rel_7d)
            q_prov = self.app.quota_bridge.provider_status() if hasattr(self.app.quota_bridge, "provider_status") else {"name": "none", "available": False, "degraded": True}
            self._send_json({
                "ok": True,
                **cat,
                "quotaProvider": q_prov,
                "serverEpoch": self.app.server_epoch,
            }, close=is_cli)
            return

        if path == "/api/hosts/mode":
            self._send_json({"ok": True, "roles": self._build_host_modes_map()}, close=is_cli)
            return

        if path == "/api/approvals/history":
            items = self.app.store.list_approvals(
                limit=self._parse_int_param(q1("limit", "30"), 30, min_val=1, max_val=50),
                outcome=q1("outcome", "all"),
                project_id=q1("project_id"),
                task_ref=q1("task_ref") if is_cli else "",
            )
            self._send_json({"ok": True, "items": items, "total": len(items), "truncated": False}, close=is_cli)
            return

        if path == "/api/telemetry/summary":
            window_hours = self._parse_int_param(q1("window_hours", "168"), 168, min_val=1, max_val=2160)
            ignore_baseline = q1("ignore_baseline", "0") in ("1", "true", "yes")
            baseline_at = "" if ignore_baseline else str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            wm_fn = getattr(self.app, "_telemetry_db_watermark", None)
            watermark = wm_fn() if callable(wm_fn) else (0, 0, 0, 0)
            cache_key = (window_hours, baseline_at, watermark)
            now_mono = time.monotonic()
            cached_payload: dict[str, Any] | None = None
            with self.app._telemetry_summary_cache_lock:
                start_gen = getattr(self.app, "_telemetry_summary_cache_gen", 0)
                hit = self.app._telemetry_summary_cache.get(cache_key)
                if hit is not None and (now_mono - hit[0]) < self.app._telemetry_summary_cache_ttl_sec:
                    cached_payload = hit[1]
            if cached_payload is not None:
                self._send_json(cached_payload, close=is_cli)
                return
            summary = build_telemetry_summary(
                self.app.store.db_path,
                window_hours=window_hours,
                since_ts=baseline_at or None,
            )
            payload = {
                "ok": True,
                "summary": summary,
                "breakpoints": summary["breakpoints"],
                "hostReliability": summary["hostReliability"],
                "unitCost": self._unit_cost_summary(window_hours, baseline_at or None),
            }
            with self.app._telemetry_summary_cache_lock:
                if getattr(self.app, "_telemetry_summary_cache_gen", 0) == start_gen:
                    cache = self.app._telemetry_summary_cache
                    if cache_key not in cache and len(cache) >= 16:
                        cache.pop(next(iter(cache)), None)
                    cache[cache_key] = (now_mono, payload)
            self._send_json(payload, close=is_cli)
            return

        if path == "/api/telemetry/unit-cost":
            window_hours = self._parse_int_param(q1("window_hours", "168"), 168, min_val=1, max_val=2160)
            ignore_baseline = q1("ignore_baseline", "0") in ("1", "true", "yes")
            baseline_at = "" if ignore_baseline else str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            unit_cost = self._unit_cost_summary(window_hours, baseline_at or None)
            self._send_json({
                "ok": True,
                "windowHours": window_hours,
                "unitCost": unit_cost,
                "serverEpoch": self.app.server_epoch,
            }, close=is_cli)
            return

        if path == "/api/telemetry/usage":
            window_hours = self._parse_int_param(q1("window_hours", "168"), 168, min_val=1, max_val=2160)
            ignore_baseline = q1("ignore_baseline", "0") in ("1", "true", "yes")
            baseline_at = "" if ignore_baseline else str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            task_ref_q = q1("task_ref", "") or q1("taskRef", "")
            ledger = build_usage_ledger(
                self.app.store.db_path,
                window_hours=window_hours,
                task_ref=task_ref_q,
                since_ts=baseline_at or None,
            )
            self._send_json({"ok": True, "usage": ledger, "serverEpoch": self.app.server_epoch}, close=is_cli)
            return

        if path == "/api/telemetry/report":
            window_hours = self._parse_int_param(q1("window_hours", "168"), 168, min_val=1, max_val=2160)
            ignore_baseline = q1("ignore_baseline", "0") in ("1", "true", "yes")
            baseline_at = "" if ignore_baseline else str(self.app.store.get_setting("telemetry_baseline_at", "") or "")
            markdown = render_telemetry_report(
                self.app.store.db_path,
                window_hours=window_hours,
                since_ts=baseline_at or None,
            )
            self._send_json({"ok": True, "markdown": markdown}, close=is_cli)
            return

        if path == "/api/events":
            since = self._parse_int_param(q1("since", "0"), 0, min_val=0)
            pid = q1("project_id")
            if q1("stream") in ("1", "true"):
                self._handle_sse(since, pid)
                return
            events, latest, page_cursor, has_more = self.app.store.list_events_page(since=since, project_id=pid)
            if since == 0 and events:
                events = [{**ev, "replayed": True} for ev in events]
            self._send_json({
                "ok": True,
                "events": events,
                "cursor": page_cursor,
                "fellBehind": False,
                "latestSeq": latest,
                "hasMore": has_more,
                "discussionStates": self.app.store.list_discussion_states(project_id=pid),
                "serverEpoch": self.app.server_epoch,
            }, close=is_cli)
            return

        task_match = re.fullmatch(r"/api/tasks/([^/]+)", path)
        if task_match:
            detail = self._task_inspect_detail(task_match.group(1), q1("card"))
            if q1("full") in ("1", "true"):
                detail = compact_task_inspect_payload(detail, full=True)
            elif q1("compact") in ("1", "true"):
                detail = compact_task_inspect_payload(detail, full=False)
            self._send_json(detail, close=is_cli)
            return

        # Parameterized task routes: /api/tasks/<ref>/messages | conclusions
        m = re.fullmatch(r"/api/tasks/([^/]+)/(messages|conclusions)", path)
        if m:
            ref, sub = m.group(1), m.group(2)
            pid_q = q1("project_id", "")
            if sub == "messages":
                since_id = self._parse_int_param(q1("since_id", "0"), 0, min_val=0)
                limit = self._parse_int_param(q1("limit", "100"), 100, min_val=1, max_val=500)
                msgs = self.app.store.list_messages(ref, since_id=since_id, limit=limit, project_id=pid_q)
                cursor = msgs[-1]["id"] if msgs else since_id
                self._send_json({"ok": True, "messages": msgs, "cursor": cursor, "serverEpoch": self.app.server_epoch}, close=is_cli)
                return
            if sub == "conclusions":
                proj_data = self.app.store.get_task_conclusions(ref, project_id=pid_q)
                self._send_json({"ok": True, **proj_data, "serverEpoch": self.app.server_epoch}, close=is_cli)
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

    def _dispatch_post(self, path: str, body: dict[str, Any], *, is_cli: bool) -> None:
        m_memory_invalidate = re.fullmatch(r"/api/projects/([^/]+)/memory/([^/]+)/invalidate", path)
        if m_memory_invalidate:
            pid_raw = unquote(m_memory_invalidate.group(1))
            memory_id = unquote(m_memory_invalidate.group(2))
            reason = str(body.get("reason") or "manual")
            try:
                pid = _validate_memory_project_id(pid_raw)
            except ValueError as exc:
                raise StoreError("invalid_project_id", str(exc)[:200], status=400) from exc
            mem_store = self.app.memory_store
            try:
                supports_project_scope = False
                try:
                    params = inspect.signature(mem_store.invalidate_memory).parameters
                    supports_project_scope = "project_id" in params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                    )
                except (TypeError, ValueError):
                    supports_project_scope = True
                if supports_project_scope:
                    invalidated = bool(
                        mem_store.invalidate_memory(memory_id, reason=reason, project_id=pid)
                    )
                else:
                    owned = any(
                        str(item.get("memory_id") or "") == memory_id
                        for item in mem_store.list_memories(
                            pid, include_invalidated=True, limit=500
                        )
                    )
                    invalidated = (
                        bool(mem_store.invalidate_memory(memory_id, reason=reason))
                        if owned else False
                    )
            except ValueError as exc:
                raise StoreError("invalid_memory_request", str(exc)[:200], status=400) from exc
            self._send_json({
                "ok": True,
                "invalidated": invalidated,
                "memoryId": memory_id,
            }, close=is_cli)
            return

        if path == "/api/auth/pair":
            pin = str(body.get("pin") or "")
            ver = self.app.remote_access.verify_pin(pin)
            if not ver.get("ok"):
                self._send_json(
                    {
                        "ok": False,
                        "code": str(ver.get("reason") or "invalid_pin"),
                        "retryAfter": int(ver.get("retryAfter") or 0),
                    },
                    status=int(ver.get("status") or 403),
                    close=True,
                )
                return
            is_https = self._is_https_request()
            _tok, cookie_hdr = self.app.remote_access.create_session(
                self.headers.get("User-Agent") or "",
                is_https=is_https,
                replace_cookie="; ".join(self.headers.get_all("Cookie") or []),
                dedupe_user_agent=True,
            )
            self._send_json(
                {
                    "ok": True,
                    "authenticated": True,
                    **self.app.remote_access.redacted_status(),
                },
                extra_headers=[("Set-Cookie", cookie_hdr)],
                close=is_cli,
            )
            return

        if path == "/api/auth/logout":
            self.app.remote_access.revoke_session("; ".join(self.headers.get_all("Cookie") or []))
            self.app.broadcaster.notify_live_progress()
            clear_hdr = f"{REMOTE_COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
            if self._is_https_request():
                clear_hdr += "; Secure"
            self._send_json(
                {"ok": True, "authenticated": False},
                extra_headers=[("Set-Cookie", clear_hdr)],
                close=is_cli,
            )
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

        if path in (
            "/api/mcp/worker/wait",
            "/api/mcp/worker/claim",
            "/api/mcp/worker/heartbeat",
            "/api/mcp/worker/submit",
            "/api/mcp/worker/release",
            "/api/mcp/worker/fs/list",
            "/api/mcp/worker/fs/read",
            "/api/mcp/worker/fs/read-batch",
            "/api/mcp/worker/fs/edit",
            "/api/mcp/worker/verify",
        ):
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            role = str(body.get("role") or body.get("workerRole") or "kimiwork").strip().lower()
            if path == "/api/mcp/worker/wait":
                timeout_raw = body.get("timeoutSec", body.get("timeoutSeconds", body.get("timeout", 300)))
                auto_claim = _parse_optional_bool(
                    body, ("autoClaim", "auto_claim"), default=True, field_name="autoClaim",
                )
                self._teamup_is_stream = True
                payload = self.app.mcp_leases.wait_for_card(
                    role,
                    timeout_sec=timeout_raw,
                    auto_claim=auto_claim,
                )
                self._send_json(payload, close=is_cli)
                return
            if path == "/api/mcp/worker/claim":
                lease_sec = body.get("leaseSec", body.get("lease_sec", body.get("leaseSeconds", 1800)))
                payload = self.app.mcp_leases.claim_next(role, lease_sec=lease_sec)
                self._send_json(payload, close=is_cli)
                return
            dispatch_id = str(body.get("dispatchId") or body.get("dispatch_id") or "").strip()
            if path == "/api/mcp/worker/fs/list":
                payload = self.app.mcp_leases.list_workspace_files(
                    dispatch_id,
                    role=role,
                    subdir=str(body.get("subdir") or ""),
                    max_entries=body.get("maxEntries", body.get("max_entries", 200)),
                )
                self._send_json(payload, close=is_cli)
                return
            if path == "/api/mcp/worker/fs/read":
                payload = self.app.mcp_leases.read_workspace_file(
                    dispatch_id,
                    role=role,
                    path=str(body.get("path") or ""),
                    start_line=body.get("startLine", body.get("start_line", 1)),
                    end_line=body.get("endLine", body.get("end_line", 400)),
                )
                self._send_json(payload, close=is_cli)
                return
            if path == "/api/mcp/worker/fs/read-batch":
                batch_reader = getattr(self.app.mcp_leases, "read_workspace_files_batch", None)
                if not callable(batch_reader):
                    self._send_json({
                        "ok": False,
                        "code": "read_batch_not_implemented",
                        "error": "批量只读接口尚未启用",
                    }, status=501, close=is_cli)
                    return
                payload = batch_reader(dispatch_id, role=role, items=body.get("items"))
                self._send_json(payload, close=is_cli)
                return
            if path == "/api/mcp/worker/fs/edit":
                raw_path = body.get("path") if "path" in body else None
                raw_mode = body.get("mode") if "mode" in body else "replace"
                raw_target = body.get("target") if "target" in body else None
                raw_replacement = body.get("replacement") if "replacement" in body else None
                raw_content = body.get("content") if "content" in body else None
                if "expectedCount" in body:
                    raw_exp = body.get("expectedCount")
                elif "expected_count" in body:
                    raw_exp = body.get("expected_count")
                else:
                    raw_exp = 1
                extra_edit_kwargs: dict[str, Any] = {}
                if "expectedHash" in body or "expected_hash" in body:
                    extra_edit_kwargs["expected_hash"] = (
                        body.get("expectedHash") if "expectedHash" in body else body.get("expected_hash")
                    )
                if "operationId" in body or "operation_id" in body:
                    extra_edit_kwargs["operation_id"] = (
                        body.get("operationId") if "operationId" in body else body.get("operation_id")
                    )
                payload = self.app.mcp_leases.edit_workspace_file(
                    dispatch_id,
                    role=role,
                    path=raw_path,  # type: ignore[arg-type]
                    mode=raw_mode,  # type: ignore[arg-type]
                    target=raw_target,
                    replacement=raw_replacement,
                    content=raw_content,
                    expected_count=raw_exp,  # type: ignore[arg-type]
                    **extra_edit_kwargs,
                )
                self._send_json(payload, close=is_cli)
                return
            if path == "/api/mcp/worker/verify":
                payload = self.app.mcp_leases.run_workspace_verify(
                    dispatch_id,
                    role=role,
                )
                self._send_json(payload, close=is_cli)
                return
            if path == "/api/mcp/worker/heartbeat":
                extend_sec = body.get("extendSec", body.get("extend_sec", 600))
                payload = self.app.mcp_leases.heartbeat(
                    dispatch_id,
                    role=role,
                    message=str(body.get("message") or ""),
                    extend_sec=extend_sec,
                )
                self._send_json(payload, close=is_cli)
                return
            if path == "/api/mcp/worker/submit":
                passed = _parse_optional_bool(body, ("passed",), default=True, field_name="passed")
                model_arg = sanitize_mcp_model(body.get("model"))
                usage_arg = parse_mcp_usage(body.get("usage"))
                payload = self.app.mcp_leases.submit(
                    dispatch_id,
                    role=role,
                    summary=str(body.get("summary") or ""),
                    passed=passed,
                    reason=str(body.get("reason") or ""),
                    model=model_arg,
                    usage=usage_arg,
                )
                self._send_json(payload, close=is_cli)
                return
            payload = self.app.mcp_leases.release(
                dispatch_id,
                role=role,
                reason=str(body.get("reason") or ""),
            )
            self._send_json(payload, close=is_cli)
            return

        if path == "/api/ops/drain":
            status, payload, post_send = self.app._prepare_drain_request(body)
            try:
                self._send_json(payload, status=status, close=is_cli or status in (400, 409, 413))
            finally:
                if post_send is not None:
                    post_send()
            return

        if path == "/api/ops/reload-accept":
            status, payload = self.app.handle_reload_accept(body)
            self._send_json(payload, status=status, close=is_cli or status in (400, 409, 413))
            return

        if path == "/api/projects":
            proj = self.app.store.create_project(
                name=body.get("name", ""),
                workspace_path=body.get("workspace_path") or body.get("workspace") or "",
                repo_branch=body.get("repo_branch") or "main",
                project_id=body.get("project_id") or "",
                readonly_mounts=body.get("readonlyMounts") or [],
            )
            self._send_json({"ok": True, "project": proj, "scope": "workbench_project", "repositoryCheck": "at_dispatch"}, status=201, close=is_cli)
            return

        if path == "/api/projects/rename":
            proj = self.app.store.rename_project(str(body.get("project_id") or ""), str(body.get("name") or ""))
            self._send_json({"ok": True, "project": proj}, close=is_cli)
            return

        if path in ("/api/projects/delete", "/api/projects/archive", "/api/projects/unarchive"):
            raw_pid = body.get("project_id")
            if not isinstance(raw_pid, str) or not raw_pid.strip():
                raise StoreError("invalid_project_id", "project_id 必须是非空字符串", status=400)
            if path == "/api/projects/delete":
                proj = self.app.store.delete_project(raw_pid)
            elif path == "/api/projects/archive":
                proj = self.app.store.archive_project(raw_pid)
            else:
                proj = self.app.store.unarchive_project(raw_pid)
            self._send_json({"ok": True, "project": proj}, close=is_cli)
            return

        if path == "/api/projects/readonly-mounts":
            pid = str(body.get("project_id") or "")
            mounts = self.app.store.set_project_readonly_mounts(pid, body.get("readonlyMounts") or [])
            self._send_json({"ok": True, "projectId": pid, "readonlyMounts": mounts}, close=is_cli)
            return

        if path == "/api/cli/profile/import-legacy":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌访问", status=403)
            from .daemon import _find_latest_legacy_workbench_db
            legacy_db = _find_latest_legacy_workbench_db()
            imported = self.app.store.import_legacy_workbench(legacy_db) if legacy_db else {"projects": 0, "tasks": 0, "messages": 0, "models": 0}
            self._send_json({"ok": True, "source": str(legacy_db) if legacy_db else "", "imported": imported}, close=is_cli)
            return

        if path == "/api/cli/dispatch":
            if not is_cli:
                raise StoreError("cli_access_denied", "仅允许持有 CLI 会话令牌派单", status=403)
            pid = str(body.get("projectId") or "proj-default").strip() or "proj-default"
            proj = self.app.store.get_project(pid)
            self._ensure_project_active(proj, pid)
            req_id_dispatch = str(body.get("requestId") or "").strip()
            if not body.get("dryRun") and req_id_dispatch:
                existing_req = self.app.store.get_run_by_request_id(req_id_dispatch)
                if existing_req is not None:
                    if str(existing_req.get("projectId") or "") != pid:
                        raise StoreError("request_id_conflict", "request_id 已被其他项目占用", status=409)
                    detail_ex = existing_req.get("detail") or self.app.store.get_run_detail(existing_req["taskRef"])
                    detail_status_ex = str(detail_ex.get("status") or "").strip().lower()
                    if detail_status_ex == "pending_approval":
                        dispatch_state_ex = "pending_approval"
                    elif detail_status_ex in ("cancelled", "failed", "accepted"):
                        dispatch_state_ex = detail_status_ex
                    else:
                        dispatch_state_ex = "committed"
                    self._send_json({
                        "ok": True,
                        "requestId": detail_ex["startRequestId"],
                        "taskRef": detail_ex["taskRef"],
                        "state": dispatch_state_ex,
                    }, status=202 if detail_status_ex == "pending_approval" else 200, close=is_cli)
                    return
            cli_disc_ids, has_cli_source_disc = self._extract_discussion_ids(body)
            cli_disc_seq = self._extract_expected_discussion_seq(body, has_source_disc_id=has_cli_source_disc)
            if cli_disc_ids:
                self.app.store.assert_discussion_unlocked(pid, cli_disc_ids, expected_state_seq=cli_disc_seq)
            spec = body.get("spec") if isinstance(body.get("spec"), dict) else {}
            cli_artifact_type = normalize_artifact_type(
                body.get("artifactType")
                or body.get("artifact_type")
                or spec.get("artifactType")
                or spec.get("artifact_type")
                or "code"
            )
            cli_artifact_spec = (
                body.get("artifactSpec") if isinstance(body.get("artifactSpec"), dict)
                else (body.get("artifact_spec") if isinstance(body.get("artifact_spec"), dict)
                else (spec.get("artifactSpec") if isinstance(spec.get("artifactSpec"), dict)
                else (spec.get("artifact_spec") if isinstance(spec.get("artifact_spec"), dict) else {})))
            )
            cards = spec.get("cards") or body.get("cards") or []
            title = str(spec.get("title") or body.get("title") or body.get("prompt") or "新任务").strip()[:160]
            scope = str(spec.get("scope") or body.get("scope") or "").strip()
            # Support legacy `spec.participants` and single-prompt fallback
            active_roles = self._active_roles()
            allowed_explicit_roles = set(active_roles) | set(pull_worker_roles())
            default_card_paths = ["*"] if requires_git_workspace(cli_artifact_type) else []
            if not cards and isinstance(spec.get("participants"), list):
                converted = []
                for idx, p in enumerate(spec["participants"]):
                    if not isinstance(p, dict):
                        continue
                    if str(p.get("writeScope") or p.get("write_scope") or "").lower() in ("readonly", "scope:readonly"):
                        continue
                    role_name = str(p.get("role") or p.get("participant") or "").strip().lower()
                    if role_name and role_name not in allowed_explicit_roles:
                        raise StoreError("invalid_eligible_roles", f"无效或已禁用的参与角色: {role_name}", status=400)
                    p_paths = p.get("paths") or p.get("exclusivePaths") or p.get("exclusive_paths") or default_card_paths
                    converted.append({
                        "cardId": str(p.get("cardId") or (f"card-{role_name}" if role_name else f"card-{idx + 1}")),
                        "title": str(p.get("title") or p.get("taskRole") or p.get("task_role") or role_name or f"card-{idx + 1}")[:120],
                        "summary": str(p.get("summary") or p.get("prompt") or p.get("taskRole") or scope or title),
                        "paths": p_paths if isinstance(p_paths, list) else [str(p_paths)],
                        "eligibleRoles": [role_name] if role_name else list(active_roles),
                        "verifyCommands": p.get("verifyCommands") or [],
                        "verifyPythonPath": p.get("verifyPythonPath") or [],
                    })
                cards = converted
            if not cards and str(body.get("prompt") or "").strip():
                cards = [{
                    "cardId": "card-1",
                    "title": title,
                    "summary": str(body.get("prompt")).strip(),
                    "paths": list(default_card_paths),
                    "eligibleRoles": list(active_roles),
                }]
            allowed_leads = self._allowed_leads()
            explicit_lead = body.get("leadRole") or spec.get("leadRole")
            if explicit_lead is not None and str(explicit_lead).strip():
                lead = str(explicit_lead).strip().lower()
                if lead not in allowed_leads:
                    raise StoreError("invalid_controller", f"无效或已禁用的主控角色: {lead}", status=400)
            else:
                if not allowed_leads:
                    raise StoreError("no_enabled_lead_controller", "当前无启用的主控角色", status=400)
                stored_ctrl = str(self.app.store.get_setting("control_role", "codex") or "codex").strip().lower()
                lead = stored_ctrl if stored_ctrl in allowed_leads else allowed_leads[0]
            approval_mode = str(body.get("approvalMode") or self.app.store.get_setting("approval_policy", "auto")).lower()
            base_commit = str(spec.get("baseCommit") or body.get("baseCommit") or "").strip()
            if not base_commit and requires_git_workspace(cli_artifact_type):
                ws_head_path = Path(str(proj.get("workspace_path") or ""))
                if ws_head_path.is_dir():
                    try:
                        base_commit = self.app.runtime.resolve_head_commit(ws_head_path)
                    except RuntimeError as exc:
                        raise StoreError("invalid_workspace_repo", f"项目目录不是有效的 Git 仓库: {proj['workspace_path']}", status=400) from exc
            allow_partial = bool(
                spec["allowPartialAcceptance"]
                if "allowPartialAcceptance" in spec
                else spec.get("allowPartial", True)
            )
            top_models = spec.get("modelOverrides") or body.get("modelOverrides") or {}
            top_efforts = spec.get("effortOverrides") or body.get("effortOverrides") or {}

            top_kind = str(body.get("taskKind") or "").strip().lower()
            spec_kind = str(spec.get("taskKind") or "").strip().lower()
            raw_spec_bo = spec.get("bakeoff")
            spec_bo_enabled = isinstance(raw_spec_bo, dict) and raw_spec_bo.get("enabled") is True
            spec_bo_disabled = isinstance(raw_spec_bo, dict) and raw_spec_bo.get("enabled") is False
            if top_kind and spec_kind and top_kind != spec_kind:
                raise StoreError("conflicting_task_kind", f"顶层与嵌套 taskKind 冲突: {top_kind} != {spec_kind}", status=400)
            eff_kind = top_kind or spec_kind
            if (eff_kind == "bakeoff" and spec_bo_disabled) or (eff_kind and eff_kind != "bakeoff" and spec_bo_enabled):
                raise StoreError("conflicting_task_kind", "taskKind 与 spec.bakeoff.enabled 存在冲突", status=400)
            is_cli_bakeoff = (eff_kind == "bakeoff") or spec_bo_enabled
            effective_spec = dict(spec)
            effective_spec["artifactType"] = cli_artifact_type
            if cli_artifact_spec:
                effective_spec["artifactSpec"] = cli_artifact_spec
            has_top_dec = "decisions" in body and body.get("decisions") is not None
            has_spec_dec = "decisions" in spec and spec.get("decisions") is not None
            if has_top_dec and not isinstance(body.get("decisions"), list):
                raise StoreError("invalid_decisions", "decisions 必须为数组", status=400)
            if has_spec_dec and not isinstance(spec.get("decisions"), list):
                raise StoreError("invalid_decisions", "spec.decisions 必须为数组", status=400)
            if has_top_dec and has_spec_dec:
                if body.get("decisions") != spec.get("decisions"):
                    raise StoreError("conflicting_decisions", "顶层 decisions 与 spec.decisions 声明不一致，请仅在一处声明或保持一致", status=400)
                effective_spec["decisions"] = list(body.get("decisions") or [])
            elif has_top_dec:
                effective_spec["decisions"] = list(body.get("decisions") or [])
            elif has_spec_dec:
                effective_spec["decisions"] = list(spec.get("decisions") or [])
            if is_cli_bakeoff:
                effective_spec["taskKind"] = "bakeoff"
            elif eff_kind:
                effective_spec["taskKind"] = eff_kind

            raw_notify = body.get("notify") if ("notify" in body and body.get("notify") is not None) else spec.get("notify")
            effective_spec.pop("notify", None)
            try:
                notify_cfg = validate_notify_config(raw_notify)
            except ValueError as exc:
                raise StoreError("invalid_notify_config", f"通知配置无效: {exc}", status=400) from exc

            norm = self.app.store._validate_dag_and_paths(
                cards,
                is_bakeoff=is_cli_bakeoff,
                bakeoff_lead_role=lead,
                allow_empty_paths=(not requires_git_workspace(cli_artifact_type) and not is_cli_bakeoff),
                allow_overlapping_paths=(cli_artifact_type in ("consult", "research") and not is_cli_bakeoff),
            )

            preflight_warnings: list[Any] = []
            preflight_blockers: list[Any] = []
            hard_preflight_blockers: list[Any] = []
            from . import docker_verify as _docker_verify_mod
            from . import mcp_bridge as _mcp_bridge_mod
            is_code_artifact = requires_git_workspace(cli_artifact_type)
            preflight_fn = getattr(_mcp_bridge_mod, "preflight_remote_card", None)
            raw_ws_path = str(proj.get("workspace_path") or "")
            ws_repo_path = Path(raw_ws_path) if raw_ws_path else Path()
            ws_dir_exists = bool(raw_ws_path) and ws_repo_path.is_dir()
            ws_missing_code = bool(is_code_artifact and not ws_dir_exists)
            if ws_missing_code:
                for c_item in norm:
                    ws_b = {
                        "code": "workspace_missing",
                        "cardId": str(c_item.get("cardId") or ""),
                        "message": f"项目工作区目录不存在，禁止派发代码任务: {raw_ws_path}",
                    }
                    preflight_blockers.append(ws_b)
                    hard_preflight_blockers.append(dict(ws_b))
            if callable(preflight_fn) and raw_ws_path and (ws_dir_exists or ws_missing_code):
                shared_verify_checker = getattr(
                    getattr(self.app, "mcp_bridge", None),
                    "_check_isolated_verify_ready",
                    None,
                )
                if not callable(shared_verify_checker):
                    shared_verify_checker = getattr(
                        getattr(self.app, "mcp_leases", None),
                        "_check_isolated_verify_ready",
                        None,
                    )
                fallback_verify_checker = getattr(
                    _docker_verify_mod,
                    "probe_docker_verify_for_commands",
                    None,
                )
                base_verify_checker = (
                    shared_verify_checker if callable(shared_verify_checker)
                    else fallback_verify_checker if callable(fallback_verify_checker)
                    else None
                )
                verify_check_cache: dict[tuple[str, ...], tuple[bool, str]] = {}

                def cached_verify_checker(commands: Any = None) -> tuple[bool, str]:
                    try:
                        cache_key = tuple(_docker_verify_mod.required_docker_verify_images(commands))
                    except Exception:
                        cache_key = tuple(repr(c) for c in (commands or ()))
                    if cache_key not in verify_check_cache:
                        verify_check_cache[cache_key] = _docker_verify_mod.call_isolated_verify_checker(
                            base_verify_checker, commands,
                        )
                    return verify_check_cache[cache_key]

                try:
                    pf_param_names = set(inspect.signature(preflight_fn).parameters)
                except (TypeError, ValueError):
                    pf_param_names = set()
                supports_check_when_empty = "check_verify_when_empty" in pf_param_names

                for c_item in norm:
                    c_roles = [
                        str(r).strip().lower()
                        for r in (c_item.get("eligibleRoles") or [])
                        if str(r).strip()
                    ]
                    if "geminiweb" not in c_roles:
                        continue
                    raw_paths = list(c_item.get("paths") or [])
                    raw_verify_cmds = list(c_item.get("verifyCommands") or [])
                    eff_verify_checker = (
                        cached_verify_checker
                        if (is_code_artifact and base_verify_checker is not None)
                        else None
                    )
                    extra_pf_kwargs: dict[str, Any] = {}
                    if supports_check_when_empty:
                        extra_pf_kwargs["check_verify_when_empty"] = is_code_artifact
                    pf_res = preflight_fn(
                        ws_repo_path,
                        role="geminiweb",
                        paths=[] if ws_missing_code else raw_paths,
                        verify_commands=raw_verify_cmds,
                        verify_checker=eff_verify_checker,
                        **extra_pf_kwargs,
                    )
                    if not isinstance(pf_res, dict):
                        continue
                    c_warns = pf_res.get("warnings") or []
                    raw_c_blocks = list(pf_res.get("blockers") or []) if isinstance(pf_res.get("blockers"), list) else []
                    if (
                        is_code_artifact
                        and not raw_verify_cmds
                        and eff_verify_checker is not None
                        and not supports_check_when_empty
                    ):
                        chk_ok, chk_reason = _docker_verify_mod.call_isolated_verify_checker(
                            eff_verify_checker, raw_verify_cmds,
                        )
                        if not chk_ok:
                            raw_c_blocks.append({
                                "code": "isolated_verify_unavailable",
                                "images": list(_docker_verify_mod.required_docker_verify_images(raw_verify_cmds)),
                                "message": chk_reason or "隔离验证镜像不可用",
                            })
                    if isinstance(c_warns, list):
                        preflight_warnings.extend(c_warns)
                    if raw_c_blocks:
                        c_blocks: list[dict[str, Any]] = []
                        for b_item in raw_c_blocks:
                            b_enr = dict(b_item) if isinstance(b_item, dict) else {"code": str(b_item or "")}
                            b_enr["cardId"] = str(c_item.get("cardId") or "")
                            c_blocks.append(b_enr)
                        preflight_blockers.extend(c_blocks)
                        if set(c_roles) == {"geminiweb"}:
                            hard_codes = {
                                "ambiguous_redaction_denied",
                                "sensitive_path_denied",
                                "symlink_path_denied",
                                "binary_file_denied",
                                "file_too_large",
                            }
                            if is_code_artifact:
                                hard_codes.update((
                                    "git_verify_image_unavailable",
                                    "verify_image_unavailable",
                                    "docker_verify_unavailable",
                                    "invalid_verify_image",
                                    "isolated_verify_unavailable",
                                ))
                            for b_enr in c_blocks:
                                if b_enr.get("code") in hard_codes:
                                    hard_preflight_blockers.append(b_enr)

            dispatch_warnings = _detect_readonly_code_mismatch_warnings(cli_artifact_type, title, scope, norm)
            if body.get("dryRun"):
                self.app.store._normalize_spec_decisions(
                    effective_spec.get("decisions"),
                    valid_card_ids={str(c["cardId"]) for c in norm},
                )
                dry_payload: dict[str, Any] = {
                    "ok": True,
                    "dryRun": True,
                    "projectId": pid,
                    "baseCommit": base_commit,
                    "artifactType": cli_artifact_type,
                    "title": title,
                    "cardCount": len(norm),
                    "cards": norm,
                }
                if dispatch_warnings:
                    dry_payload["warnings"] = dispatch_warnings
                if preflight_warnings:
                    dry_payload["preflightWarnings"] = preflight_warnings
                if preflight_blockers:
                    dry_payload["preflightBlockers"] = preflight_blockers
                self._send_json(dry_payload, close=is_cli)
                return

            if hard_preflight_blockers:
                seen_hard_codes = {
                    str(b.get("code") or "") for b in hard_preflight_blockers if isinstance(b, dict)
                }
                msg_parts: list[str] = []
                if "workspace_missing" in seen_hard_codes:
                    msg_parts.append("项目工作区目录缺失（workspace_missing）")
                if seen_hard_codes & {
                    "git_verify_image_unavailable",
                    "verify_image_unavailable",
                    "docker_verify_unavailable",
                    "invalid_verify_image",
                    "isolated_verify_unavailable",
                }:
                    msg_parts.append("隔离验证镜像不可用或 Docker 隔离验测运行时就绪检查未通过")
                if seen_hard_codes & {"sensitive_path_denied", "ambiguous_redaction_denied"}:
                    msg_parts.append("包含敏感路径或脱敏拦截项")
                if seen_hard_codes & {
                    "symlink_path_denied",
                    "binary_file_denied",
                    "file_too_large",
                    "path_outside_workspace",
                    "invalid_workspace_path",
                }:
                    msg_parts.append("包含符号链接、二进制或超大文件等文件限制拦截项")
                if not msg_parts:
                    msg_parts.append("存在工作卡预检阻断项")
                err_code = "workspace_missing" if "workspace_missing" in seen_hard_codes else "remote_preflight_blocked"
                err_prefix = (
                    "任务预检未通过："
                    if all(isinstance(b, dict) and b.get("code") == "workspace_missing" for b in hard_preflight_blockers)
                    else "远程工作卡预检未通过："
                )
                raise StoreError(
                    err_code,
                    err_prefix + "；".join(msg_parts),
                    status=400,
                    details={"preflightBlockers": hard_preflight_blockers},
                )

            detail = self.app.store.create_run(
                project_id=pid,
                title=title,
                scope=scope,
                lead_role=lead,
                base_commit=base_commit,
                cards=cards,
                request_id=str(body.get("requestId") or ""),
                artifact_type=cli_artifact_type,
                artifact_spec=cli_artifact_spec,
                approval_mode=approval_mode,
                allow_partial=allow_partial,
                spec=effective_spec,
                model_overrides=top_models if isinstance(top_models, dict) else None,
                effort_overrides=top_efforts if isinstance(top_efforts, dict) else None,
                discussion_ids=cli_disc_ids,
                expected_discussion_seq=cli_disc_seq,
                notify_config=notify_cfg,
            )
            self.app.scheduler.wake()
            detail_status = str(detail.get("status") or "").strip().lower()
            if detail_status == "pending_approval":
                dispatch_state = "pending_approval"
            elif detail_status in ("cancelled", "failed", "accepted"):
                dispatch_state = detail_status
            else:
                dispatch_state = "committed"
            committed_payload: dict[str, Any] = {
                "ok": True,
                "requestId": detail["startRequestId"],
                "taskRef": detail["taskRef"],
                "state": dispatch_state,
            }
            if dispatch_warnings:
                committed_payload["warnings"] = dispatch_warnings
            if preflight_warnings:
                committed_payload["preflightWarnings"] = preflight_warnings
            if preflight_blockers:
                committed_payload["preflightBlockers"] = preflight_blockers
            self._send_json(committed_payload, status=202 if detail_status == "pending_approval" else 200, close=is_cli)
            return

        if path == "/api/lead/discuss":
            self._handle_lead_discuss(body, is_cli=is_cli, stream=False)
            return

        if path == "/api/lead/discuss/stream":
            self._handle_lead_discuss(body, is_cli=is_cli, stream=True)
            return

        if path == "/api/lead/blueprint":
            self._handle_lead_blueprint(body, is_cli=is_cli)
            return

        if path == "/api/lead/blueprint/revise":
            self._handle_lead_blueprint_revise(body, is_cli=is_cli)
            return

        if path == "/api/lead/bakeoff-summary":
            self._handle_bakeoff_summary(body, is_cli=is_cli)
            return

        if path == "/api/drafts/propose":
            pid = str(body.get("projectId") or "proj-default").strip() or "proj-default"
            proj = self.app.store.get_project(pid)
            self._ensure_project_active(proj, pid)

            disc_ids, has_source_disc = self._extract_discussion_ids(body)
            disc_seq = self._extract_expected_discussion_seq(body, has_source_disc_id=has_source_disc)
            if disc_ids:
                self.app.store.assert_discussion_unlocked(pid, disc_ids, expected_state_seq=disc_seq)

            bp_id_present, raw_bp_id = _pick_alias(body, "blueprintId", "blueprint_id", code="invalid_blueprint_id")
            if bp_id_present and not isinstance(raw_bp_id, str):
                raise StoreError("invalid_blueprint_id", "blueprintId 必须是字符串", status=400)
            has_blueprint = bool(bp_id_present and raw_bp_id.strip() != "")
            blueprint_ref: dict[str, Any] | None = None
            bp_model_overrides: dict[str, str] | None = None
            bp_effort_overrides: dict[str, str] | None = None
            run_spec: dict[str, Any] | None = None
            task_kind = str(body.get("taskKind") or "").strip().lower()
            req_id_str = str(body.get("request_id") or "").strip()

            # Check idempotent request_id replay BEFORE revision/HEAD checks
            if req_id_str:
                existing_req = self.app.store.get_run_by_request_id(req_id_str)
                if existing_req is not None:
                    if str(existing_req["projectId"]) != pid:
                        raise StoreError("request_id_conflict", "request_id 已被其他项目占用", status=409)
                    if has_blueprint:
                        bp_id_chk = raw_bp_id.strip()
                        has_exp_chk, raw_exp_chk = _pick_alias(body, "expectedRevision", "expected_revision", code="invalid_blueprint_revision")
                        raw_rev_chk = body.get("revision")
                        if has_exp_chk and type(raw_exp_chk) is not int:
                            raise StoreError("invalid_blueprint_revision", "expectedRevision 必须是整数", status=400)
                        if raw_rev_chk is not None and type(raw_rev_chk) is not int:
                            raise StoreError("invalid_blueprint_revision", "revision 必须是整数", status=400)
                        if has_exp_chk and raw_rev_chk is not None and raw_exp_chk != raw_rev_chk:
                            raise StoreError("invalid_blueprint_revision", "蓝图版本号参数冲突", status=400)
                        exp_chk = raw_exp_chk if has_exp_chk else raw_rev_chk
                        _, raw_dig_chk = _pick_alias(body, "blueprintDigest", "blueprint_digest", code="invalid_blueprint_digest")
                        dig_chk = raw_dig_chk.strip().lower() if isinstance(raw_dig_chk, str) else ""
                        ex_spec = existing_req.get("spec") if isinstance(existing_req.get("spec"), dict) else {}
                        if (
                            str(ex_spec.get("blueprintId") or "") != bp_id_chk
                            or ex_spec.get("blueprintRevision") != exp_chk
                            or str(ex_spec.get("blueprintDigest") or "").lower() != dig_chk
                        ):
                            raise StoreError("request_id_conflict", "request_id 对应的蓝图版本不一致", status=409)
                    detail_ex = existing_req["detail"]
                    self._send_json({
                        "ok": True,
                        "requestId": detail_ex["startRequestId"],
                        "taskId": detail_ex["taskRef"],
                        "taskRef": detail_ex["taskRef"],
                        "state": detail_ex["startState"],
                    }, close=is_cli)
                    return

            inflight_token: object | None = None
            if req_id_str:
                inflight_token = object()
                with self.app._inflight_propose_lock:
                    self.app._inflight_propose.setdefault(req_id_str, set()).add(inflight_token)
            try:
                self._propose_draft_body(
                    body,
                    pid=pid,
                    proj=proj,
                    disc_ids=disc_ids,
                    disc_seq=disc_seq,
                    has_blueprint=has_blueprint,
                    raw_bp_id=raw_bp_id,
                    task_kind=task_kind,
                    req_id_str=req_id_str,
                    is_cli=is_cli,
                )
            finally:
                if req_id_str and inflight_token is not None:
                    with self.app._inflight_propose_lock:
                        tokens = self.app._inflight_propose.get(req_id_str)
                        if tokens is not None:
                            tokens.discard(inflight_token)
                            if not tokens:
                                self.app._inflight_propose.pop(req_id_str, None)
            return

        if path == "/api/ops/credential-dialog":
            with self.app._drain_reload_lock:
                if self.app.scheduler.is_draining() or self.app._upgrade_state == "reloading":
                    self._send_json(
                        {
                            "ok": False,
                            "code": "daemon_draining",
                            "error": "守护进程正在排空换版，暂不接受新的凭据续期",
                        },
                        status=409,
                        close=is_cli,
                    )
                    return
                self.app._kimi_admitted_ops += 1
            try:
                pool = None
                rejected_401_digest: str | None = None
                if (
                    isinstance(body, dict)
                    and str(body.get("role") or "").strip().lower() == "kimicode"
                    and body.get("mode", "renew") == "renew"
                    and isinstance(body.get("poolId"), str)
                ):
                    try:
                        peek_snap_fn = getattr(self.app.quota_bridge, "peek_cached_quota_snapshot", None)
                        if callable(peek_snap_fn):
                            snap, snap_meta = peek_snap_fn()
                        else:
                            peek_fn = getattr(self.app.quota_bridge, "peek_cached_quota_pools", None)
                            snap = peek_fn() if callable(peek_fn) else self.app.quota_bridge.get_quota_pools(force_refresh=False)
                            snap_meta = {}
                        cache_meta = snap.get("cache") if isinstance(snap, dict) and isinstance(snap.get("cache"), dict) else {}
                        if not cache_meta.get("stale"):
                            pools = snap.get("pools") if isinstance(snap, dict) else None
                            candidate = pools.get(body.get("poolId")) if isinstance(pools, dict) else None
                            if isinstance(candidate, dict):
                                pool = candidate
                                raw_digest = snap_meta.get("kimi_401_digest") if isinstance(snap_meta, dict) else None
                                if isinstance(raw_digest, str):
                                    rejected_401_digest = raw_digest
                    except Exception:
                        pool = None
                        rejected_401_digest = None
                status, payload = self.app.kimi_renewal.handle_post(
                    body,
                    current_pool=pool,
                    rejected_401_digest=rejected_401_digest,
                )
                self._send_json(payload, status=status, close=is_cli or status in (400, 413))
                return
            finally:
                with self.app._drain_reload_lock:
                    self.app._kimi_admitted_ops -= 1

        if path == "/api/quota-pools/refresh":
            roles = body.get("roles") if isinstance(body.get("roles"), list) else None
            # Keep full pool map in response so excluding kimicode from auto-renew never removes the Kimi card from UI.
            read_meta_fn = getattr(self.app.quota_bridge, "get_quota_pools_with_meta", None)
            if callable(read_meta_fn):
                data, refresh_meta = read_meta_fn(force_refresh=True)
            else:
                data = self.app.quota_bridge.get_quota_pools(force_refresh=True)
                refresh_meta = {}
            superseded = bool(isinstance(refresh_meta, dict) and refresh_meta.get("superseded"))
            include_kimi = (roles is None) or ("kimicode" in {str(r).strip().lower() for r in roles})
            obs_check = None
            obs_guard = None
            obs_gen = refresh_meta.get("cache_gen") if isinstance(refresh_meta, dict) else None
            obs_seq = refresh_meta.get("published_seq") if isinstance(refresh_meta, dict) else None
            is_curr_fn = getattr(self.app.quota_bridge, "is_quota_observation_current", None)
            guard_fn = getattr(self.app.quota_bridge, "quota_observation_guard", None)
            if callable(is_curr_fn) and isinstance(obs_gen, int) and isinstance(obs_seq, int):
                obs_check = lambda g=obs_gen, s=obs_seq: bool(is_curr_fn(g, s))
            if callable(guard_fn) and isinstance(obs_gen, int) and isinstance(obs_seq, int):
                obs_guard = lambda g=obs_gen, s=obs_seq: guard_fn(g, s)
            if not superseded and include_kimi:
                maybe_auto = getattr(self.app.kimi_renewal, "maybe_auto_renew", None)
                if callable(maybe_auto):
                    drain_lock = getattr(self.app, "_drain_reload_lock", None)
                    admitted_kimi = False
                    if drain_lock is not None:
                        with drain_lock:
                            if not (
                                self.app.scheduler.is_draining()
                                or self.app._upgrade_state == "reloading"
                            ):
                                self.app._kimi_admitted_ops += 1
                                admitted_kimi = True
                    else:
                        admitted_kimi = True
                    if admitted_kimi:
                        try:
                            raw_digest = refresh_meta.get("kimi_401_digest") if isinstance(refresh_meta, dict) else None
                            renewal = maybe_auto(
                                data,
                                rejected_401_digest=raw_digest if isinstance(raw_digest, str) else None,
                                observation_current=obs_check,
                                observation_guard=obs_guard,
                            )
                            if renewal:
                                data["kimiRenewal"] = renewal
                        finally:
                            if drain_lock is not None:
                                with drain_lock:
                                    self.app._kimi_admitted_ops -= 1
            if callable(obs_check) and not obs_check():
                peek_fn = getattr(self.app.quota_bridge, "peek_cached_quota_pools", None)
                newer = peek_fn() if callable(peek_fn) else None
                if isinstance(newer, dict) and newer.get("pools"):
                    data = newer
            data["serverEpoch"] = self.app.server_epoch
            self._send_json(data, close=is_cli)
            return

        if path == "/api/models/default":
            role = str(body.get("role") or "").strip().lower()
            valid_roles = get_registry().valid_roles(include_disabled=False)
            if role not in valid_roles:
                raise StoreError("invalid_role", f"不支持的角色: {role}")
            defaults = self.app.store.get_setting("model_defaults", {}) or {}
            model = body.get("model") if "model" in body else body.get("modelId")
            effort = body.get("effort")
            defaults[role] = {"model": model, "effort": effort}
            self.app.store.set_setting("model_defaults", defaults)
            data = self.app.quota_bridge.get_models(force_refresh=False, defaults=defaults)
            self._send_json({"ok": True, "role": role, "modelId": model, "selectedEffort": effort, "roles": data["roles"]}, close=is_cli)
            return

        if path == "/api/hosts/reload":
            reload_registry()
            if not getattr(self.app.scheduler, "_custom_clis", False):
                self.app.scheduler.refresh_clis()
            if hasattr(self.app.quota_bridge, "invalidate_cache"):
                self.app.quota_bridge.invalidate_cache()
            self.app.scheduler.wake()
            clis = self.app.scheduler.clis()
            try:
                rel_7d = self.app.store.role_recent_reliability(window_days=7, use_cache=False)
            except Exception:
                rel_7d = {}
            cat = get_registry().hosts_catalog(clis=clis, reliability=rel_7d)
            q_prov = self.app.quota_bridge.provider_status() if hasattr(self.app.quota_bridge, "provider_status") else {"name": "none", "available": False, "degraded": True}
            self._send_json({
                "ok": True,
                **cat,
                "quotaProvider": q_prov,
                "serverEpoch": self.app.server_epoch,
            }, close=is_cli)
            return

        if path == "/api/telemetry/baseline":
            action = str(body.get("action") or "").strip().lower()
            inv = getattr(self.app, "invalidate_telemetry_summary_cache", None)
            if action == "reset":
                ts = datetime.now(timezone.utc).isoformat()
                self.app.store.set_setting("telemetry_baseline_at", ts)
                if callable(inv):
                    inv()
                else:
                    with self.app._telemetry_summary_cache_lock:
                        self.app._telemetry_summary_cache.clear()
                self._send_json({"ok": True, "baselineAt": ts}, close=is_cli)
                return
            if action == "clear":
                self.app.store.set_setting("telemetry_baseline_at", "")
                if callable(inv):
                    inv()
                else:
                    with self.app._telemetry_summary_cache_lock:
                        self.app._telemetry_summary_cache.clear()
                self._send_json({"ok": True, "baselineAt": None}, close=is_cli)
                return
            raise StoreError("invalid_baseline_action", "仅支持 reset 或 clear", status=400)

        if path == "/api/hosts/mode":
            role = str(body.get("role") or "").strip().lower()
            mode = str(body.get("mode") or "cli").strip().lower()
            valid_roles = self._active_roles()
            if role not in valid_roles or mode not in ("cli", "desktop"):
                raise StoreError("invalid_host_mode", "无效的角色或模式")
            if mode == "desktop":
                raise StoreError(
                    "desktop_mode_unsupported",
                    f"v{VERSION} 统一使用 CLI 引擎，暂不支持切换为桌面端执行模式",
                    status=400,
                )
            modes = self.app.store.get_setting("host_modes", {}) or {}
            modes[role] = mode
            self.app.store.set_setting("host_modes", modes)
            self._send_json({"ok": True, "role": role, "mode": mode, "roles": self._build_host_modes_map()}, close=is_cli)
            return

        if path == "/api/policy/request":
            target = str(body.get("target_policy") or "auto").strip().lower()
            if target == "default":
                target = "auto"
            if target not in ("auto", "strict", "turbo"):
                raise StoreError("invalid_policy", f"无效的审批策略: {target}")
            self.app.store.set_setting("approval_policy", target)
            req_id = f"adminreq-{uuid.uuid4().hex}"
            self.app.store.record_admin_approval(
                request_id=req_id,
                kind="policy",
                title=f"审批策略切换为 {target}",
                summary=str(body.get("reason") or f"策略切换: {target}"),
                payload={"targetPolicy": target},
            )
            self._send_json({
                "ok": True,
                "requestId": req_id,
                "state": "applied",
                "applied": True,
                "status": "applied",
                "targetPolicy": target,
                "target_policy": target,
                "requiresHighIl": False,
            }, close=is_cli)
            return

        if path == "/api/lead/controller/request":
            target = str(body.get("target_role") or "codex").strip().lower()
            allowed_leads = self._allowed_leads()
            if target not in allowed_leads:
                raise StoreError("invalid_controller", f"无效或已禁用的主控角色: {target}")
            self.app.store.set_setting("control_role", target)
            req_id = f"adminreq-{uuid.uuid4().hex}"
            self.app.store.record_admin_approval(
                request_id=req_id,
                kind="controller",
                title=f"主控切换为 {target}",
                summary=f"唯一主控端切换为 {target}",
                payload={"targetRole": target},
            )
            self._send_json({"ok": True, "requestId": req_id, "state": "applied", "applied": True, "requiresHighIl": False}, close=is_cli)
            return

        if path == "/api/reviews/run":
            task_ref = str(body.get("task_ref") or body.get("taskRef") or "").strip()
            if not task_ref:
                raise StoreError("task_ref_required", "缺少 task_ref", status=400)
            mode = str(body.get("mode") or "committee").strip().lower()
            if mode not in ("committee", "advisor"):
                raise StoreError("invalid_review_mode", f"不支持的审查模式: {mode}", status=400)
            review_res = self.app.scheduler.run_review_for_task(
                task_ref,
                mode=mode,
                triggered_by="cli" if is_cli else "manual",
            )
            self._send_json({
                "ok": True,
                **review_res,
                "review": review_res,
            }, close=is_cli)
            return

        if path == "/api/reviews/rework":
            task_ref = str(body.get("task_ref") or body.get("taskRef") or "").strip()
            if not task_ref:
                raise StoreError("task_ref_required", "缺少 task_ref", status=400)
            exp_review_id = str(body.get("expected_review_id") or body.get("expectedReviewId") or "").strip()
            exp_fp = str(
                body.get("expected_diff_fingerprint")
                or body.get("expectedDiffFingerprint")
                or body.get("expected_review_fingerprint")
                or body.get("expectedReviewFingerprint")
                or ""
            ).strip()
            has_snake_cids = "card_ids" in body
            has_camel_cids = "cardIds" in body
            req_cids: list[str] | None = None
            if has_snake_cids or has_camel_cids:
                if has_snake_cids and has_camel_cids and body.get("card_ids") != body.get("cardIds"):
                    raise StoreError("invalid_card_ids", "card_ids 与 cardIds 参数不一致", status=400)
                raw_cids = body.get("card_ids") if has_snake_cids else body.get("cardIds")
                if not isinstance(raw_cids, list) or len(raw_cids) == 0:
                    raise StoreError("invalid_card_ids", "card_ids 必须为非空字符串数组", status=400)
                parsed_cids: list[str] = []
                for item in raw_cids:
                    if not isinstance(item, str) or not item.strip():
                        raise StoreError("invalid_card_ids", "card_ids 中的每一项都必须为非空字符串", status=400)
                    cid_s = item.strip()
                    if cid_s not in parsed_cids:
                        parsed_cids.append(cid_s)
                req_cids = parsed_cids
            exclude_prev = (body.get("exclude_previous_role") is True) or (body.get("excludePreviousRole") is True)
            rework_dispatch_id = _idempotency_token(
                body, "expected_dispatch_id", "expectedDispatchId", "dispatch_id", "dispatchId"
            )
            rework_client_request_id = _idempotency_token(body, "clientRequestId", "client_request_id")
            rework_fp = self.app.build_idempotency_fingerprint(
                action="rework",
                task_ref=task_ref,
                card_id=",".join(sorted(req_cids)) if req_cids else _idempotency_token(body, "card_id", "cardId"),
                expected_dispatch_id=rework_dispatch_id,
                client_request_id=rework_client_request_id,
                extra={
                    "project_id": _idempotency_token(body, "project_id", "projectId"),
                    "expected_review_id": exp_review_id,
                    "expected_diff_fingerprint": exp_fp,
                    "exclude_previous_role": exclude_prev,
                },
            )

            def _do_rework() -> tuple[int, dict[str, Any]]:
                updated, pids, cancelled_ids, reworked = self.app.store.rework_cards_from_review(
                    task_ref,
                    requested_card_ids=req_cids,
                    expected_review_id=exp_review_id,
                    expected_review_fingerprint=exp_fp,
                    require_review_identity=True,
                    exclude_previous_role=exclude_prev,
                    drain_orphan=drain_orphaned_dispatch_process,
                )
                self.app.scheduler.mark_cancelled(cancelled_ids)
                ok_drained, _ = self.app.store.drain_dispatches(
                    cancelled_ids,
                    drain_orphan=drain_orphaned_dispatch_process,
                )
                if not ok_drained:
                    return 409, {
                        "ok": False,
                        "code": "orphan_process_drain_unverified",
                        "message": "旧执行进程组排空尚未核实，已阻断返工派发，请先确认旧进程已退出。",
                    }
                self.app.scheduler.wake()
                return 200, {
                    "ok": True,
                    "taskRef": updated["taskRef"],
                    "reworkedCards": reworked,
                    "state": updated["status"],
                    "task": updated,
                }

            has_rework_token = bool(
                rework_client_request_id or rework_dispatch_id or (exp_review_id and exp_fp)
            )
            if has_rework_token:
                rework_status, rework_payload, _ = self.app.execute_idempotent_write(rework_fp, _do_rework)
            else:
                rework_status, rework_payload = _do_rework()
            self._send_json(rework_payload, status=rework_status, close=is_cli)
            return

        if path == "/api/telemetry/event":
            try:
                event_id = record_telemetry_event(self.app.store.db_path, body)
            except ValueError as exc:
                raise StoreError("invalid_telemetry_event", str(exc)[:200]) from exc
            inv = getattr(self.app, "invalidate_telemetry_summary_cache", None)
            if callable(inv):
                inv()
            self._send_json({"ok": True, "id": event_id}, close=is_cli)
            return

        # Parameterized task POSTs
        m_manage = re.fullmatch(r"/api/tasks/([^/]+)/manage", path)
        if m_manage:
            ref = m_manage.group(1)
            action = str(body.get("action") or "").strip().lower()
            if is_cli and action in ("delete", "move"):
                raise StoreError("cli_access_denied", "CLI 不允许执行删除/移动操作", status=403)
            if action == "cancel":
                cancel_dispatch_id = _idempotency_token(
                    body, "expected_dispatch_id", "expectedDispatchId", "dispatch_id", "dispatchId"
                )
                cancel_client_request_id = _idempotency_token(body, "clientRequestId", "client_request_id")
                cancel_fp = self.app.build_idempotency_fingerprint(
                    action="cancel",
                    task_ref=ref,
                    card_id=_idempotency_token(body, "card_id", "cardId"),
                    expected_dispatch_id=cancel_dispatch_id,
                    client_request_id=cancel_client_request_id,
                    extra={"project_id": _idempotency_token(body, "project_id", "projectId")},
                )

                def _do_cancel() -> tuple[int, dict[str, Any]]:
                    detail, pids, cancelled_ids = self.app.store.cancel_run(
                        ref,
                        runtime=self.app.runtime,
                        reason=str(body.get("reason") or "task_cancelled"),
                        prune=False,
                    )
                    self.app.scheduler.mark_cancelled(cancelled_ids)
                    self.app.store.drain_dispatches(
                        cancelled_ids,
                        drain_orphan=drain_orphaned_dispatch_process,
                    )
                    self.app.store.prune_terminal_worktrees(self.app.runtime, detail["taskRef"])
                    resp = {"ok": True, "state": "cancelled", "taskRef": detail["taskRef"]}
                    if ref.startswith("start-"):
                        resp["requestId"] = ref
                    return 200, resp

                if cancel_client_request_id or cancel_dispatch_id:
                    cancel_status, cancel_payload, _ = self.app.execute_idempotent_write(cancel_fp, _do_cancel)
                else:
                    cancel_status, cancel_payload = _do_cancel()
                self._send_json(cancel_payload, status=cancel_status, close=is_cli)
                return
            if action == "approve":
                detail = self.app.store.approve_run(ref)
                self.app.scheduler.wake()
                self._send_json({"ok": True, "state": detail["status"], "taskRef": detail["taskRef"]}, close=is_cli)
                return
            if action == "retry_card":
                cid = str(body.get("card_id") or body.get("cardId") or "")
                retry_dispatch_id = _idempotency_token(
                    body, "expected_dispatch_id", "expectedDispatchId", "dispatch_id", "dispatchId"
                )
                retry_client_request_id = _idempotency_token(body, "clientRequestId", "client_request_id")
                retry_fp = self.app.build_idempotency_fingerprint(
                    action="retry",
                    task_ref=ref,
                    card_id=cid,
                    expected_dispatch_id=retry_dispatch_id,
                    client_request_id=retry_client_request_id,
                    extra={
                        "project_id": _idempotency_token(body, "project_id", "projectId"),
                        "exclude_role": str(body.get("exclude_role") or ""),
                    },
                )

                def _do_retry() -> tuple[int, dict[str, Any]]:
                    detail, pids, cancelled_ids = self.app.store.retry_card(
                        ref,
                        card_id=cid,
                        exclude_role=str(body.get("exclude_role") or ""),
                        expected_dispatch_id=retry_dispatch_id,
                        drain_orphan=drain_orphaned_dispatch_process,
                    )
                    self.app.scheduler.mark_cancelled(cancelled_ids)
                    ok_drained, _ = self.app.store.drain_dispatches(
                        cancelled_ids,
                        drain_orphan=drain_orphaned_dispatch_process,
                    )
                    if not ok_drained:
                        return 409, {
                            "ok": False,
                            "code": "orphan_process_drain_unverified",
                            "message": f"卡片 {cid} 的旧执行进程组排空尚未核实，已阻断重派，请先确认旧进程已退出。",
                        }
                    self.app.scheduler.wake()
                    return 200, {"ok": True, "state": "queued", "taskRef": detail["taskRef"], "cardId": cid}

                if retry_client_request_id or retry_dispatch_id:
                    retry_status, retry_payload, _ = self.app.execute_idempotent_write(retry_fp, _do_retry)
                else:
                    retry_status, retry_payload = _do_retry()
                self._send_json(retry_payload, status=retry_status, close=is_cli)
                return
            if action == "accept":
                override_review = (body.get("override_review_blocker") is True) or (body.get("overrideReviewBlocker") is True)
                exp_review_id = str(body.get("expected_review_id") or body.get("expectedReviewId") or "").strip()
                exp_fp = str(
                    body.get("expected_diff_fingerprint")
                    or body.get("expectedDiffFingerprint")
                    or body.get("expected_fingerprint")
                    or body.get("expectedFingerprint")
                    or ""
                ).strip()
                updated, merge_res, newly_accepted = self.app.store.accept_run_safely(
                    ref,
                    self.app.runtime,
                    force_override_review=override_review,
                    expected_fingerprint=exp_fp,
                    expected_review_id=exp_review_id,
                    require_override_identity=override_review,
                )
                try:
                    recorder = getattr(self.app.scheduler, "record_accepted_project_memory", None)
                    if callable(recorder) and newly_accepted:
                        recorder(ref, updated)
                except Exception:
                    pass
                self._send_json({
                    "ok": True,
                    "taskRef": updated["taskRef"],
                    "state": "approved",
                    "requestId": (updated.get("finalApproval") or {}).get("requestId", ""),
                    "reapplied": newly_accepted,
                    **({"mergeResult": merge_res} if merge_res else {}),
                }, close=is_cli)
                return
            if action == "delete" and ref.startswith("draft-"):
                disc_id = ref[len("draft-"):].strip()
                if not disc_id or not _DISC_ID_RE.fullmatch(disc_id):
                    raise StoreError("invalid_discussion_id", f"无效的草稿讨论标识: {ref}", status=400)
                pid_req = str(body.get("projectId") or body.get("project_id") or "").strip()
                extra_pids: list[str] = []
                raw_pids = body.get("projectIds") or body.get("project_ids")
                if isinstance(raw_pids, list):
                    for item in raw_pids:
                        s_pid = str(item or "").strip()
                        if s_pid and s_pid not in extra_pids:
                            extra_pids.append(s_pid)
                # Anchor draft deletion on ONE single persisted owner project so moving a draft
                # into a destination project that already has its own independent discussion with
                # the same ID can NEVER tombstone the destination project's discussion.
                target_pid = ""
                if pid_req and self.app.store.has_discussion_state(pid_req, disc_id):
                    target_pid = pid_req
                else:
                    persisted_candidates = [p for p in extra_pids if self.app.store.has_discussion_state(p, disc_id)]
                    if len(persisted_candidates) == 1:
                        target_pid = persisted_candidates[0]
                    elif len(persisted_candidates) > 1:
                        raise StoreError("ambiguous_draft_owner", "草稿讨论在多个项目中存在独立记录，请明确原所属项目", status=409)
                    else:
                        # Compatibility path for target-only move->delete when destination has no row:
                        # resolve globally unique explicit (is_explicit=1) owner without window limits.
                        explicit_owner = self.app.store.resolve_explicit_discussion_owner(disc_id)
                        if explicit_owner:
                            target_pid = explicit_owner
                        elif pid_req:
                            target_pid = pid_req
                        elif len(extra_pids) == 1:
                            target_pid = extra_pids[0]
                if not target_pid:
                    raise StoreError("project_id_required", "删除草稿讨论需要明确所属项目", status=400)
                del_key = f"{target_pid}::{disc_id}"
                with self.app._lead_session_lock:
                    cur_raw = self.app.store.get_setting("deleted_draft_discussions", []) or []
                    cur_list = [str(x) for x in cur_raw if isinstance(x, str) and x.strip()]
                    if del_key not in cur_list:
                        cur_list.append(del_key)
                    if len(cur_list) > 500:
                        cur_list = cur_list[-500:]
                    self.app.store.set_setting("deleted_draft_discussions", cur_list)
                self.app.store.emit_event(
                    kind="lead_summary",
                    project_id=target_pid,
                    task_ref="TASK-00000000",
                    sender_role="system",
                    text="草稿讨论已删除",
                    meta={
                        "subkind": "lead_discuss_deleted",
                        "discussionId": disc_id,
                    },
                )
                self._send_json({
                    "ok": True,
                    "action": "delete",
                    "taskId": ref,
                    "discussionId": disc_id,
                    "projectId": target_pid,
                    "deletedKeys": [del_key],
                    "deleted": True,
                }, close=is_cli)
                return
            if action in ("rename", "archive", "unarchive", "delete", "move"):
                row_state = self.app.store.update_run_meta(
                    ref,
                    action=action,
                    title=str(body.get("title") or ""),
                    target_project_id=str(body.get("targetProjectId") or body.get("target_project_id") or ""),
                )
                self._send_json({"ok": True, "action": action, "taskId": row_state["task_id"], "state": row_state}, close=is_cli)
                return
            raise StoreError("unsupported_action", f"不支持的任务操作: {action}")

        m_msg = re.fullmatch(r"/api/tasks/([^/]+)/messages", path)
        if m_msg:
            ref = m_msg.group(1)
            msg_body = str(body.get("body") or "")
            raw_recip = str(body.get("recipientRole") or body.get("recipient_role") or "").strip().lower()
            recipient_role = ""
            all_adapters = get_registry().all_adapters(include_disabled=True)
            alias_pairs: list[tuple[str, str]] = []
            alias_to_role: dict[str, str] = {}
            for ad in all_adapters:
                r_low = ad.role.lower()
                alias_to_role[r_low] = r_low
                alias_pairs.append((r_low, r_low))
                if ad.label:
                    lbl_low = ad.label.strip().lower()
                    lbl_norm = lbl_low.replace(" ", "").replace("-", "")
                    alias_to_role[lbl_low] = r_low
                    alias_to_role[lbl_norm] = r_low
                    alias_pairs.append((lbl_low, r_low))
                    alias_pairs.append((lbl_norm, r_low))
            # Longest-prefix alias match so multi-word `@Kimi Code` / `@Claude Code` and CJK `@codex请检查` both match!
            alias_pairs.sort(key=lambda kv: len(kv[0]), reverse=True)
            if raw_recip:
                recipient_role = alias_to_role.get(raw_recip) or alias_to_role.get(raw_recip.replace(" ", "").replace("-", "")) or raw_recip
            else:
                stripped = msg_body.lstrip()
                if stripped.startswith("@"):
                    after_at = stripped[1:]
                    after_low = after_at.lower()
                    for alias, r_id in alias_pairs:
                        if after_low.startswith(alias):
                            tail = after_at[len(alias):]
                            if not tail or not re.match(r"^[A-Za-z0-9_-]", tail):
                                recipient_role = r_id
                                break
                    if not recipient_role:
                        m_at = re.match(r"^([A-Za-z0-9_-]{2,32})(?![A-Za-z0-9_-])", after_at)
                        if m_at:
                            tok = m_at.group(1).lower()
                            recipient_role = alias_to_role.get(tok) or alias_to_role.get(tok.replace("-", "")) or tok

            delivery_state = "local_note"
            delivery_reason = "local_workbench_note"
            if recipient_role:
                ad_map = {a.role.lower(): a for a in all_adapters}
                target_ad = ad_map.get(recipient_role)
                clis_now = self.app.scheduler.clis()
                run_detail = self.app.store.get_run_detail(ref)
                if target_ad is None:
                    delivery_state = "undelivered"
                    delivery_reason = f"unknown_role:{recipient_role}"
                elif not target_ad.enabled:
                    delivery_state = "undelivered"
                    delivery_reason = "host_disabled"
                elif (clis_now.get(recipient_role) is None) or (not clis_now[recipient_role].configured) or (clis_now[recipient_role].status != "ready"):
                    st = clis_now[recipient_role].status if recipient_role in clis_now else "missing"
                    delivery_state = "undelivered"
                    delivery_reason = f"host_unavailable:{st}"
                elif not run_detail or run_detail.get("status") not in ("pending_approval", "running"):
                    delivery_state = "undelivered"
                    delivery_reason = "task_inactive"
                else:
                    cards_now = run_detail.get("cards") or []
                    is_busy = any(
                        c.get("assignedRole") == recipient_role and c.get("status") in ("executing", "verifying")
                        for c in cards_now
                    )
                    can_receive = is_busy or any(
                        c.get("status") == "queued" and recipient_role in (c.get("eligibleRoles") or [])
                        for c in cards_now
                    )
                    if not can_receive:
                        delivery_state = "undelivered"
                        delivery_reason = "role_not_active_on_task"
                    else:
                        delivery_state = "queued"
                        delivery_reason = "queued_for_next_safe_boundary" if is_busy else "queued_for_targeted_delivery"

            raw_reply = body.get("replyToId") if "replyToId" in body else body.get("reply_to_id")
            # Prevent sender/kind spoofing on browser requests (only trusted CLI may set custom sender_role/msg_kind)
            eff_sender = str(body.get("sender_role") or body.get("senderRole") or "user") if is_cli else "user"
            eff_kind = str(body.get("msg_kind") or body.get("msgKind") or "user_followup") if is_cli else "user_followup"
            eff_source = str(body.get("sourceKind") or body.get("source_kind") or "user") if is_cli else "user"
            msg = self.app.store.add_message(
                ref,
                project_id=str(body.get("project_id") or body.get("projectId") or ""),
                sender_role=eff_sender,
                msg_kind=eff_kind,
                body=msg_body,
                recipient_role=recipient_role,
                reply_to_id=raw_reply,
                delivery_state=delivery_state,
                delivery_reason=delivery_reason,
                source_kind=eff_source,
            )
            self._send_json({"ok": True, "message": msg}, status=201, close=is_cli)
            return

        m_dec = re.fullmatch(r"/api/tasks/([^/]+)/decisions/confirm", path)
        if m_dec:
            ref = m_dec.group(1)
            exp_ver = body.get("expectedIssueVersion") if "expectedIssueVersion" in body else body.get("expected_issue_version")
            res = self.app.store.confirm_task_decision(
                ref,
                project_id=str(body.get("projectId") or body.get("project_id") or ""),
                decision_id=str(body.get("decisionId") or body.get("decision_id") or ""),
                selected_option=str(body.get("selectedOption") or body.get("selected_option") or ""),
                expected_issue_version=exp_ver,
                note=str(body.get("note") or ""),
            )
            self.app.scheduler.wake()
            self._send_json({"ok": True, "decision": res, "serverEpoch": self.app.server_epoch}, close=is_cli)
            return

        m_rb = re.fullmatch(r"/api/tasks/([^/]+)/readback", path)
        if m_rb:
            ref = m_rb.group(1)
            exp_rb_rev = (
                body.get("expectedReadbackRev")
                if "expectedReadbackRev" in body
                else body.get("expected_readback_rev")
            )
            res = self.app.store.record_controlled_op_readback(
                ref,
                project_id=str(body.get("projectId") or body.get("project_id") or ""),
                card_id=str(body.get("cardId") or body.get("card_id") or ""),
                attempt=body.get("attempt"),
                dispatch_id=str(body.get("dispatchId") or body.get("dispatch_id") or ""),
                readback_verified=body.get("readbackVerified") is True or body.get("readback_verified") is True,
                readback_state=str(body.get("readbackState") or body.get("readback_state") or ""),
                readback_summary=str(body.get("readbackSummary") or body.get("summary") or ""),
                expected_readback_rev=exp_rb_rev,
                outcome=str(body.get("outcome") or ""),
            )
            self._send_json({"ok": True, **res, "serverEpoch": self.app.server_epoch}, close=is_cli)
            return

        m_art = re.fullmatch(r"/api/tasks/([^/]+)/artifact-accept", path)
        if m_art:
            ref = m_art.group(1)
            # Derive declared capabilities from the actual enabled executing role(s) on this run (never trust spoofed role!)
            run_for_caps = self.app.store.get_run_detail(ref)
            exec_roles = {
                str(c.get("assignedRole") or "").strip().lower()
                for c in (run_for_caps.get("cards") or [])
                if c.get("assignedRole")
            } if run_for_caps else set()
            declared_caps: dict[str, bool] = {}
            reg = get_registry()
            for r_name in exec_roles:
                ad = reg.get(r_name)
                if ad is not None and ad.enabled:
                    for ck, cv in ad.capabilities.to_dict().items():
                        if cv is True:
                            declared_caps[ck] = True
            res = self.app.store.record_artifact_acceptance(
                ref,
                project_id=str(body.get("projectId") or body.get("project_id") or ""),
                evidence=body.get("evidence") if isinstance(body.get("evidence"), dict) else body,
                declared_capabilities=declared_caps,
            )
            if res.get("readbackRecorded") is True and res.get("accepted") is False:
                self._send_json({"ok": True, **res, "serverEpoch": self.app.server_epoch}, close=is_cli)
                return
            verdict = res["verdict"]
            if not verdict["passed"]:
                self._send_json(
                    {
                        "ok": False,
                        "code": verdict["code"],
                        "error": verdict["reasonZh"],
                        "verdict": verdict,
                        "run": res["run"],
                        "serverEpoch": self.app.server_epoch,
                    },
                    status=409,
                    close=is_cli,
                )
                return
            try:
                recorder = getattr(self.app.scheduler, "record_accepted_project_memory", None)
                if callable(recorder):
                    recorder(ref, res.get("run") if isinstance(res.get("run"), dict) else None, assume_accepted=True)
            except Exception:
                pass
            self._send_json({"ok": True, "accepted": True, **res, "serverEpoch": self.app.server_epoch}, close=is_cli)
            return

        m_create_pr = re.fullmatch(r"/api/tasks/([^/]+)/create-pr", path)
        if m_create_pr:
            ref = m_create_pr.group(1)
            detail = self.app.store.get_run_detail(ref)
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {ref}", status=404)
            proj = self.app.store.get_project(str(detail.get("projectId") or ""))
            self._ensure_project_active(proj, str(detail.get("projectId") or ""))
            if detail.get("archived"):
                raise StoreError("task_archived", "任务已归档，请先恢复后再创建 PR", status=409)
            if not requires_git_workspace(detail.get("artifactType")):
                raise StoreError("task_not_code_artifact", "仅代码类任务支持创建 PR", status=400)
            repo_path_raw = str(
                proj.get("repoPath") or proj.get("workspace_path") or ""
            ).strip()
            if not repo_path_raw:
                raise StoreError("repo_path_missing", "项目缺少有效仓库路径", status=400)
            dry_run = _parse_optional_bool(body, ("dryRun", "dry_run"), default=False, field_name="dryRun")
            draft = _parse_optional_bool(body, ("draft",), default=False, field_name="draft")
            base_val = body.get("baseBranch") if "baseBranch" in body else body.get("base_branch")
            if base_val is None:
                base_val = str(proj.get("repo_branch") or "main").strip() or "main"
            head_val = body.get("headBranch") if "headBranch" in body else body.get("head_branch")
            if head_val is None or (isinstance(head_val, str) and not head_val.strip()):
                base_cmp = base_val.strip() if isinstance(base_val, str) else str(base_val or "").strip()
                passed_branches = {
                    str(c.get("branchName") or "").strip()
                    for c in (detail.get("cards") or [])
                    if isinstance(c, dict)
                    and c.get("status") == "passed"
                    and str(c.get("branchName") or "").strip()
                }
                if len(passed_branches) == 1:
                    only_branch = next(iter(passed_branches))
                    if only_branch != base_cmp:
                        head_val = only_branch
            if head_val is None:
                head_val = ""
            title_val = body.get("title")
            if title_val is None or (isinstance(title_val, str) and not title_val.strip()):
                title_val = str(detail.get("title") or f"Task {ref}").strip() or f"Task {ref}"
            body_val = body.get("body")
            if body_val is None:
                body_parts = [f"Task: {detail.get('taskRef') or ref}"]
                task_title = str(detail.get("title") or "").strip()
                if task_title:
                    body_parts.append(task_title)
                scope_text = str(detail.get("scope") or "").strip()
                if scope_text:
                    body_parts.append(scope_text)
                body_val = "\n\n".join(body_parts)
            elif not isinstance(body_val, str):
                body_val = str(body_val)
            try:
                pr_result = create_or_update_github_pr(
                    Path(repo_path_raw),
                    task_ref=str(detail.get("taskRef") or ref),
                    title=title_val if isinstance(title_val, str) else str(title_val),
                    body=str(body_val or ""),
                    base_branch=base_val if isinstance(base_val, str) else str(base_val),
                    head_branch=head_val if isinstance(head_val, str) else str(head_val),
                    draft=draft,
                    dry_run=dry_run,
                )
            except Exception as exc:
                self._send_json({
                    "ok": False,
                    "code": "pr_create_failed",
                    "error": redact_secrets_only(str(exc))[:400],
                }, status=502, close=is_cli)
                return
            if not isinstance(pr_result, dict) or pr_result.get("ok") is not True:
                raw_code = pr_result.get("code") if isinstance(pr_result, dict) else "pr_create_failed"
                code = str(raw_code or "pr_create_failed")
                raw_error = pr_result.get("error") if isinstance(pr_result, dict) else "创建 PR 失败"
                client_codes = {
                    "invalid_base_branch",
                    "invalid_head_branch",
                    "invalid_title",
                    "detached_head",
                    "same_branch",
                }
                self._send_json({
                    "ok": False,
                    "code": code,
                    "error": redact_secrets_only(str(raw_error or "创建 PR 失败"))[:400],
                    "taskRef": str(detail.get("taskRef") or ref),
                }, status=400 if code in client_codes else 502, close=is_cli)
                return
            self._send_json({
                "ok": True,
                "taskRef": str(detail.get("taskRef") or ref),
                "dryRun": dry_run,
                "pr": pr_result,
                **pr_result,
            }, close=is_cli)
            return

        if path == "/api/ops/pr-review":
            if (self._is_remote() or self.client_address[0] not in ("127.0.0.1", "::1")) and not is_cli:
                raise StoreError("remote_admin_denied", "PR 审校仅允许本机或 CLI 调用", status=403)
            dry_run = _parse_optional_bool(body, ("dryRun", "dry_run"), default=False, field_name="dryRun")
            raw_repo = body.get("repo")
            if (
                not isinstance(raw_repo, str)
                or raw_repo != raw_repo.strip()
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+", raw_repo)
                or ".." in raw_repo
            ):
                raise StoreError("invalid_repo", "repo 必须为合法的 owner/name", status=400)
            repo_val = raw_repo
            raw_pr = body.get("prNumber") if "prNumber" in body else body.get("pr_number")
            if isinstance(raw_pr, bool) or not isinstance(raw_pr, int) or raw_pr <= 0:
                raise StoreError("invalid_pr_number", "prNumber 必须为正整数", status=400)
            pr_val = raw_pr
            raw_sha = body.get("headSha") if "headSha" in body else body.get("head_sha")
            if raw_sha is not None and not isinstance(raw_sha, str):
                raise StoreError("invalid_head_sha", "headSha 必须为十六进制字符串", status=400)
            sha_val = raw_sha.strip() if isinstance(raw_sha, str) else ""
            if sha_val and not re.fullmatch(r"[0-9a-fA-F]{7,40}", sha_val):
                self._send_json({
                    "ok": False,
                    "code": "invalid_pr_review_request",
                    "error": f"非法 headSha: {sha_val!r}",
                }, status=400, close=is_cli)
                return

            ledger_db = self.app.store.db_path.parent / "pr-reviews.sqlite3"
            reviewer_fn = getattr(self.app, "pr_reviewer_fn", None) or getattr(self.app, "reviewer_fn", None)
            if not callable(reviewer_fn):
                reviewer_fn = None

            if not sha_val and (dry_run or reviewer_fn is None):
                fetched_meta: dict[str, Any] | None = None
                fetch_err = ""
                try:
                    raw_meta = fetch_pr_metadata(repo_val, pr_val)
                    if isinstance(raw_meta, dict):
                        fetched_meta = raw_meta
                    else:
                        fetch_err = "PR 元数据返回格式异常"
                except Exception as exc:
                    fetch_err = redact_secrets_only(str(exc))[:300]
                candidate = ""
                if fetched_meta is not None:
                    candidate = str(
                        fetched_meta.get("headSha")
                        or fetched_meta.get("headRefOid")
                        or fetched_meta.get("head_sha")
                        or ""
                    ).strip()
                if candidate and re.fullmatch(r"[0-9a-fA-F]{7,40}", candidate):
                    sha_val = candidate
                elif dry_run:
                    self._send_json({
                        "ok": False,
                        "code": "invalid_pr_review_request",
                        "error": f"未能解析 PR head SHA: {fetch_err or candidate or 'empty'}",
                    }, status=400, close=is_cli)
                    return

            if dry_run:
                try:
                    precheck = PrReviewLedger(ledger_db).should_review(repo_val, pr_val, sha_val)
                except Exception as exc:
                    self._send_json({
                        "ok": False,
                        "code": "invalid_pr_review_request",
                        "error": redact_secrets_only(str(exc))[:400],
                    }, status=400, close=is_cli)
                    return
                precheck_obj = dict(precheck) if isinstance(precheck, dict) else {}
                self._send_json({
                    "ok": True,
                    "dryRun": True,
                    **precheck_obj,
                    "precheck": precheck_obj,
                }, close=is_cli)
                return

            if reviewer_fn is None:
                if sha_val:
                    try:
                        precheck = PrReviewLedger(ledger_db).should_review(repo_val, pr_val, sha_val)
                    except Exception as exc:
                        self._send_json({
                            "ok": False,
                            "dryRun": False,
                            "code": "invalid_pr_review_request",
                            "error": redact_secrets_only(str(exc))[:400],
                        }, status=400, close=is_cli)
                        return
                    precheck_obj = dict(precheck) if isinstance(precheck, dict) else {}
                    if precheck_obj.get("shouldReview") is False:
                        self._send_json({
                            "ok": True,
                            "dryRun": False,
                            "deduplicated": True,
                            "sha": sha_val,
                            "verdict": precheck_obj.get("previousVerdict"),
                            **precheck_obj,
                        }, close=is_cli)
                        return
                self._send_json({
                    "ok": False,
                    "dryRun": False,
                    "code": "pr_reviewer_not_configured",
                    "error": "服务端未配置内置 PR reviewer_fn，已拒绝执行审校且未写入审校账本",
                }, status=501, close=is_cli)
                return

            try:
                review_result = run_deduped_pr_review(
                    ledger_db,
                    repo=repo_val,
                    pr_number=pr_val,
                    head_sha=sha_val,
                    reviewer_fn=reviewer_fn,
                )
            except Exception as exc:
                self._send_json({
                    "ok": False,
                    "dryRun": False,
                    "code": "pr_review_failed",
                    "error": redact_secrets_only(str(exc))[:400],
                }, status=502, close=is_cli)
                return
            if not isinstance(review_result, dict):
                self._send_json({
                    "ok": False,
                    "dryRun": False,
                    "code": "pr_review_invalid_result",
                    "error": "PR 审校返回结果异常",
                }, status=502, close=is_cli)
                return
            out_payload = {"dryRun": False, **review_result}
            if not out_payload.get("ok"):
                if "error" in out_payload:
                    out_payload["error"] = redact_secrets_only(str(out_payload.get("error") or ""))[:400]
                err_code = str(out_payload.get("code") or "")
                status_code = 400 if err_code.startswith("invalid_") else 502
                self._send_json(out_payload, status=status_code, close=is_cli)
                return
            self._send_json(out_payload, close=is_cli)
            return

        self._send_json({"ok": False, "code": "not_found"}, status=404, close=is_cli)

    def _propose_draft_body(
        self,
        body: dict[str, Any],
        *,
        pid: str,
        proj: dict[str, Any],
        disc_ids: list[str],
        disc_seq: int | None,
        has_blueprint: bool,
        raw_bp_id: Any,
        task_kind: str,
        req_id_str: str,
        is_cli: bool,
    ) -> None:
        blueprint_ref: dict[str, Any] | None = None
        bp_model_overrides: dict[str, str] | None = None
        bp_effort_overrides: dict[str, str] | None = None
        run_spec: dict[str, Any] | None = None
        artifact_type = normalize_artifact_type(body.get("artifactType") or body.get("artifact_type") or "code")
        artifact_spec = body.get("artifactSpec") if isinstance(body.get("artifactSpec"), dict) else (
            body.get("artifact_spec") if isinstance(body.get("artifact_spec"), dict) else {}
        )

        resolved_head = ""
        if requires_git_workspace(artifact_type) or has_blueprint:
            try:
                resolved_head = self.app.runtime.resolve_head_commit(Path(proj["workspace_path"]))
            except RuntimeError as exc:
                raise StoreError("invalid_workspace_repo", f"项目目录不是有效的 Git 仓库: {proj['workspace_path']}", status=400) from exc

        default_title = "新任务"
        default_scope = ""
        if has_blueprint:
            if task_kind == "bakeoff":
                raise StoreError("invalid_blueprint_task_kind", "蓝图提交不支持与比稿模式混用", status=400)
            bp_id = raw_bp_id.strip()
            has_exp, raw_exp = _pick_alias(body, "expectedRevision", "expected_revision", code="invalid_blueprint_revision")
            raw_rev = body.get("revision")
            if has_exp and (type(raw_exp) is not int or raw_exp < 1):
                raise StoreError("invalid_blueprint_revision", "缺少有效的蓝图版本号", status=400)
            if raw_rev is not None and (type(raw_rev) is not int or raw_rev < 1):
                raise StoreError("invalid_blueprint_revision", "缺少有效的蓝图版本号", status=400)
            if has_exp and raw_rev is not None and raw_exp != raw_rev:
                raise StoreError("invalid_blueprint_revision", "蓝图版本号参数冲突", status=400)
            exp_rev_val = raw_exp if has_exp else raw_rev
            if type(exp_rev_val) is not int or exp_rev_val < 1:
                raise StoreError("invalid_blueprint_revision", "缺少有效的蓝图版本号", status=400)
            has_dig, raw_dig_val = _pick_alias(body, "blueprintDigest", "blueprint_digest", code="invalid_blueprint_digest")
            if not has_dig or not isinstance(raw_dig_val, str) or not _HEX64.fullmatch(raw_dig_val.strip()):
                raise StoreError("invalid_blueprint_digest", "缺少有效的蓝图摘要", status=400)
            raw_digest = raw_dig_val.strip().lower()

            stored_bp = self.app.store.get_blueprint(bp_id)
            if not stored_bp:
                raise StoreError("blueprint_not_found", f"未找到蓝图: {bp_id}", status=404)
            if str(stored_bp.get("projectId") or "") != pid:
                raise StoreError("project_id_mismatch", "蓝图与所属项目不匹配", status=409)
            cur_rev = int(stored_bp.get("revision") or 1)
            cur_digest = str(stored_bp.get("blueprintDigest") or "").strip().lower()
            if exp_rev_val != cur_rev or raw_digest != cur_digest:
                raise StoreError(
                    "blueprint_revision_conflict",
                    "蓝图已有更新或摘要不匹配，请重新核对后提交",
                    status=409,
                    details={"currentRevision": cur_rev, "expectedRevision": exp_rev_val},
                )

            def _mismatch() -> None:
                raise StoreError(
                    "blueprint_revision_conflict",
                    "提交内容与已审阅蓝图不一致，请重新核对后提交",
                    status=409,
                    details={"currentRevision": cur_rev, "expectedRevision": exp_rev_val},
                )

            if "leadRole" in body and str(body.get("leadRole") or "").strip().lower() != str(stored_bp.get("leadRole") or "").strip().lower():
                _mismatch()
            if "baseCommit" in body and str(body.get("baseCommit") or "").strip() != str(stored_bp.get("baseCommit") or "").strip():
                _mismatch()
            if "plan" in body and body.get("plan") != stored_bp.get("plan"):
                _mismatch()
            if "exclusivePaths" in body and body.get("exclusivePaths") != stored_bp.get("exclusivePaths"):
                _mismatch()
            if "modelOverrides" in body and (body.get("modelOverrides") or {}) != (stored_bp.get("modelOverrides") or {}):
                _mismatch()
            if "effortOverrides" in body and (body.get("effortOverrides") or {}) != (stored_bp.get("effortOverrides") or {}):
                _mismatch()
            if "workflow" in body:
                wf = body.get("workflow")
                if not isinstance(wf, dict):
                    _mismatch()
                raw_mrr = wf.get("maxReviewRounds")
                expected_mrr = int(stored_bp.get("maxReviewRounds") or 2)
                if (
                    str(wf.get("complexityTier") or "") != str(stored_bp.get("complexityTier") or "")
                    or str(wf.get("strategyId") or "") != str(stored_bp.get("strategyId") or "")
                    or (wf.get("gates") or {}) != (stored_bp.get("gates") or {})
                    or (raw_mrr is not None and (type(raw_mrr) is not int or raw_mrr != expected_mrr))
                ):
                    _mismatch()

            stored_base = str(stored_bp.get("baseCommit") or "").strip()
            if not stored_base or not _COMMIT_SHA_RE.fullmatch(stored_base):
                raise StoreError(
                    "blueprint_missing_base_commit",
                    "该蓝图生成时未绑定有效 Git 基线（仅限只读预览），请重新生成蓝图后再提交",
                    status=409,
                    details={"currentHead": resolved_head},
                )
            if stored_base != resolved_head:
                raise StoreError(
                    "worktree_base_mismatch",
                    "项目 HEAD 已变化，请重新生成蓝图后再提交",
                    status=409,
                    details={"blueprintBaseCommit": stored_base, "currentHead": resolved_head},
                )
            active_roles = self._active_roles()
            allowed_worker_roles = set(active_roles) | set(pull_worker_roles())
            allowed_leads = self._allowed_leads()
            base_commit = stored_base
            lead_role = str(stored_bp.get("leadRole") or "").strip().lower()
            if not lead_role or lead_role not in allowed_leads:
                raise StoreError(
                    "blueprint_role_unavailable",
                    f"蓝图主控角色 {lead_role or '未知'} 已禁用或不可用，请重新生成蓝图后再提交",
                    status=409,
                    details={"unavailableRole": lead_role, "kind": "lead"},
                )
            default_title = str(stored_bp.get("title") or "新任务")
            full_prompt = str(stored_bp.get("prompt") or "").strip()
            default_scope = full_prompt or str(stored_bp.get("scope") or "")
            stored_plan = stored_bp.get("plan") if isinstance(stored_bp.get("plan"), dict) else {}
            stored_ep = stored_bp.get("exclusivePaths") if isinstance(stored_bp.get("exclusivePaths"), dict) else {}
            comments = stored_bp.get("inlineComments") if isinstance(stored_bp.get("inlineComments"), list) else []
            unavailable_workers: list[str] = []
            for wr_raw, ep_raw in stored_ep.items():
                wr = str(wr_raw or "").strip().lower()
                if not wr or wr == lead_role:
                    continue
                if not _normalize_exclusive_paths(ep_raw):
                    continue
                if wr not in allowed_worker_roles:
                    unavailable_workers.append(wr)
            if unavailable_workers:
                raise StoreError(
                    "blueprint_role_unavailable",
                    f"蓝图执行角色已禁用或不可用（{', '.join(unavailable_workers)}），请重新生成或调整蓝图后再提交",
                    status=409,
                    details={"unavailableRoles": unavailable_workers, "kind": "worker"},
                )
            cards = []
            for wr_raw, ep_raw in stored_ep.items():
                wr = str(wr_raw or "").strip().lower()
                if not wr or wr == lead_role:
                    continue
                ep_paths = _normalize_exclusive_paths(ep_raw)
                if not ep_paths:
                    continue
                desc_text = str(stored_plan.get(wr) or stored_bp.get("scope") or stored_bp.get("title") or "").strip()
                relevant_notes = [
                    str(c.get("text") or "").strip()
                    for c in comments
                    if isinstance(c, dict)
                    and str(c.get("text") or "").strip()
                    and (not c.get("role") or str(c.get("role")).strip().lower() in (wr, lead_role))
                ]
                summary_parts: list[str] = []
                if desc_text:
                    summary_parts.append(desc_text)
                if full_prompt and full_prompt not in desc_text:
                    summary_parts.append(f"[完整需求与约束]\n{full_prompt}")
                if relevant_notes:
                    summary_parts.append("[用户蓝图备注]\n" + "\n".join(f"- {n}" for n in relevant_notes))
                card_summary = "\n\n".join(summary_parts) or desc_text
                cards.append({
                    "cardId": f"card-{wr}",
                    "title": (desc_text or wr)[:120],
                    "summary": card_summary,
                    "paths": ep_paths,
                    "eligibleRoles": [wr],
                })
            if not cards:
                raise StoreError("invalid_blueprint_workers", "蓝图缺少有效的可执行工作卡", status=400)
            bp_model_overrides = dict(stored_bp.get("modelOverrides") or {})
            bp_effort_overrides = dict(stored_bp.get("effortOverrides") or {})
            blueprint_ref = {
                "blueprintId": bp_id,
                "expectedRevision": exp_rev_val,
                "blueprintDigest": raw_digest,
            }
            run_spec = {
                "blueprintId": bp_id,
                "blueprintRevision": cur_rev,
                "blueprintDigest": cur_digest,
                "workflow": {
                    "complexityTier": stored_bp.get("complexityTier") or "L1",
                    "strategyId": stored_bp.get("strategyId") or "multi",
                    "gates": dict(stored_bp.get("gates") or {}),
                    "maxReviewRounds": int(stored_bp.get("maxReviewRounds") or 2),
                },
                "inlineComments": list(comments),
            }
        else:
            active_roles = self._active_roles()
            allowed_plan_roles = set(active_roles) | set(pull_worker_roles())
            allowed_leads = self._allowed_leads()
            base_commit = str(body.get("baseCommit") or "").strip() or resolved_head
            raw_lead_prop = body.get("leadRole")
            if raw_lead_prop is not None and str(raw_lead_prop).strip():
                lead_role = str(raw_lead_prop).strip().lower()
                if lead_role not in allowed_leads:
                    raise StoreError("invalid_controller", f"无效或已禁用的主控角色: {lead_role}", status=400)
            else:
                if not allowed_leads:
                    raise StoreError("no_enabled_lead_controller", "当前无启用的主控角色", status=400)
                stored_ctrl = str(self.app.store.get_setting("control_role", "codex") or "codex").strip().lower()
                lead_role = stored_ctrl if stored_ctrl in allowed_leads else allowed_leads[0]
            raw_cards = body.get("cards") or []
            cards = list(raw_cards) if isinstance(raw_cards, list) else []
            if not cards:
                plan = body.get("plan") or []
                raw_ex = body.get("exclusivePaths")
                ex_map: dict[str, list[str]] = {}
                if isinstance(raw_ex, dict):
                    for ek, ev in raw_ex.items():
                        ek_norm = str(ek or "").strip().lower()
                        ep = _normalize_exclusive_paths(ev)
                        if ek_norm and ep:
                            ex_map[ek_norm] = ep
                ex_list = _normalize_exclusive_paths(raw_ex) if isinstance(raw_ex, list) else []
                if isinstance(plan, dict):
                    plan_items = [
                        (str(r).strip().lower(), str(desc or "").strip())
                        for r, desc in plan.items()
                        if str(r or "").strip() and str(desc or "").strip()
                    ]
                    non_lead_items = [(r, d) for r, d in plan_items if r != lead_role]
                    prev_card_ids: list[str] = []
                    last_implicit_wildcard_id = ""
                    for r_norm, desc_text in plan_items:
                        is_coord_placeholder = (
                            bool(non_lead_items)
                            and r_norm == lead_role
                            and (r_norm not in ex_map)
                            and (task_kind == "bakeoff" or bool(_COORDINATOR_PLACEHOLDER_RE.match(desc_text)))
                        )
                        if is_coord_placeholder:
                            continue
                        explicit_paths = ex_map.get(r_norm) or list(ex_list)
                        is_implicit_wildcard = not explicit_paths and requires_git_workspace(artifact_type)
                        card_paths = explicit_paths if explicit_paths else (["*"] if requires_git_workspace(artifact_type) else [])
                        if r_norm not in allowed_plan_roles:
                            err_code = "invalid_bakeoff_participants" if task_kind == "bakeoff" else "invalid_eligible_roles"
                            raise StoreError(err_code, f"无效或已禁用的执行角色: {r_norm}", status=400)
                        cid = f"card-{r_norm}"
                        card_obj: dict[str, Any] = {
                            "cardId": cid,
                            "title": desc_text[:120],
                            "summary": desc_text or str(body.get("scope") or body.get("title") or ""),
                            "paths": card_paths,
                            "eligibleRoles": [r_norm],
                        }
                        if is_implicit_wildcard and prev_card_ids:
                            card_obj["dependsOn"] = list(prev_card_ids)
                        elif not is_implicit_wildcard and last_implicit_wildcard_id:
                            card_obj["dependsOn"] = [last_implicit_wildcard_id]
                        if is_implicit_wildcard:
                            last_implicit_wildcard_id = cid
                        prev_card_ids.append(cid)
                        cards.append(card_obj)
                elif isinstance(plan, list):
                    prev_card_ids = []
                    last_implicit_wildcard_id = ""
                    for i, p in enumerate(plan):
                        if not isinstance(p, dict) or p.get("write_scope") == "scope:readonly":
                            continue
                        part = str(p.get("participant") or "").strip().lower()
                        explicit_paths = _normalize_exclusive_paths(p.get("exclusive_paths")) or ex_map.get(part) or list(ex_list)
                        is_implicit_wildcard = not explicit_paths and requires_git_workspace(artifact_type)
                        p_paths = explicit_paths if explicit_paths else (["*"] if requires_git_workspace(artifact_type) else [])
                        if part and part not in allowed_plan_roles:
                            err_code = "invalid_bakeoff_participants" if task_kind == "bakeoff" else "invalid_eligible_roles"
                            raise StoreError(err_code, f"无效或已禁用的执行角色: {part}", status=400)
                        cid = f"card-{i + 1}"
                        card_obj = {
                            "cardId": cid,
                            "title": str(p.get("task_role") or part or cid)[:120],
                            "summary": str(p.get("task_role") or body.get("scope") or body.get("title") or ""),
                            "paths": p_paths,
                            "eligibleRoles": [part] if part else list(active_roles),
                        }
                        if is_implicit_wildcard and prev_card_ids:
                            card_obj["dependsOn"] = list(prev_card_ids)
                        elif not is_implicit_wildcard and last_implicit_wildcard_id:
                            card_obj["dependsOn"] = [last_implicit_wildcard_id]
                        if is_implicit_wildcard:
                            last_implicit_wildcard_id = cid
                        prev_card_ids.append(cid)
                        cards.append(card_obj)
            if not cards:
                cards = [{
                    "cardId": "card-1",
                    "title": str(body.get("title") or "新任务")[:120],
                    "summary": str(body.get("scope") or body.get("title") or ""),
                    "paths": ["*"] if requires_git_workspace(artifact_type) else [],
                    "eligibleRoles": list(active_roles),
                }]

            if task_kind == "bakeoff":
                norm_bo = self.app.store._validate_dag_and_paths(
                    cards, is_bakeoff=True, bakeoff_lead_role=lead_role,
                )
                bo_meta = self.app.store._validate_bakeoff_cards(norm_bo, lead_role=lead_role)
                run_spec = {"taskKind": "bakeoff", "bakeoff": bo_meta}

        nested_spec_in = body.get("spec") if isinstance(body.get("spec"), dict) else None
        has_top_dec_w = "decisions" in body and body.get("decisions") is not None
        has_spec_dec_w = bool(nested_spec_in is not None and "decisions" in nested_spec_in and nested_spec_in.get("decisions") is not None)
        if has_top_dec_w and not isinstance(body.get("decisions"), list):
            raise StoreError("invalid_decisions", "decisions 必须为数组", status=400)
        if has_spec_dec_w and not isinstance(nested_spec_in.get("decisions"), list):  # type: ignore[union-attr]
            raise StoreError("invalid_decisions", "spec.decisions 必须为数组", status=400)
        if has_top_dec_w and has_spec_dec_w:
            if body.get("decisions") != nested_spec_in.get("decisions"):  # type: ignore[union-attr]
                raise StoreError("conflicting_decisions", "顶层 decisions 与 spec.decisions 声明不一致，请仅在一处声明或保持一致", status=400)
            run_spec = {**(run_spec or {}), "decisions": list(body.get("decisions") or [])}
        elif has_top_dec_w:
            run_spec = {**(run_spec or {}), "decisions": list(body.get("decisions") or [])}
        elif has_spec_dec_w:
            run_spec = {**(run_spec or {}), "decisions": list(nested_spec_in.get("decisions") or [])}  # type: ignore[union-attr]

        detail = self.app.store.create_run(
            project_id=pid,
            title=str(body.get("title") or default_title),
            scope=str(body.get("scope") or default_scope),
            lead_role=lead_role,
            base_commit=base_commit,
            cards=cards,
            request_id=req_id_str,
            artifact_type=artifact_type,
            artifact_spec=artifact_spec,
            approval_mode=self.app.store.get_setting("approval_policy", "auto") or "auto",
            spec=run_spec,
            model_overrides=bp_model_overrides,
            effort_overrides=bp_effort_overrides,
            discussion_ids=disc_ids,
            expected_discussion_seq=disc_seq,
            blueprint_ref=blueprint_ref,
        )
        primary_disc_id = disc_ids[0] if disc_ids else ""
        try:
            record_telemetry_event(self.app.store.db_path, {
                "category": "draft",
                "action": "propose",
                "outcome": "ok",
                "role": lead_role,
                "mode": task_kind or "dispatch",
                "projectId": pid,
                "taskId": detail["taskRef"],
                "meta": {
                    "discussionId": primary_disc_id,
                    "requestId": detail["startRequestId"],
                    "taskKind": task_kind or "dispatch",
                    "roleCount": len(cards),
                },
            })
        except Exception:
            pass
        self.app.scheduler.wake()
        self._send_json({
            "ok": True,
            "requestId": detail["startRequestId"],
            "taskId": detail["taskRef"],
            "taskRef": detail["taskRef"],
            "state": detail["startState"],
        }, close=is_cli)

    def _extract_discussion_ids(self, body: dict[str, Any]) -> tuple[list[str], bool]:
        source_ids: list[str] = []
        scope_ids: list[str] = []
        for raw_d in (
            *(self.headers.get_all("X-TeamUp-Discussion-Id") or []),
            body.get("discussionId"),
            body.get("discussion_id"),
        ):
            if raw_d is None:
                continue
            ds = str(raw_d).strip()
            if not ds:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", ds):
                raise StoreError("invalid_discussion_id", f"无效的讨论标识: {ds}", status=400)
            if ds not in source_ids:
                source_ids.append(ds)
        for raw_d in (self.headers.get_all("X-TeamUp-Discussion-Scope") or []):
            if raw_d is None:
                continue
            ds = str(raw_d).strip()
            if not ds:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", ds):
                raise StoreError("invalid_discussion_id", f"无效的讨论标识: {ds}", status=400)
            if ds not in source_ids and ds not in scope_ids:
                scope_ids.append(ds)
        return source_ids + scope_ids, bool(source_ids)

    def _extract_expected_discussion_seq(self, body: dict[str, Any], *, has_source_disc_id: bool) -> int | None:
        raw_values: list[object] = []
        raw_values.extend(self.headers.get_all("X-TeamUp-Discussion-Seq") or [])
        for key in ("discussionStateSeq", "discussion_state_seq", "stateSeq"):
            if key in body and body[key] is not None and str(body[key]).strip() != "":
                raw_values.append(body[key])
        parsed: set[int] = set()
        for raw in raw_values:
            if isinstance(raw, bool):
                raise StoreError("invalid_discussion_seq", "无效的讨论状态序号", status=400)
            s = str(raw).strip()
            if not s:
                continue
            if not re.fullmatch(r"[1-9][0-9]{0,9}", s):
                raise StoreError("invalid_discussion_seq", f"无效的讨论状态序号: {s}", status=400)
            parsed.add(int(s))
        if not parsed:
            return None
        if len(parsed) > 1:
            raise StoreError("invalid_discussion_seq", "讨论状态序号冲突", status=400)
        if not has_source_disc_id:
            raise StoreError("invalid_discussion_id", "提供讨论状态序号时必须携带来源讨论标识", status=400)
        return next(iter(parsed))

    def _handle_lead_discuss(self, body: dict[str, Any], *, is_cli: bool, stream: bool = False) -> None:
        mode = str(body.get("mode") or "discuss").strip().lower()
        if mode not in ("discuss", "bakeoff"):
            raise StoreError("invalid_discuss_mode", "mode 仅支持 discuss 或 bakeoff", status=400)

        allowed_leads = self._allowed_leads()
        raw_lead = body.get("lead_role", body.get("leadRole"))
        if raw_lead is not None and str(raw_lead).strip() != "":
            selected_lead = str(raw_lead).strip().lower()
            if selected_lead not in allowed_leads:
                raise StoreError("invalid_lead_role", f"不支持或已禁用的主控角色: {selected_lead}", status=400)
        else:
            if not allowed_leads:
                raise StoreError("no_enabled_lead_controller", "当前无启用的主控角色", status=400)
            stored_ctrl = str(self.app.store.get_setting("control_role", "codex") or "codex").strip().lower()
            selected_lead = stored_ctrl if stored_ctrl in allowed_leads else allowed_leads[0]

        raw_messages = body.get("messages")
        raw_prompt = body.get("prompt")
        messages_list: list[dict[str, str]] = []
        if raw_messages is not None:
            if not isinstance(raw_messages, list) or not raw_messages or len(raw_messages) > _MAX_DISCUSS_TURNS:
                raise StoreError("invalid_discuss_messages", "讨论消息列表无效或超出轮次上限", status=400)
            if len(json.dumps(raw_messages, ensure_ascii=False).encode("utf-8")) > _MAX_DISCUSS_PAYLOAD_BYTES:
                raise StoreError("invalid_discuss_messages", "讨论上下文超过大小上限", status=400)
            for turn in raw_messages:
                if not isinstance(turn, dict):
                    raise StoreError("invalid_discuss_messages", "讨论消息项格式无效", status=400)
                t_role = turn.get("role")
                t_content = turn.get("content")
                if t_role not in ("user", "assistant") or not isinstance(t_content, str):
                    raise StoreError("invalid_discuss_messages", "讨论消息缺少有效的 role/content", status=400)
                norm = lead_router.sanitize_transcript_text(t_content, max_chars=lead_router.MAX_DISCUSS_TURN_CHARS)
                if norm:
                    messages_list.append({"role": t_role, "content": norm})
        elif isinstance(raw_prompt, str):
            norm = lead_router.sanitize_transcript_text(raw_prompt, max_chars=lead_router.MAX_DISCUSS_TURN_CHARS)
            if norm:
                messages_list = [{"role": "user", "content": norm}]
        if not any(t["role"] == "user" for t in messages_list):
            raise StoreError("invalid_discuss_messages", "至少需要一条有效的用户消息", status=400)

        pid = str(body.get("project_id", body.get("projectId", "proj-default")) or "proj-default").strip() or "proj-default"
        proj = self.app.store.get_project(pid)
        self._ensure_project_active(proj, pid)

        task_ref = str(
            body.get("task_ref", body.get("taskRef", body.get("task_id", body.get("taskId", "")))) or ""
        ).strip()
        if task_ref:
            detail = self.app.store.get_run_detail(task_ref)
            if not detail:
                raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)
            if detail["projectId"] != pid:
                raise StoreError("project_id_mismatch", "任务与所属项目不匹配", status=409)
            task_ref = detail["taskRef"]

        active_roles = self._active_roles()
        worker_roles = tuple(r for r in active_roles if r != selected_lead)
        raw_pref = body.get("preferred_roles", body.get("preferredRoles"))
        preferred_roles: list[str] | None = None
        if raw_pref is not None:
            if (
                not isinstance(raw_pref, list)
                or len(raw_pref) > max(len(lead_router.ROLES), len(active_roles)) * 2
                or any(not isinstance(r, str) or r.strip().lower() not in worker_roles for r in raw_pref)
            ):
                raise StoreError("invalid_preferred_roles", "preferred_roles 包含无效角色", status=400)
            preferred_roles = list(dict.fromkeys(r.strip().lower() for r in raw_pref))

        raw_disc = body.get("discussion_id", body.get("discussionId"))
        discussion_id = ""
        if raw_disc is not None and str(raw_disc).strip() != "":
            ds = str(raw_disc).strip()
            if not _DISC_ID_RE.fullmatch(ds) or _TASK_REF_LIKE_RE.fullmatch(ds):
                raise StoreError("invalid_discussion_id", f"无效的讨论标识: {ds}", status=400)
            discussion_id = ds

        raw_replaces = body.get("replaces_event_id", body.get("replacesEventId"))
        replaces_event_id = ""
        if raw_replaces is not None and str(raw_replaces).strip() != "":
            rs = str(raw_replaces).strip()
            if len(rs) <= 80 and re.fullmatch(r"[A-Za-z0-9:_-]+", rs):
                replaces_event_id = rs

        try:
            client_disc_state = _parse_client_discussion_state(
                body.get("discussion_state", body.get("discussionState"))
            )
        except (ValueError, TypeError) as exc:
            raise StoreError("invalid_discussion_state", "discussion_state 格式无效", status=400) from exc

        first_turn_sig = hashlib.sha256(messages_list[0]["content"].encode("utf-8")).hexdigest()[:16]
        disc_scope = discussion_id or first_turn_sig
        ingress_seq, effective_prior, folded_state, prev_locked = self.app.store.begin_discussion_ingress(
            project_id=pid,
            task_ref=task_ref,
            discussion_id=disc_scope,
            messages=messages_list,
            client_state=client_disc_state,
            has_explicit_disc_id=bool(discussion_id),
        )
        cur_locked = bool(folded_state.get("dispatchLocked"))
        if cur_locked or (cur_locked != prev_locked):
            self.app.store.emit_event(
                kind="lead_summary",
                project_id=pid,
                task_ref=task_ref or "TASK-00000000",
                sender_role=selected_lead,
                text="讨论已暂停派工。" if cur_locked else "讨论已解除暂停派工限制。",
                meta={
                    "subkind": "lead_discuss_state",
                    "discussionId": disc_scope,
                    "stateSeq": ingress_seq,
                    "discussionState": {**folded_state, "discussionId": disc_scope, "stateSeq": ingress_seq},
                },
            )

        quotas = self.app.live_lead_quotas()
        budget = self.app.lead_request_budget_sec
        started_mono = time.monotonic()
        req_deadline = started_mono + budget
        resolved_pins = self.app.lead_cli_pins() if self.app.enable_local_lead_cli else None

        cache_key = (pid, task_ref, disc_scope, mode, selected_lead)
        expected_prefix_sha = lead_router.compute_prefix_sha256(
            lead_router.LEAD_DISCUSS_STATIC_PREFIX,
            lead_router._extract_pinned_spec(messages_list, mode=mode),
        )
        cached_resume_sid = ""
        cached_controller = ""
        with self.app._lead_session_lock:
            self.app._lead_session_inflight[cache_key] = self.app._lead_session_inflight.get(cache_key, 0) + 1
            prev_gen = self.app._lead_session_gen.get(cache_key, 0)
            if ingress_seq > prev_gen:
                self.app._lead_session_gen.pop(cache_key, None)
                self.app._lead_session_gen[cache_key] = ingress_seq
                self.app.evict_idle_session_gens_locked(protected_key=cache_key, max_entries=128)
            # Pop (claim) cached session ID only if it belongs to an older generation than this turn.
            entry = self.app._lead_session_cache.get(cache_key)
            if (
                isinstance(entry, dict)
                and int(entry.get("stateSeq") or 0) < ingress_seq
                and ingress_seq >= prev_gen
            ):
                self.app._lead_session_cache.pop(cache_key, None)
                if (
                    len(messages_list) > 1
                    and entry.get("controller") == "antigravity"
                    and entry.get("prefixSha256") == expected_prefix_sha
                ):
                    cached_resume_sid = str(entry.get("sessionId") or "")
                    cached_controller = "antigravity"

        inflight_released = False

        def _release_inflight() -> None:
            nonlocal inflight_released
            with self.app._lead_session_lock:
                if inflight_released:
                    return
                inflight_released = True
                rem = self.app._lead_session_inflight.get(cache_key, 0) - 1
                if rem <= 0:
                    self.app._lead_session_inflight.pop(cache_key, None)
                else:
                    self.app._lead_session_inflight[cache_key] = rem
                self.app.evict_idle_session_gens_locked(protected_key=None, max_entries=128)

        def _record_timeout(*, send_http: bool = True) -> None:
            with self.app._lead_session_lock:
                if self.app._lead_session_gen.get(cache_key, 0) <= ingress_seq:
                    self.app._lead_session_cache.pop(cache_key, None)
            if folded_state.get("dispatchLocked"):
                self.app.store.emit_event(
                    kind="lead_summary",
                    project_id=pid,
                    task_ref=task_ref or "TASK-00000000",
                    sender_role=selected_lead,
                    text="讨论已暂停派工（请求超时，已保留暂停限制）。",
                    meta={
                        "subkind": "lead_discuss_state",
                        "discussionId": disc_scope,
                        "stateSeq": ingress_seq,
                        "discussionState": {**folded_state, "discussionId": disc_scope, "stateSeq": ingress_seq},
                    },
                )
            try:
                record_telemetry_event(self.app.store.db_path, {
                    "category": "lead",
                    "action": "discuss",
                    "outcome": "timeout",
                    "role": selected_lead,
                    "mode": mode,
                    "projectId": pid,
                    "taskId": task_ref,
                    "meta": {
                        "discussionId": disc_scope,
                        "reasonCode": "lead_timeout",
                        "leadLatencyMs": int((time.monotonic() - started_mono) * 1000),
                        "dispatchLocked": bool(folded_state.get("dispatchLocked")),
                        "readyToDispatch": False,
                        "stateSeq": int(ingress_seq),
                        "superseded": False,
                    },
                })
            except Exception:
                pass
            if send_http:
                self._send_json({"ok": False, "code": "lead_timeout", "error": "主控讨论超时"}, status=504, close=is_cli)

        latest_user_msg = next((m["content"] for m in reversed(messages_list) if m["role"] == "user"), "")
        safe_user_prompt = lead_router.sanitize_transcript_text(
            lead_router._redact_complete_text(latest_user_msg),
            max_chars=lead_router.MAX_DISCUSS_TURN_CHARS,
        )

        def _prepare_final_result(result: dict[str, Any]) -> dict[str, Any]:
            """Read-only reconciliation & sanitization prior to atomic verdict commit."""
            final_seq, final_state, superseded = self.app.store.finalize_discussion_state(
                project_id=pid,
                task_ref=task_ref,
                discussion_id=disc_scope,
                ingress_seq=ingress_seq,
                folded_state=folded_state,
                has_explicit_disc_id=bool(discussion_id),
            )
            result["discussionState"] = {
                **final_state,
                "discussionId": disc_scope,
                "stateSeq": final_seq,
            }
            if final_state.get("dispatchLocked") or superseded:
                result["readyToDispatch"] = False
                result["bakeoffSuggested"] = False
                result["dispatchDraft"] = None
                result["bakeoffDraft"] = None
            if superseded:
                result["warnings"] = list(result.get("warnings") or []) + [
                    "检测到较新讨论状态，旧请求响应已自动按最新约束收口。"
                ]
            safe_reply = lead_router.sanitize_transcript_text(
                lead_router._redact_complete_text(str(result.get("reply") or "")),
                max_chars=lead_router.MAX_DISCUSS_TURN_CHARS,
            )
            safe_thinking = lead_router.sanitize_transcript_text(
                lead_router._redact_complete_text(str(result.get("thinking") or "")),
                max_chars=lead_router.MAX_DISCUSS_THINKING_CHARS,
            )
            result["reply"] = safe_reply
            result["thinking"] = safe_thinking
            sender_role = (
                str(result.get("controllerUsed"))
                if result.get("controllerUsed") in ALL_ROLES
                else selected_lead
            )
            return {
                "result": result,
                "final_seq": final_seq,
                "final_state": final_state,
                "superseded": superseded,
                "cache_hints": result.get("cacheHints") if isinstance(result.get("cacheHints"), dict) else {},
                "sender_role": sender_role,
                "safe_reply": safe_reply,
                "safe_thinking": safe_thinking,
            }

        def _commit_prepared(prepared: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            result = prepared["result"]
            final_seq = prepared["final_seq"]
            final_state = prepared["final_state"]
            superseded = prepared["superseded"]
            cache_hints = prepared["cache_hints"]
            sender_role = prepared["sender_role"]
            safe_reply = prepared["safe_reply"]
            safe_thinking = prepared["safe_thinking"]

            with self.app._lead_session_lock:
                cur_gen = self.app._lead_session_gen.get(cache_key, 0)
                if not superseded and cur_gen <= ingress_seq:
                    if cache_hints.get("shouldResetSession") or result.get("source") == "rules_fallback":
                        self.app._lead_session_cache.pop(cache_key, None)
                    elif (
                        result.get("source") == "local_cli"
                        and result.get("controllerUsed") == "antigravity"
                        and cache_hints.get("returnedSessionId")
                    ):
                        if len(self.app._lead_session_cache) >= 64 and cache_key not in self.app._lead_session_cache:
                            self.app._lead_session_cache.pop(next(iter(self.app._lead_session_cache)))
                        self.app._lead_session_cache[cache_key] = {
                            "sessionId": str(cache_hints["returnedSessionId"]),
                            "prefixSha256": str(cache_hints.get("prefixSha256") or expected_prefix_sha),
                            "controller": "antigravity",
                            "stateSeq": ingress_seq,
                        }
                    else:
                        self.app._lead_session_cache.pop(cache_key, None)

            elapsed_ms = int((time.monotonic() - started_mono) * 1000)
            try:
                record_telemetry_event(self.app.store.db_path, {
                    "category": "lead",
                    "action": "discuss",
                    "outcome": "reused" if cache_hints.get("sessionReused") else "ok",
                    "role": sender_role if result.get("controllerUsed") in ALL_ROLES else "rules",
                    "mode": result["mode"],
                    "projectId": pid,
                    "taskId": task_ref,
                    "meta": {
                        "discussionId": disc_scope,
                        "leadLatencyMs": elapsed_ms,
                        "prefixSha256": str(cache_hints.get("prefixSha256") or ""),
                        "contextRatio": float(cache_hints.get("contextRatio") or 0.0),
                        "sessionReused": bool(cache_hints.get("sessionReused")),
                        "dispatchLocked": bool(final_state.get("dispatchLocked")),
                        "readyToDispatch": bool(result["readyToDispatch"]),
                        "stateSeq": int(final_seq),
                        "superseded": bool(superseded),
                        "source": str(result["source"]),
                        "controllerUsed": str(result["controllerUsed"]),
                    },
                })
            except Exception:
                pass

            ev = self.app.store.emit_event(
                kind="lead_summary",
                project_id=pid,
                task_ref=task_ref or "TASK-00000000",
                sender_role=sender_role,
                text=safe_reply,
                meta={
                    "subkind": "lead_discuss",
                    "leadRole": result.get("leadRole") or selected_lead,
                    "discussionId": disc_scope,
                    "stateSeq": final_seq,
                    "mode": result["mode"],
                    "source": result["source"],
                    "controllerUsed": result["controllerUsed"],
                    "title": result.get("title") or "",
                    "userPrompt": safe_user_prompt,
                    **({"replacesEventId": replaces_event_id} if replaces_event_id else {}),
                    "thinking": safe_thinking,
                    "suggestedRoles": list(result.get("suggestedRoles") or []),
                    "bakeoffSuggested": bool(result.get("bakeoffSuggested")),
                    "readyToDispatch": bool(result.get("readyToDispatch")),
                    "discussionState": result["discussionState"],
                    "warnings": list(result.get("warnings") or []),
                    "bakeoffDraft": result.get("bakeoffDraft"),
                    "dispatchDraft": result.get("dispatchDraft"),
                },
            )
            return result, ev

        def _finalize_and_persist(result: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            return _commit_prepared(_prepare_final_result(result))

        if stream:
            # Separate TCP transport closure from worker cancellation so consumer-first
            # timeout can cancel the worker while still delivering the terminal SSE frame.
            tcp_closed = threading.Event()
            worker_cancelled = threading.Event()
            verdict_lock = threading.Lock()
            # Single atomic terminal verdict: None -> "committed" | "timed_out" | "cancelled" | "errored"
            verdict: str | None = None
            committed_payload: dict[str, Any] | None = None
            terminal_error_payload: dict[str, Any] | None = None
            ev_q: queue.Queue[tuple[str, Any]] = queue.Queue()

            def _socket_peer_closed() -> bool:
                if tcp_closed.is_set():
                    return True
                conn_sock = getattr(self, "connection", None)
                if conn_sock is None:
                    return False
                try:
                    if conn_sock.fileno() < 0:
                        tcp_closed.set()
                        worker_cancelled.set()
                        return True
                    readable, _, errored = select.select([conn_sock], [], [conn_sock], 0.0)
                    if errored:
                        tcp_closed.set()
                        worker_cancelled.set()
                        return True
                    if readable:
                        try:
                            peek = conn_sock.recv(1, socket.MSG_PEEK)
                            if peek == b"":
                                tcp_closed.set()
                                worker_cancelled.set()
                                return True
                        except BlockingIOError:
                            return False
                        except OSError:
                            tcp_closed.set()
                            worker_cancelled.set()
                            return True
                except (OSError, ValueError):
                    tcp_closed.set()
                    worker_cancelled.set()
                    return True
                return False

            def _write_sse(ev_name: str, payload_obj: Any) -> bool:
                if _socket_peer_closed():
                    return False
                try:
                    frame = f"event: {ev_name}\ndata: {json.dumps(payload_obj, ensure_ascii=False)}\n\n"
                    self.wfile.write(frame.encode("utf-8"))
                    self.wfile.flush()
                    return True
                except OSError:
                    tcp_closed.set()
                    worker_cancelled.set()
                    return False

            def _write_keepalive() -> bool:
                if _socket_peer_closed():
                    return False
                try:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    return True
                except OSError:
                    tcp_closed.set()
                    worker_cancelled.set()
                    return False

            worker_started = False
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()

                if not _write_sse("started", {
                    "discussionId": disc_scope,
                    "stateSeq": ingress_seq,
                    "leadRole": selected_lead,
                    "mode": mode,
                    "serverEpoch": self.app.server_epoch,
                }):
                    _release_inflight()
                    return

                def _worker() -> None:
                    nonlocal verdict, committed_payload, terminal_error_payload
                    try:
                        def _on_stream_ev(ev_obj: dict[str, Any]) -> None:
                            if not worker_cancelled.is_set():
                                ev_q.put((str(ev_obj.get("type") or "status"), ev_obj))

                        res = lead_router.discuss_with_lead(
                            messages_list,
                            mode=mode,
                            lead_role=selected_lead,
                            quotas=quotas,
                            preferred_roles=preferred_roles,
                            local_discusser=self.app.lead_discusser,
                            enable_local_cli=bool(self.app.enable_local_lead_cli),
                            cli_pins=resolved_pins,
                            cli_public_dir=None,
                            require_pin=bool(self.app.enable_local_lead_cli and self.app.lead_discusser is None),
                            resume_session_id=cached_resume_sid,
                            resume_controller=cached_controller,
                            discussion_state=effective_prior,
                            deadline=req_deadline,
                            timeout_sec=min(lead_router.DEFAULT_DISCUSS_TIMEOUT_SEC, budget),
                            allowed_roles=active_roles,
                            on_event=_on_stream_ev,
                            cancelled=lambda: worker_cancelled.is_set() or _socket_peer_closed(),
                        )
                        # Read-only reconciliation runs outside verdict_lock so disconnect/timeout
                        # detection never stalls on read-only checks.
                        prepared = _prepare_final_result(res)
                        with verdict_lock:
                            if verdict is not None:
                                return
                            if worker_cancelled.is_set() or _socket_peer_closed():
                                verdict = "cancelled"
                                worker_cancelled.set()
                                return
                            if time.monotonic() >= req_deadline:
                                verdict = "timed_out"
                                worker_cancelled.set()
                                _record_timeout(send_http=False)
                                err_p = {"ok": False, "code": "lead_timeout", "error": "主控讨论超时"}
                                terminal_error_payload = err_p
                                ev_q.put(("__error__", err_p))
                                return
                            final_res, final_ev = _commit_prepared(prepared)
                            done_p = {
                                "ok": True,
                                "discussion": final_res,
                                "event": final_ev,
                                "serverEpoch": self.app.server_epoch,
                            }
                            verdict = "committed"
                            committed_payload = done_p
                            ev_q.put(("__done__", done_p))
                    except InterruptedError:
                        with verdict_lock:
                            if verdict is None:
                                verdict = "cancelled"
                                worker_cancelled.set()
                        return
                    except TimeoutError:
                        with verdict_lock:
                            if verdict is not None:
                                return
                            if worker_cancelled.is_set() or _socket_peer_closed():
                                verdict = "cancelled"
                                worker_cancelled.set()
                                return
                            verdict = "timed_out"
                            worker_cancelled.set()
                            _record_timeout(send_http=False)
                            err_p = {"ok": False, "code": "lead_timeout", "error": "主控讨论超时"}
                            terminal_error_payload = err_p
                            ev_q.put(("__error__", err_p))
                    except StoreError as exc:
                        with verdict_lock:
                            if verdict is not None or worker_cancelled.is_set() or _socket_peer_closed():
                                if verdict is None:
                                    verdict = "cancelled"
                                    worker_cancelled.set()
                                return
                            verdict = "errored"
                            err_p = {"ok": False, "code": exc.code, "error": exc.message, **exc.details}
                            terminal_error_payload = err_p
                            ev_q.put(("__error__", err_p))
                    except (ValueError, TypeError) as exc:
                        with verdict_lock:
                            if verdict is not None or worker_cancelled.is_set() or _socket_peer_closed():
                                if verdict is None:
                                    verdict = "cancelled"
                                    worker_cancelled.set()
                                return
                            verdict = "errored"
                            try:
                                record_telemetry_event(self.app.store.db_path, {
                                    "category": "lead",
                                    "action": "discuss",
                                    "outcome": "error",
                                    "role": selected_lead,
                                    "mode": mode,
                                    "projectId": pid,
                                    "taskId": task_ref,
                                    "meta": {
                                        "discussionId": disc_scope,
                                        "reasonCode": str(exc) or "bad_lead_discuss_request",
                                        "leadLatencyMs": int((time.monotonic() - started_mono) * 1000),
                                        "dispatchLocked": bool(folded_state.get("dispatchLocked")),
                                        "readyToDispatch": False,
                                        "stateSeq": int(ingress_seq),
                                        "superseded": False,
                                    },
                                })
                            except Exception:
                                pass
                            err_p = {"ok": False, "code": "bad_lead_discuss_request", "error": str(exc) or "讨论请求参数无效"}
                            terminal_error_payload = err_p
                            ev_q.put(("__error__", err_p))
                    except Exception as exc:
                        with verdict_lock:
                            if verdict is not None or worker_cancelled.is_set() or _socket_peer_closed():
                                if verdict is None:
                                    verdict = "cancelled"
                                    worker_cancelled.set()
                                return
                            verdict = "errored"
                            err_p = {"ok": False, "code": "lead_stream_error", "error": str(exc)[:300]}
                            terminal_error_payload = err_p
                            ev_q.put(("__error__", err_p))
                    finally:
                        _release_inflight()
                        ev_q.put(("__eof__", None))

                worker_t = threading.Thread(target=_worker, name="teamup-lead-stream", daemon=True)
                worker_t.start()
                worker_started = True
            except Exception:
                if not worker_started:
                    _release_inflight()
                return

            last_keepalive = time.monotonic()
            while True:
                if _socket_peer_closed():
                    with verdict_lock:
                        if verdict is None:
                            verdict = "cancelled"
                        worker_cancelled.set()
                    break
                now_mono = time.monotonic()
                if now_mono >= req_deadline:
                    with verdict_lock:
                        cur_v = verdict
                        done_copy = committed_payload
                        err_copy = terminal_error_payload
                        if cur_v is None:
                            verdict = "timed_out"
                            _record_timeout(send_http=False)
                            worker_cancelled.set()
                            err_copy = {"ok": False, "code": "lead_timeout", "error": "主控讨论超时"}
                            terminal_error_payload = err_copy
                            cur_v = "timed_out"
                    if cur_v == "committed" and done_copy is not None:
                        _write_sse("done", done_copy)
                    elif err_copy is not None:
                        _write_sse("error", err_copy)
                    break
                wait_slice = min(0.25, max(0.02, req_deadline - now_mono))
                try:
                    kind_s, payload_s = ev_q.get(timeout=wait_slice)
                except queue.Empty:
                    if time.monotonic() - last_keepalive >= 2.0:
                        last_keepalive = time.monotonic()
                        if not _write_keepalive():
                            with verdict_lock:
                                if verdict is None:
                                    verdict = "cancelled"
                                worker_cancelled.set()
                            break
                    if not worker_t.is_alive() and ev_q.empty():
                        break
                    continue
                if kind_s == "__eof__":
                    break
                if kind_s == "__done__":
                    _write_sse("done", payload_s)
                    break
                if kind_s == "__error__":
                    _write_sse("error", payload_s)
                    break
                if not _write_sse(kind_s, payload_s):
                    with verdict_lock:
                        if verdict is None:
                            verdict = "cancelled"
                        worker_cancelled.set()
                    break
            return

        try:
            try:
                result = lead_router.discuss_with_lead(
                    messages_list,
                    mode=mode,
                    lead_role=selected_lead,
                    quotas=quotas,
                    preferred_roles=preferred_roles,
                    local_discusser=self.app.lead_discusser,
                    enable_local_cli=bool(self.app.enable_local_lead_cli),
                    cli_pins=resolved_pins,
                    cli_public_dir=None,
                    require_pin=bool(self.app.enable_local_lead_cli and self.app.lead_discusser is None),
                    resume_session_id=cached_resume_sid,
                    resume_controller=cached_controller,
                    discussion_state=effective_prior,
                    deadline=req_deadline,
                    timeout_sec=min(lead_router.DEFAULT_DISCUSS_TIMEOUT_SEC, budget),
                    allowed_roles=active_roles,
                )
            except TimeoutError:
                _record_timeout(send_http=True)
                return
            except (ValueError, TypeError) as exc:
                try:
                    record_telemetry_event(self.app.store.db_path, {
                        "category": "lead",
                        "action": "discuss",
                        "outcome": "error",
                        "role": selected_lead,
                        "mode": mode,
                        "projectId": pid,
                        "taskId": task_ref,
                        "meta": {
                            "discussionId": disc_scope,
                            "reasonCode": str(exc) or "bad_lead_discuss_request",
                            "leadLatencyMs": int((time.monotonic() - started_mono) * 1000),
                            "dispatchLocked": bool(folded_state.get("dispatchLocked")),
                            "readyToDispatch": False,
                            "stateSeq": int(ingress_seq),
                            "superseded": False,
                        },
                    })
                except Exception:
                    pass
                raise StoreError("bad_lead_discuss_request", str(exc) or "讨论请求参数无效", status=400) from exc

            if time.monotonic() >= req_deadline:
                _record_timeout(send_http=True)
                return

            result, ev = _finalize_and_persist(result)
        finally:
            _release_inflight()

        self._send_json({
            "ok": True,
            "discussion": result,
            "event": ev,
            "serverEpoch": self.app.server_epoch,
        }, close=is_cli)

    def _seed_blueprint_defaults(
        self,
        bp: dict[str, Any],
        *,
        models_snap: dict[str, Any],
        saved_defaults: dict[str, Any],
    ) -> None:
        """Populate valid modelOverrides/effortOverrides from saved defaults for active blueprint workers."""
        policy = str(self.app.store.get_setting("approval_policy", "auto") or "auto").strip().lower()
        if policy == "strict" or not isinstance(saved_defaults, dict):
            return
        from trisession.model_probe import _model_entry, validate_effort_override

        role_catalog = (models_snap.get("roles") or {}) if isinstance(models_snap, dict) else {}
        ep_roles = set((bp.get("exclusivePaths") or {}).keys())
        seeded_models: dict[str, str] = {}
        seeded_efforts: dict[str, str] = {}
        for role in sorted(ep_roles):
            ov = saved_defaults.get(role)
            if not isinstance(ov, dict):
                continue
            raw_m = ov.get("model")
            raw_e = ov.get("effort")
            if not isinstance(raw_m, str) or not raw_m.strip():
                continue
            try:
                valid_m = lead_router._validate_model_override_value(role, raw_m, models_catalog=models_snap)
            except ValueError:
                continue
            valid_e: str | None = None
            if isinstance(raw_e, str) and raw_e.strip():
                entry = _model_entry((role_catalog.get(role) or {}).get("availableModels") or (), valid_m)
                if not entry.get("effortLocked"):
                    try:
                        valid_e = validate_effort_override(raw_e, supported_efforts=entry.get("supportedEfforts", ()))
                    except ValueError:
                        valid_e = None
            if role == "zcode" and not valid_e:
                continue
            seeded_models[role] = valid_m
            if valid_e:
                seeded_efforts[role] = valid_e
        if seeded_models:
            bp["modelOverrides"] = seeded_models
        if seeded_efforts:
            bp["effortOverrides"] = seeded_efforts

    def _handle_lead_blueprint(self, body: dict[str, Any], *, is_cli: bool) -> None:
        unknown = set(body) - _BLUEPRINT_CREATE_KEYS
        if unknown:
            raise StoreError("unknown_field", f"不支持的参数: {', '.join(sorted(unknown))}", status=400)
        raw_prompt = body.get("prompt")
        if not isinstance(raw_prompt, str) or not raw_prompt.strip():
            raise StoreError("blueprint_prompt_required", "请输入任务需求描述", status=400)

        _, raw_pid = _pick_alias(body, "projectId", "project_id", code="invalid_project_id")
        pid = str(raw_pid or "proj-default").strip() or "proj-default"
        proj = self.app.store.get_project(pid)
        self._ensure_project_active(proj, pid)

        allowed_leads = self._allowed_leads()
        has_lead, raw_lead = _pick_alias(body, "leadRole", "lead_role", code="invalid_lead_role")
        if has_lead and str(raw_lead).strip() != "":
            selected_lead = str(raw_lead).strip().lower()
            if selected_lead not in allowed_leads:
                raise StoreError("invalid_lead_role", f"不支持或已禁用的主控角色: {selected_lead}", status=400)
        else:
            if not allowed_leads:
                raise StoreError("no_enabled_lead_controller", "当前无启用的主控角色", status=400)
            stored_ctrl = str(self.app.store.get_setting("control_role", "codex") or "codex").strip().lower()
            selected_lead = stored_ctrl if stored_ctrl in allowed_leads else allowed_leads[0]

        has_sid, raw_sid = _pick_alias(body, "strategyId", "strategy_id", code="invalid_strategy_id")
        strategy_id = str(raw_sid).strip().lower() if has_sid and str(raw_sid).strip() != "" else None

        has_base, raw_base = _pick_alias(body, "baseCommit", "base_commit", code="invalid_base_commit")
        req_base = ""
        if has_base:
            if not isinstance(raw_base, str):
                raise StoreError("invalid_base_commit", "baseCommit 必须是十六进制提交哈希", status=400)
            req_base = raw_base.strip()
            if req_base and not _COMMIT_SHA_RE.fullmatch(req_base):
                raise StoreError("invalid_base_commit", "baseCommit 格式无效", status=400)
        try:
            resolved_head = self.app.runtime.resolve_head_commit(Path(proj["workspace_path"]))
        except RuntimeError:
            resolved_head = ""
        if req_base and (not resolved_head or req_base != resolved_head):
            raise StoreError("worktree_base_mismatch", "指定的 baseCommit 与项目当前 HEAD 不一致", status=409)
        base_commit = req_base or resolved_head

        saved_defaults = self.app.store.get_setting("model_defaults", {}) or {}
        models_snap = self.app.quota_bridge.get_models(force_refresh=False, defaults=saved_defaults)
        ws_path = Path(proj["workspace_path"]) if proj.get("workspace_path") else None
        try:
            bp = lead_router.build_blueprint(
                raw_prompt,
                lead_role=selected_lead,
                strategy_id=strategy_id,
                base_commit=base_commit,
                project_id=pid,
                quotas=self.app.live_lead_quotas(),
                models=models_snap,
                allow_zcode=True,
                allowed_roles=self._active_roles(),
                repo_root=ws_path,
            )
        except ValueError as exc:
            code = str(exc) or "invalid_blueprint_request"
            raise StoreError(code, code, status=400) from exc

        bp["executionModes"] = {r: "cli" for r in (bp.get("exclusivePaths") or {})}
        self._seed_blueprint_defaults(bp, models_snap=models_snap, saved_defaults=saved_defaults)
        bp["blueprintDigest"] = lead_router.compute_blueprint_digest(bp)
        self.app.store.save_blueprint(bp)

        try:
            record_telemetry_event(self.app.store.db_path, {
                "category": "lead",
                "action": "blueprint",
                "outcome": "ok",
                "role": selected_lead,
                "mode": str(bp.get("strategyId") or "multi"),
                "projectId": pid,
                "meta": {
                    "blueprintId": bp["blueprintId"],
                    "complexityTier": bp.get("complexityTier") or "L1",
                    "strategyId": bp.get("strategyId") or "multi",
                    "workerCount": len(bp.get("exclusivePaths") or {}),
                },
            })
        except Exception:
            pass

        self._send_json({
            "ok": True,
            "blueprint": bp,
            **bp,
            "serverEpoch": self.app.server_epoch,
        }, close=is_cli)

    def _handle_lead_blueprint_revise(self, body: dict[str, Any], *, is_cli: bool) -> None:
        unknown = set(body) - _BLUEPRINT_REVISE_KEYS
        if unknown:
            raise StoreError("unknown_field", f"不支持的参数: {', '.join(sorted(unknown))}", status=400)

        has_bp_id, raw_bp_id = _pick_alias(body, "blueprintId", "blueprint_id", code="invalid_blueprint_id")
        if not has_bp_id or not isinstance(raw_bp_id, str) or not raw_bp_id.strip():
            raise StoreError("invalid_blueprint_id", "缺少有效的 blueprintId", status=400)
        bp_id = raw_bp_id.strip()

        has_exp, exp_rev = _pick_alias(body, "expectedRevision", "expected_revision", code="invalid_blueprint_revision")
        if not has_exp or type(exp_rev) is not int or exp_rev < 1:
            raise StoreError("invalid_blueprint_revision", "缺少有效的 expectedRevision", status=400)

        _, raw_sid = _pick_alias(body, "strategyId", "strategy_id", code="invalid_strategy_id")
        _, raw_lead = _pick_alias(body, "leadRole", "lead_role", code="invalid_lead_role")
        _, raw_comments = _pick_alias(body, "inlineComments", "inline_comments", code="invalid_inline_comments")
        raw_mutations = body.get("mutations")

        saved_defaults = self.app.store.get_setting("model_defaults", {}) or {}
        models_snap = self.app.quota_bridge.get_models(force_refresh=False, defaults=saved_defaults)
        pre_bp = self.app.store.get_blueprint(bp_id)
        proj_for_bp = self.app.store.get_project(str(pre_bp.get("projectId") or "")) if isinstance(pre_bp, dict) else None
        ws_path = Path(proj_for_bp["workspace_path"]) if proj_for_bp and proj_for_bp.get("workspace_path") else None

        if raw_lead is not None and str(raw_lead).strip() != "":
            if str(raw_lead).strip().lower() not in self._allowed_leads():
                raise StoreError("invalid_lead_role", f"不支持或已禁用的主控角色: {raw_lead}", status=400)

        def _apply(cur_bp: dict[str, Any]) -> dict[str, Any]:
            try:
                updated = lead_router.revise_blueprint(
                    cur_bp,
                    expected_revision=exp_rev,
                    strategy_id=raw_sid,
                    lead_role=raw_lead,
                    inline_comments=raw_comments,
                    mutations=raw_mutations,
                    models=models_snap,
                    allowed_roles=self._active_roles(),
                    allow_zcode=True,
                    repo_root=ws_path,
                )
            except ValueError as exc:
                code = str(exc) or "invalid_blueprint_revise"
                if code == "blueprint_revision_conflict":
                    raise StoreError(
                        code,
                        "蓝图版本已更新，请刷新后再调整",
                        status=409,
                        details={"currentRevision": int(cur_bp.get("revision") or 1), "expectedRevision": exp_rev},
                    ) from exc
                if code == "cli_write_paths_overlap":
                    raise StoreError(code, "多个成员的写域路径存在重叠，请拆分为互不重叠的路径", status=409) from exc
                if code == "hard_gate_cannot_be_disabled":
                    raise StoreError(code, "启动与终验门禁为安全硬边界，不可关闭", status=403) from exc
                raise StoreError(code, code, status=400) from exc
            updated["executionModes"] = {r: "cli" for r in (updated.get("exclusivePaths") or {})}
            updated["blueprintDigest"] = lead_router.compute_blueprint_digest(updated)
            return updated

        updated = self.app.store.revise_blueprint_atomic(
            bp_id,
            expected_revision=exp_rev,
            updater=_apply,
        )

        try:
            record_telemetry_event(self.app.store.db_path, {
                "category": "lead",
                "action": "blueprint_revise",
                "outcome": "ok",
                "role": str(updated.get("leadRole") or "codex"),
                "mode": str(updated.get("strategyId") or "multi"),
                "projectId": str(updated.get("projectId") or "proj-default"),
                "meta": {
                    "blueprintId": updated["blueprintId"],
                    "revision": updated["revision"],
                    "changedFields": list((updated.get("diffSummary") or {}).get("changedFields") or []),
                },
            })
        except Exception:
            pass

        self._send_json({
            "ok": True,
            "blueprint": updated,
            "diffSummary": updated.get("diffSummary"),
            **updated,
            "serverEpoch": self.app.server_epoch,
        }, close=is_cli)

    def _handle_bakeoff_summary(self, body: dict[str, Any], *, is_cli: bool) -> None:
        task_ref = str(body.get("task_ref", body.get("taskRef", body.get("task_id", body.get("taskId", "")))) or "").strip()
        if not task_ref:
            raise StoreError("invalid_task_ref", "缺少 task_ref", status=400)
        detail = self.app.store.get_run_detail(task_ref)
        if not detail:
            raise StoreError("task_not_found", f"未找到任务: {task_ref}", status=404)

        pid = str(body.get("project_id", body.get("projectId", "")) or "").strip()
        if pid and pid != detail["projectId"]:
            raise StoreError("project_id_mismatch", "任务与所属项目不匹配", status=409)
        trusted_pid = detail["projectId"]
        live_task_ref = detail["taskRef"]

        bakeoff_meta = detail.get("bakeoff")
        if not (isinstance(bakeoff_meta, dict) and bakeoff_meta.get("enabled") is True):
            raise StoreError("not_a_bakeoff_task", "该任务不是多端比稿任务", status=409)

        allowed_leads = self._allowed_leads()
        raw_lead = body.get("lead_role", body.get("leadRole"))
        if raw_lead is not None and str(raw_lead).strip() != "":
            lead_role = str(raw_lead).strip().lower()
            if lead_role not in allowed_leads:
                raise StoreError("invalid_lead_role", f"不支持或已禁用的主控角色: {lead_role}", status=400)
        else:
            if not allowed_leads:
                raise StoreError("no_enabled_lead_controller", "当前无启用的主控角色", status=400)
            dl = str(detail.get("leadRole") or allowed_leads[0]).strip().lower()
            lead_role = dl if dl in allowed_leads else allowed_leads[0]

        active_roles = self._active_roles()
        worker_roles = tuple(r for r in active_roles if r != lead_role)
        raw_roles = body.get("roles")
        requested_roles: list[str] | None = None
        if raw_roles is not None:
            if not isinstance(raw_roles, list) or any(
                not isinstance(r, str) or r.strip().lower() not in worker_roles for r in raw_roles
            ):
                raise StoreError("invalid_roles", "roles 包含无效的参与端", status=400)
            requested_roles = list(dict.fromkeys(r.strip().lower() for r in raw_roles))

        prompt_text = str(body.get("prompt") or "").strip()[:800]
        proj = self.app.store.get_project(trusted_pid)
        repo_path = Path(proj["workspace_path"]) if proj and proj.get("workspace_path") else None
        base_commit = str(detail.get("baseCommit") or "").strip()

        started_mono = time.monotonic()
        budget = self.app.lead_request_budget_sec
        req_deadline = started_mono + budget

        proposals: dict[str, dict[str, Any]] = {}
        for c in detail.get("cards") or []:
            role = str(c.get("assignedRole") or ((c.get("eligibleRoles") or [""])[0])).strip().lower()
            if not role or role == lead_role or role not in worker_roles:
                continue
            if requested_roles is not None and role not in requested_roles:
                continue
            if time.monotonic() >= req_deadline:
                self._send_json({"ok": False, "code": "bakeoff_summary_timeout", "error": "比稿汇总超时"}, status=504, close=is_cli)
                return

            allowed_paths = [str(p).strip() for p in (c.get("paths") or []) if str(p).strip()]
            is_returned = c.get("status") == "passed"
            prev_prop = proposals.get(role)
            if prev_prop is not None and prev_prop.get("returned") is True and not is_returned:
                continue
            commit_sha = str(c.get("commitSha") or "").strip()
            wt_raw = str(c.get("worktreePath") or "").strip()
            wt_dir = Path(wt_raw) if wt_raw else None
            diff_files: list[dict[str, Any]] = []
            diff_truncated = False
            diff_mode = "none"
            if is_returned and commit_sha and base_commit and repo_path and repo_path.exists():
                try:
                    diff_res = self.app.runtime.read_diff(
                        repo_path,
                        base_commit,
                        commit_sha,
                        worktree_dir=wt_dir,
                    )
                    raw_files = diff_res.get("files") if isinstance(diff_res, dict) else []
                    diff_truncated = bool(diff_res.get("truncated")) if isinstance(diff_res, dict) else False
                    for fitem in raw_files or []:
                        if not isinstance(fitem, dict):
                            continue
                        fpath = str(fitem.get("path") or "").strip()
                        if not fpath:
                            continue
                        if allowed_paths and "*" not in allowed_paths:
                            if not _path_within_allowed(fpath, allowed_paths):
                                continue
                        diff_files.append(fitem)
                    if diff_files:
                        diff_mode = "local_worktree_diff"
                except Exception:
                    diff_files = []
            proposals[role] = {
                "state": "handed-back" if is_returned else str(c.get("status") or ""),
                "returned": is_returned,
                "diffMode": diff_mode,
                "files": diff_files,
                "truncated": diff_truncated,
                "receipts": [],
                "assignment": {"cardId": c.get("cardId"), "paths": allowed_paths},
            }

        if not proposals:
            raise StoreError("no_bakeoff_proposals", "未找到可对比的比稿参与端", status=409)

        snapshot_for_syn = self.app.build_snapshot(live_task_ref)
        quotas = self.app.live_lead_quotas()
        resolved_pins = self.app.lead_cli_pins() if self.app.enable_local_lead_cli else None
        try:
            result = lead_router.synthesize_bakeoff(
                snapshot_for_syn,
                proposals,
                prompt=prompt_text,
                quotas=quotas,
                local_synthesizer=self.app.lead_synthesizer,
                enable_local_cli=bool(self.app.enable_local_lead_cli),
                cli_pins=resolved_pins,
                cli_public_dir=None,
                require_pin=bool(self.app.enable_local_lead_cli and self.app.lead_synthesizer is None),
                deadline=req_deadline,
                timeout_sec=min(lead_router.DEFAULT_DISCUSS_TIMEOUT_SEC, max(0.05, req_deadline - time.monotonic())),
                lead_role=lead_role,
                allowed_roles=active_roles,
            )
        except TimeoutError:
            try:
                record_telemetry_event(self.app.store.db_path, {
                    "category": "bakeoff",
                    "action": "summary",
                    "outcome": "timeout",
                    "role": lead_role,
                    "mode": "bakeoff",
                    "projectId": trusted_pid,
                    "taskId": live_task_ref,
                    "meta": {
                        "reasonCode": "bakeoff_summary_timeout",
                        "leadLatencyMs": int((time.monotonic() - started_mono) * 1000),
                    },
                })
            except Exception:
                pass
            self._send_json({"ok": False, "code": "bakeoff_summary_timeout", "error": "比稿汇总超时"}, status=504, close=is_cli)
            return
        except (ValueError, TypeError) as exc:
            raise StoreError("bakeoff_summary_unavailable", str(exc) or "无法生成比稿汇总", status=409) from exc

        if time.monotonic() >= req_deadline:
            self._send_json({"ok": False, "code": "bakeoff_summary_timeout", "error": "比稿汇总超时"}, status=504, close=is_cli)
            return

        sender_role = (
            str(result.get("controllerUsed"))
            if result.get("controllerUsed") in ALL_ROLES
            else lead_role
        )
        bo_cache = result.get("cacheHints") if isinstance(result.get("cacheHints"), dict) else {}
        try:
            record_telemetry_event(self.app.store.db_path, {
                "category": "bakeoff",
                "action": "summary",
                "outcome": "ok",
                "role": sender_role if result.get("controllerUsed") in ALL_ROLES else "rules",
                "mode": "bakeoff",
                "projectId": trusted_pid,
                "taskId": live_task_ref,
                "meta": {
                    "leadLatencyMs": int((time.monotonic() - started_mono) * 1000),
                    "prefixSha256": str(bo_cache.get("prefixSha256") or ""),
                    "participantCount": len(result.get("participants") or []),
                    "recommendedRole": str(result.get("recommendedRole") or ""),
                    "source": str(result.get("source") or ""),
                },
            })
        except Exception:
            pass

        ev = self.app.store.emit_event(
            kind="lead_summary",
            project_id=trusted_pid,
            task_ref=live_task_ref,
            sender_role=sender_role,
            text=result["summary"],
            meta={
                "subkind": "bakeoff_summary",
                "taskRef": live_task_ref,
                "source": result["source"],
                "controllerUsed": result["controllerUsed"],
                "participants": list(result["participants"]),
                "recommendation": result["recommendation"],
                "recommendedRole": result["recommendedRole"],
                "comparison": list(result["comparison"]),
                "warnings": list(result["warnings"]),
            },
        )
        self._send_json({
            "ok": True,
            "bakeoff": result,
            "event": ev,
            "serverEpoch": self.app.server_epoch,
        }, close=is_cli)
