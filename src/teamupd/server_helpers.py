"""Stateless and request helper symbols extracted from the Team Up HTTP server."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import threading
import traceback
from typing import Any

from trisession import lead_router
from trisession.readable_diff import redact_secrets_only

from . import resolve_runtime_root
from .store import StoreError

_SERVER_REPO_ROOT = resolve_runtime_root()
_GZIP_COMPRESSIBLE_SUFFIXES = frozenset((".js", ".css", ".html", ".json", ".svg"))
_GZIP_CACHE_MAX_ITEMS = 32


def _extract_compact_exception_frames(exc: BaseException | None, *, limit: int = 8) -> list[str]:
    if exc is None:
        return []
    collected: list[str] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        tb = cur.__traceback__
        if tb is not None:
            for frame in traceback.extract_tb(tb):
                raw_file = str(frame.filename or "")
                label = Path(raw_file).name if raw_file else "<unknown>"
                try:
                    rel = Path(raw_file).resolve().relative_to(_SERVER_REPO_ROOT)
                    label = rel.as_posix()
                except (OSError, ValueError):
                    pass
                entry = redact_secrets_only(f"{label}:{frame.lineno} in {frame.name}")
                collected.append(" ".join(entry.split())[:200])
        nxt = cur.__cause__
        if nxt is None and not cur.__suppress_context__:
            nxt = cur.__context__
        cur = nxt
    return collected[-max(1, limit):]


def _idempotency_token(body: dict[str, Any], *keys: str) -> str:
    if not isinstance(body, dict):
        return ""
    for key in keys:
        raw = body.get(key)
        if raw is None or isinstance(raw, (dict, list, bool)):
            continue
        text = str(raw).strip()
        if text:
            return text
    return ""


def _canonical_idempotency_fingerprint(
    *,
    action: str,
    task_ref: str = "",
    card_id: str = "",
    expected_dispatch_id: str = "",
    client_request_id: str = "",
    extra: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "action": str(action or "").strip().lower(),
        "task_ref": str(task_ref or "").strip(),
        "card_id": str(card_id or "").strip(),
        "expected_dispatch_id": str(expected_dispatch_id or "").strip(),
        "clientRequestId": str(client_request_id or "").strip(),
    }
    if extra:
        for key in sorted(extra):
            value = extra[key]
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                payload[str(key)] = [str(item) for item in value]
            else:
                payload[str(key)] = str(value)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_client_discussion_state(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("invalid_discussion_state")
    locked = raw.get("dispatchLocked", False)
    if not isinstance(locked, bool):
        raise ValueError("invalid_discussion_state")
    raw_constraints = raw.get("constraints", [])
    if not isinstance(raw_constraints, list) or len(raw_constraints) > 32:
        raise ValueError("invalid_discussion_state")
    constraints: list[str] = []
    for item in raw_constraints:
        if not isinstance(item, str):
            raise ValueError("invalid_discussion_state")
        cleaned = lead_router.sanitize_draft_text(item, max_chars=200)
        if cleaned and cleaned not in constraints and len(constraints) < 24:
            constraints.append(cleaned)
    raw_goal = raw.get("pinnedGoal", "")
    if raw_goal is not None and not isinstance(raw_goal, str):
        raise ValueError("invalid_discussion_state")
    goal = lead_router.sanitize_draft_text(raw_goal or "", max_chars=120)
    return {"dispatchLocked": locked, "constraints": constraints, "pinnedGoal": goal}


def _parse_optional_bool(
    body: dict[str, Any],
    keys: tuple[str, ...],
    *,
    default: bool,
    field_name: str,
) -> bool:
    """Strictly parse an optional boolean HTTP parameter across camelCase/snake_case aliases."""
    present = [(key, body[key]) for key in keys if key in body]
    if not present:
        return default
    parsed: list[bool] = []
    for _key, raw in present:
        if isinstance(raw, bool):
            parsed.append(raw)
            continue
        if isinstance(raw, str):
            low = raw.strip().lower()
            if low in ("true", "1", "yes"):
                parsed.append(True)
                continue
            if low in ("false", "0", "no"):
                parsed.append(False)
                continue
        raise StoreError("invalid_mcp_param", f"{field_name} 必须为布尔值", status=400)
    if len(set(parsed)) > 1:
        raise StoreError("invalid_mcp_param", f"{field_name} 参数冲突，必须为一致的布尔值", status=400)
    return parsed[0]


def _normalize_exclusive_paths(raw: object) -> list[str]:
    if isinstance(raw, str):
        s = raw.strip()
        return [s] if s else []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if isinstance(x, str) and x.strip()]
    return []


def _pick_alias(body: dict[str, Any], camel: str, snake: str, *, code: str) -> tuple[bool, Any]:
    """Return (present, value) while rejecting conflicting camelCase/snake_case duplicates."""
    has_c = camel in body and body[camel] is not None
    has_s = snake in body and body[snake] is not None
    if has_c and has_s:
        vc, vs = body[camel], body[snake]
        if type(vc) is not type(vs) or vc != vs:
            raise StoreError(code, f"参数 {camel} 与 {snake} 冲突", status=400)
        return True, vc
    if has_c:
        return True, body[camel]
    if has_s:
        return True, body[snake]
    return False, None


class EventBroadcaster:
    """Lightweight condition-variable broadcaster for instant SSE wake-ups (persisted + ephemeral live progress)."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._seq = 0
        self._live_tick = 0

    def notify(self, ev: dict[str, Any]) -> None:
        with self._cond:
            self._seq = max(self._seq, int(ev.get("seq") or 0))
            self._cond.notify_all()

    def notify_live_progress(self) -> None:
        with self._cond:
            self._live_tick += 1
            self._cond.notify_all()

    def wait_after(self, seq: int, live_tick: int = 0, timeout: float = 15.0) -> tuple[int, int]:
        with self._cond:
            if self._seq > seq or self._live_tick > live_tick:
                return self._seq, self._live_tick
            self._cond.wait(timeout=timeout)
            return self._seq, self._live_tick


def _accepts_gzip(header_value: str) -> bool:
    for part in str(header_value or "").split(","):
        name, sep, params = part.strip().lower().partition(";")
        if name.strip() != "gzip":
            continue
        allowed = True
        if sep:
            for param in params.split(";"):
                key, eq, val = param.strip().partition("=")
                if eq and key.strip().lower() == "q":
                    try:
                        q_val = float(val.strip())
                        if not math.isfinite(q_val) or q_val <= 0.0 or q_val > 1.0:
                            allowed = False
                    except ValueError:
                        allowed = False
        if allowed:
            return True
    return False
