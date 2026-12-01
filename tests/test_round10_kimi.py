"""R10 P0 Kimi 桥返修回归：跨进程登记、损坏账本、原生身份、停写逐轮独立评估。

全部在临时目录、显式合成 transport（config + 环境开关）下运行；真实投递开关
TRISESSION_ALLOW_REAL_DELIVERY 不设置，不访问真实 Kimi，不读取生产 token。
"""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import urlparse

IMPL = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "kimi_host_bridge_r10_delivery", IMPL / "bridges" / "kimi_host_bridge.py")
bridge = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(bridge)

SESSION_ID = "session-r10-kimi"
WORKSPACE = "ws-r10"
ACCOUNT = "acct-r10"
OLD_STOP_TIME = "2026-11-20T00:00:00.000+00:00"
DEFAULT_AUTHORIZATION = {"source": "test explicit authorization",
                         "scope": "named original session only"}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def default_session_data(**overrides: Any) -> dict[str, Any]:
    data = {"id": SESSION_ID, "workspace_id": WORKSPACE, "account": ACCOUNT,
            "title": "你是谁", "busy": False, "main_turn_active": False,
            "queue": [], "expectedSubtaskIds": [], "subtasks": [],
            "pendingWrites": 0}
    data.update(overrides)
    return data


def stop_round(**overrides: Any) -> dict[str, Any]:
    data = default_session_data(
        expectedSubtaskIds=["s1", "s2"],
        subtasks=[{"id": "s1", "state": "stopped", "stoppedAt": OLD_STOP_TIME},
                  {"id": "s2", "state": "stopped", "stoppedAt": OLD_STOP_TIME}],
        pendingWrites=0, attempt=1)
    data.update(overrides)
    return data


class ScriptedKimi:
    """合成 Kimi 上游：可脚本化 session 读回、原生 prompt/message 身份。"""

    def __init__(self, *, session_id: str = SESSION_ID, workspace: str = WORKSPACE,
                 account: str | None = ACCOUNT) -> None:
        self.route_session_id = session_id
        self.session_id = session_id
        self.workspace = workspace
        self.account = account
        self.session_script: list[dict[str, Any] | None] = []
        self.session_calls = 0
        self.default_session = default_session_data(id=session_id, workspace_id=workspace,
                                                   account=account)
        self.prompt_response: dict[str, Any] | None = {
            "prompt_id": "p-native-1", "user_message_id": "m-1", "status": "running"}
        self.prompt_calls = 0
        self.abort_calls = 0
        self.prompt_delay = 0.0
        self.prompt_completed_at: float | None = None
        self.message_data: dict[str, Any] | None = {
            "id": "m-1", "session_id": session_id, "prompt_ids": ["p-native-1"]}
        self.message_overrides: dict[str, dict[str, Any]] = {}
        self.prompts_data: dict[str, Any] = {"active": [], "queued": []}
        self.abort_response: dict[str, Any] = {"aborted": True}
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()
        self.state_probe_path: Path | None = None
        self.registration_probe: dict[str, Any] | None = None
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

            def _record(self, method: str) -> str:
                path = self.path.split("?")[0]
                with owner.lock:
                    owner.requests.append(
                        {"method": method, "path": path,
                         "authorized": bool(self.headers.get("Authorization"))})
                return path

            def do_GET(self) -> None:  # noqa: N802
                path = self._record("GET")
                prefix = f"/api/v1/sessions/{owner.route_session_id}"
                if path == prefix:
                    with owner.lock:
                        owner.session_calls += 1
                        if owner.session_script:
                            item = (owner.session_script.pop(0)
                                    if len(owner.session_script) > 1
                                    else owner.session_script[0])
                            item = dict(item) if isinstance(item, dict) else None
                        else:
                            item = dict(owner.default_session)
                    if item is None:
                        self._send(500, {"code": 50001, "msg": "scripted session failure"})
                        return
                    self._send(200, {"code": 0, "data": dict(item)})
                    return
                if path == f"{prefix}/prompts":
                    self._send(200, {"code": 0, "data": dict(owner.prompts_data)})
                    return
                if path.startswith(f"{prefix}/messages/"):
                    message_id = path.rsplit("/", 1)[-1]
                    payload = owner.message_overrides.get(message_id, owner.message_data)
                    if payload is None:
                        self._send(404, {"code": 40401})
                        return
                    data = dict(payload)
                    data.setdefault("id", message_id)
                    self._send(200, {"code": 0, "data": data})
                    return
                self._send(404, {"code": 40401})

            def do_POST(self) -> None:  # noqa: N802
                path = self._record("POST")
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
                        probe_path = owner.state_probe_path
                    if probe_path is not None:
                        probe: dict[str, Any] = {"present": False, "state": ""}
                        try:
                            ledger = json.loads(probe_path.read_text(encoding="utf-8"))
                            record = (ledger.get("deliveries") or {}).get(
                                str(body.get("prompt_id") or ""))
                            if isinstance(record, dict):
                                probe = {"present": True,
                                         "state": str(record.get("state") or "")}
                        except (OSError, ValueError):
                            probe = {"present": False, "state": "unreadable"}
                        owner.registration_probe = probe
                    if owner.prompt_delay:
                        time.sleep(owner.prompt_delay)
                    response = owner.prompt_response
                    if response is None:
                        self._send(500, {"code": 50002, "msg": "scripted prompt failure"})
                        return
                    with owner.lock:
                        owner.prompt_completed_at = time.monotonic()
                    self._send(200, {"code": 0, "data": dict(response)})
                    return
                if path.startswith(f"{prefix}/prompts/") and path.endswith(":abort"):
                    with owner.lock:
                        owner.abort_calls += 1
                    self._send(200, {"code": 0, "data": dict(owner.abort_response)})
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

    def authorized_requests(self) -> int:
        with self.lock:
            return sum(1 for item in self.requests if item["authorized"])

    def request_count(self) -> int:
        with self.lock:
            return len(self.requests)


