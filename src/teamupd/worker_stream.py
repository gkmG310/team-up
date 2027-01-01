"""JSONL stream framing, redaction, and provider failure classification."""
from __future__ import annotations

from collections import deque
import json
import re
from typing import Any

from trisession.readable_diff import (
    _NUMERIC_TOKEN_METRIC_KEYS,
    _PEM_BEGIN_RE,
    _PEM_END_RE,
    _SENSITIVE_KEY_RE,
    _is_llm_token_metric_key,
    _is_safe_token_usage_value,
    redact_secrets_only,
)


_QUOTA_ERROR = re.compile(
    r"\b(?:http(?:\s+status)?|status(?:[ _-]?code)?|error(?:[ _-]?code)?|code)\s*[:=#(]?\s*429\b|"
    r"(?<![A-Za-z0-9_./\\-])(?:provider\.go-limit|gousagelimiterror|usage\s+limit\s+reached|"
    r"rate[ _-]?limit(?:_exceeded|\s+(?:exceeded|reached))|"
    r"insufficient_quota|quota\s+exceeded|too\s+many\s+requests)(?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9_])",
    re.I,
)
_AUTH_ERROR = re.compile(
    r"\b(?:http(?:\s+status)?|status(?:[ _-]?code)?|error(?:[ _-]?code)?|code)\s*[:=#(]?\s*(?:401|403)\b|"
    r"\b403\s+forbidden\b|\b401\s+unauthorized\b|"
    r"(?<![A-Za-z0-9_./\\-])(?:invalid_api_key|authentication_error|unauthorized|token\s+expired|"
    r"(?:invalid|missing|incorrect|expired|bad)\s+api[ _-]?key|"
    r"api[ _-]?key\s+(?:is\s+)?(?:invalid|missing|incorrect|expired|required|not\s+set))(?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9_])",
    re.I,
)
_PLAIN_OTHER_HTTP_ERROR = re.compile(
    r"\b(?:http(?:\s+status)?|status(?:[ _-]?code)?)\s*[:=#(]?\s*"
    r"(?!(?:401|403|429)\b)[45]\d{2}\b|"
    r"\b(?!(?:401|403|429)\b)[45]\d{2}\s+(?:"
    r"internal\s+server\s+error|bad\s+gateway|service\s+unavailable|gateway\s+timeout|"
    r"bad\s+request|not\s+found|request\s+timeout|conflict|payload\s+too\s+large|"
    r"unprocessable\s+(?:entity|content)"
    r")\b",
    re.I,
)
_RESET_HINT = re.compile(
    r"(?:\d{1,4}[- ]hours?,?\s*)?resets in\s+(?:\d{1,8}\s*(?:hours?|minutes?|seconds?|[hmsd])\s*){1,4}", re.I,
)
_TOOL_EVENT_TYPES = frozenset((
    "tool_use", "tool_result", "tool_call", "tool.updated", "tool.start",
    "item.started", "item.completed", "part.started", "part.delta", "part.upserted",
))
_EXPLICIT_TOOL_PHASES = frozenset(("editing", "reading", "running_cmd", "testing"))
_QUOTA_EARLY_STOP_MIN_RETRY_MS = 60000
_DIAGNOSTIC_TAIL_LIMIT = 3072
_REDACT_INPUT_LIMIT = 16384
_STREAM_TAIL_WINDOW_CHARS = 16384
_MULTILINE_JSON_MAX_CHARS = 65536
_MULTILINE_JSON_MAX_LINES = 512
_UNPARSEABLE_JSON_MARKER = "[unparseable JSON diagnostic omitted]"
_TRUNCATION_MARKER = "...[truncated]..."
_SENSITIVE_JSON_KEY_SUFFIX_RE = re.compile(r"(?:^|[_-])key$", re.I)
_JSON_STRING_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"')
_JSON_OUT_SPECIAL_RE = re.compile(r'["{}\[\]]')
_JSON_IN_SPECIAL_RE = re.compile(r'["\\]')
_HTTP_STATUS_TEXT_RE = re.compile(
    r"\b(?:http(?:\s+status)?|status(?:[ _-]?code)?)\s*[:=#(]?\s*(?:401|403|429)\b|"
    r"\b403\s+forbidden\b|\b401\s+unauthorized\b|\b429\s+too\s+many\s+requests\b",
    re.I,
)



def _head_tail_truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(_TRUNCATION_MARKER):
        return text[:limit]
    tail_len = (limit - len(_TRUNCATION_MARKER)) // 2
    head_len = limit - len(_TRUNCATION_MARKER) - tail_len
    tail = text[-tail_len:] if tail_len else ""
    return text[:head_len] + _TRUNCATION_MARKER + tail


def _redact_text_with_pem_state(text: str, pem_state: dict[str, bool]) -> tuple[str, bool]:
    """Redact text line-by-line carrying cross-frame multi-line PEM state.

    Returns `(redacted_text, unmatched_end)` where `unmatched_end` reports an orphan END marker
    encountered outside an active PEM block.
    """
    unmatched_end = False
    out_lines: list[str] = []
    for line in text.split("\n"):
        if pem_state.get("in_pem"):
            out_lines.append("[SECRET_REDACTED]")
            if _PEM_END_RE.search(line):
                pem_state["in_pem"] = False
            continue
        begin_match = _PEM_BEGIN_RE.search(line)
        if begin_match is not None:
            out_lines.append("[SECRET_REDACTED]")
            if _PEM_END_RE.search(line, begin_match.end()) is None:
                pem_state["in_pem"] = True
            continue
        if _PEM_END_RE.search(line):
            unmatched_end = True
            out_lines.append("[SECRET_REDACTED]")
            continue
        out_lines.append(redact_secrets_only(_head_tail_truncate(line, _REDACT_INPUT_LIMIT)))
    return "\n".join(out_lines), unmatched_end


def _redact_json_value(
    value: Any, key: str = "", *, _depth: int = 0, pem_state: dict[str, bool] | None = None,
) -> Any:
    if pem_state is None:
        pem_state = {"in_pem": False}
    if key and _is_llm_token_metric_key(key) and _is_safe_token_usage_value(value):
        return value
    normalized_key = key.casefold()
    numeric_metric = normalized_key in _NUMERIC_TOKEN_METRIC_KEYS and (
        (isinstance(value, int) and not isinstance(value, bool))
        or (
            isinstance(value, str)
            and value.isascii()
            and bool(re.fullmatch(r"[0-9]+", value))
        )
    )
    if key and not numeric_metric and (
        _SENSITIVE_KEY_RE.search(key) or _SENSITIVE_JSON_KEY_SUFFIX_RE.search(key)
    ):
        return "[SECRET_REDACTED]"
    if isinstance(value, dict):
        return {
            k: _redact_json_value(v, str(k), _depth=_depth + 1, pem_state=pem_state)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            _redact_json_value(item, _depth=_depth + 1, pem_state=pem_state)
            for item in value
        ]
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if _depth < 6 and len(stripped) <= _REDACT_INPUT_LIMIT and (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    ):
        try:
            nested = json.loads(stripped)
        except ValueError:
            nested = None
        if isinstance(nested, (dict, list)):
            return json.dumps(
                _redact_json_value(nested, _depth=_depth + 1, pem_state=pem_state),
                ensure_ascii=False,
            )
    redacted, unmatched_end = _redact_text_with_pem_state(value, pem_state)
    if unmatched_end:
        pem_state["unmatched_end"] = True
    return redacted


