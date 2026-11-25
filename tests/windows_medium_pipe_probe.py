"""Use a disposable Windows pipe to exercise the exact current Medium client token."""
import json
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from trisession.admin_auth import AdminPipeServer, call_admin_pipe, get_current_windows_token_identity
from trisession.approval import require_medium_dsh
from trisession.core import Service

caller = get_current_windows_token_identity()
pipe = r"\\.\pipe\teamup-r9-medium-token-lab-" + uuid.uuid4().hex
service = object.__new__(Service)
service._medium_dsh_sid = caller.user_sid
service._medium_dsh_session = caller.session_id
service.source = "real"

def handle(req, token):
    if req["op"] == "fixture_identity_only":
        require_medium_dsh(token, caller.user_sid, caller.session_id)
        return {"ok": True, "token": token.redacted()}
    return service.handle_coordinator_pipe_request(req, token)

server = AdminPipeServer(pipe, handle, allowed_sids=[caller.user_sid], owner_sid=caller.user_sid)
server.start()
try:
    def request(op):
        return call_admin_pipe(pipe, {"op": op}, expected_server_sid=caller.user_sid,
                               require_server_identity=True)
    positive = request("fixture_identity_only")
    operations = ["approval_decide", "approval_pending", "approval_register", "enroll", "rotate",
                  "revoke", "recover", "status", "dispatch", "accept_task", "poll"]
    rejected = [{"op": op, "code": request(op).get("code")} for op in operations]
    ok = positive["ok"] and all(item["code"] == "approval_dsh_scope_denied" for item in rejected)
    result = {"ok": ok, "windowsPipeIdentity": positive, "rejected": rejected,
              "isolatedRouteHarness": True, "realDshOperations": 0}
    Path(sys.argv[1]).write_text(json.dumps(result, indent=2)+"\n", encoding="utf-8")
    print(f"real Medium Windows pipe token {int(positive['ok'])}/1, application routes denied "
          f"{sum(item['code']=='approval_dsh_scope_denied' for item in rejected)}/{len(rejected)}")
finally:
    server.stop()
raise SystemExit(0 if ok else 1)
