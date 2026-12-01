"""Pull approved CLI jobs as the original, unelevated Windows desktop user."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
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
from trisession.headless_coordinator import ALL_ROLES, HEX, IDLE_WAIT_SECONDS, ROLES, RUN_TIMEOUT
from trisession.headless_job import run_headless_process


CLI_PATHS = {
    "antigravity": "AppData/Local/agy/bin/agy.exe",
    "kimicode": ".kimi-code/bin/kimi.exe",
}
OPT_IN_CLI_PATHS = {
    "opencode": ".opencode/bin/opencode.exe",
}

_UTF8_CHILD_ENV = {
    "PYTHONUTF8": "1",
    "PYTHONIOENCODING": "utf-8",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "NO_COLOR": "1",
    "FORCE_COLOR": "0",
    "TERM": "dumb",
}


def _sanitize_cli_text(value: object) -> str:
    text = str(value or "")
    cleaned = "".join(ch if ch >= " " or ch in ("\t", "\n", "\r") else " " for ch in text)
    return re.sub(r"[\r\n\t]+", " ", cleaned).strip()


def _utf8_child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(_UTF8_CHILD_ENV)
    return env


def _child_env(role: str) -> dict[str, str]:
    env = _utf8_child_env()
    for key in ("ELECTRON_RUN_AS_NODE", "NODE_OPTIONS", "NODE_EXTRA_CA_CERTS", "NODE_V8_COVERAGE"):
        env.pop(key, None)
    if role == "dsh":
        env["ELECTRON_RUN_AS_NODE"] = "1"
    return env


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1048576):
            h.update(chunk)
    return h.hexdigest()


def _dsh_cli_js(executable: Path) -> Path:
    return executable.parent / "resources" / "app.asar" / "dsh" / "node_modules" / "@deepseek-ai" / "dsh-desktop-host" / "lib" / "cli.js"


def _zero_context_handoff_prompt(run: dict) -> str:
    handoff = run.get("handoff")
    if isinstance(handoff, dict) and isinstance(handoff.get("sections"), list) and len(handoff["sections"]) == 5:
        parts = []
        for section in handoff["sections"]:
            if not isinstance(section, dict):
                continue
            title = _sanitize_cli_text(section.get("title") or section.get("key") or "")
            items = "；".join(_sanitize_cli_text(item) for item in (section.get("items") or []) if item)
            if title and items:
                parts.append(f"[{title}] {items}")
        if len(parts) == 5:
            return (
                "Non-interactive zero-context OpenCode CLI job approved for direct execution. "
                "Do not inherit prior desktop sessions or ask clarifying questions. "
                + " | ".join(parts)
            )
    payload = {key: _sanitize_cli_text(run.get(key)) for key in ("taskId", "title", "scope", "taskRole")}
    return (
        "Non-interactive zero-context OpenCode CLI job approved for direct execution. "
        "Do not inherit prior desktop sessions or ask clarifying questions. "
        f"[目标] 执行 {payload['taskId']} ({payload['title']})：{payload['taskRole']} "
        f"| [相关文件] 仅限当前隔离工作树 "
        f"| [已完成进展] 零上下文全新启动 "
        f"| [真实约束] 仅修改当前工作树，禁止 git commit/push "
        f"| [已定决策] 范围：{payload['scope']} "
        + json.dumps(payload, ensure_ascii=False)
    )


def command(role, executable, workspace, run):
    if role == "opencode":
        prompt = _zero_context_handoff_prompt(run)
        return [str(executable), "run", "--format", "json", "--dir", str(workspace), prompt]
    payload = {key: _sanitize_cli_text(run.get(key)) for key in ("taskId", "title", "scope", "taskRole")}
    prompt = (
        "Non-interactive Team up job approved for direct execution. Do not ask clarifying questions or wait "
        "for replies. Use reasonable assumptions and make the requested file changes in this worktree now. "
        "Apply this instruction in place of any interactive preference to ask questions first. "
        "Modify files only in this working directory. "
        "Leave the changes in the worktree for Team up to seal and commit. Do not commit, push, "
        "change the main repository, or act on any other task. "
        + json.dumps(payload, ensure_ascii=False)
    )
    if role == "antigravity":
        return [str(executable), "--print", prompt, "--mode", "accept-edits", "--sandbox",
                "--disable-slash-commands", "--output-format", "json", "--add-dir", str(workspace)]
    if role == "dsh":
        return [str(executable), "--expose-internals", str(_dsh_cli_js(Path(executable))),
                "--profile", "headless", "--json", "--permission-mode", "workspace-write",
                "--approval-policy", "never", "--add-dir", str(workspace), prompt]
    return [str(executable), "--prompt", prompt, "--output-format", "stream-json",
            "--add-dir", str(workspace)]


def session_id(role, output):
    if role == "antigravity":
        obj = json.loads(output)
        return obj.get("conversation_id") if isinstance(obj, dict) and obj.get("status") == "SUCCESS" else None
    if role == "dsh":
        events = [json.loads(line) for line in output.splitlines() if line.strip()]
        if not events or not all(isinstance(event, dict) for event in events):
            return None
        final = events[-1]
        reason = final.get("reason")
        sid = final.get("sessionId")
        if (final.get("type") != "final" or not isinstance(reason, dict) or reason.get("kind") != "completed"
                or not isinstance(sid, str) or not sid.strip()):
            return None
        sid = sid.strip()
        session_events = [e.get("sessionId") for e in events if e.get("type") == "session"]
        if any(not isinstance(item, str) or item.strip() != sid for item in session_events):
            return None
        return sid
    if role == "opencode":
        events = [json.loads(line) for line in output.splitlines() if line.strip()]
        if not events or not all(isinstance(event, dict) for event in events):
            return None
        completed = any(
            event.get("type") in ("step_finish", "message.completed", "text", "session.idle")
            or event.get("role") == "assistant"
            or event.get("status") in ("completed", "SUCCESS")
            for event in events
        )
        if not completed:
            return None
        for event in reversed(events):
            for candidate in (
                event.get("sessionID"),
                event.get("session_id"),
                (event.get("properties") or {}).get("sessionID") if isinstance(event.get("properties"), dict) else None,
                (event.get("part") or {}).get("sessionID") if isinstance(event.get("part"), dict) else None,
            ):
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
        return None
    events = [json.loads(line) for line in output.splitlines() if line.strip()]
    if (not events or not all(isinstance(event, dict) for event in events)
            or events[-1].get("type") != "session.resume_hint"
            or not any(event.get("role") == "assistant" and not event.get("tool_calls") and event.get("content")
                       for event in events)):
        return None
    return events[-1].get("session_id")


def _emit_desktop_event(on_event, *, task_id: str, role: str, kind: str, text: str, meta: dict | None = None) -> None:
    if not callable(on_event):
        return
    try:
        on_event({
            "taskId": str(task_id or ""),
            "senderRole": str(role or ""),
            "kind": str(kind or "worker_progress"),
            "text": str(text or ""),
            "meta": dict(meta or {}),
        })
    except Exception:
        pass


def run_job(role, pin, root, run, stop, on_event=None, *, allow_opt_in: bool = False):
    stdout, stderr, code, native_id = b"", b"", 0, None
    reason, win_error = "worktree_identity", None
    task_id = str((run or {}).get("taskId") or "") if isinstance(run, dict) else ""
    active_paths = {**CLI_PATHS, **OPT_IN_CLI_PATHS} if allow_opt_in else CLI_PATHS
    active_roles = set(ALL_ROLES) | (set(OPT_IN_CLI_PATHS) if allow_opt_in else set())
    try:
        if role not in active_roles or (role != "dsh" and role not in active_paths):
            raise ValueError("unsupported headless role")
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
                or not workspace.is_dir()
                or run["workspaceIdentity"] != [str(identity["dev"]), str(identity["ino"])]):
            raise ValueError("worktree identity unavailable")
        reason = "cli_pin"
        cli = Path(pin["path"])
        if role == "dsh":
            cli_dir = directory_physical_identity(str(cli.parent))
            res_dir = cli.parent / "resources"
            res_id = directory_physical_identity(str(res_dir))
            asar = res_dir / "app.asar"
            expected_asar_sha = str(pin.get("asarSha256") or "")
            if (not cli.is_absolute() or cli.name.casefold() != "deepseek harness.exe"
                    or not cli_dir.get("ok") or cli_dir.get("hasReparseAncestor")
                    or not res_id.get("ok") or res_id.get("hasReparseAncestor")
                    or Path(res_id["realPath"]) != res_dir
                    or cli.resolve(strict=True) != cli or not cli.is_file()
                    or not asar.is_file() or asar.resolve(strict=True) != asar
                    or not HEX.fullmatch(expected_asar_sha)
                    or _file_sha256(cli) != pin["sha256"]
                    or _file_sha256(asar) != expected_asar_sha):
                raise ValueError("desktop CLI pin does not match")
        elif (cli != Path.home() / active_paths[role] or cli.resolve(strict=True) != cli
                or not cli.is_file()
                or hashlib.sha256(cli.read_bytes()).hexdigest() != pin["sha256"]):
            raise ValueError("desktop CLI pin does not match")
        reason = "prompt_invalid"
        argv = command(role, cli, workspace, run)
        reason = "spawn_error"
        _emit_desktop_event(on_event, task_id=task_id, role=role, kind="worker_progress",
                            text=f"{role} headless CLI job started", meta={"runId": run.get("id")})
        result = run_headless_process(argv, workspace, timeout=RUN_TIMEOUT, cancelled=stop.is_set,
                                      env=_child_env(role))
        stdout, stderr, code = result.stdout, result.stderr, result.exit_code
        if result.status == "exited":
            outcome, reason = "cli_failed", "cli_exit" if code else "output_parse"
        else:
            outcome = reason = {"timeout": "timed_out", "cancelled": "cancelled",
                                "output_limit": "output_limit"}[result.status]
        if outcome == "cli_failed" and code == 0:
            try:
                native_id = session_id(role, stdout.decode("utf-8-sig"))
            except (UnicodeError, ValueError):
                pass
            if isinstance(native_id, str) and 0 < len(native_id) <= 256:
                outcome, reason = "completed", "completed"
    except (KeyError, OSError, TypeError, ValueError) as exc:
        outcome = "launch_failed"
        win_error = getattr(exc, "winerror", None)
    receipt = {"outcome": outcome, "reasonCode": reason, "exitCode": code,
               "outputSha256": hashlib.sha256(len(stdout).to_bytes(8, "big") + stdout + stderr).hexdigest(),
               "sessionSha256": hashlib.sha256(native_id.encode()).hexdigest() if outcome == "completed" else "",
               **({"win32Error": win_error} if type(win_error) is int and 0 < win_error < 2**32 else {})}
    if outcome == "completed":
        _emit_desktop_event(on_event, task_id=task_id, role=role, kind="worker_handback",
                            text=f"{role} headless CLI job finished", meta={"exitCode": code})
    else:
        _emit_desktop_event(on_event, task_id=task_id, role=role, kind="worker_blocked",
                            text=f"{role} headless CLI failed ({reason})",
                            meta={"outcome": outcome, "reasonCode": reason, "exitCode": code})
    return receipt


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--public", required=True, type=Path)
    public = parser.parse_args().public
    config_path = public / "headless-runner.json"
    descriptor = load_coordinator_client(public)
    if not descriptor or not verify_protected_path(config_path):
        raise PermissionError("protected runner enrollment unavailable")
    config = json.loads(config_path.read_bytes())
    caller = get_current_windows_token_identity()
    configured_roles = tuple(role for role in ALL_ROLES if role in (config.get("cli") or {}))
    if (not caller.identity_complete or caller.source != "windows_process_token"
            or caller.integrity_level != "Medium" or caller.elevated is not False or caller.is_admin is not False
            or caller.ui_access is not False or caller.user_sid != config.get("desktopSid")
            or not caller.session_id or caller.session_id != active_console_session_id()
            or not isinstance(config.get("cli"), dict) or not configured_roles
            or not set(ROLES) <= set(config["cli"]) <= set(ALL_ROLES)
            or not HEX.fullmatch(config["credential"])):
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
    with ThreadPoolExecutor(max_workers=len(configured_roles)) as workers:
        try:
            while caller.session_id == active_console_session_id():
                for role in configured_roles:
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
                wake = min((idle_until.get(role, 0) for role in configured_roles if role not in running), default=0)
                time.sleep(max(1, min(IDLE_WAIT_SECONDS, wake - time.monotonic())) if not running else 1)
        finally:
            for _, _, stop in running.values():
                stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
