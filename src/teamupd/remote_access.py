"""Remote access security lock for Team Up v0.8.4 (Tailscale Serve private HTTPS + Pairing PIN).

Pure-stdlib, fail-closed remote access gate:
- Pure loopback requests pass through unchanged.
- Remote requests require explicit opt-in (`enabled=True`), strict Host/Origin allowlist
  (`*.ts.net` over HTTPS only; no wildcards; no loopback Host/Origin remotely), and a
  device-generation-bound HttpOnly session cookie paired via PBKDF2-HMAC-SHA256 PIN
  (with 5-attempt / 300s lockout).
- `/api/cli/*` and `/api/mcp/worker/*` are unconditionally denied for remote requests even with a
  valid session cookie.
"""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import unquote, urlsplit

__all__ = [
    "COOKIE_NAME",
    "DEFAULT_PIN_ITERATIONS",
    "MAX_PIN_FAILURES",
    "PIN_LOCKOUT_SECONDS",
    "DEFAULT_SESSION_TTL_SECONDS",
    "DEFAULT_TAILSCALE_HTTPS_PORT",
    "PUBLIC_SHELL_PATHS",
    "RemoteAccessManager",
    "is_remote_request",
    "is_public_shell_path",
    "is_cli_or_mcp_path",
    "build_tailscale_serve_command",
    "build_tailscale_serve_off_command",
    "inspect_tailscale_serve_conflicts",
    "detect_tailscale_serve_conflicts",
    "main",
]

COOKIE_NAME = "teamup_remote_session"
DEFAULT_PIN_ITERATIONS = 200_000
MAX_PIN_FAILURES = 5
PIN_LOCKOUT_SECONDS = 300
DEFAULT_SESSION_TTL_SECONDS = 7 * 24 * 3600
DEFAULT_TAILSCALE_HTTPS_PORT = 8443
MAX_ACTIVE_SESSIONS = 32

_LOOPBACK_IPS = frozenset(("127.0.0.1", "localhost", "::1", "::ffff:127.0.0.1"))
_LOOPBACK_HOSTS = frozenset(("127.0.0.1", "localhost", "::1"))
_PROXY_HEADERS = frozenset((
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "forwarded",
    "x-real-ip",
    "tailscale-user-login",
))
_SINGLE_VALUE_HEADERS = (
    "host",
    "origin",
    "x-forwarded-host",
    "x-forwarded-for",
    "tailscale-user-login",
    "x-forwarded-proto",
    "forwarded",
    "x-real-ip",
    "cookie",
)
_TS_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*\.ts\.net$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")

