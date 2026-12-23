"""Zero-dependency console entry point for Team Up (teamup command)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import threading
from pathlib import Path
import webbrowser
from typing import Any


def _emit_json(payload: dict[str, Any]) -> None:
    data = (json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(data)
        buffer.flush()
    else:
        sys.stdout.write(data.decode("utf-8"))
        sys.stdout.flush()


def _call_main(func: Any, argv: list[str] | None = None) -> int:
    try:
        result = func() if argv is None else func(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 1)
    if result is None:
        return 0
    return int(result)


def _repo_cli_script() -> Path:
    return Path(__file__).resolve().parents[2] / "scripts" / "teamup_cli.py"


def _run_repo_cli(args: list[str]) -> int:
    script = _repo_cli_script()
    if not script.is_file():
        _emit_json({
            "ok": False,
            "code": "teamup_cli_unavailable",
            "error": "Repository CLI script scripts/teamup_cli.py was not found; run from a source checkout.",
            "expectedPath": str(script),
        })
        return 1
    try:
        spec = importlib.util.spec_from_file_location("_teamup_repo_cli", script)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load {script}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        old_argv = sys.argv
        try:
            sys.argv = [str(script), *args]
            return _call_main(module.main)
        finally:
            sys.argv = old_argv
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 1)
    except Exception as exc:
        _emit_json({"ok": False, "code": "cli_execution_failed", "error": str(exc)})
        return 1


def _run_remote_mcp(args: list[str]) -> int:
    try:
        from teamupd import remote_mcp_setup
    except ImportError as exc:
        _emit_json({
            "ok": False,
            "code": "remote_mcp_setup_unavailable",
            "error": f"teamupd.remote_mcp_setup is unavailable: {exc}",
        })
        return 1
    return _call_main(remote_mcp_setup.main, args)


def _run_start(args: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="teamup start", description="Start the Team Up local daemon")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--open-browser", action="store_true")
    try:
        ns, extra = parser.parse_known_args(args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    daemon_argv: list[str] = []
    if ns.data_dir:
        daemon_argv += ["--data-dir", str(ns.data_dir)]
    daemon_argv += ["--port", str(ns.port)]
    daemon_argv += extra

    if ns.open_browser and 1 <= ns.port <= 65535:
        timer = threading.Timer(1.0, webbrowser.open, args=(f"http://127.0.0.1:{ns.port}",))
        timer.daemon = True
        timer.start()

    from teamupd import daemon
    return _call_main(daemon.main, daemon_argv)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "remote-mcp":
        return _run_remote_mcp(args[1:])
    if args and args[0] == "start":
        return _run_start(args[1:])
    return _run_repo_cli(args)


if __name__ == "__main__":
    raise SystemExit(main())
