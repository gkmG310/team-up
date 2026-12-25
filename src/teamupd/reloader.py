from __future__ import annotations

import argparse
from contextlib import contextmanager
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
import threading
import time
from typing import Any, Callable
import urllib.error
import urllib.request
import uuid


RELEASE_STATE_FILE = "release-state.json"
RELEASES_DIR_NAME = "releases"
LAST_GOOD_DIR_NAME = "last-good"
RUNTIME_SUBPATHS = ("src", "window/kimi_vendor", "scripts")
REQUIRED_SNAPSHOT_FILES = (
    Path("src/teamupd/__init__.py"),
    Path("src/teamupd/__main__.py"),
    Path("src/teamupd/adapters/__init__.py"),
    Path("src/teamupd/adapters/acp.py"),
    Path("src/teamupd/adapters/antigravity.py"),
    Path("src/teamupd/adapters/base.py"),
    Path("src/teamupd/adapters/codebuddy.py"),
    Path("src/teamupd/adapters/codex.py"),
    Path("src/teamupd/adapters/custom.py"),
    Path("src/teamupd/adapters/dsh.py"),
    Path("src/teamupd/adapters/gemini_cli.py"),
    Path("src/teamupd/adapters/kimicode.py"),
    Path("src/teamupd/adapters/opencode.py"),
    Path("src/teamupd/adapters/registry.py"),
    Path("src/teamupd/adapters/zcode.py"),
    Path("src/teamupd/advisor.py"),
    Path("src/teamupd/artifacts.py"),
    Path("src/teamupd/cli_entry.py"),
    Path("src/teamupd/cli_versions.py"),
    Path("src/teamupd/context_budget.py"),
    Path("src/teamupd/daemon.py"),
    Path("src/teamupd/diagnostics.py"),
    Path("src/teamupd/docker_verify.py"),
    Path("src/teamupd/env_sync.py"),
    Path("src/teamupd/evidence_gates.py"),
    Path("src/teamupd/feishu_bot.py"),
    Path("src/teamupd/framework_results.py"),
    Path("src/teamupd/github_pr.py"),
    Path("src/teamupd/kimi_auth.py"),
    Path("src/teamupd/keep_awake.py"),
    Path("src/teamupd/mcp_bridge.py"),
    Path("src/teamupd/mcp_bridge_fs_ops.py"),
    Path("src/teamupd/mcp_bridge_submit.py"),
    Path("src/teamupd/mcp_fs.py"),
    Path("src/teamupd/mcp_remote.py"),
    Path("src/teamupd/mcp_worker.py"),
    Path("src/teamupd/notify_hooks.py"),
    Path("src/teamupd/pr_review_loop.py"),
    Path("src/teamupd/project_memory.py"),
    Path("src/teamupd/quota_bridge.py"),
    Path("src/teamupd/reloader.py"),
    Path("src/teamupd/remote_access.py"),
    Path("src/teamupd/remote_mcp_setup.py"),
    Path("src/teamupd/review_committee.py"),
    Path("src/teamupd/risk_review.py"),
    Path("src/teamupd/runtime.py"),
    Path("src/teamupd/scheduler.py"),
    Path("src/teamupd/server.py"),
    Path("src/teamupd/server_helpers.py"),
    Path("src/teamupd/server_lead_routes.py"),
    Path("src/teamupd/server_ops_routes.py"),
    Path("src/teamupd/server_task_routes.py"),
    Path("src/teamupd/sound_notify.py"),
    Path("src/teamupd/store.py"),
    Path("src/teamupd/store_discussions.py"),
    Path("src/teamupd/store_dispatches.py"),
    Path("src/teamupd/store_messages.py"),
    Path("src/teamupd/store_projects.py"),
    Path("src/teamupd/store_telemetry.py"),
    Path("src/teamupd/telemetry.py"),
    Path("src/teamupd/worker_protocol.py"),
    Path("src/teamupd/worker_stream.py"),
    Path("src/teamupd/workers.py"),
    Path("src/trisession/__init__.py"),
    Path("src/trisession/attempt_worktree.py"),
    Path("src/trisession/cc_switch_engine.py"),
    Path("src/trisession/cli_authenticode.py"),
    Path("src/trisession/cli_contract.py"),
    Path("src/trisession/dispatch_spec.py"),
    Path("src/trisession/headless_job.py"),
    Path("src/trisession/kimi_renewal.py"),
    Path("src/trisession/lead_router.py"),
    Path("src/trisession/lead_router_blueprint.py"),
    Path("src/trisession/lead_router_stream.py"),
    Path("src/trisession/model_probe.py"),
    Path("src/trisession/ops_engine.py"),
    Path("src/trisession/orchestration_primitives.py"),
    Path("src/trisession/quota_pool.py"),
    Path("src/trisession/quota_telemetry.py"),
    Path("src/trisession/readable_diff.py"),
    Path("src/trisession/repo_map.py"),
    Path("src/trisession/verify_hooks.py"),
    Path("scripts/teamup_cli.py"),
    Path("window/kimi_vendor/i18n.js"),
    Path("window/kimi_vendor/index.html"),
    Path("window/kimi_vendor/manifest.json"),
    Path("window/kimi_vendor/mobile.css"),
    Path("window/kimi_vendor/remote-pair.html"),
    Path("window/kimi_vendor/remote-pair.js"),
    Path("window/kimi_vendor/styles.css"),
    Path("window/kimi_vendor/sw.js"),
    Path("window/kimi_vendor/public-projection.js"),
    Path("window/kimi_vendor/dsh-adapter.js"),
    Path("window/kimi_vendor/app.js"),
    Path("window/kimi_vendor/workbench-sse.js"),
    Path("window/kimi_vendor/workbench-blueprint.js"),
    Path("window/kimi_vendor/workbench-gantt.js"),
    Path("window/kimi_vendor/workbench-diff.js"),
    Path("window/kimi_vendor/workbench-chat-views.js"),
    Path("window/kimi_vendor/workbench-ops-quota.js"),
    Path("window/kimi_vendor/workbench-catalog.js"),
    Path("window/kimi_vendor/workbench.js"),
    Path("window/kimi_vendor/window-status.js"),
    Path("window/kimi_vendor/qr-svg.js"),
    Path("SKILL.md"),
    Path("manifest.json"),
)
_RECONCILE_LAST_GOOD_FIELDS = ("version", "deploymentId", "commitSha", "repoRoot", "verifiedAt")
_STAGING_IMPORT_MODULES = (
    "teamupd",
    "teamupd.daemon",
    "teamupd.reloader",
    "teamupd.server",
    "teamupd.server_helpers",
    "teamupd.server_lead_routes",
    "teamupd.server_ops_routes",
    "teamupd.server_task_routes",
    "teamupd.scheduler",
    "teamupd.store",
    "teamupd.store_discussions",
    "teamupd.store_dispatches",
    "teamupd.store_messages",
    "teamupd.store_projects",
    "teamupd.runtime",
    "teamupd.docker_verify",
    "teamupd.mcp_bridge",
    "teamupd.mcp_bridge_fs_ops",
    "teamupd.mcp_bridge_submit",
    "teamupd.mcp_fs",
    "teamupd.mcp_remote",
    "teamupd.mcp_worker",
    "teamupd.notify_hooks",
    "teamupd.evidence_gates",
    "teamupd.framework_results",
    "teamupd.github_pr",
    "teamupd.adapters.acp",
    "teamupd.pr_review_loop",
    "teamupd.risk_review",
    "teamupd.project_memory",
    "teamupd.worker_protocol",
    "teamupd.remote_access",
    "teamupd.feishu_bot",
    "teamupd.env_sync",
    "teamupd.keep_awake",
    "teamupd.worker_stream",
    "teamupd.store_telemetry",
    "teamupd.quota_bridge",
    "teamupd.sound_notify",
    "teamupd.cli_entry",
    "teamupd.remote_mcp_setup",
    "trisession.lead_router_blueprint",
    "trisession.lead_router_stream",
)
_RESET_UPGRADE_KEYS = (
    "rollbackActive",
    "rolledBackToVersion",
    "rolledBackToSha",
    "failedAttempts",
    "reason",
    "pendingRollback",
)
_LOCK_STATE = threading.local()


