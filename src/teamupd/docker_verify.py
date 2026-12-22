"""Hardened Docker container verification runtime for remote pull workers (v0.8.2 P0-1).

Provides an isolated, fail-closed Linux container sandbox for executing card `verifyCommands`
when code may have been authored or modified by a remote pull-worker end (`geminiweb`, or any
downstream card inheriting a commit from such a role).

Security invariants:
- No host execution fallback: if Docker Engine (Linux) or the configured image is unavailable,
  verification fails closed with `reason_code="isolated_verify_unavailable"`.
- Sealed snapshot only: copies regular non-sensitive files from the worktree into a fresh temp
  directory (skipping `.git`, symlinks, NTFS reparse points `0x400`, linked dependency mounts,
  and sensitive filenames) so no `.git` pointer, junction, or secret file enters the container.
- Container hardening: `--rm --init --network=none --read-only --user 65534:65534 --cap-drop=ALL
  --security-opt=no-new-privileges:true --pids-limit=128 --memory=512m --cpus=1.0`, read-only
  `/workspace` bind mount, `noexec,nosuid,nodev` tmpfs for `/tmp` & `/var/tmp`, minimal env only.
"""
from __future__ import annotations

import codecs
import hashlib
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
import uuid

from trisession.headless_job import JobDrainUnverified, JobLaunchUnstarted, run_headless_process
from trisession.readable_diff import redact_secrets_only

from .env_sync import windows_no_window_kwargs

REMOTE_ISOLATED_VERIFY_ROLES = frozenset(("geminiweb",))
DEFAULT_DOCKER_VERIFY_IMAGE = "python:3.12-slim"
DEFAULT_DOCKER_VERIFY_CONCURRENCY = 4
_DOCKER_VERIFY_SEMAPHORE = threading.BoundedSemaphore(DEFAULT_DOCKER_VERIFY_CONCURRENCY)


def _acquire_docker_verify_slot(
    semaphore: threading.BoundedSemaphore,
    deadline: float | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> str | None:
    """Acquire a bounded Docker verification slot while honoring cancellation and total deadline."""
    if cancel_check is not None and cancel_check():
        return "task_cancelled"
    if semaphore.acquire(blocking=False):
        return None
    while True:
        if cancel_check is not None and cancel_check():
            return "task_cancelled"
        wait_s = 0.1
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return "isolated_verify_unavailable"
            wait_s = min(0.1, rem)
        if semaphore.acquire(timeout=wait_s):
            try:
                if cancel_check is not None and cancel_check():
                    semaphore.release()
                    return "task_cancelled"
                if deadline is not None and time.monotonic() >= deadline:
                    semaphore.release()
                    return "isolated_verify_unavailable"
                return None
            except BaseException:
                semaphore.release()
                raise
        if cancel_check is not None and cancel_check():
            return "task_cancelled"
        if deadline is not None and time.monotonic() >= deadline:
            return "isolated_verify_unavailable"

_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]{0,200}$")
_CONTAINER_NAME_RE = re.compile(r"^teamup-verify-[a-f0-9]{8,32}$")
_SNAP_MAX_FILES = 20_000
_SNAP_MAX_SCANNED = 50_000
_SNAP_MAX_BYTES = 256 * 1024 * 1024
_SNAP_SKIP_DIRS = frozenset((".git", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".mypy_cache"))
_DEFAULT_WIN_DOCKER_PATHS = (
    r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",
)
_HOST_DOCKER_ENV_KEYS = (
    "SYSTEMROOT",
    "PATH",
    "USERPROFILE",
    "HOME",
    "DOCKER_HOST",
    "DOCKER_CONFIG",
    "TEMP",
    "TMP",
    "COMSPEC",
)

_CONTAINER_EXE_MAP: dict[str, str] = {
    "python": "python",
    "python.exe": "python",
    "python3": "python3",
    "pytest": "pytest",
    "pytest.exe": "pytest",
    "node": "node",
    "node.exe": "node",
    "npm": "npm",
    "npm.cmd": "npm",
    "pnpm": "pnpm",
    "pnpm.cmd": "pnpm",
    "yarn": "yarn",
    "yarn.cmd": "yarn",
    "npx": "npx",
    "npx.cmd": "npx",
    "tsc": "tsc",
    "tsc.cmd": "tsc",
    "vite": "vite",
    "vite.cmd": "vite",
    "vitest": "vitest",
    "vitest.cmd": "vitest",
    "jest": "jest",
    "jest.cmd": "jest",
    "ruff": "ruff",
    "ruff.exe": "ruff",
    "mypy": "mypy",
    "mypy.exe": "mypy",
    "flake8": "flake8",
    "flake8.exe": "flake8",
    "cargo": "cargo",
    "cargo.exe": "cargo",
    "go": "go",
    "go.exe": "go",
    "git": "git",
    "git.exe": "git",
}


def resolve_docker_exe() -> str | None:
    """Locate the `docker` CLI binary on PATH or standard Windows install path."""
    found = shutil.which("docker")
    if found:
        return found
    if os.name == "nt":
        for cand in _DEFAULT_WIN_DOCKER_PATHS:
            if Path(cand).is_file():
                return cand
    return None


def configured_docker_verify_image() -> str:
    """Return the validated Docker sandbox image configured via env or default."""
    raw = str(os.environ.get("TEAMUP_DOCKER_VERIFY_IMAGE") or DEFAULT_DOCKER_VERIFY_IMAGE).strip()
    if not _IMAGE_RE.fullmatch(raw) or ".." in raw:
        raise ValueError(f"invalid TEAMUP_DOCKER_VERIFY_IMAGE: {raw!r}")
    return raw


def _minimal_host_docker_env() -> dict[str, str]:
    """Build a minimal environment for invoking `docker.exe` itself (never passed into container)."""
    out: dict[str, str] = {}
    for key in _HOST_DOCKER_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None and "\x00" not in val:
            out[key] = val
    return out


