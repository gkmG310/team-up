"""Read an approved external worktree without executing Git in the user's repository."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
from time import monotonic
import uuid
import zlib

from .attempt_worktree import _commit, _directory, _git, _repo, _safe_tree
from .cli_trust import _hold_file

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_MAX_OBJECT_FILES = 250_000
_MAX_OBJECT_BYTES = 4 * 1024**3


class ProjectRepositoryError(ValueError):
    """Stable error suitable for returning to the workbench."""


def _external_path(raw: str) -> Path:
    if not isinstance(raw, str) or not raw or raw.startswith(("\\", "//")) or "\0" in raw:
        raise ProjectRepositoryError("project_repo_invalid")
    path = Path(raw)
    if not path.is_absolute() or path.parent == path or ".." in path.parts:
        raise ProjectRepositoryError("project_repo_invalid")
    if os.name == "nt":
        if not re.fullmatch(r"[A-Za-z]:", path.drive) or any(
                re.search(r'[<>:"|?*\x00-\x1f]', part) or part.endswith((".", " ")) or Path(part).is_reserved()
                for part in path.parts[1:]):
            raise ProjectRepositoryError("project_repo_invalid")
        for variable in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            protected = os.environ.get(variable)
            if protected and path.is_relative_to(Path(protected)):
                raise ProjectRepositoryError("project_repo_invalid")
        from .admin_auth import (
            _DEFAULT_PROTECTED_DATA_ROOT,
            _read_raw_configured_protected_data_root,
            allowed_protected_data_roots,
        )

        default_data = _DEFAULT_PROTECTED_DATA_ROOT
        default_norm = os.path.normcase(os.path.abspath(default_data))
        for pd_root in (default_data, Path(os.environ.get("ProgramData") or str(default_data))):
            if path.is_relative_to(pd_root):
                relative = path.relative_to(pd_root)
                if not relative.parts or relative.parts[0].casefold().startswith("teamup"):
                    raise ProjectRepositoryError("project_repo_invalid")
        extra_roots: list[Path] = list(allowed_protected_data_roots())
        raw_configured = _read_raw_configured_protected_data_root()
        if raw_configured:
            raw_path = Path(raw_configured)
            extra_roots.append(raw_path)
            try:
                real_raw = Path(os.path.realpath(raw_path))
                if real_raw.is_absolute():
                    extra_roots.append(real_raw)
            except OSError:
                pass
        for protected_root in extra_roots:
            if os.path.normcase(os.path.abspath(protected_root)) == default_norm:
                continue
            if path.is_relative_to(protected_root):
                raise ProjectRepositoryError("project_repo_invalid")
    return path


def _read(path: Path, limit: int) -> bytes:
    with _hold_file(path) as (stream, _):
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ProjectRepositoryError("project_repo_invalid")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ProjectRepositoryError("project_repo_invalid")
    return data


def _line(path: Path) -> str:
    value = _read(path, 32_768).decode("utf-8").rstrip("\r\n")
    if not value or any(ord(c) < 32 for c in value):
        raise ProjectRepositoryError("project_repo_invalid")
    return value


def _repository(workspace: str) -> tuple[Path, Path, str]:
    root = _directory(_external_path(workspace))
    _external_path(str(root))
    dot = root / ".git"
    mode = dot.lstat().st_mode
    if stat.S_ISDIR(mode):
        gitdir = common = _directory(dot)
    elif stat.S_ISREG(mode):
        # A linked checkout must point to its own registration, not an arbitrary
        # system path with a HEAD file. Git also records the reverse association.
        line = _line(dot)
        if not line.startswith("gitdir: "):
            raise ProjectRepositoryError("project_repo_invalid")
        raw_admin = line[len("gitdir: "):]
        admin = Path(raw_admin)
        if not admin.is_absolute():
            admin = Path(os.path.abspath(root / admin))
        gitdir = _directory(_external_path(str(admin)))
        _external_path(str(gitdir))
        common = gitdir.parent.parent
        if (gitdir.parent.name != "worktrees" or common.name != ".git"
                or _line(gitdir / "commondir").replace("\\", "/") != "../.."):
            raise ProjectRepositoryError("project_repo_invalid")
        raw_reverse = Path(_line(gitdir / "gitdir"))
        reverse = raw_reverse if raw_reverse.is_absolute() else gitdir / raw_reverse
        if Path(os.path.abspath(reverse)) != dot:
            raise ProjectRepositoryError("project_repo_invalid")
    else:
        raise ProjectRepositoryError("project_repo_invalid")
    _directory(common / "objects")
    _directory(common / "refs")
    head = _line(gitdir / "HEAD")
    if head.startswith("ref: "):
        name = head[len("ref: "):]
        if (not name.startswith("refs/heads/") or ".." in name or "@{" in name
                or re.search(r'[<>:"|?*\[\\^~\s\x7f]', name)
                or any(not p or p.startswith(".") or p.endswith((".", ".lock")) or Path(p).is_reserved()
                       for p in name.split("/"))):
            raise ProjectRepositoryError("project_repo_invalid")
        try:
            head = _line(common / name)
        except FileNotFoundError:
            matches = [line.split(b" ", 1)[0] for line in _read(common / "packed-refs", 16 * 1024**2).splitlines()
                       if line.partition(b" ")[2] == name.encode("utf-8")]
            if len(matches) != 1:
                raise ProjectRepositoryError("project_repo_invalid")
            head = matches[0].decode("ascii")
    if not _OID.fullmatch(head) or not head.strip("0"):
        raise ProjectRepositoryError("project_repo_invalid")
    return root, common, head


def _valid_commit(head: str, body: bytes) -> bool:
    first = body.partition(b"\n")[0]
    if not re.fullmatch(rb"tree [a-f0-9]{" + str(len(head)).encode("ascii") + rb"}", first):
        return False
    header = b"commit " + str(len(body)).encode("ascii") + b"\0"
    algorithm = "sha256" if len(head) == 64 else "sha1"
    return hashlib.new(algorithm, header + body, usedforsecurity=False).hexdigest() == head


def _index_contains(stream, oid: bytes) -> bool:
    # Git pack-index v1 interleaves offsets and names. v2 stores names in a
    # contiguous table. We only use it to select a pack; Git parses the pack
    # and the commit is independently content-hashed against the approved ID.
    width = len(oid)
    version = stream.read(8)
    v2 = version.startswith(b"\xfftOc")
    if v2 and version[4:] != b"\0\0\0\x02":
        raise ProjectRepositoryError("project_repo_invalid")
    start = 8 if v2 else 0
    bucket = oid[0]
    stream.seek(start + max(0, bucket - 1) * 4)
    low = int.from_bytes(stream.read(4), "big") if bucket else 0
    high = int.from_bytes(stream.read(4), "big")
    step = width if v2 else width + 4
    table = start + 1024 + (0 if v2 else 4)
    if high < low or high * step + start + 1024 > os.fstat(stream.fileno()).st_size:
        raise ProjectRepositoryError("project_repo_invalid")
    while low < high:
        mid = (low + high) // 2
        stream.seek(table + mid * step)
        found = stream.read(width)
        if found == oid:
            return True
        if found < oid:
            low = mid + 1
        else:
            high = mid
    return False


def _entries(path: Path):
    with os.scandir(path) as entries:
        for entry in entries:
            yield Path(entry.path)


def _verify_project_head(common: Path, head: str, scratch_parent: Path | None, service_sid: str | None) -> None:
    limit = 4 * 1024**2
    objects = common / "objects"
    loose = objects / head[:2] / head[2:]
    if os.path.lexists(loose):
        with _hold_file(loose) as (src, _):
            if os.fstat(src.fileno()).st_size > limit + 8192:
                raise ProjectRepositoryError("project_repo_preview_limit")
            decoder = zlib.decompressobj()
            try:
                data = decoder.decompress(src.read(limit + 8193), limit + 64)
            except zlib.error as exc:
                raise ProjectRepositoryError("project_repo_invalid") from exc
        header, sep, body = data.partition(b"\0")
        if len(data) >= limit + 64:
            raise ProjectRepositoryError("project_repo_preview_limit")
        if (not decoder.eof or decoder.unused_data or not sep
                or header != b"commit " + str(len(body)).encode("ascii") or not _valid_commit(head, body)):
            raise ProjectRepositoryError("project_repo_invalid")
        return
    packdir = _directory(objects / "pack")
    target = bytes.fromhex(head)
    for count, index in enumerate(_entries(packdir), start=1):
        if count > 4096:
            raise ProjectRepositoryError("project_repo_preview_limit")
        if not re.fullmatch(rf"pack-[0-9a-f]{{{len(head)}}}\.idx", index.name):
            continue
        with _hold_file(index) as (src, _):
            if not _index_contains(src, target):
                continue
            # No external config, hooks, alternates, pack indexes or links are
            # passed to Git. Only this matching pack and index enter the view.
            if service_sid is not None:
                from .admin_auth import verify_protected_path
                from .worktree_acl import _check_ntfs

                if scratch_parent is None or not service_sid:
                    raise ProjectRepositoryError("project_repo_scratch_untrusted")
                _check_ntfs(scratch_parent)
                if not verify_protected_path(scratch_parent, service_sid=service_sid, private=True):
                    raise ProjectRepositoryError("project_repo_scratch_untrusted")
            with tempfile.TemporaryDirectory(prefix=".project-head-", dir=scratch_parent) as temp:
                view = Path(temp) / "view.git"
                _init_bare(view, head)
                with _hold_file(index.with_suffix(".pack")) as (pack, _):
                    if os.fstat(pack.fileno()).st_size + os.fstat(src.fileno()).st_size > 256 * 1024**2:
                        raise ProjectRepositoryError("project_repo_preview_limit")
                    src.seek(0)
                    for stream, name in ((src, index.name), (pack, index.with_suffix(".pack").name)):
                        with (view / "objects" / "pack" / name).open("xb") as out:
                            shutil.copyfileobj(stream, out, length=1024 * 1024)
                if _git(view, "cat-file", "-t", head, output_limit=64).strip() != b"commit":
                    raise ProjectRepositoryError("project_repo_invalid")
                if not _valid_commit(head, _git(view, "cat-file", "commit", head, output_limit=limit)):
                    raise ProjectRepositoryError("project_repo_invalid")
                return
    raise ProjectRepositoryError("project_repo_invalid")


def inspect_project_repository(workspace: str, *, scratch_parent: Path | None = None,
                               service_sid: str | None = None) -> tuple[str, str]:
    """Resolve live HEAD from loose/packed refs without invoking local config or hooks."""
    try:
        root, common, head = _repository(workspace)
        _verify_project_head(common, head, scratch_parent, service_sid)
        return str(root), head
    except ProjectRepositoryError:
        raise
    except PermissionError as exc:
        raise ProjectRepositoryError("project_repo_unreadable") from exc
    except (OSError, ValueError) as exc:
        raise ProjectRepositoryError("project_repo_invalid") from exc


def inspect_deployment_repository(deployment: dict, workspace: str) -> tuple[str, str]:
    """Place any packed-object probe under the registered service's protected root."""
    staging = (deployment.get("attempt_worktree") or {}).get("staging_repo")
    if not staging:
        return inspect_project_repository(workspace, service_sid=deployment.get("service_sid"))
    return inspect_project_repository(workspace, scratch_parent=Path(staging).parent / "projects",
                                      service_sid=deployment.get("service_sid") or "")