def _resolved_path(path: Path | str) -> Path:
    return Path(path).expanduser().resolve()


@contextmanager
def _release_state_lock(data_root: Path):
    data_root = _resolved_path(data_root)
    held_roots = getattr(_LOCK_STATE, "roots", set())
    lock_key = os.path.normcase(str(data_root))
    if lock_key in held_roots:
        yield
        return
    data_root.mkdir(parents=True, exist_ok=True)
    handle = (data_root / ".release-state.lock").open("a+b")
    locked = False
    try:
        windows = os.name == "nt"
        if windows:
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
        else:
            import fcntl

        deadline = time.monotonic() + 5.0
        while True:
            try:
                if windows:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError("timed out waiting for release state lock") from exc
                time.sleep(0.05)
        held_roots.add(lock_key)
        _LOCK_STATE.roots = held_roots
        yield
    finally:
        held_roots.discard(lock_key)
        if locked:
            try:
                if windows:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def _has_reparse_point(root: Path, relative: Path = Path()) -> bool:
    current = Path(root)
    if _is_reparse_point(current):
        return True
    for part in Path(relative).parts:
        current = current / part
        if _is_reparse_point(current):
            return True
    return False


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _default_release_state() -> dict[str, Any]:
    return {"lastGood": None, "upgrade": {"state": "idle"}}