class BridgeHarness:
    """进程内 Kimi 桥 + 合成上游；默认 binding_mode=off（显式合成 transport）。"""

    def __init__(self, root: Path, *, mode: str = "off", synthetic: bool = True,
                 session_id: str = SESSION_ID, workspace: str = WORKSPACE,
                 account: str | None = ACCOUNT,
                 authorization: dict[str, Any] | None = DEFAULT_AUTHORIZATION,
                 prover: bridge.ReceiverProver | None = None,
                 listener: dict[str, Any] | None = None,
                 state_path: Path | None = None,
                 settle_timeout: float = 10.0,
                 upstream: ScriptedKimi | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.token = "bridge-test-token"
        self.kimi_token = "kimi-test-token"
        self.session_id = session_id
        self.workspace = workspace
        self.upstream = upstream or ScriptedKimi(
            session_id=session_id, workspace=workspace, account=account)
        self.state_path = Path(state_path) if state_path is not None else self.root / "state.json"
        self.state = bridge.BridgeState(self.state_path)
        self.config: dict[str, Any] = {
            "host": "kimi-desktop", "account": ACCOUNT, "workspace": workspace,
            "session_id": session_id, "kimi_base_url": self.upstream.base_url,
            "host_version": "1.4.2", "server_version": "2.6.2",
            "binding_mode": mode, "authorization": authorization or {},
            "synthetic_transport": synthetic,
        }
        if prover is None:
            prover = bridge.SyntheticTransportProver(
                policy=lambda: (self.config.get("synthetic_transport") is True
                                and os.environ.get(
                                    bridge.SYNTHETIC_TRANSPORT_ENV) == "1"))
        self.client = bridge.KimiClient(self.upstream.base_url, self.kimi_token,
                                        session_id, prover=prover)
        self.binding = bridge.Binding(self.config, self.client, self.state)
        if listener is not None:
            self.binding._listener = lambda port: dict(listener)  # type: ignore[method-assign]
        fields = {"host": "kimi-desktop", "account": ACCOUNT,
                  "workspace": workspace, "session_id": session_id,
                  "host_version": "1.4.2", "server_version": "2.6.2",
                  "settle_timeout": settle_timeout}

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

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.upstream.close()

    # ---- HTTP ---------------------------------------------------------
    def call(self, method: str, path: str, payload: dict[str, Any] | None = None,
             timeout: float = 30.0) -> tuple[int, dict[str, Any]]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Authorization": f"Bearer {self.token}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = urlrequest.Request(self.base_url + path, data=data,
                                     method=method, headers=headers)
        opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8")
                return response.status, json.loads(raw) if raw else {}
        except urlerror.HTTPError as error:
            raw = error.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw else {}
            except ValueError:
                body = {"raw": raw}
            return error.code, body

    def deliver(self, envelope: dict[str, Any] | None = None,
                timeout: float = 30.0) -> tuple[int, dict[str, Any]]:
        return self.call("POST", "/deliver",
                         envelope if envelope is not None else envelope_for(self),
                         timeout=timeout)

    def receipt(self, delivery_id: str) -> tuple[int, dict[str, Any]]:
        return self.call("GET", f"/receipt/{delivery_id}")

    def stop(self, *, task_id: str = "T-R10-K", attempt: str = "1",
             dispatch_id: str = "T-R10-K/a1") -> tuple[int, dict[str, Any]]:
        return self.call("POST", "/stop", {"task_id": task_id, "attempt_no": attempt,
                                           "dispatch_id": dispatch_id})


def envelope_for(harness: BridgeHarness, *, delivery_id: str = "T-R10-K/kimi/a1",
                 task_id: str = "T-R10-K", attempt: str = "1",
                 dispatch_id: str = "T-R10-K/a1", **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "task_id": task_id, "attempt_no": attempt, "dispatch_id": dispatch_id,
        "delivery_id": delivery_id, "kind": "dispatch", "host": "kimi-desktop",
        "session_id": harness.session_id, "account": ACCOUNT,
        "workspace": harness.workspace, "task_title": "R10 合成投递",
        "body": "合成正文"}
    payload.update(overrides)
    return payload


class KimiTestBase(unittest.TestCase):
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
        for key, value in (("real", self._old_env["real"]),
                           ("synthetic", self._old_env["synthetic"])):
            env_key = (bridge.REAL_DELIVERY_ENV if key == "real"
                       else bridge.SYNTHETIC_TRANSPORT_ENV)
            if value is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = value
        self._tmp.cleanup()

    def make_harness(self, **kwargs: Any) -> BridgeHarness:
        root = kwargs.pop("root", Path(tempfile.mkdtemp(dir=self.root)))
        harness = BridgeHarness(root, **kwargs)
        self.addCleanup(harness.close)
        return harness


# ---------------------------------------------------------------------------
# 1) 登记账本：首次缺失 vs 损坏、原子写、并发
# ---------------------------------------------------------------------------

class LedgerRegistryTest(KimiTestBase):
    def test_first_absent_ledger_is_distinct_from_corrupt(self) -> None:
        harness = self.make_harness()
        self.assertTrue(harness.state.readable)
        self.assertEqual(harness.state.status, bridge.BridgeState.STATUS_FRESH)
        self.assertIsNone(harness.state_path.read_bytes() if harness.state_path.exists()
                          else None)
        corrupt_cases = {
            "empty": b"",
            "garbage": b"{broken",
            "not_object": b"[]",
            "deliveries_not_object": b'{"deliveries": []}',
            "record_not_object": b'{"deliveries": {"X": 1}}',
            "invalid_utf8": b"\xff\xfe\x00",
        }
        for label, raw in corrupt_cases.items():
            with self.subTest(case=label):
                path = Path(tempfile.mkdtemp(dir=self.root)) / "state.json"
                path.write_bytes(raw)
                state = bridge.BridgeState(path)
                self.assertFalse(state.readable, label)
                self.assertEqual(state.status, bridge.BridgeState.STATUS_UNREADABLE)
                self.assertEqual(path.read_bytes(), raw)  # 不覆盖损坏账本
                result = state.begin("D-CORRUPT", {"delivery_id": "D-CORRUPT",
                                                   "state": "pending"})
                self.assertEqual(result["status"], "failed", result)
                self.assertEqual(result["error"], "state_registry_unreadable")
                self.assertEqual(path.read_bytes(), raw)  # 未以空账本落盘

    def test_corrupt_ledger_send_returns_not_sent_without_upstream(self) -> None:
        for label, raw in (("truncated", b""), ("garbage", b"{not-json")):
            with self.subTest(case=label):
                root = Path(tempfile.mkdtemp(dir=self.root))
                state_path = root / "state.json"
                state_path.write_bytes(raw)
                harness = self.make_harness(root=root)
                status, result = harness.deliver()
                self.assertEqual(status, 503, (label, result))
                self.assertEqual(result.get("error"), "state_registry_unreadable")
                self.assertEqual(result.get("state"), "not_sent")
                self.assertEqual(result.get("deliveryStatus"), "unknown")
                self.assertEqual(harness.upstream.prompt_calls, 0)
                self.assertEqual(state_path.read_bytes(), raw)

    def test_registration_is_durable_before_upstream_call(self) -> None:
        harness = self.make_harness()
        harness.upstream.state_probe_path = harness.state_path
        harness.upstream.prompt_delay = 0.05
        status, result = harness.deliver()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], "delivered", result)
        probe = harness.upstream.registration_probe
        self.assertIsNotNone(probe)
        self.assertTrue(probe["present"], probe)  # 宿主调用前 pending 已可靠落盘
        self.assertEqual(probe["state"], "pending", probe)
        ledger = json.loads(harness.state_path.read_text(encoding="utf-8"))
        self.assertEqual(ledger["deliveries"]["T-R10-K/kimi/a1"]["state"], "delivered")

    def test_atomic_write_leaves_no_temporary_files(self) -> None:
        harness = self.make_harness()
        self.assertEqual(harness.deliver()[0], 200)
        leftovers = [item.name for item in harness.state_path.parent.iterdir()
                     if item.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_thread_concurrency_same_id_only_one_upstream_call(self) -> None:
        harness = self.make_harness()
        harness.upstream.prompt_delay = 0.35
        envelope = envelope_for(harness)
        results: list[tuple[int, dict[str, Any]]] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def send() -> None:
            try:
                outcome = harness.deliver(dict(envelope))
                with lock:
                    results.append(outcome)
            except BaseException as error:  # pragma: no cover - 线程异常兜底
                with lock:
                    errors.append(error)

        threads = [threading.Thread(target=send) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        self.assertEqual(harness.upstream.prompt_calls, 1)
        for status, body in results:
            self.assertEqual(status, 200, body)
            self.assertEqual(body["state"], "delivered", body)
            self.assertNotIn(body.get("error"), ("delivery_conflict",))
        ledger = json.loads(harness.state_path.read_text(encoding="utf-8"))
        self.assertEqual(len(ledger["deliveries"]), 1)
        self.assertEqual(ledger["deliveries"]["T-R10-K/kimi/a1"]["state"], "delivered")

    def test_registration_failure_notifies_waiters_not_sent(self) -> None:
        harness = self.make_harness()
        failure = bridge.StateRegistryError("state_registry_write_failed", "synthetic fsync error")
        envelope = envelope_for(harness)
        results: list[tuple[int, dict[str, Any]]] = []
        lock = threading.Lock()

        def send() -> None:
            outcome = harness.deliver(dict(envelope))
            with lock:
                results.append(outcome)

        with mock.patch.object(harness.state, "_atomic_write_locked", side_effect=failure):
            threads = [threading.Thread(target=send) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)
        self.assertEqual(len(results), 2)
        for status, body in results:
            self.assertEqual(status, 503, body)
            self.assertEqual(body.get("error"), "state_registry_write_failed")
            self.assertEqual(body.get("state"), "not_sent")
            self.assertNotEqual(body.get("state"), "delivered")  # 假重复成功 0
        self.assertEqual(harness.upstream.prompt_calls, 0)
        self.assertEqual(harness.upstream.request_count(), 0)  # 上游 0
        self.assertFalse(harness.state_path.exists())
        # 等待者被明确通知首次登记失败，而不是拿到假 duplicate 成功。
        waiter = harness.state.wait_settled("T-R10-K/kimi/a1", 0.2)
        self.assertEqual(waiter.get("status"), "registration_failed", waiter)
        self.assertIn("state_registry_write_failed", str(waiter.get("error")))
        # 登记失败后同一进程不得以空账本重试，仍返回 not_sent，上游依旧 0。
        status, again = harness.deliver(dict(envelope))
        self.assertEqual(status, 503, again)
        self.assertEqual(again.get("state"), "not_sent")
        self.assertEqual(harness.upstream.prompt_calls, 0)
        self.assertFalse(harness.state_path.exists())

    def test_accepted_then_truncated_or_unreadable_ledger_restart_no_resend(self) -> None:
        for label, mutate in (("truncated", lambda raw: b""),
                              ("unreadable", lambda raw: raw[: max(1, len(raw) // 3)])):
            with self.subTest(case=label):
                root = Path(tempfile.mkdtemp(dir=self.root))
                state_path = root / "state.json"
                first = self.make_harness(root=root)
                first.upstream.prompt_delay = 0.0
                self.assertEqual(first.deliver()[0], 200)
                self.assertEqual(first.state.status, bridge.BridgeState.STATUS_OK)
                raw = state_path.read_bytes()
                state_path.write_bytes(mutate(raw))
                second = self.make_harness(root=root,
                                           state_path=state_path)
                status, result = second.deliver()
                self.assertEqual(status, 503, result)
                self.assertEqual(result.get("error"), "state_registry_unreadable")
                self.assertEqual(result.get("state"), "not_sent")
                self.assertEqual(result.get("deliveryStatus"), "unknown")
                self.assertEqual(second.upstream.prompt_calls, 0)  # 新增上游调用 0
                for _ in range(2):
                    status, again = second.deliver()
                    self.assertEqual(status, 503, again)
                    self.assertEqual(second.upstream.prompt_calls, 0)  # 不自动补发
                self.assertEqual(second.receipt("T-R10-K/kimi/a1")[0], 503)

    def test_changed_content_or_target_is_not_redelivered(self) -> None:
        harness = self.make_harness()
        envelope = envelope_for(harness)
        self.assertEqual(harness.deliver(dict(envelope))[0], 200)
        self.assertEqual(harness.upstream.prompt_calls, 1)
        changed = dict(envelope, body="被篡改的正文", task_title="另一个任务")
        status, result = harness.deliver(changed)
        self.assertEqual(status, 409, result)
        self.assertEqual(result.get("error"), "delivery_conflict")
        self.assertEqual(harness.upstream.prompt_calls, 1)  # 新投递 0
        other_target = dict(envelope, account="acct-other")
        status, result = harness.deliver(other_target)
        self.assertEqual(status, 403, result)
        self.assertEqual(result.get("error"), "target_mismatch")
        self.assertEqual(harness.upstream.prompt_calls, 1)


# ---------------------------------------------------------------------------
# 2) 跨进程共享登记：同 ID 合计上游 <= 1
# ---------------------------------------------------------------------------

CROSS_PROCESS_DRIVER = r'''
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

bridge_path, state_path, counter_path, barrier_path = sys.argv[1:5]
spec = importlib.util.spec_from_file_location("bridge_driver", bridge_path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
state = module.BridgeState(Path(state_path))
deadline = time.monotonic() + 20
while not Path(barrier_path).exists():
    if time.monotonic() > deadline:
        print(json.dumps({"error": "barrier_timeout"}))
        raise SystemExit(1)
    time.sleep(0.005)
result = state.begin("D-CROSS", {"delivery_id": "D-CROSS", "state": "pending",
                                 "task_id": "T-CROSS", "attempt_no": "1"})
out = {"pid": os.getpid(), "status": result.get("status"),
       "error": result.get("error", "")}
if result.get("status") == "created":
    with open(counter_path, "a", encoding="utf-8") as handle:
        handle.write("upstream\n")
        handle.flush()
        os.fsync(handle.fileno())
    time.sleep(0.4)
    state.put("D-CROSS", {"delivery_id": "D-CROSS", "state": "delivered",
                          "task_id": "T-CROSS", "attempt_no": "1"})
elif result.get("status") == "existing":
    outcome = state.wait_settled("D-CROSS", 10.0)
    out["settled"] = outcome.get("status")
    out["record_state"] = (outcome.get("record") or {}).get("state")
print(json.dumps(out))
'''


class CrossProcessRegistryTest(KimiTestBase):
    def test_two_processes_share_ledger_single_registration(self) -> None:
        root = Path(tempfile.mkdtemp(dir=self.root))
        state_path = root / "shared-state.json"
        counter_path = root / "upstream-calls.txt"
        barrier_path = root / "barrier"
        driver = root / "driver.py"
        driver.write_text(CROSS_PROCESS_DRIVER, encoding="utf-8")
        command = [sys.executable, str(driver), str(IMPL / "bridges" / "kimi_host_bridge.py"),
                   str(state_path), str(counter_path), str(barrier_path)]
        env = dict(os.environ)
        env[bridge.SYNTHETIC_TRANSPORT_ENV] = "1"
        processes = [subprocess.Popen(command, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True,
                                      encoding="utf-8", errors="replace", env=env)
                     for _ in range(2)]
        try:
            time.sleep(0.3)
            barrier_path.write_text("go", encoding="utf-8")
            outputs = []
            for process in processes:
                stdout, stderr = process.communicate(timeout=40)
                self.assertEqual(process.returncode, 0, stderr)
                outputs.append(json.loads(stdout.strip().splitlines()[-1]))
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                if process.stdout:
                    process.stdout.close()
                if process.stderr:
                    process.stderr.close()
        statuses = sorted(item["status"] for item in outputs)
        self.assertEqual(statuses, ["created", "existing"], outputs)
        self.assertEqual(len(counter_path.read_text(encoding="utf-8").splitlines()), 1)
        waiter = next(item for item in outputs if item["status"] == "existing")
        self.assertEqual(waiter.get("settled"), "settled", waiter)
        self.assertEqual(waiter.get("record_state"), "delivered", waiter)
        ledger = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(list(ledger["deliveries"]), ["D-CROSS"])

    def test_two_bridge_processes_share_state_and_upstream_once(self) -> None:
        upstream = ScriptedKimi()
        self.addCleanup(upstream.close)
        upstream.prompt_delay = 0.8
        root = Path(tempfile.mkdtemp(dir=self.root))
        state_path = root / "shared-state.json"
        bridge_token = "bridge-token-cross"
        kimi_token = "kimi-token-cross"
        bridge_file = root / "bridge.token"
        bridge_file.write_text(bridge_token, encoding="utf-8")
        kimi_file = root / "kimi.token"
        kimi_file.write_text(kimi_token, encoding="utf-8")
        env = dict(os.environ)
        env.pop(bridge.REAL_DELIVERY_ENV, None)
        env[bridge.SYNTHETIC_TRANSPORT_ENV] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        servers: list[subprocess.Popen] = []
        ports: list[int] = []
        for index in range(2):
            port = free_port()
            config = {"host": "kimi-desktop", "account": ACCOUNT,
                      "workspace": WORKSPACE, "session_id": SESSION_ID,
                      "host_version": "1.4.2", "server_version": "2.6.2",
                      "kimi_base_url": upstream.base_url,
                      "bridge_token_file": str(bridge_file),
                      "kimi_token_file": str(kimi_file),
                      "state_file": str(state_path), "port": port,
                      "binding_mode": "off", "synthetic_transport": True,
                      "settle_timeout": 20.0,
                      "authorization": {"source": "cross-process test"}}
            config_path = root / f"config-{index}.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            process = subprocess.Popen(
                [sys.executable, str(IMPL / "bridges" / "kimi_host_bridge.py"),
                 "--config", str(config_path)],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", env=env)
            servers.append(process)
            ports.append(port)
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                try:
                    with urlrequest.urlopen(
                            urlrequest.Request(
                                f"http://127.0.0.1:{port}/health",
                                headers={"Authorization": f"Bearer {bridge_token}"}),
                            timeout=20) as response:
                        if response.status == 200:
                            break
                except Exception:
                    time.sleep(0.05)
            else:  # pragma: no cover - 启动超时
                self.fail(f"bridge {index} did not start: {process.poll()}")
        try:
            envelope = {"task_id": "T-X", "attempt_no": 1, "dispatch_id": "T-X/a1",
                        "delivery_id": "T-X/kimi/a1", "kind": "dispatch",
                        "host": "kimi-desktop", "session_id": SESSION_ID,
                        "account": ACCOUNT, "workspace": WORKSPACE,
                        "task_title": "跨进程同 ID"}
            results: list[tuple[float, int, dict[str, Any]]] = []
            lock = threading.Lock()

            def send(port: int) -> None:
                body = json.dumps(envelope).encode("utf-8")
                request = urlrequest.Request(
                    f"http://127.0.0.1:{port}/deliver", data=body, method="POST",
                    headers={"Authorization": f"Bearer {bridge_token}",
                             "Content-Type": "application/json"})
                with urlrequest.urlopen(request, timeout=60) as response:
                    payload = json.loads(response.read())
                with lock:
                    results.append((time.monotonic(), response.status, payload))

            first = threading.Thread(target=send, args=(ports[0],))
            first.start()
            time.sleep(0.15)
            second = threading.Thread(target=send, args=(ports[1],))
            second.start()
            first.join(timeout=40)
            second.join(timeout=40)
            self.assertEqual(len(results), 2, results)
            for _, status, payload in results:
                self.assertEqual(status, 200, payload)
                self.assertEqual(payload["state"], "delivered", payload)
                self.assertEqual(payload["native_prompt_id"], "p-native-1")
            self.assertEqual(upstream.prompt_calls, 1)  # 合计上游 <= 1
            completed_at = upstream.prompt_completed_at
            self.assertIsNotNone(completed_at)
            # 等待者只能在首次调用落定之后确认 delivered（不得返回假 duplicate）。
            latest = max(item[0] for item in results)
            self.assertGreaterEqual(latest, completed_at or 0.0)  # type: ignore[operator]
            ledger = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(ledger["deliveries"]), 1)
            self.assertEqual(ledger["deliveries"]["T-X/kimi/a1"]["state"], "delivered")
        finally:
            for process in servers:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                if process.stderr:
                    process.stderr.close()


# ---------------------------------------------------------------------------
# 3) 原生身份：不得用本地 delivery_id 冒充，无法唯一归属保持 unknown/queued
# ---------------------------------------------------------------------------

class NativeIdentityTest(KimiTestBase):
    def _deliver_with(self, **upstream_setup: Any) -> tuple[int, dict[str, Any], BridgeHarness]:
        harness = self.make_harness()
        upstream = harness.upstream
        for key, value in upstream_setup.items():
            setattr(upstream, key, value)
        status, result = harness.deliver()
        return status, result, harness

    def test_delivered_requires_native_prompt_and_unique_message_attribution(self) -> None:
        status, result, harness = self._deliver_with()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], "delivered", result)
        self.assertEqual(result["native_prompt_id"], "p-native-1")
        self.assertNotEqual(result["native_prompt_id"], "T-R10-K/kimi/a1")
        self.assertEqual(harness.upstream.prompt_calls, 1)

    def test_message_prompt_mismatch_is_unknown_and_not_resent(self) -> None:
        cases = {
            "other_prompt": {"message_data": {"id": "m-1", "session_id": SESSION_ID,
                                              "prompt_ids": ["p-other"]}},
            "merged_prompts": {"message_data": {"id": "m-1", "session_id": SESSION_ID,
                                                "prompt_ids": ["p-native-1", "p-other"]}},
            "missing_prompt_ids": {"message_data": {"id": "m-1", "session_id": SESSION_ID}},
            "empty_prompt_ids": {"message_data": {"id": "m-1", "session_id": SESSION_ID,
                                                  "prompt_ids": []}},
            "session_mismatch": {"message_data": {"id": "m-1",
                                                  "session_id": "session-other",
                                                  "prompt_ids": ["p-native-1"]}},
            "message_identity_mismatch": {"message_overrides": {
                "m-1": {"id": "m-other", "session_id": SESSION_ID,
                        "prompt_ids": ["p-native-1"]}}},
        }
        for label, setup in cases.items():
            with self.subTest(case=label):
                status, result, harness = self._deliver_with(**setup)
                self.assertEqual(status, 200, (label, result))
                self.assertEqual(result["state"], "unknown", (label, result))
                self.assertNotEqual(result["state"], "delivered")
                self.assertNotIn(result.get("state"), ("submitted",))
                self.assertNotEqual(result["native_prompt_id"], "T-R10-K/kimi/a1")
                self.assertEqual(harness.upstream.prompt_calls, 1)
                status, replay = harness.deliver()
                self.assertEqual(status, 200, replay)
                self.assertEqual(replay["state"], "unknown", replay)
                self.assertEqual(harness.upstream.prompt_calls, 1)  # 不重发
                self.assertEqual(harness.receipt("T-R10-K/kimi/a1")[1]["state"],
                                 "unknown")

    def test_local_delivery_id_is_never_used_as_native_prompt_id(self) -> None:
        envelope = None
        harness = self.make_harness()
        envelope = envelope_for(harness)
        harness.upstream.prompt_response = {
            "prompt_id": envelope["delivery_id"], "user_message_id": "m-1",
            "status": "running"}
        status, result = harness.deliver()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], "unknown", result)
        self.assertEqual(result["native_prompt_id"], "")
        ledger = json.loads(harness.state_path.read_text(encoding="utf-8"))
        record = ledger["deliveries"][envelope["delivery_id"]]
        self.assertEqual(record["native_prompt_id"], "")
        self.assertNotEqual(record["prompt_id"], envelope["delivery_id"])
        # 停止也必须拒绝用本地 delivery_id 冒充的原生取消。
        status, stopped = harness.stop(task_id="T-R10-K", attempt="1",
                                       dispatch_id="T-R10-K/a1")
        self.assertEqual(status, 409, stopped)
        self.assertEqual(stopped["state"], "unconfirmed")
        self.assertEqual(harness.upstream.abort_calls, 0)

    def test_missing_native_prompt_id_is_unknown(self) -> None:
        harness = self.make_harness()
        harness.upstream.prompt_response = {"user_message_id": "m-1",
                                            "status": "running"}
        status, result = harness.deliver()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], "unknown", result)
        self.assertEqual(result["native_prompt_id"], "")
        self.assertEqual(harness.upstream.abort_calls, 0)
        status, stopped = harness.stop()
        self.assertEqual(status, 409, stopped)
        self.assertEqual(harness.upstream.abort_calls, 0)

    def test_accepted_only_is_unknown_not_submitted(self) -> None:
        harness = self.make_harness()
        harness.upstream.prompt_response = {"prompt_id": "p-native-1",
                                            "status": "accepted"}
        status, result = harness.deliver()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], "unknown", result)
        self.assertNotEqual(result["state"], "submitted")
        self.assertNotEqual(result["state"], "delivered")

    def test_queued_only_is_queued(self) -> None:
        harness = self.make_harness()
        harness.upstream.prompt_response = {"prompt_id": "p-native-1",
                                            "status": "queued"}
        status, result = harness.deliver()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], "queued", result)
        self.assertNotEqual(result["state"], "delivered")

    def test_submitted_status_is_unknown_not_submitted(self) -> None:
        harness = self.make_harness()
        harness.upstream.prompt_response = {"prompt_id": "p-native-1",
                                            "status": "submitted"}
        status, result = harness.deliver()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], "unknown", result)
        self.assertNotEqual(result["state"], "submitted")

    def test_queued_from_prompts_listing(self) -> None:
        harness = self.make_harness()
        harness.upstream.prompt_response = {"prompt_id": "p-native-1",
                                            "status": "running"}
        harness.upstream.prompts_data = {
            "active": [], "queued": [{"prompt_id": "p-native-1", "status": "queued"}]}
        status, result = harness.deliver()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], "queued", result)

    def test_prompts_listing_message_identity_can_confirm_delivery(self) -> None:
        harness = self.make_harness()
        harness.upstream.prompt_response = {"prompt_id": "p-native-1",
                                            "status": "running"}
        harness.upstream.prompts_data = {
            "active": [], "queued": [{"prompt_id": "p-native-1",
                                      "user_message_id": "m-1"}]}
        replace = os.replace
        denied = [False]

        def replace_after_transient_lock(source, destination):
            if Path(destination) == harness.state_path and harness.upstream.prompt_calls and not denied[0]:
                denied[0] = True
                error = PermissionError("transient sharing violation")
                error.winerror = 32
                raise error
            return replace(source, destination)

        with mock.patch.object(bridge.os, "replace", side_effect=replace_after_transient_lock):
            status, result = harness.deliver()
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], "delivered", result)
        self.assertTrue(denied[0])
        self.assertEqual(harness.upstream.prompt_calls, 1)


