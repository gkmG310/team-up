"""Declarative user-defined CLI adapter loaded safely from `~/.teamup/hosts.json`."""
from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any

from .base import (
    AdapterCapabilities,
    CliAdapter,
    HostCliInfo,
    classify_tool_activity,
    is_valid_role_id,
    parse_jsonl_events,
    resolve_executable,
    safe_exe_basename,
)

_PLACEHOLDER_RE = re.compile(r"\{(prompt|workspace|model|effort|resume_session_id|timeout_seconds)\}")

_FORBIDDEN_CUSTOM_ENV_KEYS = frozenset((
    "PATH",
    "PATHEXT",
    "COMSPEC",
    "SYSTEMROOT",
    "WINDIR",
    "PSMODULEPATH",
    "BASH_ENV",
    "ENV",
    "IFS",
    "ZDOTDIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "PYTEST_ADDOPTS",
))

_FORBIDDEN_CUSTOM_ENV_PREFIXES = (
    "GIT_",
    "LD_",
    "DYLD_",
    "PYTHON",
    "NODE_",
    "ELECTRON_",
    "TEAMUP_",
    "DOTNET_",
    "COR_",
    "CORECLR_",
    "RUBY",
    "PERL5",
    "JAVA_",
    "_JAVA_",
)


def _is_forbidden_custom_env_key(key: str) -> bool:
    up = key.upper()
    if up in _FORBIDDEN_CUSTOM_ENV_KEYS:
        return True
    return any(up.startswith(pref) for pref in _FORBIDDEN_CUSTOM_ENV_PREFIXES)


def _sanitize_resume_sid(raw: str) -> str:
    s = str(raw or "").strip()
    if not s or s.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return ""
    return s[:160]


