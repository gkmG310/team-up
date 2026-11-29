"""Run the shared DSH MCP client from its protected candidate directory."""
import json
import os
from pathlib import Path
import re
import sys

CLIENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CLIENT / "src"))
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")

from trisession.mcp_server import main


def read_binding():
    from trisession.admin_auth import call_admin_pipe, load_coordinator_client

    public = CLIENT.parent
    if CLIENT.name != "client" or public.name != "public" or not re.fullmatch(
            r"TeamUpR9SixProd-[a-f0-9]{8}", public.parent.name):
        return 1
    descriptor = load_coordinator_client(public)
    connection = os.environ.get("TRISESSION_CONNECTION_ID", "")
    proof = os.environ.get("TRISESSION_CONNECTION_PROOF", "")
    if (not descriptor or not descriptor["deployment_id"].startswith("DEP-SIX-PROD-")
            or not re.fullmatch(r"DSH-[a-f0-9]{24}", connection) or not re.fullmatch(r"[a-f0-9]{64}", proof)):
        return 1
    try:
        reply = call_admin_pipe(
            descriptor["coordinator_pipe"], {"op": "dsh_binding", "connection_id": connection,
                                             "connection_proof": proof},
            expected_server_sid=descriptor["service_sid"], expected_server_mode=descriptor["service_sid_mode"],
            timeout_sec=min(descriptor["pipe_io_timeout_sec"], 3), require_server_identity=True,
        )
    except (OSError, ValueError):
        return 1
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        return 1
    print(json.dumps({key: reply.get(key) for key in ("sessionId", "generation", "connectionId")}))
    return 0


if sys.argv[1:] == ["--binding"]:
    raise SystemExit(read_binding())
raise SystemExit(main())
