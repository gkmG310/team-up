from http.client import HTTPConnection
import json
import threading
import unittest
from unittest.mock import Mock, patch

from test_shared_board import load_window


class DraftApiTests(unittest.TestCase):
    def setUp(self):
        window = load_window()
        self.window = window
        self.request_id = "start-" + "a" * 32
        self.draft = {
            "request_id": self.request_id,
            "title": "草案",
            "scope": "协作范围",
            "plan": {"codex": "验收", "antigravity": "实现"},
        }
        self.call = Mock()
        self.deployment_id = "DEP-SIX-PROD-test"
        handler = window.make_handler(None, False, shared=True, draft_call=self.call,
                                      deployment_id=self.deployment_id)
        self.server = window.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.status_path = f"/api/drafts/status?request_id={self.request_id}"
        self.post_headers = {"Origin": self.origin, "Content-Type": "application/json"}

    def request(self, method, path, *, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            if isinstance(body, dict):
                body = json.dumps(body, ensure_ascii=False).encode()
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, response.read(), dict(response.getheaders())
        finally:
            connection.close()

    def test_only_submits_and_reads_status_with_filtered_results(self):
        self.call.return_value = {
            "ok": True, "requestId": self.request_id, "state": "pending",
            "workspace": "private", "displayedDigest": "secret",
        }
        status, payload, headers = self.request(
            "POST", "/api/drafts/propose", body=self.draft, headers=self.post_headers,
        )
        self.assertEqual(status, 202)
        self.assertEqual(json.loads(payload), {
            "ok": True, "requestId": self.request_id, "state": "pending",
        })
        self.call.assert_called_once_with("propose_task", **self.draft)
        self.assertIn("connect-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.call.reset_mock()
        self.call.return_value = {
            "ok": True, "requestId": self.request_id, "state": "committed",
            "taskId": "T-20261129-211117-aac055", "draft": self.draft,
        }
        status, payload, _ = self.request(
            "GET", self.status_path, headers={"Sec-Fetch-Site": "same-origin"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(payload), {
            "ok": True, "requestId": self.request_id, "state": "committed",
            "taskId": "T-20261129-211117-aac055", "taskRef": "TASK-D3C643D2",
        })
        self.call.assert_called_once_with("task_draft_status", request_id=self.request_id)

    def test_denies_cross_origin_oversized_and_unlisted_operations(self):
        for status, body, headers in (
            (403, self.draft, {"Content-Type": "application/json"}),
            (403, self.draft, {**self.post_headers, "Origin": "https://elsewhere.invalid"}),
            (403, self.draft, {**self.post_headers, "Host": "elsewhere.invalid"}),
            (403, self.draft, {**self.post_headers, "Sec-Fetch-Site": "cross-site"}),
            (415, self.draft, {**self.post_headers, "Content-Type": "text/plain"}),
            (400, {**self.draft, "op": "approval_decide"}, self.post_headers),
            (400, b'{"title":"first","title":"second"}', self.post_headers),
            (400, b"{}", {**self.post_headers, "Transfer-Encoding": "chunked"}),
            (413, b"x" * 65537, self.post_headers),
        ):
            with self.subTest(headers=headers, expected=status):
                response, _, _ = self.request("POST", "/api/drafts/propose", body=body, headers=headers)
                self.assertEqual(response, status)
        for method, path, headers, expected in (
            ("GET", self.status_path, {}, 403),
            ("GET", self.status_path, {"Sec-Fetch-Site": "same-site"}, 403),
            ("GET", self.status_path + "&decision=approve", {"Origin": self.origin}, 400),
            ("POST", "/api/drafts/approve", self.post_headers, 404),
        ):
            with self.subTest(method=method, path=path, expected=expected):
                self.assertEqual(self.request(method, path, headers=headers)[0], expected)
        self.call.assert_not_called()

    def test_transport_failure_does_not_disclose_detail(self):
        self.call.side_effect = TimeoutError("internal named pipe")
        status, payload, _ = self.request("POST", "/api/drafts/propose", body=self.draft, headers=self.post_headers)
        self.assertEqual((status, json.loads(payload)), (503, {"ok": False, "code": "draft_unavailable"}))
        self.call.side_effect = None
        self.call.return_value = {"ok": False, "code": "task_draft_not_found", "detail": "private"}
        status, payload, _ = self.request("GET", self.status_path, headers={"Origin": self.origin})
        self.assertEqual((status, json.loads(payload)), (404, {"ok": False, "code": "task_draft_not_found"}))

    def test_chat_suggests_only_and_does_not_contact_coordinator(self):
        cases = (
            ("标题：修复看板\n范围：保留已填写草案。\nAntigravity：更新前端",
             "修复看板", "保留已填写草案。", {"codex", "antigravity"}),
            ("修复看板。保留已填写草案。", "修复看板", "修复看板。保留已填写草案。", {"codex"}),
            ("整理接口说明。\n请让 OpenCode 核对参数", "整理接口说明",
             "整理接口说明。\n请让 OpenCode 核对参数", {"codex", "opencode"}),
        )
        for message, title, scope, roles in cases:
            status, payload, _ = self.request("POST", "/api/drafts/chat", body={"message": message},
                                              headers=self.post_headers)
            self.assertEqual(status, 200)
            suggestion = json.loads(payload)
            self.assertEqual(set(suggestion), {"ok", "title", "scope", "plan", "reply"})
            self.assertEqual((suggestion["title"], suggestion["scope"], set(suggestion["plan"])),
                             (title, scope, roles))
        self.call.assert_not_called()

    def test_chat_rejects_cross_origin_oversize_and_ambiguous_fields(self):
        path = "/api/drafts/chat"
        for expected, body, headers in (
            (403, {"message": "hello"}, {"Content-Type": "application/json"}),
            (403, {"message": "hello"}, {**self.post_headers, "Origin": "https://elsewhere.invalid"}),
            (400, {"message": "hello", "plan": {}}, self.post_headers),
            (400, b'{"message":"hello","message":"bye"}', self.post_headers),
            (400, b'[["message","hello"]]', self.post_headers),
            (400, {"message": "\u202ehello"}, self.post_headers),
            (400, {"message": "a" * 2401}, self.post_headers),
            (413, b"a" * 32769, self.post_headers),
        ):
            with self.subTest(status=expected, body=str(body)[:40]):
                self.assertEqual(self.request("POST", path, body=body, headers=headers)[0], expected)
        self.call.assert_not_called()

    def test_multiturn_chat_updates_user_intent_and_has_safe_fallback(self):
        fields = {"messages": [
            {"role": "user", "content": "标题：检查新看板\n范围：初始范围\nDSH：跑一遍"},
            {"role": "assistant", "content": "标题：错误覆盖\nKimi Work：错误加一端"},
            {"role": "user", "content": "范围：只检查布局\n移除 DSH\nOpenCode：核对界面"},
        ]}
        status, payload, _ = self.request("POST", "/api/drafts/chat", body=fields, headers=self.post_headers)
        self.assertEqual(status, 200)
        draft = json.loads(payload)
        self.assertEqual((draft["title"], draft["scope"]), ("检查新看板", "只检查布局"))
        self.assertEqual(set(draft["plan"]), {"codex", "opencode"})
        with patch.object(self.window, "_compose_draft", side_effect=RuntimeError("private diagnostic")):
            status, payload, _ = self.request("POST", "/api/drafts/chat", body=fields, headers=self.post_headers)
        self.assertEqual(status, 200)
        self.assertEqual(set(json.loads(payload)["plan"]), {"codex"})
        self.assertNotIn("private", payload.decode())
        for messages in (
            [{"role": "assistant", "content": "wrong first role"}],
            fields["messages"][:-1],
            [{"role": "system", "content": "unsupported role"}],
            [{"role": "user", "content": "good", "approved": True}],
            [{"role": "user" if i % 2 == 0 else "assistant", "content": "extra"} for i in range(13)],
        ):
            self.assertEqual(self.request("POST", "/api/drafts/chat", body={"messages": messages},
                                          headers=self.post_headers)[0], 400)
        self.call.assert_not_called()

    def test_readback_of_queued_draft_reports_only_position(self):
        self.call.return_value = {"ok": True, "requestId": self.request_id, "state": "queued", "position": 2,
                                  "plan": "private", "taskId": None}
        status, data, _ = self.request("GET", self.status_path, headers={"Origin": self.origin})
        self.assertEqual((status, json.loads(data)), (200, {
            "ok": True, "requestId": self.request_id, "state": "queued", "position": 2,
        }))
        self.call.return_value["position"] = True
        self.assertEqual(self.request("GET", self.status_path, headers={"Origin": self.origin})[0], 503)

    def test_parallel_diff_rejects_unredacted_lines(self):
        path = "/api/diff?task_ref=TASK-AABB1234&role=dsh"
        rows = [{"oldNumber": 2, "oldText": "[redacted]", "newNumber": 2, "newText": "}"}]
        file = {"path": "FILE-01.js", "status": "modified", "content": "redacted", "diff": "", "rows": rows}
        self.call.return_value = {"ok": True, "taskRef": "TASK-AABB1234", "role": "dsh",
                                  "truncated": False, "files": [file]}
        headers = {"Origin": self.origin}
        status, data, _ = self.request("GET", path, headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["files"][0]["rows"], rows)
        rows[0]["newText"] = "unpublished code"
        status, data, _ = self.request("GET", path, headers=headers)
        self.assertEqual(status, 503)
        self.assertNotIn(b"unpublished code", data)
        rows[0]["newText"] = "}"
        file["diff"] = "@@ -1 +1 @@\n+unpublished code"
        status, data, _ = self.request("GET", path, headers=headers)
        self.assertEqual(status, 503)
        self.assertNotIn(b"unpublished code", data)

    def test_diff_uses_only_public_task_role_and_read_only_pipe(self):
        accepted = {"ok": True, "taskRef": "TASK-AABB1234", "role": "dsh", "truncated": False,
                    "files": [{"path": "FILE-01.js", "status": "modified", "content": "redacted",
                               "diff": "@@ -1 +1 @@\n-[redacted]\n+[redacted]\n"}]}
        self.call.return_value = {**accepted, "workspace": "private"}
        path = "/api/diff?task_ref=TASK-AABB1234&role=dsh"
        headers = {"Sec-Fetch-Site": "same-origin"}
        status, payload, _ = self.request("GET", path, headers=headers)
        self.assertEqual((status, json.loads(payload)), (200, accepted))
        self.call.assert_called_once_with("board_diff", deployment_id=self.deployment_id,
                                          task_ref="TASK-AABB1234", role="dsh")
        self.call.reset_mock()
        for route in (path + "&path=../private", path.replace("TASK-AABB1234", "%2F%2E%2E"),
                      path.replace("&role=dsh", "&role=codex"),
                      "/api/diff?role=dsh&role=opencode"):
            self.assertEqual(self.request("GET", route, headers=headers)[0], 400)
        self.assertEqual(self.request("GET", path)[0], 403)
        self.call.assert_not_called()
        self.call.return_value = {**accepted, "files": [{"path": "window/../../private", "diff": ""}]}
        self.assertEqual(self.request("GET", path, headers=headers)[0], 503)
        self.call.return_value = {"ok": False, "code": "board_diff_not_ready", "detail": "private"}
        status, payload, _ = self.request("GET", path, headers=headers)
        self.assertEqual((status, json.loads(payload)), (404, {"ok": False, "code": "diff_unavailable"}))
