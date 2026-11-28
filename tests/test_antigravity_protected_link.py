"""Regression for the original-session Antigravity hook correlation."""
import hashlib
from pathlib import Path
import tempfile
import unittest

from trisession.antigravity_bridge import route_hook
from trisession.kimiwork_bridge import SharedMcp
from trisession.kimiwork_intents import Binding, IntentError, IntentLedger


CLAIM = "trisession_claim_task"
TASK = {"taskId": "T-SYNTHETIC-001"}
LINK = "a" * 64
BINDING = Binding("antigravity", 1, "1" * 64)


class AntigravityProtectedLinkTests(unittest.TestCase):
    def test_shared_binding_probe_is_hook_only(self):
        calls = []
        event = {'conversationId': '11111111-1111-1111-1111-111111111111', 'stepIdx': 3,
                 'workspacePaths': [], 'toolCall': {'name': 'call_mcp_tool', 'id': 'call-1', 'args': {
                     'ServerName': 'teamupagr9pilot_tasks', 'ToolName': 'trisession_list_tasks', 'Arguments': {}}}}
        def request(req):
            calls.append(req)
            return {'ok': True, 'hook': {'hookSpecificOutput': {'permissionDecision': 'deny',
                                                                 'permissionDecisionReason': '{}'}}}
        self.assertTrue(SharedMcp(request, linked=True, shared=True).call('trisession_list_tasks', {})['isError'])
        self.assertEqual(calls, [])
        self.assertEqual(route_hook(event, 'pre', request, shared=True)['decision'], 'deny')
        self.assertEqual(calls[0]['op'], 'kimiwork_verify_binding')
        event['workspacePaths'] = ['unexpected']
        self.assertEqual(route_hook(event, 'pre', request, shared=True)['decision'], 'deny')
        self.assertEqual(len(calls), 1)

    def test_shared_message_retains_one_time_native_link(self):
        calls = []
        args = {"taskId": "T-SYNTHETIC-001", "toRole": "codex", "kind": "question", "body": "fixture"}
        event = {"conversationId": "11111111-1111-1111-1111-111111111111", "stepIdx": 44, "workspacePaths": [],
                 "toolCall": {"name": "call_mcp_tool", "id": "native-A", "args": {
                     "ServerName": "teamupagr9pilot_tasks", "ToolName": "trisession_send_message", "Arguments": args}}}
        def request(payload):
            calls.append(payload)
            return {"ok": True, "native_link": LINK}
        wire = route_hook(event, "pre", request, shared=True)["overwrite"]["Arguments"]
        SharedMcp(request, linked=True, shared=True).call("trisession_send_message", wire)
        event["toolCall"]["args"]["Arguments"] = wire
        route_hook(event, "post", request, shared=True)
        self.assertEqual([row["op"] for row in calls], ["kimiwork_pre", "kimiwork_stage", "kimiwork_post"])
        self.assertEqual(calls[0]["host_call_id"], calls[2]["host_call_id"])
        self.assertTrue(all(row["tool_args"] == args for row in calls))

    def test_shared_inbox_uses_scoped_hook_not_shared_mcp(self):
        calls = []
        event = {"conversationId": "11111111-1111-1111-1111-111111111111", "stepIdx": 44, "workspacePaths": [],
                 "toolCall": {"name": "call_mcp_tool", "id": "native-A", "args": {
                     "ServerName": "teamupagr9pilot_tasks", "ToolName": "trisession_read_inbox", "Arguments": TASK}}}
        def request(payload):
            calls.append(payload)
            return {"ok": True, "hook": {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "{}"}}}
        self.assertTrue(SharedMcp(request, linked=True, shared=True).call("trisession_read_inbox", TASK)["isError"])
        self.assertEqual(calls, [])
        self.assertEqual(route_hook(event, "pre", request, shared=True)["decision"], "deny")
        self.assertEqual(calls[0]["op"], "kimiwork_inbox")
        self.assertEqual(calls[0]["host_call_id"], "44:native-A")

    def test_staging_is_exact_one_time_and_post_is_bound_to_native_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.sqlite"
            def no_write(*args):
                self.fail("Hook or stage attempted a business write")
            ledger = IntentLedger(path, sign=lambda _: "0" * 128, execute=no_write,
                                  resolve_attempt=lambda *_: 1, allow_hook_registration=True)
            ledger.register_binding(BINDING)
            link_sha = hashlib.sha256(LINK.encode()).hexdigest()
            ledger.record_pre(BINDING, "44:native-call", CLAIM, TASK, link_sha=link_sha)
            with self.assertRaises(IntentError):
                ledger.receive("antigravity", CLAIM, TASK)
            with self.assertRaises(IntentError):
                ledger.receive("antigravity", CLAIM, {"taskId": "T-OTHER"}, link_sha=link_sha)
            staged = ledger.receive("antigravity", CLAIM, TASK, link_sha=link_sha)
            with self.assertRaises(IntentError):
                ledger.receive("antigravity", CLAIM, TASK, link_sha=link_sha)
            with self.assertRaises(IntentError):
                ledger.record_post(BINDING, "45:native-other", CLAIM, TASK, None, link_sha=link_sha)
            ticket = ledger.record_post(BINDING, "44:native-call", CLAIM, TASK, None, link_sha=link_sha)
            self.assertEqual(staged["intent_id"], ticket["intent_id"])
            with self.assertRaises(IntentError):
                ledger.record_post(BINDING, "44:native-call", CLAIM, TASK, None, link_sha=link_sha)

    def test_hook_overwrite_and_stage_strip_link_from_business_args(self):
        calls = []
        event = {"conversationId": "11111111-1111-1111-1111-111111111111", "stepIdx": 44, "workspacePaths": [],
                 "toolCall": {"name": "call_mcp_tool", "id": "native-A", "args": {
                     "ServerName": "teamupagr9pilot_tasks", "ToolName": CLAIM, "Arguments": TASK}}}
        def request(payload):
            calls.append(payload)
            return {"ok": True, "native_link": LINK}
        before = route_hook(event, "pre", request)
        wire = before["overwrite"]["Arguments"]
        self.assertEqual(wire, {**TASK, "teamup_native_link": LINK})
        shared = SharedMcp(request, linked=True)
        self.assertTrue(shared.call(CLAIM, TASK)["isError"])
        self.assertEqual(len(calls), 1)
        shared.call(CLAIM, wire)
        event["toolCall"]["args"]["Arguments"] = wire
        route_hook(event, "post", request)
        self.assertEqual([r["op"] for r in calls], ["kimiwork_pre", "kimiwork_stage", "kimiwork_post"])
        for call in calls:
            self.assertEqual(TASK, call["tool_args"])
        self.assertEqual(calls[0]["host_call_id"], calls[-1]["host_call_id"])
