"""Pluggable CLI discovery, argv builder, JSONL parsers, and runner backed by `teamupd.adapters`."""
from __future__ import annotations

import codecs
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any, Callable
import uuid

from trisession.headless_job import JobLaunchUnstarted, run_headless_process
from trisession.readable_diff import redact_secrets_only
from trisession.repo_map import build_repo_map_summary

from .adapters import (
    HostCliInfo,
    build_base_child_env,
    classify_tool_activity,
    codex_package_sort_key,
    compact_activity_text,
    discover_codex_exe,
    extract_safe_cmd_program,
    get_registry,
    parse_jsonl_events,
)
from .adapters.kimicode import (
    advance_kimi_state as _advance_kimi_state,
    copy_kimi_state as _copy_kimi_state,
    new_kimi_state as _new_kimi_state,
)
from .adapters.opencode import (
    advance_opencode_state as _advance_opencode_state,
    new_opencode_state as _new_opencode_state,
)

_MAX_PROMPT_CHARS = 28_000
_codex_package_sort_key = codex_package_sort_key
_discover_codex_exe = discover_codex_exe
_extract_safe_cmd_program = extract_safe_cmd_program
_compact_activity_text = compact_activity_text
_classify_tool_activity = classify_tool_activity


@dataclass
class WorkerRunOutcome:
    completed: bool
    exit_code: int | None = None
    reason_code: str = ""
    session_id: str = ""
    actual_model: str = ""
    summary: str = ""
    parsed_completed: bool = False
    elapsed_sec: float = 0.0
    cpu_seconds: float = 0.0
    output_bytes: int = 0
    fs_changes: int = 0
    stdout_tail: str = ""
    stderr_tail: str = ""
    early_stopped: bool = False


def discover_host_clis() -> dict[str, HostCliInfo]:
    """Discover all built-in and user-configured CLI adapters via the active `AdapterRegistry`."""
    return get_registry().discover_all()


def build_worker_prompt(
    *,
    task_ref: str,
    card_id: str,
    card_title: str,
    card_summary: str,
    workspace: Path,
    exclusive_paths: list[str],
    verify_commands: list[Any],
    rework_feedback: str = "",
    repo_map_file: Path | None = None,
) -> str:
    has_repo_map_file = bool(repo_map_file and Path(repo_map_file).is_file())
    repo_map = ""
    if not has_repo_map_file:
        try:
            repo_map = build_repo_map_summary(workspace, exclusive_paths)
        except Exception:
            repo_map = ""

    parts = [
        f"任务: {task_ref} / 卡片: {card_id} — {card_title}",
        f"工作目录: {workspace}",
        "批准修改路径（严格禁止修改此范围之外的任何文件）:\n- " + "\n- ".join(exclusive_paths),
        f"执行要求:\n{card_summary}",
        "硬性约束:\n"
        "1. 直接落盘代码改动，非交互执行，不要提问澄清。\n"
        "2. 禁止执行 git commit / git push，也禁止修改批准路径之外的文件。\n"
        "3. 当前为 Team Up 无头单卡 Worker 批处理模式：严格禁止派生子 Agent，也禁止在单卡内发起多 Agent 对抗性审查（整批合入后由主控端统一执行全局对抗性审查）。\n"
        "4. 落盘后运行本卡验收门禁命令确认通过，随即输出简洁改动摘要并立即结束，不要做额外发散审查。",
    ]
    if verify_commands:
        cmds_txt = "\n".join(f"- {c}" for c in verify_commands[:6])
        parts.append(f"验收门禁命令（落盘后系统将自动运行）:\n{cmds_txt}")
    if rework_feedback:
        parts.append(f"上轮失败反馈与修复建议:\n{rework_feedback[:6000]}")
    if has_repo_map_file:
        parts.append("仓库结构速览: 已生成只读文件 `.teamup/repo-map.md`（优先读取该文件了解目录骨架、入口与目标符号，严禁修改）。")
    elif repo_map:
        parts.append(f"仓库结构速览:\n{repo_map}")

    prompt = "\n\n".join(parts)
    if len(prompt) > _MAX_PROMPT_CHARS:
        parts_no_map = [p for p in parts if not p.startswith("仓库结构速览:")]
        prompt = "\n\n".join(parts_no_map)
        if len(prompt) > _MAX_PROMPT_CHARS:
            prompt = prompt[:_MAX_PROMPT_CHARS]
    return prompt