def _cap_json_strings(value: Any, limit: int) -> Any:
    if isinstance(value, dict):
        return {k: _cap_json_strings(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_cap_json_strings(item, limit) for item in value]
    if isinstance(value, str) and len(value) > max(64, limit):
        return _head_tail_truncate(value, max(64, limit))
    return value


def _fit_json_diagnostic_line(value: Any) -> str:
    serialized = json.dumps(value, ensure_ascii=False)
    if len(serialized) <= _DIAGNOSTIC_TAIL_LIMIT:
        return serialized
    low, high = 0, _REDACT_INPUT_LIMIT
    best = ""
    while low <= high:
        middle = (low + high) // 2
        candidate = json.dumps(_cap_json_strings(value, middle), ensure_ascii=False)
        if len(candidate) <= _DIAGNOSTIC_TAIL_LIMIT:
            best = candidate
            low = middle + 1
        else:
            high = middle - 1
    if best:
        return best
    if isinstance(value, dict):
        event_type = str(value.get("type") or "diagnostic")[:64]
        return json.dumps({"type": event_type, "truncated": True}, ensure_ascii=False)
    return json.dumps([], ensure_ascii=False)


def _scan_json_struct(
    line: str, depth: int = 0, in_string: bool = False, escape: bool = False,
) -> tuple[int, bool, bool]:
    """Track `{}`/`[]` depth across a physical line with JSON string/escape awareness."""
    if not in_string and not escape:
        stripped = _JSON_STRING_TOKEN_RE.sub("", line)
        if '"' not in stripped and "\\" not in stripped:
            return (
                depth
                + stripped.count("{") + stripped.count("[")
                - stripped.count("}") - stripped.count("]"),
                False,
                False,
            )
    idx = 0
    length = len(line)
    if escape:
        idx = 1
        escape = False
    while idx < length:
        if in_string:
            match = _JSON_IN_SPECIAL_RE.search(line, idx)
            if match is None:
                return depth, True, False
            if match.group() == "\\":
                if match.end() >= length:
                    return depth, True, True
                idx = match.end() + 1
            else:
                in_string = False
                idx = match.end()
            continue
        match = _JSON_OUT_SPECIAL_RE.search(line, idx)
        if match is None:
            return depth, False, False
        char = match.group()
        if char == '"':
            in_string = True
        elif char == "{" or char == "[":
            depth += 1
        else:
            depth -= 1
        idx = match.end()
    return depth, in_string, False


def _advance_pem_state_light(line: str, in_pem: bool) -> bool:
    if in_pem:
        return _PEM_END_RE.search(line) is None
    begin_match = _PEM_BEGIN_RE.search(line)
    if begin_match is not None:
        return _PEM_END_RE.search(line, begin_match.end()) is None
    return False


def _advance_pem_state_from_obj(value: Any, in_pem: bool, *, _depth: int = 0) -> bool:
    """Advance cross-frame PEM state from decoded JSON leaves (including nested JSON strings)."""
    if isinstance(value, dict):
        for item in value.values():
            in_pem = _advance_pem_state_from_obj(item, in_pem, _depth=_depth + 1)
        return in_pem
    if isinstance(value, list):
        for item in value:
            in_pem = _advance_pem_state_from_obj(item, in_pem, _depth=_depth + 1)
        return in_pem
    if not isinstance(value, str):
        return in_pem
    text = value
    # Fast path: markers always contain the literal word PRIVATE (even when spaces are \u0020-escaped
    # outside nested JSON); no marker means in_pem stays unchanged and no regex needs to run.
    if "PRIVATE" not in text and "\\u" not in text:
        return in_pem
    stripped = text.strip()
    if _depth < 6 and len(stripped) <= _REDACT_INPUT_LIMIT and (
        (stripped.startswith("{") and stripped.endswith("}"))
        or (stripped.startswith("[") and stripped.endswith("]"))
    ):
        try:
            nested = json.loads(stripped)
        except ValueError:
            nested = None
        if isinstance(nested, (dict, list)):
            return _advance_pem_state_from_obj(nested, in_pem, _depth=_depth + 1)
    if "PRIVATE KEY" not in text:
        return in_pem
    for line in text.split("\n"):
        in_pem = _advance_pem_state_light(line, in_pem)
    return in_pem


def _advance_pem_state_from_raw_json_line(line: str, in_pem: bool) -> bool:
    """Advance PEM state from raw JSON line text without buffering the whole block."""
    if "PRIVATE" not in line and "\\u" not in line:
        return in_pem
    matched = False
    for match in _JSON_STRING_TOKEN_RE.finditer(line):
        matched = True
        try:
            decoded = json.loads(match.group(0))
        except ValueError:
            continue
        if isinstance(decoded, str):
            in_pem = _advance_pem_state_from_obj(decoded, in_pem)
    if not matched:
        return _advance_pem_state_light(line, in_pem)
    return in_pem


def _signal_from_provider_info(info: dict[str, Any]) -> dict[str, Any] | None:
    if _provider_error_strength(info) < 2:
        return None
    signal: dict[str, Any] = {"type": "error"}
    status_code = info.get("status_code")
    if status_code is not None:
        signal["status"] = status_code
    retry_after_ms = info.get("retry_after_ms")
    if retry_after_ms is not None:
        signal["retryAfterMs"] = retry_after_ms
    semantic_text = str(info.get("semantic_text") or "")
    quota_hit = status_code == 429 or bool(_QUOTA_ERROR.search(semantic_text))
    auth_hit = status_code in (401, 403) or bool(_AUTH_ERROR.search(semantic_text))
    if quota_hit:
        signal["code"] = "rate_limit_exceeded"
    elif auth_hit:
        signal["code"] = "invalid_api_key"
    return signal


class _OversizedJsonTracker:
    """Stream JSON tokens line-by-line to extract authoritative fields in O(1) memory."""

    _AUTHORITATIVE_PATHS = frozenset((
        (),
        ("error",),
        ("result",),
        ("projection",),
        ("reason",),
        ("response",),
        ("error", "data"),
        ("error", "response"),
        ("result", "error"),
    ))
    _STATUS_KEYS = ("status", "statusCode", "status_code", "httpStatus", "http_status", "code")
    _RETRY_KEYS = ("retryAfterMs", "retry_after_ms")
    _SEMANTIC_KEYS = frozenset(("type", "name", "code", "message"))
    _TRACKED_KEYS = frozenset(_STATUS_KEYS + _RETRY_KEYS + ("type", "name", "message", "is_error"))
    _STATUS_PRIORITY = (
        ("error",),
        ("error", "data"),
        ("error", "response"),
        ("response",),
        ("result", "error"),
        ("result",),
        (),
    )
    _KEY_LIMIT = 64
    _VALUE_LIMIT = 128
    _SEMANTIC_CHUNK = 1024
    _SEMANTIC_OVERLAP = 256

    def __init__(self) -> None:
        self._stack: list[dict[str, Any]] = []
        self._ignored_depth = 0
        self._fields: dict[tuple[str, ...], dict[str, Any]] = {}
        self.top_type: str | None = None
        self.quota_semantic = False
        self.auth_semantic = False
        self._in_string = False
        self._escape_pending = False
        self._unicode_hex: str | None = None
        self._str_role = ""
        self._str_path: tuple[str, ...] | None = None
        self._str_key: str | None = None
        self._str_exact = False
        self._str_limit = 0
        self._str_chars: list[str] = []
        self._str_overflow = False
        self._str_semantic = False
        self._str_sem_buf: list[str] = []
        self._scalar_chars: list[str] = []
        self._scalar_overflow = False

    def feed_line(self, line: str) -> None:
        for ch in line:
            if self._in_string:
                self._consume_string_char(ch)
                continue
            if ch.isspace():
                self._flush_scalar()
                continue
            if ch == '"':
                self._flush_scalar()
                self._start_string()
                continue
            if ch in "{}[]:,":
                self._flush_scalar()
                self._handle_struct(ch)
                continue
            if len(self._scalar_chars) < 64:
                self._scalar_chars.append(ch)
            else:
                self._scalar_overflow = True
        self._flush_scalar()

    def _reset_string_capture(self) -> None:
        self._str_role = ""
        self._str_path = None
        self._str_key = None
        self._str_exact = False
        self._str_limit = 0
        self._str_chars = []
        self._str_overflow = False
        self._str_semantic = False
        self._str_sem_buf = []

    def _start_string(self) -> None:
        self._in_string = True
        self._escape_pending = False
        self._unicode_hex = None
        self._reset_string_capture()
        if self._ignored_depth or not self._stack:
            return
        frame = self._stack[-1]
        if frame["kind"] == "{":
            if frame["state"] == "key":
                self._str_role = "key"
                self._str_exact = True
                self._str_limit = self._KEY_LIMIT
            elif frame["state"] == "value":
                self._str_role = "value"
                path = frame["path"]
                key = frame["key"]
                self._str_path = path
                self._str_key = key
                if path is not None and path in self._AUTHORITATIVE_PATHS and key in self._TRACKED_KEYS:
                    if key in self._SEMANTIC_KEYS:
                        self._str_semantic = True
                    if key != "message":
                        self._str_exact = True
                        self._str_limit = self._VALUE_LIMIT
        elif frame["kind"] == "[" and frame["state"] == "value":
            self._str_role = "array"

    def _consume_string_char(self, ch: str) -> None:
        if self._unicode_hex is not None:
            if ch in "0123456789abcdefABCDEF":
                self._unicode_hex += ch
                if len(self._unicode_hex) == 4:
                    self._append_decoded_char(chr(int(self._unicode_hex, 16)))
                    self._unicode_hex = None
                return
            self._unicode_hex = None
        if self._escape_pending:
            self._escape_pending = False
            if ch == "u":
                self._unicode_hex = ""
                return
            mapping = {
                '"': '"', "\\": "\\", "/": "/",
                "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t",
            }
            self._append_decoded_char(mapping.get(ch, ch))
            return
        if ch == "\\":
            self._escape_pending = True
            return
        if ch == '"':
            self._finish_string()
            self._in_string = False
            return
        self._append_decoded_char(ch)

    def _append_decoded_char(self, ch: str) -> None:
        if self._str_exact and not self._str_overflow:
            if len(self._str_chars) < self._str_limit:
                self._str_chars.append(ch)
            else:
                self._str_overflow = True
                self._str_chars = []
        if self._str_semantic:
            self._str_sem_buf.append(ch)
            if len(self._str_sem_buf) >= self._SEMANTIC_CHUNK:
                self._note_semantic("".join(self._str_sem_buf))
                self._str_sem_buf = self._str_sem_buf[-self._SEMANTIC_OVERLAP:]

    def _note_semantic(self, text: str) -> None:
        if not text:
            return
        if not self.quota_semantic and _QUOTA_ERROR.search(text):
            self.quota_semantic = True
        if not self.auth_semantic and _AUTH_ERROR.search(text):
            self.auth_semantic = True

    def _finish_string(self) -> None:
        role = self._str_role
        value = "".join(self._str_chars) if self._str_exact and not self._str_overflow else None
        if self._str_semantic and self._str_sem_buf:
            self._note_semantic("".join(self._str_sem_buf))
        if role == "key":
            if self._stack:
                frame = self._stack[-1]
                if frame["kind"] == "{" and frame["state"] == "key":
                    frame["key"] = value
                    frame["state"] = "colon"
        elif role == "value":
            if self._stack:
                frame = self._stack[-1]
                if frame["kind"] == "{" and frame["state"] == "value":
                    path = self._str_path
                    key = self._str_key
                    if path is not None and key is not None:
                        self._record_string(path, key, value, self._str_overflow)
                    frame["state"] = "comma"
                    frame["key"] = None
        elif role == "array":
            if self._stack:
                frame = self._stack[-1]
                if frame["kind"] == "[" and frame["state"] == "value":
                    frame["state"] = "comma"
        self._reset_string_capture()

    def _record_string(
        self, path: tuple[str, ...], key: str, value: str | None, overflow: bool,
    ) -> None:
        if path not in self._AUTHORITATIVE_PATHS or key not in self._TRACKED_KEYS:
            return
        fields = self._fields.setdefault(path, {})
        if key in self._STATUS_KEYS:
            fields[key] = None if overflow else _coerce_http_status(value)
        elif key in self._RETRY_KEYS:
            fields[key] = None if overflow else _coerce_retry_ms(value)
        elif key == "is_error":
            fields[key] = True if overflow else bool(value)
        elif key == "type":
            fields[key] = value
            if path == ():
                self.top_type = value

    def _flush_scalar(self) -> None:
        if not self._scalar_chars and not self._scalar_overflow:
            return
        overflow = self._scalar_overflow
        token = "" if overflow else "".join(self._scalar_chars)
        self._scalar_chars = []
        self._scalar_overflow = False
        if overflow or self._ignored_depth:
            return
        if not self._stack:
            return
        frame = self._stack[-1]
        if frame["kind"] == "{":
            if frame["state"] != "value":
                return
            path = frame["path"]
            key = frame["key"]
            frame["state"] = "comma"
            frame["key"] = None
            if path is not None and key is not None:
                self._record_scalar(path, key, token)
        elif frame["kind"] == "[" and frame["state"] == "value":
            frame["state"] = "comma"

    def _record_scalar(self, path: tuple[str, ...], key: str, token: str) -> None:
        if path not in self._AUTHORITATIVE_PATHS or key not in self._TRACKED_KEYS:
            return
        fields = self._fields.setdefault(path, {})
        if key in self._STATUS_KEYS:
            number: int | None = None
            if token.isdigit() or (token.startswith("-") and token[1:].isdigit()):
                try:
                    number = int(token)
                except ValueError:
                    number = None
            fields[key] = _coerce_http_status(number) if number is not None else None
        elif key in self._RETRY_KEYS:
            number = int(token) if token.isdigit() else None
            fields[key] = _coerce_retry_ms(number) if number is not None else None
        elif key == "is_error":
            if token == "true":
                fields[key] = True
            elif token in ("false", "null"):
                fields[key] = False
            else:
                try:
                    fields[key] = bool(float(token))
                except ValueError:
                    fields[key] = True
        elif key == "type":
            fields[key] = token
            if path == ():
                self.top_type = token

    def _handle_struct(self, ch: str) -> None:
        if ch in "{[":
            if self._ignored_depth:
                self._ignored_depth += 1
                return
            if not self._stack:
                child_path: tuple[str, ...] | None = ()
            else:
                frame = self._stack[-1]
                if frame["kind"] == "{":
                    if frame["state"] == "value":
                        parent_path = frame["path"]
                        key = frame["key"]
                        if parent_path is not None and key is not None and len(parent_path) < 3:
                            child_path = parent_path + (key,)
                        else:
                            child_path = None
                        frame["state"] = "comma"
                        frame["key"] = None
                    else:
                        child_path = None
                else:
                    if frame["state"] == "value":
                        child_path = frame["path"]
                        frame["state"] = "comma"
                    else:
                        child_path = None
            if len(self._stack) >= 4:
                self._ignored_depth += 1
                return
            self._stack.append({
                "kind": ch,
                "path": child_path,
                "state": "key" if ch == "{" else "value",
                "key": None,
            })
            return
        if ch in "}]":
            if self._ignored_depth:
                self._ignored_depth -= 1
            elif self._stack:
                self._stack.pop()
            return
        if self._ignored_depth:
            return
        if ch == ":":
            if self._stack:
                frame = self._stack[-1]
                if frame["kind"] == "{" and frame["state"] == "colon":
                    frame["state"] = "value"
            return
        if ch == ",":
            if self._stack:
                frame = self._stack[-1]
                if frame["kind"] == "{":
                    if frame["state"] == "comma":
                        frame["state"] = "key"
                        frame["key"] = None
                elif frame["state"] == "comma":
                    frame["state"] = "value"

    def status_code(self) -> int | None:
        for path in self._STATUS_PRIORITY:
            fields = self._fields.get(path)
            if not fields:
                continue
            for key in self._STATUS_KEYS:
                code = fields.get(key)
                if code is not None:
                    return code
        return None

    def retry_after_ms(self) -> int | None:
        for path in self._STATUS_PRIORITY:
            fields = self._fields.get(path)
            if not fields:
                continue
            for key in self._RETRY_KEYS:
                retry_ms = fields.get(key)
                if retry_ms is not None:
                    return retry_ms
        return None

    def is_tool_event(self) -> bool:
        return str(self.top_type or "").strip().lower() in _TOOL_EVENT_TYPES

    def signal(self) -> dict[str, Any] | None:
        status_code = self.status_code()
        if status_code is None and not self.quota_semantic and not self.auth_semantic:
            return None
        signal: dict[str, Any] = {"type": "error"}
        if status_code is not None:
            signal["status"] = status_code
        retry_ms = self.retry_after_ms()
        if retry_ms is not None:
            signal["retryAfterMs"] = retry_ms
        quota_hit = status_code == 429 or self.quota_semantic
        auth_hit = status_code in (401, 403) or self.auth_semantic
        if quota_hit:
            signal["code"] = "rate_limit_exceeded"
        elif auth_hit:
            signal["code"] = "invalid_api_key"
        return signal


def _iter_stream_frames(text: str, *, complete: bool = True):
    """Yield `(kind, value, pem_before)` logical frames from complete or historical streams."""
    lines = text.split("\n") if complete else _diagnostic_lines_from_tail(text)
    pem_light = False
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        idx += 1
        if not line or line.startswith(("at ", "Traceback (", 'File "')):
            continue
        pem_before = pem_light

        if line.startswith("{") or (line.startswith("[") and not pem_before):
            try:
                candidate = json.loads(line)
            except ValueError:
                candidate = None
            if isinstance(candidate, dict) or (isinstance(candidate, list) and not pem_before):
                pem_light = _advance_pem_state_from_obj(candidate, pem_before)
                yield "json", candidate, pem_before
                continue

        pem_light = _advance_pem_state_light(line, pem_light)

        if not pem_before and line.startswith(("{", "[")):
            depth, in_string, escape = _scan_json_struct(line)
            if line.startswith("[") and depth <= 0:
                yield "plain", line, pem_before
                continue

            collected = [line]
            collected_chars = len(line)
            collected_line_count = 1
            oversized = (
                collected_chars > _MULTILINE_JSON_MAX_CHARS
                or collected_line_count > _MULTILINE_JSON_MAX_LINES
            )
            tracker: _OversizedJsonTracker | None = None
            if oversized:
                tracker = _OversizedJsonTracker()
                pem_light = pem_before
                for collected_line in collected:
                    pem_light = _advance_pem_state_from_raw_json_line(collected_line, pem_light)
                    tracker.feed_line(collected_line)
                collected = []
            while depth > 0 and idx < len(lines):
                next_line = lines[idx].strip()
                idx += 1
                if not next_line:
                    continue
                if oversized:
                    pem_light = _advance_pem_state_from_raw_json_line(next_line, pem_light)
                    if tracker is not None:
                        tracker.feed_line(next_line)
                else:
                    pem_light = _advance_pem_state_light(next_line, pem_light)
                    collected.append(next_line)
                    collected_chars += len(next_line) + 1
                    collected_line_count += 1
                    if (
                        collected_chars > _MULTILINE_JSON_MAX_CHARS
                        or collected_line_count > _MULTILINE_JSON_MAX_LINES
                    ):
                        oversized = True
                        tracker = _OversizedJsonTracker()
                        pem_light = pem_before
                        for collected_line in collected:
                            pem_light = _advance_pem_state_from_raw_json_line(collected_line, pem_light)
                            tracker.feed_line(collected_line)
                        collected = []
                depth, in_string, escape = _scan_json_struct(
                    next_line, depth, in_string, escape,
                )

            if oversized:
                if tracker is None:
                    tracker = _OversizedJsonTracker()
                if tracker.is_tool_event():
                    yield "unparseable", None, pem_before
                    continue
                oversized_signal = tracker.signal()
                if oversized_signal is not None:
                    yield "unparseable", None, pem_before
                    yield "signal", oversized_signal, pem_before
                    continue
                if line.startswith("{"):
                    yield "oversized_error", None, pem_before
                else:
                    yield "unparseable", None, pem_before
                continue

            try:
                block_obj = json.loads("\n".join(collected))
            except ValueError:
                block_obj = None
            if isinstance(block_obj, (dict, list)):
                pem_light = _advance_pem_state_from_obj(block_obj, pem_before)
                yield "json", block_obj, pem_before
                continue

            # Corrupted/EOF-truncated block: never recover ambiguous child fields for display/outlets.
            yield "unparseable", None, pem_before
            recovery_pem = pem_before
            for part_idx, part in enumerate(collected):
                candidate_line = part.strip()
                candidate_obj: dict[str, Any] | list[Any] | None = None
                if candidate_line.startswith(("{", "[")):
                    try:
                        parsed_part = json.loads(candidate_line)
                    except ValueError:
                        parsed_part = None
                    if isinstance(parsed_part, (dict, list)):
                        candidate_obj = parsed_part
                if candidate_obj is None:
                    recovery_pem = _advance_pem_state_light(part, recovery_pem)
                    continue
                recovery_pem = _advance_pem_state_from_obj(candidate_obj, recovery_pem)
                if part_idx == 0 or not isinstance(candidate_obj, dict):
                    continue
                signal = _signal_from_provider_info(
                    _extract_provider_error_info([(candidate_obj, False)]),
                )
                if signal is not None:
                    yield "signal", signal, pem_before
            pem_light = recovery_pem
            continue

        yield "plain", line, pem_before


def _redacted_stream_tail(raw_bytes: bytes) -> str:
    if not raw_bytes:
        return ""
    text = raw_bytes.decode("utf-8", errors="replace")
    units: deque[tuple[str, Any, bool, int]] = deque()
    window_chars = 0
    for kind, value, pem_before in _iter_stream_frames(text, complete=True):
        if kind == "signal":
            continue
        if kind == "json":
            cost = len(json.dumps(value, ensure_ascii=False)) + 1
        elif kind == "plain":
            cost = len(value) + 1
        else:
            cost = 1
        units.append((kind, value, pem_before, cost))
        window_chars += cost
        while len(units) > 1 and window_chars - units[0][3] >= _STREAM_TAIL_WINDOW_CHARS:
            window_chars -= units.popleft()[3]

    if not units:
        return ""
    pem_state: dict[str, bool] = {"in_pem": units[0][2]}
    entries: list[list[Any]] = []

    def _mask_previous_non_json() -> None:
        for entry in reversed(entries):
            if entry[1]:
                break
            entry[0] = "[SECRET_REDACTED]"

    def _mask_previous_text_frames() -> None:
        for entry in reversed(entries):
            if not entry[1]:
                entry[0] = "[SECRET_REDACTED]"
                continue
            if isinstance(entry[0], dict) and str(entry[0].get("type") or "").strip().lower() == "text":
                entry[0] = _redact_json_value(entry[0], key="secret")
                continue
            break

    for kind, value, pem_before, _cost in units:
        pem_state["in_pem"] = pem_before
        if kind == "json":
            pem_state["unmatched_end"] = False
            redacted_obj = _redact_json_value(value, pem_state=pem_state)
            if pem_state.pop("unmatched_end", False):
                _mask_previous_text_frames()
            entries.append([redacted_obj, True])
            continue
        if kind in ("unparseable", "oversized_error"):
            entries.append([_UNPARSEABLE_JSON_MARKER, False])
            continue
        redacted_line, unmatched_end = _redact_text_with_pem_state(value, pem_state)
        if unmatched_end:
            _mask_previous_non_json()
        if redacted_line == "[SECRET_REDACTED]":
            entries.append([redacted_line, False])
        else:
            entries.append([redacted_line[-_DIAGNOSTIC_TAIL_LIMIT:], False])

    selected: list[list[Any]] = []
    tail_len = 0
    for entry in reversed(entries):
        rendered = json.dumps(entry[0], ensure_ascii=False) if entry[1] else entry[0]
        added = len(rendered) + (1 if selected else 0)
        if tail_len + added > _DIAGNOSTIC_TAIL_LIMIT:
            if not selected and entry[1]:
                selected.append(entry)
            break
        selected.append(entry)
        tail_len += added
    return "\n".join(
        _fit_json_diagnostic_line(entry[0]) if entry[1] else entry[0]
        for entry in reversed(selected)
    )


def _coerce_http_status(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int) and val in (401, 403, 429):
        return val
    if isinstance(val, str):
        s = val.strip()
        if len(s) == 3 and s.isascii() and s.isdigit():
            num = int(s)
            if num in (401, 403, 429):
                return num
    return None


def _coerce_retry_ms(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int) and 0 < val <= 10**15:
        return val
    if isinstance(val, str):
        s = val.strip()
        if 1 <= len(s) <= 15 and s.isascii() and s.isdigit():
            num = int(s)
            if 0 < num <= 10**15:
                return num
    return None


def _provider_error_message(ev: dict[str, Any]) -> str:
    err_val = ev.get("error")
    err_dict = err_val if isinstance(err_val, dict) else {}
    data_dict = err_dict.get("data") if isinstance(err_dict.get("data"), dict) else {}
    res_obj = ev.get("result") if isinstance(ev.get("result"), dict) else {}
    res_err = res_obj.get("error")
    res_err_dict = res_err if isinstance(res_err, dict) else {}
    reason_obj = ev.get("reason") if isinstance(ev.get("reason"), dict) else {}
    resp_obj = err_dict.get("response") if isinstance(err_dict.get("response"), dict) else {}
    top_resp_obj = ev.get("response") if isinstance(ev.get("response"), dict) else {}
    body_err: dict[str, Any] = {}
    raw_body = resp_obj.get("body") if resp_obj.get("body") is not None else top_resp_obj.get("body")
    if isinstance(raw_body, str) and raw_body.lstrip().startswith("{"):
        try:
            parsed_body = json.loads(raw_body)
            if isinstance(parsed_body, dict):
                inner = parsed_body.get("error")
                body_err = inner if isinstance(inner, dict) else parsed_body
        except ValueError:
            body_err = {}
    elif isinstance(raw_body, dict):
        inner = raw_body.get("error")
        body_err = inner if isinstance(inner, dict) else raw_body
    candidates = (
        err_dict.get("message"),
        data_dict.get("message"),
        body_err.get("message"),
        err_val if isinstance(err_val, str) else None,
        reason_obj.get("message"),
        res_err_dict.get("message"),
        res_err if isinstance(res_err, str) else None,
        ev.get("message"),
        ev.get("result") if isinstance(ev.get("result"), str) else None,
        ev.get("response") if isinstance(ev.get("response"), str) else None,
        ev.get("text") if isinstance(ev.get("text"), str) else None,
    )
    return next((str(c).strip() for c in candidates if isinstance(c, str) and c.strip()), "")


def _extract_provider_error_info(events: list[Any]) -> dict[str, Any]:
    """Extract strongest authoritative structured error info from top-level provider/turn error events.

    Explicitly skips tool-call/tool-result events and NEVER inspects response headers (`headers`),
    so `x-ratelimit-remaining` headers or tool output quoting HTTP 401/403/429 never misclassify.
    """
    best: dict[str, Any] | None = None
    best_strength = 0
    quota_fallback: dict[str, Any] | None = None
    for item in reversed(events):
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], dict):
            ev, pem_before = item
        else:
            ev, pem_before = item, False
        if not isinstance(ev, dict):
            continue
        ev_type = str(ev.get("type") or "").strip().lower()
        if ev_type in _TOOL_EVENT_TYPES:
            continue
        err_val = ev.get("error")
        err_dict = err_val if isinstance(err_val, dict) else {}
        data_dict = err_dict.get("data") if isinstance(err_dict.get("data"), dict) else {}
        proj = ev.get("projection") if isinstance(ev.get("projection"), dict) else {}
        res_obj = ev.get("result") if isinstance(ev.get("result"), dict) else {}
        res_err = res_obj.get("error")
        res_err_dict = res_err if isinstance(res_err, dict) else {}
        reason_obj = ev.get("reason") if isinstance(ev.get("reason"), dict) else {}

        # Optional parsed JSON body inside provider error response (e.g. OpenCode `error.response.body`),
        # strictly ignoring `headers`!
        resp_obj = err_dict.get("response") if isinstance(err_dict.get("response"), dict) else {}
        top_resp_obj = ev.get("response") if isinstance(ev.get("response"), dict) else {}
        body_err: dict[str, Any] = {}
        raw_body = resp_obj.get("body") if resp_obj.get("body") is not None else top_resp_obj.get("body")
        if isinstance(raw_body, str) and raw_body.lstrip().startswith("{"):
            try:
                parsed_body = json.loads(raw_body)
                if isinstance(parsed_body, dict):
                    inner = parsed_body.get("error")
                    body_err = inner if isinstance(inner, dict) else parsed_body
            except ValueError:
                body_err = {}
        elif isinstance(raw_body, dict):
            inner = raw_body.get("error")
            body_err = inner if isinstance(inner, dict) else raw_body

        top_status = str(ev.get("status") or "").strip().lower()
        proj_status = str(proj.get("status") or "").strip().lower()
        res_status = str(res_obj.get("status") or "").strip().lower()
        reason_kind = str(reason_obj.get("kind") or "").strip().lower()

        status_code: int | None = None
        for scope in (err_dict, data_dict, resp_obj, top_resp_obj, body_err, res_err_dict, res_obj, ev):
            for key in ("status", "statusCode", "status_code", "httpStatus", "http_status", "code"):
                sc = _coerce_http_status(scope.get(key))
                if sc is not None:
                    status_code = sc
                    break
            if status_code is not None:
                break

        is_err_event = ev_type != "model_retry_scheduled" and (
            bool(err_val)
            or ev_type in ("error", "turn.failed")
            or bool(ev.get("is_error"))
            or status_code is not None
            or top_status in ("failed", "error")
            or proj_status in ("failed", "error")
            or res_status in ("failed", "error")
            or (ev_type == "final" and bool(reason_kind) and reason_kind != "completed")
        )
        is_quota_retry, quota_retry_ms = _extract_retry_quota_signal(ev)
        if quota_fallback is None and is_quota_retry:
            quota_fallback = {
                "found": True,
                "status_code": 429,
                "retry_after_ms": quota_retry_ms,
                "message": "",
                "semantic_text": "model_rate_limited",
                "fallback_name": "model_rate_limited",
                "from_retry_fallback": True,
            }
        if not is_err_event:
            continue

        retry_after_ms: int | None = None
        for scope in (err_dict, data_dict, resp_obj, top_resp_obj, body_err, ev):
            for key in ("retryAfterMs", "retry_after_ms"):
                rm = _coerce_retry_ms(scope.get(key))
                if rm is not None:
                    retry_after_ms = rm
                    break
            if retry_after_ms is not None:
                break

        msg = _provider_error_message(ev)

        # Authoritative semantic fields ONLY (never headers/request bodies/tool payloads)
        semantic_parts: list[str] = []
        for top_key in ("code", "name"):
            top_val = ev.get(top_key)
            if isinstance(top_val, str) and top_val.strip():
                semantic_parts.append(top_val.strip())
        for scope in (err_dict, data_dict, body_err, res_err_dict, reason_obj):
            for key in ("type", "name", "code", "message"):
                val = scope.get(key)
                if isinstance(val, str) and val.strip():
                    semantic_parts.append(val.strip())
        if msg and msg not in semantic_parts:
            semantic_parts.append(msg)
        fallback_name = str(err_dict.get("name") or err_dict.get("code") or data_dict.get("code") or ev.get("code") or "").strip()
        cand = {
            "found": True,
            "status_code": status_code,
            "retry_after_ms": retry_after_ms,
            "message": msg,
            "semantic_text": "\n".join(semantic_parts),
            "fallback_name": fallback_name,
            "from_retry_fallback": False,
        }
        cand_strength = _provider_error_strength(cand)
        if is_quota_retry and cand_strength < 2:
            cand["status_code"] = 429
            if cand["retry_after_ms"] is None:
                cand["retry_after_ms"] = quota_retry_ms
            cand["semantic_text"] = (
                f"{cand['semantic_text']}\nmodel_rate_limited"
                if cand["semantic_text"] else "model_rate_limited"
            )
            if not cand["fallback_name"]:
                cand["fallback_name"] = "model_rate_limited"
            cand_strength = _provider_error_strength(cand)
        if best is None or cand_strength > best_strength:
            chosen_ev = _redact_json_value(ev, pem_state={"in_pem": bool(pem_before)})
            cand["message"] = _provider_error_message(chosen_ev)
            chosen_err = chosen_ev.get("error") if isinstance(chosen_ev.get("error"), dict) else {}
            chosen_data = chosen_err.get("data") if isinstance(chosen_err.get("data"), dict) else {}
            cand["fallback_name"] = str(
                chosen_err.get("name") or chosen_err.get("code") or chosen_data.get("code")
                or chosen_ev.get("code") or ""
            ).strip()
            best = cand
            best_strength = cand_strength
            if best_strength >= 3:
                return best
    if best is not None:
        return best
    if quota_fallback is not None:
        return quota_fallback
    return {
        "found": False,
        "status_code": None,
        "retry_after_ms": None,
        "message": "",
        "semantic_text": "",
        "fallback_name": "",
        "from_retry_fallback": False,
    }


