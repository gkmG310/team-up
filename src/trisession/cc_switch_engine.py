"""CC Switch (MIT) compatible quota/cache aggregator and High-IL provider switch engine.

Reads ``cc-switch.db`` strictly read-only at Medium IL to compute real Token
Cache Hit Ratios, request/cost rollups, and redacted provider catalogs without
ever returning plaintext API keys, OAuth tokens, cookies, or raw credentials.

Live config switching is strictly separated by Windows Integrity Level:
- Medium IL (workbench HTTP API) may only enqueue redacted ``pending_approval``
  requests into ``SwitchQueueStore``.
- High IL (``approval_window.py`` after physical mouse confirmation) enforces
  ``is_process_high_il()`` and performs backup-first atomic updates.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import base64
import ctypes
from ctypes import wintypes
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat as _stat
import tempfile
import threading
import time
import tomllib
from typing import Any
from urllib.parse import urlsplit
import uuid

from .ops_engine import ALL_HOSTS, _redact_text, _sanitize_mapping

ROLE_TO_APP_TYPES: dict[str, tuple[str, ...]] = {
    "codex": ("codex",),
    "antigravity": ("agy", "gemini"),
    "kimicode": ("kimi",),
    "dsh": ("dsh",),
    "opencode": ("opencode",),
    "kimiwork": (),
}

APP_TYPE_TO_ROLE: dict[str, str] = {
    "codex": "codex",
    "agy": "antigravity",
    "gemini": "antigravity",
    "kimi": "kimicode",
    "dsh": "dsh",
    "opencode": "opencode",
}

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_QUEUE_ITEMS = 50


def default_cc_switch_dir(home_dir: Path | None = None) -> Path:
    return (Path(home_dir) if home_dir is not None else Path.home()) / ".cc-switch"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _safe_float(val: object) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
    elif isinstance(val, str) and val.strip():
        try:
            f = float(val.strip())
        except ValueError:
            return None
    else:
        return None
    return f if math.isfinite(f) else None


def _win32_is_reparse(probe: Path) -> bool:
    if os.name != "nt":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileAttributesW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetFileAttributesW.restype = wintypes.DWORD
    attrs = kernel32.GetFileAttributesW(str(probe))
    return attrs != 0xFFFFFFFF and bool(attrs & 0x400)


def _assert_no_reparse_ancestors(path: Path) -> None:
    resolved = Path(os.path.abspath(str(path)))
    anchor = Path(resolved.anchor)
    cur = anchor
    probes = [resolved]
    for part in resolved.parts[len(anchor.parts):]:
        cur = cur / part
        probes.append(cur)
    for idx, probe in enumerate(probes):
        if _win32_is_reparse(probe):
            kind = "reparse_point_forbidden" if idx == 0 else "reparse_point_ancestor_forbidden"
            raise PermissionError(f"{kind}:{probe}")
        if os.path.lexists(str(probe)) or probe.is_symlink():
            st = probe.lstat()
            if _stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
                kind = "reparse_point_forbidden" if idx == 0 else "reparse_point_ancestor_forbidden"
                raise PermissionError(f"{kind}:{probe}")


def is_process_high_il(_high_il_override: bool | None = None) -> bool:
    """Return True only if running under Windows High/System integrity (or explicit test override)."""
    if _high_il_override is not None:
        return bool(_high_il_override)
    if os.name != "nt":
        return False

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TOKEN_MANDATORY_LABEL(ctypes.Structure):
        _fields_ = [("Label", _SID_AND_ATTRIBUTES)]

    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        return False
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, 25, None, 0, ctypes.byref(needed))
        if not needed.value:
            return False
        buf = (ctypes.c_ubyte * needed.value)()
        if not advapi32.GetTokenInformation(token, 25, ctypes.byref(buf), needed.value, ctypes.byref(needed)):
            return False
        label = ctypes.cast(ctypes.byref(buf), ctypes.POINTER(_TOKEN_MANDATORY_LABEL)).contents
        sid_ptr = label.Label.Sid
        if not sid_ptr:
            return False
        cnt = advapi32.GetSidSubAuthorityCount(sid_ptr)[0]
        if cnt < 1:
            return False
        rid = int(advapi32.GetSidSubAuthority(sid_ptr, cnt - 1)[0])
        return rid >= 0x3000
    except Exception:
        return False
    finally:
        kernel32.CloseHandle(token)


def _has_credentials(cfg: object) -> bool:
    if not isinstance(cfg, dict):
        return False
    auth = cfg.get("auth")
    if isinstance(auth, dict) and any(bool(auth.get(k)) for k in ("OPENAI_API_KEY", "tokens", "apiKey")):
        return True
    env = cfg.get("env")
    if isinstance(env, dict) and any(k.endswith(("KEY", "TOKEN")) and bool(v) for k, v in env.items()):
        return True
    prov = cfg.get("provider")
    if isinstance(prov, dict) and any(bool(prov.get(k)) for k in ("api_key", "oauth")):
        return True
    opts = cfg.get("options")
    if isinstance(opts, dict) and bool(opts.get("apiKey")):
        return True
    return bool(cfg.get("apiKey"))


def _sanitize_https_url(website_url: Any) -> str:
    if not isinstance(website_url, str) or not website_url.strip():
        return ""
    try:
        parsed = urlsplit(website_url.strip())
    except ValueError:
        return ""
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        return ""
    if parsed.query or parsed.fragment:
        return ""
    return f"https://{parsed.netloc}{parsed.path}"


def _settings_digest(provider_name: str, settings_raw: str) -> str:
    h = hashlib.sha256()
    h.update(provider_name.encode("utf-8", errors="replace"))
    h.update(b"\x00")
    h.update(settings_raw.encode("utf-8", errors="replace"))
    return base64.urlsafe_b64encode(h.digest()).decode("ascii").rstrip("=")


def _redacted_provider_summary(row: tuple) -> dict[str, Any]:
    pid, app_type, name, cfg_raw, website_url, category, is_current, limit_daily, limit_monthly, mult, ptype = row
    role = APP_TYPE_TO_ROLE.get(str(app_type or "").lower(), "")
    cfg: dict[str, Any] = {}
    if isinstance(cfg_raw, str) and cfg_raw.strip():
        try:
            parsed = json.loads(cfg_raw)
            if isinstance(parsed, dict):
                cfg = parsed
        except ValueError:
            pass
    raw_models = cfg.get("models")
    model_names: list[str] = []
    if isinstance(raw_models, dict):
        model_names = [str(k)[:80] for k in list(raw_models.keys())[:12]]
    elif isinstance(raw_models, list):
        model_names = [str(x)[:80] for x in raw_models[:12] if isinstance(x, str)]
    summary = {
        "id": str(pid),
        "appType": str(app_type),
        "role": role,
        "name": str(name),
        "category": str(category or ""),
        "isCurrent": bool(is_current),
        "providerType": str(ptype or ""),
        "limitDailyUsd": _safe_float(limit_daily),
        "limitMonthlyUsd": _safe_float(limit_monthly),
        "costMultiplier": _safe_float(mult),
        "websiteUrl": _sanitize_https_url(website_url),
        "models": model_names,
        "hasCredentials": _has_credentials(cfg),
    }
    return _sanitize_mapping(summary)


def _parse_proxy_ts(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        if not math.isfinite(float(val)):
            return None
        iv = int(val)
        if abs(iv) > 10_000_000_000:
            iv //= 1000
        return iv if 0 < iv < 32503680000 else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            fv = float(s)
            return _parse_proxy_ts(fv)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
            iv = int(dt.timestamp())
            return iv if 0 < iv < 32503680000 else None
        except ValueError:
            return None
    return None


def _finite_nonneg(val: Any) -> float:
    f = _safe_float(val)
    if f is None or f < 0.0 or f > 1e12:
        return 0.0
    return f


def read_cc_switch_snapshot(
    cc_switch_dir: Path | None = None,
    *,
    local_quotas: dict[str, Any] | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    """Read-only projection of cc-switch.db usage, cache hit ratio, cost, and redacted providers."""
    base_dir = Path(cc_switch_dir) if cc_switch_dir is not None else default_cc_switch_dir()
    db_path = base_dir / "cc-switch.db"
    eff_today = today or datetime.now().date()
    today_iso = eff_today.isoformat()
    month_prefix = eff_today.strftime("%Y-%m-")

    native_entries = (local_quotas or {}).get("entries") if isinstance(local_quotas, dict) else {}
    if not isinstance(native_entries, dict):
        native_entries = {}

    providers_by_role: dict[str, list[dict[str, Any]]] = {r: [] for r in ALL_HOSTS}
    app_stats: dict[str, dict[str, Any]] = {}
    prov_today_cost: dict[tuple[str, str], float] = {}
    prov_mon_cost: dict[tuple[str, str], float] = {}
    has_provider_id_in_logs: set[str] = set()
    db_available = False

    if db_path.is_file():
        try:
            _assert_no_reparse_ancestors(db_path)
            with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.5)) as conn:
                db_available = True
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

                if "providers" in tables:
                    p_rows = conn.execute(
                        """
                        SELECT id, app_type, name, settings_config, website_url, category,
                               is_current, limit_daily_usd, limit_monthly_usd, cost_multiplier, provider_type
                        FROM providers
                        ORDER BY app_type, sort_index, name
                        """
                    ).fetchall()
                    for row in p_rows:
                        item = _redacted_provider_summary(row)
                        role = item.get("role")
                        if role in providers_by_role:
                            providers_by_role[role].append(item)

                seen_proxy_days: set[tuple[str, str]] = set()
                if "proxy_request_logs" in tables:
                    pr_cols = {r[1] for r in conn.execute("PRAGMA table_info(proxy_request_logs)").fetchall()}
                    pid_expr = "COALESCE(provider_id, '')" if "provider_id" in pr_cols else "''"
                    ts_expr = (
                        "CASE WHEN typeof(created_at) IN ('integer', 'real') THEN "
                        "CASE WHEN ABS(created_at) > 10000000000 THEN created_at / 1000.0 ELSE created_at END "
                        "ELSE strftime('%s', created_at) END"
                    )
                    sql = f"""
                        SELECT LOWER(COALESCE(app_type, '')),
                               {pid_expr},
                               DATE({ts_expr}, 'unixepoch', 'localtime') AS local_day,
                               COUNT(*),
                               COALESCE(SUM(MAX(0, CAST(input_tokens AS INTEGER))), 0),
                               COALESCE(SUM(MAX(0, CAST(output_tokens AS INTEGER))), 0),
                               COALESCE(SUM(MAX(0, CAST(cache_read_tokens AS INTEGER))), 0),
                               COALESCE(SUM(MAX(0, CAST(cache_creation_tokens AS INTEGER))), 0),
                               COALESCE(SUM(CASE WHEN ABS(CAST(total_cost_usd AS REAL)) < 1e12 THEN MAX(0.0, CAST(total_cost_usd AS REAL)) ELSE 0.0 END), 0.0),
                               MAX(CAST({ts_expr} AS INTEGER))
                        FROM proxy_request_logs
                        GROUP BY 1, 2, 3
                    """
                    for row in conn.execute(sql).fetchall():
                        app = str(row[0] or "").lower()
                        pid = str(row[1] or "")
                        local_day = str(row[2] or "")
                        if today is not None and local_day and local_day > today_iso:
                            continue
                        if local_day:
                            seen_proxy_days.add((app, local_day))
                        st = app_stats.setdefault(app, {
                            "requestCount": 0, "inputTokens": 0, "outputTokens": 0,
                            "cacheReadTokens": 0, "cacheCreationTokens": 0,
                            "totalCostUsd": 0.0, "todayCostUsd": 0.0, "monthlyCostUsd": 0.0,
                            "lastTs": 0,
                        })
                        st["requestCount"] += max(0, int(row[3] or 0))
                        st["inputTokens"] += max(0, int(row[4] or 0))
                        st["outputTokens"] += max(0, int(row[5] or 0))
                        st["cacheReadTokens"] += max(0, int(row[6] or 0))
                        st["cacheCreationTokens"] += max(0, int(row[7] or 0))
                        cost = _finite_nonneg(row[8])
                        st["totalCostUsd"] += cost
                        if pid:
                            has_provider_id_in_logs.add(app)
                        if local_day == today_iso:
                            st["todayCostUsd"] += cost
                            if pid:
                                prov_today_cost[(app, pid)] = prov_today_cost.get((app, pid), 0.0) + cost
                        if local_day.startswith(month_prefix) and (today is None or local_day <= today_iso):
                            st["monthlyCostUsd"] += cost
                            if pid:
                                prov_mon_cost[(app, pid)] = prov_mon_cost.get((app, pid), 0.0) + cost
                        ts_val = _parse_proxy_ts(row[9])
                        if ts_val is not None:
                            st["lastTs"] = max(st["lastTs"], ts_val)

                if "usage_daily_rollups" in tables:
                    ru_cols = {r[1] for r in conn.execute("PRAGMA table_info(usage_daily_rollups)").fetchall()}
                    ru_pid_expr = "COALESCE(provider_id, '')" if "provider_id" in ru_cols else "''"
                    for row in conn.execute(
                        f"""
                        SELECT LOWER(COALESCE(app_type, '')), date, {ru_pid_expr},
                               COALESCE(request_count, 0),
                               COALESCE(input_tokens, 0),
                               COALESCE(output_tokens, 0),
                               COALESCE(cache_read_tokens, 0),
                               COALESCE(cache_creation_tokens, 0),
                               COALESCE(CAST(total_cost_usd AS REAL), 0.0)
                        FROM usage_daily_rollups
                        """
                    ).fetchall():
                        app = str(row[0] or "").lower()
                        day = str(row[1] or "")[:10]
                        pid = str(row[2] or "")
                        if not day:
                            continue
                        if today is not None and day > today_iso:
                            continue
                        if (app, day) in seen_proxy_days:
                            continue
                        st = app_stats.setdefault(app, {
                            "requestCount": 0, "inputTokens": 0, "outputTokens": 0,
                            "cacheReadTokens": 0, "cacheCreationTokens": 0,
                            "totalCostUsd": 0.0, "todayCostUsd": 0.0, "monthlyCostUsd": 0.0,
                            "lastTs": 0,
                        })
                        st["requestCount"] += max(0, int(row[3] or 0))
                        st["inputTokens"] += max(0, int(row[4] or 0))
                        st["outputTokens"] += max(0, int(row[5] or 0))
                        st["cacheReadTokens"] += max(0, int(row[6] or 0))
                        st["cacheCreationTokens"] += max(0, int(row[7] or 0))
                        cost = _finite_nonneg(row[8])
                        st["totalCostUsd"] += cost
                        if pid:
                            has_provider_id_in_logs.add(app)
                        if day == today_iso:
                            st["todayCostUsd"] += cost
                            if pid:
                                prov_today_cost[(app, pid)] = prov_today_cost.get((app, pid), 0.0) + cost
                        if day.startswith(month_prefix) and (today is None or day <= today_iso):
                            st["monthlyCostUsd"] += cost
                            if pid:
                                prov_mon_cost[(app, pid)] = prov_mon_cost.get((app, pid), 0.0) + cost
                        try:
                            d_ts = int(datetime.fromisoformat(day).timestamp())
                            st["lastTs"] = max(st["lastTs"], d_ts)
                        except (ValueError, OverflowError):
                            pass
        except (sqlite3.Error, OSError, PermissionError, ValueError, OverflowError):
            db_available = False

    quotas_out: dict[str, dict[str, Any]] = {}
    for role in ALL_HOSTS:
        apps = ROLE_TO_APP_TYPES.get(role, ())
        req_cnt = inp_tok = out_tok = cache_read = cache_create = last_ts = 0
        tot_cost = today_cost = mon_cost = 0.0
        for app in apps:
            st = app_stats.get(app)
            if not st:
                continue
            req_cnt += st["requestCount"]
            inp_tok += st["inputTokens"]
            out_tok += st["outputTokens"]
            cache_read += st["cacheReadTokens"]
            cache_create += st["cacheCreationTokens"]
            tot_cost += st["totalCostUsd"]
            today_cost += st["todayCostUsd"]
            mon_cost += st["monthlyCostUsd"]
            last_ts = max(last_ts, st["lastTs"])

        denom = inp_tok + cache_read + cache_create
        cache_hit = round(cache_read / float(denom), 4) if denom > 0 else None

        provs = providers_by_role.get(role, [])
        active = next((p for p in provs if p.get("isCurrent")), provs[0] if len(provs) == 1 else None)

        native = native_entries.get(role) if isinstance(native_entries.get(role), dict) else {}
        rem_ratio = native.get("ratio")
        if rem_ratio is None and active:
            a_app = str(active.get("appType") or "").lower()
            a_pid = str(active.get("id") or "")
            if a_app in has_provider_id_in_logs:
                p_today = prov_today_cost.get((a_app, a_pid), 0.0)
                p_mon = prov_mon_cost.get((a_app, a_pid), 0.0)
            else:
                p_today = today_cost
                p_mon = mon_cost
            ratios: list[float] = []
            lim_d = active.get("limitDailyUsd")
            lim_m = active.get("limitMonthlyUsd")
            if isinstance(lim_d, (int, float)) and lim_d > 0:
                ratios.append(max(0.0, min(1.0, 1.0 - p_today / float(lim_d))))
            if isinstance(lim_m, (int, float)) and lim_m > 0:
                ratios.append(max(0.0, min(1.0, 1.0 - p_mon / float(lim_m))))
            if ratios:
                rem_ratio = round(min(ratios), 4)

        has_any = bool(
            rem_ratio is not None
            or native.get("context_ratio") is not None
            or native.get("cache_hit_ratio") is not None
            or cache_hit is not None
            or req_cnt > 0
            or provs
        )
        if not has_any:
            continue

        effective_cache = native.get("cache_hit_ratio") if native.get("cache_hit_ratio") is not None else cache_hit
        last_date = datetime.fromtimestamp(last_ts).date().isoformat() if last_ts > 0 else ""
        src = "cc_switch_sqlite" if (db_available and (req_cnt > 0 or provs)) else ("native" if native else "unavailable")

        quotas_out[role] = {
            "source": src,
            "remainingRatio": rem_ratio,
            "fiveHourRatio": native.get("five_hour_ratio"),
            "weeklyRatio": native.get("weekly_ratio"),
            "contextRatio": native.get("context_ratio"),
            "cacheHitRatio": effective_cache,
            "requestCount": req_cnt,
            "inputTokens": inp_tok,
            "outputTokens": out_tok,
            "cacheReadTokens": cache_read,
            "cacheCreationTokens": cache_create,
            "todayCostUsd": round(today_cost, 4),
            "monthlyCostUsd": round(mon_cost, 4),
            "totalCostUsd": round(tot_cost, 4),
            "lastDataDate": last_date,
            "activeProvider": (
                {
                    "id": active["id"],
                    "name": active["name"],
                    "appType": active["appType"],
                    "category": active.get("category", ""),
                }
                if active
                else None
            ),
            "providerCount": len(provs),
        }

    return {
        "schema": "teamup.cc_switch_snapshot.v1",
        "dbAvailable": db_available,
        "quotas": quotas_out,
        "providersByRole": providers_by_role,
    }


_MAX_QUEUE_BYTES = 262144


def target_files_for_app_type(app_type: str, home_dir: Path) -> list[Path]:
    app = str(app_type or "").strip().lower()
    if app == "codex":
        return [home_dir / ".codex" / "config.toml", home_dir / ".codex" / "auth.json"]
    if app == "kimi":
        return [home_dir / ".kimi-code" / "config.toml"]
    if app == "opencode":
        cfg1 = home_dir / ".config" / "opencode" / "opencode.json"
        _assert_no_reparse_ancestors(cfg1)
        if cfg1.exists():
            return [cfg1]
        cfg2 = home_dir / ".opencode" / "config.json"
        _assert_no_reparse_ancestors(cfg2)
        return [cfg2 if cfg2.exists() else cfg1]
    if app == "dsh":
        return [home_dir / ".dsh" / "profiles" / "headless" / "cordis.patch.yml"]
    if app in ("agy", "gemini"):
        return [home_dir / ".gemini" / "antigravity" / "settings.json"]
    raise ValueError(f"unsupported_app_type:{app_type}")


class SwitchQueueStore:
    """Thread-safe and process-safe atomic JSON queue for provider switch requests."""

    def __init__(self, queue_path: Path):
        self.path = Path(queue_path)
        self._lock = threading.Lock()

    @contextmanager
    def _cross_process_lock(self):
        with self._lock:
            _assert_no_reparse_ancestors(self.path.parent)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_suffix(self.path.suffix + ".lock")
            _assert_no_reparse_ancestors(lock_path)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                if os.name == "nt":
                    import msvcrt
                    deadline = time.monotonic() + 5.0
                    while True:
                        try:
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                raise TimeoutError("switch_queue_lock_timeout")
                            time.sleep(0.02)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    if os.name == "nt":
                        import msvcrt
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
                os.close(fd)

    def _read_unlocked(self, *, fail_on_unreadable: bool = False) -> list[dict[str, Any]]:
        _assert_no_reparse_ancestors(self.path)
        if not os.path.lexists(str(self.path)) or not self.path.is_file():
            return []
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                st = self.path.lstat()
                if st.st_size > _MAX_QUEUE_BYTES:
                    if fail_on_unreadable:
                        raise RuntimeError("switch_queue_too_large")
                    return []
                if st.st_size == 0:
                    return []
                raw_text = self.path.read_text(encoding="utf-8")
                if not raw_text.strip():
                    return []
                raw = json.loads(raw_text)
                if not isinstance(raw, list):
                    if fail_on_unreadable:
                        raise RuntimeError("switch_queue_corrupt")
                    return []
                return [item for item in raw if isinstance(item, dict)]
            except PermissionError as exc:
                last_exc = exc
                if attempt < 4:
                    time.sleep(0.02)
                    continue
            except (OSError, ValueError) as exc:
                last_exc = exc
                break
        if fail_on_unreadable:
            raise RuntimeError("switch_queue_unreadable") from last_exc
        return []

    def _write_unlocked(self, items: list[dict[str, Any]]) -> None:
        _assert_no_reparse_ancestors(self.path.parent)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _assert_no_reparse_ancestors(self.path)
        trimmed = items[-_MAX_QUEUE_ITEMS:]
        fd, tmp = tempfile.mkstemp(prefix=".switchq-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                json.dump(trimmed, stream, ensure_ascii=False, indent=2)
            _assert_no_reparse_ancestors(self.path)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def list_items(self, *, status: str | None = None) -> list[dict[str, Any]]:
        try:
            with self._cross_process_lock():
                items = self._read_unlocked(fail_on_unreadable=False)
        except (PermissionError, TimeoutError, OSError):
            return []
        if status:
            items = [it for it in items if it.get("status") == status]
        out: list[dict[str, Any]] = []
        for it in items:
            san = _sanitize_mapping(it)
            san.pop("backupDir", None)
            out.append(san)
        return out

    def enqueue(
        self,
        *,
        role: str,
        app_type: str,
        provider_id: str,
        provider_name: str,
        target_files: list[str],
        requested_by: str = "workbench",
        reason: str = "",
    ) -> dict[str, Any]:
        if role not in ALL_HOSTS or not _SAFE_ID_RE.fullmatch(provider_id):
            raise ValueError("invalid_switch_request")
        req = _sanitize_mapping({
            "requestId": f"SW-{uuid.uuid4().hex[:12].upper()}",
            "role": role,
            "appType": app_type,
            "providerId": provider_id,
            "providerName": str(provider_name or provider_id)[:120],
            "targetFiles": [str(p) for p in target_files],
            "status": "pending_approval",
            "requiresHighIl": True,
            "applied": False,
            "requestedBy": str(requested_by or "workbench")[:64],
            "reason": str(reason or "")[:300],
            "requestedAt": _utc_now_iso(),
            "decidedAt": "",
            "backupTag": "",
            "error": "",
        })
        with self._cross_process_lock():
            items = self._read_unlocked(fail_on_unreadable=True)
            items.append(req)
            self._write_unlocked(items)
        return req

    def update_decision(
        self,
        request_id: str,
        *,
        status: str,
        applied: bool,
        backup_dir: str = "",
        error: str = "",
    ) -> dict[str, Any] | None:
        if status not in ("pending_approval", "applied", "rejected", "failed"):
            raise ValueError("invalid_switch_status")
        backup_tag = Path(backup_dir).name[:120] if str(backup_dir or "").strip() else ""
        with self._cross_process_lock():
            items = self._read_unlocked(fail_on_unreadable=True)
            updated: dict[str, Any] | None = None
            for idx, it in enumerate(items):
                if it.get("requestId") == request_id:
                    new_it = _sanitize_mapping({
                        **it,
                        "status": status,
                        "applied": bool(applied),
                        "decidedAt": _utc_now_iso(),
                        "backupTag": backup_tag,
                        "error": _redact_text(str(error or ""))[:300],
                    })
                    new_it.pop("backupDir", None)
                    items[idx] = new_it
                    updated = new_it
                    break
            if updated is not None:
                self._write_unlocked(items)
            return updated


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    _assert_no_reparse_ancestors(dest.parent)
    _assert_no_reparse_ancestors(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _assert_no_reparse_ancestors(dest.parent)
    _assert_no_reparse_ancestors(dest)
    fd, tmp = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        _assert_no_reparse_ancestors(dest)
        os.replace(tmp, dest)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _atomic_write_text(dest: Path, content: str) -> None:
    _atomic_write_bytes(dest, content.encode("utf-8"))


def _toml_value(val: object) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(v) for v in val) + "]"
    return json.dumps(str(val), ensure_ascii=False)


def _dump_toml(data: dict[str, Any]) -> str:
    lines: list[str] = []

    def _fmt_key(p: str) -> str:
        return p if re.fullmatch(r"[A-Za-z0-9_-]+", p) else json.dumps(p, ensure_ascii=False)

    def _emit_mapping(prefix: list[str], obj: dict[str, Any]) -> None:
        scalars: list[tuple[str, Any]] = []
        tables: list[tuple[str, dict[str, Any]]] = []
        aot_lists: list[tuple[str, list[dict[str, Any]]]] = []
        for k, v in obj.items():
            if isinstance(v, dict):
                tables.append((k, v))
            elif isinstance(v, list) and v and all(isinstance(it, dict) for it in v):
                aot_lists.append((k, v))
            else:
                scalars.append((k, v))
        if prefix and (scalars or (not tables and not aot_lists)):
            lines.append("")
            lines.append("[" + ".".join(_fmt_key(p) for p in prefix) + "]")
        for k, v in scalars:
            lines.append(f"{_fmt_key(k)} = {_toml_value(v)}")
        for k, items in aot_lists:
            hdr = ".".join(_fmt_key(p) for p in (prefix + [k]))
            for entry in items:
                lines.append("")
                lines.append(f"[[{hdr}]]")
                for ek, ev in entry.items():
                    if not isinstance(ev, dict):
                        lines.append(f"{_fmt_key(ek)} = {_toml_value(ev)}")
        for k, sub in tables:
            _emit_mapping(prefix + [k], sub)

    _emit_mapping([], data)
    return "\n".join(lines).lstrip("\n") + "\n"


def _build_target_writes(
    app_type: str,
    provider_id: str,
    provider_name: str,
    settings_config: dict[str, Any],
    home_dir: Path,
) -> list[tuple[Path, str]]:
    app = str(app_type or "").strip().lower()
    if app == "codex":
        cfg_text = settings_config.get("config")
        auth_obj = settings_config.get("auth")
        if not isinstance(cfg_text, str) and not isinstance(auth_obj, dict):
            raise ValueError("codex_provider_missing_config_and_auth")
        writes: list[tuple[Path, str]] = []
        if isinstance(cfg_text, str):
            try:
                tomllib.loads(cfg_text)
            except tomllib.TOMLDecodeError as exc:
                raise ValueError("codex_config_toml_invalid") from exc
            writes.append((home_dir / ".codex" / "config.toml", cfg_text))
        if isinstance(auth_obj, dict):
            writes.append((home_dir / ".codex" / "auth.json", json.dumps(auth_obj, ensure_ascii=False, indent=2) + "\n"))
        return writes

    if app == "kimi":
        target = home_dir / ".kimi-code" / "config.toml"
        _assert_no_reparse_ancestors(target)
        existing: dict[str, Any] = {}
        if target.is_file():
            existing = tomllib.loads(target.read_text(encoding="utf-8"))
        provs = existing.get("providers") if isinstance(existing.get("providers"), dict) else {}
        if isinstance(settings_config.get("provider"), dict):
            provs[provider_id] = settings_config["provider"]
        existing["providers"] = provs
        models = existing.get("models") if isinstance(existing.get("models"), dict) else {}
        if isinstance(settings_config.get("models"), dict):
            models.update(settings_config["models"])
            first_model = next(iter(settings_config["models"].keys()), None)
            if isinstance(first_model, str) and first_model:
                existing["default_model"] = first_model
        existing["models"] = models
        return [(target, _dump_toml(existing))]

    if app == "opencode":
        target = target_files_for_app_type("opencode", home_dir)[0]
        _assert_no_reparse_ancestors(target)
        existing = {}
        if target.is_file():
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except ValueError:
                existing = {}
        prov_map = existing.get("provider") if isinstance(existing.get("provider"), dict) else {}
        prov_map[provider_id] = settings_config
        existing["provider"] = prov_map
        return [(target, json.dumps(existing, ensure_ascii=False, indent=2) + "\n")]

    if app == "dsh":
        target = target_files_for_app_type("dsh", home_dir)[0]
        _assert_no_reparse_ancestors(target)
        model = next(iter((settings_config.get("models") or {}).keys()), None) if isinstance(settings_config.get("models"), dict) else None
        payload = {
            "provider": provider_id,
            "name": provider_name,
            **({"defaultModel": model} if isinstance(model, str) and model else {}),
            **({"baseURL": settings_config["baseURL"]} if isinstance(settings_config.get("baseURL"), str) else {}),
            "updatedBy": "teamup-high-il-switch",
        }
        return [(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")]

    if app in ("agy", "gemini"):
        target = target_files_for_app_type(app, home_dir)[0]
        _assert_no_reparse_ancestors(target)
        existing = {}
        if target.is_file():
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    existing = loaded
            except ValueError:
                existing = {}
        existing.update({k: v for k, v in settings_config.items() if k in ("env", "config", "model")})
        return [(target, json.dumps(existing, ensure_ascii=False, indent=2) + "\n")]

    raise ValueError(f"unsupported_app_type:{app_type}")


def verify_switch_request_against_db(
    request: dict[str, Any] | None,
    *,
    cc_switch_dir: Path | None = None,
    home_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Re-verify a queued switch request against read-only cc-switch.db to prevent Medium-IL tampering."""
    if not isinstance(request, dict):
        return None
    req_id = str(request.get("requestId") or "").strip()
    app_type = str(request.get("appType") or "").strip().lower()
    provider_id = str(request.get("providerId") or "").strip()
    if not req_id or not app_type or not _SAFE_ID_RE.fullmatch(provider_id):
        return None
    role = APP_TYPE_TO_ROLE.get(app_type, "")
    if not role:
        return None
    base_home = Path(home_dir) if home_dir is not None else Path.home()
    cc_dir = Path(cc_switch_dir) if cc_switch_dir is not None else default_cc_switch_dir(base_home)
    db_path = cc_dir / "cc-switch.db"
    if not db_path.is_file():
        return None
    try:
        _assert_no_reparse_ancestors(db_path)
        targets = target_files_for_app_type(app_type, base_home)
        for t in targets:
            _assert_no_reparse_ancestors(t)
        with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.5)) as conn:
            row = conn.execute(
                "SELECT id, name, settings_config FROM providers WHERE app_type = ? AND id = ?",
                (app_type, provider_id),
            ).fetchone()
    except (PermissionError, sqlite3.Error, OSError, ValueError):
        return None
    if row is None:
        return None
    prov_name = str(row[1] or row[0])
    settings_raw = str(row[2] or "{}")
    return _sanitize_mapping({
        **request,
        "requestId": req_id,
        "role": role,
        "appType": app_type,
        "providerId": str(row[0]),
        "providerName": prov_name[:120],
        "settingsDigest": _settings_digest(prov_name, settings_raw),
        "targetFiles": [str(t) for t in targets],
    })


