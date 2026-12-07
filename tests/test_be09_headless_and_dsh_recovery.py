"""BE-09 regressions: DSH bridge TLS/lag recovery, verify_delivery recovery, and headless tracks."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import urllib.error
import urllib.request

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))

from scripts import headless_desktop as desktop  # noqa: E402
from scripts.six_host_shared_pilot import make_test_plan  # noqa: E402
from tests import test_shared_task_start as start_fixture  # noqa: E402
from trisession import headless_coordinator as coordinator  # noqa: E402
from trisession import shared_pilot_steps as steps  # noqa: E402
from trisession import shared_task_start as start  # noqa: E402
from trisession.adapters import HostBridgeAdapter  # noqa: E402
from trisession.admin_auth import directory_physical_identity  # noqa: E402
from trisession.core import DomainError, digest, utcnow  # noqa: E402
from trisession.headless_job import HeadlessProcessResult  # noqa: E402

BRIDGE_PLUGIN = IMPL / "dsh-host-bridge" / "index.js"
NODE = os.environ.get("NODE_BINARY", "node")
OPENSSL = Path(r"C:\Program Files\Git\usr\bin\openssl.exe")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _envelope(delivery_id: str, *, workspace: str) -> dict:
    return {
        "host": "dsh-desktop",
        "account": "prod-acct",
        "workspace": workspace,
        "session_id": "prod-session",
        "task_id": "T-20261130-120000-abcdef",
        "attempt_no": 1,
        "dispatch_id": "T-20261130-120000-abcdef/dsh/a1",
        "delivery_id": delivery_id,
        "kind": "dispatch",
        "task_title": "BE-09 DSH bridge check",
        "task_role": "dsh",
        "write_scope": "scope:branch",
        "scope": "verify delayed event convergence and fixed TLS gate",
    }


_LAG_HARNESS = r"""
import { pathToFileURL } from 'node:url'
import { readFileSync, appendFileSync } from 'node:fs'

const pluginPath = process.argv[2]
const configPath = process.argv[3]
const config = JSON.parse(readFileSync(configPath, 'utf8'))
const callsPath = process.env.FAKE_CALLS
const lagMs = Number(process.env.FAKE_EVENT_LAG_MS || '0')
const queueMs = Number(process.env.FAKE_QUEUE_MS || '0')

function logCall(kind, data = {}) {
  try { appendFileSync(callsPath, JSON.stringify({ kind, at: Date.now(), ...data }) + '\n') } catch {}
}

let seq = 10
let counter = 0
const records = []
let queueItems = []

const sessionController = {
  async state(request) {
    if (queueMs > 0) logCall('state', { queueCount: queueItems.length })
    return { cursor: seq, active: true, running: false, queue: queueItems.slice(), pendingInput: [], sessionId: request.sessionId }
  },
  async events(request) {
    const through = Number.isSafeInteger(request?.throughSeq) ? request.throughSeq : seq
    const visible = records.filter((r) => r.seq <= through)
    logCall('events', { count: visible.length })
    return {
      records: visible.map((event) => ({ type: 'event', event })),
      hasMore: false,
      cursor: visible.length ? visible[visible.length - 1].seq : through,
    }
  },
  async prompt(request) {
    logCall('prompt', { requestId: request?.requestId })
    const publish = () => {
      queueItems = queueItems.filter((item) => item.rpcId !== request.requestId)
      seq += 1
      records.push({
        type: 'user/message',
        seq,
        time: Date.now(),
        surfaceOp: 'append',
        data: {
          role: 'user',
          id: 'msg-delayed-' + (++counter),
          content: request.content,
          source: { kind: 'user', rpcId: request.requestId },
        },
      })
    }
    if (queueMs > 0) {
      queueItems.push({ id: 'inbox-' + request.requestId, rpcId: request.requestId, placement: 'tail' })
      setTimeout(publish, queueMs)
    } else if (lagMs > 0) {
      setTimeout(publish, lagMs)
    } else {
      publish()
    }
    return { accepted: true }
  },
  async cancel() {
    logCall('cancel')
    return { accepted: true }
  },
}