def _extract_retry_quota_signal(obj: dict[str, Any]) -> tuple[bool, int | None]:
    obj_type = str(obj.get("type") or obj.get("event") or "").strip().lower()
    if obj_type in _TOOL_EVENT_TYPES:
        return False, None
    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
    part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
    if (
        str(payload.get("type") or "").strip().lower() in _TOOL_EVENT_TYPES
        or str(part.get("type") or "").strip().lower() in _TOOL_EVENT_TYPES
    ):
        return False, None

    projection = obj.get("projection") if isinstance(obj.get("projection"), dict) else {}
    reason = obj.get("reason") if isinstance(obj.get("reason"), dict) else {}
    if (
        obj_type == "result"
        and not obj.get("is_error")
        and str(projection.get("status") or "").strip().lower() != "failed"
    ) or (
        obj_type in ("step_finish", "turn.completed", "final")
        and str(reason.get("kind") or "").strip().lower() == "completed"
    ):
        return False, None

    def _retry_ms(scope: dict[str, Any]) -> int | None:
        for key in ("retryAfterMs", "retryDelayMs", "retry_after_ms"):
            retry_ms = _coerce_retry_ms(scope.get(key))
            if retry_ms is not None:
                return retry_ms
        return None

    is_quota_retry = False
    retry_ms: int | None = None

    def _record(quota_hit: bool, scope_retry_ms: int | None) -> None:
        nonlocal is_quota_retry, retry_ms
        if not quota_hit:
            return
        is_quota_retry = True
        if scope_retry_ms is not None and (retry_ms is None or scope_retry_ms > retry_ms):
            retry_ms = scope_retry_ms

    def _model_retry_signal(scope: dict[str, Any]) -> tuple[bool, int | None]:
        quota_hit = (
            str(scope.get("errorCode") or "").strip().lower() == "model_rate_limited"
            or any(_coerce_http_status(scope.get(key)) == 429 for key in ("status", "statusCode", "errorStatus"))
            or any(
                isinstance(scope.get(key), str) and bool(_QUOTA_ERROR.search(scope[key]))
                for key in ("error", "message")
            )
        )
        return quota_hit, _retry_ms(scope) if quota_hit else None

    if obj_type == "model_retry_scheduled":
        _record(*_model_retry_signal(obj))
        if payload:
            _record(*_model_retry_signal(payload))
    elif obj_type == "session.updated" and payload:
        payload_type = str(payload.get("type") or "").strip().lower()
        if payload_type == "model_retry_scheduled" or (
            not payload_type
            and str(payload.get("errorCode") or "").strip().lower() == "model_rate_limited"
        ):
            _record(*_model_retry_signal(payload))

    for scope in (obj, payload):
        meta = scope.get("_meta") if isinstance(scope.get("_meta"), dict) else {}
        zcode = meta.get("zcode") if isinstance(meta.get("zcode"), dict) else {}
        api_retry = zcode.get("apiRetry") if isinstance(zcode.get("apiRetry"), dict) else {}
        if not api_retry:
            continue
        error = api_retry.get("error")
        quota_hit = (
            any(_coerce_http_status(api_retry.get(key)) == 429 for key in ("errorStatus", "statusCode", "status"))
            or (isinstance(error, str) and bool(_QUOTA_ERROR.search(error)))
        )
        _record(quota_hit, _retry_ms(api_retry) if quota_hit else None)

    if obj_type in ("error", "turn.failed") or bool(obj.get("is_error")):
        err_dict = obj.get("error") if isinstance(obj.get("error"), dict) else {}
        error_scopes = [obj]
        if err_dict:
            error_scopes.append(err_dict)
            if isinstance(err_dict.get("data"), dict):
                error_scopes.append(err_dict["data"])
        if isinstance(obj.get("response"), dict):
            error_scopes.append(obj["response"])
        if isinstance(err_dict.get("response"), dict):
            error_scopes.append(err_dict["response"])
        for scope in error_scopes:
            scope_retry_ms = _retry_ms(scope)
            if scope_retry_ms is None:
                continue
            quota_hit = (
                any(
                    _coerce_http_status(scope.get(key)) == 429
                    for key in ("status", "statusCode", "status_code", "httpStatus", "http_status", "code")
                )
                or str(scope.get("errorCode") or "").strip().lower() == "model_rate_limited"
                or any(
                    isinstance(scope.get(key), str) and bool(_QUOTA_ERROR.search(scope[key]))
                    for key in ("message", "code", "name", "type")
                )
            )
            _record(quota_hit, scope_retry_ms if quota_hit else None)
    return is_quota_retry, retry_ms


