"""End-to-end tests for BE-10 workbench HTTP APIs and High IL approval window integration."""
from __future__ import annotations

from contextlib import ExitStack
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from scripts import approval_window
from test_shared_board import load_window
from trisession import chat_events, policy_bridge


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


class WorkbenchP2ApiTests(unittest.TestCase):
    def test_kimi_subscription_action_opens_only_the_fixed_url_on_the_active_desktop(self):
        window = load_window()
        with patch(__name__ + ".load_window", return_value=window):
            server, origin, _, _ = self._start_server()
        port = server.server_port
        headers = {"Origin": origin, "Content-Type": "application/json"}
        path = "/api/ops/kimi-subscription"
        if window.os.name != "nt":
            self.assertEqual(self._req(port,"POST",path,body={},headers=headers)[0],403)
            return
        with (patch.object(window.os,"startfile") as start,
              patch.object(window,"get_current_windows_token_identity",return_value=Mock(session_id=3)),
              patch("trisession.cc_switch_engine._medium_desktop_identity",return_value=True) as medium,
              patch("trisession.admin_auth.active_console_session_id",return_value=3) as active):
            self.assertEqual(self._req(port,"POST",path,body={},headers={**headers,"Origin":"https://example.org"})[0],403)
            self.assertEqual(self._req(port,"POST",path,body={"url":"https://example.org"},headers=headers)[0],400)
            active.return_value=9
            self.assertEqual(self._req(port,"POST",path,body={},headers=headers)[0],403)
            active.return_value=3
            medium.return_value=False
            self.assertEqual(self._req(port,"POST",path,body={},headers=headers)[0],403)
            start.assert_not_called()
            medium.return_value=True
            self.assertEqual(self._req(port,"POST",path,body={},headers=headers)[0],200)
            start.assert_called_once_with("https://www.kimi.com/settings/subscription","open")

    def test_zcode_effort_preference_can_only_target_the_verified_default_model(self):
        role = {
            "defaultModel": "pinned-model", "supportsCliOverride": False, "supportsEffortOverride": True,
            "availableModels": [
                {"id": "pinned-model", "supportedEfforts": ["low", "max"], "effortLocked": False},
                {"id": "other-model", "supportedEfforts": ["low", "max"], "effortLocked": True},
            ],
        }
        server, origin, _, _ = self._start_server(models_provider=lambda **_: {"roles": {"zcode": role}})
        port = server.server_port
        headers = {"Origin": origin, "Content-Type": "application/json"}
        path = "/api/models/default"
        for model, effort, status in [
            ("pinned-model", None, 409), ("other-model", "max", 409),
            ("pinned-model", "ultra", 400), ("pinned-model", "max", 200),
        ]:
            with self.subTest(model=model, effort=effort):
                self.assertEqual(self._req(port, "POST", path, body={
                    "role": "zcode", "model": model, "effort": effort,
                }, headers=headers)[0], status)
        def catalog():
            return json.loads(self._req(port, "GET", "/api/models", headers=headers)[1])["roles"]["zcode"]
        self.assertEqual(catalog()["selectedEffort"], "max")
        self.assertTrue(catalog()["workbenchEffortOverride"])
        role["availableModels"][0]["supportedEfforts"] = ["low", "high"]
        self.assertFalse(catalog()["workbenchEffortOverride"])
        role["stale"] = True
        self.assertEqual(self._req(port, "POST", path, body={
            "role": "zcode", "model": None, "effort": None,
        }, headers=headers)[0], 200)

    def test_browser_blueprint_keeps_saved_agy_effort_when_registered_levels_are_missing(self):
        role = "antigravity"
        model = "claude-opus-5-5-max"
        context = {"ok": True, "baseCommit": "1" * 40, "modelOverrideCatalog": {role: [model]}}

        def draft_call(op, **args):
            if op == "blueprint_context":
                return context
            if op == "register_blueprint_revision":
                return {"ok": True, "revision": args["revision"], "blueprintDigest": args["blueprintDigest"]}
            return {"ok": False}

        catalog = {"roles": {role: {"supportsCliOverride": True,
                                    "availableModels": [{"id": model, "effortLocked": True, "supportedEfforts": []}]}}}
        with tempfile.TemporaryDirectory() as config:
            server, origin, _, _ = self._start_server(shared_config_dir=Path(config), draft_call=draft_call,
                                                       models_provider=lambda **_: catalog)
            headers = {"Origin": origin, "Content-Type": "application/json"}
            status, raw, _ = self._req(server.server_port, "POST", "/api/models/default", headers=headers,
                                       body={"role": role, "model": model, "effort": "max"})
            self.assertEqual(status, 200, raw)
            payload = {"prompt": "Use Antigravity to implement src/worktrees/antigravity_slice_1.py",
                       "leadRole": "codex", "strategyId": "dual"}
            status, raw, _ = self._req(server.server_port, "POST", "/api/lead/blueprint", headers=headers, body=payload)
            self.assertEqual(status, 200, raw)
            blueprint = json.loads(raw)["blueprint"]
            self.assertEqual(blueprint["executionModes"][role], "cli")
            self.assertEqual(blueprint["modelOverrides"].get(role), model)
            self.assertEqual(blueprint["effortOverrides"].get(role), "max")
            context["modelOverrideCatalog"] = {}
            status, raw, _ = self._req(server.server_port, "POST", "/api/lead/blueprint", headers=headers, body=payload)
            self.assertEqual(status, 200, raw)
            self.assertNotIn(role, json.loads(raw)["blueprint"].get("modelOverrides", {}))

    def test_runtime_mode_preference_is_per_host_and_frozen_on_first_dispatch_request(self):
        def draft_call(op, **payload):
            if op == "propose_task":
                submissions.append(payload)
                return {"ok": True, "state": "pending", "requestId": payload["request_id"]}
            return {"ok": False}

        submissions = []
        with tempfile.TemporaryDirectory() as folder:
            server, origin, _, _ = self._start_server(draft_call=draft_call, shared_config_dir=Path(folder))
            port = server.server_port
            headers = {"Origin": origin, "Content-Type": "application/json"}
            _, raw, _ = self._req(port, "GET", "/api/hosts/mode", headers=headers)
            self.assertEqual(set(json.loads(raw)["roles"]), {"codex", "dsh", "opencode", "antigravity", "kimicode", "zcode"})
            self.assertEqual(json.loads(raw)["roles"]["dsh"]["mode"], "cli")
            self.assertEqual(self._req(port, "POST", "/api/hosts/mode", body={
                "role": "kimiwork", "mode": "cli",
            }, headers=headers)[0], 400)
            self.assertEqual(self._req(port, "POST", "/api/hosts/mode", body={
                "role": "dsh", "mode": "desktop",
            }, headers={**headers, "Origin": "http://unknown.test"})[0], 403)
            draft = {"request_id": "start-" + "c" * 32, "title": "执行方式固定", "scope": "只写标记",
                     "plan": {"codex": "主控", "dsh": "改一行"}}
            self.assertEqual(self._req(port, "POST", "/api/drafts/propose", body=draft, headers=headers)[0], 202)
            self.assertEqual(self._req(port, "POST", "/api/hosts/mode", body={
                "role": "dsh", "mode": "desktop",
            }, headers=headers)[0], 200)
            self.assertEqual(self._req(port, "POST", "/api/drafts/propose", body=draft, headers=headers)[0], 202)
            self.assertEqual(self._req(port, "POST", "/api/drafts/propose", body={
                **draft, "request_id": "start-" + "d" * 32,
            }, headers=headers)[0], 202)
            self.assertEqual([item["executionModes"] for item in submissions],
                             [{"dsh": "cli"}, {"dsh": "cli"}, {"dsh": "desktop"}])

    def test_rename_uses_native_snapshot_project_before_a_saved_task_state_exists(self):
        server, origin, _, _ = self._start_server(snapshot={
            "projectId": "proj-other", "task": {"id": "TASK-AABB1234", "title": "原始名称"},
        })
        port = server.server_port
        headers = {"Origin": origin, "Content-Type": "application/json"}
        self.assertEqual(self._req(port, "POST", "/api/projects", body={
            "project_id": "proj-other", "name": "Other", "workspace_path": "D:/Other",
        }, headers=headers)[0], 201)
        path = "/api/tasks/TASK-AABB1234/manage"
        body = {"action": "rename", "projectId": "proj-other", "title": "本地名称"}
        self.assertEqual(self._req(port, "POST", path, body={**body, "projectId": "proj-default"}, headers=headers)[0], 409)
        self.assertEqual(self._req(port, "POST", path, body=body, headers=headers)[0], 200)

    def test_rename_uses_project_of_the_selected_secondary_active_wave(self):
        server, origin, _, _ = self._start_server(snapshot={
            "projectId": "proj-default", "task": {"id": "TASK-AABB1234", "title": "Current wave"},
            "activeTasks": [{"taskRef": "TASK-AABB1235", "projectId": "proj-other"}],
        })
        port = server.server_port
        headers = {"Origin": origin, "Content-Type": "application/json"}
        self.assertEqual(self._req(port, "POST", "/api/projects", body={
            "project_id": "proj-other", "name": "Other", "workspace_path": "D:/Other",
        }, headers=headers)[0], 201)
        path = "/api/tasks/TASK-AABB1235/manage"
        request = {"action": "rename", "projectId": "proj-other", "title": "Secondary wave"}
        self.assertEqual(self._req(port, "POST", path, body={**request, "projectId": "proj-default"}, headers=headers)[0], 409)
        self.assertEqual(self._req(port, "POST", path, body=request, headers=headers)[0], 200)

    def test_credential_login_receipt_tracks_process_once_and_requires_local_origin(self):
        window = load_window()
        child = Mock()
        child.poll.side_effect = [None, None, 0]
        with (patch(__name__ + ".load_window", return_value=window),
              patch.object(window, "_start_official_login", return_value=child) as start):
            server, origin, _, _ = self._start_server(
                quota_pools_provider=lambda **opts: {"pools": {
                    "kimi": {"reauthRole": "kimicode", "reauthRegion": "mainland-cn"},
                }},
            )
            port = server.server_port
            headers = {"Origin": origin, "Content-Type": "application/json"}
            path = "/api/ops/credential-dialog"
            body = {"role": "kimicode", "poolId": "kimi", "region": "global"}
            status, raw, _ = self._req(port, "POST", path, body=body, headers=headers)
            self.assertEqual(status, 202)
            receipt = json.loads(raw)["loginReceipt"]
            self.assertRegex(receipt, r"^login-[a-f0-9]{24}$")
            status, raw, _ = self._req(port, "POST", path, body=body, headers=headers)
            self.assertEqual((status, json.loads(raw)["loginReceipt"]), (202, receipt))
            start.assert_called_once_with("kimicode", None, "global")
            query = path + "?receipt=" + receipt
            self.assertEqual(self._req(port, "GET", query, headers={**headers, "Origin": "http://unknown.test"})[0], 403)
            for state in ("active", "completed"):
                status, raw, _ = self._req(port, "GET", query, headers=headers)
                self.assertEqual((status, json.loads(raw)["state"]), (200, state))

    def test_kimi_managed_authorization_ignores_cached_status_and_binds_explicit_confirmation(self):
        window = load_window()
        profile = Mock(region="mainland-cn")
        pool_id = window.kimi_renewal.POOL_ID
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)

        def run(_public, _region, mode, capture, _cancelled):
            self.assertEqual(mode, "switch")
            capture.feed("stderr", b"Opening browser for Kimi device login: https://www.kimi.com/code/authorize_device?user_code=1234-ABCD\n")
            capture.feed("stderr", b"If the browser did not open, paste the URL above and enter code: 1234-ABCD\n")
            capture.feed("stdout", b"refresh_token: mock-secret-not-for-browser\n")
            started.set()
            finish.wait(timeout=4)
            return True

        with (tempfile.TemporaryDirectory() as folder,
              patch(__name__ + ".load_window", return_value=window),
              patch.object(window.quota_pool, "managed_kimi_available", return_value=True),
              patch.object(window.kimi_renewal, "managed_profile", return_value=profile),
              patch.object(window.kimi_renewal, "due_for_renewal", return_value=True),
              patch.object(window, "_run_managed_kimi_login", side_effect=run) as launch):
            snap = {"pools": {pool_id: {"status": "ok", "subPools": [{"pct": 90}]}}}
            server, origin, _, _ = self._start_server(
                shared_config_dir=Path(folder), quota_pools_provider=lambda **_: snap,
            )
            headers = {"Origin": origin, "Content-Type": "application/json"}
            path = "/api/ops/credential-dialog"

            def post(data):
                status, raw, _ = self._req(server.server_port, "POST", path, body=data, headers=headers)
                return status, json.loads(raw)

            body = {"role": "KIMICODE ", "poolId": pool_id, "mode": "switch"}
            self.assertEqual(post({**body, "poolId": "different-account"})[0], 409)
            status, challenge = post(body)
            self.assertEqual((status, challenge["state"]), (200, "confirmation_required"))
            snap["pools"][pool_id] = {"status": "refresh_pending", "reauthRole": "kimicode"}
            _, raw, _ = self._req(server.server_port, "GET", "/api/quota-pools", headers=headers)
            self.assertNotIn("kimiRenewal", json.loads(raw))
            snap["pools"][pool_id] = {"status": "ok", "subPools": [{"pct": 90}]}
            launch.assert_not_called()
            proof = {**body, "confirmation": challenge["confirmation"]}
            self.assertEqual(post({**proof, "region": "global"})[0], 409)
            status, state = post(proof)
            self.assertTrue(started.wait(timeout=2))
            self.assertEqual((status, state["state"]), (202, "active"))
            self.assertEqual(post(proof)[0], 409)
            uri = path + "?receipt=" + state["loginReceipt"]
            _, raw, _ = self._req(server.server_port, "GET", uri, headers=headers)
            state = json.loads(raw)
            self.assertEqual(state["userCode"], "1234-ABCD")
            self.assertEqual(state["verificationUrl"], "https://www.kimi.com/code/authorize_device")
            self.assertNotIn("mock-secret-not-for-browser", json.dumps(state))
            finish.set()
            for _ in range(40):
                _, raw, _ = self._req(server.server_port, "GET", uri, headers=headers)
                state = json.loads(raw)
                if state["state"] == "completed":
                    break
                time.sleep(0.02)
            self.assertEqual((state["state"], state["renewed"], state["quotaRefreshed"]), ("completed", True, True))
            self.assertNotIn("userCode", state)
            self.assertEqual(post(proof)[0], 409)
            launch.assert_called_once()

    def test_kimi_quota_get_and_manual_refresh_share_one_managed_renewal(self):
        window = load_window()
        pool_id = window.kimi_renewal.POOL_ID
        started, finish, reread = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(finish.set)

        def run(_public, _region, mode, _capture, _cancelled):
            self.assertEqual(mode, "renew")
            started.set()
            finish.wait(timeout=4)
            return True

        def quotas(**kwargs):
            if kwargs["force_refresh"] and finish.is_set():
                reread.set()
            return {"pools": {pool_id: {"status": "refresh_pending", "reauthRole": "kimicode"}}}

        with (tempfile.TemporaryDirectory() as folder,
              patch(__name__ + ".load_window", return_value=window),
              patch.object(window.quota_pool, "managed_kimi_available", return_value=True) as managed,
              patch.object(window.kimi_renewal, "managed_profile", return_value=Mock(region="mainland-cn")),
              patch.object(window.kimi_renewal, "due_for_renewal", return_value=True) as due,
              patch.object(window, "_run_managed_kimi_login", side_effect=run) as launch):
            server, origin, _, _ = self._start_server(
                shared_config_dir=Path(folder), quota_pools_provider=quotas,
            )
            headers = {"Origin": origin, "Content-Type": "application/json"}
            path = "/api/quota-pools"

            def refresh(body):
                status, raw, _ = self._req(server.server_port, "POST", path + "/refresh", body=body, headers=headers)
                self.assertEqual(status, 200)
                return json.loads(raw)

            def get():
                status, raw, _ = self._req(server.server_port, "GET", path, headers=headers)
                self.assertEqual(status, 200)
                return json.loads(raw)

            self.assertNotIn("kimiRenewal", refresh({"roles": ["codex"]}))
            due.assert_not_called()
            managed.return_value = False
            self.assertNotIn("kimiRenewal", get())
            launch.assert_not_called()
            managed.return_value = True
            handler = object.__new__(server.RequestHandlerClass)
            preview = handler._get_quota_pools_snapshot(cache_only=True)
            self.assertNotIn("kimiRenewal", preview)
            status, _, _ = self._req(server.server_port, "POST", "/api/ops/credential-dialog",
                                     body={"role": "zcode", "poolId": pool_id}, headers=headers)
            self.assertEqual(status, 409)
            due.assert_not_called()
            launch.assert_not_called()
            due.return_value = False
            self.assertEqual(get()["kimiRenewal"]["errorCode"], "kimi_renewal_required")
            launch.assert_not_called()
            due.return_value = True
            first = get()["kimiRenewal"]
            self.assertTrue(started.wait(timeout=2))
            self.assertEqual(first["state"], "active")
            self.assertEqual(refresh({})["kimiRenewal"]["loginReceipt"], first["loginReceipt"])
            finish.set()
            self.assertTrue(reread.wait(timeout=2))
            get()
            refresh({"force": True})
            launch.assert_called_once()

    def test_rename_persists_display_title_without_changing_snapshot_or_scope(self):
        server, origin, call, _ = self._start_server()
        port = server.server_port
        headers = {"Origin": origin, "Content-Type": "application/json"}
        self.assertEqual(self._req(port, "POST", "/api/projects", body={
            "project_id": "proj-other", "name": "Other", "workspace_path": "D:/Other",
        }, headers=headers)[0], 201)
        route = "/api/tasks/live%3ATASK-AABB1234/manage"
        body = {"action": "rename", "projectId": "proj-default", "title": "独立工作台标题"}
        self.assertEqual(self._req(port, "POST", route, body={**body, "projectId": "proj-other"}, headers=headers)[0], 409)
        self.assertEqual(self._req(port, "POST", "/api/tasks/TASK-UNKNOWN/manage", body=body, headers=headers)[0], 404)
        self.assertEqual(self._req(port, "POST", route, body={**body, "title": " "}, headers=headers)[0], 400)
        self.assertEqual(self._req(port, "POST", route, body={**body, "title": "测" * 121}, headers=headers)[0], 400)
        status, raw, _ = self._req(port, "POST", route, body=body, headers=headers)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["state"]["display_title"], body["title"])
        _, raw, _ = self._req(port, "GET", "/api/projects", headers=headers)
        self.assertEqual(json.loads(raw)["taskStates"]["TASK-AABB1234"]["display_title"], body["title"])
        _, raw, _ = self._req(port, "GET", "/snapshot.js", headers=headers)
        self.assertNotIn(body["title"].encode(), raw)
        self.assertIn(b"P2 ", raw)
        self.assertFalse(any(c.args and c.args[0] == "rename" for c in call.call_args_list))

    def _start_server(self, **handler_kwargs):
        window = load_window()
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = Path(tmpdir.name) / "workbench.sqlite3"
        call = handler_kwargs.pop("draft_call", Mock())
        snapshot = handler_kwargs.pop(
            "snapshot",
            {
                "contractVersion": "2.2.0",
                "projectId": "proj-default",
                "task": {"id": "TASK-AABB1234", "title": "P2 联调"},
                "approvalPolicy": "auto",
                "source": {"snapshotId": "SNAPSHOT-12345678"},
                "stardust": {
                    "quota": {
                        "dsh": {"remainingRatio": 0.08, "contextRatio": 0.40},
                        "opencode": {"remainingRatio": 0.90, "contextRatio": 0.20},
                        "kimicode": {"remainingRatio": 0.85, "contextRatio": 0.30},
                        "codex": {"remainingRatio": 0.80, "contextRatio": 0.25},
                    }
                },
                "bindingSessions": [
                    {"id": "codex", "state": "verified"},
                    {"id": "dsh", "state": "verified"},
                    {"id": "opencode", "state": "verified"},
                    {"id": "kimicode", "state": "verified"},
                    {"id": "kimiwork", "state": "expired"},
                    {"id": "antigravity", "state": "unbound"},
                ],
                "agents": [
                    {"id": "codex", "activity": {"state": "executing"}},
                    {
                        "id": "dsh",
                        "activity": {"state": "handed-back"},
                        "assignment": {"currentAttemptId": "ATT-01234567"},
                        "receipts": [
                            {
                                "kind": "returned",
                                "attemptId": "ATT-01234567",
                                "publicRef": "RCP-01234567",
                                "artifacts": [{"publicRef": "ART-01234567"}],
                            }
                        ],
                    },
                    {
                        "id": "opencode",
                        "activity": {"state": "handed-back"},
                        "assignment": {"currentAttemptId": "ATT-89ABCDEF"},
                        "receipts": [
                            {
                                "kind": "returned",
                                "attemptId": "ATT-89ABCDEF",
                                "publicRef": "RCP-89ABCDEF",
                                "artifacts": [{"publicRef": "ART-89ABCDEF"}],
                            }
                        ],
                    },
                ],
            },
        )
        snapshot_reader = handler_kwargs.pop("shared_snapshot_reader", None)
        if snapshot_reader is None:
            state = window.WindowState("", "secret-board-token", "", 0, snapshot_reader=lambda: snapshot)
        else:
            state = window.SharedWindowState(snapshot_reader)
            state.refresh_now()
        stop_event = threading.Event()
        self.addCleanup(stop_event.set)
        handler = window.make_handler(
            state,
            False,
            shared=True,
            draft_call=call,
            deployment_id="DEP-SIX-PROD-test",
            workbench_db_path=db_path,
            stop_event=stop_event,
            **handler_kwargs,
        )
        server = window.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        return server, origin, call, db_path

    def _req(self, port: int, method: str, path: str, *, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            if isinstance(body, dict):
                body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read(), dict(resp.getheaders())
        finally:
            conn.close()

    def test_origin_host_redlines_and_draft_approve_remains_404(self):
        server, origin, call, _ = self._start_server()
        port = server.server_port
        post_headers = {"Origin": origin, "Content-Type": "application/json"}

        # POST /api/drafts/approve must stay strictly 404
        status, _, _ = self._req(port, "POST", "/api/drafts/approve", body={}, headers=post_headers)
        self.assertEqual(status, 404)

        # Bad Origin / missing Origin / cross-site / bad Host rejected (403 on APIs, 400 bad host on GET)
        for route in ("/api/projects", "/api/tasks/TASK-AABB1234/messages", "/api/events", "/api/reviews", "/api/ops/status"):
            self.assertEqual(self._req(port, "GET", route)[0], 403)
            self.assertEqual(self._req(port, "GET", route, headers={"Origin": "https://evil.invalid"})[0], 403)
            self.assertEqual(self._req(port, "GET", route, headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
            self.assertEqual(self._req(port, "GET", route, headers={"Host": "evil.invalid", "Origin": origin})[0], 400)

        for route, payload in (
            ("/api/projects", {"name": "x", "workspace_path": r"D:\Teamup"}),
            ("/api/tasks/TASK-AABB1234/messages", {"body": "hi"}),
            ("/api/lead/plan", {"prompt": "test"}),
            ("/api/lead/discuss", {"prompt": "test"}),
            ("/api/lead/bakeoff-summary", {"task_ref": "TASK-AABB1234"}),
            ("/api/policy/request", {"policy": "strict"}),
            ("/api/approval/focus", {}),
            ("/api/reviews/run", {}),
        ):
            self.assertEqual(
                self._req(port, "POST", route, body=payload, headers={"Content-Type": "application/json"})[0],
                403,
            )
            self.assertEqual(
                self._req(port, "POST", route, body=payload, headers={**post_headers, "Origin": "https://evil.invalid"})[0],
                403,
            )
            self.assertEqual(
                self._req(port, "POST", route, body=payload, headers={**post_headers, "Host": "evil.invalid"})[0],
                403,
            )
            self.assertEqual(
                self._req(port, "POST", route, body=payload, headers={**post_headers, "Content-Type": "text/plain"})[0],
                415,
            )
        call.assert_not_called()

    def test_projects_and_task_messages_roundtrip_and_validation(self):
        server, origin, _, _ = self._start_server()
        port = server.server_port
        get_headers = {"Origin": origin}
        post_headers = {"Origin": origin, "Content-Type": "application/json"}

        status, body, _ = self._req(port, "GET", "/api/projects", headers=get_headers)
        self.assertEqual(status, 200)
        projects = json.loads(body)["projects"]
        self.assertEqual([p["project_id"] for p in projects], ["proj-default"])

        # Reject invalid project creation inputs with 400
        for bad_proj in (
            {"name": "  ", "workspace_path": r"D:\Teamup"},
            {"name": "bad", "workspace_path": "relative/path"},
            {"name": "bad", "workspace_path": r"D:\repo\..\escape"},
            {"name": "bad"},
            {"name": "bad", "workspace_path": r"D:\Teamup", "extra": 1},
        ):
            self.assertEqual(
                self._req(port, "POST", "/api/projects", body=bad_proj, headers=post_headers)[0],
                400,
            )

        status, body, _ = self._req(
            port,
            "POST",
            "/api/projects",
            body={
                "project_id": "proj-alpha",
                "name": "Alpha 工作区",
                "workspace_path": r"D:\Teamup",
                "repo_branch": "main",
            },
            headers=post_headers,
        )
        self.assertEqual(status, 201)
        created = json.loads(body)["project"]
        self.assertEqual(created["project_id"], "proj-alpha")

        # Duplicate id with different name -> 409
        self.assertEqual(
            self._req(
                port,
                "POST",
                "/api/projects",
                body={"project_id": "proj-alpha", "name": "Conflict", "workspace_path": r"D:\Teamup"},
                headers=post_headers,
            )[0],
            409,
        )

        # Post messages and verify persistence + ChatEventBus publication
        status, body, _ = self._req(
            port,
            "POST",
            "/api/tasks/TASK-AABB1234/messages",
            body={"project_id": "proj-alpha", "body": "请优先检查测试边界", "sender_role": "user"},
            headers=post_headers,
        )
        self.assertEqual(status, 201)
        msg_res = json.loads(body)
        self.assertEqual(msg_res["message"]["project_id"], "proj-alpha")
        self.assertEqual(msg_res["event"]["kind"], "user_followup")
        first_id = msg_res["message"]["id"]

        # Reject path traversal and empty body
        self.assertEqual(
            self._req(port, "POST", "/api/tasks/%2E%2E/messages", body={"body": "x"}, headers=post_headers)[0],
            400,
        )
        self.assertEqual(
            self._req(port, "POST", "/api/tasks/TASK-AABB1234/messages", body={"body": "  "}, headers=post_headers)[0],
            400,
        )

        status, body, _ = self._req(
            port,
            "GET",
            "/api/tasks/TASK-AABB1234/messages?project_id=proj-alpha&since_id=0",
            headers=get_headers,
        )
        self.assertEqual(status, 200)
        listed = json.loads(body)
        self.assertEqual(len(listed["messages"]), 1)
        self.assertEqual(listed["cursor"], first_id)

        # Events JSON includes published user_followup
        status, body, _ = self._req(port, "GET", "/api/events?since=0&project_id=proj-alpha", headers=get_headers)
        self.assertEqual(status, 200)
        ev_payload = json.loads(body)
        self.assertEqual(len(ev_payload["events"]), 1)
        self.assertEqual(ev_payload["events"][0]["kind"], "user_followup")
        self.assertGreaterEqual(ev_payload["cursor"], 1)

    def test_lead_plan_uses_live_quotas_and_publishes_events(self):
        server, origin, _, _ = self._start_server()
        port = server.server_port
        post_headers = {"Origin": origin, "Content-Type": "application/json"}
        get_headers = {"Origin": origin}

        # Snapshot has dsh remainingRatio=0.08 (<0.15); lead_router should switch dsh -> opencode
        status, body, _ = self._req(
            port,
            "POST",
            "/api/lead/plan",
            body={"prompt": "让 dsh 实现后端接口脚本", "project_id": "proj-default", "task_id": "TASK-AABB1234"},
            headers=post_headers,
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        subtasks = payload["plan"]["subtasks"]
        self.assertEqual(subtasks[0]["switchedFrom"], "dsh")
        self.assertEqual(subtasks[0]["role"], "opencode")
        self.assertEqual([e["kind"] for e in payload["events"]], ["lead_thinking", "lead_plan"])

        status, ev_body, _ = self._req(port, "GET", "/api/events?since=0&task_id=TASK-AABB1234", headers=get_headers)
        self.assertEqual(status, 200)
        events = json.loads(ev_body)["events"]
        self.assertEqual([e["kind"] for e in events], ["lead_thinking", "lead_plan"])

        # Bad prompt -> 400
        self.assertEqual(
            self._req(port, "POST", "/api/lead/plan", body={"prompt": ""}, headers=post_headers)[0],
            400,
        )

    def test_events_sse_streams_formatted_frames_and_disconnects_cleanly(self):
        bus = chat_events.ChatEventBus()
        bus.publish(
            project_id="proj-default",
            task_id="TASK-AABB1234",
            sender_role="codex",
            kind="lead_thinking",
            text="初始规划中",
        )
        server, origin, _, _ = self._start_server(event_bus=bus, sse_heartbeat_sec=0.2)
        port = server.server_port

        sock = socket.create_connection(("127.0.0.1", port), timeout=3)
        try:
            req = (
                f"GET /api/events?since=0&stream=1 HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Origin: {origin}\r\n"
                f"Accept: text/event-stream\r\n\r\n"
            ).encode("ascii")
            sock.sendall(req)
            chunks = []
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                data = sock.recv(4096).decode("utf-8", errors="replace")
                if not data:
                    break
                chunks.append(data)
                joined = "".join(chunks)
                if "event: lead_thinking" in joined and ": keepalive" in joined:
                    break
            joined = "".join(chunks)
            self.assertIn("text/event-stream", joined)
            self.assertIn("retry: 3000", joined)
            self.assertIn("event: lead_thinking", joined)
            self.assertIn("初始规划中", joined)
            self.assertIn(": keepalive", joined)
        finally:
            sock.close()

    def test_readable_diff_redacts_secrets_and_preserves_sealed_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _git(repo, "init")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "config", "user.name", "Test")
            cfg = repo / "config.py"
            cfg.write_text("MODE = 'dev'\n", encoding="utf-8")
            _git(repo, "add", "config.py")
            _git(repo, "commit", "-m", "base")
            base_commit = _git(repo, "rev-parse", "HEAD")

            cfg.write_text(
                "MODE = 'prod'\n"
                "API_KEY = 'sk-live-secret1234567890abcdef'\n"
                "PASSWORD = 'super-secret-password'\n",
                encoding="utf-8",
            )
            _git(repo, "add", "config.py")
            _git(repo, "commit", "-m", "handback")
            head_commit = _git(repo, "rev-parse", "HEAD")

            resolver = Mock(return_value={"repo": repo, "base": base_commit, "commit": head_commit})
            server, origin, call, _ = self._start_server(diff_repo_resolver=resolver)
            port = server.server_port
            headers = {"Origin": origin}

            # 1. mode=readable -> returns redacted unified + rows
            status, body, _ = self._req(
                port,
                "GET",
                "/api/diff?task_ref=TASK-AABB1234&role=dsh&mode=readable",
                headers=headers,
            )
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["mode"], "readable")
            self.assertFalse(payload["truncated"])
            self.assertEqual(len(payload["files"]), 1)
            raw_text = body.decode("utf-8")
            self.assertIn("[SECRET_REDACTED]", raw_text)
            self.assertNotIn("sk-live-secret1234567890abcdef", raw_text)
            self.assertNotIn("super-secret-password", raw_text)
            call.assert_not_called()

            # 2. mode omitted -> keeps sealed shared_diff path 100% intact
            sealed = {
                "ok": True,
                "taskRef": "TASK-AABB1234",
                "role": "dsh",
                "truncated": False,
                "files": [
                    {
                        "path": "FILE-01.py",
                        "status": "modified",
                        "content": "redacted",
                        "diff": "@@ -1 +1 @@\n-[redacted]\n+[redacted]\n",
                    }
                ],
            }
            call.return_value = sealed
            status, body, _ = self._req(port, "GET", "/api/diff?task_ref=TASK-AABB1234&role=dsh", headers=headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), sealed)
            call.assert_called_once_with(
                "board_diff", deployment_id="DEP-SIX-PROD-test", task_ref="TASK-AABB1234", role="dsh"
            )

        # Without resolver, mode=readable fails closed cleanly with 404
        server2, origin2, _, _ = self._start_server()
        status, body, _ = self._req(
            server2.server_port,
            "GET",
            "/api/diff?task_ref=TASK-AABB1234&role=dsh&mode=readable",
            headers={"Origin": origin2},
        )
        self.assertEqual(status, 404)
        self.assertEqual(json.loads(body)["code"], "readable_diff_unavailable")

    def test_policy_request_and_approval_focus_fail_closed(self):
        server, origin, call, _ = self._start_server()
        port = server.server_port
        post_headers = {"Origin": origin, "Content-Type": "application/json"}

        # Policy requests acknowledge only the coordinator's durable queue.
        def durable_policy(op, **kwargs):
            self.assertEqual(op, "enqueue_policy_request")
            return {"ok": True, "requestId": "adminreq-" + "a" * 32, "state": "pending"}

        original_side_effect = call.side_effect
        call.side_effect = durable_policy
        try:
            status, body, _ = self._req(
                port,
                "POST",
                "/api/policy/request",
                body={"policy": "default", "requested_by": "user", "reason": "常规模式"},
                headers=post_headers,
            )
        finally:
            call.side_effect = original_side_effect
        self.assertEqual(status, 202)
        res = json.loads(body)
        self.assertTrue(res["ok"])
        self.assertFalse(res["applied"])
        self.assertTrue(res["requires_high_il"])
        self.assertEqual(res["target_policy"], "auto")
        self.assertEqual(res["status"], "pending_approval")
        self.assertTrue(
            all(c.args and c.args[0] == "enqueue_policy_request" for c in call.call_args_list),
            f"unexpected coordinator calls: {call.call_args_list}",
        )

        self.assertEqual(
            self._req(port, "POST", "/api/policy/request", body={"policy": "invalid"}, headers=post_headers)[0],
            400,
        )

        call.side_effect = lambda *a, **kw: {"ok": False, "code": "approval_unavailable"}
        try:
            failed, body, _ = self._req(port, "POST", "/api/policy/request",
                                        body={"policy": "strict"}, headers=post_headers)
        finally:
            call.side_effect = original_side_effect
        self.assertEqual(failed, 503)
        self.assertEqual(json.loads(body)["code"], "approval_unavailable")

        # Approval focus without protected High IL registration fails closed gracefully
        status, body, _ = self._req(
            port,
            "POST",
            "/api/approval/focus",
            body={"pid": 99999, "hwnd": 12345},  # untrusted client hints must be ignored
            headers=post_headers,
        )
        self.assertEqual(status, 200)
        focus_res = json.loads(body)
        self.assertFalse(focus_res["ok"])
        self.assertEqual(focus_res["reason"], "untrusted_window_identity")
        self.assertIn("人工确认", focus_res["hint"])

        # With valid registration + focus mock -> succeeds
        reg = {
            "protected": True,
            "pid": 4321,
            "hwnd": 888,
            "title": policy_bridge.WINDOW_TITLE,
            "creation_time": 123456789,
            "executable_path": r"C:\ProgramData\TeamUp\runtime\python.exe",
            "registration_path": r"C:\ProgramData\TeamUp\public\approval-window.json",
        }
        server2, origin2, _, _ = self._start_server(registration_provider=lambda: reg)
        with patch.object(
            policy_bridge,
            "focus_high_il_window",
            return_value={"ok": True, "hwnd": 888, "pid": 4321, "title": policy_bridge.WINDOW_TITLE},
        ) as mocked_focus:
            status, body, _ = self._req(
                server2.server_port,
                "POST",
                "/api/approval/focus",
                body={},
                headers={"Origin": origin2, "Content-Type": "application/json"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"ok": True, "hwnd": 888, "pid": 4321, "title": policy_bridge.WINDOW_TITLE})
            mocked_focus.assert_called_once_with(title=policy_bridge.WINDOW_TITLE, registered_window=reg)

    def test_reviews_run_and_ops_status_redaction(self):
        secret_tok = "ab" * 32
        server, origin, _, _ = self._start_server(
            review_runner_fn=lambda pkt: (
                {"verdict": "blocker", "findings": [{"severity": "blocker", "summary": "写域越界"}]}
                if pkt["lens"] == "authority"
                else {"verdict": "pass", "findings": []}
            ),
            ops_provider=lambda: {
                "deployment_id": "DEP-SIX-PROD-test",
                "ledger_id": "LEDGER-1",
                "services_ok": True,
                "host_configs": {
                    "codex": {"present": True, "acceptor_registered": True, "token": secret_tok},
                    "dsh": {"present": True, "pipe_ok": True, "error": f"bridge_token={secret_tok}"},
                    "opencode": {"plugins": [{"options": {"enabled": True}}]},
                    "kimicode": {"present": True},
                    "kimiwork": {"present": True},
                    "antigravity": {"present": True},
                },
                "lock_holders": [
                    {
                        "pid": 1234,
                        "name": "opencode-cli.exe",
                        "component": "opencode_cli",
                        "commandLineRedacted": f"opencode-cli.exe --token {secret_tok}",
                    }
                ],
            },
        )
        port = server.server_port
        post_headers = {"Origin": origin, "Content-Type": "application/json"}
        get_headers = {"Origin": origin}

        # Run review -> blocker verdict + events emitted to bus
        status, body, _ = self._req(
            port,
            "POST",
            "/api/reviews/run",
            body={"mode": "committee", "reviewers": ["codex", "opencode", "antigravity"]},
            headers=post_headers,
        )
        self.assertEqual(status, 200)
        review_payload = json.loads(body)["review"]
        self.assertEqual(review_payload["verdict"], "blocker")
        self.assertTrue(review_payload["blocksRelease"])

        status, body, _ = self._req(port, "GET", "/api/reviews?task_ref=TASK-AABB1234", headers=get_headers)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["latest"]["verdict"], "blocker")

        status, ev_body, _ = self._req(port, "GET", "/api/events?since=0", headers=get_headers)
        self.assertEqual(status, 200)
        kinds = [e["kind"] for e in json.loads(ev_body)["events"]]
        self.assertIn("worker_progress", kinds)
        self.assertEqual(kinds[-1], "lead_summary")

        # Ops status -> redacted status card & host self-check summary, zero secrets leaked
        status, ops_body, _ = self._req(port, "GET", "/api/ops/status", headers=get_headers)
        self.assertEqual(status, 200)
        ops_payload = json.loads(ops_body)
        self.assertTrue(ops_payload["ok"])
        self.assertEqual(ops_payload["statusCard"]["schema"], "teamup.ops.status.v1")
        self.assertEqual(ops_payload["card"], ops_payload["statusCard"])
        self.assertEqual(ops_payload["hosts"], ops_payload["statusCard"]["hosts"])
        self.assertEqual(ops_payload["hostSelfCheck"]["summary"]["total"], 6)
        self.assertNotIn(secret_tok, ops_body.decode("utf-8"))
        self.assertIn("[REDACTED", ops_body.decode("utf-8"))

    def test_ui_exact_payloads_for_lead_plan_reviews_run_and_readable_diff_redaction(self):
        window = load_window()
        secret_tok = "sk-live-secret1234567890abcdef"
        pem_body = "MIIEowIBAAKCAQEA0123456789abcdef0123456789abcdef"

        # 1. _redact_readable_files: multiline redaction, ambiguous degradation, MAX_FILES, MAX_ROWS, MAX_DIFF_BYTES
        sample_files = [
            {
                "path": "clean_multiline.py",
                "status": "modified",
                "unified": (
                    "--- a/clean_multiline.py\n"
                    "+++ b/clean_multiline.py\n"
                    "@@ -1,1 +1,4 @@\n"
                    " MODE = 'ok'\n"
                    "+TOKEN = \"\"\"\n"
                    f"+{secret_tok}\n"
                    "+\"\"\"\n"
                ),
                "rows": [
                    {"oldNumber": 1, "oldText": "MODE = 'ok'", "newNumber": 1, "newText": "MODE = 'ok'"},
                    {"oldNumber": None, "oldText": None, "newNumber": 2, "newText": 'TOKEN = """'},
                    {"oldNumber": None, "oldText": None, "newNumber": 3, "newText": secret_tok},
                    {"oldNumber": None, "oldText": None, "newNumber": 4, "newText": '"""'},
                ],
                "truncated": False,
            },
            {
                "path": "ambiguous_unclosed.py",
                "status": "modified",
                "unified": "@@ -0,0 +1,2 @@\n+SECRET = \"\"\"\n+leak_value_staying_open\n",
                "rows": [
                    {"oldNumber": None, "oldText": None, "newNumber": 1, "newText": 'SECRET = """'},
                    {"oldNumber": None, "oldText": None, "newNumber": 2, "newText": "leak_value_staying_open"},
                ],
                "truncated": False,
            },
            {
                "path": "pem_file.txt",
                "status": "added",
                "unified": (
                    "@@ -0,0 +1,3 @@\n"
                    "+-----BEGIN RSA PRIVATE KEY-----\n"
                    f"+{pem_body}\n"
                    "+-----END RSA PRIVATE KEY-----\n"
                ),
                "rows": [
                    {"oldNumber": None, "oldText": None, "newNumber": 1, "newText": "-----BEGIN RSA PRIVATE KEY-----"},
                    {"oldNumber": None, "oldText": None, "newNumber": 2, "newText": pem_body},
                    {"oldNumber": None, "oldText": None, "newNumber": 3, "newText": "-----END RSA PRIVATE KEY-----"},
                ],
                "truncated": False,
            },
        ]
        redacted = window._redact_readable_files(sample_files)
        serialized_redacted = json.dumps(redacted, ensure_ascii=False)
        self.assertNotIn(secret_tok, serialized_redacted)
        self.assertNotIn("leak_value_staying_open", serialized_redacted)
        self.assertNotIn(pem_body, serialized_redacted)
        # Ambiguous entry degraded to metadata-only
        self.assertEqual(redacted[1]["unified"], "")
        self.assertEqual(redacted[1]["rows"], [])
        self.assertTrue(redacted[1]["truncated"])

        # Oversized (>16 files, >1600 rows, >96KB) enforcement
        many_files = [
            {
                "path": f"file_{i:02d}.py",
                "status": "modified",
                "unified": "@@ -1 +1 @@\n-old\n+" + ("x" * 9000),
                "rows": [{"oldNumber": r, "oldText": "a", "newNumber": r, "newText": "b" * 120} for r in range(1, 201)],
                "truncated": False,
            }
            for i in range(20)
        ]
        bounded_files, bounded_trunc = window._redact_readable_files_bounded(
            many_files, task_ref="TASK-AABB1234", role="dsh"
        )
        self.assertTrue(bounded_trunc)
        self.assertLessEqual(len(bounded_files), 16)
        self.assertLessEqual(sum(len(f["rows"]) for f in bounded_files), 1600)
        wire_bytes = json.dumps(
            {
                "ok": True,
                "taskRef": "TASK-AABB1234",
                "role": "dsh",
                "mode": "readable",
                "truncated": bounded_trunc,
                "files": bounded_files,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self.assertLessEqual(len(wire_bytes), 256 * 1024)

        # 2. HTTP exact UI payloads for /api/lead/plan (with messages) and /api/reviews/run (with task_ref)
        server, origin, _, _ = self._start_server(
            readable_diff_fn=lambda task_ref, role: {"files": sample_files, "truncated": False},
            review_runner_fn=lambda pkt: {"verdict": "pass", "findings": []},
        )
        port = server.server_port
        post_headers = {"Origin": origin, "Content-Type": "application/json"}
        get_headers = {"Origin": origin}

        status, body, _ = self._req(
            port,
            "POST",
            "/api/lead/plan",
            body={
                "prompt": "优化看板与接口测试",
                "project_id": "proj-default",
                "pinned_roles": ["codex"],
                "messages": [{"role": "user", "content": "优化看板与接口测试"}],
            },
            headers=post_headers,
        )
        self.assertEqual(status, 200)
        plan_payload = json.loads(body)
        self.assertTrue(plan_payload["ok"])
        self.assertIsInstance(plan_payload["plan"]["subtasks"], list)

        # Invalid messages on /api/lead/plan -> 400
        self.assertEqual(
            self._req(
                port,
                "POST",
                "/api/lead/plan",
                body={"prompt": "x", "messages": [{"role": "system", "content": "bad"}]},
                headers=post_headers,
            )[0],
            400,
        )

        # Exact UI payload on /api/reviews/run with task_ref
        status, body, _ = self._req(
            port,
            "POST",
            "/api/reviews/run",
            body={"task_ref": "TASK-AABB1234", "project_id": "proj-default", "mode": "committee"},
            headers=post_headers,
        )
        self.assertEqual(status, 200)
        rev_payload = json.loads(body)
        self.assertTrue(rev_payload["ok"])
        self.assertEqual(rev_payload["review"]["taskRef"], "TASK-AABB1234")

        # Invalid task_ref on /api/reviews/run -> 400
        self.assertEqual(
            self._req(
                port,
                "POST",
                "/api/reviews/run",
                body={"task_ref": "../escape", "mode": "committee"},
                headers=post_headers,
            )[0],
            400,
        )

        # Readable diff over HTTP also hides ambiguous secrets and stays <= 96KB
        status, body, _ = self._req(
            port,
            "GET",
            "/api/diff?task_ref=TASK-AABB1234&role=dsh&mode=readable",
            headers=get_headers,
        )
        self.assertEqual(status, 200)
        diff_res = json.loads(body)
        self.assertTrue(diff_res["truncated"])
        self.assertNotIn(secret_tok.encode("utf-8"), body)
        self.assertNotIn(b"leak_value_staying_open", body)
        self.assertNotIn(pem_body.encode("utf-8"), body)

    def test_approval_window_registration_policy_and_ops_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg_path = Path(tmp) / "approval-window.json"
            reg = approval_window.build_window_registration(
                pid=5555,
                hwnd=9999,
                creation_time=133700000000000000,
                executable_path=r"C:\ProgramData\TeamUp\runtime\python.exe",
                registration_path=reg_path,
            )
            written = approval_window.write_window_registration(reg, reg_path)
            self.assertEqual(written, reg_path)

            probe = {
                "alive": True,
                "creation_time": reg["creation_time"],
                "executable_path": reg["executable_path"],
                "integrity_rid": 0x3000,
                "window_pid": reg["pid"],
                "window_visible": True,
                "window_title": reg["title"],
            }
            res = policy_bridge.focus_high_il_window(
                registered_window=reg,
                verify_identity=lambda p, r: policy_bridge._verify_high_il_process(
                    p, r, _probe_process=lambda _pid, _hwnd: probe, _path_trusted=lambda _p: True
                ),
                _focus_impl=lambda pid, title, hwnd: {"ok": True, "pid": pid, "title": title, "hwnd": hwnd},
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["hwnd"], 9999)

            approval_window.clear_window_registration(reg_path)
            self.assertFalse(reg_path.exists())

        pending = policy_bridge.queue_policy_change("default", requested_by="workbench", reason="routine")
        preview = approval_window.format_policy_request_preview(pending)
        self.assertIn("常规自动", preview)
        self.assertIn("auto", preview)

        mock_call = Mock(return_value={"ok": True, "approvalPolicy": "strict"})
        activated = approval_window.activate_policy_change(mock_call, "strict")
        self.assertEqual(activated, {"ok": True, "approvalPolicy": "strict", "label": "每步都问我"})
        mock_call.assert_called_once_with("approval_set_policy", policy="strict")

        ops_card = approval_window.build_high_il_ops_summary(
            deployment_id="DEP-1",
            ledger_id="L-1",
            services_ok=True,
            host_configs={role: {"present": True} for role in ("codex", "antigravity", "opencode", "kimicode", "kimiwork", "dsh")},
        )
        self.assertEqual(ops_card["overallStatus"], "healthy")
        self.assertIn("6/6", approval_window.format_ops_summary_line(ops_card))

    def test_scheduled_approval_readiness_does_not_inherit_desktop_console_input(self):
        if policy_bridge.os.name != "nt":
            self.skipTest("Windows task scheduler probe")
        public = Path("C:/TeamUpFixture/public")
        executable = str(public.parent / "approval-package/runtime/python.exe")
        reg = {
            "protected": True, "pid": 5555, "hwnd": 9999, "title": policy_bridge.WINDOW_TITLE,
            "creation_time": 133700000000000000, "executable_path": executable,
            "registration_path": str(public / "approval-window.json"),
        }
        task = {
            "state": 4, "level": 1, "logon": 3, "result": 0x41301,
            "started": reg["creation_time"], "executable": executable, "principal": "fixture", "current": "fixture",
        }

        def run_detached(*args, **kwargs):
            if kwargs.get("stdin") != subprocess.DEVNULL:
                raise OSError(6, "detached console input handle")
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(task).encode())

        with (patch.object(policy_bridge, "_verify_high_il_process", return_value=(False, "fixture")),
              patch.object(policy_bridge, "verify_protected_path", return_value=True),
              patch.object(policy_bridge.subprocess, "run", side_effect=run_detached) as run):
            self.assertEqual(policy_bridge.approval_readiness(reg, public), "verified_scheduled_task")
            run.assert_called_once()
            run.side_effect = subprocess.TimeoutExpired("powershell.exe", 5)
            self.assertEqual(policy_bridge.approval_readiness(reg, public), "unverified")

    def test_browser_cannot_impersonate_member_and_projects_real_coordinator_receipts(self):
        current_snapshot = {
            "contractVersion": "2.2.0",
            "projectId": "proj-default",
            "task": {"id": "TASK-AABB1234", "title": "Receipts"},
            "approvalPolicy": "auto",
            "agents": [{"id": "dsh", "activity": {"state": "queued"}, "assignment": {"currentAttemptId": "ATT-00000001"}, "receipts": []}],
        }
        window = load_window()
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        state = window.WindowState("", "secret", "", 0, snapshot_reader=lambda: current_snapshot)
        stop_event = threading.Event()
        self.addCleanup(stop_event.set)
        handler = window.make_handler(
            state, False, shared=True, draft_call=Mock(),
            deployment_id="DEP-SIX-PROD-test", workbench_db_path=Path(tmpdir.name) / "wb.sqlite3",
            stop_event=stop_event,
        )
        server = window.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        port = server.server_port
        origin = f"http://127.0.0.1:{port}"
        post_headers = {"Origin": origin, "Content-Type": "application/json"}
        get_headers = {"Origin": origin}

        # Browser must NEVER impersonate execution roles or fake worker_claimed / worker_handback events
        for spoof in (
            {"body": "fake claim", "sender_role": "dsh", "kind": "worker_claimed"},
            {"body": "fake handback", "senderRole": "opencode", "kind": "worker_handback"},
            {"body": "fake codex", "sender_role": "codex"},
            {"body": "fake summary", "sender_role": "user", "kind": "lead_summary"},
        ):
            status, body, _ = self._req(port, "POST", "/api/tasks/TASK-AABB1234/messages", body=spoof, headers=post_headers)
            self.assertEqual(status, 403, (spoof, body))
            self.assertEqual(json.loads(body)["code"], "browser_impersonation_denied")

        # Valid user followup succeeds strictly as user / user_followup
        status, body, _ = self._req(port, "POST", "/api/tasks/TASK-AABB1234/messages", body={"body": "请核对边界"}, headers=post_headers)
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body)["event"]["senderRole"], "user")
        self.assertEqual(json.loads(body)["event"]["kind"], "user_followup")

        # Update protected snapshot receipts -> /api/events projects claimed/handback & deduplicates
        current_snapshot["agents"][0]["receipts"].append({
            "kind": "claimed", "attemptId": "ATT-00000001", "publicRef": "CLM-11112222",
        })
        current_snapshot["agents"][0]["receipts"].append({
            "kind": "returned", "attemptId": "ATT-00000001", "publicRef": "RCP-33334444",
        })
        status, ev_body, _ = self._req(port, "GET", "/api/events?since=0&task_id=TASK-AABB1234", headers=get_headers)
        self.assertEqual(status, 200)
        events = json.loads(ev_body)["events"]
        projected = [e for e in events if e["kind"] in ("worker_claimed", "worker_handback")]
        self.assertEqual([(e["senderRole"], e["kind"]) for e in projected], [("dsh", "worker_claimed"), ("dsh", "worker_handback")])
        self.assertTrue(all(e["meta"]["source"] == "protected_coordinator_snapshot" for e in projected))

        # Repeated poll deduplicates deterministically
        status, ev_body2, _ = self._req(port, "GET", "/api/events?since=0&task_id=TASK-AABB1234", headers=get_headers)
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(ev_body2)["events"]), len(events))

    def test_production_default_wiring_capabilities_and_protected_approval_reg(self):
        snapshot = {
            "contractVersion": "2.2.0",
            "projectId": "proj-default",
            "task": {"id": "TASK-AABB1234", "title": "Prod Wiring"},
            "approvalPolicy": "auto",
            "source": {"snapshotId": "SNAPSHOT-PROD0001"},
            "bindingSessions": [{"id": "codex", "state": "verified"}],
            "agents": [{"id": "codex", "activity": {"state": "executing"}}],
        }
        window = load_window()
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "public"
            cfg_dir.mkdir(parents=True)
            state = window.SharedWindowState(lambda: snapshot)
            state._value = (snapshot, False, "01:00:00")
            stop_event = threading.Event()
            self.addCleanup(stop_event.set)
            handler = window.make_handler(
                state,
                False,
                shared=True,
                draft_call=Mock(),
                deployment_id="DEP-SIX-PROD-test",
                shared_config_dir=cfg_dir,
                workbench_db_path=Path(tmp) / "wb.sqlite3",
                stop_event=stop_event,
            )
            server = window.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 3)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            port = server.server_port
            origin = f"http://127.0.0.1:{port}"
            get_headers = {"Origin": origin}
            post_headers = {"Origin": origin, "Content-Type": "application/json"}

            # Connected policy queue, feature-specific evidence for other capabilities.
            st, body, _ = self._req(port, "GET", "/api/ops/status", headers=get_headers)
            self.assertEqual(st, 200)
            caps = json.loads(body)["capabilities"]
            self.assertFalse(caps["readableDiff"]["wired"])
            self.assertEqual(caps["readableDiff"]["source"], "unwired_medium_il_readonly")
            self.assertFalse(caps["approvalFocus"]["wired"])
            self.assertEqual(caps["approvalFocus"]["source"], "manual_switch_only")
            self.assertTrue(caps["policyChange"]["wiredToCoordinator"])
            self.assertEqual(caps["policyChange"]["source"], "coordinator_durable_queue")
            with patch.object(state, "snapshot", return_value=(snapshot, True, "01:00:01")):
                code, body, _ = self._req(port, "GET", "/api/ops/status", headers=get_headers)
            self.assertEqual(code, 200)
            stale_policy = json.loads(body)["capabilities"]["policyChange"]
            self.assertFalse(stale_policy["wiredToCoordinator"])
            self.assertEqual(stale_policy["source"], "unavailable")
            self.assertEqual(caps["reviewCommittee"]["source"], "snapshot_state_rules")
            self.assertTrue(caps["declarativeVerifyHooks"]["wiredToProduction"])
            self.assertTrue(caps["declarativeVerifyHooks"]["isolatedFromCoordinator"])
            self.assertTrue(caps["usageTelemetry"]["wired"])
            self.assertEqual(caps["quotaTelemetry"]["source"], "unavailable")
            self.assertFalse(caps["notifySinks"]["wiredToProduction"])

            self.assertEqual(self._req(port, "GET", "/api/diff?task_ref=TASK-AABB1234&role=dsh&mode=readable", headers=get_headers)[0], 404)
            st, pol_body, _ = self._req(port, "POST", "/api/policy/request", body={"policy": "strict"}, headers=post_headers)
            self.assertEqual(st, 503)
            self.assertEqual(json.loads(pol_body)["code"], "approval_unavailable")

            # Stale offline snapshot must fail closed on /api/reviews/run
            with patch.object(state, "snapshot", return_value=(snapshot, True, "01:00:00")):
                st, stale_body, _ = self._req(port, "POST", "/api/reviews/run", body={"mode": "committee"}, headers=post_headers)
                self.assertEqual(st, 503)
                self.assertEqual(json.loads(stale_body)["code"], "snapshot_stale")

            # Online snapshot -> validates exact task_id / project_id and returns advisory metadata truthfully
            with patch.object(state, "snapshot", return_value=(snapshot, False, "01:00:00")):
                st, bad_task_body, _ = self._req(
                    port, "POST", "/api/reviews/run",
                    body={"mode": "committee", "task_ref": "TASK-99999999"}, headers=post_headers,
                )
                self.assertEqual(st, 409)
                self.assertEqual(json.loads(bad_task_body)["code"], "task_id_mismatch")

                st, bad_proj_body, _ = self._req(
                    port, "POST", "/api/reviews/run",
                    body={"mode": "committee", "project_id": "proj-other"}, headers=post_headers,
                )
                self.assertEqual(st, 409)
                self.assertEqual(json.loads(bad_proj_body)["code"], "project_id_mismatch")

                st, rev_body, _ = self._req(port, "POST", "/api/reviews/run", body={"mode": "committee"}, headers=post_headers)
                self.assertEqual(st, 200)
                rev_json = json.loads(rev_body)
                self.assertEqual(rev_json["reviewSource"], "snapshot_state_rules")
                self.assertTrue(rev_json["advisoryOnly"])
                self.assertFalse(rev_json["independentReview"])
            # When formal snapshot omits projectId, browser cannot supply a custom project_id
            snap_no_proj = {k: v for k, v in snapshot.items() if k != "projectId"}
            with patch.object(state, "snapshot", return_value=(snap_no_proj, False, "01:00:00")):
                st, rej_proj, _ = self._req(
                    port, "POST", "/api/reviews/run",
                    body={"mode": "committee", "project_id": "proj-custom"}, headers=post_headers,
                )
                self.assertEqual(st, 409)
                self.assertEqual(json.loads(rej_proj)["code"], "project_id_mismatch")
                st, ok_def, _ = self._req(
                    port, "POST", "/api/reviews/run",
                    body={"mode": "committee", "project_id": "proj-default"}, headers=post_headers,
                )
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(ok_def)["review"]["taskRef"], "TASK-AABB1234")
            self.assertEqual(self._req(port, "POST", "/api/drafts/approve", body={}, headers=post_headers)[0], 404)

            # Ops status without ops_provider must separate measured snapshotPipe from unverified services/hosts/locks
            st, ops_unverified_body, _ = self._req(port, "GET", "/api/ops/status", headers=get_headers)
            self.assertEqual(st, 200)
            ops_card = json.loads(ops_unverified_body)["statusCard"]
            self.assertFalse(ops_card["servicesVerified"])
            self.assertFalse(ops_card["locksVerified"])
            self.assertEqual(ops_card["overallStatus"], "unverified")
            self.assertTrue(ops_card["probes"]["snapshotPipe"]["measured"])
            self.assertFalse(ops_card["probes"]["coordinatorService"]["measured"])
            self.assertEqual(ops_card["probes"]["residualWriteLocks"]["status"], "unverified")

            # Follow-up message reports truthful local note delivery mode
            st, msg_body, _ = self._req(
                port, "POST", "/api/tasks/TASK-AABB1234/messages",
                body={"project_id": "proj-default", "body": "local note only"},
                headers=post_headers,
            )
            self.assertEqual(st, 201)
            msg_json = json.loads(msg_body)
            self.assertEqual(msg_json["deliveryMode"], "local_workbench_note")
            self.assertFalse(msg_json["deliveredToHosts"])

            # Protected approval-window.json becomes active for focus & capabilities
            reg_path = cfg_dir / "approval-window.json"
            reg = approval_window.build_window_registration(
                pid=4321, hwnd=9988, creation_time=133700000000000001,
                executable_path=r"C:\ProgramData\TeamUp\runtime\python.exe", registration_path=reg_path,
            )
            approval_window.write_window_registration(reg, reg_path)
            with patch.object(window, "verify_protected_path", return_value=True), \
                 patch.object(policy_bridge, "focus_high_il_window", return_value={"ok": True, "hwnd": 9988, "pid": 4321}) as focused:
                st, ops2, _ = self._req(port, "GET", "/api/ops/status", headers=get_headers)
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(ops2)["capabilities"]["approvalFocus"]["source"], "protected_registration")
                st, foc_body, _ = self._req(port, "POST", "/api/approval/focus", body={}, headers=post_headers)
                self.assertEqual(st, 200)
                self.assertTrue(json.loads(foc_body)["ok"])
                focused.assert_called_once()

    def test_workbench_js_pagination_diff_404_fallback_task_isolation_and_truthful_labels(self):
        import shutil
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        bus = chat_events.ChatEventBus()
        for idx in range(1, 206):
            bus.publish(
                project_id="proj-default",
                task_id="TASK-AABB1234",
                sender_role="dsh",
                kind="worker_progress",
                text=f"progress-item-{idx}",
                meta={"seqTag": idx},
            )
        legacy_diff = Mock(return_value={
            "ok": True,
            "taskRef": "TASK-AABB1234",
            "role": "dsh",
            "files": [{"path": "src/demo.py", "status": "modified", "hunks": [{"header": "@@ -1 +1 @@", "lines": [{"kind": "add", "text": "+ok"}]}]}],
            "truncated": False,
        })
        server, origin, _, _ = self._start_server(event_bus=bus)
        port = server.server_port

        # First verify HTTP /api/events pagination directly returns 200 then 5 = 205 unique events
        get_headers = {"Origin": origin}
        st1, b1, _ = self._req(port, "GET", "/api/events?since=0", headers=get_headers)
        self.assertEqual(st1, 200)
        p1 = json.loads(b1)
        self.assertEqual(len(p1["events"]), 200)
        self.assertEqual(p1["cursor"], 200)
        self.assertEqual(p1["latestSeq"], 205)
        st2, b2, _ = self._req(port, "GET", f"/api/events?since={p1['cursor']}", headers=get_headers)
        self.assertEqual(st2, 200)
        p2 = json.loads(b2)
        self.assertEqual(len(p2["events"]), 5)
        self.assertEqual(p2["cursor"], 205)

        wb_js = Path(__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js"
        node_harness = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const wbCode = fs.readFileSync(process.argv[1], 'utf8');
const BASE_ORIGIN = process.argv[2];

class FakeNode {
  constructor(tag, id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = {
      _set: new Set(),
      add: (...a) => a.forEach((x) => this.classList._set.add(x)),
      remove: (...a) => a.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    };
    this.attributes = {};
    this.options = [];
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.className = '';
  }
  append(...items) {
    for (const item of items) {
      if (item && typeof item === 'object') this.children.push(item);
      else if (item !== undefined && item !== null) this.children.push(new FakeNode('#text'));
    }
  }
  replaceChildren(...items) {
    this.children = [];
    this.append(...items);
  }
  addEventListener(ev, fn) {
    (this.listeners[ev] = this.listeners[ev] || []).push(fn);
  }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  focus() {}
  blur() {}
  remove() {}
  querySelector() { return new FakeNode('div'); }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 20 }; }
  click() { (this.listeners.click || []).forEach((fn) => fn({ preventDefault() {}, stopPropagation() {} })); }
}