def _substitute_template(template: str, values: dict[str, str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda m: values.get(m.group(1), ""), template)


class DeclarativeCliAdapter(CliAdapter):
    """Zero-code custom CLI adapter defined in `~/.teamup/hosts.json`.

    Security guarantees:
    - Always list-based argv (NEVER `shell=True`, NEVER `str.format` attribute traversal).
    - Forbidden loader/path env vars cannot be overridden by declarative config.
    - `readonly_advisor` is ALWAYS `False` (handle-bound Authenticode contract stays strictly codex/antigravity).
    """

    builtin = False

    def __init__(
        self,
        role: str,
        *,
        exe: str,
        args: list[str],
        label: str = "",
        badge: str = "",
        enabled: bool = True,
        model_args: list[str] | None = None,
        effort_args: list[str] | None = None,
        resume_args: list[str] | None = None,
        env: dict[str, str] | None = None,
        output_format: str = "jsonl",
        priority_rank: int = 60,
        default_model: str = "",
        default_effort: str = "",
        supported_models: tuple[str, ...] = (),
        supported_efforts: tuple[str, ...] = (),
        lead: bool = False,
        exe_override: str = "",
    ) -> None:
        norm_role = str(role or "").strip().lower()
        if not is_valid_role_id(norm_role):
            raise ValueError(f"invalid_custom_role_id: {role}")
        if not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args):
            raise ValueError(f"custom_adapter_args_invalid: {norm_role}")
        out_fmt = str(output_format or "jsonl").strip().lower()
        if out_fmt not in ("jsonl", "plain"):
            raise ValueError(f"custom_adapter_output_format_invalid: {out_fmt}")

        self.role = norm_role
        self.label = str(label or norm_role).strip()[:40]
        self.badge = str(badge or norm_role[:2]).strip()[:2].upper()
        self.configured_exe = str(exe_override or exe or "").strip()
        self._args_tpl = list(args)
        self._model_args_tpl = [a for a in (model_args or []) if isinstance(a, str)]
        self._effort_args_tpl = [a for a in (effort_args or []) if isinstance(a, str)]
        self._resume_args_tpl = [a for a in (resume_args or []) if isinstance(a, str)]
        self._output_format = out_fmt
        self._custom_env: dict[str, str] = {}
        for k, v in (env or {}).items():
            ks = str(k or "").strip()
            if not ks or _is_forbidden_custom_env_key(ks):
                continue
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", ks):
                continue
            vs = str(v)
            if "\x00" in vs or "\r" in vs or "\n" in vs:
                continue
            self._custom_env[ks] = vs

        self.capabilities = AdapterCapabilities(
            lead=False,  # Hard invariant: lead controller uses handle-bound lead_router.CONTROLLERS
            worker=True,
            readonly_advisor=False,  # Hard invariant: custom adapters never enter handle-bound advisor/review pool
            streaming_discuss=False,
            resume_session=bool(self._resume_args_tpl),
            model_override=bool(self._model_args_tpl),
            effort_override=bool(self._effort_args_tpl),
            output_limit_bytes=16 * 1024 * 1024,
            priority_rank=int(priority_rank),
        )
        super().__init__(
            exe_override=self.configured_exe,
            label_override=self.label,
            badge_override=self.badge,
            enabled=enabled,
            default_model=default_model,
            default_effort=default_effort,
            supported_models=supported_models,
            supported_efforts=supported_efforts,
        )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        exe = resolve_executable(self.configured_exe)
        if not exe:
            return "", {}, f"自定义端 {self.role} 未找到可执行文件: {safe_exe_basename(self.configured_exe)}"
        if os.name == "nt" and Path(exe).suffix.lower() in (".cmd", ".bat"):
            return "", {}, f"自定义端 {self.role} 在 Windows 上不能直接执行 .cmd/.bat，请指向可执行文件或 node + js 入口"
        return exe, {"output_format": self._output_format}, ""

    def build_env(
        self,
        base_env: dict[str, str],
        *,
        effort: str | None = None,
        cli_info: HostCliInfo | None = None,
    ) -> dict[str, str]:
        env = dict(base_env)
        for k, v in self._custom_env.items():
            if _is_forbidden_custom_env_key(k):
                continue
            if os.name == "nt":
                k_up = k.upper()
                for existing_k in [ek for ek in env if ek.upper() == k_up]:
                    env.pop(existing_k, None)
            env[k] = v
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
        safe_sid = _sanitize_resume_sid(resume_session_id)
        vals = {
            "prompt": prompt,
            "workspace": str(workspace),
            "model": str(model or ""),
            "effort": str(effort or ""),
            "resume_session_id": safe_sid,
            "timeout_seconds": str(int(timeout_seconds)),
        }
        opt_args: list[str] = []
        if model and self._model_args_tpl:
            opt_args.extend(_substitute_template(tok, vals) for tok in self._model_args_tpl)
        if effort and self._effort_args_tpl:
            opt_args.extend(_substitute_template(tok, vals) for tok in self._effort_args_tpl)
        if safe_sid and self._resume_args_tpl:
            opt_args.extend(_substitute_template(tok, vals) for tok in self._resume_args_tpl)
        base_args = [_substitute_template(tok, vals) for tok in self._args_tpl]
        if opt_args:
            # 1) If args contain a literal `--` option-terminator delimiter, insert optional flags BEFORE `--`.
            if "--" in self._args_tpl:
                delim_idx = self._args_tpl.index("--")
                return [cli.exe, *base_args[:delim_idx], *opt_args, *base_args[delim_idx:]]
            # 2) Otherwise place optional flags right before a trailing *positional* `{prompt}` token;
            # if `{prompt}` is the value of a preceding flag (e.g. `["run", "--prompt", "{prompt}"]`),
            # keep flag/value adjacency intact by appending optional flags after `base_args`.
            is_trailing_positional_prompt = (
                bool(self._args_tpl)
                and self._args_tpl[-1] == "{prompt}"
                and (len(self._args_tpl) == 1 or not self._args_tpl[-2].startswith("-"))
            )
            if is_trailing_positional_prompt:
                return [cli.exe, *base_args[:-1], *opt_args, base_args[-1]]
        return [cli.exe, *base_args, *opt_args]

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        if self._output_format != "jsonl":
            return False
        t = str(event.get("type") or event.get("event") or "").lower()
        return t in ("result", "final", "turn.completed", "message.completed")

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        if self._output_format == "plain":
            txt = raw_stdout.decode("utf-8", errors="replace").strip()
            return bool(txt), "", "", txt
        events = parse_jsonl_events(raw_stdout)
        sid = ""
        model = ""
        summary = ""
        completed = False
        saw_error = False
        for ev in events:
            t = str(ev.get("type") or ev.get("event") or "").lower()
            st = str(ev.get("status") or "").lower()
            ev_sid = str(ev.get("session_id") or ev.get("sessionId") or ev.get("thread_id") or ev.get("conversation_id") or "")
            if ev_sid:
                sid = ev_sid
            ev_mod = str(ev.get("actualModel") or ev.get("model") or "")
            if ev_mod:
                model = ev_mod
            if t in ("error", "turn.failed") or st in ("failed", "error") or ev.get("is_error") is True:
                saw_error = True
                completed = False
                continue
            if t in ("result", "final", "turn.completed", "message.completed") or st in ("success", "completed"):
                saw_error = False
                completed = True
                res = ev.get("result") if isinstance(ev.get("result"), dict) else ev
                summary = str(res.get("response") or res.get("result") or res.get("text") or res.get("summary") or res.get("message") or summary)
                if isinstance(res, dict):
                    res_sid = str(res.get("session_id") or res.get("sessionId") or res.get("conversation_id") or "")
                    if res_sid:
                        sid = res_sid
                    res_mod = str(res.get("actualModel") or res.get("model") or "")
                    if res_mod:
                        model = res_mod
        if saw_error:
            completed = False
        return completed, sid, model, summary

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        if self._output_format != "jsonl":
            return None
        ev_type = str(event.get("type") or event.get("event") or "").strip().lower()
        if ev_type in ("tool_call", "tool_use", "function_call"):
            tname = str(event.get("name") or event.get("tool") or event.get("tool_name") or "tool")
            phase, action = classify_tool_activity(tname, event.get("input") or event.get("arguments"), workspace)
            return phase, action, 1
        if ev_type in ("thinking", "reasoning", "thought"):
            return "thinking", "分析任务中", 0
        if ev_type in ("message", "text", "assistant"):
            return "responding", "整理输出摘要", 0
        return None
