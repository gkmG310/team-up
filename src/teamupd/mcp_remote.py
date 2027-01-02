"""Zero-dependency Streamable HTTP + OAuth 2.0 PKCE MCP Gateway for Team Up v0.8.2.

Exposes Team Up pull-worker card lifecycle + strictly jailed workspace tools over
standard MCP Streamable HTTP (`POST /mcp`) protected by OAuth 2.0 Authorization Code
with mandatory PKCE (S256), RFC 9728 / RFC 8414 discovery metadata, and Google-only
Dynamic Client Registration (RFC 7591).

Intended to sit behind Tailscale Funnel (or another HTTPS reverse proxy) terminating
TLS onto loopback `127.0.0.1:8767`. Never exposes the main `teamupd` port (`8766`)
and never permits arbitrary shell execution.
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from . import DEFAULT_DATA_ROOT, VERSION
from .mcp_worker import (
    InvalidParams,
    TeamUpClientError,
    TeamUpSessionClient,
    _boolean_argument,
    _check_arguments,
    _integer_argument,
    _string_argument,
    _validate_model_argument,
    _validate_usage_argument,
    redact_token,
    tool_definitions as base_tool_definitions,
    validate_role,
)

DEFAULT_REMOTE_HOST = "127.0.0.1"
DEFAULT_REMOTE_PORT = 8767
DEFAULT_REMOTE_ROLE = "geminiweb"
ALLOWED_REMOTE_ROLES = frozenset((DEFAULT_REMOTE_ROLE,))
AUTH_STORE_FILENAME = "remote-mcp-auth.json"
AUTH_STORE_SCHEMA = "teamup.remote_mcp_auth.v1"
SCOPE_WORKER = "teamup:worker"
SUPPORTED_SCOPES = frozenset((SCOPE_WORKER,))
GOOGLE_CUSTOM_MCP_REDIRECT_PREFIX = "https://oauth-redirect.googleusercontent.com/r/"
_GOOGLE_CUSTOM_MCP_REDIRECT_RE = re.compile(
    r"^https://oauth-redirect\.googleusercontent\.com/r/[A-Za-z0-9_-]{1,128}$"
)
DEFAULT_STATIC_REDIRECT_URIS = (
    "https://gemini.google.com/oauth/callback",
    "https://vertexaisearch.cloud.google.com/oauth-redirect",
    GOOGLE_CUSTOM_MCP_REDIRECT_PREFIX,
)
SERVER_NAME = "teamup-remote-mcp"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

PBKDF2_ITERATIONS = 200_000
PBKDF2_MAX_ITERATIONS = 1_000_000
MAX_HTTP_BODY_BYTES = 1 * 1024 * 1024
MAX_DCR_CLIENTS = 16
MAX_ACTIVE_TOKENS = 16
ACCESS_TOKEN_TTL_SEC = 86400
ACCESS_TOKEN_TTL_MIN_SEC = 60
ACCESS_TOKEN_TTL_MAX_SEC = 7 * 24 * 3600
ACCESS_ROTATION_GRACE_SEC = 600
REFRESH_TOKEN_TTL_SEC = 30 * 24 * 3600
AUTH_CODE_TTL_SEC = 120
CSRF_TTL_SEC = 300
PIN_MAX_FAILURES = 5
PIN_LOCKOUT_SEC = 60
DCR_WINDOW_SEC = 60
DCR_MAX_REQUESTS = 10
REMOTE_WAIT_MAX_SEC = 20
_SQLITE_INT64_MAX = (1 << 63) - 1

_GOOGLE_EXACT_HOSTS = frozenset((
    "gemini.google.com",
    "vertexaisearch.cloud.google.com",
    "oauth.googleusercontent.com",
    "oauth-redirect.googleusercontent.com",
    "accounts.google.com",
))
_GOOGLE_HOST_SUFFIXES = (".google.com",)
_DNS_HOSTNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_SAFE_STATE_MAX_LEN = 4096

REMOTE_TOOL_NAMES = (
    "teamup_wait_for_card",
    "teamup_list_cards",
    "teamup_heartbeat",
    "teamup_submit_card",
    "teamup_release_card",
    "teamup_list_files",
    "teamup_read_file",
    "teamup_read_files_batch",
    "teamup_edit_file",
    "teamup_run_verify",
)
_REMOTE_TOOL_NAME_SET = frozenset(REMOTE_TOOL_NAMES)
_DIAG_ALLOWED_MCP_METHODS = frozenset((
    "initialize",
    "notifications/initialized",
    "ping",
    "tools/list",
    "tools/call",
    "notifications/cancelled",
))


def _hash_secret_pbkdf2(secret: str, *, salt_hex: str | None = None, iterations: int = PBKDF2_ITERATIONS) -> dict[str, Any]:
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), salt, int(iterations))
    return {"alg": "pbkdf2_sha256", "iter": int(iterations), "salt": salt.hex(), "hash": digest.hex()}


def _verify_secret_pbkdf2(candidate: str, record: Any) -> bool:
    if not isinstance(candidate, str) or not isinstance(record, dict):
        return False
    if record.get("alg") != "pbkdf2_sha256":
        return False
    try:
        salt = bytes.fromhex(str(record["salt"]))
        expected = bytes.fromhex(str(record["hash"]))
        iters = int(record["iter"])
    except (KeyError, TypeError, ValueError):
        return False
    if iters < 10_000 or iters > PBKDF2_MAX_ITERATIONS or not salt or not expected:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", candidate.encode("utf-8"), salt, iters)
    return hmac.compare_digest(actual, expected)


def _sha256_hex(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _effective_access_token_ttl_sec() -> int:
    raw = os.environ.get("TEAMUP_REMOTE_MCP_ACCESS_TTL_SEC")
    if isinstance(raw, str):
        cleaned = raw.strip()
        if re.fullmatch(r"[+-]?[0-9]+", cleaned):
            digits = cleaned.lstrip("+-")
            if len(digits) > 10:
                return ACCESS_TOKEN_TTL_MIN_SEC if cleaned.startswith("-") else ACCESS_TOKEN_TTL_MAX_SEC
            val = int(cleaned)
            return max(ACCESS_TOKEN_TTL_MIN_SEC, min(ACCESS_TOKEN_TTL_MAX_SEC, val))
    return ACCESS_TOKEN_TTL_SEC


def _sanitize_diag_value(val: Any, max_len: int = 128) -> str:
    text = str(val)
    if len(text) > max_len:
        text = text[:max_len] + "..."
    text = re.sub(r"[\x00-\x1f\x7f]", "?", text)
    return text.encode("ascii", "backslashreplace").decode("ascii")


def _diag_log(event: str, **fields: Any) -> None:
    try:
        ts = time.strftime("%H:%M:%S")
        safe_event = _sanitize_diag_value(event, 64)
        parts = " ".join(f"{k}={_sanitize_diag_value(v)}" for k, v in fields.items())
        line = f"[teamup-mcp-remote] {ts} {safe_event}" + (f" {parts}" if parts else "") + "\n"
        sys.stderr.write(line)
        sys.stderr.flush()
    except (OSError, UnicodeError):
        pass


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _is_loopback_host(host: str) -> bool:
    clean = str(host or "").strip().lower().strip("[]")
    if clean == "localhost":
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def _validate_public_url(raw_url: str, *, allow_http_loopback: bool = False) -> str:
    text = str(raw_url or "").strip().rstrip("/")
    if not text:
        raise ValueError("public URL is required")
    if re.search(r'[\x00-\x1f\x7f\s"\\]', text):
        raise ValueError("public URL contains forbidden characters")
    parsed = urlsplit(text)
    if parsed.fragment or parsed.query or parsed.username or parsed.password:
        raise ValueError("public URL must not contain query, fragment, or credentials")
    scheme = parsed.scheme.lower()
    if "%" in (parsed.netloc or ""):
        raise ValueError("public URL must not contain percent-encoding in host")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("public URL must include a hostname")
    if scheme == "https":
        pass
    elif scheme == "http" and allow_http_loopback and _is_loopback_host(host):
        pass
    else:
        raise ValueError("public URL must use https://")
    port = parsed.port
    netloc = f"[{host}]" if ":" in host else host
    if port is not None and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
        netloc = f"{netloc}:{port}"
    path = parsed.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, "", ""))


def _is_allowed_redirect_uri(uri: str, *, allow_localhost: bool = False) -> bool:
    if not isinstance(uri, str) or not uri or len(uri) > 2048:
        return False
    if re.search(r'[\x00-\x1f\x7f\s\\"]', uri):
        return False
    try:
        parsed = urlsplit(uri)
        port = parsed.port
    except ValueError:
        return False
    if parsed.fragment or parsed.username or parsed.password:
        return False
    if "%" in (parsed.netloc or ""):
        return False
    scheme = parsed.scheme.lower()
    raw_host = (parsed.hostname or "").strip().lower()
    if raw_host.endswith(".."):
        return False
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host:
        return False
    if scheme == "http":
        return bool(allow_localhost and _is_loopback_host(host))
    if scheme != "https":
        return False
    if port is not None and port != 443:
        return False
    if not _DNS_HOSTNAME_RE.fullmatch(host):
        return False
    if host in _GOOGLE_EXACT_HOSTS:
        return True
    return any(host.endswith(suffix) and len(host) > len(suffix) for suffix in _GOOGLE_HOST_SUFFIXES)


def _matches_registered_redirect_uri(
    redirect_uri: str,
    registered_uris: list[str],
    *,
    allow_google_prefix: bool,
) -> bool:
    if redirect_uri == GOOGLE_CUSTOM_MCP_REDIRECT_PREFIX:
        return False
    if redirect_uri in registered_uris:
        return True
    if allow_google_prefix and GOOGLE_CUSTOM_MCP_REDIRECT_PREFIX in registered_uris:
        return bool(_GOOGLE_CUSTOM_MCP_REDIRECT_RE.fullmatch(redirect_uri))
    return False


def _is_valid_scope(raw_scope: str) -> tuple[bool, str]:
    text = str(raw_scope or "").strip()
    if not text:
        return True, SCOPE_WORKER
    if len(text) > 200:
        return False, ""
    tokens = [tok for tok in text.split() if tok]
    if not tokens or any(tok not in SUPPORTED_SCOPES for tok in tokens):
        return False, ""
    dedup = list(dict.fromkeys(tokens))
    return True, " ".join(dedup)


def _normalize_origin(raw_origin: str) -> tuple[str, str, int | None] | None:
    if not isinstance(raw_origin, str) or not raw_origin or len(raw_origin) > 512:
        return None
    if raw_origin.lower() == "null":
        return None
    if re.search(r'[\x00-\x1f\x7f\s\\"?#]', raw_origin):
        return None
    try:
        parsed = urlsplit(raw_origin)
        port = parsed.port
    except ValueError:
        return None
    if parsed.path != "" or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return None
    if "%" in (parsed.netloc or "") or (parsed.netloc or "").endswith(":"):
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host or raw_host.endswith("."):
        return None
    return scheme, raw_host, port


def _is_allowed_origin(origin_header: str, *, expected_public_url: str, allow_localhost: bool = False) -> bool:
    norm = _normalize_origin(origin_header)
    if norm is None:
        return False
    scheme, host, port = norm
    pub = urlsplit(expected_public_url)
    pub_scheme = pub.scheme.lower()
    pub_host = (pub.hostname or "").strip().lower()
    pub_port = pub.port
    eff_port = port if port is not None else (443 if scheme == "https" else 80)
    eff_pub_port = pub_port if pub_port is not None else (443 if pub_scheme == "https" else 80)
    if scheme == pub_scheme and host == pub_host and eff_port == eff_pub_port:
        return True
    if scheme == "http":
        return bool(allow_localhost and _is_loopback_host(host))
    if scheme != "https" or eff_port != 443:
        return False
    if not _DNS_HOSTNAME_RE.fullmatch(host):
        return False
    return host in _GOOGLE_EXACT_HOSTS


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".teamup-auth-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        last_err: Exception | None = None
        for attempt in range(25):
            try:
                os.replace(tmp_name, path)
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                if attempt < 24:
                    time.sleep(0.02)
        if last_err is not None:
            raise last_err
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def remote_tool_definitions(role: str) -> list[dict[str, Any]]:
    bound = f"Bound immutably to Team Up role `{role}`."
    tools = []
    for item in base_tool_definitions(role):
        copy_item = json.loads(json.dumps(item))
        if copy_item.get("name") == "teamup_wait_for_card":
            copy_item["description"] = (
                "短轮询检查分给本端的卡片（远程模式默认 0 秒立即返回，无单秒退，上限 20 秒）。"
                "Check or short-poll queued cards assigned to this role (default 0s non-blocking, max 20s). "
                + bound
            )
            props = copy_item["inputSchema"]["properties"]
            props["timeout_sec"] = {
                "type": "integer",
                "minimum": 0,
                "maximum": REMOTE_WAIT_MAX_SEC,
                "default": 0,
                "description": "短轮询秒数（0..20，默认 0 立即返回）/ Short-poll seconds (0-20, default 0).",
            }
        tools.append(copy_item)

    tools.extend([
        {
            "name": "teamup_list_files",
            "description": (
                "列出当前持有租约工作区内的文件（自动跳过 .git / 依赖目录 / 敏感密钥文件，不跟随符号链接）。"
                "List files inside the active lease workspace (skips .git, dependencies, secrets, symlinks). "
                + bound
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dispatch_id": {"type": "string", "description": "当前持有租约的 dispatch_id。"},
                    "subdir": {"type": "string", "default": "", "description": "可选相对子目录。"},
                    "max_entries": {"type": "integer", "minimum": 1, "maximum": 500, "default": 200},
                },
                "required": ["dispatch_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "teamup_read_file",
            "description": (
                "按行范围读取当前租约工作区内的文本文件（单次最多 800 行 / 48 KiB，拒绝敏感文件与二进制文件）。"
                "Read a line range from a text file in the active lease workspace. " + bound
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dispatch_id": {"type": "string", "description": "当前持有租约的 dispatch_id。"},
                    "path": {"type": "string", "description": "相对工作区的文件路径。"},
                    "start_line": {"type": "integer", "minimum": 1, "default": 1},
                    "end_line": {"type": "integer", "minimum": 1, "default": 400},
                },
                "required": ["dispatch_id", "path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "teamup_read_files_batch",
            "description": (
                "批量只读读取当前租约工作区内的多个文本文件（1..16 个，整批内容预算 128 KiB，单条失败隔离，拒绝敏感文件与越界路径）。"
                "Read 1..16 workspace files in one batch with a 128 KiB total content budget and per-item error isolation. "
                + bound
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dispatch_id": {"type": "string", "description": "当前持有租约的 dispatch_id。"},
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 16,
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string", "description": "相对工作区的文件路径。"},
                                "start_line": {"type": "integer", "minimum": 1, "default": 1},
                                "end_line": {"type": "integer", "minimum": 1, "default": 400},
                            },
                            "required": ["path"],
                            "additionalProperties": False,
                        },
                        "description": "待读取文件列表（1..16 项）。",
                    },
                },
                "required": ["dispatch_id", "items"],
                "additionalProperties": False,
            },
        },
        {
            "name": "teamup_edit_file",
            "description": (
                "仅限 code 工作树租约且位于批准写域 paths 内的文件编辑工具（replace 精确替换或 write 覆盖写入，拒绝越界/符号链接/敏感文件）。"
                "Edit a file strictly within the active code lease worktreePath and approved paths allowlist. "
                + bound
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dispatch_id": {"type": "string", "description": "当前持有租约的 dispatch_id。"},
                    "path": {"type": "string", "description": "相对工作区的文件路径（须在 card.paths 批准范围内）。"},
                    "mode": {"type": "string", "enum": ["replace", "write"], "default": "replace"},
                    "target": {"type": "string", "description": "replace 模式必需：要匹配的精确原文本（不裁剪空白）。"},
                    "replacement": {"type": "string", "description": "replace 模式必需：替换后的新文本（可为空串，不裁剪空白）。"},
                    "content": {"type": "string", "description": "write 模式必需：完整 UTF-8 文件内容（可为空串，不裁剪空白）。"},
                    "expected_count": {"type": "integer", "minimum": 0, "default": 1, "description": "replace 模式预期命中次数（默认 1，0 表示全部替换）。"},
                    "expected_hash": {"type": "string", "description": "可选：乐观并发条件哈希（64 位 hex 或字面量 absent 表示要求文件不存在）。"},
                    "operation_id": {"type": "string", "minLength": 1, "maxLength": 128, "description": "可选：幂等操作 ID（1..128 字符），重复提交相同 ID 不重复写盘。"},
                },
                "required": ["dispatch_id", "path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "teamup_run_verify",
            "description": (
                "在当前 code 工作树内执行卡片预先配置的 verifyCommands（不接受任意 shell 命令）。"
                "Run only the card's pre-approved verifyCommands inside the active code worktree. " + bound
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dispatch_id": {"type": "string", "description": "当前持有租约的 dispatch_id。"},
                },
                "required": ["dispatch_id"],
                "additionalProperties": False,
            },
        },
    ])
    return tools


@dataclass
class _AuthCodeRecord:
    code_hash: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    scope: str
    role: str
    resource: str
    revocation_epoch: int
    expires_at: float


@dataclass
class _CsrfRecord:
    client_id: str
    redirect_uri: str
    code_challenge: str
    state: str
    scope: str
    role: str
    resource: str
    revocation_epoch: int
    expires_at: float


class RemoteOAuthStore:
    """Thread- and process-safe OAuth 2.0 + PKCE state backed by remote-mcp-auth.json."""

    def __init__(
        self,
        auth_file: Path,
        *,
        allow_localhost_redirect: bool = False,
        expected_role: str = DEFAULT_REMOTE_ROLE,
        expected_resource: str = "",
    ) -> None:
        self.auth_file = Path(auth_file)
        self.lock_file = self.auth_file.with_suffix(self.auth_file.suffix + ".lock")
        self.allow_localhost_redirect = bool(allow_localhost_redirect)
        self.expected_role = str(expected_role or DEFAULT_REMOTE_ROLE).strip().lower()
        self.expected_resource = str(expected_resource or "").strip().rstrip("/")
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        self._auth_codes: dict[str, _AuthCodeRecord] = {}
        self._csrf: dict[str, _CsrfRecord] = {}
        self._pin_failures: list[float] = []
        self._pin_inflight: int = 0
        self._pin_locked_until: float = 0.0
        self._dcr_requests: list[float] = []
        self._load_unlocked()

    @contextmanager
    def _file_tx(self, timeout_sec: float = 10.0):
        """Serialize cross-process read-modify-write transactions with an OS advisory lock."""
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + max(0.5, float(timeout_sec))
        handle = open(self.lock_file, "a+b")
        locked = False
        try:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        handle.seek(0)
                        if handle.read(1) == b"":
                            handle.write(b"\x00")
                            handle.flush()
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"Timed out acquiring lock for {self.auth_file}")
                    time.sleep(0.02)
            yield
        finally:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                handle.close()
            except OSError:
                pass

    def _current_epoch_unlocked(self) -> int:
        raw = self._data.get("revocationEpoch", 1)
        try:
            val = int(raw)
        except (TypeError, ValueError):
            val = 1
        return max(1, val)

    def _bump_version_unlocked(self) -> None:
        raw = self._data.get("version", 0)
        try:
            ver = int(raw)
        except (TypeError, ValueError):
            ver = 0
        self._data["version"] = ver + 1
        self._data["revocationEpoch"] = self._current_epoch_unlocked()

    def _load_unlocked(self) -> None:
        last_err: Exception | None = None
        for attempt in range(25):
            try:
                text = self.auth_file.read_text(encoding="utf-8")
            except FileNotFoundError:
                self._data = {}
                return
            except PermissionError as exc:
                last_err = exc
                if attempt < 24:
                    time.sleep(0.02)
                    continue
                raise RuntimeError(f"Unable to read {self.auth_file}: {exc}") from exc
            try:
                raw = json.loads(text)
            except ValueError as exc:
                raise RuntimeError(f"Corrupted auth store {self.auth_file}: {exc}") from exc
            if not isinstance(raw, dict):
                raise RuntimeError(f"Invalid auth store format in {self.auth_file}")
            self._data = raw
            return
        if last_err is not None:
            raise RuntimeError(f"Unable to read {self.auth_file}: {last_err}") from last_err

    def _save_unlocked(self) -> None:
        self._bump_version_unlocked()
        _atomic_write_json(self.auth_file, self._data)

    def is_initialized(self) -> bool:
        with self._lock:
            self._load_unlocked()
            sc = self._data.get("staticClient")
            return bool(
                isinstance(sc, dict)
                and sc.get("clientId")
                and sc.get("secretHash")
                and isinstance(sc.get("redirectUris"), list)
                and sc.get("redirectUris")
                and self._data.get("pinHash")
            )

    def init_credentials(
        self,
        *,
        rotate_secret: bool = False,
        rotate_pin: bool = False,
        redirect_uris: list[str] | None = None,
    ) -> dict[str, Any]:
        validated_uris: list[str] | None = None
        if redirect_uris is not None:
            if not isinstance(redirect_uris, list) or not redirect_uris or len(redirect_uris) > 8:
                raise ValueError("redirect_uris must be 1..8 entries")
            validated_uris = []
            for uri in redirect_uris:
                if not isinstance(uri, str) or not _is_allowed_redirect_uri(uri, allow_localhost=self.allow_localhost_redirect):
                    raise ValueError(f"disallowed static redirect_uri: {uri}")
                validated_uris.append(uri)

        # Pre-compute PBKDF2 hashes outside locks so slow hashing never holds the file lock.
        new_secret_plain = secrets.token_urlsafe(32)
        new_secret_hash = _hash_secret_pbkdf2(new_secret_plain)
        new_pin_plain = f"{secrets.randbelow(10**8):08d}"
        new_pin_hash = _hash_secret_pbkdf2(new_pin_plain)

        with self._lock, self._file_tx():
            self._load_unlocked()
            now = time.time()
            out: dict[str, Any] = {"authFile": str(self.auth_file)}
            sc = dict(self._data["staticClient"]) if isinstance(self._data.get("staticClient"), dict) else {}
            need_secret = rotate_secret or not sc.get("clientId") or not sc.get("secretHash")
            if need_secret:
                cid = str(sc.get("clientId") or f"teamup-{secrets.token_hex(6)}")
                sc["clientId"] = cid
                sc["secretHash"] = new_secret_hash
                sc["updatedAt"] = now
                out["clientId"] = cid
                out["clientSecret"] = new_secret_plain
            else:
                out["clientId"] = str(sc["clientId"])
                out["clientSecret"] = "(unchanged; pass --rotate-secret to regenerate)"

            if validated_uris is not None:
                sc["redirectUris"] = list(validated_uris)
                sc["updatedAt"] = now
            elif not isinstance(sc.get("redirectUris"), list) or not sc.get("redirectUris"):
                sc["redirectUris"] = list(DEFAULT_STATIC_REDIRECT_URIS)
                sc["updatedAt"] = now
            self._data["staticClient"] = sc
            out["redirectUris"] = list(sc["redirectUris"])

            need_pin = rotate_pin or not isinstance(self._data.get("pinHash"), dict)
            if need_pin:
                self._data["pinHash"] = new_pin_hash
                out["adminPin"] = new_pin_plain
            else:
                out["adminPin"] = "(unchanged; pass --rotate-pin to regenerate)"

            self._data.setdefault("schema", AUTH_STORE_SCHEMA)
            self._data.setdefault("revocationEpoch", 1)
            self._data.setdefault("dcrClients", [])
            self._data.setdefault("tokens", [])
            self._save_unlocked()
            return out

    def revoke_all_tokens(self) -> int:
        with self._lock, self._file_tx():
            self._load_unlocked()
            tokens = self._data.get("tokens")
            count = len(tokens) if isinstance(tokens, list) else 0
            self._data["tokens"] = []
            self._data["revocationEpoch"] = self._current_epoch_unlocked() + 1
            self._auth_codes.clear()
            self._csrf.clear()
            if self.auth_file.is_file() or self._data:
                self._save_unlocked()
            return count

    def known_client(self, client_id: str) -> dict[str, Any] | None:
        cid = str(client_id or "").strip()
        if not cid:
            return None
        with self._lock:
            self._load_unlocked()
            sc = self._data.get("staticClient")
            if isinstance(sc, dict) and hmac.compare_digest(str(sc.get("clientId") or ""), cid):
                uris = list(sc.get("redirectUris") or []) if isinstance(sc.get("redirectUris"), list) else []
                return {"type": "static", "clientId": cid, "secretHash": sc.get("secretHash"), "redirectUris": uris}
            for item in self._data.get("dcrClients") or []:
                if isinstance(item, dict) and hmac.compare_digest(str(item.get("clientId") or ""), cid):
                    return {"type": "dcr", "clientId": cid, "redirectUris": list(item.get("redirectUris") or [])}
        return None

    def register_dcr_client(self, redirect_uris: list[str], client_name: str = "") -> tuple[int, dict[str, Any]]:
        now = time.time()
        with self._lock, self._file_tx():
            self._load_unlocked()
            self._dcr_requests = [t for t in self._dcr_requests if now - t < DCR_WINDOW_SEC]
            if len(self._dcr_requests) >= DCR_MAX_REQUESTS:
                return 429, {"error": "rate_limit_exceeded", "error_description": "Too many client registrations"}
            self._dcr_requests.append(now)
            if not isinstance(redirect_uris, list) or not redirect_uris or len(redirect_uris) > 8:
                return 400, {"error": "invalid_redirect_uri", "error_description": "redirect_uris must be 1..8 entries"}
            cleaned: list[str] = []
            for uri in redirect_uris:
                if not isinstance(uri, str) or not _is_allowed_redirect_uri(uri, allow_localhost=self.allow_localhost_redirect):
                    return 400, {
                        "error": "invalid_redirect_uri",
                        "error_description": "Only Google OAuth HTTPS redirect URIs are allowed",
                    }
                cleaned.append(uri)
            cid = f"dcr-{secrets.token_urlsafe(12)}"
            rec = {
                "clientId": cid,
                "clientName": str(client_name or "Gemini Web Connector")[:80],
                "redirectUris": cleaned,
                "createdAt": now,
            }
            active_cids = {
                str(t.get("clientId") or "")
                for t in (self._data.get("tokens") or [])
                if isinstance(t, dict) and float(t.get("refreshExpiresAt") or 0.0) > now
            }
            clients = [c for c in (self._data.get("dcrClients") or []) if isinstance(c, dict)]
            while len(clients) >= MAX_DCR_CLIENTS:
                evict_idx = next(
                    (i for i, c in enumerate(clients) if str(c.get("clientId") or "") not in active_cids),
                    None,
                )
                if evict_idx is None:
                    return 429, {"error": "rate_limit_exceeded", "error_description": "Active client limit reached"}
                clients.pop(evict_idx)
            clients.append(rec)
            self._data["dcrClients"] = clients
            self._save_unlocked()
            return 201, {
                "client_id": cid,
                "client_name": rec["clientName"],
                "redirect_uris": cleaned,
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
                "scope": SCOPE_WORKER,
            }

    def validate_authorize_params(self, params: dict[str, str]) -> tuple[str | None, dict[str, Any] | None]:
        if params.get("response_type") != "code":
            return "unsupported_response_type", None
        client_id = str(params.get("client_id") or "").strip()
        client = self.known_client(client_id)
        if client is None:
            return "unauthorized_client", None
        redirect_uri = str(params.get("redirect_uri") or "").strip()
        if not _is_allowed_redirect_uri(redirect_uri, allow_localhost=self.allow_localhost_redirect):
            return "invalid_redirect_uri", None
        registered_uris = client.get("redirectUris") or []
        if not registered_uris or not _matches_registered_redirect_uri(
            redirect_uri,
            registered_uris,
            allow_google_prefix=(client.get("type") == "static"),
        ):
            return "invalid_redirect_uri", None
        challenge = str(params.get("code_challenge") or "").strip()
        method = str(params.get("code_challenge_method") or "").strip()
        if method != "S256" or not _PKCE_CHALLENGE_RE.fullmatch(challenge):
            return "invalid_request", None
        state = str(params.get("state") or "")
        if len(state) > _SAFE_STATE_MAX_LEN or re.search(r"[\x00-\x1f\x7f]", state) or len(urlencode({"state": state})) > 8192:
            return "invalid_request", None
        scope_ok, scope = _is_valid_scope(str(params.get("scope") or ""))
        if not scope_ok:
            return "invalid_scope", None
        if not self.expected_resource:
            return "invalid_target", None
        req_resource = str(params.get("resource") or "").strip().rstrip("/")
        if req_resource and req_resource != self.expected_resource:
            return "invalid_target", None
        return None, {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "state": state,
            "scope": scope,
            "role": self.expected_role,
            "resource": self.expected_resource,
        }

    def create_csrf(self, auth_params: dict[str, Any]) -> str:
        now = time.time()
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._load_unlocked()
            epoch = self._current_epoch_unlocked()
            self._csrf = {k: v for k, v in self._csrf.items() if v.expires_at > now}
            if len(self._csrf) >= 64:
                self._csrf.pop(next(iter(self._csrf)))
            self._csrf[token] = _CsrfRecord(
                client_id=auth_params["client_id"],
                redirect_uri=auth_params["redirect_uri"],
                code_challenge=auth_params["code_challenge"],
                state=auth_params["state"],
                scope=auth_params["scope"],
                role=str(auth_params.get("role") or self.expected_role),
                resource=str(auth_params.get("resource") or self.expected_resource),
                revocation_epoch=epoch,
                expires_at=now + CSRF_TTL_SEC,
            )
        return token

    def _client_has_redirect_unlocked(self, client_id: str, redirect_uri: str) -> bool:
        sc = self._data.get("staticClient")
        if isinstance(sc, dict) and hmac.compare_digest(str(sc.get("clientId") or ""), client_id):
            uris = sc.get("redirectUris") if isinstance(sc.get("redirectUris"), list) else []
            return _matches_registered_redirect_uri(redirect_uri, uris, allow_google_prefix=True)
        for item in self._data.get("dcrClients") or []:
            if isinstance(item, dict) and hmac.compare_digest(str(item.get("clientId") or ""), client_id):
                uris = item.get("redirectUris") if isinstance(item.get("redirectUris"), list) else []
                return _matches_registered_redirect_uri(redirect_uri, uris, allow_google_prefix=False)
        return False

    def approve_with_pin(self, csrf_token: str, pin: str) -> tuple[int, str, str]:
        """Verify CSRF + concurrency-bounded rate-limited Admin PIN (PBKDF2 runs outside lock)."""
        now = time.time()
        with self._lock:
            self._load_unlocked()
            cur_epoch = self._current_epoch_unlocked()
            self._csrf = {k: v for k, v in self._csrf.items() if v.expires_at > now}
            rec = self._csrf.pop(str(csrf_token or ""), None)
            if rec is None or rec.revocation_epoch != cur_epoch:
                return 400, "invalid_csrf", "授权会话已过期或无效，请重新从 Gemini 发起关联。"
            if not self.expected_resource or rec.role != self.expected_role or rec.resource != self.expected_resource:
                return 400, "invalid_csrf", "授权目标身份或资源已变更，请重新发起关联。"
            if not self._client_has_redirect_unlocked(rec.client_id, rec.redirect_uri):
                return 400, "invalid_csrf", "客户端回调地址已变更，请重新发起关联。"
            self._pin_failures = [t for t in self._pin_failures if now - t < PIN_LOCKOUT_SEC]
            if now < self._pin_locked_until or (len(self._pin_failures) + self._pin_inflight) >= PIN_MAX_FAILURES:
                wait_s = max(1, int(self._pin_locked_until - now)) if now < self._pin_locked_until else PIN_LOCKOUT_SEC
                return 429, "rate_limited", f"失败次数过多或并发请求过多，请 {wait_s} 秒后重试。"
            pin_hash_rec = dict(self._data["pinHash"]) if isinstance(self._data.get("pinHash"), dict) else None
            self._pin_inflight += 1
        try:
            pin_ok = _verify_secret_pbkdf2(str(pin or "").strip(), pin_hash_rec)
        finally:
            now2 = time.time()
            with self._lock:
                self._pin_inflight = max(0, self._pin_inflight - 1)
        with self._lock:
            self._load_unlocked()
            cur_epoch2 = self._current_epoch_unlocked()
            if rec.revocation_epoch != cur_epoch2:
                return 400, "invalid_csrf", "授权会话已因撤销失效，请重新发起关联。"
            if self._data.get("pinHash") != pin_hash_rec:
                return 400, "invalid_csrf", "授权 PIN 已轮换，请重新从 Gemini 发起关联。"
            if not self._client_has_redirect_unlocked(rec.client_id, rec.redirect_uri):
                return 400, "invalid_csrf", "客户端回调地址已变更，请重新发起关联。"
            if now2 < self._pin_locked_until:
                wait_s = max(1, int(self._pin_locked_until - now2))
                return 429, "rate_limited", f"失败次数过多，请 {wait_s} 秒后重试。"
            self._pin_failures = [t for t in self._pin_failures if now2 - t < PIN_LOCKOUT_SEC]
            if not pin_ok:
                self._pin_failures.append(now2)
                if len(self._pin_failures) >= PIN_MAX_FAILURES:
                    self._pin_locked_until = now2 + PIN_LOCKOUT_SEC
                    self._pin_failures.clear()
                    return 429, "rate_limited", "授权 PIN 连续错误过多，已临时锁定 60 秒。"
                return 403, "invalid_pin", "授权 PIN 不正确，请重新从 Gemini 发起关联。"
            self._pin_failures.clear()
            code = secrets.token_urlsafe(32)
            code_hash = _sha256_hex(code)
            self._auth_codes = {k: v for k, v in self._auth_codes.items() if v.expires_at > now2}
            self._auth_codes[code_hash] = _AuthCodeRecord(
                code_hash=code_hash,
                client_id=rec.client_id,
                redirect_uri=rec.redirect_uri,
                code_challenge=rec.code_challenge,
                scope=rec.scope,
                role=rec.role,
                resource=rec.resource,
                revocation_epoch=cur_epoch2,
                expires_at=now2 + AUTH_CODE_TTL_SEC,
            )
            query = {"code": code}
            if rec.state:
                query["state"] = rec.state
            sep = "&" if "?" in rec.redirect_uri else "?"
            return 302, f"{rec.redirect_uri}{sep}{urlencode(query)}", ""

    def _authenticate_token_client_unlocked(self, client_id: str, client_secret: str) -> tuple[bool, dict[str, Any] | None]:
        sc = self._data.get("staticClient")
        if isinstance(sc, dict) and hmac.compare_digest(str(sc.get("clientId") or ""), client_id):
            secret_rec = sc.get("secretHash")
            if not client_secret or not _verify_secret_pbkdf2(client_secret, secret_rec):
                return False, None
            return True, {"type": "static", "clientId": client_id}
        for item in self._data.get("dcrClients") or []:
            if isinstance(item, dict) and hmac.compare_digest(str(item.get("clientId") or ""), client_id):
                return True, {"type": "dcr", "clientId": client_id}
        return False, None

    def _client_lookup_for_auth(self, client_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._load_unlocked()
            sc = self._data.get("staticClient")
            if isinstance(sc, dict) and hmac.compare_digest(str(sc.get("clientId") or ""), client_id):
                sh = dict(sc["secretHash"]) if isinstance(sc.get("secretHash"), dict) else None
                return {"type": "static", "clientId": client_id, "secretHash": sh}
            for item in self._data.get("dcrClients") or []:
                if isinstance(item, dict) and hmac.compare_digest(str(item.get("clientId") or ""), client_id):
                    return {"type": "dcr", "clientId": client_id}
        return None

    def _verify_client_outside_lock(self, client_id: str, client_secret: str) -> tuple[bool, str | None, dict[str, Any] | None]:
        client = self._client_lookup_for_auth(client_id)
        if client is None:
            return False, None, None
        if client["type"] == "static":
            sh = client.get("secretHash")
            ok = bool(client_secret and _verify_secret_pbkdf2(client_secret, sh))
            return ok, "static", sh
        return True, "dcr", None

    def _entry_matches_binding(self, entry: dict[str, Any], *, current_epoch: int) -> bool:
        if not self.expected_resource:
            return False
        try:
            epoch = int(entry.get("revocationEpoch", 0))
        except (TypeError, ValueError):
            return False
        if epoch != current_epoch:
            return False
        if str(entry.get("role") or "") != self.expected_role:
            return False
        if str(entry.get("resource") or "") != self.expected_resource:
            return False
        scope_ok, _ = _is_valid_scope(str(entry.get("scope") or ""))
        return scope_ok and bool(str(entry.get("scope") or "").strip())

    def _issue_token_pair_unlocked(
        self,
        client_id: str,
        scope: str,
        now: float,
        *,
        role: str,
        resource: str,
        prev_access_hash: str = "",
        prev_access_expires_at: float = 0.0,
    ) -> dict[str, Any]:
        access_token = f"tma_{secrets.token_urlsafe(32)}"
        refresh_token = f"tmr_{secrets.token_urlsafe(32)}"
        epoch = self._current_epoch_unlocked()
        ttl = _effective_access_token_ttl_sec()
        tokens = [
            t for t in (self._data.get("tokens") or [])
            if isinstance(t, dict) and float(t.get("refreshExpiresAt") or 0.0) > now
        ]
        entry: dict[str, Any] = {
            "clientId": client_id,
            "scope": scope,
            "role": role,
            "resource": resource,
            "revocationEpoch": epoch,
            "accessHash": _sha256_hex(access_token),
            "accessExpiresAt": now + ttl,
            "refreshHash": _sha256_hex(refresh_token),
            "refreshExpiresAt": now + REFRESH_TOKEN_TTL_SEC,
            "issuedAt": now,
        }
        if prev_access_hash:
            entry["prevAccessHash"] = prev_access_hash
            entry["prevAccessExpiresAt"] = prev_access_expires_at
        tokens.append(entry)
        while len(tokens) > MAX_ACTIVE_TOKENS:
            tokens.pop(0)
        self._data["tokens"] = tokens
        self._save_unlocked()
        return {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": ttl,
            "refresh_token": refresh_token,
            "scope": scope,
        }

    def exchange_token(self, params: dict[str, str], *, basic_auth: tuple[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        grant_type = str(params.get("grant_type") or "").strip()
        cid = str(params.get("client_id") or "").strip()
        csec = str(params.get("client_secret") or "")
        if basic_auth is not None:
            b_cid, b_sec = basic_auth
            if cid and cid != b_cid:
                return 401, {"error": "invalid_client"}
            cid = b_cid
            csec = b_sec
        now = time.time()
        if not self.expected_resource:
            return 400, {"error": "invalid_target", "error_description": "Server resource binding missing"}
        req_resource = str(params.get("resource") or "").strip().rstrip("/")
        if req_resource and req_resource != self.expected_resource:
            return 400, {"error": "invalid_target", "error_description": "Requested resource mismatch"}
        if grant_type == "authorization_code":
            code = str(params.get("code") or "").strip()
            redirect_uri = str(params.get("redirect_uri") or "").strip()
            verifier = str(params.get("code_verifier") or "").strip()
            with self._lock:
                self._auth_codes = {k: v for k, v in self._auth_codes.items() if v.expires_at > now}
                rec = self._auth_codes.pop(_sha256_hex(code), None) if code else None
            if rec is None or rec.expires_at <= now:
                return 400, {"error": "invalid_grant", "error_description": "Authorization code invalid or expired"}
            effective_cid = cid or rec.client_id
            if effective_cid != rec.client_id:
                return 401, {"error": "invalid_client"}
            client_ok, client_type, secret_snap = self._verify_client_outside_lock(effective_cid, csec)
            if not client_ok:
                return 401, {"error": "invalid_client"}
            if redirect_uri != rec.redirect_uri:
                return 400, {"error": "invalid_grant", "error_description": "redirect_uri mismatch"}
            if rec.role != self.expected_role or rec.resource != self.expected_resource:
                return 400, {"error": "invalid_grant", "error_description": "Authorization binding mismatch"}
            if not _PKCE_CHALLENGE_RE.fullmatch(verifier):
                return 400, {"error": "invalid_grant", "error_description": "Missing or malformed code_verifier"}
            if not hmac.compare_digest(_pkce_s256(verifier), rec.code_challenge):
                return 400, {"error": "invalid_grant", "error_description": "PKCE verification failed"}
            with self._lock, self._file_tx():
                self._load_unlocked()
                if rec.revocation_epoch != self._current_epoch_unlocked():
                    return 400, {"error": "invalid_grant", "error_description": "Authorization code revoked"}
                if not self._client_has_redirect_unlocked(rec.client_id, rec.redirect_uri):
                    return 401, {"error": "invalid_client"}
                if client_type == "static":
                    sc = self._data.get("staticClient")
                    if not isinstance(sc, dict) or sc.get("secretHash") != secret_snap:
                        return 401, {"error": "invalid_client"}
                return 200, self._issue_token_pair_unlocked(
                    rec.client_id,
                    rec.scope,
                    time.time(),
                    role=rec.role,
                    resource=rec.resource,
                )

        if grant_type == "refresh_token":
            refresh_tok = str(params.get("refresh_token") or "").strip()
            if not refresh_tok:
                return 400, {"error": "invalid_request"}
            req_scope_raw = str(params.get("scope") or "").strip()
            if req_scope_raw:
                sc_ok, req_scope_clean = _is_valid_scope(req_scope_raw)
                if not sc_ok:
                    return 400, {"error": "invalid_scope", "error_description": "Unsupported scope requested"}
            else:
                req_scope_clean = ""
            ref_hash = _sha256_hex(refresh_tok)
            with self._lock:
                self._load_unlocked()
                cur_epoch = self._current_epoch_unlocked()
                tokens = self._data.get("tokens") if isinstance(self._data.get("tokens"), list) else []
                matched_entry = next(
                    (
                        entry for entry in tokens
                        if isinstance(entry, dict)
                        and float(entry.get("refreshExpiresAt") or 0.0) > now
                        and self._entry_matches_binding(entry, current_epoch=cur_epoch)
                        and hmac.compare_digest(str(entry.get("refreshHash") or ""), ref_hash)
                    ),
                    None,
                )
            if matched_entry is None:
                return 400, {"error": "invalid_grant", "error_description": "Refresh token invalid or expired"}
            effective_cid = cid or str(matched_entry.get("clientId") or "")
            if effective_cid != str(matched_entry.get("clientId") or ""):
                return 401, {"error": "invalid_client"}
            client_ok, client_type, secret_snap = self._verify_client_outside_lock(effective_cid, csec)
            if not client_ok:
                return 401, {"error": "invalid_client"}
            with self._lock, self._file_tx():
                self._load_unlocked()
                now2 = time.time()
                cur_epoch2 = self._current_epoch_unlocked()
                if client_type == "static":
                    sc = self._data.get("staticClient")
                    if not isinstance(sc, dict) or not hmac.compare_digest(str(sc.get("clientId") or ""), effective_cid) or sc.get("secretHash") != secret_snap:
                        return 401, {"error": "invalid_client"}
                else:
                    if not any(
                        isinstance(c, dict) and hmac.compare_digest(str(c.get("clientId") or ""), effective_cid)
                        for c in (self._data.get("dcrClients") or [])
                    ):
                        return 401, {"error": "invalid_client"}
                tokens = self._data.get("tokens") if isinstance(self._data.get("tokens"), list) else []
                matched_idx = next(
                    (
                        idx for idx, entry in enumerate(tokens)
                        if isinstance(entry, dict)
                        and float(entry.get("refreshExpiresAt") or 0.0) > now2
                        and self._entry_matches_binding(entry, current_epoch=cur_epoch2)
                        and hmac.compare_digest(str(entry.get("refreshHash") or ""), ref_hash)
                    ),
                    -1,
                )
                if matched_idx < 0:
                    return 400, {"error": "invalid_grant", "error_description": "Refresh token invalid or expired"}
                cur_entry = tokens[matched_idx]
                granted_scope = str(cur_entry.get("scope") or SCOPE_WORKER)
                if req_scope_clean:
                    granted_set = set(granted_scope.split())
                    if not set(req_scope_clean.split()).issubset(granted_set):
                        return 400, {"error": "invalid_scope", "error_description": "Requested scope exceeds grant"}
                    final_scope = req_scope_clean
                else:
                    final_scope = granted_scope
                tokens.pop(matched_idx)
                self._data["tokens"] = tokens
                old_access_hash = str(cur_entry.get("accessHash") or "")
                try:
                    old_access_exp = float(cur_entry.get("accessExpiresAt") or 0.0)
                except (TypeError, ValueError):
                    old_access_exp = 0.0
                prev_access_hash = ""
                prev_access_expires_at = 0.0
                if old_access_hash and old_access_exp > now2:
                    prev_access_hash = old_access_hash
                    prev_access_expires_at = min(old_access_exp, now2 + ACCESS_ROTATION_GRACE_SEC)
                return 200, self._issue_token_pair_unlocked(
                    str(cur_entry["clientId"]),
                    final_scope,
                    now2,
                    role=str(cur_entry["role"]),
                    resource=str(cur_entry["resource"]),
                    prev_access_hash=prev_access_hash,
                    prev_access_expires_at=prev_access_expires_at,
                )

        return 400, {"error": "unsupported_grant_type"}

    def verify_access_token(self, token: str) -> bool:
        clean = str(token or "").strip()
        if not clean:
            return False
        tok_hash = _sha256_hex(clean)
        now = time.time()
        with self._lock:
            self._load_unlocked()
            cur_epoch = self._current_epoch_unlocked()
            tokens = self._data.get("tokens")
            if not isinstance(tokens, list):
                return False
            for entry in tokens:
                if not isinstance(entry, dict):
                    continue
                if not self._entry_matches_binding(entry, current_epoch=cur_epoch):
                    continue
                try:
                    access_exp = float(entry.get("accessExpiresAt") or 0.0)
                    prev_exp = float(entry.get("prevAccessExpiresAt") or 0.0)
                except (TypeError, ValueError):
                    continue
                if access_exp > now and hmac.compare_digest(str(entry.get("accessHash") or ""), tok_hash):
                    return True
                prev_hash = str(entry.get("prevAccessHash") or "")
                if prev_hash and prev_exp > now and hmac.compare_digest(prev_hash, tok_hash):
                    return True
        return False


class RemoteMcpDispatcher:
    """Stateless JSON-RPC 2.0 Streamable HTTP dispatcher bound to one pull-worker role."""

    def __init__(self, *, role: str, client: TeamUpSessionClient) -> None:
        validated = validate_role(role)
        if validated not in ALLOWED_REMOTE_ROLES:
            raise ValueError(f"unsupported remote MCP role: {validated} (allowed: {', '.join(sorted(ALLOWED_REMOTE_ROLES))})")
        self.role = validated
        self.client = client

    def _scrub(self, text: str, extra_secrets: tuple[str, ...] = ()) -> str:
        out = str(text or "")
        session = getattr(self.client, "_session", None)
        tok = str(getattr(session, "token", "") or "")
        if tok:
            out = redact_token(out, tok)
        for sec in extra_secrets:
            if sec:
                out = redact_token(out, sec)
        return out

    def _tool_result(self, payload: Any, extra_secrets: tuple[str, ...] = ()) -> dict[str, Any]:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        return {"content": [{"type": "text", "text": self._scrub(text, extra_secrets)}], "isError": False}

    def _tool_error(self, code: str, message: str, extra_secrets: tuple[str, ...] = ()) -> dict[str, Any]:
        payload = {"ok": False, "error": self._scrub(code, extra_secrets), "message": self._scrub(message, extra_secrets)}
        return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}], "isError": True}

    def _invoke_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        # Never allow a remote model to spoof another role.
        args = {k: v for k, v in arguments.items() if k != "role"}
        if name == "teamup_wait_for_card":
            _check_arguments(args, {"timeout_sec", "auto_claim"})
            timeout_sec = _integer_argument(args, "timeout_sec", default=0, minimum=0, maximum=REMOTE_WAIT_MAX_SEC)
            auto_claim = _boolean_argument(args, "auto_claim", default=True)
            return self.client.wait_for_card(timeout_sec=timeout_sec, auto_claim=auto_claim)
        if name == "teamup_list_cards":
            _check_arguments(args, set())
            return self.client.list_cards()
        if name == "teamup_heartbeat":
            _check_arguments(args, {"dispatch_id", "message"})
            return self.client.heartbeat(
                dispatch_id=_string_argument(args, "dispatch_id", max_length=256),
                message=_string_argument(args, "message", max_length=4000),
            )
        if name == "teamup_submit_card":
            _check_arguments(args, {"dispatch_id", "summary", "passed", "reason", "model", "usage"})
            return self.client.submit_card(
                dispatch_id=_string_argument(args, "dispatch_id", max_length=256),
                summary=_string_argument(args, "summary", max_length=8000),
                passed=_boolean_argument(args, "passed", default=True),
                reason=_string_argument(args, "reason", required=False, default="", max_length=2000, allow_empty=True),
                model=_validate_model_argument(args.get("model")),
                usage=_validate_usage_argument(args.get("usage")),
            )
        if name == "teamup_release_card":
            _check_arguments(args, {"dispatch_id", "reason"})
            return self.client.release_card(
                dispatch_id=_string_argument(args, "dispatch_id", max_length=256),
                reason=_string_argument(args, "reason", max_length=2000),
            )
        if name == "teamup_list_files":
            _check_arguments(args, {"dispatch_id", "subdir", "max_entries"})
            return self.client.list_files(
                dispatch_id=_string_argument(args, "dispatch_id", max_length=256),
                subdir=_string_argument(args, "subdir", required=False, default="", max_length=512, allow_empty=True),
                max_entries=_integer_argument(args, "max_entries", default=200, minimum=1, maximum=500),
            )
        if name == "teamup_read_file":
            _check_arguments(args, {"dispatch_id", "path", "start_line", "end_line"})
            return self.client.read_file(
                dispatch_id=_string_argument(args, "dispatch_id", max_length=256),
                path=_string_argument(args, "path", max_length=512),
                start_line=_integer_argument(args, "start_line", default=1, minimum=1, maximum=_SQLITE_INT64_MAX),
                end_line=_integer_argument(args, "end_line", default=400, minimum=1, maximum=_SQLITE_INT64_MAX),
            )
        if name == "teamup_read_files_batch":
            _check_arguments(args, {"dispatch_id", "items"})
            items = args.get("items")
            if not isinstance(items, list) or not (1 <= len(items) <= 16):
                raise InvalidParams("items must be a list of 1..16 objects with a non-empty string path")
            clean_items: list[dict[str, Any]] = []
            for it in items:
                if not isinstance(it, dict):
                    raise InvalidParams("each item in items must be an object")
                _check_arguments(it, {"path", "start_line", "end_line"})
                clean_items.append({
                    "path": _string_argument(it, "path", max_length=512),
                    "start_line": _integer_argument(it, "start_line", default=1, minimum=1, maximum=_SQLITE_INT64_MAX),
                    "end_line": _integer_argument(it, "end_line", default=400, minimum=1, maximum=_SQLITE_INT64_MAX),
                })
            return self.client.read_files_batch(
                dispatch_id=_string_argument(args, "dispatch_id", max_length=256),
                items=clean_items,
            )
        if name == "teamup_edit_file":
            mode = _string_argument(args, "mode", required=False, default="replace", max_length=16)
            if mode not in ("replace", "write"):
                raise InvalidParams("mode must be 'replace' or 'write'")
            expected_hash_val = args.get("expected_hash")
            if expected_hash_val is not None:
                if not isinstance(expected_hash_val, str) or not (
                    expected_hash_val == "absent" or re.fullmatch(r"[0-9a-fA-F]{64}", expected_hash_val)
                ):
                    raise InvalidParams('expected_hash must be a 64-char hex string or literal "absent"')
            operation_id_val = args.get("operation_id")
            if operation_id_val is not None:
                if not isinstance(operation_id_val, str) or not operation_id_val.strip() or len(operation_id_val) > 128:
                    raise InvalidParams("operation_id must be a non-empty string of at most 128 characters")
            target_val: str | None = None
            replacement_val: str | None = None
            content_val: str | None = None
            if mode == "write":
                _check_arguments(args, {"dispatch_id", "path", "mode", "content", "expected_hash", "operation_id"})
                if "content" not in args:
                    raise InvalidParams("missing required argument: content")
                content_val = _string_argument(args, "content", required=True, max_length=524288, allow_empty=True, strip=False)
            else:
                _check_arguments(args, {"dispatch_id", "path", "mode", "target", "replacement", "expected_count", "expected_hash", "operation_id"})
                if "target" not in args:
                    raise InvalidParams("missing required argument: target")
                if "replacement" not in args:
                    raise InvalidParams("missing required argument: replacement")
                target_val = _string_argument(args, "target", required=True, max_length=524288, allow_empty=False, strip=False)
                replacement_val = _string_argument(args, "replacement", required=True, max_length=524288, allow_empty=True, strip=False)
            return self.client.edit_file(
                dispatch_id=_string_argument(args, "dispatch_id", max_length=256),
                path=_string_argument(args, "path", max_length=512),
                mode=mode,
                target=target_val,
                replacement=replacement_val,
                content=content_val,
                expected_count=_integer_argument(args, "expected_count", default=1, minimum=0, maximum=10000),
                expected_hash=expected_hash_val,
                operation_id=operation_id_val,
            )
        if name == "teamup_run_verify":
            _check_arguments(args, {"dispatch_id"})
            return self.client.run_verify(
                dispatch_id=_string_argument(args, "dispatch_id", max_length=256),
            )
        raise InvalidParams(f"unknown tool: {name}")

    def handle_message(self, message: Any, *, bearer_token: str = "") -> tuple[int, Any]:
        if isinstance(message, list):
            if not message:
                return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
            responses = []
            for item in message:
                _st, resp = self.handle_message(item, bearer_token=bearer_token)
                if resp is not None:
                    responses.append(resp)
            if not responses:
                return 202, None
            return 200, responses
        if not isinstance(message, dict):
            return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        has_id = "id" in message
        raw_id = message.get("id")
        if has_id and (isinstance(raw_id, bool) or not isinstance(raw_id, (str, int))):
            return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        request_id = raw_id if has_id else None
        if message.get("jsonrpc") != "2.0":
            return 400, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Invalid Request"}}
        method = message.get("method")
        if not isinstance(method, str) or not method:
            return 400, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Invalid Request"}}
        params = message.get("params")
        if params is not None and not isinstance(params, dict):
            if not has_id:
                return 202, None
            return 200, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid params"}}
        if method == "notifications/initialized":
            return (200, {"jsonrpc": "2.0", "id": request_id, "result": {}}) if has_id else (202, None)
        if method.startswith("notifications/") and not has_id:
            return 202, None
        if not has_id:
            return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request id required"}}
        extra_secrets = (bearer_token,) if bearer_token else ()
        try:
            if method == "initialize":
                req_ver = str((params or {}).get("protocolVersion") or "").strip()
                proto = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
                result: Any = {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": VERSION},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": remote_tool_definitions(self.role)}
            elif method == "tools/call":
                p = params if isinstance(params, dict) else None
                if p is None:
                    raise InvalidParams("tools/call params must be an object")
                tname = p.get("name")
                if not isinstance(tname, str) or tname not in REMOTE_TOOL_NAMES:
                    raise InvalidParams(f"unknown tool: {tname}")
                targs = p.get("arguments")
                if targs is None:
                    targs = {}
                if not isinstance(targs, dict):
                    raise InvalidParams("tools/call arguments must be an object")
                try:
                    payload = self._invoke_tool(tname, targs)
                    result = self._tool_result(payload, extra_secrets)
                except InvalidParams:
                    raise
                except TeamUpClientError as exc:
                    result = self._tool_error(exc.code, exc.message, extra_secrets)
                except Exception as exc:
                    result = self._tool_error("tool_execution_failed", f"tool execution failed: {type(exc).__name__}", extra_secrets)
            else:
                if not has_id:
                    return 202, None
                return 200, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        except InvalidParams as exc:
            if not has_id:
                return 202, None
            return 200, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": self._scrub(str(exc), extra_secrets)}}
        except Exception as exc:
            if not has_id:
                return 202, None
            return 200, {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": f"Internal error ({type(exc).__name__})"}}
        if not has_id:
            return 202, None
        return 200, {"jsonrpc": "2.0", "id": request_id, "result": result}


def _render_consent_html(*, csrf_token: str, role: str, client_id: str, redirect_uri: str = "", error_msg: str = "") -> bytes:
    from .docker_verify import (
        REMOTE_VERIFY_MODE_DOCKER,
        REMOTE_VERIFY_MODE_HOST,
        configured_remote_verify_mode,
    )

    verify_mode = configured_remote_verify_mode()
    if verify_mode == REMOTE_VERIFY_MODE_DOCKER:
        verify_scope_note = "仅允许操作已领卡片工作区，并严格在隔离 Docker 容器中运行预设验证命令"
    elif verify_mode == REMOTE_VERIFY_MODE_HOST:
        verify_scope_note = (
            "仅允许操作已领卡片工作区；直接在本机工作树执行"
            "（无容器沙箱，在当前系统用户下仅运行卡片预批验收命令）"
        )
    else:
        verify_scope_note = (
            "仅允许操作已领卡片工作区；预设验证命令在 Docker 可用时运行于隔离容器，"
            "Docker 未就绪时自动回退到本机工作树执行"
            "（无容器沙箱，在当前系统用户下仅运行卡片预批验收命令）"
        )
    err_block = f'<p class="err">{html.escape(error_msg)}</p>' if error_msg else ""
    redir_block = (
        f'<p>授权完成后将跳转至：<code>{html.escape(redirect_uri)}</code></p>'
        if redirect_uri else ""
    )
    body = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Team Up 远程 MCP 授权</title>
<style>
body{{font-family:system-ui,-apple-system,sans-serif;background:#f8fafc;color:#0f172a;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px}}
.card{{background:#fff;border:1px solid #e2e8f0;border-radius:16px;padding:28px;max-width:420px;width:100%;box-shadow:0 10px 30px rgba(15,23,42,.08)}}
h1{{font-size:18px;margin:0 0 8px}}
p{{font-size:13px;line-height:1.5;color:#475569;margin:0 0 14px;word-break:break-all}}
.err{{color:#b91c1c;background:#fef2f2;border:1px solid #fecaca;padding:8px 10px;border-radius:8px}}
label{{display:block;font-size:12px;font-weight:600;margin-bottom:6px}}
input[type=password]{{width:100%;box-sizing:border-box;padding:10px 12px;border:1px solid #cbd5e1;border-radius:10px;font-size:15px;letter-spacing:2px;margin-bottom:16px}}
button{{width:100%;padding:10px 14px;border:0;border-radius:10px;background:#2563eb;color:#fff;font-size:14px;font-weight:600;cursor:pointer}}
</style>
</head>
<body>
<div class="card">
<h1>授权远程 MCP 接入</h1>
<p>客户端 <code>{html.escape(client_id)}</code> 请求以角色 <code>{html.escape(role)}</code> 接入 Team Up 远程 MCP 网关（{verify_scope_note}）。</p>
{redir_block}
{err_block}
<form method="post" action="/oauth/authorize">
<input type="hidden" name="csrf" value="{html.escape(csrf_token)}">
<label for="pin">本机一次性授权 PIN（由 mcp_remote init 输出）</label>
<input id="pin" name="pin" type="password" inputmode="numeric" autocomplete="off" required autofocus>
<button type="submit">确认授权</button>
</form>
</div>
</body>
</html>"""
    return body.encode("utf-8")