const byId = new Map();
const getEl = (id) => {
  if (!byId.has(id)) {
    const el = new FakeNode(id.includes('role') || id.includes('select') || id === 'approval-tier' ? 'select' : 'div', id);
    if (id === 'review-mode-select') el.value = 'committee';
    if (id === 'diff-role') { el.value = 'dsh'; el.options = [{ value: 'dsh' }]; }
    byId.set(id, el);
  }
  return byId.get(id);
};

let esInstance = null;
let snapshotPollFn = null;
const fetchCalls = [];
let readableDiffWired = true;
const sampleSnap = {
  contractVersion: '2.2.0',
  projectId: 'proj-default',
  task: { id: 'TASK-AABB1234', title: 'Task One' },
  agents: [{ id: 'codex', activity: { state: 'executing' } }, { id: 'dsh', activity: { state: 'executing' } }],
  bindingSessions: [{ id: 'codex', state: 'verified' }, { id: 'dsh', state: 'verified' }],
};

class FakeEventSource {
  constructor(url) { this.url = url; esInstance = this; }
  addEventListener() {}
  close() {}
}

const headNode = new FakeNode('head');
headNode.append = (...items) => {
  for (const item of items) {
    if (item && typeof item.onload === 'function') queueMicrotask(() => item.onload());
  }
};

