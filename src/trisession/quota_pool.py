"""Read-only decoupled Role -> Binding -> QuotaPool fetcher with strict SSRF & secret guards.

Reads host and CC-Switch credential selections and Cockpit observations read-only.
Only built-in HTTPS connectors receive credentials. No token rotation or usage
scripts run in this process.
"""
from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
from contextlib import closing
import copy
from datetime import datetime, timezone
import hashlib
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
import sqlite3
import threading
import time
import tomllib
from typing import Any
import urllib.error
from urllib.parse import urlsplit
import urllib.request

from . import cc_switch_engine
from .ops_engine import ALL_HOSTS, _redact_text

CACHE_TTL_SECONDS = 60.0
STALE_TTL_SECONDS = 300.0
DEFAULT_TIMEOUT_SEC = 5.0
MAX_TIMEOUT_SEC = 5.0
_MAX_READ_BYTES = 1024 * 1024

ALLOWED_HTTPS_HOSTS: frozenset[str] = frozenset({
    "chatgpt.com",
    "api.openai.com",
    "kimi.com",
    "api.kimi.com",
    "code.kimi.com",
    "api.kimi.ai",
    "opencode.ai",
    "platform.deepseek.com",
    "api.deepseek.com",
})

_ENDPOINT_CHATGPT_USAGE = "https://chatgpt.com/backend-api/wham/usage"
_ENDPOINT_KIMI_USAGE = "https://api.kimi.com/coding/v1/usages"
_ENDPOINT_KIMI_GLOBAL_USAGE = "https://api.kimi.ai/coding/v1/usages"
_ENDPOINT_OPENCODE_GO_USAGE = "https://opencode.ai/zen/go/v1/usage"
_QUOTA_USER_AGENT = "teamup/2.0"
_ENDPOINT_DSH_ACCOUNT = "https://platform.deepseek.com/api/v0/users/get_user_summary"
_ENDPOINT_DEEPSEEK_BALANCE = "https://api.deepseek.com/user/balance"
GEMINIWEB_USAGE_URL = "https://gemini.google.com/usage"
GEMINIWEB_CONNECTORS_URL = "https://gemini.google.com/customize/connectors"

_FORBIDDEN_KEY_NAMES: frozenset[str] = frozenset({
    "access_token", "refresh_token", "id_token", "token", "tokens",
    "cookie", "cookies", "authorization", "api_key", "apikey",
    "secret", "password", "passwd", "credential", "credentials", "oauth",
})

_SECRET_PREFIX_RE = re.compile(
    r"(?i)(?:\bBearer\s+\S+|\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9._-]{6,}|"
    r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}|"
    r"\bya29\.[A-Za-z0-9._-]{8,}|\bAIza[A-Za-z0-9_-]{10,}|"
    r"\bgh[pousr]_[A-Za-z0-9_]{10,})"
)


class SSRFBlockedError(ValueError):
    """Raised when a URL or HTTP redirect violates HTTPS/allowlist/SSRF rules."""


class _InflightFetch:
    def __init__(self, credential_revision) -> None:
        self.event = threading.Event()
        self.credential_revision = credential_revision
        self.result: dict[str, Any] | None = None
        self.internal_meta: dict[str, Any] = {}
        self.error: BaseException | None = None


_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, dict[str, Any]] = {}
_INFLIGHT: dict[str, _InflightFetch] = {}


def clear_quota_pool_cache() -> None:
    """Clear the in-memory quota pool TTL cache (for tests and manual resets)."""
    with _CACHE_LOCK:
        _CACHE.clear()
        _INFLIGHT.clear()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def mask_email(value: object) -> str:
    """Mask email local part while preserving domain, e.g. gku***@gmail.com."""
    text = str(value or "").strip()
    if not text or "@" not in text:
        return ""
    local, domain = text.split("@", 1)
    if not local or not domain:
        return ""
    keep = 1 if len(local) <= 2 else 3
    return f"{local[:keep]}***@{domain}"


def _short_id(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return "default"
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:8]


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        not ip_obj.is_global
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_reserved
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
    )


def validate_quota_url(url: object) -> str:
    """Validate that url is a clean HTTPS URL targeting an allowlisted hostname."""
    if not isinstance(url, str) or not url.strip():
        raise SSRFBlockedError("ssrf_blocked")
    cleaned = url.strip()
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise SSRFBlockedError("ssrf_blocked") from exc
    if parsed.scheme.lower() != "https":
        raise SSRFBlockedError("ssrf_blocked")
    if parsed.username is not None or parsed.password is not None or not parsed.hostname or port not in (None, 443):
        raise SSRFBlockedError("ssrf_blocked")
    if parsed.query or parsed.fragment or any(ord(ch) <= 32 or ord(ch) == 127 for ch in cleaned):
        raise SSRFBlockedError("ssrf_blocked")
    host = parsed.hostname.rstrip(".").lower()
    if not host:
        raise SSRFBlockedError("ssrf_blocked")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        # Reject all raw IP literals (loopback, private, link-local, or public).
        raise SSRFBlockedError("ssrf_blocked")
    if host not in ALLOWED_HTTPS_HOSTS:
        raise SSRFBlockedError("ssrf_blocked")
    return cleaned


def _strip_sensitive_headers(req: urllib.request.Request) -> None:
    for hdr_map in (req.headers, getattr(req, "unredirected_hdrs", {})):
        if not isinstance(hdr_map, dict):
            continue
        for k in list(hdr_map.keys()):
            if str(k).lower() in ("authorization", "cookie", "x-api-key", "x-dsh-auth-token", "chatgpt-account-id"):
                hdr_map.pop(k, None)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Abort all redirects rather than forwarding credentials to another path."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _strip_sensitive_headers(req)
        raise SSRFBlockedError("ssrf_blocked")


def _verify_dns_public(url: str) -> list[tuple]:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".").lower()
    port = parsed.port or 443
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise SSRFBlockedError("ssrf_blocked")
    for info in infos:
        addr = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            raise SSRFBlockedError("ssrf_blocked") from None
        if _is_forbidden_ip(ip_obj):
            raise SSRFBlockedError("ssrf_blocked")
    return infos


def _connect_pinned(infos: list[tuple], timeout: float, source_address=None) -> socket.socket:
    error = None
    deadline = time.monotonic() + timeout
    for family, kind, protocol, _, address in infos:
        try:
            sock = socket.socket(family, kind, protocol)
            try:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("quota_connect_timeout")
                sock.settimeout(remaining)
                if source_address:
                    sock.bind(source_address)
                sock.connect(address)
                return sock
            except BaseException:
                sock.close()
                raise
        except OSError as exc:
            error = exc
    raise error or ConnectionError("quota_host_unreachable")


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, infos: list[tuple]):
        super().__init__()
        self.infos = infos

    def https_open(self, req):
        def connect(host, **options):
            conn = http.client.HTTPSConnection(host, **options)
            # Preserve the original hostname for TLS identity checks and SNI.
            # Use only the numeric addresses that passed the DNS guard.
            conn._create_connection = lambda _, timeout, source: _connect_pinned(self.infos, timeout, source)
            return conn

        return self.do_open(connect, req, context=self._context)


def _default_http_fetcher(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[int, dict[str, str], bytes]:
    validated_url = validate_quota_url(url)
    infos = _verify_dns_public(validated_url)
    eff_timeout = min(max(0.1, float(timeout)), MAX_TIMEOUT_SEC)
    req = urllib.request.Request(
        validated_url,
        data=body,
        headers=dict(headers or {}),
        method=method.upper(),
    )
    if not req.has_header("User-agent"):
        req.add_header("User-Agent", _QUOTA_USER_AGENT)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _SafeRedirectHandler(), _PinnedHTTPSHandler(infos))
    with closing(opener.open(req, timeout=eff_timeout)) as resp:
        raw = resp.read(_MAX_READ_BYTES + 1)
        if len(raw) > _MAX_READ_BYTES:
            raise ValueError("quota_response_too_large")
        resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()} if resp.headers else {}
        return int(getattr(resp, "status", 200) or 200), resp_headers, raw


