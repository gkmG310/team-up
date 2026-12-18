"""Bounded in-memory failure fingerprint aggregation and slow-op observation.

Pure memory diagnostics for the daemon: separates external failures (upstream
limits, network/CLI timeouts and crashes) from internal daemon defects, groups
them by stable 12-char fingerprints, and keeps bounded sanitized evidence.
Slow operations are tracked separately in a ring buffer with per-kind stats.
"""
from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import math
import threading
from typing import Any

from trisession.readable_diff import _REDACTED, _SENSITIVE_KEY_RE, redact_secrets_only

MAX_INCIDENTS = 128
MAX_RECENT_CONTEXTS = 5
MAX_SLOW_OPS = 64
MAX_STACK_FRAMES = 16
MAX_SUMMARY_CHARS = 300
MAX_MESSAGE_CHARS = 2000
MAX_CONTEXT_DEPTH = 6
MAX_CONTEXT_ITEMS = 50
MAX_CONTEXT_STRING = 2000
MAX_SLOW_SAMPLES = 512
DEFAULT_SLOW_OP_THRESHOLDS: dict[str, float] = {
    "sqlite": 150.0,
    "git": 800.0,
    "http": 500.0,
}
DEFAULT_SLOW_OP_THRESHOLD = 500.0

_EXTERNAL_STATUS_CODES = frozenset((401, 403, 408, 425, 429))
_INTERNAL_MARKERS = (
    "internal_error",
    "internal",
    "daemon",
    "state_machine",
    "state_stuck",
    "stuck",
    "deadlock",
    "schema",
    "protocol",
    "invariant",
    "assertion",
    "uncaught",
    "unhandled",
    "traceback",
    "store_error",
    "corrupt",
    "契约违反",
    "内部",
    "状态机",
    "卡死",
    "死锁",
    "协议",
    "校验失败",
    "未捕获",
)
_EXTERNAL_MARKERS = (
    "rate_limit",
    "ratelimit",
    "too_many_requests",
    "429",
    "quota",
    "auth_failed",
    "unauthorized",
    "forbidden",
    "credential",
    "token_expired",
    "login_required",
    "timed_out",
    "timeout",
    "stalled",
    "stall",
    "network",
    "connection",
    "connect",
    "econn",
    "dns",
    "socket",
    "offline",
    "unreachable",
    "upstream",
    "headless_",
    "external",
    "cli_failed",
    "cli_exit",
    "cli_crash",
    "cli_timeout",
    "process_crash",
    "nonzero_exit",
    "exit_code",
    "限流",
    "超时",
    "网络",
    "外部",
    "崩退",
    "崩溃",
    "认证",
    "凭据",
    "额度",
    "断网",
)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_code(reason_code: Any) -> str:
    if reason_code is None:
        return ""
    text = str(reason_code).strip().casefold()
    return text.replace("-", "_").replace(" ", "_")


def _coerce_status(status_code: Any) -> int | None:
    if status_code is None or isinstance(status_code, bool):
        return None
    try:
        return int(status_code)
    except (TypeError, ValueError):
        return None


def classify_failure_scope(reason_code: str, *, status_code: int | None = None) -> str:
    """Classify a failure reason into ``'external'`` or ``'internal'``.

    HTTP 429 is an upstream limit; daemon 5xx responses are internal defects.
    Explicit internal signatures (state machine/deadlock/protocol/schema/
    uncaught exception/internal_error/daemon error) are never downgraded to
    external. Unknown failures default to ``'external'`` so daemon self-faults
    are only counted when actually identifiable.
    """
    status = _coerce_status(status_code)
    if status == 429:
        return "external"
    if status is not None and 500 <= status <= 599:
        return "internal"

    code = _normalize_code(reason_code)
    if code:
        if any(marker in code for marker in _INTERNAL_MARKERS):
            return "internal"
        if any(marker in code for marker in _EXTERNAL_MARKERS):
            return "external"
    if status in _EXTERNAL_STATUS_CODES:
        return "external"
    return "external"


def _redact_text(value: Any, *, limit: int = MAX_CONTEXT_STRING) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = redact_secrets_only(text)
    if len(text) > limit:
        return text[:limit]
    return text