def _snapshot_objects(source: Path, target: Path, oid_length: int) -> None:
    # The source is mutable and untrusted. Never pass its .git directory to
    # Git, including as an alternate. Copy object files only into a temporary
    # bare repository with our own config, refs, empty hooks and object info.
    objects = _directory(source / "objects")
    total_size = count = examined = 0
    deadline = monotonic() + 120
    for directory in _entries(objects):
        examined += 1
        if examined > _MAX_OBJECT_FILES * 2 or monotonic() >= deadline:
            raise ProjectRepositoryError("project_repo_import_limit")
        is_pack = directory.name == "pack"
        if not is_pack and not re.fullmatch("[0-9a-f]{2}", directory.name):
            continue
        _directory(directory)
        allowed = (rf"pack-[0-9a-f]{{{oid_length}}}\.(?:idx|pack)" if is_pack
                   else rf"[0-9a-f]{{{oid_length - 2}}}")
        dest = target / "objects" / directory.name
        dest.mkdir(exist_ok=True)
        for file in _entries(directory):
            examined += 1
            if examined > _MAX_OBJECT_FILES * 2 or monotonic() >= deadline:
                raise ProjectRepositoryError("project_repo_import_limit")
            if not re.fullmatch(allowed, file.name):
                continue
            count += 1
            with _hold_file(file) as (src, _):
                info = os.fstat(src.fileno())
                total_size += info.st_size
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ProjectRepositoryError("project_repo_invalid")
                if count > _MAX_OBJECT_FILES or total_size > _MAX_OBJECT_BYTES:
                    raise ProjectRepositoryError("project_repo_import_limit")
                with (dest / file.name).open("xb") as out:
                    copied = 0
                    while chunk := src.read(1024 * 1024):
                        copied += len(chunk)
                        if copied > info.st_size or monotonic() >= deadline:
                            raise ProjectRepositoryError("project_repo_import_limit")
                        out.write(chunk)
                    if copied != info.st_size:
                        raise ProjectRepositoryError("project_repo_invalid")


