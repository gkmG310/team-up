"""The installed, signed Node toolchain and its per-verifier-lease RX grant."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager, ExitStack
import hashlib
import json
from pathlib import Path
import re

from .admin_auth import verify_protected_path
from .worktree_acl import (
    _ADMINS, _FILE_ALL_ACCESS, _READ_CONTROL, _READ_EXECUTE, _SYSTEM, _WRITE_DAC,
    _check_ntfs, _open, _read_acl, _set_acl, hold_closed_file,
)

_DIRECTORY = "verifier-node"
_FILES = ("node.exe", "verifier_vite_bridge.cjs")
_PACKAGE_SID = re.compile(r"S-1-15-2(?:-[0-9]+){7}")


def uses_node(material: Mapping) -> bool:
    return any(check["command"][0].casefold() in ("node", "node.exe") for check in material.get("checks", ()))


def _baseline(coordinator_sid: str, verifier_sid: str) -> list[tuple[str, int, int]]:
    if (coordinator_sid == verifier_sid
            or any(not re.fullmatch(r"S-1-5-21(?:-[0-9]+){4}", sid) for sid in (coordinator_sid, verifier_sid))):
        raise PermissionError("verifier_node_identity_unverified")
    return [
        (_SYSTEM, _FILE_ALL_ACCESS, 3), (_ADMINS, _FILE_ALL_ACCESS, 3),
        (coordinator_sid, _READ_EXECUTE, 3), (verifier_sid, _READ_EXECUTE, 3),
        (coordinator_sid, _READ_EXECUTE | _WRITE_DAC, 0),
    ]


def _read_root(handle, directory, baseline) -> set[str]:
    owner, protected, entries = _read_acl(handle)
    if (not directory or not protected or owner not in {_SYSTEM, _ADMINS}
            or not set(baseline).issubset(entries)):
        raise PermissionError("verifier_node_acl_unverified")
    leases = set()
    for sid, rights, flags in set(entries) - set(baseline):
        if not _PACKAGE_SID.fullmatch(sid) or rights != _READ_EXECUTE or flags != 3:
            raise PermissionError("verifier_node_acl_unverified")
        leases.add(sid)
    if len(leases) > 1 or len(entries) != len(baseline) + len(leases):
        raise PermissionError("verifier_node_acl_unverified")
    return leases


def _verify_files(root: Path, baseline, leases: set[str], *, transition_sid: str | None = None) -> None:
    if {child.name for child in root.iterdir()} != set(_FILES):
        raise PermissionError("verifier_node_material_unverified")
    expected = sorted([(sid, rights, 0x10) for sid, rights, flags in baseline if flags == 3]
                      + [(sid, _READ_EXECUTE, 0x10) for sid in leases])
    for name in _FILES:
        with _open(root / name, access=_READ_CONTROL) as (handle, directory):
            owner, protected, entries = _read_acl(handle)
            if transition_sid is not None:
                ace = (transition_sid, _READ_EXECUTE, 0x10)
                entries = [row for row in entries if row != ace] if entries.count(ace) == 1 else entries
                accepted = [row for row in expected if row != ace]
            else:
                accepted = expected
            if directory or protected or owner not in {_SYSTEM, _ADMINS} or entries != accepted:
                raise PermissionError("verifier_node_acl_unverified")


def require_installed(deployment: Mapping) -> None:
    root = Path(deployment["state_root"]).parent / _DIRECTORY
    if not verify_protected_path(root, service_sid=deployment["service_sid"]):
        raise PermissionError("verifier_node_acl_unverified")


def lease_access(deployment: Mapping, package_sid: str, *, grant: bool) -> None:
    """The Coordinator alters only the protected root's inherited RX ACEs."""
    if not _PACKAGE_SID.fullmatch(package_sid):
        raise PermissionError("verifier_node_identity_unverified")
    coordinator_sid = deployment["service_sid"]
    verifier_sid = deployment["verifier_client_sid"]
    root = Path(deployment["state_root"]).parent / _DIRECTORY
    _check_ntfs(root)
    if not verify_protected_path(root, service_sid=coordinator_sid):
        raise PermissionError("verifier_node_acl_unverified")
    baseline = _baseline(coordinator_sid, verifier_sid)
    with _open(root, access=_READ_CONTROL | _WRITE_DAC) as (handle, directory):
        leases = _read_root(handle, directory, baseline)
        if grant and leases - {package_sid}:
            raise PermissionError("verifier_node_previous_lease_not_revoked")
        updated = {package_sid} if grant else leases - {package_sid}
        try:
            _verify_files(root, baseline, updated)
            repair = False
        except PermissionError:
            # NTFS can persist the root ACL before all inherited children
            # are updated. Only this lease's exact RX ACE can be in transit.
            _verify_files(root, baseline, leases, transition_sid=package_sid)
            repair = True
        if updated != leases or repair:
            _set_acl(handle, baseline + [(sid, _READ_EXECUTE, 3) for sid in sorted(updated)])
        if _read_root(handle, directory, baseline) != updated:
            raise PermissionError("verifier_node_acl_unverified")
        _verify_files(root, baseline, updated)


@contextmanager
def pinned_toolchain(deployment_root: Path, coordinator_sid: str, verifier_sid: str, package_sid: str):
    root = deployment_root / _DIRECTORY
    if not verify_protected_path(root, service_sid=coordinator_sid):
        raise PermissionError("verifier_node_acl_unverified")
    baseline = _baseline(coordinator_sid, verifier_sid)
    with _open(root, access=_READ_CONTROL) as (handle, directory):
        leases = _read_root(handle, directory, baseline)
    if leases != {package_sid}:
        raise PermissionError("verifier_node_acl_unverified")
    _verify_files(root, baseline, leases)
    # The separate verifier-config ACL prevents Coordinator's narrowly
    # delegated runtime WRITE_DAC from rewriting the installed hashes.
    pin_path = deployment_root / "verifier-config" / "node-pins.json"
    if not verify_protected_path(pin_path, service_sid=verifier_sid, private=True, exact_trust=True):
        raise PermissionError("verifier_node_material_unverified")
    pins = json.loads(pin_path.read_text(encoding="ascii"))
    if not isinstance(pins, dict) or set(pins) != set(_FILES):
        raise PermissionError("verifier_node_material_unverified")
    with ExitStack() as holds:
        for name in _FILES:
            hold = root / name
            holds.enter_context(hold_closed_file(hold))
            with hold.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if pins[name] != actual:
                raise PermissionError("verifier_node_material_unverified")
        yield root / _FILES[0], root / _FILES[1]