class RemoteMcpServer(ThreadingHTTPServer):
    request_queue_size = 128
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        public_url: str,
        oauth_store: RemoteOAuthStore,
        dispatcher: RemoteMcpDispatcher,
        trust_proxy_headers: bool = False,
    ) -> None:
        self.public_url = public_url.rstrip("/")
        expected_resource = f"{self.public_url}/mcp"
        if oauth_store.expected_role != dispatcher.role:
            raise ValueError(f"oauth_store expected_role ({oauth_store.expected_role}) != dispatcher role ({dispatcher.role})")
        if oauth_store.expected_resource != expected_resource:
            raise ValueError(
                f"oauth_store expected_resource ({oauth_store.expected_resource}) != {expected_resource}"
            )
        self.oauth_store = oauth_store
        self.dispatcher = dispatcher
        self.trust_proxy_headers = bool(trust_proxy_headers)
        super().__init__(server_address, _RemoteMcpHandler)


class _RemoteMcpHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 15
    server: RemoteMcpServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def parse_request(self) -> bool:
        self._body_consumed = False
        return super().parse_request()

    def _request_has_unconsumed_body(self) -> bool:
        if getattr(self, "_body_consumed", False) or self.headers is None:
            return False
        if self.headers.get_all("Transfer-Encoding"):
            return True
        cl_vals = [str(v).strip() for v in (self.headers.get_all("Content-Length") or [])]
        if not cl_vals or cl_vals == ["0"]:
            return False
        return True

    def _effective_public_url(self) -> str:
        if self.server.trust_proxy_headers and _is_loopback_host(self.client_address[0]):
            expected_netloc = urlsplit(self.server.public_url).netloc.lower()
            proto = str(self.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip().lower()
            host = str(self.headers.get("X-Forwarded-Host") or "").split(",", 1)[0].strip().lower()
            if proto == "https" and host == expected_netloc:
                return self.server.public_url
        return self.server.public_url

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        *,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        headers = dict(extra_headers or {})
        force_close = self._request_has_unconsumed_body() or any(
            k.lower() == "connection" and "close" in str(v).lower() for k, v in headers.items()
        )
        if force_close:
            self.close_connection = True
            if not any(k.lower() == "connection" for k in headers):
                headers["Connection"] = "close"
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _send_json(self, status: int, payload: Any, *, no_store: bool = False, extra_headers: dict[str, str] | None = None) -> None:
        headers = dict(extra_headers or {})
        if no_store:
            headers["Cache-Control"] = "no-store"
            headers["Pragma"] = "no-cache"
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, raw, content_type="application/json; charset=utf-8", extra_headers=headers)

    def _read_body(self) -> bytes | None:
        te_vals = [str(v).strip().lower() for v in (self.headers.get_all("Transfer-Encoding") or [])]
        cl_vals = [str(v).strip() for v in (self.headers.get_all("Content-Length") or [])]
        if te_vals:
            if cl_vals:
                self._send_json(400, {"error": "invalid_framing"}, no_store=True, extra_headers={"Connection": "close"})
                return None
            if len(te_vals) != 1 or te_vals[0] != "chunked":
                self._send_json(400, {"error": "unsupported_transfer_encoding"}, no_store=True, extra_headers={"Connection": "close"})
                return None
            chunks: list[bytes] = []
            total = 0
            while True:
                size_line = self.rfile.readline(128)
                if not size_line:
                    self._send_json(400, {"error": "invalid_chunked_body"}, no_store=True, extra_headers={"Connection": "close"})
                    return None
                size_token = size_line.split(b";", 1)[0].strip()
                if not re.fullmatch(rb"[0-9a-fA-F]{1,8}", size_token):
                    self._send_json(400, {"error": "invalid_chunked_body"}, no_store=True, extra_headers={"Connection": "close"})
                    return None
                chunk_len = int(size_token, 16)
                if chunk_len == 0:
                    while True:
                        trailer = self.rfile.readline(1024)
                        if not trailer or trailer in (b"\r\n", b"\n"):
                            break
                    break
                total += chunk_len
                if total > MAX_HTTP_BODY_BYTES:
                    self._send_json(413, {"error": "payload_too_large"}, no_store=True, extra_headers={"Connection": "close"})
                    return None
                data = self.rfile.read(chunk_len)
                if len(data) != chunk_len:
                    self._send_json(400, {"error": "invalid_chunked_body"}, no_store=True, extra_headers={"Connection": "close"})
                    return None
                crlf = self.rfile.readline(4)
                if crlf not in (b"\r\n", b"\n"):
                    self._send_json(400, {"error": "invalid_chunked_body"}, no_store=True, extra_headers={"Connection": "close"})
                    return None
                chunks.append(data)
            self._body_consumed = True
            return b"".join(chunks)
        if not cl_vals:
            self._body_consumed = True
            return b""
        if len(set(cl_vals)) > 1 or not re.fullmatch(r"[0-9]+", cl_vals[0]):
            self._send_json(400, {"error": "invalid_content_length"}, no_store=True, extra_headers={"Connection": "close"})
            return None
        length = int(cl_vals[0])
        if length < 0 or length > MAX_HTTP_BODY_BYTES:
            self._send_json(413, {"error": "payload_too_large"}, no_store=True, extra_headers={"Connection": "close"})
            return None
        if length == 0:
            self._body_consumed = True
            return b""
        data = self.rfile.read(length)
        if len(data) != length:
            self._send_json(400, {"error": "invalid_body"}, no_store=True, extra_headers={"Connection": "close"})
            return None
        self._body_consumed = True
        return data

    def _extract_bearer(self) -> str:
        auth = str(self.headers.get("Authorization") or "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return ""

    def _extract_basic_auth(self) -> tuple[str, str] | None:
        auth = str(self.headers.get("Authorization") or "")
        if not auth.lower().startswith("basic "):
            return None
        try:
            decoded = base64.b64decode(auth[6:].strip(), validate=True).decode("utf-8")
        except (ValueError, UnicodeError):
            return None
        if ":" not in decoded:
            return None
        cid, csec = decoded.split(":", 1)
        return cid, csec

    def _send_unauthorized(self) -> None:
        pub = self._effective_public_url()
        self._send_json(
            401,
            {"error": "invalid_token", "error_description": "Bearer access token required"},
            no_store=True,
            extra_headers={
                "WWW-Authenticate": (
                    f'Bearer realm="teamup", '
                    f'resource_metadata="{pub}/.well-known/oauth-protected-resource", '
                    f'error="invalid_token"'
                )
            },
        )

    def _validate_mcp_origin(self) -> bool:
        origins = self.headers.get_all("Origin") or []
        if not origins:
            return True
        if len(origins) > 1:
            self._send_json(403, {"error": "invalid_origin", "error_description": "Duplicate Origin headers"}, no_store=True)
            return False
        if not _is_allowed_origin(
            str(origins[0]),
            expected_public_url=self._effective_public_url(),
            allow_localhost=self.server.oauth_store.allow_localhost_redirect,
        ):
            self._send_json(403, {"error": "invalid_origin", "error_description": "Origin not allowed"}, no_store=True)
            return False
        return True

    def do_OPTIONS(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path != "/mcp":
            self._send_json(404, {"error": "not_found"}, no_store=True)
            return
        if not self._validate_mcp_origin():
            return
        self._send_bytes(405, b"", content_type="text/plain", extra_headers={"Allow": "POST, DELETE"})

    def _reject_unsupported_method(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path != "/mcp":
            self._send_json(404, {"error": "not_found"}, no_store=True)
            return
        if not self._validate_mcp_origin():
            return
        self._send_bytes(405, b"", content_type="text/plain", extra_headers={"Allow": "POST, DELETE"})

    def do_HEAD(self) -> None:  # noqa: N802
        self._reject_unsupported_method()

    def do_PUT(self) -> None:  # noqa: N802
        self._reject_unsupported_method()

    def do_PATCH(self) -> None:  # noqa: N802
        self._reject_unsupported_method()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path
        pub = self._effective_public_url()

        if path == "/healthz":
            self._send_json(200, {"ok": True, "role": self.server.dispatcher.role, "version": VERSION}, no_store=True)
            return

        if path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            self._send_json(
                200,
                {
                    "resource": f"{pub}/mcp",
                    "authorization_servers": [pub],
                    "bearer_methods_supported": ["header"],
                    "scopes_supported": [SCOPE_WORKER],
                },
                no_store=True,
            )
            return

        if path == "/.well-known/oauth-authorization-server":
            self._send_json(
                200,
                {
                    "issuer": pub,
                    "authorization_endpoint": f"{pub}/oauth/authorize",
                    "token_endpoint": f"{pub}/oauth/token",
                    "registration_endpoint": f"{pub}/oauth/register",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"],
                    "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic", "none"],
                    "scopes_supported": [SCOPE_WORKER],
                },
                no_store=True,
            )
            return

        if path == "/oauth/authorize":
            qs = parse_qs(parsed.query, keep_blank_values=True)
            if any(len(v) > 1 for v in qs.values()):
                self._send_json(400, {"error": "invalid_request", "error_description": "Duplicate query parameters"}, no_store=True)
                return
            params = {k: (v[0] if v else "") for k, v in qs.items()}
            err, validated = self.server.oauth_store.validate_authorize_params(params)
            if err or validated is None:
                _diag_log("oauth_authorize_get_err", err=err or "invalid_request")
                self._send_json(400, {"error": err or "invalid_request"}, no_store=True)
                return
            csrf = self.server.oauth_store.create_csrf(validated)
            with self.server.oauth_store._lock:
                pending_count = len(self.server.oauth_store._csrf)
            _diag_log(
                "oauth_authorize_get_ok",
                client_id=validated["client_id"],
                csrf_hash=_sha256_hex(csrf)[:8],
                pending=pending_count,
            )
            page = _render_consent_html(
                csrf_token=csrf,
                role=self.server.dispatcher.role,
                client_id=validated["client_id"],
                redirect_uri=validated["redirect_uri"],
            )
            self._send_bytes(
                200,
                page,
                content_type="text/html; charset=utf-8",
                extra_headers={
                    "Cache-Control": "no-store",
                    "Pragma": "no-cache",
                    "X-Frame-Options": "DENY",
                    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
                },
            )
            return

        if path == "/mcp":
            if not self._validate_mcp_origin():
                return
            self._send_bytes(405, b"", content_type="text/plain", extra_headers={"Allow": "POST, DELETE"})
            return

        self._send_json(404, {"error": "not_found"}, no_store=True)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path != "/mcp":
            self._send_json(404, {"error": "not_found"}, no_store=True)
            return
        if not self._validate_mcp_origin():
            return
        if not self.server.oauth_store.verify_access_token(self._extract_bearer()):
            self._send_unauthorized()
            return
        self._send_bytes(204, b"", content_type="text/plain")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        path = parsed.path

        if path == "/oauth/register":
            if not self._validate_mcp_origin():
                return
            ctype_reg = str(self.headers.get("Content-Type") or "").lower()
            if "application/json" not in ctype_reg:
                self._send_json(415, {"error": "unsupported_media_type"}, no_store=True)
                return
            raw = self._read_body()
            if raw is None:
                return
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeError, ValueError, RecursionError):
                self._send_json(400, {"error": "invalid_client_metadata"}, no_store=True)
                return
            if not isinstance(body, dict):
                self._send_json(400, {"error": "invalid_client_metadata"}, no_store=True)
                return
            st, resp = self.server.oauth_store.register_dcr_client(
                body.get("redirect_uris") or [],
                client_name=str(body.get("client_name") or ""),
            )
            _diag_log("oauth_register", status=st, err=(resp.get("error", "") if st != 201 else "ok"))
            self._send_json(st, resp, no_store=True)
            return

        if path == "/oauth/authorize":
            raw = self._read_body()
            if raw is None:
                return
            form = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
            csrf = (form.get("csrf") or [""])[0]
            pin = (form.get("pin") or [""])[0]
            with self.server.oauth_store._lock:
                in_pending = str(csrf or "") in self.server.oauth_store._csrf
                pending_before = len(self.server.oauth_store._csrf)
            st, val, detail = self.server.oauth_store.approve_with_pin(csrf, pin)
            with self.server.oauth_store._lock:
                pending_after = len(self.server.oauth_store._csrf)
            _diag_log(
                "oauth_authorize_post",
                ctype=str(self.headers.get("Content-Type") or ""),
                cl=str(self.headers.get("Content-Length") or ""),
                te=str(self.headers.get("Transfer-Encoding") or ""),
                raw_len=len(raw),
                has_csrf=("csrf" in form),
                has_pin=("pin" in form),
                key_count=len(form),
                csrf_len=len(csrf),
                csrf_hash=(_sha256_hex(csrf)[:8] if csrf else ""),
                pin_len=len(pin),
                in_pending=in_pending,
                pending_before=pending_before,
                pending_after=pending_after,
                status=st,
                outcome=("302" if st == 302 else val),
            )
            if st == 302:
                self._send_bytes(
                    302,
                    b"",
                    content_type="text/plain",
                    extra_headers={"Location": val, "Cache-Control": "no-store", "Pragma": "no-cache"},
                )
                return
            self._send_json(st, {"error": val, "error_description": detail}, no_store=True)
            return

        if path == "/oauth/token":
            raw = self._read_body()
            if raw is None:
                return
            ctype = str(self.headers.get("Content-Type") or "").lower()
            params: dict[str, str] = {}
            if "application/json" in ctype:
                try:
                    parsed_json = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeError, ValueError, RecursionError):
                    self._send_json(400, {"error": "invalid_request"}, no_store=True)
                    return
                if not isinstance(parsed_json, dict):
                    self._send_json(400, {"error": "invalid_request"}, no_store=True)
                    return
                params = {str(k): str(v) for k, v in parsed_json.items() if v is not None}
            else:
                form = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
                if any(len(v) > 1 for v in form.values()):
                    self._send_json(400, {"error": "invalid_request", "error_description": "Duplicate form parameters"}, no_store=True)
                    return
                params = {k: (v[0] if v else "") for k, v in form.items()}
            basic_auth = self._extract_basic_auth()
            st, resp = self.server.oauth_store.exchange_token(params, basic_auth=basic_auth)
            _diag_log(
                "oauth_token",
                grant_type=params.get("grant_type", ""),
                has_basic=bool(basic_auth),
                status=st,
                outcome=("ok" if st == 200 else resp.get("error", "")),
            )
            self._send_json(st, resp, no_store=True)
            return

        if path == "/mcp":
            if not self._validate_mcp_origin():
                return
            token = self._extract_bearer()
            if not self.server.oauth_store.verify_access_token(token):
                _diag_log("mcp_post", status=401, outcome="unauthorized")
                self._send_unauthorized()
                return
            raw = self._read_body()
            if raw is None:
                return
            try:
                message = json.loads(raw.decode("utf-8"))
            except (UnicodeError, ValueError, RecursionError):
                self._send_json(
                    400,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                    no_store=True,
                )
                return
            t0 = time.monotonic()
            st, resp = self.server.dispatcher.handle_message(message, bearer_token=token)
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            raw_method = message.get("method") if isinstance(message, dict) else None
            if isinstance(message, list):
                safe_method = "batch"
            elif isinstance(raw_method, str) and raw_method in _DIAG_ALLOWED_MCP_METHODS:
                safe_method = raw_method
            else:
                safe_method = "<other>"
            log_fields: dict[str, Any] = {
                "method": safe_method,
                "status": st,
                "ms": elapsed_ms,
            }
            if safe_method == "tools/call":
                params_obj = message.get("params")
                raw_name = params_obj.get("name") if isinstance(params_obj, dict) else None
                tool_name = (
                    raw_name
                    if isinstance(raw_name, str) and raw_name in _REMOTE_TOOL_NAME_SET
                    else "<invalid>"
                )
                log_fields["tool"] = tool_name
            _diag_log("mcp_post", **log_fields)
            if resp is None:
                self.send_response(st)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                return
            self._send_json(st, resp, no_store=True)
            return

        self._send_json(404, {"error": "not_found"}, no_store=True)


