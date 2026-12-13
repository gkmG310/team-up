#!/usr/bin/env python3
"""Zero-console desktop launcher for Team Up v0.3.0 Workbench."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import socket
import subprocess
import sys
import webbrowser

DEFAULT_PORT = 8766


def _resolve_default_data_dir() -> str:
    env_root = str(os.environ.get("TEAMUP_DATA_ROOT") or "").strip()
    if env_root:
        return str(Path(env_root).expanduser())
    if os.name == "nt":
        legacy = Path(r"D:\Teamup\data")
        if legacy.exists():
            return str(legacy)
    return str(Path.home() / ".teamup" / "data")


def _port_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def _show_error(title: str, message: str) -> None:
    if os.name == "nt":
        try:
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
            return
        except Exception:
            pass
    sys.stderr.write(f"{title}: {message}\n")


def main() -> int:
    port = DEFAULT_PORT
    data_dir = _resolve_default_data_dir()
    url = f"http://127.0.0.1:{port}/"

    # Resolve a console-capable absolute Python executable so start_teamupd.ps1
    # works even when PATH contains no python (e.g. launched via .pyw association).
    exe_path = Path(sys.executable)
    if exe_path.name.lower() == "pythonw.exe":
        sibling_py = exe_path.with_name("python.exe")
        if sibling_py.is_file():
            exe_path = sibling_py

    # Always run start_teamupd.ps1 so both cold-start and already-listening paths
    # enforce identical teamupd process + CLI session/shim readiness gates.
    start_ps1 = Path(__file__).resolve().parent / "start_teamupd.ps1"
    if not start_ps1.is_file():
        _show_error("Team Up 启动失败", f"找不到启动脚本：{start_ps1}")
        return 1
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(start_ps1),
                "-DataDir",
                data_dir,
                "-Port",
                str(port),
                "-PythonExe",
                str(exe_path),
            ],
            capture_output=True,
            text=True,
            encoding="mbcs" if os.name == "nt" else "utf-8",
            errors="replace",
            timeout=45,
            creationflags=creationflags,
            check=False,
        )
    except Exception as exc:
        _show_error("Team Up 启动失败", f"拉起守护进程异常：{exc}")
        return 1
    if res.returncode != 0 or not _port_listening(port):
        detail = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
        _show_error("Team Up 启动失败", detail[:600])
        return 1

    webbrowser.open(url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
