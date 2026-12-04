"""Read-only host binding checks and verified recovery of previous profile rewires."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from typing import Any

from .admin_auth import verify_protected_path
from .cc_switch_engine import (
    _assert_no_reparse_ancestors,
    _atomic_write_bytes,
    _pinned_read_bytes,
    desktop_profile_io,
)
from .ops_engine import ALL_HOSTS, OPTIONAL_HOSTS

_HOST_TARGETS: dict[str, tuple[str, ...]] = {
    "codex": (".codex/config.toml",),
    "antigravity": (".gemini/antigravity/mcp_config.json",),
    "opencode": (".config/opencode/opencode.json",),
    "kimicode": (".kimi/config.toml", ".kimi-code/config.toml"),
    "kimiwork": (".kimi/plugins/teamup.json",),
    "dsh": ("AppData/Roaming/deepseek-harness/dsh-shared-config.json",),
    "zcode": (".zcode/config.json",),
}

_PRELOAD_MARKERS: dict[str, tuple[str, ...]] = {
    "opencode": ("opencode-config.json", "preload/opencode-config.json"),
    "dsh": ("dsh-shared-config.json", "preload/dsh-shared-plugin.tgz"),
    "kimicode": ("plugins/kimicode/kimi.plugin.json", "preload/kimicode/kimi.plugin.json"),
    "kimiwork": ("plugins/kimiwork/kimi.plugin.json", "preload/kimiwork/kimi.plugin.json"),
    "antigravity": ("plugins/antigravity/teamupagr9pilot/plugin.json", "preload/teamupagr9pilot/plugin.json"),
    "codex": ("coordinator-client.json",),
    "zcode": ("headless-runner.json",),
}
_REWIRE_BLOCK_REASON = "rewire_native_activation_unverified"
_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _resolve_config_path(home: Path, host: str) -> Path:
    paths = [home / rel for rel in _HOST_TARGETS[host]]
    return next((path for path in paths if os.path.lexists(path)), paths[0])


def inspect_hosts(
    home_dir: Path | str | None = None,
    *,
    public_dir: Path | str | None = None,
    extra_hosts: Iterable[str] = (),
) -> dict[str, Any]:
    """Check readable non-reparse profile files and preload availability separately."""
    home = Path(home_dir).absolute() if home_dir is not None else Path.home()
    pub = Path(public_dir).absolute() if public_dir is not None else None
    extras = set(extra_hosts)
    zcode_enrolled = False
    runner = pub / "headless-runner.json" if pub is not None else None
    if runner is not None and verify_protected_path(runner):
        try:
            pins = json.loads(_pinned_read_bytes(runner, expected_root=pub))
            zpin = pins.get("cli", {}).get("zcode")
            if isinstance(zpin, dict) and all(
                    isinstance(zpin.get(field), str) and _SHA256_RE.fullmatch(zpin[field])
                    for field in ("sha256", "entrySha256", "providerSha256")):
                zcode_enrolled = True
                extras.add("zcode")
        except (AttributeError, OSError, ValueError):
            pass
    host_list = list(ALL_HOSTS) + [host for host in OPTIONAL_HOSTS if host in extras]
    results: dict[str, Any] = {}
    counts = {"synced": 0, "drifted": 0, "missing": 0, "unverified": 0}

    with desktop_profile_io():
        for host in host_list:
            if host == "zcode" and pub is not None:
                from .model_probe import read_verified_zcode_selection

                profile = pub.parent / "zcode-profile"
                config = profile / ".zcode" / "v2" / "provider_config.json"
                configured = os.path.lexists(config)
                try:
                    _assert_no_reparse_ancestors(config)
                    verified = zcode_enrolled and configured and read_verified_zcode_selection(profile) is not None
                    safe_path = True if configured else None
                except (OSError, ValueError):
                    verified, safe_path = False, False
                status = "drifted" if safe_path is False else ("unverified" if configured else "missing")
                counts[status] += 1
                results[host] = {
                    "host": host, "status": status, "configExists": configured,
                    "reparseSafe": safe_path, "preloadReady": zcode_enrolled, "bindingVerified": False,
                    "credentialsVerified": verified,
                    "driftedFields": [] if verified else ["isolated_credential_unverified"],
                }
                continue
            target = _resolve_config_path(home, host)
            preload = pub is not None and any(
                path.is_file() and verify_protected_path(path)
                for path in (pub / name for name in _PRELOAD_MARKERS[host])
            )
            present = os.path.lexists(target)
            status = "missing"
            trusted = None
            fields = []
            if present:
                try:
                    _pinned_read_bytes(target, expected_root=home)
                    status = "unverified"
                    trusted = True
                    if pub is not None and not preload:
                        fields.append("preload_unverified")
                except (OSError, ValueError):
                    status = "drifted"
                    trusted = False
                    fields.append("untrusted_or_unreadable_path")
            counts[status] += 1
            results[host] = {
                "host": host,
                "status": status,
                "configExists": present,
                "reparseSafe": trusted,
                "preloadReady": preload,
                "bindingVerified": False,
                "driftedFields": fields,
            }
    return {
        "schema": "teamup.host_rewire_status.v1",
        "checkedAt": _utc_now_iso(),
        "hosts": results,
        "summary": {"total": len(host_list), **counts, "allSynced": counts["synced"] == len(host_list)},
        "applyAvailable": False,
        "applyReason": _REWIRE_BLOCK_REASON,
    }


def plan_rewire(
    home_dir: Path | str,
    public_dir: Path | str,
    *,
    hosts: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Report whether a protected, native host update can be planned."""
    selected = list(hosts) if hosts is not None else ["opencode", "dsh"]
    if any(host not in _HOST_TARGETS for host in selected):
        raise ValueError("unsupported_rewire_host")
    return {
        "schema": "teamup.host_rewire_plan.v1",
        "createdAt": _utc_now_iso(),
        "state": "blocked",
        "reason": _REWIRE_BLOCK_REASON,
        "hosts": selected,
        "operations": [],
    }


