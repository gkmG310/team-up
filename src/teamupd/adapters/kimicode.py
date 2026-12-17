"""Built-in Kimi Code CLI adapter."""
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


def _kimi_has_content(ev: dict[str, Any]) -> bool:
    raw_c = ev.get("content")
    if isinstance(raw_c, list):
        return any(isinstance(b, dict) and bool(str(b.get("text") or "").strip()) for b in raw_c)
    return bool(isinstance(raw_c, str) and raw_c.strip())


def new_kimi_state() -> dict[str, Any]:
    return {
        "has_error": False,
        "has_valid_work": False,
        "open_ids": set(),
        "open_anon": 0,
        "completed": False,
        "sid": "",
    }


def copy_kimi_state(state: dict[str, Any]) -> dict[str, Any]:
    return {**state, "open_ids": set(state["open_ids"])}


def advance_kimi_state(state: dict[str, Any], ev: dict[str, Any]) -> None:
    ev_type = ev.get("type")
    if ev_type in ("error", "turn.failed") or ev.get("status") in ("failed", "FAILED", "error"):
        state["has_error"] = True
        state["completed"] = False
        return
    role_ev = ev.get("role")
    if role_ev == "assistant":
        state["completed"] = False
        tcs = ev.get("tool_calls") if isinstance(ev.get("tool_calls"), list) else []
        if tcs:
            for tc in tcs:
                tc_id = tc.get("id") if isinstance(tc, dict) else None
                if isinstance(tc_id, str) and tc_id:
                    state["open_ids"].add(tc_id)
                else:
                    state["open_anon"] += 1
        elif _kimi_has_content(ev):
            state["has_valid_work"] = True
    elif role_ev == "tool":
        state["completed"] = False
        tc_id = ev.get("tool_call_id")
        if isinstance(tc_id, str) and tc_id in state["open_ids"]:
            state["open_ids"].discard(tc_id)
            state["has_valid_work"] = True
        elif state["open_anon"] > 0:
            state["open_anon"] -= 1
            state["has_valid_work"] = True
    elif ev_type == "session.resume_hint":
        state["sid"] = str(ev.get("session_id") or state["sid"])
        state["completed"] = bool(
            state["has_valid_work"]
            and not state["open_ids"]
            and state["open_anon"] == 0
            and not state["has_error"]
        )


class KimiCodeAdapter(CliAdapter):
    role = "kimicode"
    label = "Kimi Code"
    badge = "K"
    builtin = True
    capabilities = AdapterCapabilities(
        lead=False,
        worker=True,
        readonly_advisor=False,
        streaming_discuss=False,
        resume_session=True,
        model_override=True,
        effort_override=True,
        output_limit_bytes=64 * 1024 * 1024,
        ignore_stderr_activity=False,
        stateful_stream=True,
        priority_rank=20,
    )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        if self.exe_override:
            exe = resolve_executable(self.exe_override)
            return exe, {}, f"配置的 kimicode 路径不可用: {safe_exe_basename(self.exe_override)}"
        home = Path.home()
        cand = (home / ".kimi-code" / "bin" / "kimi.exe") if os.name == "nt" else (home / ".kimi-code" / "bin" / "kimi")
        exe = str(cand) if cand.is_file() else resolve_executable("", fallback_names=("kimi.exe", "kimi"))
        return exe, {}, "未检测到 kimi CLI"

    def build_env(
        self,
        base_env: dict[str, str],
        *,
        effort: str | None = None,
        cli_info: HostCliInfo | None = None,
    ) -> dict[str, str]:
        env = dict(base_env)
        if effort:
            env["KIMI_MODEL_THINKING_EFFORT"] = effort
        else:
            env.pop("KIMI_MODEL_THINKING_EFFORT", None)
        return env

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
        m_args = ["--model", model] if model else []
        argv = [cli.exe, *m_args, "--prompt", prompt, "--output-format", "stream-json"]
        if resume_session_id:
            argv.extend(["--session", resume_session_id])
        argv.extend(["--add-dir", str(workspace)])
        return argv

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        return event.get("type") == "session.resume_hint"

    def new_stream_state(self) -> dict[str, Any]:
        return new_kimi_state()

    def advance_stream_state(
        self,
        state: Any,
        event: dict[str, Any],
        *,
        provisional: bool = False,
    ) -> tuple[bool, bool, bool]:
        target_state = copy_kimi_state(state) if provisional else state
        advance_kimi_state(target_state, event)
        is_complete = bool(target_state["completed"] and not target_state["has_error"])
        if not is_complete:
            return False, True, False
        is_term = event.get("type") == "session.resume_hint"
        # Neutral trailing event preserves already-armed timer (revoke=False)
        return is_term, False, False

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        events = parse_jsonl_events(raw_stdout)
        k_state = new_kimi_state()
        for ev in events:
            advance_kimi_state(k_state, ev)
        sid = str(k_state["sid"] or "")
        model = ""
        summary = ""
        completed = bool(k_state["completed"] and not k_state["has_error"])
        if completed:
            for ev in reversed(events):
                if ev.get("role") == "assistant" and _kimi_has_content(ev) and (not ev.get("tool_calls") or not summary):
                    if not model:
                        model = str(ev.get("actualModel") or ev.get("model") or "")
                    raw_c = ev.get("content")
                    text_c = (
                        "\n".join(str(b.get("text") or "") for b in raw_c if isinstance(b, dict) and b.get("text"))
                        if isinstance(raw_c, list)
                        else str(raw_c)
                    )
                    if text_c:
                        summary = text_c
                        if not ev.get("tool_calls"):
                            break
        return completed, sid, model, summary

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        if event.get("role") == "assistant":
            tcs = event.get("tool_calls") if isinstance(event.get("tool_calls"), list) else []
            valid_tcs = [tc for tc in tcs if isinstance(tc, dict)]
            if valid_tcs:
                seen_ids: set[str] = set()
                anon_cnt = 0
                for tc in valid_tcs:
                    tid = tc.get("id")
                    if isinstance(tid, str) and tid.strip():
                        seen_ids.add(tid.strip())
                    else:
                        anon_cnt += 1
                tc_count = len(seen_ids) + anon_cnt
                first = valid_tcs[0]
                fn = first.get("function") if isinstance(first.get("function"), dict) else {}
                tname = str(fn.get("name") or first.get("name") or "tool")
                args = fn.get("arguments") if fn else first.get("arguments")
                phase, action = classify_tool_activity(tname, args, workspace)
                return phase, action, max(1, tc_count)
            if _kimi_has_content(event):
                return "responding", "输出执行进展", 0
        return None