def _is_complete_json_dict_line(line: str) -> bool:
    s = line.strip()
    if not s.startswith("{"):
        return False
    try:
        return isinstance(json.loads(s), dict)
    except ValueError:
        return False


def _diagnostic_lines_from_tail(tail: str) -> list[str]:
    if not tail:
        return []
    if len(tail) >= _DIAGNOSTIC_TAIL_LIMIT:
        first_line = tail.split("\n", 1)[0]
        if not _is_complete_json_dict_line(first_line):
            if "\n" not in tail:
                return []
            tail = tail.split("\n", 1)[1]
    return [
        line.strip()
        for line in tail.split("\n")
        if line.strip() and not line.lstrip().startswith(("at ", "Traceback (", 'File "'))
    ]


_TURN_FAILED_RE = re.compile(r"prompt\s+turn\s+ended\s+with\s+reason\s*:\s*failed", re.I)
_DIFF_HEADER_RE = re.compile(
    r"^(?:diff --git |@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@|index [0-9a-f]{6,}\.\.[0-9a-f]{6,}|(?:---|\+\+\+)\s+(?:[ab]/\S.*|/dev/null(?:\s|$)))"
)
_CODE_NOISE_PUNCT_RE = re.compile(r"^[),;\]{}]+\s*[,;.)\]]")
_DIFF_HUNK_LINE_RE = re.compile(
    r"^[+-](?:\s*(?:const |let |var |function |return |import |from |def |class |export |if\s*\(|for\s*\(|self\.assert\w+\(|//)|[)\]}]\s*[;,)])"
)
_THINK_TOKEN_RE = re.compile(r"<think\b[^>]*>|</think\s*>", re.I)
_FENCED_BLOCK_RE = re.compile(r"```([A-Za-z0-9_-]*)\s*\n(.*?)```", re.S)
_NOISE_FENCE_LANGS = frozenset(("json", "jsonl", "ndjson", "diff", "patch"))
_JSON_PUNCT_ONLY_RE = re.compile(r"^[\{\}\[\],\s]+$")


