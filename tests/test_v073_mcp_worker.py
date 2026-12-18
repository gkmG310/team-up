"""Murphy's-law unit and integration tests for the v0.7.3 stdio MCP worker server."""
from __future__ import annotations

import ast
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd import VERSION, mcp_worker
from teamupd.mcp_worker import (
    CLI_PROOF_PREFIX,
    FRAME_CONTENT_LENGTH,
    FRAME_NDJSON,
    REDACTED,
    SESSION_SCHEMA,
    InvalidFrameEncoding,
    FrameError,
    FrameReader,
    FrameWriter,
    McpWorkerServer,
    TeamUpClientError,
    TeamUpSessionClient,
    discover_session,
    main,
    redact_token,
    session_dir_candidates,
    validate_role,
)


def _token(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _write_session(session_dir: Path, port: int, token: str, **overrides) -> Path:
    session_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": SESSION_SCHEMA,
        "port": int(port),
        "token": token,
        "pid": 4242,
    }
    payload.update(overrides)
    target = session_dir / "cli-session.json"
    temporary = session_dir / "cli-session.json.tmp"
    temporary.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(temporary, target)
    return target


class FakeWorkbench:
    """Minimal loopback Team Up daemon double enforcing the CLI proof/auth contract."""

    def __init__(self, token: str | None = None, *, route=None):
        self.token = token or _token("fake-workbench")
        self.route = route
        self.proofs = 0
        self.requests: list[dict] = []
        self.force_worker_status: int | None = None
        self.force_proof_status: int | None = None
        self.drop_next = 0
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._stopped = False
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)

    def _respond(self, method: str, path: str, query: dict, body):
        if callable(self.route):
            result = self.route(method, path, query, body)
            if result is not None:
                return result
        if method == "POST" and path == "/api/mcp/worker/wait":
            return 200, {
                "ok": True,
                "timeout": True,
                "role": body.get("role") if isinstance(body, dict) else None,
                "echo": body,
            }
        if method == "GET" and path == "/api/mcp/worker/cards":
            return 200, {"ok": True, "role": query.get("role"), "queued": [], "lease": None}
        if method == "POST" and path == "/api/mcp/worker/heartbeat":
            return 200, {
                "ok": True,
                "dispatchId": body.get("dispatchId"),
                "role": body.get("role"),
                "extended": True,
            }
        if method == "POST" and path == "/api/mcp/worker/submit":
            return 200, {
                "ok": True,
                "dispatchId": body.get("dispatchId"),
                "role": body.get("role"),
                "passed": body.get("passed"),
                "retryInPlace": False,
            }
        if method == "POST" and path == "/api/mcp/worker/release":
            return 200, {
                "ok": True,
                "dispatchId": body.get("dispatchId"),
                "role": body.get("role"),
                "released": True,
            }
        return 404, {"ok": False, "code": "not_found", "error": f"unknown route {path}"}

    def _make_handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002 - silence test server logs
                pass

            def _send_json(self, payload, status: int = 200, *, close: bool = False) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                if close:
                    self.send_header("Connection", "close")
                    self.close_connection = True
                self.end_headers()
                try:
                    self.wfile.write(raw)
                    self.wfile.flush()
                except OSError:
                    pass

            def _local_host_ok(self) -> bool:
                host = (self.headers.get("Host") or "").strip().lower()
                return host in (f"127.0.0.1:{fake.port}", f"localhost:{fake.port}")

            def _headers_clean(self) -> bool:
                return not self.headers.get("Origin") and not self.headers.get("Sec-Fetch-Site")

            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.path == "/api/cli/proof":
                    with fake._lock:
                        fake.proofs += 1
                        forced = fake.force_proof_status
                    if not self._local_host_ok() or not self._headers_clean():
                        self._send_json({"ok": False, "code": "cli_access_denied"}, status=403, close=True)
                        return
                    if forced is not None:
                        self._send_json(
                            {"ok": False, "code": "proof_rejected", "error": "proof rejected"},
                            status=forced,
                            close=True,
                        )
                        return
                    challenge = (parse_qs(parsed.query, keep_blank_values=True).get("challenge") or [""])[0].strip()
                    if mcp_worker._HEX64.fullmatch(challenge) is None:
                        self._send_json({"ok": False, "code": "invalid_challenge"}, status=400, close=True)
                        return
                    proof = hmac.new(
                        fake.token.encode("utf-8"),
                        (CLI_PROOF_PREFIX + challenge).encode("ascii"),
                        hashlib.sha256,
                    ).hexdigest()
                    self._send_json({"ok": True, "proof": proof}, close=False)
                    return
                self._handle_worker("GET", parsed, None)

            def do_POST(self) -> None:
                parsed = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeError, ValueError):
                    body = None
                self._handle_worker("POST", parsed, body)

            def _handle_worker(self, method: str, parsed, body) -> None:
                with fake._lock:
                    fake.requests.append({
                        "method": method,
                        "path": parsed.path,
                        "query": parse_qs(parsed.query, keep_blank_values=True),
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "body": body,
                    })
                    drop = fake.drop_next
                    if drop > 0:
                        fake.drop_next -= 1
                    forced = fake.force_worker_status
                if drop > 0:
                    self.close_connection = True
                    try:
                        self.connection.close()
                    except OSError:
                        pass
                    return
                tokens = self.headers.get_all("X-TeamUp-CLI-Token") or []
                if (not self._local_host_ok()
                        or not self._headers_clean()
                        or len(tokens) != 1
                        or mcp_worker._HEX64.fullmatch(tokens[0].strip()) is None
                        or not hmac.compare_digest(tokens[0].strip().lower(), fake.token.lower())):
                    self._send_json(
                        {"ok": False, "code": "unauthorized", "error": "unauthorized"},
                        status=403,
                        close=True,
                    )
                    return
                if forced is not None:
                    self._send_json(
                        {"ok": False, "code": "forced_error", "error": f"forced {forced}"},
                        status=forced,
                        close=True,
                    )
                    return
                query = {
                    key: values[0]
                    for key, values in parse_qs(parsed.query, keep_blank_values=True).items()
                }
                status, payload = fake._respond(method, parsed.path, query, body)
                self._send_json(payload, status=status, close=False)

        return Handler


