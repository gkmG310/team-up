"""Project a protected scheduler quota summary into read-only role meters.

The existing teamup-quotas-v2 schema supplies the remaining ratio. Native
summaries may also supply context_ratio, cache_hit_ratio, five_hour_ratio,
and weekly_ratio. Missing or unverifiable measurements have no meter.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, timezone
import json
from pathlib import Path


MAX_SUMMARY_BYTES = 16 * 1024
_ROLES = ("codex", "dsh", "opencode", "kimiwork", "kimicode", "antigravity", "zcode")
_SOURCES = {"manual": "manual", "native": "native", "cc-switch-cost-estimate": "estimate"}
_NATIVE_METRICS = {
    "context_ratio": "contextRatio",
    "cache_hit_ratio": "cacheHitRatio",
    "five_hour_ratio": "fiveHourRatio",
    "weekly_ratio": "weeklyRatio",
}


def project_quota(summary: object, *, today: date | None = None) -> dict[str, dict]:
    """Keep only finite fresh ratios and known provenance, never source metadata."""
    if not isinstance(summary, dict) or summary.get("_format") != "teamup-quotas-v2":
        return {}
    entries = summary.get("entries")
    if not isinstance(entries, dict):
        return {}
    if today is None:
        today = datetime.now(timezone.utc).date()
    projected = {}
    for role in _ROLES:
        entry = entries.get(role)
        if not isinstance(entry, dict) or entry.get("stale", False) is not False:
            continue
        source = entry.get("source")
        if not isinstance(source, str) or source not in _SOURCES:
            continue
        try:
            as_of = date.fromisoformat(entry.get("as_of_date", ""))
            expires = date.fromisoformat(entry.get("expires_at", ""))
        except (TypeError, ValueError):
            continue
        if not as_of <= today <= expires:
            continue
        metrics = {"ratio": "remainingRatio"}
        if source == "native":
            metrics.update(_NATIVE_METRICS)
        readings = {}
        for raw, public in metrics.items():
            value = entry.get(raw)
            if type(value) in (int, float) and 0 <= value <= 1:
                readings[public] = round(value, 4)
        if readings:
            projected[role] = {"source": _SOURCES[source], **readings}
    return projected


def read_protected_quota(deployment: Mapping) -> dict[str, dict]:
    """Read only the fixed administrator-owned summary for this deployment."""
    root, sid = deployment.get("protected_config_root"), deployment.get("service_sid")
    if not isinstance(root, str) or not root or not isinstance(sid, str) or not sid:
        return {}
    path = Path(root) / "quotas.json"
    try:
        from .admin_auth import verify_protected_path
    except ImportError:
        return {}
    try:
        if not path.is_file() or not verify_protected_path(path, service_sid=sid, private=True, exact_trust=True):
            return {}
        with path.open("rb") as stream:
            raw = stream.read(MAX_SUMMARY_BYTES + 1)
        if len(raw) > MAX_SUMMARY_BYTES:
            return {}
        return project_quota(json.loads(raw))
    except (OSError, ValueError, RecursionError):
        return {}
