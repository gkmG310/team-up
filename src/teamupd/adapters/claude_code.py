"""Built-in Claude Code CLI adapter (open-source plugin adapter)."""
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


class ClaudeCodeAdapter(CliAdapter):
    role = "claude"
    label = "Claude Code"
    badge = "CL"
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
        priority_rank=35,
    )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        if self.exe_override:
            exe = resolve_executable(self.exe_override)
            if not exe:
                return "", {}, f"配置的 claude 路径不可用: {safe_exe_basename(self.exe_override)}"
        else:
            home = Path.home()
            if os.name == "nt":
                cands = [
                    home / ".local" / "bin" / "claude.exe",
                    home / "AppData" / "Roaming" / "npm" / "claude.cmd",
                ]
                exe = next((str(p) for p in cands if p.is_file()), "") or resolve_executable("", fallback_names=("claude.exe", "claude.cmd", "claude"))
            else:
                cands = [
                    home / ".local" / "bin" / "claude",
                    home / ".claude" / "local" / "claude",
                    Path("/usr/local/bin/claude"),
                ]
                exe = next((str(p) for p in cands if p.is_file()), "") or resolve_executable("", fallback_names=("claude",))
        if not exe:
            return "", {}, "未检测到 claude CLI"
        if os.name == "nt" and Path(exe).suffix.lower() in (".cmd", ".bat"):
            node_exe, entry_js = resolve_npm_cmd_node_entry(
                exe,
                (
                    "node_modules/@anthropic-ai/claude-code/cli.js",
                    "node_modules/@anthropic-ai/claude-code/dist/cli.js",
                ),
            )
            if not node_exe or not entry_js:
                return "", {}, "检测到 claude.cmd 但未找到配套 node.exe 或 cli.js 入口"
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
        argv.extend([
            "-p", prompt,
            "--output-format", "stream-json",
            "--verbose",
            "--permission-mode", "acceptEdits",
        ])
        if model:
            argv.extend(["--model", model])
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
        for ev in reversed(events):
            ev_t = ev.get("type")
            if not sid and ev.get("session_id"):
                sid = str(ev["session_id"])
            if ev_t == "result":
                if ev.get("is_error") or ev.get("subtype") in ("error", "error_max_turns", "error_during_execution"):
                    completed = False
                else:
                    completed = True
                    summary = str(ev.get("result") or ev.get("response") or "")
                break
        if completed and not model:
            for ev in reversed(events):
                msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
                if msg.get("model"):
                    model = str(msg["model"])
                    break
        return completed, sid, model, summary

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        ev_type = str(event.get("type") or "").strip().lower()
        if ev_type == "assistant":
            msg = event.get("message") if isinstance(event.get("message"), dict) else {}
            content = msg.get("content") if isinstance(msg.get("content"), list) else []
            tool_count = 0
            last_tool: tuple[str, str] | None = None
            has_thinking = False
            has_text = False
            for blk in content:
                if not isinstance(blk, dict):
                    continue
                bt = str(blk.get("type") or "").lower()
                if bt == "tool_use":
                    tool_count += 1
                    last_tool = classify_tool_activity(str(blk.get("name") or "tool"), blk.get("input"), workspace)
                elif bt == "thinking":
                    has_thinking = True
                elif bt == "text" and str(blk.get("text") or "").strip():
                    has_text = True
            if tool_count > 0 and last_tool is not None:
                return last_tool[0], last_tool[1], tool_count
            if has_thinking:
                return "thinking", "推理分析中", 0
            if has_text:
                return "responding", "整理改动摘要", 0
        return None