def _invoke_fetcher(
    fetcher: Callable[..., Any],
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[int, dict[str, str], bytes]:
    validated_url = validate_quota_url(url)
    eff_timeout = min(max(0.1, float(timeout)), MAX_TIMEOUT_SEC)
    result = fetcher(validated_url, method=method, headers=dict(headers or {}), body=body, timeout=eff_timeout)
    if isinstance(result, tuple) and len(result) == 3:
        code, hdrs, raw = result
        raw_bytes = raw if isinstance(raw, (bytes, bytearray)) else json.dumps(raw).encode("utf-8")
        return int(code), {str(k).lower(): str(v) for k, v in (hdrs or {}).items()}, bytes(raw_bytes)
    if isinstance(result, Mapping):
        code = int(result.get("status", 200))
        hdrs = result.get("headers") or {}
        payload = result.get("body", b"")
        if isinstance(payload, (bytes, bytearray)):
            raw_bytes = bytes(payload)
        elif isinstance(payload, str):
            raw_bytes = payload.encode("utf-8")
        else:
            raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return code, {str(k).lower(): str(v) for k, v in hdrs.items()}, raw_bytes
    raise ValueError("invalid_http_fetcher_response")


def _safe_read_json(path: Path) -> dict[str, Any] | None:
    try:
        if not path.exists() or not path.is_file():
            return None
        raw = cc_switch_engine._pinned_read_bytes(path, expected_root=path.parent, max_bytes=_MAX_READ_BYTES)
        parsed = json.loads(raw.decode("utf-8-sig"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, PermissionError, UnicodeDecodeError, ValueError):
        return None


def _collect_secret_strings(obj: object, out: set[str]) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            k_low = str(k).lower()
            if k_low in _FORBIDDEN_KEY_NAMES and isinstance(v, str) and len(v.strip()) >= 8:
                out.add(v.strip())
            else:
                _collect_secret_strings(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_secret_strings(item, out)


def _scrub_text(value: object, known_secrets: set[str]) -> str:
    text = _redact_text(value)
    text = _SECRET_PREFIX_RE.sub("[REDACTED]", text)
    for sec in known_secrets:
        if sec and sec in text:
            text = text.replace(sec, "[REDACTED]")
    return text


def _scrub_structure(value: object, known_secrets: set[str]) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            key_str = str(raw_k)
            if key_str.lower() in _FORBIDDEN_KEY_NAMES:
                continue
            cleaned[key_str] = _scrub_structure(raw_v, known_secrets)
        return cleaned
    if isinstance(value, list):
        return [_scrub_structure(item, known_secrets) for item in value]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return _scrub_text(value, known_secrets)


def _clamp_pct(val: object) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f):
        return None
    return round(max(0.0, min(100.0, f)), 2)


def _fmt_reset_seconds(seconds: object) -> str:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return ""
    sec = int(max(0, seconds))
    if sec == 0:
        return "即将重置"
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days} 天 {hours} 小时后重置"
    if hours > 0:
        return f"{hours} 小时 {mins} 分钟后重置"
    return f"{max(1, mins)} 分钟后重置"


def _fmt_reset_iso(reset_time: object) -> str:
    if not isinstance(reset_time, str) or not reset_time.strip():
        return ""
    try:
        dt = datetime.fromisoformat(reset_time.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        if delta <= 0:
            return "即将重置"
        return _fmt_reset_seconds(delta)
    except ValueError:
        return ""


def _subpool(name: str, pct: float | None, reset: str = "") -> dict[str, Any]:
    clamped = _clamp_pct(pct)
    return {
        "name": name,
        "pct": clamped,
        "remainingRatio": round(clamped / 100.0, 4) if clamped is not None else None,
        "reset": reset,
    }


def _epoch_time(raw: object) -> float | None:
    if isinstance(raw, str):
        try:
            raw = float(raw)
        except ValueError:
            try:
                stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                raw = stamp.timestamp() if stamp.tzinfo is not None else None
            except (ValueError, OverflowError, OSError):
                return None
    if not isinstance(raw, (float, int)) or isinstance(raw, bool) or not math.isfinite(raw) or raw <= 0:
        return None
    return float(raw / 1000 if raw > 10_000_000_000 else raw)


def _fmt_reset_epoch(ts_val: object) -> str:
    seconds = _epoch_time(ts_val)
    return _fmt_reset_seconds(max(0.0, seconds - time.time())) if seconds is not None else ""


def _is_default_cc_switch_dir(cc_dir: Path) -> bool:
    try:
        return cc_dir.resolve() == cc_switch_engine.default_cc_switch_dir().resolve()
    except OSError:
        return False


def managed_kimi_available(cc_dir: Path) -> bool:
    from .kimi_renewal import MANAGED_ACCOUNT

    if not _is_default_cc_switch_dir(cc_dir):
        return False
    dismissed = _mapping(_safe_read_json(cc_dir / "kimi_accounts.json")).get("dismissed")
    return not (isinstance(dismissed, (Mapping, list)) and MANAGED_ACCOUNT in dismissed)


def _kimi_credential_revision(base_dir: Path):
    """A native credential replacement invalidates any already-running quota read."""
    from .kimi_renewal import REGIONS, credential_name

    if not _is_default_cc_switch_dir(base_dir):
        return ()
    profile = Path.home() / ".kimi-code"
    paths = [profile / "region", profile / "config.toml",
             *(profile / "credentials" / credential_name(region) for region in REGIONS)]
    identities = []
    for path in paths:
        try:
            stat = path.stat(follow_symlinks=False)
            identities.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns))
        except OSError:
            identities.append(None)
    return tuple(identities)


def _read_cockpit_summaries(
    db_path: Path, known_secrets: set[str], current_ids: list[str] | None = None,
) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    if not db_path.is_file():
        return out
    try:
        cc_switch_engine._assert_no_reparse_ancestors(db_path)
        with cc_switch_engine._provider_database(db_path, readonly=True) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "summaries" not in tables:
                return out
            cols = {r[1] for r in conn.execute("PRAGMA table_info(summaries)").fetchall()}
            sel_plan = "plan_type" if "plan_type" in cols else "''"
            sel_name = "name" if "name" in cols else "''"
            for aid, email, name, plan_type in conn.execute(
                f"SELECT account_id, email, {sel_name}, {sel_plan} FROM summaries ORDER BY position"
            ).fetchall():
                aid_s = str(aid or "").strip()
                if not aid_s:
                    continue
                if isinstance(email, str) and email.strip():
                    known_secrets.add(email.strip())
                masked = mask_email(email) or mask_email(name)
                out[aid_s] = {
                    "account": masked or "",
                    "email": email.strip().casefold() if isinstance(email, str) and mask_email(email) else "",
                    "planType": str(plan_type or "").lower() if str(plan_type or "").lower() in {"free", "plus", "pro", "team", "enterprise"} else "",
                }
            if current_ids is not None and "account_index_state" in tables:
                state_rows = conn.execute("SELECT state FROM account_index_state WHERE singleton=1 LIMIT 2").fetchall()
                if len(state_rows) == 1:
                    state = json.loads(state_rows[0][0]) if isinstance(state_rows[0][0], (str, bytes)) else {}
                    current = _mapping(state).get("current_id")
                    if (isinstance(current, str) and _mapping(state).get("complete") is True
                            and current in out and conn.execute(
                                "SELECT COUNT(*) FROM summaries WHERE account_id=?", (current,),
                            ).fetchone()[0] == 1):
                        current_ids.append("id:" + current)
                        if out[current].get("email"):
                            current_ids.append("email:" + out[current]["email"])
    except (sqlite3.Error, OSError, PermissionError, ValueError, RecursionError):
        pass
    return out


def _read_cockpit_antigravity_pools(
    cockpit_dir: Path,
    agy_cost: Mapping[str, Any],
    known_secrets: set[str],
    pool_ids_by_account: dict[str, str] | None = None,
    email_pools: list[tuple[str, str]] | None = None,
    current_ids: list[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], str | None]:
    summaries = _read_cockpit_summaries(
        cockpit_dir / "antigravity_accounts.sqlite", known_secrets, current_ids,
    )
    obs_db = cockpit_dir / "platform-quota-history-v1.sqlite"
    if not obs_db.is_file():
        return {}, None
    by_acct: dict[str, dict[str, tuple[float, Any, Any]]] = {}
    try:
        cc_switch_engine._assert_no_reparse_ancestors(obs_db)
        with cc_switch_engine._provider_database(obs_db, readonly=True) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "quota_observations" not in tables:
                return {}, None
            rows = conn.execute(
                """
                SELECT account_id, metric, label, remaining, reset_at, MAX(observed_at)
                FROM quota_observations
                WHERE platform = 'antigravity' AND remaining IS NOT NULL
                GROUP BY account_id, metric
                """
            ).fetchall()
            for aid, metric, _label, remaining, reset_at, observed_at in rows:
                aid_s = str(aid or "").strip()
                met_s = str(metric or "").strip()
                pct = _clamp_pct(remaining)
                if not aid_s or not met_s or pct is None:
                    continue
                if isinstance(aid, str) and "@" in aid:
                    known_secrets.add(aid)
                by_acct.setdefault(aid_s, {})[met_s] = (pct, reset_at, observed_at)
    except (sqlite3.Error, OSError, PermissionError, ValueError):
        return {}, None

    if not by_acct:
        return {}, None

    primary_metrics = (
        ("gemini-5h", "Gemini 5 小时"),
        ("gemini-weekly", "Gemini 每周"),
        ("3p-5h", "Claude/GPT 5 小时"),
        ("3p-weekly", "Claude/GPT 每周"),
    )
    skip_metrics = {k for k, _ in primary_metrics}
    pools: dict[str, dict[str, Any]] = {}

    for aid, metrics in by_acct.items():
        subpools: list[dict[str, Any]] = []
        for m_key, zh_label in primary_metrics:
            if m_key in metrics:
                rem, rst, _observed = metrics[m_key]
                subpools.append(_subpool(zh_label, float(rem), _fmt_reset_epoch(rst)))
        if not subpools:
            preferred = ("claude-opus-5-5-high", "claude-sonnet-5-5-high", "gemini-4-neon-high", "gemini-4-carbon-high")
            picked_keys = [k for k in preferred if k in metrics]
            if not picked_keys:
                picked_keys = [k for k in sorted(metrics) if k not in skip_metrics][:4]
            for m_key in picked_keys:
                rem, rst, _observed = metrics[m_key]
                subpools.append(_subpool(m_key, rem, _fmt_reset_epoch(rst)))
        if not subpools:
            continue
        meta = summaries.get(aid) or {}
        acct_label = meta.get("account") or mask_email(aid) or f"agy-{_short_id(aid)}"
        pid = f"agy-cockpit-{_short_id(aid)}"
        if pool_ids_by_account is not None:
            pool_ids_by_account["id:" + aid] = pid
        if email_pools is not None and meta.get("email"):
            email_pools.append((meta["email"], pid))
        used_keys = [key for key, _ in primary_metrics if key in metrics] or picked_keys
        observed = min((_epoch_time(metrics[key][2]) or 0 for key in used_keys), default=0)
        recent = _recent_cockpit_sample(observed)
        pools[pid] = {
            "id": pid,
            "provider": "antigravity",
            "title": "Antigravity AI Pro",
            "account": acct_label,
            "status": "ok",
            "ok": True,
            "statusText": "Cockpit 近期本机样本" if recent else "Cockpit 历史样本",
            "subPools": subpools,
            "sharedByRoles": [],
            "stale": not recent,
            "observedAt": observed or None,
            "source": "cockpit_tools_sqlite",
            "errorNote": "",
            **agy_cost,
        }
    active = (
        pool_ids_by_account.get(current_ids[0])
        if current_ids and pool_ids_by_account is not None else None
    )
    return pools, active