def _child_env(role: str, *, effort: str | None = None, cli_info: HostCliInfo | None = None) -> dict[str, str]:
    base = build_base_child_env()
    adapter = get_registry().get(role)
    if adapter is not None:
        return adapter.build_env(base, effort=effort, cli_info=cli_info)
    return base


def build_worker_argv(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    model: str | None = None,
    effort: str | None = None,
    resume_session_id: str = "",
    timeout_seconds: int = 1200,
) -> list[str]:
    adapter = get_registry().get(cli.role)
    if adapter is None:
        raise ValueError(f"unsupported_role: {cli.role}")
    return adapter.build_argv(
        cli,
        workspace=workspace,
        prompt=prompt,
        model=model,
        effort=effort,
        resume_session_id=resume_session_id,
        timeout_seconds=timeout_seconds,
    )


def _is_terminal_worker_event(role: str, event: dict[str, Any]) -> bool:
    adapter = get_registry().get(role)
    if adapter is None:
        return False
    return adapter.is_terminal_event(event)


def parse_worker_output(role: str, raw_stdout: bytes) -> tuple[bool, str, str, str]:
    """Return `(completed_event_seen, session_id, actual_model, summary)`."""
    adapter = get_registry().get(role)
    if adapter is None:
        return False, "", "", ""
    return adapter.parse_output(raw_stdout)


def extract_live_activity(role: str, event: dict[str, Any], workspace: Path | None = None) -> tuple[str, str, int] | None:
    """Extract sanitized `(phase, current_action, tool_call_delta)` from one JSONL event."""
    if not isinstance(event, dict):
        return None
    adapter = get_registry().get(role)
    if adapter is None:
        return None
    return adapter.extract_live_activity(event, workspace)