def _auth_file_path(data_root: Path) -> Path:
    return Path(data_root) / AUTH_STORE_FILENAME


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Team Up remote Streamable HTTP + OAuth 2.0 MCP gateway.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize or rotate OAuth client credentials and Admin PIN.")
    p_init.add_argument("--data-root", default=str(DEFAULT_DATA_ROOT))
    p_init.add_argument("--port", type=int, default=DEFAULT_REMOTE_PORT)
    p_init.add_argument("--rotate-secret", action="store_true")
    p_init.add_argument("--rotate-pin", action="store_true")
    p_init.add_argument("--redirect-uri", action="append", dest="redirect_uris", default=None,
                        help="Exact redirect URI(s) bound to the static OAuth client (repeatable).")
    p_init.add_argument("--allow-localhost-redirect", action="store_true")

    p_rev = sub.add_parser("revoke", help="Revoke all issued OAuth access/refresh tokens immediately.")
    p_rev.add_argument("--data-root", default=str(DEFAULT_DATA_ROOT))

    p_serve = sub.add_parser("serve", help="Run the loopback Streamable HTTP + OAuth 2.0 MCP gateway.")
    p_serve.add_argument("--host", default=DEFAULT_REMOTE_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_REMOTE_PORT)
    p_serve.add_argument("--role", default=DEFAULT_REMOTE_ROLE)
    p_serve.add_argument("--public-url", default=os.environ.get("TEAMUP_REMOTE_MCP_PUBLIC_URL", ""))
    p_serve.add_argument("--data-root", default=str(DEFAULT_DATA_ROOT))
    p_serve.add_argument("--session-dir", default="")
    p_serve.add_argument("--trust-proxy-headers", action="store_true")
    p_serve.add_argument("--allow-non-loopback", action="store_true")
    p_serve.add_argument("--allow-localhost-redirect", action="store_true")

    args = parser.parse_args(argv)
    data_root = Path(args.data_root).expanduser()
    auth_file = _auth_file_path(data_root)

    if args.command == "init":
        store = RemoteOAuthStore(auth_file, allow_localhost_redirect=bool(args.allow_localhost_redirect))
        try:
            info = store.init_credentials(
                rotate_secret=bool(args.rotate_secret),
                rotate_pin=bool(args.rotate_pin),
                redirect_uris=args.redirect_uris,
            )
        except ValueError as exc:
            sys.stderr.write(f"Invalid --redirect-uri: {exc}\n")
            return 2
        print(json.dumps({
            "ok": True,
            **info,
            "tailscaleCommand": f"tailscale funnel --bg {int(args.port)}",
        }, ensure_ascii=False, indent=2))
        return 0

    if args.command == "revoke":
        store = RemoteOAuthStore(auth_file)
        revoked = store.revoke_all_tokens()
        print(json.dumps({"ok": True, "revokedSessions": revoked, "authFile": str(auth_file)}, ensure_ascii=False))
        return 0

    try:
        role = validate_role(args.role)
        if role not in ALLOWED_REMOTE_ROLES:
            raise ValueError(f"remote gateway only supports role(s): {', '.join(sorted(ALLOWED_REMOTE_ROLES))}")
    except ValueError as exc:
        sys.stderr.write(f"Invalid --role: {exc}\n")
        return 2
    host = str(args.host or DEFAULT_REMOTE_HOST).strip()
    if not _is_loopback_host(host) and not bool(args.allow_non_loopback):
        sys.stderr.write("Refusing to bind non-loopback host without --allow-non-loopback (use Tailscale Funnel on 127.0.0.1).\n")
        return 2
    public_raw = str(args.public_url or "").strip()
    if not public_raw:
        sys.stderr.write("Missing --public-url (or TEAMUP_REMOTE_MCP_PUBLIC_URL), e.g. https://<machine>.<tailnet>.ts.net\n")
        return 2
    try:
        public_url = _validate_public_url(public_raw, allow_http_loopback=bool(args.allow_localhost_redirect))
    except ValueError as exc:
        sys.stderr.write(f"Invalid --public-url: {exc}\n")
        return 2
    oauth_store = RemoteOAuthStore(
        auth_file,
        allow_localhost_redirect=bool(args.allow_localhost_redirect),
        expected_role=role,
        expected_resource=f"{public_url}/mcp",
    )
    if not oauth_store.is_initialized():
        sys.stderr.write(f"OAuth credentials not initialized at {auth_file}; run: python -m teamupd.mcp_remote init\n")
        return 2
    client = TeamUpSessionClient(role=role, session_dir=(args.session_dir or None))
    dispatcher = RemoteMcpDispatcher(role=role, client=client)
    httpd = RemoteMcpServer(
        (host, int(args.port)),
        public_url=public_url,
        oauth_store=oauth_store,
        dispatcher=dispatcher,
        trust_proxy_headers=bool(args.trust_proxy_headers),
    )
    sys.stderr.write(
        f"[teamup-mcp-remote] listening on http://{host}:{int(args.port)} "
        f"role={role} public_url={public_url}\n"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
