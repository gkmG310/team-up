"""Frozen project dependencies served from coordinator-owned directories."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import threading
import time
import uuid

from .cc_switch_engine import _pinned_open_dir, _pinned_read_bytes
from .dispatch_spec import normalize_readonly_mounts


_LOCKFILES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock")
_MAX_ENTRIES = 60_000
_MAX_BYTES = 512 * 1024**2
_MAX_FILE_BYTES = 128 * 1024**2
SYNC_SECONDS = 80
_REPARSE_TAG_MOUNT_POINT = 0xA0000003


class MountError(ValueError):
    """Stable mount state error with optional explicit rebind information."""

    def __init__(self, code, *, resolved_target=None):
        super().__init__(code)
        self.resolved_target = resolved_target


def _source_path(root, relative_or_absolute):
    from .project_repository import _external_path

    path = Path(relative_or_absolute)
    source = _external_path(str(path)) if path.is_absolute() else root / path
    info = source.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        try:
            target = str(source.resolve(strict=True))
            _external_path(target)
        except (OSError, ValueError, RuntimeError):
            target = None
        raise MountError("readonly_mount_source_reparse", resolved_target=target)
    if os.name == "nt":
        from .worktree_acl import _K32, _check_ntfs

        _check_ntfs(source)
        if _K32.GetDriveTypeW(source.anchor) != 3:
            raise MountError("readonly_mount_source_unverified")
    with _pinned_open_dir(source, expected_root=source if path.is_absolute() else root):
        return source


def _plain_source_entry(source, path):
    info = path.lstat()
    if not (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400):
        return path, info, False
    if os.name == "nt" and getattr(info, "st_reparse_tag", 0) not in (_REPARSE_TAG_MOUNT_POINT, 0xA000000C):
        raise MountError("readonly_mount_source_unverified")
    try:
        real = path.resolve(strict=True)
        if real == source or not real.is_relative_to(source):
            raise MountError("readonly_mount_source_unverified")
        return real, real.lstat(), True
    except RuntimeError:
        raise MountError("readonly_mount_source_unverified") from None


def _source_shape(root: Path, source: Path) -> str:
    def stat_row(path):
        info = path.lstat()
        if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
            raise MountError("readonly_mount_source_unverified")
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size

    with _pinned_open_dir(source, expected_root=source):
        listing = []
        for child in source.iterdir():
            path, _, linked = _plain_source_entry(source.resolve(strict=True), child)
            listing.append((child.name, str(path) if linked else "", stat_row(path)))
            if len(listing) > _MAX_ENTRIES:
                raise MountError("readonly_mount_source_too_large")
        material = [stat_row(root)[:2], stat_row(source), sorted(listing)]
        for parent in dict.fromkeys((source.parent, root)):
            for name in _LOCKFILES:
                path = parent / name
                if os.path.lexists(path):
                    material.append((str(path), hashlib.sha256(
                        _pinned_read_bytes(path, expected_root=parent, max_bytes=8 * 1024**2)
                    ).hexdigest()))
        return hashlib.sha256(json.dumps(material, separators=(",", ":")).encode("utf-8")).hexdigest()


def freeze_mounts(workspace: str, mounts) -> list[dict]:
    root = Path(workspace)
    deadline = time.monotonic() + SYNC_SECONDS
    try:
        with _pinned_open_dir(root, expected_root=root):
            frozen = []
            for candidate in normalize_readonly_mounts(mounts):
                source = _source_path(root, candidate["source"])
                shape = _source_shape(root, source)
                content = _copy_source(source, deadline=deadline)
                if shape != _source_shape(root, _source_path(root, candidate["source"])):
                    raise MountError("readonly_mount_source_changed")
                fingerprint = hashlib.sha256((shape + content).encode("ascii")).hexdigest()
                frozen.append({**candidate, "fingerprint": fingerprint, "contentSha256": content})
            return frozen
    except MountError:
        raise
    except (OSError, ValueError):
        raise MountError("readonly_mount_source_unverified") from None


def _copy_source(source: Path, destination: Path | None = None, *, deadline=None):
    entries = 0
    copied = 0
    proof = hashlib.sha256()
    if deadline is None:
        deadline = time.monotonic() + SYNC_SECONDS
    with _pinned_open_dir(source, expected_root=source):
        canonical = source.resolve(strict=True)

    def copy_dir(current, target, relative, ancestors, link_depth):
        nonlocal entries, copied
        if current in ancestors or len(ancestors) > 64 or link_depth > 8:
            raise MountError("readonly_mount_source_unverified")
        with _pinned_open_dir(current, expected_root=canonical):
            for child in sorted(current.iterdir(), key=lambda path: path.name):
                if time.monotonic() >= deadline:
                    raise MountError("readonly_mount_sync_timeout")
                entries += 1
                if entries > _MAX_ENTRIES:
                    raise MountError("readonly_mount_source_too_large")
                resolved, info, linked = _plain_source_entry(canonical, child)
                path = relative / child.name
                name = path.as_posix().encode("utf-8")
                output = target / child.name if target is not None else None
                proof.update(len(name).to_bytes(4, "big") + name)
                if stat.S_ISDIR(info.st_mode):
                    proof.update(b"D")
                    if output is not None:
                        output.mkdir()
                    copy_dir(resolved, output, path, (*ancestors, current), link_depth + int(linked))
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    remaining = min(_MAX_FILE_BYTES, _MAX_BYTES - copied)
                    if info.st_size > remaining:
                        raise MountError("readonly_mount_source_too_large")
                    data = _pinned_read_bytes(resolved, expected_root=canonical, max_bytes=remaining)
                    proof.update(b"F" + hashlib.sha256(data).digest())
                    copied += len(data)
                    if output is not None:
                        with output.open("xb") as stream:
                            stream.write(data)
                else:
                    raise MountError("readonly_mount_source_unverified")

    with _pinned_open_dir(source, expected_root=canonical):
        copy_dir(canonical, destination, Path(), (), 0)
    return proof.hexdigest()


def prepare_mirrors(private_pool: Path, project_id: str, workspace: str, mounts, acl):
    """Publish each mirror atomically after verifying its complete approved content."""
    mounts = normalize_readonly_mounts(mounts, frozen=True)
    mirrors = mirror_paths(private_pool, project_id, mounts)
    acl.require_protected(private_pool)
    project = private_pool / project_id
    project.mkdir(exist_ok=True)
    acl.require_protected(project)
    root = Path(workspace)
    deadline = time.monotonic() + SYNC_SECONDS
    pins = {}
    for item in mounts:
        mirror = Path(mirrors[item["target"]])
        source = _source_path(root, item["source"])
        shape = _source_shape(root, source)
        if os.path.lexists(mirror):
            acl.require_protected(mirror, tree=True)
            source_content = _copy_source(source, deadline=deadline)
            if _copy_source(mirror, deadline=deadline) != item["contentSha256"]:
                raise MountError("readonly_mount_digest_mismatch")
        else:
            stage = project / ("stage-" + uuid.uuid4().hex)
            stage.mkdir()
            try:
                acl.require_protected(stage)
                source_content = _copy_source(source, stage, deadline=deadline)
                if source_content != item["contentSha256"]:
                    raise MountError("readonly_mount_digest_mismatch")
                acl.set_mirror_access(stage)
                acl.require_protected(stage, tree=True)
                stage.rename(mirror)
            finally:
                if stage.exists():
                    shutil.rmtree(stage)
        fingerprint = hashlib.sha256((shape + source_content).encode("ascii")).hexdigest()
        if fingerprint != item["fingerprint"] or shape != _source_shape(root, _source_path(root, item["source"])):
            raise MountError("readonly_mount_source_changed")
        st = mirror.lstat()
        pins[item["target"]] = st.st_dev, st.st_ino
    return pins


def approval_mirrors_ready(service, deployment, card):
    """Start bounded copy outside the coordinator pipe loop; check only its pinned result here."""
    from .worktree_acl import WindowsWorktreeAcl

    draft = card["draft"]
    mounts = draft.get("readonlyMounts")
    if not mounts:
        return True
    pool = Path(deployment["attempt_worktree"]["staging_repo"]).parent / "readonly_mounts"
    key = (card["requestId"], card["displayedDigest"])
    jobs = service.__dict__.setdefault("_readonly_mount_jobs", {})
    now = time.monotonic()
    for job_key, job in tuple(jobs.items()):
        if job["state"] != "running" and now >= job["created"] + SYNC_SECONDS + 120:
            del jobs[job_key]
    job = jobs.get(key)
    acl = WindowsWorktreeAcl(deployment["service_sid"], deployment["dsh_medium_client_sid"])
    if job is None:
        if any(item["state"] == "running" for item in jobs.values()):
            return False
        job = {"state": "running", "created": now}
        jobs[key] = job

        def prepare():
            try:
                pins = prepare_mirrors(pool, draft["projectId"], draft["projectWorkspace"], mounts, acl)
                job.update(pins=pins, state="ready")
            except (OSError, ValueError) as exc:
                job.update(code=str(exc) if isinstance(exc, MountError) else "readonly_mount_source_unverified",
                           state="failed")

        threading.Thread(target=prepare, name="teamup-readonly-mount", daemon=True).start()
        return False
    if job["state"] == "running":
        return False
    if job["state"] == "failed":
        raise MountError(job["code"])
    mirrors = mirror_paths(pool, draft["projectId"], mounts)
    for target, mirror in mirrors.items():
        path = Path(mirror)
        acl.require_protected(path)
        st = path.lstat()
        if (st.st_dev, st.st_ino) != job["pins"][target]:
            raise MountError("readonly_mount_mirror_changed")
    return True


def mirror_paths(private_pool, project_id, mounts):
    if not isinstance(project_id, str) or not project_id.startswith("proj-") or not project_id[5:].isalnum():
        raise MountError("invalid_readonly_mounts")
    return {
        item["target"]: str(private_pool / project_id / item["fingerprint"])
        for item in normalize_readonly_mounts(mounts, frozen=True)
    }


@contextmanager
def _junction_handle(path: Path, *, write=False):
    from .worktree_acl import _K32

    access = 0x40000000 if write else 0
    handle = _K32.CreateFileW(str(path), access, 3, None, 3, 0x02200000, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield handle
    finally:
        _K32.CloseHandle(handle)


def _junction_control(path: Path, op: int, *, data: bytes | None = None):
    from .worktree_acl import _K32

    ioctl = _K32.DeviceIoControl
    ioctl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                      ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    ioctl.restype = wintypes.BOOL
    output = ctypes.create_string_buffer(16 * 1024)
    count = wintypes.DWORD()
    with _junction_handle(path, write=data is not None) as handle:
        if not ioctl(handle, op, data, len(data) if data else 0,
                     None if data else output, 0 if data else len(output), ctypes.byref(count), None):
            raise ctypes.WinError(ctypes.get_last_error())
    return output.raw[:count.value]


def verify_junction(path: Path, mirror: Path) -> None:
    try:
        raw = _junction_control(path, 0x900A8)  # FSCTL_GET_REPARSE_POINT
        tag, length, reserved, offset, size, printable, print_size = struct.unpack_from("<I6H", raw)
        expected = ("\\??\\" + str(mirror)).encode("utf-16-le")
        if (tag != _REPARSE_TAG_MOUNT_POINT or reserved != 0 or len(raw) != length + 8
                or offset != 0 or raw[16:16 + size] != expected
                or printable != size + 2 or raw[16 + printable:16 + printable + print_size] != str(mirror).encode("utf-16-le")
                or path.resolve(strict=True) != mirror.resolve(strict=True)):
            raise MountError("readonly_mount_tampered")
    except (OSError, ValueError, struct.error):
        raise MountError("readonly_mount_tampered") from None


def attach_junction(path: Path, mirror: Path) -> None:
    dest = ("\\??\\" + str(mirror)).encode("utf-16-le")
    printed = str(mirror).encode("utf-16-le")
    names = dest + b"\0\0" + printed + b"\0\0"
    raw = struct.pack("<I6H", _REPARSE_TAG_MOUNT_POINT, len(names) + 8, 0, 0, len(dest),
                      len(dest) + 2, len(printed)) + names
    path.mkdir()
    try:
        _junction_control(path, 0x900A4, data=raw)  # FSCTL_SET_REPARSE_POINT
    except OSError:
        path.rmdir()
        raise
    verify_junction(path, mirror)


def detach_junction(path: Path, mirror: Path) -> None:
    verify_junction(path, mirror)
    # RemoveDirectory removes the junction itself without following the target.
    path.rmdir()