def _fit_win32_cmdline(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    model: str | None,
    effort: str | None,
    resume_session_id: str,
    timeout_seconds: int = 1200,
    adapter: Any | None = None,
) -> list[str]:
    def _mk(p_text: str) -> list[str]:
        if adapter is not None:
            return adapter.build_argv(
                cli, workspace=workspace, prompt=p_text,
                model=model, effort=effort, resume_session_id=resume_session_id,
                timeout_seconds=timeout_seconds,
            )
        return build_worker_argv(
            cli, workspace=workspace, prompt=p_text,
            model=model, effort=effort, resume_session_id=resume_session_id,
            timeout_seconds=timeout_seconds,
        )
    argv = _mk(prompt)
    if os.name != "nt" or len(subprocess.list2cmdline(argv)) <= 30_000:
        return argv
    lo, hi = 1000, len(prompt)
    best = argv
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = _mk(prompt[:mid])
        if len(subprocess.list2cmdline(cand)) <= 30_000:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def clean_worker_summary(raw: str, max_chars: int = 500) -> str:
    """Remove model reasoning artifacts and return a bounded delivery summary."""
    if not raw:
        return ""
    text = raw
    if "\n" not in text and "\r" not in text:
        text = re.sub(
            r"(?<![A-Za-z]:)\\n(?![A-Za-z0-9_.-]+(?:[\\/]|[.](?:py|ts|tsx|js|jsx|json|md|txt|ps1|yaml|yml|css|html|exe|dll)\b))",
            "\n",
            text,
        )
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(?is)<think\b[^>]*>.*?</think\s*>", "", text)
    text = re.sub(r"(?is)^.*?</think\s*>", "", text)
    text = re.sub(r"(?is)<think\b[^>]*>.*$", "", text).strip()

    filtered_lines: list[str] = []
    for ln in text.split("\n"):
        stripped = ln.strip()
        if re.fullmatch(r"ZCode Built-in skipped\s*\([^)]*\)", stripped, flags=re.I):
            continue
        if stripped.startswith("{") and any(
            tok in stripped for tok in ('"type":"tool_result"', '"type":"tool_call"', '"type": "tool_result"', '"type": "tool_call"', '"role":"tool"', '"role": "tool"')
        ):
            continue
        filtered_lines.append(ln)
    text = "\n".join(filtered_lines).strip()

    paragraphs = re.split(r"\n[ \t]*\n+", text)
    while len(paragraphs) > 1:
        has_delivery = any(
            re.search(r"[\u3400-\u9fff]", paragraph) or re.match(
                r"(?i)(?:#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|summary\s*:|result\s*:|changes\s*:|tests\s*:)",
                paragraph.strip(),
            )
            for paragraph in paragraphs[1:]
        )
        if not has_delivery:
            break
        prefix = paragraphs[0].strip()
        ascii_only = not re.search(r"[^\x00-\x7f]", prefix)
        fragment_start = re.match(r"(?:[.,;:!?)\]}]|[a-z]\b)", prefix) and re.search(
            r"(?i)\b(?:final\s+(?:response|answer)|should|need|must|thinking|reasoning|"
            r"analy(?:sis|ze|zing)|verify|make sure|provide)\b",
            prefix,
        )
        deliberation = re.match(
            r"(?i)(?:(?:i|we)\s+(?:need|should|must)\s+to\b|"
            r"(?:i|we)\s+(?:need|should|must)\b|"
            r"(?:i|we)\s+(?:have|am|are)\s+(?:to|going\s+to)\b|"
            r"(?:i|we)'(?:ll|re)\b|let(?:'s| us)\b|now,\s+let(?:'s| us)\b)",
            prefix,
        )
        if not ascii_only or not (fragment_start or deliberation):
            break
        paragraphs.pop(0)
    text = "\n\n".join(paragraphs)

    text = "\n".join(line.rstrip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    limit = max(0, int(max_chars))
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[:limit - 3].rstrip() + "..."


def run_worker_cli(
    cli: HostCliInfo,
    *,
    workspace: Path,
    prompt: str,
    timeout_seconds: int = 1200,
    model: str | None = None,
    effort: str | None = None,
    resume_session_id: str = "",
    on_pid: Callable[[int], None] | None = None,
    on_proc_meta: Callable[[dict[str, Any]], None] | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    adapter: Any | None = None,
) -> WorkerRunOutcome:
    if cli is None or not cli.configured or not cli.exe:
        return WorkerRunOutcome(completed=False, reason_code="headless_launch_failed")
    pinned_adapter = adapter if adapter is not None else get_registry().get(cli.role)
    if pinned_adapter is None:
        return WorkerRunOutcome(completed=False, reason_code="headless_launch_failed")
    adapter = pinned_adapter

    caps = adapter.capabilities
    argv = _fit_win32_cmdline(
        cli,
        workspace=workspace,
        prompt=prompt,
        model=model,
        effort=effort,
        resume_session_id=resume_session_id,
        timeout_seconds=timeout_seconds,
        adapter=adapter,
    )
    env = adapter.build_env(build_base_child_env(), effort=effort, cli_info=cli)
    out_limit = int(caps.output_limit_bytes)
    started = time.monotonic()
    last_stats = {"cpu": 0.0, "bytes": 0, "fs": 0}
    activity_lock = threading.Lock()
    live_activity: dict[str, Any] = {
        "phase": "thinking",
        "currentAction": "启动中",
        "toolCallCount": 0,
        "lastEventAt": None,
    }
    pid_reported = {"done": False}
    early_done_at: list[float | None] = [None]
    early_done_provisional = [False]
    early_stop_requested = {"done": False}
    waiting_bg = [False]
    stream_state = adapter.new_stream_state()
    stateful_stream = bool(caps.stateful_stream)
    partial_line = [""]
    discarding_oversized = [False]
    max_partial_chars = 2 * 1024 * 1024
    stdout_utf8_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def _inspect_jsonl_candidate(raw_line: str, *, provisional: bool = False) -> tuple[bool, bool]:
        if len(raw_line) > max_partial_chars:
            return False, False
        candidate = raw_line.strip()
        if not candidate.startswith("{"):
            return False, False
        try:
            event = json.loads(candidate)
        except ValueError:
            return False, False
        if not isinstance(event, dict):
            return False, False
        if not provisional:
            try:
                act = adapter.extract_live_activity(event, workspace)
            except Exception:
                act = None
            if act is not None:
                a_phase, a_action, a_tool_delta = act
                with activity_lock:
                    live_activity["phase"] = a_phase
                    if a_action:
                        live_activity["currentAction"] = a_action
                    if a_tool_delta:
                        live_activity["toolCallCount"] = int(live_activity["toolCallCount"]) + int(a_tool_delta)
                    live_activity["lastEventAt"] = time.time()

        is_term, revoke_early, w_bg = adapter.advance_stream_state(stream_state, event, provisional=provisional)
        if not provisional:
            waiting_bg[0] = bool(w_bg)
        if revoke_early:
            if not provisional:
                early_done_at[0] = None
                early_done_provisional[0] = False
            return False, False
        if is_term:
            if early_done_at[0] is None:
                early_done_at[0] = time.monotonic()
                early_done_provisional[0] = provisional
            elif not provisional:
                early_done_provisional[0] = False
            waiting_bg[0] = False
            return ((not stateful_stream) and not early_done_provisional[0]), True
        return False, False

    def _output_cb(label: str, chunk: bytes) -> None:
        if label != "stdout":
            return
        if early_done_at[0] is not None and not early_done_provisional[0] and not stateful_stream:
            return
        decoded = stdout_utf8_dec.decode(chunk, final=False)
        if discarding_oversized[0]:
            nl_idx = decoded.find("\n")
            if nl_idx < 0:
                return
            decoded = decoded[nl_idx + 1:]
            discarding_oversized[0] = False
        text = partial_line[0] + decoded
        lines = text.split("\n")
        rem = lines.pop()
        if len(rem) > max_partial_chars:
            partial_line[0] = ""
            discarding_oversized[0] = True
            if early_done_provisional[0]:
                early_done_at[0] = None
                early_done_provisional[0] = False
        else:
            partial_line[0] = rem
        for idx, line in enumerate(lines):
            was_provisional = idx == 0 and early_done_provisional[0]
            stop_scan, is_term = _inspect_jsonl_candidate(line, provisional=False)
            if was_provisional and not is_term:
                early_done_at[0] = None
                early_done_provisional[0] = False
            if stop_scan:
                return
        if not discarding_oversized[0]:
            rem_stripped = partial_line[0].strip()
            if rem_stripped.startswith("{") and rem_stripped.endswith("}"):
                _, is_term = _inspect_jsonl_candidate(rem_stripped, provisional=True)
                if early_done_provisional[0] and not is_term:
                    early_done_at[0] = None
                    early_done_provisional[0] = False
            elif early_done_provisional[0]:
                early_done_at[0] = None
                early_done_provisional[0] = False

    def _cancelled() -> bool:
        if cancel_check and cancel_check():
            return True
        done_at = early_done_at[0]
        if done_at is not None and time.monotonic() - done_at >= 5.0:
            early_stop_requested["done"] = True
            return True
        return False

    run_token = uuid.uuid4().hex
    if env is None:
        env = dict(os.environ)
    else:
        env = dict(env)
    env["TEAMUP_RUN_TOKEN"] = run_token

    if on_proc_meta is not None:
        last_launch_err: Exception | None = None
        launch_saved = False
        for _attempt in range(3):
            try:
                on_proc_meta({
                    "state": "launching",
                    "runToken": run_token,
                    "workspace": str(workspace),
                    "phase": "worker",
                })
                launch_saved = True
                break
            except Exception as exc:
                last_launch_err = exc
                if getattr(exc, "code", "") == "dispatch_already_cancelled":
                    break
                time.sleep(0.05)
        if not launch_saved:
            raise JobLaunchUnstarted(
                f"failed to persist pre-launch worker state before spawn: {last_launch_err}"
            ) from last_launch_err

    def _progress_cb(info: dict[str, Any]) -> None:
        if info.get("pid") and not pid_reported["done"]:
            pid_val = int(info["pid"])
            pgid_val = int(info["pgid"]) if info.get("pgid") else (pid_val if os.name != "nt" else None)
            meta_payload: dict[str, Any] = {
                "state": "running",
                "pid": pid_val,
                "pgid": pgid_val,
                "sid": pgid_val,
                "runToken": str(info.get("runToken") or run_token),
                "workspace": str(workspace),
                "phase": "worker",
            }
            if info.get("startTicks") is not None:
                meta_payload["startTicks"] = int(info["startTicks"])
            if on_proc_meta is not None:
                try:
                    on_proc_meta(meta_payload)
                    pid_reported["done"] = True
                except Exception:
                    # Leave pid_reported["done"] = False so subsequent ticks retry atomic registration
                    pass
            elif on_pid is not None:
                try:
                    on_pid(pid_val)
                    pid_reported["done"] = True
                except Exception:
                    pass
            else:
                pid_reported["done"] = True
        last_stats["cpu"] = round(float(info.get("cpuSeconds") or last_stats["cpu"]), 1)
        last_stats["bytes"] = int(info.get("outputBytes") or last_stats["bytes"])
        last_stats["fs"] = int(info.get("fsChanges") or last_stats["fs"])
        if on_progress:
            with activity_lock:
                act_snap = dict(live_activity)
            on_progress({
                "elapsedSec": round(time.monotonic() - started, 1),
                "cpuSeconds": last_stats["cpu"],
                "outputBytes": last_stats["bytes"],
                "fsChanges": last_stats["fs"],
                "lastActivityAt": info.get("lastActivityAt"),
                "lastTool": act_snap.get("currentAction") or info.get("lastTool") or "",
                "phase": act_snap.get("phase") or "thinking",
                "currentAction": act_snap.get("currentAction") or "",
                "toolCallCount": int(act_snap.get("toolCallCount") or 0),
                "lastEventAt": act_snap.get("lastEventAt"),
            })

    try:
        res = run_headless_process(
            argv,
            workspace,
            timeout=max(60, int(timeout_seconds)),
            stall_timeout=int(caps.stall_timeout_sec),
            no_fs_change_timeout=None,
            output_limit=out_limit,
            env=env,
            use_default_desktop=bool(caps.use_default_desktop),
            ignore_stderr_activity=bool(caps.ignore_stderr_activity),
            is_waiting_background=lambda: waiting_bg[0],
            on_output=_output_cb,
            on_progress=_progress_cb,
            cancelled=_cancelled,
        )
    except JobLaunchUnstarted:
        if on_proc_meta is not None:
            try:
                on_proc_meta({
                    "state": "drained",
                    "runToken": run_token,
                    "workspace": str(workspace),
                    "phase": "worker",
                })
            except Exception:
                pass
        raise

    if on_proc_meta is not None:
        try:
            on_proc_meta({
                "state": "drained",
                "runToken": run_token,
                "workspace": str(workspace),
                "phase": "worker",
            })
        except Exception:
            pass

    early_stopped = res.status == "cancelled" and early_stop_requested["done"]
    status = "exited" if early_stopped else res.status
    exit_code = 0 if early_stopped else res.exit_code
    elapsed = round(time.monotonic() - started, 1)
    stdout_bytes = res.stdout or b""
    stderr_bytes = res.stderr or b""
    out_bytes = max(last_stats["bytes"], len(stdout_bytes) + len(stderr_bytes))
    stdout_tail = redact_secrets_only(stdout_bytes[-16384:].decode("utf-8", errors="replace"))[-3072:] if stdout_bytes else ""
    stderr_tail = redact_secrets_only(stderr_bytes[-16384:].decode("utf-8", errors="replace"))[-3072:] if stderr_bytes else ""
    parsed_ok, sid, actual_model, raw_summary = adapter.parse_output(stdout_bytes)
    if not actual_model and model and caps.model_override:
        actual_model = str(model).strip()
    summary = clean_worker_summary(redact_secrets_only(raw_summary)) if raw_summary else ""

    if status == "cancelled":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="task_cancelled",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )
    if status in ("timeout", "timed_out"):
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_timed_out",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )
    if status == "stalled":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_stalled",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )
    if status == "output_limit":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_output_limit",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )
    if status != "exited":
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code="headless_launch_failed",
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )

    combined_low = (stdout_tail + "\n" + stderr_tail).lower()
    if exit_code != 0:
        if "permission denied" in combined_low or "tool call denied" in combined_low:
            rc = "headless_tool_permission_denied"
        elif "windows-acl workspace grant failed" in combined_low or ("mxc" in combined_low and "0xc0000142" in combined_low):
            rc = "headless_sandbox_failed"
        else:
            rc = f"headless_cli_exit_{exit_code}" if (exit_code or 0) > 0 else "headless_cli_failed"
        return WorkerRunOutcome(
            completed=False, exit_code=exit_code, reason_code=rc,
            session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        )

    raw_events = parse_jsonl_events(stdout_bytes)
    if (raw_events or early_stopped) and not parsed_ok:
        return WorkerRunOutcome(
            completed=False, exit_code=0, reason_code="headless_cli_failed",
            session_id=sid, actual_model=actual_model,
            summary=summary or clean_worker_summary(stdout_tail[-400:]),
            parsed_completed=False,
            elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
            fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
            early_stopped=early_stopped,
        )

    return WorkerRunOutcome(
        completed=True, exit_code=0, reason_code="completed",
        session_id=sid, actual_model=actual_model, summary=summary, parsed_completed=parsed_ok,
        elapsed_sec=elapsed, cpu_seconds=last_stats["cpu"], output_bytes=out_bytes,
        fs_changes=last_stats["fs"], stdout_tail=stdout_tail, stderr_tail=stderr_tail,
        early_stopped=early_stopped,
    )