def _is_link_or_reparse(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def probe_docker_verify_runtime(
    image: str | None = None,
    *,
    timeout: float = 5.0,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Probe whether a Linux Docker daemon and the sandbox verify image are ready."""
    try:
        t_val = float(timeout)
    except (TypeError, ValueError):
        t_val = float("nan")
    if not math.isfinite(t_val):
        return {
            "ok": False,
            "dockerExe": "",
            "image": str(image).strip() if image is not None else "",
            "osType": "",
            "reason": "docker_info_failed: TimeoutExpired",
            "timedOut": True,
        }
    local_deadline = time.monotonic() + max(0.0, t_val)
    if deadline is not None:
        try:
            d_val = float(deadline)
        except (TypeError, ValueError):
            d_val = float("nan")
        if math.isnan(d_val) or d_val == float("-inf"):
            return {
                "ok": False,
                "dockerExe": "",
                "image": str(image).strip() if image is not None else "",
                "osType": "",
                "reason": "docker_info_failed: TimeoutExpired",
                "timedOut": True,
            }
        probe_deadline = local_deadline if d_val == float("inf") else min(local_deadline, d_val)
    else:
        probe_deadline = local_deadline
    try:
        eff_image = str(image).strip() if image is not None else configured_docker_verify_image()
        if not _IMAGE_RE.fullmatch(eff_image) or ".." in eff_image:
            return {
                "ok": False,
                "dockerExe": "",
                "image": eff_image,
                "osType": "",
                "reason": "invalid_docker_verify_image",
            }
    except ValueError as exc:
        return {
            "ok": False,
            "dockerExe": "",
            "image": "",
            "osType": "",
            "reason": str(exc),
        }

    if probe_deadline - time.monotonic() <= 0.0:
        return {
            "ok": False,
            "dockerExe": "",
            "image": eff_image,
            "osType": "",
            "reason": "docker_info_failed: TimeoutExpired",
            "timedOut": True,
        }

    docker_exe = resolve_docker_exe()
    if not docker_exe:
        return {
            "ok": False,
            "dockerExe": "",
            "image": eff_image,
            "osType": "",
            "reason": "docker_cli_not_found",
        }
    rem_info = probe_deadline - time.monotonic()
    if rem_info <= 0.0:
        return {
            "ok": False,
            "dockerExe": docker_exe,
            "image": eff_image,
            "osType": "",
            "reason": "docker_info_failed: TimeoutExpired",
            "timedOut": True,
        }

    host_env = _minimal_host_docker_env()
    try:
        info_proc = subprocess.run(
            [docker_exe, "info", "--format", "{{.OSType}}"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=rem_info,
            env=host_env,
            **windows_no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "ok": False,
            "dockerExe": docker_exe,
            "image": eff_image,
            "osType": "",
            "reason": f"docker_info_failed: {type(exc).__name__}",
            "timedOut": isinstance(exc, subprocess.TimeoutExpired),
        }
    os_type = (info_proc.stdout or "").strip().lower()
    if info_proc.returncode != 0:
        err = (info_proc.stderr or info_proc.stdout or "").strip()[:160]
        return {
            "ok": False,
            "dockerExe": docker_exe,
            "image": eff_image,
            "osType": os_type,
            "reason": f"docker_engine_unavailable: {err or info_proc.returncode}",
        }
    if os_type != "linux":
        return {
            "ok": False,
            "dockerExe": docker_exe,
            "image": eff_image,
            "osType": os_type,
            "reason": f"docker_linux_engine_required (got {os_type or 'unknown'})",
        }

    rem_img = probe_deadline - time.monotonic()
    if rem_img <= 0.0:
        return {
            "ok": False,
            "dockerExe": docker_exe,
            "image": eff_image,
            "osType": os_type,
            "reason": "docker_image_inspect_failed: TimeoutExpired",
            "timedOut": True,
        }
    try:
        img_proc = subprocess.run(
            [docker_exe, "image", "inspect", "--format", "{{.Id}}", eff_image],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=rem_img,
            env=host_env,
            **windows_no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "ok": False,
            "dockerExe": docker_exe,
            "image": eff_image,
            "osType": os_type,
            "reason": f"docker_image_inspect_failed: {type(exc).__name__}",
            "timedOut": isinstance(exc, subprocess.TimeoutExpired),
        }
    if img_proc.returncode != 0:
        return {
            "ok": False,
            "dockerExe": docker_exe,
            "image": eff_image,
            "osType": os_type,
            "reason": f"docker_image_missing: {eff_image}",
        }

    return {
        "ok": True,
        "dockerExe": docker_exe,
        "image": eff_image,
        "osType": os_type,
        "reason": "",
    }


def seal_worktree_snapshot(
    worktree_dir: Path,
    snapshot_dir: Path,
    *,
    is_sensitive_fn: Callable[[str], bool] | None = None,
    max_files: int = _SNAP_MAX_FILES,
    max_bytes: int = _SNAP_MAX_BYTES,
    max_scanned: int = _SNAP_MAX_SCANNED,
) -> dict[str, int]:
    """Copy regular, non-sensitive, non-link files from `worktree_dir` into `snapshot_dir`.

    Guarantees no `.git` pointer to the host repository, no Windows junctions / linked mounts,
    no symlinks/reparse points, and no sensitive credential files are mounted into the container.
    """
    if is_sensitive_fn is None:
        from .mcp_bridge import _is_sensitive_workspace_path

        is_sensitive_fn = _is_sensitive_workspace_path
    src_root = Path(worktree_dir).resolve()
    dst_root = Path(snapshot_dir).resolve()
    dst_root.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(dst_root, 0o755)
        except OSError:
            pass
    files_copied = 0
    bytes_copied = 0
    skipped = 0
    scanned = 0
    stack: list[tuple[Path, str]] = [(src_root, "")]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        with os.scandir(cur_dir) as it:
            for entry in it:
                scanned += 1
                if scanned > max_scanned:
                    raise ValueError(f"snapshot_scan_limit_exceeded ({max_scanned})")
                name = entry.name
                if not name or name in (".", ".."):
                    continue
                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                rel_cf = name.rstrip(". ").casefold()
                if rel_cf == ".git":
                    skipped += 1
                    continue
                st = entry.stat(follow_symlinks=False)
                if _is_link_or_reparse(st):
                    skipped += 1
                    continue
                if is_sensitive_fn(rel):
                    skipped += 1
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if rel_cf in _SNAP_SKIP_DIRS:
                        skipped += 1
                        continue
                    target_dir = dst_root.joinpath(*rel.split("/"))
                    target_dir_res = target_dir.resolve(strict=False)
                    try:
                        target_dir_res.relative_to(dst_root)
                    except ValueError as exc:
                        raise ValueError(f"snapshot_path_escape: {rel}") from exc
                    target_dir.mkdir(parents=True, exist_ok=True)
                    if os.name != "nt":
                        try:
                            os.chmod(target_dir, 0o755)
                        except OSError:
                            pass
                    stack.append((Path(entry.path), rel))
                    continue
                if not stat.S_ISREG(st.st_mode):
                    skipped += 1
                    continue
                if files_copied + 1 > max_files:
                    raise ValueError(f"snapshot_file_limit_exceeded ({max_files})")
                if bytes_copied + int(st.st_size) > max_bytes:
                    raise ValueError(f"snapshot_size_limit_exceeded ({max_bytes} bytes)")
                target_path = dst_root.joinpath(*rel.split("/"))
                target_resolved = target_path.resolve(strict=False)
                try:
                    target_resolved.relative_to(dst_root)
                except ValueError as exc:
                    raise ValueError(f"snapshot_path_escape: {rel}") from exc
                target_path.parent.mkdir(parents=True, exist_ok=True)
                copied_this = 0
                if os.name != "nt":
                    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                    src_fd = os.open(entry.path, flags)
                    try:
                        fst = os.fstat(src_fd)
                        if not stat.S_ISREG(fst.st_mode):
                            raise ValueError(f"snapshot_source_changed_non_regular: {rel}")
                        with os.fdopen(src_fd, "rb", closefd=False) as src_f, open(target_path, "wb") as dst_f:
                            while True:
                                chunk = src_f.read(65536)
                                if not chunk:
                                    break
                                copied_this += len(chunk)
                                if bytes_copied + copied_this > max_bytes:
                                    raise ValueError(f"snapshot_size_limit_exceeded ({max_bytes} bytes)")
                                dst_f.write(chunk)
                    finally:
                        os.close(src_fd)
                    try:
                        os.chmod(target_path, 0o644)
                    except OSError:
                        pass
                else:
                    with open(entry.path, "rb") as src_f, open(target_path, "wb") as dst_f:
                        while True:
                            chunk = src_f.read(65536)
                            if not chunk:
                                break
                            copied_this += len(chunk)
                            if bytes_copied + copied_this > max_bytes:
                                raise ValueError(f"snapshot_size_limit_exceeded ({max_bytes} bytes)")
                            dst_f.write(chunk)
                files_copied += 1
                bytes_copied += copied_this
    return {"filesCopied": files_copied, "bytesCopied": bytes_copied, "skipped": skipped, "scanned": scanned}


def _container_relpath(raw_rel: str) -> str | None:
    """Validate and normalize a relative path for mapping under `/workspace`."""
    norm = str(raw_rel or "").strip().replace("\\", "/")
    if not norm or norm in (".", "./"):
        return ""
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm) or "\x00" in norm:
        return None
    parts = [p for p in norm.split("/") if p and p != "."]
    if any(p == ".." or ":" in p for p in parts):
        return None
    return "/".join(parts)


def _inspect_says_absent(proc: subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]) -> bool:
    raw_err = proc.stderr or b""
    raw_out = proc.stdout or b""
    if isinstance(raw_err, bytes):
        err_text = raw_err.decode("utf-8", errors="ignore")
    else:
        err_text = str(raw_err)
    if isinstance(raw_out, bytes):
        out_text = raw_out.decode("utf-8", errors="ignore")
    else:
        out_text = str(raw_out)
    combined = f"{err_text}\n{out_text}".lower()
    return ("no such object" in combined) or ("no such container" in combined)


def is_valid_isolated_container_name(container_name: Any) -> bool:
    """Strictly validate an isolated verification container name (no empty/whitespace/malformed values)."""
    return isinstance(container_name, str) and bool(_CONTAINER_NAME_RE.fullmatch(container_name))


def _force_remove_container(docker_exe: str, container_name: str, host_env: dict[str, str], *, timeout: float = 15.0) -> bool:
    if not is_valid_isolated_container_name(container_name):
        return False
    clean_name = container_name
    for attempt in range(2):
        try:
            subprocess.run(
                [docker_exe, "rm", "-f", clean_name],
                capture_output=True,
                timeout=max(2.0, float(timeout)),
                env=host_env,
                **windows_no_window_kwargs(),
            )
        except Exception:
            pass
        try:
            chk = subprocess.run(
                [docker_exe, "inspect", "--format", "{{.Id}}", clean_name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5.0,
                env=host_env,
                **windows_no_window_kwargs(),
            )
            if chk.returncode != 0 and _inspect_says_absent(chk):
                return True
        except Exception:
            pass
        if attempt == 0:
            time.sleep(0.2)
    return False


def cleanup_isolated_container(container_name: str, *, timeout: float = 15.0) -> bool:
    """Force-remove a named Team Up verification container and confirm it is gone."""
    if not is_valid_isolated_container_name(container_name):
        return False
    docker_exe = resolve_docker_exe()
    if not docker_exe:
        return False
    return _force_remove_container(docker_exe, container_name, _minimal_host_docker_env(), timeout=timeout)


def _snapshot_expected_mismatch(snapshot_dir: Path, expected_snapshot_files: dict[str, str]) -> str | None:
    """Verify sealed snapshot entries against expected raw SHA-256 values or '<deleted>' markers."""
    root = Path(snapshot_dir)
    for raw_rel, raw_expected in expected_snapshot_files.items():
        rel = _container_relpath(str(raw_rel))
        if not rel:
            return f"invalid expected snapshot path: {raw_rel!r}"
        expected = str(raw_expected).strip().lower()
        parts = rel.split("/")
        cur = root
        missing = False
        target_st: os.stat_result | None = None
        for idx, part in enumerate(parts):
            try:
                exact_names = os.listdir(cur)
            except FileNotFoundError:
                target_st = None
                missing = True
                break
            except OSError:
                return f"unable to list snapshot directory: {rel}"
            if part not in exact_names:
                target_st = None
                missing = True
                break
            cur = cur / part
            try:
                st = cur.lstat()
            except FileNotFoundError:
                target_st = None
                missing = True
                break
            except OSError:
                return f"unable to stat snapshot entry: {rel}"
            if _is_link_or_reparse(st):
                return f"snapshot entry is link or reparse point: {rel}"
            if idx < len(parts) - 1 and not stat.S_ISDIR(st.st_mode):
                target_st = None
                missing = True
                break
            target_st = st
        if expected == "<deleted>":
            if target_st is not None and stat.S_ISREG(target_st.st_mode):
                return f"deleted path exists as regular file in snapshot: {rel}"
            if target_st is not None and not stat.S_ISDIR(target_st.st_mode):
                return f"deleted path has unexpected type in snapshot: {rel}"
            continue
        if missing or target_st is None:
            return f"expected snapshot file missing: {rel}"
        if stat.S_ISDIR(target_st.st_mode):
            return f"expected snapshot file is directory: {rel}"
        if not stat.S_ISREG(target_st.st_mode):
            return f"expected snapshot entry is not a regular file: {rel}"
        try:
            digest = hashlib.sha256()
            with open(cur, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    digest.update(chunk)
            actual = digest.hexdigest()
        except OSError:
            return f"unable to read snapshot file: {rel}"
        if actual != expected:
            return f"snapshot sha256 mismatch: {rel}"
    return None


def _is_snapshot_excluded_path(rel: str, is_sensitive_fn: Callable[[str], bool]) -> bool:
    """Return True iff `seal_worktree_snapshot` skips `rel` (matching its exact pruning rules)."""
    parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p and p != "."]
    if not parts:
        return False
    prefix = ""
    last_idx = len(parts) - 1
    for idx, part in enumerate(parts):
        prefix = f"{prefix}/{part}" if prefix else part
        part_cf = part.rstrip(". ").casefold()
        if part_cf == ".git":
            return True
        if is_sensitive_fn(prefix):
            return True
        if idx < last_idx and part_cf in _SNAP_SKIP_DIRS:
            return True
    return False


_UNTRUSTED_GIT_ENV_EXACT = frozenset((
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_COMMON_DIR",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_ATTR_SOURCE",
    "GIT_ATTR_NOSYSTEM",
))


def _sanitized_git_env() -> dict[str, str]:
    """Return a clean environment for host Git checks with inherited GIT_* routing/config stripped."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _UNTRUSTED_GIT_ENV_EXACT and not k.startswith("GIT_CONFIG")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C.UTF-8"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


_NON_PORTABLE_TEXT_CODECS = frozenset((
    "punycode",
    "idna",
    "raw-unicode-escape",
    "unicode-escape",
    "mbcs",
    "oem",
))
_REQUIRED_BASELINE_ATTRS = frozenset(("text", "eol", "working-tree-encoding", "filter", "ident"))


def _encode_working_tree_bytes(expected_utf8: bytes, enc_raw: str) -> tuple[bytes | None, str | None]:
    """Encode UTF-8 baseline bytes according to Git's `working-tree-encoding` attribute."""
    if not expected_utf8:
        return b"", None
    try:
        text = expected_utf8.decode("utf-8")
    except UnicodeDecodeError:
        return None, "baseline blob is not valid UTF-8 for working-tree-encoding"
    enc_clean = enc_raw.strip()
    enc_norm = enc_clean.upper().replace("_", "-")
    try:
        if enc_norm == "UTF-8":
            return text.encode("utf-8"), None
        if enc_norm == "UTF-8-BOM":
            return b"\xef\xbb\xbf" + text.encode("utf-8"), None
        if enc_norm in ("UTF-16", "UTF-32"):
            return None, f"ambiguous endianness working-tree-encoding {enc_raw!r} requires explicit LE/BE"
        if enc_norm in ("UTF-16LE", "UTF-16-LE"):
            return text.encode("utf-16-le"), None
        if enc_norm in ("UTF-16BE", "UTF-16-BE"):
            return text.encode("utf-16-be"), None
        if enc_norm in ("UTF-16LE-BOM", "UTF-16-LE-BOM"):
            return b"\xff\xfe" + text.encode("utf-16-le"), None
        if enc_norm in ("UTF-16BE-BOM", "UTF-16-BE-BOM"):
            return b"\xfe\xff" + text.encode("utf-16-be"), None
        if enc_norm in ("UTF-32LE", "UTF-32-LE"):
            return text.encode("utf-32-le"), None
        if enc_norm in ("UTF-32BE", "UTF-32-BE"):
            return text.encode("utf-32-be"), None
        if enc_norm in ("UTF-32LE-BOM", "UTF-32-LE-BOM"):
            return b"\xff\xfe\x00\x00" + text.encode("utf-32-le"), None
        if enc_norm in ("UTF-32BE-BOM", "UTF-32-BE-BOM"):
            return b"\x00\x00\xfe\xff" + text.encode("utf-32-be"), None
        if enc_norm.lower() in _NON_PORTABLE_TEXT_CODECS:
            return None, f"non-portable working-tree-encoding rejected: {enc_raw!r}"
        codec_info = codecs.lookup(enc_clean)
        if not getattr(codec_info, "_is_text_encoding", True):
            return None, f"non-text working-tree-encoding rejected: {enc_raw!r}"
        if codec_info.name.lower().replace("_", "-") in _NON_PORTABLE_TEXT_CODECS:
            return None, f"non-portable working-tree-encoding rejected: {enc_raw!r}"
        encoded = text.encode(enc_clean)
        if not isinstance(encoded, bytes):
            return None, f"working-tree-encoding did not produce bytes: {enc_raw!r}"
        return encoded, None
    except (LookupError, UnicodeError, TypeError, ValueError) as exc:
        return None, f"unsupported or failed working-tree-encoding {enc_raw!r}: {type(exc).__name__}"


def _snapshot_baseline_mismatch(
    worktree_dir: Path,
    snapshot_dir: Path,
    meta_root: Path,
    expected_git_base: str,
    expected_snapshot_files: dict[str, str] | None,
    is_sensitive_fn: Callable[[str], bool],
    *,
    deadline: float | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[str, str] | None:
    """Verify untouched baseline files and absence of extra files in the sealed snapshot.

    Computes the unique exact expected working-tree bytes from immutable Git baseline blobs
    and baseline attributes (`--source=<expected_git_base>`) using bounded, batched `subprocess.run`
    calls (never invoking `snapshot_dir/.gitattributes`, `core.fsmonitor`, or clean filters).
    Returns `None` on match or `(reason_code, detail)` on mismatch/abort/infrastructure failure.
    """
    del meta_root
    if not expected_git_base:
        return None

    def _check_abort() -> tuple[str, str] | None:
        if cancel_check is not None and cancel_check():
            return ("task_cancelled", "task cancelled during snapshot baseline check")
        if deadline is not None and (deadline - time.monotonic()) <= 0.0:
            return ("verify_hook_timeout", "verification total timeout budget exceeded during snapshot baseline check")
        return None

    def _rem_timeout(cap: float) -> float | None:
        if deadline is None:
            return float(cap)
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            return None
        return min(float(cap), rem)

    abort = _check_abort()
    if abort is not None:
        return abort

    if not (Path(worktree_dir) / ".git").exists():
        return ("mcp_verify_content_drift", "expected git baseline metadata missing (.git absent)")

    from .runtime import _git_exe

    git_env = _sanitized_git_env()
    try:
        git_bin = _git_exe()
    except Exception as exc:
        return ("isolated_verify_unavailable", f"git executable resolution failed: {type(exc).__name__}")

    def _run_git_bounded(
        argv: list[str],
        *,
        label: str,
        cap: float = 30.0,
        input_bytes: bytes | None = None,
        ok_codes: tuple[int, ...] = (0,),
    ) -> tuple[subprocess.CompletedProcess[bytes] | None, tuple[str, str] | None]:
        pre_abort = _check_abort()
        if pre_abort is not None:
            return None, pre_abort
        rem = _rem_timeout(cap)
        if rem is None:
            return None, ("verify_hook_timeout", f"verification total timeout budget exceeded before git {label}")
        cmd = [
            git_bin,
            "-C",
            str(worktree_dir),
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            *argv,
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=input_bytes,
                capture_output=True,
                timeout=rem,
                env=git_env,
                **windows_no_window_kwargs(),
            )
        except subprocess.TimeoutExpired:
            post_abort = _check_abort()
            if post_abort is not None:
                return None, post_abort
            return None, ("isolated_verify_unavailable", f"git {label} timed out during snapshot baseline check")
        except Exception as exc:
            post_abort = _check_abort()
            if post_abort is not None:
                return None, post_abort
            return None, ("isolated_verify_unavailable", f"git {label} failed: {type(exc).__name__}")
        post_abort = _check_abort()
        if post_abort is not None:
            return None, post_abort
        if proc.returncode not in ok_codes:
            return None, ("isolated_verify_unavailable", f"git {label} exited with code {proc.returncode}")
        return proc, None

    # 1) List baseline tree blobs.
    ls_proc, ls_err = _run_git_bounded(
        ["ls-tree", "-r", "-z", "--full-tree", str(expected_git_base)],
        label="ls-tree",
        cap=30.0,
    )
    if ls_err is not None or ls_proc is None:
        return ls_err

    raw_ls = ls_proc.stdout or b""
    if raw_ls and not raw_ls.endswith(b"\x00"):
        return ("isolated_verify_unavailable", "truncated git ls-tree output during snapshot baseline check")

    base_regular: dict[str, str] = {}
    for raw_entry in raw_ls[:-1].split(b"\x00") if raw_ls else []:
        if not raw_entry:
            continue
        tab_idx = raw_entry.find(b"\t")
        if tab_idx <= 0:
            return ("isolated_verify_unavailable", "malformed git ls-tree entry during snapshot baseline check")
        hdr_fields = raw_entry[:tab_idx].decode("ascii", errors="replace").split(" ")
        if len(hdr_fields) < 3:
            return ("isolated_verify_unavailable", "malformed git ls-tree header during snapshot baseline check")
        mode, obj_type, oid = hdr_fields[0], hdr_fields[1], hdr_fields[2]
        rel = raw_entry[tab_idx + 1 :].decode("utf-8", errors="surrogateescape")
        if os.name == "nt":
            rel = rel.replace("\\", "/")
        if obj_type == "blob" and mode in ("100644", "100755"):
            base_regular[rel] = oid

    # 2) Scan snapshot directory and verify extra / missing files.
    cand_present: set[str] = set()
    cand_deleted: set[str] = set()
    for raw_rel, raw_exp in (expected_snapshot_files or {}).items():
        rel = _container_relpath(str(raw_rel))
        if not rel:
            return ("mcp_verify_content_drift", f"invalid expected snapshot path: {raw_rel!r}")
        if str(raw_exp).strip().lower() == "<deleted>":
            cand_deleted.add(rel)
        else:
            cand_present.add(rel)
    cand_all = cand_present | cand_deleted

    snap_files: set[str] = set()
    scan_count = 0
    try:
        stack: list[tuple[Path, str]] = [(Path(snapshot_dir), "")]
        while stack:
            abort = _check_abort()
            if abort is not None:
                return abort
            cur_dir, rel_prefix = stack.pop()
            with os.scandir(cur_dir) as it:
                for entry in it:
                    scan_count += 1
                    if scan_count % 128 == 0:
                        abort = _check_abort()
                        if abort is not None:
                            return abort
                    name = entry.name
                    if not name or name in (".", ".."):
                        continue
                    rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    st = entry.stat(follow_symlinks=False)
                    if _is_link_or_reparse(st):
                        return ("mcp_verify_content_drift", f"snapshot entry is link or reparse point: {rel}")
                    if stat.S_ISDIR(st.st_mode):
                        stack.append((Path(entry.path), rel))
                    elif stat.S_ISREG(st.st_mode):
                        snap_files.add(rel)
                    else:
                        return ("mcp_verify_content_drift", f"snapshot entry has unexpected type: {rel}")
    except OSError as exc:
        return ("isolated_verify_unavailable", f"unable to scan snapshot directory: {type(exc).__name__}")

    expected_untouched = sorted(
        p for p in base_regular
        if p not in cand_all and not _is_snapshot_excluded_path(p, is_sensitive_fn)
    )
    allowed_snap_files = set(expected_untouched) | {
        p for p in cand_present if not _is_snapshot_excluded_path(p, is_sensitive_fn)
    }
    extra = sorted(snap_files - allowed_snap_files)
    if extra:
        return ("mcp_verify_content_drift", f"unexpected extra file in snapshot: {extra[0]}")
    missing = sorted(set(expected_untouched) - snap_files)
    if missing:
        return ("mcp_verify_content_drift", f"expected baseline file missing from snapshot: {missing[0]}")

    if not expected_untouched:
        return None

    # 3) Single config query for core.autocrlf and core.eol.
    cfg_proc, cfg_err = _run_git_bounded(
        ["config", "--null", "--get-regexp", r"^core\.(autocrlf|eol)$"],
        label="config",
        cap=10.0,
        ok_codes=(0, 1),
    )
    if cfg_err is not None or cfg_proc is None:
        return cfg_err

    raw_cfg = cfg_proc.stdout or b""
    if raw_cfg and not raw_cfg.endswith(b"\x00"):
        return ("isolated_verify_unavailable", "truncated git config output during snapshot baseline check")

    autocrlf = ""
    core_eol = ""
    if raw_cfg:
        for entry in raw_cfg[:-1].split(b"\x00"):
            if not entry:
                continue
            key_b, sep, val_b = entry.partition(b"\n")
            key = key_b.decode("utf-8", errors="replace").strip().lower()
            val = val_b.decode("utf-8", errors="replace").strip().lower() if sep else ""
            if key == "core.autocrlf":
                if val in ("true", "1", "yes", "on"):
                    autocrlf = "true"
                elif val in ("false", "0", "no", "off"):
                    autocrlf = "false"
                else:
                    autocrlf = val
            elif key == "core.eol":
                core_eol = val

    native_eol = "crlf" if os.name == "nt" else "lf"
    effective_core_eol = native_eol if core_eol in ("", "native") else core_eol

    # 4) Batched check-attr (up to 500 paths per batch).
    file_attrs: dict[str, dict[str, str]] = {}
    for start in range(0, len(expected_untouched), 500):
        batch = expected_untouched[start : start + 500]
        stdin_bytes = b"\x00".join(p.encode("utf-8", errors="surrogateescape") for p in batch) + b"\x00"
        attr_proc, attr_err = _run_git_bounded(
            [
                "check-attr",
                f"--source={expected_git_base}",
                "-z",
                "--stdin",
                "text",
                "eol",
                "working-tree-encoding",
                "filter",
                "ident",
            ],
            label="check-attr",
            cap=30.0,
            input_bytes=stdin_bytes,
        )
        if attr_err is not None or attr_proc is None:
            return attr_err
        raw_attr = attr_proc.stdout or b""
        if not raw_attr or not raw_attr.endswith(b"\x00"):
            return ("isolated_verify_unavailable", "truncated git check-attr output during snapshot baseline check")
        tokens = raw_attr[:-1].split(b"\x00")
        if len(tokens) != len(batch) * len(_REQUIRED_BASELINE_ATTRS) * 3:
            return ("isolated_verify_unavailable", "incomplete or malformed git check-attr NUL triplets during snapshot baseline check")
        for idx in range(0, len(tokens), 3):
            rel_key = tokens[idx].decode("utf-8", errors="surrogateescape")
            if os.name == "nt":
                rel_key = rel_key.replace("\\", "/")
            attr_name = tokens[idx + 1].decode("utf-8", errors="replace").strip().lower()
            attr_val = tokens[idx + 2].decode("utf-8", errors="replace").strip()
            file_attrs.setdefault(rel_key, {})[attr_name] = attr_val
        if any(not _REQUIRED_BASELINE_ATTRS.issubset(file_attrs.get(rel, ())) for rel in batch):
            return ("isolated_verify_unavailable", "incomplete git check-attr output during snapshot baseline check")

    # 5) Batched cat-file --batch via subprocess.run (up to 128 blobs per batch).
    snap_root = Path(snapshot_dir)
    for start in range(0, len(expected_untouched), 128):
        batch = expected_untouched[start : start + 128]
        oids_input = ("\n".join(base_regular[rel] for rel in batch) + "\n").encode("ascii")
        cat_proc, cat_err = _run_git_bounded(
            ["cat-file", "--batch"],
            label="cat-file",
            cap=30.0,
            input_bytes=oids_input,
        )
        if cat_err is not None or cat_proc is None:
            return cat_err
        buf = cat_proc.stdout or b""
        buf_len = len(buf)
        pos = 0
        for rel in batch:
            abort = _check_abort()
            if abort is not None:
                return abort
            nl_idx = buf.find(b"\n", pos)
            if nl_idx < 0:
                return ("isolated_verify_unavailable", f"git cat-file stream ended early for baseline file: {rel}")
            hdr_parts = buf[pos:nl_idx].decode("ascii", errors="replace").strip().split(" ")
            if len(hdr_parts) < 3 or hdr_parts[0] != base_regular[rel] or hdr_parts[1] != "blob":
                return ("isolated_verify_unavailable", f"git baseline object mismatch or non-blob: {rel}")
            if not (hdr_parts[2].isascii() and hdr_parts[2].isdigit()):
                return ("isolated_verify_unavailable", f"malformed git cat-file blob size for baseline file: {rel}")
            blob_size = int(hdr_parts[2])
            payload_start = nl_idx + 1
            payload_end = payload_start + blob_size
            if payload_end + 1 > buf_len or buf[payload_end : payload_end + 1] != b"\n":
                return ("isolated_verify_unavailable", f"truncated git baseline blob stream: {rel}")
            base_bytes = buf[payload_start:payload_end]
            pos = payload_end + 1

            try:
                snap_bytes = (snap_root / rel).read_bytes()
            except OSError as exc:
                return ("isolated_verify_unavailable", f"unable to read snapshot file {rel}: {type(exc).__name__}")

            attrs = file_attrs.get(rel, {})
            text_val = attrs.get("text", "unspecified").lower()
            eol_val = attrs.get("eol", "unspecified").lower()
            wte_val = attrs.get("working-tree-encoding", "unspecified")
            wte_low = wte_val.lower()
            filter_val = attrs.get("filter", "unspecified").lower()
            ident_val = attrs.get("ident", "unspecified").lower()

            if filter_val not in ("unspecified", "unset") and snap_bytes != base_bytes:
                return ("isolated_verify_unavailable", f"unsupported git filter attribute for baseline file: {rel}")
            if ident_val == "set" and b"$Id$" in base_bytes and snap_bytes != base_bytes:
                return ("isolated_verify_unavailable", f"unsupported git ident ($Id$) expansion for baseline file: {rel}")

            if text_val == "unset" or eol_val == "lf":
                want_crlf = False
            elif eol_val == "crlf":
                want_crlf = True
            elif text_val in ("set", "auto"):
                if autocrlf == "true":
                    want_crlf = True
                elif autocrlf == "input":
                    want_crlf = False
                else:
                    want_crlf = effective_core_eol == "crlf"
            else:
                want_crlf = autocrlf == "true"

            is_explicit_text = (text_val == "set") or (eol_val == "crlf" and text_val == "unspecified")
            if want_crlf:
                if (not is_explicit_text) and b"\x00" in base_bytes[:8000]:
                    expected_utf8 = base_bytes
                elif b"\r" not in base_bytes:
                    expected_utf8 = base_bytes.replace(b"\n", b"\r\n")
                elif is_explicit_text:
                    expected_utf8 = re.sub(rb"(?<!\r)\n", b"\r\n", base_bytes)
                else:
                    expected_utf8 = base_bytes
            else:
                expected_utf8 = base_bytes

            if wte_low not in ("", "unspecified", "unset"):
                encoded_bytes, enc_err = _encode_working_tree_bytes(expected_utf8, wte_val)
                if enc_err is not None or encoded_bytes is None:
                    return ("isolated_verify_unavailable", f"{enc_err}: {rel}")
                expected_bytes = encoded_bytes
            else:
                expected_bytes = expected_utf8

            if snap_bytes != expected_bytes:
                return ("mcp_verify_content_drift", f"baseline file modified in snapshot: {rel}")
        if pos != buf_len:
            return ("isolated_verify_unavailable", "malformed git cat-file trailing bytes during snapshot baseline check")
    return None


def run_isolated_docker_verification(
    worktree_dir: Path,
    commands: list[Any],
    python_paths: list[str],
    *,
    timeout_default: int = 180,
    cancel_check: Callable[[], bool] | None = None,
    on_proc_meta: Callable[[dict[str, Any]], None] | None = None,
    total_timeout: float | None = None,
    image: str | None = None,
    is_sensitive_fn: Callable[[str], bool] | None = None,
    semaphore: threading.BoundedSemaphore | None = None,
    expected_snapshot_files: dict[str, str] | None = None,
    expected_git_base: str | None = None,
) -> Any:
    """Execute preset `verifyCommands` against a sealed worktree snapshot inside a hardened container."""
    from .runtime import VerifyResult, parse_verify_command

    if cancel_check and cancel_check():
        return VerifyResult(ok=False, passed_count=0, total_count=len(commands), reason_code="task_cancelled")
    if not commands:
        return VerifyResult(ok=True, passed_count=0, total_count=0)

    deadline: float | None = None
    if total_timeout is not None:
        deadline = time.monotonic() + max(0.0, float(total_timeout))

    eff_sem = _DOCKER_VERIFY_SEMAPHORE if semaphore is None else semaphore
    slot_err = _acquire_docker_verify_slot(eff_sem, deadline, cancel_check)
    if slot_err is not None:
        failure = (
            {
                "checkName": "isolated-docker-slot",
                "exitCode": None,
                "outputPreview": "isolated docker verification slot busy: timed out waiting for slot",
            }
            if slot_err == "isolated_verify_unavailable"
            else None
        )
        return VerifyResult(
            ok=False,
            passed_count=0,
            total_count=len(commands),
            reason_code=slot_err,
            failure=failure,
        )

    snap_root: Path | None = None
    meta_root: Path | None = None
    keep_snap_root = False
    try:
        if cancel_check and cancel_check():
            return VerifyResult(
                ok=False,
                passed_count=0,
                total_count=len(commands),
                reason_code="task_cancelled",
            )
        rem_probe: float | None = None
        if deadline is not None:
            rem_probe = deadline - time.monotonic()
            if rem_probe <= 0.0:
                return VerifyResult(
                    ok=False,
                    passed_count=0,
                    total_count=len(commands),
                    reason_code="verify_hook_timeout",
                    failure={
                        "checkName": "isolated-docker-preflight",
                        "exitCode": None,
                        "outputPreview": "verification total timeout budget exceeded",
                    },
                )
            probe = probe_docker_verify_runtime(image, timeout=min(5.0, rem_probe), deadline=deadline)
        else:
            probe = probe_docker_verify_runtime(image)
        if cancel_check and cancel_check():
            return VerifyResult(
                ok=False,
                passed_count=0,
                total_count=len(commands),
                reason_code="task_cancelled",
            )
        if not probe["ok"]:
            if (
                deadline is not None
                and rem_probe is not None
                and rem_probe < 5.0
                and bool(probe.get("timedOut"))
                and (deadline - time.monotonic()) <= 0.0
            ):
                return VerifyResult(
                    ok=False,
                    passed_count=0,
                    total_count=len(commands),
                    reason_code="verify_hook_timeout",
                    failure={
                        "checkName": "isolated-docker-preflight",
                        "exitCode": None,
                        "outputPreview": "verification total timeout budget exceeded during docker preflight",
                    },
                )
            return VerifyResult(
                ok=False,
                passed_count=0,
                total_count=len(commands),
                reason_code="isolated_verify_unavailable",
                failure={
                    "checkName": "isolated-docker-preflight",
                    "exitCode": -1,
                    "outputPreview": redact_secrets_only(f"isolated docker verify unavailable: {probe['reason']}")[:1200],
                },
            )

        docker_exe = str(probe["dockerExe"])
        eff_image = str(probe["image"])
        host_env = _minimal_host_docker_env()

        if cancel_check and cancel_check():
            return VerifyResult(
                ok=False,
                passed_count=0,
                total_count=len(commands),
                reason_code="task_cancelled",
            )
        if deadline is not None and (deadline - time.monotonic()) <= 0.0:
            return VerifyResult(
                ok=False,
                passed_count=0,
                total_count=len(commands),
                reason_code="verify_hook_timeout",
                failure={
                    "checkName": "isolated-docker-snapshot",
                    "exitCode": None,
                    "outputPreview": "verification total timeout budget exceeded",
                },
            )

        snap_root = Path(tempfile.mkdtemp(prefix="teamup-iso-snap-")).resolve()
        meta_root = Path(tempfile.mkdtemp(prefix="teamup-iso-meta-")).resolve()
        if "," in str(snap_root):
            return VerifyResult(
                ok=False,
                passed_count=0,
                total_count=len(commands),
                reason_code="isolated_verify_unavailable",
                failure={
                    "checkName": "isolated-docker-snapshot",
                    "exitCode": -1,
                    "outputPreview": "temp snapshot path contains comma incompatible with docker --mount",
                },
            )
        try:
            seal_worktree_snapshot(worktree_dir, snap_root, is_sensitive_fn=is_sensitive_fn)
        except Exception as exc:
            return VerifyResult(
                ok=False,
                passed_count=0,
                total_count=len(commands),
                reason_code="isolated_verify_unavailable",
                failure={
                    "checkName": "isolated-docker-snapshot",
                    "exitCode": -1,
                    "outputPreview": redact_secrets_only(f"failed to seal worktree snapshot: {exc}")[:1200],
                },
            )
        if isinstance(expected_snapshot_files, dict) and expected_snapshot_files:
            snapshot_mismatch = _snapshot_expected_mismatch(snap_root, expected_snapshot_files)
            if snapshot_mismatch is not None:
                return VerifyResult(
                    ok=False,
                    passed_count=0,
                    total_count=len(commands),
                    reason_code="mcp_verify_content_drift",
                    failure={
                        "checkName": "isolated-snapshot-verify",
                        "exitCode": None,
                        "outputPreview": redact_secrets_only(
                            f"sealed snapshot content verification failed: {snapshot_mismatch}"
                        )[:1200],
                    },
                )
        if expected_git_base:
            eff_sensitive_fn = is_sensitive_fn
            if eff_sensitive_fn is None:
                from .mcp_bridge import _is_sensitive_workspace_path

                eff_sensitive_fn = _is_sensitive_workspace_path
            baseline_mismatch = _snapshot_baseline_mismatch(
                worktree_dir,
                snap_root,
                meta_root,
                expected_git_base,
                expected_snapshot_files,
                eff_sensitive_fn,
                deadline=deadline,
                cancel_check=cancel_check,
            )
            if baseline_mismatch is not None:
                err_rc, err_detail = baseline_mismatch
                if err_rc == "task_cancelled":
                    return VerifyResult(
                        ok=False,
                        passed_count=0,
                        total_count=len(commands),
                        reason_code="task_cancelled",
                    )
                return VerifyResult(
                    ok=False,
                    passed_count=0,
                    total_count=len(commands),
                    reason_code=err_rc,
                    failure={
                        "checkName": "isolated-snapshot-verify",
                        "exitCode": None if err_rc in ("mcp_verify_content_drift", "verify_hook_timeout") else -1,
                        "outputPreview": redact_secrets_only(
                            f"sealed snapshot baseline verification failed: {err_detail}"
                        )[:1200],
                    },
                )

        # Build strictly container-relative PYTHONPATH (never leaks host absolute paths).
        py_entries: list[str] = ["/workspace"]
        for raw_pp in python_paths or []:
            rel_pp = _container_relpath(str(raw_pp))
            if rel_pp is None or not rel_pp:
                continue
            cand = (snap_root / rel_pp).resolve(strict=False)
            try:
                cand.relative_to(snap_root)
            except ValueError:
                continue
            if cand.exists():
                c_entry = f"/workspace/{rel_pp}"
                if c_entry not in py_entries:
                    py_entries.append(c_entry)
        container_pythonpath = ":".join(py_entries)

        passed = 0
        for idx, raw in enumerate(commands):
            if cancel_check and cancel_check():
                return VerifyResult(ok=False, passed_count=passed, total_count=len(commands), reason_code="task_cancelled")
            try:
                name, argv, cwd_rel, timeout_s = parse_verify_command(raw, idx=idx, timeout_default=timeout_default)
            except ValueError as exc:
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_config_invalid",
                    failure={"checkName": f"verify-{idx + 1}", "exitCode": -1, "outputPreview": str(exc)},
                )
            norm_cwd_rel = _container_relpath(cwd_rel)
            if norm_cwd_rel is None:
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_config_invalid",
                    failure={"checkName": name, "exitCode": -1, "outputPreview": f"cwd outside worktree: {cwd_rel}"},
                )
            snap_cwd = (snap_root / norm_cwd_rel).resolve(strict=False) if norm_cwd_rel else snap_root
            try:
                snap_cwd.relative_to(snap_root)
            except ValueError:
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_config_invalid",
                    failure={"checkName": name, "exitCode": -1, "outputPreview": f"cwd outside worktree: {cwd_rel}"},
                )
            if not snap_cwd.is_dir():
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_config_invalid",
                    failure={"checkName": name, "exitCode": -1, "outputPreview": f"cwd not found: {cwd_rel}"},
                )
            container_cwd = f"/workspace/{norm_cwd_rel}" if norm_cwd_rel else "/workspace"

            exe_base = argv[0].strip().lower()
            container_exe = _CONTAINER_EXE_MAP.get(exe_base)
            if not container_exe:
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_config_invalid",
                    failure={"checkName": name, "exitCode": -1, "outputPreview": f"disallowed executable in container: {argv[0]}"},
                )

            effective_timeout = float(timeout_s)
            if deadline is not None:
                remaining_budget = deadline - time.monotonic()
                if remaining_budget <= 0.0:
                    return VerifyResult(
                        ok=False, passed_count=passed, total_count=len(commands),
                        reason_code="verify_hook_timeout",
                        failure={
                            "checkName": name,
                            "exitCode": None,
                            "outputPreview": "verification total timeout budget exceeded",
                        },
                    )
                effective_timeout = min(effective_timeout, remaining_budget)

            run_token = uuid.uuid4().hex
            container_name = f"teamup-verify-{run_token[:16]}"
            cidfile_path = meta_root / f"{container_name}.cid"
            docker_argv = [
                docker_exe, "run",
                "--rm",
                "--init",
                "--name", container_name,
                "--cidfile", str(cidfile_path),
                "--network=none",
                "--read-only",
                "--user", "65534:65534",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                "--pids-limit=128",
                "--memory=512m",
                "--cpus=1.0",
                "--mount", f"type=bind,source={snap_root},target=/workspace,readonly",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,mode=1777,size=128m",
                "--tmpfs", "/var/tmp:rw,noexec,nosuid,nodev,mode=1777,size=64m",
                "-w", container_cwd,
                "-e", "PATH=/usr/local/bin:/usr/bin:/bin",
                "-e", "HOME=/tmp",
                "-e", "TMPDIR=/tmp",
                "-e", "TEMP=/tmp",
                "-e", "TMP=/tmp",
                "-e", "PYTHONUTF8=1",
                "-e", "PYTHONIOENCODING=utf-8",
                "-e", "PYTHONDONTWRITEBYTECODE=1",
                "-e", "PYTHONPYCACHEPREFIX=/tmp/pycache",
                "-e", "NO_COLOR=1",
                "-e", "FORCE_COLOR=0",
                "-e", "PYTEST_ADDOPTS=-p no:xonsh -p no:cacheprovider",
                "-e", f"PYTHONPATH={container_pythonpath}",
                eff_image,
                container_exe,
                *argv[1:],
            ]

            verify_reported = {"done": False}
            if on_proc_meta is not None:
                last_v_err: Exception | None = None
                v_launch_saved = False
                for _attempt in range(3):
                    try:
                        on_proc_meta({
                            "state": "launching",
                            "runToken": run_token,
                            "workspace": str(snap_root),
                            "phase": "verify",
                            "checkName": name,
                            "isolated": True,
                            "containerName": container_name,
                        })
                        v_launch_saved = True
                        break
                    except Exception as exc:
                        last_v_err = exc
                        if getattr(exc, "code", "") in (
                            "dispatch_already_cancelled",
                            "orphan_process_drain_unverified",
                        ):
                            break
                        if cancel_check and cancel_check():
                            break
                        if deadline is not None and time.monotonic() >= deadline:
                            break
                        time.sleep(0.05)
                if not v_launch_saved:
                    err_code = str(getattr(last_v_err, "code", "") or "")
                    if err_code == "orphan_process_drain_unverified":
                        return VerifyResult(
                            ok=False,
                            passed_count=passed,
                            total_count=len(commands),
                            reason_code="orphan_process_drain_unverified",
                            failure={
                                "checkName": name,
                                "exitCode": -1,
                                "outputPreview": redact_secrets_only(str(last_v_err))[:1200],
                            },
                        )
                    if err_code == "dispatch_already_cancelled":
                        return VerifyResult(
                            ok=False,
                            passed_count=passed,
                            total_count=len(commands),
                            reason_code="task_cancelled",
                        )
                    if cancel_check and cancel_check():
                        return VerifyResult(
                            ok=False,
                            passed_count=passed,
                            total_count=len(commands),
                            reason_code="task_cancelled",
                        )
                    if deadline is not None and time.monotonic() >= deadline:
                        return VerifyResult(
                            ok=False,
                            passed_count=passed,
                            total_count=len(commands),
                            reason_code="verify_hook_timeout",
                            failure={
                                "checkName": name,
                                "exitCode": None,
                                "outputPreview": "verification total timeout budget exceeded before container launch",
                            },
                        )
                    return VerifyResult(
                        ok=False,
                        passed_count=passed,
                        total_count=len(commands),
                        reason_code="headless_launch_failed",
                        failure={
                            "checkName": name,
                            "exitCode": -1,
                            "outputPreview": f"failed to persist pre-launch verify state: {last_v_err}",
                        },
                    )

            pre_start_abort: str | None = None
            if cancel_check and cancel_check():
                pre_start_abort = "task_cancelled"
            elif deadline is not None:
                rem_after_launch = deadline - time.monotonic()
                if rem_after_launch <= 0.0:
                    pre_start_abort = "verify_hook_timeout"
                else:
                    effective_timeout = min(float(timeout_s), rem_after_launch)
            if pre_start_abort is not None:
                if on_proc_meta is not None:
                    drained_persisted = False
                    for _pm_attempt in range(3):
                        try:
                            on_proc_meta({
                                "state": "drained",
                                "runToken": run_token,
                                "workspace": str(snap_root),
                                "phase": "verify",
                                "checkName": name,
                                "isolated": True,
                                "containerName": container_name,
                            })
                            drained_persisted = True
                            break
                        except Exception:
                            if _pm_attempt < 2:
                                time.sleep(0.05)
                    if not drained_persisted:
                        pending_abort_meta = {
                            "state": "cleanup_pending",
                            "drainHeld": True,
                            "runToken": run_token,
                            "workspace": str(snap_root),
                            "phase": "verify",
                            "checkName": name,
                            "isolated": True,
                            "containerName": container_name,
                        }
                        try:
                            on_proc_meta(dict(pending_abort_meta))
                        except Exception:
                            pass
                        return VerifyResult(
                            ok=False,
                            passed_count=passed,
                            total_count=len(commands),
                            reason_code="orphan_process_drain_unverified",
                            failure={
                                "checkName": name,
                                "exitCode": None,
                                "outputPreview": f"failed to persist drained state after aborting unstarted container {container_name}",
                            },
                            pending_proc_meta=pending_abort_meta,
                        )
                if pre_start_abort == "task_cancelled":
                    return VerifyResult(
                        ok=False,
                        passed_count=passed,
                        total_count=len(commands),
                        reason_code="task_cancelled",
                    )
                return VerifyResult(
                    ok=False,
                    passed_count=passed,
                    total_count=len(commands),
                    reason_code="verify_hook_timeout",
                    failure={
                        "checkName": name,
                        "exitCode": None,
                        "outputPreview": "verification total timeout budget exceeded before container launch",
                    },
                )

            last_reported_proc: dict[str, Any] = {}

            def _verify_progress(info: dict[str, Any]) -> None:
                if on_proc_meta is None or verify_reported["done"] or not info.get("pid"):
                    return
                pid_val = int(info["pid"])
                pgid_val = int(info["pgid"]) if info.get("pgid") else (pid_val if os.name != "nt" else None)
                meta_payload: dict[str, Any] = {
                    "state": "running",
                    "pid": pid_val,
                    "pgid": pgid_val,
                    "sid": pgid_val,
                    "runToken": str(info.get("runToken") or run_token),
                    "workspace": str(snap_root),
                    "phase": "verify",
                    "checkName": name,
                    "isolated": True,
                    "containerName": container_name,
                }
                if info.get("startTicks") is not None:
                    meta_payload["startTicks"] = int(info["startTicks"])
                elif os.name == "nt":
                    try:
                        from .scheduler import _read_windows_start_ticks

                        win_ticks = _read_windows_start_ticks(pid_val)
                        if win_ticks is not None:
                            meta_payload["startTicks"] = int(win_ticks)
                    except Exception:
                        pass
                for pk in ("pid", "pgid", "sid", "startTicks"):
                    if meta_payload.get(pk) is not None and pk not in last_reported_proc:
                        last_reported_proc[pk] = meta_payload[pk]
                try:
                    on_proc_meta(meta_payload)
                    verify_reported["done"] = True
                except Exception:
                    pass

            if deadline is not None:
                rem_before_run = deadline - time.monotonic()
                if rem_before_run <= 0.0:
                    if on_proc_meta is not None:
                        drained_persisted_final = False
                        for _pm_attempt in range(3):
                            try:
                                on_proc_meta({
                                    "state": "drained",
                                    "runToken": run_token,
                                    "workspace": str(snap_root),
                                    "phase": "verify",
                                    "checkName": name,
                                    "isolated": True,
                                    "containerName": container_name,
                                })
                                drained_persisted_final = True
                                break
                            except Exception as exc:
                                if getattr(exc, "code", "") in (
                                    "dispatch_already_cancelled",
                                    "orphan_process_drain_unverified",
                                ):
                                    break
                                if _pm_attempt < 2:
                                    time.sleep(0.05)
                        if not drained_persisted_final:
                            keep_snap_root = True
                            pending_final_meta = {
                                "state": "cleanup_pending",
                                "drainHeld": True,
                                "runToken": run_token,
                                "workspace": str(snap_root),
                                "phase": "verify",
                                "checkName": name,
                                "isolated": True,
                                "containerName": container_name,
                            }
                            try:
                                on_proc_meta(dict(pending_final_meta))
                            except Exception:
                                pass
                            return VerifyResult(
                                ok=False,
                                passed_count=passed,
                                total_count=len(commands),
                                reason_code="orphan_process_drain_unverified",
                                failure={
                                    "checkName": name,
                                    "exitCode": None,
                                    "outputPreview": f"failed to persist drained state after aborting unstarted container {container_name}",
                                },
                                pending_proc_meta=pending_final_meta,
                            )
                    return VerifyResult(
                        ok=False,
                        passed_count=passed,
                        total_count=len(commands),
                        reason_code="verify_hook_timeout",
                        failure={
                            "checkName": name,
                            "exitCode": None,
                            "outputPreview": "verification total timeout budget exceeded before runner start",
                        },
                    )
                effective_timeout = min(effective_timeout, rem_before_run)

            res: Any = None
            drain_exc: JobDrainUnverified | None = None
            run_exc: BaseException | None = None
            container_started = False
            container_unstarted_infra = False
            cleanup_ok = True
            pending_meta_out: dict[str, Any] | None = None
            try:
                container_started = True
                res = run_headless_process(
                    docker_argv,
                    snap_root,
                    timeout=effective_timeout,
                    stall_timeout=effective_timeout,
                    output_limit=2 * 1024 * 1024,
                    env=host_env,
                    on_progress=_verify_progress if on_proc_meta is not None else None,
                    cancelled=cancel_check,
                )
            except JobLaunchUnstarted as exc:
                container_started = False
                if on_proc_meta is not None:
                    try:
                        on_proc_meta({
                            "state": "drained",
                            "runToken": run_token,
                            "workspace": str(snap_root),
                            "phase": "verify",
                            "checkName": name,
                            "isolated": True,
                            "containerName": container_name,
                        })
                    except Exception:
                        pass
                return VerifyResult(
                    ok=False,
                    passed_count=passed,
                    total_count=len(commands),
                    reason_code="isolated_verify_unavailable",
                    failure={
                        "checkName": name,
                        "exitCode": -1,
                        "outputPreview": redact_secrets_only(f"isolated docker launch unstarted: {exc}")[:1200],
                    },
                )
            except JobDrainUnverified as exc:
                drain_exc = exc
            except BaseException as exc:
                run_exc = exc
            finally:
                if container_started:
                    cleanup_ok = False
                    try:
                        # Inspect launch evidence before force-removing the container (for P1-4).
                        try:
                            if res is not None and res.status == "exited" and res.exit_code == 125:
                                cid_text = (
                                    cidfile_path.read_text(encoding="utf-8", errors="ignore").strip()
                                    if cidfile_path.is_file() else ""
                                )
                                if not cid_text:
                                    container_unstarted_infra = True
                                else:
                                    insp = subprocess.run(
                                        [docker_exe, "inspect", "--format", "{{.State.StartedAt}}", container_name],
                                        capture_output=True,
                                        text=True,
                                        encoding="utf-8",
                                        errors="replace",
                                        timeout=5.0,
                                        env=host_env,
                                        **windows_no_window_kwargs(),
                                    )
                                    started_at = (insp.stdout or "").strip()
                                    if insp.returncode == 0 and (not started_at or started_at.startswith("0001-01-01")):
                                        container_unstarted_infra = True
                        except Exception:
                            pass
                        try:
                            cleanup_ok = _force_remove_container(docker_exe, container_name, host_env)
                        except Exception:
                            cleanup_ok = False
                    finally:
                        drain_unverified = (not cleanup_ok) or (drain_exc is not None) or (run_exc is not None)
                        if drain_unverified:
                            keep_snap_root = True
                            pending_meta_out = {
                                "state": "cleanup_pending",
                                "drainHeld": True,
                                "runToken": run_token,
                                "workspace": str(snap_root),
                                "phase": "verify",
                                "checkName": name,
                                "isolated": True,
                                "containerName": container_name,
                                **(last_reported_proc if (drain_exc is not None or run_exc is not None) else {}),
                            }
                            if drain_exc is not None or run_exc is not None:
                                pending_meta_out["procDrainUnverified"] = True
                            if on_proc_meta is not None:
                                for _pm_attempt in range(3):
                                    try:
                                        on_proc_meta(dict(pending_meta_out))
                                        break
                                    except Exception:
                                        if _pm_attempt < 2:
                                            time.sleep(0.05)
                        elif on_proc_meta is not None:
                            try:
                                on_proc_meta({
                                    "state": "drained",
                                    "runToken": run_token,
                                    "workspace": str(snap_root),
                                    "phase": "verify",
                                    "checkName": name,
                                    "isolated": True,
                                    "containerName": container_name,
                                })
                            except Exception:
                                pass

            if drain_exc is not None:
                if pending_meta_out is not None:
                    try:
                        setattr(drain_exc, "pending_meta", dict(pending_meta_out))
                    except Exception:
                        pass
                raise drain_exc
            if run_exc is not None:
                if not isinstance(run_exc, Exception):
                    raise run_exc
                detail = (
                    f"unable to confirm removal of isolated container {container_name} "
                    if not cleanup_ok
                    else "isolated verify aborted with unverified host process drain "
                )
                safe_err = redact_secrets_only(f"{type(run_exc).__name__}: {run_exc}")[:600]
                drain_err = JobDrainUnverified(f"{detail}after {safe_err}")
                if pending_meta_out is not None:
                    try:
                        setattr(drain_err, "pending_meta", dict(pending_meta_out))
                    except Exception:
                        pass
                raise drain_err from run_exc
            if not cleanup_ok:
                return VerifyResult(
                    ok=False,
                    passed_count=passed,
                    total_count=len(commands),
                    reason_code="orphan_process_drain_unverified",
                    failure={
                        "checkName": name,
                        "exitCode": res.exit_code if (res is not None and res.status == "exited") else None,
                        "outputPreview": f"unable to confirm removal of isolated container {container_name}",
                    },
                    pending_proc_meta=dict(pending_meta_out) if pending_meta_out is not None else None,
                )

            combined = ((res.stdout or b"") + b"\n" + (res.stderr or b"")).decode("utf-8", errors="replace").strip()
            preview = redact_secrets_only(combined[-16384:])[-1200:] if combined else ""
            if res.status == "cancelled":
                return VerifyResult(ok=False, passed_count=passed, total_count=len(commands), reason_code="task_cancelled")
            if cancel_check and cancel_check():
                if getattr(cancel_check, "_state_unknown", False):
                    is_final_ok = (
                        res.status == "exited"
                        and res.exit_code == 0
                        and (passed + 1 >= len(commands))
                    )
                    is_terminal_fail = (
                        res.status in ("timeout", "timed_out")
                        or (res.status == "exited" and res.exit_code != 0)
                        or res.status not in ("exited", "cancelled")
                    )
                    if not (is_final_ok or is_terminal_fail):
                        return VerifyResult(ok=False, passed_count=passed, total_count=len(commands), reason_code="task_cancelled")
                else:
                    return VerifyResult(ok=False, passed_count=passed, total_count=len(commands), reason_code="task_cancelled")
            if res.status in ("timeout", "timed_out"):
                return VerifyResult(
                    ok=False,
                    passed_count=passed,
                    total_count=len(commands),
                    reason_code="verify_hook_timeout",
                    failure={"checkName": name, "exitCode": None, "outputPreview": preview or f"status={res.status}"},
                )
            if res.status == "exited" and res.exit_code == 125 and container_unstarted_infra:
                return VerifyResult(
                    ok=False,
                    passed_count=passed,
                    total_count=len(commands),
                    reason_code="isolated_verify_unavailable",
                    failure={
                        "checkName": name,
                        "exitCode": 125,
                        "outputPreview": preview or "docker container failed to start",
                    },
                )
            if res.status != "exited" or res.exit_code != 0:
                return VerifyResult(
                    ok=False,
                    passed_count=passed,
                    total_count=len(commands),
                    reason_code="verify_hook_failed",
                    failure={
                        "checkName": name,
                        "exitCode": res.exit_code,
                        "outputPreview": preview or f"exit={res.exit_code}",
                    },
                )
            passed += 1

        return VerifyResult(ok=True, passed_count=passed, total_count=len(commands))
    finally:
        try:
            if meta_root is not None:
                shutil.rmtree(meta_root, ignore_errors=True)
            if not keep_snap_root and snap_root is not None:
                shutil.rmtree(snap_root, ignore_errors=True)
        finally:
            eff_sem.release()
