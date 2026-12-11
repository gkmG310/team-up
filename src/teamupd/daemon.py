"""Team Up v0.3.0 single-process local daemon entrypoint (`teamupd`).

- Zero Windows SCM services, zero local SAM user accounts, zero UAC popups.
- Persists all data in `D:\\TeamUpData` (or `--data-dir` / `TEAMUP_DATA_ROOT`).
- Publishes `%LOCALAPPDATA%\\TeamUp\\cli-session.json` and `teamup.cmd` so both
  the Workbench UI (`http://127.0.0.1:8766`) and `teamup.cmd` CLI work out of the box.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import secrets
import signal
import sys
import threading
import uuid

from . import DEFAULT_DATA_ROOT, DEFAULT_PORT, DEPLOYMENT_ID, VERSION
from .quota_bridge import QuotaAndModelBridge
from .runtime import LocalWorktreeRuntime, MicroVMRuntime
from .scheduler import DispatchScheduler
from .server import TeamUpApp, TeamUpHTTPServer
from .store import TeamUpStore, utcnow


def _acquire_single_instance_mutex(name: str = "Local\\TeamUpDaemonV030") -> int | None:
    if os.name != "nt":
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    handle = k32.CreateMutexW(None, False, name)
    if not handle:
        return None
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        k32.CloseHandle(handle)
        raise SystemExit("teamupd is already running.")
    return int(handle)


def _close_mutex(handle: int | None) -> None:
    if not handle or os.name != "nt":
        return
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.CloseHandle(wintypes.HANDLE(handle))


def _publish_cli_session_and_shim(*, repo_root: Path, port: int, cli_token: str) -> Path:
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    teamup_dir = local_app / "TeamUp"
    teamup_dir.mkdir(parents=True, exist_ok=True)

    # Publish teamup.cmd shim FIRST so cli-session.json serves as the atomic
    # commit marker guaranteeing both shim and session file are ready together.
    cli_script = repo_root / "scripts" / "teamup_cli.py"
    if cli_script.is_file():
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

    session_file = teamup_dir / "cli-session.json"
    payload = {
        "schema": "teamup.cli_session.v1",
        "port": int(port),
        "deploymentId": DEPLOYMENT_ID,
        "pid": os.getpid(),
        "token": cli_token,
        "issuedAt": utcnow(),
    }
    tmp = session_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, session_file)
    return session_file


def _find_latest_legacy_workbench_db() -> Path | None:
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


def run_daemon(
    *,
    data_root: Path = DEFAULT_DATA_ROOT,
    port: int = DEFAULT_PORT,
    runtime_mode: str = "local_worktree",
    skip_mutex: bool = False,
    skip_session_publish: bool = False,
) -> int:
    repo_root = Path(__file__).resolve().parents[2]
    static_dir = repo_root / "window" / "kimi_vendor"
    data_root = Path(data_root)
    data_root.mkdir(parents=True, exist_ok=True)
    (data_root / "logs").mkdir(parents=True, exist_ok=True)

    mutex = None if skip_mutex else _acquire_single_instance_mutex()
    scheduler: DispatchScheduler | None = None
    httpd: TeamUpHTTPServer | None = None
    try:
        incarnation_id = uuid.uuid4().hex
        cli_token = secrets.token_hex(32)

        store = TeamUpStore(data_root / "teamup.sqlite3")
        if not store.get_setting("legacy_import_done", False):
            legacy_db = _find_latest_legacy_workbench_db()
            if legacy_db is not None:
                try:
                    imported = store.import_legacy_workbench(legacy_db)
                    store.set_setting("legacy_import_done", {"source": str(legacy_db), **imported})
                except Exception:
                    pass
        runtime = MicroVMRuntime() if runtime_mode == "microvm_sbx" else LocalWorktreeRuntime(cache_dir=data_root / "cache")
        quota_bridge = QuotaAndModelBridge()
        scheduler = DispatchScheduler(
            store=store,
            runtime=runtime,
            data_root=data_root,
            quota_bridge=quota_bridge,
            incarnation_id=incarnation_id,
        )
        app = TeamUpApp(
            store=store,
            runtime=runtime,
            scheduler=scheduler,
            quota_bridge=quota_bridge,
            static_dir=static_dir,
            port=port,
            cli_token=cli_token,
        )
        httpd = TeamUpHTTPServer(("127.0.0.1", int(port)), app)

        if not skip_session_publish:
            _publish_cli_session_and_shim(repo_root=repo_root, port=port, cli_token=cli_token)

        scheduler.start()
        print(f"teamupd v{VERSION} listening on http://127.0.0.1:{port} (data={data_root}, runtime={runtime.name})", flush=True)

        shutting_down = threading.Event()

        def _shutdown(_sig=None, _frame=None):
            if shutting_down.is_set():
                return
            shutting_down.set()
            # Must call httpd.shutdown() from a helper thread to avoid deadlocking serve_forever() on main thread
            threading.Thread(target=httpd.shutdown, name="teamupd-shutdown", daemon=True).start()

        signal.signal(signal.SIGINT, _shutdown)
        signal.signal(signal.SIGTERM, _shutdown)
        httpd.serve_forever(poll_interval=0.5)
    finally:
        if scheduler is not None:
            scheduler.stop()
        if httpd is not None:
            httpd.server_close()
        _close_mutex(mutex)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="teamupd", description=f"Team Up v{VERSION} local-first orchestrator daemon")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_ROOT), help="Persistent data root (default: D:\\Teamup\\data)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Local HTTP/SSE port (default: 8766)")
    parser.add_argument("--runtime", choices=("local_worktree", "microvm_sbx"), default="local_worktree")
    args = parser.parse_args(argv)
    return run_daemon(data_root=Path(args.data_dir), port=args.port, runtime_mode=args.runtime)


if __name__ == "__main__":
    raise SystemExit(main())
