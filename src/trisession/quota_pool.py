"""Read-only decoupled Role -> Binding -> QuotaPool fetcher with strict SSRF & secret guards.

Reads ~/.cc-switch/ strictly read-only (codex_oauth_auth.json, kimi_accounts.json,
agy_accounts.json, cc-switch.db mode=ro). Never executes providers.meta.usage_script;
uses built-in allowlisted HTTPS connectors only.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import closing
import copy
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import math
from pathlib import Path
import re
import socket
import sqlite3
import threading
import time
from typing import Any
import urllib.error
from urllib.parse import urljoin, urlsplit
import urllib.request

from . import cc_switch_engine
from .ops_engine import ALL_HOSTS, _redact_text

_SITE_OPENCODE_GO_RE = re.compile(r"^https://opencode\.ai/zen/go(?:/v1)?/?$", re.IGNORECASE)

CACHE_TTL_SECONDS = 60.0
STALE_TTL_SECONDS = 300.0
DEFAULT_TIMEOUT_SEC = 5.0
MAX_TIMEOUT_SEC = 5.0
_MAX_READ_BYTES = 1024 * 1024
_MAX_REDIRECTS = 3

ALLOWED_HTTPS_HOSTS: frozenset[str] = frozenset({
    "chatgpt.com",
    "api.openai.com",
    "kimi.com",
    "api.kimi.com",
    "code.kimi.com",
    "cloudcode-pa.googleapis.com",
    "daily-cloudcode-pa.googleapis.com",
    "opencode.ai",
    "api.opencode.ai",
})

_ENDPOINT_CHATGPT_USAGE = "https://chatgpt.com/backend-api/wham/usage"
_ENDPOINT_KIMI_USAGE = "https://api.kimi.com/coding/v1/usages"
_ENDPOINT_AGY_MODELS = "https://cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels"
_ENDPOINT_OPENCODE_GO_USAGE = "https://opencode.ai/zen/go/v1/usage"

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
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: dict[str, Any] | None = None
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
        ip_obj.is_private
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
    except ValueError as exc:
        raise SSRFBlockedError("ssrf_blocked") from exc
    if parsed.scheme.lower() != "https":
        raise SSRFBlockedError("ssrf_blocked")
    if parsed.username or parsed.password or not parsed.hostname:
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


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").rstrip(".").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def _strip_sensitive_headers(req: urllib.request.Request) -> None:
    for hdr_map in (req.headers, getattr(req, "unredirected_hdrs", {})):
        if not isinstance(hdr_map, dict):
            continue
        for k in list(hdr_map.keys()):
            if str(k).lower() in ("authorization", "cookie", "x-api-key"):
                hdr_map.pop(k, None)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Abort cross-origin or non-allowlisted redirects and strip auth headers."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urljoin(req.full_url, str(newurl or ""))
        try:
            validated = validate_quota_url(target)
        except SSRFBlockedError:
            _strip_sensitive_headers(req)
            raise
        if _origin_tuple(req.full_url) != _origin_tuple(validated):
            _strip_sensitive_headers(req)
            raise SSRFBlockedError("ssrf_blocked")
        next_req = super().redirect_request(req, fp, code, msg, headers, validated)
        if next_req is not None and _origin_tuple(req.full_url) != _origin_tuple(next_req.full_url):
            _strip_sensitive_headers(next_req)
            raise SSRFBlockedError("ssrf_blocked")
        return next_req


def _verify_dns_public(url: str) -> None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".").lower()
    port = parsed.port or 443
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return
    for info in infos:
        addr = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            continue
        if _is_forbidden_ip(ip_obj):
            raise SSRFBlockedError("ssrf_blocked")


def _default_http_fetcher(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> tuple[int, dict[str, str], bytes]:
    validated_url = validate_quota_url(url)
    _verify_dns_public(validated_url)
    eff_timeout = min(max(0.1, float(timeout)), MAX_TIMEOUT_SEC)
    req = urllib.request.Request(
        validated_url,
        data=body,
        headers=dict(headers or {}),
        method=method.upper(),
    )
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    with closing(opener.open(req, timeout=eff_timeout)) as resp:
        raw = resp.read(_MAX_READ_BYTES)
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
        raw = cc_switch_engine._pinned_read_bytes(path, expected_root=path.parent)
        parsed = json.loads(raw.decode("utf-8"))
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


def _fmt_reset_epoch(ts_val: object) -> str:
    if isinstance(ts_val, str):
        text = ts_val.strip()
        if not text:
            return ""
        try:
            ts_val = float(text)
        except ValueError:
            return _fmt_reset_iso(text)
    if isinstance(ts_val, bool) or not isinstance(ts_val, (int, float)):
        return ""
    val = float(ts_val)
    if not math.isfinite(val) or val <= 0:
        return ""
    sec = val / 1000.0 if val > 1e11 else val
    return _fmt_reset_seconds(max(0.0, sec - time.time()))


def _is_default_cc_switch_dir(cc_dir: Path) -> bool:
    try:
        return cc_dir.resolve() == cc_switch_engine.default_cc_switch_dir().resolve()
    except OSError:
        return False


def _read_cockpit_summaries(db_path: Path, known_secrets: set[str]) -> dict[str, dict[str, str]]:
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
                masked = mask_email(email) or (str(name or "").strip() if "@" not in str(name or "") else mask_email(name))
                out[aid_s] = {
                    "account": masked or aid_s[:10],
                    "planType": str(plan_type or "").strip(),
                }
    except (sqlite3.Error, OSError, PermissionError, ValueError):
        pass
    return out


def _read_cockpit_antigravity_pools(
    cockpit_dir: Path,
    agy_cost: Mapping[str, Any],
    known_secrets: set[str],
) -> tuple[dict[str, dict[str, Any]], str | None]:
    obs_db = cockpit_dir / "platform-quota-history-v1.sqlite"
    if not obs_db.is_file():
        return {}, None
    summaries = _read_cockpit_summaries(cockpit_dir / "antigravity_accounts.sqlite", known_secrets)
    by_acct: dict[str, dict[str, tuple[str, int, Any, int]]] = {}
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
            for aid, metric, label, remaining, reset_at, observed_at in rows:
                aid_s = str(aid or "").strip()
                met_s = str(metric or "").strip()
                if not aid_s or not met_s or isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
                    continue
                obs_num = int(observed_at or 0)
                if isinstance(aid, str) and "@" in aid:
                    known_secrets.add(aid)
                by_acct.setdefault(aid_s, {})[met_s] = (str(label or met_s), int(remaining), reset_at, obs_num)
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
    best_pid: str | None = None
    best_score = -1.0

    for aid, metrics in by_acct.items():
        subpools: list[dict[str, Any]] = []
        for m_key, zh_label in primary_metrics:
            if m_key in metrics:
                _lbl, rem, rst, _obs = metrics[m_key]
                subpools.append(_subpool(zh_label, float(rem), _fmt_reset_epoch(rst)))
        if not subpools:
            preferred = ("claude-opus-5-5-high", "claude-sonnet-5-5-high", "gemini-4-neon-high", "gemini-4-carbon-high")
            picked_keys = [k for k in preferred if k in metrics]
            if not picked_keys:
                picked_keys = [k for k in sorted(metrics) if k not in skip_metrics][:4]
            for m_key in picked_keys:
                lbl, rem, rst, _obs = metrics[m_key]
                subpools.append(_subpool(lbl, float(rem), _fmt_reset_epoch(rst)))
        if not subpools:
            continue
        meta = summaries.get(aid) or {}
        acct_label = meta.get("account") or mask_email(aid) or f"agy-{_short_id(aid)}"
        pid = f"agy-cockpit-{_short_id(aid)}"
        pools[pid] = {
            "id": pid,
            "provider": "antigravity",
            "title": "Antigravity AI Pro",
            "account": acct_label,
            "status": "ok",
            "ok": True,
            "statusText": "正常 · Cockpit 同步",
            "subPools": subpools,
            "sharedByRoles": [],
            "stale": False,
            "source": "cockpit_tools_sqlite",
            "errorNote": "",
            **agy_cost,
        }
        avg_rem = sum(float(sp["pct"] or 0.0) for sp in subpools) / len(subpools)
        if avg_rem > best_score:
            best_score = avg_rem
            best_pid = pid
    return pools, best_pid


def _read_cockpit_codex_pools(
    cockpit_dir: Path,
    codex_cost: Mapping[str, Any],
    known_secrets: set[str],
) -> tuple[dict[str, dict[str, Any]], str | None]:
    samples_db = cockpit_dir / "codex-quota-history-v1.sqlite"
    if not samples_db.is_file():
        return {}, None
    summaries = _read_cockpit_summaries(cockpit_dir / "codex_accounts.sqlite", known_secrets)
    pools: dict[str, dict[str, Any]] = {}
    best_pid: str | None = None
    best_score = -1.0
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
            for aid, short_rem, weekly_rem, _obs in rows:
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
                pools[pid] = {
                    "id": pid,
                    "provider": "chatgpt_pro",
                    "title": "ChatGPT Pro · 官方订阅",
                    "account": acct_label,
                    "status": "ok",
                    "ok": True,
                    "statusText": "正常 · Cockpit 同步",
                    "subPools": subpools,
                    "sharedByRoles": [],
                    "stale": False,
                    "source": "cockpit_tools_sqlite",
                    "errorNote": "",
                    **codex_cost,
                }
                avg_rem = sum(float(sp["pct"] or 0.0) for sp in subpools) / len(subpools)
                if avg_rem > best_score:
                    best_score = avg_rem
                    best_pid = pid
    except (sqlite3.Error, OSError, PermissionError, ValueError):
        return {}, None
    return pools, best_pid


def _zcode_opencode_go_info(zcode_profile_dir: Path | None, known_secrets: set[str]) -> tuple[bool, str]:
    if zcode_profile_dir is None:
        return False, ""
    cfg_path = zcode_profile_dir / ".zcode" / "v2" / "provider_config.json"
    data = _safe_read_json(cfg_path)
    if isinstance(data, Mapping):
        _collect_secret_strings(data, known_secrets)
        cfg = data.get("config") if isinstance(data.get("config"), Mapping) else {}
        pcr = cfg.get("providerConfigRules") if isinstance(cfg.get("providerConfigRules"), Mapping) else {}
        rules = pcr.get("providerRules")
        if isinstance(rules, list):
            for rule in rules:
                if not isinstance(rule, Mapping) or rule.get("enabled") is False:
                    continue
                rcfg = rule.get("config") if isinstance(rule.get("config"), Mapping) else {}
                api = rcfg.get("api") if isinstance(rcfg.get("api"), Mapping) else {}
                access = rcfg.get("access") if isinstance(rcfg.get("access"), Mapping) else {}
                url = str(api.get("baseUrl") or "").strip()
                pid = str(rule.get("providerId") or "").strip().lower()
                if _SITE_OPENCODE_GO_RE.fullmatch(url) or "opencode-go" in pid:
                    key = str(access.get("apiKey") or "").strip()
                    if key:
                        known_secrets.add(key)
                    return True, key
    status_data = _safe_read_json(zcode_profile_dir / "host-credentials-status.json")
    if isinstance(status_data, Mapping) and status_data.get("configured"):
        url = str(status_data.get("baseUrl") or "").strip()
        pid = str(status_data.get("providerId") or "").strip().lower()
        if _SITE_OPENCODE_GO_RE.fullmatch(url) or "opencode-go" in pid:
            return True, ""
    return False, ""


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
    if status_code >= 400:
        return "network_error", "配额查询失败", None, f"http_{status_code}"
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
        primary = rl.get("primary_window")
        secondary = rl.get("secondary_window")
        if isinstance(primary, Mapping) and primary.get("used_percent") is not None:
            used = _clamp_pct(primary.get("used_percent"))
            if used is not None:
                subpools.append(_subpool("5 小时额度", 100.0 - used, _fmt_reset_seconds(primary.get("reset_after_seconds"))))
        if isinstance(secondary, Mapping) and secondary.get("used_percent") is not None:
            used = _clamp_pct(secondary.get("used_percent"))
            if used is not None:
                subpools.append(_subpool("每周额度", 100.0 - used, _fmt_reset_seconds(secondary.get("reset_after_seconds"))))
    if not subpools and isinstance(payload.get("subPools"), list):
        for item in payload["subPools"]:
            if isinstance(item, Mapping) and item.get("name"):
                subpools.append(_subpool(str(item["name"]), _clamp_pct(item.get("pct")), str(item.get("reset") or "")))
    return subpools


def _parse_kimi_usage(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    subpools: list[dict[str, Any]] = []
    limits = payload.get("limits")
    if isinstance(limits, list):
        for lim in limits:
            if not isinstance(lim, Mapping):
                continue
            detail = lim.get("detail") if isinstance(lim.get("detail"), Mapping) else lim
            window = lim.get("window") if isinstance(lim.get("window"), Mapping) else {}
            limit_v = detail.get("limit")
            rem_v = detail.get("remaining")
            used_v = detail.get("used")
            pct = None
            if isinstance(limit_v, (int, float)) and not isinstance(limit_v, bool) and limit_v > 0:
                if isinstance(rem_v, (int, float)) and not isinstance(rem_v, bool):
                    pct = (float(rem_v) / float(limit_v)) * 100.0
                elif isinstance(used_v, (int, float)) and not isinstance(used_v, bool):
                    pct = (1.0 - float(used_v) / float(limit_v)) * 100.0
            if pct is None:
                continue
            dur = window.get("duration")
            label = "5 小时额度" if dur == 300 or str(window.get("label") or "").startswith("5") else "窗口额度"
            subpools.append(_subpool(label, pct, _fmt_reset_iso(detail.get("resetTime"))))

    usage = payload.get("usage")
    if isinstance(usage, Mapping):
        limit_v = usage.get("limit")
        rem_v = usage.get("remaining")
        used_v = usage.get("used")
        pct = None
        if isinstance(limit_v, (int, float)) and not isinstance(limit_v, bool) and limit_v > 0:
            if isinstance(rem_v, (int, float)) and not isinstance(rem_v, bool):
                pct = (float(rem_v) / float(limit_v)) * 100.0
            elif isinstance(used_v, (int, float)) and not isinstance(used_v, bool):
                pct = (1.0 - float(used_v) / float(limit_v)) * 100.0
        if pct is not None:
            subpools.append(_subpool("每周额度", pct, _fmt_reset_iso(usage.get("resetTime"))))
    return subpools


def _parse_agy_usage(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    if isinstance(payload.get("subPools"), list):
        by_name = {
            str(item.get("name")): item
            for item in payload["subPools"]
            if isinstance(item, Mapping) and item.get("name")
        }
        expected = ("Gemini 5 小时", "Gemini 每周", "Claude/GPT 5 小时", "Claude/GPT 每周")
        if any(name in by_name for name in expected):
            out = []
            for name in expected:
                item = by_name.get(name) or {}
                out.append(_subpool(name, _clamp_pct(item.get("pct")), str(item.get("reset") or "")))
            return out

    models = payload.get("models")
    if not isinstance(models, Mapping):
        return []
    gem_fracs: list[tuple[float, str]] = []
    claude_fracs: list[tuple[float, str]] = []
    for m_name, m_info in models.items():
        if not isinstance(m_info, Mapping):
            continue
        qi = m_info.get("quotaInfo")
        if not isinstance(qi, Mapping):
            continue
        frac = qi.get("remainingFraction")
        if isinstance(frac, bool) or not isinstance(frac, (int, float)) or not math.isfinite(float(frac)):
            continue
        pct = max(0.0, min(100.0, float(frac) * 100.0))
        reset = _fmt_reset_iso(qi.get("resetTime"))
        low = str(m_name).lower()
        if "gemini" in low:
            gem_fracs.append((pct, reset))
        elif "claude" in low or "gpt" in low:
            claude_fracs.append((pct, reset))

    if not gem_fracs and not claude_fracs:
        return []

    def _pick(items: list[tuple[float, str]]) -> tuple[float | None, str]:
        if not items:
            return None, ""
        best_pct, best_reset = min(items, key=lambda x: x[0])
        return best_pct, best_reset

    g_pct, g_reset = _pick(gem_fracs)
    c_pct, c_reset = _pick(claude_fracs)
    return [
        _subpool("Gemini 5 小时", g_pct, g_reset),
        _subpool("Gemini 每周", g_pct, g_reset),
        _subpool("Claude/GPT 5 小时", c_pct, c_reset),
        _subpool("Claude/GPT 每周", c_pct, c_reset),
    ]


def _parse_opencode_go_usage(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    if isinstance(payload.get("subPools"), list):
        out = [
            _subpool(str(item.get("name") or "月度额度"), _clamp_pct(item.get("pct")), str(item.get("reset") or ""))
            for item in payload["subPools"]
            if isinstance(item, Mapping) and item.get("pct") is not None
        ]
        if out:
            return out
    rem_pct = _clamp_pct(payload.get("remainingPercent"))
    if rem_pct is not None:
        return [_subpool("月度额度", rem_pct, "多模型共用")]
    used_pct = _clamp_pct(payload.get("usedPercent"))
    if used_pct is not None:
        return [_subpool("月度额度", 100.0 - used_pct, "多模型共用")]
    for key in ("monthly", "usage"):
        block = payload.get(key)
        if isinstance(block, Mapping):
            lim = block.get("limit")
            rem = block.get("remaining")
            used = block.get("used")
            if isinstance(lim, (int, float)) and not isinstance(lim, bool) and lim > 0:
                if isinstance(rem, (int, float)) and not isinstance(rem, bool):
                    return [_subpool("月度额度", (float(rem) / float(lim)) * 100.0, "多模型共用")]
                if isinstance(used, (int, float)) and not isinstance(used, bool):
                    return [_subpool("月度额度", (1.0 - float(used) / float(lim)) * 100.0, "多模型共用")]
    return []


def _read_db_hints(cc_dir: Path, known_secrets: set[str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read cc-switch.db usage stats and provider classification hints strictly read-only.

    CRITICAL: providers.meta.usage_script is NEVER executed; only non-code hint fields
    (templateType, codingPlanProvider) are inspected to classify provider plans.
    """
    snapshot = cc_switch_engine.read_cc_switch_snapshot(cc_dir)
    opencode_go_roles: list[str] = []
    opencode_go_secret: str = ""
    db_path = cc_dir / "cc-switch.db"
    if db_path.is_file():
        try:
            cc_switch_engine._assert_no_reparse_ancestors(db_path)
            with cc_switch_engine._provider_database(db_path, readonly=True) as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                if "providers" in tables:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(providers)").fetchall()}
                    meta_col = "meta" if "meta" in cols else "''"
                    rows = conn.execute(
                        f"SELECT id, app_type, name, settings_config, {meta_col}, is_current FROM providers"
                    ).fetchall()
                    for pid, app_type, name, cfg_raw, meta_raw, _is_cur in rows:
                        meta: dict[str, Any] = {}
                        if isinstance(meta_raw, str) and meta_raw.strip():
                            try:
                                parsed_m = json.loads(meta_raw)
                                if isinstance(parsed_m, dict):
                                    meta = parsed_m
                            except ValueError:
                                pass
                        # Inspect metadata hints ONLY; never read/eval/exec usage_script.code.
                        us = meta.get("usage_script") if isinstance(meta.get("usage_script"), Mapping) else {}
                        coding_plan = str(us.get("codingPlanProvider") or "").strip().lower()
                        is_opencode_go = (
                            coding_plan == "opencode_go"
                            or "opencode go" in str(name or "").lower()
                            or str(pid or "").lower() in ("opencode", "opencode-go")
                        )
                        if is_opencode_go:
                            role = cc_switch_engine.APP_TYPE_TO_ROLE.get(str(app_type or "").lower())
                            if role and role not in opencode_go_roles:
                                opencode_go_roles.append(role)
                            if isinstance(cfg_raw, str) and cfg_raw.strip():
                                try:
                                    cfg_obj = json.loads(cfg_raw)
                                    _collect_secret_strings(cfg_obj, known_secrets)
                                    if isinstance(cfg_obj, Mapping) and not opencode_go_secret:
                                        opts = cfg_obj.get("options") if isinstance(cfg_obj.get("options"), Mapping) else {}
                                        env = cfg_obj.get("env") if isinstance(cfg_obj.get("env"), Mapping) else {}
                                        auth = cfg_obj.get("auth") if isinstance(cfg_obj.get("auth"), Mapping) else {}
                                        cand = (
                                            opts.get("apiKey")
                                            or env.get("OPENAI_API_KEY")
                                            or env.get("ANTHROPIC_AUTH_TOKEN")
                                            or env.get("ANTHROPIC_API_KEY")
                                            or auth.get("OPENAI_API_KEY")
                                            or cfg_obj.get("apiKey")
                                        )
                                        if isinstance(cand, str) and cand.strip():
                                            opencode_go_secret = cand.strip()
                                            known_secrets.add(opencode_go_secret)
                                except ValueError:
                                    pass
        except (sqlite3.Error, OSError, PermissionError, ValueError):
            pass

    ordered_roles = [r for r in ALL_HOSTS if r in opencode_go_roles]
    return snapshot, [{"roles": ordered_roles, "hasSecret": bool(opencode_go_secret), "secret": opencode_go_secret}]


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


