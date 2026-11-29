from http.client import HTTPConnection
import json
import threading
import unittest
from unittest.mock import Mock

from test_shared_board import load_window


class DraftApiTests(unittest.TestCase):
    def setUp(self):
        window = load_window()
        self.request_id = "start-" + "a" * 32
        self.draft = {
            "request_id": self.request_id,
            "title": "草案",
            "scope": "协作范围",
            "plan": {"codex": "验收", "antigravity": "实现"},
        }
        self.call = Mock()
        handler = window.make_handler(None, False, shared=True, draft_call=self.call)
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
            "taskId": "T-20261129-211117-aac055",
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
