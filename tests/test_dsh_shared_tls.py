"""Connection-level TLS checks use only temporary local test certificates."""
import hashlib
import hmac
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer

from trisession.adapters import HostBridgeAdapter, Registry, SelfAdapter
from trisession.core import DomainError, Service
from scripts.six_host_shared_pilot import make_test_plan

OPENSSL = Path(r"C:\Program Files\Git\usr\bin\openssl.exe")


class DshLiveBindingProbeTest(unittest.TestCase):
    def test_native_state_must_identify_the_pinned_session(self):
        binding = {'host': 'dsh-desktop', 'account': 'fixture', 'workspace': 'fixture-work',
                   'session_id': 'fixture-session', 'host_version': '0.2.2-rc.5', 'verified': '0'}
        adapter = HostBridgeAdapter('dsh', Path('.'), require_tls=True)
        health = {**binding, 'target_state_readback': {'confirmed': True, 'running': False}}
        with mock.patch.object(adapter, '_manifest_gaps', return_value=[]), \
             mock.patch.object(adapter, '_manifest', return_value=binding), \
             mock.patch.object(adapter, '_request', return_value=health):
            self.assertTrue(adapter.probe_live_health(binding))
            health['target_state_readback']['session_id'] = 'wrong'
            self.assertTrue(adapter.probe_live_health(binding))
            health['target_state_readback']['session_id'] = binding['session_id']
            self.assertEqual(adapter.probe_live_health(binding), [])
            adapter.require_tls = False
            self.assertTrue(adapter.probe_live_health(binding))

    def test_rebind_probe_requires_exact_pinned_native_idle_target(self):
        adapter = HostBridgeAdapter("dsh", Path("."), require_tls=True)
        binding = {"host": "dsh-desktop", "account": "fixture", "workspace": "workspace",
                   "session_id": "first", "host_version": "0.2.2-rc.5", "generation": "1"}
        manifest = {**binding, "session_rebind": True}
        answer = {**binding, "target_state_readback": {"confirmed": True, "running": False,
                                                       "session_id": "second"}}
        with mock.patch.object(adapter, "_manifest_gaps", return_value=[]), \
             mock.patch.object(adapter, "_manifest", return_value=manifest), \
             mock.patch.object(adapter, "_request", return_value=answer) as request:
            for target in ("first", "../malformed", ""):
                self.assertFalse(adapter.probe_rebind_candidate(binding, target))
            request.assert_not_called()
            self.assertTrue(adapter.probe_rebind_candidate(binding, "second"))
            request.assert_called_once_with("GET", "/rebind/target?id=second", require_switch=False)
            for native in ({"confirmed": True, "running": True, "session_id": "second"},
                           {"confirmed": False, "running": False, "session_id": "second"},
                           {"confirmed": True, "running": False, "session_id": "substituted"}):
                answer["target_state_readback"] = native
                self.assertFalse(adapter.probe_rebind_candidate(binding, "second"))
            manifest["session_rebind"] = False
            self.assertFalse(adapter.probe_rebind_candidate(binding, "second"))

    def test_guard_and_tls_bridge_remount_only_after_confirmed_generation(self):
        connection = "DSH-" + "a" * 24
        proof = "b" * 64
        key = hashlib.sha256(proof.encode()).hexdigest().encode()
        scope = b"teamup-dsh-rebind:2:second"
        next_id = "DSH-" + hmac.new(connection.encode(), scope, hashlib.sha256).hexdigest()[:24]
        next_proof = hmac.new(key, scope, hashlib.sha256).hexdigest()
        source = f"""
import assert from 'node:assert/strict';
import {{ mountSharedLifecycle }} from './hosts/dsh/plugin/shared_lifecycle.js';
const env = {{ TRISESSION_CONNECTION_ID: '{connection}', TRISESSION_CONNECTION_PROOF: '{proof}' }};
const config = {{ guard: {{ targetSessionId: 'first', mcp: {{ env }} }},
                 bridge: {{ session_id: 'first', session_rebind: true }} }};
const first = {{ sessionId: 'first', generation: '1', connectionId: '{connection}' }};
const next = {{ sessionId: 'second', generation: '2', connectionId: '{next_id}' }};
let read, tick, onDispose;
const effects = [];
const ctx = {{
  effect(fn) {{ onDispose = fn(); }},
  plugin(kind, config) {{
    effects.push(['mount', kind, config.targetSessionId ?? config.session_id,
                  config.mcp?.env.TRISESSION_CONNECTION_PROOF ?? null]);
    return {{ dispose: async () => effects.push(['dispose', kind]) }};
  }}
}};
const original = globalThis.setInterval;
globalThis.setInterval = fn => {{ tick = fn; return undefined; }};
const drain = () => new Promise(resolve => setImmediate(resolve));
try {{
  await mountSharedLifecycle(ctx, config, 'guard', 'bridge', async () => read);
  await drain();
  assert.equal(effects.length, 0);
  read = first; tick(); await drain();
  assert.deepEqual(effects, [['mount','guard','first','{proof}'], ['mount','bridge','first',null]]);
  read = {{ ...next, connectionId: first.connectionId }}; tick(); await drain();
  assert.equal(effects.length, 2);
  read = next; tick(); await drain();
  assert.deepEqual(effects.slice(2), [['dispose','guard'], ['dispose','bridge'],
    ['mount','guard','second','{next_proof}'], ['mount','bridge','second',null]]);
  read = first; tick(); await drain();
  assert.equal(effects.length, 6);
  await onDispose();
  assert.deepEqual(effects.slice(6), [['dispose','guard'], ['dispose','bridge']]);
}} finally {{
  globalThis.setInterval = original;
}}
"""
        result = subprocess.run([os.environ.get("NODE_BINARY", "node"), "--input-type=module", "-"],
                                cwd=Path(__file__).resolve().parents[1], input=source, text=True,
                                capture_output=True, timeout=20, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(OPENSSL.is_file(), "Git OpenSSL is unavailable")
class SharedDshTlsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        for name in ("good", "other"):
            subprocess.run([str(OPENSSL), "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                            "-nodes", "-keyout", str(self.root / (name + ".key")), "-out", str(self.root / (name + ".crt")),
                            "-days", "1", "-subj", "/CN=localhost"], check=True, capture_output=True)
        cert = (self.root / "good.crt").read_text(encoding="ascii")
        self.pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert)).hexdigest()
        (self.root / "bridge.token").write_text("synthetic-bridge-token", encoding="ascii")
        self.calls = []
        self.servers = []

    def tearDown(self):
        for server, thread in reversed(self.servers):
            server.shutdown()
            server.server_close()
            thread.join(3)
        self.temp.cleanup()

    def start(self, name, port=0):
        calls = self.calls
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                calls.append((self.headers.get("Authorization"), self.rfile.read(length)))
                if getattr(self.server, "close_after_request", False):
                    self.close_connection = True
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
        class Server(HTTPServer):
            allow_reuse_address = True
        server = Server(("127.0.0.1", port), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(self.root / (name + ".crt"), self.root / (name + ".key"))
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.servers.append((server, thread))
        return server.server_address[1]

    def config(self, port, **overrides):
        data = {"base_url": f"https://127.0.0.1:{port}", "token_file": "bridge.token",
                "tls_cert_file": "good.crt", "expected_cert_sha256": self.pin,
                "host": "dsh-desktop", "account": "fixture", "workspace": str(self.root),
                "session_id": "synthetic-session", "capabilities": ["deliver", "readback", "stop"], **overrides}
        (self.root / "dsh.bridge.json").write_text(json.dumps(data), encoding="utf-8")
        return HostBridgeAdapter("dsh", self.root, require_tls=True)

    def test_certificate_replacement_and_downgrade_never_send_application_data(self):
        port = self.start("good")
        bridge = self.config(port)
        self.assertEqual(bridge._request("POST", "/deliver", {"body": "synthetic-payload"}, False)["error"], "real_delivery_disabled")
        with mock.patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
            self.assertEqual(bridge._request("POST", "/deliver", {"body": "synthetic-payload"}), {"ok": True})
            self.assertEqual(len(self.calls), 1)

            self.assertEqual(self.calls[0], ("Bearer synthetic-bridge-token", b'{"body": "synthetic-payload"}'))
            wrong_pin = self.config(port, expected_cert_sha256="0" * 64)
            self.assertEqual(wrong_pin._request("POST", "/deliver", {"body": "secret"})["error"], "bridge_tls_unverified")
            self.assertEqual(len(self.calls), 1)
            server, thread = self.servers.pop()
            server.shutdown(); server.server_close(); thread.join(3)
            self.start("other", port)
            bridge = self.config(port)
            self.assertEqual(bridge._request("POST", "/deliver", {"body": "secret"})["error"], "bridge_tls_unverified")
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(self.config(port, base_url=f"http://127.0.0.1:{port}")._request("POST", "/deliver", {})["error"], "bridge_tls_config_invalid")
            self.assertEqual(self.config(port, tls_cert_file="../outside.crt")._request("POST", "/deliver", {})["error"], "bridge_tls_config_invalid")
            self.assertEqual(len(self.calls), 1)

    def test_response_loss_is_unknown_and_not_automatically_resent(self):
        port = self.start("good")
        self.servers[-1][0].close_after_request = True
        bridge = self.config(port)
        with mock.patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
            result = bridge.deliver({"delivery_id": "synthetic-delivery", "body": "synthetic-payload"})
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(len(self.calls), 1)

    def test_plaintext_port_squatter_receives_no_credentials_or_body(self):
        captured = []
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            port = listener.getsockname()[1]
            def squatter():
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(3)
                    captured.append(conn.recv(8192))
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
            worker = threading.Thread(target=squatter, daemon=True)
            worker.start()
            bridge = self.config(port)
            with mock.patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
                result = bridge._request("POST", "/deliver", {"body": "synthetic-payload"})
            worker.join(3)
        self.assertEqual(result["error"], "bridge_tls_unverified")
        self.assertEqual(len(captured), 1)
        self.assertNotIn(b"synthetic-bridge-token", captured[0])
        self.assertNotIn(b"synthetic-payload", captured[0])
        self.assertNotIn(b"Authorization", captured[0])

    def test_shared_registry_rejects_transport_or_cache_downgrade(self):
        registry = Registry(self.root, self.root, mode="native")
        registry.require_dsh_tls = True
        for transport in ("self", "synthetic", "antigravity-wake"):
            registry.harnesses["dsh"] = {"transport": transport}
            with self.assertRaisesRegex(ValueError, "authenticated native bridge"):
                registry._get("dsh", "dsh")
        registry.harnesses["dsh"] = {"transport": "bridge"}
        for harness, session in (("DSH", "dsh"), ("dsh", "DSH"), ("other", "dsh"), ("dsh", "other")):
            with self.assertRaisesRegex(ValueError, "exact authenticated native bridge"):
                registry._get(harness, session)
        registry._cache[("dsh", "dsh")] = SelfAdapter("dsh")
        with self.assertRaisesRegex(ValueError, "cache"):
            registry._get("dsh", "dsh")
        registry._cache.clear()
        self.assertTrue(registry._get("dsh", "dsh").require_tls)

    def test_shared_plan_rejects_harness_or_session_aliases(self):
        plan = make_test_plan()
        Service._require_six_host_plan(plan)
        for field, value in (("harness", "DSH"), ("harness", "other"), ("session", "other"), ("session", "DSH")):
            altered = [dict(row) for row in plan]
            next(row for row in altered if row["participant"] == "dsh")[field] = value
            with self.assertRaises(DomainError):
                Service._require_six_host_plan(altered)

    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable")
    def test_node_bridge_tls_health_and_bad_bearer(self):
        bridge_path = Path(__file__).resolve().parents[1] / "dsh-host-bridge" / "index.js"
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        config = {"session_id": "synthetic-session", "host": "dsh-desktop", "account": "fixture",
                  "workspace": str(self.root), "host_version": "fixture", "port": port,
                  "state_file": str(self.root / "state.json"), "token_file": str(self.root / "bridge.token"),
                  "tls_required": True, "session_rebind": True, "tls_cert_file": str(self.root / "good.crt"),
                  "tls_key_file": str(self.root / "good.key")}
        config_path = self.root / "node-config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        program = ("import {pathToFileURL} from 'node:url'; import {readFileSync} from 'node:fs'; "
                   "const m=await import(pathToFileURL(process.argv[1]).href); "
                   "const c=JSON.parse(readFileSync(process.argv[2],'utf8')); "
                   "const sessions = new Map(), agents = new Map(); "
                   "for (const id of [c.session_id,'new-active','busy','other-workspace']) { "
                   "const session={id,header:{id,cwd:id==='other-workspace' ? c.workspace+'/other' : c.workspace}};"
                   "sessions.set(id,session); agents.set(id,{session}); } "
                   "m.apply({sessions,agents,sessionController:{state:async({sessionId})=>"
                   "({active:sessions.has(sessionId),running:sessionId==='busy',sessionId})},"
                   "effect:f=>f()},c);")
        proc = subprocess.Popen([shutil.which("node"), "--input-type=module", "-e", program,
                                 str(bridge_path), str(config_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            bridge = self.config(port, session_rebind=True, host_version="fixture")
            deadline = time.monotonic() + 5
            result = {}
            while time.monotonic() < deadline and proc.poll() is None:
                result = bridge._request("GET", "/health", require_switch=False)
                if not result.get("error"):
                    break
                time.sleep(.05)
            self.assertEqual(result.get("session_id"), "synthetic-session", result)
            self.assertEqual(result.get("target_state_readback"), {"confirmed": True, "running": False, "session_id": "synthetic-session"})
            binding = {**config, "generation": "1"}
            self.assertTrue(bridge.probe_rebind_candidate(binding, "new-active"))
            for wrong in ("wrong", "busy", "other-workspace"):
                self.assertFalse(bridge.probe_rebind_candidate(binding, wrong))
            self.assertEqual(bridge._request("GET", "/health", require_switch=False)["session_id"], "synthetic-session")
            (self.root / "bridge.token").write_text("wrong-synthetic-token", encoding="ascii")
            self.assertEqual(bridge._request("GET", "/health", require_switch=False)["error"], "http_401")
            self.assertFalse(bridge.probe_rebind_candidate(binding, "new-active"))
        finally:
            proc.terminate()
            proc.communicate(timeout=5)

    @unittest.skipUnless(shutil.which("node"), "Node.js is unavailable")
    def test_node_bridge_tls_delivers_once_to_synthetic_controller(self):
        from test_round10_dsh_bridge import HARNESS_SOURCE, PLUGIN, envelope
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        source = HARNESS_SOURCE.replace(
            "  port,\n  token_file: tokenFile,",
            "  port,\n  tls_required: true, tls_cert_file: env.BRIDGE_TLS_CERT, tls_key_file: env.BRIDGE_TLS_KEY,\n  token_file: tokenFile,",
        )
        self.assertNotEqual(source, HARNESS_SOURCE)
        harness = self.root / "synthetic-harness.mjs"
        harness.write_text(source, encoding="utf-8")
        calls = self.root / "calls.jsonl"
        env = {**os.environ, "TRISESSION_ALLOW_REAL_DELIVERY": "1", "BRIDGE_PORT": str(port),
               "BRIDGE_TOKEN_FILE": str(self.root / "bridge.token"), "BRIDGE_STATE_FILE": str(self.root / "state.json"),
               "BRIDGE_HOST": "dsh-desktop", "BRIDGE_ACCOUNT": "synthetic-account", "BRIDGE_WORKSPACE": "synthetic-project",
               "BRIDGE_SESSION": "synthetic-session", "BRIDGE_HOST_VERSION": "0.2.2-rc.5-synthetic",
               "BRIDGE_TLS_CERT": str(self.root / "good.crt"), "BRIDGE_TLS_KEY": str(self.root / "good.key"),
               "FAKE_CALLS": str(calls), "FAKE_MODE": "submitted"}
        proc = subprocess.Popen([shutil.which("node"), str(harness), str(PLUGIN)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            bridge = self.config(port, account="synthetic-account", workspace="synthetic-project")
            deadline = time.monotonic() + 5
            health = {}
            while time.monotonic() < deadline and proc.poll() is None:
                health = bridge._request("GET", "/health", require_switch=False)
                if not health.get("error"):
                    break
                time.sleep(.05)
            self.assertEqual(health.get("session_id"), "synthetic-session", health)
            with mock.patch.dict(os.environ, {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
                first = bridge.deliver(envelope("synthetic-delivery"))
                second = bridge.deliver(envelope("synthetic-delivery"))
            self.assertEqual(first.get("state"), "delivered", first)
            self.assertEqual(second.get("state"), "delivered", second)
            records = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(sum(item.get("kind") == "prompt" for item in records), 1)
        finally:
            proc.terminate()
            proc.communicate(timeout=5)
