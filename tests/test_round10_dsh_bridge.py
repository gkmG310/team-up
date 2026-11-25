"""R10 DSH HostBridge 投递/回执修复回归。

全部用例使用 Node 合成 ``ctx.sessionController``（内存会话）与临时状态文件，
不启动真实 DSH 进程、不发真实投递/取消、不读取任何生产凭据。

覆盖：
- 并发同一请求上游只调用 1 次；跨进程（两个独立 Node 桥进程共享同一合成账本）
  同一 delivery_id 并发/前后请求合计上游 1 次，且跨进程锁可证明第二写者无法取得写权；
- 发送前登记落盘失败（只读登记文件、父路径为文件、状态路径为目录、未配置）一律 503
  not_sent 拒绝发送、上游 0；并发两个请求都失败时没有假 duplicate 成功；
- 首投登记失败时等待方 503 not_sent，不拿旧 pending 对象返回 200 duplicate；
- 已受理后账本截断/不可读/整体遗失三例重启：新增上游调用 0、状态 unknown/待核、
  不自动补发；账本遗失与首次初始化可区分；旧 delivered 无原生消息身份不沿用；
- 原生 session/events（含旧 session/page 别名）读回 source.rpcId -> 原生 message id，
  状态 submitted；session/state 队列命中状态 queued；仅 accepted 不得 submitted；
- fork 继承前缀事件不当作本次原生身份；同一 requestId 多条 durable 消息/多条队列项
  归属不清时保持 unknown；存在消息但不属于该 prompt 时 unknown；
- stop 恒为 unconfirmed，session/cancel 调用 0。
"""
from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
PLUGIN = IMPL / "dsh-host-bridge" / "index.js"
NODE = os.environ.get("NODE_BINARY", "node")

HOST = "dsh-desktop"
ACCOUNT = "synthetic-account"
WORKSPACE = "synthetic-project"
SESSION = "synthetic-session"
HOST_VERSION = "0.2.2-rc.5-synthetic"
TOKEN = "synthetic-bridge-token"
STATE_WRITE_ERRORS = {
    "state_write_failed",
    "state_replace_failed",
    "state_directory_unwritable",
    "state_verification_failed",
    "state_file_not_configured",
}
LEDGER_FAILURE_ERRORS = STATE_WRITE_ERRORS | {
    "state_registry_unreadable",
    "state_registry_locked",
}

