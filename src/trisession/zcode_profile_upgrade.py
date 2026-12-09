"""Carry an authenticated desktop's verified Z-Code settings into a new install."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

from . import cc_switch_engine as paths, model_probe, worktree_acl
from .admin_auth import verify_protected_path

_RETIRED = re.compile(r"TeamUpR9SixProd-[a-f0-9]{8}-retired(?:-\d{14})?")
_CONFIG = Path(".zcode/v2/provider_config.json")
_STATUS = Path("host-credentials-status.json")
_TRUSTED_OWNERS = {"S-1-5-32-544", "S-1-5-18"}
_SOURCE_ERRORS = (OSError, TypeError, ValueError, RuntimeError, RecursionError)


def _owner_is_system_or_admin(path):
    with worktree_acl._open(path, access=0x20000) as (handle, _):
        return worktree_acl._read_acl(handle)[0] in _TRUSTED_OWNERS


def _read_pair(root, desktop_sid):
    profile = root / "zcode-profile"
    descriptor = root / "public/headless-runner.json"
    if (not verify_protected_path(root) or not _owner_is_system_or_admin(root)
            or not verify_protected_path(descriptor)
            or not _owner_is_system_or_admin(profile)):
        return None
    runner = json.loads(paths._pinned_read_bytes(descriptor, expected_root=root, max_bytes=128 * 1024))
    if not isinstance(runner, dict) or runner.get("desktopSid") != desktop_sid:
        return None
    lineage = (profile, profile / ".zcode", profile / ".zcode/v2", profile / _CONFIG, profile / _STATUS)
    if not all(verify_protected_path(part, service_sid=desktop_sid, private=True, exact_trust=True)
               for part in lineage):
        return None
    # Decode for integrity verification, then write the exact bytes read from the pinned files.
    status_raw = paths._pinned_read_bytes(profile / _STATUS, expected_root=profile, max_bytes=64 * 1024)
    status = json.loads(status_raw)
    if not isinstance(status, dict) or status.get("schema") != "teamup.host_credential_status.v1":
        return None
    config_raw = paths._pinned_read_bytes(profile / _CONFIG, expected_root=profile, max_bytes=2 * 1024 * 1024)
    data = json.loads(config_raw)
    selected = model_probe._zcode_provider_selection(data)
    if data is None or model_probe._verified_zcode_selection(selected, status, data=data) is None:
        return None
    return config_raw, status_raw


def newest_verified_pair(program_data, desktop_sid):
    roots = (Path(program_data),) if isinstance(program_data, (str, Path)) else tuple(Path(r) for r in program_data)
    candidates = []
    seen = set()
    for base in roots:
        key = os.path.normcase(os.path.abspath(base))
        if key in seen:
            continue
        seen.add(key)
        paths._assert_no_reparse_ancestors(base)
        for root in base.iterdir():
            if not _RETIRED.fullmatch(root.name):
                continue
            status_path = root / "zcode-profile" / _STATUS
            try:
                paths._assert_no_reparse_ancestors(status_path)
                candidates.append((status_path.stat().st_mtime_ns, root))
            except OSError:
                continue
    for _, root in sorted(candidates, reverse=True):
        try:
            pair = _read_pair(root, desktop_sid)
        except _SOURCE_ERRORS:
            continue
        if pair is not None:
            return pair
    return None


def inherit(program_data, new_root, desktop_sid):
    dest = new_root / "zcode-profile"
    raw = newest_verified_pair(program_data, desktop_sid)
    if raw is None:
        return False
    if (not verify_protected_path(dest, private=True, exact_trust=True)
            or not _owner_is_system_or_admin(dest)
            or any(dest.iterdir())):
        raise PermissionError("unverified credential destination")
    with paths._pinned_open_dir(dest):
        written = []
        folders = []
        try:
            for folder in (dest / ".zcode", dest / _CONFIG.parent):
                folder.mkdir()
                folders.append(folder)
            for relative, data in zip((_CONFIG, _STATUS), raw, strict=True):
                target = dest / relative
                with target.open("xb") as out:
                    written.append(target)
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
        except OSError:
            for target in reversed(written):
                target.unlink(missing_ok=True)
            for folder in reversed(folders):
                folder.rmdir()
            raise
    return True