def _find_think_strip_spans(text: str, *, multiline_unclosed: bool = False) -> list[tuple[int, int]]:
    """Return sorted, merged [start, end) spans of `<think>` blocks to strip in O(N) time."""
    if not text or "think" not in text.lower():
        return []
    open_stack: list[list[Any]] = []  # [start_offset, had_nested_closed_child]
    spans: list[tuple[int, int]] = []
    length = len(text)
    last_nl = max(text.rfind("\n"), text.rfind("\r")) if multiline_unclosed else -1
    for tok in _THINK_TOKEN_RE.finditer(text):
        raw = tok.group(0)
        if not raw.startswith("</"):
            open_stack.append([tok.start(), False])
            continue
        if open_stack:
            o_start, _had_nested = open_stack.pop()
            spans.append((o_start, tok.end()))
            if open_stack:
                open_stack[-1][1] = True
            continue
        # Orphan closing tag: only strip leading reasoning preamble before a line-anchored closing tag.
        if (
            not spans
            and "\n" in text[:tok.start()]
            and (tok.end() == length or text[tok.end()] in ("\n", "\r"))
        ):
            spans.append((0, tok.end()))
    for o_start, had_nested in open_stack:
        # Unclosed `<think>`: strip if line-anchored, has a nested closed child, or
        # (in delivery mode) spans across a newline.
        if (
            o_start == 0
            or text[o_start - 1] in ("\n", "\r")
            or had_nested
            or (multiline_unclosed and o_start < last_nl)
        ):
            spans.append((o_start, length))
    if not spans:
        return []
    spans.sort(key=lambda item: (item[0], -item[1]))
    merged: list[tuple[int, int]] = []
    for s, e in spans:
        if not merged or s > merged[-1][1]:
            merged.append((s, e))
        elif e > merged[-1][1]:
            merged[-1] = (merged[-1][0], e)
    return merged


