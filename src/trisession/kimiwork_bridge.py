"""Kimi Work Desktop hook and stdio adapters for the isolated pilot."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys

from .kimiwork_intents import (
    WRITE_TOOLS, IntentError, _arguments, _unique_json, receipt_bytes, shared_receipt_stub,
)
from .mcp_server import TOOLS, serve_stdio
from .approval import MESSAGE_TOOLS


PLUGIN_NAME = "teamup-kw"
SERVER_NAME = "tasks"
KIMI_CODE_PLUGIN_NAME = "tu-kc-r9"
RECEIPT_TOOL = "trisession_get_intent_result"
INBOX_TOOL = "trisession_read_inbox"
VERIFY_TOOL = "trisession_list_tasks"
PIPE_OPS = {
    ("PreToolUse", RECEIPT_TOOL): "kimiwork_receipt",
    ("PreToolUse", INBOX_TOOL): "kimiwork_inbox",
    ("PreToolUse", VERIFY_TOOL): "kimiwork_verify_binding",
    ("PreToolUse", "write"): "kimiwork_pre",
    ("PostToolUse", "write"): "kimiwork_post",
    ("PostToolUseFailure", "write"): "kimiwork_failure",
}
FALLBACK = {"status": "rejected", "reason_code": "kimiwork_coordinator_unavailable"}
TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS if tool["name"] in WRITE_TOOLS}
RECEIPT_SPEC = {
    "name": RECEIPT_TOOL,
    "description": "在原会话读回审批结果。若宿主返回带 JSON 的工具错误，请按 JSON 状态处理。",
    "inputSchema": {
        "type": "object", "required": ["intent_id"], "additionalProperties": False,
        "properties": {"intent_id": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
                       "wait_ms": {"type": "integer", "const": 0}},
    },
}


def qualified_name(name: str, *, market: str | None = None) -> str:
    # Match the pinned desktop's plugin namespace, sanitization and signed 32-bit hash.
    publisher = f"{PLUGIN_NAME}_{market}" if market else PLUGIN_NAME
    raw = f"mcp__plugin-{publisher}_{SERVER_NAME}__{re.sub(r'_+', '_', name)}"
    if len(raw) <= 64:
        return raw
    value = 2166136261
    for char in raw:
        value = ((value ^ ord(char)) * 16777619) & 0xffffffff
    if value >= 2**31:
        value -= 2**32
    suffix = format(value, "x").rjust(8, "0")
    return f"{raw[:63 - len(suffix)]}_{suffix}"


def hook_tools(market: str | None, *, host: str = "kimiwork", shared: bool = False) -> dict[str, str]:
    enabled = WRITE_TOOLS | MESSAGE_TOOLS | {INBOX_TOOL, VERIFY_TOOL} if shared else WRITE_TOOLS
    if host == "kimicode":
        return {f"mcp__plugin-{KIMI_CODE_PLUGIN_NAME}_{SERVER_NAME}__{name}": name
                for name in (*sorted(enabled), RECEIPT_TOOL)}
    return {qualified_name(name, market=market): name for name in (*sorted(enabled), RECEIPT_TOOL)}


HOOK_TOOLS = hook_tools(None)


def hook_matcher(*, read: bool, market: str | None = None, host: str = "kimiwork", shared: bool = False) -> str:
    names = [re.escape(public) for public, name in hook_tools(market, host=host, shared=shared).items()
             if (name in (RECEIPT_TOOL, INBOX_TOOL, VERIFY_TOOL)) == read]
    return "^(?:" + "|".join(names) + ")$"



def plugin_manifest(runtime: Path, python: Path, pipe: str, expected_sid: str,
                    *, market: str | None = None, host: str = "kimiwork", shared: bool = False) -> dict:
    """Build the plugin manifest for a dedicated TokenUser service account."""
    # Kimi Work interprets the hook command through a shell. Keep shell syntax
    # out of deployment inputs, while allowing spaces and Unicode in paths.
    if (host not in ("kimiwork", "kimicode") or (host == "kimicode" and market is not None)
            or not runtime.is_absolute() or not python.is_absolute()
            or any(any(symbol in str(path) for symbol in '"%&|<>^!\r\n') for path in (runtime, python))
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", pipe)
            or not re.fullmatch(r"S-1(?:-[0-9]+){2,15}", expected_sid)
            or (market is not None and not re.fullmatch(r"teamup-kw-r9-[a-f0-9]{8}", market))):
        raise ValueError("invalid Kimi Work deployment arguments")
    entry = str(runtime / "scripts" / "kimiwork_bridge_entry.py")
    common = ["--pipe", pipe, "--service-sid", expected_sid]
    if shared:
        common.append("--shared-ledger")
    if host == "kimicode":
        common.extend(("--host", host))
    hook_args = [*common, "--market", market] if market else common
    hook_command = f'"{python}" -I -B "{entry}" hook ' + " ".join(hook_args)
    return {
        "name": KIMI_CODE_PLUGIN_NAME if host == "kimicode" else PLUGIN_NAME,
        "version": "0.3.2",
        "description": "Team up Kimi Code 原会话试点" if host == "kimicode" else "Team up Kimi Work 原会话试点",
        "interface": {"displayName": "Team up · Kimi Code 试点" if host == "kimicode" else "Team up 试点",
                      "shortDescription": "原会话任务协作",
                      "category": "Productivity"},
        "mcpServers": {SERVER_NAME: {
            # Kimi Work accepts a PATH command or a plugin-relative executable.
            # cmd.exe invokes the protected Python image without PATH lookup for Python.
            "command": "cmd.exe",
            "args": ["/d", "/c", "call", str(python), "-I", "-B", entry, "stdio", *common],
        }},
        "hooks": [
            {"event": "PreToolUse", "matcher": hook_matcher(read=True, market=market, host=host, shared=shared),
             "command": hook_command, "timeout": 5},
            *({"event": stage, "matcher": hook_matcher(read=False, market=market, host=host, shared=shared),
               "command": hook_command, "timeout": 5}
              for stage in ("PreToolUse", "PostToolUse", "PostToolUseFailure")),
        ],
    }

def veto(reply: dict) -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": receipt_bytes(reply).decode("utf-8")}}


def route_hook(event: dict, request, *, market: str | None = None, host: str = "kimiwork", shared: bool = False) -> dict:
    """Only the host hook stdin contributes session identity and native invocation ID."""
    stage = event.get("hook_event_name")
    public = event.get("tool_name")
    name = hook_tools(market, host=host, shared=shared).get(public) if isinstance(public, str) else None
    if name is None:
        return {}
    session = event.get("session_id")
    call_id = event.get("tool_call_id")
    args = event.get("tool_input")
    if (not isinstance(stage, str) or not isinstance(session, str) or not session
            or len(session) > 256 or not isinstance(call_id, str) or not call_id
            or len(call_id) > 192 or not isinstance(args, dict)):
        return veto(FALLBACK) if stage == "PreToolUse" else {}
    op = PIPE_OPS.get((stage, name if name in (RECEIPT_TOOL, INBOX_TOOL, VERIFY_TOOL) else "write"))
    if op is None:
        return {}
    if name == RECEIPT_TOOL:
        ident, wait = args.get("intent_id"), args.get("wait_ms", 0)
        if (set(args) - {"intent_id", "wait_ms"} or not isinstance(ident, str)
                or not re.fullmatch(r"[0-9a-f]{64}", ident)
                or type(wait) is not int or wait != 0):
            return veto(FALLBACK)
    fields = {"op": op, "session_id": session, "host_call_id": call_id,
              "tool_name": name, "tool_args": args}
    if host == "kimicode":
        cwd = event.get("cwd")
        if not isinstance(cwd, str) or not cwd or len(cwd) > 4096:
            return veto(FALLBACK) if stage == "PreToolUse" else {}
        fields["host_cwd"] = cwd
    if stage == "PostToolUse":
        output = event.get("tool_output")
        if not isinstance(output, str) or len(output.encode("utf-8")) >= 512:
            return {}
        fields["tool_output"] = output
    try:
        outcome = request(fields)
        if outcome.get("ok") is not True:
            return veto(FALLBACK) if stage == "PreToolUse" else {}
        if name in (RECEIPT_TOOL, INBOX_TOOL, VERIFY_TOOL):
            hook = outcome.get("hook")
            specific = hook.get("hookSpecificOutput") if isinstance(hook, dict) else None
            if (not isinstance(specific, dict) or specific.get("hookEventName") != "PreToolUse"
                    or specific.get("permissionDecision") != "deny"
                    or not isinstance(specific.get("permissionDecisionReason"), str)
                    or len(specific["permissionDecisionReason"].encode("utf-8")) > 32000):
                return veto(FALLBACK)
            return {"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": specific["permissionDecisionReason"],
            }}
    except (OSError, ValueError, RuntimeError, IntentError, AttributeError):
        return veto(FALLBACK) if stage == "PreToolUse" else {}
    return {}


class SharedMcp:
    """The shared stdio path has no receipt reader or approval methods."""
    tools = [*TOOLS_BY_NAME.values(), RECEIPT_SPEC]

    def __init__(self, request, *, linked=False, shared=False):
        self.request = request
        self.linked = linked
        self.enabled = WRITE_TOOLS | MESSAGE_TOOLS if shared else WRITE_TOOLS
        self.tools = [*[tool for tool in TOOLS if tool["name"] in self.enabled or shared and tool["name"] in (INBOX_TOOL, VERIFY_TOOL)], RECEIPT_SPEC]
        if shared:
            self.tools = [{**tool, 'inputSchema': {**tool['inputSchema'], 'properties': {
                **tool['inputSchema'].get('properties', {}),
                'teamup_binding_challenge': {'type': 'string', 'pattern': '^[a-f0-9]{64}$'},
                'teamup_rebind_challenge': {'type': 'string', 'pattern': '^[a-f0-9]{64}$'},
            }}} if tool['name'] == VERIFY_TOOL else tool for tool in self.tools]
        if linked:
            self.tools = [
                {**tool, "inputSchema": {**tool["inputSchema"], "properties": {
                    **tool["inputSchema"]["properties"], "teamup_native_link": {"type": "string"},
                }}} if tool["name"] in self.enabled else tool for tool in self.tools
            ]

    def observe(self, _method):
        pass

    def approval_request(self, *_args, **_kwargs):
        return {"ok": False, "code": "approval_unavailable"}

    def call(self, name, arguments, **_ignored_meta):
        if name in (RECEIPT_TOOL, INBOX_TOOL, VERIFY_TOOL):
            result = shared_receipt_stub()
        elif name in self.enabled:
            result = FALLBACK
            try:
                wire = {"op": "kimiwork_stage", "tool_name": name, "tool_args": arguments}
                if self.linked:
                    if not isinstance(arguments, dict):
                        raise ValueError("invalid arguments")
                    business_args = dict(arguments)
                    link = business_args.pop("teamup_native_link", None)
                    if not isinstance(link, str) or not re.fullmatch(r"[a-f0-9]{64}", link):
                        raise ValueError("native link required")
                    wire.update(tool_args=business_args, native_link=link)
                _, args_hash = _arguments(name, wire["tool_args"])
                outcome = self.request(wire)
                staged = outcome.get("intent") if outcome.get("ok") is True else None
                ident = staged.get("intent_id") if isinstance(staged, dict) else None
                if isinstance(ident, str) and re.fullmatch(r"[0-9a-f]{64}", ident):
                    expected = {"intent_id": ident, "status": "intent_received_pending_verification",
                                "tool": name, "args_sha256": args_hash,
                                "next_action": "Call trisession_get_intent_result with this intent_id."}
                    if staged == expected:
                        result = expected
            except (OSError, ValueError, RuntimeError, IntentError, AttributeError):
                pass
        else:
            result = {"status": "rejected", "reason_code": "tool_unknown"}
        return {"content": [{"type": "text", "text": receipt_bytes(result).decode("utf-8")}],
                "isError": result.get("status") == "rejected"}


def pipe_transport(pipe: str, expected_sid: str, *, endpoint_id: str = ""):
    from .admin_auth import call_admin_pipe

    def request(payload):
        if endpoint_id:
            payload = {**payload, "endpoint_id": endpoint_id}
        return call_admin_pipe(pipe, payload, timeout_sec=3,
                               expected_server_sid=expected_sid, expected_server_mode="token_user",
                               require_server_identity=True)

    return request


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["hook", "stdio"])
    parser.add_argument("--pipe", required=True)
    parser.add_argument("--service-sid", required=True)
    parser.add_argument("--market")
    parser.add_argument("--host", choices=("kimiwork", "kimicode"), default="kimiwork")
    parser.add_argument("--shared-ledger", action="store_true")
    args = parser.parse_args()
    if args.market is not None and (args.host != "kimiwork" or not re.fullmatch(r"teamup-kw-r9-[a-f0-9]{8}", args.market)):
        parser.error("invalid Kimi Work pilot market")
    request = pipe_transport(args.pipe, args.service_sid, endpoint_id=args.host)
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    if args.mode == "stdio":
        return serve_stdio(SharedMcp(request, shared=args.shared_ledger))
    raw = sys.stdin.read(128_001)
    try:
        event = json.loads(raw, object_pairs_hook=_unique_json) if len(raw) <= 128_000 else None
        result = route_hook(event, request, market=args.market, host=args.host, shared=args.shared_ledger) if isinstance(event, dict) else veto(FALLBACK)
    except (UnicodeError, ValueError, RecursionError):
        result = veto(FALLBACK)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
