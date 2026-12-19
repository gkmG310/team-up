"""Built-in OpenCode CLI adapter."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
from typing import Any

from .base import (
    AdapterCapabilities,
    CliAdapter,
    HostCliInfo,
    classify_tool_activity,
    parse_jsonl_events,
    resolve_executable,
    safe_exe_basename,
)


def new_opencode_state() -> dict[str, Any]:
    return {"has_error": False, "completed": False, "waiting_bg": False}


def advance_opencode_state(state: dict[str, Any], ev: dict[str, Any]) -> None:
    t = ev.get("type")
    part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
    if t == "error" or ev.get("status") in ("failed", "FAILED", "error"):
        state["has_error"] = True
        state["completed"] = False
        state["waiting_bg"] = False
        return
    if t == "background_wait":
        state["completed"] = False
        state["waiting_bg"] = True
        return
    if t in ("step_start", "tool_use", "text", "reasoning", "retry"):
        state["completed"] = False
        if t != "retry":
            state["waiting_bg"] = False
        return
    if t == "step_finish":
        step_reason = str(part.get("reason") or ev.get("reason") or "").lower()
        state["waiting_bg"] = False
        if step_reason in ("error", "cancelled"):
            state["has_error"] = True
            state["completed"] = False
        elif step_reason in ("tool-calls", "tool_calls", "length"):
            state["completed"] = False
        else:
            state["completed"] = not state["has_error"]
        return
    if t in ("message.completed", "session.idle") or ev.get("status") in ("completed", "SUCCESS"):
        state["waiting_bg"] = False
        state["completed"] = not state["has_error"]


class OpenCodeAdapter(CliAdapter):
    role = "opencode"
    label = "OpenCode"
    badge = "O"
    builtin = True
    capabilities = AdapterCapabilities(
        lead=False,
        worker=True,
        readonly_advisor=False,
        streaming_discuss=False,
        resume_session=True,
        model_override=True,
        effort_override=True,
        output_limit_bytes=8 * 1024 * 1024,
        stateful_stream=True,
        priority_rank=10,
    )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        if self.exe_override:
            exe = resolve_executable(self.exe_override)
            return exe, {}, f"配置的 opencode 路径不可用: {safe_exe_basename(self.exe_override)}"
        home = Path.home()
        if os.name == "nt":
            cands = [
                home / ".opencode" / "bin" / "opencode.exe",
            ]
            local_app_data = str(os.environ.get("LOCALAPPDATA") or "").strip()
            desktop_roots: list[Path] = []
            if local_app_data:
                try:
                    local_root = Path(local_app_data)
                except (OSError, ValueError):
                    local_root = None
                if local_root is not None and local_root.is_absolute():
                    desktop_roots.append(local_root / "Programs" / "ai.opencode.desktop")
            default_desktop = home / "AppData" / "Local" / "Programs" / "ai.opencode.desktop"
            if default_desktop not in desktop_roots:
                desktop_roots.append(default_desktop)
            for desktop_root in desktop_roots:
                cands.append(desktop_root / "opencode-cli.exe")
                cands.append(desktop_root / "resources" / "opencode-cli.exe")
        else:
            cands = [
                home / ".opencode" / "bin" / "opencode",
                home / ".local" / "bin" / "opencode",
            ]
        exe = next((str(p) for p in cands if p.is_file()), "") or (shutil.which("opencode-cli.exe") or shutil.which("opencode") or "")
        return exe, {}, "未检测到 opencode CLI"

    def build_argv(
        self,
        cli: HostCliInfo,
        *,
        workspace: Path,
        prompt: str,
        model: str | None = None,
        effort: str | None = None,
        resume_session_id: str = "",
        timeout_seconds: int = 1200,
        read_only: bool = False,
    ) -> list[str]:
        m_args: list[str] = []
        if model:
            spec = f"{model}#{effort}" if effort and "#" not in model else model
            m_args.extend(["-m", spec])
        argv = [cli.exe, "--standalone", "run", "--format", "json", *m_args]
        if resume_session_id:
            argv.extend(["--session", resume_session_id])
        argv.append(prompt)
        return argv

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        event_type = event.get("type")
        if event_type in ("message.completed", "session.idle"):
            return True
        if event_type == "step_finish":
            part = event.get("part") if isinstance(event.get("part"), dict) else {}
            reason = str(part.get("reason") or event.get("reason") or "").lower()
            return reason not in ("tool-calls", "tool_calls", "length", "error", "cancelled")
        return False

    def new_stream_state(self) -> dict[str, Any]:
        return new_opencode_state()

    def advance_stream_state(
        self,
        state: Any,
        event: dict[str, Any],
        *,
        provisional: bool = False,
    ) -> tuple[bool, bool, bool]:
        target_state = dict(state) if provisional else state
        advance_opencode_state(target_state, event)
        is_term = bool(target_state["completed"] and not target_state["has_error"])
        return is_term, (not is_term), bool(target_state["waiting_bg"])

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        events = parse_jsonl_events(raw_stdout)
        sid = ""
        model = ""
        text_chunks: list[str] = []
        op_state = new_opencode_state()
        for ev in events:
            t = ev.get("type")
            props = ev.get("properties") if isinstance(ev.get("properties"), dict) else {}
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            advance_opencode_state(op_state, ev)
            cand_sid = ev.get("sessionID") or ev.get("session_id") or props.get("sessionID") or part.get("sessionID")
            if cand_sid:
                sid = str(cand_sid)
            if t == "message.updated" and isinstance(props.get("info"), dict) and props["info"].get("role") == "assistant":
                pid = props["info"].get("providerID") or ""
                mid = props["info"].get("modelID") or ""
                if mid:
                    model = f"{pid}/{mid}" if pid else str(mid)
            if t == "text" and isinstance(part.get("text"), str):
                text_chunks.append(part["text"])
        completed = bool(op_state["completed"] and not op_state["has_error"])
        if text_chunks:
            from ..worker_stream import strip_think_chunks_keep_tail
            summary = strip_think_chunks_keep_tail(text_chunks, tail_count=3)
        else:
            summary = ""
        return completed, sid, model, summary

    def extract_full_text(self, raw_stdout: bytes) -> str:
        """Return full un-sliced assistant text frames for pre-truncation salvage boundary analysis."""
        events = parse_jsonl_events(raw_stdout)
        chunks: list[str] = []
        for ev in events:
            if ev.get("type") != "text":
                continue
            part = ev.get("part") if isinstance(ev.get("part"), dict) else {}
            if isinstance(part.get("text"), str):
                chunks.append(part["text"])
        return "\n".join(chunks)

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        ev_type = str(event.get("type") or event.get("event") or "").strip()
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        if ev_type == "reasoning":
            return "thinking", "推理分析中", 0
        if ev_type == "step_start":
            return "thinking", "规划下一步操作", 0
        if ev_type == "tool_use":
            tname = str(part.get("tool") or event.get("tool") or "tool")
            st = part.get("state") if isinstance(part.get("state"), dict) else {}
            inp = st.get("input") if isinstance(st.get("input"), dict) else part.get("input")
            phase, action = classify_tool_activity(tname, inp, workspace)
            return phase, action, 1
        if ev_type == "text":
            return "responding", "整理输出摘要", 0
        return None