PUBLIC_SHELL_PATHS: frozenset[str] = frozenset((
    "/",
    "/index.html",
    "/remote-pair.html",
    "/remote-pair.js",
    "/styles.css",
    "/mobile.css",
    "/app.js",
    "/public-projection.js",
    "/dsh-adapter.js",
    "/workbench-sse.js",
    "/window-status.js",
    "/workbench.js",
    "/manifest.json",
    "/sw.js",
    "/api/auth/status",
    "/api/auth/pair",
    "/api/auth/logout",
    "/favicon.ico",
    "/favicon.svg",
    "/apple-touch-icon.png",
    "/icon.svg",
    "/icon-192.png",
    "/icon-512.png",
))


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_utc_iso(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _header_get_all(headers: Any, name: str) -> list[str]:
    """Return all header values matching `name` (case-insensitive), supporting HTTPMessage and Mappings."""
    if not headers:
        return []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        raw_vals = get_all(name)
        if not raw_vals:
            return []
        return [str(v or "").strip() for v in raw_vals]
    target = name.lower()
    out: list[str] = []
    if hasattr(headers, "items") and callable(headers.items):
        for key, val in headers.items():
            if str(key).lower() == target:
                if isinstance(val, (list, tuple)):
                    out.extend(str(item or "").strip() for item in val)
                else:
                    out.append(str(val or "").strip())
    return out


def _header_get(headers: Any, name: str) -> str:
    vals = _header_get_all(headers, name)
    return vals[0] if vals else ""


def _extract_hostname(raw_host: str) -> str:
    text = str(raw_host or "").strip().lower()
    if not text or any(ch in text for ch in ("*", "/", "\\", " ", "\t", "\r", "\n", "@", "\x00")):
        return ""
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            return ""
        inner = text[1:end]
        rest = text[end + 1:]
        if rest:
            if not (rest.startswith(":") and rest[1:].isdigit()):
                return ""
            port = int(rest[1:])
            if not (1 <= port <= 65535):
                return ""
        return inner
    if ":" in text:
        host_part, port_part = text.rsplit(":", 1)
        if not port_part.isdigit():
            return ""
        port = int(port_part)
        if not (1 <= port <= 65535):
            return ""
        return host_part
    return text


def _extract_host_port(raw_host: str, default_port: int = 443) -> tuple[str, int] | None:
    text = str(raw_host or "").strip().lower()
    hostname = _extract_hostname(text)
    if not hostname:
        return None
    if text.startswith("["):
        rest = text[text.find("]") + 1:]
    elif ":" in text:
        rest = ":" + text.rsplit(":", 1)[1]
    else:
        rest = ""
    return hostname, int(rest[1:]) if rest else default_port


def _split_semicolon_outside_quotes(raw: str) -> list[str] | None:
    parts: list[str] = []
    cur: list[str] = []
    in_quotes = False
    escaped = False
    for ch in raw:
        if in_quotes:
            if escaped:
                cur.append(ch)
                escaped = False
            elif ch == "\\":
                cur.append(ch)
                escaped = True
            elif ch == '"':
                cur.append(ch)
                in_quotes = False
            else:
                cur.append(ch)
        else:
            if ch == '"':
                cur.append(ch)
                in_quotes = True
            elif ch == ";":
                parts.append("".join(cur))
                cur = []
            else:
                cur.append(ch)
    if in_quotes or escaped:
        return None
    parts.append("".join(cur))
    return parts


def _parse_forwarded_header(raw: str) -> tuple[str, str] | None:
    if not isinstance(raw, str) or not raw.strip() or "," in raw:
        return None
    parts = _split_semicolon_outside_quotes(raw)
    if parts is None:
        return None
    values: dict[str, str] = {}
    for part in parts:
        if "=" not in part:
            return None
        key, value = part.split("=", 1)
        key = key.strip().lower()
        if key not in ("proto", "host"):
            continue
        if key in values:
            return None
        value = value.strip()
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        if not value or '"' in value or "\\" in value:
            return None
        values[key] = value.lower()
    return values.get("proto", ""), values.get("host", "")


def _normalize_allowed_host(raw: object) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"invalid_allowed_host: {raw!r}")
    parsed = _extract_host_port(raw)
    if parsed is None:
        raise ValueError(f"invalid_allowed_host: wildcards or malformed host not allowed: {raw!r}")
    host, port = parsed
    if not host or "*" in host:
        raise ValueError(f"invalid_allowed_host: wildcards or malformed host not allowed: {raw!r}")
    if host in _LOOPBACK_HOSTS:
        raise ValueError(f"invalid_allowed_host: loopback host not allowed in remote allowedHosts: {raw!r}")
    if not _TS_HOST_RE.fullmatch(host):
        raise ValueError(f"invalid_allowed_host: only *.ts.net hosts are allowed: {raw!r}")
    return host if port == 443 else f"{host}:{port}"


def _is_symlink_or_reparse(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(attrs and (attrs & reparse_flag))


def _validate_safe_path(path: Path) -> Path:
    raw = str(path)
    if not raw or "\x00" in raw or raw.startswith("\\\\") or raw.startswith("//"):
        raise ValueError(f"invalid_data_root: {raw!r}")
    abs_path = Path(os.path.abspath(path))
    for cand in (abs_path, *abs_path.parents):
        if cand == cand.parent:
            continue
        if _is_symlink_or_reparse(cand):
            raise ValueError(f"invalid_data_root: symlink or reparse point not allowed: {cand}")
    return abs_path


def _sanitize_user_agent(user_agent: object) -> str:
    cleaned = _CONTROL_RE.sub(" ", str(user_agent or "")).strip()
    return cleaned[:160]


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _extract_cookie_token(cookie_header: str) -> str:
    if not isinstance(cookie_header, str) or not cookie_header.strip():
        return ""
    token = ""
    found = False
    for part in cookie_header.split(";"):
        piece = part.strip()
        if not piece or "=" not in piece:
            continue
        k, v = piece.split("=", 1)
        if k.strip() == COOKIE_NAME:
            if found:
                return ""
            token = v.strip()
            found = True
    return token


def _normalize_request_path(path: str) -> str:
    raw = str(path or "").split("?", 1)[0].split("#", 1)[0]
    if not raw or "\x00" in raw or "\\" in raw:
        return ""
    decoded = unquote(raw)
    if "\x00" in decoded or "\\" in decoded or ".." in decoded.split("/"):
        return ""
    return raw


def is_remote_request(client_ip: str, headers: Any = None) -> bool:
    """Return False ONLY for pure loopback requests without proxy headers or remote Host."""
    ip_norm = str(client_ip or "").strip().lower()
    if ip_norm.startswith("[") and ip_norm.endswith("]"):
        ip_norm = ip_norm[1:-1]
    if ip_norm not in _LOOPBACK_IPS:
        return True
    if headers:
        for hdr in _PROXY_HEADERS:
            if len(_header_get_all(headers, hdr)) > 0:
                return True
        host_vals = _header_get_all(headers, "host")
        if len(host_vals) > 1:
            return True
        if host_vals:
            raw_host = host_vals[0]
            if raw_host:
                hostname = _extract_hostname(raw_host)
                if not hostname or hostname not in _LOOPBACK_HOSTS:
                    return True
    return False


def is_public_shell_path(path: str) -> bool:
    """Return True for unauthenticated static PWA shell assets and auth endpoints."""
    clean = _normalize_request_path(path)
    if not clean:
        return False
    return clean in PUBLIC_SHELL_PATHS


def is_cli_or_mcp_path(path: str) -> bool:
    """Return True for `/api/cli/*` and `/api/mcp/worker/*` paths (always denied remotely)."""
    raw = str(path or "").split("?", 1)[0].split("#", 1)[0]
    if not raw:
        return False
    decoded = unquote(raw).lower()
    for candidate in (raw.lower(), decoded):
        if (
            candidate == "/api/cli"
            or candidate.startswith("/api/cli/")
            or candidate == "/api/mcp/worker"
            or candidate.startswith("/api/mcp/worker/")
        ):
            return True
    return False


def _validate_port(port: int, *, label: str = "port") -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"invalid_{label}: {port!r}")
    return port