def _collect_all_pools(
    cc_dir: Path,
    *,
    http_fetcher: Callable[..., Any],
    timeout: float,
    cockpit_dir: Path | None = None,
    zcode_profile_dir: Path | None = None,
) -> dict[str, Any]:
    known_secrets: set[str] = set()
    use_host_fallbacks = _is_default_cc_switch_dir(cc_dir)
    eff_cockpit_dir = (
        Path(cockpit_dir)
        if cockpit_dir is not None
        else (Path.home() / ".cockpit_tools" if use_host_fallbacks else None)
    )
    snapshot, oc_hints = _read_db_hints(cc_dir, known_secrets)
    pools: dict[str, dict[str, Any]] = {}
    bindings: dict[str, str | None] = {role: None for role in ALL_HOSTS}

    # 1. ChatGPT Pro (codex_oauth_auth.json -> ~/.codex/auth.json fallback -> Cockpit SQLite fallback)
    codex_data = _safe_read_json(cc_dir / "codex_oauth_auth.json")
    codex_cost = _role_cost_meta(snapshot, "codex")
    if codex_data is not None:
        _collect_secret_strings(codex_data, known_secrets)
        accounts = codex_data.get("accounts") if isinstance(codex_data.get("accounts"), Mapping) else {}
        default_aid = str(codex_data.get("default_account_id") or "")
        for aid, acct in accounts.items():
            if not isinstance(acct, Mapping):
                continue
            pool_id = f"chatgpt-pro-{_short_id(aid)}"
            email_masked = mask_email(acct.get("email")) or f"codex-{_short_id(aid)}"
            tok = acct.get("access_token") or acct.get("id_token") or acct.get("refresh_token")
            if not isinstance(tok, str) or not tok.strip():
                status, st_text, subpools, note = "auth_expired", "登录已过期，请重登", [], "missing_token"
            else:
                headers = {"Authorization": f"Bearer {tok.strip()}", "Accept": "application/json"}
                acct_id = acct.get("chatgpt_account_id") or acct.get("account_id")
                if isinstance(acct_id, str) and acct_id.strip():
                    headers["ChatGPT-Account-Id"] = acct_id.strip()
                status, st_text, payload, note = _fetch_json_status(
                    http_fetcher, _ENDPOINT_CHATGPT_USAGE, headers=headers, timeout=timeout
                )
                subpools = _parse_chatgpt_usage(payload) if status == "ok" and payload is not None else []
                if status == "ok" and not subpools:
                    status, st_text = "no_samples", "暂无消费样本"
            pools[pool_id] = {
                "id": pool_id,
                "provider": "chatgpt_pro",
                "title": "ChatGPT Pro · 官方订阅",
                "account": email_masked,
                "status": status,
                "ok": status == "ok",
                "statusText": st_text,
                "subPools": subpools,
                "sharedByRoles": [],
                "stale": status in ("network_error", "rate_limited"),
                "source": "chatgpt_wham_usage",
                "errorNote": note,
                **codex_cost,
            }
            if bindings["codex"] is None or str(aid) == default_aid:
                bindings["codex"] = pool_id

    if (bindings["codex"] is None or not pools[bindings["codex"]]["ok"]) and use_host_fallbacks:
        codex_native = _safe_read_json(Path.home() / ".codex" / "auth.json")
        if codex_native is not None:
            _collect_secret_strings(codex_native, known_secrets)
            toks = codex_native.get("tokens") if isinstance(codex_native.get("tokens"), Mapping) else {}
            native_tok = toks.get("access_token") or codex_native.get("OPENAI_API_KEY")
            if isinstance(native_tok, str) and native_tok.strip():
                headers = {"Authorization": f"Bearer {native_tok.strip()}", "Accept": "application/json"}
                acct_id = toks.get("account_id")
                if isinstance(acct_id, str) and acct_id.strip():
                    headers["ChatGPT-Account-Id"] = acct_id.strip()
                status, st_text, payload, note = _fetch_json_status(
                    http_fetcher, _ENDPOINT_CHATGPT_USAGE, headers=headers, timeout=timeout
                )
                subpools = _parse_chatgpt_usage(payload) if status == "ok" and payload is not None else []
                if status == "ok" and subpools:
                    for expired_pid in [k for k, v in list(pools.items()) if v.get("provider") == "chatgpt_pro" and not v.get("ok")]:
                        pools.pop(expired_pid, None)
                    pid = "chatgpt-pro-native"
                    pools[pid] = {
                        "id": pid,
                        "provider": "chatgpt_pro",
                        "title": "ChatGPT Pro · 官方订阅",
                        "account": "本机 Codex 登录",
                        "status": "ok",
                        "ok": True,
                        "statusText": "正常",
                        "subPools": subpools,
                        "sharedByRoles": [],
                        "stale": False,
                        "source": "chatgpt_wham_usage",
                        "errorNote": "",
                        **codex_cost,
                    }
                    bindings["codex"] = pid

    if (bindings["codex"] is None or not pools[bindings["codex"]]["ok"]) and eff_cockpit_dir is not None:
        cp_codex, cp_codex_best = _read_cockpit_codex_pools(eff_cockpit_dir, codex_cost, known_secrets)
        if cp_codex:
            for expired_pid in [k for k, v in list(pools.items()) if v.get("provider") == "chatgpt_pro" and not v.get("ok")]:
                pools.pop(expired_pid, None)
            pools.update(cp_codex)
            bindings["codex"] = cp_codex_best

    # 2. Kimi Official (kimi_accounts.json -> ~/.kimi-code/credentials/kimi-code.json fallback)
    kimi_data = _safe_read_json(cc_dir / "kimi_accounts.json")
    kimi_cost = _role_cost_meta(snapshot, "kimicode")
    if kimi_data is not None:
        _collect_secret_strings(kimi_data, known_secrets)
        accounts = kimi_data.get("accounts") if isinstance(kimi_data.get("accounts"), Mapping) else {}
        for aid, acct in accounts.items():
            if not isinstance(acct, Mapping):
                continue
            pool_id = f"kimi-official-{_short_id(aid)}"
            acct_label = (
                mask_email(acct.get("email"))
                or str(acct.get("nickname") or "").strip()
                or f"kimi-{_short_id(acct.get('user_id') or aid)}"
            )
            tok = acct.get("token") or acct.get("access_token")
            if not isinstance(tok, str) or not tok.strip():
                status, st_text, subpools, note = "auth_expired", "登录已过期，请重登", [], "missing_token"
            else:
                headers = {"Authorization": f"Bearer {tok.strip()}", "Accept": "application/json"}
                status, st_text, payload, note = _fetch_json_status(
                    http_fetcher, _ENDPOINT_KIMI_USAGE, headers=headers, timeout=timeout
                )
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
                **kimi_cost,
            }
            if bindings["kimicode"] is None:
                bindings["kimicode"] = pool_id

    if (bindings["kimicode"] is None or not pools[bindings["kimicode"]]["ok"]) and use_host_fallbacks:
        kc_cred = _safe_read_json(Path.home() / ".kimi-code" / "credentials" / "kimi-code.json")
        if kc_cred is not None:
            _collect_secret_strings(kc_cred, known_secrets)
            ktok = kc_cred.get("access_token") or kc_cred.get("token")
            if isinstance(ktok, str) and ktok.strip():
                headers = {"Authorization": f"Bearer {ktok.strip()}", "Accept": "application/json"}
                status, st_text, payload, note = _fetch_json_status(
                    http_fetcher, _ENDPOINT_KIMI_USAGE, headers=headers, timeout=timeout
                )
                subpools = _parse_kimi_usage(payload) if status == "ok" and payload is not None else []
                if status == "ok" and subpools:
                    for expired_pid in [k for k, v in list(pools.items()) if v.get("provider") == "kimi_official" and not v.get("ok")]:
                        pools.pop(expired_pid, None)
                    pid = "kimi-official-native"
                    pools[pid] = {
                        "id": pid,
                        "provider": "kimi_official",
                        "title": "Kimi Official · 官方订阅",
                        "account": "本机 Kimi Code 登录",
                        "status": "ok",
                        "ok": True,
                        "statusText": "正常",
                        "subPools": subpools,
                        "sharedByRoles": [],
                        "stale": False,
                        "source": "kimi_coding_usages",
                        "errorNote": "",
                        **kimi_cost,
                    }
                    bindings["kimicode"] = pid

    # 3. Antigravity (ALL accounts in agy_accounts.json -> Cockpit SQLite fallback)
    agy_data = _safe_read_json(cc_dir / "agy_accounts.json")
    agy_cost = _role_cost_meta(snapshot, "antigravity")
    if agy_data is not None:
        _collect_secret_strings(agy_data, known_secrets)
        accounts = agy_data.get("accounts") if isinstance(agy_data.get("accounts"), Mapping) else {}
        for aid, acct in accounts.items():
            if not isinstance(acct, Mapping):
                continue
            pool_id = f"agy-{_short_id(aid)}"
            cred = acct.get("credential") if isinstance(acct.get("credential"), Mapping) else {}
            raw_name = str(acct.get("name") or "").strip()
            masked_name = mask_email(raw_name) if "@" in raw_name else raw_name
            email_masked = (
                mask_email(acct.get("email") or cred.get("id_token_email"))
                or masked_name
                or f"agy-{_short_id(aid)}"
            )
            tok = cred.get("token") or cred.get("access_token") or acct.get("token")
            if bool(acct.get("requires_reauth")) or not isinstance(tok, str) or not tok.strip():
                status, st_text, subpools, note = "auth_expired", "登录已过期，请重登", [], "requires_reauth"
            else:
                headers = {
                    "Authorization": f"Bearer {tok.strip()}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                }
                status, st_text, payload, note = _fetch_json_status(
                    http_fetcher,
                    _ENDPOINT_AGY_MODELS,
                    method="POST",
                    headers=headers,
                    body=b"{}",
                    timeout=timeout,
                )
                subpools = _parse_agy_usage(payload) if status == "ok" and payload is not None else []
                if status == "ok" and not subpools:
                    status, st_text = "no_samples", "暂无消费样本"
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
                "stale": status in ("network_error", "rate_limited"),
                "source": "cloudcode_pa",
                "errorNote": note,
                **agy_cost,
            }
            if bindings["antigravity"] is None or (status == "ok" and not pools[bindings["antigravity"]]["ok"]):
                bindings["antigravity"] = pool_id

    if (bindings["antigravity"] is None or not pools[bindings["antigravity"]]["ok"]) and eff_cockpit_dir is not None:
        cp_agy, cp_agy_best = _read_cockpit_antigravity_pools(eff_cockpit_dir, agy_cost, known_secrets)
        if cp_agy:
            for expired_pid in [k for k, v in list(pools.items()) if v.get("provider") == "antigravity" and not v.get("ok")]:
                pools.pop(expired_pid, None)
            pools.update(cp_agy)
            bindings["antigravity"] = cp_agy_best

    # 4. OpenCode Go (shared pool across configured roles + optional Z-Code)
    oc_hint = oc_hints[0] if oc_hints else {"roles": [], "hasSecret": False, "secret": ""}
    oc_roles = list(oc_hint["roles"])
    opencode_active = ("opencode" in oc_roles) or ("opencode" in (snapshot.get("quotas") or {}))
    if opencode_active and "opencode" not in oc_roles:
        oc_roles.append("opencode")
    zcode_oc_go, zcode_oc_secret = _zcode_opencode_go_info(
        Path(zcode_profile_dir) if zcode_profile_dir else None, known_secrets
    )
    if zcode_oc_go and "zcode" not in oc_roles:
        oc_roles.append("zcode")
    if oc_roles:
        oc_cost = _role_cost_meta(snapshot, "opencode")
        secret = str(oc_hint.get("secret") or "") or zcode_oc_secret
        if not secret:
            status, st_text, subpools, note = "auth_expired", "登录已过期，请重登", [], "missing_token"
        else:
            headers = {"Authorization": f"Bearer {secret}", "Accept": "application/json"}
            status, st_text, payload, note = _fetch_json_status(
                http_fetcher, _ENDPOINT_OPENCODE_GO_USAGE, headers=headers, timeout=timeout
            )
            subpools = _parse_opencode_go_usage(payload) if status == "ok" and payload is not None else []
            if status == "ok" and not subpools:
                status, st_text = "no_samples", "暂无消费样本"
            elif status == "auth_expired" and note == "http_403":
                status, st_text = "unsupported", "官方未开放 API Key 查余额 · 推理可用"
        pools["opencode-go-shared"] = {
            "id": "opencode-go-shared",
            "provider": "opencode_go",
            "title": "OpenCode Go · 共用套餐",
            "account": "Token Plan",
            "status": status,
            "ok": status == "ok",
            "statusText": st_text,
            "subPools": subpools,
            "sharedByRoles": oc_roles,
            "stale": status in ("network_error", "rate_limited"),
            "source": "opencode_go",
            "errorNote": note,
            **oc_cost,
        }
        if opencode_active:
            bindings["opencode"] = "opencode-go-shared"
        if zcode_oc_go:
            bindings["zcode"] = "opencode-go-shared"

    # 5. DeepSeek Harness (official quota API unsupported; preserve local cost & cache hit)
    dsh_cost = _role_cost_meta(snapshot, "dsh")
    pools["dsh-untracked"] = {
        "id": "dsh-untracked",
        "provider": "deepseek_harness",
        "title": "DeepSeek 账号",
        "account": "桌面与网页共用",
        "status": "unsupported",
        "ok": False,
        "statusText": "官方未开放查询",
        "subPools": [],
        "sharedByRoles": [],
        "stale": False,
        "source": "cc_switch_sqlite",
        "errorNote": "",
        **dsh_cost,
    }
    bindings["dsh"] = "dsh-untracked"

    # Annotate sharedByRoles with currently bound roles as well.
    for role, pid in bindings.items():
        if pid and pid in pools:
            shared = pools[pid]["sharedByRoles"]
            if role not in shared:
                shared.append(role)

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
) -> dict[str, Any]:
    """Read-only two-layer Role -> Binding -> QuotaPool snapshot with 60s TTL & single-flight."""
    base_dir = Path(cc_switch_dir) if cc_switch_dir is not None else cc_switch_engine.default_cc_switch_dir()
    cp_key = str(Path(cockpit_dir).resolve()) if cockpit_dir is not None and Path(cockpit_dir).exists() else str(cockpit_dir or "")
    zc_key = str(Path(zcode_profile_dir).resolve()) if zcode_profile_dir is not None and Path(zcode_profile_dir).exists() else str(zcode_profile_dir or "")
    base_key = str(base_dir.resolve()) if base_dir.exists() else str(base_dir)
    cache_key = f"{base_key}|{cp_key}|{zc_key}"
    eff_now = float(now) if now is not None else time.monotonic()
    fetcher = http_fetcher if http_fetcher is not None else _default_http_fetcher

    inflight: _InflightFetch | None = None
    is_leader = False

    with _CACHE_LOCK:
        entry = _CACHE.get(cache_key)
        if not force_refresh and entry is not None:
            age = eff_now - float(entry["ts"])
            if 0.0 <= age < CACHE_TTL_SECONDS:
                cached = copy.deepcopy(entry["data"])
                cached["cache"] = {"ttlSeconds": int(CACHE_TTL_SECONDS), "hit": True, "stale": False}
                return cached

        existing = _INFLIGHT.get(cache_key)
        if existing is not None:
            if not force_refresh and entry is not None:
                age = eff_now - float(entry["ts"])
                if 0.0 <= age < STALE_TTL_SECONDS:
                    stale_copy = copy.deepcopy(entry["data"])
                    stale_copy["cache"] = {"ttlSeconds": int(CACHE_TTL_SECONDS), "hit": True, "stale": True}
                    return stale_copy
            inflight = existing
        else:
            inflight = _InflightFetch()
            _INFLIGHT[cache_key] = inflight
            is_leader = True

    if not is_leader:
        assert inflight is not None
        inflight.event.wait(timeout=MAX_TIMEOUT_SEC + 2.0)
        if inflight.result is not None:
            shared_copy = copy.deepcopy(inflight.result)
            shared_copy["cache"] = {"ttlSeconds": int(CACHE_TTL_SECONDS), "hit": True, "stale": False}
            return shared_copy
        with _CACHE_LOCK:
            entry = _CACHE.get(cache_key)
            if entry is not None:
                fallback = copy.deepcopy(entry["data"])
                fallback["cache"] = {"ttlSeconds": int(CACHE_TTL_SECONDS), "hit": True, "stale": True}
                return fallback
        if inflight.error is not None:
            raise inflight.error
        raise RuntimeError("quota_pool_fetch_failed")

    assert inflight is not None
    result: dict[str, Any] | None = None
    try:
        result = _collect_all_pools(
            base_dir,
            http_fetcher=fetcher,
            timeout=DEFAULT_TIMEOUT_SEC,
            cockpit_dir=Path(cockpit_dir) if cockpit_dir is not None else None,
            zcode_profile_dir=Path(zcode_profile_dir) if zcode_profile_dir is not None else None,
        )
    except BaseException as exc:
        inflight.error = exc
        raise
    finally:
        with _CACHE_LOCK:
            if result is not None:
                _CACHE[cache_key] = {"ts": eff_now, "data": copy.deepcopy(result)}
                inflight.result = result
            _INFLIGHT.pop(cache_key, None)
            inflight.event.set()
    return result