def _read_cockpit_codex_pools(
    cockpit_dir: Path,
    codex_cost: Mapping[str, Any],
    known_secrets: set[str],
    pool_ids_by_account: dict[str, str] | None = None,
    email_pools: list[tuple[str, str]] | None = None,
    current_ids: list[str] | None = None,
) -> tuple[dict[str, dict[str, Any]], str | None]:
    samples_db = cockpit_dir / "codex-quota-history-v1.sqlite"
    if not samples_db.is_file():
        return {}, None
    summaries = _read_cockpit_summaries(cockpit_dir / "codex_accounts.sqlite", known_secrets, current_ids)
    pools: dict[str, dict[str, Any]] = {}
    try:
        cc_switch_engine._assert_no_reparse_ancestors(samples_db)
        with cc_switch_engine._provider_database(samples_db, readonly=True) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "quota_samples" not in tables:
                return {}, None
            rows = conn.execute(
                """
                SELECT account_id, short_remaining, weekly_remaining, MAX(observed_at)
                FROM quota_samples
                WHERE short_remaining IS NOT NULL OR weekly_remaining IS NOT NULL
                GROUP BY account_id
                """
            ).fetchall()
            for aid, short_rem, weekly_rem, observed in rows:
                aid_s = str(aid or "").strip()
                if not aid_s:
                    continue
                subpools: list[dict[str, Any]] = []
                if isinstance(short_rem, (int, float)) and not isinstance(short_rem, bool):
                    subpools.append(_subpool("5 小时额度", float(short_rem)))
                if isinstance(weekly_rem, (int, float)) and not isinstance(weekly_rem, bool):
                    subpools.append(_subpool("每周额度", float(weekly_rem)))
                if not subpools:
                    continue
                meta = summaries.get(aid_s) or {}
                plan = f" ({meta['planType']})" if meta.get("planType") else ""
                acct_label = (meta.get("account") or mask_email(aid_s) or f"codex-{_short_id(aid_s)}") + plan
                pid = f"chatgpt-cockpit-{_short_id(aid_s)}"
                if pool_ids_by_account is not None:
                    pool_ids_by_account["id:" + aid_s] = pid
                if email_pools is not None and meta.get("email"):
                    email_pools.append((meta["email"], pid))
                recent = _recent_cockpit_sample(observed)
                pools[pid] = {
                    "id": pid,
                    "provider": "chatgpt_pro",
                    "title": "ChatGPT Pro · 官方订阅",
                    "account": acct_label,
                    "status": "ok",
                    "ok": True,
                    "statusText": "Cockpit 近期本机样本" if recent else "Cockpit 历史样本",
                    "subPools": subpools,
                    "sharedByRoles": [],
                    "stale": not recent,
                    "observedAt": _epoch_time(observed),
                    "source": "cockpit_tools_sqlite",
                    "errorNote": "",
                    **codex_cost,
                }

    except (sqlite3.Error, OSError, PermissionError, ValueError):
        return {}, None
    active = (
        pool_ids_by_account.get(current_ids[0])
        if current_ids and pool_ids_by_account is not None else None
    )
    return pools, active


def _merge_cockpit_accounts(pools, history, live_ids, history_ids, binding):
    """Retain only one pool when provider account identities match exactly."""
    for account, history_id in sorted(history_ids.items(), key=lambda pair: pair[0].startswith("email:")):
        live_id = live_ids.get(account)
        if live_id is None or history_id not in history:
            continue
        live = pools[live_id]
        sample = history[history_id]
        if not live["ok"] or ((sample.get("observedAt") or 0) > (live.get("observedAt") or 0)
                              and live.get("source") != "chatgpt_wham_usage"):
            pools[live_id] = {**sample, "id": live_id}
            if not live["ok"] and (live["status"] != "no_samples" or sample.get("stale")):
                pools[live_id]["refreshStatusText"] = live["statusText"]
                pools[live_id]["refreshStatus"] = live["status"]
                if live.get("reauthRole"):
                    pools[live_id]["reauthRole"] = live["reauthRole"]
        history.pop(history_id, None)
        if binding == history_id:
            binding = live_id
    pools.update(history)
    return binding


def _recent_cockpit_sample(raw: object) -> bool:
    seconds = _epoch_time(raw)
    return seconds is not None and 0 <= time.time() - seconds < 30 * 60


def _unique_account_pool_ids(entries: list[tuple[str, str]], prefix: str) -> dict[str, str]:
    pools: dict[str, set[str]] = {}
    for email, pid in entries:
        pools.setdefault(email, set()).add(pid)
    return {prefix + value: next(iter(ids)) for value, ids in pools.items() if len(ids) == 1}


def _classify_fetch_exception(exc: Exception) -> tuple[str, str, str]:
    if isinstance(exc, SSRFBlockedError):
        return "ssrf_blocked", "安全拦截（非白名单或跨域重定向）", "ssrf_blocked"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "network_error", "请求超时", "request_timeout"
    if isinstance(exc, urllib.error.HTTPError):
        code = int(getattr(exc, "code", 0) or 0)
        if code in (401, 403):
            return "auth_expired", "登录已过期，请重登", f"http_{code}"
        if code == 429:
            return "rate_limited", "请求过于频繁", "http_429"
        return "network_error", "配额查询失败", f"http_{code}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, SSRFBlockedError):
            return "ssrf_blocked", "安全拦截（非白名单或跨域重定向）", "ssrf_blocked"
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "network_error", "请求超时", "request_timeout"
        return "network_error", "网络不可达", "network_error"
    return "network_error", "配额查询异常", type(exc).__name__


