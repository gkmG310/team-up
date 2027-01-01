"""Built-in Codex CLI adapter."""
from __future__ import annotations

import glob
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

_CODEX_PKG_VER_RE = re.compile(r"OpenAI\.Codex_(\d+(?:\.\d+)*)_", re.IGNORECASE)


def codex_package_sort_key(text: str) -> tuple[tuple[int, ...], str]:
    m = _CODEX_PKG_VER_RE.search(str(text or ""))
    if m:
        return (tuple(int(part) for part in m.group(1).split(".")), str(text).casefold())
    return ((), str(text).casefold())


def discover_codex_exe() -> str:
    if os.name == "nt":
        try:
            import winreg
            reg_path = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path) as key:
                matches: list[tuple[tuple[tuple[int, ...], str], str]] = []
                idx = 0
                while True:
                    try:
                        sub = winreg.EnumKey(key, idx)
                        idx += 1
                    except OSError:
                        break
                    if sub.startswith("OpenAI.Codex_"):
                        try:
                            with winreg.OpenKey(key, sub) as sk:
                                root_dir, _ = winreg.QueryValueEx(sk, "PackageRootFolder")
                            cand = Path(str(root_dir)) / "app" / "resources" / "codex.exe"
                            if cand.is_file():
                                sort_key = codex_package_sort_key(sub)
                                if not sort_key[0]:
                                    sort_key = codex_package_sort_key(str(cand))
                                matches.append((sort_key, str(cand)))
                        except OSError:
                            continue
                if matches:
                    matches.sort(key=lambda item: item[0], reverse=True)
                    return matches[0][1]
        except OSError:
            pass
        winapps = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "WindowsApps"
        candidates = sorted(
            glob.glob(str(winapps / "OpenAI.Codex_*_x64__2p2nqsd0c76g0" / "app" / "resources" / "codex.exe")),
            key=codex_package_sort_key,
            reverse=True,
        )
        for c in candidates:
            if Path(c).is_file():
                return c
    return shutil.which("codex.exe") or shutil.which("codex") or ""


class CodexAdapter(CliAdapter):
    role = "codex"
    label = "Codex"
    badge = "C"
    builtin = True
    capabilities = AdapterCapabilities(
        lead=True,
        worker=True,
        readonly_advisor=True,
        streaming_discuss=True,
        resume_session=True,
        model_override=True,
        effort_override=True,
        output_limit_bytes=8 * 1024 * 1024,
        use_default_desktop=True,
        ignore_stderr_activity=True,
        priority_rank=30,
    )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        if self.exe_override:
            exe = resolve_executable(self.exe_override)
            return exe, {}, f"配置的 codex 路径不可用: {safe_exe_basename(self.exe_override)}"
        exe = discover_codex_exe()
        return exe, {}, "未检测到 codex CLI"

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
            m_args.extend(["-m", model])
        if effort:
            from ..cli_versions import parse_semver

            ver = parse_semver(getattr(cli, "version", "") or "")
            if ver is not None and ver >= (0, 180, 0):
                m_args.extend(["--effort", effort])
            else:
                m_args.extend(["-c", f"model_reasoning_effort={effort}"])
        common_cfg = [
            "-c", 'windows.sandbox="mxc"',
            "-c", 'approval_policy="never"',
            "-c", "notify=[]",
            "-c", "sandbox_workspace_write.writable_roots=[]",
            "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
        ]
        if resume_session_id:
            return [
                cli.exe, "exec", "resume", *m_args, "--json", "--skip-git-repo-check",
                "-c", 'sandbox_mode="workspace-write"', *common_cfg,
                resume_session_id, prompt,
            ]
        return [
            cli.exe, "exec", *m_args, "--json", "-s", "workspace-write", "--skip-git-repo-check",
            *common_cfg, "-C", str(workspace), prompt,
        ]

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        return event.get("type") == "turn.completed"

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        events = parse_jsonl_events(raw_stdout)
        sid = ""
        model = ""
        summary = ""
        completed = False
        has_error = False
        for ev in reversed(events):
            thread_obj = ev.get("thread") if isinstance(ev.get("thread"), dict) else {}
            if not sid:
                sid = str(ev.get("thread_id") or ev.get("session_id") or ev.get("sessionId") or thread_obj.get("id") or "")
            t = ev.get("type")
            if t in ("error", "turn.failed") or ev.get("status") in ("failed", "FAILED", "error"):
                has_error = True
            if t in ("turn.completed", "final"):
                completed = True
                if not model:
                    model = str(ev.get("actualModel") or ev.get("model") or "")
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            if not summary and item.get("type") in ("agent_message", "message"):
                summary = str(item.get("text") or item.get("content") or "")
        if has_error:
            completed = False
        return completed, sid, model, summary

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        ev_type = str(event.get("type") or event.get("event") or "").strip()
        if ev_type == "turn.started":
            return "thinking", "分析任务与仓库上下文", 0
        if ev_type in ("item.started", "item.completed"):
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            itype = str(item.get("type") or "").strip()
            delta = 1 if ev_type == "item.started" else 0
            if itype == "reasoning":
                return "thinking", "推理方案中", 0
            if itype == "command_execution":
                cmd = str(item.get("command") or "")
                phase, action = classify_tool_activity("command_execution", {"command": cmd}, workspace)
                return phase, action, delta
            if itype in ("file_change", "patch", "edit"):
                changes = item.get("changes") if isinstance(item.get("changes"), list) else []
                first_path = ""
                if changes and isinstance(changes[0], dict):
                    first_path = str(changes[0].get("path") or "")
                target = first_path or str(item.get("path") or "")
                phase, action = classify_tool_activity("edit", {"path": target}, workspace)
                return phase, action, delta
            if itype in ("mcp_tool_call", "tool_call"):
                tname = str(item.get("tool") or item.get("name") or "tool")
                phase, action = classify_tool_activity(tname, item.get("arguments") or item.get("input"), workspace)
                return phase, action, delta
            if itype in ("agent_message", "message"):
                return "responding", "整理改动摘要", 0
        return None
