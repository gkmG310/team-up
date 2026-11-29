"""Exercise the Kimi Work adapter with a simulated protected coordinator."""
import json
import hashlib
import re
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from trisession.kimiwork_bridge import (
    FALLBACK, HOOK_TOOLS, RECEIPT_TOOL, SharedMcp, hook_tools, pipe_transport, plugin_manifest, route_hook,
)
from trisession.mcp_server import handle_message
from trisession.intent_signing import EphemeralReceiptSigner, verify_receipt
from trisession.kimiwork_intents import Binding, IntentLedger, receipt_bytes, scoped_hook_receipt


CLAIM = "trisession_claim_task"
SUBMIT = "trisession_submit_result"
INTENT = "a" * 64


def host_event(stage, tool, args, *, session="synthetic-target", call="host-1", output=None):
    name = next(public for public, raw in HOOK_TOOLS.items() if raw == tool)
    return {"hook_event_name": stage, "tool_name": name, "session_id": session,
            "tool_call_id": call, "tool_input": args, "tool_output": output}


class KimiWorkBridgeTests(unittest.TestCase):
    def test_shared_binding_probe_is_hook_only_and_fails_closed(self):
        for host in ('kimiwork', 'kimicode'):
            with self.subTest(host=host):
                calls = []
                name = next(k for k, v in hook_tools(None, host=host, shared=True).items()
                            if v == 'trisession_list_tasks')
                event = {'hook_event_name': 'PreToolUse', 'tool_name': name, 'session_id': 'target',
                         'tool_call_id': 'call-1', 'tool_input': {}, 'cwd': str(Path.cwd())}
                def request(req):
                    calls.append(req)
                    return {'ok': True, 'hook': {'hookSpecificOutput': {'hookEventName': 'PreToolUse',
                            'permissionDecision': 'deny', 'permissionDecisionReason': '{"status":"binding_verified"}'}}}
                response = route_hook(event, request, host=host, shared=True)
                self.assertEqual(response['hookSpecificOutput']['permissionDecision'], 'deny')
                self.assertEqual(calls[0]['op'], 'kimiwork_verify_binding')
                calls.clear()
                self.assertTrue(SharedMcp(request, shared=True).call('trisession_list_tasks', {})['isError'])
                self.assertEqual(calls, [])
                self.assertEqual(route_hook(event, lambda _: {'ok': False}, host=host, shared=True)
                                 ['hookSpecificOutput']['permissionDecision'], 'deny')

    def test_shared_message_correlates_kimi_pre_stage_post(self):
        args = {"taskId": "T-1", "toRole": "codex", "kind": "question", "body": "fixture"}
        for host in ("kimiwork", "kimicode"):
            with self.subTest(host=host):
                calls = []
                name = next(key for key, value in hook_tools(None, host=host, shared=True).items()
                            if value == "trisession_send_message")
                staged = {"intent_id": INTENT, "status": "intent_received_pending_verification",
                          "tool": "trisession_send_message", "args_sha256": hashlib.sha256(receipt_bytes(args)).hexdigest(),
                          "next_action": "Call trisession_get_intent_result with this intent_id."}
                def request(req):
                    calls.append(req)
                    return {"ok": True, "intent": staged} if req["op"] == "kimiwork_stage" else {"ok": True}
                event = {"hook_event_name": "PreToolUse", "tool_name": name, "session_id": "session-a",
                         "tool_call_id": "call-a", "tool_input": args, "cwd": str(Path.cwd())}
                self.assertEqual(route_hook(event, request, host=host, shared=True), {})
                result = SharedMcp(request, shared=True).call("trisession_send_message", args)
                event.update(hook_event_name="PostToolUse", tool_output=result["content"][0]["text"])
                self.assertEqual(route_hook(event, request, host=host, shared=True), {})
                self.assertEqual([entry["op"] for entry in calls], ["kimiwork_pre", "kimiwork_stage", "kimiwork_post"])
                self.assertEqual(calls[0]["host_call_id"], calls[2]["host_call_id"])

    def test_shared_inbox_requires_host_hook_for_both_kimi_hosts(self):
        for host in ("kimiwork", "kimicode"):
            with self.subTest(host=host):
                names = hook_tools(None, host=host, shared=True)
                self.assertEqual(len(names), 6)
                self.assertEqual(len(set(names)), 6)
                if host == "kimiwork":
                    self.assertTrue(all(len(name) <= 64 for name in names))
                calls = []
                shared = SharedMcp(lambda req: calls.append(req) or {"ok": False}, shared=True)
                self.assertTrue(shared.call("trisession_read_inbox", {"taskId": "T-1"})["isError"])
                self.assertEqual(calls, [])
                public = next(key for key, value in hook_tools(None, host=host, shared=True).items()
                              if value == "trisession_read_inbox")
                event = {"hook_event_name": "PreToolUse", "tool_name": public, "session_id": "session-a",
                         "tool_call_id": "call-a", "tool_input": {"taskId": "T-1"}, "cwd": str(Path.cwd())}
                def request(req):
                    calls.append(req)
                    return {"ok": True, "hook": {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                            "permissionDecision": "deny", "permissionDecisionReason": "{}"}}}
                result = route_hook(event, request, host=host, shared=True)
                self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertEqual(calls[0]["op"], "kimiwork_inbox")
                self.assertEqual(calls[0]["session_id"], "session-a")

    def test_shared_receipt_does_not_send_a_pipe_request(self):
        def no_request(_):
            self.fail("shared receipt accessed the pipe")
        server = SharedMcp(no_request)
        listed = handle_message(server, {"method": "tools/list", "id": 1})["result"]["tools"]
        self.assertEqual({CLAIM, SUBMIT, RECEIPT_TOOL}, {tool["name"] for tool in listed})
        response = handle_message(server, {"method": "tools/call", "id": 2, "params": {
            "name": RECEIPT_TOOL, "arguments": {"intent_id": INTENT},
            "_meta": {"session_id": "synthetic-target", "proof_nonce": "supplied"},
        }})["result"]
        self.assertTrue(response["isError"])
        self.assertEqual("host_session_channel_required",
                         json.loads(response["content"][0]["text"])["reason_code"])

    def test_hook_uses_only_host_identity_and_rejects_unusable_receipt_inputs(self):
        seen = []
        def request(payload):
            seen.append(payload)
            return {"ok": False}
        hook = route_hook(host_event("PreToolUse", RECEIPT_TOOL, {"intent_id": INTENT}), request)
        self.assertEqual("synthetic-target", seen[0]["session_id"])
        self.assertEqual("host-1", seen[0]["host_call_id"])
        self.assertEqual(FALLBACK, json.loads(hook["hookSpecificOutput"]["permissionDecisionReason"]))
        for args in ({"intent_id": INTENT, "session_id": "forged"}, {"intent_id": INTENT, "wait_ms": True},
                     {"intent_id": INTENT, "wait_ms": 20_001}, {"intent_id": "bad"}):
            route_hook(host_event("PreToolUse", RECEIPT_TOOL, args), request)
        route_hook(host_event("PreToolUse", RECEIPT_TOOL, {"intent_id": INTENT}, session=""), request)
        self.assertEqual(1, len(seen))

    def test_hook_projects_only_the_expected_envelope_fields(self):
        outcome = {"ok": True, "hook": {"internal": "discard", "hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": '{"status":"awaiting_human_approval"}', "internal": "discard",
        }}}
        result = route_hook(host_event("PreToolUse", RECEIPT_TOOL, {"intent_id": INTENT}),
                            lambda _: outcome)
        self.assertEqual({"hookSpecificOutput"}, set(result))
        self.assertEqual({"hookEventName", "permissionDecision", "permissionDecisionReason"},
                         set(result["hookSpecificOutput"]))

    def test_stdio_fallback_is_independent_of_pipe_and_real_profile(self):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": RECEIPT_TOOL, "arguments": {"intent_id": INTENT}}},
        ]
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "trisession.kimiwork_bridge", "stdio",
             "--pipe", "unused-synthetic-fixture", "--service-sid", "invalid-fixture"],
            input="".join(json.dumps(msg) + "\n" for msg in messages), capture_output=True,
            text=True, encoding="utf-8", timeout=10, check=True,
        )
        frames = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual("2025-03-26", frames[0]["result"]["protocolVersion"])
        self.assertEqual("host_session_channel_required",
                         json.loads(frames[1]["result"]["content"][0]["text"])["reason_code"])

    def test_client_requires_pipe_peer_identity_and_keeps_wait_bounded(self):
        with patch("trisession.admin_auth.call_admin_pipe", return_value={"ok": False}) as pipe:
            request = pipe_transport("synthetic-pipe", "S-1-5-21-1-2-3-1001")
            route_hook(host_event("PreToolUse", RECEIPT_TOOL,
                                  {"intent_id": INTENT, "wait_ms": 0}), request)
            route_hook(host_event("PreToolUse", RECEIPT_TOOL,
                                  {"intent_id": INTENT, "wait_ms": 20_000}), request)
        self.assertEqual(1, pipe.call_count)
        self.assertTrue(pipe.call_args.kwargs["require_server_identity"])
        self.assertEqual(3, pipe.call_args.kwargs["timeout_sec"])
        self.assertEqual("token_user", pipe.call_args.kwargs["expected_server_mode"])

    def test_manifest_matches_only_the_frozen_qualified_names(self):
        runtime = Path.cwd() / "synthetic runtime"
        python = Path(sys.executable)
        manifest = plugin_manifest(runtime, python, "fixture", "S-1-5-21-1-2-3-1001")
        self.assertEqual(manifest["interface"]["category"], "Productivity")
        stdio = manifest["mcpServers"]["tasks"]
        self.assertEqual("cmd.exe", stdio["command"])
        self.assertEqual(["/d", "/c", "call", str(python), "-I", "-B",
                          str(runtime / "scripts" / "kimiwork_bridge_entry.py"), "stdio",
                          "--pipe", "fixture", "--service-sid", "S-1-5-21-1-2-3-1001"], stdio["args"])
        hooks = manifest["hooks"]
        read_name = "mcp__plugin-teamup-kw_tasks__trisession_get_intent_result"
        self.assertEqual({"PreToolUse", "PostToolUse", "PostToolUseFailure"}, {h["event"] for h in hooks})
        self.assertTrue(re.fullmatch(hooks[0]["matcher"], read_name))
        for hook in hooks[1:]:
            self.assertFalse(re.fullmatch(hook["matcher"], read_name))
            self.assertTrue(re.fullmatch(hook["matcher"], "mcp__plugin-teamup-kw_tasks__trisession_claim_task"))
        with self.assertRaises(ValueError):
            plugin_manifest(runtime / "%TEMP%", python, "fixture", "S-1-5-21-1-2-3-1001")

    def test_personal_market_public_names_match_desktop_wire(self):
        market = "teamup-kw-r9-3bde6479"
        expected = {
            "mcp__plugin-teamup-kw_teamup-kw-r9-3bde6479_tasks__tris_43c073da": CLAIM,
            "mcp__plugin-teamup-kw_teamup-kw-r9-3bde6479_tasks__tri_-57b9ad12": SUBMIT,
            "mcp__plugin-teamup-kw_teamup-kw-r9-3bde6479_tasks__tri_-2b8c7f75": RECEIPT_TOOL,
        }
        self.assertEqual(expected, hook_tools(market))
        manifest = plugin_manifest(Path.cwd(), Path(sys.executable), "fixture", "S-1-5-21-1-2-3-1001",
                                   market=market)
        hooks = manifest["hooks"]
        for public, tool in expected.items():
            for index, hook in enumerate(hooks):
                self.assertEqual(index == 0 if tool == RECEIPT_TOOL else index > 0,
                                 bool(re.fullmatch(hook["matcher"], public)))
                self.assertTrue(hook["command"].endswith(" --market " + market))
        event = host_event("PreToolUse", CLAIM, {"taskId": "fixture"})
        self.assertEqual({}, route_hook(event, lambda _: self.fail("short name routed"), market=market))
        event["tool_name"] = next(name for name, tool in expected.items() if tool == CLAIM)
        self.assertEqual({}, route_hook(event, lambda _: self.fail("wrong market routed"),
                                        market="teamup-kw-r9-00000000"))
        calls = []
        route_hook(event, lambda req: calls.append(req) or {"ok": True}, market=market)
        self.assertEqual(["kimiwork_pre"], [req["op"] for req in calls])

    @unittest.skipUnless(sys.platform == "win32", "requires Windows CNG")
    def test_host_event_to_signed_readback_on_an_isolated_ledger(self):
        with TemporaryDirectory() as raw, EphemeralReceiptSigner() as signer:
            binding = Binding("kimiwork", 1, "a" * 64)
            scope = ("T-SYNTHETIC", 1)
            writes, cards = [], []
            def execute(_conn, tool, _args, _attempt):
                writes.append(tool)
                return {"claim_receipt": "CLM-" + "a" * 20}
            ledger = IntentLedger(Path(raw) / "trial.sqlite", sign=signer.sign,
                                  resolve_attempt=lambda *_: 1, execute=execute,
                                  clock=lambda: 1000, allow_hook_registration=True)
            ledger.register_binding(binding)

            def coordinator(data):
                op, args = data["op"], data["tool_args"]
                if op == "kimiwork_stage":
                    return {"ok": True, "intent": ledger.receive(binding.endpoint, data["tool_name"], args)}
                if data["session_id"] != "synthetic-target":
                    return {"ok": False}
                if op == "kimiwork_receipt":
                    return {"ok": True, "hook": scoped_hook_receipt(ledger, binding, scope, args["intent_id"])}
                if op == "kimiwork_pre":
                    ledger.record_pre(binding, data["host_call_id"], data["tool_name"], args)
                if op == "kimiwork_post":
                    cards.append(ledger.record_post(binding, data["host_call_id"], data["tool_name"],
                                                    args, data["tool_output"]))
                return {"ok": True}

            args = {"taskId": scope[0]}
            self.assertEqual({}, route_hook(host_event("PreToolUse", CLAIM, args), coordinator))
            output = SharedMcp(coordinator).call(CLAIM, args)["content"][0]["text"]
            route_hook(host_event("PostToolUse", CLAIM, args, output=output), coordinator)
            self.assertEqual([], writes)
            self.assertEqual(1, len(cards))
            ticket = cards[0]
            ledger.decide(ticket["intent_id"], ticket["nonce"], ticket["displayed_digest"], approve=True)
            query = {"intent_id": json.loads(output)["intent_id"]}
            response = route_hook(host_event("PreToolUse", RECEIPT_TOOL, query), coordinator)
            payload = json.loads(response["hookSpecificOutput"]["permissionDecisionReason"])
            self.assertTrue(verify_receipt(signer.public_key_hex, receipt_bytes(payload["receipt"]),
                                           payload["signature"]))
            wrong = route_hook(host_event("PreToolUse", RECEIPT_TOOL, query, session="other"), coordinator)
            self.assertEqual(FALLBACK, json.loads(wrong["hookSpecificOutput"]["permissionDecisionReason"]))
            self.assertEqual([CLAIM], writes)
