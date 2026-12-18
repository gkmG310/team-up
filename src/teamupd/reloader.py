from __future__ import annotations

import argparse
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from typing import Any, Callable
import uuid


RELEASE_STATE_FILE = "release-state.json"
RELEASES_DIR_NAME = "releases"
LAST_GOOD_DIR_NAME = "last-good"
RUNTIME_SUBPATHS = ("src", "window/kimi_vendor", "scripts")


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _default_release_state() -> dict[str, Any]:
    return {"lastGood": None, "upgrade": {"state": "idle"}}


def read_release_state(data_root: Path) -> dict[str, Any]:
    try:
        payload = json.loads((Path(data_root) / RELEASE_STATE_FILE).read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return _default_release_state()
        if not isinstance(payload.get("upgrade"), dict):
            payload["upgrade"] = {"state": "idle"}
        payload.setdefault("lastGood", None)
        return payload
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return _default_release_state()


def write_release_state(data_root: Path, state: dict[str, Any]) -> Path:
    data_root = Path(data_root)
    data_root.mkdir(parents=True, exist_ok=True)
    destination = data_root / RELEASE_STATE_FILE
    temporary = data_root / f".{RELEASE_STATE_FILE}.{uuid.uuid4().hex}.tmp"
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return destination


def resolve_git_head_sha(repo_root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if result.returncode != 0:
            return ""
        value = result.stdout.strip()
        return value if value and all(char in "0123456789abcdefABCDEF" for char in value) else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def _is_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    if stat.S_ISLNK(info.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and info.st_file_attributes & reparse_flag)


def validate_snapshot_dir(data_root: Path, snapshot_dir: Path) -> bool:
    try:
        data_root = Path(data_root)
        releases = data_root / RELEASES_DIR_NAME
        snapshot_dir = Path(snapshot_dir)
        if _is_reparse_point(releases) or _is_reparse_point(snapshot_dir):
            return False
        resolved_releases = releases.resolve(strict=True)
        resolved_snapshot = snapshot_dir.resolve(strict=True)
        if resolved_snapshot == resolved_releases or resolved_releases not in resolved_snapshot.parents:
            return False
        for required in (Path("src/teamupd/__init__.py"), Path("manifest.json")):
            candidate = resolved_snapshot / required
            if _is_reparse_point(candidate) or not candidate.is_file():
                return False
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _copy_ignore(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        path = Path(directory) / name
        if name in {"__pycache__", ".DS_Store"} or path.suffix.lower() in {".pyc", ".pyo"}:
            ignored.add(name)
            continue
        try:
            if path.is_symlink():
                ignored.add(name)
        except OSError:
            ignored.add(name)
    return ignored


def record_healthy_release(
    data_root: Path,
    repo_root: Path,
    *,
    version: str,
    deployment_id: str,
    commit_sha: str = "",
    is_rollback: bool = False,
) -> dict[str, Any]:
    data_root = Path(data_root)
    repo_root = Path(repo_root)
    state = read_release_state(data_root)
    if is_rollback:
        return state

    last_good = data_root / RELEASES_DIR_NAME / LAST_GOOD_DIR_NAME
    commit_sha = commit_sha or resolve_git_head_sha(repo_root)
    metadata = state.get("lastGood")
    if isinstance(metadata, dict) and validate_snapshot_dir(data_root, Path(str(metadata.get("snapshotDir", "")))):
        if (
            metadata.get("version") == version
            and metadata.get("commitSha", "") == commit_sha
            and metadata.get("repoRoot") == str(repo_root)
        ):
            return state

    releases = data_root / RELEASES_DIR_NAME
    releases.mkdir(parents=True, exist_ok=True)
    staging = releases / f".staging-{uuid.uuid4().hex}"
    previous = releases / f".prev-{uuid.uuid4().hex}"
    verified_at = _utcnow()
    try:
        staging.mkdir()
        for relative in RUNTIME_SUBPATHS:
            source = repo_root / relative
            if not source.exists():
                continue
            if source.is_symlink() or not source.is_dir():
                continue
            shutil.copytree(source, staging / relative, ignore=_copy_ignore)
        manifest = {
            "version": version,
            "deploymentId": deployment_id,
            "commitSha": commit_sha,
            "repoRoot": str(repo_root),
            "verifiedAt": verified_at,
        }
        (staging / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        had_previous = last_good.exists()
        if had_previous:
            os.replace(last_good, previous)
        try:
            os.replace(staging, last_good)
        except BaseException:
            if had_previous and previous.exists() and not last_good.exists():
                os.replace(previous, last_good)
            raise
        if previous.exists():
            shutil.rmtree(previous)
        state["lastGood"] = {**manifest, "snapshotDir": str(last_good)}
        write_release_state(data_root, state)
        return state
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        if previous.exists() and last_good.exists():
            shutil.rmtree(previous, ignore_errors=True)


def probe_daemon_ready(
    owner_pid: int,
    port: int,
    data_dir: Path,
    repo_root: Path,
    timeout_sec: float = 1.0,
) -> str:
    module_name = f"_teamup_reloader_cli_{uuid.uuid4().hex}"
    try:
        script = Path(repo_root) / "scripts" / "teamup_cli.py"
        spec = importlib.util.spec_from_file_location(module_name, script)
        if spec is None or spec.loader is None:
            return "not_ready"
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        result = module.probe_cli_ready(
            owner_pid,
            port,
            timeout_sec,
            expected_data_dir=str(data_dir),
        )
        return result if isinstance(result, str) else "not_ready"
    except Exception:
        return "not_ready"


def _default_is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False


def _default_is_port_open(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            connection.settimeout(0.15)
            return connection.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False


def _spawn_daemon(
    *,
    repo_root: Path,
    port: int,
    data_dir: Path,
    python_exe: str,
    runtime_mode: str,
    env: dict[str, str],
) -> subprocess.Popen[Any]:
    return subprocess.Popen(
        [
            python_exe,
            "-B",
            "-m",
            "teamupd",
            "--data-dir",
            str(data_dir),
            "--port",
            str(port),
            "--runtime",
            runtime_mode,
        ],
        cwd=str(repo_root),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _default_terminate_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass


def _process_pid(process: Any) -> int:
    if isinstance(process, int):
        return process
    try:
        return int(process.pid)
    except (AttributeError, TypeError, ValueError):
        return 0


def _runtime_env(repo_root: Path, rollback_dir: Path | None = None) -> dict[str, str]:
    root = rollback_dir or repo_root
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root / "src") + os.pathsep + str(root)
    env.pop("TEAMUP_ROLLBACK_ACTIVE", None)
    if rollback_dir is not None:
        env["TEAMUP_ROLLBACK_ACTIVE"] = "1"
        env["TEAMUP_ORIGINAL_REPO_ROOT"] = str(repo_root)
    else:
        env.pop("TEAMUP_ORIGINAL_REPO_ROOT", None)
    return env


def _update_upgrade(data_dir: Path, **updates: Any) -> dict[str, Any]:
    state = read_release_state(data_dir)
    upgrade = state.setdefault("upgrade", {})
    for key, value in updates.items():
        if value is None:
            upgrade.pop(key, None)
        else:
            upgrade[key] = value
    write_release_state(data_dir, state)
    return state


def _wait_ready(
    *,
    pid: int,
    port: int,
    data_dir: Path,
    active_root: Path,
    timeout_sec: float,
    is_pid_alive: Callable[[int], bool],
    probe_ready: Callable[[int, int, Path, Path], str],
    sleep_fn: Callable[[float], None],
) -> str:
    deadline = time.monotonic() + max(0.0, timeout_sec)
    while True:
        if not is_pid_alive(pid):
            return "daemon_exited"
        try:
            if probe_ready(pid, port, data_dir, active_root) == "ready":
                return "ready"
        except Exception:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "boot_timeout"
        sleep_fn(min(0.05, remaining))


def _cleanup_child(pid: int, is_pid_alive: Callable[[int], bool], terminate_pid: Callable[[int], None]) -> None:
    if not pid:
        return
    try:
        if is_pid_alive(pid):
            terminate_pid(pid)
    except Exception:
        pass


def _rollback_metadata(data_dir: Path, rollback_dir: Path) -> dict[str, Any]:
    state = read_release_state(data_dir)
    last_good = state.get("lastGood")
    if isinstance(last_good, dict) and Path(str(last_good.get("snapshotDir", ""))) == rollback_dir:
        return last_good
    try:
        manifest = json.loads((rollback_dir / "manifest.json").read_text(encoding="utf-8"))
        return manifest if isinstance(manifest, dict) else {}
    except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
        return {}


def execute_reload(
    *,
    old_pid: int,
    port: int,
    data_dir: Path,
    repo_root: Path,
    python_exe: str,
    runtime_mode: str = "local_worktree",
    max_attempts: int = 2,
    boot_timeout: float = 20.0,
    exit_timeout: float = 30.0,
    rollback_dir: Path | None = None,
    is_pid_alive: Callable[[int], bool] | None = None,
    is_port_open: Callable[[int], bool] | None = None,
    spawn_daemon: Callable[..., Any] | None = None,
    probe_ready: Callable[..., str] | None = None,
    terminate_pid: Callable[[int], None] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    data_dir = Path(data_dir)
    repo_root = Path(repo_root)
    alive = is_pid_alive or _default_is_pid_alive
    port_open = is_port_open or _default_is_port_open
    spawn = spawn_daemon or _spawn_daemon
    probe = probe_ready or probe_daemon_ready
    terminate = terminate_pid or _default_terminate_pid
    sleep = sleep_fn or time.sleep

    deadline = time.monotonic() + max(0.0, exit_timeout)
    while True:
        try:
            old_running = alive(old_pid)
            occupied = port_open(port)
        except Exception:
            old_running = True
            occupied = True
        if not old_running and not occupied:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _update_upgrade(data_dir, state="failed", reason="old_daemon_exit_timeout")
            return 1
        sleep(min(0.05, remaining))

    _update_upgrade(data_dir, state="reloading", reason=None)
    attempts = max(1, int(max_attempts))
    failure_reason = "candidate_start_failed"
    for _attempt in range(1, attempts + 1):
        process = None
        pid = 0
        try:
            process = spawn(
                repo_root=repo_root,
                port=port,
                data_dir=data_dir,
                python_exe=python_exe,
                runtime_mode=runtime_mode,
                env=_runtime_env(repo_root),
            )
            pid = _process_pid(process)
            if not pid:
                failure_reason = "candidate_start_failed"
                continue
            outcome = _wait_ready(
                pid=pid,
                port=port,
                data_dir=data_dir,
                active_root=repo_root,
                timeout_sec=boot_timeout,
                is_pid_alive=alive,
                probe_ready=probe,
                sleep_fn=sleep,
            )
            if outcome == "ready":
                failure_reason = "ready"
                _update_upgrade(
                    data_dir,
                    state="idle",
                    lastReloadAt=_utcnow(),
                    reason=None,
                    rollbackActive=None,
                    rolledBackToVersion=None,
                    rolledBackToSha=None,
                    failedAttempts=None,
                )
                state = read_release_state(data_dir)
                state.pop("rollbackActive", None)
                write_release_state(data_dir, state)
                return 0
            failure_reason = outcome
        except Exception:
            failure_reason = "candidate_start_failed"
        finally:
            if pid and failure_reason != "ready":
                _cleanup_child(pid, alive, terminate)

    selected_rollback = rollback_dir
    if selected_rollback is None:
        metadata = read_release_state(data_dir).get("lastGood")
        if isinstance(metadata, dict) and metadata.get("snapshotDir"):
            selected_rollback = Path(str(metadata["snapshotDir"]))
        else:
            selected_rollback = data_dir / RELEASES_DIR_NAME / LAST_GOOD_DIR_NAME
    selected_rollback = Path(selected_rollback)
    if not validate_snapshot_dir(data_dir, selected_rollback):
        _update_upgrade(
            data_dir,
            state="failed",
            reason="rollback_snapshot_unavailable",
            failedAttempts=attempts,
        )
        return 1

    pid = 0
    try:
        process = spawn(
            repo_root=selected_rollback,
            port=port,
            data_dir=data_dir,
            python_exe=python_exe,
            runtime_mode=runtime_mode,
            env=_runtime_env(repo_root, selected_rollback),
        )
        pid = _process_pid(process)
        if pid:
            outcome = _wait_ready(
                pid=pid,
                port=port,
                data_dir=data_dir,
                active_root=selected_rollback,
                timeout_sec=boot_timeout,
                is_pid_alive=alive,
                probe_ready=probe,
                sleep_fn=sleep,
            )
            if outcome == "ready":
                metadata = _rollback_metadata(data_dir, selected_rollback)
                _update_upgrade(
                    data_dir,
                    state="rolled_back",
                    rolledBackToVersion=str(metadata.get("version", "")),
                    rolledBackToSha=str(metadata.get("commitSha", "")),
                    failedAttempts=attempts,
                    reason=failure_reason,
                    rollbackActive=True,
                )
                return 0
            failure_reason = "rollback_" + outcome
        else:
            failure_reason = "rollback_start_failed"
    except Exception:
        failure_reason = "rollback_start_failed"
    finally:
        if pid:
            state = read_release_state(data_dir)
            if state.get("upgrade", {}).get("state") != "rolled_back":
                _cleanup_child(pid, alive, terminate)
    _update_upgrade(data_dir, state="failed", reason=failure_reason, failedAttempts=attempts)
    return 1


def spawn_detached_reloader(
    *,
    old_pid: int,
    port: int,
    data_dir: Path,
    repo_root: Path,
    python_exe: str | None = None,
    runtime_mode: str = "local_worktree",
    max_attempts: int = 2,
    boot_timeout: float = 20.0,
    exit_timeout: float = 30.0,
) -> int:
    data_dir = Path(data_dir)
    repo_root = Path(repo_root)
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    executable = python_exe or sys.executable
    command = [
        executable,
        "-B",
        "-m",
        "teamupd.reloader",
        "--old-pid",
        str(old_pid),
        "--port",
        str(port),
        "--data-dir",
        str(data_dir),
        "--repo-root",
        str(repo_root),
        "--python-exe",
        executable,
        "--runtime-mode",
        runtime_mode,
        "--max-attempts",
        str(max_attempts),
        "--boot-timeout",
        str(boot_timeout),
        "--exit-timeout",
        str(exit_timeout),
    ]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "src") + os.pathsep + str(repo_root)
    options: dict[str, Any] = {}
    if os.name == "nt":
        options["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        options["start_new_session"] = True
    with (logs / "reloader.log").open("ab", buffering=0) as log:
        process = subprocess.Popen(
            command,
            cwd=str(repo_root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            close_fds=True,
            **options,
        )
    return int(process.pid)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -B -m teamupd.reloader")
    parser.add_argument("--old-pid", type=int, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--repo-root", type=Path, required=True)
    parser.add_argument("--python-exe", default=sys.executable)
    parser.add_argument("--runtime-mode", "--runtime", default="local_worktree")
    parser.add_argument("--max-attempts", type=int, default=2)
    parser.add_argument("--boot-timeout", type=float, default=20.0)
    parser.add_argument("--exit-timeout", type=float, default=30.0)
    parser.add_argument("--rollback-dir", type=Path)
    args = parser.parse_args(argv)
    return execute_reload(
        old_pid=args.old_pid,
        port=args.port,
        data_dir=args.data_dir,
        repo_root=args.repo_root,
        python_exe=args.python_exe,
        runtime_mode=args.runtime_mode,
        max_attempts=args.max_attempts,
        boot_timeout=args.boot_timeout,
        exit_timeout=args.exit_timeout,
        rollback_dir=args.rollback_dir,
    )


if __name__ == "__main__":
    raise SystemExit(main())
