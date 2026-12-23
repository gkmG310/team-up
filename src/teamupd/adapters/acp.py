"""Generic ACP (Agent Client Protocol) headless CLI adapter using stdlib JSON-RPC 2.0."""
from __future__ import annotations

import json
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
    resolve_executable,
    safe_exe_basename,
    sanitize_user_extra,
)
from .custom import _is_forbidden_custom_env_key

ACP_PROTOCOL_VERSION = 1

_DEFAULT_ACP_ARGS: tuple[str, ...] = ("--acp",)


def build_acp_initialize_request(
    req_id: int = 1,
    client_name: str = "team-up",
) -> dict[str, Any]:
    """Build a standard JSON-RPC 2.0 ACP `initialize` request."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "initialize",
        "params": {
            "protocolVersion": ACP_PROTOCOL_VERSION,
            "clientInfo": {
                "name": str(client_name or "team-up"),
                "version": "1.0.0",
            },
            "clientCapabilities": {},
        },
    }


def build_acp_session_new_request(
    req_id: int = 2,
    cwd: str = "",
) -> dict[str, Any]:
    """Build a standard JSON-RPC 2.0 ACP `session/new` request."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "session/new",
        "params": {
            "cwd": str(cwd or ""),
            "mcpServers": [],
        },
    }


def build_acp_prompt_request(
    req_id: int = 3,
    session_id: str = "",
    prompt: str = "",
) -> dict[str, Any]:
    """Build a standard JSON-RPC 2.0 ACP `session/prompt` request."""
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "session/prompt",
        "params": {
            "sessionId": str(session_id or ""),
            "prompt": [{"type": "text", "text": str(prompt or "")}],
        },
    }


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        if isinstance(content.get("text"), str):
            return content["text"]
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def _normalize_acp_object(obj: Any) -> dict[str, Any] | None:
    """Normalize a decoded JSON-RPC 2.0 ACP frame dict into an internal ACP event dict."""
    if not isinstance(obj, dict):
        return None
    if "jsonrpc" in obj and obj.get("jsonrpc") != "2.0":
        return None

    method = obj.get("method")
    if method == "session/update":
        params = obj.get("params")
        if not isinstance(params, dict):
            return None
        session_id = str(params.get("sessionId") or params.get("session_id") or "")
        update = params.get("update")
        if not isinstance(update, dict):
            return None
        update_type = str(update.get("sessionUpdate") or update.get("type") or "").strip()
        if not update_type:
            return None

        if update_type == "agent_message_chunk":
            text = _extract_content_text(update.get("content"))
            if not text and isinstance(update.get("text"), str):
                text = update["text"]
            return {
                "protocol": "acp",
                "type": "agent_message_chunk",
                "session_id": session_id,
                "text": text,
                "raw": obj,
            }

        if update_type in ("tool_call", "tool_call_update"):
            tool_call_id = str(update.get("toolCallId") or update.get("id") or "")
            title = str(update.get("title") or "")
            name = str(update.get("name") or title or update.get("kind") or "tool")
            kind = str(update.get("kind") or "")
            status = str(update.get("status") or "")
            tool_input = (
                update.get("rawInput")
                if "rawInput" in update
                else (update.get("input") if "input" in update else update.get("arguments"))
            )
            ev: dict[str, Any] = {
                "protocol": "acp",
                "type": update_type,
                "session_id": session_id,
                "tool_call_id": tool_call_id,
                "name": name,
                "title": title,
                "kind": kind,
                "status": status,
                "input": tool_input,
                "raw": obj,
            }
            if update_type == "tool_call_update":
                tool_output = (
                    update.get("rawOutput")
                    if "rawOutput" in update
                    else (update.get("output") if "output" in update else update.get("content"))
                )
                ev["output"] = tool_output
            return ev

        if update_type == "plan":
            raw_entries = update.get("entries")
            entries = list(raw_entries) if isinstance(raw_entries, list) else []
            return {
                "protocol": "acp",
                "type": "plan",
                "session_id": session_id,
                "entries": entries,
                "raw": obj,
            }

        return {
            "protocol": "acp",
            "type": update_type,
            "session_id": session_id,
            "update": update,
            "raw": obj,
        }

    if "error" in obj and isinstance(obj.get("error"), dict):
        err = obj["error"]
        return {
            "protocol": "acp",
            "type": "error",
            "id": obj.get("id"),
            "is_error": True,
            "code": err.get("code"),
            "message": str(err.get("message") or ""),
            "data": err.get("data"),
            "raw": obj,
        }

    if "result" in obj and isinstance(obj.get("result"), dict):
        res = obj["result"]
        stop_reason = str(res.get("stopReason") or res.get("stop_reason") or "")
        usage = res.get("usage") if isinstance(res.get("usage"), dict) else None
        session_id = str(res.get("sessionId") or res.get("session_id") or "")
        model = str(res.get("model") or res.get("actualModel") or "")
        return {
            "protocol": "acp",
            "type": "result",
            "id": obj.get("id"),
            "session_id": session_id,
            "stop_reason": stop_reason,
            "stopReason": stop_reason,
            "usage": usage,
            "model": model,
            "result": res,
            "raw": obj,
        }

    return None


