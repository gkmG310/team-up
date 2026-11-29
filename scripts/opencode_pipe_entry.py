"""Send an OpenCode pilot operation over the verified local coordinator pipe."""
from pathlib import Path
import json
import sys

package = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(package / "src"))
from trisession.admin_auth import SIX_DEPLOYMENT_RE, call_admin_pipe, load_coordinator_client

config = Path(sys.argv[1]).resolve(strict=True)
if config != package.parent:
    raise SystemExit("OpenCode client path mismatch")
descriptor = load_coordinator_client(config)
deployment_id = descriptor.get("deployment_id", "") if descriptor else ""
shared = bool(SIX_DEPLOYMENT_RE.fullmatch(deployment_id))
if not descriptor or not (deployment_id.startswith("r9-oc-") or shared):
    raise SystemExit("OpenCode coordinator identity unavailable")
sys.stdin.reconfigure(encoding="utf-8")
sys.stdout.reconfigure(encoding="utf-8")
raw = sys.stdin.read(256 * 1024 + 1)
request = json.loads(raw) if len(raw) <= 256 * 1024 else None
allowed = {
    "opencode_health", "opencode_take_wake", "opencode_complete_wake",
    "approval_request", "approval_status", "list_mcp_tasks", "read_mcp_inbox",
    "claim_mcp_task", "submit_mcp_result",
}
if shared:
    allowed.update(("send_mcp_message", "opencode_binding", "opencode_rebind"))
if not isinstance(request, dict) or request.get("op") not in allowed:
    raise SystemExit("OpenCode operation not allowed")
result = call_admin_pipe(
    descriptor["coordinator_pipe"], request, timeout_sec=descriptor["pipe_io_timeout_sec"],
    expected_server_sid=descriptor["service_sid"], expected_server_mode=descriptor["service_sid_mode"],
    require_server_identity=True,
)
print(json.dumps(result, ensure_ascii=False))
