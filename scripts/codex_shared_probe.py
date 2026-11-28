"""Read-only dynamic Codex challenge probe; not an identity issuer or approval channel.

The MCP tool must be installed and verified in the pinned desktop session before
use. A successful marker alone is not proof of session identity or authorization.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

INSTALL = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(INSTALL), str(INSTALL / "src")]

from scripts.six_host_shared_pilot import extract_codex_hook_probe, validate_codex_final_pin
from trisession.admin_auth import call_admin_pipe, load_coordinator_client, verify_protected_path

TOOL = "r9_cdx_id"
MARKER = "TEAMUP_CODEX_ID_PROBE_OK"


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON member")
        result[key] = value
    return result


def protected_pin_reader(config_dir: Path):
    """Read the current protected public pin each call, not once at startup."""
    descriptor = load_coordinator_client(config_dir)
    if not descriptor:
        raise PermissionError("coordinator descriptor is unverified")
    pin_path = config_dir / "codex-final-pin.json"
    if not verify_protected_path(pin_path, service_sid=descriptor["service_sid"]):
        raise PermissionError("challenge pin is not protected")
    raw = pin_path.read_bytes()
    if not 0 < len(raw) <= 8192:
        raise ValueError("challenge pin size is invalid")
    pin = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    validate_codex_final_pin(pin)
    if pin["deployment_id"] != descriptor["deployment_id"]:
        raise ValueError("challenge belongs to a different deployment")
    return pin


def handle_request(method, params, pin_reader):
    if method == "initialize":
        version = params.get("protocolVersion") if isinstance(params, dict) else None
        if version not in ("2025-03-26", "2025-06-18", "2025-11-25"):
            return None
        return {"protocolVersion": version, "serverInfo": {"name": "teamup-codex-dynamic-probe", "version": "0.1.0"},
                "capabilities": {"tools": {}}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": TOOL, "description": "Read-only task-bound challenge probe.",
                           "inputSchema": {"type": "object", "properties": {"challenge": {"type": "string"}},
                                           "required": ["challenge"], "additionalProperties": False},
                           "annotations": {"readOnlyHint": True}}]}
    if method == "tools/call" and isinstance(params, dict) and params.get("name") == TOOL:
        args = params.get("arguments")
        if not isinstance(args, dict) or set(args) != {"challenge"} or not isinstance(args["challenge"], str):
            return None
        try:
            pin = pin_reader()
            challenge = validate_codex_final_pin(pin)
        except (OSError, ValueError, TypeError, PermissionError):
            return None
        if args["challenge"] == challenge:
            return {"content": [{"type": "text", "text": MARKER}]}
    return None


def serve(config_dir: Path) -> None:
    if not config_dir.is_absolute() or not verify_protected_path(Path(__file__)):
        raise PermissionError("probe executable is not protected")
    for line in sys.stdin.buffer:
        if len(line) > 65536:
            raise ValueError("request exceeds size limit")
        try:
            request = json.loads(line, object_pairs_hook=_unique_pairs)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(request, dict) or "id" not in request:
            continue
        result = handle_request(request.get("method"), request.get("params"), lambda: protected_pin_reader(config_dir))
        response = {"jsonrpc": "2.0", "id": request["id"]}
        if result is None:
            response["error"] = {"code": -32602, "message": "Probe request unavailable"}
        else:
            response["result"] = result
        print(json.dumps(response, ensure_ascii=False), flush=True)


def forward_hook(config_dir: Path, event: dict) -> None:
    """Forward only call hashes to the pinned service; the service must still verify them.

    The receiver and atomic challenge consumption are not implemented here.
    Until those exist, the coordinator rejects the operation and final acceptance
    must remain blocked.
    """
    if (not isinstance(event, dict) or event.get("hook_event_name") != "PreToolUse"
            or event.get("tool_name") != "mcp__r9cdxprobe__r9_cdx_id"):
        return
    if not config_dir.is_absolute() or not verify_protected_path(Path(__file__)):
        raise PermissionError("probe executable is not protected")
    descriptor = load_coordinator_client(config_dir)
    if not descriptor:
        raise PermissionError("coordinator descriptor is unverified")
    pin = protected_pin_reader(config_dir)
    observation = extract_codex_hook_probe(pin, event)
    request = {"op": "codex_final_hook_observation", "args": {
        "deployment_id": pin["deployment_id"], "ledger_id": pin["ledger_id"], "task_id": pin["task_id"],
        "evidence_sha256": pin["evidence_sha256"], "observation": observation,
    }}
    result = call_admin_pipe(descriptor["coordinator_pipe"], request,
                             timeout_sec=descriptor["pipe_io_timeout_sec"],
                             expected_server_sid=descriptor["service_sid"],
                             expected_server_mode=descriptor["service_sid_mode"], require_server_identity=True)
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise PermissionError("coordinator did not accept the protected observation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config-dir", required=True, type=Path)
    parser.add_argument("--hook", action="store_true")
    args = parser.parse_args()
    if args.hook:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) > 65536:
            raise ValueError("hook input exceeds size limit")
        forward_hook(args.config_dir, json.loads(raw, object_pairs_hook=_unique_pairs))
    else:
        serve(args.config_dir)
