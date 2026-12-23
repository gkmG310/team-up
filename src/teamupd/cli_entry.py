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

from . import resolve_runtime_root


def _emit_json(payload: dict[str, Any]) -> None:
    data = (json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        buffer.write(data)
        buffer.flush()
    else:
        sys.stdout.write(data.decode("utf-8"))
        sys.stdout.flush()


def _handle_system_exit(exc: SystemExit) -> int:
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return int(code)
    message = str(code)
    if message:
        sys.stderr.write(message + ("\n" if not message.endswith("\n") else ""))
        sys.stderr.flush()
    return 1


def _call_main(func: Any, argv: list[str] | None = None) -> int:
    try:
        result = func() if argv is None else func(argv)
    except SystemExit as exc:
        return _handle_system_exit(exc)
    if result is None:
        return 0
    return int(result)


def _repo_cli_script() -> Path:
    return resolve_runtime_root() / "scripts" / "teamup_cli.py"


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
        return _handle_system_exit(exc)
    except Exception as exc:
        _emit_json({"ok": False, "code": "cli_execution_failed", "error": str(exc)})
        return 1


def _run_remote_mcp(args: list[str]) -> int:
    usage = (
        "usage: teamup remote-mcp setup [--port PORT] [--public-url URL] "
        "[--data-dir DIR] [--dry-run] [--json] [--lang {en,zh}]\n\n"
        "Subcommands:\n"
        "  setup    Run the read-only Team Up remote MCP setup wizard.\n"
    )
    if not args or args[0] in ("-h", "--help"):
        sys.stdout.write(usage)
        sys.stdout.flush()
        return 0
    if args[0] != "setup":
        sys.stderr.write(f"Unknown remote-mcp subcommand: {args[0]}\n{usage}")
        sys.stderr.flush()
        return 2
    try:
        from teamupd import remote_mcp_setup
    except ImportError as exc:
        _emit_json({
            "ok": False,
            "code": "remote_mcp_setup_unavailable",
            "error": f"teamupd.remote_mcp_setup is unavailable: {exc}",
        })
        return 1
    return _call_main(remote_mcp_setup.main, args[1:])


def _run_start(args: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="teamup start", description="Start the Team Up local daemon")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--open-browser", action="store_true")
    try:
        ns, extra = parser.parse_known_args(args)
    except SystemExit as exc:
        return _handle_system_exit(exc)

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
