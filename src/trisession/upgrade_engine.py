"""Phase 3 P0-3 preflight, journaled upgrade, rollback, and non-destructive heal planner."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import tempfile
from typing import Any

from .ops_engine import _redact_text, _sanitize_mapping

_TAG_RE = re.compile(r"^[a-f0-9]{8}$")
_HEX64_RE = re.compile(r"^[A-Fa-f0-9]{64}$")

UPGRADE_PHASES: tuple[str, ...] = (
    "preflight_verify",
    "retire_active",
    "install_candidate",
    "health_gate",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def default_journal_path(program_data: Path | str | None = None) -> Path:
    if program_data is not None:
        return Path(program_data) / "TeamUpR9SixUpgrade" / "teamup-upgrade-journal.json"
    pd = Path(r"C:\ProgramData") / "TeamUpR9SixUpgrade" / "teamup-upgrade-journal.json"
    if pd.exists():
        return pd
    return Path(tempfile.gettempdir()) / "teamup-workbench" / "teamup-upgrade-journal.json"


def _sha256_upper(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1048576):
            h.update(chunk)
    return h.hexdigest().upper()


def verify_bundle_preflight(
    bundle_dir: Path | str,
    runtime_archive: Path | str,
    *,
    manifest_sha256: str,
    launcher_sha256: str,
    active_tag: str = "",
) -> dict[str, Any]:
    """Verify candidate bundle pins before stopping services or retiring an active deployment."""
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

    actual_manifest_sha = _sha256_upper(manifest_path)
    actual_launcher_sha = _sha256_upper(launcher_path)
    if actual_manifest_sha != manifest_sha256.upper():
        raise ValueError("manifest_sha256_mismatch")
    if actual_launcher_sha != launcher_sha256.upper():
        raise ValueError("launcher_sha256_mismatch")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    if not isinstance(manifest, Mapping) or manifest.get("production") is not True:
        raise ValueError("manifest_not_production")
    target_tag = str(manifest.get("tag") or "").strip().lower()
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
    """Verify pins and construct an ordered journaled upgrade plan with explicit rollback target."""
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
        "state": "verified_ready",
        "activeTag": active_tag.strip().lower(),
        "targetTag": preflight["targetTag"],
        "manifestSha256": preflight["manifestSha256"],
        "launcherSha256": preflight["launcherSha256"],
        "phases": list(UPGRADE_PHASES),
        "rollbackTag": active_tag.strip().lower(),
    }


def record_upgrade_journal(journal_path: Path | str, state: Mapping[str, Any]) -> dict[str, Any]:
    path = Path(journal_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    safe = _sanitize_mapping({
        "schema": "teamup.upgrade_status.v1",
        "updatedAt": _utc_now_iso(),
        **dict(state),
    })
    raw = (json.dumps(safe, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".upg-journal-", suffix=".tmp", dir=str(path.parent))
    try:
        import os

        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
        os.replace(tmp_name, path)
    except Exception:
        try:
            Path(tmp_name).unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return safe


def read_upgrade_status(journal_path: Path | str | None = None) -> dict[str, Any]:
    """Read redacted upgrade state safely at Medium IL."""
    path = Path(journal_path) if journal_path is not None else default_journal_path()
    if not path.is_file():
        return {
            "schema": "teamup.upgrade_status.v1",
            "state": "idle",
            "phase": "none",
            "activeTag": "",
            "targetTag": "",
            "rollbackAvailable": False,
            "lastError": "",
            "updatedAt": "",
        }
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("invalid journal")
        return _sanitize_mapping({
            "schema": "teamup.upgrade_status.v1",
            "state": str(raw.get("state") or "idle"),
            "phase": str(raw.get("phase") or "none"),
            "activeTag": str(raw.get("activeTag") or ""),
            "targetTag": str(raw.get("targetTag") or ""),
            "rollbackAvailable": bool(raw.get("rollbackAvailable", False)),
            "lastError": _redact_text(raw.get("lastError") or ""),
            "updatedAt": str(raw.get("updatedAt") or ""),
        })
    except Exception as exc:
        return {
            "schema": "teamup.upgrade_status.v1",
            "state": "unknown",
            "phase": "none",
            "activeTag": "",
            "targetTag": "",
            "rollbackAvailable": False,
            "lastError": _redact_text(str(exc)),
            "updatedAt": "",
        }


def build_heal_plan(status_card: Mapping[str, Any]) -> dict[str, Any]:
    """Plan non-destructive recovery actions while respecting High/Medium IL process separation."""
    services = status_card.get("services") if isinstance(status_card.get("services"), Mapping) else {}
    stopped_services = [
        name for name, st in services.items()
        if st not in ("Running", "Missing")
    ]
    desktop_actions: list[str] = []
    board = status_card.get("board") if isinstance(status_card.get("board"), Mapping) else {}
    runner = status_card.get("desktopRunner") if isinstance(status_card.get("desktopRunner"), Mapping) else {}
    if board.get("status") != "running":
        desktop_actions.append("Run TeamUpServiceControl.ps1 -Action Board from Medium IL desktop.")
    if runner.get("status") != "running":
        desktop_actions.append("Run TeamUpServiceControl.ps1 -Action Start from Medium IL desktop.")
    lock_count = int(status_card.get("lockCount") or 0)
    return {
        "schema": "teamup.heal_plan.v1",
        "restartServices": stopped_services,
        "requiresCloseoutSeal": lock_count > 0,
        "desktopActionsRequired": desktop_actions,
        "canCompleteFromHighIlAlone": not desktop_actions,
    }
