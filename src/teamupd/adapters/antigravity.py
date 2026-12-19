"""Built-in Antigravity (agy) CLI adapter."""
from __future__ import annotations

import os
from pathlib import Path
import re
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

_AGY_VARIANT_RE = re.compile(r"^.+\-(?:none|minimal|low|medium|high|xhigh|max|thinking)$", re.I)


def _is_agy_effort_variant(model: str | None) -> bool:
    val = (model or "").strip()
    if not val:
        return False
    low = val.lower()
    if low == "gemini-pro-orchestrator" or low.startswith("gemini-pro-orchestrator-"):
        return False
    return bool(_AGY_VARIANT_RE.search(val))


class AntigravityAdapter(CliAdapter):
    role = "antigravity"
    label = "Antigravity"
    badge = "A"
    builtin = True
    capabilities = AdapterCapabilities(
        lead=True,
        worker=True,
        readonly_advisor=True,
        streaming_discuss=True,
        resume_session=True,
        model_override=True,
        effort_override=True,
        output_limit_bytes=64 * 1024 * 1024,
        use_default_desktop=False,
        ignore_stderr_activity=True,
        priority_rank=0,
    )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        if self.exe_override:
            exe = resolve_executable(self.exe_override)
            return exe, {}, f"配置的 antigravity 路径不可用: {safe_exe_basename(self.exe_override)}"
        home = Path.home()
        cands = [home / "AppData" / "Local" / "agy" / "bin" / "agy.exe"] if os.name == "nt" else [
            home / ".local" / "bin" / "agy",
            Path("/usr/local/bin/agy"),
        ]
        exe = next((str(p) for p in cands if p.is_file()), "") or (shutil.which("agy.exe") or shutil.which("agy") or "")
        return exe, {}, "未检测到 agy CLI"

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
            m_args.extend(["--model", model])
        if effort and not _is_agy_effort_variant(model):
            m_args.extend(["--effort", effort])
        argv = [
            cli.exe, *m_args, "--print", prompt,
            "--dangerously-skip-permissions", "--disable-slash-commands",
            "--output-format", "stream-json",
            "--print-timeout", f"{max(60, int(timeout_seconds)) + 30}s",
        ]
        if resume_session_id:
            argv.extend(["--conversation", resume_session_id])
        argv.extend(["--add-dir", str(workspace)])
        return argv

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        result = event.get("result") if isinstance(event.get("result"), dict) else {}
        return event.get("event") == "result" and result.get("status") in ("SUCCESS", "FAILED", "ERROR")

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        events = parse_jsonl_events(raw_stdout)
        sid = ""
        model = ""
        summary = ""
        completed = False
        for ev in reversed(events):
            res = ev.get("result") if ev.get("event") == "result" and isinstance(ev.get("result"), dict) else ev
            st = res.get("status")
            if st in ("FAILED", "ERROR", "failed", "error"):
                completed = False
                break
            if st == "SUCCESS":
                completed = True
                if not sid:
                    sid = str(res.get("conversation_id") or "")
                if not model:
                    model = str(res.get("actualModel") or res.get("model") or "")
                if not summary:
                    summary = str(res.get("response") or res.get("result") or res.get("text") or res.get("message") or "")
                break
        return completed, sid, model, summary

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        low_t = str(event.get("type") or event.get("event") or "").strip().lower()
        if low_t == "step_update":
            su = event.get("step_update") if isinstance(event.get("step_update"), dict) else {}
            st = str(su.get("step_type") or "").strip().lower()
            if st in ("thought", "thinking", "reasoning"):
                return "thinking", "思考实现方案", 0
            if st == "agent_response":
                return "responding", "输出执行摘要", 0
            if st in ("tool_call", "tool_use", "function_call") or su.get("tool_name") or su.get("name"):
                tname = str(su.get("tool_name") or su.get("name") or su.get("tool") or "tool")
                args = su.get("arguments") or su.get("input") or su.get("args") or su.get("parameters")
                phase, action = classify_tool_activity(tname, args, workspace)
                return phase, action, 1
            return None
        if low_t in ("thought", "thinking", "reasoning"):
            return "thinking", "思考实现方案", 0
        if low_t in ("tool_call", "tool_use", "function_call"):
            tname = str(event.get("name") or event.get("tool") or event.get("tool_name") or "tool")
            args = event.get("arguments") or event.get("input") or event.get("args") or event.get("parameters")
            phase, action = classify_tool_activity(tname, args, workspace)
            return phase, action, 1
        if low_t in ("message", "assistant", "text", "content_block_delta"):
            return "responding", "输出执行摘要", 0
        return None