const ctx = { sessionController, effect: (factory) => factory() }
const { apply } = await import(pathToFileURL(pluginPath).href)
apply(ctx, config)
"""


@unittest.skipUnless(shutil.which(NODE) and OPENSSL.is_file(), "Node.js and OpenSSL required")
class DshBridgeProductionGateAndLagTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be09-dsh-")
        self.root = Path(self._tmp.name)
        subprocess.run(
            [str(OPENSSL), "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
             "-nodes", "-keyout", str(self.root / "bridge.key"), "-out", str(self.root / "bridge.crt"),
             "-days", "1", "-subj", "/CN=127.0.0.1"],
            check=True, capture_output=True,
        )
        cert_pem = (self.root / "bridge.crt").read_text(encoding="ascii")
        self.pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert_pem)).hexdigest()
        (self.root / "bridge.token").write_text("be09-bridge-token", encoding="ascii")
        self.harness = self.root / "lag_harness.mjs"
        self.harness.write_text(_LAG_HARNESS, encoding="utf-8")
        self.procs: list[subprocess.Popen] = []

    def tearDown(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()
        self._tmp.cleanup()

    def _start_bridge(self, *, tls_required: bool, allow_real_delivery: bool | None,
                      env_allow: str | None = None, lag_ms: int = 0, queue_ms: int = 0,
                      session_rebind: bool = True, name: str = "b"):
        port = _free_port()
        calls = self.root / f"{name}-calls.jsonl"
        state_file = self.root / f"{name}-state.json"
        cfg = {
            "port": port,
            "token_file": str(self.root / "bridge.token"),
            "state_file": str(state_file),
            "host": "dsh-desktop",
            "account": "prod-acct",
            "workspace": str(self.root),
            "session_id": "prod-session",
            "host_version": "0.2.2-rc.5",
            "tls_required": tls_required,
            "session_rebind": session_rebind,
        }
        if allow_real_delivery is not None:
            cfg["allow_real_delivery"] = allow_real_delivery
        if tls_required:
            cfg["tls_cert_file"] = str(self.root / "bridge.crt")
            cfg["tls_key_file"] = str(self.root / "bridge.key")
        cfg_path = self.root / f"{name}-config.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

        env = {k: v for k, v in os.environ.items() if not k.startswith("TRISESSION_")}
        env["FAKE_CALLS"] = str(calls)
        env["FAKE_EVENT_LAG_MS"] = str(lag_ms)
        env["FAKE_QUEUE_MS"] = str(queue_ms)
        if env_allow is not None:
            env["TRISESSION_ALLOW_REAL_DELIVERY"] = env_allow
        proc = subprocess.Popen(
            [NODE, str(self.harness), str(BRIDGE_PLUGIN), str(cfg_path)],
            cwd=str(self.root), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.procs.append(proc)

        manifest = {
            "base_url": f"{'https' if tls_required else 'http'}://127.0.0.1:{port}",
            "token_file": "bridge.token",
            "host": "dsh-desktop",
            "account": "prod-acct",
            "workspace": str(self.root),
            "session_id": "prod-session",
            "capabilities": ["deliver", "readback", "stop"],
        }
        if tls_required:
            manifest["tls_cert_file"] = "bridge.crt"
            manifest["expected_cert_sha256"] = self.pin
        (self.root / "dsh.bridge.json").write_text(json.dumps(manifest), encoding="utf-8")
        adapter = HostBridgeAdapter("dsh", self.root, require_tls=tls_required)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and proc.poll() is None:
            health = adapter._request("GET", "/health", require_switch=False)
            if not health.get("error"):
                return port, adapter, calls
            time.sleep(0.05)
        raise AssertionError(f"bridge {name} failed to start: {proc.stderr.read().decode('utf-8', 'replace')}")

    def test_fixed_tls_and_delayed_native_event_converge_without_env_var(self):
        port, _, calls = self._start_bridge(
            tls_required=True, allow_real_delivery=True, env_allow=None, lag_ms=150, name="lag",
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cafile=str(self.root / "bridge.crt"))
        req = urllib.request.Request(
            f"https://127.0.0.1:{port}/deliver",
            data=json.dumps(_envelope("DEL-be09-lag-1", workspace=str(self.root))).encode("utf-8"),
            method="POST",
            headers={"Authorization": "Bearer be09-bridge-token", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            delivered = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(delivered.get("state"), "submitted", delivered)
        self.assertTrue(str(delivered.get("native_message_id") or "").startswith("msg-delayed-"), delivered)
        logged = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(sum(1 for item in logged if item["kind"] == "prompt"), 1)
        self.assertGreaterEqual(sum(1 for item in logged if item["kind"] == "events"), 2)

    def test_explicit_env_zero_and_non_tls_fail_closed_403(self):
        # 1) TRISESSION_ALLOW_REAL_DELIVERY=0 must deny even with tls_required=True & allow_real_delivery=True
        port_zero, _, calls_zero = self._start_bridge(
            tls_required=True, allow_real_delivery=True, env_allow="0", lag_ms=0, name="zero",
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cafile=str(self.root / "bridge.crt"))
        req = urllib.request.Request(
            f"https://127.0.0.1:{port_zero}/deliver",
            data=json.dumps(_envelope("DEL-be09-zero", workspace=str(self.root))).encode("utf-8"),
            method="POST",
            headers={"Authorization": "Bearer be09-bridge-token", "Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req, context=ctx, timeout=5)
        self.assertEqual(err.exception.code, 403)
        self.assertEqual(json.loads(err.exception.read())["error"], "real_delivery_disabled")
        self.assertFalse(calls_zero.exists())

        # 2) tls_required=False must deny even with allow_real_delivery=True and no env var
        port_plain, _, calls_plain = self._start_bridge(
            tls_required=False, allow_real_delivery=True, env_allow=None, lag_ms=0, name="plain",
        )
        req_plain = urllib.request.Request(
            f"http://127.0.0.1:{port_plain}/deliver",
            data=json.dumps(_envelope("DEL-be09-plain", workspace=str(self.root))).encode("utf-8"),
            method="POST",
            headers={"Authorization": "Bearer be09-bridge-token", "Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as err_plain:
            urllib.request.urlopen(req_plain, timeout=5)
        self.assertEqual(err_plain.exception.code, 403)
        self.assertEqual(json.loads(err_plain.exception.read())["error"], "real_delivery_disabled")
        self.assertFalse(calls_plain.exists())

        # 3) TRISESSION_ALLOW_REAL_DELIVERY=1 must NOT bypass tls_required=False or allow_real_delivery!=True
        port_env_plain, _, calls_env_plain = self._start_bridge(
            tls_required=False, allow_real_delivery=True, env_allow="1", lag_ms=0, name="env_plain",
        )
        req_env_plain = urllib.request.Request(
            f"http://127.0.0.1:{port_env_plain}/deliver",
            data=json.dumps(_envelope("DEL-be09-env-plain", workspace=str(self.root))).encode("utf-8"),
            method="POST",
            headers={"Authorization": "Bearer be09-bridge-token", "Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as err_env_plain:
            urllib.request.urlopen(req_env_plain, timeout=5)
        self.assertEqual(err_env_plain.exception.code, 403)
        self.assertEqual(json.loads(err_env_plain.exception.read())["error"], "real_delivery_disabled")
        self.assertFalse(calls_env_plain.exists())

        port_env_noconfig, _, calls_env_noconfig = self._start_bridge(
            tls_required=True, allow_real_delivery=None, env_allow="1", lag_ms=0, name="env_noconfig",
        )
        req_env_noconfig = urllib.request.Request(
            f"https://127.0.0.1:{port_env_noconfig}/deliver",
            data=json.dumps(_envelope("DEL-be09-env-noconfig", workspace=str(self.root))).encode("utf-8"),
            method="POST",
            headers={"Authorization": "Bearer be09-bridge-token", "Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as err_env_noconfig:
            urllib.request.urlopen(req_env_noconfig, context=ctx, timeout=5)
        self.assertEqual(err_env_noconfig.exception.code, 403)
        self.assertEqual(json.loads(err_env_noconfig.exception.read())["error"], "real_delivery_disabled")
        self.assertFalse(calls_env_noconfig.exists())

        # 4) Non-production TLS (session_rebind=False, not boundedPilot) must require env var
        port_norebind, _, calls_norebind = self._start_bridge(
            tls_required=True, allow_real_delivery=True, env_allow=None, session_rebind=False, name="norebind",
        )
        req_norebind = urllib.request.Request(
            f"https://127.0.0.1:{port_norebind}/deliver",
            data=json.dumps(_envelope("DEL-be09-norebind", workspace=str(self.root))).encode("utf-8"),
            method="POST",
            headers={"Authorization": "Bearer be09-bridge-token", "Content-Type": "application/json"},
        )
        with self.assertRaises(urllib.error.HTTPError) as err_norebind:
            urllib.request.urlopen(req_norebind, context=ctx, timeout=5)
        self.assertEqual(err_norebind.exception.code, 403)
        self.assertEqual(json.loads(err_norebind.exception.read())["error"], "real_delivery_disabled")
        self.assertFalse(calls_norebind.exists())

    def test_queued_readback_polls_until_durable_submitted_with_single_prompt(self):
        port, _, calls = self._start_bridge(
            tls_required=True, allow_real_delivery=True, env_allow=None, queue_ms=140, name="queue2sub",
        )
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cafile=str(self.root / "bridge.crt"))
        req = urllib.request.Request(
            f"https://127.0.0.1:{port}/deliver",
            data=json.dumps(_envelope("DEL-be09-queue-1", workspace=str(self.root))).encode("utf-8"),
            method="POST",
            headers={"Authorization": "Bearer be09-bridge-token", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            delivered = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(delivered.get("state"), "submitted", delivered)
        self.assertEqual(delivered.get("receipt", {}).get("detail"), "durable_user_message_mapped")
        logged = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(sum(1 for item in logged if item["kind"] == "prompt"), 1)
        self.assertGreaterEqual(sum(1 for item in logged if item["kind"] == "state" and item.get("queueCount") == 1), 1)
        self.assertGreaterEqual(sum(1 for item in logged if item["kind"] == "events"), 1)


class VerifyDeliveryRecoveryTests(unittest.TestCase):
    def test_advance_holds_unknown_dispatch_without_a_recoverable_native_attempt(self):
        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc, dep = fixture.service, fixture.deployment
        issuer = dep["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()
        dep["attempt_worktree"] = {"pilot_base": "a" * 40}
        fixture.draft["plan"] = {"codex": "Review", "dsh": "First worker", "opencode": "Second worker"}
        self.assertEqual(fixture.propose()["state"], "pending")
        committed = fixture.decide(fixture.card())
        self.assertEqual(committed["state"], "committed")
        task_id = committed["taskId"]
        dispatch_id = f"run-{task_id}-dispatch-dsh"
        with svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            steps.ensure_tables(conn)
            steps.begin(conn, step_id=dispatch_id, task_id=task_id, action="dispatch",
                        args={"roles": ["dsh"], "isolated_retry": {"expected_attempt": 0, "base": "a" * 40}})
            conn.execute("COMMIT")
        svc.store.record("fixture.summary_started", rows={
            "attempts": {"task_id": task_id, "role": "codex", "attempt_no": "1",
                         "state": "running", "write_state": "writing"},
            "branches": svc._branch_put(task_id, "codex", status="running", current_attempt="1"),
        })

        for label, current, attempt_fields in (
            ("a0, no attempt", "0", None),
            ("current attempt missing", "1", None),
            ("only a stale attempt", "2", {}),
            ("attempt without delivery identity", "1", {"delivery_id": ""}),
            ("headless attempt", "1", {"worktree_json": json.dumps({
                "dispatch_mode": "manual_wake", "execution_origin": "headless_cli",
            })}),
            ("attempt no longer awaits readback", "1", {"state": "claimed"}),
        ):
            with self.subTest(case=label):
                with svc.store.connect() as conn:
                    conn.execute("DELETE FROM attempts WHERE task_id=? AND role='dsh'", (task_id,))
                rows = {"branches": svc._branch_put(task_id, "dsh", status="pending" if current == "0" else "blocked",
                                                    current_attempt=current)}
                if attempt_fields is not None:
                    rows["attempts"] = {
                        "task_id": task_id, "role": "dsh", "attempt_no": "1", "state": "unknown",
                        "write_state": "unknown", "delivery_id": "DEL-fixture", **attempt_fields,
                    }
                svc.store.record("fixture.dispatch_unconfirmed", rows=rows)
                before = svc.store.rows("attempts", task_id=task_id)
                with (
                    patch.object(svc, "_execute_shared_pilot_step", wraps=svc._execute_shared_pilot_step) as step,
                    patch.object(svc.adapters, "verify") as verify,
                ):
                    for _ in range(3):
                        start.advance(svc, dep)
                step.assert_not_called()
                verify.assert_not_called()
                self.assertEqual(svc.store.rows("attempts", task_id=task_id), before)
                self.assertEqual(svc.branch(task_id, "opencode")["current_attempt"], "0")
                with svc.store.connect() as conn:
                    saved = conn.execute(
                        "SELECT step_id, state, result_json FROM shared_pilot_steps WHERE task_id=?", (task_id,),
                    ).fetchall()
                self.assertEqual([tuple(row) for row in saved], [(dispatch_id, "unknown", "{}")])

    def test_advance_recovers_unknown_dsh_dispatch_to_committed_and_resumes(self):
        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc = fixture.service
        parent = svc.store.db_path.parent.parent
        svc.store.root.rename(parent / "real")
        svc.store.root = parent / "real"
        svc.store.db_path = svc.store.root / "hub.sqlite3"
        dep = fixture.deployment
        issuer = dep["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()
        dep["attempt_worktree"] = {"pilot_base": "a" * 40}

        fixture.draft["plan"] = {"codex": "Review", "dsh": "Implement"}
        with svc.store.connect() as conn:
            conn.execute(
                "INSERT INTO bindings(role,harness,host,session_id,account,workspace,host_version,"
                "transport,verified,verified_at,revoked_at,generation) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("dsh", "dsh", "dsh-desktop", "dsh-sess", "acct", str(parent), "0.2.2-rc.5",
                 "mcp-claim", "1", utcnow(), "", "1"),
            )
        self.assertEqual(fixture.propose()["state"], "pending")
        committed = fixture.decide(fixture.card())
        self.assertEqual(committed["state"], "committed")
        task_id = committed["taskId"]

        dsh_ws = parent / "dsh-wt"
        dsh_ws.mkdir()
        physical = svc._require_workspace_physical_identity(str(dsh_ws))
        attempt = {
            "task_id": task_id, "role": "dsh", "attempt_no": "1",
            "dispatch_id": f"{task_id}/dsh/a1",
            "delivery_id": "DEL-abcdef0123456789abcdef01",
            "target_host": "dsh-desktop", "target_session_id": "dsh-sess",
            "target_workspace": str(dsh_ws), "binding_generation": "1",
            "target_workspace_real": physical["realPath"],
            "target_workspace_dev": str(physical["device"]),
            "target_workspace_ino": str(physical["inode"]),
            "state": "unknown", "write_state": "unknown",
            "worktree_json": "",
        }
        svc.store.record(
            "attempt.unknown",
            rows={
                "attempts": attempt,
                "branches": svc._branch_put(task_id, "dsh", status="blocked", current_attempt="1", blocker="unknown"),
            },
            task_id=task_id, role="dsh",
        )
        disp_step_id = f"run-{task_id}-dispatch-dsh"
        disp_args = {"roles": ["dsh"], "isolated_retry": {"expected_attempt": 0, "base": "a" * 40}}
        with svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            steps.ensure_tables(conn)
            info = steps.begin(conn, step_id=disp_step_id, task_id=task_id, action="dispatch", args=disp_args)
            steps.note_unknown(conn, step_id=disp_step_id, fingerprint=info["argsSha256"],
                               result={"ok": False, "role": "dsh", "phase": "unknown"})
            conn.execute("COMMIT")

        receipt = {
            "delivery_id": attempt["delivery_id"],
            "dispatch_id": attempt["dispatch_id"],
            "task_id": task_id,
            "attempt_no": 1,
            "host": "dsh-desktop",
            "session_id": "dsh-sess",
            "account": "acct",
            "workspace": str(parent),
        }
        # First tick: still inconclusive -> remains unknown cleanly
        with patch.object(svc.adapters, "verify", return_value={"state": "unknown", "detail": "lagging"}):
            start.advance(svc, dep)
        self.assertEqual(svc.attempt(task_id, "dsh", 1)["state"], "unknown")
        with svc.store.connect() as conn:
            row = conn.execute("SELECT state FROM shared_pilot_steps WHERE step_id=?", (disp_step_id,)).fetchone()
            self.assertEqual(row[0], "unknown")

        # Second tick: native receipt recovered -> verify_delivery & dispatch both commit and advance resumes to codex
        with patch.object(svc.adapters, "verify", return_value={"state": "delivered", "receipt": receipt}), \
             patch.object(svc, "_shared_codex_summary_root", return_value=parent), \
             patch.object(svc, "dispatch", return_value={"ok": True}) as codex_dispatch:
            start.advance(svc, dep)
        codex_dispatch.assert_called_once()
        self.assertEqual(svc.attempt(task_id, "dsh", 1)["state"], "delivered")
        self.assertEqual(svc.branch(task_id, "dsh")["status"], "running")
        with svc.store.connect() as conn:
            rows = dict(conn.execute(
                "SELECT step_id,state FROM shared_pilot_steps WHERE task_id=?", (task_id,),
            ).fetchall())
        self.assertEqual(rows[disp_step_id], "committed")
        self.assertEqual(rows[f"run-{task_id}-verify_delivery-dsh-r2"], "committed")

    def test_verify_delivery_step_rollback_preserves_unknown_then_recovers_and_allows_claim_handback(self):
        import sqlite3
        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc = fixture.service
        parent = svc.store.db_path.parent.parent
        svc.store.root.rename(parent / "real")
        svc.store.root = parent / "real"
        svc.store.db_path = svc.store.root / "hub.sqlite3"
        dep = fixture.deployment
        issuer = dep["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()
        dep["attempt_worktree"] = {"pilot_base": "a" * 40}

        fixture.draft["plan"] = {"codex": "Review", "dsh": "Implement"}
        with svc.store.connect() as conn:
            conn.execute(
                "INSERT INTO bindings(role,harness,host,session_id,account,workspace,host_version,"
                "transport,verified,verified_at,revoked_at,generation) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("dsh", "dsh", "dsh-desktop", "dsh-sess", "acct", str(parent), "0.2.2-rc.5",
                 "mcp-claim", "1", utcnow(), "", "1"),
            )
        self.assertEqual(fixture.propose()["state"], "pending")
        committed = fixture.decide(fixture.card())
        self.assertEqual(committed["state"], "committed")
        task_id = committed["taskId"]

        codex_ws = parent / "codex-summary"
        codex_ws.mkdir()
        dsh_ws = parent / "dsh-wt"
        dsh_ws.mkdir()
        with svc.store.connect() as conn:
            conn.execute("UPDATE bindings SET workspace=? WHERE role='codex'", (str(codex_ws),))
            conn.execute("UPDATE bindings SET workspace=? WHERE role='dsh'", (str(dsh_ws),))
        physical = svc._require_workspace_physical_identity(str(dsh_ws))
        del_id = "DEL-" + digest({"dispatch": f"{task_id}/dsh/a1"})[:24]
        attempt = {
            "task_id": task_id, "role": "dsh", "attempt_no": "1",
            "dispatch_id": f"{task_id}/dsh/a1", "delivery_id": del_id,
            "target_host": "dsh-desktop", "target_session_id": "dsh-sess",
            "target_workspace": str(dsh_ws), "binding_generation": "1",
            "target_workspace_real": physical["realPath"],
            "target_workspace_dev": str(physical["device"]),
            "target_workspace_ino": str(physical["inode"]),
            "state": "unknown", "write_state": "unknown", "worktree_json": "",
        }
        svc.store.record(
            "attempt.unknown",
            rows={
                "attempts": attempt,
                "branches": svc._branch_put(task_id, "dsh", status="blocked", current_attempt="1", blocker="unknown"),
            },
            task_id=task_id, role="dsh",
        )
        disp_step_id = f"run-{task_id}-dispatch-dsh"
        disp_args = {"roles": ["dsh"], "isolated_retry": {"expected_attempt": 0, "base": "a" * 40}}
        with svc.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            steps.ensure_tables(conn)
            info = steps.begin(conn, step_id=disp_step_id, task_id=task_id, action="dispatch", args=disp_args)
            steps.note_unknown(conn, step_id=disp_step_id, fingerprint=info["argsSha256"],
                               result={"ok": False, "role": "dsh", "phase": "unknown"})
            conn.execute("COMMIT")

        receipt = {
            "delivery_id": del_id, "dispatch_id": attempt["dispatch_id"],
            "task_id": task_id, "attempt_no": 1, "host": "dsh-desktop",
            "session_id": "dsh-sess", "account": "acct", "workspace": str(dsh_ws),
        }
        orig_finish = steps.finish
        fail_dispatch_finish = True

        def faulty_finish(conn, *, step_id, fingerprint, state, result):
            if fail_dispatch_finish and step_id == disp_step_id:
                raise sqlite3.OperationalError("simulated mid-commit crash on original dispatch step")
            return orig_finish(conn, step_id=step_id, fingerprint=fingerprint, state=state, result=result)

        # Simulate crash between attempt commit & dispatch step commit: ENTIRE tx must roll back!
        with patch.object(steps, "finish", side_effect=faulty_finish), \
             patch.object(svc.adapters, "verify", return_value={"state": "delivered", "receipt": receipt}):
            start.advance(svc, dep)

        att_after_crash = svc.attempt(task_id, "dsh", 1)
        self.assertEqual(att_after_crash["state"], "unknown")
        self.assertEqual(att_after_crash["delivery_id"], del_id)
        self.assertEqual(svc.branch(task_id, "dsh")["status"], "blocked")
        with svc.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT state FROM shared_pilot_steps WHERE step_id=?", (disp_step_id,)).fetchone()[0], "unknown")
            self.assertEqual(conn.execute("SELECT count(*) FROM consumed_grants WHERE action='verify_delivery'").fetchone()[0], 0)

        # Next advance succeeds atomically with same delivery_id & same a1, zero extra dispatch!
        fail_dispatch_finish = False
        with patch.object(svc.adapters, "verify", return_value={"state": "delivered", "receipt": receipt}) as verify_mock, \
             patch.object(svc, "_shared_codex_summary_root", return_value=parent), \
             patch.object(svc, "dispatch", return_value={"ok": True}) as codex_dispatch:
            start.advance(svc, dep)
        verify_mock.assert_called_once()
        codex_dispatch.assert_called_once()
        self.assertEqual(svc.attempt(task_id, "dsh", 1)["state"], "delivered")
        self.assertEqual(svc.attempt(task_id, "dsh", 1)["delivery_id"], del_id)
        self.assertEqual(svc.branch(task_id, "dsh")["status"], "running")
        with svc.store.connect() as conn:
            rows = dict(conn.execute("SELECT step_id,state FROM shared_pilot_steps WHERE task_id=?", (task_id,)).fetchall())
            self.assertEqual(conn.execute("SELECT count(*) FROM consumed_grants WHERE action='verify_delivery'").fetchone()[0], 1)
        self.assertEqual(rows[disp_step_id], "committed")
        self.assertEqual(rows[f"run-{task_id}-verify_delivery-dsh-r2"], "committed")

        # Duplicate verify step call replays cleanly without re-invoking adapters.verify
        with patch.object(svc.adapters, "verify") as dup_verify:
            dup = svc._execute_shared_pilot_step(
                {"op": "shared_pilot_step", "step_id": f"run-{task_id}-verify_delivery-dsh-r2",
                 "task_id": task_id, "action": "verify_delivery", "payload": {"role": "dsh"}},
                dep,
            )
        dup_verify.assert_not_called()
        self.assertTrue(dup["ok"])
        self.assertEqual(dup["state"], "committed")

        # Verify task recovery allows claim and handback on same dsh a1 via MCP endpoints
        endpoint = {
            "endpointId": "dsh",
            "hostType": "dsh",
            "sessionKey": "dsh",
            "sessionId": "dsh-sess",
            "host": "dsh-desktop",
            "workspace": str(dsh_ws),
            "roots": [str(dsh_ws)],
            "account": "acct",
        }
        claimed = svc.claim_mcp_task(endpoint=endpoint, task_id=task_id, expected_binding_generation="1")
        self.assertEqual(claimed["attempt"], 1)
        self.assertEqual(claimed["state"], "claimed")
        artifact = dsh_ws / "dsh_out.txt"
        artifact.write_text("ok", encoding="utf-8")
        art_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
        handback = svc.submit_mcp_result(
            endpoint=endpoint,
            task_id=task_id,
            claim_receipt_id=claimed["claimReceiptId"],
            summary="DSH a1 recovered and completed",
            artifacts=[{"path": str(artifact), "sha256": art_sha}],
            evidence=[{"path": str(artifact), "sha256": art_sha}],
            assertions=[{"name": "dsh_recovered", "passed": True}],
            expected_binding_generation="1",
        )
        self.assertTrue(handback["ok"], handback)
        self.assertEqual(handback["readback"]["state"], "accepted")
        self.assertEqual(svc.branch(task_id, "dsh")["status"], "handed_back")
        self.assertEqual(svc.attempt(task_id, "dsh", 1)["delivery_id"], del_id)

    def _setup_isolated_dsh_fixture(self):
        from trisession import attempt_worktree as aw

        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc = fixture.service
        parent = svc.store.db_path.parent.parent
        svc.store.root.rename(parent / "real")
        svc.store.root = parent / "real"
        svc.store.db_path = svc.store.root / "hub.sqlite3"
        dep = fixture.deployment
        issuer = dep["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()

        main_repo = parent / "main_repo"
        staging_repo = parent / "staging_repo.git"
        worktree_parent = parent / "wt_parent"
        codex_ws = parent / "codex-summary"
        dsh_ws = parent / "dsh-host-ws"
        for d in (main_repo, staging_repo, worktree_parent, codex_ws, dsh_ws):
            d.mkdir(parents=True)
        aw._git(staging_repo, "init", "--bare")
        blob = aw._git(staging_repo, "hash-object", "-w", "--stdin", data=b"base\n").decode("ascii").strip()
        tree = aw._git(staging_repo, "mktree", data=f"100644 blob {blob}\tREADME.md\n".encode("ascii")).decode("ascii").strip()
        base_oid = aw._git(staging_repo, "commit-tree", tree, data=b"base commit\n").decode("ascii").strip()
        aw._git(staging_repo, "update-ref", "refs/heads/pilot-base", base_oid)

        cfg_file = parent / "deployment.json"
        cfg_file.write_text("{}", encoding="utf-8")
        dep["config_path"] = str(cfg_file)
        dep["state_root"] = str(parent)
        dep["service_sid"] = "S-1-5-21-100-100-100-501"
        dep["dsh_medium_client_sid"] = fixture.sid
        dep["attempt_worktree"] = {
            "main_repo": str(main_repo.resolve()),
            "staging_repo": str(staging_repo.resolve()),
            "worktree_parent": str(worktree_parent.resolve()),
            "pilot_base": base_oid,
        }
        fixture.draft["baseCommit"] = base_oid
        fixture.draft["plan"] = {"codex": "Review", "dsh": "Implement"}
        with svc.store.connect() as conn:
            conn.execute("UPDATE bindings SET workspace=? WHERE role='codex'", (str(codex_ws),))
            conn.execute(
                "INSERT INTO bindings(role,harness,host,session_id,account,workspace,host_version,"
                "transport,verified,verified_at,revoked_at,generation,evidence_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("dsh", "dsh", "dsh-desktop", "dsh-sess", "acct", str(dsh_ws), "0.2.2-rc.5",
                 "mcp-claim", "1", utcnow(), "", "1", json.dumps({"method": "tls13-pinned-dsh-health"})),
            )
        self.assertEqual(fixture.propose()["state"], "pending")
        committed = fixture.decide(fixture.card())
        self.assertEqual(committed["state"], "committed")
        return fixture, svc, dep, committed["taskId"], parent, main_repo, staging_repo, worktree_parent, base_oid

    def test_first_delivery_atomic_step_commit_and_interrupted_delivered_recovery_with_sealed_acl(self):
        from contextlib import contextmanager
        import sqlite3
        from trisession import worktree_acl as acl_mod

        fixture, svc, dep, task_id, parent, main_repo, staging_repo, worktree_parent, base_oid = self._setup_isolated_dsh_fixture()

        real_acl = acl_mod.WindowsWorktreeAcl(dep["service_sid"], dep["dsh_medium_client_sid"])
        dacl_store: dict[str, tuple[str, bool, list[tuple[str, int, int]]]] = {}
        corrupted_paths: set[str] = set()
        counters = {"activate": 0, "seal": 0, "seal_with_handles": 0, "verify": 0}
        orig_open = acl_mod._open
        orig_activate = real_acl.activate
        orig_seal = real_acl.seal
        orig_verify = real_acl.verify

        class HandleBox:
            def __init__(self, key: str, raw_handle):
                self.key = key
                self.raw_handle = raw_handle

        @contextmanager
        def tracked_open(path, *, access, share=acl_mod._FILE_SHARE_READ | acl_mod._FILE_SHARE_WRITE):
            if share == acl_mod._FILE_SHARE_READ:
                # Exercise genuine Windows sharing conflict check in _check_no_writers
                with orig_open(path, access=access, share=share) as (raw_h, is_dir):
                    yield HandleBox(os.path.normcase(os.path.abspath(str(path))), raw_h), is_dir
            else:
                with orig_open(path, access=acl_mod._READ_CONTROL, share=share) as (raw_h, is_dir):
                    yield HandleBox(os.path.normcase(os.path.abspath(str(path))), raw_h), is_dir

        def fake_assert_identity(handle, expected, path):
            raw = handle.raw_handle if isinstance(handle, HandleBox) else handle
            return acl_mod._K32 and orig_assert_identity(raw, expected, path)

        orig_assert_identity = acl_mod._assert_handle_identity

        def fake_set_acl(handle, entries):
            key = handle.key if isinstance(handle, HandleBox) else str(handle)
            dacl_store[key] = (acl_mod._ADMINS, True, sorted(entries))

        def fake_read_acl(handle):
            key = handle.key if isinstance(handle, HandleBox) else str(handle)
            if key in corrupted_paths:
                return (dep["dsh_medium_client_sid"], True, [])
            if key not in dacl_store:
                is_dir = os.path.isdir(key)
                is_root = os.path.normcase(os.path.dirname(key)) == os.path.normcase(str(worktree_parent))
                return (acl_mod._ADMINS, True, real_acl._expected_entries(is_dir, writable=False, root=is_root))
            return dacl_store[key]

        def tracked_activate(path, *, expected_root=None):
            counters["activate"] += 1
            return orig_activate(path, expected_root=expected_root)

        def tracked_seal(path, *, require_no_write_handles=False, expected_root=None):
            counters["seal"] += 1
            if require_no_write_handles:
                counters["seal_with_handles"] += 1
            return orig_seal(path, require_no_write_handles=require_no_write_handles, expected_root=expected_root)

        def tracked_verify(path, *, writable, expected_root):
            counters["verify"] += 1
            return orig_verify(path, writable=writable, expected_root=expected_root)

        del_id = "DEL-" + digest({"dispatch": f"{task_id}/dsh/a1"})[:24]
        disp_step_id = f"run-{task_id}-dispatch-dsh"
        receipt = {
            "delivery_id": del_id,
            "dispatch_id": f"{task_id}/dsh/a1",
            "task_id": task_id,
            "attempt_no": 1,
            "host": "dsh-desktop",
            "session_id": "dsh-sess",
            "account": "acct",
            "workspace": str(parent / "dsh-host-ws"),
        }

        orig_finish = steps.finish

        def deliver_for_role(_harness, _session_key, envelope):
            rec = {
                "delivery_id": envelope["delivery_id"],
                "dispatch_id": envelope["dispatch_id"],
                "task_id": envelope["task_id"],
                "attempt_no": envelope["attempt_no"],
                "host": envelope["host"],
                "session_id": envelope["session_id"],
                "account": envelope.get("account", ""),
                "workspace": envelope["workspace"],
            }
            if envelope.get("execution_workspace"):
                rec["execution_workspace"] = envelope["execution_workspace"]
            return {"state": "delivered", "delivery_id": envelope["delivery_id"], "receipt": rec}

        def crash_on_dispatch_step(conn, *, step_id, fingerprint, state, result):
            if step_id == disp_step_id and state == "committed":
                raise sqlite3.OperationalError("simulated crash during atomic first-delivery step commit")
            return orig_finish(conn, step_id=step_id, fingerprint=fingerprint, state=state, result=result)

        def is_tree_writable(root_path: Path, expected_identity: tuple[int, int]) -> bool:
            try:
                orig_verify(root_path, writable=True, expected_root=expected_identity)
                return True
            except PermissionError:
                return False

        def is_tree_sealed(root_path: Path, expected_identity: tuple[int, int]) -> bool:
            try:
                orig_verify(root_path, writable=False, expected_root=expected_identity)
                return True
            except PermissionError:
                return False

        with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}), \
             patch("trisession.admin_auth.verify_protected_path", return_value=True), \
             patch("trisession.worktree_acl._open", tracked_open), \
             patch("trisession.worktree_acl._assert_handle_identity", fake_assert_identity), \
             patch("trisession.worktree_acl._set_acl", fake_set_acl), \
             patch("trisession.worktree_acl._read_acl", fake_read_acl), \
             patch.object(real_acl, "_prepare"), \
             patch.object(real_acl, "require_protected"), \
             patch.object(real_acl, "activate", tracked_activate), \
             patch.object(real_acl, "seal", tracked_seal), \
             patch.object(real_acl, "verify", tracked_verify), \
             patch("trisession.worktree_acl.WindowsWorktreeAcl", return_value=real_acl), \
             patch.object(svc.adapters, "transport", return_value="bridge"), \
             patch.object(svc.adapters, "probe", return_value=[]), \
             patch.object(svc.adapters, "worktree_idle", return_value=True), \
             patch.object(svc.adapters, "deliver", side_effect=deliver_for_role) as deliver_mock:
            # Dispatch codex controller first, then exercise DSH first delivery
            start.advance(svc, dep)
            self.assertEqual(deliver_mock.call_count, 0)
            codex_att = svc.attempt(task_id, "codex", 1)
            self.assertEqual(codex_att["detail"], "coordinator_aggregate")
            self.assertEqual(codex_att["write_state"], "not_delivered")
            # 1) Crash inside atomic first-delivery step commit MUST roll back attempt.delivery + step together
            with patch.object(steps, "finish", side_effect=crash_on_dispatch_step):
                with self.assertRaises(sqlite3.OperationalError):
                    start._advance_task(svc, dep, task_id, svc.task(task_id)["status"], "none", "")
            self.assertEqual(deliver_mock.call_count, 1)
            crashed_attempt = svc.attempt(task_id, "dsh", 1)
            self.assertEqual(crashed_attempt["state"], "delivering")
            self.assertEqual(svc.branch(task_id, "dsh")["status"], "delivering")
            with svc.store.connect() as conn:
                self.assertEqual(conn.execute("SELECT state FROM shared_pilot_steps WHERE step_id=?", (disp_step_id,)).fetchone()[0], "unknown")

            # 2) Simulate previously split interrupted state (attempt=delivered, branch=running, step=unknown, startup-sealed ACL)
            wt_root = Path(crashed_attempt["target_workspace"])
            wt_frozen = (int(crashed_attempt["target_workspace_dev"]), int(crashed_attempt["target_workspace_ino"]))
            real_acl.seal(wt_root, expected_root=wt_frozen)
            receipt["execution_workspace"] = str(wt_root)
            delivered_row = dict(crashed_attempt, state="delivered", write_state="writing", detail="prior delivered", updated_at=utcnow())
            svc.store.record(
                "attempt.delivery",
                rows={"attempts": delivered_row, "branches": svc._branch_put(task_id, "dsh", status="running", blocker="")},
                task_id=task_id, role="dsh", actor="codex",
            )

            # Negative check: without an unknown dispatch step, verify_delivery must still reject delivered/running
            with svc.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE shared_pilot_steps SET state='committed' WHERE step_id=?", (disp_step_id,))
                conn.execute("COMMIT")
            with self.assertRaises(DomainError) as not_blocked_err:
                svc.verify_delivery(task_id=task_id, role="dsh")
            self.assertEqual(not_blocked_err.exception.code, "not_blocked")
            with svc.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("UPDATE shared_pilot_steps SET state='unknown' WHERE step_id=?", (disp_step_id,))
                conn.execute("COMMIT")

            # Restart recovery with original delivery_id + zero extra POST commits both steps and moves past DSH dispatch
            with patch.object(svc.adapters, "verify", return_value={"state": "delivered", "receipt": receipt}) as verify_mock:
                start.advance(svc, dep)
            self.assertEqual(deliver_mock.call_count, 1)
            verify_mock.assert_called_once()
            with svc.store.connect() as conn:
                self.assertEqual(conn.execute("SELECT state FROM shared_pilot_steps WHERE step_id=?", (disp_step_id,)).fetchone()[0], "committed")

            # 3) Sealed ACL 2-phase claim gate
            wt_key = os.path.normcase(str(wt_root))
            self.assertTrue(is_tree_sealed(wt_root, wt_frozen))
            self.assertFalse(is_tree_writable(wt_root, wt_frozen))
            endpoint = {
                "endpointId": "dsh", "hostType": "dsh", "sessionKey": "dsh",
                "sessionId": "dsh-sess", "host": "dsh-desktop",
                "workspace": str(parent / "dsh-host-ws"),
                "roots": [str(parent / "dsh-host-ws")], "account": "acct",
            }

            # 3a) No proof consumer -> rejected without calling activate
            act_before = counters["activate"]
            with self.assertRaises(DomainError) as unapproved_err:
                svc.claim_mcp_task(endpoint=endpoint, task_id=task_id, expected_binding_generation="1")
            self.assertEqual(unapproved_err.exception.code, "worktree_acl_sealed")
            self.assertEqual(counters["activate"], act_before)
            self.assertTrue(is_tree_sealed(wt_root, wt_frozen))

            # 3b) Corrupted ACL -> rejected without calling activate
            corrupted_paths.add(wt_key)
            with svc._with_proof_consumer(lambda conn: None):
                with self.assertRaises(DomainError) as corrupt_err:
                    svc.claim_mcp_task(endpoint=endpoint, task_id=task_id, expected_binding_generation="1")
            self.assertEqual(corrupt_err.exception.code, "worktree_acl_unverified")
            self.assertEqual(counters["activate"], act_before)
            corrupted_paths.clear()

            # 3c) T1 proof/commit failure MUST NOT call activate; ACL & DB remain cleanly at sealed delivered
            def abort_t1_tx(_conn):
                raise RuntimeError("simulated T1 proof/commit failure")

            with svc._with_proof_consumer(abort_t1_tx):
                with self.assertRaises(RuntimeError):
                    svc.claim_mcp_task(endpoint=endpoint, task_id=task_id, expected_binding_generation="1")
            self.assertEqual(counters["activate"], act_before)
            self.assertTrue(is_tree_sealed(wt_root, wt_frozen))
            self.assertIsNone(svc._attempt_receipt(task_id, "dsh", 1, "claim", "accepted"))
            self.assertEqual(svc.attempt(task_id, "dsh", 1)["state"], "delivered")

            # 3d) Activation failure with real open write handle inside worktree MUST conservatively hold via _hold_manual_worktree
            held_file = wt_root / "held_open.txt"
            held_file.write_text("open handle check\n", encoding="utf-8")
            seal_handles_before = counters["seal_with_handles"]
            with held_file.open("a", encoding="utf-8"):
                # Force T2 DB commit failure after activate while a Windows write handle is open
                orig_store_record = svc.store.record

                def fail_on_t2_commit(etype, **kw):
                    if etype == "task.claimed":
                        raise sqlite3.OperationalError("simulated T2 failure with open write handle")
                    return orig_store_record(etype, **kw)

                with patch.object(svc.store, "record", side_effect=fail_on_t2_commit):
                    with svc._with_proof_consumer(lambda conn: None):
                        with self.assertRaises(DomainError) as hold_err:
                            svc.claim_mcp_task(endpoint=endpoint, task_id=task_id, expected_binding_generation="1")
                self.assertEqual(hold_err.exception.code, "worktree_claim_activation_unverified")
            self.assertGreater(counters["seal_with_handles"], seal_handles_before)
            held_att = svc.attempt(task_id, "dsh", 1)
            self.assertEqual(held_att["state"], "needs_verification")
            self.assertEqual(held_att["write_state"], "unknown")
            self.assertEqual(svc.branch(task_id, "dsh")["status"], "blocked")
            self.assertTrue(is_tree_sealed(wt_root, wt_frozen))
            self.assertFalse(is_tree_writable(wt_root, wt_frozen))
            held_file.unlink()

            # Restore sealed delivered state (simulating verified recovery) before clean 2-phase claim & handback
            with svc.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM receipts WHERE task_id=? AND role='dsh' AND kind='claim'", (task_id,))
                conn.execute(
                    "UPDATE attempts SET state='delivered', write_state='writing' WHERE task_id=? AND role='dsh' AND attempt_no='1'",
                    (task_id,),
                )
                conn.execute(
                    "UPDATE branches SET status='running', blocker='' WHERE task_id=? AND role='dsh'",
                    (task_id,),
                )
                conn.execute("COMMIT")

            # 3e) Clean 2-phase claim: T1 persists claim_activating + receipt BEFORE activate -> T2 commits delivered/writing
            phase_order: list[str] = []
            orig_service_record = svc._record

            def spy_t1_record(etype, **kw):
                if etype == "worktree.claim_activating":
                    phase_order.append("T1_claim_activating")
                return orig_service_record(etype, **kw)

            def spy_activate(path, *, expected_root=None):
                phase_order.append("ACL_activate")
                return tracked_activate(path, expected_root=expected_root)

            with patch.object(svc, "_record", side_effect=spy_t1_record), \
                 patch.object(real_acl, "activate", spy_activate), \
                 svc._with_proof_consumer(lambda conn: None):
                claimed = svc.claim_mcp_task(endpoint=endpoint, task_id=task_id, expected_binding_generation="1")
            self.assertEqual(phase_order, ["T1_claim_activating", "ACL_activate"])
            self.assertEqual(claimed["state"], "claimed")
            self.assertEqual(claimed["attempt"], 1)
            self.assertTrue(is_tree_writable(wt_root, wt_frozen))
            self.assertEqual(svc.attempt(task_id, "dsh", 1)["write_state"], "writing")
            self.assertEqual(svc.branch(task_id, "dsh")["status"], "running")

            # Duplicate claim fails closed while maintaining write lock if ACL was resealed after restart
            real_acl.seal(wt_root, expected_root=wt_frozen)
            with self.assertRaises(DomainError) as resealed_dup:
                svc.claim_mcp_task(endpoint=endpoint, task_id=task_id, expected_binding_generation="1")
            self.assertEqual(resealed_dup.exception.code, "worktree_acl_sealed")
            self.assertEqual(svc.attempt(task_id, "dsh", 1)["write_state"], "writing")
            real_acl.activate(wt_root, expected_root=wt_frozen)

            # Write inside real isolated Git worktree and complete submit_mcp_result on exact same a1 & delivery_id
            out_file = wt_root / "dsh_isolated_fix.txt"
            out_file.write_text("fixed on isolated a1\n", encoding="utf-8")
            out_sha = hashlib.sha256(out_file.read_bytes()).hexdigest()
            handback = svc.submit_mcp_result(
                endpoint=endpoint,
                task_id=task_id,
                claim_receipt_id=claimed["claimReceiptId"],
                summary="DSH isolated a1 recovered and pinned",
                artifacts=[{"path": str(out_file), "sha256": out_sha}],
                evidence=[{"path": str(out_file), "sha256": out_sha}],
                assertions=[{"name": "dsh_isolated_recovered", "passed": True}],
                expected_binding_generation="1",
            )
            self.assertTrue(handback["ok"], handback)
            self.assertEqual(handback["readback"]["state"], "accepted")
            self.assertTrue(is_tree_sealed(wt_root, wt_frozen))
            self.assertFalse(is_tree_writable(wt_root, wt_frozen))
            final_attempt = svc.attempt(task_id, "dsh", 1)
            self.assertEqual(final_attempt["delivery_id"], del_id)
            meta_after = json.loads(final_attempt["worktree_json"])
            self.assertRegex(meta_after.get("commit", ""), r"^[0-9a-f]{40}$")
            self.assertNotEqual(meta_after["commit"], base_oid)

    def test_dsh_claim_current_state_separated_across_all_three_entries(self):
        from contextlib import closing
        import sqlite3
        from trisession import worktree_acl as acl_mod
        from trisession.approval import ApprovalQueue, register_connection
        from trisession.mcp_server import ToolServer

        CLAIM = "trisession_claim_task"
        fixture, svc, dep, task_id, parent, main_repo, staging_repo, worktree_parent, base_oid = (
            self._setup_isolated_dsh_fixture()
        )
        real_acl = acl_mod.WindowsWorktreeAcl(dep["service_sid"], dep["dsh_medium_client_sid"])
        dacl_store: dict[str, tuple[str, bool, list[tuple[str, int, int]]]] = {}
        orig_activate = real_acl.activate
        orig_seal = real_acl.seal
        orig_verify = real_acl.verify

        def fake_set_acl(handle, entries):
            key = os.path.normcase(os.path.abspath(str(handle)))
            dacl_store[key] = (acl_mod._ADMINS, True, sorted(entries))

        def fake_read_acl(handle):
            key = os.path.normcase(os.path.abspath(str(handle)))
            if key not in dacl_store:
                is_dir = os.path.isdir(key)
                is_root = os.path.normcase(os.path.dirname(key)) == os.path.normcase(str(worktree_parent))
                return (acl_mod._ADMINS, True, real_acl._expected_entries(is_dir, writable=False, root=is_root))
            return dacl_store[key]

        def is_tree_writable(root_path: Path, expected_identity: tuple[int, int]) -> bool:
            try:
                orig_verify(root_path, writable=True, expected_root=expected_identity)
                return True
            except PermissionError:
                return False

        def is_tree_sealed(root_path: Path, expected_identity: tuple[int, int]) -> bool:
            try:
                orig_verify(root_path, writable=False, expected_root=expected_identity)
                return True
            except PermissionError:
                return False

        dsh_ws = parent / "dsh-host-ws"
        proof_db = parent / "approval_proofs.sqlite3"
        proof_db.touch()
        conn_id = "conn-dsh-claim-sep"
        cred = "a" * 64
        del_id = "DEL-" + digest({"dispatch": f"{task_id}/dsh/a1"})[:24]

        def deliver_for_role(_harness, _session_key, envelope):
            rec = {
                "delivery_id": envelope["delivery_id"],
                "dispatch_id": envelope["dispatch_id"],
                "task_id": envelope["task_id"],
                "attempt_no": envelope["attempt_no"],
                "host": envelope["host"],
                "session_id": envelope["session_id"],
                "account": envelope.get("account", ""),
                "workspace": envelope["workspace"],
            }
            if envelope.get("execution_workspace"):
                rec["execution_workspace"] = envelope["execution_workspace"]
            return {"state": "delivered", "delivery_id": envelope["delivery_id"], "receipt": rec}

        with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}), \
             patch("trisession.admin_auth.verify_protected_path", return_value=True), \
             patch("trisession.worktree_acl._open", side_effect=lambda p, **_kw: __import__("contextlib").nullcontext((p, os.path.isdir(p)))), \
             patch("trisession.worktree_acl._assert_handle_identity"), \
             patch("trisession.worktree_acl._set_acl", fake_set_acl), \
             patch("trisession.worktree_acl._read_acl", fake_read_acl), \
             patch.object(real_acl, "_prepare"), \
             patch.object(real_acl, "require_protected"), \
             patch("trisession.worktree_acl.WindowsWorktreeAcl", return_value=real_acl), \
             patch.object(svc.adapters, "transport", return_value="bridge"), \
             patch.object(svc.adapters, "probe", return_value=[]), \
             patch.object(svc.adapters, "worktree_idle", return_value=True), \
             patch.object(svc.adapters, "deliver", side_effect=deliver_for_role):
            start.advance(svc, dep)
            start.advance(svc, dep)
            dsh_attempt = svc.attempt(task_id, "dsh", 1)
            wt_root = Path(dsh_attempt["target_workspace"])
            wt_frozen = (int(dsh_attempt["target_workspace_dev"]), int(dsh_attempt["target_workspace_ino"]))
            real_acl.seal(wt_root, expected_root=wt_frozen)
            self.assertTrue(is_tree_sealed(wt_root, wt_frozen))

            config_dir = parent / "config"
            (config_dir / "mcp").mkdir(parents=True, exist_ok=True)
            endpoint = {
                "endpointId": "dsh",
                "hostType": "dsh",
                "sessionKey": "dsh",
                "sessionId": "dsh-sess",
                "host": "dsh-desktop",
                "workspace": str(dsh_ws),
                "roots": [str(wt_root), str(dsh_ws), str(parent)],
                "account": "acct",
                "allowedClientSids": [dep["dsh_medium_client_sid"]],
                "proofDb": str(proof_db),
            }
            (config_dir / "mcp" / "dsh.json").write_text(json.dumps(endpoint), encoding="utf-8")
            server = ToolServer(
                svc.store.root, config_dir, "dsh",
                source="real", mode="native",
                expected_session_id="dsh-sess", expected_workspace=str(dsh_ws),
                proof_db=proof_db, expected_conv_digest="d" * 64,
                _coordinator_service=svc, _caller_token=fixture.medium,
            )
            server._protected_manual = False
            reg = register_connection(server, connection_id=conn_id, credential_sha=hashlib.sha256(cred.encode()).hexdigest())
            self.assertTrue(reg["ok"], reg)
            with closing(sqlite3.connect(proof_db)) as db:
                db.execute("PRAGMA journal_mode=DELETE")
                db.execute("PRAGMA synchronous=FULL")
                db.commit()

            queue = svc._approval_queue

            def req_claim(call_id):
                try:
                    return queue.request(server, tool=CLAIM, args={"taskId": task_id},
                                         call_id=call_id, connection_id=conn_id, connection_proof=cred)
                except DomainError as exc:
                    return exc.as_dict()

            def approve_and_issue(req_id):
                cards = queue.pending()["requests"]
                card = next(c for c in cards if c["requestId"] == req_id)
                dec = queue.decide(req_id, card["displayedDigest"], "approve", server=server)
                self.assertEqual(dec["state"], "approved")
                return queue.status(server, request_id=req_id, connection_id=conn_id, connection_proof=cred)

            list_seq = [0]

            def list_via_mcp():
                list_seq[0] += 1
                issued_list = queue.request(
                    server, tool="trisession_list_tasks", args={"taskId": task_id},
                    call_id=f"dsh-list-{list_seq[0]}", connection_id=conn_id, connection_proof=cred,
                )
                self.assertEqual(issued_list.get("state"), "issued", issued_list)
                res = server.call(
                    "trisession_list_tasks", {"taskId": task_id},
                    connection_id=conn_id, connection_proof=cred,
                    proof_nonce=issued_list["proofNonce"], approval_request_id=issued_list["requestId"],
                )
                self.assertFalse(res.get("isError"), res)
                return res["structuredContent"]["tasks"][0]

            def issue_claim(call_id):
                req = req_claim(call_id)
                if req.get("state") == "issued":
                    return req
                self.assertEqual(req.get("state"), "pending", req)
                return approve_and_issue(req["requestId"])

            # Case 1: T2 fails after T1 -> _hold_manual_worktree leaves needs_verification + sealed ACL
            call_t2_fail = "dsh-claim-t2-fail"
            issued1 = issue_claim(call_t2_fail)
            self.assertEqual(issued1["state"], "issued")
            p1 = issued1

            orig_store_record = svc.store.record

            def fail_t2(etype, **kw):
                if etype == "task.claimed":
                    raise sqlite3.OperationalError("simulated T2 failure")
                return orig_store_record(etype, **kw)

            with patch.object(svc.store, "record", side_effect=fail_t2):
                claim_fail = server.call(
                    CLAIM, {"taskId": task_id},
                    connection_id=conn_id, connection_proof=cred,
                    proof_nonce=issued1["proofNonce"], approval_request_id=p1["requestId"],
                )
            self.assertTrue(claim_fail.get("isError"), claim_fail)
            self.assertTrue(is_tree_sealed(wt_root, wt_frozen))
            self.assertFalse(is_tree_writable(wt_root, wt_frozen))
            with closing(sqlite3.connect(proof_db)) as db:
                proofs_snap = db.execute(
                    "SELECT count(*), coalesce(sum(used),0) FROM proofs WHERE tool_name=?", (CLAIM,)
                ).fetchone()
            attempts_before = len(svc.store.rows("attempts", task_id=task_id))

            # All 3 entry points must refuse usable claimReceiptId / claimed status
            r_req = req_claim(call_t2_fail)
            self.assertEqual(r_req["state"], "needs_verification")
            self.assertEqual(r_req["receiptId"], "")
            self.assertTrue(r_req.get("readOnly"))
            r_stat = queue.status(server, request_id=p1["requestId"], connection_id=conn_id, connection_proof=cred)
            self.assertEqual(r_stat["state"], "needs_verification")
            self.assertEqual(r_stat["receiptId"], "")
            listed = list_via_mcp()
            self.assertEqual(listed["state"], "needs_verification")
            self.assertEqual(listed["claimReceiptId"], "")

            # Also check claim_activating (T1 committed before T2 or hold completes) across all 3 entries
            with svc.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE attempts SET state='claim_activating', write_state='unknown' WHERE task_id=? AND role='dsh'", (task_id,))
                db.execute("COMMIT")
            r_act_req = req_claim(call_t2_fail)
            self.assertEqual(r_act_req["state"], "needs_verification")
            self.assertEqual(r_act_req["decision"], "activation_pending")
            self.assertEqual(r_act_req["receiptId"], "")
            r_act_stat = queue.status(server, request_id=p1["requestId"], connection_id=conn_id, connection_proof=cred)
            self.assertEqual(r_act_stat["state"], "needs_verification")
            self.assertEqual(r_act_stat["receiptId"], "")
            listed_act = list_via_mcp()
            self.assertEqual(listed_act["state"], "needs_verification")
            self.assertEqual(listed_act["claimReceiptId"], "")

            # New call ID while needs_verification must NOT issue proof or consume proof
            new_req = req_claim("dsh-claim-after-fail-new")
            self.assertFalse(new_req["ok"])
            self.assertEqual(new_req["code"], "approval_dispatch_required")
            with closing(sqlite3.connect(proof_db)) as db:
                self.assertEqual(
                    db.execute("SELECT count(*), coalesce(sum(used),0) FROM proofs WHERE tool_name=?", (CLAIM,)).fetchone(),
                    proofs_snap,
                )
            self.assertEqual(len(svc.store.rows("attempts", task_id=task_id)), attempts_before)

            # Case 2: Successful 2-phase claim -> restart reseals ACL -> all 3 entries refuse claimed
            with svc.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM receipts WHERE task_id=? AND role='dsh' AND kind='claim'", (task_id,))
                db.execute("DELETE FROM task_policy_uses WHERE task_id=? AND role='dsh'", (task_id,))
                db.execute(
                    "UPDATE attempts SET state='delivered', write_state='writing' WHERE task_id=? AND role='dsh'",
                    (task_id,),
                )
                db.execute("UPDATE branches SET status='delivered', blocker='' WHERE task_id=? AND role='dsh'", (task_id,))
                db.execute("COMMIT")
            svc._approval_queue = ApprovalQueue()
            queue = svc._approval_queue
            call_ok = "dsh-claim-ok-before-seal"
            issued2 = issue_claim(call_ok)
            self.assertEqual(issued2["state"], "issued")
            p2 = issued2
            claim_ok = server.call(
                CLAIM, {"taskId": task_id},
                connection_id=conn_id, connection_proof=cred,
                proof_nonce=issued2["proofNonce"], approval_request_id=p2["requestId"],
            )
            self.assertFalse(claim_ok.get("isError"), claim_ok)
            orig_claim_id = claim_ok["structuredContent"]["claimReceiptId"]
            self.assertTrue(is_tree_writable(wt_root, wt_frozen))

            # Simulate restart resealing the worktree ACL
            svc._approval_queue = ApprovalQueue()
            queue = svc._approval_queue
            real_acl.seal(wt_root, expected_root=wt_frozen)
            self.assertFalse(is_tree_writable(wt_root, wt_frozen))
            with closing(sqlite3.connect(proof_db)) as db:
                proofs_snap2 = db.execute(
                    "SELECT count(*), coalesce(sum(used),0) FROM proofs WHERE tool_name=?", (CLAIM,)
                ).fetchone()

            sealed_req = req_claim(call_ok)
            self.assertEqual(sealed_req["state"], "needs_verification")
            self.assertEqual(sealed_req["receiptId"], "")
            sealed_stat = queue.status(server, request_id=p2["requestId"], connection_id=conn_id, connection_proof=cred)
            self.assertEqual(sealed_stat["state"], "needs_verification")
            self.assertEqual(sealed_stat["receiptId"], "")
            sealed_list = list_via_mcp()
            self.assertEqual(sealed_list["state"], "needs_verification")
            self.assertEqual(sealed_list["claimReceiptId"], "")
            with closing(sqlite3.connect(proof_db)) as db:
                self.assertEqual(
                    db.execute("SELECT count(*), coalesce(sum(used),0) FROM proofs WHERE tool_name=?", (CLAIM,)).fetchone(),
                    proofs_snap2,
                )

            # Restore live writable ACL -> all 3 entries report committed/claimed with exact original claimReceiptId
            real_acl.activate(wt_root, expected_root=wt_frozen)
            self.assertTrue(is_tree_writable(wt_root, wt_frozen))
            ok_req = req_claim(call_ok)
            self.assertEqual(ok_req["state"], "committed")
            self.assertEqual(ok_req["receiptId"], orig_claim_id)
            ok_stat = queue.status(server, request_id=p2["requestId"], connection_id=conn_id, connection_proof=cred)
            self.assertEqual(ok_stat["state"], "committed")
            self.assertEqual(ok_stat["receiptId"], orig_claim_id)
            ok_list = list_via_mcp()
            self.assertEqual(ok_list["state"], "claimed")
            self.assertEqual(ok_list["claimReceiptId"], orig_claim_id)

            # Complete handback on same a1 -> historical claim receipt is strictly read-only across all 3 entries
            out_file = wt_root / "dsh_final_sep.txt"
            out_file.write_text("fixed sep\n", encoding="utf-8")
            out_sha = hashlib.sha256(out_file.read_bytes()).hexdigest()
            hb = svc.submit_mcp_result(
                endpoint=endpoint,
                task_id=task_id,
                claim_receipt_id=orig_claim_id,
                summary="DSH sep recovered",
                artifacts=[{"path": str(out_file), "sha256": out_sha}],
                evidence=[{"path": str(out_file), "sha256": out_sha}],
                assertions=[{"name": "dsh_sep", "passed": True}],
                expected_binding_generation="1",
            )
            self.assertTrue(hb["ok"], hb)
            hist_req = req_claim(call_ok)
            self.assertEqual(hist_req["state"], "historical")
            self.assertEqual(hist_req["receiptId"], "")
            self.assertEqual(hist_req["historicalReceiptId"], orig_claim_id)
            self.assertTrue(hist_req.get("readOnly"))
            hist_stat = queue.status(server, request_id=p2["requestId"], connection_id=conn_id, connection_proof=cred)
            self.assertEqual(hist_stat["state"], "historical")
            self.assertEqual(hist_stat["receiptId"], "")
            hist_list = list_via_mcp()
            self.assertEqual(hist_list["state"], "handed_back")
            self.assertEqual(hist_list["claimReceiptId"], "")
            self.assertEqual(hist_list["handbackReceiptId"], hb["receipt"]["receipt_id"])
            self.assertEqual(svc.attempt(task_id, "dsh", 1)["delivery_id"], del_id)

    def test_clean_first_delivery_commits_attempt_and_dispatch_step_in_single_transaction(self):
        fixture, svc, dep, task_id, parent, *_ = self._setup_isolated_dsh_fixture()
        del_id = "DEL-" + digest({"dispatch": f"{task_id}/dsh/a1"})[:24]
        disp_step_id = f"run-{task_id}-dispatch-dsh"
        receipt = {
            "delivery_id": del_id,
            "dispatch_id": f"{task_id}/dsh/a1",
            "task_id": task_id,
            "attempt_no": 1,
            "host": "dsh-desktop",
            "session_id": "dsh-sess",
            "account": "acct",
            "workspace": str(parent / "dsh-host-ws"),
        }

        class MinimalAcl:
            def require_protected(self, _p, *, tree=False):
                return None

            def seal(self, _p, *, require_no_write_handles=False, expected_root=None):
                return None

            def activate(self, _p, *, expected_root=None):
                return None

            def verify(self, _p, *, writable, expected_root=None):
                return None

        called_events = []
        orig_finish = steps.finish

        def deliver_for_role(_harness, _session_key, envelope):
            rec = {
                "delivery_id": envelope["delivery_id"],
                "dispatch_id": envelope["dispatch_id"],
                "task_id": envelope["task_id"],
                "attempt_no": envelope["attempt_no"],
                "host": envelope["host"],
                "session_id": envelope["session_id"],
                "account": envelope.get("account", ""),
                "workspace": envelope["workspace"],
            }
            if envelope.get("execution_workspace"):
                rec["execution_workspace"] = envelope["execution_workspace"]
            return {"state": "delivered", "delivery_id": envelope["delivery_id"], "receipt": rec}

        def spy_finish(conn, *, step_id, fingerprint, state, result):
            if step_id == disp_step_id:
                called_events.append((step_id, state, conn.in_transaction))
            return orig_finish(conn, step_id=step_id, fingerprint=fingerprint, state=state, result=result)

        with patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}), \
             patch("trisession.admin_auth.verify_protected_path", return_value=True), \
             patch("trisession.worktree_acl.WindowsWorktreeAcl", return_value=MinimalAcl()), \
             patch.object(svc.adapters, "transport", return_value="bridge"), \
             patch.object(svc.adapters, "probe", return_value=[]), \
             patch.object(svc.adapters, "worktree_idle", return_value=True), \
             patch.object(svc.adapters, "deliver", side_effect=deliver_for_role), \
             patch.object(steps, "finish", side_effect=spy_finish):
            start.advance(svc, dep)  # codex
            start.advance(svc, dep)  # dsh

        self.assertEqual(svc.attempt(task_id, "dsh", 1)["state"], "delivered")
        self.assertEqual(svc.branch(task_id, "dsh")["status"], "running")
        self.assertEqual(called_events, [(disp_step_id, "committed", True)])
        with svc.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT state FROM shared_pilot_steps WHERE step_id=?", (disp_step_id,)).fetchone()[0], "committed")


class HeadlessFixesAndOpencodeTrackTests(unittest.TestCase):
    def test_kimicode_utf8_cwd_and_clean_single_line_arguments(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            worktree = root / "attempts" / ("c" * 32)
            worktree.mkdir(parents=True)
            identity = directory_physical_identity(str(worktree))
            cli = root / desktop.CLI_PATHS["kimicode"]
            cli.parent.mkdir(parents=True)
            cli.write_bytes(b"pinned kimicode binary")
            pin = {"path": str(cli), "sha256": hashlib.sha256(cli.read_bytes()).hexdigest(), "version": "2.8.1"}
            run = {
                "id": "d" * 64,
                "taskId": "T-20261130-120000-abcdef",
                "title": "中文标题\n第二行",
                "scope": "只修改\t工作树\x07文件",
                "taskRole": "修复 UTF-8\n参数",
                "workspace": str(worktree),
                "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])],
            }
            observed_env = {}
            parent_snapshot = dict(os.environ)

            def fake_proc(argv, cwd, *, timeout, cancelled, env=None, stall_timeout=None,
                          no_fs_change_timeout=None, output_limit=None):
                self.assertEqual(stall_timeout, 300)
                self.assertEqual(no_fs_change_timeout, 360)
                self.assertEqual(output_limit, 64 * 1024 * 1024)
                child_env = dict(env or {})
                for key in ("PYTHONUTF8", "PYTHONIOENCODING", "LANG", "LC_ALL", "NO_COLOR"):
                    observed_env[key] = child_env.get(key)
                out = "\n".join([
                    json.dumps({"role": "assistant", "content": "已完成修改"}),
                    json.dumps({"type": "session.resume_hint", "session_id": "kc-utf8-1"}),
                ]).encode("utf-8-sig")
                return HeadlessProcessResult("exited", 0, out, b"")

            events = []
            with patch.object(Path, "home", return_value=root), \
                 patch.object(desktop, "run_headless_process", side_effect=fake_proc) as proc:
                receipt = desktop.run_job("kimicode", pin, root, run, threading.Event(), on_event=events.append)

            self.assertEqual(receipt["outcome"], "completed")
            self.assertEqual(
                observed_env,
                {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "NO_COLOR": "1"},
            )
            self.assertEqual(dict(os.environ), parent_snapshot)
            argv, cwd = proc.call_args.args
            self.assertEqual(cwd, worktree)
            self.assertNotIn("\n", argv[2])
            self.assertNotIn("\x07", argv[2])
            self.assertNotIn("--auto", argv)
            self.assertEqual([e["kind"] for e in events], ["worker_progress", "worker_handback"])

    def test_antigravity_readonly_completion_vs_empty_code_change_warning(self):
        root = Path.cwd()
        base_result = {"outcome": "completed", "reasonCode": "completed", "exitCode": 0,
                       "outputSha256": "f" * 64, "sessionSha256": "a" * 64}

        # 1) Read-only-worded task with zero worktree diff must also fail closed (zero-diff shortcut deferred)
        service_ro = Mock()
        attempt_ro = {
            "task_id": "T-ro", "role": "antigravity", "attempt_no": "1", "state": "claimed",
            "worktree_json": json.dumps({"execution_origin": "headless_cli"}),
        }
        service_ro.attempt.return_value = attempt_ro
        service_ro._record.side_effect = lambda _e, *, rows, **_kw: rows["attempts"]
        service_ro.branch.return_value = {"role": "antigravity", "task_role": "只读分析问题根因并给出结论", "write_scope": "scope:readonly"}
        service_ro._attempt_receipt.return_value = {"receipt_id": "CLM-1"}
        service_ro._manual_worktree_acl.return_value = (root, Mock(), (1, 2))
        service_ro._worktree_validate.return_value = {"staging_repo": str(root), "branch": "fixture", "base": "0" * 40}
        ro_events = []
        coordinator.set_event_callback(service_ro, ro_events.append)

        with tempfile.TemporaryDirectory() as td, \
             patch("trisession.attempt_worktree._verify_tree_paths"), \
             patch("trisession.attempt_worktree._worktree_metadata"), \
             patch("trisession.attempt_worktree._git", return_value=b""):
            wt = Path(td)
            service_ro._manual_worktree_acl.return_value = (wt, Mock(), (1, 2))
            lease = {"source": "headless_cli_job", "run": "1" * 64}
            with self.assertRaises(DomainError) as ro_blocked:
                coordinator._finish(service_ro, Mock(), Mock(), attempt_ro, lease, base_result)
        self.assertEqual(ro_blocked.exception.code, "headless_no_project_changes")
        service_ro._hold_manual_worktree.assert_called_once()
        self.assertEqual(ro_events[-1]["kind"], "worker_blocked")

        # 2) Writing a controlled analysis artifact inside the isolated worktree succeeds with pinned handback
        service_art = Mock()
        attempt_art = {
            "task_id": "T-art", "role": "antigravity", "attempt_no": "1", "state": "claimed",
            "worktree_json": json.dumps({"execution_origin": "headless_cli"}),
        }
        service_art.attempt.return_value = attempt_art
        service_art._record.side_effect = lambda _e, *, rows, **_kw: rows["attempts"]
        service_art.branch.return_value = {"role": "antigravity", "task_role": "只读分析问题根因并给出结论", "write_scope": "scope:branch"}
        service_art._attempt_receipt.return_value = {"receipt_id": "CLM-2"}
        service_art._worktree_validate.return_value = {"staging_repo": str(root), "branch": "fixture", "base": "0" * 40}
        art_events = []
        coordinator.set_event_callback(service_art, art_events.append)
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            report = wt / "analysis_report.md"
            report.write_text("# Root Cause Analysis\nverified artifact\n", encoding="utf-8")
            service_art._manual_worktree_acl.return_value = (wt, Mock(), (1, 2))
            with patch("trisession.attempt_worktree._verify_tree_paths"), \
                 patch("trisession.attempt_worktree._worktree_metadata"), \
                 patch("trisession.attempt_worktree._git", side_effect=[b"", b"analysis_report.md\0", b""]), \
                 patch.object(coordinator, "_run_tool", return_value={"state": "accepted", "receiptId": "HB-ART"}) as run_tool:
                res = coordinator._finish(service_art, Mock(), Mock(), attempt_art, {"source": "headless_cli_job", "run": "2" * 64}, base_result)
        self.assertEqual(res["state"], "accepted")
        self.assertEqual(res["receiptId"], "HB-ART")
        self.assertNotIn("completionKind", res)
        self.assertEqual(art_events[-1]["kind"], "worker_handback")
        run_tool.assert_called_once()

        # 3) Edit task with no changes fails closed with warning metadata + worker_blocked event
        service_edit = Mock()
        attempt_edit = {"task_id": "T-edit", "role": "antigravity", "attempt_no": "1", "state": "claimed"}
        service_edit.attempt.return_value = attempt_edit
        service_edit.branch.return_value = {"role": "antigravity", "task_role": "修改代码并修复 Bug", "write_scope": "scope:branch"}
        service_edit._manual_worktree_acl.return_value = (root, Mock(), (1, 2))
        service_edit._worktree_validate.return_value = {"staging_repo": str(root), "branch": "fixture", "base": "0" * 40}
        edit_events = []
        coordinator.set_event_callback(service_edit, edit_events.append)

        with patch("trisession.attempt_worktree._verify_tree_paths"), \
             patch("trisession.attempt_worktree._worktree_metadata"), \
             patch("trisession.attempt_worktree._git", return_value=b""):
            with self.assertRaises(DomainError) as raised:
                coordinator._finish(service_edit, Mock(), Mock(), attempt_edit, {"source": "headless_cli_job"}, base_result)
        self.assertEqual(raised.exception.code, "headless_no_project_changes")
        service_edit._hold_manual_worktree.assert_called_once()
        recorded_lease = json.loads(service_edit._record.call_args.kwargs["rows"]["attempts"]["native_delivery_json"])
        self.assertEqual(recorded_lease["diagnostic"]["completionKind"], "empty_code_change_warning")
        self.assertEqual(recorded_lease["diagnostic"]["warning"], "code_not_written_to_worktree")
        self.assertEqual(edit_events[-1]["kind"], "worker_blocked")

    def test_opencode_headless_cli_worker_track_handoff_job_cleanup_and_events(self):
        self.assertEqual(coordinator.ROLES, ("antigravity", "kimicode"))
        self.assertNotIn("opencode", desktop.CLI_PATHS)
        self.assertIn("opencode", desktop.OPT_IN_CLI_PATHS)

        task = {"task_id": "T-oc", "title": "OpenCode CLI", "scope": "implement isolated backend fix"}
        branch = {"role": "opencode", "task_role": "后端实现"}
        attempt = {
            "task_id": "T-oc", "role": "opencode", "attempt_no": "1",
            "target_workspace": "C:/wt/oc", "target_workspace_dev": "1", "target_workspace_ino": "2",
        }
        svc = Mock()
        svc.task.return_value = task
        svc.branch.return_value = branch
        svc.plan.return_value = [
            {"participant": "dsh", "exclusive_paths": ["dsh-only.py"]},
            {"participant": "opencode", "exclusive_paths": ["src/worker.py"]},
        ]
        payload = coordinator._payload(svc, attempt, {"run": "e" * 64})
        self.assertEqual(payload["run"]["writePaths"], ["src/worker.py"])
        handoff = payload["run"]["handoff"]
        command_text = desktop.command("opencode", Path("opencode.exe"), Path("C:/wt/oc"), payload["run"])[-1]
        self.assertIn("src/worker.py", command_text)
        self.assertNotIn("dsh-only.py", command_text)
        self.assertTrue(handoff["zeroContext"])
        self.assertEqual([s["key"] for s in handoff["sections"]],
                         ["goal", "files", "progress", "constraints", "decisions"])

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            worktree = root / "attempts" / ("f" * 32)
            worktree.mkdir(parents=True)
            identity = directory_physical_identity(str(worktree))
            cli = root / desktop.OPT_IN_CLI_PATHS["opencode"]
            cli.parent.mkdir(parents=True)
            cli.write_bytes(b"pinned opencode cli")
            pin = {"path": str(cli), "sha256": hashlib.sha256(cli.read_bytes()).hexdigest(), "version": "2.4.4"}
            run = {**payload["run"], "workspace": str(worktree),
                   "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])]}
            denied = desktop.run_job("opencode", pin, root, run, threading.Event())
            self.assertEqual(denied["outcome"], "launch_failed")
            self.assertEqual(denied["reasonCode"], "worktree_identity")

            argv = desktop.command("opencode", cli, worktree, run)
            self.assertEqual(argv[:-1], [str(cli), "--standalone", "run", "--format", "json"])
            self.assertNotIn("--continue", argv)
            self.assertNotIn("--session", argv)
            self.assertIn("[目标]", argv[-1])
            self.assertIn("[真实约束]", argv[-1])

            out = "\n".join([
                json.dumps({"type": "text", "sessionID": "oc-headless-1", "part": {"text": "done"}}),
                json.dumps({"type": "step_finish", "sessionID": "oc-headless-1"}),
            ]).encode("utf-8")
            events = []
            with patch.object(Path, "home", return_value=root), \
                 patch.object(desktop, "run_headless_process",
                              return_value=HeadlessProcessResult("exited", 0, out, b"")) as proc:
                receipt = desktop.run_job(
                    "opencode", pin, root, run, threading.Event(), on_event=events.append, allow_opt_in=True,
                )
            self.assertEqual(receipt["outcome"], "completed")
            self.assertEqual(receipt["sessionSha256"], hashlib.sha256(b"oc-headless-1").hexdigest())
            self.assertEqual(proc.call_args.args[1], worktree)
            self.assertEqual([e["kind"] for e in events], ["worker_progress", "worker_handback"])


if __name__ == "__main__":
    unittest.main()