def build_tailscale_serve_command(
    port: int = 8766,
    https_port: int = DEFAULT_TAILSCALE_HTTPS_PORT,
) -> str:
    """Return the private Tailscale Serve command (defaults to --https=8443, never Funnel)."""
    _validate_port(port, label="port")
    _validate_port(https_port, label="https_port")
    return f"tailscale serve --bg --https={https_port} http://127.0.0.1:{port}"


def build_tailscale_serve_off_command(
    https_port: int = DEFAULT_TAILSCALE_HTTPS_PORT,
) -> str:
    """Return the Tailscale Serve stop command for a specific HTTPS port (never touches other ports)."""
    _validate_port(https_port, label="https_port")
    return f"tailscale serve --https={https_port} off"


_TS_SERVE_LISTENER_RE = re.compile(
    r"^\s*https://([^\s/:]+)(?::(\d+))?(?:\s+\(([^)]*)\))?",
    re.IGNORECASE,
)
_TS_SERVE_PROXY_RE = re.compile(r"\bproxy\s+(https?://\S+)", re.IGNORECASE)
_TS_SERVE_HANDLER_RE = re.compile(r"^\s*(?:\|--|\\--)\s+\S+", re.IGNORECASE)
_TS_SERVE_NON_PROXY_RE = re.compile(r"\b(?:path|text)\s+\S+", re.IGNORECASE)


def inspect_tailscale_serve_conflicts(
    status_text: str,
    *,
    https_port: int = DEFAULT_TAILSCALE_HTTPS_PORT,
    target_port: int = 8766,
) -> dict[str, Any]:
    """Parse `tailscale serve status` output and detect 443 / target HTTPS port conflicts."""
    _validate_port(https_port, label="https_port")
    _validate_port(target_port, label="port")

    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in str(status_text or "").splitlines():
        m_listener = _TS_SERVE_LISTENER_RE.match(raw_line)
        if m_listener:
            host = m_listener.group(1).strip().lower()
            port_val = int(m_listener.group(2)) if m_listener.group(2) else 443
            mode_text = (m_listener.group(3) or "").strip().lower()
            current = {
                "host": host,
                "httpsPort": port_val,
                "funnel": "funnel" in mode_text,
                "targets": [],
                "handlers": [],
                "hasNonProxyHandler": False,
            }
            entries.append(current)
            continue
        if current is not None:
            m_proxy = _TS_SERVE_PROXY_RE.search(raw_line)
            if m_proxy:
                current["targets"].append(m_proxy.group(1).strip())
                current["handlers"].append(raw_line.strip())
            elif _TS_SERVE_HANDLER_RE.match(raw_line) or _TS_SERVE_NON_PROXY_RE.search(raw_line):
                current["hasNonProxyHandler"] = True
                current["handlers"].append(raw_line.strip())

    expected_targets = {
        f"http://127.0.0.1:{target_port}",
        f"http://localhost:{target_port}",
    }
    conflicts: list[dict[str, Any]] = []
    occupied_ports: set[int] = set()
    seen_conflict_keys: set[tuple[int, str]] = set()

    for entry in entries:
        port_val = int(entry["httpsPort"])
        is_funnel = bool(entry["funnel"])
        targets = list(entry["targets"])
        handlers = list(entry["handlers"])
        has_non_proxy = bool(entry["hasNonProxyHandler"])
        other_targets = [t for t in targets if t.rstrip("/").lower() not in expected_targets]
        if is_funnel or other_targets or has_non_proxy:
            occupied_ports.add(port_val)
            reported_targets = targets if targets else handlers
            if port_val == 443:
                reason = "funnel_on_443" if is_funnel else "other_backend_on_443"
                key = (port_val, reason)
                if key not in seen_conflict_keys:
                    seen_conflict_keys.add(key)
                    conflicts.append({
                        "port": port_val,
                        "host": entry["host"],
                        "funnel": is_funnel,
                        "targets": reported_targets,
                        "reason": reason,
                    })
            elif port_val == https_port:
                reason = "funnel_on_target_port" if is_funnel else "other_backend_on_target_port"
                key = (port_val, reason)
                if key not in seen_conflict_keys:
                    seen_conflict_keys.add(key)
                    conflicts.append({
                        "port": port_val,
                        "host": entry["host"],
                        "funnel": is_funnel,
                        "targets": reported_targets,
                        "reason": reason,
                    })

    candidates: list[int] = []
    for cand in (https_port, DEFAULT_TAILSCALE_HTTPS_PORT, 10000):
        if cand not in candidates:
            candidates.append(cand)
    recommended_port = next((p for p in candidates if p not in occupied_ports), None)

    return {
        "hasConflict": bool(conflicts),
        "conflicts": conflicts,
        "recommendedHttpsPort": recommended_port,
        "serveCommand": build_tailscale_serve_command(target_port, https_port=recommended_port) if recommended_port is not None else "",
        "stopCommand": build_tailscale_serve_off_command(https_port=recommended_port) if recommended_port is not None else "",
    }