def _read_release_state_unlocked(data_root: Path) -> dict[str, Any]:
    try:
        payload = json.loads((data_root / RELEASE_STATE_FILE).read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return _default_release_state()
        if not isinstance(payload.get("upgrade"), dict):
            payload["upgrade"] = {"state": "idle"}
        payload.setdefault("lastGood", None)
        return payload
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return _default_release_state()


def _remove_snapshot_path(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode) and not _is_reparse_point(path):
        shutil.rmtree(path)
    else:
        path.unlink()


def _read_snapshot_manifest(snapshot_dir: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads((snapshot_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _last_good_metadata_matches(
    metadata: Any,
    manifest: dict[str, Any],
    expected_snapshot_dir: Path | str | None = None,
) -> bool:
    if not isinstance(metadata, dict):
        return False
    if not all(
        str(metadata.get(key) or "") == str(manifest.get(key) or "")
        for key in _RECONCILE_LAST_GOOD_FIELDS
    ):
        return False
    if expected_snapshot_dir is not None:
        if str(metadata.get("snapshotDir") or "") != str(expected_snapshot_dir):
            return False
    return True


def _reconcile_last_good_metadata_locked(data_root: Path, last_good: Path) -> bool:
    manifest = _read_snapshot_manifest(last_good)
    if manifest is None:
        return False
    state = _read_release_state_unlocked(data_root)
    if _last_good_metadata_matches(state.get("lastGood"), manifest, expected_snapshot_dir=str(last_good)):
        return False
    state["lastGood"] = {**manifest, "snapshotDir": str(last_good)}
    _write_release_state_unlocked(data_root, state)
    return True


def _cleanup_previous_snapshots(releases: Path) -> None:
    try:
        entries = list(releases.iterdir())
    except OSError:
        return
    for path in entries:
        if path.name.startswith(".prev-"):
            try:
                _remove_snapshot_path(path)
            except OSError:
                pass


def _promotion_active(data_root: Path) -> bool:
    roots = getattr(_LOCK_STATE, "promoting", None)
    return bool(roots and os.path.normcase(str(data_root)) in roots)


def _recover_interrupted_snapshot_locked(data_root: Path) -> bool:
    data_root = _resolved_path(data_root)
    if _promotion_active(data_root):
        return False
    releases = data_root / RELEASES_DIR_NAME
    last_good = releases / LAST_GOOD_DIR_NAME
    if validate_snapshot_dir(data_root, last_good):
        reconciled = _reconcile_last_good_metadata_locked(data_root, last_good)
        _cleanup_previous_snapshots(releases)
        return reconciled
    try:
        candidates = sorted(
            (path for path in releases.iterdir() if path.name.startswith(".prev-")),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return False
    candidates = [path for path in candidates if validate_snapshot_dir(data_root, path)]
    if not candidates:
        return False

    displaced = releases / f".invalid-{uuid.uuid4().hex}"
    had_invalid = True
    try:
        last_good.lstat()
    except FileNotFoundError:
        had_invalid = False
    if had_invalid:
        os.replace(last_good, displaced)
    try:
        for candidate in candidates:
            try:
                os.replace(candidate, last_good)
            except OSError:
                continue
            try:
                _reconcile_last_good_metadata_locked(data_root, last_good)
            except OSError:
                pass
            return True
        if had_invalid:
            os.replace(displaced, last_good)
        return False
    finally:
        if had_invalid and validate_snapshot_dir(data_root, last_good):
            _remove_snapshot_path(displaced)


def read_release_state(data_root: Path) -> dict[str, Any]:
    data_root = _resolved_path(data_root)
    with _release_state_lock(data_root):
        _recover_interrupted_snapshot_locked(data_root)
        return _read_release_state_unlocked(data_root)


def _write_release_state_unlocked(data_root: Path, state: dict[str, Any]) -> Path:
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


def write_release_state(data_root: Path, state: dict[str, Any]) -> Path:
    data_root = _resolved_path(data_root)
    with _release_state_lock(data_root):
        _recover_interrupted_snapshot_locked(data_root)
        return _write_release_state_unlocked(data_root, state)


def resolve_git_head_sha(repo_root: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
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
    return bool(reparse_flag and getattr(info, "st_file_attributes", 0) & reparse_flag)


def validate_snapshot_dir(data_root: Path, snapshot_dir: Path) -> bool:
    try:
        raw_data_root = Path(data_root).expanduser()
        resolved_data_root = _resolved_path(raw_data_root)
        releases = resolved_data_root / RELEASES_DIR_NAME
        if _is_reparse_point(releases):
            return False
        resolved_releases = releases.resolve(strict=True)
        raw_snapshot = Path(snapshot_dir).expanduser()
        if not raw_snapshot.is_absolute():
            raw_snapshot = Path.cwd() / raw_snapshot
        abs_snapshot = Path(os.path.abspath(str(raw_snapshot)))
        raw_releases = Path(os.path.abspath(str(raw_data_root / RELEASES_DIR_NAME)))
        try:
            snapshot_relative = abs_snapshot.relative_to(resolved_releases)
        except ValueError:
            try:
                snapshot_relative = abs_snapshot.relative_to(raw_releases)
            except ValueError:
                snapshot_relative = None
                for parent in abs_snapshot.parents:
                    if parent.name == RELEASES_DIR_NAME:
                        try:
                            if not _is_reparse_point(parent) and parent.resolve(strict=True) == resolved_releases:
                                snapshot_relative = abs_snapshot.relative_to(parent)
                                break
                        except OSError:
                            continue
                if snapshot_relative is None:
                    return False
        if snapshot_relative == Path() or _has_reparse_point(resolved_releases, snapshot_relative):
            return False
        canonical_snapshot = resolved_releases / snapshot_relative
        resolved_snapshot = canonical_snapshot.resolve(strict=True)
        if (
            resolved_snapshot == resolved_releases
            or resolved_releases not in resolved_snapshot.parents
            or not resolved_snapshot.is_dir()
        ):
            return False
        for required in REQUIRED_SNAPSHOT_FILES:
            candidate = canonical_snapshot / required
            if _has_reparse_point(canonical_snapshot, required):
                return False
            resolved_candidate = candidate.resolve(strict=True)
            if resolved_snapshot not in resolved_candidate.parents or not resolved_candidate.is_file():
                return False
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def _is_unsafe_copy_entry(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError as exc:
        raise RuntimeError("unsafe_runtime_source") from exc
    if stat.S_ISLNK(info.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(reparse_flag and getattr(info, "st_file_attributes", 0) & reparse_flag)


def _copy_ignore(directory: str, names: list[str]) -> set[str]:
    ignored: set[str] = set()
    for name in names:
        path = Path(directory) / name
        if name in {"__pycache__", ".DS_Store"} or path.suffix.lower() in {".pyc", ".pyo"}:
            ignored.add(name)
            continue
        if _is_unsafe_copy_entry(path):
            raise RuntimeError("unsafe_runtime_source")
    return ignored


def _verify_staging_importable(staging: Path) -> None:
    staging = _resolved_path(staging)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(staging / "src") + os.pathsep + str(staging)
    command = [sys.executable, "-B", "-c", "import " + ", ".join(_STAGING_IMPORT_MODULES)]
    options: dict[str, Any] = {
        "cwd": str(staging),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "timeout": 8.0,
        "check": False,
    }
    if os.name == "nt":
        options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        result = subprocess.run(command, **options)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("unimportable_staging_snapshot") from exc
    if result.returncode != 0:
        raise RuntimeError("unimportable_staging_snapshot")


def _replace_with_retry(
    source: Path,
    destination: Path,
    *,
    attempts: int = 8,
    delay: float = 0.15,
) -> None:
    total = max(1, int(attempts))
    for attempt in range(total):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt + 1 >= total:
                raise
            time.sleep(delay)


def _finalize_healthy_release(
    data_root: Path,
    manifest: dict[str, Any] | None,
    *,
    update_upgrade_state: bool = True,
) -> dict[str, Any]:
    with _release_state_lock(data_root):
        state = read_release_state(data_root)
        if manifest is not None:
            state["lastGood"] = manifest
        if update_upgrade_state:
            upgrade = state.setdefault("upgrade", {})
            if upgrade.get("state") in {"rolled_back", "failed", "reloading"}:
                upgrade["state"] = "idle"
                for key in _RESET_UPGRADE_KEYS:
                    upgrade.pop(key, None)
                state.pop("rollbackActive", None)
        elif manifest is None:
            return state
        write_release_state(data_root, state)
        return state


def record_healthy_release(
    data_root: Path,
    repo_root: Path,
    *,
    version: str,
    deployment_id: str,
    commit_sha: str = "",
    is_rollback: bool = False,
    verify_staging: Callable[[Path], Any] | None = None,
    update_upgrade_state: bool = True,
) -> dict[str, Any]:
    data_root = _resolved_path(data_root)
    repo_root = _resolved_path(repo_root)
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
            return _finalize_healthy_release(
                data_root, None, update_upgrade_state=update_upgrade_state
            )

    releases = data_root / RELEASES_DIR_NAME
    releases.mkdir(parents=True, exist_ok=True)
    if _is_reparse_point(releases):
        raise ValueError("releases directory must not be a reparse point")
    staging = releases / f".staging-{uuid.uuid4().hex}"
    previous = releases / f".prev-{uuid.uuid4().hex}"
    verified_at = _utcnow()
    try:
        staging.mkdir()
        for relative in RUNTIME_SUBPATHS:
            source = repo_root / relative
            if not source.is_dir() or _has_reparse_point(repo_root, Path(relative)):
                raise RuntimeError("incomplete_runtime_source")
            shutil.copytree(source, staging / relative, ignore=_copy_ignore)
        skill_src = repo_root / "SKILL.md"
        if not skill_src.is_file() or _has_reparse_point(repo_root, Path("SKILL.md")):
            raise RuntimeError("incomplete_runtime_source")
        shutil.copy2(skill_src, staging / "SKILL.md")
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
        if not validate_snapshot_dir(data_root, staging):
            raise RuntimeError("incomplete_staging_snapshot")
        verifier = verify_staging if verify_staging is not None else _verify_staging_importable
        try:
            verified = verifier(staging)
        except Exception as exc:
            if isinstance(exc, RuntimeError) and str(exc) == "unimportable_staging_snapshot":
                raise
            raise RuntimeError("unimportable_staging_snapshot") from exc
        if verified is False:
            raise RuntimeError("unimportable_staging_snapshot")
        with _release_state_lock(data_root):
            _recover_interrupted_snapshot_locked(data_root)
            if not validate_snapshot_dir(data_root, staging):
                raise RuntimeError("incomplete_staging_snapshot")
            try:
                last_good.lstat()
            except FileNotFoundError:
                had_previous = False
            else:
                if _is_reparse_point(last_good):
                    raise ValueError("last-good snapshot must not be a reparse point")
                had_previous = True
            promotion_key = os.path.normcase(str(data_root))
            promotion_roots = getattr(_LOCK_STATE, "promoting", set())
            promotion_roots.add(promotion_key)
            _LOCK_STATE.promoting = promotion_roots
            try:
                if had_previous:
                    _replace_with_retry(last_good, previous)
                try:
                    _replace_with_retry(staging, last_good)
                    state = _finalize_healthy_release(
                        data_root,
                        {**manifest, "snapshotDir": str(last_good)},
                        update_upgrade_state=update_upgrade_state,
                    )
                except BaseException:
                    if last_good.exists():
                        _replace_with_retry(last_good, staging)
                    if had_previous and previous.exists() and not last_good.exists():
                        _replace_with_retry(previous, last_good)
                    raise
                if previous.exists():
                    shutil.rmtree(previous)
                return state
            finally:
                promotion_roots.discard(promotion_key)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def probe_daemon_ready(
    owner_pid: int,
    port: int,
    data_dir: Path,
    repo_root: Path,
    timeout_sec: float = 1.0,
) -> str:
    data_dir = _resolved_path(data_dir)
    repo_root = _resolved_path(repo_root)
    module_name = f"_teamup_reloader_cli_{uuid.uuid4().hex}"
    try:
        script = repo_root / "scripts" / "teamup_cli.py"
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


def accept_daemon(
    owner_pid: int,
    port: int,
    data_dir: Path,
    active_root: Path,
    timeout_sec: float = 5.0,
) -> bool:
    data_dir = _resolved_path(data_dir)
    active_root = _resolved_path(active_root)
    try:
        session_dir = None
        script = active_root / "scripts" / "teamup_cli.py"
        try:
            module_name = f"_teamup_reloader_cli_accept_{uuid.uuid4().hex}"
            spec = importlib.util.spec_from_file_location(module_name, script)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                session_dir = module._cli_session_dir()
        except Exception:
            session_dir = None
        if session_dir is None:
            override = str(os.environ.get("TEAMUP_SESSION_DIR") or "").strip()
            candidate = Path(override).expanduser() if override else None
            if candidate is not None and candidate.is_absolute():
                session_dir = candidate
            elif os.name == "nt":
                local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
                session_dir = local_app / "TeamUp"
            elif sys.platform == "darwin":
                session_dir = Path.home() / "Library" / "Application Support" / "TeamUp"
            else:
                xdg_state = str(os.environ.get("XDG_STATE_HOME") or "").strip()
                xdg_path = Path(xdg_state).expanduser() if xdg_state else None
                base = xdg_path if xdg_path is not None and xdg_path.is_absolute() else Path.home() / ".local" / "state"
                session_dir = base / "teamup"
        session = json.loads((_resolved_path(session_dir) / "cli-session.json").read_text(encoding="utf-8"))
        if not isinstance(session, dict):
            return False
        if session.get("pid") != owner_pid or session.get("port") != port:
            return False
        session_data_dir = session.get("dataDir")
        if not isinstance(session_data_dir, str) or not session_data_dir.strip():
            return False
        if _resolved_path(session_data_dir) != data_dir:
            return False
        token = session.get("token")
        if not isinstance(token, str) or not token:
            return False
        body = json.dumps({"expectedPid": owner_pid}).encode("utf-8")
        request_timeout = max(0.0, timeout_sec)
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/ops/reload-accept",
            data=body,
            headers={"X-TeamUp-CLI-Token": token, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=request_timeout) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                raw = response.read(65537)
        except urllib.error.HTTPError:
            return False
        except Exception:
            return _reconcile_accept_status(owner_pid, port, token, request_timeout)
        if status != 200 or len(raw) > 65536:
            return False
        payload = json.loads(raw.decode("utf-8"))
        return (
            isinstance(payload, dict)
            and payload.get("ok") is True
            and payload.get("accepted") is True
            and payload.get("pid") == owner_pid
        )
    except Exception:
        return False


def _reconcile_accept_status(
    owner_pid: int,
    port: int,
    token: str,
    timeout_sec: float,
) -> bool:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/ops/upgrade-status",
        headers={"X-TeamUp-CLI-Token": token},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=max(0.0, timeout_sec)) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            raw = response.read(65537)
        if status != 200 or len(raw) > 65536:
            return False
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    return (
        isinstance(payload, dict)
        and payload.get("pid") == owner_pid
        and payload.get("supervisedAccepted") is True
    )


def _default_is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        get_exit_code.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL
        handle = open_process(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            exit_code = wintypes.DWORD()
            if not get_exit_code(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259
        finally:
            close_handle(handle)
    if sys.platform.startswith("linux"):
        try:
            contents = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
            closing = contents.rfind(")")
            fields = contents[closing + 1 :].strip().split(maxsplit=1)
            if closing >= 0 and fields:
                return fields[0] != "Z"
        except (OSError, UnicodeError, ValueError, IndexError):
            pass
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
    logs = Path(data_dir) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    options: dict[str, Any] = {"close_fds": True}
    if os.name == "nt":
        options["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        options["start_new_session"] = True
    with (logs / "teamupd-stdout.log").open("ab", buffering=0) as stdout, (
        logs / "teamupd-stderr.log"
    ).open("ab", buffering=0) as stderr:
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
            stdout=stdout,
            stderr=stderr,
            **options,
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


def _runtime_env(
    repo_root: Path,
    rollback_dir: Path | None = None,
    *,
    supervised: bool = True,
) -> dict[str, str]:
    repo_root = _resolved_path(repo_root)
    rollback_dir = _resolved_path(rollback_dir) if rollback_dir is not None else None
    root = rollback_dir or repo_root
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root / "src") + os.pathsep + str(root)
    env.pop("TEAMUP_ROLLBACK_ACTIVE", None)
    if supervised:
        env["TEAMUP_SUPERVISED_BOOT"] = "1"
    else:
        env.pop("TEAMUP_SUPERVISED_BOOT", None)
    if rollback_dir is not None:
        env["TEAMUP_ROLLBACK_ACTIVE"] = "1"
        env["TEAMUP_ORIGINAL_REPO_ROOT"] = str(repo_root)
    else:
        env.pop("TEAMUP_ORIGINAL_REPO_ROOT", None)
    return env


def _update_upgrade(
    data_dir: Path,
    *,
    clear_rollback_active: bool = False,
    last_rollback: dict[str, Any] | None = None,
    **updates: Any,
) -> dict[str, Any]:
    with _release_state_lock(data_dir):
        state = read_release_state(data_dir)
        upgrade = state.setdefault("upgrade", {})
        for key, value in updates.items():
            if value is None:
                upgrade.pop(key, None)
            else:
                upgrade[key] = value
        if last_rollback is not None:
            state["lastRollback"] = last_rollback
        if clear_rollback_active:
            state.pop("rollbackActive", None)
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
    process: Any = None,
) -> str:
    deadline = time.monotonic() + max(0.0, timeout_sec)
    while True:
        poll = getattr(process, "poll", None)
        if callable(poll):
            try:
                if poll() is not None:
                    return "daemon_exited"
            except Exception:
                pass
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


def _default_kill_pid(pid: int) -> None:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        open_process.restype = wintypes.HANDLE
        terminate_process = kernel32.TerminateProcess
        terminate_process.argtypes = (wintypes.HANDLE, wintypes.UINT)
        terminate_process.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL
        handle = open_process(0x0001, False, pid)
        if handle:
            try:
                terminate_process(handle, 1)
            finally:
                close_handle(handle)
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except (OSError, ValueError):
        pass


def _cleanup_child(
    pid: int,
    is_pid_alive: Callable[[int], bool],
    terminate_pid: Callable[[int], None],
    process: Any = None,
    port: int | None = None,
    port_open: Callable[[int], bool] | None = None,
    timeout_sec: float = 5.0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    if not pid:
        if port is None or port_open is None:
            return True
        try:
            return not port_open(port)
        except Exception:
            return False

    def child_alive() -> bool:
        poll = getattr(process, "poll", None)
        if callable(poll):
            try:
                return poll() is None
            except Exception:
                pass
        try:
            return bool(is_pid_alive(pid))
        except Exception:
            return True

    try:
        if child_alive():
            terminate = getattr(process, "terminate", None)
            if callable(terminate):
                terminate()
            else:
                terminate_pid(pid)
    except Exception:
        pass

    deadline = time.monotonic() + max(0.0, timeout_sec)
    while child_alive():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            try:
                kill = getattr(process, "kill", None)
                if callable(kill):
                    kill()
                else:
                    _default_kill_pid(pid)
            except Exception:
                pass
            break
        sleep_fn(min(0.05, remaining))

    wait = getattr(process, "wait", None)
    if callable(wait):
        try:
            wait(timeout=1.0)
        except Exception:
            pass
    for stream_name in ("stdin", "stdout", "stderr"):
        stream = getattr(process, stream_name, None)
        close = getattr(stream, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass

    try:
        process_dead = not child_alive() and not bool(is_pid_alive(pid))
    except Exception:
        process_dead = False
    if port is None or port_open is None:
        return process_dead
    port_deadline = time.monotonic() + min(1.0, max(0.0, timeout_sec))
    while True:
        try:
            if not port_open(port):
                return process_dead
        except Exception:
            return False
        remaining = port_deadline - time.monotonic()
        if remaining <= 0:
            return False
        sleep_fn(min(0.05, remaining))


def _rollback_metadata(data_dir: Path, rollback_dir: Path) -> dict[str, Any]:
    data_dir = _resolved_path(data_dir)
    rollback_dir = _resolved_path(rollback_dir)
    manifest = _read_snapshot_manifest(rollback_dir)
    if manifest is not None:
        return manifest
    state = read_release_state(data_dir)
    last_good = state.get("lastGood")
    if isinstance(last_good, dict) and _resolved_path(str(last_good.get("snapshotDir", ""))) == rollback_dir:
        return last_good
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
    verify_staging: Callable[[Path], Any] | None = None,
    probe_ready: Callable[..., str] | None = None,
    accept_ready: Callable[..., bool] | None = None,
    terminate_pid: Callable[[int], None] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    data_dir = _resolved_path(data_dir)
    repo_root = _resolved_path(repo_root)
    raw_rollback_dir = Path(rollback_dir).expanduser() if rollback_dir is not None else None
    alive = is_pid_alive or _default_is_pid_alive
    port_open = is_port_open or _default_is_port_open
    spawn = spawn_daemon or _spawn_daemon
    probe = probe_ready or probe_daemon_ready
    accept = accept_ready
    if accept is None:
        accept = accept_daemon if probe_ready is None else lambda *args: True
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
            _update_upgrade(data_dir, state="failed", reason="old_daemon_exit_timeout", pendingRollback=None)
            return 1
        sleep(min(0.05, remaining))

    _update_upgrade(data_dir, state="reloading", reason=None, pendingRollback=None)
    attempts = max(1, int(max_attempts))
    failure_reason = "candidate_start_failed"
    for attempt in range(1, attempts + 1):
        process = None
        pid = 0
        cleanup_failed = False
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
                process=process,
            )
            if outcome == "ready":
                try:
                    accepted = bool(accept(pid, port, data_dir, repo_root))
                except Exception:
                    accepted = False
                if not accepted:
                    outcome = "accept_failed"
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
                    pendingRollback=None,
                    clear_rollback_active=True,
                )
                return 0
            failure_reason = outcome
        except Exception:
            failure_reason = "candidate_start_failed"
        finally:
            if pid and failure_reason != "ready":
                try:
                    cleanup_failed = not _cleanup_child(
                        pid,
                        alive,
                        terminate,
                        process=process,
                        port=port,
                        port_open=port_open,
                        sleep_fn=sleep,
                    )
                except Exception:
                    cleanup_failed = True
        if cleanup_failed:
            _update_upgrade(
                data_dir,
                state="failed",
                reason="child_cleanup_failed",
                failedAttempts=attempt,
                pendingRollback=None,
            )
            return 1

    selected_rollback = raw_rollback_dir
    if selected_rollback is None:
        metadata = read_release_state(data_dir).get("lastGood")
        if isinstance(metadata, dict) and metadata.get("snapshotDir"):
            selected_rollback = Path(str(metadata["snapshotDir"])).expanduser()
        else:
            selected_rollback = data_dir / RELEASES_DIR_NAME / LAST_GOOD_DIR_NAME
    raw_selected = Path(selected_rollback).expanduser()
    if not validate_snapshot_dir(data_dir, raw_selected):
        _update_upgrade(
            data_dir,
            state="failed",
            reason="rollback_snapshot_unavailable",
            failedAttempts=attempts,
            pendingRollback=None,
        )
        return 1
    try:
        selected_rollback = raw_selected.resolve(strict=True)
    except (OSError, RuntimeError):
        _update_upgrade(
            data_dir,
            state="failed",
            reason="rollback_snapshot_unavailable",
            failedAttempts=attempts,
            pendingRollback=None,
        )
        return 1
    if spawn_daemon is None or verify_staging is not None:
        verifier = verify_staging if verify_staging is not None else _verify_staging_importable
        try:
            verified = verifier(selected_rollback)
        except Exception:
            verified = False
        if verified is False:
            _update_upgrade(
                data_dir,
                state="failed",
                reason="rollback_snapshot_unimportable",
                failedAttempts=attempts,
                pendingRollback=None,
            )
            return 1

    metadata = _rollback_metadata(data_dir, selected_rollback)
    pending_rollback = {
        "version": str(metadata.get("version", "")),
        "commitSha": str(metadata.get("commitSha", "")),
        "reason": failure_reason,
    }
    _update_upgrade(data_dir, pendingRollback=pending_rollback, reason=failure_reason)

    process = None
    pid = 0
    rollback_succeeded = False
    cleanup_failed = False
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
                process=process,
            )
            if outcome == "ready":
                try:
                    accepted = bool(accept(pid, port, data_dir, selected_rollback))
                except Exception:
                    accepted = False
                if not accepted:
                    outcome = "accept_failed"
            if outcome == "ready":
                _update_upgrade(
                    data_dir,
                    state="rolled_back",
                    rolledBackToVersion=pending_rollback["version"],
                    rolledBackToSha=pending_rollback["commitSha"],
                    failedAttempts=attempts,
                    reason=failure_reason,
                    rollbackActive=True,
                    pendingRollback=None,
                    last_rollback=pending_rollback,
                )
                rollback_succeeded = True
                return 0
            failure_reason = "rollback_" + outcome
        else:
            failure_reason = "rollback_start_failed"
    except Exception:
        failure_reason = "rollback_start_failed"
    finally:
        if pid and not rollback_succeeded:
            try:
                cleanup_failed = not _cleanup_child(
                    pid,
                    alive,
                    terminate,
                    process=process,
                    port=port,
                    port_open=port_open,
                    sleep_fn=sleep,
                )
            except Exception:
                cleanup_failed = True
    _update_upgrade(
        data_dir,
        state="failed",
        reason="child_cleanup_failed" if cleanup_failed else failure_reason,
        failedAttempts=attempts,
        pendingRollback=None,
    )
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
    data_dir = _resolved_path(data_dir)
    repo_root = _resolved_path(repo_root)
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
    last_good = data_dir / RELEASES_DIR_NAME / LAST_GOOD_DIR_NAME
    if validate_snapshot_dir(data_dir, last_good):
        runtime_root = last_good
    else:
        runtime_root = Path(__file__).resolve().parents[2]
    env["PYTHONPATH"] = str(runtime_root / "src") + os.pathsep + str(runtime_root)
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
            cwd=str(data_dir),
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
    data_dir = _resolved_path(args.data_dir)
    repo_root = _resolved_path(args.repo_root)
    rollback_dir = (
        Path(os.path.abspath(str(Path(args.rollback_dir).expanduser())))
        if args.rollback_dir is not None
        else None
    )
    return execute_reload(
        old_pid=args.old_pid,
        port=args.port,
        data_dir=data_dir,
        repo_root=repo_root,
        python_exe=args.python_exe,
        runtime_mode=args.runtime_mode,
        max_attempts=args.max_attempts,
        boot_timeout=args.boot_timeout,
        exit_timeout=args.exit_timeout,
        rollback_dir=rollback_dir,
    )


if __name__ == "__main__":
    raise SystemExit(main())
