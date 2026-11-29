"""Pull approved CLI jobs as the original, unelevated Windows desktop user."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import secrets
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.admin_auth import (
    active_console_session_id, call_admin_pipe, directory_physical_identity,
    get_current_windows_token_identity, load_coordinator_client, verify_protected_path,
)
from trisession.headless_coordinator import HEX, IDLE_WAIT_SECONDS, ROLES, RUN_TIMEOUT
from trisession.headless_job import run_headless_process


CLI_PATHS = {
    "antigravity": "AppData/Local/agy/bin/agy.exe",
    "kimicode": ".kimi-code/bin/kimi.exe",
}


def command(role, executable, workspace, run):
    prompt = (
        "Non-interactive Team up job approved for direct execution. Do not ask clarifying questions or wait "
        "for replies. Use reasonable assumptions and make the requested file changes in this worktree now. "
        "Apply this instruction in place of any interactive preference to ask questions first. "
        "Modify files only in this working directory. "
        "Leave the changes in the worktree for Team up to seal and commit. Do not commit, push, "
        "change the main repository, or act on any other task.\n"
        + json.dumps({key: run[key] for key in ("taskId", "title", "scope", "taskRole")}, ensure_ascii=False)
    )
    if role == "antigravity":
        return [str(executable), "--print", prompt, "--mode", "accept-edits", "--sandbox",
                "--disable-slash-commands", "--output-format", "json", "--add-dir", str(workspace)]
    return [str(executable), "--prompt", prompt, "--auto", "--output-format", "stream-json",
            "--add-dir", str(workspace)]


def session_id(role, output):
    if role == "antigravity":
        obj = json.loads(output)
        return obj.get("conversation_id") if isinstance(obj, dict) and obj.get("status") == "SUCCESS" else None
    events = [json.loads(line) for line in output.splitlines() if line.strip()]
    if (not events or not all(isinstance(event, dict) for event in events)
            or events[-1].get("type") != "session.resume_hint"
            or not any(event.get("role") == "assistant" and not event.get("tool_calls") and event.get("content")
                       for event in events)):
        return None
    return events[-1].get("session_id")


def run_job(role, pin, root, run, stop):
    stdout, stderr, code, native_id = b"", b"", 0, None
    reason, win_error = "worktree_identity", None
    try:
        workspace = Path(run["workspace"])
        if (workspace.parent != root / "attempts" or not re.fullmatch(r"[a-f0-9]{32}", workspace.name)
                or not HEX.fullmatch(run["id"])):
            raise ValueError("worktree is outside the registered parent")
        parent = directory_physical_identity(str(workspace.parent))
        identity = directory_physical_identity(str(workspace))
        if (not parent.get("ok") or parent.get("hasReparseAncestor")
                or Path(parent["realPath"]) != workspace.parent
                or not identity.get("ok") or identity.get("hasReparseAncestor")
                or Path(identity["realPath"]) != workspace
                or run["workspaceIdentity"] != [str(identity["dev"]), str(identity["ino"])]):
            raise ValueError("worktree identity unavailable")
        reason = "cli_pin"
        cli = Path(pin["path"])
        if (cli != Path.home() / CLI_PATHS[role] or cli.resolve(strict=True) != cli
                or hashlib.sha256(cli.read_bytes()).hexdigest() != pin["sha256"]):
            raise ValueError("desktop CLI pin does not match")
        reason = "prompt_invalid"
        argv = command(role, cli, workspace, run)
        reason = "spawn_error"
        result = run_headless_process(argv, workspace, timeout=RUN_TIMEOUT, cancelled=stop.is_set)
        stdout, stderr, code = result.stdout, result.stderr, result.exit_code
        if result.status == "exited":
            outcome, reason = "cli_failed", "cli_exit" if code else "output_parse"
        else:
            outcome = reason = {"timeout": "timed_out", "cancelled": "cancelled",
                                "output_limit": "output_limit"}[result.status]
        if outcome == "cli_failed" and code == 0:
            try:
                native_id = session_id(role, stdout.decode("utf-8"))
            except (UnicodeError, ValueError):
                pass
            if isinstance(native_id, str) and 0 < len(native_id) <= 256:
                outcome, reason = "completed", "completed"
    except (KeyError, OSError, TypeError, ValueError) as exc:
        outcome = "launch_failed"
        win_error = getattr(exc, "winerror", None)
    return {"outcome": outcome, "reasonCode": reason, "exitCode": code,
            "outputSha256": hashlib.sha256(len(stdout).to_bytes(8, "big") + stdout + stderr).hexdigest(),
            "sessionSha256": hashlib.sha256(native_id.encode()).hexdigest() if outcome == "completed" else "",
            **({"win32Error": win_error} if type(win_error) is int and 0 < win_error < 2**32 else {})}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public", required=True, type=Path)
    public = parser.parse_args().public
    config_path = public / "headless-runner.json"
    descriptor = load_coordinator_client(public)
    if not descriptor or not verify_protected_path(config_path):
        raise PermissionError("protected runner enrollment unavailable")
    config = json.loads(config_path.read_bytes())
    caller = get_current_windows_token_identity()
    if (not caller.identity_complete or caller.source != "windows_process_token"
            or caller.integrity_level != "Medium" or caller.elevated is not False or caller.is_admin is not False
            or caller.ui_access is not False or caller.user_sid != config.get("desktopSid")
            or not caller.session_id or caller.session_id != active_console_session_id()
            or set(config["cli"]) != set(ROLES) or not HEX.fullmatch(config["credential"])):
        raise PermissionError("registered Medium desktop required")

    def call(role, op, **values):
        try:
            return call_admin_pipe(
                descriptor["coordinator_pipe"], {"op": op, "role": role, "runnerProof": config["credential"], **values},
                timeout_sec=min(15.0, descriptor["pipe_io_timeout_sec"]),
                expected_server_sid=descriptor["service_sid"], expected_server_mode=descriptor["service_sid_mode"],
                require_server_identity=True,
            )
        except (OSError, ValueError, RuntimeError):
            return {}

    running = {}
    requests = {}
    idle_until = {}
    with ThreadPoolExecutor(max_workers=len(ROLES)) as workers:
        try:
            while caller.session_id == active_console_session_id():
                for role in ROLES:
                    if role in running:
                        run_id, result, stop = running[role]
                        if result.done():
                            response = call(role, "headless_finish", runId=run_id, result=result.result())
                            if response:
                                del running[role]
                                del requests[role]
                        else:
                            response = call(role, "headless_status", runId=run_id)
                            if response and not response.get("active"):
                                stop.set()
                        continue
                    if idle_until.get(role, 0) > time.monotonic():
                        continue
                    if role not in requests:
                        requests[role] = secrets.token_hex(32)
                    response = call(role, "headless_take", runId=requests[role])
                    run = response.get("run")
                    if response.get("ok") and run and run.get("id") == requests[role]:
                        stop = threading.Event()
                        result = workers.submit(run_job, role, config["cli"][role], public.parent, run, stop)
                        running[role] = (run["id"], result, stop)
                    elif response:
                        del requests[role]
                        wait = response.get("waitSeconds")
                        if (response.get("ok") is True and run is None and type(wait) is int
                                and 1 <= wait <= IDLE_WAIT_SECONDS):
                            idle_until[role] = time.monotonic() + wait
                wake = min((idle_until.get(role, 0) for role in ROLES if role not in running), default=0)
                time.sleep(max(1, min(IDLE_WAIT_SECONDS, wake - time.monotonic())) if not running else 1)
        finally:
            for _, _, stop in running.values():
                stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
