"""Decoupled in-memory event bus and SSE framing for group chat progress events (BE-02)."""
from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Callable
import copy
from datetime import datetime, timezone
import json
import threading
import uuid

EVENT_KINDS: frozenset[str] = frozenset(
    {
        "lead_thinking",
        "lead_plan",
        "worker_claimed",
        "worker_progress",
        "worker_blocked",
        "worker_handback",
        "user_followup",
        "lead_summary",
        "workbench_sync",
        "approval_decided",
    }
)

MAX_TEXT_LEN = 4000
DEFAULT_CAPACITY = 2000
MAX_FIELD_LEN = 128
MAX_TS_LEN = 64


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _strip_control_chars(text: str, *, preserve_newlines_tabs: bool) -> str:
    if preserve_newlines_tabs:
        return "".join(
            ch for ch in text if (ord(ch) >= 32 and ord(ch) != 127) or ch in ("\n", "\t")
        )
    return "".join(ch for ch in text if ord(ch) >= 32 and ord(ch) != 127)


def _validate_identifier(value: object, field: str, max_len: int = MAX_FIELD_LEN) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field}_must_be_str")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{field}_contains_control_chars")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field}_empty")
    if len(cleaned) > max_len:
        raise ValueError(f"{field}_too_long")
    return cleaned


def _sanitize_text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("text_must_be_str")
    cleaned = _strip_control_chars(value, preserve_newlines_tabs=True)
    if len(cleaned) > MAX_TEXT_LEN:
        return cleaned[:MAX_TEXT_LEN]
    return cleaned


