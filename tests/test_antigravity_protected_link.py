"""Regression for the original-session Antigravity hook correlation."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.antigravity_bridge_entry import HOOK_LIMIT, read_hook
from trisession.antigravity_bridge import desktop_plugin_status, route_hook, write_plugin
from trisession.kimiwork_bridge import SharedMcp
from trisession.kimiwork_intents import Binding, IntentError, IntentLedger


CLAIM = "trisession_claim_task"
TASK = {"taskId": "T-SYNTHETIC-001"}
LINK = "a" * 64
BINDING = Binding("antigravity", 1, "1" * 64)
ROOT = Path(__file__).resolve().parents[1]


def hook_input(server, name="list_pages", size=0, *, nested=False):
    args = {"Arguments": {"script": "x" * size}, "ServerName": server, "ToolName": name}
    return json.dumps({"toolCall": {"name": "call_mcp_tool", "args": json.dumps(args) if nested else args}}).encode()


class AntigravityHookCompatibilityTests(unittest.TestCase):
    def test_third_party_fast_entry_does_not_import_trisession(self):
        # A package copy containing only the entry cannot load trisession.
        with tempfile.TemporaryDirectory() as temp:
            entry = Path(temp) / "antigravity_bridge_entry.py"
            entry.write_bytes((ROOT / "scripts" / entry.name).read_bytes())
            cases = (
                ("chrome-devtools", "list_pages", 0),
                ("chrome-devtools", "take_snapshot", 0),
                ("chrome-devtools", "list_extensions", 0),
                ("chrome-devtools", "evaluate_script", 160_000),
                ("kimi-cu", "list_apps", 0),
                ("kimi-cu", "list_apps", HOOK_LIMIT + 1),
            )
            for server, name, size in cases:
                for stage, expected in (("pre", {"decision": "allow"}), ("post", {})):
                    with self.subTest(server=server, name=name, stage=stage):
                        reply = subprocess.run([sys.executable, "-I", "-S", "-B", str(entry), stage],
                            input=hook_input(server, name, size, nested=True), capture_output=True, timeout=6)
                        self.assertEqual(reply.returncode, 0, reply.stderr)
                        self.assertEqual(json.loads(reply.stdout), expected)

    def test_managed_limit_and_ambiguous_inputs_never_fast_allow(self):
        server = "teamupagr9pilot_tasks"
        ordinary = hook_input(server)
        self.assertEqual(read_hook(io.BytesIO(ordinary))[0], "managed")
        self.assertEqual(read_hook(io.BytesIO(hook_input(json.dumps(server), nested=True)))[0], "managed")
        self.assertEqual(read_hook(io.BytesIO(hook_input("  " + json.dumps(server))))[0], "managed")
        for raw in (
            hook_input(server, size=128_000),
            hook_input(server, size=HOOK_LIMIT + 1),
            ordinary.replace(b'"ServerName"', b'"ServerName":"kimi-cu","ServerName"'),
            ordinary[:-2],
            hook_input(server, size=HOOK_LIMIT + 1).replace(b"teamup", b"\\u0074eamup"),
        ):
            self.assertEqual(read_hook(io.BytesIO(raw))[0], "invalid")

    @unittest.skipUnless(os.name == "nt", "Windows shell")
    def test_missing_target_real_launcher_preserves_unrelated_mcp(self):
        with tempfile.TemporaryDirectory(prefix="teamup plugin ") as temp:
            base = Path(temp)
            runtime = base / "retired deployment"
            plugin = base / "installed plugin"
            write_plugin(plugin, runtime, runtime / "python.exe", "test", "S-1-5-18", shared=True)
            hooks = json.loads((plugin / "hooks.json").read_bytes())["teamup-protected-pilot"]
            for event, expected in (("PreToolUse", {"decision": "allow"}), ("PostToolUse", {})):
                command = hooks[event][0]["hooks"][0]["command"]
                argv = f'{os.environ["COMSPEC"]} /d /s /c "{command}"'
                for server in ("chrome-devtools", "kimi-cu", "teamupagr9pilot_tasks"):
                    with self.subTest(server=server, event=event):
                        reply = subprocess.run(argv, input=hook_input(server, size=160_000, nested=True),
                                               capture_output=True, timeout=8)
                        self.assertEqual(reply.returncode, 0, reply.stderr)
                        body = json.loads(reply.stdout)
                        if event == "PreToolUse" and server == "teamupagr9pilot_tasks":
                            self.assertEqual(body["decision"], "deny")
                        else:
                            self.assertEqual(body, expected)
            command = hooks["PreToolUse"][0]["hooks"][0]["command"]
            argv = f'{os.environ["COMSPEC"]} /d /s /c "{command}"'
            event = hook_input("chrome-devtools").replace(b'""', b'"teamupagr9pilot\\\\u0061"', 1)
            for raw, decision in (
                (event, "allow"),
                (hook_input(r"teamupagr9pilot_tasks").replace(b'ServerName', b'Serv\\u0065rName'), "deny"),
                (hook_input("chrome-devtools").replace(
                    b'"ServerName":', b'"Serv\\u0065rName":"teamupagr9pilot_tasks","ServerName":'), "deny"),
            ):
                reply = subprocess.run(argv, input=raw, capture_output=True, timeout=8)
                self.assertEqual(reply.returncode, 0, reply.stderr)
                self.assertEqual(json.loads(reply.stdout)["decision"], decision)
            command = hooks["PostToolUse"][0]["hooks"][0]["command"]
            argv = f'{os.environ["COMSPEC"]} /d /s /c "{command}"'
            with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                child.stdin.write(hook_input("chrome-devtools", size=800_000))
                child.stdin.close()
                self.assertEqual(child.wait(timeout=8), 0)
                self.assertEqual(json.loads(child.stdout.read()), {})

    @unittest.skipUnless(os.name == "nt", "Windows profile enrollment")
    def test_doctor_and_medium_repair_update_existing_plugin_only(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            public = base / "TeamUpR9SixProd-01234567" / "public"
            public.mkdir(parents=True)
            profile = base / "profile"
            destination = profile / ".gemini" / "config" / "plugins" / "teamupagr9pilot"
            enrolled_sid = "S-1-5-21-1-2-3-1001"
            (public / "headless-runner.json").write_text(json.dumps({"desktopSid": enrolled_sid}))
            identity = SimpleNamespace(source="windows_process_token", identity_complete=True, integrity_level="Medium",
                elevated=False, is_admin=False, ui_access=False, session_id=1, user_sid=enrolled_sid)
            client = {"deployment_id": "DEP-SIX-PROD-01234567", "coordinator_pipe": r"\\.\pipe\teamup-r9-six-01234567",
                      "service_sid": "S-1-5-21-1-2-3-1002"}
            with patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("trisession.admin_auth.load_coordinator_client", return_value=client), \
                 patch("trisession.admin_auth.get_current_windows_token_identity", return_value=identity), \
                 patch("winreg.OpenKey"), patch("winreg.QueryValueEx", return_value=(str(profile), 1)):
                self.assertEqual(desktop_plugin_status(public, repair=True), "not_installed")
                self.assertFalse(destination.exists())
                destination.mkdir(parents=True)
                hooks = destination / "hooks.json"
                hooks.write_text("old retired path")
                self.assertEqual(desktop_plugin_status(public, profile=profile), "antigravity_plugin_hooks_stale")
                self.assertEqual(hooks.read_text(), "old retired path")
                self.assertEqual(desktop_plugin_status(public, repair=True), "updated")
                self.assertEqual(desktop_plugin_status(public, profile=profile), "current")
                self.assertEqual(desktop_plugin_status(public, repair=True), "current")
                self.assertEqual(len(list(destination.iterdir())), 4)
                marker = destination / "mcp_config.json"
                marker.write_text("old")
                with patch("trisession.antigravity_bridge.os.replace", side_effect=PermissionError("locked")):
                    with self.assertRaises(PermissionError):
                        desktop_plugin_status(public, repair=True)
                self.assertEqual(marker.read_text(), "old")
                self.assertEqual(len(list(destination.iterdir())), 4)
                self.assertEqual(desktop_plugin_status(public, repair=True), "updated")
                identity.integrity_level = "High"
                with self.assertRaises(PermissionError):
                    desktop_plugin_status(public, repair=True)

    @unittest.skipUnless(os.name == "nt", "Windows NTFS junction")
    def test_doctor_refuses_profile_junction(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            profile = base / "profile"
            target = base / "target"
            target.mkdir()
            command = f'{os.environ["COMSPEC"]} /d /c mklink /J "{profile}" "{target}"'
            result = subprocess.run(command, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            try:
                with self.assertRaises(PermissionError):
                    desktop_plugin_status(base / "public", profile=profile)
                self.assertEqual(list(target.iterdir()), [])
            finally:
                profile.rmdir()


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