const document = {
  body: new FakeNode('body'),
  head: headNode,
  getElementById: getEl,
  createElement: (tag) => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: (text) => { const n = new FakeNode('#text'); n.textContent = String(text ?? ''); return n; },
  querySelector: () => new FakeNode('div'),
  querySelectorAll: () => [],
  addEventListener() {},
};

const windowObj = {
  SANYUAN_SAMPLE: sampleSnap,
  SANYUAN_WINDOW_META: { stale: false },
  innerWidth: 1280,
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  localStorage: { getItem: () => null, setItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  EventSource: FakeEventSource,
  Event: class Event { constructor(t) { this.type = t; } },
  _evs: {},
  addEventListener(t, fn) { (this._evs[t] = this._evs[t] || []).push(fn); },
  dispatchEvent(ev) { (this._evs[ev.type] || []).forEach((fn) => fn(ev)); },
  requestAnimationFrame: () => {},
  setTimeout: (fn, ms) => { if (ms === 8000 && typeof fn === 'function') snapshotPollFn = fn; return 1; },
  clearTimeout: () => {},
  navigator: {},
};

async function fakeFetch(url, opts = {}) {
  const full = String(url);
  fetchCalls.push({ url: full, method: opts.method || 'GET', body: opts.body });
  if (full.startsWith('/api/events?')) {
    const r = await fetch(BASE_ORIGIN + full, { headers: { Origin: BASE_ORIGIN } });
    return r;
  }
  if (full.startsWith('/api/diff?') && full.includes('mode=readable')) {
    return new Response(JSON.stringify({ ok: false, code: 'readable_diff_unavailable' }), { status: 404, headers: { 'Content-Type': 'application/json' } });
  }
  if (full.startsWith('/api/diff?') && !full.includes('mode=readable')) {
    return new Response(JSON.stringify({ ok: true, taskRef: 'TASK-AABB1234', role: 'dsh', truncated: false, files: [{ path: 'a.py', status: 'modified', hunks: [] }] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  }
  if (full === '/api/reviews/run') {
    const r = await fetch(BASE_ORIGIN + full, { method: 'POST', headers: { Origin: BASE_ORIGIN, 'Content-Type': 'application/json' }, body: opts.body });
    return r;
  }
  if (full === '/api/ops/status') {
    const r = await fetch(BASE_ORIGIN + full, { headers: { Origin: BASE_ORIGIN } });
    const data = await r.json();
    const card = data.statusCard || data.card || data;
    card.capabilities = { ...card.capabilities, readableDiff: {
      wired: readableDiffWired,
      source: readableDiffWired ? 'authorized_medium_il_readonly' : 'unwired_medium_il_readonly',
    } };
    return new Response(JSON.stringify(data), { status: r.status, headers: { 'Content-Type': 'application/json' } });
  }
  if (full === '/api/tasks/TASK-AABB1234/messages' && opts.method === 'POST') {
    const r = await fetch(BASE_ORIGIN + full, { method: 'POST', headers: { Origin: BASE_ORIGIN, 'Content-Type': 'application/json' }, body: opts.body });
    return r;
  }
  if (full.startsWith('/api/tasks/') || full === '/api/projects') {
    return new Response(JSON.stringify({ ok: true, projects: [], messages: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  }
  return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
}

const sandbox = {
  window: windowObj,
  document,
  fetch: fakeFetch,
  AbortSignal: globalThis.AbortSignal,
  URLSearchParams: globalThis.URLSearchParams,
  TextEncoder: globalThis.TextEncoder,
  Event: windowObj.Event,
  console,
  Map, Set, WeakMap,
};
sandbox.window.document = document;
sandbox.window.fetch = fakeFetch;
vm.runInNewContext(wbCode, sandbox);

function dumpText(el) {
  let out = el.textContent || '';
  for (const ch of (el.children || [])) out += '\n' + dumpText(ch);
  return out;
}

(async () => {
  // 1) SSE error falls back to polling & reads ALL 205 events across 2 pages without skipping
  assert(esInstance && typeof esInstance.onerror === 'function', 'SSE not initialized');
  esInstance.onerror();
  const waitUntil = async (pred, timeoutMs = 3000) => {
    const start = Date.now();
    while (!pred() && (Date.now() - start) < timeoutMs) {
      await new Promise((r) => setTimeout(r, 25));
    }
  };
  await waitUntil(() => dumpText(getEl('draft-history')).includes('progress-item-205'));
  const eventFetches = fetchCalls.filter((c) => c.url.startsWith('/api/events?since='));
  assert(eventFetches.length >= 2, 'Expected >=2 paginated event fetches, got ' + eventFetches.length);
  const chatDump1 = dumpText(getEl('draft-history'));
  assert(chatDump1.includes('progress-item-1'), 'Missing event 1');
  assert(chatDump1.includes('progress-item-201'), 'Missing event 201 (pagination regression)');
  assert(chatDump1.includes('progress-item-205'), 'Missing event 205 (pagination regression)');

  // 2) Diff 404 on mode=readable falls back to legacy /api/diff without mode=readable
  getEl('diff-load').click();
  await new Promise((r) => setTimeout(r, 80));
  const diffUrls = fetchCalls.filter((c) => c.url.startsWith('/api/diff?')).map((c) => c.url);
  assert(diffUrls.some((u) => u.includes('mode=readable')), 'Expected readable diff probe');
  assert(diffUrls.some((u) => !u.includes('mode=readable')), 'Expected fallback to legacy diff on 404');
  assert.strictEqual(getEl('diff-status').textContent, '已加载改动预览');
  readableDiffWired = false;
  getEl('ops-refresh-btn').click();
  await waitUntil(() => dumpText(getEl('ops-status-card')).includes('unwired_medium_il_readonly'));
  const beforeUnwired = fetchCalls.length;
  getEl('diff-load').click();
  await new Promise((r) => setTimeout(r, 80));
  const unwiredDiff = fetchCalls.slice(beforeUnwired).filter((c) => c.url.startsWith('/api/diff?'));
  assert.strictEqual(unwiredDiff.length, 1, 'Unwired deployments request only the sealed diff');
  assert(!unwiredDiff[0].url.includes('mode=readable'));

  // 3) Follow-up note is labeled truthfully as local note, never "已发送"
  getEl('draft-message').value = 'check local note label';
  getEl('teamup-draft').listeners.submit[0]({ preventDefault() {} });
  await waitUntil(() => getEl('draft-status').textContent === '已保存为本地备注（未派发至宿主）');
  assert.strictEqual(getEl('draft-status').textContent, '已保存为本地备注（未派发至宿主）');
  assert(dumpText(getEl('draft-history')).includes('本地备注'), 'Expected local note badge in chat');

  // 4) Rule-only review displays advisory wording (not independent review)
  getEl('review-run-btn').click();
  await new Promise((r) => setTimeout(r, 80));
  const reviewDump = dumpText(getEl('review-results'));
  assert(reviewDump.includes('非独立审查'), 'Expected non-independent advisory label: ' + reviewDump);

  // 5) Ops card displays truthful measured vs unverified probes
  getEl('ops-refresh-btn').click();
  await new Promise((r) => setTimeout(r, 80));
  const opsDump = dumpText(getEl('ops-status-card'));
  assert(opsDump.includes('待核验'), 'Expected unverified probe badge in ops card: ' + opsDump);

  // 6) Public Wave-1 reasons are visible in snapshot cards, stream, review, and reminders.
  const diagnoses = [
    ['headless_write_scope_mismatch', '改动超出独占写域（含未忽略的临时/缓存文件）'],
    ['headless_bad_model_override', '模型或档位校验未通过'],
    ['headless_timed_out', '单次执行超时（达到 30 分钟上限，建议拆分任务）'],
    ['provider_custom_failure', '本次执行待核验'],
  ];
  const privateText = 'C:\\Users\\Private\\access.secret';
  windowObj.SANYUAN_SAMPLE = {
    ...sampleSnap,
    agents: [
      sampleSnap.agents[0],
      { id: 'dsh', activity: { state: 'needs-verification', reasonCode: diagnoses[0][0] } },
      { id: 'antigravity', activity: { state: 'needs-verification', wakeDiagnostic: diagnoses[1][0] } },
      { id: 'opencode', activity: { state: 'blocked' } },
      { id: 'kimicode', activity: { state: 'blocked' } },
      { id: 'zcode', activity: { state: 'blocked', reasonCode: privateText } },
    ],
    userActions: [{ agentId: 'kimicode', type: 'blocked', reasonCode: diagnoses[3][0], instruction: privateText }],
    exceptions: [{ agentId: 'opencode', reasonCode: diagnoses[2][0], summary: privateText }],
  };
  assert(typeof snapshotPollFn === 'function', 'snapshot poll timer not scheduled');
  snapshotPollFn();
  await waitUntil(() => dumpText(getEl('kanban-col-review')).includes(diagnoses[0][0]));
  const diagnosticSurfaces = ['kanban-col-review', 'draft-history', 'workbench-notice-audit'];
  for (const surface of diagnosticSurfaces) {
    const rendered = dumpText(getEl(surface));
    for (const [code, label] of diagnoses) {
      assert(rendered.includes(label + '（' + code + '）'), surface + ' is missing ' + code);
    }
    assert(!rendered.includes(privateText), surface + ' exposed diagnostic details');
  }
  getEl('diff-load').click();
  await waitUntil(() => getEl('diff-status').textContent.includes('已加载改动预览'));
  assert(getEl('diff-status').textContent.includes(diagnoses[0][0]), 'Diff dropped the blocked reason');
  esInstance.onmessage({ data: JSON.stringify({
    id: 'test-public-blocker', seq: 206, kind: 'worker_blocked', senderRole: 'antigravity', taskId: sampleSnap.task.id,
    projectId: sampleSnap.projectId, text: privateText, meta: { reasonCode: 'headless_cli_exit_1' },
  }) });
  const historyWithEvent = dumpText(getEl('draft-history'));
  assert(historyWithEvent.includes('无头 CLI 执行异常退出（headless_cli_exit_1）'), 'SSE reason did not render');
  assert(!historyWithEvent.includes(privateText), 'SSE exposed diagnostic details');

  // 7) Switching tasks clears old task messages, cards, reminders, and review output.
  windowObj.SANYUAN_SAMPLE = {
    contractVersion: '2.2.0',
    projectId: 'proj-default',
    task: { id: 'TASK-BBBB2222', title: 'Task Two Fresh' },
    agents: [{ id: 'codex', activity: { state: 'executing' } }],
    bindingSessions: [{ id: 'codex', state: 'verified' }],
  };
  assert(typeof snapshotPollFn === 'function', 'snapshot poll timer not scheduled');
  snapshotPollFn();
  await new Promise((r) => setTimeout(r, 80));
  const chatDump2 = dumpText(getEl('draft-history'));
  assert(!chatDump2.includes('progress-item-205'), 'Old task event leaked across live task switch');
  assert(!chatDump2.includes('check local note label'), 'Old task local note leaked across live task switch');
  assert(!chatDump2.includes(diagnoses[0][0]), 'Old blocker leaked across live task switch');
  assert(!dumpText(getEl('workbench-notice-audit')).includes(diagnoses[0][0]), 'Old reminder leaked across live task switch');
  assert.strictEqual(dumpText(getEl('review-results')).trim(), '', 'Old task review leaked across live task switch');
  console.log('NODE_WORKBENCH_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            [node, "-e", node_harness, str(wb_js), origin],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"workbench.js runtime checks failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("NODE_WORKBENCH_OK", proc.stdout)

    def test_workbench_js_async_switch_draft_isolation_and_disconnected_lead_plan_cursor(self):
        import shutil
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        bus = chat_events.ChatEventBus()
        for idx in range(1, 6):
            bus.publish(
                project_id="proj-default",
                task_id="TASK-AABB1234",
                sender_role="dsh",
                kind="worker_progress",
                text=f"before-disconnect-{idx}",
            )
        server, origin, _, _ = self._start_server(event_bus=bus)
        port = server.server_port
        wb_js = Path(__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js"

        # Part A: Delayed A->B note & review responses + local draft Diff/Review isolation
        async_switch_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const wbCode = fs.readFileSync(process.argv[1], 'utf8');

class FakeNode {
  constructor(tag, id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = {
      _set: new Set(),
      add: (...a) => a.forEach((x) => this.classList._set.add(x)),
      remove: (...a) => a.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    };
    this.attributes = {};
    this.options = [];
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.className = '';
  }
  append(...items) {
    for (const item of items) {
      if (item && typeof item === 'object') this.children.push(item);
      else if (item !== undefined && item !== null) this.children.push(new FakeNode('#text'));
    }
  }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  focus() {}
  blur() {}
  remove() {}
  querySelector() { return new FakeNode('div'); }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 20 }; }
  click() { (this.listeners.click || []).forEach((fn) => fn({ preventDefault() {}, stopPropagation() {} })); }
}

const byId = new Map();
const getEl = (id) => {
  if (!byId.has(id)) {
    const el = new FakeNode(id.includes('role') || id.includes('select') || id === 'approval-tier' ? 'select' : 'div', id);
    if (id === 'review-mode-select') el.value = 'committee';
    if (id === 'diff-role') { el.value = 'dsh'; el.options = [{ value: 'dsh' }]; }
    byId.set(id, el);
  }
  return byId.get(id);
};

let snapshotPollFn = null;
const headNode = new FakeNode('head');
headNode.append = (...items) => {
  for (const item of items) {
    if (item && typeof item.onload === 'function') queueMicrotask(() => item.onload());
  }
};

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}
const noteDeferredA = deferred();
const reviewDeferredA = deferred();
const fetchLog = [];

const document = {
  body: new FakeNode('body'),
  head: headNode,
  getElementById: getEl,
  createElement: (tag) => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: (t) => { const n = new FakeNode('#text'); n.textContent = String(t ?? ''); return n; },
  querySelector: () => new FakeNode('div'),
  querySelectorAll: () => [],
  addEventListener() {},
};

const windowObj = {
  SANYUAN_SAMPLE: {
    contractVersion: '2.2.0',
    projectId: 'proj-default',
    task: { id: 'TASK-AAAA1111', title: 'Task A' },
    agents: [{ id: 'codex', activity: { state: 'executing' } }, { id: 'dsh', activity: { state: 'executing' } }],
    bindingSessions: [{ id: 'codex', state: 'verified' }, { id: 'dsh', state: 'verified' }],
  },
  SANYUAN_WINDOW_META: { stale: false },
  innerWidth: 1280,
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  localStorage: { getItem: () => null, setItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  EventSource: class { addEventListener() {} close() {} },
  Event: class Event { constructor(t) { this.type = t; } },
  addEventListener() {},
  dispatchEvent() {},
  requestAnimationFrame: () => {},
  setTimeout: (fn, ms) => { if (ms === 8000 && typeof fn === 'function') snapshotPollFn = fn; return 1; },
  clearTimeout: () => {},
  navigator: {},
};

async function fakeFetch(url, opts = {}) {
  const full = String(url);
  fetchLog.push({ url: full, method: opts.method || 'GET', body: opts.body || '' });
  if (full === '/api/tasks/TASK-AAAA1111/messages' && opts.method === 'POST') {
    return noteDeferredA.promise;
  }
  if (full === '/api/reviews/run') {
    const parsed = JSON.parse(opts.body || '{}');
    if (parsed.task_ref === 'TASK-AAAA1111') return reviewDeferredA.promise;
  }
  if (full.startsWith('/api/tasks/') || full === '/api/projects') {
    return new Response(JSON.stringify({ ok: true, projects: [], messages: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  }
  return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
}

const sandbox = {
  window: windowObj, document, fetch: fakeFetch, crypto: globalThis.crypto,
  AbortSignal: globalThis.AbortSignal, URLSearchParams: globalThis.URLSearchParams,
  TextEncoder: globalThis.TextEncoder, Event: windowObj.Event, console, Map, Set, WeakMap,
};
sandbox.window.document = document;
sandbox.window.fetch = fakeFetch;
vm.runInNewContext(wbCode, sandbox);

function dumpText(el) {
  let out = el.textContent || '';
  for (const ch of (el.children || [])) out += '\n' + dumpText(ch);
  return out;
}

(async () => {
  // Send note and review on Task A, leaving both in-flight
  getEl('draft-message').value = 'note for A';
  getEl('teamup-draft').listeners.submit[0]({ preventDefault() {} });
  getEl('review-run-btn').click();
  await new Promise((r) => setTimeout(r, 20));

  // Switch to Task B while Task A requests are in flight
  windowObj.SANYUAN_SAMPLE = {
    contractVersion: '2.2.0',
    projectId: 'proj-default',
    task: { id: 'TASK-BBBB2222', title: 'Task B' },
    agents: [{ id: 'codex', activity: { state: 'executing' } }, { id: 'dsh', activity: { state: 'executing' } }],
    bindingSessions: [{ id: 'codex', state: 'verified' }, { id: 'dsh', state: 'verified' }],
  };
  snapshotPollFn();
  await new Promise((r) => setTimeout(r, 30));
  getEl('draft-message').value = 'typing in B';
  getEl('draft-status').textContent = '';

  // Release delayed Task A responses
  noteDeferredA.resolve(new Response(JSON.stringify({
    ok: true,
    deliveryMode: 'local_workbench_note',
    deliveredToHosts: false,
    message: { id: 901, task_id: 'TASK-AAAA1111', sender_role: 'user', msg_kind: 'user_followup', body: 'note for A', meta: { deliveryMode: 'local_workbench_note', deliveredToHosts: false } },
    event: { id: 'ev-a-note', seq: 77, taskId: 'TASK-AAAA1111', projectId: 'proj-default', senderRole: 'user', kind: 'user_followup', text: 'note for A', meta: { msgId: 901, deliveryMode: 'local_workbench_note' } },
  }), { status: 201, headers: { 'Content-Type': 'application/json' } }));

  reviewDeferredA.resolve(new Response(JSON.stringify({
    ok: true,
    reviewSource: 'snapshot_state_rules',
    advisoryOnly: true,
    independentReview: false,
    review: {
      taskRef: 'TASK-AAAA1111', mode: 'committee', verdict: 'blocker', blocksRelease: true,
      advisoryOnly: true, independentReview: false, reviewSource: 'snapshot_state_rules',
      summary: 'A blocker should never render on B', findings: [{ severity: 'blocker', role: 'dsh', lens: 'authority', summary: 'A only finding' }],
      reviewers: [],
    },
  }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  await new Promise((r) => setTimeout(r, 50));

  assert.strictEqual(getEl('draft-message').value, 'typing in B', 'Task B input was cleared by Task A response!');
  assert.strictEqual(getEl('draft-status').textContent, '', 'Task B status was overwritten by Task A note response!');
  assert(!dumpText(getEl('draft-history')).includes('note for A'), 'Task A note rendered in Task B history!');
  assert.strictEqual(dumpText(getEl('review-results')).trim(), '', 'Task A review rendered on Task B!');
  assert.strictEqual(dumpText(getEl('review-blocker-banner')).trim(), '', 'Task A blocker banner rendered on Task B!');
  assert(!dumpText(getEl('kanban-col-review')).includes('review-blocker-card') && !dumpText(getEl('kanban-col-review')).includes('阻断'), 'Task A blocker card leaked to Task B kanban!');

  // Select local draft task -> Diff & Review must refuse without hitting live snapshot TASK-BBBB2222
  const diffCountBefore = fetchLog.filter((c) => c.url.startsWith('/api/diff')).length;
  const revCountBefore = fetchLog.filter((c) => c.url === '/api/reviews/run').length;
  getEl('new-task-btn').click();
  await new Promise((r) => setTimeout(r, 20));
  getEl('diff-load').click();
  getEl('review-run-btn').click();
  await new Promise((r) => setTimeout(r, 30));
  assert.strictEqual(fetchLog.filter((c) => c.url.startsWith('/api/diff')).length, diffCountBefore, 'Draft clicked diff hit backend!');
  assert.strictEqual(fetchLog.filter((c) => c.url === '/api/reviews/run').length, revCountBefore, 'Draft clicked review hit backend!');
  assert(getEl('diff-status').textContent.includes('草案'), 'Expected draft diff guard message');
  assert(getEl('review-status').textContent.includes('草案'), 'Expected draft review guard message');
  console.log('ASYNC_SWITCH_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc_a = subprocess.run(
            [node, "-e", async_switch_script, str(wb_js)],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(proc_a.returncode, 0, msg=f"async A->B test failed:\n{proc_a.stderr}\n{proc_a.stdout}")
        self.assertIn("ASYNC_SWITCH_OK", proc_a.stdout)

        # Part B: Disconnected cursor + real POST /api/lead/plan + unread events 6..8 replay
        cursor_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const wbCode = fs.readFileSync(process.argv[1], 'utf8');
const BASE_ORIGIN = process.argv[2];

class FakeNode {
  constructor(tag, id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = {
      _set: new Set(),
      add: (...a) => a.forEach((x) => this.classList._set.add(x)),
      remove: (...a) => a.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    };
    this.attributes = {};
    this.options = [];
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.className = '';
  }
  append(...items) {
    for (const item of items) {
      if (item && typeof item === 'object') this.children.push(item);
      else if (item !== undefined && item !== null) this.children.push(new FakeNode('#text'));
    }
  }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  focus() {}
  blur() {}
  remove() {}
  querySelector() { return new FakeNode('div'); }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 20 }; }
  click() { (this.listeners.click || []).forEach((fn) => fn({ preventDefault() {}, stopPropagation() {} })); }
}

const byId = new Map();
const getEl = (id) => {
  if (!byId.has(id)) {
    const el = new FakeNode(id.includes('role') || id.includes('select') || id === 'approval-tier' ? 'select' : 'div', id);
    if (id === 'review-mode-select') el.value = 'committee';
    if (id === 'diff-role') { el.value = 'dsh'; el.options = [{ value: 'dsh' }]; }
    byId.set(id, el);
  }
  return byId.get(id);
};

let esInstance = null;
let pollTimerFn = null;
const eventSinceCalls = [];
const document = {
  body: new FakeNode('body'),
  head: new FakeNode('head'),
  getElementById: getEl,
  createElement: (tag) => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: (t) => { const n = new FakeNode('#text'); n.textContent = String(t ?? ''); return n; },
  querySelector: () => new FakeNode('div'),
  querySelectorAll: () => [],
  addEventListener() {},
};

const windowObj = {
  SANYUAN_SAMPLE: {
    contractVersion: '2.2.0',
    projectId: 'proj-default',
    task: { id: 'TASK-AABB1234', title: 'Cursor Live Task' },
    agents: [{ id: 'codex', activity: { state: 'executing' } }, { id: 'dsh', activity: { state: 'executing' } }],
    bindingSessions: [{ id: 'codex', state: 'verified' }, { id: 'dsh', state: 'verified' }],
  },
  SANYUAN_WINDOW_META: { stale: false },
  innerWidth: 1280,
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  localStorage: { getItem: () => null, setItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  EventSource: class { constructor(u) { this.url = u; esInstance = this; } addEventListener() {} close() {} },
  Event: class Event { constructor(t) { this.type = t; } },
  addEventListener() {},
  dispatchEvent() {},
  requestAnimationFrame: () => {},
  setTimeout: (fn, ms) => { if (ms === 3000 && typeof fn === 'function') pollTimerFn = fn; return 1; },
  clearTimeout: () => {},
  navigator: {},
};

async function fakeFetch(url, opts = {}) {
  const full = String(url);
  if (full.startsWith('/api/events?')) {
    eventSinceCalls.push(full);
    return fetch(BASE_ORIGIN + full, { headers: { Origin: BASE_ORIGIN } });
  }
  if (full === '/api/lead/plan') {
    return fetch(BASE_ORIGIN + full, { method: 'POST', headers: { Origin: BASE_ORIGIN, 'Content-Type': 'application/json' }, body: opts.body });
  }
  if (full === '/api/drafts/propose') {
    return new Response(JSON.stringify({ ok: true, requestId: 'req-' + 'a'.repeat(64), state: 'pending' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
  }
  if (full.startsWith('/api/tasks/') || full === '/api/projects') {
    return new Response(JSON.stringify({ ok: true, projects: [], messages: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  }
  return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
}

const sandbox = {
  window: windowObj, document, fetch: fakeFetch, crypto: globalThis.crypto,
  AbortSignal: globalThis.AbortSignal, URLSearchParams: globalThis.URLSearchParams,
  TextEncoder: globalThis.TextEncoder, Event: windowObj.Event, console, Map, Set, WeakMap,
};
sandbox.window.document = document;
sandbox.window.fetch = fakeFetch;
vm.runInNewContext(wbCode, sandbox);

function dumpText(el) {
  let out = el.textContent || '';
  for (const ch of (el.children || [])) out += '\n' + dumpText(ch);
  return out;
}

(async () => {
  // 1) Initial poll catches up to seq 5 (wait up to 1s for async localhost fetch completion)
  esInstance.onerror();
  for (let w = 0; w < 40 && !dumpText(getEl('draft-history')).includes('before-disconnect-5'); w += 1) {
    await new Promise((r) => setTimeout(r, 25));
  }
  assert(dumpText(getEl('draft-history')).includes('before-disconnect-5'), 'Initial events 1..5 not loaded');

  // 2) While disconnected, server publishes seq 6..8 (done by caller via /api/_seed before or mid-run: wait, trigger HTTP helper? No, use a sub-script or publish from Node via HTTP /messages? Even simpler: Python spawns Node with two phases OR fakeFetch tells server via custom control header? Best: post /api/tasks/TASK-AABB1234/messages right here to mint seq 6..8 on real ChatEventBus!)
  for (let i = 6; i <= 8; i += 1) {
    const r = await fetch(BASE_ORIGIN + '/api/tasks/TASK-AABB1234/messages', {
      method: 'POST',
      headers: { Origin: BASE_ORIGIN, 'Content-Type': 'application/json' },
      body: JSON.stringify({ project_id: 'proj-default', body: 'unread-while-offline-' + i }),
    });
    assert.strictEqual(r.status, 201);
  }

  // 3) Create local draft and run real POST /api/lead/plan (publishes seq 9,10 onto ChatEventBus & returns them)
  getEl('new-task-btn').click();
  await new Promise((r) => setTimeout(r, 20));
  getEl('draft-message').value = '修复工作台游标问题';
  getEl('teamup-draft').listeners.submit[0]({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 120));

  // 4) Reconnect poll -> MUST query since=5 (NOT since=10!)
  const callsBeforeResume = eventSinceCalls.length;
  assert(typeof pollTimerFn === 'function', 'Poll timer missing');
  await pollTimerFn();
  await new Promise((r) => setTimeout(r, 100));
  const resumedCalls = eventSinceCalls.slice(callsBeforeResume);
  assert(resumedCalls.some((u) => u.includes('since=5')), 'Resumed poll skipped cursor 5: ' + JSON.stringify(resumedCalls));

  // Switch back to live TASK-AABB1234 in project-tree and confirm seq 6, 7, 8 are all present
  const navButtons = [];
  function collectButtons(n) {
    if (String(n.className || '').includes('task-nav-item')) navButtons.push(n);
    for (const ch of (n.children || [])) collectButtons(ch);
  }
  collectButtons(getEl('project-tree'));
  const liveNav = navButtons.find((b) => dumpText(b).includes('Cursor Live Task'));
  assert(liveNav, 'Could not find live task button in sidebar');
  liveNav.click();
  await new Promise((r) => setTimeout(r, 40));
  const liveDump = dumpText(getEl('draft-history'));
  for (let i = 6; i <= 8; i += 1) {
    assert(liveDump.includes('unread-while-offline-' + i), 'Missing unread event ' + i);
  }
  console.log('CURSOR_RESUME_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc_b = subprocess.run(
            [node, "-e", cursor_script, str(wb_js), origin],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(proc_b.returncode, 0, msg=f"cursor resume test failed:\n{proc_b.stderr}\n{proc_b.stdout}")
        self.assertIn("CURSOR_RESUME_OK", proc_b.stdout)

    def test_lead_discuss_and_bakeoff_summary_endpoints(self):
        secret_tok = "sk-live-secret-9876543210abcdef"
        readable_calls: list[tuple[str, str]] = []

        def fake_readable_diff(*, task_ref: str, role: str):
            readable_calls.append((task_ref, role))
            if role == "dsh":
                return (
                    [
                        {
                            "path": "docs/proposals/bakeoff-11223344-dsh.md",
                            "status": "added",
                            "unified": f"@@ -0,0 +1,2 @@\n+# DSH 方案：独立状态机\n+token={secret_tok}",
                            "rows": [],
                        }
                    ],
                    False,
                )
            return (
                [
                    {
                        "path": "docs/proposals/bakeoff-11223344-opencode.md",
                        "status": "added",
                        "unified": "@@ -0,0 +1,2 @@\n+# OpenCode 方案：轻量适配器\n+简单直接",
                        "rows": [],
                    }
                ],
                False,
            )

        server, origin, _, _ = self._start_server(
            snapshot={
                "contractVersion": "2.2.0",
                "projectId": "proj-default",
                "task": {
                    "id": "TASK-AABB1234",
                    "title": "P2 联调",
                    "bakeoff": {
                        "enabled": True,
                        "participants": ["dsh", "opencode"],
                        "proposalPaths": {
                            "dsh": ["docs/proposals/bakeoff-11223344-dsh.md"],
                            "opencode": ["docs/proposals/bakeoff-11223344-opencode.md"],
                        },
                    },
                },
                "approvalPolicy": "auto",
                "source": {"snapshotId": "SNAPSHOT-12345678"},
                "stardust": {
                    "quota": {
                        "dsh": {"remainingRatio": 0.08, "contextRatio": 0.40},
                        "opencode": {"remainingRatio": 0.90, "contextRatio": 0.20},
                        "kimicode": {"remainingRatio": 0.85, "contextRatio": 0.30},
                        "codex": {"remainingRatio": 0.80, "contextRatio": 0.25},
                    }
                },
                "agents": [
                    {"id": "codex", "activity": {"state": "executing"}},
                    {
                        "id": "dsh",
                        "activity": {"state": "handed-back"},
                        "assignment": {"currentAttemptId": "ATT-01234567"},
                        "receipts": [
                            {"kind": "returned", "attemptId": "ATT-01234567", "publicRef": "RCP-01234567"}
                        ],
                    },
                    {
                        "id": "opencode",
                        "activity": {"state": "handed-back"},
                        "assignment": {"currentAttemptId": "ATT-89ABCDEF"},
                        "receipts": [
                            {"kind": "returned", "attemptId": "ATT-89ABCDEF", "publicRef": "RCP-89ABCDEF"}
                        ],
                    },
                ],
            },
            readable_diff_fn=fake_readable_diff,
            lead_discusser=lambda prompt, ctx: {
                "reply": f"已就「{prompt[:20]}」分析边界，建议先比稿。",
                "title": "认证对比",
                "suggestedRoles": ["dsh", "kimicode"],
                "bakeoffSuggested": True,
                "readyToDispatch": True,
                "controllerUsed": "codex",
            },
        )
        port = server.server_port
        headers = {"Origin": origin, "Content-Type": "application/json"}

        # Validation failures on /api/lead/discuss
        st, _, _ = self._req(port, "POST", "/api/lead/discuss", body={"unknown": 1}, headers=headers)
        self.assertEqual(st, 400)
        st, _, _ = self._req(port, "POST", "/api/lead/discuss", body={"mode": "bad", "prompt": "hi"}, headers=headers)
        self.assertEqual(st, 400)
        st, _, _ = self._req(port, "POST", "/api/lead/discuss", body={"prompt": "   "}, headers=headers)
        self.assertEqual(st, 400)
        st, _, _ = self._req(port, "POST", "/api/lead/discuss", body={"prompt": "a\x00b"}, headers=headers)
        self.assertEqual(st, 400)
        st, tab_raw, _ = self._req(port, "POST", "/api/lead/discuss", body={"prompt": "a\tb 👨‍💻"}, headers=headers)
        self.assertEqual(st, 200)
        self.assertIn("a", json.loads(tab_raw)["discussion"]["reply"])
        st, _, _ = self._req(port, "POST", "/api/lead/discuss", body={"prompt": "test", "preferred_roles": ["codex"]}, headers=headers)
        self.assertEqual(st, 400)
        # Live task_ref supplied on /api/lead/discuss must match live snapshot task & project
        st, err_t, _ = self._req(port, "POST", "/api/lead/discuss", body={"prompt": "hi", "task_ref": "TASK-00000000"}, headers=headers)
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(err_t)["code"], "task_id_mismatch")
        # Draft discuss without bakeoffDraft must NOT route event onto live TASK-AABB1234
        st, draft_disc_raw, _ = self._req(
            port,
            "POST",
            "/api/lead/discuss",
            body={"mode": "discuss", "prompt": "简单单端问题", "preferred_roles": ["dsh"]},
            headers=headers,
        )
        self.assertEqual(st, 200)
        draft_disc_payload = json.loads(draft_disc_raw.decode("utf-8"))
        self.assertEqual(draft_disc_payload["event"]["taskId"], "TASK-00000000")

        # Valid discuss call
        st, raw, _ = self._req(
            port,
            "POST",
            "/api/lead/discuss",
            body={
                "mode": "bakeoff",
                "project_id": "proj-default",
                "messages": [
                    {"role": "user", "content": "讨论一下如何设计双端配置同步"},
                ],
            },
            headers=headers,
        )
        self.assertEqual(st, 200)
        payload = json.loads(raw.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["discussion"]["source"], "custom_discusser")
        self.assertIsNotNone(payload["discussion"]["bakeoffDraft"])
        self.assertEqual(payload["event"]["kind"], "lead_summary")
        self.assertEqual(payload["event"]["meta"]["subkind"], "lead_discuss")

        # Capabilities reflect leadDiscuss & bakeoffSynthesis
        st, ops_raw, _ = self._req(port, "GET", "/api/ops/status", headers={"Origin": origin})
        self.assertEqual(st, 200)
        caps = json.loads(ops_raw.decode("utf-8"))["capabilities"]
        self.assertTrue(caps["leadDiscuss"]["wired"])
        self.assertTrue(caps["bakeoffSynthesis"]["readOnly"])

        # Anti-spoofing checks on /api/lead/bakeoff-summary
        st, err_raw, _ = self._req(
            port, "POST", "/api/lead/bakeoff-summary", body={"task_ref": "TASK-00000000"}, headers=headers
        )
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(err_raw)["code"], "task_id_mismatch")
        st, _, _ = self._req(
            port, "POST", "/api/lead/bakeoff-summary", body={"task_ref": "TASK-AABB1234", "prompt": "bad\x00prompt"}, headers=headers
        )
        self.assertEqual(st, 400)
        st, _, _ = self._req(
            port, "POST", "/api/lead/bakeoff-summary", body={"task_ref": "TASK-AABB1234", "roles": ["codex"]}, headers=headers
        )
        self.assertEqual(st, 400)

        st, err_raw, _ = self._req(
            port,
            "POST",
            "/api/lead/bakeoff-summary",
            body={"task_ref": "TASK-AABB1234", "project_id": "proj-other"},
            headers=headers,
        )
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(err_raw)["code"], "project_id_mismatch")

        # Valid read-only bakeoff-summary -> reads diffs, redacts secret, publishes event
        st, bo_raw, _ = self._req(
            port,
            "POST",
            "/api/lead/bakeoff-summary",
            body={"task_ref": "TASK-AABB1234", "project_id": "proj-default"},
            headers=headers,
        )
        self.assertEqual(st, 200)
        self.assertNotIn(secret_tok.encode("utf-8"), bo_raw)
        bo = json.loads(bo_raw.decode("utf-8"))
        self.assertEqual(bo["bakeoff"]["source"], "rules_fallback")
        self.assertEqual(set(bo["bakeoff"]["participants"]), {"dsh", "opencode"})
        self.assertEqual(bo["event"]["meta"]["subkind"], "bakeoff_summary")
        self.assertTrue(readable_calls)

        # Stale snapshot returns 503 snapshot_stale
        window = load_window()
        stale_state = window.WindowState("", "tok", "", 0, snapshot_reader=lambda: None)
        # Note: use WindowState where snapshot returns (dict, offline=True, "")
        stale_reader_state = type(
            "StaleState",
            (),
            {"snapshot": staticmethod(lambda: ({"contractVersion": "2.2.0", "task": {"id": "TASK-AABB1234"}}, True, ""))},
        )()
        with tempfile.TemporaryDirectory() as td2:
            stop2 = threading.Event()
            self.addCleanup(stop2.set)
            h2 = window.make_handler(
                stale_reader_state, False, shared=True, draft_call=Mock(),
                workbench_db_path=Path(td2) / "wb.sqlite3", stop_event=stop2,
            )
            srv2 = window.ThreadingHTTPServer(("127.0.0.1", 0), h2)
            t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
            t2.start()
            self.addCleanup(t2.join, 2)
            self.addCleanup(srv2.server_close)
            self.addCleanup(srv2.shutdown)
            o2 = f"http://127.0.0.1:{srv2.server_port}"
            st2, err2, _ = self._req(
                srv2.server_port,
                "POST",
                "/api/lead/bakeoff-summary",
                body={"task_ref": "TASK-AABB1234"},
                headers={"Origin": o2, "Content-Type": "application/json"},
            )
            self.assertEqual(st2, 503)
            self.assertEqual(json.loads(err2)["code"], "snapshot_stale")

    def test_workbench_js_lead_discuss_bakeoff_async_isolation_and_cursor(self):
        import shutil
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")

        event_bus = chat_events.ChatEventBus()
        for idx in range(1, 5):
            event_bus.publish(
                project_id="proj-default",
                task_id="TASK-AABB1234",
                sender_role="dsh",
                kind="worker_progress",
                text=f"initial-ev-{idx}",
            )

        server, origin, _, _ = self._start_server(
            event_bus=event_bus,
            snapshot={
                "contractVersion": "2.2.0",
                "projectId": "proj-default",
                "task": {
                    "id": "TASK-AABB1234",
                    "title": "P2 联调",
                    "bakeoff": {
                        "enabled": True,
                        "participants": ["dsh", "opencode"],
                        "proposalPaths": {
                            "dsh": ["docs/proposals/bakeoff-00112233-dsh.md"],
                            "opencode": ["docs/proposals/bakeoff-00112233-opencode.md"],
                        },
                    },
                },
                "approvalPolicy": "auto",
                "source": {"snapshotId": "SNAPSHOT-12345678"},
                "agents": [
                    {"id": "codex", "activity": {"state": "executing"}},
                    {"id": "dsh", "activity": {"state": "handed-back"}, "receipts": [{"kind": "returned", "publicRef": "RCP-1"}]},
                    {"id": "opencode", "activity": {"state": "handed-back"}, "receipts": [{"kind": "returned", "publicRef": "RCP-2"}]},
                ],
            },
            readable_diff_fn=lambda *, task_ref, role: (
                [{"path": f"docs/proposals/bakeoff-00112233-{role}.md", "status": "added", "unified": f"+# {role} plan", "rows": []}],
                False,
            ),
            lead_discusser=lambda prompt, ctx: {
                "reply": f"主控分析：{prompt}",
                "title": "方案探讨",
                "suggestedRoles": ["dsh", "kimicode"],
                "bakeoffSuggested": True,
                "readyToDispatch": True,
            },
        )
        wb_js = Path(__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js"
        script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const wbCode = fs.readFileSync(process.argv[1], 'utf8');
const BASE_ORIGIN = process.argv[2];

class FakeNode {
  constructor(tag, id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = {
      _set: new Set(),
      add: (...a) => a.forEach((x) => this.classList._set.add(x)),
      remove: (...a) => a.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    };
    this.attributes = {};
    this.options = [];
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.className = '';
  }
  append(...items) {
    for (const item of items) {
      if (item && typeof item === 'object') this.children.push(item);
      else if (item !== undefined && item !== null) {
        const n = new FakeNode('#text');
        n.textContent = String(item);
        this.children.push(n);
      }
    }
  }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  focus() {}
  blur() {}
  remove() {}
  querySelector() { return new FakeNode('div'); }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 20 }; }
  click() {
    if (this.disabled) return;
    (this.listeners.click || []).forEach((fn) => fn({ preventDefault() {}, stopPropagation() {} }));
  }
}

const byId = new Map();
const getEl = (id) => {
  if (!byId.has(id)) {
    const tag = id.includes('role') || id.includes('select') || id === 'approval-tier' || id === 'composer-mode' ? 'select' : 'div';
    const el = new FakeNode(tag, id);
    if (id === 'composer-mode') el.value = 'dispatch';
    if (id === 'approval-tier') el.value = 'auto';
    if (id === 'diff-role') { el.value = 'dsh'; el.options = [{ value: 'dsh' }, { value: 'opencode' }]; }
    byId.set(id, el);
  }
  return byId.get(id);
};

let esInstance = null;
let pollTimerFn = null;
let gateResolve = null;
let injectSseBeforeBakeoffReturn = false;
const eventSinceCalls = [];
const fetchLog = [];

const document = {
  body: new FakeNode('body'),
  head: new FakeNode('head'),
  getElementById: getEl,
  createElement: (tag) => new FakeNode(tag),
  createElementNS: (_ns, tag) => new FakeNode(tag),
  createTextNode: (t) => { const n = new FakeNode('#text'); n.textContent = String(t ?? ''); return n; },
  querySelector: () => new FakeNode('div'),
  querySelectorAll: () => [],
  addEventListener() {},
};

const windowObj = {
  SANYUAN_SAMPLE: {
    contractVersion: '2.2.0',
    projectId: 'proj-default',
    task: {
      id: 'TASK-AABB1234',
      title: 'Live Task',
      bakeoff: {
        enabled: true,
        participants: ['dsh', 'opencode'],
        proposalPaths: {
          dsh: ['docs/proposals/bakeoff-00112233-dsh.md'],
          opencode: ['docs/proposals/bakeoff-00112233-opencode.md'],
        },
      },
    },
    agents: [
      { id: 'codex', activity: { state: 'executing' } },
      { id: 'dsh', activity: { state: 'handed-back' }, receipts: [{ kind: 'returned', publicRef: 'RCP-1' }] },
      { id: 'opencode', activity: { state: 'handed-back' }, receipts: [{ kind: 'returned', publicRef: 'RCP-2' }] },
    ],
    bindingSessions: [
      { id: 'codex', state: 'verified' },
      { id: 'dsh', state: 'verified' },
      { id: 'opencode', state: 'verified' },
    ],
  },
  SANYUAN_WINDOW_META: { stale: false },
  innerWidth: 1280,
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  localStorage: { getItem: () => null, setItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  EventSource: class { constructor(u) { this.url = u; esInstance = this; } addEventListener() {} close() {} },
  Event: class Event { constructor(t) { this.type = t; } },
  addEventListener() {},
  dispatchEvent() {},
  requestAnimationFrame: () => {},
  setTimeout: (fn, ms) => { if (ms === 3000 && typeof fn === 'function') pollTimerFn = fn; return 1; },
  clearTimeout: () => {},
  navigator: {},
};

async function fakeFetch(url, opts = {}) {
  const full = String(url);
  const body = opts.body ? JSON.parse(opts.body) : null;
  fetchLog.push({ url: full, body });
  if (full.startsWith('/api/events?')) {
    eventSinceCalls.push(full);
    return fetch(BASE_ORIGIN + full, { headers: { Origin: BASE_ORIGIN } });
  }
  if (full === '/api/lead/discuss' && body && body.messages && body.messages[0].content.includes('DELAY_SWITCH')) {
    await new Promise((r) => { gateResolve = r; });
  }
  if (full === '/api/lead/discuss' || full === '/api/lead/bakeoff-summary') {
    const resp = await fetch(BASE_ORIGIN + full, {
      method: 'POST',
      headers: { Origin: BASE_ORIGIN, 'Content-Type': 'application/json' },
      body: opts.body,
    });
    if (injectSseBeforeBakeoffReturn && full === '/api/lead/bakeoff-summary') {
      const cloned = await resp.clone().json();
      if (cloned?.event && typeof esInstance.onmessage === 'function') {
        esInstance.onmessage({ data: JSON.stringify(cloned.event) });
      }
    }
    return resp;
  }
  if (full === '/api/drafts/propose') {
    return new Response(JSON.stringify({ ok: true, requestId: 'start-' + 'b'.repeat(32), state: 'pending' }), {
      status: 202,
      headers: { 'Content-Type': 'application/json' },
    });
  }
  if (full.startsWith('/api/tasks/') || full === '/api/projects') {
    return new Response(JSON.stringify({ ok: true, projects: [], messages: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  }
  return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
}

const sandbox = {
  window: windowObj, document, fetch: fakeFetch, crypto: globalThis.crypto,
  AbortSignal: globalThis.AbortSignal, URLSearchParams: globalThis.URLSearchParams,
  TextEncoder: globalThis.TextEncoder, Event: windowObj.Event, console, Map, Set, WeakMap,
};
sandbox.window.document = document;
sandbox.window.fetch = fakeFetch;
vm.runInNewContext(wbCode, sandbox);

function dumpText(el) {
  let out = el.textContent || '';
  for (const ch of (el.children || [])) out += '\n' + dumpText(ch);
  return out;
}
function findAll(el, pred, acc = []) {
  if (pred(el)) acc.push(el);
  for (const ch of (el.children || [])) findAll(ch, pred, acc);
  return acc;
}

(async () => {
  // Initial poll up to seq 4
  esInstance.onerror();
  for (let i = 0; i < 60 && !dumpText(getEl('draft-history')).includes('initial-ev-4'); i += 1) {
    await new Promise((r) => setTimeout(r, 25));
  }
  assert(dumpText(getEl('draft-history')).includes('initial-ev-4'));
  assert.strictEqual(getEl('chat-bakeoff-btn').hidden, false, 'Bakeoff summary button should be visible on multi-worker live task');

  // 1) Publish unread seq 5 while disconnected
  const msgRes = await fetch(BASE_ORIGIN + '/api/tasks/TASK-AABB1234/messages', {
    method: 'POST',
    headers: { Origin: BASE_ORIGIN, 'Content-Type': 'application/json' },
    body: JSON.stringify({ project_id: 'proj-default', body: 'offline-msg-5' }),
  });
  assert.strictEqual(msgRes.status, 201);

  // 2) Switch to discuss mode on new draft task; MUST NOT hit /api/drafts/propose or advance lastEventSeq
  getEl('new-task-btn').click();
  await new Promise((r) => setTimeout(r, 20));
  getEl('composer-mode').value = 'discuss';
  getEl('draft-message').value = '对比缓存方案';
  const proposeBefore = fetchLog.filter((c) => c.url === '/api/drafts/propose').length;
  await getEl('teamup-draft').listeners.submit[0]({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 80));
  assert.strictEqual(fetchLog.filter((c) => c.url === '/api/drafts/propose').length, proposeBefore, 'Discuss mode must NOT auto-submit draft!');
  const histTxt = dumpText(getEl('draft-history'));
  assert(histTxt.includes('主控分析：对比缓存方案'), 'Missing discuss reply in chat history');

  // 3) Toggle extra role opencode and click "发起比稿" -> submits disjoint bakeoff paths!
  const opencodePill = findAll(getEl('draft-history'), (n) => n.textContent === 'OpenCode')[0];
  assert(opencodePill, 'Missing opencode role pill');
  opencodePill.click();
  const launchBakeoffBtn = findAll(getEl('draft-history'), (n) => n.textContent === '发起比稿')[0];
  assert(launchBakeoffBtn && !launchBakeoffBtn.disabled, 'Launch bakeoff button missing or disabled');
  launchBakeoffBtn.click();
  await new Promise((r) => setTimeout(r, 60));
  const lastPropose = fetchLog.filter((c) => c.url === '/api/drafts/propose').pop();
  assert(lastPropose && lastPropose.body.plan.dsh && lastPropose.body.plan.opencode && lastPropose.body.plan.codex);
  assert(lastPropose.body.plan.dsh.includes('docs/proposals/bakeoff-'));
  assert(lastPropose.body.plan.opencode.includes('docs/proposals/bakeoff-'));

  // 4) Poll resume MUST still query since=4 and recover offline-msg-5
  const idxBefore = eventSinceCalls.length;
  await pollTimerFn();
  await new Promise((r) => setTimeout(r, 80));
  assert(eventSinceCalls.slice(idxBefore).some((u) => u.includes('since=4')), 'Discuss skipped event cursor!');

  // 5) Async task switch isolation during in-flight /api/lead/discuss
  getEl('new-task-btn').click();
  await new Promise((r) => setTimeout(r, 20));
  getEl('composer-mode').value = 'discuss';
  getEl('draft-message').value = 'DELAY_SWITCH 方案';
  const inflight = getEl('teamup-draft').listeners.submit[0]({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 20));
  getEl('new-task-btn').click();
  getEl('draft-message').value = 'task B draft input';
  gateResolve();
  await inflight;
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(getEl('draft-message').value, 'task B draft input');
  assert(!dumpText(getEl('draft-history')).includes('DELAY_SWITCH 方案'), 'Delayed discuss reply leaked into Task B!');

  // 6) Switch back to live task and trigger #chat-bakeoff-btn, verifying SSE-first race yields ZERO duplicate cards
  const liveNav = findAll(getEl('project-tree'), (n) => String(n.className || '').includes('task-nav-item') && dumpText(n).includes('Live Task'))[0];
  assert(liveNav, 'Missing live task nav item');
  liveNav.click();
  await new Promise((r) => setTimeout(r, 40));
  assert(dumpText(getEl('draft-history')).includes('offline-msg-5'), 'Live task missed unread msg 5');
  getEl('chat-bakeoff-btn').click();
  await new Promise((r) => setTimeout(r, 80));
  const liveDump = dumpText(getEl('draft-history'));
  assert(liveDump.includes('docs/proposals/bakeoff-00112233-dsh.md'), 'Missing bakeoff-summary comparison paths');
  assert(liveDump.includes('主控建议：'), 'Missing bakeoff recommendation box');

  // Re-trigger via real SSE frame arriving BEFORE HTTP POST resolves
  injectSseBeforeBakeoffReturn = true;
  const beforeRecCount = findAll(getEl('draft-history'), (n) => String(n.className || '').includes('bakeoff-rec-box')).length;
  getEl('chat-bakeoff-btn').click();
  for (let w = 0; w < 40 && findAll(getEl('draft-history'), (n) => String(n.className || '').includes('bakeoff-rec-box')).length < beforeRecCount + 1; w += 1) {
    await new Promise((r) => setTimeout(r, 25));
  }
  await new Promise((r) => setTimeout(r, 40));
  const afterRecCount = findAll(getEl('draft-history'), (n) => String(n.className || '').includes('bakeoff-rec-box')).length;
  assert.strictEqual(afterRecCount, beforeRecCount + 1, 'SSE-first race caused duplicate bakeoff-summary card!');
  console.log('PHASE11_VM_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            [node, "-e", script, str(wb_js), origin],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"Phase 11 VM test failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("PHASE11_VM_OK", proc.stdout)

    def test_phase11_1_codex_blockers_http_and_vm_isolation(self):
        import shutil

        # Blocker 4: kimi_board.main defaults enable_local_lead_cli=False
        window = load_window()
        captured_main_kwargs: dict = {}

        class _FakeSrv:
            server_port = 0
            daemon_threads = False

            def serve_forever(self):
                raise KeyboardInterrupt()

            def server_close(self):
                pass

        def _fake_make_handler(*args, **kwargs):
            captured_main_kwargs.update(kwargs)
            return Mock()

        with patch.object(window, "make_handler", side_effect=_fake_make_handler), \
             patch.object(window, "ThreadingHTTPServer", return_value=_FakeSrv()):
            window.main(["--demo", "--port", "0"])
        self.assertFalse(captured_main_kwargs["enable_local_lead_cli"])

        # Blockers 3, 4, 5 HTTP checks:
        # 1) Normal non-bakeoff task rejects /api/lead/bakeoff-summary with 409 not_a_bakeoff_task
        # 2) Slow runner hits 504 lead_timeout WITHOUT emitting late ChatEventBus event
        # 3) Round 1 3300 chars + \t + ZWJ emoji returns <=2400 & succeeds when round-tripped into Round 2
        bus = chat_events.ChatEventBus()
        call_counter = {"n": 0}

        def _round_trip_discusser(prompt, ctx):
            call_counter["n"] += 1
            if "SLEEP_TIMEOUT" in prompt:
                time.sleep(0.35)
                return {"reply": "late-should-never-publish"}
            if call_counter["n"] == 1:
                return {
                    "reply": "第一行\t缩进\t开发👨‍💻：" + ("长" * 3300),
                    "title": "架构比选",
                    "suggestedRoles": ["dsh", "kimicode"],
                    "readyToDispatch": False,
                }
            return {
                "reply": "已记录选择方案B并带上高安全边界。",
                "title": "架构比选",
                "suggestedRoles": ["dsh", "kimicode"],
                "readyToDispatch": True,
            }

        server, origin, _, _ = self._start_server(
            event_bus=bus,
            lead_discusser=_round_trip_discusser,
            lead_request_budget_sec=0.12,
        )
        port = server.server_port
        headers = {"Origin": origin, "Content-Type": "application/json"}

        st_non_bo, non_bo_raw, _ = self._req(
            port, "POST", "/api/lead/bakeoff-summary", body={"task_ref": "TASK-AABB1234"}, headers=headers,
        )
        self.assertEqual(st_non_bo, 409)
        self.assertEqual(json.loads(non_bo_raw)["code"], "not_a_bakeoff_task")

        st1, r1_raw, _ = self._req(
            port, "POST", "/api/lead/discuss", body={"mode": "discuss", "prompt": "讨论认证方案"}, headers=headers,
        )
        self.assertEqual(st1, 200)
        r1 = json.loads(r1_raw)["discussion"]
        self.assertLessEqual(len(r1["reply"]), 2400)
        self.assertFalse(r1["readyToDispatch"])
        self.assertIsNone(r1["bakeoffDraft"])
        self.assertIsNone(r1["dispatchDraft"])
        self.assertIn("👨‍💻", r1["reply"])

        st2, r2_raw, _ = self._req(
            port,
            "POST",
            "/api/lead/discuss",
            body={
                "mode": "discuss",
                "messages": [
                    {"role": "user", "content": "讨论认证方案"},
                    {"role": "assistant", "content": r1["reply"]},
                    {"role": "user", "content": "选择方案 B\t并保留 High IL 👨‍💻"},
                ],
            },
            headers=headers,
        )
        self.assertEqual(st2, 200)
        r2 = json.loads(r2_raw)["discussion"]
        self.assertTrue(r2["readyToDispatch"])
        self.assertIsNotNone(r2["bakeoffDraft"])

        # Final user turn > 2400 still returns 400
        st_long, _, _ = self._req(
            port, "POST", "/api/lead/discuss", body={"prompt": "超" * 2401}, headers=headers,
        )
        self.assertEqual(st_long, 400)

        # Timeout returns 504 and publishes ZERO late events
        ev_count_before = len(bus.replay_info(0)["events"])
        st_to, to_raw, _ = self._req(
            port, "POST", "/api/lead/discuss", body={"prompt": "SLEEP_TIMEOUT"}, headers=headers,
        )
        self.assertEqual(st_to, 504)
        self.assertEqual(json.loads(to_raw)["code"], "lead_timeout")
        time.sleep(0.3)
        self.assertEqual(len(bus.replay_info(0)["events"]), ev_count_before)

        # Blocker 6 (and Blocker 3 hidden #chat-bakeoff-btn & Blocker 5 readyToDispatch gate) Node VM test
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        wb_js = Path(__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js"
        vm_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const wbCode = fs.readFileSync(process.argv[1], 'utf8');

class FakeNode {
  constructor(tag, id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = {
      _set: new Set(),
      add: (...a) => a.forEach((x) => this.classList._set.add(x)),
      remove: (...a) => a.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    };
    this.hidden = false;
    this.disabled = false;
    this.textContent = '';
    this.value = '';
    this.options = [];
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener(type, fn) { if (this.listeners[type]) this.listeners[type] = this.listeners[type].filter((f) => f !== fn); }
  append(...items) { for (const x of items) if (x && typeof x === 'object') this.children.push(x); }
  prepend(...items) { for (const x of items.reverse()) if (x && typeof x === 'object') this.children.unshift(x); }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  setAttribute() {}
  getAttribute() { return null; }
  removeAttribute() {}
  focus() {}
  blur() {}
  remove() {}
  getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 20 }; }
  click() { for (const fn of (this.listeners.click || [])) fn({ target: this, preventDefault() {} }); }
  closest() { return null; }
  querySelectorAll() { return []; }
  querySelector() { return null; }
}

const byId = new Map();
function getEl(id) {
  if (!byId.has(id)) byId.set(id, new FakeNode('div', id));
  return byId.get(id);
}
['teamup-workbench', 'todos-split', 'teamup-draft', 'composer-send', 'draft-new-copy',
 'draft-status', 'draft-preview', 'draft-message', 'draft-history', 'workbench-stream',
 'workbench-filter-bar', 'teamup-task-view', 'chat-task-title', 'chat-project-tag',
 'chat-bakeoff-btn', 'chat-diff-btn', 'composer-mode', 'kanban-col-backlog',
 'kanban-col-executing', 'kanban-col-review', 'kanban-count-backlog', 'kanban-count-executing',
 'kanban-count-review', 'teamup-sessions', 'project-tree', 'new-task-btn', 'new-project-btn',
 'project-create-form', 'project-name-input', 'diff-role', 'diff-load', 'diff-split',
 'diff-unified', 'diff-results', 'diff-status', 'approval-tier', 'review-results', 'review-status',
 'approval-modal-plan', 'approval-modal-summary', 'approval-modal-title', 'approval-modal-badge',
 'approval-modal-feedback', 'approval-modal-confirm', 'approval-modal-diff'].forEach(getEl);
getEl('approval-modal').hidden = true;
getEl('project-modal').hidden = true;

const proposeCalls = [];
const statusStateByReq = new Map();
let discussReady = false;
let discussCall = 0;

const fakeFetch = async (url, opts = {}) => {
  const path = String(url);
  if (path === '/api/projects') {
    if ((opts.method || 'GET') === 'POST') {
      return { ok: true, status: 201, async json() { return { ok: true, project: { project_id: 'proj-custom1', name: '自定义组' } }; } };
    }
    return { ok: true, status: 200, async json() { return { ok: true, projects: [] }; } };
  }
  if (path === '/api/lead/discuss') {
    discussCall += 1;
    const isReady = discussReady;
    return {
      ok: true,
      status: 200,
      async json() {
        return {
          ok: true,
          event: { id: 'ev-d-' + discussCall },
          discussion: {
            reply: isReady ? '已定稿，选方案B' : '尚未定稿，请确认约束',
            title: '同讨论多草案测试',
            suggestedRoles: ['dsh', 'kimicode'],
            bakeoffSuggested: isReady,
            readyToDispatch: isReady,
            bakeoffDraft: isReady ? {
              title: '比稿草案A',
              scope: '草案A方案范围',
              participants: ['dsh', 'kimicode'],
              proposalPaths: { dsh: 'docs/proposals/bakeoff-11111111-dsh.md', kimicode: 'docs/proposals/bakeoff-11111111-kimicode.md' },
              plan: { codex: '汇总A', dsh: '写A1', kimicode: '写A2' },
            } : null,
            dispatchDraft: isReady ? {
              title: '派工草案B',
              scope: '草案B方案范围',
              plan: { codex: '汇总B', antigravity: '协调B', opencode: '测试B' },
            } : null,
          },
        };
      },
    };
  }
  if (path === '/api/drafts/propose') {
    const body = JSON.parse(opts.body);
    proposeCalls.push(body);
    const reqId = body.request_id;
    const curState = statusStateByReq.get(reqId) || { state: 'pending' };
    statusStateByReq.set(reqId, curState);
    return { ok: true, status: 202, async json() { return { ok: true, requestId: reqId, ...curState }; } };
  }
  if (path.startsWith('/api/drafts/status')) {
    const reqId = decodeURIComponent(path.split('request_id=')[1] || '');
    const st = statusStateByReq.get(reqId) || { state: 'pending' };
    return { ok: true, status: 200, async json() { return { ok: true, requestId: reqId, ...st }; } };
  }
  if (path.startsWith('/api/events')) return { ok: true, status: 200, async json() { return { ok: true, events: [], cursor: 0, latestSeq: 0 }; } };
  if (path.includes('/messages')) return { ok: true, status: 200, async json() { return { ok: true, messages: [] }; } };
  return { ok: false, status: 404, async json() { return {}; } };
};

let pollTick = null;
const sandbox = {
  console, Math, Date, JSON, Set, Map, WeakMap, Array, Object, String, Number, Boolean,
  TextEncoder, AbortSignal: { timeout: () => undefined },
  Event: class Event { constructor(t) { this.type = t; } },
  crypto: { randomUUID: (() => { let i = 0; return () => '00000000-0000-4000-8000-' + String(++i).padStart(12, '0'); })() },
  fetch: fakeFetch,
  EventSource: undefined,
  document: {
    body: new FakeNode('body'),
    head: new FakeNode('head'),
    getElementById: getEl,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (t) => new FakeNode(t),
    createElementNS: (_ns, t) => new FakeNode(t),
    createTextNode: (txt) => ({ nodeType: 3, textContent: String(txt) }),
    addEventListener() {},
  },
  window: {
    innerWidth: 1440,
    SANYUAN_WINDOW_META: { online: true, stale: false },
    SANYUAN_SAMPLE: {
      contractVersion: '2.2.0',
      projectId: 'proj-default',
      task: { id: 'TASK-AABB1234', title: '普通多端任务' },
      agents: [{ id: 'codex', activity: { state: 'executing' } }, { id: 'dsh', activity: { state: 'executing' } }, { id: 'opencode', activity: { state: 'executing' } }],
    },
    localStorage: { getItem: () => null, setItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    matchMedia: () => ({ matches: true }),
    setTimeout: (fn, ms) => { if (ms === 8000 && !pollTick) pollTick = fn; return 1; },
    clearTimeout() {},
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    requestAnimationFrame: (fn) => fn(),
  },
};
sandbox.document.defaultView = sandbox.window;
vm.runInNewContext(wbCode, sandbox);

function dumpText(n) {
  if (!n) return '';
  let s = n.textContent || '';
  for (const ch of (n.children || [])) s += ' ' + dumpText(ch);
  return s;
}
function findAll(el, pred, acc = []) {
  if (!el || typeof el !== 'object') return acc;
  if (pred(el)) acc.push(el);
  for (const ch of (el.children || [])) findAll(ch, pred, acc);
  return acc;
}

(async () => {
  // Blocker 3: Normal multi-worker task MUST hide #chat-bakeoff-btn
  assert.strictEqual(getEl('chat-bakeoff-btn').hidden, true, 'Bakeoff button must be hidden on non-bakeoff live task');

  // Blocker 5: readyToDispatch=false disables launch buttons
  getEl('new-task-btn').click();
  getEl('composer-mode').value = 'discuss';
  getEl('draft-message').value = '先聊聊方案';
  await getEl('teamup-draft').listeners.submit[0]({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 30));
  const disLaunchA = findAll(getEl('draft-history'), (n) => n.textContent === '发起比稿')[0];
  const disLaunchB = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工')[0];
  assert.strictEqual(disLaunchA.disabled, true);
  assert.strictEqual(disLaunchB.disabled, true);

  // Ready round: submit Draft A (bakeoff), navigate back & submit Draft B (dispatch)
  discussReady = true;
  getEl('draft-message').value = '确认方案B';
  await getEl('teamup-draft').listeners.submit[0]({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 30));
  const discussionNav = findAll(getEl('project-tree'), (n) => String(n.className || '').includes('task-nav-item') && String(n.className || '').includes('is-active'))[0];

  const btnA = findAll(getEl('draft-history'), (n) => n.textContent === '发起比稿').pop();
  assert.strictEqual(btnA.disabled, false);
  btnA.click();
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(proposeCalls.length, 1);
  assert.strictEqual(proposeCalls[0].taskKind, 'bakeoff');
  assert(proposeCalls[0].exclusivePaths && proposeCalls[0].exclusivePaths.dsh);

  // Return to discussion item & submit Draft B from the exact same discussion card
  discussionNav.click();
  await new Promise((r) => setTimeout(r, 20));
  const btnB = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工').pop();
  btnB.click();
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(proposeCalls.length, 2);
  assert.notStrictEqual(proposeCalls[0].request_id, proposeCalls[1].request_id, 'Draft A and Draft B MUST have distinct request IDs');

  // Interleave approval of A while B becomes queued -> verify ZERO mixing!
  statusStateByReq.set(proposeCalls[0].request_id, { state: 'committed', taskId: 'TASK-AAAAAAAA' });
  statusStateByReq.set(proposeCalls[1].request_id, { state: 'queued', position: 1 });
  getEl('draft-status'); // ensure initialized
  await sandbox.fetch('/api/drafts/status?request_id=' + proposeCalls[0].request_id);
  // Trigger UI draft polling script onload
  const scriptObj = {};
  const origAppend = sandbox.document.head.append.bind(sandbox.document.head);
  sandbox.document.head.append = (s) => { origAppend(s); if (s.onload) setTimeout(() => s.onload(), 5); };
  pollTick();
  await new Promise((r) => setTimeout(r, 50));

  const navItems = findAll(getEl('project-tree'), (n) => String(n.className || '').includes('task-nav-item'));
  const itemA = navItems.find((n) => dumpText(n).includes('比稿：同讨论多草案测试'));
  const itemB = navItems.find((n) => dumpText(n).includes('派工草案B'));
  assert(itemA && itemB && itemA !== itemB, 'Draft A and Draft B must stay separate sidebar tasks');
  itemA.click();
  await new Promise((r) => setTimeout(r, 20));
  assert(getEl('draft-status').textContent.includes('TASK-AAAAAAAA'), 'Draft A must show its own taskId');
  assert(!dumpText(getEl('draft-history')).includes('派工草案B'), 'Draft A view must not contain Draft B');
  itemB.click();
  await new Promise((r) => setTimeout(r, 20));
  assert(!getEl('draft-status').textContent.includes('TASK-AAAAAAAA'), 'Draft B MUST NOT show Draft A taskId!');

  // Same body submitted in custom project gets a distinct request_id & truthful default queue notice
  getEl('project-name-input').value = '自定义组';
  await getEl('project-create-form').listeners.submit[0]({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 30));
  getEl('composer-mode').value = 'discuss';
  getEl('draft-message').value = '自定义项目讨论';
  await getEl('teamup-draft').listeners.submit[0]({ preventDefault() {} });
  await new Promise((r) => setTimeout(r, 30));
  const customBtnB = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工').pop();
  customBtnB.click();
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(proposeCalls.length, 3);
  assert.notStrictEqual(proposeCalls[2].request_id, proposeCalls[1].request_id, 'Cross-project same-body draft must create a distinct request_id');
  assert(getEl('draft-status').textContent.includes('默认协调器队列'), 'Custom project must truthfully note default coordinator queue');

  console.log('BLOCKER6_VM_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            [node, "-e", vm_script, str(wb_js)],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"Phase 11.1 VM test failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("BLOCKER6_VM_OK", proc.stdout)

    def test_phase12_telemetry_session_reuse_and_analytics_drawer_vm(self) -> None:
        from contextlib import closing
        import shutil
        from trisession import usage_telemetry
        import sqlite3

        observed_resumes: list[str] = []

        def fake_discusser(_prompt, ctx):
            observed_resumes.append(str(ctx.get("resumeSessionId") or ""))
            return {
                "reply": "收到讨论约束，请继续。",
                "title": "缓存与监控闭环",
                "suggestedRoles": ["dsh", "opencode"],
                "bakeoffSuggested": False,
                "readyToDispatch": False,
            }

        server, origin, _call, db_path = self._start_server(
            lead_discusser=fake_discusser,
            enable_local_lead_cli=False,
        )
        port = server.server_port
        headers = {"Origin": origin, "Content-Type": "application/json"}

        # Two discuss turns on the same task return stable prefixSha256 and write telemetry rows
        st1, raw1, _ = self._req(
            port,
            "POST",
            "/api/lead/discuss",
            body={
                "project_id": "proj-default",
                "task_id": "TASK-AABB1234",
                "discussion_id": "disc-p12-1",
                "prompt": "保持 High IL 边界",
            },
            headers=headers,
        )
        self.assertEqual(st1, 200)
        d1 = json.loads(raw1)["discussion"]
        st2, raw2, _ = self._req(
            port,
            "POST",
            "/api/lead/discuss",
            body={
                "project_id": "proj-default",
                "task_id": "TASK-AABB1234",
                "discussion_id": "disc-p12-1",
                "messages": [
                    {"role": "user", "content": "保持 High IL 边界"},
                    {"role": "assistant", "content": d1["reply"]},
                    {"role": "user", "content": "确认只读分析"},
                ],
            },
            headers=headers,
        )
        self.assertEqual(st2, 200)
        d2 = json.loads(raw2)["discussion"]
        self.assertEqual(d1["cacheHints"]["prefixSha256"], d2["cacheHints"]["prefixSha256"])
        self.assertTrue(d2["cacheHints"]["sessionReuseEligible"])

        with closing(sqlite3.connect(db_path)) as conn:
            summary = usage_telemetry.analyze_breakpoints(conn, window_hours=24)
            self.assertEqual(summary["kpis"]["discussCount"], 1)
            self.assertEqual(summary["kpis"]["discussTurnCount"], 2)

        # Node VM check for #workbench-analytics-drawer, copy report, and trackUiEvent
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        wb_js = Path(__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js"
        vm_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const wbCode = fs.readFileSync(process.argv[1], 'utf8');

class FakeNode {
  constructor(tag, id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = {
      _set: new Set(),
      add: (...a) => a.forEach((x) => this.classList._set.add(x)),
      remove: (...a) => a.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    };
    this.hidden = false;
    this.disabled = false;
    this.textContent = '';
    this.value = '';
    this.options = [];
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener() {}
  append(...items) { for (const x of items) if (x && typeof x === 'object') this.children.push(x); }
  prepend(...items) { for (const x of items.reverse()) if (x && typeof x === 'object') this.children.unshift(x); }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  setAttribute() {}
  getAttribute() { return null; }
  removeAttribute() {}
  focus() {}
  blur() {}
  remove() {}
  getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 20 }; }
  click() { for (const fn of (this.listeners.click || [])) fn({ target: this, preventDefault() {} }); }
  closest() { return null; }
  querySelectorAll() { return []; }
  querySelector() { return null; }
}

const byId = new Map();
function getEl(id) {
  if (!byId.has(id)) byId.set(id, new FakeNode('div', id));
  return byId.get(id);
}
['teamup-workbench', 'todos-split', 'teamup-draft', 'composer-send', 'draft-new-copy',
 'draft-status', 'draft-preview', 'draft-message', 'draft-history', 'workbench-stream',
 'workbench-filter-bar', 'teamup-task-view', 'chat-task-title', 'chat-project-tag',
 'chat-bakeoff-btn', 'chat-diff-btn', 'composer-mode', 'kanban-col-backlog',
 'kanban-col-executing', 'kanban-col-review', 'kanban-count-backlog', 'kanban-count-executing',
 'kanban-count-review', 'teamup-sessions', 'project-tree', 'new-task-btn', 'new-project-btn',
 'nav-analytics-btn', 'workbench-analytics-drawer', 'analytics-drawer-close',
 'analytics-refresh-btn', 'analytics-copy-btn', 'analytics-window-select',
 'analytics-status-msg', 'analytics-content'].forEach(getEl);
getEl('workbench-analytics-drawer').hidden = true;
getEl('approval-modal').hidden = true;
getEl('project-modal').hidden = true;
getEl('composer-mode').value = 'dispatch';
getEl('analytics-window-select').value = '168';

const postedTelemetry = [];
let copiedMarkdown = '';
let summaryMode = 'populated';

const fakeFetch = async (url, opts = {}) => {
  const path = String(url);
  if (path === '/api/telemetry/event') {
    postedTelemetry.push(JSON.parse(opts.body));
    return { ok: true, status: 202, async json() { return { ok: true, id: postedTelemetry.length }; } };
  }
  if (path.startsWith('/api/telemetry/summary')) {
    return {
      ok: true, status: 200,
      async json() {
        if (summaryMode === 'empty_verify') {
          return {
            ok: true,
            summary: {
              windowHours: 168,
              kpis: {
                dispatchConversionRate: null, draftProposeCount: 0, discussCount: 0,
                verifyPassRate: null, verifyTotalCount: 0, verifyFailedCount: 0,
                prefixStabilityRate: null, sessionReuseRate: null,
                totalSnapshots: 0, leadLatencyP50Ms: 0, leadLatencyP95Ms: 0, leadTimeoutCount: 0,
              },
              funnel: [],
              breakpoints: [],
              hostReliability: [],
            },
          };
        }
        return {
          ok: true,
          summary: {
            windowHours: 168,
            kpis: {
              dispatchConversionRate: 0.5, draftProposeCount: 2, discussCount: 4,
              verifyPassRate: 0.75, verifyFailedCount: 1, prefixStabilityRate: 0.9,
              sessionReuseRate: 0.6, totalSnapshots: 3, leadLatencyP50Ms: 120,
              leadLatencyP95Ms: 320, leadTimeoutCount: 0,
            },
            funnel: [
              { key: 'discuss_started', label: '方案讨论', count: 4, pct: 100 },
              { key: 'draft_proposed', label: '提交草案', count: 2, pct: 50 },
            ],
            breakpoints: [
              { severity: 'medium', code: 'verify_hook_rework', title: '交回门禁触发验证返工', metric: '失败 1/4', recommendation: '自检优先' },
            ],
            hostReliability: [
              { role: 'dsh', total: 4, blockedCount: 1, timeoutCount: 0, reusedCount: 0, topReason: 'verify_hook_failed' },
            ],
          },
        };
      },
    };
  }
  if (path.startsWith('/api/telemetry/report')) {
    return { ok: true, status: 200, async json() { return { ok: true, markdown: '# Team up 报告\n- OK' }; } };
  }
  if (path.startsWith('/api/events')) return { ok: true, status: 200, async json() { return { ok: true, events: [], cursor: 0, latestSeq: 0 }; } };
  if (path === '/api/projects') return { ok: true, status: 200, async json() { return { ok: true, projects: [] }; } };
  return { ok: false, status: 404, async json() { return {}; } };
};

const sandbox = {
  console, Math, Date, JSON, Set, Map, WeakMap, Array, Object, String, Number, Boolean,
  TextEncoder, AbortSignal: { timeout: () => undefined },
  Event: class Event { constructor(t) { this.type = t; } },
  crypto: { randomUUID: () => '00000000-0000-4000-8000-000000000001' },
  fetch: fakeFetch,
  EventSource: undefined,
  navigator: { clipboard: { async writeText(txt) { copiedMarkdown = txt; } } },
  document: {
    body: new FakeNode('body'),
    head: new FakeNode('head'),
    getElementById: getEl,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (t) => new FakeNode(t),
    createElementNS: (_ns, t) => new FakeNode(t),
    createTextNode: (txt) => ({ nodeType: 3, textContent: String(txt) }),
    addEventListener() {},
  },
  window: {
    innerWidth: 1440,
    SANYUAN_WINDOW_META: { online: true, stale: false },
    SANYUAN_SAMPLE: { contractVersion: '2.2.0', projectId: 'proj-default', task: { id: 'TASK-P12', title: 'Telemetry VM' }, agents: [] },
    localStorage: { getItem: () => null, setItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    matchMedia: () => ({ matches: true }),
    setTimeout,
    clearTimeout,
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    requestAnimationFrame: (fn) => fn(),
  },
};
sandbox.document.defaultView = sandbox.window;
vm.runInNewContext(wbCode, sandbox);

function dumpText(n) {
  if (!n) return '';
  let s = n.textContent || '';
  for (const ch of (n.children || [])) s += ' ' + dumpText(ch);
  return s;
}

(async () => {
  // 1. Composer mode switch records telemetry event
  getEl('composer-mode').value = 'discuss';
  for (const fn of (getEl('composer-mode').listeners.change || [])) fn({ target: getEl('composer-mode') });

  // 2. Open analytics drawer via #nav-analytics-btn
  getEl('nav-analytics-btn').click();
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(getEl('workbench-analytics-drawer').hidden, false);
  const rendered = dumpText(getEl('analytics-content'));
  assert(rendered.includes('50%'), 'KPI dispatch conversion rendered');
  assert(rendered.includes('交回门禁触发验证返工'), 'Breakpoint title rendered');
  assert(rendered.includes('verify_hook_failed'), 'Host reliability rendered');

  // 3. Copy Markdown report
  getEl('analytics-copy-btn').click();
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(copiedMarkdown, '# Team up 报告\n- OK');

  assert(postedTelemetry.some((e) => e.category === 'ui' && e.action === 'mode_switch' && e.meta?.toMode === 'discuss'));
  assert(postedTelemetry.some((e) => e.category === 'ui' && e.action === 'drawer_open' && e.meta?.drawer === 'analytics'));

  // 4. Null telemetry rates render 暂无样本 honestly (not 100%)
  summaryMode = 'empty_verify';
  getEl('analytics-refresh-btn').click();
  await new Promise((r) => setTimeout(r, 40));
  const emptyRendered = dumpText(getEl('analytics-content'));
  assert(emptyRendered.includes('暂无样本'), 'Null verify/conversion rates MUST render 暂无样本');

  console.log('PHASE12_ANALYTICS_VM_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            [node, "-e", vm_script, str(wb_js)],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"Phase 12 VM test failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("PHASE12_ANALYTICS_VM_OK", proc.stdout)

    def test_phase12_pinned_cli_resolution_capabilities_and_turn1_anchor_draft_dedup_vm(self) -> None:
        from contextlib import closing
        import hashlib
        import shutil
        import sqlite3
        from trisession import usage_telemetry

        with tempfile.TemporaryDirectory() as cfg_tmp:
            cfg_dir = Path(cfg_tmp)
            fake_exe = cfg_dir / "codex.exe"
            fake_exe.write_text("stub", encoding="utf-8")
            fake_sha = hashlib.sha256(fake_exe.read_bytes()).hexdigest()

            # Invalid pin schema (missing path / 64-hex sha256) MUST NOT report pinnedCliReady=True
            (cfg_dir / "lead-cli-pins.json").write_text(
                json.dumps({"codex": {"executable": str(fake_exe)}}),
                encoding="utf-8",
            )
            with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                srv_bad, orig_bad, _c_bad, _db_bad = self._start_server(
                    shared_config_dir=cfg_dir,
                    enable_local_lead_cli=True,
                )
                st_b, raw_b, _ = self._req(srv_bad.server_port, "GET", "/api/ops/status", headers={"Origin": orig_bad})
                self.assertEqual(st_b, 200)
                self.assertFalse(json.loads(raw_b)["capabilities"]["leadDiscuss"]["pinnedCliReady"])

            # Valid schema under public/headless-runner.json or public/lead-cli-pins.json activates pinnedCliReady=True
            (cfg_dir / "lead-cli-pins.json").unlink()
            (cfg_dir / "headless-runner.json").write_text(
                json.dumps({"roles": ["codex"], "cli": {"codex": {"path": str(fake_exe), "sha256": fake_sha}}}),
                encoding="utf-8",
            )
            with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                hb_snapshot = {
                    "contractVersion": "2.2.0",
                    "projectId": "proj-default",
                    "task": {"id": "TASK-HB112233", "title": "Branch Handback Not Accepted Yet"},
                    "agents": [
                        {"id": "codex", "activity": {"state": "executing"}},
                        {"id": "dsh", "activity": {"state": "handed-back"}, "assignment": {"currentAttemptId": "ATT-1"}},
                    ],
                }
                server, origin, _call, db_path = self._start_server(
                    snapshot=hb_snapshot,
                    shared_config_dir=cfg_dir,
                    enable_local_lead_cli=True,
                )
                port = server.server_port
                st, raw, _ = self._req(port, "GET", "/api/ops/status", headers={"Origin": origin})
                self.assertEqual(st, 200)
                caps = json.loads(raw)["capabilities"]
                self.assertTrue(caps["leadDiscuss"]["localCliEnabled"])
                self.assertTrue(caps["leadDiscuss"]["pinnedCliReady"])
                self.assertEqual(caps["declarativeVerifyHooks"]["scope"], "headless_cli_only")
                self.assertEqual(caps["declarativeVerifyHooks"]["nativeTrack"], "legacy_hooks_only")
                self.assertTrue(caps["workerSessionReuse"]["withinLeaseRework"])
                self.assertEqual(caps["workerSessionReuse"]["contextResetThreshold"], 0.70)
                # Poll /api/events and confirm handed-back worker state did NOT emit premature task_completed
                self._req(port, "GET", "/api/events", headers={"Origin": origin})
                with closing(sqlite3.connect(db_path)) as conn:
                    k = usage_telemetry.analyze_breakpoints(conn, window_hours=24)["kpis"]
                    self.assertEqual(k["completedTaskCount"], 0)

        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        wb_js = Path(__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js"
        vm_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const wbCode = fs.readFileSync(process.argv[1], 'utf8');

class FakeNode {
  constructor(tag, id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.className = '';
    this.style = { setProperty() {} };
    this.classList = {
      _set: new Set(),
      add: (...a) => a.forEach((x) => this.classList._set.add(x)),
      remove: (...a) => a.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    };
    this.hidden = false;
    this.disabled = false;
    this.textContent = '';
    this.value = '';
    this.options = [];
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener() {}
  append(...items) { for (const x of items) if (x && typeof x === 'object') this.children.push(x); }
  prepend(...items) { for (const x of items.reverse()) if (x && typeof x === 'object') this.children.unshift(x); }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  setAttribute() {}
  getAttribute() { return null; }
  removeAttribute() {}
  focus() {}
  blur() {}
  remove() {}
  getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 20 }; }
  click() { for (const fn of (this.listeners.click || [])) fn({ target: this, preventDefault() {} }); }
  closest() { return null; }
  querySelectorAll() { return []; }
  querySelector() { return null; }
}

const byId = new Map();
function getEl(id) {
  if (!byId.has(id)) byId.set(id, new FakeNode('div', id));
  return byId.get(id);
}
['teamup-workbench', 'todos-split', 'teamup-draft', 'composer-send', 'draft-new-copy',
 'draft-status', 'draft-preview', 'draft-message', 'draft-history', 'workbench-stream',
 'workbench-filter-bar', 'teamup-task-view', 'chat-task-title', 'chat-project-tag',
 'chat-bakeoff-btn', 'chat-diff-btn', 'composer-mode', 'kanban-col-backlog',
 'kanban-col-executing', 'kanban-col-review', 'kanban-count-backlog', 'kanban-count-executing',
 'kanban-count-review', 'teamup-sessions', 'project-tree', 'new-task-btn', 'new-project-btn'].forEach(getEl);
getEl('approval-modal').hidden = true;
getEl('project-modal').hidden = true;

const discussPayloads = [];
const proposeCalls = [];
const fakeFetch = async (url, opts = {}) => {
  const path = String(url);
  if (path === '/api/lead/discuss') {
    const body = JSON.parse(opts.body);
    discussPayloads.push(body);
    return {
      ok: true, status: 200,
      async json() {
        return {
          ok: true,
          event: { id: 'ev-' + discussPayloads.length },
          discussion: {
            reply: '第 ' + discussPayloads.length + ' 轮回应',
            title: 'Turn1锚定与草案复用测试',
            suggestedRoles: ['dsh', 'opencode'],
            bakeoffSuggested: true,
            readyToDispatch: true,
            bakeoffDraft: {
              title: '原始比稿草案',
              scope: '原始比稿范围',
              participants: ['dsh', 'opencode'],
              proposalPaths: { dsh: 'docs/proposals/bakeoff-aabbccdd-dsh.md', opencode: 'docs/proposals/bakeoff-aabbccdd-opencode.md' },
              plan: { codex: '汇总', dsh: '方案1', opencode: '方案2' },
            },
            'dispatchDraft': {
              'title': '派工草案X',
              'scope': 'X'.repeat(515) + 'COMPAT_522_REQ_MUST_SURVIVE',
              'plan': { 'codex': '汇总', 'dsh': '执行1' },
            },
          },
        };
      },
    };
  }
  if (path === '/api/drafts/propose') {
    const body = JSON.parse(opts.body);
    proposeCalls.push(body);
    return { ok: true, status: 202, async json() { return { ok: true, requestId: body.request_id, state: 'pending' }; } };
  }
  if (path.startsWith('/api/drafts/status')) {
    const reqId = decodeURIComponent(path.split('request_id=')[1] || '');
    return { ok: true, status: 200, async json() { return { ok: true, requestId: reqId, state: 'pending' }; } };
  }
  if (path === '/api/telemetry/event') return { ok: true, status: 202, async json() { return { ok: true, id: 1 }; } };
  if (path.startsWith('/api/events')) return { ok: true, status: 200, async json() { return { ok: true, events: [], cursor: 0, latestSeq: 0 }; } };
  if (path === '/api/projects') return { ok: true, status: 200, async json() { return { ok: true, projects: [] }; } };
  return { ok: false, status: 404, async json() { return {}; } };
};

const sandbox = {
  console, Math, Date, JSON, Set, Map, WeakMap, Array, Object, String, Number, Boolean,
  TextEncoder, AbortSignal: { timeout: () => undefined },
  Event: class Event { constructor(t) { this.type = t; } },
  crypto: { randomUUID: (() => { let i = 0; return () => '00000000-0000-4000-8000-' + String(++i).padStart(12, '0'); })() },
  fetch: fakeFetch,
  EventSource: undefined,
  document: {
    body: new FakeNode('body'),
    head: new FakeNode('head'),
    getElementById: getEl,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (t) => new FakeNode(t),
    createElementNS: (_ns, t) => new FakeNode(t),
    createTextNode: (txt) => ({ nodeType: 3, textContent: String(txt) }),
    addEventListener() {},
  },
  window: {
    innerWidth: 1440,
    SANYUAN_WINDOW_META: { online: true, stale: false },
    SANYUAN_SAMPLE: { contractVersion: '2.2.0', projectId: 'proj-default', task: { id: 'TASK-P12', title: 'Live' }, agents: [] },
    localStorage: { getItem: () => null, setItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    matchMedia: () => ({ matches: true }),
    setTimeout,
    clearTimeout,
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    requestAnimationFrame: (fn) => fn(),
  },
};
sandbox.document.defaultView = sandbox.window;
vm.runInNewContext(wbCode, sandbox);

function findAll(el, pred, acc = []) {
  if (!el || typeof el !== 'object') return acc;
  if (pred(el)) acc.push(el);
  for (const ch of (el.children || [])) findAll(ch, pred, acc);
  return acc;
}
function dumpText(n) {
  if (!n) return '';
  let s = n.textContent || '';
  for (const ch of (n.children || [])) s += ' ' + dumpText(ch);
  return s;
}

(async () => {
  // 1. Send 14 discuss turns with a Turn-3 middle constraint -> Turn 1 AND Turn-3 constraint stay in 12-turn context!
  getEl('new-task-btn').click();
  getEl('composer-mode').value = 'discuss';
  for (let i = 1; i <= 14; i += 1) {
    getEl('draft-message').value = i === 1
      ? 'TURN1_HARD_CONSTRAINT: 禁止修改共享锁'
      : (i === 3 ? '必须保留中间第3轮硬约束' : ('后续追问轮次 ' + i));
    await getEl('teamup-draft').listeners.submit[0]({ preventDefault() {} });
    await new Promise((r) => setTimeout(r, 20));
  }
  assert.strictEqual(discussPayloads.length, 14);
  const discId = discussPayloads[0].discussion_id;
  assert(typeof discId === 'string' && discId.length > 0, 'discussion_id must be generated');
  for (const p of discussPayloads) {
    assert.strictEqual(p.discussion_id, discId, 'discussion_id must stay stable across turns');
    assert.strictEqual(p.messages[0].content, 'TURN1_HARD_CONSTRAINT: 禁止修改共享锁', 'Turn 1 must stay anchored at messages[0]');
  }
  assert(discussPayloads[13].messages.length <= 12, 'Must stay within backend MAX_DRAFT_CHAT_MESSAGES=12');
  assert(discussPayloads[13].messages.some((m) => m.content.includes('必须保留中间第3轮硬约束')), 'Middle constraint must survive >11 turn window');

  // Remember the discussion sidebar nav item
  const discNav = findAll(getEl('project-tree'), (n) => String(n.className || '').includes('task-nav-item') && String(n.className || '').includes('is-active'))[0];

  // 2. Toggle role pill (add Antigravity, remove Antigravity back -> canonical fingerprint MUST match!)
  const agPill = findAll(getEl('draft-history'), (n) => n.textContent === 'Antigravity').pop();
  assert(agPill, 'Antigravity role pill present');
  agPill.click();
  await new Promise((r) => setTimeout(r, 15));
  const boBtn = findAll(getEl('draft-history'), (n) => n.textContent === '发起比稿').pop();
  boBtn.click();
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(proposeCalls.length, 1);
  assert(proposeCalls[0].scope.startsWith('原始比稿范围'), 'Toggling roles must preserve original bakeoffDraft.scope');

  // Remove & re-add OpenCode pill -> same role set MUST reuse existing dispatch child card even with key reordering!
  discNav.click();
  await new Promise((r) => setTimeout(r, 20));
  const dispBtn1 = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工').pop();
  dispBtn1.click();
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(proposeCalls.length, 2);
  assert(proposeCalls[1].scope.includes('COMPAT_522_REQ_MUST_SURVIVE'), '522+ char dispatch scope MUST NOT be clipped at 400 chars');

  discNav.click();
  await new Promise((r) => setTimeout(r, 20));
  const ocPillRemove = findAll(getEl('draft-history'), (n) => n.textContent === 'OpenCode').pop();
  ocPillRemove.click();
  await new Promise((r) => setTimeout(r, 15));
  const ocPillReadd = findAll(getEl('draft-history'), (n) => n.textContent === 'OpenCode').pop();
  ocPillReadd.click();
  await new Promise((r) => setTimeout(r, 15));
  const dispBtn2 = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工').pop();
  dispBtn2.click();
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(proposeCalls.length, 2, 'Removing and re-adding same role must reuse existing child card with canonical JSON fingerprint');

  // 4. Clicking #draft-new-copy on the active child card creates a distinct child card & request_id
  getEl('draft-new-copy').click();
  await new Promise((r) => setTimeout(r, 40));
  assert.strictEqual(proposeCalls.length, 3, 'forceNew via #draft-new-copy must issue a new propose');
  assert.notStrictEqual(proposeCalls[2].request_id, proposeCalls[1].request_id);

  console.log('PHASE12_ANCHOR_DEDUP_VM_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            [node, "-e", vm_script, str(wb_js)],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=f"Phase 12 Anchor/Dedup VM test failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("PHASE12_ANCHOR_DEDUP_VM_OK", proc.stdout)

        # 5. Real HTTP kimi_board + Node VM 25-turn durable lock & constraint test
        propose_received = []

        def _draft_bridge(op, **kwargs):
            if op in ("propose_task", "propose_task_draft"):
                propose_received.append(dict(kwargs))
                return {"ok": True, "requestId": kwargs["request_id"], "state": "pending"}
            if op == "task_draft_status":
                return {"ok": True, "requestId": kwargs["request_id"], "state": "pending"}
            return {"ok": True}

        snap_http = {
            "contractVersion": "2.2.0",
            "projectId": "proj-default",
            "task": {"id": "no-task", "title": ""},
            "agents": [],
        }
        srv_http, orig_http, _c_http, _db_http = self._start_server(
            draft_call=_draft_bridge, snapshot=snap_http,
            quota_pools_provider=lambda: {"pools": {}, "bindings": {}},
        )

        http_vm_script = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const wbCode = fs.readFileSync(process.argv[1], 'utf8');
const BASE_ORIGIN = process.argv[2];

class FakeNode {
  constructor(tag, id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = {
      _set: new Set(),
      add: (...a) => a.forEach((x) => this.classList._set.add(x)),
      remove: (...a) => a.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    };
    this.attributes = {};
    this.options = [];
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.className = '';
  }
  append(...items) {
    for (const item of items) {
      if (item && typeof item === 'object') this.children.push(item);
      else if (item !== undefined && item !== null) this.children.push({ nodeType: 3, textContent: String(item), children: [] });
    }
  }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  focus() {}
  blur() {}
  remove() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 20 }; }
  click() { if (!this.disabled) (this.listeners.click || []).forEach((fn) => fn({ preventDefault() {}, stopPropagation() {} })); }
}

const byId = new Map();
const getEl = (id) => {
  if (!byId.has(id)) {
    const tag = id.includes('select') || id === 'composer-mode' || id === 'approval-tier' ? 'select' : (id === 'teamup-draft' ? 'form' : 'div');
    const el = new FakeNode(tag, id);
    if (id === 'composer-mode') el.value = 'discuss';
    if (id === 'approval-tier') el.value = 'auto';
    byId.set(id, el);
  }
  return byId.get(id);
};

const origFetch = globalThis.fetch;
let discussResponses = 0;
let proposeDone = false;
const sandbox = {
  console, Math, Date, JSON, Set, Map, WeakMap, Array, Object, String, Number, Boolean,
  TextEncoder, AbortSignal: { timeout: () => undefined },
  Event: class Event { constructor(t) { this.type = t; } },
  crypto: { randomUUID: (() => { let i = 0; return () => '00000000-0000-4000-9000-' + String(++i).padStart(12, '0'); })() },
  fetch: async (url, opts) => {
    const reqHeaders = { Origin: BASE_ORIGIN, ...(opts?.headers || {}) };
    const res = await origFetch(String(url).startsWith('/') ? (BASE_ORIGIN + url) : url, { ...(opts || {}), headers: reqHeaders });
    if (String(url).includes('/api/lead/discuss')) discussResponses += 1;
    if (String(url).includes('/api/drafts/propose')) proposeDone = true;
    return res;
  },
  EventSource: undefined,
  document: {
    body: new FakeNode('body'),
    head: new FakeNode('head'),
    getElementById: getEl,
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: (t) => new FakeNode(t),
    createElementNS: (_ns, t) => new FakeNode(t),
    createTextNode: (txt) => ({ nodeType: 3, textContent: String(txt), children: [] }),
    addEventListener() {},
  },
  window: {
    innerWidth: 1440,
    SANYUAN_WINDOW_META: { online: true, stale: false },
    SANYUAN_SAMPLE: { contractVersion: '2.2.0', projectId: 'proj-default', task: { id: 'no-task', title: '' }, agents: [] },
    localStorage: { getItem: () => null, setItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    matchMedia: () => ({ matches: true }),
    setTimeout,
    clearTimeout,
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
    requestAnimationFrame: (fn) => fn(),
  },
};
sandbox.document.defaultView = sandbox.window;
sandbox.window.document = sandbox.document;
sandbox.window.fetch = sandbox.fetch;
vm.runInNewContext(wbCode, sandbox);

function findAll(el, pred, acc = []) {
  if (!el || typeof el !== 'object') return acc;
  if (pred(el)) acc.push(el);
  for (const ch of (el.children || [])) findAll(ch, pred, acc);
  return acc;
}

(async () => {
  async function sendDiscussTurn(text) {
    const target = discussResponses + 1;
    getEl('draft-message').value = text;
    getEl('teamup-draft').listeners.submit[0]({ preventDefault() {} });
    for (let w = 0; w < 1000 && discussResponses < target; w += 1) {
      await new Promise((r) => setTimeout(r, 10));
    }
    await new Promise((r) => setTimeout(r, 10));
    assert(discussResponses >= target, 'Discuss turn did not complete in time: ' + text);
  }

  getEl('new-task-btn').click();
  getEl('composer-mode').value = 'discuss';
  for (let i = 1; i <= 25; i += 1) {
    await sendDiscussTurn(
      i === 1
        ? '架构目标：评估本地日志方案'
        : (i === 6 ? '暂不派工，必须保留只读离线归档' : ('第 ' + i + ' 轮普通分析说明'))
    );
  }
  const btnsAfter25 = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工' || n.textContent === '发起比稿');
  assert(btnsAfter25.length > 0 && btnsAfter25.every((b) => b.disabled === true), 'Turn 25 must keep lock & disable dispatch buttons!');

  // Turn 26: negation must NOT unlock
  await sendDiscussTurn('还不能开始派工');
  const btnsAfter26 = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工' || n.textContent === '发起比稿');
  assert(btnsAfter26.length > 0 && btnsAfter26.every((b) => b.disabled === true), '还不能开始派工 MUST NOT unlock!');

  // Turn 27: explicit authorization unlocks AND retains Turn-6 constraint even outside 12-turn context window!
  await sendDiscussTurn('现在确认按方案 B 推进，可以开始派工');
  const dispBtn = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工').pop();
  assert(dispBtn && dispBtn.disabled === false, 'Explicit authorization must enable 按此派工');
  dispBtn.click();
  for (let w = 0; w < 80 && !proposeDone; w += 1) {
    await new Promise((r) => setTimeout(r, 25));
  }
  assert(proposeDone, 'Clicking 按此派工 did not submit /api/drafts/propose');
  console.log('DURABLE_DISC_25_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc_http = subprocess.run(
            [node, "-e", http_vm_script, str(wb_js), orig_http],
            capture_output=True, text=True, encoding="utf-8", timeout=30, check=False,
        )
        self.assertEqual(proc_http.returncode, 0, msg=f"HTTP 25-turn VM test failed:\n{proc_http.stderr}\n{proc_http.stdout}")
        self.assertIn("DURABLE_DISC_25_OK", proc_http.stdout)
        self.assertEqual(len(propose_received), 1)
        self.assertIn("保留只读离线归档", propose_received[0]["scope"])

    def test_blocker2_pause_timeout_out_of_order_concurrency_and_reload_sse_replay(self) -> None:
        import shutil
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary required")
        wb_js = Path(__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js"

        # 1. Model timeout 504 on pause + out-of-order concurrent response MUST preserve dispatch lock & constraints
        if True:
            enter_a = threading.Event()
            release_a = threading.Event()
            mode_ctrl = {"behavior": "ok"}

            def _ctrl_discusser(latest_user, _ctx):
                if mode_ctrl["behavior"] == "timeout":
                    time.sleep(0.55)
                    return {"reply": "late after deadline", "readyToDispatch": True}
                if mode_ctrl["behavior"] == "block_a" and "并发普通追问" in latest_user:
                    enter_a.set()
                    release_a.wait(timeout=5.0)
                    return {
                        "reply": "普通追问完成，可以派工",
                        "title": "并发测试",
                        "suggestedRoles": ["dsh", "opencode"],
                        "bakeoffSuggested": True,
                        "readyToDispatch": True,
                    }
                return {
                    "reply": f"回复：{latest_user[:30]}",
                    "title": "讨论生命周期",
                    "suggestedRoles": ["dsh", "opencode"],
                    "bakeoffSuggested": True,
                    "readyToDispatch": True,
                }

            snap = {"contractVersion": "2.2.0", "projectId": "proj-default", "task": {"id": "no-task", "title": ""}, "agents": []}
            srv_to, orig_to, _c_to, _db_to = self._start_server(
                lead_discusser=_ctrl_discusser, snapshot=snap, lead_request_budget_sec=0.35,
            )
            hdrs_to = {"Origin": orig_to, "Content-Type": "application/json"}

            def _post_discuss_to(payload):
                st, raw, _ = self._req(srv_to.server_port, "POST", "/api/lead/discuss", body=payload, headers=hdrs_to)
                return st, json.loads(raw.decode("utf-8"))

            # A. Turn 1 unlocked -> Turn 2 pause hits 504 timeout -> Turn 3 ordinary follow-up MUST stay locked!
            t1_st, t1_body = _post_discuss_to({
                "discussion_id": "disc-timeout-1",
                "mode": "discuss",
                "messages": [{"role": "user", "content": "比较两个方案，必须保留只读归档"}],
            })
            self.assertEqual(t1_st, 200)
            self.assertTrue(t1_body["discussion"]["readyToDispatch"])

            mode_ctrl["behavior"] = "timeout"
            t2_st, t2_body = _post_discuss_to({
                "discussion_id": "disc-timeout-1",
                "mode": "discuss",
                "messages": [
                    {"role": "user", "content": "比较两个方案，必须保留只读归档"},
                    {"role": "assistant", "content": t1_body["discussion"]["reply"]},
                    {"role": "user", "content": "暂停派工，先继续分析"},
                ],
            })
            self.assertEqual(t2_st, 504)
            self.assertEqual(t2_body["code"], "lead_timeout")

            # After 504 on pause: /api/events has lead_discuss_state + discussionStates AND /api/drafts/propose is blocked (409)!
            ev_st, ev_raw, _ = self._req(srv_to.server_port, "GET", "/api/events?since=0", headers={"Origin": orig_to})
            self.assertEqual(ev_st, 200)
            ev_body = json.loads(ev_raw.decode("utf-8"))
            self.assertTrue(any(
                e.get("meta", {}).get("subkind") == "lead_discuss_state"
                and e.get("meta", {}).get("discussionState", {}).get("dispatchLocked") is True
                for e in ev_body.get("events", [])
            ))
            prop_st, prop_raw, _ = self._req(
                srv_to.server_port, "POST", "/api/drafts/propose",
                body={"request_id": "start-" + "b" * 32, "title": "Blocked", "scope": "s", "plan": {"dsh": "a", "codex": "c"}},
                headers={**hdrs_to, "X-TeamUp-Discussion-Id": "disc-timeout-1"},
            )
            self.assertEqual(prop_st, 409)
            self.assertEqual(json.loads(prop_raw.decode("utf-8"))["code"], "discussion_dispatch_locked")

            # TASK-shaped discussion_id must be rejected cleanly
            bad_did_st, bad_did_body = _post_discuss_to({
                "discussion_id": "TASK-AABB1234",
                "mode": "discuss",
                "messages": [{"role": "user", "content": "碰撞检查"}],
            })
            self.assertEqual(bad_did_st, 400)
            self.assertEqual(bad_did_body["code"], "invalid_discussion_id")

            mode_ctrl["behavior"] = "ok"
            for m in ("discuss", "bakeoff"):
                t3_st, t3_body = _post_discuss_to({
                    "discussion_id": "disc-timeout-1",
                    "mode": m,
                    "messages": [
                        {"role": "user", "content": "比较两个方案，必须保留只读归档"},
                        {"role": "assistant", "content": t1_body["discussion"]["reply"]},
                        {"role": "user", "content": "继续分析方案 A 的风险"},
                    ],
                })
                self.assertEqual(t3_st, 200)
                self.assertFalse(t3_body["discussion"]["readyToDispatch"], msg=f"504 pause lost on {m}")
                self.assertTrue(t3_body["discussion"]["discussionState"]["dispatchLocked"])
                self.assertIsNone(t3_body["discussion"]["dispatchDraft"])
                self.assertIsNone(t3_body["discussion"]["bakeoffDraft"])

            # B. Concurrency out-of-order: Request A (normal) starts first; Request B (pause) completes first;
            # releasing Request A later MUST NOT overwrite pause, and its response MUST be clamped!
            srv, orig, _c, _db = self._start_server(
                lead_discusser=_ctrl_discusser, snapshot=snap,
            )
            hdrs = {"Origin": orig, "Content-Type": "application/json"}

            def _post_discuss(payload):
                st, raw, _ = self._req(srv.server_port, "POST", "/api/lead/discuss", body=payload, headers=hdrs)
                return st, json.loads(raw.decode("utf-8"))

            b1_st, _ = _post_discuss({
                "discussion_id": "disc-ooo-1",
                "mode": "discuss",
                "messages": [{"role": "user", "content": "评估并发讨论方案"}],
            })
            self.assertEqual(b1_st, 200)

            res_a_holder: dict[str, tuple[int, dict]] = {}

            def _run_a():
                res_a_holder["res"] = _post_discuss({
                    "discussion_id": "disc-ooo-1",
                    "mode": "discuss",
                    "messages": [
                        {"role": "user", "content": "评估并发讨论方案"},
                        {"role": "assistant", "content": "方案已列出"},
                        {"role": "user", "content": "并发普通追问细节"},
                    ],
                })

            mode_ctrl["behavior"] = "block_a"
            th_a = threading.Thread(target=_run_a, daemon=True)
            th_a.start()
            self.assertTrue(enter_a.wait(timeout=3.0))

            pause_st, pause_body = _post_discuss({
                "discussion_id": "disc-ooo-1",
                "mode": "discuss",
                "messages": [
                    {"role": "user", "content": "评估并发讨论方案"},
                    {"role": "assistant", "content": "方案已列出"},
                    {"role": "user", "content": "暂停派工，暂不提交"},
                ],
            })
            self.assertEqual(pause_st, 200)
            self.assertTrue(pause_body["discussion"]["discussionState"]["dispatchLocked"])
            seq_pause = pause_body["discussion"]["discussionState"]["stateSeq"]

            release_a.set()
            th_a.join(timeout=5.0)
            st_a, body_a = res_a_holder["res"]
            self.assertEqual(st_a, 200)
            self.assertFalse(body_a["discussion"]["readyToDispatch"])
            self.assertIsNone(body_a["discussion"]["dispatchDraft"])
            self.assertIsNone(body_a["discussion"]["bakeoffDraft"])
            self.assertTrue(body_a["discussion"]["discussionState"]["dispatchLocked"])
            self.assertGreaterEqual(body_a["discussion"]["discussionState"]["stateSeq"], seq_pause)

            # Follow-up after out-of-order return still stays locked
            mode_ctrl["behavior"] = "ok"
            after_st, after_body = _post_discuss({
                "discussion_id": "disc-ooo-1",
                "mode": "discuss",
                "messages": [
                    {"role": "user", "content": "评估并发讨论方案"},
                    {"role": "assistant", "content": "方案已列出"},
                    {"role": "user", "content": "再看一眼性能"},
                ],
            })
            self.assertEqual(after_st, 200)
            self.assertFalse(after_body["discussion"]["readyToDispatch"])
            self.assertTrue(after_body["discussion"]["discussionState"]["dispatchLocked"])

            first = {"role": "user", "content": "评估并发讨论方案"}
            pause = {"role": "user", "content": "暂停派工"}
            unlock = {"role": "user", "content": "确认派工"}
            base_request = {"discussion_id": "disc-ooo-1", "mode": "discuss"}
            _, latest = _post_discuss({**base_request, "messages": [
                first, {"role": "user", "content": "继续比较"}, pause,
            ]})
            self.assertTrue(latest["discussion"]["discussionState"]["dispatchLocked"])
            _, stale = _post_discuss({**base_request, "messages": [first, unlock]})
            stale_state = stale["discussion"]["discussionState"]
            self.assertTrue(stale_state["dispatchLocked"])
            self.assertIsNone(stale["discussion"]["dispatchDraft"])
            _, unlocked = _post_discuss({
                **base_request, "messages": [first, unlock], "discussion_state": stale_state,
            })
            self.assertFalse(unlocked["discussion"]["discussionState"]["dispatchLocked"])
            self.assertGreater(unlocked["discussion"]["discussionState"]["stateSeq"], stale_state["stateSeq"] + 1)

        # 2. Reload / SSE replay in Node VM: historical unlocked cards become disabled, stale events cannot unlock, explicit unlock re-enables
        reload_vm = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const wbCode = fs.readFileSync(process.argv[1], 'utf8');

class FakeNode {
  constructor(tag, id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.style = { setProperty() {} };
    this.classList = {
      _set: new Set(),
      add: (...a) => a.forEach((x) => this.classList._set.add(x)),
      remove: (...a) => a.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    };
    this.attributes = {};
    this.options = [];
    this.hidden = false;
    this.disabled = false;
    this.value = '';
    this.textContent = '';
    this.className = '';
  }
  append(...items) {
    for (const item of items) {
      if (item && typeof item === 'object') this.children.push(item);
      else if (item !== undefined && item !== null) this.children.push({ nodeType: 3, textContent: String(item), children: [] });
    }
  }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  setAttribute(k, v) { this.attributes[k] = String(v); }
  getAttribute(k) { return this.attributes[k] ?? null; }
  focus() {}
  blur() {}
  remove() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 100, height: 20 }; }
  click() { if (!this.disabled) (this.listeners.click || []).forEach((fn) => fn({ preventDefault() {}, stopPropagation() {} })); }
}

const byId = new Map();
const getEl = (id) => {
  if (!byId.has(id)) {
    const tag = id.includes('select') || id === 'composer-mode' || id === 'approval-tier' ? 'select' : (id === 'teamup-draft' ? 'form' : 'div');
    const el = new FakeNode(tag, id);
    if (id === 'composer-mode') el.value = 'discuss';
    if (id === 'approval-tier') el.value = 'auto';
    byId.set(id, el);
  }
  return byId.get(id);
};

let proposeCount = 0;
let sseHandler = null;
const eventsReplay = [
  {
    id: 'ev-r1', seq: 1, projectId: 'proj-default', taskId: 'TASK-RELOAD1', senderRole: 'codex', kind: 'lead_summary',
    text: 'Turn 1 ready', ts: '2026-12-01T10:00:00Z',
    meta: {
      subkind: 'lead_discuss', discussionId: 'disc-r1', stateSeq: 1, mode: 'discuss', title: 'Reload Check',
      suggestedRoles: ['dsh', 'opencode'], bakeoffSuggested: true, readyToDispatch: true,
      discussionState: { dispatchLocked: false, constraints: [], pinnedGoal: 'Reload Check', discussionId: 'disc-r1', stateSeq: 1 },
      dispatchDraft: { title: 'Reload Check', scope: 's', plan: { dsh: 'a', opencode: 'b', codex: 'c' } },
    },
  },
  {
    id: 'ev-r2', seq: 2, projectId: 'proj-default', taskId: 'TASK-RELOAD1', senderRole: 'codex', kind: 'lead_summary',
    text: 'Turn 2 paused', ts: '2026-12-01T10:01:00Z',
    meta: {
      subkind: 'lead_discuss', discussionId: 'disc-r1', stateSeq: 2, mode: 'discuss', title: 'Reload Check',
      suggestedRoles: ['dsh', 'opencode'], bakeoffSuggested: false, readyToDispatch: false,
      discussionState: { dispatchLocked: true, constraints: ['只比较不派工'], pinnedGoal: 'Reload Check', discussionId: 'disc-r1', stateSeq: 2 },
      dispatchDraft: null,
    },
  },
];

const sandbox = {
  console, Math, Date, JSON, Set, Map, WeakMap, Array, Object, String, Number, Boolean,
  TextEncoder, AbortSignal: { timeout: () => undefined },
  Event: class Event { constructor(t) { this.type = t; } },
  crypto: { randomUUID: (() => { let i = 0; return () => '10000000-0000-4000-9000-' + String(++i).padStart(12, '0'); })() },
  fetch: async (url) => {
    const p = String(url);
    if (p.startsWith('/api/events')) return { ok: true, status: 200, async json() { return { ok: true, events: eventsReplay, latestSeq: 2, hasMore: false }; } };
    if (p.startsWith('/api/drafts/propose')) { proposeCount += 1; return { ok: true, status: 202, async json() { return { ok: true, requestId: 'start-' + 'a'.repeat(32), state: 'pending' }; } }; }
    return { ok: true, status: 200, async json() { return { ok: true }; } };
  },
  EventSource: class FakeES {
    constructor() {
      sseHandler = this;
      this.listeners = {};
      setTimeout(() => {
        if (typeof this.onopen === 'function') this.onopen();
        for (const ev of eventsReplay) {
          this.emit(ev);
        }
      }, 10);
    }
    addEventListener(name, fn) { (this.listeners[name] = this.listeners[name] || []).push(fn); }
    emit(evObj) {
      const msg = { data: JSON.stringify(evObj) };
      const list = this.listeners[evObj.kind] || [];
      if (list.length) list.forEach((fn) => fn(msg));
      else if (typeof this.onmessage === 'function') this.onmessage(msg);
    }
    close() {}
  },
  document: {
    body: new FakeNode('body'), head: new FakeNode('head'),
    getElementById: getEl, querySelector: () => null, querySelectorAll: () => [],
    createElement: (t) => new FakeNode(t), createElementNS: (_ns, t) => new FakeNode(t),
    createTextNode: (txt) => ({ nodeType: 3, textContent: String(txt), children: [] }),
    addEventListener() {},
  },
  window: {
    innerWidth: 1440,
    SANYUAN_WINDOW_META: { online: true, stale: false },
    SANYUAN_SAMPLE: { contractVersion: '2.2.0', projectId: 'proj-default', task: { id: 'TASK-RELOAD1', title: 'Reload Check' }, agents: [{ id: 'codex', activity: { state: 'executing' } }] },
    localStorage: { getItem: () => null, setItem() {} },
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    matchMedia: () => ({ matches: true }),
    setTimeout, clearTimeout, addEventListener() {}, removeEventListener() {}, dispatchEvent() {},
    requestAnimationFrame: (fn) => fn(),
  },
};
sandbox.document.defaultView = sandbox.window;
sandbox.window.document = sandbox.document;
sandbox.window.fetch = sandbox.fetch;
sandbox.window.EventSource = sandbox.EventSource;
vm.runInNewContext(wbCode, sandbox);

function findAll(el, pred, acc = []) {
  if (!el || typeof el !== 'object') return acc;
  if (pred(el)) acc.push(el);
  for (const ch of (el.children || [])) findAll(ch, pred, acc);
  return acc;
}

(async () => {
  await new Promise((r) => setTimeout(r, 80));
  const navBtn = findAll(getEl('project-tree'), (n) => String(n.className || '').includes('task-nav-item'))[0];
  assert(navBtn, 'Live task nav item expected in project-tree');
  navBtn.click();
  await new Promise((r) => setTimeout(r, 20));
  const btnsAfterReload = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工' || n.textContent === '发起比稿');
  assert.strictEqual(btnsAfterReload.length, 4, 'Expected 2 cards x 2 buttons after reload replay');
  assert(btnsAfterReload.every((b) => b.disabled === true), 'Pause state from event #2 MUST disable historical card #1 AND card #2 buttons after reload');

  // Out-of-order stale SSE replay (stateSeq: 1) MUST NOT unlock
  assert(sseHandler && typeof sseHandler.emit === 'function', 'SSE handler expected');
  sseHandler.emit({
    id: 'ev-stale', seq: 3, projectId: 'proj-default', taskId: 'TASK-RELOAD1', senderRole: 'codex', kind: 'lead_summary',
    text: 'Stale late unlock', ts: '2026-12-01T10:02:00Z',
    meta: {
      subkind: 'lead_discuss', discussionId: 'disc-r1', stateSeq: 1, mode: 'discuss', title: 'Reload Check',
      suggestedRoles: ['dsh', 'opencode'], bakeoffSuggested: true, readyToDispatch: true,
      discussionState: { dispatchLocked: false, constraints: [], pinnedGoal: 'Reload Check', discussionId: 'disc-r1', stateSeq: 1 },
      dispatchDraft: { title: 'Reload Check', scope: 's', plan: { dsh: 'a', opencode: 'b', codex: 'c' } },
    },
  });
  const btnsAfterStale = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工' || n.textContent === '发起比稿');
  assert(btnsAfterStale.every((b) => b.disabled === true), 'Stale SSE event with lower stateSeq MUST NOT unlock');
  assert.strictEqual(proposeCount, 0);

  // Explicit unlock SSE event with higher stateSeq: 3 re-enables dispatch
  sseHandler.emit({
    id: 'ev-unlock', seq: 4, projectId: 'proj-default', taskId: 'TASK-RELOAD1', senderRole: 'codex', kind: 'lead_summary',
    text: 'Explicit unlock', ts: '2026-12-01T10:03:00Z',
    meta: {
      subkind: 'lead_discuss', discussionId: 'disc-r1', stateSeq: 3, mode: 'discuss', title: 'Reload Check',
      suggestedRoles: ['dsh', 'opencode'], bakeoffSuggested: true, readyToDispatch: true,
      discussionState: { dispatchLocked: false, constraints: ['只比较不派工'], pinnedGoal: 'Reload Check', discussionId: 'disc-r1', stateSeq: 3 },
      dispatchDraft: { title: 'Reload Check', scope: 's', plan: { dsh: 'a', opencode: 'b', codex: 'c' } },
    },
  });
  const dispAfterUnlock = findAll(getEl('draft-history'), (n) => n.textContent === '按此派工');
  assert(dispAfterUnlock.some((b) => b.disabled === false), 'Explicit unlock with higher stateSeq MUST re-enable dispatch');
  console.log('RELOAD_SSE_PAUSE_VM_OK');
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc_reload = subprocess.run(
            [node, "-e", reload_vm, str(wb_js)],
            capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(proc_reload.returncode, 0, msg=f"Reload/SSE pause VM test failed:\n{proc_reload.stderr}\n{proc_reload.stdout}")
        self.assertIn("RELOAD_SSE_PAUSE_VM_OK", proc_reload.stdout)

    def test_phase13_move_preserves_pause_and_rejects_inflight_old_project(self):
        import sqlite3
        from contextlib import closing

        tid = "TASK-AABB1234"
        discussion = "disc-project-move"
        paused = threading.Event()
        resume = threading.Event()

        def discuss(prompt, _context):
            if "review later" in prompt:
                paused.set()
                if not resume.wait(4):
                    raise AssertionError("blocked test discussion timed out")
            return {"reply": "Reviewed", "readyToDispatch": True, "suggestedRoles": ["dsh"]}

        call = Mock(side_effect=lambda op, **kw: {"ok": True, "state": "pending", "requestId": kw["request_id"]})
        server, origin, _, db = self._start_server(lead_discusser=discuss, draft_call=call)
        headers = {"Origin": origin, "Content-Type": "application/json"}

        def post(path, payload, **extra_headers):
            status, body, _ = self._req(server.server_port, "POST", path, body=payload, headers={**headers, **extra_headers})
            return status, json.loads(body)

        def turn(project, msg, **extra):
            return post("/api/lead/discuss", {
                "task_id": tid, "discussion_id": discussion, "project_id": project,
                "messages": [{"role": "user", "content": msg}], **extra,
            })

        default, target = "proj-default", "proj-next"
        self.assertEqual(post("/api/projects", {"project_id": target, "name": "Next", "workspace_path": "D:/Next"})[0], 201)
        code, result = turn(default, "暂停派工，先讨论")
        self.assertEqual(code, 200, result)
        self.assertTrue(result["discussion"]["discussionState"]["dispatchLocked"])

        move_path = f"/api/tasks/live:{tid}/manage"
        move = {"action": "move", "projectId": default, "targetProjectId": target}
        # Failure between ownership and lock migrations must roll back both, including cache state.
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TRIGGER deny_move BEFORE UPDATE OF scope_key ON lead_discussion_state "
                         "BEGIN SELECT RAISE(ABORT,'forced move failure'); END")
            conn.commit()
        self.assertEqual(post(move_path, move)[0], 503)
        with closing(sqlite3.connect(db)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM task_projects WHERE task_id=? AND project_id=?", (tid, target)).fetchone())
            self.assertEqual(conn.execute("SELECT scope_key FROM lead_discussion_state").fetchall(), [(f"{default}|{tid}|{discussion}",)])
            conn.execute("DROP TRIGGER deny_move")
            conn.commit()

        responses = []
        thread = threading.Thread(target=lambda: responses.append(turn(default, "review later")))
        thread.start()
        try:
            self.assertTrue(paused.wait(3))
            self.assertEqual(post(move_path, move)[0], 200)
        finally:
            resume.set()
            thread.join(6)
        self.assertEqual((responses[0][0], responses[0][1].get("code")), (409, "project_id_mismatch"))
        self.assertEqual(post(move_path, move)[0], 409)  # stale tab
        self.assertEqual(turn(default, "resume")[0], 409)

        draft = {"request_id": "start-" + "b" * 32, "title": "Scoped", "scope": "s", "plan": {"dsh": "a", "codex": "c"}}
        discussion_header = {"X-TeamUp-Discussion-Id": discussion}
        self.assertEqual(post("/api/drafts/propose", draft, **discussion_header)[0], 409)
        with closing(sqlite3.connect(db)) as conn:
            rows = conn.execute("SELECT scope_key, state_seq, state_json FROM lead_discussion_state").fetchall()
            self.assertEqual(len(rows), 1)
            key, seq, raw = rows[0]
            self.assertEqual(key, f"{target}|{tid}|{discussion}")
            self.assertTrue(json.loads(raw)["dispatchLocked"])
        code, result = turn(target, "解除暂停，现在可以派工", discussionState={"stateSeq": seq})
        self.assertEqual(code, 200, result)
        self.assertFalse(result["discussion"]["discussionState"]["dispatchLocked"])
        self.assertEqual(post("/api/drafts/propose", draft, **discussion_header)[0], 202)

    def test_phase13_moving_task_projects_past_and_new_receipts_and_telemetry(self):
        import sqlite3
        from contextlib import closing

        tid = "TASK-AABB1234"
        worker = {"id": "dsh", "activity": {"state": "working"}, "receipts": []}
        snapshot = {"contractVersion": "2.2.0", "task": {"id": tid}, "agents": [worker]}
        server, origin, _, db = self._start_server(snapshot=snapshot)
        headers = {"Origin": origin, "Content-Type": "application/json"}
        port = server.server_port
        target = "proj-dest"
        def events(project):
            code, raw, _ = self._req(port, "GET", f"/api/events?since=0&project_id={project}", headers=headers)
            self.assertEqual(code, 200)
            return json.loads(raw)["events"]
        self.assertEqual(self._req(port, "POST", "/api/projects", headers=headers, body={
            "project_id": target, "name": "Dest", "workspace_path": "D:/Test",
        })[0], 201)
        worker["receipts"].append({"kind": "claimed", "publicRef": "RCP-00000001"})
        orig = events("proj-default")
        self.assertEqual([e["kind"] for e in orig], ["worker_claimed"])
        self.assertEqual(self._req(port, "POST", f"/api/tasks/{tid}/manage", headers=headers, body={
            "action": "move", "targetProjectId": target, "projectId": "proj-default",
        })[0], 200)
        worker["receipts"].append({"kind": "returned", "publicRef": "RCP-00000002"})
        worker["activity"]["state"] = "accepted"
        self.assertEqual(events("proj-default"), [])
        projected = events(target)
        self.assertEqual([e["kind"] for e in projected], ["worker_claimed", "worker_handback"])
        self.assertEqual([e["projectId"] for e in projected], [target, target])
        self.assertEqual((orig[0]["id"], orig[0]["seq"]), (projected[0]["id"], projected[0]["seq"]))
        self.assertEqual(self._req(port, "POST", f"/api/tasks/live:{tid}/messages", headers=headers,
                                   body={"projectId": "proj-default", "body": "from a stale tab"})[0], 409)
        with closing(sqlite3.connect(db)) as conn:
            actions = conn.execute("SELECT action,project_id FROM telemetry_events WHERE task_id=? "
                                   "AND action IN ('worker_handback','task_completed')", (tid,)).fetchall()
        self.assertCountEqual(actions, [("worker_handback", target), ("task_completed", target)])

    def test_terminal_live_task_can_be_archived_immediately_after_cancel_with_unrelated_approval(self):
        task_ref = "TASK-AABB1234"
        execution = {"id": task_ref, "lifecycle": "committed", "stage": {"label": "执行中"}}
        snapshot = {"projectId": "proj-default", "task": execution,
                    "taskQueue": {"pendingCount": 1}, "queueCounts": {"pendingCount": 1},
                    "stardust": {"notification": "pending_approval"}}
        current = [snapshot]

        def call(operation, **params):
            self.assertEqual((operation, params["task_ref"]), ("cancel_managed_task", task_ref))
            current[0] = {**snapshot, "task": {**execution, "lifecycle": "cancelled", "stage": {"label": "已取消"}}}
            return {"ok": True, "state": "cancelled", "taskRef": task_ref}

        server, origin, _, _ = self._start_server(shared_snapshot_reader=lambda: current[0], draft_call=call)
        headers = {"Origin": origin, "Content-Type": "application/json"}

        def manage(action):
            status, body, _ = self._req(server.server_port, "POST", f"/api/tasks/{task_ref}/manage",
                                        headers=headers, body={"action": action})
            return status, json.loads(body)

        for action in ("archive", "delete"):
            status, result = manage(action)
            self.assertEqual((status, result["code"]), (409, f"active_live_task_cannot_{action}"))
        self.assertEqual(manage("cancel")[0], 200)
        self.assertEqual(manage("archive")[0], 200)
        self.assertEqual(manage("delete")[0], 200)

    def test_historical_archive_and_delete_use_selected_task_terminal_evidence(self):
        life = {"TASK-AAAABBBB": "accepted", "TASK-AAAABBCC": "pool_closed", "TASK-AAAABBDD": "committed",
                "TASK-AAAABBEE": "not_found", "TASK-AAAABBFF": "other_task"}

        def call(operation, **params):
            self.assertEqual(operation, "board_snapshot")
            ref = params["task_ref"]
            if life[ref] == "not_found":
                return {"ok": False, "code": "board_task_not_found"}
            if life[ref] == "other_task":
                return {"ok": True, "deploymentId": params["deployment_id"],
                        "snapshot": {"task": {"id": "TASK-AAAABBBB", "lifecycle": "accepted"}}}
            return {"ok": True, "deploymentId": params["deployment_id"],
                    "snapshot": {"task": {"id": ref, "lifecycle": life[ref]}}}

        config = tempfile.TemporaryDirectory()
        self.addCleanup(config.cleanup)
        server, origin, _, _ = self._start_server(shared_config_dir=Path(config.name), draft_call=call)
        headers = {"Origin": origin, "Content-Type": "application/json"}
        for ref, state in life.items():
            for action in ("archive", "delete"):
                with self.subTest(ref=ref, action=action):
                    code, body, _ = self._req(server.server_port, "POST", f"/api/tasks/{ref}/manage",
                                              headers=headers, body={"action": action})
                    if state == "committed":
                        self.assertEqual((code, json.loads(body)["code"]), (409, f"active_live_task_cannot_{action}"))
                    elif state in ("not_found", "other_task"):
                        self.assertEqual((code, json.loads(body)["code"]), (409, "live_task_status_unverified"))
                    else:
                        self.assertEqual(code, 200, body)
        self.assertEqual(self._req(server.server_port, "POST", "/api/tasks/draft-local-only/manage",
                                   headers=headers, body={"action": "archive"})[0], 200)

    def test_historical_management_alias_mutates_the_verified_task_record(self):
        import sqlite3
        from contextlib import closing
        from trisession import project_store
        from trisession.snapshot import _public_ref

        native = "T-20261204-090807-aabbcc"
        ref = _public_ref("TASK", native)
        owner = "proj-historic"

        def call(operation, **params):
            self.assertEqual((operation, params["task_ref"]), ("board_snapshot", ref))
            return {"ok": True, "deploymentId": params["deployment_id"],
                    "snapshot": {"task": {"id": ref, "stage": {"label": "已验收"}}}}

        with tempfile.TemporaryDirectory() as config:
            server, origin, _, db = self._start_server(shared_config_dir=Path(config), draft_call=call)
            headers = {"Origin": origin, "Content-Type": "application/json"}
            self._req(server.server_port, "GET", "/api/projects", headers=headers)
            with closing(sqlite3.connect(db)) as conn:
                project_store.create_project(conn, "历史项目", "D:/Work/History", project_id=owner)
                project_store.assign_task_project(conn, ref, owner)
                project_store.set_task_archived(conn, ref, False)
            for alias, action, flag in ((f"live:{native}", "archive", "archived"), (native, "delete", "deleted")):
                code, body, _ = self._req(server.server_port, "POST", f"/api/tasks/{alias}/manage",
                                         headers=headers, body={"action": action})
                self.assertEqual(code, 200, body)
                result = json.loads(body)
                self.assertEqual(result["taskId"], ref)
                self.assertEqual(result["state"]["project_id"], owner)
                self.assertTrue(result["state"][flag])
            with closing(sqlite3.connect(db)) as conn:
                rows = conn.execute("SELECT task_id,project_id,deleted FROM workbench_task_state").fetchall()
            self.assertEqual(rows, [(ref, owner, 1)])

    def test_phase13_offline_manage_protects_bare_and_preexisting_task_ids(self):
        from contextlib import closing
        import sqlite3
        from trisession import project_store

        server, origin, _, db = self._start_server(snapshot=None)
        headers = {"Origin": origin, "Content-Type": "application/json"}
        self._req(server.server_port, "GET", "/api/projects", headers=headers)
        with closing(sqlite3.connect(db)) as conn:
            project_store.append_message(conn, "proj-default", "older-id", "user", "note", body="keep")
        for tid in ("TASK-AABB1234", "T-20261130-060058-da1523", "live:TASK-AABB1234", "older-id"):
            for action in ("archive", "delete"):
                with self.subTest(tid=tid, action=action):
                    code, body, _ = self._req(server.server_port, "POST", f"/api/tasks/{tid}/manage",
                                             body={"action": action}, headers=headers)
                    self.assertEqual((code, json.loads(body).get("code")), (409, "live_task_status_unverified"))

    def test_phase13_main_collects_default_quotas_and_ops_without_dropping_http(self):
        from tests.test_cc_switch_engine import _create_fixture_db

        window = load_window()
        dep = "DEP-SIX-PROD-01234567"
        server_type = window.ThreadingHTTPServer
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            public = root / "public"
            public.mkdir()
            native = root / ".dsh"
            native.mkdir()
            (native / "quota.json").write_text('{"source":"native","ratio":0.42}', encoding="utf-8")
            _create_fixture_db(root / ".cc-switch")
            snapshot = {"contractVersion": "2.2.0"}
            channel = ({"deployment_id": dep}, Mock(return_value={
                "ok": True, "deploymentId": dep, "snapshot": snapshot,
            }))

            for failure in ("none", "native", "cc-switch", "scm"):
                with self.subTest(failure=failure), ExitStack() as stack:
                    stack.enter_context(patch.object(Path, "home", return_value=root))
                    stack.enter_context(patch.object(window.tempfile, "gettempdir", return_value=tmp))
                    stack.enter_context(patch.object(window, "_shared_channel", return_value=channel))
                    stack.enter_context(patch.object(
                        window.ops_engine, "_win32_query_scm_service", return_value="Running",
                        side_effect=OSError("SCM unavailable") if failure == "scm" else None,
                    ))
                    if failure == "native":
                        stack.enter_context(patch.object(window.quota_collector, "collect_quotas",
                                                         side_effect=TypeError("quota probe unavailable")))
                    elif failure == "cc-switch":
                        stack.enter_context(patch.object(window.cc_switch_engine, "read_cc_switch_snapshot",
                                                         side_effect=OSError("cc-switch unavailable")))
                    requests_seen = []

                    class ProbeServer(server_type):
                        def serve_forever(server, *args, **kwargs):
                            serve = threading.Thread(target=super().serve_forever, daemon=True)
                            serve.start()
                            try:
                                port = server.server_port
                                headers = {"Origin": f"http://127.0.0.1:{port}"}
                                for route in ("/api/quotas", "/api/ops/status"):
                                    status, body, _ = self._req(port, "GET", route, headers=headers)
                                    self.assertEqual(status, 200, route)
                                    requests_seen.append(json.loads(body))
                            finally:
                                server.shutdown()
                                serve.join(3)

                    stack.enter_context(patch.object(window, "ThreadingHTTPServer", ProbeServer))
                    result = window.main(["--shared-config-dir", str(public), "--port", "0",
                                          "--workbench-db", str(root / "workbench.sqlite3")])
                    self.assertEqual(result, 0)
                    quotas, ops = requests_seen
                    self.assertEqual(quotas["dbAvailable"], failure != "cc-switch")
                    if failure != "cc-switch":
                        self.assertEqual(quotas["quotas"]["codex"]["source"], "cc_switch_sqlite")
                    if failure != "native":
                        self.assertEqual(quotas["quotas"]["dsh"]["remainingRatio"], 0.42)
                    self.assertEqual(ops["statusCard"]["deploymentId"], dep)
                    self.assertEqual(ops["statusCard"]["servicesVerified"], failure != "scm")
                    self.assertFalse(ops["statusCard"]["locksVerified"])

    def test_phase13_cc_switch_quotas_provider_switch_and_task_context_manage(self):
        from datetime import date as _date
        from tests.test_cc_switch_engine import _create_fixture_db
        from trisession import cc_switch_engine

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            cc_dir = home / ".cc-switch"
            today = _date(2026, 12, 2)
            _create_fixture_db(cc_dir, wal_mode=True, today=today)
            snap_live = {
                "task": {"id": "TASK-ACTIVE99", "title": "Active Live Task", "status": "executing"},
                "queueCounts": {"pending": 1},
                "agents": [{"id": "dsh", "activity": {"state": "working"}, "receipts": []}],
                "stardust": {"notification": "pending_approval"},
            }
            q_store = cc_switch_engine.SwitchQueueStore(root / "switchq.json")
            server, origin, _, db_path = self._start_server(
                snapshot=snap_live,
                cc_switch_dir=cc_dir,
                quotas_provider=lambda: cc_switch_engine.read_cc_switch_snapshot(cc_dir, today=today)["quotas"],
                provider_switch_store=q_store,
                ops_provider=lambda: {
                    "deployment_id": "DEP-SIX-PROD-62b3fb19",
                    "ledger_id": "LEDGER-1",
                    "services_ok": True,
                    "services_verified": True,
                    "hosts_verified": True,
                    "locks_verified": False,
                    "services": {"TeamUpCoordinator": "Running", "TeamUpSigner": "Running"},
                    "host_configs": {
                        r: {"present": True}
                        for r in ("codex", "antigravity", "opencode", "kimicode", "kimiwork", "dsh")
                    },
                },
            )
            port = server.server_port
            get_h = {"Origin": origin}
            post_h = {"Origin": origin, "Content-Type": "application/json"}

            # 1) Ops status: services_verified=True + locks_verified=False -> healthy (not false unverified)
            st_ops, raw_ops, _ = self._req(port, "GET", "/api/ops/status", headers=get_h)
            self.assertEqual(st_ops, 200)
            ops_d = json.loads(raw_ops)
            self.assertEqual(ops_d["statusCard"]["overallStatus"], "healthy")
            self.assertFalse(ops_d["statusCard"]["locksVerified"])
            self.assertTrue(ops_d["capabilities"]["quotaTelemetry"]["wired"])
            self.assertEqual(ops_d["capabilities"]["quotaTelemetry"]["source"], "cc_switch_sqlite")
            self.assertTrue(ops_d["capabilities"]["providerSwitch"]["wired"])

            # 2) Quotas & Providers: real cacheHitRatio, zero secret leakage, Medium IL cannot apply switch
            self.assertEqual(self._req(port, "GET", "/api/quotas")[0], 403)
            self.assertEqual(self._req(port, "GET", "/api/providers")[0], 403)
            st_q, raw_q, _ = self._req(port, "GET", "/api/quotas", headers=get_h)
            self.assertEqual(st_q, 200)
            q_d = json.loads(raw_q)
            self.assertTrue(q_d["dbAvailable"])
            self.assertAlmostEqual(q_d["quotas"]["codex"]["remainingRatio"], 0.75)
            self.assertAlmostEqual(q_d["quotas"]["codex"]["cacheHitRatio"], round(2600 / 3000.0, 4))

            st_p, raw_p, _ = self._req(port, "GET", "/api/providers", headers=get_h)
            self.assertEqual(st_p, 200)
            for forbidden in ("sk-secret-token-999-codex", "sk-secret-token-888-alt", "eyJsecretKimiToken777"):
                self.assertNotIn(forbidden, raw_p.decode("utf-8"))

            st_sw_bad, _, _ = self._req(port, "POST", "/api/providers/switch", body={"role": "codex", "providerId": "missing"}, headers=post_h)
            self.assertEqual(st_sw_bad, 404)

            st_sw, raw_sw, _ = self._req(
                port, "POST", "/api/providers/switch",
                body={"role": "codex", "providerId": "codex-alt", "reason": "quota switch"},
                headers=post_h,
            )
            self.assertEqual(st_sw, 202)
            sw_d = json.loads(raw_sw)
            self.assertEqual(sw_d["status"], "pending_approval")
            self.assertFalse(sw_d["applied"])
            self.assertTrue(sw_d["requiresHighIl"])
            self.assertNotIn("sk-secret-token", raw_sw.decode("utf-8"))

            # 3) Task session management: create dest project & archived project, test move/archive/unarchive/delete + 409 guards
            st_cp, raw_cp, _ = self._req(
                port, "POST", "/api/projects",
                body={"project_id": "proj-dest", "name": "目标项目", "workspace_path": "D:/Work/Dest"},
                headers=post_h,
            )
            self.assertEqual(st_cp, 201)
            from contextlib import closing
            import sqlite3
            from trisession import project_store
            with closing(sqlite3.connect(db_path)) as conn:
                project_store.create_project(conn, "已归档项目", "D:/Work/Arch", project_id="proj-arch")
                conn.execute("UPDATE projects SET archived = 1 WHERE project_id = 'proj-arch'")
                conn.commit()
                project_store.append_message(conn, "proj-default", "task-draft-1", "user", "note", body="hello")

            # Active live task (case-insensitive prefix) cannot be deleted or archived
            self.assertEqual(self._req(port, "POST", "/api/tasks/live:TASK-ACTIVE99/manage", body={"action": "delete"}, headers=post_h)[0], 409)
            self.assertEqual(self._req(port, "POST", "/api/tasks/LIVE:TASK-ACTIVE99/manage", body={"action": "archive"}, headers=post_h)[0], 409)
            # Active live task CAN be moved to an active destination project
            st_mv_live, _, _ = self._req(
                port, "POST", "/api/tasks/live:TASK-ACTIVE99/manage",
                body={"action": "move", "targetProjectId": "proj-dest", "title": "Active Live Task"},
                headers=post_h,
            )
            self.assertEqual(st_mv_live, 200)
            # Follow-up message & bakeoff-summary on moved live task pass _require_live_snapshot_task in proj-dest
            st_msg_mv, _, _ = self._req(
                port, "POST", "/api/tasks/TASK-ACTIVE99/messages",
                body={"projectId": "proj-dest", "body": "follow up after move"},
                headers=post_h,
            )
            self.assertEqual(st_msg_mv, 201)
            st_get_mv, raw_get_mv, _ = self._req(
                port, "GET", "/api/tasks/TASK-ACTIVE99/messages?project_id=proj-dest",
                headers=get_h,
            )
            self.assertEqual(st_get_mv, 200)
            self.assertIn("follow up after move", raw_get_mv.decode("utf-8"))
            st_bk_mv, raw_bk_mv, _ = self._req(
                port, "POST", "/api/lead/bakeoff-summary",
                body={"projectId": "proj-dest", "taskId": "TASK-ACTIVE99"},
                headers=post_h,
            )
            self.assertEqual(st_bk_mv, 409)
            self.assertEqual(json.loads(raw_bk_mv)["code"], "not_a_bakeoff_task")
            st_bk_bad, raw_bk_bad, _ = self._req(
                port, "POST", "/api/lead/bakeoff-summary",
                body={"projectId": "proj-arch", "taskId": "TASK-ACTIVE99"},
                headers=post_h,
            )
            self.assertEqual(st_bk_bad, 409)
            self.assertEqual(json.loads(raw_bk_bad)["code"], "project_id_mismatch")
            # Cannot move to archived project
            self.assertEqual(
                self._req(port, "POST", "/api/tasks/task-draft-1/manage", body={"action": "move", "targetProjectId": "proj-arch"}, headers=post_h)[0],
                400,
            )
            # Move, archive, unarchive, delete regular draft task
            self.assertEqual(self._req(port, "POST", "/api/tasks/task-draft-1/manage", body={"action": "move", "targetProjectId": "proj-dest"}, headers=post_h)[0], 200)
            self.assertEqual(self._req(port, "POST", "/api/tasks/task-draft-1/manage", body={"action": "archive"}, headers=post_h)[0], 200)
            self.assertEqual(self._req(port, "POST", "/api/tasks/task-draft-1/manage", body={"action": "unarchive"}, headers=post_h)[0], 200)
            st_pr, raw_pr, _ = self._req(port, "GET", "/api/projects", headers=get_h)
            self.assertEqual(st_pr, 200)
            pr_states = json.loads(raw_pr)["taskStates"]
            self.assertEqual(pr_states["TASK-ACTIVE99"]["project_id"], "proj-dest")
            self.assertFalse(pr_states["task-draft-1"]["archived"])
            self.assertEqual(self._req(port, "POST", "/api/tasks/task-draft-1/manage", body={"action": "delete"}, headers=post_h)[0], 200)

        # 4) Node VM UI verification: quota switcher + right-click context menu (move / archive / delete + live protection)
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        wb_js = Path(__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js"
        ui_vm = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const wbCode = fs.readFileSync(process.argv[1], 'utf8');

class FakeNode {
  constructor(tag, id = '') {
    this.tagName = String(tag).toUpperCase();
    this.id = id;
    this.children = [];
    this.listeners = {};
    this.dataset = {};
    this.className = '';
    this.style = { setProperty() {} };
    this.classList = {
      _set: new Set(),
      add: (...a) => a.forEach((x) => this.classList._set.add(x)),
      remove: (...a) => a.forEach((x) => this.classList._set.delete(x)),
      toggle: (x, f) => (f === undefined ? (this.classList._set.has(x) ? this.classList._set.delete(x) : this.classList._set.add(x)) : (f ? this.classList._set.add(x) : this.classList._set.delete(x))),
      contains: (x) => this.classList._set.has(x),
    };
    this.hidden = false;
    this.disabled = false;
    this.textContent = '';
    this.value = '';
    this.selected = false;
    this.options = [];
  }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener() {}
  append(...items) {
    for (const x of items) if (x && typeof x === 'object') {
      this.children.push(x);
      if (this.tagName === 'SELECT' && x.tagName === 'OPTION' && x.selected) this.value = x.value;
    }
  }
  prepend(...items) { for (const x of items.reverse()) if (x && typeof x === 'object') this.children.unshift(x); }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  setAttribute(name, value) { (this.attributes ||= new Map()).set(name, String(value)); }
  getAttribute(name) { return this.attributes?.get(name) ?? null; }
  removeAttribute(name) { this.attributes?.delete(name); }
  focus() {}
  blur() {}
  remove() { this.removed = true; }
  contains(t) { return t === this || this.children.some((c) => c.contains && c.contains(t)); }
  getBoundingClientRect() { return { left: 10, top: 10, right: 120, bottom: 40, width: 110, height: 30 }; }
  click() { for (const fn of (this.listeners.click || [])) fn({ target: this, preventDefault() {}, stopPropagation() {} }); }
  dispatchEvent(type, ev = {}) { for (const fn of (this.listeners[type] || [])) fn({ target: this, preventDefault() {}, stopPropagation() {}, ...ev }); }
  querySelectorAll(selector) {
    if (selector === 'details[data-quota-provider]') return findAll(this, n => n.tagName === 'DETAILS' && n.dataset.quotaProvider);
    return [];
  }
  querySelector() { return null; }
}

const byId = new Map();
function getEl(id) {
  if (!byId.has(id)) byId.set(id, new FakeNode('div', id));
  return byId.get(id);
}
['teamup-workbench', 'todos-split', 'teamup-draft', 'composer-send', 'draft-new-copy',
 'draft-status', 'draft-preview', 'draft-message', 'draft-history', 'workbench-stream',
 'workbench-filter-bar', 'teamup-task-view', 'chat-task-title', 'chat-project-tag',
 'chat-bakeoff-btn', 'chat-diff-btn', 'composer-mode', 'kanban-col-backlog',
 'kanban-col-executing', 'kanban-col-review', 'kanban-count-backlog', 'kanban-count-executing',
 'kanban-count-review', 'teamup-sessions', 'project-tree', 'new-task-btn', 'new-project-btn',
 'nav-quota-btn', 'teamup-quota-view', 'quota-summary-grid', 'quota-cards-grid', 'quota-sync-note',
 'ops-status-card', 'ops-status-msg'].forEach(getEl);
getEl('approval-modal').hidden = true;
getEl('project-modal').hidden = true;

const manageCalls = [];
let managementFailure = "";
let taskStates = {};
let projectReads = 0;
const switchCalls = [];
let useGroupedQuota = false;
const sandbox = {
  console, setTimeout, clearTimeout, URLSearchParams, Map, Set, Math, Object, Array, JSON, Date, Number, String, Boolean, Promise,
  AbortSignal: { timeout: () => undefined },
  crypto: require('node:crypto').webcrypto,
  SANYUAN_WINDOW_META: { online: true, stale: false, lastSuccessAt: '2026-12-02T12:00:00Z' },
  SANYUAN_SAMPLE: {
    projectId: 'proj-default',
    task: { id: 'TASK-ACTIVE1', title: 'Live Task' },
    queueCounts: { pending: 0 },
    agents: [{ id: 'dsh', activity: { state: 'working' }, receipts: [] }],
    stardust: { notification: 'idle', sessions: {} },
  },
  document: {
    body: getEl('body'),
    head: getEl('head'),
    getElementById: getEl,
    querySelector: (sel) => (sel === '.workbench-v3' ? getEl('teamup-workbench') : null),
    querySelectorAll: () => [],
    createElement: (tag) => new FakeNode(tag),
    createElementNS: (_ns, tag) => new FakeNode(tag),
    createTextNode: (t) => ({ nodeType: 3, textContent: String(t ?? '') }),
    addEventListener() {},
  },
  EventSource: function FakeES() {},
  fetch: async (url, opts = {}) => {
    const p = String(url);
    if (p === '/api/snapshot?task_ref=TASK-AAAABBBB') {
      return { ok: true, status: 200, async json() { return { ok: true, online: true, stale: false,
        snapshot: { task: { id: 'TASK-AAAABBBB', stage: { label: '已验收' },
          historyVerification: { historicalAccepted: true, current: 'accepted' } } } }; } };
    }
    if (p.startsWith('/api/projects')) {
      projectReads++;
      if (managementFailure === 'unreachable') throw new Error('offline');
      return { ok: true, status: 200, async json() { return { ok: true, projects: [
        { project_id: 'proj-default', name: '默认项目', workspace_path: 'D:/a' },
        { project_id: 'proj-dest', name: '二号项目', workspace_path: 'D:/b' },
      ], taskStates }; } };
    }
    if (p === '/api/quotas') {
      return { ok: true, status: 200, async json() { return { ok: true, dbAvailable: true, source: 'cc_switch_sqlite', quotas: {
        dsh: { source: 'cc_switch_sqlite', remainingRatio: null, providerCount: 1 },
        codex: { source: 'cc_switch_sqlite', remainingRatio: 0.75, cacheHitRatio: 0.8667, todayCostUsd: 2.5, totalCostUsd: 10.0, requestCount: 10, providerCount: 2, activeProvider: { id: 'codex-official', name: 'OpenAI Official' } },
      } }; } };
    }
    if (useGroupedQuota && p.startsWith('/api/quota-pools')) {
      const pool = (id, provider, pct, account) => ({
        id, provider, account, title: provider, ok: true,
        subPools: [{name: '5 小时', pct}], todayCostUsd: 999,
      });
      const pools = {
        current: pool('current', 'ChatGPT', 75, '当前账号'),
        exact: {...pool('exact', 'ChatGPT', 80, '备用甲'), switchTargets: [{role: 'codex', providerId: 'codex-alt'}]},
        denied: {...pool('denied', 'ChatGPT', 98, '历史账号'), stale: true,
                 switchTargets: [{role: 'codex', providerId: 'codex-denied'}]},
        shared: pool('shared', 'opencode_go', 45, '共享池'),
      };
      const localUsage = Object.fromEntries(['codex', 'dsh', 'opencode', 'kimicode', 'zcode'].map(role =>
        [role, {todayCostUsd: 2, cacheHitRatio: 0.5}]));
      return { ok: true, status: 200, async json() { return { ok: true, pools, localUsage,
        bindings: {codex: 'current', dsh: 'shared', opencode: 'shared', kimicode: 'shared', zcode: 'shared'} }; } };
    }
    if (p === '/api/providers') {
      return { ok: true, status: 200, async json() { return { ok: true, dbAvailable: true, pendingSwitches: [], roles: {
        dsh: [{id: 'dsh-readonly', name: 'DSH local', isCurrent: true, switchSupported: false}],
        codex: [
          {id: 'codex-official', name: 'OpenAI Official', isCurrent: true, switchSupported: true},
          {id: 'codex-alt', name: 'Codex Relay', isCurrent: false, switchSupported: true},
          {id: 'codex-denied', name: 'Other', isCurrent: false, switchSupported: false},
        ],
      } }; } };
    }
    if (p === '/api/providers/switch') {
      const b = JSON.parse(opts.body);
      switchCalls.push(b);
      return { ok: true, status: 202, async json() { return { ok: true, status: 'pending_approval', applied: false, requiresHighIl: true }; } };
    }
    if (p.includes('/manage')) {
      const b = JSON.parse(opts.body);
      manageCalls.push({ url: p, body: b });
      if (managementFailure) {
        if (managementFailure === 'committed') {
          const tid = decodeURIComponent(p.split('/')[3]);
          taskStates[tid] = { task_id: tid, project_id: b.projectId, deleted: true, archived: false };
        }
        throw new Error('response lost');
      }
      return { ok: true, status: 200, async json() { return { ok: true, action: b.action, taskId: 'x', state: {} }; } };
    }
    if (p.startsWith('/api/ops/status')) {
      return { ok: true, status: 200, async json() { return { ok: true, statusCard: {
        overallStatus: 'healthy', servicesOk: true, servicesVerified: true, locksVerified: false,
        hosts: { codex: { status: 'ready' }, dsh: { status: 'ready' } },
        capabilities: { quotaTelemetry: { wired: true, source: 'cc_switch_sqlite' }, providerSwitch: { wired: true, pendingCount: 0 } },
      } }; } };
    }
    return { ok: true, status: 200, async json() { return { ok: true, events: [], cursor: 0, latestSeq: 0, items: [], messages: [] }; } };
  },
  window: { innerWidth: 1280, innerHeight: 800, setTimeout, clearTimeout, addEventListener() {}, dispatchEvent() {}, matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }), sessionStorage: { getItem: () => null, setItem() {} }, localStorage: { getItem: () => null, setItem() {} } },
  Event: function Event(t) { this.type = t; },
};
sandbox.window.document = sandbox.document;
sandbox.window.fetch = sandbox.fetch;
sandbox.window.EventSource = sandbox.EventSource;
sandbox.window.SANYUAN_SAMPLE = sandbox.SANYUAN_SAMPLE;
sandbox.window.SANYUAN_WINDOW_META = sandbox.SANYUAN_WINDOW_META;
vm.runInNewContext(wbCode.replace(/\}\)\(\);\s*$/,
  'window.testProjects = projects; window.approvalFixture = { openApprovalModal, updateSessions, project: () => activeProjectId, cancellableTaskRef, loadProjects, selectTask, findTaskByRef, findActiveTask }; })();'), sandbox);

function findAll(el, pred, acc = []) {
  if (!el || typeof el !== 'object') return acc;
  if (pred(el)) acc.push(el);
  for (const ch of (el.children || [])) findAll(ch, pred, acc);
  return acc;
}

(async () => {
  await new Promise((r) => setTimeout(r, 80));
  // Create a fresh draft task in proj-default, open its context menu via contextmenu event
  getEl('new-task-btn').click();
  await new Promise((r) => setTimeout(r, 20));
  const navItems = findAll(getEl('project-tree'), (n) => String(n.className || '').includes('task-nav-item'));
  assert(navItems.length >= 2, 'Expected live task + new draft task in tree');

  // Folders default collapsed with lazy draft creation on expand; expand proj-dest to verify unique draft IDs
  const destHead = findAll(getEl('project-tree'), (n) => String(n.className || '').includes('project-group-head') && findAll(n, (c) => String(c.textContent || '').includes('二号项目')).length > 0)[0];
  assert(destHead, 'Expected proj-dest folder header');
  destHead.click();
  await new Promise((r) => setTimeout(r, 20));
  const destTemplate = sandbox.window.testProjects.find(p => p.id === 'proj-dest').tasks[0].id;
  const freshDraftId = sandbox.window.testProjects.find(p => p.id === 'proj-default').tasks[0].id;
  console.log('TAB_DRAFTS ' + JSON.stringify([destTemplate, freshDraftId]));
  // 1) Active live task menu MUST disable archive & delete, allow move
  const liveBtn = navItems.find((b) => String(b.dataset.taskId || '').startsWith('live:'));
  assert(liveBtn, 'Live task button expected');
  liveBtn.dispatchEvent('contextmenu', { clientX: 40, clientY: 50 });
  let menu = findAll(getEl('teamup-workbench'), (n) => n.id === 'task-context-menu' && !n.removed).slice(-1)[0];
  assert(menu, 'Context menu expected on right-click');
  const liveArchBtn = findAll(menu, (n) => n.textContent === '归档会话')[0];
  const liveDelBtn = findAll(menu, (n) => n.textContent === '删除会话')[0];
  assert.strictEqual(liveArchBtn.disabled, true, 'Active live task archive button must be disabled');
  assert.strictEqual(liveDelBtn.disabled, true, 'Active live task delete button must be disabled');

  // 2) Draft task: archive -> unarchive -> move -> delete
  const draftBtn = navItems.find((b) => !String(b.dataset.taskId || '').startsWith('live:'));
  assert(draftBtn, 'Draft task button expected');
  draftBtn.dispatchEvent('contextmenu', { clientX: 60, clientY: 80 });
  menu = findAll(getEl('teamup-workbench'), (n) => n.id === 'task-context-menu' && !n.removed).slice(-1)[0];
  findAll(menu, (n) => n.textContent === '归档会话')[0].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(manageCalls[0].body.action, 'archive');

  // Move draft task to proj-dest
  const movedDraftBtn = findAll(getEl('project-tree'), (n) => n.dataset?.taskId === draftBtn.dataset.taskId)[0];
  movedDraftBtn.dispatchEvent('contextmenu', { clientX: 60, clientY: 80 });
  menu = findAll(getEl('teamup-workbench'), (n) => n.id === 'task-context-menu' && !n.removed).slice(-1)[0];
  findAll(menu, (n) => n.textContent === '二号项目')[0].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(manageCalls[1].body.action, 'move');
  assert.strictEqual(manageCalls[1].body.targetProjectId, 'proj-dest');

  // Delete draft task
  const delDraftBtn = findAll(getEl('project-tree'), (n) => n.dataset?.taskId === draftBtn.dataset.taskId)[0];
  delDraftBtn.dispatchEvent('contextmenu', { clientX: 60, clientY: 80 });
  menu = findAll(getEl('teamup-workbench'), (n) => n.id === 'task-context-menu' && !n.removed).slice(-1)[0];
  findAll(menu, (n) => n.textContent === '删除会话')[0].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(manageCalls[2].body.action, 'delete');

  // A lost response can mean either nothing changed or the delete committed.
  getEl('new-task-btn').click();
  const drafts = sandbox.window.testProjects.flatMap((proj) => proj.tasks).filter((task) => /^task-\d+-/.test(task.id));
  const uncertainDraft = drafts.find((task) => findAll(getEl('project-tree'), n => n.dataset?.taskId === task.id).length);
  assert(uncertainDraft);
  async function deleteWithLostResponse() {
    const btn = findAll(getEl('project-tree'), (n) => n.dataset?.taskId === uncertainDraft.id)[0];
    btn.dispatchEvent('contextmenu', { clientX: 60, clientY: 80 });
    const m = findAll(getEl('teamup-workbench'), (n) => n.id === 'task-context-menu' && !n.removed).slice(-1)[0];
    findAll(m, (n) => n.textContent === '删除会话')[0].click();
    await new Promise(r => setTimeout(r, 25));
  }
  const readsBefore = projectReads;
  managementFailure = 'unreachable';
  await deleteWithLostResponse();
  assert(projectReads > readsBefore, 'unknown management result needs read-only reconciliation');
  assert(sandbox.window.testProjects.some(proj => proj.tasks.some(task => task.id === uncertainDraft.id)));
  managementFailure = 'committed';
  await deleteWithLostResponse();
  assert(!sandbox.window.testProjects.some(proj => proj.tasks.some(task => task.id === uncertainDraft.id)));
  assert.strictEqual(manageCalls.length, 5, 'no automatic resend');
  managementFailure = '';

  // 3) Quota & Provider switcher view
  getEl('nav-quota-btn').click();
  await new Promise((r) => setTimeout(r, 40));
  const sel = findAll(getEl('quota-cards-grid'), (n) => String(n.className || '').includes('quota-provider-select'))[0];
  assert.strictEqual(findAll(getEl('quota-cards-grid'), n => n.textContent === '申请切换').length, 1);
  assert.strictEqual(findAll(getEl('quota-cards-grid'), n => n.textContent === '未设上限').length, 0);
  assert(findAll(getEl('quota-cards-grid'), n => (n.textContent || '').includes('DSH local · 仅查看')).length);
  assert(sel, 'Provider select expected in quota view');
  sel.value = 'codex-alt';
  const swBtn = findAll(getEl('quota-cards-grid'), (n) => n.textContent === '申请切换')[0];
  swBtn.click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(switchCalls.length, 1);
  assert.deepStrictEqual(switchCalls[0], { role: 'codex', providerId: 'codex-alt', requestedBy: 'workbench' });
  for (const [trigger, panel] of [
    ['nav-ops-btn', 'workbench-ops-drawer'], ['nav-analytics-btn', 'workbench-analytics-drawer'],
    ['rail-sessions', 'workbench-sessions-drawer'], ['rail-review', 'workbench-review'],
  ]) {
    assert.strictEqual(getEl('todos-split').hidden, true);
    getEl(trigger).click();
    assert.strictEqual(getEl('todos-split').hidden, false, trigger);
    assert.strictEqual(getEl(panel).classList.contains('is-open'), true, panel);
    getEl('nav-quota-btn').click();
    assert.strictEqual(getEl(panel).classList.contains('is-open'), false, panel);
  }
  // 4) Grouped production view uses confirmed bindings and charges each member once.
  useGroupedQuota = true;
  getEl('quota-refresh-btn').click();
  await new Promise((r) => setTimeout(r, 40));
  const bindings = getEl('quota-bindings-list');
  assert.strictEqual(findAll(bindings, n => n.dataset?.role).length, 7);
  assert(findAll(bindings, n => n.textContent === '当前账号').length);
  assert(!findAll(bindings, n => n.textContent === '备用甲').length);
  const overview = getEl('quota-summary-grid');
  assert(findAll(overview, n => n.textContent === '$10.00').length);
  assert(findAll(overview, n => n.textContent === '60%').length);
  const grid = getEl('quota-cards-grid');
  assert.strictEqual(findAll(grid, n => n.className === 'quota-shared-role').length, 4);
  const backups = findAll(grid, n => n.tagName === 'DETAILS');
  assert.strictEqual(backups.length, 1);
  assert.strictEqual(backups[0].open, false);
  const [backupSummary] = findAll(backups[0], n => n.tagName === 'SUMMARY');
  assert.strictEqual(backupSummary.textContent, '其余 2 个备用账号 · 最高可用 80%');
  assert.strictEqual(backupSummary.getAttribute('aria-expanded'), 'false');
  backups[0].open = true;
  backups[0].dispatchEvent('toggle');
  assert.strictEqual(backupSummary.getAttribute('aria-expanded'), 'true');
  backups[0].open = false;
  backups[0].dispatchEvent('toggle');
  assert.strictEqual(backupSummary.getAttribute('aria-expanded'), 'false');
  backups[0].open = true;
  getEl('quota-refresh-btn').click();
  await new Promise((r) => setTimeout(r, 40));
  const [refreshedDetails] = findAll(grid, n => n.tagName === 'DETAILS');
  assert.strictEqual(refreshedDetails.open, true, 'An open disclosure survives a refresh before toggle dispatch');
  assert.strictEqual(findAll(refreshedDetails, n => n.tagName === 'SUMMARY')[0].getAttribute('aria-expanded'), 'true');
  const exact = findAll(refreshedDetails, n => n.textContent === '设为 Codex 当前账号');
  assert.strictEqual(exact.length, 1, 'Only explicitly linked and registered provider may switch');
  exact[0].click();
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(switchCalls.length, 2);
  assert.deepStrictEqual(switchCalls[1], { role: 'codex', providerId: 'codex-alt', requestedBy: 'workbench' });
  assert(findAll(bindings, n => n.textContent === '当前账号').length, 'Pending switch cannot relabel current account');

  const approvals = sandbox.window.approvalFixture;
  const modal = getEl('approval-modal');
  const snapshot = sandbox.window.SANYUAN_SAMPLE;
  const projectId = approvals.project();
  approvals.openApprovalModal('high-il-pending');
  const refreshApproval = (counts, overrides = {}, loaded = true) => {
    sandbox.window.SANYUAN_SAMPLE = {
      ...snapshot, projectId, snapshotAt: new Date(Date.now() + 1000).toISOString(),
      taskQueue: counts, ...overrides,
    };
    approvals.updateSessions(loaded);
  };
  const none = { pendingCount: 0, queuedCount: 0 };
  refreshApproval(none, { snapshotAt: '2026-12-01T00:00:00Z' });
  assert(modal.classList.contains('is-open'), 'Cached snapshot predating modal open cannot clear it');
  refreshApproval(none, {}, false);
  assert(modal.classList.contains('is-open'), 'Failed refresh cannot clear the modal');
  refreshApproval({});
  assert(modal.classList.contains('is-open'), 'Missing pending count is not an observed zero');
  refreshApproval({ pendingCount: 1, queuedCount: 0 });
  assert(modal.classList.contains('is-open'), 'Pending draft retains the modal');
  refreshApproval(none, { stardust: { notification: 'pending_approval' } });
  assert(modal.classList.contains('is-open'), 'Separate High IL pending signal retains the modal');
  refreshApproval(none, { projectId: 'proj-unrelated' });
  assert(!modal.classList.contains('is-open'), 'Fresh desktop-wide zero dismisses the modal across projects');
  approvals.openApprovalModal('strict-dispatch', { title: '待核对分工', plan: {} });
  refreshApproval(none);
  assert(modal.classList.contains('is-open'), 'The local plan confirmation remains open');
  const request = 'start-' + '3'.repeat(32);
  assert.strictEqual(approvals.cancellableTaskRef({ kind: 'draft', requestId: request, status: 'approval', pendingStrict: true }), '');
  assert.strictEqual(approvals.cancellableTaskRef({ kind: 'draft', requestId: request, status: 'approval', cliStartState: 'failed' }), '');
  assert.strictEqual(approvals.cancellableTaskRef({ kind: 'draft', requestId: request, cliStartState: 'queued' }), request);
  const archivedRef = 'TASK-AAAABBAA';
  taskStates[archivedRef] = { request_id: request, start_state: 'committed', project_id: projectId, terminal_state: 'failed' };
  const acceptedRef = 'TASK-AAAABBBB';
  taskStates[acceptedRef] = { request_id: 'start-' + '4'.repeat(32), start_state: 'committed', project_id: projectId };
  await approvals.loadProjects();
  assert.strictEqual(approvals.findTaskByRef(archivedRef).status, 'failed');
  const acceptedTask = approvals.findTaskByRef(acceptedRef);
  assert.strictEqual(acceptedTask.status, 'executing');
  assert.strictEqual(approvals.cancellableTaskRef(acceptedTask), '');
  approvals.selectTask(projectId, acceptedTask.id);
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(acceptedTask.status, 'done', 'Loaded historical acceptance must replace executing');
  const poolRef = 'TASK-ABCDEF12';
  const poolReview = { id: poolRef, historyVerification: { collectReady: true },
    dispatchPool: { mode: 'dynamic_pool', terminal: true, allowPartialAcceptance: true } };
  const poolAgents = [{ id: 'codex', activity: { state: 'returned' } },
    { id: 'dsh', activity: { state: 'returned' } }, { id: 'opencode', activity: { state: 'needs-verification' } }];
  const pendingElsewhere = { pendingCount: 1, queuedCount: 0 };
  const pendingSignal = { notification: 'pending_approval' };
  refreshApproval(pendingElsewhere, {
    projectId: 'proj-dest', task: poolReview, agents: poolAgents, stardust: pendingSignal,
  });
  assert(sandbox.window.testProjects.some(p => p.tasks.includes(acceptedTask)),
    'A new task must not evict accepted CLI history from the sidebar');
  assert.strictEqual(approvals.findActiveTask(), acceptedTask,
    'A new task in another project must not replace a selected historical task');
  approvals.openApprovalModal('high-il-pending', null, approvals.findTaskByRef(poolRef));
  refreshApproval(pendingElsewhere, {
    task: { id: acceptedRef, stage: { label: '已验收' } }, stardust: pendingSignal,
  });
  assert(modal.classList.contains('is-open'), 'A different accepted task cannot dismiss this pool review');
  refreshApproval(pendingElsewhere, {
    projectId: 'proj-dest', task: { ...poolReview, stage: { label: '已验收' },
      historyVerification: { historicalAccepted: true, current: 'accepted' } }, stardust: pendingSignal,
  });
  assert(!modal.classList.contains('is-open'), 'Passing partial pool review closes its modal despite other pending items');
  await approvals.loadProjects();
  assert(sandbox.window.testProjects.some(p => p.tasks.includes(acceptedTask)),
    'Project refresh preserves historical CLI entries beside a new active task');
  console.log('PHASE13_WORKBENCH_VM_OK');
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
        tab_drafts = []
        for _ in range(2):
            proc_ui = subprocess.run(
                [node, "-e", ui_vm, str(wb_js)],
                capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
            )
            self.assertEqual(proc_ui.returncode, 0, msg=f"Phase 13 Node VM test failed:\n{proc_ui.stderr}\n{proc_ui.stdout}")
            self.assertIn("PHASE13_WORKBENCH_VM_OK", proc_ui.stdout)
            tab_drafts.extend(json.loads(next(line[11:] for line in proc_ui.stdout.splitlines() if line.startswith("TAB_DRAFTS "))))
        self.assertEqual(len(set(tab_drafts)), 4, "both project-initial and newly-created drafts must be unique across tabs")



if __name__ == "__main__":
    unittest.main()