def _fetch_json_status(
    fetcher: Callable[..., Any],
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[str, str, dict[str, Any] | None, str]:
    try:
        status_code, _, raw = _invoke_fetcher(
            fetcher, url, method=method, headers=headers, body=body, timeout=timeout
        )
    except Exception as exc:
        st, st_text, note = _classify_fetch_exception(exc)
        return st, st_text, None, note

    if status_code in (401, 403):
        return "auth_expired", "登录已过期，请重登", None, f"http_{status_code}"
    if status_code == 429:
        return "rate_limited", "请求过于频繁", None, "http_429"
    if not 200 <= status_code < 300:
        return "network_error", "配额查询失败", None, f"http_{status_code}"
    if len(raw) > _MAX_READ_BYTES:
        return "network_error", "响应超过大小限制", None, "quota_response_too_large"
    if not raw or not raw.strip():
        return "no_samples", "暂无消费样本", None, ""
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "network_error", "响应格式异常", None, "invalid_json"
    if not isinstance(parsed, dict):
        return "no_samples", "暂无消费样本", None, ""
    return "ok", "正常", parsed, ""


def _parse_chatgpt_usage(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    subpools: list[dict[str, Any]] = []
    rl = payload.get("rate_limit")
    if isinstance(rl, Mapping):
        labels = {18000: "5 小时额度", 86400: "每日额度", 604800: "每周额度", 2592000: "每月额度"}
        for key, fallback in (("primary_window", "5 小时额度"), ("secondary_window", "每周额度")):
            window = _mapping(rl.get(key))
            used = _clamp_pct(window.get("used_percent"))
            if used is None:
                continue
            duration = window.get("limit_window_seconds")
            name = labels.get(duration, fallback) if type(duration) in (int, float) else fallback
            reset = _fmt_reset_epoch(window.get("reset_at")) or _fmt_reset_seconds(window.get("reset_after_seconds"))
            subpools.append(_subpool(name, 100.0 - used, reset))
    if not subpools and isinstance(payload.get("subPools"), list):
        for item in payload["subPools"]:
            if isinstance(item, Mapping) and item.get("name"):
                subpools.append(_subpool(str(item["name"]), _clamp_pct(item.get("pct")), str(item.get("reset") or "")))
    return subpools


def _parse_opencode_usage(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    result = []
    usage = payload.get("usage")
    if isinstance(usage, Mapping):
        for key, name in (("rolling", "5 小时额度"), ("weekly", "每周额度"), ("monthly", "每月额度")):
            window = usage.get(key)
            if not isinstance(window, Mapping):
                continue
            used = _clamp_pct(window.get("percent"))
            if used is not None:
                result.append(_subpool(name, 100 - used, _fmt_reset_iso(window.get("resetsAt")) if used else ""))
    return result


def _kimi_usage_number(value: object) -> float | None:
    # The official API encodes quota counts as decimal strings as well
    # as JSON numbers. Pathological strings and non-finite values are
    # invalid quota data and must not produce a percentage.
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,24}(?:\.[0-9]{1,8})?", value):
        value = float(value)
    if type(value) not in (int, float):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if math.isfinite(result) else None


def _kimi_remaining_percent(detail: Mapping[str, Any]) -> float | None:
    limit = _kimi_usage_number(detail.get("limit"))
    if limit is None or limit <= 0:
        return None
    remaining = _kimi_usage_number(detail.get("remaining"))
    if remaining is None:
        used = _kimi_usage_number(detail.get("used"))
        if used is None:
            return None
        remaining = limit - used
    return min(1.0, max(0.0, remaining / limit)) * 100


def _parse_kimi_usage(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    subpools: list[dict[str, Any]] = []
    limits = payload.get("limits")
    if isinstance(limits, list):
        for lim in limits:
            if not isinstance(lim, Mapping):
                continue
            detail = lim.get("detail") if isinstance(lim.get("detail"), Mapping) else lim
            window = lim.get("window") if isinstance(lim.get("window"), Mapping) else {}
            pct = _kimi_remaining_percent(detail)
            if pct is None:
                continue
            dur = window.get("duration")
            label = "5 小时额度" if dur == 300 or str(window.get("label") or "").startswith("5") else "窗口额度"
            subpools.append(_subpool(label, pct, _fmt_reset_iso(detail.get("resetTime"))))

    usage = payload.get("usage")
    if isinstance(usage, Mapping):
        pct = _kimi_remaining_percent(usage)
        if pct is not None:
            subpools.append(_subpool("每周额度", pct, _fmt_reset_iso(usage.get("resetTime"))))
    usages = payload.get("usages")
    if not isinstance(usages, Mapping):
        return subpools
    for key, label in (("limit_5h", "5 小时额度"), ("limit_7d", "每周额度")):
        detail = usages.get(key)
        if not isinstance(detail, Mapping):
            continue
        ratio = _kimi_usage_number(detail.get("used_ratio"))
        if ratio is None or not 0 <= ratio <= 1:
            continue
        previous_reset = next((item["reset"] for item in subpools
                               if item["name"] == label and item["reset"]), "")
        reset = _fmt_reset_iso(detail.get("reset_time") or detail.get("reset_at") or detail.get("resetTime"))
        subpools = [item for item in subpools if item["name"] != label]
        subpools.append(_subpool(label, (1 - ratio) * 100, reset or previous_reset))
    order = {"5 小时额度": 0, "每周额度": 2}
    return sorted(subpools, key=lambda item: order.get(item["name"], 1))


def _cached_agy_quota(payload: object) -> tuple[list[dict[str, Any]], float | None]:
    if not isinstance(payload, Mapping) or payload.get("success") is False:
        return [], None
    observed = _epoch_time(payload.get("queriedAt"))
    tiers = payload.get("tiers")
    if observed is None or observed > time.time() or not isinstance(tiers, list):
        return [], None
    by_name = {item.get("name"): item for item in tiers
               if isinstance(item, Mapping) and isinstance(item.get("name"), str)}
    result = []
    for key, name in (
        ("agy_gemini_five_hour", "Gemini 5 小时"),
        ("agy_gemini_weekly", "Gemini 每周"),
        ("agy_third_party_five_hour", "Claude/GPT 5 小时"),
        ("agy_third_party_weekly", "Claude/GPT 每周"),
        ("agy_gemini_argon_weekly", "Gemini Argon 每周"),
    ):
        tier = by_name.get(key) or {}
        used = _clamp_pct(tier.get("utilization"))
        if used is not None:
            result.append(_subpool(name, 100 - used, _fmt_reset_epoch(tier.get("resetsAt"))))
    return result, observed


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _literal_token(value: object) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._~+/-]{8,4096}={0,2}", value) else ""


def _local_codex_account(home: Path) -> dict[str, Any] | None:
    auth = _safe_read_json(home / ".codex" / "auth.json") or {}
    if auth.get("auth_mode") != "chatgpt":
        return None
    tokens = _mapping(auth.get("tokens"))
    if not tokens:
        return None
    # The local, unverified JWT fields only hint at the display identity.
    # Account IDs sent upstream come from the registered token metadata.
    email = ""
    raw_id = tokens.get("id_token")
    if isinstance(raw_id, str) and len(raw_id) <= _MAX_READ_BYTES:
        parts = raw_id.split(".")
        if len(parts) == 3:
            try:
                payload = _mapping(json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))))
                email = payload.get("email")
            except (ValueError, UnicodeDecodeError):
                pass
    return {
        "chatgpt_account_id": tokens.get("account_id"),
        "email": email,
        "access_token": tokens.get("access_token"),
        "refresh_token": tokens.get("refresh_token"),
    }


def _codex_identity(account: Mapping[str, Any]) -> tuple[str, str]:
    aid = account.get("chatgpt_account_id") or account.get("account_id")
    account_id = aid if isinstance(aid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", aid) else ""
    email = account.get("email")
    return account_id, email.strip().casefold() if isinstance(email, str) and mask_email(email) else ""


def _opencode_go_key(home: Path, fallback_url_match: Callable[[str], Any]) -> str:
    primary = home / ".config" / "opencode" / "opencode.json"
    raw = _safe_read_json(primary if primary.exists() else home / ".opencode" / "config.json") or {}
    active, separator, _ = str(raw.get("model") or raw.get("default_model") or "").partition("/")
    providers = _mapping(raw.get("provider"))
    if not separator or not cc_switch_engine._SAFE_ID_RE.fullmatch(active):
        return ""
    disabled, enabled = raw.get("disabled_providers") or [], raw.get("enabled_providers")
    if not isinstance(disabled, list) or active in disabled or (
            enabled is not None and (not isinstance(enabled, list) or active not in enabled)):
        return ""
    provider = providers.get(active, providers.get("opencode") if active == "opencode-go" else None)
    opts = _mapping(_mapping(provider).get("options"))
    url = opts.get("baseURL")
    return _literal_token(opts.get("apiKey")) if isinstance(url, str) and fallback_url_match(url) else ""


def _kimi_config(home: Path) -> tuple[str, str]:
    primary = home / ".kimi-code" / "config.toml"
    config = primary if primary.exists() else home / ".kimi" / "config.toml"
    try:
        raw = cc_switch_engine._pinned_read_bytes(config, expected_root=home, max_bytes=_MAX_READ_BYTES)
        data = tomllib.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError):
        return "", ""
    default = data.get("default_model") or data.get("model")
    providers = _mapping(data.get("providers"))
    provider = _mapping(_mapping(data.get("models")).get(default)).get("provider") if isinstance(default, str) else None
    if not isinstance(provider, str) and isinstance(default, str):
        provider = default.partition("/")[0]
    opts = _mapping(providers.get(provider)) if isinstance(provider, str) else {}
    url = opts.get("base_url")
    return (url if isinstance(url, str) else ""), _literal_token(opts.get("api_key"))


def _yaml_literal(document: str, name: str, indent: int) -> str:
    """Accept a unique literal scalar from the vendor-generated DSH files."""
    values = re.findall(rf"(?m)^ {{{indent}}}{re.escape(name)}:[ \t]*(['\"]?)([A-Za-z0-9._~+:/=-]+)\1[ \t]*\r?$", document)
    occurrences = re.findall(rf"(?m)^ {{{indent}}}{re.escape(name)}:", document)
    return values[0][1] if len(values) == len(occurrences) == 1 else ""


def _yaml_section(document: str, name: str, indent: int) -> str:
    headers = re.findall(rf"(?m)^ {{{indent}}}{re.escape(name)}:", document)
    blocks = re.findall(rf"(?m)^ {{{indent}}}{re.escape(name)}:[ \t]*\r?\n((?:^ {{{indent + 1},}}[^\n]*(?:\n|$))*)", document)
    return blocks[0] if len(blocks) == len(headers) == 1 else ""


def _dsh_credentials(home: Path) -> str:
    try:
        raw = cc_switch_engine._pinned_read_bytes(home / ".dsh" / ".credentials.yaml", expected_root=home, max_bytes=_MAX_READ_BYTES)
        document = raw.decode("utf-8-sig")
    except (OSError, ValueError):
        return ""
    return document if _yaml_literal(document, "version", 0) == "1" else ""