HARNESS_SOURCE = r"""
import { pathToFileURL } from 'node:url'
import { appendFileSync } from 'node:fs'

// R10 合成 DSH 宿主：仅内存 session-controller，本地回环 HTTP，无真实宿主/凭据。
const pluginPath = process.argv[2]
const env = process.env
const port = Number(env.BRIDGE_PORT)
const tokenFile = env.BRIDGE_TOKEN_FILE
const stateFile = env.BRIDGE_STATE_FILE
const callsPath = env.FAKE_CALLS
const mode = env.FAKE_MODE || 'accept_only'
const baselineCursor = Number(env.FAKE_BASELINE_CURSOR || '0')
const promptDelayMs = Number(env.FAKE_PROMPT_DELAY_MS || '0')
const inheritedRpcId = env.FAKE_INHERITED_RPC_ID || ''

function logCall(kind, data = {}) {
  try { appendFileSync(callsPath, JSON.stringify({ kind, at: Date.now(), ...data }) + '\n') } catch { /* evidence only */ }
}

const records = []
let seq = Number.isSafeInteger(baselineCursor) ? baselineCursor : 0
let counter = 0
const queue = []

if (mode === 'inherit_only') {
  for (let s = 1; s <= baselineCursor; s += 1) {
    const isTarget = s === Math.max(1, baselineCursor - 1) && inheritedRpcId
    records.push({
      type: 'user/message', seq: s, time: Date.now(), surfaceOp: 'append',
      data: isTarget
        ? { role: 'user', id: 'inherited-message', content: [{ type: 'text', text: 'inherited' }], source: { kind: 'user', rpcId: inheritedRpcId } }
        : { role: 'user', id: 'inherited-' + s, content: [{ type: 'text', text: 'inherited' }], source: { kind: 'user', rpcId: 'inherited-rpc-' + s } },
    })
  }
}

const stateValue = () => ({ cursor: seq, active: true, running: false, queue: queue.slice(), pendingInput: [] })

function eventsPage(request) {
  logCall('events', { request })
  const through = request && Number.isSafeInteger(request.throughSeq) ? request.throughSeq : seq
  const visible = records.filter((record) => record.seq <= through)
  return {
    records: visible.map((record) => ({ type: 'event', event: record })),
    hasMore: false,
    cursor: visible.length > 0 ? visible[visible.length - 1].seq : through,
  }
}

const sessionController = {
  async state(request) {
    logCall('state', { request, cursor: seq, queue_length: queue.length })
    if (mode === 'other-session') return { ...stateValue(), sessionId: 'other-synthetic-session' }
    if (mode === 'busy-session') return { ...stateValue(), running: true }
    return { ...stateValue(), sessionId: request.sessionId }
  },
  async prompt(request) {
    logCall('prompt', { requestId: request && request.requestId, sessionId: request && request.sessionId, mode: request && request.mode, notice: request?.content?.[0]?.text })
    if (mode === 'never') return await new Promise(() => {})
    if (promptDelayMs > 0) await new Promise((resolve) => setTimeout(resolve, promptDelayMs))
    if (mode === 'error') throw new Error('synthetic_upstream_error')
    if (mode === 'queued') {
      queue.push({ id: 'msg-queued-' + (++counter), placement: 'queued', rpcId: request.requestId, content: request.content })
      return { accepted: true }
    }
    if (mode === 'submitted' || mode === 'page_alias') {
      const id = 'msg-submitted-' + (++counter)
      seq += 1
      records.push({
        type: 'user/message', seq, time: Date.now(), surfaceOp: 'append',
        data: { role: 'user', id, content: request.content, source: { kind: 'user', rpcId: request.requestId } },
      })
      return { accepted: true }
    }
    if (mode === 'inherit_only') {
      logCall('inherit_accepted', { requestId: request && request.requestId })
      return { accepted: true }
    }
    if (mode === 'ambiguous_events') {
      for (const id of ['msg-ambiguous-1', 'msg-ambiguous-2']) {
        seq += 1
        records.push({
          type: 'user/message', seq, time: Date.now(), surfaceOp: 'append',
          data: { role: 'user', id, content: request.content, source: { kind: 'user', rpcId: request.requestId } },
        })
      }
      return { accepted: true }
    }
    if (mode === 'foreign_message') {
      seq += 1
      records.push({
        type: 'user/message', seq, time: Date.now(), surfaceOp: 'append',
        data: { role: 'user', id: 'msg-foreign-1', content: request.content, source: { kind: 'user', rpcId: 'foreign-request' } },
      })
      return { accepted: true }
    }
    if (mode === 'queued_ambiguity') {
      queue.push({ id: 'msg-queue-ambiguity-1', placement: 'queued', rpcId: request.requestId, content: request.content })
      queue.push({ id: 'msg-queue-ambiguity-2', placement: 'queued', rpcId: request.requestId, content: request.content })
      return { accepted: true }
    }
    return { accepted: true }
  },
  async cancel(request) {
    logCall('cancel', { request })
    return { accepted: true }
  },
}

if (mode === 'page_alias') sessionController.page = async (request) => eventsPage(request)
else if (mode !== 'accept_only') sessionController.events = async (request) => eventsPage(request)

const ctx = {
  sessionController,
  effect: (factory) => {
    const dispose = factory()
    return dispose
  },
}
const { apply } = await import(pathToFileURL(pluginPath).href)
apply(ctx, {
  port,
  token_file: tokenFile,
  state_file: stateFile,
  host: env.BRIDGE_HOST,
  account: env.BRIDGE_ACCOUNT,
  workspace: env.BRIDGE_WORKSPACE,
  session_id: env.BRIDGE_SESSION,
  host_version: env.BRIDGE_HOST_VERSION,
  lock_timeout_ms: Number(env.BRIDGE_LOCK_TIMEOUT_MS || '5000'),
  lock_stale_ms: Number(env.BRIDGE_LOCK_STALE_MS || '60000'),
})
logCall('started', { pid: process.pid, mode, baselineCursor })
"""


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def envelope(delivery_id: str, *, attempt: int = 1, **overrides) -> dict:
    base = {
        "host": HOST,
        "account": ACCOUNT,
        "workspace": WORKSPACE,
        "session_id": SESSION,
        "task_id": "T10",
        "attempt_no": attempt,
        "dispatch_id": f"T10/a{attempt}",
        "delivery_id": delivery_id,
        "kind": "dispatch",
        "task_title": "R10 合成任务",
        "task_role": "dsh",
        "write_scope": "dsh-host-bridge/",
        "scope": "unit",
    }
    base.update(overrides)
    return base


class BridgeRun:
    def __init__(self, proc: subprocess.Popen, port: int, log_handle, calls_path: Path):
        self.proc = proc
        self.port = port
        self.log_handle = log_handle
        self.calls_path = calls_path
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def log_text(self) -> str:
        try:
            self.log_handle.flush()
            return Path(self.log_handle.name).read_text(encoding="utf-8", errors="replace")
        except (OSError, AttributeError):
            return "<no log>"

    def wait_ready(self, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(f"bridge exited early: {self.log_text()}")
            try:
                status, _ = self.http("/health", token=TOKEN)
                if status == 200:
                    return
            except (urllib.error.URLError, ConnectionError, TimeoutError):
                pass
            time.sleep(0.05)
        raise AssertionError(f"bridge did not start: {self.log_text()}")

    def http(self, path: str, *, method: str = "GET", payload=None, token=TOKEN, timeout: float = 15.0):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data, method=method)
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            raw = error.read() or b"{}"
            try:
                return error.code, json.loads(raw)
            except ValueError:
                return error.code, {}

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=8)
        try:
            self.log_handle.close()
        except OSError:
            pass