def apply_provider_switch(
    request: dict[str, Any],
    *,
    cc_switch_dir: Path | None = None,
    home_dir: Path | None = None,
    require_high_il: bool = True,
    _high_il_override: bool | None = None,
    expected_settings_digest: str | None = None,
) -> dict[str, Any]:
    """Enforce High IL, back up live files (``live-first-write``), and apply switch atomically."""
    if require_high_il and not is_process_high_il(_high_il_override):
        raise PermissionError("provider_switch_requires_high_il")

    base_home = Path(home_dir) if home_dir is not None else Path.home()
    cc_dir = Path(cc_switch_dir) if cc_switch_dir is not None else default_cc_switch_dir(base_home)
    db_path = cc_dir / "cc-switch.db"
    if not db_path.is_file():
        raise FileNotFoundError("cc_switch_db_not_found")
    _assert_no_reparse_ancestors(db_path)

    app_type = str(request.get("appType") or "").strip().lower()
    provider_id = str(request.get("providerId") or "").strip()
    req_id = str(request.get("requestId") or f"SW-{uuid.uuid4().hex[:10].upper()}").strip()
    want_digest = str(expected_settings_digest or request.get("settingsDigest") or "").strip()
    if not app_type or not _SAFE_ID_RE.fullmatch(provider_id):
        raise ValueError("invalid_switch_request")

    allowed_targets = {p.resolve() for p in target_files_for_app_type(app_type, base_home)}

    with closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn:
        row = conn.execute(
            "SELECT id, name, settings_config FROM providers WHERE app_type = ? AND id = ?",
            (app_type, provider_id),
        ).fetchone()
        if row is None:
            raise ValueError("provider_not_found")
        prov_name = str(row[1] or provider_id)
        settings_raw = str(row[2] or "{}")
        if want_digest and _settings_digest(prov_name, settings_raw) != want_digest:
            raise ValueError("provider_config_changed_since_preview")
        try:
            settings_cfg = json.loads(settings_raw)
        except ValueError as exc:
            raise ValueError("provider_config_corrupt") from exc
        if not isinstance(settings_cfg, dict):
            raise ValueError("provider_config_invalid")

        writes = _build_target_writes(app_type, provider_id, prov_name, settings_cfg, base_home)
        for dest, _ in writes:
            _assert_no_reparse_ancestors(dest)
            if dest.resolve() not in allowed_targets:
                raise PermissionError(f"target_path_not_allowlisted:{dest}")

        backups_root = cc_dir / "backups"
        backup_dir = backups_root / f"teamup-switch-{_utc_stamp()}-{uuid.uuid4().hex[:8]}"
        _assert_no_reparse_ancestors(cc_dir)
        _assert_no_reparse_ancestors(backups_root)
        _assert_no_reparse_ancestors(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)
        _assert_no_reparse_ancestors(backup_dir)

        backups: list[tuple[Path, Path | None]] = []
        for idx, (dest, _) in enumerate(writes):
            _assert_no_reparse_ancestors(dest)
            if dest.is_file():
                bkp_file = backup_dir / f"{idx:02d}-{dest.name}"
                _assert_no_reparse_ancestors(bkp_file)
                bkp_file.write_bytes(dest.read_bytes())
                (backup_dir / f"{idx:02d}-{dest.name}.source").write_text(str(dest), encoding="utf-8")
                backups.append((dest, bkp_file))
            else:
                backups.append((dest, None))

        try:
            for dest, content in writes:
                _atomic_write_text(dest, content)
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE providers SET is_current = 0 WHERE app_type = ?", (app_type,))
            conn.execute("UPDATE providers SET is_current = 1 WHERE app_type = ? AND id = ?", (app_type, provider_id))
            conn.commit()
        except Exception:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
            for dest, bkp in backups:
                try:
                    _assert_no_reparse_ancestors(dest)
                    if bkp is not None and bkp.is_file():
                        _atomic_write_bytes(dest, bkp.read_bytes())
                    elif bkp is None and os.path.lexists(str(dest)):
                        dest.unlink(missing_ok=True)
                except Exception:
                    pass
            raise

    return _sanitize_mapping({
        "ok": True,
        "requestId": req_id,
        "role": APP_TYPE_TO_ROLE.get(app_type, ""),
        "appType": app_type,
        "providerId": provider_id,
        "providerName": prov_name,
        "backupDir": str(backup_dir),
        "updatedFiles": [str(dest) for dest, _ in writes],
        "applied": True,
        "requiresHighIl": True,
    })
