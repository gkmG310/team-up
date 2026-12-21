"""Built-in CodeBuddy CLI adapter."""
from __future__ import annotations

import os
from pathlib import Path
import stat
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

_CODEBUDDY_NPM_ENTRIES: tuple[str, ...] = (
    "node_modules/@tencent-ai/codebuddy-code/cli.js",
    "node_modules/@tencent-ai/codebuddy-code/dist/cli.js",
    "node_modules/@tencent-ai/codebuddy-code/dist/index.js",
    "node_modules/@codebuddy/cli/cli.js",
    "node_modules/@codebuddy/cli/dist/cli.js",
)


def _is_symlink_or_reparse_point(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if file_attrs and (file_attrs & reparse_flag):
        return True
    return False


def _is_regular_file_no_follow(path: Path) -> bool:
    raw = str(path)
    if not raw or raw.startswith("\\\\") or raw.startswith("//") or "\x00" in raw:
        return False
    if not path.is_absolute():
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if file_attrs and (file_attrs & reparse_flag):
        return False
    return stat.S_ISREG(st.st_mode)


def _validate_entry_js(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("\\\\") or text.startswith("//") or "\x00" in text:
        raise ValueError(f"invalid entry_js path: {text!r}")
    p = Path(text)
    is_abs = p.is_absolute() or (
        len(text) >= 3 and text[0].isalpha() and text[1] == ":" and text[2] in ("/", "\\")
    )
    if not is_abs or p.suffix.lower() != ".js":
        raise ValueError(f"invalid entry_js: must be an absolute .js file path, got {text!r}")
    if ".." in p.parts:
        raise ValueError(f"invalid entry_js: path traversal not allowed: {text!r}")
    for ancestor in p.parents:
        if ancestor == ancestor.parent:
            continue
        if _is_symlink_or_reparse_point(ancestor):
            raise ValueError(f"invalid entry_js: symlink or reparse ancestor not allowed: {ancestor}")
    try:
        st = os.lstat(p)
    except OSError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"invalid entry_js: symlink not allowed: {text!r}")
        file_attrs = getattr(st, "st_file_attributes", 0)
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
        if file_attrs and (file_attrs & reparse_flag):
            raise ValueError(f"invalid entry_js: reparse point not allowed: {text!r}")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"invalid entry_js: must be a regular file: {text!r}")
    return text


def _validate_cli_option_value(name: str, raw: object) -> str:
    val = str(raw or "").strip()
    if not val:
        return ""
    if val.startswith("-") or "\x00" in val or "\r" in val or "\n" in val:
        raise ValueError(f"invalid {name}: option injection or control characters not allowed: {val!r}")
    return val


class CodeBuddyAdapter(CliAdapter):
    role = "codebuddy"
    label = "CodeBuddy"
    badge = "CB"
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
        priority_rank=36,
    )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        if self.exe_override:
            exe = resolve_executable(self.exe_override)
            if not exe:
                return "", {}, f"配置的 codebuddy 路径不可用: {safe_exe_basename(self.exe_override)}"
        else:
            home = Path.home()
            if os.name == "nt":
                cands = [
                    home / ".local" / "bin" / "codebuddy.exe",
                    home / "AppData" / "Roaming" / "npm" / "codebuddy.cmd",
                    home / "AppData" / "Roaming" / "npm" / "cbc.cmd",
                ]
                exe = next((str(p) for p in cands if _is_regular_file_no_follow(p)), "") or resolve_executable(
                    "",
                    fallback_names=("codebuddy.exe", "codebuddy.cmd", "codebuddy", "cbc.exe", "cbc.cmd", "cbc"),
                )
            else:
                cands = [
                    home / ".local" / "bin" / "codebuddy",
                    home / ".codebuddy" / "local" / "codebuddy",
                    Path("/usr/local/bin/codebuddy"),
                ]
                exe = next((str(p) for p in cands if _is_regular_file_no_follow(p)), "") or resolve_executable(
                    "",
                    fallback_names=("codebuddy", "cbc"),
                )
        if not exe:
            return "", {}, "未检测到 codebuddy CLI"
        if os.name == "nt" and Path(exe).suffix.lower() in (".cmd", ".bat"):
            node_exe, entry_js = resolve_npm_cmd_node_entry(exe, _CODEBUDDY_NPM_ENTRIES)
            if not node_exe or not entry_js:
                return "", {}, "检测到 codebuddy.cmd 但未找到配套 node.exe 或 cli.js 入口"
            return node_exe, {"entry_js": entry_js}, ""
        return exe, {}, ""

    def build_version_argv(self, cli: HostCliInfo) -> list[str]:
        if not (self.builtin and cli.exe):
            return []
        entry_js = _validate_entry_js(cli.extra.get("entry_js"))
        if entry_js:
            return [cli.exe, entry_js, "--version"]
        return [cli.exe, "--version"]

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
        entry_js = _validate_entry_js(cli.extra.get("entry_js"))
        argv = [cli.exe, entry_js] if entry_js else [cli.exe]
        argv.extend([
            "--output-format", "stream-json",
            "--verbose",
            "--permission-mode", "plan" if read_only else "bypassPermissions",
        ])
        if model is not None:
            clean_model = _validate_cli_option_value("model", model)
            if clean_model:
                argv.extend(["--model", clean_model])
        if resume_session_id:
            clean_sid = _validate_cli_option_value("resume_session_id", resume_session_id)
            if clean_sid:
                argv.extend(["--resume", clean_sid])
        argv.extend(["-p", "--", prompt])
        return argv

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        return event.get("type") == "result"

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        events = parse_jsonl_events(raw_stdout)
        sid = ""
        model = ""
        summary = ""
        completed = False
        result_seen = False
        for ev in reversed(events):
            ev_t = ev.get("type")
            if not sid and (ev.get("session_id") or ev.get("sessionId")):
                sid = str(ev.get("session_id") or ev.get("sessionId"))
            if not result_seen and ev_t == "result":
                result_seen = True
                subtype = str(ev.get("subtype") or "").strip().lower()
                status = str(ev.get("status") or "").strip().lower()
                if (
                    ev.get("is_error")
                    or subtype.startswith("error")
                    or subtype in ("cancelled", "aborted", "timeout")
                    or status in ("error", "failed")
                ):
                    completed = False
                else:
                    completed = True
                    summary = str(ev.get("result") or ev.get("response") or "")
                if not model and ev.get("model"):
                    model = str(ev["model"])
            if result_seen and sid and model:
                break
        if completed and not model:
            for ev in reversed(events):
                if ev.get("model"):
                    model = str(ev["model"])
                    break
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