def detect_tailscale_serve_conflicts(
    *,
    https_port: int = DEFAULT_TAILSCALE_HTTPS_PORT,
    target_port: int = 8766,
    timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Read-only wrapper that runs `tailscale serve status` and inspects port conflicts."""
    _validate_port(https_port, label="https_port")
    _validate_port(target_port, label="port")
    try:
        proc = subprocess.run(
            ["tailscale", "serve", "status"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        status_text = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        result = inspect_tailscale_serve_conflicts(
            status_text,
            https_port=https_port,
            target_port=target_port,
        )
        result["statusAvailable"] = proc.returncode == 0
        return result
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        result = inspect_tailscale_serve_conflicts(
            "",
            https_port=https_port,
            target_port=target_port,
        )
        result["statusAvailable"] = False
        return result


def _lock_fd_blocking(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        deadline = time.monotonic() + 60.0
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock_fd(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


class RemoteAccessManager:
    """Thread-safe remote access policy, Pairing PIN, and device-generation cookie manager."""

    def __init__(self, data_root: Path | str) -> None:
        root = _validate_safe_path(Path(data_root))
        self.data_root = root
        self.config_path = root / "remote_access.json"
        self._lock = threading.RLock()
        self._cross_lock_local = threading.local()
        self._pbkdf2_sem = threading.BoundedSemaphore(4)
        self._state: dict[str, Any] = self._default_state()
        self._config_sig: tuple[int, int, int] | None = None
        self._load()

    @contextmanager
    def _cross_process_lock(self) -> Iterator[None]:
        """Serialize read-modify-write critical sections across processes via `.remote_access.lock`."""
        with self._lock:
            depth = int(getattr(self._cross_lock_local, "depth", 0))
            if depth > 0:
                self._cross_lock_local.depth = depth + 1
                try:
                    yield
                finally:
                    self._cross_lock_local.depth = depth
                return
            self.data_root.mkdir(parents=True, exist_ok=True)
            lock_path = self.data_root / ".remote_access.lock"
            _validate_safe_path(lock_path)
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
            fd = os.open(str(lock_path), flags, 0o600)
            try:
                _lock_fd_blocking(fd)
                self._cross_lock_local.depth = 1
                try:
                    yield
                finally:
                    self._cross_lock_local.depth = 0
                    try:
                        _unlock_fd(fd)
                    except OSError:
                        pass
            finally:
                os.close(fd)

    @staticmethod
    def _default_state() -> dict[str, Any]:
        return {
            "enabled": False,
            "allowedHosts": [],
            "pinHash": "",
            "pinSalt": "",
            "pinIterations": DEFAULT_PIN_ITERATIONS,
            "deviceGeneration": 1,
            "sessions": [],
            "lockoutUntil": "",
            "failCount": 0,
        }

    def _stat_sig(self) -> tuple[int, int, int] | None:
        try:
            st = os.stat(self.config_path)
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def _reload_if_changed_locked(self) -> None:
        """Hot-reload remote_access.json if modified or deleted on disk by another process/CLI."""
        current_sig = self._stat_sig()
        if current_sig is None:
            if self._config_sig is not None:
                self._state = self._default_state()
                self._config_sig = None
            return
        if current_sig != self._config_sig:
            self._load()

    def _load(self) -> None:
        with self._lock:
            if not self.config_path.exists():
                self._state = self._default_state()
                self._config_sig = None
                return
            _validate_safe_path(self.config_path)
            sig = self._stat_sig()
            raw = self.config_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("invalid remote_access.json: top-level must be an object")
            state = self._default_state()
            state["enabled"] = bool(parsed.get("enabled", False))
            raw_hosts = parsed.get("allowedHosts")
            if isinstance(raw_hosts, list):
                cleaned_hosts: list[str] = []
                for h in raw_hosts:
                    try:
                        nh = _normalize_allowed_host(h)
                    except ValueError:
                        continue
                    if nh not in cleaned_hosts:
                        cleaned_hosts.append(nh)
                state["allowedHosts"] = cleaned_hosts
            state["pinHash"] = str(parsed.get("pinHash") or "")
            state["pinSalt"] = str(parsed.get("pinSalt") or "")
            iters = parsed.get("pinIterations", DEFAULT_PIN_ITERATIONS)
            state["pinIterations"] = int(iters) if isinstance(iters, int) and iters >= 100_000 else DEFAULT_PIN_ITERATIONS
            gen = parsed.get("deviceGeneration", 1)
            state["deviceGeneration"] = int(gen) if isinstance(gen, int) and gen >= 1 else 1
            raw_sessions = parsed.get("sessions")
            state["sessions"] = [s for s in raw_sessions if isinstance(s, dict)] if isinstance(raw_sessions, list) else []
            state["lockoutUntil"] = str(parsed.get("lockoutUntil") or "")
            fc = parsed.get("failCount", 0)
            state["failCount"] = int(fc) if isinstance(fc, int) and fc >= 0 else 0
            self._state = state
            self._config_sig = sig

    def _read_disk_generation_locked(self) -> int:
        try:
            raw = self.config_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, ValueError):
            return 0
        if isinstance(parsed, dict):
            gen = parsed.get("deviceGeneration")
            if isinstance(gen, int) and not isinstance(gen, bool) and gen >= 1:
                return gen
        return 0

    def _save(self) -> None:
        with self._lock:
            with self._cross_process_lock():
                disk_gen = self._read_disk_generation_locked()
                cur_gen = int(self._state.get("deviceGeneration") or 1)
                if disk_gen > cur_gen:
                    self._state["deviceGeneration"] = disk_gen
                self._state["deviceGeneration"] = max(1, int(self._state["deviceGeneration"]))
                self.data_root.mkdir(parents=True, exist_ok=True)
                _validate_safe_path(self.config_path)
                payload = json.dumps(self._state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
                fd, tmp_name = tempfile.mkstemp(prefix=".remote_access.", suffix=".tmp", dir=str(self.data_root))
                tmp_path = Path(tmp_name)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(payload)
                        fh.flush()
                        os.fsync(fh.fileno())
                    try:
                        os.chmod(tmp_path, 0o600)
                    except OSError:
                        pass
                    os.replace(tmp_path, self.config_path)
                    self._config_sig = self._stat_sig()
                except Exception:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise

    @property
    def enabled(self) -> bool:
        with self._lock:
            self._reload_if_changed_locked()
            return bool(self._state["enabled"])

    @property
    def allowed_hosts(self) -> list[str]:
        with self._lock:
            self._reload_if_changed_locked()
            return list(self._state["allowedHosts"])

    @property
    def device_generation(self) -> int:
        with self._lock:
            self._reload_if_changed_locked()
            return int(self._state["deviceGeneration"])

    def configure(
        self,
        *,
        enabled: bool | None = None,
        allowed_hosts: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        normalized: list[str] | None = None
        if allowed_hosts is not None:
            normalized = []
            for h in allowed_hosts:
                nh = _normalize_allowed_host(h)
                if nh not in normalized:
                    normalized.append(nh)
        with self._lock:
            with self._cross_process_lock():
                self._load()
                if enabled is not None:
                    self._state["enabled"] = bool(enabled)
                if normalized is not None:
                    self._state["allowedHosts"] = normalized
                self._save()
                return self.redacted_status()

    def set_pin(self, pin: str) -> dict[str, Any]:
        if not isinstance(pin, str):
            raise ValueError("invalid_pin: must be a string")
        clean_pin = pin.strip()
        if len(clean_pin) < 4 or len(clean_pin) > 64 or _CONTROL_RE.search(clean_pin):
            raise ValueError("invalid_pin: must be 4-64 printable characters")
        salt_bytes = secrets.token_bytes(16)
        iterations = DEFAULT_PIN_ITERATIONS
        digest = hashlib.pbkdf2_hmac("sha256", clean_pin.encode("utf-8"), salt_bytes, iterations)
        with self._lock:
            with self._cross_process_lock():
                self._load()
                self._state["pinSalt"] = salt_bytes.hex()
                self._state["pinHash"] = digest.hex()
                self._state["pinIterations"] = iterations
                self._state["failCount"] = 0
                self._state["lockoutUntil"] = ""
                self._save()
                return self.redacted_status()

    def _is_locked_out(self, now_dt: datetime) -> tuple[bool, int]:
        until_dt = _parse_utc_iso(self._state.get("lockoutUntil"))
        if until_dt is None:
            return False, 0
        remaining = (until_dt - now_dt).total_seconds()
        if remaining > 0:
            return True, max(1, int(math.ceil(remaining)))
        return False, 0

    def verify_pin(self, pin: str, *, now: datetime | None = None) -> dict[str, Any]:
        now_dt = _utc_now(now)
        with self._lock:
            self._reload_if_changed_locked()
            locked, retry_after = self._is_locked_out(now_dt)
            if locked:
                return {
                    "ok": False,
                    "status": 429,
                    "reason": "pin_locked_out",
                    "retryAfter": retry_after,
                }
            lockout_until = _parse_utc_iso(self._state.get("lockoutUntil"))
            if lockout_until is not None and lockout_until <= now_dt:
                self._state["lockoutUntil"] = ""
                self._state["failCount"] = 0

            pin_hash = str(self._state.get("pinHash") or "")
            pin_salt = str(self._state.get("pinSalt") or "")
            iterations = int(self._state.get("pinIterations") or DEFAULT_PIN_ITERATIONS)
            if not pin_hash or not pin_salt:
                return {
                    "ok": False,
                    "status": 403,
                    "reason": "pin_not_configured",
                    "retryAfter": 0,
                }

        # Run expensive 200k-iteration PBKDF2 outside self._lock to avoid blocking concurrent requests.
        candidate = pin.strip() if isinstance(pin, str) else ""
        matched = False
        if candidate:
            try:
                salt_bytes = bytes.fromhex(pin_salt)
                if not self._pbkdf2_sem.acquire(timeout=2.0):
                    return {
                        "ok": False,
                        "status": 429,
                        "reason": "pin_busy",
                        "retryAfter": 1,
                    }
                try:
                    computed = hashlib.pbkdf2_hmac("sha256", candidate.encode("utf-8"), salt_bytes, iterations).hex()
                finally:
                    self._pbkdf2_sem.release()
                matched = hmac.compare_digest(computed, pin_hash)
            except ValueError:
                matched = False

        with self._lock:
            with self._cross_process_lock():
                self._load()
                locked, retry_after = self._is_locked_out(now_dt)
                if locked:
                    return {
                        "ok": False,
                        "status": 429,
                        "reason": "pin_locked_out",
                        "retryAfter": retry_after,
                    }
                lockout_until = _parse_utc_iso(self._state.get("lockoutUntil"))
                if lockout_until is not None and lockout_until <= now_dt:
                    self._state["lockoutUntil"] = ""
                    self._state["failCount"] = 0
                # Guard against concurrent PIN rotation while PBKDF2 was running.
                if (
                    str(self._state.get("pinHash") or "") != pin_hash
                    or str(self._state.get("pinSalt") or "") != pin_salt
                ):
                    matched = False

                if matched:
                    self._state["failCount"] = 0
                    self._state["lockoutUntil"] = ""
                    self._save()
                    return {
                        "ok": True,
                        "status": 200,
                        "reason": "ok",
                        "retryAfter": 0,
                    }

                fail_count = int(self._state.get("failCount") or 0) + 1
                self._state["failCount"] = fail_count
                if fail_count >= MAX_PIN_FAILURES:
                    lock_until = now_dt + timedelta(seconds=PIN_LOCKOUT_SECONDS)
                    self._state["lockoutUntil"] = _format_utc_iso(lock_until)
                    self._save()
                    return {
                        "ok": False,
                        "status": 429,
                        "reason": "pin_locked_out",
                        "retryAfter": PIN_LOCKOUT_SECONDS,
                    }
                self._save()
                return {
                    "ok": False,
                    "status": 401,
                    "reason": "invalid_pin",
                    "retryAfter": 0,
                }

    def _prune_sessions_locked(self, now_dt: datetime) -> None:
        current_gen = int(self._state["deviceGeneration"])
        kept: list[dict[str, Any]] = []
        for entry in self._state.get("sessions", []):
            if not isinstance(entry, dict):
                continue
            if int(entry.get("deviceGeneration") or 0) != current_gen:
                continue
            exp = _parse_utc_iso(entry.get("expiresAt"))
            if exp is None or exp <= now_dt:
                continue
            if not isinstance(entry.get("tokenHash"), str) or len(entry["tokenHash"]) != 64:
                continue
            kept.append(entry)
        self._state["sessions"] = kept[-MAX_ACTIVE_SESSIONS:]

    def create_session(
        self,
        user_agent: str = "",
        *,
        is_https: bool = True,
        ttl_sec: int = DEFAULT_SESSION_TTL_SECONDS,
        now: datetime | None = None,
    ) -> tuple[str, str]:
        if isinstance(ttl_sec, bool) or not isinstance(ttl_sec, int) or ttl_sec <= 0:
            raise ValueError("invalid_ttl_sec: must be a positive integer")
        now_dt = _utc_now(now)
        token = secrets.token_urlsafe(32)
        token_hash = _hash_token(token)
        expires_dt = now_dt + timedelta(seconds=ttl_sec)
        with self._lock:
            with self._cross_process_lock():
                self._load()
                self._prune_sessions_locked(now_dt)
                self._state["sessions"].append({
                    "tokenHash": token_hash,
                    "createdAt": _format_utc_iso(now_dt),
                    "expiresAt": _format_utc_iso(expires_dt),
                    "deviceGeneration": int(self._state["deviceGeneration"]),
                    "userAgent": _sanitize_user_agent(user_agent),
                })
                self._state["sessions"] = self._state["sessions"][-MAX_ACTIVE_SESSIONS:]
                self._save()

        attrs = [
            f"{COOKIE_NAME}={token}",
            "Path=/",
            f"Max-Age={ttl_sec}",
            "HttpOnly",
            "SameSite=Strict",
        ]
        if is_https:
            attrs.append("Secure")
        return token, "; ".join(attrs)

    def validate_session(self, cookie_header: str, *, now: datetime | None = None) -> bool:
        token = _extract_cookie_token(cookie_header)
        if not token:
            return False
        token_hash = _hash_token(token)
        now_dt = _utc_now(now)
        with self._lock:
            self._reload_if_changed_locked()
            current_gen = int(self._state["deviceGeneration"])
            for entry in self._state.get("sessions", []):
                if not isinstance(entry, dict):
                    continue
                if int(entry.get("deviceGeneration") or 0) != current_gen:
                    continue
                exp = _parse_utc_iso(entry.get("expiresAt"))
                if exp is None or exp <= now_dt:
                    continue
                stored = str(entry.get("tokenHash") or "")
                if stored and hmac.compare_digest(stored, token_hash):
                    return True
        return False

    def revoke_session(self, cookie_header: str) -> bool:
        token = _extract_cookie_token(cookie_header)
        if not token:
            return False
        token_hash = _hash_token(token)
        with self._lock:
            with self._cross_process_lock():
                self._load()
                before = len(self._state.get("sessions", []))
                self._state["sessions"] = [
                    entry for entry in self._state.get("sessions", [])
                    if not (
                        isinstance(entry, dict)
                        and isinstance(entry.get("tokenHash"), str)
                        and hmac.compare_digest(entry["tokenHash"], token_hash)
                    )
                ]
                removed = len(self._state["sessions"]) < before
                if removed:
                    self._save()
                return removed

    def revoke_all_sessions(self) -> int:
        with self._lock:
            with self._cross_process_lock():
                self._load()
                self._state["deviceGeneration"] = int(self._state.get("deviceGeneration") or 1) + 1
                self._state["sessions"] = []
                self._save()
                return int(self._state["deviceGeneration"])

    def is_allowed_host(self, host: str, *, allow_loopback: bool = True) -> bool:
        parsed = _extract_host_port(host)
        if parsed is None:
            return False
        hostname, port = parsed
        if hostname in _LOOPBACK_HOSTS:
            return bool(allow_loopback)
        if not _TS_HOST_RE.fullmatch(hostname):
            return False
        canonical = hostname if port == 443 else f"{hostname}:{port}"
        with self._lock:
            self._reload_if_changed_locked()
            return canonical in self._state["allowedHosts"]

    def is_allowed_origin(self, origin: str, *, allow_loopback: bool = True) -> bool:
        if not isinstance(origin, str) or not origin.strip():
            return False
        text = origin.strip()
        if "*" in text or any(c in text for c in (" ", "\t", "\r", "\n", "\x00")):
            return False
        parsed = urlsplit(text)
        if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
            return False
        try:
            port = parsed.port
        except ValueError:
            return False
        if port is not None and not (1 <= port <= 65535):
            return False
        scheme = parsed.scheme.lower()
        hostname = (parsed.hostname or "").lower()
        if not hostname:
            return False
        if hostname in _LOOPBACK_HOSTS:
            if not allow_loopback:
                return False
            return scheme in ("http", "https")
        if scheme != "https":
            return False
        target_host = hostname if (port is None or port == 443) else f"{hostname}:{port}"
        return self.is_allowed_host(target_host, allow_loopback=allow_loopback)

    def authorize_request(
        self,
        client_ip: str,
        path: str,
        headers: Any = None,
        *,
        now: datetime | None = None,
    ) -> tuple[bool, int, str]:
        if not is_remote_request(client_ip, headers):
            return True, 200, "loopback"

        with self._lock:
            self._reload_if_changed_locked()
            is_enabled = bool(self._state["enabled"])
        if not is_enabled:
            return False, 403, "remote_access_disabled"

        if headers:
            for hdr in _SINGLE_VALUE_HEADERS:
                if len(_header_get_all(headers, hdr)) > 1:
                    return False, 403, "remote_origin_denied"

        forwarded_host = ""
        forwarded = _header_get(headers, "forwarded")
        if forwarded:
            parsed_forwarded = _parse_forwarded_header(forwarded)
            if parsed_forwarded is None:
                return False, 403, "remote_origin_denied"
            forwarded_proto, forwarded_host = parsed_forwarded
            if forwarded_proto != "https" or not self.is_allowed_host(forwarded_host, allow_loopback=False):
                return False, 403, "remote_origin_denied"

        fwd_proto = _header_get(headers, "x-forwarded-proto").lower()
        if fwd_proto and fwd_proto != "https":
            return False, 403, "remote_origin_denied"

        fwd_host = _header_get(headers, "x-forwarded-host")
        if fwd_host and not self.is_allowed_host(fwd_host, allow_loopback=False):
            return False, 403, "remote_origin_denied"
        raw_host = _header_get(headers, "host")
        effective_host = forwarded_host or fwd_host or raw_host
        if not effective_host or not self.is_allowed_host(effective_host, allow_loopback=False):
            return False, 403, "remote_origin_denied"
        if (forwarded_host or fwd_host) and raw_host and not self.is_allowed_host(raw_host, allow_loopback=True):
            return False, 403, "remote_origin_denied"
        effective_parts = _extract_host_port(effective_host)
        if effective_parts is None:
            return False, 403, "remote_origin_denied"
        effective_hostname, effective_port = effective_parts

        origin = _header_get(headers, "origin")
        if origin:
            if not self.is_allowed_origin(origin, allow_loopback=False):
                return False, 403, "remote_origin_denied"
            parsed_origin = urlsplit(origin.strip())
            origin_host = (parsed_origin.hostname or "").lower()
            origin_port = parsed_origin.port or 443
            if not origin_host or origin_host != effective_hostname or origin_port != effective_port:
                return False, 403, "remote_origin_denied"

        if is_cli_or_mcp_path(path):
            return False, 403, "remote_cli_denied"

        if is_public_shell_path(path):
            return True, 200, "public_shell"

        cookie_header = _header_get(headers, "cookie")
        if self.validate_session(cookie_header, now=now):
            return True, 200, "authenticated"
        return False, 401, "remote_auth_required"

    def redacted_status(self, *, now: datetime | None = None) -> dict[str, Any]:
        now_dt = _utc_now(now)
        with self._lock:
            self._reload_if_changed_locked()
            locked, _ = self._is_locked_out(now_dt)
            current_gen = int(self._state["deviceGeneration"])
            active_count = 0
            for entry in self._state.get("sessions", []):
                if not isinstance(entry, dict):
                    continue
                if int(entry.get("deviceGeneration") or 0) != current_gen:
                    continue
                exp = _parse_utc_iso(entry.get("expiresAt"))
                if exp is not None and exp > now_dt:
                    active_count += 1
            return {
                "enabled": bool(self._state["enabled"]),
                "allowedHosts": list(self._state["allowedHosts"]),
                "hasPin": bool(self._state.get("pinHash") and self._state.get("pinSalt")),
                "deviceGeneration": current_gen,
                "activeSessionCount": active_count,
                "lockedOut": locked,
            }


def _default_data_root() -> Path:
    from . import _resolve_default_data_root

    return _resolve_default_data_root()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m teamupd.remote_access",
        description="Manage Team Up private remote access (Tailscale Serve + Pairing PIN).",
    )
    parser.add_argument("--data-root", default="", help="Override Team Up data directory.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Print redacted remote access status as JSON.")

    pin_parser = sub.add_parser("pin", help="Set or generate a new Pairing PIN.")
    pin_parser.add_argument("--pin", default="", help="Explicit Pairing PIN (4-64 chars); generates a 6-digit PIN if omitted.")

    sub.add_parser("revoke", help="Revoke all remote sessions by incrementing deviceGeneration.")

    ts_parser = sub.add_parser("tailscale-cmd", help="Print private Tailscale Serve command (never Funnel).")
    ts_parser.add_argument("--port", type=int, default=8766, help="Local teamupd HTTP port (default: 8766).")
    ts_parser.add_argument(
        "--https-port",
        type=int,
        default=DEFAULT_TAILSCALE_HTTPS_PORT,
        help=f"Private Tailscale Serve HTTPS port (default: {DEFAULT_TAILSCALE_HTTPS_PORT}).",
    )

    args = parser.parse_args(argv)
    if args.command == "tailscale-cmd":
        print(build_tailscale_serve_command(args.port, https_port=args.https_port))
        return 0

    data_root = Path(args.data_root) if args.data_root else _default_data_root()
    mgr = RemoteAccessManager(data_root)

    if args.command == "status":
        payload = mgr.redacted_status()
        payload["dataRoot"] = str(mgr.data_root)
        payload["configExists"] = mgr.config_path.exists()
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "pin":
        pin_val = args.pin.strip() if args.pin else f"{secrets.randbelow(1_000_000):06d}"
        status = mgr.set_pin(pin_val)
        status["dataRoot"] = str(mgr.data_root)
        status["configExists"] = mgr.config_path.exists()
        if not args.pin:
            print(f"Generated Pairing PIN (shown once): {pin_val}")
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0

    if args.command == "revoke":
        config_exists = mgr.config_path.exists()
        if not config_exists:
            print(
                json.dumps(
                    {
                        "revoked": False,
                        "revokedSessions": 0,
                        "deviceGeneration": mgr.device_generation,
                        "dataRoot": str(mgr.data_root),
                        "configExists": False,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        revoked_sessions = int(mgr.redacted_status().get("activeSessionCount") or 0)
        new_gen = mgr.revoke_all_sessions()
        print(
            json.dumps(
                {
                    "revoked": True,
                    "revokedSessions": revoked_sessions,
                    "deviceGeneration": new_gen,
                    "dataRoot": str(mgr.data_root),
                    "configExists": True,
                },
                ensure_ascii=False,
            )
        )
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