# ---------------------------------------------------------------------------
# 4) 停写：每轮独立评估、逐项终态、读回晚于最后停写、失败即 unconfirmed
# ---------------------------------------------------------------------------

class StopConfirmationTest(KimiTestBase):
    def _prepare(self, rounds: list[dict[str, Any] | None]) -> BridgeHarness:
        harness = self.make_harness()
        harness.upstream.session_script = list(rounds)
        status, delivered = harness.deliver()
        self.assertEqual(status, 200, delivered)
        self.assertEqual(delivered["state"], "delivered", delivered)
        harness.upstream.session_script = list(rounds)
        return harness

    def _stop(self, harness: BridgeHarness) -> tuple[int, dict[str, Any]]:
        with mock.patch.object(bridge, "STOP_MAX_ROUNDS", 5), \
                mock.patch.object(bridge, "STOP_POLL_INTERVAL", 0.0):
            return harness.stop()

    def test_complete_stop_with_two_subtasks_is_confirmed(self) -> None:
        harness = self._prepare([stop_round()])
        status, stopped = self._stop(harness)
        self.assertEqual(status, 200, stopped)
        self.assertEqual(stopped["state"], "confirmed", stopped)
        self.assertTrue(stopped["evidence"]["readbackLaterThanLastSubtaskStop"])
        last = stopped["evidence"]["lastRound"]
        self.assertEqual(last["evidence"]["childIds"], ["s1", "s2"])
        self.assertEqual(last["evidence"]["childStates"], ["stopped", "stopped"])
        self.assertEqual(last["evidence"]["queueLength"], 0)
        self.assertEqual(last["evidence"]["pendingWrites"], 0)
        self.assertEqual(harness.upstream.abort_calls, 1)

    def test_children_ok_must_be_recomputed_each_round(self) -> None:
        # 第 1 轮子任务全终态但队列非空；第 2 轮起子任务运行/待写非零。
        # 旧实现会跨轮保留 children_ok 而在第 2 轮误报 confirmed。
        first = stop_round(queue=[{"prompt_id": "p-late"}])
        bad = stop_round(queue=[],
                         subtasks=[{"id": "s1", "state": "running"},
                                   {"id": "s2", "state": "stopped",
                                    "stoppedAt": OLD_STOP_TIME}],
                         pendingWrites=2)
        harness = self._prepare([first, bad, bad, bad, bad])
        status, stopped = self._stop(harness)
        self.assertEqual(status, 200, stopped)
        self.assertEqual(stopped["state"], "unconfirmed", stopped)
        rounds = stopped["evidence"]["rounds"]
        self.assertGreaterEqual(len(rounds), 2, rounds)
        self.assertIn("queue_not_empty", rounds[0]["reasons"])
        self.assertIn("subtask_not_terminal", rounds[1]["reasons"])
        self.assertIn("pending_writes_nonzero", rounds[1]["reasons"])
        self.assertFalse(any(item["ok"] for item in rounds))

    def test_main_turn_fields_missing_or_active_is_unconfirmed(self) -> None:
        cases: dict[str, tuple[dict[str, Any], str]] = {
            "missing_busy": ({k: v for k, v in stop_round().items() if k != "busy"},
                             "main_turn_field_missing"),
            "missing_main": ({k: v for k, v in stop_round().items()
                              if k != "main_turn_active"}, "main_turn_field_missing"),
            "busy_true": (stop_round(busy=True), "main_turn_not_stopped"),
            "main_true": (stop_round(main_turn_active=True),
                          "main_turn_active_not_stopped"),
        }
        for label, (data, reason) in cases.items():
            with self.subTest(case=label):
                harness = self._prepare([data])
                status, stopped = self._stop(harness)
                self.assertEqual(status, 200, stopped)
                self.assertEqual(stopped["state"], "unconfirmed", stopped)
                self.assertIn(reason, stopped["evidence"]["lastRound"]["reasons"])

    def test_queue_not_empty_is_unconfirmed(self) -> None:
        harness = self._prepare([stop_round(queue=[{"prompt_id": "p-queued"}])])
        status, stopped = self._stop(harness)
        self.assertEqual(status, 200, stopped)
        self.assertEqual(stopped["state"], "unconfirmed", stopped)
        self.assertIn("queue_not_empty", stopped["evidence"]["lastRound"]["reasons"])

    def test_running_or_unknown_child_is_unconfirmed(self) -> None:
        for label, state in (("running", "running"), ("unknown", "mystery")):
            with self.subTest(case=label):
                harness = self._prepare([stop_round(
                    subtasks=[{"id": "s1", "state": state,
                               "stoppedAt": OLD_STOP_TIME},
                              {"id": "s2", "state": "stopped",
                               "stoppedAt": OLD_STOP_TIME}])])
                status, stopped = self._stop(harness)
                self.assertEqual(status, 200, stopped)
                self.assertEqual(stopped["state"], "unconfirmed", stopped)
                self.assertIn("subtask_not_terminal",
                              stopped["evidence"]["lastRound"]["reasons"])

    def test_wrong_attempt_is_unconfirmed(self) -> None:
        harness = self._prepare([stop_round(attempt=2)])
        status, stopped = self._stop(harness)
        self.assertEqual(status, 200, stopped)
        self.assertEqual(stopped["state"], "unconfirmed", stopped)
        self.assertIn("attempt_mismatch", stopped["evidence"]["lastRound"]["reasons"])

    def test_missing_subtask_or_empty_expected_is_unconfirmed(self) -> None:
        cases = {
            "missing_subtask": (stop_round(
                subtasks=[{"id": "s1", "state": "stopped",
                           "stoppedAt": OLD_STOP_TIME}]), "subtask_set_mismatch"),
            "extra_subtask": (stop_round(
                subtasks=[{"id": "s1", "state": "stopped",
                           "stoppedAt": OLD_STOP_TIME},
                          {"id": "s2", "state": "stopped",
                           "stoppedAt": OLD_STOP_TIME},
                          {"id": "s3", "state": "stopped",
                           "stoppedAt": OLD_STOP_TIME}]), "subtask_set_mismatch"),
            "empty_expected": (stop_round(expectedSubtaskIds=[], subtasks=[]),
                               "expected_subtasks_missing_or_empty"),
        }
        for label, (data, reason) in cases.items():
            with self.subTest(case=label):
                harness = self._prepare([data])
                status, stopped = self._stop(harness)
                self.assertEqual(status, 200, stopped)
                self.assertEqual(stopped["state"], "unconfirmed", stopped)
                self.assertIn(reason, stopped["evidence"]["lastRound"]["reasons"])

    def test_pending_writes_must_be_integer_zero(self) -> None:
        for label, value in (("nonzero", 2), ("string", "0"), ("bool", True),
                             ("missing", None)):
            with self.subTest(case=label):
                data = stop_round()
                if value is None:
                    data.pop("pendingWrites", None)
                else:
                    data["pendingWrites"] = value
                harness = self._prepare([data])
                status, stopped = self._stop(harness)
                self.assertEqual(status, 200, stopped)
                self.assertEqual(stopped["state"], "unconfirmed", stopped)
                reasons = stopped["evidence"]["lastRound"]["reasons"]
                self.assertTrue({"pending_writes_not_integer",
                                 "pending_writes_nonzero"} & set(reasons), reasons)

    def test_readback_before_last_subtask_stop_is_unconfirmed(self) -> None:
        future_stop = (time.time() + 60)
        future_iso = bridge.datetime.fromtimestamp(
            future_stop, tz=bridge.timezone.utc).isoformat(timespec="milliseconds")
        harness = self._prepare([stop_round(
            subtasks=[{"id": "s1", "state": "stopped", "stoppedAt": future_iso},
                      {"id": "s2", "state": "stopped", "stoppedAt": OLD_STOP_TIME}])])
        status, stopped = self._stop(harness)
        self.assertEqual(status, 200, stopped)
        self.assertEqual(stopped["state"], "unconfirmed", stopped)
        self.assertIn("readback_before_last_subtask_stop",
                      stopped["evidence"]["lastRound"]["reasons"])
        self.assertFalse(stopped["evidence"]["readbackLaterThanLastSubtaskStop"])

    def test_missing_or_inconsistent_stop_timestamp_is_unconfirmed(self) -> None:
        cases = {
            "missing": (stop_round(
                subtasks=[{"id": "s1", "state": "stopped"},
                          {"id": "s2", "state": "stopped",
                           "stoppedAt": OLD_STOP_TIME}]),
                "subtask_stop_write_missing"),
            "naive_mixed": (stop_round(
                subtasks=[{"id": "s1", "state": "stopped",
                           "stoppedAt": "2026-11-20T00:00:00"},
                          {"id": "s2", "state": "stopped",
                           "stoppedAt": OLD_STOP_TIME}]),
                "stop_timezone_inconsistent"),
        }
        for label, (data, reason) in cases.items():
            with self.subTest(case=label):
                harness = self._prepare([data])
                status, stopped = self._stop(harness)
                self.assertEqual(status, 200, stopped)
                self.assertEqual(stopped["state"], "unconfirmed", stopped)
                self.assertIn(reason, stopped["evidence"]["lastRound"]["reasons"])

    def test_unavailable_session_readback_is_unconfirmed(self) -> None:
        harness = self._prepare([None])
        status, stopped = self._stop(harness)
        self.assertEqual(status, 200, stopped)
        self.assertEqual(stopped["state"], "unconfirmed", stopped)
        self.assertEqual(stopped["evidence"]["lastRound"]["reasons"],
                         ["session_readback_unavailable"])

    def test_abort_not_confirmed_is_unconfirmed(self) -> None:
        harness = self.make_harness()
        harness.upstream.session_script = [stop_round()]
        self.assertEqual(harness.deliver()[0], 200)
        harness.upstream.abort_response = {"aborted": False}
        status, stopped = self._stop(harness)
        self.assertEqual(status, 200, stopped)
        self.assertEqual(stopped["state"], "unconfirmed", stopped)
        self.assertEqual(harness.upstream.abort_calls, 1)

    def test_stop_without_candidate_never_aborts(self) -> None:
        harness = self.make_harness()
        status, stopped = harness.stop()
        self.assertEqual(status, 404, stopped)
        self.assertEqual(stopped["state"], "unconfirmed")
        self.assertEqual(harness.upstream.abort_calls, 0)

    def test_stop_after_native_identity_unknown_never_aborts(self) -> None:
        harness = self.make_harness()
        harness.upstream.prompt_response = {"user_message_id": "m-1",
                                            "status": "running"}
        harness.upstream.session_script = [stop_round()]
        self.assertEqual(harness.deliver()[1]["state"], "unknown")
        status, stopped = self._stop(harness)
        self.assertEqual(status, 409, stopped)
        self.assertEqual(stopped["state"], "unconfirmed")
        self.assertEqual(harness.upstream.abort_calls, 0)

    def test_later_attempt_supersedes_old_stop(self) -> None:
        harness = self.make_harness()
        harness.upstream.session_script = [stop_round()]
        self.assertEqual(harness.deliver()[0], 200)
        self.assertEqual(harness.deliver(envelope_for(
            harness, delivery_id="T-R10-K/kimi/a2", attempt="2",
            dispatch_id="T-R10-K/a2"))[0], 200)
        status, stopped = harness.stop(attempt="1", dispatch_id="T-R10-K/a1")
        self.assertEqual(status, 409, stopped)
        self.assertEqual(stopped["state"], "unconfirmed")
        self.assertEqual(harness.upstream.abort_calls, 0)