def strip_think_tags(text: str, *, multiline_unclosed: bool = False) -> str:
    """Single-pass O(N) removal of nested `<think>...</think>` blocks without destroying unrelated error prose."""
    merged = _find_think_strip_spans(text, multiline_unclosed=multiline_unclosed)
    if not merged:
        return text.strip() if text and "think" in text.lower() else text
    length = len(text)
    out: list[str] = []
    cursor = 0
    for s, e in merged:
        if cursor < s:
            out.append(text[cursor:s])
        cursor = e
    if cursor < length:
        out.append(text[cursor:])
    return "".join(out).strip()


def strip_think_chunks_keep_tail(chunks: list[str], *, tail_count: int = 3) -> str:
    """Strip `<think>` blocks across all *chunks* before slicing to the last *tail_count* chunks."""
    if not chunks:
        return ""
    offsets: list[tuple[int, int]] = []
    cursor = 0
    for idx, ch in enumerate(chunks):
        if idx > 0:
            cursor += 1  # "\n" joiner
        end = cursor + len(ch)
        offsets.append((cursor, end))
        cursor = end
    full_text = "\n".join(chunks)
    merged = _find_think_strip_spans(full_text, multiline_unclosed=True)
    start_idx = max(0, len(chunks) - max(1, int(tail_count)))
    kept_parts: list[str] = []
    sp_idx = 0
    n_spans = len(merged)
    for c_start, c_end in offsets[start_idx:]:
        if c_start >= c_end:
            continue
        while sp_idx < n_spans and merged[sp_idx][1] <= c_start:
            sp_idx += 1
        pos = c_start
        j = sp_idx
        buf: list[str] = []
        while j < n_spans and merged[j][0] < c_end:
            s, e = merged[j]
            if pos < s:
                buf.append(full_text[pos:s])
            pos = max(pos, e)
            if pos >= c_end:
                break
            j += 1
        if pos < c_end:
            buf.append(full_text[pos:c_end])
        piece = "".join(buf)
        if piece.strip():
            kept_parts.append(piece)
    return "\n".join(kept_parts).strip()


def is_diff_or_code_noise_line(line: str) -> bool:
    """Return True for raw unified-diff hunks or code-fragment lines unfit for `errorDetail`."""
    s = (line or "").strip()
    if not s:
        return True
    if _DIFF_HEADER_RE.match(s) or _CODE_NOISE_PUNCT_RE.match(s):
        return True
    if _DIFF_HUNK_LINE_RE.match(s):
        # Never swallow prose/error banners like "- from api: 502 bad gateway".
        if re.match(r"^[+-]\s*from\s+\S+:", s, re.I):
            return False
        return True
    if re.match(r"^[+-][A-Za-z_][A-Za-z0-9_.]*\s*=\s*", s) and not re.search(r"\b(?:error|failed|exception)\b", s, re.I):
        return True
    return False


def _is_non_error_log_line(line: str) -> bool:
    return re.match(
        r"^\s*(?:\[(?:warn|warning|info|debug|trace)\]|(?:warn|warning|info|debug|trace)(?::|\s))",
        line,
        re.I,
    ) is not None


def _split_stream_frames(tail: str, *, complete: bool = False) -> tuple[list[Any], list[str], bool]:
    parsed_events: list[Any] = []
    plain_lines: list[str] = []
    has_oversized_error = False
    for kind, value, pem_before in _iter_stream_frames(tail, complete=complete):
        if kind in ("json", "signal") and isinstance(value, dict):
            parsed_events.append((value, pem_before))
        elif kind == "oversized_error":
            has_oversized_error = True
        elif (
            kind == "plain"
            and not _is_non_error_log_line(value)
            and not re.search(r'["\]]\s*[}\]]+\s*$', value)
        ):
            plain_lines.append(value)
    return parsed_events, plain_lines, has_oversized_error


def _split_stream_lines(tail: str, *, complete: bool = False) -> tuple[list[Any], list[str]]:
    """Separate logical provider events from filtered plain diagnostic text."""
    parsed_events, plain_lines, _ = _split_stream_frames(tail, complete=complete)
    return parsed_events, plain_lines


def _provider_error_strength(info: dict[str, Any]) -> int:
    if not info["found"]:
        return 0
    if info["status_code"] in (401, 403, 429):
        return 3
    if _QUOTA_ERROR.search(info["semantic_text"]) or _AUTH_ERROR.search(info["semantic_text"]):
        return 2
    return 1


