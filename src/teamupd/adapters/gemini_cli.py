"""Built-in Gemini CLI adapter (open-source plugin adapter)."""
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
    resolve_npm_cmd_node_entry,
    safe_exe_basename,
)


class GeminiCliAdapter(CliAdapter):
    role = "gemini"
    label = "Gemini CLI"
    badge = "G"
    builtin = True
    capabilities = AdapterCapabilities(
        lead=False,
        worker=True,
        readonly_advisor=False,
        streaming_discuss=False,
        resume_session=True,
        model_override=True,
        effort_override=False,
        output_limit_bytes=32 * 1024 * 1024,
        priority_rank=45,
    )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        if self.exe_override:
            exe = resolve_executable(self.exe_override)
            if not exe:
                return "", {}, f"配置的 gemini 路径不可用: {safe_exe_basename(self.exe_override)}"
        else:
            home = Path.home()
            if os.name == "nt":
                cands = [
                    home / "AppData" / "Roaming" / "npm" / "gemini.cmd",
                    home / ".local" / "bin" / "gemini.exe",
                ]
                exe = next((str(p) for p in cands if p.is_file()), "") or resolve_executable("", fallback_names=("gemini.exe", "gemini.cmd", "gemini"))
            else:
                cands = [
                    home / ".local" / "bin" / "gemini",
                    Path("/usr/local/bin/gemini"),
                ]
                exe = next((str(p) for p in cands if p.is_file()), "") or resolve_executable("", fallback_names=("gemini",))
        if not exe:
            return "", {}, "未检测到 gemini CLI"
        if os.name == "nt" and Path(exe).suffix.lower() in (".cmd", ".bat"):
            node_exe, entry_js = resolve_npm_cmd_node_entry(
                exe,
                (
                    "node_modules/@google/gemini-cli/dist/index.js",
                    "node_modules/@google/gemini-cli/bundle/gemini.js",
                ),
            )
            if not node_exe or not entry_js:
                return "", {}, "检测到 gemini.cmd 但未找到配套 node.exe 或 index.js 入口"
            return node_exe, {"entry_js": entry_js}, ""
        return exe, {}, ""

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
        entry_js = str(cli.extra.get("entry_js") or "").strip()
        argv = [cli.exe, entry_js] if entry_js else [cli.exe]
        argv.extend(["-p", prompt, "--output-format", "stream-json", "--yolo"])
        if model:
            argv.extend(["-m", model])
        if resume_session_id:
            argv.extend(["--resume", resume_session_id])
        return argv

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        return event.get("type") == "result"

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        events = parse_jsonl_events(raw_stdout)
        sid = ""
        model = ""
        summary = ""
        completed = False
        messages: list[str] = []
        delta_buf: list[str] = []
        for ev in events:
            if ev.get("session_id"):
                sid = str(ev["session_id"])
            if ev.get("model"):
                model = str(ev["model"])
            ev_t = ev.get("type")
            if ev_t == "message" and ev.get("role") == "assistant" and isinstance(ev.get("content"), str):
                if ev.get("delta") is True:
                    delta_buf.append(ev["content"])
                else:
                    if delta_buf:
                        messages.append("".join(delta_buf))
                        delta_buf.clear()
                    messages.append(ev["content"])
            elif ev_t == "result":
                if delta_buf:
                    messages.append("".join(delta_buf))
                    delta_buf.clear()
                st = str(ev.get("status") or "").lower()
                if st in ("error", "failed") or ev.get("error"):
                    completed = False
                else:
                    completed = True
                    if isinstance(ev.get("response"), str) and ev["response"].strip():
                        summary = ev["response"]
        if delta_buf:
            messages.append("".join(delta_buf))
            delta_buf.clear()
        if completed and not summary and messages:
            from ..worker_stream import strip_think_chunks_keep_tail
            summary = strip_think_chunks_keep_tail(messages, tail_count=3)
        return completed, sid, model, summary

    def extract_full_text(self, raw_stdout: bytes) -> str:
        """Return full un-sliced assistant text frames for pre-truncation salvage boundary analysis."""
        events = parse_jsonl_events(raw_stdout)
        summary = ""
        messages: list[str] = []
        delta_buf: list[str] = []
        for ev in events:
            ev_t = ev.get("type")
            if ev_t == "message" and ev.get("role") == "assistant" and isinstance(ev.get("content"), str):
                if ev.get("delta") is True:
                    delta_buf.append(ev["content"])
                else:
                    if delta_buf:
                        messages.append("".join(delta_buf))
                        delta_buf.clear()
                    messages.append(ev["content"])
            elif ev_t == "result":
                if delta_buf:
                    messages.append("".join(delta_buf))
                    delta_buf.clear()
                if isinstance(ev.get("response"), str) and ev["response"].strip():
                    summary = ev["response"]
        if delta_buf:
            messages.append("".join(delta_buf))
        if summary:
            return summary
        return "\n".join(messages)

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        ev_type = str(event.get("type") or "").strip().lower()
        if ev_type == "tool_use":
            tname = str(event.get("tool_name") or event.get("name") or "tool")
            phase, action = classify_tool_activity(tname, event.get("parameters") or event.get("input"), workspace)
            return phase, action, 1
        if ev_type == "message" and event.get("role") == "assistant":
            return "responding", "整理改动摘要", 0
        return None