def _zcode_go_credential(profile: Path | None, model_probe) -> tuple[bool, str]:
    if profile is None:
        return False, ""
    selection = model_probe.read_verified_zcode_selection(profile)
    if selection is None and not os.path.lexists(profile / "host-credentials-status.json"):
        # v0.3.0 local-direct profiles have no host verification status file.
        unverified = model_probe.read_zcode_provider_selection(profile)
        selection = unverified[:3] if unverified else None
    if not selection or not model_probe._OPENCODE_GO_URL.fullmatch(selection[2]):
        return False, ""
    # Read the exact deployment-selected config, and rebind this read to the
    # public verified selection before a key is sent to its pinned origin.
    data = _mapping((_safe_read_json(profile / ".zcode" / "v2" / "provider_config.json") or {}).get("config"))
    default = _mapping(data.get("defaultModelSelection"))
    rules = _mapping(data.get("providerConfigRules")).get("providerRules")
    if (default.get("providerId"), default.get("modelId")) != selection[:2] or not isinstance(rules, list):
        return False, ""
    matching = [_mapping(x.get("config")) for x in rules if isinstance(x, Mapping)
                and x.get("providerId") == selection[0] and x.get("enabled") is not False]
    if len(matching) != 1:
        return False, ""
    api = _mapping(matching[0].get("api"))
    base = api.get("baseUrl")
    if not isinstance(base, str) or base.strip().rstrip("/") != selection[2]:
        return False, ""
    access = _mapping(matching[0].get("access"))
    return True, _literal_token(access.get("apiKey")) if access.get("type") == "api-key" else ""


def _read_db_hints(cc_dir: Path) -> tuple[dict[str, Any], list[str]]:
    """Use active CC-Switch provider IDs only as plan labels; do not read their keys."""
    snapshot = cc_switch_engine.read_cc_switch_snapshot(cc_dir)
    roles: set[str] = set()
    db_path = cc_dir / "cc-switch.db"
    if db_path.is_file():
        try:
            cc_switch_engine._assert_no_reparse_ancestors(db_path)
            with cc_switch_engine._provider_database(db_path, readonly=True) as conn:
                for pid, app_type in conn.execute("SELECT id, app_type FROM providers WHERE is_current = 1"):
                    if str(pid).strip().lower() == "opencode-go":
                        role = cc_switch_engine.APP_TYPE_TO_ROLE.get(str(app_type).lower())
                        if role:
                            roles.add(role)
        except (sqlite3.Error, OSError, ValueError):
            pass
    return snapshot, [role for role in ALL_HOSTS if role in roles]


def _role_cost_meta(snapshot: Mapping[str, Any], role: str) -> dict[str, Any]:
    q = (snapshot.get("quotas") or {}).get(role)
    if not isinstance(q, Mapping):
        return {
            "todayCostUsd": 0.0,
            "monthlyCostUsd": 0.0,
            "totalCostUsd": 0.0,
            "cacheHitRatio": None,
        }
    return {
        "todayCostUsd": float(q.get("todayCostUsd") or 0.0),
        "monthlyCostUsd": float(q.get("monthlyCostUsd") or 0.0),
        "totalCostUsd": float(q.get("totalCostUsd") or 0.0),
        "cacheHitRatio": q.get("cacheHitRatio"),
    }


def _append_codex_pools(
    pools: dict[str, dict[str, Any]], cc_dir: Path, home: Path | None, cockpit: Path | None,
    cost: Mapping[str, Any], secrets: set[str], fetcher: Callable[..., Any], timeout: float,
) -> str | None:
    data = _safe_read_json(cc_dir / "codex_oauth_auth.json") or {}
    accounts = {str(aid): acct for aid, acct in _mapping(data.get("accounts")).items()
                if isinstance(acct, Mapping)}
    default = str(data.get("default_account_id") or "")
    native = _local_codex_account(home) if home is not None else None
    if native:
        aid, email = _codex_identity(native)
        matches = [
            key for key, account in accounts.items()
            if aid and aid == _codex_identity(account)[0] and (
                not email or _codex_identity(account)[1] in ("", email)
            )
        ]
        if len(matches) != 1 and email:
            matches = [key for key, account in accounts.items()
                       if email == _codex_identity(account)[1]]
        # A shared workspace ID alone cannot distinguish multiple members.
        if len(matches) == 1:
            default = matches[0]
            accounts[default] = {**accounts[default], **{k: v for k, v in native.items() if v}}
        else:
            default = "local-codex:" + aid + ":" + email
            accounts[default] = native

    ids: list[tuple[str, str]] = []
    emails: list[tuple[str, str]] = []
    binding = None
    for key, acct in accounts.items():
        _collect_secret_strings(acct, secrets)
        aid, email = _codex_identity(acct)
        if email:
            secrets.add(email)
        pid = f"chatgpt-pro-{_short_id(key)}"
        ids.extend([(key, pid), (aid, pid)] if aid and aid != key else [(key, pid)])
        if email:
            emails.append((email, pid))
        access = _literal_token(acct.get("access_token"))
        refresh = bool(_literal_token(acct.get("refresh_token")))
        windows = []
        status, label, note = "no_samples", "未登记额度查询凭据", "missing_token"
        if access:
            headers = {"Authorization": f"Bearer {access}", "Accept": "application/json", "User-Agent": "codex-cli"}
            if aid:
                headers["ChatGPT-Account-Id"] = aid
            status, label, payload, note = _fetch_json_status(
                fetcher, _ENDPOINT_CHATGPT_USAGE, headers=headers, timeout=timeout,
            )
            windows = _parse_chatgpt_usage(payload) if status == "ok" and payload is not None else []
            if status == "ok" and not windows:
                status, label = "no_samples", "暂无消费样本"
        if refresh and (not access or status == "auth_expired"):
            status, label = "refresh_pending", "凭据待 Codex CLI 续期"
        pools[pid] = {
            "id": pid, "provider": "chatgpt_pro", "title": "ChatGPT · 官方订阅",
            "account": mask_email(email) or f"codex-{_short_id(key)}",
            "status": status, "ok": status == "ok", "statusText": label,
            "subPools": windows, "sharedByRoles": [], "observedAt": time.time() if windows else None,
            "stale": status in ("network_error", "rate_limited"), "source": "chatgpt_wham_usage",
            "errorNote": note, **cost,
        }
        if native and key == default and status in ("auth_expired", "refresh_pending"):
            pools[pid]["reauthRole"] = "codex"
        if key == default:
            binding = pid

    if cockpit is None:
        return binding
    history_ids: dict[str, str] = {}
    history_emails: list[tuple[str, str]] = []
    current: list[str] = []
    history, best = _read_cockpit_codex_pools(cockpit, cost, secrets, history_ids, history_emails, current)
    live = {**_unique_account_pool_ids(ids, "id:"), **_unique_account_pool_ids(emails, "email:")}
    current_live = next((live[key] for key in current if key in live), None)
    return _merge_cockpit_accounts(
        pools, history, live, {**history_ids, **_unique_account_pool_ids(history_emails, "email:")},
        binding or best or current_live,
    )


def _append_opencode_pools(
    pools: dict[str, dict[str, Any]], bindings: dict[str, str | None],
    credentials: Mapping[str, str], secrets: set[str], fetcher: Callable[..., Any], timeout: float,
    switch_targets: Mapping[str, list[dict[str, str]]],
) -> None:
    keys: dict[str, str] = {}
    groups: dict[str, list[str]] = {}
    for role, key in credentials.items():
        # Group only by demonstrated key equivalence. A missing credential
        # can describe a plan, but provides no evidence of a shared account.
        group = hashlib.sha256(key.encode("utf-8")).hexdigest() if key else role
        if key:
            secrets.add(key)
            keys[group] = key
        groups.setdefault(group, []).append(role)
    for group, roles in groups.items():
        key = keys.get(group)
        pid = f"opencode-go-{roles[0]}"
        if len(roles) > 1 and "opencode-go-shared" not in pools:
            pid = "opencode-go-shared"
        status, label, note = "unsupported", "暂无可验证的余额数据", ""
        windows = []
        if key:
            status, label, payload, note = _fetch_json_status(
                fetcher, _ENDPOINT_OPENCODE_GO_USAGE,
                headers={"Authorization": f"Bearer {key}", "Accept": "application/json", "User-Agent": _QUOTA_USER_AGENT},
                timeout=timeout,
            )
            if note == "http_403":
                status, label = "subscription_unavailable", "当前凭据无法读取 OpenCode Go 额度"
            windows = _parse_opencode_usage(payload) if status == "ok" and payload is not None else []
            if status == "ok" and not windows:
                status, label = "no_samples", "暂无额度样本"
        pools[pid] = {
            "id": pid, "provider": "opencode_go",
            "title": "OpenCode Go · 共享订阅池" if len(roles) > 1 else "OpenCode Go",
            "status": status, "ok": status == "ok", "statusText": label, "subPools": windows,
            "sharedByRoles": list(roles), "stale": status in ("network_error", "rate_limited"),
            "source": "opencode_go", "errorNote": note,
        }
        if key and switch_targets.get(key):
            pools[pid]["switchTargets"] = switch_targets[key]
        for role in roles:
            bindings[role] = pid


