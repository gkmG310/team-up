"""Candidate pin inspection and read-only upgrade status."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from .admin_auth import verify_protected_path
from .cc_switch_engine import _pinned_read_bytes

_TAG_RE = re.compile(r"^[a-f0-9]{8}$")
_HEX64_RE = re.compile(r"^[A-Fa-f0-9]{64}$")

UPGRADE_BLOCK_REASON = "upgrade_same_ledger_required"
_LEGACY_STATES = {"in_progress", "completed", "failed"}
_LEGACY_PHASES = {"retire_active", "install_candidate", "health_gate", "rollback_required"}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def default_journal_path(program_data: Path | str | None = None) -> Path:
    if program_data is not None:
        root = Path(program_data)
    else:
        from .admin_auth import protected_data_root

        root = protected_data_root()
    return root / "TeamUpR9SixUpgrade" / "teamup-upgrade-journal.json"


def verify_bundle_preflight(
    bundle_dir: Path | str,
    runtime_archive: Path | str,
    *,
    manifest_sha256: str,
    launcher_sha256: str,
    active_tag: str = "",
) -> dict[str, Any]:
    """Check launcher and manifest pins without giving permission to install or upgrade."""
    bundle = Path(bundle_dir)
    runtime = Path(runtime_archive)
    if not _HEX64_RE.fullmatch(str(manifest_sha256 or "")) or not _HEX64_RE.fullmatch(str(launcher_sha256 or "")):
        raise ValueError("external_pins_required")
    if not bundle.is_dir():
        raise FileNotFoundError("bundle_dir_missing")
    if not runtime.is_file():
        raise FileNotFoundError("runtime_archive_missing")

    manifest_path = bundle / "manifest.json"
    launcher_path = bundle / "Start-SixHostSharedPilot.ps1"
    if not manifest_path.is_file() or not launcher_path.is_file():
        raise FileNotFoundError("bundle_files_missing")

    manifest_bytes = _pinned_read_bytes(manifest_path, expected_root=bundle)
    launcher_bytes = _pinned_read_bytes(launcher_path, expected_root=bundle)
    actual_manifest_sha = hashlib.sha256(manifest_bytes).hexdigest().upper()
    actual_launcher_sha = hashlib.sha256(launcher_bytes).hexdigest().upper()
    if actual_manifest_sha != manifest_sha256.upper():
        raise ValueError("manifest_sha256_mismatch")
    if actual_launcher_sha != launcher_sha256.upper():
        raise ValueError("launcher_sha256_mismatch")

    manifest = json.loads(manifest_bytes.decode("utf-8-sig"))
    if not isinstance(manifest, Mapping) or manifest.get("production") is not True:
        raise ValueError("manifest_not_production")
    target_tag = str(manifest.get("tag") or "")
    if not _TAG_RE.fullmatch(target_tag):
        raise ValueError("manifest_tag_invalid")
    if active_tag and active_tag.strip().lower() == target_tag:
        raise ValueError("upgrade_tag_collision")

    return {
        "ok": True,
        "targetTag": target_tag,
        "manifestSha256": actual_manifest_sha,
        "launcherSha256": actual_launcher_sha,
        "bundleDir": str(bundle),
        "runtimeArchive": str(runtime),
    }


def build_upgrade_plan(
    *,
    bundle_dir: Path | str,
    runtime_archive: Path | str,
    manifest_sha256: str,
    launcher_sha256: str,
    active_tag: str = "",
) -> dict[str, Any]:
    """Inspect the available pins without marking a different ledger ready for upgrade."""
    preflight = verify_bundle_preflight(
        bundle_dir,
        runtime_archive,
        manifest_sha256=manifest_sha256,
        launcher_sha256=launcher_sha256,
        active_tag=active_tag,
    )
    return {
        "schema": "teamup.upgrade_plan.v1",
        "createdAt": _utc_now_iso(),
        "state": "blocked",
        "reason": UPGRADE_BLOCK_REASON,
        "activeTag": active_tag.strip().lower(),
        "targetTag": preflight["targetTag"],
        "manifestSha256": preflight["manifestSha256"],
        "launcherSha256": preflight["launcherSha256"],
        "phases": [],
        "rollbackAvailable": False,
    }


def _checked_tag(value: Any) -> str:
    return value if isinstance(value, str) and _TAG_RE.fullmatch(value) else ""


def read_upgrade_status(journal_path: Path | str | None = None) -> dict[str, Any]:
    """Report the upgrade guard and classify any historical journal with limited evidence."""
    path = Path(journal_path) if journal_path is not None else default_journal_path()
    status = {
        "schema": "teamup.upgrade_status.v1",
        "state": "blocked",
        "phase": "none",
        "activeTag": "",
        "targetTag": "",
        "rollbackAvailable": False,
        "reason": UPGRADE_BLOCK_REASON,
        "journalStatus": "absent",
        "lastError": "",
        "updatedAt": "",
    }
    try:
        attrs = path.lstat()
    except FileNotFoundError:
        return status
    except OSError:
        return {**status, "journalStatus": "unreadable"}
    if not stat.S_ISREG(attrs.st_mode):
        return {**status, "journalStatus": "untrusted"}
    if journal_path is None and (os.name != "nt" or not verify_protected_path(path)):
        return {**status, "journalStatus": "unverified"}

    try:
        raw = json.loads(_pinned_read_bytes(path, expected_root=path.parent).decode("utf-8-sig"))
        if (not isinstance(raw, Mapping) or raw.get("schema") != "teamup.upgrade_status.v1"
                or raw.get("state") not in _LEGACY_STATES or raw.get("phase") not in _LEGACY_PHASES):
            raise ValueError("unsupported journal")
        updated = datetime.fromisoformat(raw["updatedAt"].replace("Z", "+00:00"))
        if updated.tzinfo is None:
            raise ValueError("invalid journal timestamp")
    except OSError:
        return {**status, "journalStatus": "unreadable"}
    except (ValueError, TypeError, KeyError, AttributeError):
        return {**status, "journalStatus": "invalid"}

    return {
        **status,
        "journalStatus": "historical_unverified",
        "reportedState": raw["state"],
        "phase": raw["phase"],
        "activeTag": _checked_tag(raw.get("activeTag")),
        "targetTag": _checked_tag(raw.get("targetTag")),
        "updatedAt": updated.isoformat(),
    }


def build_heal_plan(status_card: Mapping[str, Any]) -> dict[str, Any]:
    """Plan non-destructive recovery actions while respecting High/Medium IL process separation."""
    services = status_card.get("services") if isinstance(status_card.get("services"), Mapping) else {}
    stopped_services = [
        name for name, st in services.items()
        if name in ("TeamUpCoordinator", "TeamUpSigner", "TeamUpVerifier") and st == "Stopped"
    ]
    desktop_actions: list[str] = []
    board = status_card.get("board") if isinstance(status_card.get("board"), Mapping) else {}
    runner = status_card.get("desktopRunner") if isinstance(status_card.get("desktopRunner"), Mapping) else {}
    if board.get("status") != "running":
        desktop_actions.append("Run TeamUpServiceControl.ps1 -Action Board from Medium IL desktop.")
    if runner.get("status") not in ("running", "not_configured"):
        desktop_actions.append("Run TeamUpServiceControl.ps1 -Action Start from Medium IL desktop.")
    lock_count = status_card.get("lockCount")
    handle_evidence = status_card.get("handleEvidence")
    handles_verified = isinstance(handle_evidence, Mapping) and handle_evidence.get("measured") is True
    return {
        "schema": "teamup.heal_plan.v1",
        "restartServices": stopped_services,
        "requiresCloseoutSeal": not handles_verified or type(lock_count) is not int or lock_count != 0,
        "desktopActionsRequired": desktop_actions,
        "canCompleteFromHighIlAlone": not desktop_actions,
    }