def _pick_authoritative_error_info(
    stdout_events: list[dict[str, Any]], stderr_events: list[dict[str, Any]],
) -> dict[str, Any]:
    stdout_info = _extract_provider_error_info(stdout_events)
    stderr_info = _extract_provider_error_info(stderr_events)
    stdout_explicit = stdout_info["found"] and not stdout_info.get("from_retry_fallback")
    stderr_explicit = stderr_info["found"] and not stderr_info.get("from_retry_fallback")
    if stdout_explicit and stderr_explicit:
        if _provider_error_strength(stdout_info) >= _provider_error_strength(stderr_info):
            return stdout_info
        return stderr_info
    if stdout_explicit:
        return stdout_info
    if stderr_explicit:
        return stderr_info
    if _provider_error_strength(stdout_info) >= _provider_error_strength(stderr_info):
        return stdout_info
    return stderr_info


def _classify_provider_streams(
    stdout_events: list[dict[str, Any]], stderr_events: list[dict[str, Any]],
    stdout_plain: list[str], stderr_plain: list[str], info: dict[str, Any] | None = None,
) -> str | None:
    if info is None:
        info = _pick_authoritative_error_info(stdout_events, stderr_events)
    if info["found"] and not info.get("from_retry_fallback"):
        if info["status_code"] == 429:
            return "headless_quota_exceeded"
        if info["status_code"] in (401, 403):
            return "headless_auth_failed"
        if _QUOTA_ERROR.search(info["semantic_text"]):
            return "headless_quota_exceeded"
        if _AUTH_ERROR.search(info["semantic_text"]):
            return "headless_auth_failed"
    has_plain_other_http_error = False
    for source in ("\n".join(stdout_plain), "\n".join(stderr_plain)):
        if not source:
            continue
        if _QUOTA_ERROR.search(source):
            return "headless_quota_exceeded"
        if _AUTH_ERROR.search(source):
            return "headless_auth_failed"
        if _PLAIN_OTHER_HTTP_ERROR.search(source):
            has_plain_other_http_error = True
    if has_plain_other_http_error:
        return None
    if info["found"] and info.get("from_retry_fallback"):
        return "headless_quota_exceeded"
    return None


def is_quota_signal_in_tails(stdout_tail: str, stderr_tail: str) -> bool:
    """Pure quota/429 classifier shared with historical telemetry (excludes tool events & bare numbers)."""
    stdout_events, stdout_plain = _split_stream_lines(stdout_tail)
    stderr_events, stderr_plain = _split_stream_lines(stderr_tail)
    return _classify_provider_streams(
        stdout_events, stderr_events, stdout_plain, stderr_plain,
    ) == "headless_quota_exceeded"


def detect_authoritative_stream_failure(
    stdout_events: list[Any],
    stderr_events: list[Any],
    stderr_plain: list[str],
    *,
    stdout_oversized_error: bool = False,
    stderr_oversized_error: bool = False,
) -> str:
    """Return authoritative failure reason from structured events and stderr only (never raw stdout prose)."""
    err_info = _pick_authoritative_error_info(stdout_events, stderr_events)
    classified = _classify_provider_streams(
        stdout_events, stderr_events, [], stderr_plain, err_info,
    )
    if classified in ("headless_quota_exceeded", "headless_auth_failed"):
        return classified
    turn_sources = [err_info["semantic_text"], *stderr_plain]
    for src in turn_sources:
        if not src:
            continue
        for ln in str(src).splitlines():
            if _TURN_FAILED_RE.search(ln):
                return "headless_provider_turn_failed"
    if err_info["found"]:
        return "provider_error_event"
    if stdout_oversized_error or stderr_oversized_error:
        return "oversized_error_frame"
    return ""


_DIFF_HUNK_COUNTS_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")
_FENCE_OPEN_RE = re.compile(r"^(`{3,}|~{3,})([A-Za-z0-9_+-]*)\s*$")
_JSON_ARRAY_ELEM_START_RE = re.compile(r"(?:[\{\[\"\]\-0-9]|(?:true|false|null)\b)")
_JSON_BLOCK_START_RE = re.compile(
    r"(?:\{(?:\s|$|[\"\}])|\[(?:\s|$|" + _JSON_ARRAY_ELEM_START_RE.pattern + r"))"
)
_JSON_KEY_VAL_RE = re.compile(r'"(?:\\.|[^"\\])*"\s*:')


def _is_json_container_str(text: str) -> bool:
    s = (text or "").strip()
    if not s or not s.startswith(("{", "[")):
        return False
    try:
        return isinstance(json.loads(s), (dict, list))
    except ValueError:
        return False


_SHORT_LIST_BULLET_RE = re.compile(r"^\[\d{1,4}\]$")


def _is_json_like_fragment(text: str) -> bool:
    s = (text or "").strip()
    if not s or not s.startswith(("{", "[")):
        return False
    if _is_json_container_str(s):
        return True
    if _JSON_KEY_VAL_RE.search(s):
        return True
    if s.startswith("{"):
        inner = s[1:].lstrip()
        if not inner or inner.startswith('"'):
            return True
    if s.startswith("["):
        inner = s[1:].lstrip()
        if not inner or _JSON_ARRAY_ELEM_START_RE.match(inner):
            return True
    return False


