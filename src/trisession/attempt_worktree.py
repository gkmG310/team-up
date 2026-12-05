"""Service-owned Git worktrees and immutable handback commits."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
from threading import Timer
from time import monotonic
import unicodedata


_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_BRANCH = re.compile(r"teamup/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/a[1-9][0-9]*\Z")

_HEADLESS_CACHE_FILES = {
    b"__pycache__": re.compile(rb"[^/]+\.py[co]"),
    b".pytest_cache": re.compile(rb"\.gitignore|cachedir\.tag|readme\.md|v/cache/(?:lastfailed|nodeids|stepwise)"),
    b".mypy_cache": re.compile(
        rb"\.gitignore|cachedir\.tag|[0-9]+\.[0-9]+/(?:cache(?:\.[0-9]+)?\.db(?:-(?:wal|shm|journal))?|"
        rb"@plugins_snapshot\.json|(?:[^/]+/)*[^/]+(?:\.(?:data|meta)\.(?:json|ff)|\.deps\.json))"
    ),
    b".ruff_cache": re.compile(rb"\.gitignore|cachedir\.tag|[0-9]+\.[0-9]+\.[0-9]+(?:[-+][a-z0-9.-]+)?/[0-9]+"),
}


class GitOutputLimitError(ValueError):
    """A bounded read produced more bytes than requested."""


def _git_binary() -> str:
    if os.name != "nt":
        git = shutil.which("git")
        if git:
            return git
    else:
        for path in (Path("C:/Program Files/Git/cmd/git.exe"),
                     Path("C:/Program Files (x86)/Git/cmd/git.exe")):
            if path.is_file():
                return str(path)
    raise OSError("trusted Git executable not found")


def _git(repo: Path, *args: str, worktree: Path | None = None, metadata: Path | None = None,
         data: bytes | None = None, output_limit: int | None = None,
         deadline: float | None = None) -> bytes:
    env = {key: val for key, val in os.environ.items()
           if not key.upper().startswith(("GIT_", "XDG_CONFIG_HOME"))}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ATTR_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0",
               GIT_AUTHOR_NAME="Team up", GIT_AUTHOR_EMAIL="worktree@localhost",
               GIT_COMMITTER_NAME="Team up", GIT_COMMITTER_EMAIL="worktree@localhost",
               GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")
    cmd = [
        _git_binary(), "--no-replace-objects",
        "-c", f"core.hooksPath={repo / 'teamup-no-hooks'}",
        "-c", f"safe.directory={repo}", "-c", "core.fsmonitor=false",
        "-c", "core.autocrlf=false", "-c", "core.protectNTFS=true", "-c", "core.longpaths=true",
        "-c", "commit.gpgSign=false", "-c", "maintenance.auto=false",
        "-c", "gc.auto=0", "-c", "submodule.recurse=false",
    ]
    if worktree is not None:
        if metadata is None:
            raise ValueError("Git worktree metadata has not been validated")
        cmd.extend((f"--git-dir={metadata}", f"--work-tree={worktree}"))
    else:
        cmd.append(f"--git-dir={repo}")
    if output_limit is not None:
        if data and len(data) > 4 * 1024:
            raise ValueError("bounded Git read received excess input")
        timeout = 8 if deadline is None else deadline - monotonic()
        if timeout <= 0:
            raise OSError("Git read deadline expired")
        with subprocess.Popen([*cmd, *args], stdin=subprocess.PIPE if data else subprocess.DEVNULL,
                              stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, cwd=worktree or repo, env=env) as process:
            timer = Timer(max(0, deadline - monotonic()) if deadline is not None else timeout, process.kill)
            timer.start()
            try:
                if data:
                    process.stdin.write(data)
                    process.stdin.close()
                output = process.stdout.read(output_limit + 1)
                if len(output) > output_limit:
                    process.kill()
                    raise GitOutputLimitError("Git read exceeded output budget")
                if process.wait():
                    raise ValueError(f"Git worktree operation {args[0]} failed")
                return output
            finally:
                timer.cancel()
                timer.join()
    try:
        result = subprocess.run([*cmd, *args], input=data or b"", capture_output=True,
                                cwd=worktree or repo, env=env, timeout=60, check=False)
    except subprocess.TimeoutExpired as exc:
        raise OSError("Git worktree operation timed out") from exc
    if result.returncode:
        raise ValueError(f"Git worktree operation {args[0]} failed (exit {result.returncode})")
    return result.stdout


def _plain(path: Path, *, directory: bool) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"missing worktree path: {path.name}") from exc
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (not stat.S_ISDIR(info.st_mode) if directory else
                not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
        raise ValueError(f"invalid worktree {'directory' if directory else 'file'}: {path.name}")


def _directory(path: Path) -> Path:
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("worktree path must be absolute and canonical")
    for part in (*reversed(path.parents), path):
        _plain(part, directory=True)
    return path.resolve(strict=True)


def _repo(repo: Path) -> Path:
    repo = _directory(repo)
    _plain(repo / "config", directory=False)
    config = _git(repo, "config", "--file", str(repo / "config"), "--no-includes",
                  "--name-only", "--null", "--list").lower().split(b"\0")
    if any(name in (b"core.worktree", b"extensions.worktreeconfig")
           or name.startswith((b"filter.", b"include.", b"includeif.", b"remote."))
           for name in config):
        raise ValueError("staging Git repository has external configuration")
    for path in (repo / "objects" / "info" / "alternates",
                 repo / "objects" / "info" / "http-alternates", repo / "teamup-no-hooks"):
        if os.path.lexists(path):
            raise ValueError("staging Git repository has alternate objects or hooks")
    if _git(repo, "rev-parse", "--is-bare-repository").strip() != b"true":
        raise ValueError("the staging Git repository must be bare")
    return repo


def _ref(branch: str) -> str:
    if not _BRANCH.fullmatch(branch):
        raise ValueError("invalid attempt worktree branch")
    return f"refs/heads/{branch}"


def _commit(repo: Path, oid: str) -> str:
    if not _OID.fullmatch(oid):
        raise ValueError("worktree commit must be a full lowercase object ID")
    if (_git(repo, "cat-file", "-t", oid).strip() != b"commit"
            or _git(repo, "rev-parse", "--verify", oid).decode("ascii").strip() != oid):
        raise ValueError("worktree object does not identify the expected Git commit")
    return oid


def _safe_tree(repo: Path, commit: str) -> None:
    paths: dict[str, tuple[str, bool]] = {}
    for entry in _git(repo, "ls-tree", "-r", "-z", commit).split(b"\0"):
        if not entry:
            continue
        if not entry.startswith((b"100644 blob ", b"100755 blob ")):
            raise ValueError("staging worktree cannot contain links or Git submodules")
        if os.name != "nt":
            continue
        _, path = entry.split(b"\t", 1)
        parts = path.decode("utf-8").split("/")
        for index, part in enumerate(parts, 1):
            if (not part or part in (".", "..") or part.endswith((" ", ".")) or part.casefold() == ".git"
                    or re.search(r'[<>:"\\|?*\x00-\x1f]', part)
                    or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", part.split(".", 1)[0].rstrip())):
                raise ValueError("staging tree contains an invalid Windows path")
            name = "/".join(parts[:index])
            key = unicodedata.normalize("NFC", name).casefold()
            item = (name, index == len(parts))
            if key in paths and paths[key] != item:
                raise ValueError("staging tree contains colliding Windows paths")
            paths[key] = item


def create_worktree(repo: Path, root: Path, branch: str, base: str) -> None:
    repo = _repo(repo)
    _ref(branch)
    _commit(repo, base)
    _safe_tree(repo, base)
    parent = _directory(root.parent)
    if root != parent / root.name or repo == root or repo in root.parents or root in repo.parents:
        raise ValueError("worktree must be elsewhere than the staging Git repository")
    if os.path.lexists(root):
        raise ValueError("worktree allocation already exists")
    _git(repo, "worktree", "add", "--no-track", "-b", branch, "--", str(root), base)
    validate_worktree(repo, root, branch, base, commit=base)


def validate_worktree(repo: Path, root: Path, branch: str, base: str,
                      commit: str | None = None) -> None:
    _worktree_metadata(repo, root, branch, base, commit)


def _worktree_metadata(repo: Path, root: Path, branch: str, base: str,
                       commit: str | None = None) -> Path:
    repo = _repo(repo)
    root = _directory(root)
    if repo == root or repo in root.parents or root in repo.parents:
        raise ValueError("the staging Git repository and worktree overlap")
    ref = _ref(branch)
    _commit(repo, base)
    pointer = root / ".git"
    _plain(pointer, directory=False)
    line = pointer.read_text(encoding="utf-8").removesuffix("\n")
    if not line.startswith("gitdir: ") or "\n" in line:
        raise ValueError("invalid worktree Git metadata pointer")
    metadata = _directory(Path(line.removeprefix("gitdir: ")))
    if metadata.parent != repo / "worktrees":
        raise ValueError("worktree metadata points outside the staging repository")
    for name in ("HEAD", "gitdir", "commondir"):
        _plain(metadata / name, directory=False)
    if Path((metadata / "gitdir").read_text(encoding="utf-8").strip()) != pointer:
        raise ValueError("worktree metadata registered a different working directory")
    if (metadata / "commondir").read_text(encoding="utf-8").strip() != "../..":
        raise ValueError("invalid common Git directory")
    if _git(repo, "symbolic-ref", "HEAD", worktree=root, metadata=metadata).decode("ascii").strip() != ref:
        raise ValueError("worktree is no longer on its registered branch")
    current = _git(repo, "rev-parse", "--verify", ref).decode("ascii").strip()
    _commit(repo, current)
    _git(repo, "merge-base", "--is-ancestor", base, current)
    if commit is not None and current != commit:
        raise ValueError("worktree branch no longer matches the pinned object")
    return metadata


def _verify_tree_paths(root: Path) -> None:
    def onerror(error: OSError) -> None:
        raise error

    for parent_name, dirs, files in os.walk(root, onerror=onerror, followlinks=False):
        parent = Path(parent_name)
        for name in dirs + files:
            if name.casefold().rstrip(" .") == ".git" and (parent != root or name != ".git"):
                raise ValueError("nested Git working trees are not supported")
            _plain(parent / name, directory=name in dirs)


def _headless_cache_file(path: bytes) -> bool:
    normalized = path.lower()
    if normalized.endswith((b".pyc", b".pyo")):
        return True
    parts = normalized.split(b"/")
    return any(rule.fullmatch(b"/".join(parts[index + 1:]))
               for index, name in enumerate(parts[:-1])
               if (rule := _HEADLESS_CACHE_FILES.get(name)) is not None)


def _headless_untracked_files(repo: Path, root: Path, metadata: Path) -> list[bytes]:
    options = {"worktree": root, "metadata": metadata}
    ordinary = _git(repo, "ls-files", "--others", "--exclude-standard", "-z", "--", ".", **options)
    # Tools may write an ignore-everything file in a cache directory. Check
    # those directories without ignore rules to keep source and other files visible.
    cache_paths = [f":(glob,icase)**/{name.decode('ascii')}/**" for name in _HEADLESS_CACHE_FILES]
    under_caches = _git(repo, "ls-files", "--others", "-z", "--", *cache_paths, **options)
    paths = ordinary.split(b"\0") + under_caches.split(b"\0")
    return sorted({path for path in paths if path and not _headless_cache_file(path)})


def pin_worktree(
    repo: Path,
    root: Path,
    branch: str,
    base: str,
    *,
    verify=None,
    broker_receipt: str = "",
    before_ref_update=None,
) -> str:
    metadata = _worktree_metadata(repo, root, branch, base)
    _verify_tree_paths(root)
    ref = _ref(branch)
    if broker_receipt:
        if not re.fullmatch(r"teamup-headless-[a-f0-9]{20}\.json", broker_receipt):
            raise ValueError("invalid broker receipt filename")
        receipt = broker_receipt.encode("ascii")
        new = [path for path in _headless_untracked_files(repo, root, metadata) if path != receipt]
        _git(repo, "add", "-u", "--", ".", worktree=root, metadata=metadata)
        if new:
            _git(repo, "--literal-pathspecs", "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
                 worktree=root, metadata=metadata, data=b"\0".join(new) + b"\0")
        _git(repo, "add", "-f", "--", broker_receipt, worktree=root, metadata=metadata)
    else:
        _git(repo, "add", "-A", "--", ".", worktree=root, metadata=metadata)
    tree = _git(repo, "write-tree", worktree=root, metadata=metadata).decode("ascii").strip()
    pinned = _git(repo, "commit-tree", tree, "-p", base,
                  data=f"Team up handback {branch}\n".encode("ascii")).decode("ascii").strip()
    _commit(repo, pinned)
    _safe_tree(repo, pinned)
    if verify is not None:
        names = _git(repo, "diff-tree", "--no-renames", "--no-commit-id", "-r", "--name-only", "-z", base, pinned)
        verify(pinned, [name.decode("utf-8") for name in names.split(b"\0") if name])
    if callable(before_ref_update):
        before_ref_update()
    current = _git(repo, "rev-parse", "--verify", ref).decode("ascii").strip()
    if current != pinned:
        if current != base:
            raise ValueError("worktree branch has an existing different handback commit")
        _git(repo, "update-ref", ref, pinned, base)
    validate_worktree(repo, root, branch, base, commit=pinned)
    return pinned


def unpin_worktree_ref(
    repo: Path,
    root: Path,
    branch: str,
    base: str,
    *,
    expected_commit: str | None = None,
    broker_receipt: str,
) -> bool:
    """Restore a worktree branch ref and index to base if an uncommitted pin drifted."""
    repo = _repo(repo)
    metadata = _worktree_metadata(repo, root, branch, base)
    ref = _ref(branch)
    current = _git(repo, "rev-parse", "--verify", ref).decode("ascii").strip()
    rolled_back = False
    if current != base:
        if expected_commit is not None and current != expected_commit:
            raise ValueError("worktree branch no longer matches the uncommitted pin")
        identity = _git(repo, "show", "-s", "--format=%P%n%s", current).decode("utf-8").splitlines()
        if identity != [base, f"Team up handback {branch}"]:
            raise ValueError("worktree branch does not contain an uncommitted handback pin")
        if broker_receipt:
            _git(repo, "cat-file", "-e", f"{current}:{broker_receipt}")
        elif not expected_commit:
            raise ValueError("uncommitted native pin requires an exact reserved commit")
        _git(repo, "update-ref", ref, base, current)
        rolled_back = True
    _git(repo, "read-tree", base, worktree=root, metadata=metadata)
    validate_worktree(repo, root, branch, base, commit=base)
    return rolled_back


def pinned_file_sha256(repo: Path, commit: str, relative: str) -> str:
    repo = _repo(repo)
    _commit(repo, commit)
    path = PurePosixPath(relative)
    if (path.is_absolute() or relative != path.as_posix()
            or not path.parts or any(part in (".", "..") or ":" in part or "\\" in part
                                     for part in path.parts)):
        raise ValueError("invalid pinned artifact path")
    data = _git(repo, "cat-file", "blob", f"{commit}:{relative}")
    return hashlib.sha256(data).hexdigest()