class DshBridgeR10Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._class_tmp = tempfile.TemporaryDirectory(prefix="r10-dsh-bridge-")
        cls.class_root = Path(cls._class_tmp.name)
        cls.harness = cls.class_root / "host.mjs"
        cls.harness.write_text(HARNESS_SOURCE, encoding="utf-8")
        if not PLUGIN.is_file():
            raise unittest.SkipTest(f"missing plugin: {PLUGIN}")

    @classmethod
    def tearDownClass(cls):
        cls._class_tmp.cleanup()

    def setUp(self):
        self._case_tmp = tempfile.TemporaryDirectory(prefix="case-", dir=self.class_root)
        self.workdir = Path(self._case_tmp.name)
        self.token_file = self.workdir / "bridge.token"
        self.token_file.write_text(TOKEN, encoding="utf-8")
        self.state_file = self.workdir / "state.json"
        self.calls_path = self.workdir / "calls.jsonl"
        self.runs: list[BridgeRun] = []

    def tearDown(self):
        for run in self.runs:
            run.stop()
        self._case_tmp.cleanup()

    # ------------------------------------------------------------------ helpers
    def start_bridge(self, mode: str = "accept_only", *, allow: bool = True,
                     state_file=None, env_extra=None) -> BridgeRun:
        port = free_port()
        env = {key: value for key, value in os.environ.items() if not key.startswith("TRISESSION_")}
        env.update({
            "BRIDGE_PORT": str(port),
            "BRIDGE_TOKEN_FILE": str(self.token_file),
            "BRIDGE_STATE_FILE": str(self.state_file if state_file is None else state_file),
            "BRIDGE_HOST": HOST,
            "BRIDGE_ACCOUNT": ACCOUNT,
            "BRIDGE_WORKSPACE": WORKSPACE,
            "BRIDGE_SESSION": SESSION,
            "BRIDGE_HOST_VERSION": HOST_VERSION,
            "FAKE_CALLS": str(self.calls_path),
            "FAKE_MODE": mode,
        })
        if allow:
            env["TRISESSION_ALLOW_REAL_DELIVERY"] = "1"
        if env_extra:
            env.update({str(key): str(value) for key, value in env_extra.items()})
        log_path = self.workdir / f"bridge-{len(self.runs)}.log"
        log_handle = open(log_path, "wb")
        proc = subprocess.Popen(
            [NODE, str(self.harness), str(PLUGIN)],
            cwd=str(self.workdir), env=env, stdout=log_handle, stderr=subprocess.STDOUT,
        )
        run = BridgeRun(proc, port, log_handle, self.calls_path)
        self.runs.append(run)
        run.wait_ready()
        return run

    def read_calls(self) -> list[dict]:
        if not self.calls_path.is_file():
            return []
        calls = []
        for line in self.calls_path.read_text(encoding="utf-8").splitlines():
            try:
                calls.append(json.loads(line))
            except ValueError:
                continue
        return calls

    def count_calls(self, kind: str) -> int:
        return sum(1 for call in self.read_calls() if call.get("kind") == kind)

    def read_state(self) -> dict:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def read_state_optional(self) -> dict | None:
        try:
            if not self.state_file.is_file():
                return None
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def lock_file(self, state_file=None) -> Path:
        target = self.state_file if state_file is None else Path(state_file)
        return Path(str(target) + ".lock")

    def marker_file(self, state_file=None) -> Path:
        target = self.state_file if state_file is None else Path(state_file)
        return Path(str(target) + ".initialized")

    def hold_external_lock(self, state_file=None, token: str = "external-holder") -> Path:
        lock = self.lock_file(state_file)
        lock.write_text(json.dumps({
            "token": token, "pid": 999999, "acquired_at": time.time(),
        }), encoding="utf-8")
        return lock

    def concurrent_deliver(self, bridges: list[BridgeRun], payload: dict,
                           timeout: float = 30.0) -> list[tuple[int, dict]]:
        with ThreadPoolExecutor(max_workers=len(bridges)) as pool:
            futures = [pool.submit(bridge.http, "/deliver", method="POST",
                                   payload=payload, timeout=timeout) for bridge in bridges]
            return [future.result() for future in futures]

    @staticmethod
    def deny_write_access(path: Path) -> str | None:
        """用 icacls 拒绝当前用户写权限；返回被拒绝的用户名，失败返回 None。"""
        if os.name != "nt":
            return None
        try:
            who = subprocess.run(["whoami"], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=20)
            user = (who.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            user = ""
        if not user:
            return None
        try:
            result = subprocess.run(["icacls", str(path), "/deny", f"{user}:(OI)(CI)(W)"],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        except (OSError, subprocess.SubprocessError):
            return None
        return user if result.returncode == 0 else None

    @staticmethod
    def restore_write_access(path: Path, user: str) -> None:
        for arguments in (["/remove:d", user], ["/grant", f"{user}:(OI)(CI)F"]):
            try:
                subprocess.run(["icacls", str(path), *arguments],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
            except (OSError, subprocess.SubprocessError):
                pass

    def wait_state_record(self, delivery_id: str, *, want_state: str | None = None,
                          timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        last: dict = {}
        while time.monotonic() < deadline:
            try:
                last = self.read_state()
                record = (last.get("deliveries") or {}).get(delivery_id)
                if isinstance(record, dict) and (want_state is None or record.get("state") == want_state):
                    return record
            except (OSError, ValueError):
                pass
            time.sleep(0.02)
        raise AssertionError(f"state record {delivery_id} not observed: {last}")

    # ------------------------------------------------------------------- tests
    def test_default_gate_blocks_before_any_host_call(self):
        bridge = self.start_bridge(allow=False)
        status, _ = bridge.http("/deliver", method="POST", payload=envelope("T10/gate/a1"))
        self.assertEqual(status, 403)
        status, _ = bridge.http("/stop", method="POST", payload={"task_id": "T10", "attempt_no": 1})
        self.assertEqual(status, 403)
        self.assertEqual(self.count_calls("prompt"), 0)
        self.assertEqual(self.count_calls("cancel"), 0)

    def test_concurrent_same_request_calls_upstream_once(self):
        bridge = self.start_bridge("submitted", env_extra={"FAKE_PROMPT_DELAY_MS": "200"})
        payload = envelope("T10/concurrent/a1")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: bridge.http("/deliver", method="POST", payload=payload), range(2)))
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(self.count_calls("prompt"), 1)
        states = sorted(body["state"] for _, body in results)
        self.assertEqual(states, ["submitted", "submitted"])
        self.assertEqual(sum(1 for _, body in results if body.get("duplicate")), 1)
        status, replay = bridge.http("/deliver", method="POST", payload=payload)
        self.assertEqual(status, 200)
        self.assertTrue(replay.get("duplicate"))
        self.assertEqual(replay["state"], "submitted")
        self.assertEqual(self.count_calls("prompt"), 1)

    def test_used_id_rejects_target_and_content_change(self):
        bridge = self.start_bridge("submitted")
        payload = envelope("T10/used/a1")
        status, body = bridge.http("/deliver", method="POST", payload=payload)
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "submitted")
        status, body = bridge.http("/deliver", method="POST",
                                  payload=envelope("T10/used/a1", session_id="other-session"))
        self.assertEqual(status, 403)
        self.assertNotIn("receipt", body)
        status, body = bridge.http("/deliver", method="POST",
                                  payload=envelope("T10/used/a1", scope="changed-scope"))
        self.assertEqual(status, 409)
        self.assertEqual(body.get("error"), "delivery_conflict")
        self.assertNotIn("receipt", body)
        self.assertEqual(self.count_calls("prompt"), 1)

    def _persist_failure_rounds(self, state_file) -> None:
        payload = envelope("T10/persist/a1")
        for _ in range(2):
            bridge = self.start_bridge("submitted", state_file=state_file)
            status, body = bridge.http("/deliver", method="POST", payload=payload)
            self.assertEqual(status, 503, body)
            self.assertEqual(body.get("state"), "not_sent")
            error = body.get("error")
            self.assertTrue(error in STATE_WRITE_ERRORS or error == "state_registry_unreadable", body)
            bridge.stop()
        self.assertEqual(self.count_calls("prompt"), 0)

    def test_registry_write_failure_fails_closed_before_send(self):
        # (a) 只读状态文件：登记可读、写入/替换失败（权限错误）。
        readonly = self.workdir / "readonly-state.json"
        readonly.write_text('{"deliveries":{}}', encoding="utf-8")
        os.chmod(readonly, stat.S_IREAD)
        try:
            self._persist_failure_rounds(readonly)
        finally:
            os.chmod(readonly, stat.S_IREAD | stat.S_IWRITE)
        # (b) 父路径是普通文件：目录不可写。
        self.calls_path.unlink(missing_ok=True)
        parent_file = self.workdir / "blocked-parent"
        parent_file.write_text("x", encoding="utf-8")
        self._persist_failure_rounds(parent_file / "state.json")
        # (c) 状态路径被配成目录：替换失败。
        self.calls_path.unlink(missing_ok=True)
        state_as_dir = self.workdir / "state-dir"
        state_as_dir.mkdir()
        self._persist_failure_rounds(state_as_dir)
        # (d) 未配置状态文件：无法登记就拒绝发送。
        self.calls_path.unlink(missing_ok=True)
        self._persist_failure_rounds("")

    def test_pending_after_restart_stays_unknown_without_resend(self):
        crash = self.start_bridge("never")
        payload = envelope("T10/restart/a1", attempt=2)
        posted: dict = {}

        def post():
            try:
                posted["result"] = crash.http("/deliver", method="POST", payload=payload, timeout=10)
            except Exception as error:  # noqa: BLE001 - the process is killed mid-request
                posted["error"] = error

        thread = threading.Thread(target=post, daemon=True)
        thread.start()
        pending = self.wait_state_record("T10/restart/a1", want_state="pending")
        self.assertEqual(pending["task_id"], "T10")
        self.assertEqual(pending["attempt_no"], "2")
        self.assertEqual(len(pending["request_sha256"]), 64)
        # The pending journal precedes the upstream call. Wait for the observer
        # before simulating a crash after the first prompt was actually sent.
        deadline = time.monotonic() + 5
        while self.count_calls("prompt") == 0 and time.monotonic() < deadline:
            time.sleep(0.025)
        self.assertEqual(self.count_calls("prompt"), 1)
        crash.stop()
        thread.join(timeout=5)

        restarted = self.start_bridge("accept_only")
        status, first_read = restarted.http("/receipt/T10/restart/a1")
        self.assertEqual(status, 200)
        self.assertEqual(first_read["state"], "unknown")
        self.assertEqual((first_read["receipt"].get("recovery") or {}).get("reason"), "pending_at_startup")
        status, replay = restarted.http("/deliver", method="POST", payload=payload)
        self.assertEqual(status, 200)
        self.assertEqual(replay["state"], "unknown")
        self.assertTrue(replay.get("duplicate"))
        self.assertEqual(self.count_calls("prompt"), 1)  # 重启新增 0
        persisted = self.read_state()["deliveries"]["T10/restart/a1"]
        self.assertEqual(persisted["state"], "unknown")
        self.assertEqual(persisted["attempt_no"], "2")
        self.assertEqual(len(persisted["request_sha256"]), 64)
        health = restarted.http("/health")[1]
        self.assertIn("T10/restart/a1", health["state_registry"]["startup_recovered"])

    def test_legacy_delivered_without_native_identity_not_reused(self):
        first = self.start_bridge("accept_only")
        payload = envelope("T10/legacy/a1")
        status, body = first.http("/deliver", method="POST", payload=payload)
        self.assertEqual(status, 200)
        # 只有 accepted、没有原生读回能力时不得声称 submitted/delivered。
        self.assertEqual(body["state"], "unknown")
        self.assertIn("session/events", body["capability_gap"])
        first.stop()

        persisted = self.read_state()
        record = persisted["deliveries"]["T10/legacy/a1"]
        record["state"] = "delivered"
        for key in ("native", "native_message_id", "native_rpc_id", "native_source"):
            record.pop(key, None)
        self.state_file.write_text(json.dumps(persisted), encoding="utf-8")

        restarted = self.start_bridge("accept_only")
        status, read = restarted.http("/receipt/T10/legacy/a1")
        self.assertEqual(status, 200)
        self.assertEqual(read["state"], "unknown")
        status, replay = restarted.http("/deliver", method="POST", payload=payload)
        self.assertEqual(status, 200)
        self.assertEqual(replay["state"], "unknown")
        self.assertEqual(self.count_calls("prompt"), 1)  # 第二次启动新增 0
        health = restarted.http("/health")[1]
        self.assertIn("T10/legacy/a1", health["state_registry"]["startup_recovered"])

    def test_native_events_readback_maps_submitted(self):
        bridge = self.start_bridge("submitted")
        delivery = "T10/native/a1"
        status, body = bridge.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "submitted")
        self.assertEqual(body["native_message_id"], "msg-submitted-1")
        self.assertEqual(body["native_rpc_id"], delivery)
        self.assertEqual(body["receipt"]["native"]["source"], "session/events")
        self.assertEqual(body["receipt"]["native"]["event_seq"], 1)
        self.assertEqual(len(body["receipt"]["request_sha256"]), 64)
        self.assertEqual(body["receipt"]["evidence"]["prompt_request_id"], delivery)
        prompt_calls = [call for call in self.read_calls() if call.get("kind") == "prompt"]
        self.assertEqual(prompt_calls[-1]["requestId"], delivery)

        status, read = bridge.http(f"/receipt/{delivery}")
        self.assertEqual(status, 200)
        self.assertEqual(read["state"], "submitted")
        self.assertEqual(read["native_message_id"], "msg-submitted-1")
        self.assertEqual(read["host_state"]["cursor"], 1)
        events_calls = [call for call in self.read_calls() if call.get("kind") == "events"]
        self.assertTrue(events_calls)
        request = events_calls[-1]["request"]
        self.assertEqual(request["address"], {"kind": "session", "sessionId": SESSION})
        self.assertIn("throughSeq", request)
        self.assertLessEqual(request["maxMessages"], 50)
        self.assertEqual(self.count_calls("prompt"), 1)
        self.assertEqual(self.count_calls("cancel"), 0)

    def test_isolated_native_notice_and_fresh_idle_gate(self):
        path = str(self.workdir / "独立 工作树")
        bridge = self.start_bridge("submitted")
        self.assertEqual({"confirmed": True, "running": False},
                         bridge.http("/health")[1]["target_state_readback"])
        _, result = bridge.http("/deliver", method="POST", payload=envelope(
            "ISO-a2", attempt=2, execution_workspace=path, transport="mcp-claim"))
        self.assertEqual("submitted", result["state"])
        self.assertEqual(path, result["receipt"]["execution_workspace"])
        prompt = [row for row in self.read_calls() if row["kind"] == "prompt"]
        self.assertEqual(1, len(prompt))
        self.assertIn(path, prompt[0]["notice"])
        bridge.stop()
        for mode, state in (("busy-session", {"confirmed": True, "running": True}),
                            ("other-session", {"confirmed": False, "running": None})):
            with self.subTest(mode=mode):
                bridge = self.start_bridge(mode)
                self.assertEqual(state, bridge.http("/health")[1]["target_state_readback"])
                _, result = bridge.http("/deliver", method="POST", payload=envelope(
                    mode, attempt=2, execution_workspace=path, transport="mcp-claim"))
                self.assertEqual("blocked", result["state"])
                self.assertEqual(1, self.count_calls("prompt"))
                bridge.stop()

    def test_native_queue_readback_maps_queued(self):
        bridge = self.start_bridge("queued")
        delivery = "T10/queued/a1"
        status, body = bridge.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "queued")
        self.assertEqual(body["native_message_id"], "msg-queued-1")
        self.assertEqual(body["native_rpc_id"], delivery)
        self.assertEqual(body["receipt"]["native"]["source"], "session/state.queue")
        self.assertEqual(body["receipt"]["native"]["placement"], "queued")
        self.assertNotEqual(body["state"], "submitted")

    def test_native_page_alias_readback_maps_submitted(self):
        bridge = self.start_bridge("page_alias")
        delivery = "T10/page/a1"
        status, body = bridge.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "submitted")
        self.assertEqual(body["native_message_id"], "msg-submitted-1")
        self.assertEqual(body["receipt"]["native"]["source"], "session/page")

    def test_inherited_fork_prefix_event_is_not_native_identity(self):
        delivery = "T10/inherited/a1"
        bridge = self.start_bridge(
            "inherit_only",
            env_extra={"FAKE_BASELINE_CURSOR": "3", "FAKE_INHERITED_RPC_ID": delivery},
        )
        status, body = bridge.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "unknown")
        self.assertIsNone(body["native_message_id"])
        readback = body["receipt"]["last_readback"]
        self.assertEqual(readback["baseline_seq"], 3)
        self.assertFalse(readback["events"]["matched"])
        self.assertEqual(readback["events"]["reason"], "no_matching_durable_user_message")

    def test_no_page_capability_keeps_unknown_with_gap(self):
        bridge = self.start_bridge("accept_only")
        status, body = bridge.http("/deliver", method="POST", payload=envelope("T10/gap/a1"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "unknown")
        self.assertNotIn(body["state"], {"submitted", "delivered", "confirmed"})
        self.assertIn("session/events", body["capability_gap"])
        self.assertIn("session/events", body["receipt"]["capability_gap"])
        self.assertEqual(self.count_calls("prompt"), 1)
        health = bridge.http("/health")[1]
        self.assertFalse(health["readback"]["events"])
        self.assertFalse(health["readback"]["page"])
        self.assertIn("session/events", health["capability_gap"])
        self.assertFalse(health["native_readback"]["prompt_response_native_message_id"])

    def test_prompt_transport_error_stays_unknown_without_retry(self):
        bridge = self.start_bridge("error")
        status, body = bridge.http("/deliver", method="POST", payload=envelope("T10/error/a1"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "unknown")
        self.assertIn("upstream_response_unknown", body["receipt"]["detail"])
        self.assertEqual(self.count_calls("prompt"), 1)

    def test_stop_stays_unconfirmed_and_never_calls_session_cancel(self):
        bridge = self.start_bridge("submitted")
        status, _ = bridge.http("/deliver", method="POST", payload=envelope("T10/stop/a1"))
        self.assertEqual(status, 200)
        status, body = bridge.http("/stop", method="POST",
                                  payload={"task_id": "T10", "attempt_no": 1, "dispatch_id": "T10/a1"})
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "unconfirmed")
        self.assertFalse(body["evidence"]["cancelled"])
        self.assertEqual(body["evidence"]["session_cancel_invocations"], 0)
        self.assertFalse(body["evidence"]["attempt_scoped_stop"])
        status, body = bridge.http("/stop", method="POST", payload={"task_id": "T10", "attempt_no": 9})
        self.assertEqual(status, 404)
        self.assertEqual(body["state"], "unconfirmed")
        self.assertEqual(self.count_calls("cancel"), 0)
        self.assertEqual(self.count_calls("prompt"), 1)

    # ------------------------------------------------- 跨进程去重（两个独立桥进程）
    def test_cross_process_same_delivery_upstream_once(self):
        bridge_a = self.start_bridge("submitted")
        bridge_b = self.start_bridge("submitted")
        delivery = "T10/xproc/a1"
        payload = envelope(delivery)
        results = self.concurrent_deliver([bridge_a, bridge_b], payload)
        self.assertEqual([status for status, _ in results], [200, 200], results)
        self.assertEqual(self.count_calls("prompt"), 1)  # 两个进程合计上游 prompt 1
        non_duplicate = [body for _, body in results if not body.get("duplicate")]
        self.assertEqual(len(non_duplicate), 1, results)
        for _, body in results:
            self.assertIn(body["state"], {"unknown", "queued", "submitted"})
            self.assertNotIn(body["state"], {"delivered", "confirmed"})
        # 账本只有一条登记，且原生身份来自唯一一次上游 prompt。
        record = self.wait_state_record(delivery, want_state="submitted")
        self.assertEqual(record["native_rpc_id"], delivery)
        self.assertTrue(record["native_message_id"])
        self.assertEqual(len(record["request_sha256"]), 64)
        # 前后请求：两个进程分别重放同一 ID，均不得新增上游调用。
        for bridge in (bridge_a, bridge_b):
            status, replay = bridge.http("/deliver", method="POST", payload=payload)
            self.assertEqual(status, 200, replay)
            self.assertTrue(replay.get("duplicate"))
            self.assertEqual(replay["state"], "submitted")
        self.assertEqual(self.count_calls("prompt"), 1)
        self.assertFalse(self.lock_file().exists())

    def test_cross_process_distinct_deliveries_keep_both_registrations(self):
        bridge_a = self.start_bridge("submitted")
        bridge_b = self.start_bridge("submitted")
        with ThreadPoolExecutor(max_workers=2) as pool:
            future_a = pool.submit(bridge_a.http, "/deliver", method="POST",
                                   payload=envelope("T10/xproc/dist-a"))
            future_b = pool.submit(bridge_b.http, "/deliver", method="POST",
                                   payload=envelope("T10/xproc/dist-b"))
            results = [future_a.result(), future_b.result()]
        self.assertEqual([status for status, _ in results], [200, 200], results)
        self.assertEqual(self.count_calls("prompt"), 2)  # 不同 ID 都应真正发送
        deliveries = self.read_state()["deliveries"]
        self.assertIn("T10/xproc/dist-a", deliveries)
        self.assertIn("T10/xproc/dist-b", deliveries)
        self.assertEqual(deliveries["T10/xproc/dist-a"]["state"], "submitted")
        self.assertEqual(deliveries["T10/xproc/dist-b"]["state"], "submitted")

    def test_cross_process_lock_blocks_second_writer(self):
        bridge = self.start_bridge("submitted", env_extra={"BRIDGE_LOCK_TIMEOUT_MS": "600"})
        lock = self.hold_external_lock()
        status, body = bridge.http("/deliver", method="POST", payload=envelope("T10/lock/a1"))
        self.assertEqual(status, 503, body)
        self.assertEqual(body["error"], "state_registry_locked")
        self.assertEqual(body["state"], "not_sent")
        self.assertEqual(self.count_calls("prompt"), 0)
        self.assertFalse(self.state_file.exists())  # 第二写者没取得写权，账本未被创建
        lock.unlink()
        status, body = bridge.http("/deliver", method="POST", payload=envelope("T10/lock/a1"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "submitted")
        self.assertEqual(self.count_calls("prompt"), 1)
        health = bridge.http("/health")[1]
        self.assertFalse(health["state_registry"]["cross_process_lock"]["present"])

    def test_stale_cross_process_lock_is_reclaimed(self):
        bridge = self.start_bridge("submitted", env_extra={
            "BRIDGE_LOCK_TIMEOUT_MS": "3000", "BRIDGE_LOCK_STALE_MS": "500",
        })
        lock = self.hold_external_lock(token="crashed-holder")
        stale = time.time() - 30
        os.utime(lock, (stale, stale))
        status, body = bridge.http("/deliver", method="POST", payload=envelope("T10/stale/a1"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "submitted")
        self.assertEqual(self.count_calls("prompt"), 1)
        self.assertFalse(lock.exists())
        self.assertEqual(list(self.workdir.glob("*stale-*")), [])

    # ------------------------------------------------------- 登记失败（发送前拒绝）
    def test_concurrent_registration_failures_never_fake_duplicate(self):
        payload = envelope("T10/regfail/a1")
        # (a) 登记文件只读：登记写入/替换失败，两个并发请求都 503 not_sent。
        readonly = self.workdir / "readonly-state.json"
        readonly.write_text('{"deliveries":{}}', encoding="utf-8")
        os.chmod(readonly, stat.S_IREAD)
        try:
            bridge = self.start_bridge("submitted", state_file=readonly)
            results = self.concurrent_deliver([bridge, bridge], payload)
            self.assertEqual([status for status, _ in results], [503, 503], results)
            for status, body in results:
                self.assertEqual(body.get("state"), "not_sent")
                self.assertIn(body.get("error"), LEDGER_FAILURE_ERRORS, body)
                self.assertNotIn("duplicate", body)
                self.assertNotIn("receipt", body)
            self.assertEqual(self.count_calls("prompt"), 0)
            self.assertEqual(json.loads(readonly.read_text(encoding="utf-8"))["deliveries"], {})
        finally:
            os.chmod(readonly, stat.S_IREAD | stat.S_IWRITE)
        # (b) 父路径是普通文件：登记目录不可用，同样发送前拒绝。
        parent_file = self.workdir / "blocked-parent"
        parent_file.write_text("x", encoding="utf-8")
        blocked = self.start_bridge("submitted", state_file=parent_file / "state.json")
        results = self.concurrent_deliver([blocked, blocked], payload)
        self.assertEqual([status for status, _ in results], [503, 503], results)
        for status, body in results:
            self.assertEqual(body.get("state"), "not_sent")
            self.assertIn(body.get("error"), LEDGER_FAILURE_ERRORS, body)
            self.assertNotIn("duplicate", body)
        self.assertEqual(self.count_calls("prompt"), 0)

    def test_unwritable_state_directory_fails_closed_before_send(self):
        denied = self.workdir / "denied-state"
        denied.mkdir()
        user = self.deny_write_access(denied)
        if user is None:
            self.skipTest("icacls deny ACL unavailable in this environment")
        try:
            state_path = denied / "state.json"
            bridge = self.start_bridge("submitted", state_file=state_path)
            status, body = bridge.http("/deliver", method="POST",
                                       payload=envelope("T10/acldir/a1"))
            self.assertEqual(status, 503, body)
            self.assertEqual(body.get("state"), "not_sent")
            self.assertIn(body.get("error"), LEDGER_FAILURE_ERRORS, body)
            self.assertNotIn("duplicate", body)
            self.assertNotIn("receipt", body)
            self.assertEqual(self.count_calls("prompt"), 0)
            self.assertFalse(state_path.exists())
        finally:
            self.restore_write_access(denied, user)

    def test_waiter_after_failed_registration_is_not_duplicate(self):
        # 用一个外部锁把首投挡在登记写盘之前，制造“首投在途 → 等待方”的真实并发窗口；
        # 随后首投登记失败，等待方只能得到 503 not_sent，不能拿旧 pending 返回 duplicate。
        readonly = self.workdir / "waiter-state.json"
        readonly.write_text('{"deliveries":{}}', encoding="utf-8")
        os.chmod(readonly, stat.S_IREAD)
        try:
            bridge = self.start_bridge("submitted", state_file=readonly, env_extra={
                "BRIDGE_LOCK_TIMEOUT_MS": "15000",
            })
            lock = self.hold_external_lock(readonly)
            payload = envelope("T10/waiter/a1")
            responses: dict[str, tuple[int, dict]] = {}
            failures: dict[str, Exception] = {}

            def post(label: str) -> None:
                try:
                    responses[label] = bridge.http("/deliver", method="POST", payload=payload, timeout=30)
                except Exception as error:  # noqa: BLE001 - surfaced in the assertions below
                    failures[label] = error

            first = threading.Thread(target=post, args=("first",), daemon=True)
            first.start()
            time.sleep(0.35)  # 首投已占位并阻塞在跨进程锁上
            second = threading.Thread(target=post, args=("waiter",), daemon=True)
            second.start()
            time.sleep(0.35)  # 等待方进入“等待首投结算”
            lock.unlink()
            first.join(timeout=20)
            second.join(timeout=20)
            self.assertEqual(failures, {})
            self.assertEqual(sorted(responses), ["first", "waiter"])
            for label, (status, body) in responses.items():
                self.assertEqual(status, 503, (label, body))
                self.assertEqual(body.get("state"), "not_sent", (label, body))
                self.assertIn(body.get("error"), LEDGER_FAILURE_ERRORS, (label, body))
                self.assertNotIn("duplicate", body)
            self.assertEqual(self.count_calls("prompt"), 0)
            self.assertEqual(json.loads(readonly.read_text(encoding="utf-8"))["deliveries"], {})
        finally:
            os.chmod(readonly, stat.S_IREAD | stat.S_IWRITE)

    # ------------------------------------- 已受理后账本截断/不可读/遗失：重启不得补发
    def _accepted_delivery(self, delivery: str = "T10/ledger/a1") -> None:
        bridge = self.start_bridge("submitted")
        status, body = bridge.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "submitted")
        self.assertEqual(self.count_calls("prompt"), 1)
        bridge.stop()
        self.assertTrue(self.state_file.is_file())
        self.assertTrue(self.marker_file().is_file())

    def test_truncated_ledger_after_accept_requires_verification(self):
        delivery = "T10/trunc/a1"
        self._accepted_delivery(delivery)
        text = self.state_file.read_text(encoding="utf-8")
        self.assertGreater(len(text), 64)
        self.state_file.write_text(text[: len(text) // 2], encoding="utf-8")
        restarted = self.start_bridge("submitted")
        health = restarted.http("/health")[1]["state_registry"]
        self.assertFalse(health["readable"])
        self.assertTrue(health["needs_verification"])
        self.assertEqual(health["read_error"]["code"], "ledger_parse_failed")
        self.assertEqual(health["recovery"], "ledger_corrupt_parse")
        status, body = restarted.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "not_sent")
        self.assertTrue(body["needs_verification"])
        self.assertNotIn("duplicate", body)
        self.assertEqual(body["read_error"]["code"], "ledger_parse_failed")
        status, body = restarted.http(f"/receipt/{delivery}")
        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "unknown")
        self.assertTrue(body["needs_verification"])
        self.assertEqual(self.count_calls("prompt"), 1)  # 重启新增上游调用 0
        status, body = restarted.http("/deliver", method="POST", payload=envelope("T10/trunc/new"))
        self.assertEqual(status, 503, body)  # 不得以“从空库重新发”作为恢复
        self.assertEqual(self.count_calls("prompt"), 1)

    def test_directory_ledger_after_accept_requires_verification(self):
        delivery = "T10/ledgerdir/a1"
        self._accepted_delivery(delivery)
        backup = self.workdir / "ledger-backup.json"
        self.state_file.rename(backup)
        self.state_file.mkdir()
        restarted = self.start_bridge("submitted")
        health = restarted.http("/health")[1]["state_registry"]
        self.assertFalse(health["readable"])
        self.assertTrue(health["needs_verification"])
        self.assertEqual(health["read_error"]["code"], "ledger_path_is_directory")
        status, body = restarted.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "not_sent")
        self.assertTrue(body["needs_verification"])
        self.assertNotIn("duplicate", body)
        status, body = restarted.http(f"/receipt/{delivery}")
        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "unknown")
        self.assertTrue(body["needs_verification"])
        self.assertEqual(self.count_calls("prompt"), 1)

    def test_missing_ledger_after_accept_distinguished_from_first_init(self):
        delivery = "T10/ledgerlost/a1"
        self._accepted_delivery(delivery)
        self.state_file.unlink()  # 账本整体遗失，但初始化标记仍在
        restarted = self.start_bridge("submitted")
        health = restarted.http("/health")[1]["state_registry"]
        self.assertFalse(health["readable"])
        self.assertTrue(health["needs_verification"])
        self.assertEqual(health["read_error"]["code"], "ledger_missing_after_initialization")
        status, body = restarted.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "not_sent")
        self.assertTrue(body["needs_verification"])
        status, body = restarted.http(f"/receipt/{delivery}")
        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "unknown")
        self.assertEqual(self.count_calls("prompt"), 1)
        # 对照：全新目录（无账本也无初始化标记）才是首次初始化，允许首次投递。
        fresh_state = self.workdir / "fresh-state" / "state.json"
        fresh = self.start_bridge("submitted", state_file=fresh_state)
        status, body = fresh.http("/deliver", method="POST", payload=envelope("T10/ledgerlost/fresh"))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "submitted")
        self.assertEqual(self.count_calls("prompt"), 2)

    # ------------------------------------------------------------- 原生身份歧义
    def test_ambiguous_durable_messages_stay_unknown(self):
        bridge = self.start_bridge("ambiguous_events")
        delivery = "T10/ambiguous/a1"
        status, body = bridge.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "unknown")
        self.assertIsNone(body["native_message_id"])
        self.assertEqual(body["receipt"]["detail"], "ambiguous_durable_user_message_mapping")
        readback = body["receipt"]["last_readback"]
        self.assertTrue(readback["events"]["ambiguous"])
        self.assertEqual(readback["events"]["reason"], "ambiguous_multiple_durable_user_messages")
        self.assertEqual(readback["events"]["candidates"], 2)
        self.assertEqual(self.count_calls("prompt"), 1)
        self.assertEqual(self.count_calls("cancel"), 0)

    def test_foreign_durable_message_is_not_this_prompt(self):
        bridge = self.start_bridge("foreign_message")
        delivery = "T10/foreign/a1"
        status, body = bridge.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "unknown")
        self.assertIsNone(body["native_message_id"])
        readback = body["receipt"]["last_readback"]
        self.assertFalse(readback["events"]["matched"])
        self.assertEqual(readback["events"]["reason"], "no_matching_durable_user_message")
        self.assertEqual(self.count_calls("prompt"), 1)

    def test_ambiguous_queue_items_stay_unknown(self):
        bridge = self.start_bridge("queued_ambiguity")
        delivery = "T10/queueamb/a1"
        status, body = bridge.http("/deliver", method="POST", payload=envelope(delivery))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "unknown")
        self.assertIsNone(body["native_message_id"])
        self.assertEqual(body["receipt"]["detail"], "ambiguous_queued_native_mapping")
        readback = body["receipt"]["last_readback"]
        self.assertTrue(readback["state"]["ambiguous"])
        self.assertEqual(readback["state"]["rpc_id_hits"], 2)
        self.assertEqual(self.count_calls("prompt"), 1)
        self.assertEqual(self.count_calls("cancel"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
