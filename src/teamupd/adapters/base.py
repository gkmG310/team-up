"""Base `CliAdapter` protocol, capability schema, and shared sanitized activity helpers."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shlex
import shutil
from typing import Any

from trisession.readable_diff import redact_secrets_only


_ROLE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
_RESERVED_ROLE_IDS = frozenset((
    "user", "lead", "coordinator", "system", "all", "default", "none", "worker", "advisor", "kimiwork",
))

_TEST_CMD_RE = re.compile(
    r"(?i)\b(?:pytest|tsc|vitest|jest|mocha|unittest|mypy|ruff|eslint|cargo\s+test|go\s+test|npm\s+test|pnpm\s+test|node\s+--check)\b"
)
_READ_TOOL_RE = re.compile(r"(?i)(?:read|view|cat|grep|glob|find|search|list|ls|outline|ripgrep)")
_EDIT_TOOL_RE = re.compile(r"(?i)(?:edit|write|replace|patch|apply|create|delete|str_replace|multi_edit|update_file)")
_CMD_TOOL_RE = re.compile(r"(?i)(?:bash|shell|run|exec|command|powershell|terminal|cmd)")
_AUTH_HEADER_RE = re.compile(
    r"""(?i)(authorization\s*:\s*)(?:[A-Za-z0-9._-]+\s+(?:"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$)|[^\s'"`,;]+)|"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$))"""
)
_HYPHEN_SECRET_HEADER_RE = re.compile(
    r"""(?i)(\b(?:x-api-key|api-key|x-auth-token|x-secret-key|x-access-token|cookie|set-cookie)\s*:\s*)(?:"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$)|[^\r\n;'"]+)"""
)
_CLI_SECRET_FLAG_RE = re.compile(
    r"""(?i)((?:--?(?:token|api[-_]?key|password|passwd|secret|auth)|-u|--user)(?:\s*=|\s+))(?:"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$)|[^\s'"`,;]+)"""
)
_KNOWN_SAFE_CMD_PROGS = frozenset((
    "pytest", "python", "python3", "tsc", "node", "npm", "pnpm", "yarn",
    "vitest", "jest", "mocha", "ruff", "mypy", "eslint", "flake8",
    "git", "cargo", "go", "curl", "rg", "grep", "ls", "dir", "cp", "mv",
))

_DROP_ENV_KEYS = (
    "ELECTRON_RUN_AS_NODE",
    "NODE_OPTIONS",
    "NODE_EXTRA_CA_CERTS",
    "NODE_V8_COVERAGE",
    "PYTHONSTARTUP",
    "PYTHONPATH",
    "ELECTRON_NO_ASAR",
)


def is_valid_role_id(role: str) -> bool:
    s = str(role or "").strip().lower()
    return bool(_ROLE_ID_RE.fullmatch(s)) and s not in _RESERVED_ROLE_IDS


@dataclass
class HostCliInfo:
    role: str
    configured: bool
    exe: str = ""
    version: str = ""
    status: str = "missing"
    reason: str = ""
    extra: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AdapterCapabilities:
    lead: bool = False
    worker: bool = True
    readonly_advisor: bool = False
    streaming_discuss: bool = False
    resume_session: bool = True
    model_override: bool = True
    effort_override: bool = True
    output_limit_bytes: int = 8 * 1024 * 1024
    stall_timeout_sec: int = 300
    use_default_desktop: bool = False
    ignore_stderr_activity: bool = True
    stateful_stream: bool = False
    priority_rank: int = 50

    def to_dict(self) -> dict[str, Any]:
        return {
            "lead": self.lead,
            "worker": self.worker,
            "readonlyAdvisor": self.readonly_advisor,
            "streamingDiscuss": self.streaming_discuss,
            "resumeSession": self.resume_session,
            "modelOverride": self.model_override,
            "effortOverride": self.effort_override,
        }


def parse_jsonl_events(raw_stdout: bytes) -> list[dict[str, Any]]:
    text = raw_stdout.decode("utf-8", errors="replace")
    events: list[dict[str, Any]] = []
    # Split strictly on LF (\n), NOT str.splitlines(), because RFC 8259 JSON strings
    # may contain unescaped U+2028/U+2029 line/paragraph separators.
    for line in text.split("\n"):
        s = line.strip()
        if not s or not s.startswith("{"):
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                events.append(obj)
        except ValueError:
            continue
    return events


def extract_safe_cmd_program(cmd_text: str) -> str:
    """Return a known benign tool name ONLY when cleanly parsed from the command head."""
    raw = str(cmd_text or "").strip()
    if not raw or any(ch in raw for ch in ("\n", "\r")):
        return ""
    try:
        tokens = shlex.split(raw, posix=True)
    except ValueError:
        return ""
    if not tokens:
        return ""
    first = tokens[0].strip()
    if not first or "=" in first or first.startswith("-"):
        return ""
    base = first.replace("\\", "/").rsplit("/", 1)[-1]
    base_no_ext = re.sub(r"(?i)\.(?:exe|cmd|bat|ps1)$", "", base).casefold()
    if base_no_ext in _KNOWN_SAFE_CMD_PROGS:
        return base_no_ext
    return ""


def compact_activity_text(raw: str, workspace: Path | None = None, max_chars: int = 88) -> str:
    txt = str(raw or "")
    txt = _AUTH_HEADER_RE.sub(r"\1[SECRET_REDACTED]", txt)
    txt = _HYPHEN_SECRET_HEADER_RE.sub(r"\1[SECRET_REDACTED]", txt)
    txt = _CLI_SECRET_FLAG_RE.sub(r"\1[SECRET_REDACTED]", txt)
    txt = redact_secrets_only(txt)
    if workspace is not None:
        ws_str = str(workspace).replace("\\", "/").rstrip("/")
        txt_norm = txt.replace("\\", "/")
        if ws_str:
            ws_re = re.compile(re.escape(ws_str) + r"(?:/+|(?=$|[\s'\"`,;)\]}]))", re.IGNORECASE)
            txt = ws_re.sub("", txt_norm)
    txt = re.sub(r"[\r\n\t\x00-\x1f]+", " ", txt).strip()
    txt = re.sub(r"\s{2,}", " ", txt)
    if len(txt) <= max_chars:
        return txt
    return txt[: max(0, max_chars - 3)].rstrip() + "..."


def classify_tool_activity(tool_name: str, args_obj: Any, workspace: Path | None = None) -> tuple[str, str]:
    name = str(tool_name or "").strip()
    target = ""
    if isinstance(args_obj, str):
        raw_s = args_obj.strip()
        if raw_s.startswith("{"):
            try:
                parsed = json.loads(raw_s)
                args_obj = parsed if isinstance(parsed, dict) else None
            except ValueError:
                args_obj = None
    if isinstance(args_obj, dict):
        for key in (
            "file_path", "filePath", "path", "Path", "target_file", "TargetFile",
            "command", "CommandLine", "cmd", "query", "pattern", "SearchPath",
        ):
            val = args_obj.get(key)
            if isinstance(val, str) and val.strip():
                target = val.strip()
                break
    elif isinstance(args_obj, str) and args_obj.strip():
        target = args_obj.strip()

    if _CMD_TOOL_RE.search(name):
        prog = extract_safe_cmd_program(target)
        if _TEST_CMD_RE.search(target):
            return "testing", f"验测 ({prog})" if prog else "运行验收测试"
        return "running_cmd", f"执行命令 ({prog})" if prog else f"执行命令 ({name[:20]})"
    short_target = compact_activity_text(target, workspace, max_chars=64) if target else ""
    if _EDIT_TOOL_RE.search(name):
        return "editing", compact_activity_text(f"修改 {short_target}" if short_target else f"修改代码 ({name[:20]})", workspace)
    if _READ_TOOL_RE.search(name):
        return "reading", compact_activity_text(f"读取 {short_target}" if short_target else f"检索代码 ({name[:20]})", workspace)
    return "running_cmd", compact_activity_text(f"调用工具 {name[:24]}" if name else "调用工具", workspace)


def build_base_child_env() -> dict[str, str]:
    env = dict(os.environ)
    for drop in _DROP_ENV_KEYS:
        env.pop(drop, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["LANG"] = "C.UTF-8"
    env["LC_ALL"] = "C.UTF-8"
    env["NO_COLOR"] = "1"
    env["FORCE_COLOR"] = "0"
    env["TERM"] = "dumb"
    existing_opts = env.get("PYTEST_ADDOPTS", "").strip()
    if "-p no:xonsh" not in existing_opts:
        env["PYTEST_ADDOPTS"] = f"{existing_opts} -p no:xonsh".strip()
    return env


def _sanitized_search_path() -> str:
    raw = os.environ.get("PATH") or ""
    parts: list[str] = []
    for seg in raw.split(os.pathsep):
        s = seg.strip()
        if not s or s in (".", "./", ".\\"):
            continue
        if s.startswith("\\\\") or s.startswith("//"):
            continue
        parts.append(s)
    return os.pathsep.join(parts)


def safe_exe_basename(exe_hint: str) -> str:
    txt = str(exe_hint or "").strip()
    if not txt:
        return "<configured>"
    return Path(txt).name or "<configured>"


def _is_unc_path(raw: str) -> bool:
    return raw.startswith("\\\\") or raw.startswith("//")


def _is_safe_regular_file(p: Path) -> bool:
    try:
        if not p.is_absolute() or _is_unc_path(str(p)):
            return False
        if p.is_symlink():
            return False
        return p.is_file()
    except OSError:
        return False


def resolve_executable(exe_hint: str, *, fallback_names: tuple[str, ...] = ()) -> str:
    """Resolve an explicit absolute executable path or PATH binary name safely (no CWD/UNC hijack)."""
    hint = str(exe_hint or "").strip()
    clean_path = _sanitized_search_path()
    if hint:
        if _is_unc_path(hint) or "\x00" in hint:
            return ""
        has_sep = ("/" in hint) or ("\\" in hint) or (os.name == "nt" and len(hint) >= 2 and hint[1] == ":")
        if has_sep:
            expanded = Path(os.path.expandvars(hint)).expanduser()
            if _is_safe_regular_file(expanded):
                return str(expanded)
            return ""
        found = shutil.which(hint, path=clean_path) if clean_path else None
        if found:
            fp = Path(found)
            if fp.is_absolute() and not _is_unc_path(found) and fp.is_file():
                return str(fp)
        return ""
    for name in fallback_names:
        if not name or _is_unc_path(name) or "/" in name or "\\" in name:
            continue
        found = shutil.which(name, path=clean_path) if clean_path else None
        if found:
            fp = Path(found)
            if fp.is_absolute() and not _is_unc_path(found) and fp.is_file():
                return str(fp)
    return ""


def resolve_npm_cmd_node_entry(
    cmd_path: str,
    rel_js_candidates: tuple[str, ...],
) -> tuple[str, str]:
    """On Windows, unwrap an npm `.cmd`/`.bat` shim directly to `(node_exe, entry_js)` for CreateProcessW."""
    p = Path(cmd_path)
    if p.suffix.lower() not in (".cmd", ".bat"):
        return cmd_path, ""
    if os.name != "nt":
        return cmd_path, ""
    parent = p.parent
    entry_js = ""
    for rel in rel_js_candidates:
        cand = parent / rel
        if _is_safe_regular_file(cand):
            entry_js = str(cand)
            break
    if not entry_js:
        return "", ""
    sibling_node = parent / "node.exe"
    node_exe = str(sibling_node) if _is_safe_regular_file(sibling_node) else resolve_executable("node.exe")
    if not node_exe:
        return "", ""
    return node_exe, entry_js


_RESERVED_TRUST_EXTRA_KEYS = frozenset((
    "sha256",
    "pinned_sha256",
    "pin_sha256",
    "pin",
    "publisher",
    "verified",
    "trust_mode",
    "attested",
))


def sanitize_user_extra(extra: dict[str, Any] | None) -> dict[str, str]:
    """Strip reserved trust/pin metadata keys from user-supplied `hosts.json` extra dicts."""
    if not isinstance(extra, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in extra.items():
        ks = str(k or "").strip()
        if not ks or ks.lower() in _RESERVED_TRUST_EXTRA_KEYS:
            continue
        out[ks] = str(v)
    return out


class CliAdapter:
    """Abstract base class for every built-in or user-declared Team Up CLI adapter."""

    role: str = ""
    label: str = ""
    badge: str = "?"
    builtin: bool = True
    enabled: bool = True
    capabilities: AdapterCapabilities = AdapterCapabilities()
    default_model: str = ""
    default_effort: str = ""
    supported_models: tuple[str, ...] = ()
    supported_efforts: tuple[str, ...] = ()

    def __init__(
        self,
        *,
        exe_override: str = "",
        label_override: str = "",
        badge_override: str = "",
        enabled: bool = True,
        priority_override: int | None = None,
        default_model: str = "",
        default_effort: str = "",
        supported_models: tuple[str, ...] | None = None,
        supported_efforts: tuple[str, ...] | None = None,
        extra_override: dict[str, str] | None = None,
        lead_override: bool | None = None,
    ) -> None:
        self.exe_override = str(exe_override or "").strip()
        if label_override:
            self.label = str(label_override).strip()[:40]
        if badge_override:
            self.badge = str(badge_override).strip()[:2].upper()
        self.enabled = bool(enabled)
        self.extra_override = sanitize_user_extra(extra_override)
        if default_model:
            self.default_model = str(default_model).strip()
        if default_effort:
            self.default_effort = str(default_effort).strip()
        if supported_models is not None:
            self.supported_models = tuple(
                str(m).strip() for m in supported_models if isinstance(m, str) and m.strip()
            )
        if supported_efforts is not None:
            self.supported_efforts = tuple(
                str(e).strip() for e in supported_efforts if isinstance(e, str) and e.strip()
            )
        caps = self.capabilities
        if priority_override is not None or lead_override is not None:
            caps = AdapterCapabilities(
                # Security invariant: hosts.json can only disable lead, NEVER elevate non-lead adapters
                lead=(caps.lead and bool(lead_override)) if lead_override is not None else caps.lead,
                worker=caps.worker,
                # Security invariant: hosts.json can NEVER elevate readonly_advisor!
                readonly_advisor=caps.readonly_advisor,
                streaming_discuss=caps.streaming_discuss,
                resume_session=caps.resume_session,
                model_override=caps.model_override,
                effort_override=caps.effort_override,
                output_limit_bytes=caps.output_limit_bytes,
                stall_timeout_sec=caps.stall_timeout_sec,
                use_default_desktop=caps.use_default_desktop,
                ignore_stderr_activity=caps.ignore_stderr_activity,
                stateful_stream=caps.stateful_stream,
                priority_rank=int(priority_override) if priority_override is not None else caps.priority_rank,
            )
            self.capabilities = caps

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        """Return `(exe_path, extra_dict, missing_reason)`."""
        return "", {}, f"未检测到 {self.role} CLI"

    def discover(self) -> HostCliInfo:
        if not self.enabled:
            return HostCliInfo(
                role=self.role,
                configured=False,
                exe="",
                status="disabled",
                reason="已在配置中禁用",
            )
        exe, extra, missing_reason = self.discover_exe()
        safe_extra = dict(extra)
        if self.exe_override:
            for rk in _RESERVED_TRUST_EXTRA_KEYS:
                safe_extra.pop(rk, None)
        merged_extra = {**safe_extra, **sanitize_user_extra(self.extra_override)}
        if not exe:
            return HostCliInfo(
                role=self.role,
                configured=False,
                exe="",
                status="missing",
                reason=missing_reason or f"未检测到 {self.label or self.role} CLI",
                extra=merged_extra,
            )
        return HostCliInfo(
            role=self.role,
            configured=True,
            exe=exe,
            status="ready",
            reason="",
            extra=merged_extra,
        )

    def build_env(
        self,
        base_env: dict[str, str],
        *,
        effort: str | None = None,
        cli_info: HostCliInfo | None = None,
    ) -> dict[str, str]:
        return dict(base_env)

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
    ) -> list[str]:
        raise NotImplementedError(f"{self.__class__.__name__}.build_argv not implemented")

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        return False

    def new_stream_state(self) -> Any:
        return None

    def advance_stream_state(
        self,
        state: Any,
        event: dict[str, Any],
        *,
        provisional: bool = False,
    ) -> tuple[bool, bool, bool]:
        """Advance per-adapter stream state for early-stop & waiting-bg detection.

        Returns `(is_terminal, revoke_early_done, waiting_bg)`:
        - `is_terminal`: True when this event confirms clean completion for early-stop arming.
        - `revoke_early_done`: True when new activity/error revokes any previously armed early-stop.
        - `waiting_bg`: True while the agent explicitly reported waiting on background work.
        """
        return self.is_terminal_event(event), False, False

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        """Return `(completed_event_seen, session_id, actual_model, summary)`."""
        return False, "", "", ""

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        return None

    def health_check(self, cli: HostCliInfo) -> dict[str, Any]:
        ok = bool(cli.configured and cli.exe and cli.status == "ready")
        return {
            "role": self.role,
            "ok": ok,
            "configured": bool(cli.configured),
            "status": cli.status,
            "reason": cli.reason,
            "exeBasename": Path(cli.exe).name if cli.exe else "",
        }

    def to_metadata(self, cli: HostCliInfo | None = None) -> dict[str, Any]:
        info = cli or self.discover()
        return {
            "id": self.role,
            "label": self.label or self.role,
            "badge": self.badge or self.role[:1].upper(),
            "builtin": self.builtin,
            "enabled": self.enabled,
            "configured": bool(info.configured),
            "status": info.status,
            "reason": info.reason,
            "version": info.version,
            "exeBasename": Path(info.exe).name if info.exe else "",
            "capabilities": self.capabilities.to_dict(),
            "defaultModel": self.default_model,
            "defaultEffort": self.default_effort,
            "supportedModels": list(self.supported_models),
            "supportedEfforts": list(self.supported_efforts),
            "priorityRank": self.capabilities.priority_rank,
        }
