"""Synthetic human/host input for the packaged DSH pipeline test. No live profiles."""
from pathlib import Path
import json
import sys

import test_approval as fixture
from trisession.mcp_server import serve_stdio


class Client:
    def __init__(self, test, log):
        self.test = test
        self.log = log

    def observe(self, method, name=""):
        with self.log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"method": method, "tool": name}) + "\n")

    def approval_request(self, method, params, *, connection_id=""):
        self.observe(method, params.get("tool_name", ""))
        proof = {"connection_proof": params["connection_proof"]}
        if method == "approval_status":
            return self.test.status(params["request_id"], params["cancel"], **proof)
        requested = self.test.request(params["tool_name"], params["host_call_id"], params["tool_args"], **proof)
        if requested.get("state") == "pending":
            self.test.approve(requested["requestId"])
        return requested

    def call(self, name, arguments, *, connection_id, connection_proof, proof_nonce, approval_request_id):
        self.observe("tools/call", name)
        if name == "trisession_send_message":
            result = self.test.call("send_mcp_message", self.test.host, **self.test.connection,
                                    tool_name=name, tool_args=arguments, proof_nonce=proof_nonce,
                                    approval_request_id=approval_request_id)
        else:
            result = self.test.dispatch(name, arguments, {"requestId": approval_request_id, "proofNonce": proof_nonce},
                                        connection_proof=connection_proof)
        if name in (fixture.SUBMIT, "trisession_send_message") and result.get("ok"):
            # Simulate the pipe losing its response after a real ledger commit.
            return {"isError": True, "content": [{"type": "text", "text": "fixture lost response"}],
                    "_meta": {"errorCode": "coordinator_result_unknown"}}
        return result["mcp_result"]


if __name__ == "__main__":
    test = fixture.DshApprovalPolicyTests()
    try:
        test.setUp()
        if len(sys.argv) > 2 and sys.argv[2] == "shared":
            from unittest.mock import patch
            test.service._shared_ledger_test = True
            test.addCleanup(setattr, test.service, "_shared_ledger_test", False)
            mock = patch.object(test.service, "_approval_deployment_matches", return_value=True)
            mock.start()
            test.addCleanup(mock.stop)
        info = Path(sys.argv[1])
        artifact = test.root / "pilot-fixture.txt"
        artifact.write_bytes(b"DSH pilot fixture")
        import hashlib

        info.write_text(json.dumps({
            "taskId": test.task, "artifact": {"path": str(artifact),
                "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()},
        }), encoding="utf-8")
        serve_stdio(Client(test, info.with_name("calls.jsonl")))
    finally:
        test.doCleanups()