def _advance_json_scan(
    text: str,
    depth: int,
    in_str: bool,
    esc: bool,
    *,
    start: int = 0,
    stop_on_close: bool = True,
) -> tuple[int, bool, bool, int]:
    """Scan JSON brackets from *start* without slicing; stops immediately when container closes."""
    length = len(text)
    for i in range(start, length):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{" or ch == "[":
            depth += 1
        elif ch == "}" or ch == "]":
            if depth > 0:
                depth -= 1
                if depth == 0 and stop_on_close:
                    return depth, in_str, esc, i
    return depth, in_str, esc, -1


def _is_noise_diff_header_line(line: str) -> bool:
    s = (line or "").strip()
    return bool(_DIFF_HEADER_RE.match(s))


def _filter_fence_body_prose(fence_lang: str, fence_body: str) -> str:
    """Return ONLY filtered standalone prose inside a fenced block (never re-add stripped JSON/diff)."""
    if fence_lang in _NOISE_FENCE_LANGS:
        return ""
    return _extract_consult_prose_impl(fence_body, allow_fences=False)


def _extract_consult_prose_impl(text: str, *, allow_fences: bool = True) -> str:
    if not text:
        return ""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []

    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_lang = ""
    fence_buf: list[str] = []

    json_depth = 0
    json_in_str = False
    json_esc = False
    json_buf: list[str] = []

    in_diff_header = False
    in_diff_hunk = False
    diff_old_rem = 0
    diff_new_rem = 0

    for raw_line in lines:
        stripped = raw_line.strip()

        # 1) Inside a fenced code block (closed or unclosed at EOF).
        if in_fence:
            if (
                stripped.startswith(fence_char * fence_len)
                and set(stripped) == {fence_char}
            ):
                fence_prose = _filter_fence_body_prose(fence_lang, "\n".join(fence_buf))
                if fence_prose:
                    kept.append(fence_prose)
                in_fence = False
                fence_char = ""
                fence_len = 0
                fence_lang = ""
                fence_buf = []
            else:
                fence_buf.append(raw_line)
            continue

        # 2) Inside a multi-line JSON container.
        scan_line = stripped
        resume_cursor = 0
        if json_depth > 0:
            json_depth, json_in_str, json_esc, close_idx = _advance_json_scan(
                raw_line, json_depth, json_in_str, json_esc, start=0, stop_on_close=True,
            )
            if json_depth > 0:
                json_buf.append(raw_line)
                continue
            json_buf.append(raw_line[:close_idx + 1])
            block = "\n".join(json_buf)
            if not _is_json_like_fragment(block):
                kept.extend(json_buf)
            json_buf = []
            json_in_str = False
            json_esc = False
            resume_cursor = close_idx + 1
            if resume_cursor >= len(raw_line) or not raw_line[resume_cursor:].strip():
                continue
            scan_line = raw_line

        if resume_cursor == 0:
            # 3) Inside a unified diff hunk.
            if in_diff_hunk:
                m_hunk = _DIFF_HUNK_COUNTS_RE.match(stripped)
                if m_hunk:
                    diff_old_rem = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
                    diff_new_rem = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1
                    continue
                if _is_noise_diff_header_line(stripped):
                    in_diff_hunk = False
                    in_diff_header = True
                    continue
                if raw_line.startswith("+"):
                    diff_new_rem -= 1
                    if diff_old_rem <= 0 and diff_new_rem <= 0:
                        in_diff_hunk = False
                    continue
                if raw_line.startswith("-"):
                    diff_old_rem -= 1
                    if diff_old_rem <= 0 and diff_new_rem <= 0:
                        in_diff_hunk = False
                    continue
                if raw_line.startswith(" "):
                    diff_old_rem -= 1
                    diff_new_rem -= 1
                    if diff_old_rem <= 0 and diff_new_rem <= 0:
                        in_diff_hunk = False
                    continue
                if raw_line.startswith("\\"):
                    continue
                in_diff_hunk = False

            # 4) Immediately after diff file headers (`diff --git`, `--- a/...`, `+++ b/...`).
            if in_diff_header:
                m_hunk = _DIFF_HUNK_COUNTS_RE.match(stripped)
                if m_hunk:
                    in_diff_header = False
                    in_diff_hunk = True
                    diff_old_rem = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
                    diff_new_rem = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1
                    continue
                if _is_noise_diff_header_line(stripped) or raw_line.startswith(("+", "-", "\\")):
                    continue
                in_diff_header = False

            if not stripped:
                continue

            # 5) Start of fenced code block.
            if allow_fences:
                m_fence = _FENCE_OPEN_RE.match(stripped)
                if m_fence:
                    in_fence = True
                    fence_char = m_fence.group(1)[0]
                    fence_len = len(m_fence.group(1))
                    fence_lang = (m_fence.group(2) or "").strip().lower()
                    fence_buf = []
                    continue

            # 6) Start of diff hunk or diff file header.
            m_hunk = _DIFF_HUNK_COUNTS_RE.match(stripped)
            if m_hunk:
                in_diff_hunk = True
                diff_old_rem = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
                diff_new_rem = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1
                continue
            if _is_noise_diff_header_line(stripped):
                in_diff_header = True
                continue

        # 7) Zero-copy cursor scan for single-line adjacent JSON containers, trailing prose, multi-line, or truncated JSON.
        cursor = resume_cursor
        line_len = len(scan_line)
        while cursor < line_len:
            while cursor < line_len and scan_line[cursor].isspace():
                cursor += 1
            if cursor >= line_len:
                break
            if _JSON_BLOCK_START_RE.match(scan_line, cursor):
                depth, in_str, esc, first_close = _advance_json_scan(
                    scan_line, 0, False, False, start=cursor, stop_on_close=True,
                )
                if depth > 0:
                    json_depth = depth
                    json_in_str = in_str
                    json_esc = esc
                    json_buf = [scan_line[cursor:]]
                    break
                if first_close != -1:
                    seg = scan_line[cursor:first_close + 1]
                    after_pos = first_close + 1
                    while after_pos < line_len and scan_line[after_pos].isspace():
                        after_pos += 1
                    if (
                        _SHORT_LIST_BULLET_RE.match(seg)
                        and after_pos < line_len
                        and not _JSON_BLOCK_START_RE.match(scan_line, after_pos)
                    ):
                        kept.append(scan_line[cursor:].strip())
                        break
                    if _is_json_container_str(seg):
                        cursor = first_close + 1
                        continue
            tail = scan_line[cursor:].strip()
            if tail and not _JSON_PUNCT_ONLY_RE.match(tail) and not is_diff_or_code_noise_line(tail):
                kept.append(tail)
            break

    # Flush unclosed blocks at EOF: keep only filtered prose, never raw JSON/diff fence content.
    if in_fence:
        fence_prose = _filter_fence_body_prose(fence_lang, "\n".join(fence_buf))
        if fence_prose:
            kept.append(fence_prose)
    if json_depth > 0 and json_buf:
        block = "\n".join(json_buf)
        if not _is_json_like_fragment(block):
            kept.extend(ln.strip() for ln in json_buf if ln.strip())

    return "\n".join(kept).strip()


def extract_consult_prose(text: str) -> str:
    """Single-pass O(N) extractor returning only standalone prose outside fences/JSON/diff blocks.

    Must run on full untrimmed text so oversized/truncated JSON, consecutive pretty JSON objects,
    adjacent single-line JSON, closed/unclosed fences, and pure unified diff hunks never leak.
    """
    return _extract_consult_prose_impl(text, allow_fences=True)


def is_salvageable_consult_prose(text: str, min_chars: int = 200) -> bool:
    """Return True iff *text* contains at least *min_chars* of real prose outside JSON/diff/noise."""
    return len(extract_consult_prose(text)) >= min_chars


def _filter_error_message_lines(text: str) -> str:
    """Strip `<think>` blocks and drop diff/code/traceback/log noise lines from a candidate error message."""
    if not text:
        return ""
    cleaned = strip_think_tags(text.strip())
    if not cleaned:
        return ""
    kept: list[str] = []
    for raw_line in cleaned.splitlines():
        ln = raw_line.strip()
        if not ln or ln == _UNPARSEABLE_JSON_MARKER:
            continue
        if _is_non_error_log_line(ln):
            continue
        if ln.startswith(("at ", "Traceback (", 'File "')):
            continue
        if is_diff_or_code_noise_line(ln):
            continue
        kept.append(ln)
    return " ".join(kept)


def _cli_failure(
    stdout_events: list[dict[str, Any]], stderr_events: list[dict[str, Any]],
    stdout_plain: list[str], stderr_plain: list[str], fallback: str, summary: str,
    info: dict[str, Any], *, stdout_tail: str = "", stderr_tail: str = "",
) -> tuple[str, str]:
    detail_from_message = False
    message = info["message"]
    detail = _filter_error_message_lines(message) if isinstance(message, str) else ""
    if detail and detail != "非代码任务执行失败":
        detail_from_message = True
    if not detail or detail == "非代码任务执行失败":
        safe_plain: list[str] = []
        for tail in (stderr_tail, stdout_tail):
            cleaned_tail = strip_think_tags(tail) if tail else ""
            for raw_line in cleaned_tail.split("\n"):
                candidate = raw_line.strip()
                if not candidate or candidate == _UNPARSEABLE_JSON_MARKER:
                    continue
                if candidate.startswith(("{", "[")):
                    if candidate.startswith("{"):
                        continue
                    try:
                        if isinstance(json.loads(candidate), (list, dict)):
                            continue
                    except ValueError:
                        pass
                if _is_non_error_log_line(candidate):
                    continue
                if candidate.startswith(("at ", "Traceback (", 'File "')):
                    continue
                if is_diff_or_code_noise_line(candidate):
                    continue
                safe_plain.append(candidate)
        detail = safe_plain[0] if safe_plain else ""
    if not detail:
        fallback_candidate = str(info["fallback_name"] or summary or "")
        detail = _filter_error_message_lines(fallback_candidate)

    # Never overwrite already-classified specific reasons (e.g. headless_tool_permission_denied / headless_sandbox_failed).
    can_reclassify = fallback == "headless_cli_failed" or fallback.startswith("headless_cli_exit_")
    if can_reclassify:
        classified = _classify_provider_streams(
            stdout_events, stderr_events, stdout_plain, stderr_plain, info,
        )

        if classified == "headless_quota_exceeded":
            fallback = "headless_quota_exceeded"
            diagnostics = "\n".join(p for p in (
                info["semantic_text"], "\n".join(stdout_plain), "\n".join(stderr_plain),
            ) if p)
            hint = _RESET_HINT.search(diagnostics)
            retry_ms = info["retry_after_ms"]
            if retry_ms is None:
                m_retry = re.search(r"""retryAfterMs["']?\s*[:=]\s*["']?([0-9]{1,15})\b""", diagnostics, re.I)
                if m_retry:
                    retry_ms = int(m_retry[1])
            if hint:
                detail = hint.group().strip()
            elif retry_ms is not None:
                detail = f"建议 {(retry_ms + 999) // 1000}s 后重试，{detail}".rstrip("，")
            detail = "订阅额度或速率受限 (429)：" + (detail or "请稍后重试")
        elif classified == "headless_auth_failed":
            fallback = "headless_auth_failed"
            detail = "认证或凭据失效：" + (detail or "请检查登录状态或 API Key")
        else:
            # Restrict turn-failed classification to structured error info and stderr (never raw tool/test stdout).
            turn_sources = [info["semantic_text"], *stderr_plain]
            matched_turn_line = ""
            for src in turn_sources:
                if not src:
                    continue
                for ln in str(src).splitlines():
                    if _TURN_FAILED_RE.search(ln):
                        matched_turn_line = ln.strip()
                        break
                if matched_turn_line:
                    break
            if matched_turn_line:
                fallback = "headless_provider_turn_failed"
                if not detail_from_message:
                    detail = matched_turn_line

    detail = strip_think_tags(detail)
    if not detail.strip() or detail.strip() == "非代码任务执行失败" or is_diff_or_code_noise_line(detail):
        if fallback == "headless_provider_turn_failed":
            detail = "Prompt turn ended with reason: failed"
        else:
            detail = (f"CLI 非零退出 ({fallback.rsplit('_', 1)[-1]})" if fallback.startswith("headless_cli_exit_")
                      else "CLI 未返回有效的完成结果")
    detail = _head_tail_truncate(detail, _REDACT_INPUT_LIMIT)
    return fallback, " ".join(redact_secrets_only(detail).split())[:220]