def _go_switch_targets(
    cc_dir: Path, credentials: Mapping[str, str], matches_go_url: Callable[[str], Any],
) -> dict[str, list[dict[str, str]]]:
    """Associate proven Go pools with an independently approved switch format."""
    keys = {key for key in credentials.values() if key}
    db = cc_dir / "cc-switch.db"
    targets: dict[str, list[dict[str, str]]] = {}
    if not keys or not db.is_file():
        return targets
    try:
        with cc_switch_engine._provider_database(db, readonly=True) as conn:
            for app, pid, raw in conn.execute(
                """
                SELECT app_type,id,settings_config FROM providers
                WHERE app_type IN ('opencode','kimi') AND is_current=0 ORDER BY app_type,id LIMIT 100
                """,
            ):
                if not isinstance(pid, str) or not cc_switch_engine._SAFE_ID_RE.fullmatch(pid):
                    continue
                if not isinstance(raw, str) or len(raw) > _MAX_READ_BYTES:
                    continue
                try:
                    cfg = _mapping(json.loads(raw))
                except (ValueError, RecursionError):
                    continue
                if app == "opencode":
                    opts = _mapping(cfg.get("options"))
                    try:
                        cc_switch_engine._extract_opencode_model(pid, dict(cfg))
                    except ValueError:
                        continue
                    url, key = opts.get("baseURL"), _literal_token(opts.get("apiKey"))
                else:
                    opts = _mapping(cfg.get("provider"))
                    models = _mapping(cfg.get("models"))
                    if not models or any(not isinstance(model, Mapping) or model.get("provider", pid) != pid
                                         for model in models.values()):
                        continue
                    url, key = opts.get("base_url"), _literal_token(opts.get("api_key"))
                if key in keys and isinstance(url, str) and matches_go_url(url):
                    targets.setdefault(key, []).append({"role": cc_switch_engine.APP_TYPE_TO_ROLE[app], "providerId": pid})
    except (OSError, ValueError, sqlite3.Error):
        return {}
    return targets


def _parse_dsh_balance(payload: Mapping[str, Any], official: bool) -> list[dict[str, str]]:
    result = []
    if official:
        data = _mapping(_mapping(payload.get("data")).get("biz_data")) if payload.get("code") == 0 else {}
        groups = [(data.get("normal_wallets"), "balance", "充值"), (data.get("bonus_wallets"), "balance", "赠送")]
    else:
        groups = [(payload.get("balance_infos"), "total_balance", "余额")]
    for items, field, kind in groups:
        if not isinstance(items, list):
            continue
        for item in items[:10]:
            value = _mapping(item)
            amount = str(value.get(field) or "0") if value.get(field) is not None else ""
            currency = value.get("currency")
            if (isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency)
                    and re.fullmatch(r"-?\d{1,16}(?:\.\d{1,8})?", amount)):
                result.append({"currency": currency, "amount": amount, "kind": kind})
    return result