def parse_acp_stream_line(line: str) -> dict[str, Any] | None:
    """Parse one JSON-RPC 2.0 NDJSON line from an ACP agent into a normalized event dict.

    Recognizes:
    - `session/update` notifications (`agent_message_chunk`, `tool_call`, `tool_call_update`, `plan`)
    - `result` responses (including `stopReason` and `usage`)
    - `error` responses

    Returns `None` safely for empty, malformed, non-JSON, or unrecognized lines.
    """
    if not isinstance(line, str):
        return None
    s = line.strip()
    if not s or not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
    except ValueError:
        return None
    return _normalize_acp_object(obj)


def _sanitize_option_value(raw: str | None) -> str:
    s = str(raw or "").strip()
    if not s or s.startswith("-") or any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        return ""
    return s


class AcpCliAdapter(CliAdapter):
    """Generic ACP (Agent Client Protocol) headless CLI adapter.

    Security guarantees:
    - Always list-based argv (NEVER shell joining).
    - Option values (`--model`, `--effort`) reject leading `-` / control chars and respect `--` delimiter.
    - User-supplied `extra` is filtered via `sanitize_user_extra` (never elevates trust/pin keys).
    - `lead` and `readonly_advisor` remain strictly `False`.
    """

    builtin = False
    protocol = "acp"

    def __init__(
        self,
        role: str,
        *,
        exe: str,
        args: list[str] | tuple[str, ...] | None = None,
        label: str = "",
        badge: str = "",
        enabled: bool = True,
        supported_models: tuple[str, ...] | list[str] = (),
        default_model: str = "",
        supported_efforts: tuple[str, ...] | list[str] = (),
        default_effort: str = "",
        extra: dict[str, Any] | None = None,
        env: dict[str, str] | None = None,
        priority_rank: int = 60,
        exe_override: str = "",
    ) -> None:
        norm_role = str(role or "").strip().lower()
        if not is_valid_role_id(norm_role):
            raise ValueError(f"invalid_acp_role_id: {role}")
        if args is None:
            norm_args = list(_DEFAULT_ACP_ARGS)
        else:
            if (
                not isinstance(args, (list, tuple))
                or not args
                or not all(isinstance(a, str) and "\x00" not in a for a in args)
            ):
                raise ValueError(f"acp_adapter_args_invalid: {norm_role}")
            norm_args = list(args)

        self.role = norm_role
        self.label = str(label or norm_role).strip()[:40]
        self.badge = str(badge or norm_role[:2]).strip()[:2].upper()
        self.configured_exe = str(exe_override or exe or "").strip()
        self._args = norm_args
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

        sanitized_extra = sanitize_user_extra(extra)
        self.capabilities = AdapterCapabilities(
            lead=False,
            worker=False,
            readonly_advisor=False,
            streaming_discuss=False,
            resume_session=True,
            model_override=True,
            effort_override=True,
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
            supported_models=tuple(supported_models),
            supported_efforts=tuple(supported_efforts),
            extra_override=sanitized_extra,
        )

    def discover_exe(self) -> tuple[str, dict[str, str], str]:
        exe = resolve_executable(self.configured_exe)
        if not exe:
            return (
                "",
                {"protocol": "acp"},
                f"ACP 端 {self.role} 未找到可执行文件: {safe_exe_basename(self.configured_exe)}",
            )
        if os.name == "nt" and Path(exe).suffix.lower() in (".cmd", ".bat"):
            return (
                "",
                {"protocol": "acp"},
                f"ACP 端 {self.role} 在 Windows 上不能直接执行 .cmd/.bat，请指向可执行文件或 node + js 入口",
            )
        return exe, {"protocol": "acp", "acp_protocol_version": str(ACP_PROTOCOL_VERSION)}, ""

    def build_env(
        self,
        base_env: dict[str, str],
        *,
        effort: str | None = None,
        cli_info: HostCliInfo | None = None,
    ) -> dict[str, str]:
        env = super().build_env(base_env, effort=effort, cli_info=cli_info)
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
        prefix = [cli.exe]

        opt_args: list[str] = []
        safe_model = _sanitize_option_value(model)
        if safe_model:
            opt_args.extend(["--model", safe_model])
        safe_effort = _sanitize_option_value(effort)
        if safe_effort:
            opt_args.extend(["--effort", safe_effort])

        if opt_args and "--" in self._args:
            delim_idx = self._args.index("--")
            return [*prefix, *self._args[:delim_idx], *opt_args, *self._args[delim_idx:]]
        return [*prefix, *self._args, *opt_args]

    @staticmethod
    def _normalize_acp_event(obj: Any) -> dict[str, Any] | None:
        if not isinstance(obj, dict):
            return None
        if obj.get("protocol") == "acp" and obj.get("type"):
            return obj
        if (
            "jsonrpc" in obj
            or obj.get("method") == "session/update"
            or ("result" in obj and "type" not in obj)
            or ("error" in obj and "type" not in obj)
        ):
            return _normalize_acp_object(obj)
        return obj

    def parse_stream_line(self, line: str) -> dict[str, Any] | None:
        return parse_acp_stream_line(line)

    def is_terminal_event(self, event: dict[str, Any]) -> bool:
        norm = self._normalize_acp_event(event)
        if not isinstance(norm, dict):
            return False
        ev_type = str(norm.get("type") or "").strip().lower()
        if ev_type == "error":
            return True
        if ev_type != "result":
            return False
        stop_reason = str(norm.get("stop_reason") or norm.get("stopReason") or "").strip()
        if stop_reason:
            return True
        res = norm.get("result")
        if isinstance(res, dict):
            res_stop = str(res.get("stopReason") or res.get("stop_reason") or "").strip()
            if res_stop:
                return True
        return False

    def parse_output(self, raw_stdout: bytes) -> tuple[bool, str, str, str]:
        text = raw_stdout.decode("utf-8", errors="replace")
        sid = ""
        model = ""
        chunks: list[str] = []
        summary = ""
        completed = False
        saw_error = False

        for line in text.split("\n"):
            ev = self.parse_stream_line(line)
            if ev is None:
                continue
            ev_sid = str(ev.get("session_id") or "")
            if ev_sid:
                sid = ev_sid
            ev_mod = str(ev.get("model") or "")
            if ev_mod:
                model = ev_mod

            ev_type = ev.get("type")
            if ev_type == "agent_message_chunk":
                chunk_text = ev.get("text")
                if isinstance(chunk_text, str) and chunk_text:
                    chunks.append(chunk_text)
            elif ev_type == "error":
                saw_error = True
                completed = False
            elif ev_type == "result" and self.is_terminal_event(ev):
                stop_reason = str(ev.get("stop_reason") or ev.get("stopReason") or "").strip().lower()
                if stop_reason in ("error", "failed", "cancelled", "canceled"):
                    saw_error = True
                    completed = False
                else:
                    saw_error = False
                    completed = True
                    res = ev.get("result") if isinstance(ev.get("result"), dict) else {}
                    res_text = str(
                        res.get("text")
                        or res.get("summary")
                        or res.get("response")
                        or ""
                    )
                    summary = res_text or "".join(chunks)

        if saw_error:
            completed = False
        elif completed and not summary and chunks:
            summary = "".join(chunks)
        return completed, sid, model, summary

    def extract_live_activity(
        self,
        event: dict[str, Any],
        workspace: Path | None = None,
    ) -> tuple[str, str, int] | None:
        norm = self._normalize_acp_event(event)
        if not isinstance(norm, dict):
            return None
        ev_type = str(norm.get("type") or "").strip().lower()
        if ev_type in ("tool_call", "tool_call_update"):
            tname = str(norm.get("name") or norm.get("title") or norm.get("kind") or "tool")
            phase, action = classify_tool_activity(tname, norm.get("input"), workspace)
            return phase, action, 1 if ev_type == "tool_call" else 0
        if ev_type == "plan":
            return "thinking", "规划执行步骤", 0
        if ev_type == "agent_message_chunk":
            return "responding", "输出回复中", 0
        return None

    def to_metadata(self, cli: HostCliInfo | None = None) -> dict[str, Any]:
        meta = super().to_metadata(cli)
        meta["protocol"] = self.protocol
        meta["acpTransport"] = "protocol_preview"
        if isinstance(meta.get("capabilities"), dict):
            meta["capabilities"]["protocol"] = self.protocol
            meta["capabilities"]["acpTransport"] = "protocol_preview"
        return meta