def apply_rewire(
    home_dir: Path | str,
    public_dir: Path | str,
    *,
    hosts: Iterable[str] | None = None,
    backup_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Refuse profile changes without a demonstrated native activation contract."""
    plan = plan_rewire(home_dir, public_dir, hosts=hosts)
    return {"ok": False, "code": plan["reason"], "rolledBack": False, "applied": []}


def rollback_rewire(backup_dir: Path | str, *, home_dir: Path | str | None = None) -> dict[str, Any]:
    """Only restore entries whose backup and current bytes have recorded SHA-256 evidence."""
    backup_root = Path(backup_dir).absolute()
    home = Path(home_dir).absolute() if home_dir is not None else Path.home()
    restored = 0
    phase = "rewire_journal_unreadable"
    try:
        with desktop_profile_io():
            _assert_no_reparse_ancestors(backup_root)
            _assert_no_reparse_ancestors(home)
            journal_file = backup_root / "journal.json"
            if not os.path.lexists(journal_file):
                return {"ok": False, "code": "rewire_journal_missing", "restoredCount": 0}
            journal = json.loads(_pinned_read_bytes(journal_file, expected_root=backup_root))
            phase = "rewire_journal_invalid"
            if (not isinstance(journal, Mapping) or journal.get("schema") != "teamup.host_rewire_journal.v1"
                    or not isinstance(journal.get("homeRoot"), str)
                    or Path(journal["homeRoot"]) != home
                    or not isinstance(journal.get("entries"), list) or not journal["entries"]):
                raise ValueError(phase)

            changes: list[tuple[Path, bytes, str]] = []
            seen: set[str] = set()
            for item in journal["entries"]:
                phase = "rewire_journal_invalid"
                if (not isinstance(item, Mapping) or not isinstance(item.get("host"), str)
                        or item["host"] not in _HOST_TARGETS or item["host"] in seen
                        or not isinstance(item.get("targetPath"), str)
                        or not isinstance(item.get("backupPath"), str)
                        or type(item.get("existed")) is not bool):
                    raise ValueError(phase)
                host = item["host"]
                seen.add(host)
                target = Path(item["targetPath"])
                backup = backup_root / f"{host}.bak"
                if target not in {home / rel for rel in _HOST_TARGETS[host]} or Path(item["backupPath"]) != backup:
                    raise ValueError(phase)
                _assert_no_reparse_ancestors(target)
                phase = "rewire_backup_unverified"
                before = item.get("originalSha256")
                data = _pinned_read_bytes(backup, expected_root=backup_root)
                if not item["existed"]:
                    if before != "" or data:
                        raise ValueError(phase)
                    if os.path.lexists(target):
                        phase = "rewire_rollback_created_file_requires_recovery"
                        raise ValueError(phase)
                    continue
                if not isinstance(before, str) or hashlib.sha256(data).hexdigest() != before:
                    raise ValueError(phase)

                phase = "rewire_current_config_unverified"
                current = hashlib.sha256(_pinned_read_bytes(target, expected_root=home)).hexdigest()
                if current == before:
                    continue
                after = item.get("appliedSha256")
                if not isinstance(after, str) or not _SHA256_RE.fullmatch(after) or current != after:
                    raise ValueError(phase)
                changes.append((target, data, current))

            # Validate every backup and all current versions before touching a profile.
            for target, data, current in reversed(changes):
                phase = "rewire_current_config_unverified"
                if hashlib.sha256(_pinned_read_bytes(target, expected_root=home)).hexdigest() != current:
                    raise ValueError(phase)
                phase = "rewire_restore_unverified"
                _atomic_write_bytes(target, data, expected_root=home, owner_only_dacl=True)
                if _pinned_read_bytes(target, expected_root=home) != data:
                    raise ValueError(phase)
                restored += 1
    except (OSError, ValueError):
        return {"ok": False, "code": phase, "restoredCount": restored}
    return {"ok": True, "restoredCount": restored}