def _dsh_pool(
    service: str, info: Mapping[str, Any], credentials: str,
    secrets: set[str], fetcher: Callable[..., Any], timeout: float,
) -> dict[str, Any]:
    headers = {"Accept": "application/json"}
    key, endpoint = "", ""
    provider = "deepseek_harness"
    title, status, label = "DSH 本机用量", "unsupported", "官方未开放查询"
    if service == "deepseek_official":
        record = _yaml_section(_yaml_section(credentials, "records", 0), "deepseek-account-platform/default", 2)
        payload = _yaml_section(record, "payload", 4)
        issuer = _yaml_literal(payload, "issuer", 6)
        if _yaml_literal(record, "kind", 4) == "grant" and issuer.rstrip("/") == "https://platform.deepseek.com":
            key = _literal_token(_yaml_literal(payload, "token", 6))
        endpoint = _ENDPOINT_DSH_ACCOUNT
        title = "DeepSeek · 官方账号"
    elif service in ("deepseek_api", "kimi_for_coding"):
        reference = info.get("quotaKeyRef")
        if service == "kimi_for_coding":
            reference = reference or "KIMI_FOR_CODING_API_KEY"
            endpoint, title, provider = _ENDPOINT_KIMI_USAGE, "Kimi Coding · DSH", "kimi_official"
        else:
            reference = reference or "DEEPSEEK_API_KEY"
            endpoint, title = _ENDPOINT_DEEPSEEK_BALANCE, "DeepSeek API · 余额"
        if isinstance(reference, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", reference):
            key = _literal_token(_yaml_literal(_yaml_section(credentials, "refs", 0), reference, 2))

    windows, wallets, note = [], [], ""
    if endpoint and not key:
        status, label, note = "no_samples", "未登记额度查询凭据", "missing_token"
    if key and endpoint:
        secrets.add(key)
        if service == "deepseek_official":
            headers["x-dsh-auth-token"] = key
        else:
            headers["Authorization"] = f"Bearer {key}"
        status, label, payload, note = _fetch_json_status(fetcher, endpoint, headers=headers, timeout=timeout)
        if status == "ok" and payload is not None:
            if service == "kimi_for_coding":
                windows = _parse_kimi_usage(payload)
            else:
                wallets = _parse_dsh_balance(payload, service == "deepseek_official")
            if not windows and not wallets:
                status, label = "no_samples", "暂无额度样本"
    return {
        "id": "dsh-untracked", "provider": provider, "title": title, "account": "当前配置",
        "status": status, "ok": status == "ok", "statusText": label,
        "subPools": windows, "wallets": wallets, "sharedByRoles": [],
        "stale": status in ("network_error", "rate_limited"),
        "source": "deepseek_balance" if endpoint else "cc_switch_sqlite", "errorNote": note,
    }


def _collect_all_pools(
    cc_dir: Path,
    *,
    http_fetcher: Callable[..., Any],
    timeout: float,
    cockpit_dir: Path | None = None,
    zcode_profile_dir: Path | None = None,
    internal_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from . import kimi_renewal, model_probe

    known_secrets: set[str] = set()
    use_host_fallbacks = _is_default_cc_switch_dir(cc_dir)
    home = Path.home() if use_host_fallbacks else None
    eff_cockpit_dir = (
        Path(cockpit_dir)
        if cockpit_dir is not None
        else (home / ".cockpit_tools" if home is not None else None)
    )
    snapshot, oc_roles = _read_db_hints(cc_dir)
    pools: dict[str, dict[str, Any]] = {}
    bindings: dict[str, str | None] = {role: None for role in ALL_HOSTS}
    if zcode_profile_dir is not None:
        bindings["zcode"] = None
    native = {}
    if home is not None:
        native = {
            "opencode": model_probe._probe_opencode(home, [], False),
            "kimicode": model_probe._probe_kimicode(home, [], False),
            "dsh": model_probe._probe_dsh_headless(home) or {},
        }
        oc_roles = [role for role in oc_roles if not native.get(role, {}).get("source", "").startswith(("host_config", "dsh_headless_profile"))]

    bindings["codex"] = _append_codex_pools(
        pools, cc_dir, home, eff_cockpit_dir, _role_cost_meta(snapshot, "codex"), known_secrets, http_fetcher, timeout,
    )

    # 2. Managed Kimi Official subscription.
    kimi_data = _safe_read_json(cc_dir / "kimi_accounts.json")
    kimi_base, kimi_key = _kimi_config(home) if home is not None else ("", "")
    kimi_cost = _role_cost_meta(snapshot, "kimicode")
    kimi_accounts = dict(_mapping(_mapping(kimi_data).get("accounts")))
    kimi_service = native.get("kimicode", {}).get("quotaService", "kimi_official")
    managed = kimi_renewal.MANAGED_ACCOUNT
    native_region = None
    native_digest: str | None = None
    managed_available = False
    managed_credential_busy = False
    if home is not None:
        dismissed = _mapping(kimi_data).get("dismissed")
        is_dismissed = isinstance(dismissed, (Mapping, list)) and managed in dismissed
        managed_available = not is_dismissed
        if managed_available:
            try:
                profile = kimi_renewal.managed_profile(home)
                native_region = profile.region
                native_raw = kimi_renewal._read_credential(profile)
                if native_raw is not None:
                    native_digest = hashlib.sha256(native_raw).hexdigest()
                native_kimi = kimi_renewal._token_fields(native_raw)
            except OSError as exc:
                managed_credential_busy = getattr(exc, "winerror", None) in (32, 6800)
                native_kimi = None
                native_digest = None
            except (RuntimeError, ValueError):
                native_kimi = None
                native_digest = None
        else:
            native_kimi = None
            kimi_accounts.pop(managed, None)
        if (native_kimi and ("access_token" in native_kimi or "refresh_token" in native_kimi)
                and managed_available):
            cached = _mapping(kimi_accounts.get(managed))
            current_access = _literal_token(native_kimi.get("access_token"))
            cached_access = _literal_token(cached.get("access_token") or cached.get("token"))
            identity = ({k: cached[k] for k in ("email", "nickname", "user_id", "base_url", "baseUrl") if k in cached}
                        if current_access and current_access == cached_access else {})
            kimi_accounts[managed] = {**identity, **native_kimi}
        elif managed_available:
            kimi_accounts[managed] = {}
    if kimi_accounts:
        _collect_secret_strings(kimi_data, known_secrets)
        for aid, acct in kimi_accounts.items():
            if not isinstance(acct, Mapping):
                continue
            _collect_secret_strings(acct, known_secrets)
            pool_id = f"kimi-official-{_short_id(aid)}"
            acct_label = (
                mask_email(acct.get("email"))
                or str(acct.get("nickname") or "").strip()
                or f"kimi-{_short_id(acct.get('user_id') or aid)}"
            )
            tok = _literal_token(acct.get("access_token") or acct.get("token"))
            refresh = bool(_literal_token(acct.get("refresh_token")))
            expires = _epoch_time(acct.get("expires_at"))
            base = acct.get("base_url") or acct.get("baseUrl") or (kimi_base if aid == managed else "")
            try:
                host = urlsplit(str(base)).hostname
            except ValueError:
                host = None
            region = ((native_region if aid == managed else None)
                      or ("global" if host in ("api.kimi.ai", "kimi.ai") else "mainland-cn"))
            if aid == managed and managed_credential_busy:
                status, st_text, subpools, note = "refresh_pending", "Kimi 凭据正在更新", [], "credential_refresh_in_progress"
            elif refresh and (not tok or (expires is not None and expires <= time.time())):
                status, st_text, subpools, note = "refresh_pending", "凭据待 Kimi CLI 续期", [], "credential_refresh_pending"
            elif not tok:
                status, st_text, subpools, note = "auth_expired", "登录已过期，请重登" if acct else "尚未登录", [], "missing_token"
            else:
                headers = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
                endpoint = _ENDPOINT_KIMI_GLOBAL_USAGE if region == "global" else _ENDPOINT_KIMI_USAGE
                status, st_text, payload, note = _fetch_json_status(
                    http_fetcher, endpoint, headers=headers, timeout=timeout
                )
                if refresh and status == "auth_expired":
                    status, st_text = "refresh_pending", "凭据待 Kimi CLI 续期"
                    if note == "http_401":
                        note = "credential_rejected_401"
                subpools = _parse_kimi_usage(payload) if status == "ok" and payload is not None else []
                if status == "ok" and not subpools:
                    status, st_text = "no_samples", "暂无消费样本"
            pools[pool_id] = {
                "id": pool_id,
                "provider": "kimi_official",
                "title": "Kimi Official · 官方订阅",
                "account": acct_label,
                "status": status,
                "ok": status == "ok",
                "statusText": st_text,
                "subPools": subpools,
                "sharedByRoles": [],
                "stale": status in ("network_error", "rate_limited"),
                "source": "kimi_coding_usages",
                "errorNote": note,
                **({"note": note} if note == "credential_rejected_401" else {}),
                "reauthRegion": region,
                **kimi_cost,
            }
            if aid == managed and managed_available:
                pools[pool_id]["reauthRole"] = "kimicode"
                if isinstance(internal_meta, dict):
                    if note == "credential_rejected_401" and native_digest:
                        internal_meta["kimi_401_digest"] = native_digest
                    else:
                        internal_meta.pop("kimi_401_digest", None)
            official_current = _mapping(kimi_data).get("current_id") or _mapping(kimi_data).get("default_account_id")
            if kimi_service == "kimi_official" and (aid == official_current or (not official_current and aid == managed)):
                bindings["kimicode"] = pool_id

    # 3. Antigravity (ALL accounts in agy_accounts.json -> Cockpit SQLite fallback)
    agy_data = _safe_read_json(cc_dir / "agy_accounts.json")
    agy_cost = _role_cost_meta(snapshot, "antigravity")
    agy_ids: dict[str, str] = {}
    agy_email_ids: list[tuple[str, str]] = []
    if agy_data is not None:
        _collect_secret_strings(agy_data, known_secrets)
        accounts = agy_data.get("accounts") if isinstance(agy_data.get("accounts"), Mapping) else {}
        for aid, acct in accounts.items():
            if not isinstance(acct, Mapping):
                continue
            pool_id = f"agy-{_short_id(aid)}"
            agy_ids["id:" + str(aid).strip()] = pool_id
            cred = acct.get("credential") if isinstance(acct.get("credential"), Mapping) else {}
            account_email = acct.get("email") or cred.get("id_token_email")
            if isinstance(account_email, str) and mask_email(account_email):
                agy_email_ids.append((account_email.strip().casefold(), pool_id))
            raw_name = str(acct.get("name") or "").strip()
            masked_name = mask_email(raw_name) if "@" in raw_name else raw_name
            email_masked = (
                mask_email(acct.get("email") or cred.get("id_token_email"))
                or masked_name
                or f"agy-{_short_id(aid)}"
            )
            subpools, observed = _cached_agy_quota(acct.get("last_quota"))
            recent = bool(subpools) and _recent_cockpit_sample(observed)
            if subpools:
                status, st_text, note = "ok", "CC-Switch 近期本机样本" if recent else "CC-Switch 历史样本", ""
            elif acct.get("requires_reauth") is True:
                status, st_text, subpools, note = "auth_expired", "登录已过期，请重登", [], "requires_reauth"
            else:
                status, st_text, note = "no_samples", "暂无本机额度样本", ""
            pools[pool_id] = {
                "id": pool_id,
                "provider": "antigravity",
                "title": "Antigravity AI Pro",
                "account": email_masked,
                "status": status,
                "ok": status == "ok",
                "statusText": st_text,
                "subPools": subpools,
                "sharedByRoles": [],
                "stale": not recent,
                "observedAt": observed if subpools else None,
                "source": "cc_switch_agy_cache",
                "errorNote": note,
                **agy_cost,
            }
        selected = agy_data.get("current_id")
        if isinstance(selected, str):
            bindings["antigravity"] = agy_ids.get("id:" + selected)

    if eff_cockpit_dir is not None:
        agy_history_ids: dict[str, str] = {}
        agy_history_emails: list[tuple[str, str]] = []
        agy_current: list[str] = []
        cp_agy, cp_agy_best = _read_cockpit_antigravity_pools(
            eff_cockpit_dir, agy_cost, known_secrets, agy_history_ids, agy_history_emails, agy_current,
        )
        live_identities = {**agy_ids, **_unique_account_pool_ids(agy_email_ids, "email:")}
        current_live_pool = next((live_identities[key] for key in agy_current if key in live_identities), None)
        bindings["antigravity"] = _merge_cockpit_accounts(
            pools, cp_agy, live_identities,
            {**agy_history_ids, **_unique_account_pool_ids(agy_history_emails, "email:")},
            bindings["antigravity"] or cp_agy_best or current_live_pool,
        )

    # 4. Fixed OpenCode Go usage endpoint, grouped only after credential equivalence.
    zcode_profile = Path(zcode_profile_dir) if zcode_profile_dir else None
    go_roles = {"opencode", "dsh", "kimicode", "zcode"}
    go_keys = {role: "" for role in oc_roles if role in go_roles}
    is_go_url = model_probe._OPENCODE_GO_URL.fullmatch
    dsh_credentials = _dsh_credentials(home) if home is not None else ""
    dsh = native.get("dsh", {})
    dsh_service = dsh.get("quotaService") or ""
    if home is not None:
        if native.get("opencode", {}).get("quotaService") == "opencode_go":
            go_keys["opencode"] = _opencode_go_key(home, is_go_url)
        if is_go_url(kimi_base):
            go_keys["kimicode"] = kimi_key
        if dsh_service == "opencode_go":
            ref = dsh.get("quotaKeyRef") or "OPENCODE_GO_API_KEY"
            go_keys["dsh"] = (
                _literal_token(_yaml_literal(_yaml_section(dsh_credentials, "refs", 0), ref, 2))
                if ref == "OPENCODE_GO_API_KEY" else ""
            )
    zcode_go, zcode_key = _zcode_go_credential(zcode_profile, model_probe)
    if zcode_go:
        go_keys["zcode"] = zcode_key
    switch_targets = _go_switch_targets(cc_dir, go_keys, is_go_url)
    _append_opencode_pools(pools, bindings, go_keys, known_secrets, http_fetcher, timeout, switch_targets)

    if bindings["dsh"] is None:
        pools["dsh-untracked"] = _dsh_pool(dsh_service, dsh, dsh_credentials, known_secrets, http_fetcher, timeout)
        bindings["dsh"] = "dsh-untracked"

    pools["kimiwork-desktop"] = {
        "id": "kimiwork-desktop", "provider": "kimiwork", "title": "Kimi Work",
        "status": "unsupported", "statusText": "额度由桌面端管理", "ok": False,
        "subPools": [], "sharedByRoles": [], "stale": False, "source": "desktop_managed",
    }
    bindings["kimiwork"] = "kimiwork-desktop"

    pools["geminiweb-remote"] = {
        "id": "geminiweb-remote",
        "provider": "geminiweb",
        "title": "Gemini Web",
        "status": "unsupported",
        "statusText": "额度由 Gemini 官方页管理",
        "ok": False,
        "subPools": [],
        "sharedByRoles": [],
        "stale": False,
        "source": "remote_mcp_managed",
        "usageUrl": GEMINIWEB_USAGE_URL,
        "connectorsUrl": GEMINIWEB_CONNECTORS_URL,
    }
    bindings["geminiweb"] = "geminiweb-remote"

    if home is not None:
        placeholders = {
            "codex": ("chatgpt_pro", "ChatGPT · 官方订阅"),
            "antigravity": ("antigravity", "Antigravity AI Pro"),
        }
        if zcode_profile is not None and zcode_profile.is_dir():
            placeholders["zcode"] = ("zcode", "Z-Code · 授权连接")
        for role, (provider, title) in placeholders.items():
            if not bindings.get(role) and not any(p.get("provider") == provider for p in pools.values()):
                pid = role + "-credentials"
                pools[pid] = {"id": pid, "provider": provider, "title": title, "status": "auth_expired",
                              "statusText": "尚未连接授权", "ok": False, "subPools": [],
                              "sharedByRoles": [], "source": "local_readback", "errorNote": "missing_token"}

    # Local role usage is distinct from provider account balances and counted once.
    local_usage = {role: _role_cost_meta(snapshot, role) for role in bindings}
    cost_keys = ("todayCostUsd", "monthlyCostUsd", "totalCostUsd")
    for pool in pools.values():
        pool.update({**dict.fromkeys(cost_keys, 0.0), "cacheHitRatio": None})
    for role, pid in bindings.items():
        if pid and pid in pools:
            pool = pools[pid]
            shared = pool["sharedByRoles"]
            if role not in shared:
                shared.append(role)
            for key in cost_keys:
                pool[key] += local_usage[role][key]
            if sum(value == pid for value in bindings.values()) == 1:
                pool["cacheHitRatio"] = local_usage[role]["cacheHitRatio"]

    if home is not None:
        login_providers = {
            "chatgpt_pro": "codex", "antigravity": "antigravity",
            "deepseek_harness": "dsh", "deepseek_api": "dsh", "zcode": "zcode",
        }
        eligible = ("auth_expired", "refresh_pending", "no_samples", "subscription_unavailable")
        for pool in pools.values():
            provider = pool.get("provider")
            if provider in ("kimiwork", "geminiweb"):
                pool["reauthRole"] = provider
            elif any(pool.get(field) in eligible for field in ("status", "refreshStatus")):
                role = login_providers.get(provider)
                if provider == "opencode_go":
                    role = "zcode" if "zcode" in pool["sharedByRoles"] else "opencode"
                if role:
                    pool["reauthRole"] = role

    raw_result = {
        "schema": "teamup.quota_pools.v1",
        "syncedAt": _utc_now_iso(),
        "cache": {
            "ttlSeconds": int(CACHE_TTL_SECONDS),
            "hit": False,
            "stale": False,
        },
        "bindings": bindings,
        "pools": pools,
        "localUsage": local_usage,
    }
    return _scrub_structure(raw_result, known_secrets)


def read_quota_pools(
    cc_switch_dir: Path | str | None = None,
    *,
    cockpit_dir: Path | str | None = None,
    zcode_profile_dir: Path | str | None = None,
    force_refresh: bool = False,
    http_fetcher: Callable[..., Any] | None = None,
    now: float | None = None,
    cache_only: bool = False,
    internal_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only two-layer Role -> Binding -> QuotaPool snapshot with 60s TTL & single-flight."""
    from .kimi_renewal import POOL_ID

    base_dir = Path(cc_switch_dir) if cc_switch_dir is not None else cc_switch_engine.default_cc_switch_dir()
    cp_key = str(Path(cockpit_dir).resolve()) if cockpit_dir is not None and Path(cockpit_dir).exists() else str(cockpit_dir or "")
    zc_key = str(Path(zcode_profile_dir).resolve()) if zcode_profile_dir is not None and Path(zcode_profile_dir).exists() else str(zcode_profile_dir or "")
    base_key = str(base_dir.resolve()) if base_dir.exists() else str(base_dir)
    cache_key = f"{base_key}|{cp_key}|{zc_key}"
    revision = _kimi_credential_revision(base_dir)
    eff_now = float(now) if now is not None else time.monotonic()
    fetcher = http_fetcher if http_fetcher is not None else _default_http_fetcher

    inflight: _InflightFetch | None = None
    is_leader = False

    with _CACHE_LOCK:
        entry = _CACHE.get(cache_key)
        if entry is not None and entry["credential_revision"] != revision:
            entry = None
        if cache_only:
            if entry is None or not 0 <= eff_now - entry["ts"] < CACHE_TTL_SECONDS:
                return {}
            if isinstance(internal_meta, dict) and entry.get("kimi_401_digest"):
                internal_meta["kimi_401_digest"] = entry["kimi_401_digest"]
            return copy.deepcopy(entry["data"])
        if not force_refresh and entry is not None:
            age = eff_now - float(entry["ts"])
            if 0.0 <= age < CACHE_TTL_SECONDS:
                if isinstance(internal_meta, dict) and entry.get("kimi_401_digest"):
                    internal_meta["kimi_401_digest"] = entry["kimi_401_digest"]
                cached = copy.deepcopy(entry["data"])
                cached["cache"] = {"ttlSeconds": int(CACHE_TTL_SECONDS), "hit": True, "stale": False}
                return cached

        existing = _INFLIGHT.get(cache_key)
        if not force_refresh and existing is not None and existing.credential_revision == revision:
            if entry is not None:
                age = eff_now - float(entry["ts"])
                if 0.0 <= age < STALE_TTL_SECONDS:
                    stale_copy = copy.deepcopy(entry["data"])
                    stale_copy["cache"] = {"ttlSeconds": int(CACHE_TTL_SECONDS), "hit": True, "stale": True}
                    return stale_copy
            inflight = existing
        else:
            inflight = _InflightFetch(revision)
            _INFLIGHT[cache_key] = inflight
            is_leader = True

    if not is_leader:
        assert inflight is not None
        inflight.event.wait(timeout=MAX_TIMEOUT_SEC + 2.0)
        if inflight.result is not None:
            if isinstance(internal_meta, dict) and inflight.internal_meta.get("kimi_401_digest"):
                internal_meta["kimi_401_digest"] = inflight.internal_meta["kimi_401_digest"]
            shared_copy = copy.deepcopy(inflight.result)
            shared_copy["cache"] = {"ttlSeconds": int(CACHE_TTL_SECONDS), "hit": True, "stale": False}
            return shared_copy
        with _CACHE_LOCK:
            entry = _CACHE.get(cache_key)
            if entry is not None and entry["credential_revision"] == revision:
                fallback = copy.deepcopy(entry["data"])
                fallback["cache"] = {"ttlSeconds": int(CACHE_TTL_SECONDS), "hit": True, "stale": True}
                return fallback
        if inflight.error is not None:
            raise inflight.error
        raise RuntimeError("quota_pool_fetch_failed")

    assert inflight is not None
    result: dict[str, Any] | None = None
    collected_meta: dict[str, Any] = {}
    try:
        result = _collect_all_pools(
            base_dir,
            http_fetcher=fetcher,
            timeout=DEFAULT_TIMEOUT_SEC,
            cockpit_dir=Path(cockpit_dir) if cockpit_dir is not None else None,
            zcode_profile_dir=Path(zcode_profile_dir) if zcode_profile_dir is not None else None,
            internal_meta=collected_meta,
        )
    except BaseException as exc:
        inflight.error = exc
        raise
    finally:
        with _CACHE_LOCK:
            if result is not None:
                inflight.result = result
                inflight.internal_meta = dict(collected_meta)
            if _INFLIGHT.get(cache_key) is inflight:
                if result is not None:
                    old_pool = ((entry or {}).get("data") or {}).get("pools", {}).get(POOL_ID, {})
                    pool = result.get("pools", {}).get(POOL_ID, {})
                    previous_sample = (entry or {}).get("kimi_sample_ts")
                    sample_ts = eff_now if pool.get("status") == "ok" and pool.get("subPools") else None
                    if (pool.get("status") == "refresh_pending" and not pool.get("subPools")
                            and previous_sample is not None and 0 <= eff_now - previous_sample < STALE_TTL_SECONDS
                            and old_pool.get("subPools")):
                        pool.update(subPools=copy.deepcopy(old_pool["subPools"]), stale=True)
                        sample_ts = previous_sample
                    _CACHE[cache_key] = {
                        "ts": eff_now,
                        "data": copy.deepcopy(result),
                        "credential_revision": revision,
                        "kimi_sample_ts": sample_ts,
                        "kimi_401_digest": collected_meta.get("kimi_401_digest"),
                    }
                _INFLIGHT.pop(cache_key, None)
            inflight.event.set()
    if isinstance(internal_meta, dict) and collected_meta.get("kimi_401_digest"):
        internal_meta["kimi_401_digest"] = collected_meta["kimi_401_digest"]
    return result
