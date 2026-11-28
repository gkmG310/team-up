"""Protected hook and shared MCP entry points for Antigravity Desktop."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

from .kimiwork_bridge import FALLBACK, INBOX_TOOL, RECEIPT_TOOL, VERIFY_TOOL, SharedMcp, pipe_transport
from .kimiwork_intents import WRITE_TOOLS, _unique_json, receipt_bytes
from .approval import MESSAGE_TOOLS
from .mcp_server import serve_stdio

PLUGIN = "teamupagr9pilot"
LINK_FIELD = "teamup_native_link"
HEX = re.compile(r"[a-f0-9]{64}")


def deny(reason=None):
    return {"decision": "deny", "reason": reason or receipt_bytes(FALLBACK).decode("utf-8")}


def decoded(value):
    for _ in range(2):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value, object_pairs_hook=_unique_json)
        except ValueError:
            break
    return value


def route_hook(event, stage, request, *, shared=False):
    noop = {"decision": "allow"} if stage == "pre" else {}
    failure = deny() if stage == "pre" else {}
    call = event.get("toolCall")
    if not isinstance(call, dict) or call.get("name") != "call_mcp_tool":
        return noop
    wrapper = decoded(call.get("args"))
    if not isinstance(wrapper, dict) or decoded(wrapper.get("ServerName")) != PLUGIN + "_tasks":
        return noop
    name = decoded(wrapper.get("ToolName"))
    session, call_id, step = event.get("conversationId"), call.get("id"), event.get("stepIdx")
    outer = wrapper.get("Arguments")
    args = decoded(outer)
    enabled = WRITE_TOOLS | MESSAGE_TOOLS | {INBOX_TOOL, VERIFY_TOOL} if shared else WRITE_TOOLS
    if (not isinstance(name, str) or name not in enabled | {RECEIPT_TOOL}
            or not isinstance(session, str) or not re.fullmatch(r"[a-f0-9-]{36}", session)
            or not isinstance(call_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,140}", call_id)
            or type(step) is not int or not 0 <= step < 2**31
            or event.get("workspacePaths") != [] or not isinstance(args, dict)):
        return failure
    fields = {"session_id": session, "host_call_id": f"{step}:{call_id}",
              "tool_name": name, "tool_args": dict(args), "host_workspace_count": 0}
    try:
        if name in (RECEIPT_TOOL, INBOX_TOOL, VERIFY_TOOL):
            if stage != "pre" or LINK_FIELD in args:
                return failure
            op = "kimiwork_inbox" if name == INBOX_TOOL else "kimiwork_verify_binding" if name == VERIFY_TOOL else "kimiwork_receipt"
            outcome = request({"op": op, **fields})
            output = outcome.get("hook", {}).get("hookSpecificOutput", {}) if outcome.get("ok") is True else {}
            reason = output.get("permissionDecisionReason")
            if (output.get("permissionDecision") == "deny" and isinstance(reason, str)
                    and len(reason.encode("utf-8")) <= 32000):
                return deny(reason)
            return failure
        if stage == "pre":
            if LINK_FIELD in args:
                return failure
            outcome = request({"op": "kimiwork_pre", **fields})
            link = outcome.get("native_link")
            if outcome.get("ok") is not True or not isinstance(link, str) or not HEX.fullmatch(link):
                return failure
            updated = {**args, LINK_FIELD: link}
            return {"decision": "allow", "overwrite": {
                "Arguments": json.dumps(updated) if isinstance(outer, str) else updated,
            }}
        link = fields["tool_args"].pop(LINK_FIELD, None)
        if event.get("error"):
            request({"op": "kimiwork_failure", **fields})
        elif isinstance(link, str) and HEX.fullmatch(link):
            request({"op": "kimiwork_post", "native_link": link, **fields})
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
        return failure
    return {}


def plugin_files(runtime: Path, python: Path, pipe: str, service_sid: str, *, shared=False):
    if (not runtime.is_absolute() or not python.is_absolute()
            or any(any(c in str(path) for c in '"%&|<>^!\r\n') for path in (runtime, python))
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", pipe)
            or not re.fullmatch(r"S-1(?:-[0-9]+){2,15}", service_sid)):
        raise ValueError("Invalid Antigravity pilot arguments")
    entry = runtime / "scripts" / "antigravity_bridge_entry.py"
    common = ["--pipe", pipe, "--service-sid", service_sid]
    if shared:
        common.append("--shared-ledger")
    hooks = {}
    for event, stage in (("PreToolUse", "pre"), ("PostToolUse", "post")):
        cmd = f'"{python}" -I -B "{entry}" {stage} ' + " ".join(common)
        hooks[event] = [{"matcher": "^call_mcp_tool$",
                         "hooks": [{"type": "command", "command": cmd, "timeout": 5}]}]
    return {
        "plugin.json": {"name": PLUGIN, "version": "0.1.0", "displayName": "Team up - Antigravity pilot",
                        "description": "Protected original session Team up pilot"},
        "mcp_config.json": {"mcpServers": {"tasks": {
            "command": str(python), "args": ["-I", "-B", str(entry), "stdio", *common],
        }}},
        "hooks.json": {"teamup-protected-pilot": hooks},
    }
def write_plugin(directory: Path, runtime: Path, python: Path, pipe: str, service_sid: str, *, shared=False):
    files = plugin_files(runtime, python, pipe, service_sid, shared=shared)
    directory.mkdir()
    for name, value in files.items():
        (directory / name).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("stdio", "pre", "post"))
    parser.add_argument("--pipe", required=True)
    parser.add_argument("--service-sid", required=True)
    parser.add_argument("--shared-ledger", action="store_true")
    args = parser.parse_args()
    request = pipe_transport(args.pipe, args.service_sid, endpoint_id="antigravity")
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    if args.mode == "stdio":
        return serve_stdio(SharedMcp(request, linked=True, shared=args.shared_ledger))
    raw = sys.stdin.read(128_001)
    try:
        event = json.loads(raw, object_pairs_hook=_unique_json) if len(raw) <= 128_000 else None
        result = route_hook(event, args.mode, request, shared=args.shared_ledger) if isinstance(event, dict) else None
    except (UnicodeError, ValueError, RecursionError):
        result = None
    print(json.dumps((deny() if args.mode == "pre" else {}) if result is None else result, ensure_ascii=False))
    return 0