# ---------------------------------------------------------------------------
# 5) 接收方证明：真实能力边界（BLOCKED / Windows TCP 表）
# ---------------------------------------------------------------------------

class ReceiverProofBoundaryTest(KimiTestBase):
    def test_unavailable_receiver_capability_blocks_before_credentials(self) -> None:
        harness = self.make_harness(
            mode="strict", synthetic=False,
            prover=bridge.WindowsTcpReceiverProver(),
            listener={"pid": 4242, "name": "Kimi Code",
                      "started": "2026-11-21T01:00:00Z", "address": "127.0.0.1"})
        requests_before = harness.upstream.request_count()
        with mock.patch.object(bridge, "_windows_netstat_rows",
                               return_value=(None, "netstat_unavailable")):
            status, binding = harness.call("GET", "/binding")
            self.assertEqual(status, 200, binding)
            self.assertEqual(binding["status"], "blocked", binding)
            self.assertIn("connection_receiver_unverified", binding["reasons"])
            self.assertEqual(binding["capability"], "BLOCKED")
            self.assertFalse(binding["bound"])
            self.assertEqual(harness.upstream.request_count(), requests_before)
            self.assertEqual(harness.upstream.authorized_requests(), 0)  # 凭据请求 0
            status, recheck = harness.call("POST", "/binding/recheck",
                                           {"authorization": DEFAULT_AUTHORIZATION})
            self.assertEqual(status, 409, recheck)
            with mock.patch.dict(os.environ, {bridge.REAL_DELIVERY_ENV: "1"}):
                status, delivered = harness.deliver()
            self.assertEqual(status, 409, delivered)
            self.assertEqual(delivered.get("capability"), "BLOCKED")
            self.assertEqual(harness.upstream.prompt_calls, 0)
            self.assertIsNone(harness.state_path.read_bytes()
                              if harness.state_path.exists() else None)

    @unittest.skipUnless(os.name == "nt", "需要真实 TCP 表比对接收方 PID")
    def test_receiver_pid_mismatch_blocks_before_any_credential_bytes(self) -> None:
        harness = self.make_harness(
            mode="strict", synthetic=False,
            prover=bridge.WindowsTcpReceiverProver(),
            listener={"pid": os.getpid() + 12345, "name": "Kimi Code",
                      "started": "2026-11-21T01:00:00Z", "address": "127.0.0.1"})
        requests_before = harness.upstream.request_count()
        status, binding = harness.call("GET", "/binding")
        self.assertEqual(status, 200, binding)
        self.assertEqual(binding["status"], "blocked", binding)
        self.assertIn("connection_receiver_unverified", binding["reasons"])
        self.assertEqual(binding["capability"], "BLOCKED")
        self.assertFalse(binding["bound"])
        # 实际连接接收方 PID 与监听身份不符：凭据字节一个都没发。
        self.assertEqual(harness.upstream.request_count(), requests_before)
        self.assertEqual(harness.upstream.authorized_requests(), 0)
        proof = binding["evidence"]["transport"]["proof"]
        self.assertIsNotNone(proof)
        self.assertFalse(proof.get("ok"), proof)
        self.assertEqual(proof.get("reason"), "connection_receiver_pid_mismatch")
        self.assertEqual(harness.call("POST", "/binding/recheck",
                                      {"authorization": DEFAULT_AUTHORIZATION})[0], 409)
        self.assertEqual(harness.upstream.prompt_calls, 0)
        self.assertIsNone(harness.state_path.read_bytes()
                          if harness.state_path.exists() else None)

    def test_netstat_parser_finds_server_side_owner(self) -> None:
        lines = [
            "  TCP    127.0.0.1:53282        0.0.0.0:0              LISTENING       111",
            "  TCP    127.0.0.1:53282        127.0.0.1:50001        ESTABLISHED     222",
            "  TCP    127.0.0.1:50001        127.0.0.1:53282        ESTABLISHED     333",
        ]
        pid, candidates = bridge.parse_netstat_receiver_pid(lines, 53282, 50001)
        self.assertEqual((pid, candidates), (222, 1))
        self.assertEqual(bridge.parse_netstat_receiver_pid(lines, 53282, 1), (0, 0))

    @unittest.skipUnless(os.name == "nt", "Windows TCP 表证明只在 Windows 上可测")
    def test_windows_tcp_table_proves_actual_connection_receiver(self) -> None:
        upstream = ScriptedKimi()
        self.addCleanup(upstream.close)
        prover = bridge.WindowsTcpReceiverProver()
        capability = prover.capability()
        self.assertTrue(capability.get("ok"), capability)
        sock = socket.create_connection(("127.0.0.1", upstream.port), timeout=5)
        try:
            expected = {"pid": os.getpid(), "port": upstream.port,
                        "baseUrl": upstream.base_url}
            proof = prover.prove(sock, expected)
            self.assertTrue(proof.get("ok"), proof)
            self.assertEqual(proof.get("pid"), os.getpid())
            self.assertEqual(proof.get("kind"), "windows_tcp_table")
            wrong = prover.prove(sock, {**expected, "pid": os.getpid() + 1})
            self.assertFalse(wrong.get("ok"), wrong)
            self.assertEqual(wrong.get("reason"), "connection_receiver_pid_mismatch")
        finally:
            sock.close()

    @unittest.skipUnless(os.name == "nt", "Windows TCP 表证明只在 Windows 上可测")
    def test_strict_binding_uses_connection_level_receiver_proof(self) -> None:
        harness = self.make_harness(
            mode="strict", synthetic=False,
            prover=bridge.WindowsTcpReceiverProver(),
            listener={"pid": os.getpid(), "name": "Kimi Code",
                      "started": "2026-11-21T01:00:00Z", "address": "127.0.0.1"})
        status, binding = harness.call("GET", "/binding")
        self.assertEqual(status, 200, binding)
        self.assertEqual(binding["status"], "valid", binding)
        self.assertEqual(binding["capability"], "VERIFIED", binding)
        proof = binding["evidence"]["transport"]["proof"]
        self.assertIsNotNone(proof)
        self.assertTrue(proof.get("ok"), proof)
        self.assertEqual(proof.get("pid"), os.getpid())
        self.assertGreater(harness.upstream.authorized_requests(), 0)
        self.assertTrue(binding["evidence"]["callOrder"].index("listener_inspection")
                        < binding["evidence"]["callOrder"].index("receiver_proof"))
        recheck = harness.call("POST", "/binding/recheck",
                               {"authorization": DEFAULT_AUTHORIZATION})
        self.assertEqual(recheck[0], 200, recheck[1])
        self.assertTrue(recheck[1]["written"])
        baseline = harness.state_path.read_bytes()
        self.assertEqual(harness.call("GET", "/binding")[0], 200)
        self.assertEqual(harness.state_path.read_bytes(), baseline)
        # 真实投递开关未设置：真实能力仍 BLOCKED，绝不发 prompt。
        status, delivered = harness.deliver()
        self.assertEqual(status, 403, delivered)
        self.assertEqual(harness.upstream.prompt_calls, 0)