def _tool_call(request_id, name: str, arguments=None) -> dict:
    params = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params}


def _serve_ndjson(server: McpWorkerServer, payloads) -> tuple[bytes, list[dict]]:
    raw_in = "".join(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        for payload in payloads
    ).encode("utf-8")
    out = io.BytesIO()
    server.serve(io.BytesIO(raw_in), out)
    raw_out = out.getvalue()
    lines = [line for line in raw_out.decode("utf-8").splitlines() if line.strip()]
    return raw_out, [json.loads(line) for line in lines]


def _serve_content_length(server: McpWorkerServer, payloads) -> tuple[bytes, list[dict], int]:
    chunks = []
    for payload in payloads:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        chunks.append(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    raw_in = b"".join(chunks)
    out = io.BytesIO()
    server.serve(io.BytesIO(raw_in), out)
    raw_out = out.getvalue()
    reader = FrameReader(io.BytesIO(raw_out))
    frames = []
    while True:
        text = reader.read_frame()
        if text is None:
            break
        frames.append(json.loads(text))
    return raw_out, frames, 0 if reader.mode is None else 1


class TestFraming(unittest.TestCase):
    def test_ndjson_read_write_roundtrip_skips_blank_lines(self) -> None:
        stream = io.BytesIO(
            b'\n   \n{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
            b'{"id":2,"text":"\xe4\xb8\xad\xe6\x96\x87"}\r\n'
        )
        reader = FrameReader(stream)
        first = reader.read_frame()
        second = reader.read_frame()
        self.assertEqual(reader.mode, FRAME_NDJSON)
        self.assertEqual(json.loads(first), {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(json.loads(second), {"id": 2, "text": "中文"})
        self.assertIsNone(reader.read_frame())

        out = io.BytesIO()
        writer = FrameWriter(out, FRAME_NDJSON)
        writer.write_message({"id": 1, "text": "中文"})
        writer.write_message({"id": 2, "ok": True})
        lines = out.getvalue().decode("utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual([json.loads(line) for line in lines], [{"id": 1, "text": "中文"}, {"id": 2, "ok": True}])

    def test_content_length_read_write_roundtrip_with_headers_and_utf8(self) -> None:
        bodies = [
            json.dumps({"id": 1, "text": "中文消息"}, ensure_ascii=False).encode("utf-8"),
            json.dumps({"id": 2, "ok": True}).encode("utf-8"),
        ]
        framed = (
            b"Content-Length: " + str(len(bodies[0])).encode("ascii")
            + b"\r\nContent-Type: application/vscode-jsonrpc; charset=utf-8\r\n\r\n" + bodies[0]
            + b"content-length: " + str(len(bodies[1])).encode("ascii") + b"\r\n\r\n" + bodies[1]
        )
        reader = FrameReader(io.BytesIO(framed))
        self.assertEqual(json.loads(reader.read_frame()), {"id": 1, "text": "中文消息"})
        self.assertEqual(reader.mode, FRAME_CONTENT_LENGTH)
        self.assertEqual(json.loads(reader.read_frame()), {"id": 2, "ok": True})
        self.assertIsNone(reader.read_frame())

        out = io.BytesIO()
        writer = FrameWriter(out, FRAME_CONTENT_LENGTH)
        writer.write_message({"id": 3, "text": "中文"})
        writer.write_message({"id": 4})
        raw = out.getvalue()
        self.assertTrue(raw.startswith(b"Content-Length: "))
        parsed_reader = FrameReader(io.BytesIO(raw))
        self.assertEqual(json.loads(parsed_reader.read_frame()), {"id": 3, "text": "中文"})
        self.assertEqual(parsed_reader.mode, FRAME_CONTENT_LENGTH)
        self.assertEqual(json.loads(parsed_reader.read_frame()), {"id": 4})
        self.assertIsNone(parsed_reader.read_frame())

    def test_frame_errors_are_bounded_and_never_crash(self) -> None:
        with self.assertRaises(FrameError):
            FrameReader(io.BytesIO(b"Content-Length: nope\r\n\r\n{}")).read_frame()
        with self.assertRaises(FrameError):
            FrameReader(io.BytesIO(b"Content-Length: 10\r\n\r\n{}")).read_frame()
        with self.assertRaises(FrameError):
            FrameReader(io.BytesIO(b"Content-Length: 1\r\n\r\n")).read_frame()
        with self.assertRaises(FrameError):
            FrameReader(io.BytesIO(b"Content-Length: 999999999999\r\n\r\n")).read_frame()
        with self.assertRaises(InvalidFrameEncoding):
            FrameReader(io.BytesIO(b"\xff\xfe\n")).read_frame()

    def test_reader_detects_content_length_after_leading_blank_lines(self) -> None:
        body = b'{"id": 7}'
        raw = b"\r\n  \r\nContent-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body
        reader = FrameReader(io.BytesIO(raw))
        self.assertEqual(json.loads(reader.read_frame()), {"id": 7})
        self.assertEqual(reader.mode, FRAME_CONTENT_LENGTH)


class TestProtocol(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.log_stream = io.StringIO()
        self.client = TeamUpSessionClient(role="kimiwork", session_dir=str(self.tmp / "missing-session"))
        self.server = McpWorkerServer(role="kimiwork", client=self.client, log_stream=self.log_stream)

    def test_initialize_ping_and_notifications_ndjson(self) -> None:
        _, responses = _serve_ndjson(self.server, [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-host", "version": "1.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": "str-id", "method": "ping", "params": {}},
        ])
        self.assertEqual(len(responses), 3)
        init = responses[0]
        self.assertEqual(init["id"], 1)
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(init["result"]["capabilities"], {"tools": {}})
        self.assertEqual(init["result"]["serverInfo"], {"name": "teamup-mcp-worker", "version": VERSION})
        self.assertEqual(responses[1], {"jsonrpc": "2.0", "id": 2, "result": {}})
        self.assertEqual(responses[2], {"jsonrpc": "2.0", "id": "str-id", "result": {}})
        self.assertNotIn("teamup-mcp-worker", self.log_stream.getvalue())

    def test_notification_without_id_produces_no_response(self) -> None:
        for payload in (
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "notifications/unknown"},
            {"jsonrpc": "2.0", "method": "does/not/exist"},
        ):
            raw, responses = _serve_ndjson(self.server, [payload])
            self.assertEqual(raw, b"")
            self.assertEqual(responses, [])

    def test_content_length_framing_auto_detect_and_response_encoding(self) -> None:
        _, responses, mode_flag = _serve_content_length(self.server, [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ])
        self.assertEqual(mode_flag, 1)
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["id"], 1)
        self.assertEqual(responses[1]["id"], 2)
        names = [tool["name"] for tool in responses[1]["result"]["tools"]]
        self.assertEqual(names, list(mcp_worker.TOOL_NAMES))

        raw_out, _, _ = _serve_content_length(self.server, [
            {"jsonrpc": "2.0", "id": 5, "method": "ping"},
        ])
        self.assertTrue(raw_out.startswith(b"Content-Length: "))
        header, body = raw_out.split(b"\r\n\r\n", 1)
        declared = int(header.split(b":", 1)[1].strip())
        self.assertEqual(declared, len(body))
        self.assertEqual(json.loads(body.decode("utf-8")), {"jsonrpc": "2.0", "id": 5, "result": {}})

    def test_tools_list_schema_and_bilingual_guidance(self) -> None:
        response = self.server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = response["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], list(mcp_worker.TOOL_NAMES))
        by_name = {tool["name"]: tool for tool in tools}
        for tool in tools:
            self.assertIn("role=kimiwork", tool["description"])
            self.assertFalse(tool["inputSchema"]["additionalProperties"])
            properties = tool["inputSchema"]["properties"]
            self.assertNotIn("role", properties)

        wait = by_name["teamup_wait_for_card"]
        self.assertIn("worktreePath", wait["description"])
        self.assertIn("paths", wait["description"])
        self.assertIn("timeout: true", wait["description"])
        self.assertIn("不消耗模型 Token", wait["description"])
        self.assertIn("scheduled task", wait["description"])
        self.assertEqual(wait["inputSchema"]["properties"]["timeout_sec"]["default"], 300)
        self.assertEqual(wait["inputSchema"]["properties"]["timeout_sec"]["minimum"], 1)
        self.assertEqual(wait["inputSchema"]["properties"]["timeout_sec"]["maximum"], 300)
        self.assertEqual(wait["inputSchema"]["properties"]["auto_claim"]["default"], True)
        self.assertEqual(wait["inputSchema"].get("required", []), [])

        self.assertEqual(by_name["teamup_list_cards"]["inputSchema"]["properties"], {})
        self.assertEqual(by_name["teamup_list_cards"]["inputSchema"].get("required", []), [])

        heartbeat = by_name["teamup_heartbeat"]
        self.assertEqual(set(heartbeat["inputSchema"]["properties"]), {"dispatch_id", "message"})
        self.assertEqual(set(heartbeat["inputSchema"]["required"]), {"dispatch_id", "message"})
        self.assertIn("租约", heartbeat["description"])
        self.assertIn("lease", heartbeat["description"])

        submit = by_name["teamup_submit_card"]
        self.assertEqual(
            set(submit["inputSchema"]["properties"]),
            {"dispatch_id", "summary", "passed", "reason"},
        )
        self.assertEqual(set(submit["inputSchema"]["required"]), {"dispatch_id", "summary"})
        self.assertEqual(submit["inputSchema"]["properties"]["passed"]["default"], True)
        for required_token in (
            "retryInPlace: true",
            "outOfScopePaths",
            "verifyFailure",
            "worktreePath",
            "verifyCommands",
            "最多 3 次",
        ):
            self.assertIn(required_token, submit["description"])

        release = by_name["teamup_release_card"]
        self.assertEqual(set(release["inputSchema"]["properties"]), {"dispatch_id", "reason"})
        self.assertEqual(set(release["inputSchema"]["required"]), {"dispatch_id", "reason"})

    def test_protocol_errors_parse_invalid_request_unknown_method_invalid_params(self) -> None:
        raw_in = b"{broken json\n" + b"\xff\xfe\n" + json.dumps({"jsonrpc": "2.0", "id": 9, "method": "ping"}).encode("utf-8") + b"\n"
        out = io.BytesIO()
        self.server.serve(io.BytesIO(raw_in), out)
        lines = [json.loads(line) for line in out.getvalue().decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["error"]["code"], -32700)
        self.assertIsNone(lines[0]["id"])
        self.assertEqual(lines[1]["error"]["code"], -32700)
        self.assertIsNone(lines[1]["id"])
        self.assertEqual(lines[2], {"jsonrpc": "2.0", "id": 9, "result": {}})

        bad_frames = [
            ([1, 2, 3], -32600),
            ({"jsonrpc": "1.0", "id": 1, "method": "ping"}, -32600),
            ({"jsonrpc": "2.0", "id": 1}, -32600),
            ({"jsonrpc": "2.0", "id": True, "method": "ping"}, -32600),
            ({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": [1]}, -32602),
            ({"jsonrpc": "2.0", "id": 3, "method": "unknown/method"}, -32601),
            ({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": None}, -32602),
            ({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {}}, -32602),
            ({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "no_such_tool"}}, -32602),
            ({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "teamup_list_cards", "arguments": []}}, -32602),
        ]
        for message, code in bad_frames:
            response = self.server.handle_message(message)
            self.assertIn("error", response, message)
            self.assertEqual(response["error"]["code"], code, message)
            if isinstance(message, dict) and "id" in message and not isinstance(message.get("id"), bool):
                self.assertEqual(response["id"], message["id"])

        invalid_tool_calls = [
            ("teamup_wait_for_card", {"timeout_sec": 0}),
            ("teamup_wait_for_card", {"timeout_sec": 301}),
            ("teamup_wait_for_card", {"timeout_sec": "10"}),
            ("teamup_wait_for_card", {"timeout_sec": True}),
            ("teamup_wait_for_card", {"timeout_sec": 1.5}),
            ("teamup_wait_for_card", {"auto_claim": "true"}),
            ("teamup_wait_for_card", {"unexpected": 1}),
            ("teamup_list_cards", {"unexpected": 1}),
            ("teamup_heartbeat", {"dispatch_id": "disp-1"}),
            ("teamup_heartbeat", {"dispatch_id": "disp-1", "message": ""}),
            ("teamup_heartbeat", {"dispatch_id": 123, "message": "x"}),
            ("teamup_submit_card", {"dispatch_id": "disp-1"}),
            ("teamup_submit_card", {"dispatch_id": "disp-1", "summary": "ok", "passed": "yes"}),
            ("teamup_submit_card", {"dispatch_id": "disp-1", "summary": "ok", "unexpected": 1}),
            ("teamup_release_card", {"dispatch_id": "disp-1"}),
            ("teamup_release_card", {"dispatch_id": "disp-1", "reason": " "}),
        ]
        for index, (name, arguments) in enumerate(invalid_tool_calls, 100):
            response = self.server.handle_message(_tool_call(index, name, arguments))
            self.assertIn("error", response, (name, arguments))
            self.assertEqual(response["error"]["code"], -32602, (name, arguments))
            self.assertEqual(response["id"], index)

    def test_content_length_invalid_json_returns_parse_error_and_keeps_framing(self) -> None:
        bad = b"{bad}"
        good = json.dumps({"jsonrpc": "2.0", "id": 8, "method": "ping"}).encode("utf-8")
        raw_in = (
            b"Content-Length: " + str(len(bad)).encode("ascii") + b"\r\n\r\n" + bad
            + b"Content-Length: " + str(len(good)).encode("ascii") + b"\r\n\r\n" + good
        )
        out = io.BytesIO()
        self.server.serve(io.BytesIO(raw_in), out)
        reader = FrameReader(io.BytesIO(out.getvalue()))
        first = json.loads(reader.read_frame())
        second = json.loads(reader.read_frame())
        self.assertEqual(reader.mode, FRAME_CONTENT_LENGTH)
        self.assertEqual(first["error"]["code"], -32700)
        self.assertEqual(second, {"jsonrpc": "2.0", "id": 8, "result": {}})

    def test_tool_backend_failure_is_mcp_error_result_and_server_survives(self) -> None:
        raw, responses = _serve_ndjson(self.server, [
            _tool_call(1, "teamup_list_cards", {}),
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ])
        self.assertEqual(len(responses), 2)
        failed = responses[0]["result"]
        self.assertTrue(failed["isError"])
        payload = json.loads(failed["content"][0]["text"])
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "cli_session_unavailable")
        self.assertEqual(responses[1], {"jsonrpc": "2.0", "id": 2, "result": {}})
        self.assertIn(b'"jsonrpc"', raw)
        self.assertNotIn(b"[teamup-mcp-worker]", raw)
        self.assertIn("teamup_list_cards", self.log_stream.getvalue())

    def test_stdlib_only_imports_and_no_mcp_package(self) -> None:
        source = (REPO / "src" / "teamupd" / "mcp_worker.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        allowed_roots = set(getattr(sys, "stdlib_module_names", ())) | {"__future__", "teamupd"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    self.assertNotEqual(root, "mcp")
                    self.assertIn(root, allowed_roots, alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    self.assertEqual(node.level, 1)
                    self.assertNotIn((node.module or "").split(".")[0], {"mcp"})
                    continue
                root = (node.module or "").split(".")[0]
                self.assertNotEqual(root, "mcp")
                self.assertIn(root, allowed_roots, node.module)


class TestTeamUpWorkerTools(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.session_dir = self.tmp / "session"
        self.fake = FakeWorkbench(_token("primary-workbench"))
        self.addCleanup(self.fake.stop)
        _write_session(self.session_dir, self.fake.port, self.fake.token)
        self.client = TeamUpSessionClient(role="kimiwork", session_dir=str(self.session_dir))
        self.log_stream = io.StringIO()
        self.server = McpWorkerServer(role="kimiwork", client=self.client, log_stream=self.log_stream)

    def _call_tool(self, request_id: int, name: str, arguments=None) -> dict:
        response = self.server.handle_message(_tool_call(request_id, name, arguments))
        self.assertNotIn("error", response, response)
        return response["result"]

    def test_all_five_tools_wire_contract_and_role_binding(self) -> None:
        wait_result = self._call_tool(1, "teamup_wait_for_card", {"timeout_sec": 5, "auto_claim": False})
        self.assertFalse(wait_result["isError"])
        wait_request = self.fake.requests[-1]
        self.assertEqual((wait_request["method"], wait_request["path"]), ("POST", "/api/mcp/worker/wait"))
        self.assertEqual(wait_request["body"]["role"], "kimiwork")
        self.assertEqual(wait_request["body"]["timeout_sec"], 5)
        self.assertEqual(wait_request["body"]["timeoutSec"], 5)
        self.assertEqual(wait_request["body"]["auto_claim"], False)
        self.assertEqual(wait_request["body"]["autoClaim"], False)

        list_result = self._call_tool(2, "teamup_list_cards", {})
        self.assertFalse(list_result["isError"])
        list_request = self.fake.requests[-1]
        self.assertEqual((list_request["method"], list_request["path"]), ("GET", "/api/mcp/worker/cards"))
        self.assertEqual(list_request["query"].get("role"), ["kimiwork"])
        self.assertIsNone(list_request["body"])

        heartbeat_result = self._call_tool(3, "teamup_heartbeat", {"dispatch_id": "disp-1", "message": "half way"})
        self.assertFalse(heartbeat_result["isError"])
        heartbeat_request = self.fake.requests[-1]
        self.assertEqual(heartbeat_request["path"], "/api/mcp/worker/heartbeat")
        self.assertEqual(heartbeat_request["body"]["role"], "kimiwork")
        self.assertEqual(heartbeat_request["body"]["dispatch_id"], "disp-1")
        self.assertEqual(heartbeat_request["body"]["dispatchId"], "disp-1")
        self.assertEqual(heartbeat_request["body"]["message"], "half way")

        submit_result = self._call_tool(4, "teamup_submit_card", {"dispatch_id": "disp-1", "summary": "done"})
        self.assertFalse(submit_result["isError"])
        submit_request = self.fake.requests[-1]
        self.assertEqual(submit_request["path"], "/api/mcp/worker/submit")
        self.assertEqual(submit_request["body"]["role"], "kimiwork")
        self.assertEqual(submit_request["body"]["dispatch_id"], "disp-1")
        self.assertEqual(submit_request["body"]["summary"], "done")
        self.assertIs(submit_request["body"]["passed"], True)
        self.assertEqual(submit_request["body"]["reason"], "")

        submit_failed = self._call_tool(
            5,
            "teamup_submit_card",
            {"dispatch_id": "disp-2", "summary": "tests failed", "passed": False, "reason": "verifyFailure"},
        )
        self.assertFalse(submit_failed["isError"])
        failed_request = self.fake.requests[-1]
        self.assertIs(failed_request["body"]["passed"], False)
        self.assertEqual(failed_request["body"]["reason"], "verifyFailure")

        release_result = self._call_tool(6, "teamup_release_card", {"dispatch_id": "disp-1", "reason": "blocked"})
        self.assertFalse(release_result["isError"])
        release_request = self.fake.requests[-1]
        self.assertEqual(release_request["path"], "/api/mcp/worker/release")
        self.assertEqual(release_request["body"]["role"], "kimiwork")
        self.assertEqual(release_request["body"]["dispatch_id"], "disp-1")
        self.assertEqual(release_request["body"]["reason"], "blocked")

        for request in self.fake.requests:
            self.assertEqual(request["headers"].get("x-teamup-cli-token"), self.fake.token)
            self.assertNotIn("origin", request["headers"])
            self.assertNotIn("sec-fetch-site", request["headers"])

        # Role is bound at construction: forged role arguments are discarded, never forwarded or honored.
        forged_calls = [
            ("teamup_wait_for_card", {"role": "codex", "timeout_sec": 1}),
            ("teamup_list_cards", {"role": "codex"}),
            ("teamup_heartbeat", {"role": "codex", "dispatch_id": "disp-1", "message": "x"}),
            ("teamup_submit_card", {"role": "codex", "dispatch_id": "disp-1", "summary": "x"}),
            ("teamup_release_card", {"role": "codex", "dispatch_id": "disp-1", "reason": "x"}),
        ]
        for index, (name, arguments) in enumerate(forged_calls, 50):
            response = self.server.handle_message(_tool_call(index, name, arguments))
            self.assertNotIn("error", response)
            self.assertFalse(response["result"]["isError"])
            self.assertEqual(response["id"], index)
            request = self.fake.requests[-1]
            if request["method"] == "GET":
                self.assertEqual(request["query"].get("role"), ["kimiwork"])
            else:
                self.assertEqual(request["body"]["role"], "kimiwork")
                self.assertNotIn("codex", json.dumps(request["body"]))

        # A different bound role flows into every wire payload.
        codex_client = TeamUpSessionClient(role="codex", session_dir=str(self.session_dir))
        codex_server = McpWorkerServer(role="codex", client=codex_client, log_stream=io.StringIO())
        codex_server.handle_message(_tool_call(60, "teamup_wait_for_card", {}))
        self.assertEqual(self.fake.requests[-1]["body"]["role"], "codex")
        codex_server.handle_message(_tool_call(61, "teamup_list_cards", {}))
        self.assertEqual(self.fake.requests[-1]["query"].get("role"), ["codex"])
        codex_server.handle_message(_tool_call(62, "teamup_heartbeat", {"dispatch_id": "d", "message": "m"}))
        self.assertEqual(self.fake.requests[-1]["body"]["role"], "codex")
        codex_server.handle_message(_tool_call(63, "teamup_submit_card", {"dispatch_id": "d", "summary": "s"}))
        self.assertEqual(self.fake.requests[-1]["body"]["role"], "codex")
        codex_server.handle_message(_tool_call(64, "teamup_release_card", {"dispatch_id": "d", "reason": "r"}))
        self.assertEqual(self.fake.requests[-1]["body"]["role"], "codex")

    def test_wait_for_card_defaults_and_result_passthrough(self) -> None:
        wait_payload = {
            "ok": True,
            "timeout": False,
            "card": {"cardId": "c1", "worktreePath": "D:/wt/c1", "paths": ["src/"]},
            "lease": {"dispatchId": "disp-9"},
        }
        submit_payload = {
            "ok": True,
            "retryInPlace": True,
            "outOfScopePaths": ["README.md"],
            "verifyFailure": {"command": "python -m unittest", "exitCode": 1},
        }
        wait_calls = {"count": 0}

        def route(method, path, query, body):
            if path == "/api/mcp/worker/wait":
                wait_calls["count"] += 1
                return 200, wait_payload if wait_calls["count"] == 1 else {"ok": True, "timeout": True}
            if path == "/api/mcp/worker/submit":
                return 200, submit_payload
            return None

        self.fake.route = route
        result = self._call_tool(1, "teamup_wait_for_card", {})
        self.assertFalse(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload, wait_payload)
        request = self.fake.requests[-1]
        self.assertEqual(request["body"]["timeout_sec"], 300)
        self.assertEqual(request["body"]["timeoutSec"], 300)
        self.assertIs(request["body"]["auto_claim"], True)
        self.assertIs(request["body"]["autoClaim"], True)

        response = self.server.handle_message(
            _tool_call(2, "teamup_submit_card", {"dispatch_id": "d", "summary": "s"})
        )
        payload = json.loads(response["result"]["content"][0]["text"])
        self.assertEqual(payload, submit_payload)
        timeout_response = self.server.handle_message(_tool_call(3, "teamup_wait_for_card", {}))
        timeout_payload = json.loads(timeout_response["result"]["content"][0]["text"])
        self.assertIs(timeout_payload["timeout"], True)

    def test_wait_for_card_sets_socket_timeout_to_timeout_sec_plus_30(self) -> None:
        records: list[dict] = []
        real_connection = http.client.HTTPConnection

        class RecordingConnection(real_connection):
            def __init__(self, host, port=None, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, *args, **kwargs):
                records.append({"host": host, "port": port, "timeout": timeout})
                super().__init__(host, port, timeout, *args, **kwargs)

        with mock.patch.object(mcp_worker.http.client, "HTTPConnection", RecordingConnection):
            for timeout_sec in (1, 7, 300):
                records.clear()
                result = self._call_tool(10 + timeout_sec, "teamup_wait_for_card", {"timeout_sec": timeout_sec})
                self.assertFalse(result["isError"])
                self.assertTrue(records)
                self.assertEqual(records[-1]["host"], "127.0.0.1")
                self.assertEqual(records[-1]["port"], self.fake.port)
                self.assertEqual(records[-1]["timeout"], float(timeout_sec) + 30.0)
                self.assertGreaterEqual(records[-1]["timeout"], timeout_sec + 30)
                self.assertEqual(self.fake.requests[-1]["body"]["timeout_sec"], timeout_sec)

            records.clear()
            self._call_tool(400, "teamup_wait_for_card", {})
            self.assertEqual(records[-1]["timeout"], 330.0)

            records.clear()
            self._call_tool(401, "teamup_list_cards", {})
            self.assertEqual(records[-1]["timeout"], 35.0)

    def test_token_redaction_in_responses_errors_and_logs(self) -> None:
        token = self.fake.token

        def route(method, path, query, body):
            if path == "/api/mcp/worker/cards":
                return 200, {
                    "ok": True,
                    "echo": f"token={token}",
                    "nested": {f"key-{token}": [token.upper()]},
                    "list": [{"message": f"prefix {token} suffix"}],
                }
            if path == "/api/mcp/worker/submit":
                return 400, {"ok": False, "code": "bad_request", "error": f"leaked {token} value"}
            return None

        self.fake.route = route
        raw_out, responses = _serve_ndjson(self.server, [
            _tool_call(1, "teamup_list_cards", {}),
            _tool_call(2, "teamup_submit_card", {"dispatch_id": "d", "summary": "s"}),
        ])
        self.assertEqual(len(responses), 2)
        list_result = responses[0]["result"]
        self.assertFalse(list_result["isError"])
        self.assertNotIn(token.lower(), json.dumps(list_result).lower())
        self.assertIn(REDACTED, json.dumps(list_result))
        self.assertEqual(json.loads(list_result["content"][0]["text"])["echo"], f"token={REDACTED}")

        submit_result = responses[1]["result"]
        self.assertTrue(submit_result["isError"])
        self.assertNotIn(token.lower(), submit_result["content"][0]["text"].lower())
        self.assertIn(REDACTED, submit_result["content"][0]["text"])
        self.assertNotIn(token.lower(), raw_out.decode("utf-8").lower())
        self.assertNotIn(token.lower(), self.log_stream.getvalue().lower())

        with self.assertRaises(TeamUpClientError) as ctx:
            self.client.call("POST", "/api/mcp/worker/submit", data={"x": 1})
        self.assertEqual(ctx.exception.code, "bad_request")
        self.assertEqual(ctx.exception.status, 400)
        self.assertNotIn(token.lower(), str(ctx.exception).lower())
        self.assertIn(REDACTED, str(ctx.exception))

        direct = redact_token({"token": token, token: [token.upper(), "safe"]}, token)
        self.assertEqual(direct["token"], REDACTED)
        self.assertEqual(direct[REDACTED], [REDACTED, "safe"])

    def test_unexpected_tool_exception_is_redacted_and_server_survives(self) -> None:
        self._call_tool(1, "teamup_list_cards", {})
        token = self.fake.token
        with mock.patch.object(self.client, "heartbeat", side_effect=RuntimeError(f"boom {token}")):
            raw, responses = _serve_ndjson(self.server, [
                _tool_call(2, "teamup_heartbeat", {"dispatch_id": "d", "message": "m"}),
                {"jsonrpc": "2.0", "id": 3, "method": "ping"},
            ])
        self.assertEqual(len(responses), 2)
        result = responses[0]["result"]
        self.assertTrue(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["error"], "tool_execution_failed")
        self.assertNotIn(token.lower(), raw.decode("utf-8").lower())
        self.assertNotIn(token.lower(), self.log_stream.getvalue().lower())
        self.assertEqual(responses[1], {"jsonrpc": "2.0", "id": 3, "result": {}})


class TestHotReloadAndDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.session_dir = self.tmp / "session"

    def _stop_fake(self, fake: FakeWorkbench) -> None:
        try:
            fake.stop()
        except Exception:
            pass

    def test_reconnect_after_connection_refused_reloads_session_file(self) -> None:
        fake_a = FakeWorkbench(_token("hot-a"))
        self.addCleanup(self._stop_fake, fake_a)
        fake_b = FakeWorkbench(_token("hot-b"))
        self.addCleanup(self._stop_fake, fake_b)
        _write_session(self.session_dir, fake_a.port, fake_a.token)
        client = TeamUpSessionClient(role="kimiwork", session_dir=str(self.session_dir), request_timeout=2.0)
        self.assertEqual(client.list_cards()["role"], "kimiwork")
        self.assertEqual(client.session.port, fake_a.port)

        # Simulate `teamup reload --wait`: old listener goes away, new daemon publishes a new session file.
        fake_a.stop()
        _write_session(self.session_dir, fake_b.port, fake_b.token)
        result = client.list_cards()
        self.assertTrue(result["ok"])
        self.assertEqual(result["role"], "kimiwork")
        self.assertEqual(client.session.port, fake_b.port)
        self.assertEqual(client.session.token, fake_b.token)
        self.assertEqual(len(fake_a.requests), 1)
        self.assertEqual(len(fake_b.requests), 1)

    def test_reconnect_after_dropped_connection_reloads_once(self) -> None:
        fake = FakeWorkbench(_token("drop-connection"))
        self.addCleanup(self._stop_fake, fake)
        fake.drop_next = 1
        _write_session(self.session_dir, fake.port, fake.token)
        client = TeamUpSessionClient(role="kimiwork", session_dir=str(self.session_dir), request_timeout=2.0)
        result = client.list_cards()
        self.assertTrue(result["ok"])
        self.assertEqual(len(fake.requests), 2)
        self.assertGreaterEqual(fake.proofs, 2)
        self.assertEqual([request["path"] for request in fake.requests], ["/api/mcp/worker/cards"] * 2)

    def test_reconnect_after_403_reloads_new_session_and_retries(self) -> None:
        fake_a = FakeWorkbench(_token("403-a"))
        self.addCleanup(self._stop_fake, fake_a)
        fake_b = FakeWorkbench(_token("403-b"))
        self.addCleanup(self._stop_fake, fake_b)
        _write_session(self.session_dir, fake_a.port, fake_a.token)
        client = TeamUpSessionClient(role="kimiwork", session_dir=str(self.session_dir), request_timeout=2.0)
        self.assertTrue(client.list_cards()["ok"])
        self.assertEqual(len(fake_a.requests), 1)

        fake_a.force_worker_status = 403
        _write_session(self.session_dir, fake_b.port, fake_b.token)
        result = client.list_cards()
        self.assertTrue(result["ok"])
        self.assertEqual(len(fake_a.requests), 2)
        self.assertEqual(len(fake_b.requests), 1)
        self.assertEqual(client.session.port, fake_b.port)

    def test_retry_is_bounded_to_one_retry(self) -> None:
        fake = FakeWorkbench(_token("always-403"))
        self.addCleanup(self._stop_fake, fake)
        fake.force_worker_status = 403
        _write_session(self.session_dir, fake.port, fake.token)
        client = TeamUpSessionClient(role="kimiwork", session_dir=str(self.session_dir), request_timeout=2.0)
        with self.assertRaises(TeamUpClientError) as ctx:
            client.list_cards()
        self.assertEqual(ctx.exception.code, "forced_error")
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(len(fake.requests), 2)
        self.assertEqual(fake.proofs, 2)

    def test_proof_failure_reloads_once_then_raises_stale(self) -> None:
        fake = FakeWorkbench(_token("proof-rejected"))
        self.addCleanup(self._stop_fake, fake)
        client = TeamUpSessionClient(role="kimiwork", session_dir=str(self.session_dir), request_timeout=2.0)
        # Point the session file at a wrong token while the daemon still computes proof for its own token.
        _write_session(self.session_dir, fake.port, _token("stale-token"))
        with self.assertRaises(TeamUpClientError) as ctx:
            client.list_cards()
        self.assertEqual(ctx.exception.code, "cli_session_stale")
        self.assertEqual(fake.proofs, 2)
        self.assertEqual(len(fake.requests), 0)

    def test_session_dir_candidates_precedence(self) -> None:
        explicit = self.tmp / "explicit"
        override = self.tmp / "override"
        home = self.tmp / "home"
        self.assertEqual(
            session_dir_candidates(str(explicit), environ={"TEAMUP_SESSION_DIR": str(override)}, home=home),
            [explicit],
        )
        self.assertEqual(
            session_dir_candidates(None, environ={"TEAMUP_SESSION_DIR": str(override)}, home=home),
            [override],
        )
        relative_env = {"TEAMUP_SESSION_DIR": "relative-session-dir"}
        if os.name == "nt":
            relative_env["LOCALAPPDATA"] = str(self.tmp / "local")
        candidates = session_dir_candidates(None, environ=relative_env, home=home)
        if os.name == "nt":
            self.assertEqual(candidates[0], self.tmp / "local" / "TeamUp")

        xdg = self.tmp / "xdg-data"
        xdg_candidates = session_dir_candidates(
            None,
            environ={"XDG_DATA_HOME": str(xdg), "TEAMUP_SESSION_DIR": ""},
            home=home,
        )
        self.assertIn(xdg / "teamup", xdg_candidates)
        self.assertIn(home / ".local" / "share" / "teamup", xdg_candidates)
        self.assertIn(home / ".local" / "state" / "teamup", xdg_candidates)

    def test_discover_session_explicit_env_xdg_and_home_fallback(self) -> None:
        token = _token("discover")
        explicit = self.tmp / "explicit"
        _write_session(explicit, 12345, token)
        self.assertEqual(discover_session(str(explicit)).port, 12345)

        env_dir = self.tmp / "env-session"
        _write_session(env_dir, 12346, token)
        self.assertEqual(
            discover_session(None, environ={"TEAMUP_SESSION_DIR": str(env_dir)}, home=self.tmp / "empty-home").port,
            12346,
        )

        xdg_root = self.tmp / "xdg"
        _write_session(xdg_root / "teamup", 12347, token)
        home_local = self.tmp / "home-xdg"
        (home_local / "AppData" / "Local" / "TeamUp").mkdir(parents=True)
        self.assertEqual(
            discover_session(None, environ={"XDG_DATA_HOME": str(xdg_root)}, home=home_local).port,
            12347,
        )

        home_share = self.tmp / "home-share"
        _write_session(home_share / ".local" / "share" / "teamup", 12348, token)
        self.assertEqual(discover_session(None, environ={}, home=home_share).port, 12348)

    def test_discover_session_rejects_missing_and_malformed_files(self) -> None:
        token = _token("malformed")
        missing = self.tmp / "missing"
        missing.mkdir()
        with self.assertRaises(TeamUpClientError) as ctx:
            discover_session(str(missing))
        self.assertEqual(ctx.exception.code, "cli_session_unavailable")

        valid = {"schema": SESSION_SCHEMA, "port": 1234, "token": token}
        malformed_cases = [
            ("bad-schema", json.dumps({**valid, "schema": "other"})),
            ("bad-port-zero", json.dumps({**valid, "port": 0})),
            ("bad-port-high", json.dumps({**valid, "port": 65536})),
            ("bad-port-type", json.dumps({**valid, "port": "1234"})),
            ("bad-token", json.dumps({**valid, "token": token[:-1]})),
            ("not-object", "[1, 2, 3]"),
            ("duplicate-keys", '{"schema": "' + SESSION_SCHEMA + '", "schema": "' + SESSION_SCHEMA
             + '", "port": 1234, "token": "' + token + '"}'),
            ("oversized", "{" + " " * 5000 + "}"),
            ("invalid-json", "{nope"),
        ]
        for name, raw in malformed_cases:
            case_dir = self.tmp / name
            case_dir.mkdir()
            (case_dir / "cli-session.json").write_text(raw, encoding="utf-8")
            with self.assertRaises(TeamUpClientError, msg=name) as ctx:
                discover_session(str(case_dir))
            self.assertEqual(ctx.exception.code, "cli_session_unavailable", name)

    @unittest.skipIf(os.name == "nt", "symlink creation requires elevated privileges on Windows")
    def test_discover_session_rejects_symlink_session_file(self) -> None:
        real_dir = self.tmp / "real"
        token = _token("symlink")
        target = _write_session(real_dir, 1234, token)
        link_dir = self.tmp / "link"
        link_dir.mkdir()
        link = link_dir / "cli-session.json"
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("symlink not permitted")
        with self.assertRaises(TeamUpClientError) as ctx:
            discover_session(str(link_dir))
        self.assertEqual(ctx.exception.code, "cli_session_unavailable")

    def test_role_validation(self) -> None:
        self.assertEqual(validate_role("kimiwork"), "kimiwork")
        self.assertEqual(validate_role("a1"), "a1")
        self.assertEqual(validate_role("codex_2-worker"), "codex_2-worker")
        for bad in ("", "a", "Kimiwork", "1codex", "codex space", "codex!", "a" * 33, None, 123):
            with self.assertRaises(ValueError, msg=repr(bad)):
                validate_role(bad)
            with self.assertRaises(ValueError, msg=repr(bad)):
                TeamUpSessionClient(role=bad)


class TestCliEntrypoint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.session_dir = self.tmp / "session"
        self.fake = FakeWorkbench(_token("cli-entry"))
        self.addCleanup(self.fake.stop)
        _write_session(self.session_dir, self.fake.port, self.fake.token)

    def test_main_invalid_role_exits_nonzero_without_stdout(self) -> None:
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            with self.assertRaises(SystemExit) as ctx:
                main(
                    ["--role", "KimiWork"],
                    stdin=io.BytesIO(b""),
                    stdout=io.BytesIO(),
                    stderr=err,
                )
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("--role", err.getvalue())

    def test_main_ndjson_end_to_end_writes_only_protocol_to_stdout(self) -> None:
        payloads = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            _tool_call(3, "teamup_list_cards", {}),
            _tool_call(4, "teamup_wait_for_card", {"timeout_sec": 2, "auto_claim": True}),
        ]
        raw_in = "".join(json.dumps(payload) + "\n" for payload in payloads).encode("utf-8")
        out = io.BytesIO()
        err = io.StringIO()
        code = main(
            ["--role", "kimiwork", "--session-dir", str(self.session_dir)],
            stdin=io.BytesIO(raw_in),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 0)
        raw_out = out.getvalue()
        lines = [json.loads(line) for line in raw_out.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual([response["id"] for response in lines], [1, 2, 3, 4])
        self.assertEqual(lines[0]["result"]["serverInfo"]["version"], VERSION)
        self.assertEqual(lines[1]["result"], {})
        self.assertFalse(lines[2]["result"]["isError"])
        self.assertFalse(lines[3]["result"]["isError"])
        self.assertEqual(self.fake.requests[-1]["body"]["role"], "kimiwork")
        self.assertEqual(self.fake.requests[-1]["body"]["timeout_sec"], 2)
        self.assertNotIn(self.fake.token.lower(), raw_out.decode("utf-8").lower())
        self.assertNotIn("[teamup-mcp-worker]", raw_out.decode("utf-8"))
        self.assertEqual(err.getvalue(), "")

    def test_main_content_length_end_to_end(self) -> None:
        payloads = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ]
        chunks = []
        for payload in payloads:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            chunks.append(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
        out = io.BytesIO()
        err = io.StringIO()
        code = main(
            ["--role", "kimiwork", "--session-dir", str(self.session_dir)],
            stdin=io.BytesIO(b"".join(chunks)),
            stdout=out,
            stderr=err,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        reader = FrameReader(io.BytesIO(out.getvalue()))
        first = json.loads(reader.read_frame())
        second = json.loads(reader.read_frame())
        self.assertEqual(reader.mode, FRAME_CONTENT_LENGTH)
        self.assertIsNone(reader.read_frame())
        self.assertEqual(first["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(
            [tool["name"] for tool in second["result"]["tools"]],
            list(mcp_worker.TOOL_NAMES),
        )

    def test_module_invocation_via_python_m(self) -> None:
        env = os.environ.copy()
        source_path = str(REPO / "src")
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = source_path + (os.pathsep + existing if existing else "")
        env["PYTHONIOENCODING"] = "utf-8"
        raw_in = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"
        ).encode("utf-8")
        completed = subprocess.run(
            [sys.executable, "-m", "teamupd.mcp_worker", "--role", "kimiwork"],
            input=raw_in,
            capture_output=True,
            timeout=30,
            cwd=str(REPO),
            env=env,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8", "replace"))
        responses = [
            json.loads(line)
            for line in completed.stdout.decode("utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual([response["id"] for response in responses], [1, 2])
        self.assertEqual(responses[0]["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(responses[1]["result"], {})
        self.assertEqual(completed.stderr.decode("utf-8").strip(), "")


if __name__ == "__main__":
    unittest.main()
