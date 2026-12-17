"""Built-in Z-Code CLI adapter."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .base import (
    AdapterCapabilities,
    CliAdapter,
    HostCliInfo,
    classify_tool_activity,
    parse_jsonl_events,
    resolve_executable,
)


class ZCodeAdapter(CliAdapter):
    role = "zcode"
    label = "Z-Code"
    badge = "Z"
    builtin = True
    capabilities = AdapterCapabilities(
        lead=False,
        worker=True,
        readonly_advisor=False,
        streaming_discuss=False,
        resume_session=True,
        model_override=False,
        effort_override=False,
        output_limit_bytes=64 * 1024 * 1024,
        priority_rank=40,
    )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        if self.exe_override:
            z_exe = resolve_executable(self.exe_override)
        elif os.name == "nt":
            z_cands = [Path(r"D:\Zcode\ZCode.exe"), Path(r"C:\Zcode\ZCode.exe")]
            z_exe = next((str(p) for p in z_cands if p.is_file()), "")
        else:
            z_exe = resolve_executable("", fallback_names=("zcode",))
        z_extra: dict[str, str] = {}
        if z_exe:
            z_dir = Path(z_exe).parent
            cjs = z_dir / "resources" / "glm" / "zcode.cjs"
            builtin = z_dir / "resources" / "config" / "provider" / "zcode-builtin.json"
            if cjs.is_file() and builtin.is_file():
                z_extra = {"cjs": str(cjs), "builtin": str(builtin)}
            elif not (self.extra_override.get("cjs") and self.extra_override.get("builtin")):
                z_exe = ""
        return z_exe, z_extra, "未检测到 ZCode.exe"

    def build_env(
        self,
        base_env: dict[str, str],
        *,
        effort: str | None = None,
        cli_info: HostCliInfo | None = None,
    ) -> dict[str, str]:
        env = dict(base_env)
        env["ELECTRON_RUN_AS_NODE"] = "1"
        env.pop("ZCODE_BUILTIN_PROVIDER_BUNDLED_CONFIG_FILE", None)
        if cli_info and cli_info.extra.get("builtin"):
            env.setdefault("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE", cli_info.extra["builtin"])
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
        argv = [
            cli.exe, cli.extra["cjs"], "-p", prompt, "--cwd", str(workspace),
            "--mode", "guarded", "--output-format", "stream-json",
        ]
        if resume_session_id:
            argv.extend(["--resume", resume_session_id])
        return argv

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        if event.get("type") != "result" or event.get("is_error") or event.get("error"):
            return False
        proj = event.get("projection") if isinstance(event.get("projection"), dict) else {}
        failed_statuses = ("failed", "cancelled", "error")
        return (
            str(event.get("status") or "").strip().lower() not in failed_statuses
            and str(proj.get("status") or "").strip().lower() not in failed_statuses
        )

    def new_stream_state(self) -> dict[str, Any]:
        return {"waiting_bg": False}

    def advance_stream_state(
        self,
        state: Any,
        event: dict[str, Any],
        *,
        provisional: bool = False,
    ) -> tuple[bool, bool, bool]:
        if not provisional and isinstance(state, dict):
            ev_type = event.get("type")
            proj = event.get("projection") if isinstance(event.get("projection"), dict) else {}
            payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
            if (
                ev_type in ("result", "turn.started", "model.streaming", "tool.updated", "message.upserted", "part.started", "part.delta", "part.upserted")
                or payload.get("type") == "model_request_started"
                or proj.get("status") not in (None, "", "idle")
            ):
                state["waiting_bg"] = False
            elif ev_type == "turn.completed" or (
                ev_type == "session.updated"
                and ((payload.get("taskId") and payload.get("status") == "running") or proj.get("status") == "idle")
            ):
                state["waiting_bg"] = True
        is_term = self.is_terminal_event(event)
        waiting = bool(state.get("waiting_bg")) if isinstance(state, dict) else False
        return is_term, False, (False if is_term else waiting)

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        events = parse_jsonl_events(raw_stdout)
        sid = ""
        model = ""
        summary = ""
        completed = False
        for ev in reversed(events):
            if ev.get("type") in ("error", "turn.failed") or ev.get("is_error") or ev.get("error"):
                completed = False
                break
            if ev.get("type") == "result":
                proj = ev.get("projection") if isinstance(ev.get("projection"), dict) else {}
                failed_statuses = ("failed", "cancelled", "error")
                if (
                    str(ev.get("status") or "").strip().lower() not in failed_statuses
                    and str(proj.get("status") or "").strip().lower() not in failed_statuses
                    and isinstance(ev.get("response"), str)
                ):
                    completed = True
                    sid = str(ev.get("sessionId") or "")
                    model = str(ev.get("actualModel") or ev.get("model") or "")
                    summary = ev["response"]
                break
        return completed, sid, model, summary

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        ev_type = str(event.get("type") or event.get("event") or "").strip()
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        if ev_type in ("tool.updated", "tool_call", "part.started", "part.upserted"):
            tname = str(
                payload.get("tool") or payload.get("name") or payload.get("toolName")
                or part.get("tool") or part.get("name") or ""
            )
            if tname:
                args = payload.get("input") or payload.get("arguments") or part.get("input") or payload
                phase, action = classify_tool_activity(tname, args, workspace)
                return phase, action, (1 if ev_type in ("tool_call", "part.started") else 0)
        if ev_type in ("turn.started", "model.streaming"):
            return "thinking", "分析代码中", 0
        return None
