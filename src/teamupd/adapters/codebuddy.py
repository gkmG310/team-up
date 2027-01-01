"""Built-in CodeBuddy CLI adapter."""
from __future__ import annotations

import json
import os
from pathlib import Path
import posixpath
import re
import stat
import sys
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

_CODEBUDDY_NPM_PKG_DIRS: tuple[tuple[str, ...], ...] = (
    ("node_modules", "@tencent-ai", "codebuddy-code"),
    ("node_modules", "@codebuddy", "cli"),
)

_CODEBUDDY_NPM_ENTRIES: tuple[str, ...] = (
    "node_modules/@tencent-ai/codebuddy-code/bin/codebuddy",
    "node_modules/@tencent-ai/codebuddy-code/cli.js",
    "node_modules/@tencent-ai/codebuddy-code/dist/cli.js",
    "node_modules/@tencent-ai/codebuddy-code/dist/index.js",
    "node_modules/@codebuddy/cli/bin/codebuddy",
    "node_modules/@codebuddy/cli/cli.js",
    "node_modules/@codebuddy/cli/dist/cli.js",
)

_ENTRY_JS_SUFFIXES = frozenset((".js", ".mjs", ".cjs"))
_CODEBUDDY_EFFORTS = frozenset(("minimal", "low", "medium", "high", "xhigh", "max"))
_NODE_SHEBANG_RE = re.compile(rb"^#!\s*(?:/usr/bin/env\s+(?:-S\s+)?node|[^\r\n]*/node)(?:\s|$)")
_NEGATIVE_RESULT_VALUES = frozenset((
    "error",
    "failed",
    "failure",
    "cancelled",
    "canceled",
    "aborted",
    "timeout",
    "timed_out",
    "interrupted",
    "stopped",
    "incomplete",
    "denied",
    "rejected",
))


def _is_negative_result_field(val: str) -> bool:
    if not val:
        return False
    return (
        val in _NEGATIVE_RESULT_VALUES
        or val.startswith("error")
        or val.startswith("fail")
        or val.startswith("cancel")
        or val.startswith("abort")
        or val.startswith("timeout")
        or val.startswith("timed_out")
    )


_AUTH_401_RE = re.compile(
    r"(?i)(?:\b401\s+authentication\s+required\b|please\s+(?:use|run)\s+/login\b)"
)
_CODEBUDDY_AUTH_401_DETAIL = "401 Authentication required (Please use /login)"


def _extract_codebuddy_auth_401(ev: dict[str, Any]) -> str:
    """Return a recognizable 401 auth failure detail from result errors/errors_info."""
    found = False

    def walk(node: Any, depth: int = 0) -> None:
        nonlocal found
        if found or depth > 4 or node is None or isinstance(node, bool):
            return
        if isinstance(node, str):
            text = node.strip()
            if text and _AUTH_401_RE.search(text):
                found = True
            return
        if isinstance(node, dict):
            cat = node.get("category")
            is_auth_cat = isinstance(cat, str) and cat.strip().lower() == "auth"
            has_401 = any(
                node.get(key) == 401 and not isinstance(node.get(key), bool)
                for key in ("status", "status_code", "statusCode", "code", "http_status", "httpStatus")
            )
            if is_auth_cat and has_401:
                found = True
                return
            for val in node.values():
                walk(val, depth + 1)
                if found:
                    return
            return
        if isinstance(node, (list, tuple)):
            for item in node[:64]:
                walk(item, depth + 1)
                if found:
                    return

    for field in ("errors_info", "errorsInfo", "errors"):
        if field in ev:
            walk(ev.get(field))
            if found:
                break
    return _CODEBUDDY_AUTH_401_DETAIL if found else ""


def _is_symlink_or_reparse_point(path: Path, *, allow_macos_system_symlink: bool = False) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        if allow_macos_system_symlink and _is_macos_system_symlink(path, st):
            return False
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


_MACOS_SYSTEM_SYMLINKS: dict[str, str] = {
    "/var": "/private/var",
    "/tmp": "/private/tmp",
    "/etc": "/private/etc",
}


def _is_macos_system_symlink(path: Path, st: os.stat_result) -> bool:
    if sys.platform != "darwin":
        return False
    expected = _MACOS_SYSTEM_SYMLINKS.get(path.as_posix())
    if not expected or getattr(st, "st_uid", -1) != 0:
        return False
    try:
        link_target = os.readlink(path)
    except OSError:
        return False
    return posixpath.normpath(posixpath.join("/", link_target)) == expected


def _is_safe_path_no_symlinks(path: Path, *, expect_dir: bool = False) -> bool:
    raw = str(path)
    if not raw or raw.startswith("\\\\") or raw.startswith("//") or "\x00" in raw:
        return False
    if not path.is_absolute() or ".." in path.parts:
        return False
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    for ancestor in path.parents:
        if ancestor == ancestor.parent:
            continue
        try:
            st_anc = os.lstat(ancestor)
        except OSError:
            return False
        if stat.S_ISLNK(st_anc.st_mode):
            if _is_macos_system_symlink(ancestor, st_anc):
                try:
                    st_anc = os.stat(ancestor)
                except OSError:
                    return False
            else:
                return False
        anc_attrs = getattr(st_anc, "st_file_attributes", 0)
        if anc_attrs and (anc_attrs & reparse_flag):
            return False
        if not stat.S_ISDIR(st_anc.st_mode):
            return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    file_attrs = getattr(st, "st_file_attributes", 0)
    if file_attrs and (file_attrs & reparse_flag):
        return False
    return stat.S_ISDIR(st.st_mode) if expect_dir else stat.S_ISREG(st.st_mode)