def _init_bare(path: Path, oid: str) -> None:
    path.mkdir()
    _git(path, "init", "--bare", "--quiet", "--template=",
         "--object-format=" + ("sha256" if len(oid) == 64 else "sha1"))


@contextmanager
def _import_workspace(parent: Path):
    # A newly published staging.git keeps its DACL across the same-volume move.
    # On Windows tempfile's mode 0700 installs OWNER RIGHTS on its descendants.
    # Create inside the checked projects root using ordinary NTFS inheritance.
    path = parent / (".project-import-" + uuid.uuid4().hex[:8])
    path.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        yield path
    finally:
        shutil.rmtree(path)


def import_project_repository(workspace: str, base_commit: str, staging_repo: Path,
                              *, scratch_parent: Path | None = None) -> None:
    """Import the approved commit into a caller-owned, ACL-protected project parent.

    Only the authenticated caller chooses staging_repo. No working directory,
    index, locks, refs, hooks, configs or files in the external repository are written.
    """
    if not isinstance(base_commit, str) or not _OID.fullmatch(base_commit):
        raise ProjectRepositoryError("worktree_base_mismatch")
    try:
        root, source, head = _repository(workspace)
        if str(root) != workspace or head != base_commit:
            raise ProjectRepositoryError("worktree_base_mismatch")
        parent = _directory(staging_repo.parent)
        if parent.is_relative_to(root) or parent.is_relative_to(source) or root.is_relative_to(staging_repo):
            raise ProjectRepositoryError("project_repo_invalid")
        exists = os.path.lexists(staging_repo)
        if exists:
            _repo(staging_repo)
        scratch = _directory(scratch_parent) if scratch_parent is not None else parent
        if scratch not in (parent, parent.parent) or scratch.is_relative_to(root) or scratch.is_relative_to(source):
            raise ProjectRepositoryError("project_repo_invalid")
        with _import_workspace(scratch) as tmp:
            view = tmp / "view.git"
            _init_bare(view, base_commit)
            _snapshot_objects(source, view, len(base_commit))
            _commit(view, base_commit)
            _safe_tree(view, base_commit)
            _git(view, "update-ref", "refs/heads/import", base_commit)
            bundle = tmp / "base.bundle"
            _git(view, "bundle", "create", str(bundle), "refs/heads/import")
            # A fetch from another local repo runs upload-pack via a shell on
            # Windows. The protected service desktop supports bundle plumbing.
            destination = staging_repo if exists else tmp / "staging.git"
            if not exists:
                from .attempt_worktree import enable_worktree_config

                _init_bare(destination, base_commit)
                enable_worktree_config(destination)
            _git(destination, "-c", "fetch.fsckObjects=true", "-c", "transfer.fsckObjects=true",
                 "bundle", "unbundle", str(bundle))
            _commit(destination, base_commit)
            _git(destination, "fsck", "--strict", "--no-reflogs", "--no-dangling", base_commit)
            if _repository(workspace) != (root, source, base_commit):
                raise ProjectRepositoryError("worktree_base_mismatch")
            _git(destination, "update-ref", "refs/heads/pilot-base", base_commit)
            if not exists:
                destination.rename(staging_repo)
    except ProjectRepositoryError:
        raise
    except PermissionError as exc:
        raise ProjectRepositoryError("project_repo_unreadable") from exc
    except (ValueError, OSError) as exc:
        raise ProjectRepositoryError("project_repo_invalid") from exc
