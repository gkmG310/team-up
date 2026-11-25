"""R10 P0 Kimi 原会话安全绑定回归（返修版）。

只使用合成 HTTP 上游、临时状态目录与显式合成 transport：
- strict 必须把「已验证监听/实例身份」与「实际携带宿主凭据的连接」绑定；
  transport 无法证明接收方时，在任何宿主凭据请求之前 blocked/BLOCKED（0 凭据请求）；
- 接收方证明用显式合成 transport（config.synthetic_transport + 环境开关）；
- GET /binding 纯只读，绑定文件字节前后不变；建立/更新绑定只能走
  POST /binding/recheck（Bearer + config authorization + 请求体 authorization 三者同时有效，
  各缺一项分别拒绝且 0 写盘）；
- 负例：无监听、端口换主、PID/启动时间变更、校验后对端变更、账户/工作区/会话不符；
  未验证接收方的认证请求 0，身份不符后绑定写/投递/取消 0；
- 缺省配置一律 strict；非 strict 只能配合显式合成 transport，否则 403/启动拒绝；
- 调用顺序、接收方标识摘要、绑定文件前后字节摘要进入绑定结果/证据。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

IMPL = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "kimi_host_bridge_r10_binding", IMPL / "bridges" / "kimi_host_bridge.py")
bridge = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(bridge)

DEFAULT_AUTHORIZATION = {"source": "test explicit authorization",
                         "scope": "named original session only",
                         "operations": ["read binding", "recheck binding"]}


def sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def file_sha(path: Path) -> str | None:
    try:
        return sha256_bytes(path.read_bytes())
    except FileNotFoundError:
        return None


class SyntheticKimi:
    """合成 Kimi 上游：只在本机回环，记录认证请求与 prompt/abort 次数。"""

    def __init__(self, *, session_id: str = "session-r10-target",
                 workspace: str = "ws-r10", account: str | None = "acct-r10",
                 events: list[str] | None = None) -> None:
        self.route_session_id = session_id
        self.session_id = session_id
        self.workspace = workspace
        self.account = account
        self.title = "你是谁"
        self.busy = False
        self.native_prompt_id = "p-r9-native-1"
        self.message_id = "m-r9-native-1"
        self.prompt_status = "running"
        self.prompt_ids = ["p-r9-native-1"]
        self.requests: list[dict[str, Any]] = []
        self.events = events if events is not None else []
        self.prompt_calls = 0
        self.abort_calls = 0
        self.lock = threading.Lock()
        owner = self

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: N802
                return

            def _send(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _record(self, method: str) -> None:
                path = self.path.split("?")[0]
                with owner.lock:
                    owner.requests.append(
                        {"method": method, "path": path,
                         "authorized": bool(self.headers.get("Authorization"))})
                    owner.events.append(f"host_request:{method} {path}")

            def do_GET(self) -> None:  # noqa: N802
                self._record("GET")
                path = self.path.split("?")[0]
                prefix = f"/api/v1/sessions/{owner.route_session_id}"
                if path == prefix:
                    data: dict[str, Any] = {
                        "id": owner.session_id, "workspace_id": owner.workspace,
                        "title": owner.title, "busy": owner.busy,
                        "main_turn_active": owner.busy, "queue": [],
                        "expectedSubtaskIds": [], "subtasks": [],
                        "pendingWrites": 0}
                    if owner.account:
                        data["account"] = owner.account
                    self._send(200, {"code": 0, "data": data})
                    return
                if path == f"{prefix}/prompts":
                    self._send(200, {"code": 0, "data": {"active": [], "queued": []}})
                    return
                if path.startswith(f"{prefix}/messages/"):
                    message_id = path.rsplit("/", 1)[-1]
                    self._send(200, {"code": 0, "data": {
                        "id": message_id, "session_id": owner.session_id,
                        "prompt_ids": list(owner.prompt_ids)}})
                    return
                self._send(404, {"code": 40401})

            def do_POST(self) -> None:  # noqa: N802
                self._record("POST")
                path = self.path.split("?")[0]
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    body = {}
                prefix = f"/api/v1/sessions/{owner.route_session_id}"
                if path == f"{prefix}/prompts":
                    with owner.lock:
                        owner.prompt_calls += 1
                    self._send(200, {"code": 0, "data": {
                        "prompt_id": owner.native_prompt_id,
                        "user_message_id": owner.message_id,
                        "status": owner.prompt_status}})
                    return
                if path.startswith(f"{prefix}/prompts/") and path.endswith(":abort"):
                    with owner.lock:
                        owner.abort_calls += 1
                    self._send(200, {"code": 0, "data": {"aborted": True}})
                    return
                self._send(404, {"code": 40401})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        self.server.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.port = int(urlparse(self.base_url).port or 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def request_count(self) -> int:
        with self.lock:
            return len(self.requests)

    def authorized_requests(self) -> int:
        with self.lock:
            return sum(1 for item in self.requests if item["authorized"])

    def session_reads(self) -> int:
        with self.lock:
            return sum(1 for item in self.requests
                       if item["method"] == "GET"
                       and item["path"] == f"/api/v1/sessions/{self.route_session_id}")


class RecordingSyntheticProver(bridge.SyntheticTransportProver):
    """显式合成 transport；记录证明事件以核对调用顺序。"""

    def __init__(self, events: list[str], policy: Any) -> None:
        super().__init__(policy=policy)
        self.events = events

    def prove(self, sock: Any, expected: dict[str, Any]) -> dict[str, Any]:
        self.events.append("transport_proof")
        return super().prove(sock, expected)


class UnavailableProver(bridge.ReceiverProver):
    """模拟当前通道无法证明实际连接接收方。"""


class BridgeHarness:
    """合成上游 + 进程内 Kimi 桥 HTTP 服务（strict + 显式合成 transport）。"""

    def __init__(self, root: Path, *, authorization: dict[str, Any] | None = None,
                 mode: str = "strict", account: str | None = "acct-r10",
                 session_id: str = "session-r10-target", workspace: str = "ws-r10",
                 synthetic: bool = True, prover: bridge.ReceiverProver | None = None,
                 listener: dict[str, Any] | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.token = "bridge-test-token"
        self.kimi_token = "kimi-test-token"
        self.events: list[str] = []
        self.upstream = SyntheticKimi(session_id=session_id, workspace=workspace,
                                      account=account, events=self.events)
        self.state_path = self.root / "state.json"
        self.state = bridge.BridgeState(self.state_path)
        self.authorization = DEFAULT_AUTHORIZATION if authorization is None else authorization
        self.config: dict[str, Any] = {
            "host": "kimi-desktop", "account": "acct-r10", "workspace": workspace,
            "session_id": session_id, "kimi_base_url": self.upstream.base_url,
            "host_version": "1.4.2", "server_version": "2.6.2",
            "binding_mode": mode, "authorization": self.authorization,
            "synthetic_transport": synthetic,
        }
        self.listener: dict[str, Any] = (
            {"pid": 4242, "name": "Kimi Code", "started": "2026-11-21T01:00:00Z",
             "address": "127.0.0.1"}
            if listener is None else dict(listener))
        self.client = bridge.KimiClient(
            self.upstream.base_url, self.kimi_token, session_id,
            prover=prover or RecordingSyntheticProver(
                self.events,
                policy=lambda: (self.config.get("synthetic_transport") is True
                                and os.environ.get(
                                    bridge.SYNTHETIC_TRANSPORT_ENV) == "1"),
            ))
        self.binding = bridge.Binding(self.config, self.client, self.state)
        self.binding._listener = self._observed_listener  # type: ignore[method-assign]
        fields = {"host": "kimi-desktop", "account": "acct-r10",
                  "workspace": workspace, "session_id": session_id,
                  "host_version": "1.4.2", "server_version": "2.6.2",
                  "settle_timeout": 5.0}
        harness = self

        class BridgeHandler(bridge.Handler):
            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: N802
                return

        BridgeHandler.config = fields
        BridgeHandler.token = self.token
        BridgeHandler.state = self.state
        BridgeHandler.client = self.client
        BridgeHandler.binding = self.binding
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), BridgeHandler)
        self.server.daemon_threads = True
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self._handler_class = BridgeHandler
        self._harness = harness

    def _observed_listener(self, port: int) -> dict[str, Any]:
        self.events.append("listener_inspection")
        return dict(self.listener)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.upstream.close()

    # ---- HTTP helpers -------------------------------------------------
    def call(self, method: str, path: str, payload: dict[str, Any] | None = None,
             token: str | None = None) -> tuple[int, dict[str, Any]]:
        if token is None:
            token = self.token
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base_url + path, data=data,
                                         method=method, headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=10) as response:
                raw = response.read().decode("utf-8")
                return response.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as error:
            raw = error.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {"raw": raw}
            return error.code, body

    def get_binding(self) -> tuple[int, dict[str, Any]]:
        return self.call("GET", "/binding")

    def recheck(self, payload: dict[str, Any] | None = None,
                token: str | None = None) -> tuple[int, dict[str, Any]]:
        if payload is None:
            payload = {"authorization": self.config.get("authorization") or {}}
        return self.call("POST", "/binding/recheck", payload, token=token)

    def deliver(self, delivery_id: str = "T-R10/kimi/a1") -> tuple[int, dict[str, Any]]:
        return self.call("POST", "/deliver", {
            "task_id": "T-R10", "attempt_no": 1, "dispatch_id": "T-R10/a1",
            "delivery_id": delivery_id, "kind": "dispatch", "host": "kimi-desktop",
            "session_id": self.config["session_id"], "account": self.config["account"],
            "workspace": self.config["workspace"], "task_title": "R10 合成绑定探针"})

    def stop(self) -> tuple[int, dict[str, Any]]:
        return self.call("POST", "/stop", {"task_id": "T-R10", "attempt_no": 1,
                                           "dispatch_id": "T-R10/a1"})

    def state_bytes(self) -> bytes | None:
        return self.state_path.read_bytes() if self.state_path.exists() else None

    def state_digest(self) -> str | None:
        raw = self.state_bytes()
        return sha256_bytes(raw) if raw is not None else None


def receiver_digest(receiver: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(
        json.dumps(receiver, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":")).encode("utf-8")).hexdigest()


class KimiBindingSafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._old_env: dict[str, str | None] = {
            "synthetic": os.environ.get(bridge.SYNTHETIC_TRANSPORT_ENV),
            "real": os.environ.get(bridge.REAL_DELIVERY_ENV),
        }
        os.environ[bridge.SYNTHETIC_TRANSPORT_ENV] = "1"
        os.environ.pop(bridge.REAL_DELIVERY_ENV, None)  # 真实开关不设置

    def tearDown(self) -> None:
        real = self._old_env["real"]
        if real is None:
            os.environ.pop(bridge.REAL_DELIVERY_ENV, None)
        else:
            os.environ[bridge.REAL_DELIVERY_ENV] = real
        synthetic = self._old_env["synthetic"]
        if synthetic is None:
            os.environ.pop(bridge.SYNTHETIC_TRANSPORT_ENV, None)
        else:
            os.environ[bridge.SYNTHETIC_TRANSPORT_ENV] = synthetic
        self._tmp.cleanup()

    def make(self, **kwargs: Any) -> BridgeHarness:
        harness = BridgeHarness(Path(tempfile.mkdtemp(dir=self.root)), **kwargs)
        self.addCleanup(harness.close)
        return harness

    @contextmanager
    def synthetic_env_off(self) -> Iterator[None]:
        os.environ.pop(bridge.SYNTHETIC_TRANSPORT_ENV, None)
        try:
            yield
        finally:
            os.environ[bridge.SYNTHETIC_TRANSPORT_ENV] = "1"

    # ---- 正例：绑定证据 + 只读字节稳定 + 合成可信 transport --------------
    def test_positive_readonly_binding_bytes_stable(self) -> None:
        harness = self.make()
        status, unbound = harness.get_binding()
        self.assertEqual(status, 200, unbound)
        self.assertEqual(unbound["status"], "valid", unbound)
        self.assertFalse(unbound["bound"])
        self.assertTrue(unbound["accountVerified"])
        self.assertFalse(unbound["written"])
        self.assertEqual(unbound["capability"], "SYNTHETIC")
        self.assertIsNone(harness.state_bytes())  # GET /binding 不写绑定文件
        call_order = unbound["evidence"]["callOrder"]
        self.assertEqual(call_order[0], "listener_inspection", call_order)
        self.assertLess(call_order.index("listener_inspection"),
                        call_order.index("host_readback"))
        self.assertLess(call_order.index("receiver_proof"),
                        call_order.index("host_readback"))
        self.assertIn("transport_proof", harness.events)
        self.assertEqual(unbound["evidence"]["transport"]["kind"], "synthetic")
        self.assertTrue(unbound["evidence"]["transport"]["authorized"])
        self.assertIsNotNone(unbound["evidence"]["transport"]["proof"])
        receiver = unbound["evidence"]["receiver"]
        self.assertEqual(receiver["pid"], 4242)
        self.assertEqual(receiver["port"], harness.upstream.port)
        self.assertEqual(unbound["evidence"]["receiverDigest"],
                         receiver_digest(receiver))

        status, rechecked = harness.recheck()
        self.assertEqual(status, 200, rechecked)
        self.assertEqual(rechecked["status"], "valid", rechecked)
        self.assertTrue(rechecked["written"])
        self.assertTrue(rechecked["bound"])
        record = rechecked["binding"]
        for key in ("baseUrl", "port", "pid", "started", "name", "session",
                    "workspace", "account", "checkedAt", "authorization",
                    "receiverDigest", "transport", "callOrder"):
            self.assertIn(key, record, key)
        self.assertEqual(record["baseUrl"], harness.upstream.base_url)
        self.assertEqual(record["port"], harness.upstream.port)
        self.assertEqual(record["pid"], 4242)
        self.assertEqual(record["name"], "Kimi Code")
        self.assertEqual(record["started"], "2026-11-21T01:00:00Z")
        self.assertEqual(record["session"], "session-r10-target")
        self.assertEqual(record["workspace"], "ws-r10")
        self.assertEqual(record["account"], "acct-r10")
        self.assertEqual(record["authorization"], harness.config["authorization"])
        self.assertEqual(record["receiverDigest"], receiver_digest(receiver))
        self.assertEqual(record["transport"]["kind"], "synthetic")
        before = rechecked["evidence"]["bindingFile"]["before"]
        after = rechecked["evidence"]["bindingFile"]["after"]
        self.assertFalse(before["exists"], before)
        self.assertTrue(after["exists"], after)
        actual = harness.state_bytes()
        self.assertIsNotNone(actual)
        self.assertEqual(after["sha256"], sha256_bytes(actual or b""))
        self.assertEqual(after["bytes"], len(actual or b""))

        baseline = harness.state_bytes()
        baseline_digest = harness.state_digest()
        self.assertIsNotNone(baseline)
        first = harness.get_binding()[1]
        second = harness.get_binding()[1]
        self.assertEqual(first["status"], "valid", first)
        self.assertTrue(first["bound"])
        self.assertEqual(second["status"], "valid", second)
        self.assertEqual(harness.state_bytes(), baseline)  # 文件字节完全不变
        for result in (first, second):
            self.assertEqual(result["evidence"]["bindingFile"]["before"]["sha256"],
                             baseline_digest)
            self.assertEqual(result["evidence"]["bindingFile"]["after"]["sha256"],
                             baseline_digest)
        self.assertEqual(harness.upstream.prompt_calls, 0)
        self.assertEqual(harness.upstream.abort_calls, 0)
        # 校验顺序：先核对监听，再证明凭据连接接收方，最后发带凭据读回。
        first_listener = harness.events.index("listener_inspection")
        first_proof = harness.events.index("transport_proof")
        first_host = next(index for index, event in enumerate(harness.events)
                          if event.startswith("host_request:"))
        self.assertLess(first_listener, first_proof)
        self.assertLess(first_proof, first_host)

    def test_delivery_after_authorized_binding_is_verified_first(self) -> None:
        harness = self.make()
        self.assertEqual(harness.recheck()[0], 200)
        harness.events.clear()
        status, delivered = harness.deliver()
        self.assertEqual(status, 200, delivered)
        self.assertEqual(delivered["state"], "delivered", delivered)
        self.assertEqual(delivered["native_prompt_id"], "p-r9-native-1")
        self.assertNotEqual(delivered["native_prompt_id"], "T-R10/kimi/a1")
        self.assertEqual(harness.upstream.prompt_calls, 1)
        call_order = delivered["callOrder"]
        self.assertEqual(call_order[0], "listener_inspection", call_order)
        self.assertIn("receiver_proof", call_order)
        self.assertLess(call_order.index("listener_inspection"),
                        call_order.index("host_message_readback"))
        first_listener = harness.events.index("listener_inspection")
        first_proof = harness.events.index("transport_proof")
        prompt_events = [index for index, event in enumerate(harness.events)
                         if event.startswith("host_request:POST")]
        self.assertLess(first_listener, first_proof)
        self.assertLess(first_proof, prompt_events[0])

    # ---- 负例 1：无监听 -------------------------------------------------
    def test_missing_listener_rejects_without_upstream_or_write(self) -> None:
        harness = self.make()
        self.assertEqual(harness.recheck()[0], 200)
        before = harness.state_bytes()
        harness.listener = {}
        requests_before = harness.upstream.request_count()
        harness.events.clear()

        status, result = harness.get_binding()
        self.assertEqual(status, 200)
        self.assertEqual(result["status"], "invalid", result)
        self.assertIn("listener_missing", result["reasons"])
        self.assertFalse(result["bound"])
        self.assertFalse(result["written"])
        self.assertEqual(result["capability"], "BLOCKED")
        self.assertEqual(harness.upstream.request_count(), requests_before)
        self.assertEqual(harness.events, ["listener_inspection"])  # 未验证上游 0 次
        self.assertEqual(harness.state_bytes(), before)

        self.assertEqual(harness.recheck()[0], 409)
        self.assertEqual(harness.upstream.request_count(), requests_before)
        self.assertEqual(harness.state_bytes(), before)
        self.assertEqual(harness.deliver()[0], 409)
        self.assertEqual(harness.stop()[0], 409)
        self.assertEqual(harness.upstream.prompt_calls, 0)
        self.assertEqual(harness.upstream.abort_calls, 0)
        self.assertEqual(harness.state_bytes(), before)  # 写绑定/投递/取消 0

    # ---- 负例 2：旧端口换主（进程名/PID/启动时间不符） ------------------
    def test_old_port_new_owner_rejects_old_binding(self) -> None:
        harness = self.make()
        self.assertEqual(harness.recheck()[0], 200)
        before = harness.state_bytes()
        harness.listener = {"pid": 5151, "name": "python",
                            "started": "2026-11-21T05:00:00Z",
                            "address": "127.0.0.1"}
        requests_before = harness.upstream.request_count()
        harness.events.clear()

        result = harness.get_binding()[1]
        self.assertEqual(result["status"], "invalid", result)
        self.assertIn("listener_owner_not_kimi", result["reasons"])
        self.assertFalse(result["bound"])
        self.assertEqual(result["capability"], "BLOCKED")
        self.assertEqual(harness.upstream.request_count(), requests_before)
        self.assertEqual(harness.events, ["listener_inspection"])
        self.assertEqual(harness.state_bytes(), before)

        self.assertEqual(harness.recheck()[0], 409)
        with mock.patch.dict(os.environ, {bridge.REAL_DELIVERY_ENV: "1"}):
            status_deliver, deliver_body = harness.deliver()
            status_stop, stop_body = harness.stop()
            self.assertIn(status_deliver, (403, 409), deliver_body)
            self.assertIn(status_stop, (403, 409), stop_body)
        self.assertEqual(harness.upstream.prompt_calls, 0)
        self.assertEqual(harness.upstream.abort_calls, 0)
        self.assertEqual(harness.state_bytes(), before)

    # ---- 负例 3：PID / 启动时间不符 ------------------------------------
    def test_pid_and_started_mismatch_reject_old_binding(self) -> None:
        harness = self.make()
        self.assertEqual(harness.recheck()[0], 200)
        before = harness.state_bytes()
        requests_before = harness.upstream.request_count()
        for listener in (
                {"pid": 5151, "name": "Kimi Code", "started": "2026-11-21T01:00:00Z"},
                {"pid": 4242, "name": "Kimi Code", "started": "2026-11-21T06:30:00Z"},
                {"pid": 5151, "name": "Kimi Code", "started": "2026-11-21T06:30:00Z"}):
            with self.subTest(listener=listener):
                harness.listener = dict(listener)
                harness.events.clear()
                result = harness.get_binding()[1]
                self.assertEqual(result["status"], "invalid", result)
                self.assertTrue({"listener_pid_changed", "listener_started_changed"}
                                & set(result["reasons"]), result["reasons"])
                self.assertIn("binding_identity_changed", result["reasons"])
                self.assertFalse(result["bound"])
                self.assertEqual(harness.upstream.request_count(), requests_before)
                self.assertEqual(harness.events, ["listener_inspection"])
                self.assertEqual(harness.state_bytes(), before)
                self.assertEqual(harness.deliver()[0], 409)
                self.assertEqual(harness.stop()[0], 409)
        self.assertEqual(harness.upstream.prompt_calls, 0)
        self.assertEqual(harness.upstream.abort_calls, 0)
        # 不做长缓存：恢复原监听后下一次核对即重新有效，无需 recheck。
        harness.listener = {"pid": 4242, "name": "Kimi Code",
                            "started": "2026-11-21T01:00:00Z"}
        self.assertEqual(harness.get_binding()[1]["status"], "valid")
        self.assertEqual(harness.state_bytes(), before)

    # ---- 负例 4：会话 / 工作区 / 账户不符 -------------------------------
    def test_session_workspace_account_mismatch_rejects_old_binding(self) -> None:
        cases = (("session_id", "session-other", "session_mismatch"),
                 ("workspace", "ws-other", "workspace_mismatch"),
                 ("account", "another-account", "account_mismatch"))
        for attribute, value, reason in cases:
            with self.subTest(attribute=attribute):
                harness = self.make()
                self.assertEqual(harness.recheck()[0], 200)
                before = harness.state_bytes()
                setattr(harness.upstream, attribute, value)
                harness.events.clear()

                result = harness.get_binding()[1]
                self.assertEqual(result["status"], "invalid", result)
                self.assertIn(reason, result["reasons"])
                self.assertFalse(result["bound"])
                self.assertEqual(result["capability"], "BLOCKED")
                # 可信读回本身发生（不同于前三类），但不得投递/取消。
                self.assertGreaterEqual(harness.upstream.session_reads(), 1)
                self.assertGreater(harness.upstream.authorized_requests(), 0)
                self.assertEqual(harness.state_bytes(), before)

                self.assertEqual(harness.recheck()[0], 409)
                self.assertEqual(harness.deliver()[0], 409)
                self.assertEqual(harness.stop()[0], 409)
                self.assertEqual(harness.upstream.prompt_calls, 0)
                self.assertEqual(harness.upstream.abort_calls, 0)
                self.assertEqual(harness.state_bytes(), before)

    # ---- 账户：可信读回，不用配置冒充 -----------------------------------
    def test_missing_host_account_is_blocked_not_config_masquerade(self) -> None:
        harness = self.make(account=None)
        status, result = harness.get_binding()
        self.assertEqual(status, 200)
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn("account_unverified", result["reasons"])
        self.assertFalse(result["accountVerified"])
        self.assertFalse(result["bound"])
        self.assertEqual(result["capability"], "BLOCKED")
        self.assertEqual(result["current"]["account"], "")  # 不用配置账户冒充
        self.assertEqual(harness.config["account"], "acct-r10")
        self.assertIsNone(harness.state_bytes())

        self.assertEqual(harness.recheck()[0], 409)
        self.assertIsNone(harness.state_bytes())
        self.assertEqual(harness.deliver()[0], 409)
        self.assertEqual(harness.stop()[0], 409)
        self.assertEqual(harness.upstream.prompt_calls, 0)
        self.assertEqual(harness.upstream.abort_calls, 0)
        self.assertIsNone(harness.state_bytes())

    # ---- GET 不写盘 / recheck 3/3 授权缺一不可 --------------------------
    def test_get_binding_is_read_only_and_recheck_requires_authorization(self) -> None:
        harness = self.make()
        self.assertIsNone(harness.state_bytes())
        for _ in range(2):
            status, result = harness.get_binding()
            self.assertEqual(status, 200)
            self.assertEqual(result["status"], "valid", result)
            self.assertFalse(result["written"])
            self.assertIsNone(harness.state_bytes())  # GET /binding 不写盘
        status, _ = harness.call("GET", "/binding?recheck=1")
        self.assertEqual(status, 200)
        self.assertIsNone(harness.state_bytes())  # 旧 ?recheck=1 也不再写盘
        self.assertEqual(harness.call("GET", "/binding", token="")[0], 401)
        self.assertIsNone(harness.state_bytes())

        # 3/3 授权：Bearer / config authorization / 请求体 authorization 各缺一项 -> 拒绝且 0 写盘。
        for missing in ("bearer", "config", "body"):
            with self.subTest(missing=missing):
                if missing == "config":
                    target = self.make(authorization={})
                else:
                    target = harness
                body = {"authorization": target.config.get("authorization") or {}}
                token = "" if missing == "bearer" else target.token
                if missing == "body":
                    body = {}
                before = target.state_bytes()
                status, rejected = target.recheck(body, token=token)
                self.assertIn(status, (401, 403), (missing, rejected))
                self.assertEqual(target.state_bytes(), before,
                                 f"missing {missing} 必须 0 写盘")
        # 请求体 authorization 不匹配同样拒绝且 0 写盘。
        before = harness.state_bytes()
        self.assertEqual(harness.recheck({"authorization": {"source": "forged"}})[0], 403)
        self.assertEqual(harness.state_bytes(), before)
        self.assertIsNone(harness.state_bytes())

        # 带 token + config authorization + 请求体 authorization 才建立绑定并写盘。
        status, written = harness.recheck()
        self.assertEqual(status, 200, written)
        self.assertTrue(written["written"])
        baseline = harness.state_bytes()
        self.assertIsNotNone(baseline)

        # 已有绑定后，各缺一项仍 0 写盘。
        for missing in ("bearer", "body"):
            with self.subTest(after_binding=missing):
                body = {"authorization": harness.config["authorization"]}
                token = harness.token
                if missing == "bearer":
                    token = ""
                if missing == "body":
                    body = {}
                self.assertIn(harness.recheck(body, token=token)[0], (401, 403))
                self.assertEqual(harness.state_bytes(), baseline)
        no_authorization = self.make(authorization={})
        status, rejected = no_authorization.recheck()
        self.assertEqual(status, 403, rejected)
        self.assertEqual(rejected.get("error"), "authorization_required")
        self.assertIsNone(no_authorization.state_bytes())

    def test_legacy_or_incomplete_binding_requires_explicit_recheck(self) -> None:
        harness = self.make()
        harness.state.data["binding"] = {
            "host": "kimi-desktop", "session_id": "session-r10-target",
            "baseUrl": harness.upstream.base_url, "port": harness.upstream.port,
            "pid": 4242, "started": "2026-11-21T01:00:00Z", "name": "Kimi Code",
            "workspace": "ws-r10", "account": "acct-r10"}
        harness.state.save()
        before = harness.state_bytes()
        requests_before = harness.upstream.request_count()
        result = harness.get_binding()[1]
        self.assertEqual(result["status"], "invalid", result)
        self.assertIn("binding_incomplete_requires_recheck", result["reasons"])
        self.assertFalse(result["bound"])
        self.assertEqual(harness.upstream.request_count(), requests_before)
        self.assertEqual(harness.state_bytes(), before)

        self.assertEqual(harness.recheck()[0], 200)
        record = harness.state.data["binding"]
        self.assertIn("session", record)
        self.assertNotIn("session_id", record)
        self.assertTrue(harness.get_binding()[1]["bound"])

    # ---- 验证与使用之间变化：再次核对，不投递/取消 ------------------------
    def test_reverification_after_change_blocks_delivery_and_abort(self) -> None:
        harness = self.make()
        self.assertEqual(harness.recheck()[0], 200)
        self.assertEqual(harness.get_binding()[1]["status"], "valid")
        before = harness.state_bytes()
        harness.listener = {"pid": 7777, "name": "python",
                            "started": "2026-11-21T09:00:00Z"}
        status, rejected = harness.deliver()
        self.assertEqual(status, 409, rejected)
        self.assertEqual(harness.upstream.prompt_calls, 0)
        status, rejected = harness.stop()
        self.assertEqual(status, 409, rejected)
        self.assertEqual(harness.upstream.abort_calls, 0)
        self.assertEqual(harness.state_bytes(), before)
        # 对端恢复后再次投递成功，仍按原绑定核对。
        harness.listener = {"pid": 4242, "name": "Kimi Code",
                            "started": "2026-11-21T01:00:00Z"}
        status, delivered = harness.deliver()
        self.assertEqual(status, 200, delivered)
        self.assertEqual(delivered["state"], "delivered", delivered)
        self.assertEqual(harness.upstream.prompt_calls, 1)

    # ---- 合成 transport 必须显式授权，不能只靠 binding_mode 开关 ---------
    def test_synthetic_transport_requires_explicit_switch(self) -> None:
        harness = self.make()
        with self.synthetic_env_off():
            requests_before = harness.upstream.request_count()
            harness.events.clear()
            status, rejected = harness.get_binding()
            self.assertEqual(status, 403, rejected)
            self.assertEqual(rejected.get("error"), "synthetic_transport_not_authorized")
            self.assertEqual(rejected.get("capability"), "BLOCKED")
            self.assertEqual(harness.upstream.request_count(), requests_before)
            self.assertEqual(harness.events, [])  # 任何凭据调用之前 403
            self.assertIsNone(harness.state_bytes())
            status, rejected = harness.deliver()
            self.assertEqual(status, 403, rejected)
            self.assertEqual(harness.upstream.prompt_calls, 0)
            self.assertIsNone(harness.state_bytes())
        # 开关恢复后同一个桥才允许合成路径。
        self.assertEqual(harness.get_binding()[0], 200)

    def test_non_strict_config_without_synthetic_transport_is_refused(self) -> None:
        # 进程内 defense-in-depth：非 strict + 未声明/未授权合成 transport -> 403，0 凭据。
        harness = self.make(mode="off", synthetic=False)
        requests_before = harness.upstream.request_count()
        status, rejected = harness.deliver()
        self.assertEqual(status, 403, rejected)
        self.assertIn(rejected.get("error"),
                      ("synthetic_transport_not_declared",
                       "synthetic_transport_not_authorized",
                       "non_strict_binding_requires_synthetic_transport"))
        self.assertEqual(harness.upstream.request_count(), requests_before)
        self.assertEqual(harness.upstream.prompt_calls, 0)
        self.assertIsNone(harness.state_bytes())
        status, rejected = harness.get_binding()
        self.assertEqual(status, 403, rejected)
        # 启动策略：off 且无显式合成 transport -> 拒绝启动。
        with self.assertRaises(bridge.ConfigError) as caught:
            bridge.validate_runtime_config({"binding_mode": "off"})
        self.assertEqual(caught.exception.reason,
                         "non_strict_binding_requires_synthetic_transport")

    # ---- 接收方无法证明：BLOCKED 且 0 凭据请求 ---------------------------
    def test_unverifiable_receiver_is_blocked_before_any_credential(self) -> None:
        harness = self.make(prover=UnavailableProver())
        requests_before = harness.upstream.request_count()
        harness.events.clear()
        status, result = harness.get_binding()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["status"], "blocked", result)
        self.assertIn("connection_receiver_unverified", result["reasons"])
        self.assertEqual(result["capability"], "BLOCKED")
        self.assertFalse(result["bound"])
        self.assertEqual(harness.upstream.request_count(), requests_before)
        self.assertEqual(harness.upstream.authorized_requests(), 0)
        self.assertEqual(harness.events, ["listener_inspection"])

        self.assertEqual(harness.recheck()[0], 409)
        status_deliver, deliver_body = harness.deliver()
        status_stop, stop_body = harness.stop()
        self.assertIn(status_deliver, (403, 409), deliver_body)
        self.assertIn(status_stop, (403, 409), stop_body)
        self.assertEqual(harness.upstream.authorized_requests(), 0)
        self.assertEqual(harness.upstream.prompt_calls, 0)
        self.assertEqual(harness.upstream.abort_calls, 0)
        self.assertIsNone(harness.state_bytes())

    # ---- 缺省配置一律 strict（main 使用的同一策略） ----------------------
    def test_default_binding_mode_is_strict(self) -> None:
        self.assertEqual(bridge.resolve_binding_mode({}), "strict")
        self.assertEqual(bridge.resolve_binding_mode({"binding_mode": ""}), "strict")
        self.assertEqual(bridge.resolve_binding_mode({"binding_mode": None}), "strict")
        policy = bridge.validate_runtime_config({})
        self.assertEqual(policy["mode"], "strict")
        self.assertFalse(policy["synthetic_transport"])
        # strict 绝不允许合成 transport 降级真实客户端。
        with self.assertRaises(bridge.ConfigError):
            bridge.validate_runtime_config(
                {"synthetic_transport": True},
                {bridge.SYNTHETIC_TRANSPORT_ENV: "1"})
        with self.assertRaises(bridge.ConfigError):
            bridge.validate_runtime_config({"synthetic_transport": True},
                                           {})
        # Binding 直接构造同样缺省 strict。
        harness = self.make()
        self.assertEqual(harness.binding.mode, "strict")


if __name__ == "__main__":
    unittest.main(verbosity=2)
