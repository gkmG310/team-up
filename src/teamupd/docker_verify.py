"""Hardened Docker container verification runtime for remote pull workers (v0.8.2+, Option B auto-fallback in v0.9.4).

Provides an isolated Linux container sandbox for executing card `verifyCommands` when code may have
been authored or modified by a remote pull-worker end (`geminiweb`, or any downstream card
inheriting a commit from such a role), controlled by `TEAMUP_REMOTE_VERIFY_MODE`:
- `auto` (default): use the hardened Docker container when Docker & required image(s) are ready;
  automatically fall back to running ONLY the card's pre-approved `verifyCommands` on the local
  host inside the card's isolated Git worktree (`verifyMode="host_fallback"`) when Docker or the
  required image is unavailable.
- `docker`: strict fail-closed Docker-only mode (`reason_code="isolated_verify_unavailable"`).
- `host`: skip Docker probing entirely and run pre-approved `verifyCommands` directly on host
  (`verifyMode="host"`).

Container security invariants (when Docker verification runs):
- Sealed snapshot only: copies regular non-sensitive files from the worktree into a fresh temp
  directory (skipping `.git`, symlinks, NTFS reparse points `0x400`, linked dependency mounts,
  and sensitive filenames) so no `.git` pointer, junction, or secret file enters the container.
- Container hardening: `--rm --init --network=none --read-only --user 65534:65534 --cap-drop=ALL
  --security-opt=no-new-privileges:true --pids-limit=128 --memory=512m --cpus=1.0`, read-only
  `/workspace` bind mount, `noexec,nosuid,nodev` tmpfs for `/tmp` & `/var/tmp`, minimal env only.
"""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import inspect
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
REMOTE_VERIFY_MODE_AUTO = "auto"
REMOTE_VERIFY_MODE_DOCKER = "docker"
REMOTE_VERIFY_MODE_HOST = "host"
DEFAULT_REMOTE_VERIFY_MODE = REMOTE_VERIFY_MODE_AUTO
VALID_REMOTE_VERIFY_MODES = frozenset((
    REMOTE_VERIFY_MODE_AUTO,
    REMOTE_VERIFY_MODE_DOCKER,
    REMOTE_VERIFY_MODE_HOST,
))
DEFAULT_DOCKER_VERIFY_IMAGE = "python:3.12-slim"
DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE = "teamup-python-git:3.12-slim"
PYTHON_GIT_VERIFY_DOCKERFILE_TMPL = (
    "FROM {base_image}\n"
    "RUN apt-get update && apt-get install -y --no-install-recommends git "
    "&& rm -rf /var/lib/apt/lists/*\n"
)
DEFAULT_DOCKER_NODE_VERIFY_IMAGE = "node:22-slim"
_NODE_CONTAINER_EXES = frozenset(("node", "npm", "pnpm", "yarn", "npx", "tsc", "vite", "vitest", "jest"))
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


def configured_remote_verify_mode() -> str:
    """Return normalized TEAMUP_REMOTE_VERIFY_MODE: 'auto' (default), 'docker', or 'host'.

    Empty or unrecognized values fall back to 'auto'.
    """
    raw = str(os.environ.get("TEAMUP_REMOTE_VERIFY_MODE") or "").strip().lower()
    if raw in VALID_REMOTE_VERIFY_MODES:
        return raw
    return DEFAULT_REMOTE_VERIFY_MODE


def is_docker_verify_strict() -> bool:
    """Return True iff TEAMUP_REMOTE_VERIFY_MODE is explicitly set to strict 'docker'."""
    return configured_remote_verify_mode() == REMOTE_VERIFY_MODE_DOCKER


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
        raise ValueError("invalid TEAMUP_DOCKER_VERIFY_IMAGE: disallowed image reference format")
    return raw


def configured_docker_node_verify_image() -> str:
    """Return the validated Docker Node sandbox image configured via env or default."""
    raw = str(os.environ.get("TEAMUP_DOCKER_NODE_VERIFY_IMAGE") or DEFAULT_DOCKER_NODE_VERIFY_IMAGE).strip()
    if not _IMAGE_RE.fullmatch(raw) or ".." in raw:
        raise ValueError("invalid TEAMUP_DOCKER_NODE_VERIFY_IMAGE: disallowed image reference format")
    return raw


def configured_docker_python_git_verify_image() -> str:
    """Return the validated Docker Python+git sandbox image configured via env or default."""
    raw = str(
        os.environ.get("TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE")
        or DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE
    ).strip()
    if not _IMAGE_RE.fullmatch(raw) or ".." in raw:
        raise ValueError("invalid TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE: disallowed image reference format")
    return raw


def commands_need_git_binary(
    commands: list[Any] | tuple[Any, ...] | None,
    *,
    timeout_default: int = 180,
) -> bool:
    """Return True if any verify command requires the `git` binary inside the sandbox."""
    if not commands:
        return False
    from .runtime import parse_verify_command

    for idx, raw in enumerate(commands):
        try:
            _, argv, _, _ = parse_verify_command(raw, idx=idx, timeout_default=timeout_default)
        except ValueError:
            continue
        if not argv:
            continue
        if isinstance(raw, dict) and (raw.get("requiresGit") is True or raw.get("requires_git") is True):
            return True
        exe_base = os.path.basename(argv[0].strip().replace("\\", "/")).lower()
        if exe_base in ("git", "git.exe"):
            return True
    return False