def _validate_meta(meta: object) -> dict:
    if meta is None:
        return {}
    if not isinstance(meta, dict):
        raise ValueError("meta_must_be_dict")
    cloned = copy.deepcopy(meta)
    try:
        json.dumps(cloned, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError("meta_not_json_serializable") from exc
    return cloned


class ChatEventBus:
    """Thread-safe bounded ring buffer for chat progress events with optional persistence hook."""

    def __init__(
        self,
        capacity: int = DEFAULT_CAPACITY,
        persist_fn: Callable[[dict], object] | None = None,
    ) -> None:
        if type(capacity) is not int or capacity <= 0:
            raise ValueError("capacity_must_be_positive_int")
        if persist_fn is not None and not callable(persist_fn):
            raise ValueError("persist_fn_must_be_callable")
        self._capacity = capacity
        self._dedup_capacity = max(capacity * 4, 8000)
        self._persist_fn = persist_fn
        self._lock = threading.RLock()
        self._ring: deque[dict] = deque()
        self._seen_ids: OrderedDict[str, dict] = OrderedDict()
        self._seq = 0
        self._evicted_max_seq = 0

    def publish(
        self,
        *,
        project_id: str,
        task_id: str,
        sender_role: str,
        kind: str,
        text: str,
        meta: dict | None = None,
        event_id: str | None = None,
        ts: str | None = None,
    ) -> dict:
        clean_project_id = _validate_identifier(project_id, "project_id")
        clean_task_id = _validate_identifier(task_id, "task_id")
        clean_sender_role = _validate_identifier(sender_role, "sender_role")
        if not isinstance(kind, str) or kind not in EVENT_KINDS:
            raise ValueError("invalid_event_kind")
        clean_text = _sanitize_text(text)
        clean_meta = _validate_meta(meta)
        clean_event_id = (
            f"evt-{uuid.uuid4().hex[:16]}"
            if event_id is None
            else _validate_identifier(event_id, "event_id")
        )
        clean_ts = _utc_now() if ts is None else _validate_identifier(ts, "ts", MAX_TS_LEN)

        persist_fn = self._persist_fn
        with self._lock:
            existing = self._seen_ids.get(clean_event_id)
            if existing is not None:
                self._seen_ids.move_to_end(clean_event_id)
                return copy.deepcopy(existing)

            self._seq += 1
            event = {
                "id": clean_event_id,
                "seq": self._seq,
                "ts": clean_ts,
                "projectId": clean_project_id,
                "taskId": clean_task_id,
                "senderRole": clean_sender_role,
                "kind": kind,
                "text": clean_text,
                "meta": clean_meta,
            }

            if len(self._ring) >= self._capacity:
                evicted = self._ring.popleft()
                if evicted["seq"] > self._evicted_max_seq:
                    self._evicted_max_seq = evicted["seq"]

            self._ring.append(event)
            if len(self._seen_ids) >= self._dedup_capacity:
                self._seen_ids.popitem(last=False)
            self._seen_ids[clean_event_id] = event
            result_event = copy.deepcopy(event)

        if persist_fn is not None:
            try:
                persist_fn(copy.deepcopy(result_event))
            except Exception:
                pass

        return result_event

    def reassign_task_project(self, task_ids: tuple[str, ...], project_id: str) -> None:
        """Preserve sequence and receipt IDs when a task changes its workbench project."""
        with self._lock:
            for event in self._ring:
                if event["taskId"] in task_ids:
                    event["projectId"] = project_id
            for event in self._seen_ids.values():
                if event["taskId"] in task_ids:
                    event["projectId"] = project_id

    def since(
        self,
        cursor_id: int = 0,
        *,
        project_id: str | None = None,
        task_id: str | None = None,
        limit: int = 200,
    ) -> list[dict]:
        return self.replay_info(
            cursor_id,
            project_id=project_id,
            task_id=task_id,
            limit=limit,
        )["events"]

    def replay_info(
        self,
        cursor_id: int = 0,
        *,
        project_id: str | None = None,
        task_id: str | None = None,
        limit: int = 200,
    ) -> dict:
        if type(cursor_id) is not int or cursor_id < 0:
            raise ValueError("cursor_id_must_be_non_negative_int")
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit_must_be_positive_int")
        clean_project = (
            None if project_id is None else _validate_identifier(project_id, "project_id")
        )
        clean_task = None if task_id is None else _validate_identifier(task_id, "task_id")

        with self._lock:
            matched: list[dict] = []
            for event in self._ring:
                if event["seq"] <= cursor_id:
                    continue
                if clean_project is not None and event["projectId"] != clean_project:
                    continue
                if clean_task is not None and event["taskId"] != clean_task:
                    continue
                matched.append(copy.deepcopy(event))
                if len(matched) >= limit:
                    break

            oldest_seq = self._ring[0]["seq"] if self._ring else None
            reset_required = cursor_id > self._seq
            fell_behind = reset_required or (
                self._evicted_max_seq > 0 and cursor_id < self._evicted_max_seq
            )
            return {
                "events": matched,
                "fell_behind": fell_behind,
                "resetRequired": reset_required,
                "latest_seq": self._seq,
                "oldest_seq": oldest_seq,
                "evicted_through_seq": self._evicted_max_seq,
            }


def format_sse(event: dict, *, retry_ms: int = 3000) -> str:
    """Format an event dict into a single SSE frame hardened against header injection."""
    if not isinstance(event, dict):
        raise ValueError("event_must_be_dict")
    if type(retry_ms) is not int or retry_ms < 0:
        raise ValueError("retry_ms_must_be_non_negative_int")

    seq = event.get("seq")
    if type(seq) is not int or seq < 0:
        raise ValueError("invalid_sse_seq")

    kind = event.get("kind")
    if not isinstance(kind, str) or kind not in EVENT_KINDS:
        raise ValueError("invalid_sse_kind")

    if "event" in event:
        raw_ev = event["event"]
        if not isinstance(raw_ev, str) or raw_ev != kind:
            raise ValueError("invalid_sse_event_field")

    if "id" in event:
        raw_id = event["id"]
        if not isinstance(raw_id, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_id):
            raise ValueError("invalid_sse_id_field")

    payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    payload = payload.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return f"retry: {retry_ms}\nid: {seq}\nevent: {kind}\ndata: {payload}\n\n"


def format_sse_heartbeat() -> str:
    """Return an SSE comment keepalive frame."""
    return ": keepalive\n\n"
