"""Team Up single-process local daemon entrypoint (`teamupd`).

- Zero Windows SCM services, zero local SAM user accounts, zero UAC popups.
- Persists all data in `DEFAULT_DATA_ROOT` (or `--data-dir` / `TEAMUP_DATA_ROOT`).
- Publishes `cli-session.json` and the `teamup` CLI shim (`teamup.cmd` on Windows,
  executable `teamup` on macOS/Linux) so both the Workbench UI (`http://127.0.0.1:8766`)
  and CLI work out of the box.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import hashlib
import inspect
import json
import os
from pathlib import Path
import secrets
import signal
import stat
import sys
import threading
import time
from typing import Any, Callable
import uuid

if os.name == "nt":
    from ctypes import wintypes
else:
    wintypes = None
    try:
        import fcntl
    except ImportError:  # pragma: no cover
        fcntl = None

from . import DEFAULT_DATA_ROOT, DEFAULT_PORT, DEPLOYMENT_ID, VERSION, resolve_runtime_root
from .diagnostics import DiagnosticsTracker
from .env_sync import sync_login_path
from .feishu_bot import FeishuBotService, create_feishu_bot_service
from .notify_hooks import TerminalNotifyService
try:
    from .env_sync import sanitize_process_env_inplace
except Exception:
    sanitize_process_env_inplace = None  # type: ignore[assignment]
try:
    from .keep_awake import KeepAwakeController
except Exception:
    KeepAwakeController = None  # type: ignore[assignment,misc]
from .quota_bridge import NoopQuotaProvider, QuotaAndModelBridge
from .remote_access import RemoteAccessManager
from .reloader import record_healthy_release, resolve_git_head_sha, spawn_detached_reloader
from .runtime import LocalWorktreeRuntime, MicroVMRuntime
from .scheduler import DispatchScheduler
from .server import TeamUpApp, TeamUpHTTPServer
from .sound_notify import SystemSoundNotifier
from .store import TeamUpStore, utcnow


def cli_session_dir() -> Path:
    """Resolve the per-user directory holding `cli-session.json` and the `teamup` CLI shim."""
    override = str(os.environ.get("TEAMUP_SESSION_DIR") or "").strip()
    if override:
        cand = Path(override).expanduser()
        if cand.is_absolute():
            return cand
    if os.name == "nt":
        local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return local_app / "TeamUp"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "TeamUp"
    xdg_state = str(os.environ.get("XDG_STATE_HOME") or "").strip()
    xdg_path = Path(xdg_state).expanduser() if xdg_state else None
    base = xdg_path if (xdg_path is not None and xdg_path.is_absolute()) else (Path.home() / ".local" / "state")
    return base / "teamup"


def _atomic_write_posix(target: Path, data: bytes, *, mode: int) -> None:
    """Create a unique temp file with O_CREAT|O_EXCL|O_NOFOLLOW at strict mode, fsync, and os.replace."""
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    tmp_path = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(str(tmp_path), flags, mode)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


_DEFAULT_WIN_MUTEX_NAME = "Local\\TeamUpDaemonV030"


def _resolve_windows_mutex_name(name: str = _DEFAULT_WIN_MUTEX_NAME, *, lock_dir: Path | None = None) -> str:
    if lock_dir is None or name != _DEFAULT_WIN_MUTEX_NAME:
        return name
    norm = str(Path(lock_dir).expanduser().resolve()).casefold()
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]
    return f"{_DEFAULT_WIN_MUTEX_NAME}_{digest}"


def _acquire_single_instance_mutex(name: str = _DEFAULT_WIN_MUTEX_NAME, *, lock_dir: Path | None = None) -> int | None:
    if os.name == "nt":
        scoped_name = _resolve_windows_mutex_name(name, lock_dir=lock_dir)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        handle = k32.CreateMutexW(None, False, scoped_name)
        if not handle:
            return None
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            raise SystemExit("teamupd is already running.")
        return int(handle)
    if fcntl is None:
        return None
    target_dir = Path(lock_dir) if lock_dir is not None else cli_session_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target_dir, 0o700)
    except OSError:
        pass
    lock_path = target_dir / "teamupd.lock"
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(str(lock_path), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("teamupd.lock is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)):
            raise SystemExit("teamupd is already running.") from None
        raise
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        pass
    return int(fd)


def _close_mutex(handle: int | None) -> None:
    if handle is None:
        return
    if os.name == "nt":
        if not handle:
            return
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CloseHandle(wintypes.HANDLE(handle))
        return
    try:
        if fcntl is not None:
            fcntl.flock(int(handle), fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(int(handle))
    except OSError:
        pass


def _publish_cli_session_and_shim(*, repo_root: Path, port: int, cli_token: str, data_root: Path | None = None) -> Path:
    teamup_dir = cli_session_dir()
    teamup_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(teamup_dir, 0o700)
        except OSError:
            pass

    # Publish CLI shim FIRST so cli-session.json serves as the atomic
    # commit marker guaranteeing both shim and session file are ready together.
    cli_script = repo_root / "scripts" / "teamup_cli.py"
    if cli_script.is_file() and not getattr(sys, "frozen", False):
        if os.name == "nt":
            shim = teamup_dir / "teamup.cmd"
            shim_tmp = teamup_dir / "teamup.cmd.tmp"
            cmd_body = (
                "@echo off\r\n"
                "chcp 65001 >nul\r\n"
                f'"{sys.executable}" -B "{cli_script}" %*\r\n'
            )
            with open(shim_tmp, "w", encoding="utf-8", newline="") as fh:
                fh.write(cmd_body)
            os.replace(shim_tmp, shim)
        else:
            import shlex
            shim = teamup_dir / "teamup"
            sh_body = (
                "#!/bin/sh\n"
                f"exec {shlex.quote(sys.executable)} -B {shlex.quote(str(cli_script))} \"$@\"\n"
            )
            _atomic_write_posix(shim, sh_body.encode("utf-8"), mode=0o700)

    session_file = teamup_dir / "cli-session.json"
    payload = {
        "schema": "teamup.cli_session.v1",
        "port": int(port),
        "deploymentId": DEPLOYMENT_ID,
        "pid": os.getpid(),
        "token": cli_token,
        "issuedAt": utcnow(),
        **({"dataDir": str(Path(data_root).expanduser().resolve())} if data_root is not None else {}),
    }
    session_bytes = json.dumps(payload, indent=2).encode("utf-8")
    if os.name == "nt":
        tmp = session_file.with_suffix(".json.tmp")
        tmp.write_bytes(session_bytes)
        os.replace(tmp, session_file)
    else:
        _atomic_write_posix(session_file, session_bytes, mode=0o600)
    return session_file


def _find_latest_legacy_workbench_db() -> Path | None:
    if os.name != "nt":
        return None
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    wb_dir = local_app / "TeamUp" / "workbench"
    if not wb_dir.is_dir():
        return None
    candidates = sorted(
        (p for p in wb_dir.glob("DEP-*.sqlite3") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _make_sighup_signal_handler(write_fd: int) -> Callable[[Any, Any], None]:
    def _on_sighup(_sig=None, _frame=None) -> None:
        try:
            os.write(write_fd, b"1")
        except OSError:
            pass
    return _on_sighup


def _start_sighup_pipe_listener(
    on_sighup: Callable[[], None],
) -> tuple[int, int, threading.Thread]:
    read_fd, write_fd = os.pipe()
    try:
        os.set_blocking(write_fd, False)
    except (AttributeError, OSError):
        pass

    def _listen() -> None:
        while True:
            try:
                data = os.read(read_fd, 64)
            except InterruptedError:
                continue
            except OSError:
                break
            if not data or b"0" in data:
                break
            for _ in range(data.count(b"1")):
                try:
                    on_sighup()
                except Exception:
                    pass

    thread = threading.Thread(target=_listen, name="teamupd-sighup-listener", daemon=True)
    try:
        thread.start()
    except Exception:
        for fd in (read_fd, write_fd):
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    return read_fd, write_fd, thread


def _stop_sighup_pipe(
    read_fd: int | None,
    write_fd: int | None,
    thread: threading.Thread | None,
) -> None:
    if write_fd is not None:
        try:
            os.write(write_fd, b"0")
        except OSError:
            pass
    if thread is not None:
        try:
            thread.join(timeout=1.0)
        except Exception:
            pass
    for fd in (read_fd, write_fd):
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _resolve_bind_host(data_root: Path, sandbox_mode: bool) -> str:
    if sandbox_mode:
        return "127.0.0.1"
    try:
        if RemoteAccessManager(data_root).lan_enabled:
            return "0.0.0.0"
    except Exception:
        pass
    return "127.0.0.1"


def run_daemon(
    *,
    data_root: Path = DEFAULT_DATA_ROOT,
    port: int = DEFAULT_PORT,
    runtime_mode: str = "local_worktree",
    skip_mutex: bool = False,
    skip_session_publish: bool = False,
) -> int:
    sandbox_mode = str(os.environ.get("TEAMUP_SANDBOX") or "").strip().lower() in ("1", "true", "yes")
    if sandbox_mode:
        skip_mutex = True
        skip_session_publish = True
    sanitizer = sanitize_process_env_inplace
    if sanitizer is None:
        try:
            from . import env_sync as _env_sync_mod
            sanitizer = getattr(_env_sync_mod, "sanitize_process_env_inplace", None)
        except Exception:
            sanitizer = None
    if callable(sanitizer):
        try:
            sanitizer()
        except Exception:
            pass
    data_root = Path(data_root).expanduser().resolve()
    repo_root = resolve_runtime_root()
    static_dir = repo_root / "window" / "kimi_vendor"
    data_root.mkdir(parents=True, exist_ok=True)
    (data_root / "logs").mkdir(parents=True, exist_ok=True)

    # Scope single-instance lock strictly to data_root so distinct --data-dir
    # instances never collide and same --data-dir instances never split-brain SQLite.
    mutex = None if skip_mutex else _acquire_single_instance_mutex(lock_dir=data_root)
    scheduler: DispatchScheduler | None = None
    httpd: TeamUpHTTPServer | None = None
    sound_notifier: SystemSoundNotifier | None = None
    terminal_notifier: TerminalNotifyService | None = None
    app: TeamUpApp | None = None
    keep_awake: Any | None = None
    sighup_pipe: tuple[int, int, threading.Thread] | None = None
    sighup_prev_handler: object = None
    sighup_handler_installed = False
    try:
        incarnation_id = uuid.uuid4().hex
        cli_token = secrets.token_hex(32)

        diagnostics = DiagnosticsTracker()
        store = TeamUpStore(data_root / "teamup.sqlite3", diagnostics=diagnostics)
        if not sandbox_mode and not store.get_setting("legacy_import_done", False):
            legacy_db = _find_latest_legacy_workbench_db()
            if legacy_db is not None:
                try:
                    imported = store.import_legacy_workbench(legacy_db)
                    store.set_setting("legacy_import_done", {"source": str(legacy_db), **imported})
                except Exception:
                    pass
        runtime = MicroVMRuntime() if runtime_mode == "microvm_sbx" else LocalWorktreeRuntime(cache_dir=data_root / "cache")
        path_sync = (
            {"applied": False, "skipped": True, "reason": "sandbox_mode"}
            if sandbox_mode else sync_login_path()
        )
        rollback_active = str(os.environ.get("TEAMUP_ROLLBACK_ACTIVE") or "").strip().lower() in ("1", "true", "yes")
        supervised_boot = str(os.environ.get("TEAMUP_SUPERVISED_BOOT") or "").strip().lower() in ("1", "true", "yes")
        target_repo_root = repo_root
        original_repo_root = str(os.environ.get("TEAMUP_ORIGINAL_REPO_ROOT") or "").strip()
        if original_repo_root:
            try:
                candidate = Path(original_repo_root).expanduser().resolve()
                if candidate.is_dir():
                    target_repo_root = candidate
            except OSError:
                pass
        quota_bridge = QuotaAndModelBridge(
            provider=NoopQuotaProvider(probe_native_models=False)
        ) if sandbox_mode else QuotaAndModelBridge()
        keep_awake_cls = None if sandbox_mode else KeepAwakeController
        if keep_awake_cls is None and not sandbox_mode:
            try:
                from . import keep_awake as _keep_awake_mod
                keep_awake_cls = getattr(_keep_awake_mod, "KeepAwakeController", None)
            except Exception:
                keep_awake_cls = None
        if keep_awake_cls is not None:
            keep_awake_from_env = getattr(keep_awake_cls, "from_env", None)
            if callable(keep_awake_from_env):
                try:
                    keep_awake = keep_awake_from_env()
                except Exception:
                    keep_awake = None
        scheduler = DispatchScheduler(
            store=store,
            runtime=runtime,
            data_root=data_root,
            quota_bridge=quota_bridge,
            incarnation_id=incarnation_id,
            start_paused=supervised_boot or sandbox_mode,
            keep_awake=keep_awake,
            diagnostics=diagnostics,
            sandbox_mode=sandbox_mode,
        )
        sound_notifier = None if sandbox_mode else SystemSoundNotifier.from_env()
        shutting_down = threading.Event()

        def _shutdown(_sig=None, _frame=None):
            if shutting_down.is_set():
                return
            shutting_down.set()
            if httpd is not None:
                # Must call httpd.shutdown() from a helper thread to avoid deadlocking serve_forever() on main thread
                threading.Thread(target=httpd.shutdown, name="teamupd-shutdown", daemon=True).start()

        def _reload_after_drain(_status: dict) -> None:
            spawn_detached_reloader(
                old_pid=os.getpid(),
                port=port,
                data_dir=data_root,
                repo_root=target_repo_root,
                runtime_mode=runtime_mode,
            )
            _shutdown()

        release_snapshot_lock = threading.Lock()
        release_snapshot_thread: threading.Thread | None = None

        def _record_release(*, update_upgrade_state: bool = True) -> str | None:
            try:
                record_kwargs = {
                    "version": VERSION,
                    "deployment_id": DEPLOYMENT_ID,
                    "commit_sha": resolve_git_head_sha(repo_root),
                    "is_rollback": rollback_active,
                    "update_upgrade_state": update_upgrade_state,
                }
                try:
                    parameters = inspect.signature(record_healthy_release).parameters.values()
                    accepts_update_upgrade_state = any(
                        parameter.name == "update_upgrade_state"
                        or parameter.kind is inspect.Parameter.VAR_KEYWORD
                        for parameter in parameters
                    )
                except (TypeError, ValueError):
                    accepts_update_upgrade_state = True
                if not accepts_update_upgrade_state:
                    record_kwargs.pop("update_upgrade_state")
                record_healthy_release(data_root, repo_root, **record_kwargs)
            except Exception as exc:
                err_text = str(exc)
                print(f"[teamupd] release snapshot failed: {exc}", file=sys.stderr)
                if app is not None:
                    app.set_snapshot_error(err_text)
                return err_text
            if app is not None:
                app.set_snapshot_error("")
            return None

        def _record_release_async() -> None:
            time.sleep(0.15)
            _record_release(update_upgrade_state=False)

        def _on_reload_accept() -> str | None:
            nonlocal release_snapshot_thread
            scheduler.resume_admission()
            if rollback_active or sandbox_mode:
                return None
            with release_snapshot_lock:
                if release_snapshot_thread is not None and release_snapshot_thread.is_alive():
                    return None
                release_snapshot_thread = threading.Thread(
                    target=_record_release_async,
                    name="teamupd-release-snapshot",
                    daemon=True,
                )
                try:
                    release_snapshot_thread.start()
                except Exception:
                    release_snapshot_thread = None
                    raise
            return None

        feishu_bot: FeishuBotService | None = None
        if not sandbox_mode:
            try:
                feishu_bot = create_feishu_bot_service(
                    data_root=data_root, store=store, scheduler=scheduler, runtime=runtime,
                )
            except Exception as exc:
                print(f"[teamupd] feishu bot init skipped: {exc}", file=sys.stderr)
                feishu_bot = None

        terminal_notifier = None if sandbox_mode else TerminalNotifyService(store=store, data_root=data_root)

        app = TeamUpApp(
            store=store,
            runtime=runtime,
            scheduler=scheduler,
            quota_bridge=quota_bridge,
            static_dir=static_dir,
            port=port,
            cli_token=cli_token,
            enable_local_lead_cli=not sandbox_mode,
            sound_notifier=sound_notifier,
            data_root=data_root,
            repo_root=target_repo_root,
            path_sync_info=path_sync,
            rollback_active=rollback_active,
            drain_reload_handler=_reload_after_drain,
            supervised_boot=supervised_boot,
            on_reload_accept=_on_reload_accept,
            keep_awake=keep_awake,
            diagnostics=diagnostics,
            sandbox_mode=sandbox_mode,
            feishu_bot=feishu_bot,
            terminal_notifier=terminal_notifier,
        )
        bind_host = _resolve_bind_host(data_root, sandbox_mode)
        app.bind_host = bind_host
        httpd = TeamUpHTTPServer((bind_host, int(port)), app)
        feishu_shutting_down = threading.Event()
        if feishu_bot is not None and feishu_bot.config.enabled:
            def _start_feishu_async() -> None:
                if feishu_shutting_down.is_set():
                    return
                try:
                    feishu_bot.start()
                except Exception:
                    pass
                if feishu_shutting_down.is_set():
                    try:
                        feishu_bot.stop()
                    except Exception:
                        pass

            threading.Thread(
                target=_start_feishu_async,
                name="teamupd-feishu-start",
                daemon=True,
            ).start()

        if not skip_session_publish:
            _publish_cli_session_and_shim(repo_root=repo_root, port=port, cli_token=cli_token, data_root=data_root)

        scheduler.start()
        if not sandbox_mode and not skip_session_publish and hasattr(quota_bridge, "prewarm_models_async"):
            quota_bridge.prewarm_models_async()
        if not skip_session_publish and not supervised_boot and not getattr(sys, "frozen", False):
            threading.Thread(
                target=_record_release,
                kwargs={"update_upgrade_state": True},
                name="teamupd-release-snapshot",
                daemon=True,
            ).start()
        print(f"teamupd v{VERSION} listening on http://{bind_host}:{port} (data={data_root}, runtime={runtime.name})", flush=True)

        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)
        if not sandbox_mode and os.name != "nt" and hasattr(signal, "SIGHUP"):
            try:
                r_fd, w_fd, listener = _start_sighup_pipe_listener(
                    lambda: app.request_drain(action="start", reload=True, reason="sighup")
                )
                sighup_pipe = (r_fd, w_fd, listener)
                try:
                    sighup_prev_handler = signal.getsignal(signal.SIGHUP)
                except Exception:
                    sighup_prev_handler = None
                signal.signal(signal.SIGHUP, _make_sighup_signal_handler(w_fd))
                sighup_handler_installed = True
            except Exception:
                if sighup_pipe is not None:
                    _stop_sighup_pipe(*sighup_pipe)
                    sighup_pipe = None
                sighup_handler_installed = False
        httpd.serve_forever(poll_interval=0.5)
    finally:
        if sighup_handler_installed and os.name != "nt" and hasattr(signal, "SIGHUP"):
            try:
                signal.signal(signal.SIGHUP, sighup_prev_handler)
            except Exception:
                pass
            sighup_handler_installed = False
        if sighup_pipe is not None:
            _stop_sighup_pipe(*sighup_pipe)
            sighup_pipe = None
        if app is not None:
            app.kimi_renewal.stop()
            if getattr(app, "feishu_bot", None) is not None:
                try:
                    feishu_shutting_down.set()
                except NameError:
                    pass
                try:
                    app.feishu_bot.stop()
                except Exception:
                    pass
        if scheduler is not None:
            scheduler.stop()
        if terminal_notifier is not None:
            try:
                terminal_notifier.stop()
            except Exception:
                pass
        if httpd is not None:
            httpd.server_close()
        if sound_notifier is not None:
            sound_notifier.close()
        if keep_awake is not None:
            try:
                close_keep_awake = getattr(keep_awake, "close", None)
                if callable(close_keep_awake):
                    close_keep_awake()
            except Exception:
                pass
        _close_mutex(mutex)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="teamupd", description=f"Team Up v{VERSION} local-first orchestrator daemon")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_ROOT), help=f"Persistent data root (default: {DEFAULT_DATA_ROOT})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Local HTTP/SSE port (default: 8766)")
    parser.add_argument("--runtime", choices=("local_worktree", "microvm_sbx"), default="local_worktree")
    args = parser.parse_args(argv)
    return run_daemon(data_root=Path(args.data_dir), port=args.port, runtime_mode=args.runtime)


if __name__ == "__main__":
    raise SystemExit(main())
