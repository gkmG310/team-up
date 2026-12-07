from contextlib import closing
import base64
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from scripts import teamup_cli
from trisession import cli_session, policy_bridge, worktree_acl
from trisession.snapshot import _public_ref
import test_workbench_p2_api


class TeamUpCliTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_workbench_p2_api.WorkbenchP2ApiTests()
        self.addCleanup(self.fixture.doCleanups)
        self.token = "a" * 64
        self.requests = []
        self.start = {}
        self.pool_context = {}
        self.quota_snapshot = {"pools": {}, "bindings": {}}
        self.export_reply = {"ok": False, "code": "project_export_not_ready"}
        self.admin_reply = {}

        def call(operation, **args):
            self.requests.append((operation, args))
            if operation in ("enqueue_policy_request", "enqueue_controller_switch"):
                if operation in self.admin_reply:
                    return self.admin_reply[operation]
                return {"ok": True, "requestId": f"req-{len(self.requests)}", "state": "pending", "replayed": False}
            if operation == "blueprint_context":
                output = {"ok": True, "baseCommit": "1" * 40, "projectWorkspace": args.get("projectWorkspace")}
                if args.get("includePool"):
                    output["cliReadyRoles"] = ["codex", "dsh", "opencode"]
                    output.update(self.pool_context)
                return output
            if operation == "propose_task":
                request = args["request_id"]
                self.start[request] = {"ok": True, "requestId": request, "state": "pending"}
                return self.start[request]
            if operation == "task_draft_status":
                return self.start.get(args["request_id"], {"ok": False, "code": "task_draft_not_found"})
            if operation == "export_project_bundle":
                return self.export_reply
            if operation == "approval_history_summary":
                return {"ok": True, "items": [], "total": 0}
            return {"ok": True}

        role = {"availableModels": [{"id": "opencode-go/glm-5.3", "supportedEfforts": ["low", "high", "max"]}],
                "selectedModel": "opencode-go/glm-5.3"}
        self.model_roles = {"opencode": role}
        self.server, self.origin, _, self.db = self.fixture._start_server(
            cli_token=self.token, draft_call=call, models_provider=lambda **_: {"roles": self.model_roles},
            quota_pools_provider=lambda **_: self.quota_snapshot, pending_drafts_provider=lambda **_: [],
        )
        self.headers = {"X-TeamUp-CLI-Token": self.token, "Content-Type": "application/json"}
        self.browser = {"Origin": self.origin, "Content-Type": "application/json"}

    def request(self, method, path, data=None, *, headers=None):
        status, body, _ = self.fixture._req(self.server.server_port, method, path, body=data,
                                           headers=self.headers if headers is None else headers)
        self.assertNotIn(self.token.encode(), body)
        return status, json.loads(body)

    def project(self):
        data = {"name": "CLI 项目", "workspace_path": "C:/TeamUpCliExample"}
        status, result = self.request("POST", "/api/projects", data)
        self.assertEqual(status, 201, result)
        return result["project"]["project_id"]

    def spec(self, project):
        return {"requestId": "start-" + "f" * 32, "projectId": project, "leadRole": "codex",
                "spec": {"title": "CLI 测试草案", "goal": "写测试标记", "scope": "只写一个文件",
                         "participants": [{"role": "codex", "paths": [], "summary": "只读汇总"},
                                          {"role": "dsh", "paths": ["docs/mark.txt"], "summary": "写测试标记"}]}}

    def wait_cli(self, *args, port=None):
        local = tempfile.TemporaryDirectory()
        self.addCleanup(local.cleanup)
        session = Path(local.name) / "TeamUp" / "cli-session.json"
        session.parent.mkdir()
        session.write_text(json.dumps({
            "schema": "teamup.cli_session.v1", "port": port or self.server.server_port, "token": self.token,
        }), encoding="utf-8")
        command = [sys.executable, "-I", "-S", "-B", str(Path(teamup_cli.__file__).absolute()), "wait", *args]
        return command, {**os.environ, "LOCALAPPDATA": local.name}

    def wait_cli_result(self, returncode, stdout, stderr, *, expected=0):
        self.assertNotIn(self.token.encode(), stdout + stderr)
        self.assertEqual(stderr, b"")
        self.assertEqual(len(stdout.splitlines()), 1, stdout)
        result = json.loads(stdout.decode("utf-8"))
        self.assertEqual(returncode, expected, result)
        return result

    def invoke_wait(self, *args, expected=0, port=None):
        command, env = self.wait_cli(*args, port=port)
        proc = subprocess.run(command, capture_output=True, env=env, timeout=10)
        return self.wait_cli_result(proc.returncode, proc.stdout, proc.stderr, expected=expected)

    def seed_wait_draft(self, project, digit="f"):
        data = self.spec(project)
        request = data["requestId"] = "start-" + digit * 32
        status, result = self.request("POST", "/api/cli/dispatch", data)
        self.assertEqual(status, 202, result)
        return request

    def set_wait_start(self, request, state, **extra):
        self.start[request] = {"ok": True, "requestId": request, "state": state, **extra}

    def test_browser_and_cli_origin_guards_remain_independent(self):
        for extra in ({"Origin": self.origin}, {"Origin": ""}, {"Sec-Fetch-Site": "same-origin"},
                      {"Sec-Fetch-Site": ""}, {"Host": "localhost"}):
            with self.subTest(extra=extra):
                self.assertEqual(self.request("GET", "/api/projects", headers={**self.headers, **extra})[0], 403)
                self.assertEqual(self.request("POST", "/api/projects", {}, headers={**self.headers, **extra})[0], 403)
        self.assertEqual(self.request("GET", "/api/projects", headers={})[0], 403)

        self.assertEqual(self.request("GET", "/api/projects", headers={"X-TeamUp-CLI-Token": "b" * 64})[0], 403)
        self.assertEqual(self.request("GET", "/api/cli/tasks", headers=self.browser)[0], 403)
        self.assertEqual(self.request("GET", "/api/cli/export?task=TASK-AABBCCDD", headers=self.browser)[0], 403)
        self.assertEqual(self.request("POST", "/api/drafts/approve", {})[0], 403)
        self.assertEqual(self.request("POST", "/api/drafts/approve", {}, headers=self.browser)[0], 404)
        self.assertEqual(self.request("POST", "/api/ops/cli-repin", {})[0], 403)
        self.assertEqual(self.request("GET", "/api/projects", headers=self.browser)[0], 200)
        self.assertEqual(self.requests, [])

    def test_wait_failed_pool_distinguishes_terminal_from_acceptance(self):
        request = self.seed_wait_draft(self.project())
        native = "T-20261205-090000-543210"
        self.set_wait_start(request, "committed", taskId=native, taskFailure="all_cards_failed")
        result = self.invoke_wait("--task", request, "--until", "terminal", "--timeout", "5")
        self.assertEqual((result["event"], result["taskRef"]), ("failed", _public_ref("TASK", native)))
        result = self.invoke_wait("--task", request, "--until", "collect_ready", "--timeout", "5", expected=1)
        self.assertEqual((result["event"], result["code"]), ("failed", "all_cards_failed"))
        code, projects = self.request("GET", "/api/projects", headers=self.browser)
        self.assertEqual((code, projects["taskStates"][_public_ref("TASK", native)]["terminal_state"]), (200, "failed"))

    def test_wait_detects_failed_live_phase_without_a_start_request_link(self):
        task_ref = "TASK-ABCDEF01"
        snapshot = {"projectId": "proj-default", "task": {"id": task_ref,
                    "stage": {"label": "工单已结束 · 未验收"}}, "agents": []}
        server, _, call, _ = self.fixture._start_server(cli_token=self.token, snapshot=snapshot)
        result = self.invoke_wait("--task", task_ref, "--until", "terminal", "--timeout", "1", port=server.server_port)
        self.assertEqual((result["event"], result["taskRef"]), ("failed", task_ref))
        result = self.invoke_wait("--task", task_ref, "--until", "accepted", "--timeout", "1",
                                  expected=1, port=server.server_port)
        self.assertEqual((result["event"], result["code"]), ("failed", "pool_failed"))
        self.assertFalse(any(args.args == ("task_draft_status",) for args in call.call_args_list))

    def test_wait_sse_keeps_browser_origin_gate_and_cli_token_boundary(self):
        path = "/api/events?stream=1&project_id=proj-default"
        for headers in ({}, self.headers, {"X-TeamUp-CLI-Token": "b" * 64}, {"Origin": "https://foreign.invalid"}):
            with self.subTest(headers=list(headers)):
                self.assertEqual(self.request("GET", path, headers=headers)[0], 403)
        for target, extra, status in (
            (path, {"Origin": self.origin}, 403),
            (path, {"Origin": ""}, 403),
            (path, {"Sec-Fetch-Site": "same-origin"}, 403),
            (path, {"X-TeamUp-CLI-Token": "b" * 64}, 403),
            ("/api/events?since=0&project_id=proj-default", {}, 403),
            ("/api/events?stream=1", {}, 403),
        ):
            with self.subTest(target=target, headers=list(extra)), closing(
                HTTPConnection("127.0.0.1", self.server.server_port, timeout=3),
            ) as conn:
                conn.request("GET", "/api/cli/proof?challenge=" + "1" * 64)
                proof = conn.getresponse()
                self.assertEqual(proof.status, 200)
                proof.read()
                conn.request("GET", target, headers={**self.headers, **extra})
                response = conn.getresponse()
                self.assertEqual(response.status, status)
                self.assertNotIn(self.token.encode(), response.read())
        with closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)) as conn:
            conn.request("GET", path, headers=self.browser)
            response = conn.getresponse()
            self.addCleanup(response.close)
            self.assertEqual(response.status, 200)
            self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))
            self.assertEqual(response.readline(), b"event: server_epoch\n")
        self.assertEqual(self.request("GET", "/api/events?since=0", headers=self.browser)[0], 200)

    def test_wait_first_read_covers_queued_committed_and_historical_terminal(self):
        project = self.project()
        request = self.seed_wait_draft(project)
        self.set_wait_start(request, "queued")
        result = self.invoke_wait("--task", request, "--until", "approved", "--timeout", "1")
        self.assertEqual((result["event"], result["taskRef"], result["startState"], result["projectId"]),
                         ("queued", request, "queued", project))
        tid = "T-20261205-090000-abc123"
        ref = _public_ref("TASK", tid)
        self.set_wait_start(request, "committed", taskId=tid)
        result = self.invoke_wait("--task", request, "--until", "approved", "--timeout", "1")
        self.assertEqual((result["event"], result["taskRef"], result["startRequestId"], result["startState"]),
                         ("approved", ref, request, "committed"))
        self.assertEqual(self.invoke_wait("--task", ref, "--until", "approved", "--timeout", "1")["event"],
                         "approved")

        self.set_wait_start(request, "committed", taskId=tid, taskAccepted=True)
        for until in ("accepted", "terminal", "collect_ready"):
            with self.subTest(until=until):
                result = self.invoke_wait("--task", ref, "--until", until, "--timeout", "1")
                self.assertEqual(result["taskRef"], ref)
                if until != "collect_ready":
                    self.assertEqual(result["event"], "accepted")
                self.assertIn("collectReady", result)
                self.assertIn("branches", result)

    def test_wait_rejection_expiry_staleness_and_cancel_fail_or_terminate(self):
        project = self.project()
        for digit, state in zip("abd", ("rejected", "expired", "stale")):
            with self.subTest(state=state):
                request = self.seed_wait_draft(project, digit)
                self.set_wait_start(request, state)
                result = self.invoke_wait("--task", request, "--until", "approved", "--timeout", "1", expected=1)
                self.assertEqual(result["code"], f"draft_{state}")
                terminal = self.invoke_wait("--task", request, "--until", "terminal", "--timeout", "1")
                self.assertEqual(terminal["event"], state)
        for digit, until, state in (("e", "collect_ready", "rejected"), ("c", "accepted", "expired")):
            request = self.seed_wait_draft(project, digit)
            self.set_wait_start(request, state)
            result = self.invoke_wait("--task", request, "--until", until, "--timeout", "1", expected=1)
            self.assertEqual(result["code"], f"draft_{state}")

        request = self.seed_wait_draft(project)
        tid = "T-20261205-090000-535353"
        ref = _public_ref("TASK", tid)
        self.set_wait_start(request, "committed", taskId=tid, taskCancelled=True)
        result = self.invoke_wait("--task", request, "--until", "terminal", "--timeout", "1")
        self.assertEqual((result["event"], result["taskRef"]), ("cancelled", ref))
        for until in ("collect_ready", "accepted"):
            with self.subTest(until=until):
                failure = self.invoke_wait("--task", ref, "--until", until, "--timeout", "1", expected=1)
                self.assertEqual(failure["code"], "task_cancelled")

    def test_wait_collect_ready_reads_live_snapshot_before_completion(self):
        snapshot = {"projectId": "proj-default", "agents": [
            {"id": "dsh", "writeRequired": True, "handedBack": True, "activity": {"state": "returned"}}
        ], "task": {
            "id": "TASK-AABB1234", "stage": {"label": "交回复核"},
            "historyVerification": {"collectReady": True, "summaryReady": True},
        }}
        server, _, _, _ = self.fixture._start_server(
            snapshot=snapshot, draft_call=Mock(return_value={"ok": False}), cli_token=self.token,
        )
        result = self.invoke_wait("--task", "TASK-AABB1234", "--until", "collect_ready", "--timeout", "1",
                                  port=server.server_port)
        self.assertEqual(result["event"], "collect_ready")
        self.assertIs(result["collectReady"], True)
        self.assertEqual(result["phase"], "交回复核")

    def test_wait_collect_ready_fails_when_all_approved_writers_are_blocked(self):
        task = "TASK-AABB1234"
        snapshot = {
            "projectId": "proj-default",
            "task": {"id": task, "stage": {"label": "多端并行执行"},
                     "historyVerification": {"collectReady": True}},
            "agents": [
                {"id": "codex", "writeRequired": False, "activity": {"state": "executing"}},
                {"id": "dsh", "writeRequired": True, "activity": {
                    "state": "needs-verification", "reasonCode": "headless_write_scope_mismatch"}},
                {"id": "antigravity", "writeRequired": True, "activity": {
                    "state": "blocked", "wakeDiagnostic": "headless_bad_model_override"}},
            ],
        }
        agents = snapshot.pop("agents")
        server, _, _, _ = self.fixture._start_server(
            snapshot=snapshot, draft_call=Mock(return_value={"ok": False}), cli_token=self.token,
        )
        snapshot["agents"] = agents
        result = self.invoke_wait("--task", task, "--until", "collect_ready", "--timeout", "5",
                                  port=server.server_port, expected=1)
        self.assertEqual(result["code"], "all_workers_blocked")
        self.assertLess(result["elapsedSeconds"], 2)
        self.assertFalse(result["collectReady"])
        self.assertTrue(all(not row["handedBack"] for row in result["branches"]))
        reasons = {item["role"]: item.get("reasonCode") for item in result["branches"]}
        self.assertEqual(reasons, {"codex": None, "dsh": "headless_write_scope_mismatch",
                                   "antigravity": "headless_bad_model_override"})
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as conn:
            conn.request("GET", "/api/events?since=0",
                         headers={"Origin": f"http://127.0.0.1:{server.server_port}"})
            events = json.loads(conn.getresponse().read())["events"]
        self.assertEqual({event["meta"]["reasonCode"] for event in events if event["kind"] == "worker_blocked"},
                         {"headless_write_scope_mismatch", "headless_bad_model_override"})
        snapshot["agents"][2]["activity"] = {"state": "executing"}
        snapshot["agents"][2]["receipts"] = [{"kind": "claimed", "publicRef": "RCP-12345678"}]
        timeout = self.invoke_wait("--task", task, "--until", "collect_ready", "--timeout", "1",
                                   port=server.server_port, expected=1)
        self.assertEqual(timeout["code"], "wait_timeout")
        self.assertFalse(timeout["collectReady"])
        self.assertFalse(timeout["branches"][2]["handedBack"])

    def test_wait_timeout_and_argument_bounds(self):
        request = self.seed_wait_draft(self.project())
        result = self.invoke_wait("--task", request, "--until", "accepted", "--timeout", "1", expected=1)
        self.assertEqual(result["code"], "wait_timeout")
        self.assertEqual(result["lastState"], "pending")
        self.assertGreaterEqual(result["elapsedSeconds"], 0.9)
        self.assertLess(result["elapsedSeconds"], 2.5)
        for timeout in ("0", "3601", "ten"):
            with self.subTest(timeout=timeout):
                result = self.invoke_wait("--task", request, "--until", "accepted", "--timeout", timeout, expected=1)
                self.assertFalse(result["ok"])
                self.assertNotEqual(result.get("code"), "wait_timeout")
        help_text = self.invoke_wait("--help")["help"]
        for part in ("approved", "collect_ready", "accepted", "terminal", "600", "3600"):
            self.assertIn(part, help_text)

    def test_wait_timeout_limits_a_stalled_initial_status_request(self):
        handler = self.server.RequestHandlerClass
        contacted = threading.Event()
        release = threading.Event()

        def stall(_request, _params):
            contacted.set()
            release.wait(4)

        with patch.object(handler, "_cli_task_wait_get", stall):
            start = time.monotonic()
            try:
                result = self.invoke_wait("--task", "TASK-AABB1234", "--until", "approved", "--timeout", "1",
                                          expected=1)
                self.assertTrue(contacted.is_set())
                self.assertEqual(result["code"], "wait_timeout")
                self.assertLess(time.monotonic() - start, 2.5)
            finally:
                release.set()

    def test_wait_approval_event_wakes_same_proof_connection_before_fallback(self):
        project = self.project()
        request = self.seed_wait_draft(project)
        command, env = self.wait_cli("--task", request, "--until", "approved", "--timeout", "3")
        handler = self.server.RequestHandlerClass
        handshake = {}
        subscribed = threading.Event()
        end_headers = handler.end_headers

        def record_stream(server_request):
            end_headers(server_request)
            if server_request.path.startswith("/api/cli/proof?"):
                handshake[server_request] = "proof"
            elif (server_request.path.startswith("/api/events?")
                  and server_request.headers.get("X-TeamUp-CLI-Token") == self.token):
                handshake["sameConnection"] = handshake.get(server_request) == "proof"
                subscribed.set()

        with patch.object(handler, "end_headers", record_stream):
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            try:
                self.assertTrue(subscribed.wait(2), "wait did not subscribe before approval")
                self.assertTrue(handshake["sameConnection"])
                tid = "T-20261205-090000-123456"
                then = time.monotonic()
                self.set_wait_start(request, "committed", taskId=tid)
                _, body = self.request("GET", f"/api/events?project_id={project}", headers=self.browser)
                self.assertIn("workbench_sync", [item["kind"] for item in body["events"]])
                stdout, stderr = proc.communicate(timeout=2.5)
                self.assertLess(time.monotonic() - then, 2.5)
                result = self.wait_cli_result(proc.returncode, stdout, stderr)
                self.assertEqual((result["event"], result["taskRef"], result["startRequestId"], result["projectId"]),
                                 ("approved", _public_ref("TASK", tid), request, project))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()

    def test_wait_reconnects_and_reads_state_after_stream_disconnect(self):
        request = self.seed_wait_draft(self.project())
        command, env = self.wait_cli("--task", request, "--until", "accepted", "--timeout", "15")
        handler = self.server.RequestHandlerClass
        original = handler._events_get
        connections = []
        reconnected = threading.Event()

        def interrupted_stream(server_request, query):
            if not server_request._cli_request:
                return original(server_request, query)
            connections.append(server_request)
            server_request.close_connection = True
            server_request.send_response(200)
            server_request.send_header("Content-Type", "text/event-stream")
            server_request.send_header("Content-Length", "0")
            server_request.end_headers()
            if len(connections) >= 2:
                reconnected.set()

        with patch.object(handler, "_events_get", interrupted_stream):
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            try:
                self.assertTrue(reconnected.wait(9), "wait did not reconnect to SSE")
                tid = "T-20261205-090000-111111"
                self.set_wait_start(request, "committed", taskId=tid, taskAccepted=True)
                stdout, stderr = proc.communicate(timeout=7)
                result = self.wait_cli_result(proc.returncode, stdout, stderr)
                self.assertEqual((result["event"], result["taskRef"]), ("accepted", _public_ref("TASK", tid)))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()

    def test_cli_pool_preview_binds_real_context_without_creating_a_start_request(self):
        data = self.spec(self.project())
        del data["spec"]["participants"]
        data["spec"]["cards"] = [
            {"cardId": "first-card", "title": "敲一个标记", "eligibleRoles": ["dsh", "opencode"],
             "paths": ["doc/log/**"], "summary": "写标记"},
        ]
        status, preview = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True})
        self.assertEqual(status, 200, preview)
        card, = preview["blueprint"]["cards"]
        self.assertEqual((card["paths"], card["maxAttempts"], card["eligibleRoles"]),
                         (["doc/log"], 3, ["dsh", "opencode"]))
        self.assertEqual(preview["blueprint"]["baseCommit"], "1" * 40)
        self.assertEqual(preview["blueprint"]["projectWorkspace"], "C:/TeamUpCliExample")
        self.assertEqual(preview["blueprint"]["executionModes"], {"codex": "cli", "dsh": "cli", "opencode": "cli"})
        _, listing = self.request("GET", "/api/projects", headers=self.browser)
        self.assertNotIn(data["requestId"], listing["taskStates"])
        status, submitted = self.request("POST", "/api/cli/dispatch", data)
        self.assertEqual((status, submitted["state"]), (202, "pending_approval"), submitted)
        op, draft = self.requests[-1]
        self.assertEqual(op, "propose_task")
        self.assertEqual(draft["cards"], preview["blueprint"]["cards"])
        data["spec"]["cards"][0]["eligibleRoles"] = ["antigravity"]
        status, reply = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True})
        self.assertEqual(status, 200, reply)
        self.assertIn({"code": "pool_cli_role_unavailable", "missingRoles": ["antigravity"]},
                      reply["readiness"]["warnings"])
        data["requestId"] = "start-" + "e" * 32
        status, reply = self.request("POST", "/api/cli/dispatch", data)
        self.assertEqual((status, reply["code"], reply["missingRoles"]),
                         (409, "pool_cli_role_unavailable", ["antigravity"]))
        self.assertTrue(all(args["includePool"] for op, args in self.requests if op == "blueprint_context"))

    def test_dispatch_keeps_saved_agy_variant_effort_without_worker_effort_catalog(self):
        variants = {"claude-sonnet-5-5-xhigh": "xhigh", "claude-opus-5-5-max": "max"}
        self.pool_context = {"controlRole": "codex", "approvalPolicy": "auto",
                             "cliReadyRoles": ["antigravity"],
                             "modelOverrideCatalog": {"antigravity": list(variants)}}
        self.model_roles["antigravity"] = {
            "supportsCliOverride": True,
            "availableModels": [{"id": model, "effortLocked": True, "supportedEfforts": []}
                                for model in variants],
        }
        data = self.spec(self.project())
        del data["spec"]["participants"]
        data["spec"].update(cards=[{"cardId": "fixture-card", "title": "Fixture", "summary": "Fixture",
                                    "eligibleRoles": ["antigravity"], "paths": ["one.py"]}], rescueByLead=False)
        for i, (model, effort) in enumerate(variants.items()):
            with self.subTest(model=model):
                self.assertEqual(self.request("POST", "/api/models/default",
                                              {"role": "antigravity", "model": model, "effort": effort})[0], 200)
                draft = {**data, "requestId": "start-" + f"{i + 1:032x}"}
                status, preview = self.request("POST", "/api/cli/dispatch", {**draft, "dryRun": True})
                self.assertEqual(status, 200, preview)
                status, result = self.request("POST", "/api/cli/dispatch", draft)
                self.assertEqual(status, 202, result)
                wire = next(payload for op, payload in reversed(self.requests) if op == "propose_task")
                self.assertEqual(wire["modelOverrides"], {"antigravity": model})
                self.assertEqual(wire["effortOverrides"], {"antigravity": effort})

    def test_preview_reports_correct_model_family_and_preserves_runtime_blockers(self):
        self.pool_context = {"controlRole": "antigravity", "approvalPolicy": "auto",
                             "cliReadyRoles": ["dsh", "antigravity"], "modelOverrideCatalog": {"antigravity": ["gemini-3"]}}
        self.quota_snapshot = {"pools": {"agy": {"status": "ok", "subPools": [
            {"name": "Gemini", "remainingRatio": 0.64}, {"name": "Claude/GPT", "remainingRatio": 0.0},
            {"name": "Gemini Argon 每周", "remainingRatio": 0.01},
        ]}}, "bindings": {"antigravity": "agy"}}
        data = self.spec(self.project())
        del data["spec"]["participants"]
        data["spec"].update(cards=[{"cardId": "fixture-card", "title": "Fixture",
                                    "eligibleRoles": ["antigravity", "dsh"], "paths": ["one.py"], "summary": "Fixture"}],
                            rescueByLead=False, modelOverrides={"antigravity": "gemini-3"})
        status, preview = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True})
        self.assertEqual(status, 200, preview)
        ready = preview["readiness"]
        self.assertEqual((ready["controlRole"], ready["approvalPolicy"]), ("antigravity", "auto"))
        ag = next(item for item in ready["roles"] if item["role"] == "antigravity")
        self.assertEqual(ag["remainingPercent"], 64)
        self.assertIn({"code": "controller_binding_required", "requested": "codex", "current": "antigravity",
                       "suggestedFlag": "--lead antigravity"},
                      ready["warnings"])
        self.assertEqual([op for op, _ in self.requests], ["blueprint_context"])
        self.model_roles["antigravity"] = {"defaultModel": "gemini-3", "availableModels": [{"id": "gemini-3"}]}
        del data["spec"]["modelOverrides"]
        status, preview = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True, "approvalMode": "auto"})
        self.assertEqual(status, 200, preview)
        ag = next(item for item in preview["readiness"]["roles"] if item["role"] == "antigravity")
        self.assertEqual((ag["modelId"], ag["remainingPercent"]), ("gemini-3", 64))
        self.assertNotIn("approval_mode_mismatch", {item["code"] for item in preview["readiness"]["warnings"]})
        status, preview = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True, "approvalMode": "turbo"})
        self.assertEqual(status, 200, preview)
        self.assertIn({"code": "approval_mode_mismatch", "requested": "turbo", "current": "auto"},
                      preview["readiness"]["warnings"])
        del self.model_roles["antigravity"]
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO workbench_role_models VALUES ('antigravity','gemini-stale','high',1)")
        status, preview = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True})
        self.assertEqual(status, 200, preview)
        ag = next(item for item in preview["readiness"]["roles"] if item["role"] == "antigravity")
        self.assertEqual((ag["modelId"], ag["remainingPercent"]), (None, None))
        self.pool_context = {"controlRole": "codex", "approvalPolicy": "strict"}
        data["spec"]["cards"][0]["eligibleRoles"] = ["zcode"]
        data["spec"]["modelOverrides"] = {"zcode": "fixture"}
        data["spec"]["effortOverrides"] = {"zcode": "high"}
        status, preview = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True})
        self.assertEqual(status, 200, preview)
        self.assertEqual({item["code"] for item in preview["readiness"]["warnings"]}, {
            "pool_cli_policy_required", "zcode_not_enrolled", "pool_cli_role_unavailable", "model_catalog_unverified",
        })

    def test_dsh_sandbox_degradation_is_reported_in_pool_preview(self):
        self.pool_context = {"controlRole": "codex", "approvalPolicy": "auto",
                             "cliReadyRoles": ["opencode", "dsh"], "dshSandboxDegraded": True}
        data = self.spec(self.project())
        del data["spec"]["participants"]
        card = {"cardId": "fixture-card", "title": "Fixture", "summary": "Fixture",
                "eligibleRoles": ["opencode", "dsh"], "paths": ["one.py"], "timeoutSeconds": 2700}
        data["spec"].update(cards=[card], rescueByLead=False)
        status, preview = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True})
        self.assertEqual(status, 200, preview)
        ready = preview["readiness"]
        self.assertIn({"code": "dsh_windows_sandbox_degraded", "role": "dsh"}, ready["warnings"])
        self.assertEqual({role["role"]: role["cliReady"] for role in ready["roles"]},
                         {"opencode": True, "dsh": False})
        self.assertNotIn("propose_task", [op for op, _ in self.requests])
        card["timeoutSeconds"] = 2701
        status, response = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True})
        self.assertEqual(status, 400)
        self.assertEqual((response["code"], response["field"]), ("bad_card_timeout", "timeoutSeconds"))

    def test_retry_failed_writes_exclusive_spec_and_only_previews(self):
        project = self.project()
        request = self.seed_wait_draft(project)
        native = "T-20261205-090000-123456"
        ref = _public_ref("TASK", native)
        spec = {"title": "Retry", "goal": "Retry a failed card", "scope": "Keep the original path",
                "cards": [{"cardId": "failed-card", "title": "Retry", "eligibleRoles": ["dsh"],
                           "paths": ["failed.txt"], "summary": "Retry the original card", "maxAttempts": 2}],
                "rescueByLead": False, "allowPartialAcceptance": True}
        self.set_wait_start(request, "committed", taskId=native, projectId=project, taskFailure="all_cards_failed",
                            retry={"leadRole": "codex", "spec": spec})
        self.assertEqual(self.request("GET", f"/api/cli/tasks?task={ref}&retry_failed=1", headers=self.browser)[0], 403)
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "retry.json"
            command, env = self.wait_cli()
            command[-1:] = ["task", "retry-failed", "--task", ref, "--out", str(out), "--dry-run"]
            self.requests.clear()
            proc = subprocess.run(command, capture_output=True, env=env, timeout=10)
            result = self.wait_cli_result(proc.returncode, proc.stdout, proc.stderr)
            self.assertEqual(json.loads(out.read_bytes()), spec)
            self.assertEqual(result["preview"]["state"], "preview")
            self.assertEqual([op for op, _ in self.requests], ["task_draft_status", "task_draft_status", "blueprint_context"])
            proc = subprocess.run(command, capture_output=True, env=env, timeout=10)
            self.assertEqual(self.wait_cli_result(proc.returncode, proc.stdout, proc.stderr, expected=1)["code"],
                             "retry_output_exists")

    def test_cli_draft_preview_submission_replay_and_web_projection(self):
        project = self.project()
        data = self.spec(project)
        request = data["requestId"]
        status, preview = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True})
        self.assertEqual((status, preview["state"]), (200, "preview"), preview)
        self.assertEqual([op for op, _ in self.requests], ["blueprint_context"])
        _, listing = self.request("GET", "/api/projects", headers=self.browser)
        self.assertNotIn(request, listing["taskStates"])
        status, submitted = self.request("POST", "/api/cli/dispatch", data)
        self.assertEqual((status, submitted["state"]), (202, "pending_approval"), submitted)
        wire = next(args for op, args in self.requests if op == "propose_task")
        self.assertEqual(preview["blueprintDigest"], wire["blueprintDigest"])
        self.assertEqual(wire["projectId"], project)
        self.assertEqual(len([op for op, _ in self.requests if op == "propose_task"]), 1)
        self.assertEqual(self.request("POST", "/api/cli/dispatch", data)[0], 202)
        self.assertEqual(self.request("POST", "/api/cli/dispatch", {**data, "leadRole": "antigravity"})[0], 409)
        self.assertEqual(len([op for op, _ in self.requests if op == "propose_task"]), 1)
        _, listing = self.request("GET", "/api/projects", headers=self.browser)
        self.assertEqual(listing["taskStates"][request]["start_state"], "pending")
        status, result = self.request("POST", f"/api/tasks/{request}/messages", {"body": "CLI 补充", "project_id": project})
        self.assertEqual(status, 201, result)
        self.assertEqual(self.request("POST", f"/api/tasks/{request}/manage",
                                      {"action": "rename", "title": "CLI 已改名", "project_id": project})[0], 200)
        self.assertEqual(self.request("POST", f"/api/tasks/{request}/manage",
                                      {"action": "delete", "project_id": project})[0], 403)
        self.assertEqual(self.request("POST", f"/api/tasks/{request}/manage",
                                      {"action": "archive", "project_id": project})[0], 409)
        _, events = self.request("GET", "/api/events?since=0", headers=self.browser)
        self.assertIn("workbench_sync", [event["kind"] for event in events["events"]])

        tid = "T-20261205-090000-abc123"
        ref = _public_ref("TASK", tid)
        self.start[request] = {"ok": True, "requestId": request, "state": "committed", "taskId": tid}
        self.assertEqual(self.request("POST", "/api/cli/dispatch", data)[1]["taskRef"], ref)
        _, listing = self.request("GET", "/api/projects", headers=self.browser)
        self.assertNotIn(request, listing["taskStates"])
        self.assertEqual(listing["taskStates"][ref]["display_title"], "CLI 已改名")
        _, messages = self.request("GET", f"/api/tasks/{ref}/messages?project_id={project}", headers=self.browser)
        self.assertEqual(len(messages["messages"]), 4)
        self.assertEqual(messages["messages"][-1]["meta"]["source"], "cli_agent")
        self.assertEqual(messages["messages"][-1]["body"], "CLI 补充")
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT task_id FROM task_projects WHERE project_id=?", (project,)).fetchall(), [(ref,)])

    def test_invalid_draft_and_impersonation_do_not_write(self):
        project = self.project()
        data = self.spec(project)
        data["spec"]["participants"][1]["paths"] = ["../outside"]
        self.assertEqual(self.request("POST", "/api/cli/dispatch", data)[0], 400)
        self.assertEqual(self.request("POST", "/api/tasks/blocks/messages", {"body": "unknown", "project_id": project})[0], 404)
        self.assertEqual(self.request("POST", "/api/tasks/TASK-AABB1234/messages",
                                      {"body": "fake", "kind": "worker_handback"})[0], 403)
        self.assertNotIn("propose_task", [op for op, _ in self.requests])

    def test_external_project_custom_spec_preview_is_exact_and_lossless(self):
        project = self.project()
        data = self.spec(project)
        data.update(dryRun=True)
        spec = data["spec"]
        long_path = "backend/" + "x" * 120
        spec.update(goal="甲" * 8000, scope="乙" * 8000)
        spec["participants"].extend([
            {"role": "opencode", "paths": [long_path + "/**"], "summary": "后端"},
            {"role": "kimicode", "paths": ["frontend-v060/"], "summary": "前端"},
        ])
        status, result = self.request("POST", "/api/cli/dispatch", data)
        self.assertEqual(status, 200, result)
        self.assertEqual(self.requests, [("blueprint_context", {"includePool": True, "projectId": project,
                                                                "projectWorkspace": "C:/TeamUpCliExample"})])
        wire = result["blueprint"]
        self.assertEqual((wire["goal"], wire["scope"]), (spec["goal"], spec["scope"]))
        self.assertEqual(wire["exclusivePaths"], {"dsh": ["docs/mark.txt"], "opencode": [long_path],
                                                  "kimicode": ["frontend-v060"]})
        self.assertEqual(set(wire["plan"]), {"dsh", "codex", "opencode", "kimicode"})
        self.assertEqual(wire["projectWorkspace"], "C:/TeamUpCliExample")
        self.assertEqual(wire["baseCommit"], "1" * 40)
        status, saved = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": False})
        self.assertEqual(status, 202, saved)
        status, thread = self.request("GET", f"/api/tasks/{saved['requestId']}/messages?project_id={project}")
        self.assertEqual(status, 200)
        full_text = "".join(entry["body"] for entry in thread["messages"])
        for text in (spec["goal"], spec["scope"], long_path):
            self.assertIn(text, full_text)
        req = lambda: self.request("POST", "/api/cli/dispatch", data)
        for key in ("scope", "goal"):
            saved = spec[key]
            spec[key] += "!"
            self.assertEqual(req()[1]["code"], key + "_too_long_max_8000")
            spec[key] = saved
        for path, code in ((long_path + "y/", "exclusive_path_too_long_max_128"),
                           ("docs/**", "cli_write_paths_overlap"), ("a/*/b", "invalid_exclusive_path"),
                           ("../src", "invalid_exclusive_path"), ("D:/absolute", "invalid_exclusive_path"),
                           ("x\\y", "invalid_exclusive_path"), (".GIT/config", "invalid_exclusive_path"),
                           ("src/con.x", "invalid_exclusive_path")):
            spec["participants"][2]["paths"] = [path]
            self.assertEqual(req()[1]["code"], code)
        del spec["participants"]
        self.assertEqual(req()[1]["code"], "spec_missing_participants")
        data.pop("spec")
        data["prompt"] = "a" * 8001
        self.assertEqual(req()[1]["code"], "prompt_too_long_max_8000")

    def test_external_project_requires_authorized_writer_before_preview_or_submit(self):
        data = self.spec(self.project())
        roles = data["spec"]["participants"]
        roles[1]["paths"] = []
        for plan in (roles[:1], roles):
            data["spec"]["participants"] = plan
            for dry in (True, False):
                status, result = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": dry})
                self.assertEqual((status, result["code"]), (400, "external_write_paths_required"))
        self.assertNotIn("propose_task", [op for op, _ in self.requests])
        roles[0]["paths"] = ["src/main.py"]
        data["spec"]["participants"] = roles[:1]
        status, result = self.request("POST", "/api/cli/dispatch", {**data, "dryRun": True})
        self.assertEqual((status, result["blueprint"]["exclusivePaths"]), (200, {"codex": ["src/main.py"]}))

    def test_export_route_has_no_output_path_or_browser_authority(self):
        path = "/api/cli/export?task=TASK-AABBCCDD&role=dsh"
        self.assertEqual(self.request("GET", path, headers=self.browser)[0], 403)
        self.assertEqual(self.request("GET", path + "&out=elsewhere")[0], 400)
        self.assertEqual(self.requests, [])
        status, blocked = self.request("GET", path)
        self.assertEqual((status, blocked["code"]), (409, "project_export_not_ready"))
        self.assertEqual(self.requests[-1], ("export_project_bundle", {"task_id": "TASK-AABBCCDD", "role": "dsh"}))
        self.export_reply = {"ok": True, "bundleBase64": "aGVsbG8=", "sha256": "f" * 64, "refs": {},
                             "private": "do not return"}
        status, body = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"ok", "bundleBase64", "sha256", "refs"})

    def test_export_has_time_for_protected_worktree_verification(self):
        wb = teamup_cli.Workbench.__new__(teamup_cli.Workbench)
        wb.port, wb.token = self.server.server_port, self.token
        real_connection = teamup_cli.http.client.HTTPConnection
        with patch.object(teamup_cli.http.client, "HTTPConnection", wraps=real_connection) as connection:
            with self.assertRaises(teamup_cli.CliError) as err:
                wb.call("/api/cli/export", query={"task": "TASK-AABBCCDD"})
            self.assertEqual(err.exception.code, "project_export_not_ready")
            self.assertEqual(connection.call_args.kwargs["timeout"], 135)
            wb.call("/api/projects")
            self.assertEqual(connection.call_args.kwargs["timeout"], 35)

    def test_empty_export_selectors_never_export_all(self):
        wb = teamup_cli.Workbench.__new__(teamup_cli.Workbench)
        wb.port, wb.token = self.server.server_port, self.token
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "accepted.bundle"
            for selector in ("--role", "--card"):
                with self.subTest(selector=selector):
                    args = teamup_cli.parser().parse_args(["export", "--task", "TASK-AABBCCDD",
                                                           "--out", str(target), selector, ""])
                    with self.assertRaises(teamup_cli.CliError) as error:
                        teamup_cli.run(args, wb)
                    self.assertEqual(error.exception.code, "invalid_export_query")
                    self.assertFalse(target.exists())
        self.assertNotIn("export_project_bundle", [operation for operation, _ in self.requests])

    def test_retry_out_does_not_enter_a_junction_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            nested = outside / "child"
            nested.mkdir(parents=True)
            link = root / "link"
            if os.name == "nt":
                result = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                                        capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)
            else:
                link.symlink_to(outside, target_is_directory=True)
            try:
                with self.assertRaises(teamup_cli.CliError) as failure:
                    teamup_cli.write_new_file(link / "child/retry.json", b"{}", kind="retry")
                self.assertEqual(failure.exception.code, "invalid_retry_path")
                self.assertEqual(list(nested.iterdir()), [])
            finally:
                if os.name == "nt":
                    link.rmdir()
                else:
                    link.unlink()

    @unittest.skipUnless(os.name == "nt", "requires Win32 directory handles")
    def test_retry_output_holds_ancestor_identity_until_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "original"
            (parent / "child").mkdir(parents=True)
            with teamup_cli._pin_output_ancestors(parent / "child/result.json", "retry"):
                with self.assertRaises(PermissionError):
                    parent.rename(root / "moved")

    def test_export_help_and_exclusive_output(self):
        for command, expected in (("dispatch", ["participants", "modelOverrides", "8000", "/**"]),
                                  ("export", ["git fetch", "--out", "--role"])):
            with self.assertRaises(teamup_cli.HelpRequested) as h:
                teamup_cli.parser().parse_args([command, "--help"])
            for text in expected:
                self.assertIn(text, str(h.exception))
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "accepted.bundle"
            args = teamup_cli.parser().parse_args(["export", "--task", "TASK-12345678", "--out", str(target)])
            payload = b"# v2 git bundle\n" + b"example\n"
            wb = Mock()
            wb.call.return_value = {"ok": True, "bundleBase64": base64.b64encode(payload).decode(),
                                    "sha256": "0" * 64, "refs": {}}
            with self.assertRaises(teamup_cli.CliError) as failure:
                teamup_cli.run(args, wb)
            self.assertEqual(failure.exception.code, "invalid_export_bundle")
            self.assertFalse(target.exists())
            wb.call.return_value["sha256"] = hashlib.sha256(payload).hexdigest().upper()
            self.assertTrue(teamup_cli.run(args, wb)["ok"])
            wb.call.assert_called_with("/api/cli/export", query={"task": "TASK-12345678"})
            with self.assertRaises(teamup_cli.CliError) as failure:
                teamup_cli.run(args, wb)
            self.assertEqual(failure.exception.code, "export_output_exists")
            self.assertEqual(list(Path(tmp).iterdir()), [target])
            self.assertEqual(target.read_bytes(), payload)

    def test_no_credentials_or_body_are_sent_to_a_different_listener(self):
        received = []

        class Replacement(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append({"path": self.path, "token": self.headers.get("X-TeamUp-CLI-Token")})
                self.send_error(404)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Replacement) as replacement:
            thread = threading.Thread(target=replacement.serve_forever, daemon=True)
            thread.start()
            wb = teamup_cli.Workbench.__new__(teamup_cli.Workbench)
            wb.port, wb.token = replacement.server_port, self.token
            try:
                with self.assertRaises(teamup_cli.CliError) as caught:
                    wb.call("/api/cli/dispatch", data={"prompt": "private request text"})
                self.assertEqual(caught.exception.code, "cli_session_stale")
            finally:
                replacement.shutdown()
                thread.join(3)
        self.assertEqual(len(received), 1)
        self.assertIsNone(received[0]["token"])
        self.assertTrue(received[0]["path"].startswith("/api/cli/proof?challenge="))

    def test_committed_projection_merges_a_preexisting_web_rename(self):
        project = self.project()
        data = self.spec(project)
        request = data["requestId"]
        self.assertEqual(self.request("POST", "/api/cli/dispatch", data)[0], 202)
        tid = "T-20261205-090000-abc123"
        ref = _public_ref("TASK", tid)
        from trisession import project_store

        with closing(sqlite3.connect(self.db)) as conn:
            project_store.rename_workbench_task(conn, ref, project, "真实任务已改名")
        self.start[request] = {"ok": True, "requestId": request, "state": "committed", "taskId": tid}
        self.assertEqual(self.request("POST", "/api/cli/dispatch", data)[0], 200)
        _, listing = self.request("GET", "/api/projects", headers=self.browser)
        self.assertEqual(listing["taskStates"][ref]["display_title"], "真实任务已改名")
        self.assertNotIn(request, listing["taskStates"])

    def test_real_cli_json_and_all_command_families(self):
        with tempfile.TemporaryDirectory() as raw:
            local = Path(raw)
            (local / "TeamUp").mkdir()
            (local / "TeamUp/cli-session.json").write_text(json.dumps({
                "schema": "teamup.cli_session.v1", "port": self.server.server_port, "token": self.token,
            }), encoding="utf-8")
            env = {**os.environ, "LOCALAPPDATA": raw}
            cli = Path(teamup_cli.__file__).absolute()

            def invoke(*args, expected=0):
                r = subprocess.run([sys.executable, "-I", "-S", "-B", str(cli), *args], capture_output=True,
                                   timeout=30, env=env)
                self.assertNotIn(self.token.encode(), r.stdout + r.stderr)
                out = json.loads(r.stdout.decode("utf-8"))
                self.assertEqual(r.returncode, expected, out)
                self.assertEqual(r.stderr, b"")
                return out

            self.assertTrue(invoke("status")["ok"])
            project = invoke("projects", "create", "--name", "产品 CLI", "--workspace", "C:/Test")["project"]["project_id"]
            self.assertTrue(invoke("projects", "list")["ok"])
            self.assertIn("opencode", invoke("models", "list", "--role", "opencode")["roles"])
            self.assertTrue(invoke("models", "set", "--role", "opencode", "--mode", "cli")["ok"])
            self.assertEqual(invoke("dispatch", "--project", project, "--prompt", "让 DSH 写一行说明",
                                    "--dry-run")["state"], "preview")
            self.assertTrue(invoke("task", "list", "--project", project)["ok"])
            self.assertEqual(invoke("task", "status", "--task", "TASK-AABB1234")["task"]["taskRef"], "TASK-AABB1234")
            self.assertFalse(invoke("diff", "--task", "wrong", "--role", "dsh", "--text", expected=1)["ok"])
            self.assertTrue(invoke("quota", "refresh")["ok"])
            self.assertFalse(invoke(self.token, expected=1)["ok"])

    def test_cli_policy_set_and_controller_set_queue_high_il_and_reject_bad_tokens(self):
        # 1. Forged CLI token and mixed Origin/Sec-Fetch-Site rejected on both admin endpoints
        for path, body in (
            ("/api/policy/request", {"target_policy": "turbo"}),
            ("/api/lead/controller/request", {"target_role": "antigravity"}),
        ):
            self.assertEqual(
                self.request("POST", path, body,
                             headers={"X-TeamUp-CLI-Token": "b" * 64, "Content-Type": "application/json"})[0],
                403,
            )
            for extra in ({"Origin": self.origin}, {"Sec-Fetch-Site": "same-origin"}):
                self.assertEqual(
                    self.request("POST", path, body, headers={**self.headers, **extra})[0],
                    403,
                )

        # 2. Real HTTP integration with valid CLI token against self.server
        st, body = self.request(
            "POST", "/api/policy/request",
            {"target_policy": "turbo", "requested_by": "workbench", "reason": "from cli"},
            headers={**self.headers, "Idempotency-Key": "cli-policy-real-1"},
        )
        self.assertEqual(st, 202, body)
        self.assertEqual(body["targetPolicy"], "turbo")
        self.assertTrue(body["requiresHighIl"])
        op, kwargs = self.requests[-1]
        self.assertEqual(op, "enqueue_policy_request")
        self.assertEqual(kwargs["requested_by"], "cli")
        self.assertEqual(kwargs["idempotency_key"], "cli-policy-real-1")

        # Invalid Idempotency-Key header & non-string body idempotency_key -> 400 (never 500/503)
        self.assertEqual(
            self.request("POST", "/api/policy/request", {"target_policy": "turbo"},
                         headers={**self.headers, "Idempotency-Key": "bad key!"})[0],
            400,
        )
        self.assertEqual(
            self.request("POST", "/api/lead/controller/request",
                         {"target_role": "antigravity", "idempotency_key": 123})[0],
            400,
        )

        # Coordinator error mapping: approval_bad_request -> 400, target_binding_required -> 409, replay approved -> applied=True
        self.admin_reply["enqueue_policy_request"] = {"ok": False, "code": "approval_bad_request"}
        self.assertEqual(self.request("POST", "/api/policy/request", {"target_policy": "turbo"})[0], 400)
        self.admin_reply["enqueue_policy_request"] = {"ok": True, "requestId": "pol-done", "state": "approved", "replayed": True}
        st_rep, body_rep = self.request("POST", "/api/policy/request", {"target_policy": "turbo"})
        self.assertEqual(st_rep, 202)
        self.assertTrue(body_rep["applied"])
        self.assertEqual(body_rep["status"], "approved")
        del self.admin_reply["enqueue_policy_request"]

        self.admin_reply["enqueue_controller_switch"] = {"ok": False, "code": "target_binding_required"}
        self.assertEqual(
            self.request("POST", "/api/lead/controller/request", {"target_role": "antigravity"})[0],
            409,
        )
        del self.admin_reply["enqueue_controller_switch"]

        # 3. Real CLI Workbench end-to-end (case normalization, unprefixed retry key without double-prefixing)
        with tempfile.TemporaryDirectory() as raw:
            local = Path(raw)
            (local / "TeamUp").mkdir()
            (local / "TeamUp/cli-session.json").write_text(json.dumps({
                "schema": "teamup.cli_session.v1", "port": self.server.server_port, "token": self.token,
            }), encoding="utf-8")
            with patch.dict(os.environ, {"LOCALAPPDATA": raw}):
                live_wb = teamup_cli.Workbench()
            res_pol_auto = teamup_cli.run(teamup_cli.parser().parse_args(["policy", "set", "--policy", "TURBO"]), live_wb)
            self.assertFalse(res_pol_auto["idempotencyKey"].startswith("cli-policy-"))
            first_pol_idem = self.requests[-1][1]["idempotency_key"]
            teamup_cli.run(
                teamup_cli.parser().parse_args(["policy", "set", "--policy", "turbo", "--idempotency-key", res_pol_auto["idempotencyKey"]]),
                live_wb,
            )
            self.assertEqual(self.requests[-1][1]["idempotency_key"], first_pol_idem)

            res_ctrl_auto = teamup_cli.run(
                teamup_cli.parser().parse_args(["controller", "set", "--role", "ANTIGRAVITY", "--project", "proj-demo"]),
                live_wb,
            )
            self.assertEqual(res_ctrl_auto["targetRole"], "antigravity")
            self.assertFalse(res_ctrl_auto["idempotencyKey"].startswith("cli-ctrl-"))
            first_ctrl_idem = self.requests[-1][1]["idempotency_key"]
            teamup_cli.run(
                teamup_cli.parser().parse_args([
                    "controller", "set", "--role", "antigravity", "--project", "proj-demo",
                    "--idempotency-key", res_ctrl_auto["idempotencyKey"],
                ]),
                live_wb,
            )
            self.assertEqual(self.requests[-1][1]["idempotency_key"], first_ctrl_idem)

            # Boundary: 112-char key passes, 113-char and CRLF rejected, --project "" rejected
            teamup_cli.run(
                teamup_cli.parser().parse_args(["policy", "set", "--policy", "strict", "--idempotency-key", "a" * 112]),
                live_wb,
            )
            self.assertEqual(len(self.requests[-1][1]["idempotency_key"]), len("cli-policy-") + 112)
            with self.assertRaises(teamup_cli.CliError) as too_long:
                teamup_cli.run(
                    teamup_cli.parser().parse_args(["policy", "set", "--policy", "strict", "--idempotency-key", "a" * 113]),
                    live_wb,
                )
            self.assertEqual(too_long.exception.code, "invalid_idempotency_key")
            with self.assertRaises(teamup_cli.CliError) as crlf:
                live_wb.call("/api/policy/request", data={"target_policy": "strict"}, idempotency_key="abc1\r\nX-Bad: 1")
            self.assertEqual(crlf.exception.code, "invalid_idempotency_key")
            with self.assertRaises(teamup_cli.CliError) as empty_proj:
                teamup_cli.run(
                    teamup_cli.parser().parse_args(["controller", "set", "--role", "antigravity", "--project", ""]),
                    live_wb,
                )
            self.assertEqual(empty_proj.exception.code, "bad_project_id")

        # 4. alreadyCurrent short-circuit (only when --idempotency-key omitted) and null statusCard guard
        wb = Mock()
        wb.call.side_effect = [
            {"statusCard": {"approvalPolicy": "auto", "controlRole": "codex"}},
            {"statusCard": {"approvalPolicy": "auto", "controlRole": "codex"}},
            {"statusCard": None},
            {"ok": True, "requestId": "pol-null", "state": "pending", "target_policy": "turbo"},
        ]
        res_same = teamup_cli.run(teamup_cli.parser().parse_args(["policy", "set", "--policy", "default"]), wb)
        self.assertTrue(res_same["alreadyCurrent"])
        res_ctrl_same = teamup_cli.run(teamup_cli.parser().parse_args(["controller", "set", "--role", "codex"]), wb)
        self.assertTrue(res_ctrl_same["alreadyCurrent"])
        res_null = teamup_cli.run(teamup_cli.parser().parse_args(["policy", "set", "--policy", "turbo"]), wb)
        self.assertEqual(res_null["requestId"], "pol-null")

    def test_workbench_js_syncs_server_policy_and_controller_over_stale_localstorage(self):
        wb_js = Path(teamup_cli.__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js"
        src = wb_js.read_text(encoding="utf-8")
        self.assertNotIn("else if (!approvalTier) {\n        approvalTier = snapPolicy;", src)
        self.assertIn("if (live && snapPolicy)", src)
        self.assertIn("confirmedControlRole = snapLead;", src)
        self.assertIn('postAdminRequest("/api/lead/controller/request"', src)
        self.assertIn('opsLeadTargetSelect.value = snapLead === "codex" ? "antigravity" : "codex"', src)
        self.assertIn("const seq = ++policyRequestSeq;", src)
        self.assertIn("const seq = ++leadRequestSeq;", src)
        self.assertNotIn('leadSelect?.addEventListener("change", () => updateComposerModelUi())', src)
        chk = subprocess.run(["node", "--check", str(wb_js)], capture_output=True, text=True, timeout=15)
        self.assertEqual(chk.returncode, 0, chk.stderr)


@unittest.skipUnless(os.name == "nt", "Windows NTFS ACL contract")
class CliSessionAclTests(unittest.TestCase):
    def test_file_acl_and_reparse_rejection(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            script = Path(teamup_cli.__file__).absolute()
            sid = cli_session.paths._current_user_sid()
            with patch.dict(os.environ, {"LOCALAPPDATA": raw}), patch.object(cli_session, "verify_protected_path", return_value=True):
                cli_session.publish(8766, "DEP-SIX-PROD-test", "a" * 64, script)
                for name in ("cli-session.json", "teamup.cmd"):
                    with worktree_acl._open(root / "TeamUp" / name, access=0x20000) as (h, _):
                        owner, protected, entries = worktree_acl._read_acl(h)
                    self.assertEqual(owner, sid)
                    self.assertTrue(protected)
                    self.assertEqual(set(entries), {(sid, 0x1F01FF, 0), ("S-1-5-18", 0x1F01FF, 0)})
                other = root / "other"
                other.mkdir()
                link = other / "TeamUp"
                r = subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(root / "TeamUp")],
                                   capture_output=True, timeout=10)
                self.assertEqual(r.returncode, 0)
                try:
                    with patch.dict(os.environ, {"LOCALAPPDATA": str(other)}):
                        with self.assertRaises(PermissionError):
                            cli_session.publish(8766, "DEP-SIX-PROD-test", "b" * 64, script)
                finally:
                    link.rmdir()

    def test_approval_readiness_requires_the_matching_running_high_task(self):
        public = Path("C:/ProgramData/TeamUpExample/public")
        executable = str(public.parent / "approval-package/runtime/python.exe")
        reg = {"protected": True, "pid": 1234, "hwnd": 4567, "title": policy_bridge.WINDOW_TITLE,
               "creation_time": 134409191594492429, "executable_path": executable,
               "registration_path": str(public / "approval-window.json")}
        task = {"state": 4, "level": 1, "logon": 3, "result": 0x41301,
                "started": 134409191590000000, "executable": executable,
                "principal": "S-1-5-21-1-2-3-500", "current": "S-1-5-21-1-2-3-500"}
        with (patch.object(policy_bridge, "_verify_high_il_process", return_value=(False, "identity_unverified")),
              patch.object(policy_bridge, "verify_protected_path", return_value=True),
              patch.object(policy_bridge.subprocess, "run") as run):
            for change in ({"state": 3}, {"level": 0}, {"logon": 2}, {"result": 5},
                           {"started": task["started"] - 40 * 10_000_000},
                           {"principal": "S-1-5-18"}, {"executable": "C:/Windows/notepad.exe"}, {}):
                with self.subTest(change=change):
                    run.return_value.stdout = json.dumps({**task, **change}).encode()
                    self.assertEqual(policy_bridge.approval_readiness(reg, public),
                                     "unverified" if change else "verified_scheduled_task")


if __name__ == "__main__":
    unittest.main()