# ---------------------------------------------------------------------------
# 6) 启动策略：缺省 strict，非 strict 只能显式合成 transport
# ---------------------------------------------------------------------------

class StartupPolicyTest(KimiTestBase):
    def _config(self, root: Path, upstream: ScriptedKimi, **overrides: Any) -> dict[str, Any]:
        bridge_file = root / "bridge.token"
        bridge_file.write_text("bridge-token-startup", encoding="utf-8")
        kimi_file = root / "kimi.token"
        kimi_file.write_text("kimi-token-startup", encoding="utf-8")
        config: dict[str, Any] = {
            "host": "kimi-desktop", "account": ACCOUNT, "workspace": WORKSPACE,
            "session_id": SESSION_ID, "host_version": "1.4.2",
            "server_version": "2.6.2", "kimi_base_url": upstream.base_url,
            "bridge_token_file": str(bridge_file),
            "kimi_token_file": str(kimi_file),
            "state_file": str(root / "state.json"), "port": free_port(),
            "authorization": {"source": "startup test"},
        }
        config.update(overrides)
        return config

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env.pop(bridge.REAL_DELIVERY_ENV, None)
        env.pop(bridge.SYNTHETIC_TRANSPORT_ENV, None)
        env["PYTHONIOENCODING"] = "utf-8"
        return env

    def _write(self, root: Path, config: dict[str, Any]) -> Path:
        path = root / "config.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        return path

    def _run_exit(self, config_path: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(IMPL / "bridges" / "kimi_host_bridge.py"),
             "--config", str(config_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=30)

    def _start_ready(self, config_path: Path, env: dict[str, str]) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            [sys.executable, str(IMPL / "bridges" / "kimi_host_bridge.py"),
             "--config", str(config_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", env=env)
        self.addCleanup(self._terminate, process)
        port = json.loads(config_path.read_text(encoding="utf-8"))["port"]
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if process.poll() is not None:
                _, stderr = process.communicate()
                self.fail(f"bridge exited early: {stderr}")
            try:
                with urlrequest.urlopen(
                        urlrequest.Request(
                            f"http://127.0.0.1:{port}/health",
                            headers={"Authorization": "Bearer bridge-token-startup"}),
                        timeout=20) as response:
                    if response.status in (200, 409):
                        return process
            except urlerror.HTTPError as error:
                if error.code in (200, 409):
                    return process
                time.sleep(0.05)
            except Exception:
                time.sleep(0.05)
        self.fail("bridge did not start in time")

    @staticmethod
    def _terminate(process: subprocess.Popen[str]) -> None:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
        if process.stdout:
            process.stdout.close()
        if process.stderr:
            process.stderr.close()

    def test_default_binding_mode_is_strict_at_startup(self) -> None:
        upstream = ScriptedKimi()
        self.addCleanup(upstream.close)
        root = Path(tempfile.mkdtemp(dir=self.root))
        config = self._config(root, upstream)  # 省略 binding_mode
        config_path = self._write(root, config)
        env = self._env()
        process = self._start_ready(config_path, env)
        stdout = process.stdout.readline() if process.stdout else ""
        self.assertIn("mode=strict", stdout, stdout)
        self.assertNotIn("mode=off", stdout)
        # strict 下没有可信绑定：health 必须 409，而不是被当成合成桥放行。
        status, body = self._health(config["port"])
        self.assertEqual(status, 409, body)
        self.assertEqual(body.get("error"), "binding_invalid")

    def _health(self, port: int) -> tuple[int, dict[str, Any]]:
        try:
            with urlrequest.urlopen(
                    urlrequest.Request(
                        f"http://127.0.0.1:{port}/health",
                        headers={"Authorization": "Bearer bridge-token-startup"}),
                    timeout=15) as response:
                return response.status, json.loads(response.read())
        except urlerror.HTTPError as error:
            raw = error.read().decode("utf-8", errors="replace")
            return error.code, json.loads(raw) if raw else {}

    def test_non_strict_without_explicit_synthetic_transport_refuses_start(self) -> None:
        upstream = ScriptedKimi()
        self.addCleanup(upstream.close)
        root = Path(tempfile.mkdtemp(dir=self.root))
        config = self._config(root, upstream, binding_mode="off")
        config_path = self._write(root, config)
        completed = self._run_exit(config_path, self._env())
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertIn("non_strict_binding_requires_synthetic_transport",
                      completed.stderr)
        self.assertEqual(upstream.request_count(), 0)

    def test_synthetic_transport_config_requires_environment_switch(self) -> None:
        upstream = ScriptedKimi()
        self.addCleanup(upstream.close)
        root = Path(tempfile.mkdtemp(dir=self.root))
        config = self._config(root, upstream, binding_mode="off",
                              synthetic_transport=True)
        config_path = self._write(root, config)
        completed = self._run_exit(config_path, self._env())
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertIn("synthetic_transport_not_authorized", completed.stderr)
        self.assertEqual(upstream.request_count(), 0)

    def test_legacy_synthetic_binding_switch_alone_does_not_authorize(self) -> None:
        upstream = ScriptedKimi()
        self.addCleanup(upstream.close)
        root = Path(tempfile.mkdtemp(dir=self.root))
        config = self._config(root, upstream, binding_mode="off")
        config_path = self._write(root, config)
        env = self._env()
        env["TRISESSION_ALLOW_SYNTHETIC_BINDING"] = "1"
        completed = self._run_exit(config_path, env)
        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertIn("non_strict_binding_requires_synthetic_transport",
                      completed.stderr)

    def test_explicit_synthetic_transport_startup_health_is_synthetic(self) -> None:
        upstream = ScriptedKimi()
        self.addCleanup(upstream.close)
        root = Path(tempfile.mkdtemp(dir=self.root))
        config = self._config(root, upstream, binding_mode="off",
                              synthetic_transport=True)
        config_path = self._write(root, config)
        env = self._env()
        env[bridge.SYNTHETIC_TRANSPORT_ENV] = "1"
        process = self._start_ready(config_path, env)
        stdout = process.stdout.readline() if process.stdout else ""
        self.assertIn("mode=off", stdout, stdout)
        self.assertIn("transport=synthetic", stdout, stdout)
        status, body = self._health(config["port"])
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("capability"), "SYNTHETIC", body)
        self.assertEqual(upstream.prompt_calls, 0)

    def test_corrupt_ledger_refuses_startup_with_explicit_reason(self) -> None:
        upstream = ScriptedKimi()
        self.addCleanup(upstream.close)
        root = Path(tempfile.mkdtemp(dir=self.root))
        state_path = root / "state.json"
        state_path.write_bytes(b"{broken-ledger")
        config = self._config(root, upstream, binding_mode="off",
                              synthetic_transport=True)
        config_path = self._write(root, config)
        env = self._env()
        env[bridge.SYNTHETIC_TRANSPORT_ENV] = "1"
        completed = self._run_exit(config_path, env)
        self.assertEqual(completed.returncode, 3, completed.stderr)
        self.assertIn("state_registry_unreadable", completed.stderr)
        self.assertEqual(state_path.read_bytes(), b"{broken-ledger")
        self.assertEqual(upstream.request_count(), 0)




class R10AuditHardeningTest(KimiTestBase):
    """返修审查新增：严格模式不得降级、账本整体遗失、锁失败、停写尝试字段。"""

    def test_strict_mode_rejects_synthetic_transport_downgrade(self) -> None:
        with self.assertRaises(bridge.ConfigError):
            bridge.validate_runtime_config(
                {"binding_mode": "strict", "synthetic_transport": True},
                {bridge.SYNTHETIC_TRANSPORT_ENV: "1"})

    def test_initialized_ledger_loss_is_not_treated_as_first_start(self) -> None:
        root = Path(tempfile.mkdtemp(dir=self.root))
        path = root / "state.json"
        state = bridge.BridgeState(path)
        self.assertEqual(state.begin("D-LOST", {"delivery_id": "D-LOST",
                                                "state": "pending"})["status"], "created")
        state.put("D-LOST", {"delivery_id": "D-LOST", "state": "delivered"})
        self.assertTrue(path.exists())
        path.unlink()
        rebooted = bridge.BridgeState(path)
        self.assertEqual(rebooted.status, bridge.BridgeState.STATUS_UNREADABLE)
        result = rebooted.begin("D-LOST", {"delivery_id": "D-LOST",
                                           "state": "pending"})
        self.assertEqual(result["status"], "failed", result)
        self.assertIn("state_registry_unreadable", result["error"])

    def test_lock_open_failure_returns_failed_not_remote_disconnect(self) -> None:
        root = Path(tempfile.mkdtemp(dir=self.root))
        path = root / "state.json"
        lock_dir = path.with_name(path.name + bridge.STATE_FILENAME_SUFFIX)
        lock_dir.mkdir()
        state = bridge.BridgeState(path)
        result = state.begin("D-LOCK", {"delivery_id": "D-LOCK",
                                        "state": "pending"})
        self.assertEqual(result["status"], "failed", result)

    def test_stop_attempt_field_missing_and_conflicting_child_are_unconfirmed(self) -> None:
        missing = stop_round()
        missing.pop("attempt", None)
        evaluated = bridge.evaluate_stop_readback(
            missing, "1", "2026-11-22T01:00:10Z", "2026-11-22T01:00:11Z")
        self.assertFalse(evaluated["ok"])
        self.assertIn("attempt_field_missing", evaluated["reasons"])
        conflict = stop_round(subtasks=[
            {"id": "s1", "state": "stopped", "stoppedAt": OLD_STOP_TIME,
             "attempt": 1, "attempt_id": 999},
            {"id": "s2", "state": "stopped", "stoppedAt": OLD_STOP_TIME,
             "attempt": 1}])
        evaluated = bridge.evaluate_stop_readback(
            conflict, "1", "2026-11-22T01:00:10Z", "2026-11-22T01:00:11Z")
        self.assertFalse(evaluated["ok"])
        self.assertIn("subtask_attempt_mismatch", evaluated["reasons"])

    def test_message_without_session_is_unknown_not_delivered(self) -> None:
        harness = self.make_harness()
        harness.upstream.message_overrides["m-1"] = {
            "id": "m-1", "prompt_ids": ["p-native-1"]}
        status, delivered = harness.deliver()
        self.assertEqual(status, 200, delivered)
        self.assertNotEqual(delivered.get("state"), "delivered", delivered)
        self.assertEqual(harness.upstream.prompt_calls, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