def _has_node_shebang(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(256)
    except OSError:
        return False
    first_line = head.split(b"\n", 1)[0].rstrip(b"\r")
    return bool(_NODE_SHEBANG_RE.match(first_line))


def _is_valid_codebuddy_entry_file(path: Path) -> bool:
    if not _is_safe_path_no_symlinks(path, expect_dir=False):
        return False
    if path.suffix.lower() in _ENTRY_JS_SUFFIXES:
        return True
    if path.suffix == "" and _has_node_shebang(path):
        return True
    return False


def _extract_pkg_bin_entry(pkg_dir: Path) -> Path | None:
    if not _is_safe_path_no_symlinks(pkg_dir, expect_dir=True):
        return None
    pkg_json = pkg_dir / "package.json"
    if not _is_safe_path_no_symlinks(pkg_json, expect_dir=False):
        return None
    try:
        with pkg_json.open("rb") as fh:
            raw = fh.read(512 * 1024 + 1)
        if len(raw) > 512 * 1024:
            return None
        parsed = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    bin_field = parsed.get("bin")
    candidates: list[str] = []
    if isinstance(bin_field, dict):
        for key in ("codebuddy", "cbc"):
            val = bin_field.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
    elif isinstance(bin_field, str) and bin_field.strip():
        candidates.append(bin_field.strip())
    for rel in candidates:
        if "\x00" in rel or rel.startswith(("/", "\\")):
            continue
        rel_path = Path(rel)
        if rel_path.is_absolute() or rel_path.drive or ".." in rel_path.parts:
            continue
        cand = pkg_dir / rel_path
        if pkg_dir not in cand.parents:
            continue
        if _is_valid_codebuddy_entry_file(cand):
            return cand
    return None


def resolve_codebuddy_npm_node_entry(cmd_path: str) -> tuple[str, str]:
    """Safely resolve a Windows npm `.cmd`/`.bat` shim for CodeBuddy to `(node_exe, entry_path)`.

    Preserves absolute-path, non-UNC, symlink, and NTFS reparse-point checks across
    the shim, package directory, entry script, node executable, and all ancestor dirs.
    """
    text = str(cmd_path or "").strip()
    if not text or "\x00" in text or text.startswith("\\\\") or text.startswith("//"):
        return "", ""
    cmd_file = Path(text)
    if cmd_file.suffix.lower() not in (".cmd", ".bat"):
        return "", ""
    if not _is_safe_path_no_symlinks(cmd_file, expect_dir=False):
        return "", ""
    npm_dir = cmd_file.parent
    entry_path: Path | None = None
    for pkg_parts in _CODEBUDDY_NPM_PKG_DIRS:
        entry_path = _extract_pkg_bin_entry(npm_dir.joinpath(*pkg_parts))
        if entry_path is not None:
            break
    if entry_path is None:
        for rel in _CODEBUDDY_NPM_ENTRIES:
            cand = npm_dir / rel
            if _is_valid_codebuddy_entry_file(cand):
                entry_path = cand
                break
    if entry_path is None:
        return "", ""

    node_exe = ""
    sibling_node_exe = npm_dir / "node.exe"
    if _is_safe_path_no_symlinks(sibling_node_exe, expect_dir=False):
        node_exe = str(sibling_node_exe)
    elif os.name != "nt" and _is_safe_path_no_symlinks(npm_dir / "node", expect_dir=False):
        node_exe = str(npm_dir / "node")
    else:
        found = resolve_executable("node.exe")
        if not found and os.name != "nt":
            found = resolve_executable("node")
        if found and _is_safe_path_no_symlinks(Path(found), expect_dir=False):
            node_exe = found
    if not node_exe:
        return "", ""
    return node_exe, str(entry_path)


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
    suffix = p.suffix.lower()
    if not is_abs or (suffix not in _ENTRY_JS_SUFFIXES and suffix != ""):
        raise ValueError(f"invalid entry_js: must be an absolute Node entry path, got {text!r}")
    if ".." in p.parts:
        raise ValueError(f"invalid entry_js: path traversal not allowed: {text!r}")
    for ancestor in p.parents:
        if ancestor == ancestor.parent:
            continue
        if _is_symlink_or_reparse_point(ancestor, allow_macos_system_symlink=True):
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
    if suffix == "" and (st is None or not _has_node_shebang(p)):
        raise ValueError(f"invalid entry_js: extensionless entry must exist with Node shebang, got {text!r}")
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
        effort_override=True,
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
        if Path(exe).suffix.lower() in (".cmd", ".bat"):
            node_exe, entry_js = resolve_codebuddy_npm_node_entry(exe)
            if not node_exe or not entry_js:
                return "", {}, "检测到 codebuddy.cmd 但未找到配套 node.exe 或入口脚本"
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
        if effort is not None:
            clean_effort = _validate_cli_option_value("effort", effort).lower()
            if clean_effort not in _CODEBUDDY_EFFORTS:
                raise ValueError(f"invalid effort: expected one of {sorted(_CODEBUDDY_EFFORTS)}, got {effort!r}")
            argv.extend(["--effort", clean_effort])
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
                raw_subtype = ev.get("subtype")
                raw_status = ev.get("status")
                bad_type = (
                    (raw_subtype is not None and not isinstance(raw_subtype, str))
                    or (raw_status is not None and not isinstance(raw_status, str))
                )
                subtype = raw_subtype.strip().lower() if isinstance(raw_subtype, str) else ""
                status = raw_status.strip().lower() if isinstance(raw_status, str) else ""
                if (
                    bad_type
                    or ev.get("is_error")
                    or bool(ev.get("error"))
                    or _is_negative_result_field(subtype)
                    or _is_negative_result_field(status)
                ):
                    completed = False
                    if ev.get("is_error"):
                        auth_detail = _extract_codebuddy_auth_401(ev)
                        if auth_detail:
                            summary = auth_detail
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
