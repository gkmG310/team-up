"""Zero-dependency stdio MCP Worker Server for Team Up.

Runs as ``python -m teamupd.mcp_worker --role kimiwork [--session-dir PATH]``.
Speaks JSON-RPC 2.0 MCP over stdio and auto-detects NDJSON or LSP
``Content-Length: N\\r\\n\\r\\n`` framing from the first input frame. Only the
Python standard library is used; protocol replies are the only bytes written
to stdout, while diagnostics go to stderr.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import hmac
import http.client
import io
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
from urllib.parse import urlencode

from . import VERSION

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "teamup-mcp-worker"
ROLE_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
ROLE_ERROR = "--role must match ^[a-z][a-z0-9_-]{1,31}$"

FRAME_NDJSON = "ndjson"
FRAME_CONTENT_LENGTH = "content-length"
MAX_FRAME_BYTES = 16 * 1024 * 1024
MAX_HEADER_LINES = 64
MAX_SESSION_BYTES = 4096
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
REDACTED = "[redacted]"

SESSION_SCHEMA = "teamup.cli_session.v1"
SESSION_FILENAME = "cli-session.json"
CLI_PROOF_PREFIX = "teamup.cli_session.v1:"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_ERROR_CODE_PATTERN = re.compile(r"[a-z0-9_]{1,80}")
_CONTENT_LENGTH_HEADER = re.compile(rb"^content-length\s*:\s*(\d+)\s*$", re.IGNORECASE)
_FRAME_HEADER_PREFIX = re.compile(rb"^(?:content-length|content-type)\s*:", re.IGNORECASE)

AUTH_INVALID_CODES = frozenset(("unauthorized", "cli_access_denied"))
SUBMIT_TIMEOUT_SEC = 630.0

ROUTE_PROOF = "/api/cli/proof"
ROUTE_WAIT = "/api/mcp/worker/wait"
ROUTE_CARDS = "/api/mcp/worker/cards"
ROUTE_HEARTBEAT = "/api/mcp/worker/heartbeat"
ROUTE_SUBMIT = "/api/mcp/worker/submit"
ROUTE_RELEASE = "/api/mcp/worker/release"
ROUTE_FS_LIST = "/api/mcp/worker/fs/list"
ROUTE_FS_READ = "/api/mcp/worker/fs/read"
ROUTE_FS_READ_BATCH = "/api/mcp/worker/fs/read-batch"
ROUTE_FS_EDIT = "/api/mcp/worker/fs/edit"
ROUTE_VERIFY = "/api/mcp/worker/verify"

TOOL_NAMES = (
    "teamup_wait_for_card",
    "teamup_list_cards",
    "teamup_heartbeat",
    "teamup_submit_card",
    "teamup_release_card",
)


def validate_role(role: object) -> str:
    if not isinstance(role, str) or ROLE_PATTERN.fullmatch(role) is None:
        raise ValueError(ROLE_ERROR)
    return role


def redact_token(value, token):
    """Recursively scrub a CLI session token from strings, mapping keys, and containers."""
    if not token:
        return value
    pattern = re.compile(re.escape(str(token)), re.IGNORECASE)

    def scrub(text: str) -> str:
        return pattern.sub(REDACTED, text)

    def walk(node):
        if isinstance(node, str):
            return scrub(node)
        if isinstance(node, dict):
            return {
                (scrub(key) if isinstance(key, str) else key): walk(item)
                for key, item in node.items()
            }
        if isinstance(node, (list, tuple)):
            return [walk(item) for item in node]
        return node

    return walk(value)


class TeamUpClientError(Exception):
    def __init__(self, code: str, message: str = "", *, status: int | None = None, retryable: bool = False):
        self.code = str(code or "workbench_rejected")
        self.message = str(message or self.code)
        self.status = status
        self.retryable = bool(retryable)
        super().__init__(self.message if self.message == self.code else f"{self.code}: {self.message}")


@dataclass(frozen=True)
class SessionInfo:
    port: int
    token: str
    pid: int | None = None
    data_dir: str | None = None
    session_file: str = ""


def session_dir_candidates(session_dir=None, *, environ=None, home=None) -> list[Path]:
    """Resolve candidate Team Up session directories in deterministic priority order."""
    env = os.environ if environ is None else environ
    explicit = str(session_dir or "").strip()
    if explicit:
        candidate = Path(explicit).expanduser()
        if not candidate.is_absolute():
            candidate = candidate.resolve()
        if candidate.is_absolute():
            return [candidate]
    override = str(env.get("TEAMUP_SESSION_DIR") or "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.is_absolute():
            return [candidate]
    home_dir = Path(home) if home is not None else Path.home()
    candidates: list[Path] = []

    def add(path: Path | None) -> None:
        if path is not None and path not in candidates:
            candidates.append(path)

    def env_absolute(name: str) -> Path | None:
        raw = str(env.get(name) or "").strip()
        if not raw:
            return None
        candidate = Path(raw).expanduser()
        return candidate if candidate.is_absolute() else None

    if os.name == "nt":
        local_app = env_absolute("LOCALAPPDATA") or (home_dir / "AppData" / "Local")
        add(local_app / "TeamUp")
    if sys.platform == "darwin":
        add(home_dir / "Library" / "Application Support" / "TeamUp")
    xdg_data = env_absolute("XDG_DATA_HOME")
    xdg_state = env_absolute("XDG_STATE_HOME")
    data_candidates: list[Path] = []
    if xdg_data is not None:
        data_candidates.append(xdg_data / "teamup")
    data_candidates.append(home_dir / ".local" / "share" / "teamup")
    state_candidates: list[Path] = []
    if xdg_state is not None:
        state_candidates.append(xdg_state / "teamup")
    state_candidates.append(home_dir / ".local" / "state" / "teamup")
    if os.name == "nt" or sys.platform == "darwin":
        for path in (*data_candidates, *state_candidates):
            add(path)
    else:
        # Linux: prefer XDG state dirs to match daemon.cli_session_dir().
        for path in (*state_candidates, *data_candidates):
            add(path)
    return candidates


def _json_object(raw: str) -> dict:
    def unique_pairs(pairs):
        data = dict(pairs)
        if len(data) != len(pairs):
            raise ValueError("duplicate fields")
        return data

    parsed = json.loads(raw, object_pairs_hook=unique_pairs)
    if not isinstance(parsed, dict):
        raise ValueError("expected object")
    return parsed


def _reject_unsafe_session_path(session: Path, session_dir: Path) -> None:
    if os.name == "nt":
        for part in (session, *session.parents):
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("unsafe session path")
        return
    for part in (session, session_dir):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError("unsafe session path")
    for part in session_dir.parents:
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) and getattr(info, "st_uid", 0) != 0:
            raise ValueError("unsafe session path")


def _load_session_file(session: Path, session_dir: Path) -> SessionInfo:
    try:
        if not session.is_absolute():
            raise ValueError("relative session path")
        _reject_unsafe_session_path(session, session_dir)
        info = session.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("session is not a regular file")
        with session.open("rb") as handle:
            raw = handle.read(MAX_SESSION_BYTES + 1)
        if len(raw) > MAX_SESSION_BYTES:
            raise ValueError("session file too large")
        data = _json_object(raw.decode("utf-8-sig"))
        port = data.get("port")
        token = data.get("token")
        if (data.get("schema") != SESSION_SCHEMA
                or type(port) is not int or not 1 <= port <= 65535
                or not isinstance(token, str) or _HEX64.fullmatch(token) is None):
            raise ValueError("invalid session payload")
    except (OSError, UnicodeError, ValueError, KeyError, RecursionError):
        raise TeamUpClientError(
            "cli_session_unavailable",
            "Team Up cli-session.json is missing or invalid; start the Team Up workbench first.",
        ) from None
    pid = data.get("pid")
    raw_data_dir = data.get("dataDir")
    data_dir = str(raw_data_dir).strip() if isinstance(raw_data_dir, str) and raw_data_dir.strip() else None
    return SessionInfo(
        port=port,
        token=token,
        pid=pid if type(pid) is int else None,
        data_dir=data_dir,
        session_file=str(session),
    )


def discover_session(session_dir=None, *, environ=None, home=None) -> SessionInfo:
    """Find and validate cli-session.json across the supported session directories."""
    for directory in session_dir_candidates(session_dir, environ=environ, home=home):
        session = directory / SESSION_FILENAME
        try:
            exists = os.path.lexists(session)
        except OSError:
            exists = False
        if exists:
            return _load_session_file(session, directory)
    raise TeamUpClientError(
        "cli_session_unavailable",
        "Team Up cli-session.json was not found; start the Team Up workbench first.",
    )


class TeamUpSessionClient:
    """Loopback Team Up workbench client with HMAC proof and one hot-reload retry."""

    def __init__(self, *, role: str = "kimiwork", session_dir=None, request_timeout: float = 35.0):
        self.role = validate_role(role)
        self.session_dir = session_dir
        self.request_timeout = float(request_timeout)
        self._session: SessionInfo | None = None

    @property
    def session(self) -> SessionInfo | None:
        return self._session

    def reload_session(self) -> SessionInfo:
        self._session = discover_session(self.session_dir)
        return self._session

    def _ensure_session(self) -> SessionInfo:
        if self._session is None:
            return self.reload_session()
        return self._session

    def _prove_connection(self, conn: http.client.HTTPConnection, session: SessionInfo) -> None:
        try:
            conn.connect()
            identity = conn.sock
            conn.auto_open = False
            challenge = secrets.token_hex(32)
            conn.request("GET", ROUTE_PROOF + "?challenge=" + challenge)
            verification = conn.getresponse()
            expected = hmac.new(
                session.token.encode("ascii"),
                (CLI_PROOF_PREFIX + challenge).encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            raw = verification.read(513)
        except (OSError, http.client.HTTPException, ValueError):
            raise TeamUpClientError(
                "workbench_unavailable",
                "Team Up workbench connection failed.",
                retryable=True,
            ) from None
        if verification.status != 200:
            raise TeamUpClientError(
                "cli_session_stale",
                f"Team Up CLI proof was rejected (HTTP {verification.status}).",
                status=verification.status,
                retryable=(verification.status in (401, 403)),
            )
        if len(raw) > 512 or conn.sock is not identity:
            raise TeamUpClientError(
                "cli_session_stale",
                "Team Up CLI proof verification failed.",
                retryable=True,
            )
        try:
            proof_data = json.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            raise TeamUpClientError(
                "cli_session_stale",
                "Team Up CLI proof verification failed.",
                retryable=True,
            ) from None
        proof = proof_data.get("proof") if isinstance(proof_data, dict) else None
        if (not isinstance(proof, str)
                or _HEX64.fullmatch(proof) is None
                or not hmac.compare_digest(proof, expected)):
            raise TeamUpClientError(
                "cli_session_stale",
                "Team Up CLI proof verification failed.",
                retryable=True,
            )

    def _request_once(self, session: SessionInfo, method: str, path: str, *, data, timeout: float) -> dict:
        method = method.upper()
        safe_replay = method == "GET"
        headers = {"X-TeamUp-CLI-Token": session.token, "Accept": "application/json"}
        body = None
        if data is not None:
            try:
                body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except (TypeError, ValueError):
                raise TeamUpClientError("invalid_request", "Request payload is not JSON serializable.") from None
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection("127.0.0.1", session.port, timeout=timeout)
        response = None
        try:
            self._prove_connection(conn, session)
            try:
                conn.request(method, path, body, headers=headers)
                response = conn.getresponse()
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            except (OSError, http.client.HTTPException):
                raise TeamUpClientError(
                    "workbench_unavailable",
                    "Team Up workbench connection failed.",
                    # Once a non-idempotent POST body has been sent, never replay it.
                    retryable=safe_replay,
                ) from None
            status = response.status
            if len(raw) > MAX_RESPONSE_BYTES:
                raise TeamUpClientError(
                    "response_too_large",
                    "Team Up workbench response exceeded size limit.",
                    status=status,
                )
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeError, ValueError, RecursionError):
                raise TeamUpClientError(
                    "invalid_workbench_response",
                    f"Team Up workbench returned non-JSON response (HTTP {status}).",
                    status=status,
                    retryable=False,
                ) from None
            if not isinstance(parsed, dict):
                raise TeamUpClientError(
                    "invalid_workbench_response",
                    f"Team Up workbench returned non-object response (HTTP {status}).",
                    status=status,
                    retryable=False,
                )
            redacted = redact_token(parsed, session.token)
            if status >= 300:
                raw_code = redacted.get("code")
                code = (raw_code if isinstance(raw_code, str) and _ERROR_CODE_PATTERN.fullmatch(raw_code)
                        else "workbench_rejected")
                code = redact_token(code, session.token)
                message = (redacted.get("error") or redacted.get("message")
                           or f"Team Up workbench rejected request (HTTP {status}).")
                raise TeamUpClientError(
                    code,
                    redact_token(str(message)[:500], session.token),
                    status=status,
                    retryable=(status == 403 and safe_replay and code in AUTH_INVALID_CODES),
                )
            if redacted.get("ok") is False:
                raw_code = redacted.get("code")
                code = (raw_code if isinstance(raw_code, str) and _ERROR_CODE_PATTERN.fullmatch(raw_code)
                        else "workbench_rejected")
                code = redact_token(code, session.token)
                message = redacted.get("error") or redacted.get("message") or code
                raise TeamUpClientError(
                    code,
                    redact_token(str(message)[:500], session.token),
                    status=status,
                )
            return redacted
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass
            try:
                conn.close()
            except OSError:
                pass

    def call(self, method: str, path: str, *, data=None, timeout: float | None = None, _retried: bool = False) -> dict:
        session = self._ensure_session()
        effective_timeout = self.request_timeout if timeout is None else float(timeout)
        try:
            return self._request_once(session, method, path, data=data, timeout=effective_timeout)
        except TeamUpClientError as exc:
            safe = TeamUpClientError(
                exc.code,
                redact_token(exc.message, session.token),
                status=exc.status,
                retryable=exc.retryable,
            )
            if not _retried and safe.retryable:
                self.reload_session()
                return self.call(method, path, data=data, timeout=timeout, _retried=True)
            raise safe from None
        except Exception as exc:
            message = redact_token(
                f"Team Up workbench request failed: {type(exc).__name__}",
                session.token,
            )
            raise TeamUpClientError("workbench_unavailable", message) from None

    def wait_for_card(self, *, timeout_sec: int = 300, auto_claim: bool = True) -> dict:
        payload = {
            "role": self.role,
            "timeoutSec": int(timeout_sec),
            "timeout_sec": int(timeout_sec),
            "autoClaim": bool(auto_claim),
            "auto_claim": bool(auto_claim),
        }
        return self.call("POST", ROUTE_WAIT, data=payload, timeout=float(timeout_sec) + 30.0)

    def list_cards(self) -> dict:
        return self.call("GET", ROUTE_CARDS + "?" + urlencode({"role": self.role}))

    def heartbeat(self, *, dispatch_id: str, message: str) -> dict:
        payload = {
            "role": self.role,
            "dispatchId": dispatch_id,
            "dispatch_id": dispatch_id,
            "message": message,
        }
        return self.call("POST", ROUTE_HEARTBEAT, data=payload)

    def submit_card(
        self,
        *,
        dispatch_id: str,
        summary: str,
        passed: bool = True,
        reason: str = "",
        model: str = "",
        usage: dict | None = None,
    ) -> dict:
        payload = {
            "role": self.role,
            "dispatchId": dispatch_id,
            "dispatch_id": dispatch_id,
            "summary": summary,
            "passed": bool(passed),
            "reason": reason,
        }
        if model:
            payload["model"] = model
        if usage is not None:
            payload["usage"] = usage
        return self.call("POST", ROUTE_SUBMIT, data=payload, timeout=SUBMIT_TIMEOUT_SEC)

    def release_card(self, *, dispatch_id: str, reason: str) -> dict:
        payload = {
            "role": self.role,
            "dispatchId": dispatch_id,
            "dispatch_id": dispatch_id,
            "reason": reason,
        }
        return self.call("POST", ROUTE_RELEASE, data=payload)

    def list_files(self, *, dispatch_id: str, subdir: str = "", max_entries: int = 200) -> dict:
        payload = {
            "role": self.role,
            "dispatchId": dispatch_id,
            "dispatch_id": dispatch_id,
            "subdir": subdir,
            "maxEntries": int(max_entries),
        }
        return self.call("POST", ROUTE_FS_LIST, data=payload)

    def read_file(self, *, dispatch_id: str, path: str, start_line: int = 1, end_line: int = 400) -> dict:
        payload = {
            "role": self.role,
            "dispatchId": dispatch_id,
            "dispatch_id": dispatch_id,
            "path": path,
            "startLine": int(start_line),
            "endLine": int(end_line),
        }
        return self.call("POST", ROUTE_FS_READ, data=payload)

    def read_files_batch(self, *, dispatch_id: str, items: list[dict]) -> dict:
        payload = {
            "role": self.role,
            "dispatchId": dispatch_id,
            "dispatch_id": dispatch_id,
            "items": items,
        }
        return self.call("POST", ROUTE_FS_READ_BATCH, data=payload)

    def edit_file(
        self,
        *,
        dispatch_id: str,
        path: str,
        mode: str = "replace",
        target: str | None = None,
        replacement: str | None = None,
        content: str | None = None,
        expected_count: int = 1,
        expected_hash: str | None = None,
        operation_id: str | None = None,
    ) -> dict:
        payload: dict = {
            "role": self.role,
            "dispatchId": dispatch_id,
            "dispatch_id": dispatch_id,
            "path": path,
            "mode": mode,
            "expectedCount": int(expected_count),
        }
        if target is not None:
            payload["target"] = target
        if replacement is not None:
            payload["replacement"] = replacement
        if content is not None:
            payload["content"] = content
        if expected_hash is not None:
            payload["expectedHash"] = expected_hash
        if operation_id is not None:
            payload["operationId"] = operation_id
        return self.call("POST", ROUTE_FS_EDIT, data=payload)

    def run_verify(self, *, dispatch_id: str) -> dict:
        payload = {
            "role": self.role,
            "dispatchId": dispatch_id,
            "dispatch_id": dispatch_id,
        }
        return self.call("POST", ROUTE_VERIFY, data=payload, timeout=SUBMIT_TIMEOUT_SEC)


class FrameError(Exception):
    pass


class InvalidFrameEncoding(FrameError):
    pass


class FrameReader:
    """Read JSON payload frames, auto-detecting NDJSON vs Content-Length from the first frame."""

    def __init__(self, stream):
        if isinstance(stream, io.TextIOBase):
            raise TypeError("FrameReader requires a binary stream")
        self._stream = stream
        self.mode: str | None = None

    def _readline(self) -> bytes | None:
        raw = self._stream.readline(MAX_FRAME_BYTES + 1)
        if raw is None:
            return None
        if isinstance(raw, str):
            raise TypeError("FrameReader requires a binary stream")
        if raw == b"":
            return None
        if len(raw) > MAX_FRAME_BYTES:
            raise FrameError("frame line exceeds size limit")
        return raw

    def _read_exact(self, count: int) -> bytes | None:
        if count == 0:
            return b""
        chunks: list[bytes] = []
        remaining = count
        while remaining > 0:
            chunk = self._stream.read(remaining)
            if chunk is None:
                return None
            if isinstance(chunk, str):
                raise TypeError("FrameReader requires a binary stream")
            if chunk == b"":
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _decode(self, raw: bytes) -> str:
        if len(raw) > MAX_FRAME_BYTES:
            raise FrameError("frame body exceeds size limit")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise InvalidFrameEncoding("frame is not valid UTF-8") from None

    def _read_content_length(self, first_line: bytes) -> bytes:
        headers: list[bytes] = []
        line = first_line
        while True:
            stripped = line.strip()
            if not stripped:
                break
            headers.append(stripped)
            if len(headers) > MAX_HEADER_LINES:
                raise FrameError("too many frame headers")
            following = self._readline()
            if following is None:
                raise FrameError("unexpected EOF in frame headers")
            line = following
        length: int | None = None
        for header in headers:
            match = _CONTENT_LENGTH_HEADER.match(header)
            if match is None:
                continue
            try:
                value = int(match.group(1))
            except ValueError:
                raise FrameError("invalid Content-Length header") from None
            if length is not None and value != length:
                raise FrameError("conflicting Content-Length headers")
            length = value
        if length is None:
            raise FrameError("missing Content-Length header")
        if length > MAX_FRAME_BYTES:
            raise FrameError("frame body exceeds size limit")
        body = self._read_exact(length)
        if body is None:
            raise FrameError("unexpected EOF in frame body")
        return body

    def read_frame(self) -> str | None:
        if self.mode is None:
            first = self._readline()
            while first is not None and not first.strip():
                first = self._readline()
            if first is None:
                return None
            if _FRAME_HEADER_PREFIX.match(first.lstrip()):
                self.mode = FRAME_CONTENT_LENGTH
                return self._decode(self._read_content_length(first))
            self.mode = FRAME_NDJSON
            return self._decode(first)
        if self.mode == FRAME_CONTENT_LENGTH:
            line = self._readline()
            while line is not None and not line.strip():
                line = self._readline()
            if line is None:
                return None
            return self._decode(self._read_content_length(line))
        line = self._readline()
        while line is not None and not line.strip():
            line = self._readline()
        if line is None:
            return None
        return self._decode(line)


class FrameWriter:
    """Serialize protocol payloads using the negotiated framing mode."""

    def __init__(self, stream, mode: str = FRAME_NDJSON):
        self._stream = stream
        self.mode = mode if mode in (FRAME_NDJSON, FRAME_CONTENT_LENGTH) else FRAME_NDJSON

    def encode(self, payload) -> bytes:
        body = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if self.mode == FRAME_CONTENT_LENGTH:
            return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        return body + b"\n"

    def write_message(self, payload) -> None:
        data = self.encode(payload)
        self._stream.write(data)
        flush = getattr(self._stream, "flush", None)
        if callable(flush):
            flush()


class InvalidParams(Exception):
    pass


def _check_arguments(arguments: dict, allowed: set[str]) -> None:
    for key in arguments:
        if key not in allowed:
            raise InvalidParams(f"unexpected argument: {key}")


_USAGE_INT_KEYS = frozenset((
    "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens",
))
_USAGE_ALLOWED_KEYS = _USAGE_INT_KEYS | frozenset(("input_includes_cache",))
_SQLITE_INT64_MAX = 9_223_372_036_854_775_807
_MCP_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff]")


def _validate_model_argument(raw) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise InvalidParams("model must be a string")
    if _MCP_CONTROL_RE.search(raw):
        raise InvalidParams("model contains invalid control characters")
    cleaned = raw.strip()
    if len(cleaned) > 96:
        raise InvalidParams("model exceeds max length of 96 characters")
    return cleaned


def _validate_usage_argument(raw) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise InvalidParams("usage must be an object")
    unknown = sorted(str(k) for k in raw.keys() if k not in _USAGE_ALLOWED_KEYS)
    if unknown:
        raise InvalidParams(f"unknown usage fields: {', '.join(unknown[:6])}")
    cleaned: dict = {}
    for key in _USAGE_INT_KEYS:
        if key not in raw:
            continue
        val = raw[key]
        if type(val) is not int or val < 0 or val > _SQLITE_INT64_MAX:
            raise InvalidParams(f"usage.{key} must be an integer between 0 and 2^63-1")
        cleaned[key] = val
    if "input_includes_cache" in raw:
        flag = raw["input_includes_cache"]
        if type(flag) is not bool:
            raise InvalidParams("usage.input_includes_cache must be a boolean")
        cleaned["input_includes_cache"] = flag
    return cleaned or None


def _string_argument(arguments: dict, name: str, *, required: bool = True, default: str = "",
                     max_length: int = 4096, allow_empty: bool = False, strip: bool = True) -> str:
    if name not in arguments:
        if required:
            raise InvalidParams(f"missing required argument: {name}")
        return default
    value = arguments[name]
    if not isinstance(value, str):
        raise InvalidParams(f"{name} must be a string")
    if len(value) > max_length:
        raise InvalidParams(f"{name} exceeds maximum length {max_length}")
    text = value.strip() if strip else value
    if not text and not allow_empty:
        raise InvalidParams(f"{name} must be a non-empty string")
    return text


def _integer_argument(arguments: dict, name: str, *, default: int, minimum: int, maximum: int) -> int:
    value = arguments.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidParams(f"{name} must be an integer")
    if not minimum <= value <= maximum:
        raise InvalidParams(f"{name} must be between {minimum} and {maximum}")
    return value


def _boolean_argument(arguments: dict, name: str, *, default: bool) -> bool:
    value = arguments.get(name, default)
    if not isinstance(value, bool):
        raise InvalidParams(f"{name} must be a boolean")
    return value


def tool_definitions(role: str) -> list[dict]:
    bound = f"本实例已绑定 role={role}，工具参数无法覆盖 / Bound role={role} (arguments cannot override it)."
    return [
        {
            "name": "teamup_wait_for_card",
            "description": (
                "无单时静默长轮询阻塞等待分给本端的卡片，不消耗模型 Token；拿到卡片后必须严格在返回的 "
                "worktreePath 与 paths 写域内开发；返回 timeout: true 时可继续下一轮等待或交由定时任务退出。"
                "Long-poll watchdog that blocks silently without consuming model tokens; once a card is returned, "
                "develop strictly inside worktreePath and paths; on timeout: true, start the next wait or exit "
                "the scheduled task. " + bound
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "timeout_sec": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 300,
                        "default": 300,
                        "description": "长轮询等待秒数（1..300，默认 300）/ Long-poll wait seconds (1-300, default 300).",
                    },
                    "auto_claim": {
                        "type": "boolean",
                        "default": True,
                        "description": "取到卡片后是否自动领单并创建租约（默认 true）/ Auto-claim the card when it arrives (default true).",
                    },
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "teamup_list_cards",
            "description": (
                "只读查看分给本端的排队卡片与当前持有租约，不修改任何状态。"
                "Read-only view of queued cards assigned to this role and the currently held lease. " + bound
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        {
            "name": "teamup_heartbeat",
            "description": (
                "长任务中途汇报进度并顺延租约，防止租约过期被回收；需传入 dispatch_id 与进度 message。"
                "Report mid-task progress and extend the lease so it does not expire. " + bound
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dispatch_id": {
                        "type": "string",
                        "description": "当前持有租约的 dispatch_id / Current dispatch_id holding the lease.",
                    },
                    "message": {
                        "type": "string",
                        "description": "进度汇报内容 / Human-readable progress message.",
                    },
                },
                "required": ["dispatch_id", "message"],
                "additionalProperties": False,
            },
        },
        {
            "name": "teamup_submit_card",
            "description": (
                "提交当前卡片成果，触发 Team Up 写域检查与 verifyCommands 客观门禁。"
                "若返回 retryInPlace: true，请根据 outOfScopePaths 或 verifyFailure 在同一 worktreePath 内"
                "直接修复后再次提交（最多 3 次）。"
                "Submit the card result to trigger Team Up write-scope checks and objective verifyCommands gates. "
                "When retryInPlace: true is returned, fix directly inside the same worktreePath based on "
                "outOfScopePaths or verifyFailure and submit again (max 3 attempts). " + bound
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dispatch_id": {
                        "type": "string",
                        "description": "当前持有租约的 dispatch_id / Current dispatch_id holding the lease.",
                    },
                    "summary": {
                        "type": "string",
                        "description": "本次交付摘要 / Delivery summary.",
                    },
                    "passed": {
                        "type": "boolean",
                        "default": True,
                        "description": "自检是否通过（默认 true）/ Whether self-checks passed (default true).",
                    },
                    "reason": {
                        "type": "string",
                        "default": "",
                        "description": "未通过或需要说明的原因（可选）/ Optional failure or clarification reason.",
                    },
                    "model": {
                        "type": "string",
                        "maxLength": 96,
                        "description": "当前执行模型名称（可选，用于账本归因）/ Optional model name for telemetry.",
                    },
                    "usage": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "input_tokens": {"type": "integer", "minimum": 0, "maximum": _SQLITE_INT64_MAX},
                            "cache_read_tokens": {"type": "integer", "minimum": 0, "maximum": _SQLITE_INT64_MAX},
                            "cache_write_tokens": {"type": "integer", "minimum": 0, "maximum": _SQLITE_INT64_MAX},
                            "output_tokens": {"type": "integer", "minimum": 0, "maximum": _SQLITE_INT64_MAX},
                            "input_includes_cache": {"type": "boolean"},
                        },
                        "description": "可选精确 token/缓存统计（缺失不要填 0）/ Optional exact token/cache counts (omit unknowns).",
                    },
                },
                "required": ["dispatch_id", "summary"],
                "additionalProperties": False,
            },
        },
        {
            "name": "teamup_release_card",
            "description": (
                "无法完成当前卡片时主动释放卡片以便重新调度；需提供 dispatch_id 与 reason。"
                "Actively release a card that cannot be completed so it can be rescheduled. " + bound
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dispatch_id": {
                        "type": "string",
                        "description": "要释放的 dispatch_id / dispatch_id to release.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "释放原因 / Reason for releasing the card.",
                    },
                },
                "required": ["dispatch_id", "reason"],
                "additionalProperties": False,
            },
        },
    ]


class McpWorkerServer:
    """Single-threaded stdio JSON-RPC 2.0 MCP worker bound to one Team Up role."""

    def __init__(self, *, role: str = "kimiwork", client: TeamUpSessionClient, log_stream=None):
        self.role = validate_role(role)
        self.client = client
        self._log_stream = log_stream if log_stream is not None else sys.stderr

    def _current_token(self) -> str:
        session = getattr(self.client, "_session", None)
        return str(getattr(session, "token", "") or "")

    def _log(self, message: str) -> None:
        token = self._current_token()
        text = redact_token(str(message), token) if token else str(message)
        try:
            self._log_stream.write(f"[teamup-mcp-worker] {text}\n")
            self._log_stream.flush()
        except Exception:
            pass

    @staticmethod
    def _result_response(request_id, result) -> dict:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _error_response(request_id, code: int, message: str) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        }

    def _sanitize_text(self, text: str) -> str:
        token = self._current_token()
        return redact_token(text, token) if token else text

    def _tool_result(self, payload) -> dict:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        return {
            "content": [{"type": "text", "text": self._sanitize_text(text)}],
            "isError": False,
        }

    def _tool_error_result(self, code: str, message: str) -> dict:
        safe_code = self._sanitize_text(str(code))
        safe_message = self._sanitize_text(str(message))
        payload = {"ok": False, "error": safe_code, "message": safe_message}
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return {
            "content": [{"type": "text", "text": self._sanitize_text(text)}],
            "isError": True,
        }

    def _invoke_tool(self, name: str, arguments: dict):
        # The bound --role is authoritative; never let a model-supplied role argument cross roles.
        arguments = {key: value for key, value in arguments.items() if key != "role"}
        if name == "teamup_wait_for_card":
            _check_arguments(arguments, {"timeout_sec", "auto_claim"})
            timeout_sec = _integer_argument(arguments, "timeout_sec", default=300, minimum=1, maximum=300)
            auto_claim = _boolean_argument(arguments, "auto_claim", default=True)
            return self.client.wait_for_card(timeout_sec=timeout_sec, auto_claim=auto_claim)
        if name == "teamup_list_cards":
            _check_arguments(arguments, set())
            return self.client.list_cards()
        if name == "teamup_heartbeat":
            _check_arguments(arguments, {"dispatch_id", "message"})
            dispatch_id = _string_argument(arguments, "dispatch_id", max_length=256)
            message = _string_argument(arguments, "message", max_length=4000)
            return self.client.heartbeat(dispatch_id=dispatch_id, message=message)
        if name == "teamup_submit_card":
            _check_arguments(arguments, {"dispatch_id", "summary", "passed", "reason", "model", "usage"})
            dispatch_id = _string_argument(arguments, "dispatch_id", max_length=256)
            summary = _string_argument(arguments, "summary", max_length=8000)
            passed = _boolean_argument(arguments, "passed", default=True)
            reason = _string_argument(
                arguments,
                "reason",
                required=False,
                default="",
                max_length=2000,
                allow_empty=True,
            )
            model = _validate_model_argument(arguments.get("model"))
            usage = _validate_usage_argument(arguments.get("usage"))
            return self.client.submit_card(
                dispatch_id=dispatch_id,
                summary=summary,
                passed=passed,
                reason=reason,
                model=model,
                usage=usage,
            )
        if name == "teamup_release_card":
            _check_arguments(arguments, {"dispatch_id", "reason"})
            dispatch_id = _string_argument(arguments, "dispatch_id", max_length=256)
            reason = _string_argument(arguments, "reason", max_length=2000)
            return self.client.release_card(dispatch_id=dispatch_id, reason=reason)
        raise InvalidParams(f"unknown tool: {name}")

    def _handle_tools_call(self, params) -> dict:
        if not isinstance(params, dict):
            raise InvalidParams("tools/call params must be an object")
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise InvalidParams("tools/call requires a string tool name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise InvalidParams("tools/call arguments must be an object")
        if name not in TOOL_NAMES:
            raise InvalidParams(f"unknown tool: {name}")
        try:
            payload = self._invoke_tool(name, arguments)
        except InvalidParams:
            raise
        except TeamUpClientError as exc:
            self._log(f"tool {name} failed: {exc.code}: {exc.message}")
            return self._tool_error_result(exc.code, exc.message)
        except Exception as exc:
            self._log(f"tool {name} raised {type(exc).__name__}")
            return self._tool_error_result(
                "tool_execution_failed",
                self._sanitize_text(f"tool execution failed: {type(exc).__name__}"),
            )
        return self._tool_result(payload)

    def handle_message(self, message):
        if not isinstance(message, dict):
            return self._error_response(None, -32600, "Invalid Request")
        has_id = "id" in message
        raw_id = message.get("id")
        if has_id and (isinstance(raw_id, bool) or not isinstance(raw_id, (str, int, type(None)))):
            return self._error_response(None, -32600, "Invalid Request")
        request_id = raw_id if has_id else None
        if message.get("jsonrpc") != "2.0":
            return self._error_response(request_id if has_id else None, -32600, "Invalid Request")
        method = message.get("method")
        if not isinstance(method, str) or not method:
            return self._error_response(request_id if has_id else None, -32600, "Invalid Request")
        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            if not has_id:
                return None
            return self._error_response(request_id, -32602, "Invalid params")
        if method == "notifications/initialized":
            if not has_id:
                return None
            return self._result_response(request_id, {})
        if method.startswith("notifications/") and not has_id:
            return None
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": VERSION},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": tool_definitions(self.role)}
            elif method == "tools/call":
                result = self._handle_tools_call(params)
            else:
                if not has_id:
                    return None
                return self._error_response(request_id, -32601, f"Method not found: {method}")
        except InvalidParams as exc:
            if not has_id:
                return None
            return self._error_response(request_id, -32602, str(exc))
        except Exception as exc:
            self._log(f"internal error handling {method}: {type(exc).__name__}")
            if not has_id:
                return None
            return self._error_response(request_id, -32603, "Internal error")
        if not has_id:
            return None
        return self._result_response(request_id, result)

    def handle_message_text(self, text: str):
        try:
            message = json.loads(text)
        except (ValueError, RecursionError):
            return self._error_response(None, -32700, "Parse error")
        return self.handle_message(message)

    def serve(self, in_stream, out_stream) -> None:
        reader = FrameReader(in_stream)
        writer = FrameWriter(out_stream, FRAME_NDJSON)
        while True:
            try:
                text = reader.read_frame()
            except InvalidFrameEncoding:
                writer.mode = reader.mode or FRAME_NDJSON
                try:
                    writer.write_message(self._error_response(None, -32700, "Parse error"))
                except OSError:
                    break
                continue
            except FrameError as exc:
                self._log(f"framing error: {exc}")
                break
            if text is None:
                break
            writer.mode = reader.mode or FRAME_NDJSON
            response = self.handle_message_text(text)
            if response is None:
                continue
            try:
                writer.write_message(response)
            except TypeError as exc:
                self._log(f"failed to serialize response: {type(exc).__name__}")
                try:
                    writer.write_message(self._error_response(None, -32603, "Internal error"))
                except (OSError, ValueError, TypeError):
                    break
            except (OSError, ValueError):
                break
        try:
            out_stream.flush()
        except (AttributeError, OSError):
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m teamupd.mcp_worker",
        description="Team Up zero-dependency stdio MCP worker server.",
    )
    parser.add_argument(
        "--role",
        default="kimiwork",
        help="Bound Team Up worker role for every tool call (default: kimiwork).",
    )
    parser.add_argument(
        "--session-dir",
        default=None,
        help="Directory containing cli-session.json (default: auto-discover).",
    )
    return parser


def main(argv=None, *, stdin=None, stdout=None, stderr=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not isinstance(args.role, str) or ROLE_PATTERN.fullmatch(args.role) is None:
        parser.error(ROLE_ERROR)
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    out_stream = stdout if stdout is not None else sys.stdout.buffer
    err_stream = stderr if stderr is not None else sys.stderr
    client = TeamUpSessionClient(role=args.role, session_dir=args.session_dir)
    server = McpWorkerServer(role=args.role, client=client, log_stream=err_stream)
    try:
        server.serve(in_stream, out_stream)
    except KeyboardInterrupt:
        return 0
    except BrokenPipeError:
        return 0
    except Exception as exc:
        try:
            message = f"[teamup-mcp-worker] fatal: {type(exc).__name__}\n"
            err_stream.write(message)
            err_stream.flush()
        except Exception:
            pass
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