def commands_have_node_git_requirement(
    commands: list[Any] | tuple[Any, ...] | None,
    *,
    timeout_default: int = 180,
) -> bool:
    """Return True if any Node verify command (`node`/`npm`/`npx`/...) explicitly sets `requiresGit=True`.

    The default Node isolated verify image (`node:22-slim`) does not bundle `git`, so callers
    can surface an explicit preflight warning instead of silently falling back to `node:22-slim`.
    """
    if not commands:
        return False
    from .runtime import parse_verify_command

    for idx, raw in enumerate(commands):
        if not (isinstance(raw, dict) and (raw.get("requiresGit") is True or raw.get("requires_git") is True)):
            continue
        try:
            _, argv, _, _ = parse_verify_command(raw, idx=idx, timeout_default=timeout_default)
        except ValueError:
            continue
        if not argv:
            continue
        exe_base = os.path.basename(argv[0].strip().replace("\\", "/")).lower()
        container_exe = _CONTAINER_EXE_MAP.get(exe_base)
        if container_exe in _NODE_CONTAINER_EXES:
            return True
    return False


def select_docker_verify_image(
    container_exe: str,
    *,
    explicit_image: str | None = None,
    needs_git: bool = False,
) -> str:
    """Select the validated Docker sandbox image for `container_exe`.

    Contract:
    - Node executables (`_NODE_CONTAINER_EXES`) always route to the Node image
      (`DEFAULT_DOCKER_NODE_VERIFY_IMAGE`, `node:22-slim`, which does not bundle `git` by default),
      even when `needs_git=True`. Preflight inspects `commands_have_node_git_requirement()` to
      emit an explicit `node_git_verify_unsupported` warning.
    - Python / `git` executables with `needs_git=True` (or `container_exe == "git"`) route to
      `DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE` (`teamup-python-git:3.12-slim`).
    """
    if explicit_image is not None:
        raw = str(explicit_image).strip()
        if not _IMAGE_RE.fullmatch(raw) or ".." in raw:
            raise ValueError("invalid docker verify image: disallowed image reference format")
        return raw
    if container_exe in _NODE_CONTAINER_EXES:
        raw_node = os.environ.get("TEAMUP_DOCKER_NODE_VERIFY_IMAGE")
        if raw_node is not None and raw_node != "":
            return configured_docker_node_verify_image()
        raw_default = os.environ.get("TEAMUP_DOCKER_VERIFY_IMAGE")
        if raw_default is not None and raw_default != "":
            return configured_docker_verify_image()
        return DEFAULT_DOCKER_NODE_VERIFY_IMAGE
    if needs_git or container_exe == "git":
        raw_py_git = os.environ.get("TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE")
        if raw_py_git is not None and raw_py_git != "":
            return configured_docker_python_git_verify_image()
        raw_default = os.environ.get("TEAMUP_DOCKER_VERIFY_IMAGE")
        if raw_default is not None and raw_default != "":
            return configured_docker_verify_image()
        return DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE
    return configured_docker_verify_image()


def required_docker_verify_images(
    commands: list[Any] | tuple[Any, ...] | None = None,
    *,
    explicit_image: str | None = None,
    timeout_default: int = 180,
) -> list[str]:
    """Return the ordered distinct Docker images required to run `commands`."""
    required: list[str] = []
    if commands:
        from .runtime import parse_verify_command

        for idx, raw in enumerate(commands):
            try:
                _, argv, _, _ = parse_verify_command(raw, idx=idx, timeout_default=timeout_default)
            except ValueError:
                continue
            if not argv:
                continue
            exe_base = argv[0].strip().lower()
            container_exe = _CONTAINER_EXE_MAP.get(exe_base)
            if not container_exe:
                continue
            cmd_needs_git = bool(
                isinstance(raw, dict)
                and (raw.get("requiresGit") is True or raw.get("requires_git") is True)
            )
            req_img = select_docker_verify_image(
                container_exe,
                explicit_image=explicit_image,
                needs_git=cmd_needs_git,
            )
            if req_img not in required:
                required.append(req_img)
    if not required:
        required.append(
            select_docker_verify_image("", explicit_image=explicit_image)
            if explicit_image is not None
            else configured_docker_verify_image()
        )
    return required


