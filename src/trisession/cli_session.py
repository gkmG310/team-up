"""Publish a per-process Team Up CLI endpoint to the local desktop user."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile

from . import cc_switch_engine as paths, worktree_acl
from .admin_auth import verify_protected_path


def publish(port: int, deployment_id: str, token: str, script: Path) -> None:
    root = Path(os.environ["LOCALAPPDATA"]) / "TeamUp"
    if not root.is_absolute():
        raise PermissionError("cli_session_invalid_location")
    sid = paths._current_user_sid()
    if not sid:
        raise PermissionError("cli_session_identity_unavailable")
    paths._ensure_dir_pinned(root, owner_only_dacl=True)
    if not verify_protected_path(root, service_sid=sid):
        raise PermissionError("cli_session_parent_unverified")
    python = Path(sys.executable)
    if any(c in str(path) for path in (python, script) for c in '%!"\r\n'):
        raise ValueError("cli_launcher_path_invalid")
    if not all(verify_protected_path(path) for path in (python, script)):
        raise PermissionError("cli_launcher_unverified")
    launcher = f'@echo off\r\nsetlocal DisableDelayedExpansion\r\n"{python}" -I -S -B "{script}" %*\r\n'
    session = {
        "schema": "teamup.cli_session.v1", "port": port, "deploymentId": deployment_id,
        "pid": os.getpid(), "token": token, "issuedAt": datetime.now(timezone.utc).isoformat(),
    }
    with paths._pinned_open_dir(root):
        with worktree_acl._open(root, access=0x20000) as (handle, _):
            if worktree_acl._read_acl(handle)[0] != sid:
                raise PermissionError("cli_session_parent_owner_mismatch")
        # The existing TeamUp folder may grant read access to local app users.
        # No bytes are written until the staging directory has private inheritance.
        with tempfile.TemporaryDirectory(prefix=".cli-stage-", dir=root) as raw:
            stage = Path(raw)
            paths._set_owner_only_dacl(stage, is_dir=True)
            check_acl(stage, sid, flags=3)
            for name, data in (("teamup.cmd", launcher.encode("utf-8")),
                               ("cli-session.json", json.dumps(session).encode("ascii"))):
                target = root / name
                paths._assert_no_reparse_ancestors(target)
                staged = stage / name
                paths._atomic_write_bytes(staged, data, expected_root=stage)
                check_acl(staged, sid, flags=0)
                os.replace(staged, target)
                check_acl(target, sid, flags=0)


def check_acl(path: Path, sid: str, *, flags: int) -> None:
    with worktree_acl._open(path, access=0x20000) as (handle, _):
        owner, protected, entries = worktree_acl._read_acl(handle)
    expected = [(sid, 0x1F01FF, flags), ("S-1-5-18", 0x1F01FF, flags)]
    if owner != sid or not protected or entries != sorted(expected):
        raise PermissionError("cli_session_acl_invalid")
