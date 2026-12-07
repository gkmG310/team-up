"""Verify and hold the immutable installed Node toolchain."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
import hashlib
import json
from pathlib import Path

from .admin_auth import verify_protected_path
from .worktree_acl import (
    _ADMINS, _FILE_ALL_ACCESS, _READ_CONTROL, _READ_EXECUTE, _SYSTEM,
    _open, _read_acl, hold_closed_file,
)

_ALL_APPLICATION_PACKAGES = "S-1-15-2-1"
_FILES = ("node.exe", "verifier_vite_bridge.cjs")


def uses_node(material: Mapping) -> bool:
    return any(check["command"][0].casefold() in ("node", "node.exe") for check in material.get("checks", ()))


def _baseline(verifier_sid: str) -> list[tuple[str, int, int]]:
    return sorted([
        (_SYSTEM, _FILE_ALL_ACCESS, 3), (_ADMINS, _FILE_ALL_ACCESS, 3),
        (_ALL_APPLICATION_PACKAGES, _READ_EXECUTE, 3), (verifier_sid, _READ_EXECUTE, 3),
    ])


@contextmanager
def pinned_toolchain(deployment_root: Path, verifier_sid: str):
    root = deployment_root / "verifier-node"
    pin_path = deployment_root / "verifier-config" / "node-pins.json"
    if (not verify_protected_path(root)
            or not verify_protected_path(pin_path, service_sid=verifier_sid, private=True, exact_trust=True)):
        raise PermissionError("verifier_node_acl_unverified")
    baseline = _baseline(verifier_sid)
    trusted_owners = {_SYSTEM, _ADMINS}
    with _open(root, access=_READ_CONTROL) as (handle, directory):
        owner, protected, entries = _read_acl(handle)
        if not directory or not protected or owner not in trusted_owners or entries != baseline:
            raise PermissionError("verifier_node_acl_unverified")
    if {child.name for child in root.iterdir()} != set(_FILES):
        raise PermissionError("verifier_node_material_unverified")
    pins = json.loads(pin_path.read_text(encoding="ascii"))
    if not isinstance(pins, dict) or set(pins) != set(_FILES):
        raise PermissionError("verifier_node_material_unverified")
    inherited = sorted((sid, rights, 0x10) for sid, rights, _ in baseline)
    with ExitStack() as holds:
        for name in _FILES:
            file = root / name
            holds.enter_context(hold_closed_file(file))
            with _open(file, access=_READ_CONTROL) as (handle, directory):
                owner, protected, entries = _read_acl(handle)
                if directory or protected or owner not in trusted_owners or entries != inherited:
                    raise PermissionError("verifier_node_acl_unverified")
            with file.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if pins[name] != actual:
                raise PermissionError("verifier_node_material_unverified")
        yield root / _FILES[0], root / _FILES[1]