def probe_python_git_verify_image(
    *,
    timeout: float = 5.0,
    deadline: float | None = None,
    probe_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Probe whether the configured Python+git isolated verify image is available."""
    try:
        img = select_docker_verify_image("git")
    except ValueError as exc:
        return {
            "ok": False,
            "image": "",
            "hasGitImage": False,
            "reason": str(exc),
        }
    eff_probe = probe_fn if probe_fn is not None else probe_docker_verify_runtime
    try:
        probe = eff_probe(image=img, timeout=timeout, deadline=deadline)
    except Exception as exc:
        return {
            "ok": False,
            "image": img,
            "hasGitImage": False,
            "reason": f"probe_failed: {type(exc).__name__}",
        }
    if not isinstance(probe, dict):
        return {
            "ok": False,
            "image": img,
            "hasGitImage": False,
            "reason": "invalid_probe_result",
        }
    ok = bool(probe.get("ok"))
    return {
        "ok": ok,
        "image": str(probe.get("image") or img),
        "hasGitImage": ok,
        "reason": str(probe.get("reason") or ""),
    }


def probe_docker_verify_for_commands(
    commands: list[Any] | tuple[Any, ...] | None = None,
    *,
    explicit_image: str | None = None,
    timeout: float = 5.0,
    deadline: float | None = None,
    timeout_default: int = 180,
) -> dict[str, Any]:
    """Probe every Docker image required by `commands`, failing closed on the first missing/invalid image."""
    try:
        images = required_docker_verify_images(
            commands,
            explicit_image=explicit_image,
            timeout_default=timeout_default,
        )
    except ValueError as exc:
        return {
            "ok": False,
            "dockerExe": "",
            "image": "",
            "images": [],
            "imageProbes": {},
            "osType": "",
            "reason": str(exc),
        }
    last_probe: dict[str, Any] | None = None
    image_probes: dict[str, dict[str, Any]] = {}
    for req_img in images:
        probe = probe_docker_verify_runtime(image=req_img, timeout=timeout, deadline=deadline)
        last_probe = probe
        if not probe.get("ok"):
            return {**probe, "images": images, "imageProbes": image_probes}
        image_probes[req_img] = probe
    if last_probe is None:
        return {
            "ok": False,
            "dockerExe": "",
            "image": "",
            "images": images,
            "imageProbes": {},
            "osType": "",
            "reason": "no_docker_image",
        }
    return {**last_probe, "images": images, "imageProbes": image_probes}


def _is_invalid_image_config_reason(reason: str) -> bool:
    clean = str(reason or "").strip().lower()
    return clean == "invalid_docker_verify_image" or clean.startswith("invalid ")


def probe_remote_verify_readiness(
    commands: list[Any] | tuple[Any, ...] | None = None,
    *,
    explicit_image: str | None = None,
    timeout: float = 5.0,
    deadline: float | None = None,
    timeout_default: int = 180,
    mode: str | None = None,
) -> dict[str, Any]:
    """Evaluate remote-worker verification readiness according to TEAMUP_REMOTE_VERIFY_MODE.

    - `host`: skip Docker probing completely; ready with `verifyMode="host"`.
    - `docker`: strict fail-closed Docker probe; returns `ok=False` when Docker/image is missing.
    - `auto` (default): use Docker (`verifyMode="docker"`) when ready; automatically fall back to
      host verification (`ok=True`, `verifyMode="host_fallback"`) when Docker or required image(s)
      are unavailable (while still failing closed on explicitly malformed image config or an
      already-exhausted deadline).
    """
    eff_mode = (
        str(mode).strip().lower()
        if mode is not None and str(mode).strip().lower() in VALID_REMOTE_VERIFY_MODES
        else configured_remote_verify_mode()
    )
    if eff_mode == REMOTE_VERIFY_MODE_HOST:
        return {
            "ok": True,
            "verifyMode": REMOTE_VERIFY_MODE_HOST,
            "configuredMode": REMOTE_VERIFY_MODE_HOST,
            "dockerReady": False,
            "dockerExe": "",
            "image": "",
            "images": [],
            "imageProbes": {},
            "osType": "",
            "reason": "",
            "dockerReason": "skipped_host_mode",
        }
    probe = probe_docker_verify_for_commands(
        commands,
        explicit_image=explicit_image,
        timeout=timeout,
        deadline=deadline,
        timeout_default=timeout_default,
    )
    if probe.get("ok"):
        return {
            **probe,
            "ok": True,
            "verifyMode": REMOTE_VERIFY_MODE_DOCKER,
            "configuredMode": eff_mode,
            "dockerReady": True,
            "reason": "",
            "dockerReason": "",
        }
    docker_reason = str(probe.get("reason") or "")
    if eff_mode == REMOTE_VERIFY_MODE_DOCKER:
        return {
            **probe,
            "ok": False,
            "verifyMode": REMOTE_VERIFY_MODE_DOCKER,
            "configuredMode": REMOTE_VERIFY_MODE_DOCKER,
            "dockerReady": False,
            "dockerReason": docker_reason,
        }
    # Auto mode: fail closed on invalid explicit image config or exhausted caller deadline.
    if _is_invalid_image_config_reason(docker_reason):
        return {
            **probe,
            "ok": False,
            "verifyMode": REMOTE_VERIFY_MODE_DOCKER,
            "configuredMode": REMOTE_VERIFY_MODE_AUTO,
            "dockerReady": False,
            "dockerReason": docker_reason,
        }
    if deadline is not None and bool(probe.get("timedOut")) and (deadline - time.monotonic()) <= 0.0:
        return {
            **probe,
            "ok": False,
            "verifyMode": REMOTE_VERIFY_MODE_AUTO,
            "configuredMode": REMOTE_VERIFY_MODE_AUTO,
            "dockerReady": False,
            "dockerReason": docker_reason,
        }
    return {
        **probe,
        "ok": True,
        "verifyMode": "host_fallback",
        "configuredMode": REMOTE_VERIFY_MODE_AUTO,
        "dockerReady": False,
        "reason": "",
        "dockerReason": docker_reason,
    }


def call_isolated_verify_checker(
    checker: Any,
    commands: list[Any] | tuple[Any, ...] | None = None,
) -> tuple[bool, str]:
    """Invoke a runtime isolated-verify readiness checker without masking internal TypeError."""
    if callable(checker):
        se = getattr(checker, "side_effect", None)
        sig_target = (
            se
            if callable(se) and not isinstance(se, type) and not isinstance(se, BaseException)
            else checker
        )
        try:
            sig = inspect.signature(sig_target)
        except (TypeError, ValueError):
            return False, "isolated_probe_error: uninspectable_checker"
        params = sig.parameters
        accepts_pos = any(
            p.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
            )
            for p in params.values()
        )
        cmd_param = params.get("commands")
        accepts_kw_commands = (
            (cmd_param is not None and cmd_param.kind == inspect.Parameter.KEYWORD_ONLY)
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        )
        try:
            if accepts_pos:
                res = checker(commands)
            elif accepts_kw_commands:
                res = checker(commands=commands)
            else:
                res = checker()
            if isinstance(res, dict):
                return bool(res.get("ok")), str(res.get("reason") or "")
            ok, reason = res
            return bool(ok), str(reason or "")
        except Exception as exc:
            return False, f"isolated_probe_error: {type(exc).__name__}"
    probe = probe_remote_verify_readiness(commands)
    return bool(probe.get("ok")), str(probe.get("reason") or "")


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


def build_python_git_verify_image(
    *,
    image: str | None = None,
    base_image: str | None = None,
    timeout: float = 300.0,
) -> dict[str, Any]:
    """Build the local Python+git Docker verify image (default: teamup-python-git:3.12-slim)."""
    try:
        target = select_docker_verify_image("git", explicit_image=image)
        if base_image is not None:
            raw_base = str(base_image).strip()
            if not raw_base or ".." in raw_base or not _IMAGE_RE.fullmatch(raw_base):
                raise ValueError("invalid base image reference format")
            eff_base = raw_base
        else:
            eff_base = configured_docker_verify_image()
    except ValueError as exc:
        return {
            "ok": False,
            "image": str(image or ""),
            "baseImage": str(base_image or ""),
            "reason": str(exc),
            "output": "",
        }

    docker_exe = resolve_docker_exe()
    if not docker_exe:
        return {
            "ok": False,
            "image": target,
            "baseImage": eff_base,
            "reason": "docker_cli_not_found",
            "output": "",
        }

    dockerfile = PYTHON_GIT_VERIFY_DOCKERFILE_TMPL.format(base_image=eff_base)
    host_env = _minimal_host_docker_env()
    try:
        proc = subprocess.run(
            [docker_exe, "build", "-t", target, "-"],
            input=dockerfile,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(10.0, float(timeout)),
            env=host_env,
            **windows_no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "ok": False,
            "image": target,
            "baseImage": eff_base,
            "reason": f"docker_build_failed: {type(exc).__name__}",
            "output": "",
        }
    combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    if proc.returncode != 0:
        return {
            "ok": False,
            "image": target,
            "baseImage": eff_base,
            "reason": f"docker_build_exited_{proc.returncode}",
            "output": combined[-800:],
        }
    return {
        "ok": True,
        "image": target,
        "baseImage": eff_base,
        "reason": "",
        "output": combined[-400:],
    }


def capture_checkout_pin(
    worktree_dir: Path, base: str, *, is_sensitive_fn: Callable[[str], bool] | None = None,
) -> tuple[str, tuple[tuple[str, bytes], ...]]:
    """Use the same visibility rules as the sandbox, before the lease is published."""
    files: dict[str, bytes] = {}
    seal_worktree_snapshot(worktree_dir, None, _digests=files, is_sensitive_fn=is_sensitive_fn)
    return base, tuple(files.items())


def seal_worktree_snapshot(
    worktree_dir: Path,
    snapshot_dir: Path | None,
    *,
    _digests: dict[str, bytes] | None = None,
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
    dst_root = Path(snapshot_dir).resolve() if snapshot_dir is not None else None
    if dst_root is not None:
        dst_root.mkdir(parents=True, exist_ok=True)
    elif _digests is None:
        raise ValueError("a snapshot destination or digest sink is required")
    if dst_root is not None and os.name != "nt":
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
                    if dst_root is None:
                        stack.append((Path(entry.path), rel))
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
                target_path = None
                if dst_root is not None:
                    target_path = dst_root.joinpath(*rel.split("/"))
                    try:
                        target_path.resolve(strict=False).relative_to(dst_root)
                    except ValueError as exc:
                        raise ValueError(f"snapshot_path_escape: {rel}") from exc
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                copied_this = 0
                with ExitStack() as resources:
                    if os.name != "nt":
                        fd = os.open(entry.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                        resources.callback(os.close, fd)
                        if not stat.S_ISREG(os.fstat(fd).st_mode):
                            raise ValueError(f"snapshot_source_changed_non_regular: {rel}")
                        src_f = resources.enter_context(os.fdopen(fd, "rb", closefd=False))
                    else:
                        src_f = resources.enter_context(open(entry.path, "rb"))
                    dst_f = resources.enter_context(open(target_path, "wb")) if target_path else None
                    digest = hashlib.sha256() if _digests is not None else None
                    while chunk := src_f.read(65536):
                        copied_this += len(chunk)
                        if bytes_copied + copied_this > max_bytes:
                            raise ValueError(f"snapshot_size_limit_exceeded ({max_bytes} bytes)")
                        if dst_f is not None:
                            dst_f.write(chunk)
                        if digest is not None:
                            digest.update(chunk)
                    if _digests is not None and digest is not None:
                        _digests[rel] = digest.digest()
                if target_path and os.name != "nt":
                    try:
                        os.chmod(target_path, 0o644)
                    except OSError:
                        pass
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
    directories: dict[Path, set[str]] = {}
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
                if cur not in directories:
                    directories[cur] = set(os.listdir(cur))
                exact_names = directories[cur]
            except FileNotFoundError:
                target_st = None
                missing = True
                break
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
        digest = hashlib.sha256()
        with open(cur, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
        actual = digest.hexdigest()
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


def _sanitized_git_env() -> dict[str, str]:
    """Return a clean environment for host Git checks with inherited GIT_* routing/config stripped."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith("GIT_")
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C.UTF-8"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _snapshot_baseline_mismatch(
    worktree_dir: Path,
    snapshot_dir: Path,
    meta_root: Path,
    expected_git_base: str,
    expected_snapshot_files: dict[str, str] | None,
    is_sensitive_fn: Callable[[str], bool],
    *,
    checkout_pin: tuple[str, tuple[tuple[str, bytes], ...]] | None = None,
    deadline: float | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[str, str] | None:
    """Verify untouched baseline files and absence of extra files in the sealed snapshot.

    Compare with the actual checkout frozen before dispatch. For standalone
    callers without a dispatch, Git renders a reference in a private worktree.
    Both paths use the pinned base for path membership and filter checks.
    """
    if not expected_git_base:
        return None

    next_poll = 0.0

    def _check_abort(*, force: bool = True) -> tuple[str, str] | None:
        nonlocal next_poll
        if cancel_check is not None and (force or time.monotonic() >= next_poll):
            if cancel_check():
                return ("task_cancelled", "task cancelled during snapshot baseline check")
            next_poll = time.monotonic() + 0.25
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

    try:
        metadata = (Path(worktree_dir) / ".git").lstat()
        if _is_link_or_reparse(metadata):
            return ("mcp_verify_content_drift", "unexpected git metadata link")
    except (FileNotFoundError, NotADirectoryError):
        return ("mcp_verify_content_drift", "expected git baseline metadata missing (.git absent)")
    except OSError as exc:
        return ("isolated_verify_unavailable", f"unable to inspect git metadata: {type(exc).__name__}")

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
        reference: Path | None = None,
        env: dict[str, str] | None = None,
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
            str(reference or worktree_dir),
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
                env=env if env is not None else git_env,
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
        # checkout-index can exit 0 after a failed working-tree-encoding conversion.
        if reference is not None and proc.stderr:
            return None, ("isolated_verify_unavailable", f"git {label} reported a conversion or checkout diagnostic")
        if proc.returncode not in ok_codes:
            return None, ("isolated_verify_unavailable", f"git {label} exited with code {proc.returncode}")
        return proc, None

    if not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", expected_git_base):
        return ("isolated_verify_unavailable", "a pinned commit is required for verification")
    git_env["GIT_NO_REPLACE_OBJECTS"] = "1"
    git_env["GIT_NO_LAZY_FETCH"] = "1"
    # 1) List baseline tree blobs.
    ls_proc, ls_err = _run_git_bounded(
        ["ls-tree", "-r", "-l", "-z", "--full-tree", str(expected_git_base)],
        label="ls-tree",
        cap=30.0,
    )
    if ls_err is not None or ls_proc is None:
        return ls_err

    raw_ls = ls_proc.stdout or b""
    if raw_ls and not raw_ls.endswith(b"\x00"):
        return ("isolated_verify_unavailable", "truncated git ls-tree output during snapshot baseline check")

    base_regular: dict[str, int] = {}
    for raw_entry in raw_ls[:-1].split(b"\x00") if raw_ls else []:
        if not raw_entry:
            continue
        tab_idx = raw_entry.find(b"\t")
        if tab_idx <= 0:
            return ("isolated_verify_unavailable", "malformed git ls-tree entry during snapshot baseline check")
        hdr_fields = raw_entry[:tab_idx].decode("ascii", errors="replace").split()
        if len(hdr_fields) != 4:
            return ("isolated_verify_unavailable", "malformed git ls-tree header during snapshot baseline check")
        mode, obj_type, oid = hdr_fields[0], hdr_fields[1], hdr_fields[2]
        rel = raw_entry[tab_idx + 1 :].decode("utf-8", errors="surrogateescape")
        if os.name == "nt":
            rel = rel.replace("\\", "/")
        if obj_type == "blob" and mode in ("100644", "100755"):
            if not re.fullmatch(r"[0-9]{1,18}", hdr_fields[3]) or rel in base_regular:
                return ("isolated_verify_unavailable", "invalid baseline file metadata")
            base_regular[rel] = int(hdr_fields[3])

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

    pinned = None
    if checkout_pin is not None:
        if checkout_pin[0] != expected_git_base:
            return ("isolated_verify_unavailable", "dispatch base does not match verification base")
        pinned = dict(checkout_pin[1])
        if (pinned.keys() - cand_all) != set(expected_untouched):
            return ("mcp_verify_content_drift", "dispatch file set differs from Git baseline")
    if not expected_untouched:
        return None

    if len(expected_untouched) > _SNAP_MAX_FILES or (
        pinned is None and sum(base_regular[p] for p in expected_untouched) > _SNAP_MAX_BYTES
    ):
        return ("isolated_verify_unavailable", "baseline checkout exceeds snapshot limits")

    def _check_filters(batch, paths, **opts):
        attrs, error = _run_git_bounded(
            ["-c", f"core.attributesFile={os.devnull}", f"--attr-source={expected_git_base}",
             "check-attr", f"--source={expected_git_base}", "-z", "--stdin", "filter"],
            label="check-attr", input_bytes=paths, **opts,
        )
        if error:
            return error
        assert attrs is not None
        triplets = attrs.stdout.split(b"\0")
        if len(triplets) != len(batch) * 3 + 1 or triplets[-1]:
            return ("isolated_verify_unavailable", "incomplete checkout attributes")
        for idx, rel in enumerate(batch):
            name, attr, value = triplets[idx * 3:idx * 3 + 3]
            if name != rel.encode("utf-8", errors="surrogateescape") or attr != b"filter":
                return ("isolated_verify_unavailable", "invalid checkout attributes")
            if value not in (b"unspecified", b"unset"):
                return ("isolated_verify_unavailable", f"unsupported external checkout filter: {rel}")
        return None

    if pinned is not None:
        # Never materialise a second checkout for a live lease. Git supplies
        # membership and filter metadata, the dispatch supplies the exact bytes.
        for start in range(0, len(expected_untouched), 500):
            batch = expected_untouched[start:start + 500]
            paths = b"".join(p.encode("utf-8", errors="surrogateescape") + b"\0" for p in batch)
            error = _check_filters(batch, paths)
            if error:
                return error
            try:
                # Applying upstream .gitattributes changes incrementally can leave
                # different bytes than a fresh checkout of exactly the same tree.
                for rel in batch:
                    digest = hashlib.sha256()
                    with (snapshot_dir / rel).open("rb") as snap:
                        while True:
                            abort = _check_abort(force=False)
                            if abort:
                                return abort
                            chunk = snap.read(65536)
                            if not chunk:
                                break
                            digest.update(chunk)
                    if digest.digest() != pinned[rel]:
                        return ("mcp_verify_content_drift", f"dispatch file modified in snapshot: {rel}")
            except OSError as exc:
                return ("isolated_verify_unavailable", f"unable to read snapshot: {type(exc).__name__}")
        return _check_abort()

    # Resolve the object store once. Never use the live index, config includes or
    # mutable .gitattributes in the checkout that supplies the bytes to compare.
    cfg, error = _run_git_bounded(
        ["config", "--null", "--get-regexp", r"^core\.(autocrlf|eol)$"],
        label="config", cap=10.0, ok_codes=(0, 1),
    )
    if error:
        return error
    eol_config: list[str] = []
    assert cfg is not None
    cfg_data = cfg.stdout or b""
    if cfg_data and not cfg_data.endswith(b"\0"):
        return ("isolated_verify_unavailable", "truncated git config")
    for record in cfg_data.split(b"\0"):
        if not record:
            continue
        key, sep, value = record.partition(b"\n")
        if key.lower() not in (b"core.autocrlf", b"core.eol") or not value.isascii():
            return ("isolated_verify_unavailable", "invalid git checkout setting")
        setting = (value if sep else b"true").decode("ascii")
        eol_config.extend(["-c", f"{key.decode('ascii')}={setting}"])
    objects, error = _run_git_bounded(
        ["rev-parse", "--path-format=absolute", "--git-path", "objects"], label="object store",
    )
    if error:
        return error
    assert objects is not None
    odb = os.fsdecode(objects.stdout.rstrip(b"\r\n"))
    if not os.path.isabs(odb) or os.pathsep in odb or "\n" in odb or "\0" in odb:
        return ("isolated_verify_unavailable", "invalid git object store")
    isolated_env = {k: v for k, v in git_env.items() if not k.upper().startswith("GIT_")}
    isolated_env.update(
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ATTR_NOSYSTEM="1",
        GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0",
    )
    try:
        with tempfile.TemporaryDirectory(dir=meta_root, prefix="base-") as temp:
            reference = Path(temp)
            fmt = "sha256" if len(expected_git_base) == 64 else "sha1"
            _, error = _run_git_bounded(
                ["init", "-q", "--template=", "--initial-branch=reference", f"--object-format={fmt}"],
                reference=reference, env=isolated_env, label="init",
            )
            if error:
                return error
            isolated_env.update(
                GIT_ALTERNATE_OBJECT_DIRECTORIES=odb,
                GIT_DIR=str(reference / ".git"),
                GIT_INDEX_FILE=str(reference / ".git" / "index"),
                GIT_WORK_TREE=str(reference),
            )

            def _reference_git(args: list[str], data: bytes | None = None):
                return _run_git_bounded(
                    ["-c", f"core.attributesFile={os.devnull}", "-c", "core.symlinks=false",
                     *eol_config, f"--attr-source={expected_git_base}", *args],
                    label=args[0], reference=reference, env=isolated_env, input_bytes=data,
                )

            _, error = _reference_git(["read-tree", expected_git_base])
            if error:
                return error
            # Only regular, visible, unchanged paths. No checkout of links, gitlinks
            # or private files. Compare streams instead of buffering an entire batch.
            total = 0
            start = 0
            while start < len(expected_untouched):
                batch: list[str] = []
                raw_bytes = 0
                for rel in expected_untouched[start:start + 500]:
                    # Bound transient expansion (e.g. ident) in standalone exports.
                    if batch and raw_bytes + base_regular[rel] > 4 * 1024 * 1024:
                        break
                    batch.append(rel)
                    raw_bytes += base_regular[rel]
                start += len(batch)
                paths = b"".join(p.encode("utf-8", errors="surrogateescape") + b"\0" for p in batch)
                error = _check_filters(batch, paths, reference=reference, env=isolated_env)
                if error:
                    return error
                _, error = _reference_git(["checkout-index", "-z", "--stdin"], paths)
                if error:
                    return error
                for rel in batch:
                    with (reference / rel).open("rb") as ref, (snapshot_dir / rel).open("rb") as snap:
                        while True:
                            abort = _check_abort(force=False)
                            if abort:
                                return abort
                            chunk = ref.read(64 * 1024)
                            total += len(chunk)
                            if total > _SNAP_MAX_BYTES:
                                return ("isolated_verify_unavailable", "checkout exceeds snapshot size limit")
                            if chunk != snap.read(64 * 1024):
                                return ("mcp_verify_content_drift", f"baseline file modified in snapshot: {rel}")
                            if not chunk:
                                break
                    (reference / rel).unlink()
    except (OSError, ValueError) as exc:
        return ("isolated_verify_unavailable", f"unable to compare Git checkout: {type(exc).__name__}")
    return _check_abort()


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
    checkout_pin: tuple[str, tuple[tuple[str, bytes], ...]] | None = None,
    preprobed_images: dict[str, dict[str, Any]] | None = None,
) -> Any:
    """Execute preset `verifyCommands` against a sealed worktree snapshot inside a hardened container."""
    from .runtime import VerifyResult as _BaseVerifyResult, parse_verify_command

    def VerifyResult(*args: Any, **kwargs: Any) -> Any:  # noqa: N802
        kwargs.setdefault("verify_mode", REMOTE_VERIFY_MODE_DOCKER)
        return _BaseVerifyResult(*args, **kwargs)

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
    passed = 0
    preflight = True
    try:
        if cancel_check and cancel_check():
            return VerifyResult(
                ok=False,
                passed_count=0,
                total_count=len(commands),
                reason_code="task_cancelled",
            )
        cmd_image_by_idx: dict[int, str] = {}
        try:
            for idx, raw in enumerate(commands):
                try:
                    _, argv, _, _ = parse_verify_command(raw, idx=idx, timeout_default=timeout_default)
                except ValueError:
                    continue
                exe_base = argv[0].strip().lower()
                container_exe = _CONTAINER_EXE_MAP.get(exe_base)
                if not container_exe:
                    continue
                cmd_needs_git = bool(
                    isinstance(raw, dict)
                    and (raw.get("requiresGit") is True or raw.get("requires_git") is True)
                )
                cmd_image_by_idx[idx] = select_docker_verify_image(
                    container_exe,
                    explicit_image=image,
                    needs_git=cmd_needs_git,
                )
            required_images: list[str | None] = list(
                required_docker_verify_images(
                    commands,
                    explicit_image=image,
                    timeout_default=timeout_default,
                )
            )
        except ValueError as exc:
            return VerifyResult(
                ok=False,
                passed_count=0,
                total_count=len(commands),
                reason_code="isolated_verify_unavailable",
                failure={
                    "checkName": "isolated-docker-preflight",
                    "exitCode": -1,
                    "outputPreview": redact_secrets_only(f"isolated docker verify unavailable: {exc}")[:1200],
                },
            )

        image_to_probe: dict[str, dict[str, Any]] = {}
        docker_exe = ""
        cached_probes = preprobed_images if isinstance(preprobed_images, dict) else {}
        for req_img in required_images:
            if cancel_check and cancel_check():
                return VerifyResult(
                    ok=False,
                    passed_count=0,
                    total_count=len(commands),
                    reason_code="task_cancelled",
                    verify_mode=REMOTE_VERIFY_MODE_DOCKER,
                )
            reused_probe = cached_probes.get(req_img) if req_img is not None else None
            if (
                isinstance(reused_probe, dict)
                and bool(reused_probe.get("ok"))
                and str(reused_probe.get("dockerExe") or "").strip()
            ):
                probe = reused_probe
                rem_probe = None
            else:
                rem_probe = None
                if deadline is not None:
                    rem_probe = deadline - time.monotonic()
                    if rem_probe <= 0.0:
                        return VerifyResult(
                            ok=False,
                            passed_count=0,
                            total_count=len(commands),
                            reason_code="verify_hook_timeout",
                            prelaunch_unavailable=(passed == 0),
                            failure={
                                "checkName": "isolated-docker-preflight",
                                "exitCode": None,
                                "outputPreview": "verification total timeout budget exceeded",
                            },
                            verify_mode=REMOTE_VERIFY_MODE_DOCKER,
                        )
                    probe = probe_docker_verify_runtime(req_img, timeout=min(5.0, rem_probe), deadline=deadline)
                else:
                    probe = probe_docker_verify_runtime(req_img)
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
                        prelaunch_unavailable=(passed == 0),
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
            if req_img is not None:
                image_to_probe[req_img] = probe
            if not docker_exe:
                docker_exe = str(probe["dockerExe"])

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
                prelaunch_unavailable=(passed == 0),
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
                checkout_pin=checkout_pin,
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
                    prelaunch_unavailable=err_rc == "verify_hook_timeout",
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
            try:
                valid_cwd = stat.S_ISDIR(snap_cwd.stat().st_mode)
            except (FileNotFoundError, NotADirectoryError):
                valid_cwd = False
            if not valid_cwd:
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
                        prelaunch_unavailable=(passed == 0),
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
            cmd_image = cmd_image_by_idx.get(idx)
            if cmd_image is None or cmd_image not in image_to_probe:
                cmd_needs_git = bool(
                    isinstance(raw, dict)
                    and (raw.get("requiresGit") is True or raw.get("requires_git") is True)
                )
                cmd_image = select_docker_verify_image(
                    container_exe,
                    explicit_image=image,
                    needs_git=cmd_needs_git,
                )
            cmd_probe = image_to_probe.get(cmd_image)
            if cmd_probe is None:
                return VerifyResult(
                    ok=False,
                    passed_count=passed,
                    total_count=len(commands),
                    reason_code="isolated_verify_unavailable",
                    failure={
                        "checkName": "isolated-docker-preflight",
                        "exitCode": -1,
                        "outputPreview": redact_secrets_only(
                            f"isolated docker verify unavailable: image not probed ({cmd_image})"
                        )[:1200],
                    },
                )
            eff_cmd_image = str(cmd_probe["image"]) if cmd_probe.get("image") else cmd_image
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
                eff_cmd_image,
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
                            prelaunch_unavailable=(passed == 0),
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
                        prelaunch_unavailable=(passed == 0),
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
                    prelaunch_unavailable=(passed == 0),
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
                        prelaunch_unavailable=(passed == 0),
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
                # This is the first point at which a command may actually run.
                preflight = False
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
                    verify_mode=REMOTE_VERIFY_MODE_DOCKER,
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
                    verify_mode=REMOTE_VERIFY_MODE_DOCKER,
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
                    verify_mode=REMOTE_VERIFY_MODE_DOCKER,
                )
            passed += 1

        return VerifyResult(ok=True, passed_count=passed, total_count=len(commands), verify_mode=REMOTE_VERIFY_MODE_DOCKER)
    except (JobDrainUnverified, JobLaunchUnstarted):
        raise
    except Exception as exc:
        if not preflight:
            raise
        return VerifyResult(
            ok=False, passed_count=0, total_count=len(commands),
            reason_code="isolated_verify_unavailable",
            failure={"checkName": "isolated-snapshot-verify", "exitCode": -1,
                     "outputPreview": f"preflight failed: {type(exc).__name__}"},
        )
    finally:
        try:
            if meta_root is not None:
                shutil.rmtree(meta_root, ignore_errors=True)
            if not keep_snap_root and snap_root is not None:
                shutil.rmtree(snap_root, ignore_errors=True)
        finally:
            eff_sem.release()


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(
        prog="python -B -m teamupd.docker_verify",
        description="Inspect or build Team Up isolated Docker verification images.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe-git-image", help="Check whether teamup-python-git:3.12-slim is ready.")
    p_build = sub.add_parser("build-git-image", help="Build teamup-python-git:3.12-slim from python:3.12-slim + git.")
    p_build.add_argument("--image", default=None, help="Target image tag (default: teamup-python-git:3.12-slim).")
    p_build.add_argument("--base-image", default=None, help="Base Python image (default: python:3.12-slim).")
    p_build.add_argument("--timeout", type=float, default=300.0, help="Build timeout in seconds.")

    args = parser.parse_args(argv)
    if args.cmd == "probe-git-image":
        res = probe_python_git_verify_image()
    else:
        res = build_python_git_verify_image(
            image=args.image,
            base_image=args.base_image,
            timeout=args.timeout,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
