"""Read-only quota and context telemetry probe collector (BE-04).

Collects real local quota/context ratios across the 6 Team up roles without
fabricating missing metrics, isolating probe timeouts and exceptions, and
atomically writing teamup-quotas-v2 summaries bounded by MAX_SUMMARY_BYTES.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any

from .quota_telemetry import MAX_SUMMARY_BYTES

ROLES: tuple[str, ...] = (
    "codex",
    "antigravity",
    "opencode",
    "kimicode",
    "kimiwork",
    "dsh",
)

DEFAULT_TIMEOUT_SEC = 2.0
_ALLOWED_SOURCES = frozenset({"manual", "native", "cc-switch-cost-estimate"})
_NATIVE_ONLY_KEYS = (
    "context_ratio",
    "cache_hit_ratio",
    "five_hour_ratio",
    "weekly_ratio",
)
_MAX_PROBE_FILE_BYTES = 64 * 1024


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _resolve_today(today: date | datetime | str | None) -> date:
    if today is None:
        return datetime.now(timezone.utc).date()
    if isinstance(today, datetime):
        return today.date()
    if isinstance(today, date):
        return today
    if isinstance(today, str):
        return date.fromisoformat(today.strip()[:10])
    raise TypeError("today must be date, datetime, ISO string, or None")


def _valid_ratio(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    if not math.isfinite(num) or num < 0.0 or num > 1.0:
        return None
    return round(num, 4)


def _valid_iso_date(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _read_local_json_probe(paths: tuple[Path, ...]) -> dict[str, Any]:
    """Safely read the first existing local JSON status file; return {} if absent."""
    for candidate in paths:
        try:
            if not candidate.is_file():
                continue
            with candidate.open("rb") as stream:
                raw = stream.read(_MAX_PROBE_FILE_BYTES + 1)
            if len(raw) > _MAX_PROBE_FILE_BYTES:
                continue
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict):
                return parsed
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            continue
    return {}


def build_default_probes(
    *,
    home: Path | None = None,
    config_dir: Path | None = None,
) -> dict[str, Callable[[], dict[str, Any]]]:
    """Build default read-only local file probes for all 6 roles.

    Never reads credential/auth files and never fabricates metrics when absent.
    """
    base_home = Path(home) if home is not None else Path.home()
    cfg_dir = Path(config_dir) if config_dir is not None else None

    role_paths: dict[str, tuple[Path, ...]] = {
        "codex": (base_home / ".codex" / "quota.json",),
        "antigravity": (base_home / ".gemini" / "antigravity" / "quota.json",),
        "opencode": (base_home / ".opencode" / "quota.json",),
        "kimicode": (base_home / ".kimi-code" / "quota.json",),
        "kimiwork": (base_home / ".kimi-work" / "quota.json",),
        "dsh": (base_home / ".dsh" / "quota.json",),
    }

    probes: dict[str, Callable[[], dict[str, Any]]] = {}
    for role in ROLES:
        candidates: list[Path] = []
        if cfg_dir is not None:
            candidates.append(cfg_dir / "probes" / f"{role}.json")
        candidates.extend(role_paths[role])
        immutable_paths = tuple(candidates)
        probes[role] = lambda p=immutable_paths: _read_local_json_probe(p)
    return probes


def _normalize_probe_entry(raw: object, eff_today: date) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    if raw.get("stale", False) is not False:
        return None

    raw_source = raw.get("source")
    if raw_source is None or raw_source == "":
        source = "native"
    elif isinstance(raw_source, str) and raw_source in _ALLOWED_SOURCES:
        source = raw_source
    else:
        return None

    if "as_of_date" in raw and raw["as_of_date"] not in (None, ""):
        as_of_date = _valid_iso_date(raw["as_of_date"])
        if as_of_date is None:
            return None
    else:
        as_of_date = eff_today.isoformat()

    if "expires_at" in raw and raw["expires_at"] not in (None, ""):
        expires_at = _valid_iso_date(raw["expires_at"])
        if expires_at is None:
            return None
    else:
        expires_at = (eff_today + timedelta(days=1)).isoformat()

    entry: dict[str, Any] = {
        "source": source,
        "as_of_date": as_of_date,
        "expires_at": expires_at,
        "stale": False,
    }

    has_metric = False
    ratio = _valid_ratio(raw.get("ratio"))
    if ratio is not None:
        entry["ratio"] = ratio
        has_metric = True

    if source == "native":
        for key in _NATIVE_ONLY_KEYS:
            val = _valid_ratio(raw.get(key))
            if val is not None:
                entry[key] = val
                has_metric = True

    return entry if has_metric else None


def collect_quotas(
    probes: Mapping[str, Callable[[], Mapping[str, Any]]] | None = None,
    *,
    timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    today: date | datetime | str | None = None,
) -> dict[str, Any]:
    """Collect quota metrics across the 6 roles with timeout and exception isolation.

    Returns a ``teamup-quotas-v2`` dictionary accepted by ``quota_telemetry.project_quota``.
    """
    if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, (int, float)):
        raise ValueError("timeout_sec must be a positive finite number")
    timeout_val = float(timeout_sec)
    if not math.isfinite(timeout_val) or timeout_val <= 0.0:
        raise ValueError("timeout_sec must be a positive finite number")

    eff_today = _resolve_today(today)

    if probes is None:
        probe_map = build_default_probes()
    elif isinstance(probes, Mapping):
        probe_map = {
            role: probes[role]
            for role in ROLES
            if role in probes and callable(probes[role])
        }
    else:
        raise TypeError("probes must be a mapping or None")

    results: dict[str, Any] = {}
    lock = threading.Lock()
    threads: list[tuple[str, threading.Thread]] = []

    def _run_probe(role_name: str, fn: Callable[[], Mapping[str, Any]]) -> None:
        try:
            payload = fn()
        except Exception:
            return
        with lock:
            results[role_name] = payload

    for role, fn in probe_map.items():
        worker = threading.Thread(
            target=_run_probe,
            args=(role, fn),
            name=f"quota-probe-{role}",
            daemon=True,
        )
        threads.append((role, worker))
        worker.start()

    deadline = time.monotonic() + timeout_val
    for _, worker in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            break
        worker.join(timeout=remaining)

    with lock:
        snapshot = dict(results)

    entries: dict[str, dict[str, Any]] = {}
    for role in ROLES:
        if role not in snapshot:
            continue
        normalized = _normalize_probe_entry(snapshot[role], eff_today)
        if normalized is not None:
            entries[role] = normalized

    return {
        "_format": "teamup-quotas-v2",
        "generated_at": _utc_now_iso(),
        "entries": entries,
    }


def write_quotas_atomic(target_path: Path | str, summary: Mapping[str, Any]) -> Path:
    """Atomically write a bounded teamup-quotas-v2 JSON summary to target_path."""
    if not isinstance(summary, Mapping) or summary.get("_format") != "teamup-quotas-v2":
        raise ValueError("summary must be a teamup-quotas-v2 mapping")
    if not isinstance(summary.get("entries"), Mapping):
        raise ValueError("summary.entries must be a mapping")

    plain_summary = dict(summary)
    encoded = (
        json.dumps(plain_summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")
    if len(encoded) > MAX_SUMMARY_BYTES:
        encoded = json.dumps(
            plain_summary, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    if len(encoded) > MAX_SUMMARY_BYTES:
        raise ValueError(
            f"quota summary exceeds MAX_SUMMARY_BYTES ({len(encoded)} > {MAX_SUMMARY_BYTES})"
        )

    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=dest.parent,
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    return dest