def _sanitize_value(value: Any, *, depth: int = 0) -> Any:
    if depth > MAX_CONTEXT_DEPTH:
        return _redact_text(value, limit=200)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return str(value)
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            value = bytes(value).decode("utf-8", errors="replace")
        except Exception:
            return "[BINARY_REDACTED]"
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= MAX_CONTEXT_ITEMS:
                break
            clean_key = _redact_text(key, limit=200)
            if (
                isinstance(key, str)
                and _SENSITIVE_KEY_RE.search(key)
                and not isinstance(item, (bool, int, float, type(None)))
            ):
                result[clean_key] = _REDACTED
                continue
            result[clean_key] = _sanitize_value(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        if isinstance(value, (set, frozenset)):
            try:
                items = sorted(items, key=str)
            except Exception:
                pass
        return [_sanitize_value(item, depth=depth + 1) for item in items[:MAX_CONTEXT_ITEMS]]
    return _redact_text(value)


def _normalize_summary(message: str) -> str:
    text = " ".join(str(message or "").split())
    return text.casefold()[:MAX_SUMMARY_CHARS]


def _normalize_frames(stack_frames: Sequence[str] | None) -> list[str]:
    if not stack_frames:
        return []
    if isinstance(stack_frames, (str, bytes)):
        stack_frames = [stack_frames]  # type: ignore[list-item]
    frames: list[str] = []
    for raw in stack_frames:
        frame = " ".join(_redact_text(raw, limit=300).split())
        if frame:
            frames.append(frame)
        if len(frames) >= MAX_STACK_FRAMES:
            break
    return frames


def _fingerprint(scope: str, category: str, summary: str, frames: Sequence[str]) -> str:
    payload = "|".join((scope, category, summary, "|".join(frames[:3])))
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()[:12]


def _normalize_scope(scope: Any, category: str, status_code: int | None) -> str:
    value = str(scope or "").strip().casefold()
    if value in ("external", "internal"):
        return value
    return classify_failure_scope(category or value, status_code=status_code)


def _public_incident(record: Mapping[str, Any]) -> dict[str, Any]:
    out = {key: deepcopy(value) for key, value in record.items() if not key.startswith("_")}
    out["recentContexts"] = deepcopy(list(record.get("recentContexts") or []))
    return out


def _percentile_nearest_rank(values: Sequence[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(0, math.ceil(percentile * len(ordered)) - 1)
    rank = min(rank, len(ordered) - 1)
    return float(ordered[rank])


class DiagnosticsTracker:
    """Thread-safe bounded diagnostics store (pure memory, no persistence)."""

    def __init__(
        self,
        *,
        max_incidents: int = MAX_INCIDENTS,
        max_recent_contexts: int = MAX_RECENT_CONTEXTS,
        max_slow_ops: int = MAX_SLOW_OPS,
        slow_op_thresholds: Mapping[str, float] | None = None,
    ) -> None:
        self._max_incidents = max(1, int(max_incidents))
        self._max_recent_contexts = max(1, int(max_recent_contexts))
        self._max_slow_ops = max(1, int(max_slow_ops))
        self._thresholds: dict[str, float] = {
            str(key).casefold(): float(value)
            for key, value in DEFAULT_SLOW_OP_THRESHOLDS.items()
        }
        if slow_op_thresholds:
            for key, value in slow_op_thresholds.items():
                try:
                    self._thresholds[str(key).casefold()] = float(value)
                except (TypeError, ValueError):
                    continue
        self._lock = threading.RLock()
        self._seq = 0
        self._incidents: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._external_count = 0
        self._internal_count = 0
        self._total_incident_events = 0
        self._slow_ops: deque[dict[str, Any]] = deque(maxlen=self._max_slow_ops)
        self._slow_counts: dict[str, int] = {}
        self._slow_max_ms: dict[str, float] = {}
        self._slow_samples: dict[str, deque[float]] = {}

    def record_incident(
        self,
        *,
        scope: str,
        category: str,
        message: str,
        role: str = "",
        task_ref: str = "",
        card_id: str = "",
        stack_frames: Sequence[str] = (),
        status_code: int | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_status = _coerce_status(status_code)
        clean_scope = _normalize_scope(scope, str(category or ""), clean_status)
        clean_category = " ".join(_redact_text(category, limit=120).split()).casefold()
        clean_message = _redact_text(message, limit=MAX_MESSAGE_CHARS)
        summary = _normalize_summary(clean_message)
        frames = _normalize_frames(stack_frames)
        fingerprint = _fingerprint(clean_scope, clean_category, summary, frames)
        now = _utcnow()
        sanitized_context = _sanitize_value(context) if context is not None else {}
        if not isinstance(sanitized_context, dict):
            sanitized_context = {"value": sanitized_context}
        scene = {
            "seenAt": now,
            "role": _redact_text(role, limit=120),
            "taskRef": _redact_text(task_ref, limit=120),
            "cardId": _redact_text(card_id, limit=120),
            "statusCode": clean_status,
            "message": clean_message[:500],
            "context": sanitized_context,
        }
        for context_key, context_value in sanitized_context.items():
            if context_key not in scene:
                scene[context_key] = deepcopy(context_value)

        with self._lock:
            self._seq += 1
            seq = self._seq
            self._total_incident_events += 1
            if clean_scope == "internal":
                self._internal_count += 1
            else:
                self._external_count += 1

            record = self._incidents.get(fingerprint)
            if record is None:
                record = {
                    "fingerprint": fingerprint,
                    "scope": clean_scope,
                    "category": clean_category,
                    "summary": summary,
                    "message": clean_message,
                    "count": 0,
                    "firstSeen": now,
                    "lastSeen": now,
                    "statusCode": clean_status,
                    "role": _redact_text(role, limit=120),
                    "taskRef": _redact_text(task_ref, limit=120),
                    "cardId": _redact_text(card_id, limit=120),
                    "stackFrames": frames,
                    "recentContexts": [],
                    "_lastSeq": seq,
                }
                self._incidents[fingerprint] = record
            else:
                self._incidents.move_to_end(fingerprint)
                record["lastSeen"] = now
                record["message"] = clean_message
                record["statusCode"] = clean_status if clean_status is not None else record.get("statusCode")
                record["role"] = _redact_text(role, limit=120)
                record["taskRef"] = _redact_text(task_ref, limit=120)
                record["cardId"] = _redact_text(card_id, limit=120)
                if frames:
                    record["stackFrames"] = frames
                record["_lastSeq"] = seq

            record["count"] = int(record["count"]) + 1
            recent = record["recentContexts"]
            recent.append(scene)
            if len(recent) > self._max_recent_contexts:
                del recent[: len(recent) - self._max_recent_contexts]

            while len(self._incidents) > self._max_incidents:
                self._incidents.popitem(last=False)

            return _public_incident(record)

    def record_slow_op(
        self,
        *,
        kind: str,
        op: str,
        duration_ms: float,
        threshold_ms: float | None = None,
        target: str = "",
        active_counts: Mapping[str, Any] | None = None,
        ok: bool = True,
    ) -> dict[str, Any] | None:
        try:
            duration = float(duration_ms)
        except (TypeError, ValueError):
            return None
        if math.isnan(duration) or math.isinf(duration):
            return None
        clean_kind = str(kind or "").strip().casefold()
        if threshold_ms is None:
            threshold = self._thresholds.get(clean_kind, DEFAULT_SLOW_OP_THRESHOLD)
        else:
            try:
                threshold = float(threshold_ms)
            except (TypeError, ValueError):
                return None
            if math.isnan(threshold) or math.isinf(threshold):
                return None
        if duration < threshold:
            return None

        clean_target = _redact_text(target, limit=500)
        clean_counts = _sanitize_value(active_counts) if active_counts is not None else {}
        if not isinstance(clean_counts, dict):
            clean_counts = {"value": clean_counts}
        entry = {
            "kind": clean_kind,
            "op": _redact_text(op, limit=200),
            "durationMs": duration,
            "thresholdMs": threshold,
            "target": clean_target,
            "activeCounts": clean_counts,
            "ok": bool(ok),
            "ts": _utcnow(),
        }

        with self._lock:
            self._slow_ops.append(entry)
            self._slow_counts[clean_kind] = self._slow_counts.get(clean_kind, 0) + 1
            previous_max = self._slow_max_ms.get(clean_kind)
            if previous_max is None or duration > previous_max:
                self._slow_max_ms[clean_kind] = duration
            samples = self._slow_samples.get(clean_kind)
            if samples is None:
                samples = deque(maxlen=MAX_SLOW_SAMPLES)
                self._slow_samples[clean_kind] = samples
            samples.append(duration)
            return deepcopy(entry)

    def _slow_op_stats_locked(self) -> dict[str, dict[str, Any]]:
        stats: dict[str, dict[str, Any]] = {}
        for kind in sorted(self._slow_counts):
            samples = list(self._slow_samples.get(kind) or ())
            stats[kind] = {
                "count": int(self._slow_counts.get(kind, 0)),
                "maxMs": float(self._slow_max_ms.get(kind, 0.0)),
                "p95Ms": _percentile_nearest_rank(samples, 0.95),
            }
        return stats

    def snapshot(self, *, limit_incidents: int = 20, limit_slow_ops: int = 20) -> dict[str, Any]:
        try:
            incident_limit = max(0, int(limit_incidents))
        except (TypeError, ValueError):
            incident_limit = 20
        try:
            slow_limit = max(0, int(limit_slow_ops))
        except (TypeError, ValueError):
            slow_limit = 20
        with self._lock:
            ordered = sorted(
                self._incidents.values(),
                key=lambda item: int(item.get("_lastSeq", 0)),
                reverse=True,
            )
            incidents = [_public_incident(item) for item in ordered[:incident_limit]]
            recent_slow = list(self._slow_ops)
            if slow_limit == 0:
                slow_ops: list[dict[str, Any]] = []
            else:
                slow_ops = [deepcopy(item) for item in reversed(recent_slow[-slow_limit:])]
            return {
                "externalCount": int(self._external_count),
                "internalCount": int(self._internal_count),
                "totalIncidentEvents": int(self._total_incident_events),
                "incidents": incidents,
                "slowOps": slow_ops,
                "slowOpStats": self._slow_op_stats_locked(),
            }
