"""Tests for Team Up v0.7.2 (E7/E8): diagnostics tracker, sandbox preview and UI snapshots."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
for _path in (SRC, SCRIPTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from teamupd.diagnostics import (  # noqa: E402
    DEFAULT_SLOW_OP_THRESHOLDS,
    DiagnosticsTracker,
    classify_failure_scope,
)
import preview_sandbox  # noqa: E402
import ui_snapshot  # noqa: E402


SECRET_SK = "sk-proj-AbCdEfGhIjKlMnOpQrStUvWx"
SECRET_BEARER = "Bearer abcdef1234567890ABCDEF"
SECRET_TOKEN_VALUE = "super_secret_token_12345"
SECRET_PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEowIBAAKCAQEA1234567890abcdefghijklmnopqrstuvwxyzABCD\n"
    "-----END RSA PRIVATE KEY-----"
)


class _CapturedOutput:
    def __init__(self) -> None:
        self.buffer = io.BytesIO()

    def getvalue(self) -> str:
        return self.buffer.getvalue().decode("utf-8")


class ClassifyFailureScopeTests(unittest.TestCase):
    def test_external_reason_codes_and_status(self) -> None:
        external = (
            "headless_quota_exceeded",
            "headless_auth_failed",
            "headless_timed_out",
            "headless_stalled",
            "headless_zero_progress_stalled",
            "headless_cli_failed",
            "headless_cli_exit_2",
            "headless_launch_failed",
            "network_error",
            "rate_limited",
            "rate_limit_exceeded",
            "request_timeout",
            "connection_reset",
            "upstream_unavailable",
            "网络超时",
            "上游限流",
            "外部 CLI 崩退",
        )
        for code in external:
            with self.subTest(code=code):
                self.assertEqual(classify_failure_scope(code), "external")
        self.assertEqual(classify_failure_scope("anything", status_code=429), "external")
        self.assertEqual(classify_failure_scope("", status_code=408), "external")
        self.assertEqual(classify_failure_scope("unknown_failure"), "external")

    def test_internal_reason_codes_and_daemon_5xx(self) -> None:
        internal = (
            "internal_error",
            "daemon_error",
            "state_machine_stuck",
            "state_stuck",
            "deadlock_detected",
            "protocol_error",
            "protocol_version_mismatch",
            "schema_validation_failed",
            "schema_mismatch",
            "uncaught_exception",
            "unhandled_exception",
            "invariant_violation",
            "状态机卡死",
            "协议校验失败",
            "未捕获异常",
        )
        for code in internal:
            with self.subTest(code=code):
                self.assertEqual(classify_failure_scope(code), "internal")
        for status in (500, 502, 503, 504, 599):
            with self.subTest(status=status):
                self.assertEqual(classify_failure_scope("unknown", status_code=status), "internal")
        self.assertEqual(classify_failure_scope("", status_code=500), "internal")
        self.assertEqual(classify_failure_scope("HEADLESS_TIMED_OUT"), "external")


class DiagnosticsTrackerIncidentTests(unittest.TestCase):
    def test_fingerprint_is_stable_and_uses_top_three_frames(self) -> None:
        tracker = DiagnosticsTracker()
        first = tracker.record_incident(
            scope="external",
            category="rate_limit",
            message="  Too   Many Requests  ",
            stack_frames=("a.py:1", "b.py:2", "c.py:3", "d.py:4"),
        )
        self.assertEqual(len(first["fingerprint"]), 12)
        int(first["fingerprint"], 16)
        same = DiagnosticsTracker().record_incident(
            scope="external",
            category="Rate_Limit",  # category is sanitized/kept; case fold only changes case
            message="too many requests",
            stack_frames=("a.py:1", "b.py:2", "c.py:3", "different.py:9"),
        )
        self.assertEqual(first["fingerprint"], same["fingerprint"])
        # Secret rotation must not change the sanitized summary fingerprint.
        with_secret = tracker.record_incident(
            scope="external",
            category="rate_limit",
            message=f"too many requests {SECRET_SK}",
        )
        with_other_secret = tracker.record_incident(
            scope="external",
            category="rate_limit",
            message=f"too many requests {SECRET_SK[:-2]}ZZ",
        )
        self.assertEqual(with_secret["fingerprint"], with_other_secret["fingerprint"])

        changed_scope = tracker.record_incident(scope="internal", category="rate_limit", message="too many requests")
        changed_message = tracker.record_incident(scope="external", category="rate_limit", message="other message")
        changed_frame = tracker.record_incident(
            scope="external",
            category="rate_limit",
            message="too many requests",
            stack_frames=("a.py:1", "b.py:2", "changed.py:3"),
        )
        self.assertNotEqual(first["fingerprint"], changed_scope["fingerprint"])
        self.assertNotEqual(first["fingerprint"], changed_message["fingerprint"])
        self.assertNotEqual(
            tracker.record_incident(
                scope="external",
                category="rate_limit",
                message="too many requests",
                stack_frames=("a.py:1", "b.py:2", "c.py:3"),
            )["fingerprint"],
            changed_frame["fingerprint"],
        )

    def test_aggregation_recent_contexts_and_sanitization(self) -> None:
        tracker = DiagnosticsTracker()
        record = None
        for index in range(7):
            record = tracker.record_incident(
                scope="external",
                category="auth",
                message=f"Authorization: {SECRET_BEARER} token={SECRET_TOKEN_VALUE}",
                role="codex",
                task_ref=f"TASK-{index}",
                card_id="card-1",
                status_code=401,
                context={
                    "attempt": index,
                    "headers": {"Authorization": SECRET_BEARER},
                    "apiKey": SECRET_SK,
                    "nested": [{"token": SECRET_TOKEN_VALUE}],
                    "pem": SECRET_PEM,
                },
            )
        assert record is not None
        self.assertEqual(record["count"], 7)
        self.assertLessEqual(len(record["recentContexts"]), 5)
        self.assertEqual(len(record["recentContexts"]), 5)
        self.assertEqual(record["recentContexts"][-1]["context"]["attempt"], 6)
        self.assertEqual(record["recentContexts"][0]["context"]["attempt"], 2)
        self.assertEqual(record["role"], "codex")
        self.assertEqual(record["statusCode"], 401)
        self.assertTrue(record["firstSeen"])
        self.assertTrue(record["lastSeen"])

        dumped = json.dumps(record, ensure_ascii=False)
        for raw_secret in (SECRET_SK, SECRET_BEARER, SECRET_TOKEN_VALUE, "MIIEowIBAAKCAQEA"):
            self.assertNotIn(raw_secret, dumped)
        self.assertIn("[SECRET_REDACTED]", dumped)

        snapshot = tracker.snapshot()
        dumped_snapshot = json.dumps(snapshot, ensure_ascii=False)
        for raw_secret in (SECRET_SK, SECRET_BEARER, SECRET_TOKEN_VALUE, "MIIEowIBAAKCAQEA"):
            self.assertNotIn(raw_secret, dumped_snapshot)

    def test_snapshot_shape_counts_and_read_only_copies(self) -> None:
        tracker = DiagnosticsTracker()
        tracker.record_incident(scope="external", category="net", message="timeout one")
        tracker.record_incident(scope="external", category="net", message="timeout two")
        tracker.record_incident(scope="internal", category="bug", message="internal failure")
        snap = tracker.snapshot(limit_incidents=10, limit_slow_ops=10)
        self.assertEqual(
            set(snap),
            {"externalCount", "internalCount", "totalIncidentEvents", "incidents", "slowOps", "slowOpStats"},
        )
        self.assertEqual(snap["externalCount"], 2)
        self.assertEqual(snap["internalCount"], 1)
        self.assertEqual(snap["totalIncidentEvents"], 3)
        self.assertEqual(len(snap["incidents"]), 3)
        self.assertEqual(len(tracker.snapshot(limit_incidents=1)["incidents"]), 1)

        first_incident = snap["incidents"][0]
        self.assertIn("fingerprint", first_incident)
        self.assertIn("count", first_incident)
        self.assertIn("recentContexts", first_incident)
        # Mutating snapshot output must not affect tracker state.
        snap["incidents"][0]["count"] = 999
        snap["incidents"][0]["recentContexts"].append({"tampered": True})
        snap["incidents"].clear()
        fresh = tracker.snapshot()
        self.assertEqual(len(fresh["incidents"]), 3)
        self.assertTrue(all(item["count"] == 1 for item in fresh["incidents"]))
        self.assertEqual(len(fresh["incidents"][0]["recentContexts"]), 1)

    def test_lru_eviction_at_128_fingerprints(self) -> None:
        tracker = DiagnosticsTracker()
        for index in range(128):
            tracker.record_incident(scope="external", category="cat", message=f"failure {index}")
        # Refresh the oldest fingerprint so it becomes most recently used.
        tracker.record_incident(scope="external", category="cat", message="failure 0")
        tracker.record_incident(scope="external", category="cat", message="failure 128")
        snap = tracker.snapshot(limit_incidents=500)
        self.assertEqual(len(snap["incidents"]), 128)
        summaries = {item["summary"] for item in snap["incidents"]}
        self.assertIn("failure 0", summaries)
        self.assertIn("failure 128", summaries)
        self.assertNotIn("failure 1", summaries)
        self.assertEqual(snap["externalCount"], 130)
        self.assertEqual(snap["totalIncidentEvents"], 130)
        # Refreshing an existing fingerprint aggregates instead of creating a new bucket.
        refreshed = tracker.record_incident(scope="external", category="cat", message="failure 0")
        self.assertEqual(refreshed["count"], 3)
        self.assertEqual(len(tracker.snapshot(limit_incidents=500)["incidents"]), 128)

    def test_invalid_scope_is_classified_and_thread_safe(self) -> None:
        tracker = DiagnosticsTracker()
        inferred = tracker.record_incident(scope="weird", category="headless_timed_out", message="x")
        self.assertEqual(inferred["scope"], "external")
        inferred_internal = tracker.record_incident(
            scope="weird",
            category="protocol_error",
            message="x",
            status_code=500,
        )
        self.assertEqual(inferred_internal["scope"], "internal")

        errors: list[BaseException] = []

        def worker() -> None:
            try:
                for _ in range(25):
                    tracker.record_incident(scope="external", category="net", message="parallel failure")
            except BaseException as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        snap = tracker.snapshot()
        parallel = [item for item in snap["incidents"] if item["summary"] == "parallel failure"]
        self.assertEqual(len(parallel), 1)
        self.assertEqual(parallel[0]["count"], 100)
        self.assertEqual(snap["externalCount"], 101)
        self.assertEqual(snap["internalCount"], 1)
        self.assertEqual(snap["totalIncidentEvents"], 102)


class DiagnosticsTrackerSlowOpTests(unittest.TestCase):
    def test_default_thresholds_and_explicit_threshold(self) -> None:
        self.assertEqual(DEFAULT_SLOW_OP_THRESHOLDS["sqlite"], 150.0)
        self.assertEqual(DEFAULT_SLOW_OP_THRESHOLDS["git"], 800.0)
        self.assertEqual(DEFAULT_SLOW_OP_THRESHOLDS["http"], 500.0)
        tracker = DiagnosticsTracker()
        self.assertIsNone(tracker.record_slow_op(kind="sqlite", op="query", duration_ms=149.9))
        self.assertIsNone(tracker.record_slow_op(kind="git", op="status", duration_ms=799.9))
        self.assertIsNone(tracker.record_slow_op(kind="http", op="GET", duration_ms=499.9))
        sqlite_op = tracker.record_slow_op(kind="sqlite", op="query", duration_ms=150.0)
        git_op = tracker.record_slow_op(kind="git", op="status", duration_ms=800.0)
        http_op = tracker.record_slow_op(kind="http", op="GET", duration_ms=500.0)
        self.assertIsNotNone(sqlite_op)
        self.assertIsNotNone(git_op)
        self.assertIsNotNone(http_op)
        assert sqlite_op is not None and git_op is not None and http_op is not None
        self.assertEqual(sqlite_op["kind"], "sqlite")
        self.assertEqual(sqlite_op["durationMs"], 150.0)
        self.assertEqual(sqlite_op["thresholdMs"], 150.0)
        self.assertTrue(sqlite_op["ok"])
        self.assertTrue(sqlite_op["ts"])
        self.assertIsNone(tracker.record_slow_op(kind="sqlite", op="x", duration_ms=9, threshold_ms=10))
        custom = tracker.record_slow_op(kind="sqlite", op="x", duration_ms=10, threshold_ms=10, ok=False)
        self.assertIsNotNone(custom)
        assert custom is not None
        self.assertFalse(custom["ok"])
        self.assertEqual(custom["thresholdMs"], 10.0)

    def test_target_and_active_counts_are_sanitized(self) -> None:
        tracker = DiagnosticsTracker()
        entry = tracker.record_slow_op(
            kind="http",
            op="POST /api/lead",
            duration_ms=900,
            target=f"https://example.test/api?token={SECRET_TOKEN_VALUE} Authorization: {SECRET_BEARER}",
            active_counts={"inflight": 3, "active": {"codex": 2}, "secret": SECRET_SK},
        )
        self.assertIsNotNone(entry)
        assert entry is not None
        dumped = json.dumps(entry, ensure_ascii=False)
        for raw_secret in (SECRET_TOKEN_VALUE, SECRET_BEARER, SECRET_SK):
            self.assertNotIn(raw_secret, dumped)
        self.assertEqual(entry["activeCounts"]["inflight"], 3)
        self.assertEqual(entry["activeCounts"]["active"]["codex"], 2)

    def test_ring_buffer_bound_and_stats(self) -> None:
        tracker = DiagnosticsTracker()
        for index in range(70):
            recorded = tracker.record_slow_op(
                kind="http",
                op=f"GET /api/items/{index}",
                duration_ms=500 + index,
            )
            self.assertIsNotNone(recorded)
        snap = tracker.snapshot(limit_slow_ops=100)
        self.assertEqual(len(snap["slowOps"]), 64)
        self.assertEqual(snap["slowOps"][0]["op"], "GET /api/items/69")
        self.assertNotIn("GET /api/items/0", {item["op"] for item in snap["slowOps"]})
        self.assertTrue(any(item["op"] == "GET /api/items/6" for item in snap["slowOps"]))
        stats = snap["slowOpStats"]["http"]
        self.assertEqual(stats["count"], 70)
        self.assertEqual(stats["maxMs"], 569.0)
        # nearest-rank p95 over 500..569 (70 values): index ceil(66.5)-1 = 66 -> 566
        self.assertEqual(stats["p95Ms"], 566.0)
        self.assertEqual(len(tracker.snapshot(limit_slow_ops=2)["slowOps"]), 2)

    def test_p95_and_multiple_kinds(self) -> None:
        tracker = DiagnosticsTracker()
        for duration in (150, 300, 150):
            tracker.record_slow_op(kind="git", op="diff", duration_ms=duration, threshold_ms=100)
        tracker.record_slow_op(kind="sqlite", op="write", duration_ms=200)
        snap = tracker.snapshot()
        self.assertEqual(snap["slowOpStats"]["git"], {"count": 3, "maxMs": 300.0, "p95Ms": 300.0})
        self.assertEqual(snap["slowOpStats"]["sqlite"], {"count": 1, "maxMs": 200.0, "p95Ms": 200.0})
        self.assertNotIn("http", snap["slowOpStats"])


def _create_source_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, task_ref TEXT, body TEXT);
            CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, task_ref TEXT, text TEXT, meta_json TEXT);
            CREATE TABLE runs (run_id TEXT PRIMARY KEY, title TEXT, spec_json TEXT, workspace_path TEXT);
            CREATE TABLE tasks (run_id TEXT, card_id TEXT, title TEXT, summary TEXT, review_feedback TEXT);
            CREATE TABLE settings (key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT);
            CREATE TABLE telemetry_events (id INTEGER PRIMARY KEY AUTOINCREMENT, event_name TEXT, meta_json TEXT);
            """
        )
        home_path = str(Path.home() / "private-workspace" / "secret.txt")
        conn.execute(
            "INSERT INTO messages(task_ref, body) VALUES (?, ?)",
            ("TASK-1", f"token={SECRET_TOKEN_VALUE} Authorization: {SECRET_BEARER} home={home_path}"),
        )
        conn.execute(
            "INSERT INTO events(task_ref, text, meta_json) VALUES (?, ?, ?)",
            (
                "TASK-1",
                f"upstream error {SECRET_SK}",
                json.dumps({"apiKey": SECRET_SK, "pem": SECRET_PEM, "safe": "keep-me"}),
            ),
        )
        conn.execute(
            "INSERT INTO runs(run_id, title, spec_json, workspace_path) VALUES (?, ?, ?, ?)",
            (
                "run-1",
                f"Fix {SECRET_SK}",
                json.dumps({"workspace": home_path, "flag": True}),
                r"C:\Users\Alice\Work\repo",
            ),
        )
        conn.execute(
            "INSERT INTO tasks(run_id, card_id, title, summary, review_feedback) VALUES (?, ?, ?, ?, ?)",
            (
                "run-1",
                "card-1",
                "Card token secret",
                f"summary /home/bob/project/key.txt and {SECRET_BEARER}",
                f"feedback token={SECRET_TOKEN_VALUE}",
            ),
        )
        conn.execute(
            "INSERT INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)",
            (
                "hosts",
                json.dumps({"token": SECRET_SK, "homeDir": home_path, "safe": [1, 2]}),
                "2026-01-01T00:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO telemetry_events(event_name, meta_json) VALUES (?, ?)",
            ("dispatch_failed", f"Bearer {SECRET_SK} at C:\\Users\\Alice\\AppData\\Local\\x"),
        )
        conn.commit()
    finally:
        conn.close()


class PreviewSandboxTests(unittest.TestCase):
    def test_create_sanitized_sandbox_db_copies_and_scrubs_without_touching_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "real.sqlite3"
            dest = tmp_path / "sandbox" / "teamup.sqlite3"
            _create_source_db(source)
            source_bytes_before = source.read_bytes()
            source_hash_before = hashlib.sha256(source_bytes_before).hexdigest()
            self.assertTrue(SECRET_SK.encode("utf-8") in source_bytes_before, "fixture should contain raw secret")

            stats = preview_sandbox.create_sanitized_sandbox_db(source, dest)

            source_bytes_after = source.read_bytes()
            source_hash_after = hashlib.sha256(source_bytes_after).hexdigest()
            self.assertEqual(source_hash_before, source_hash_after)
            self.assertTrue(source_bytes_before == source_bytes_after, "source bytes changed")
            self.assertTrue(dest.is_file())
            self.assertTrue(stats["vacuumed"])
            self.assertGreaterEqual(stats["rowsSanitized"], 6)
            self.assertGreaterEqual(stats["fieldsSanitized"], 8)
            self.assertIn("messages", stats["tables"])
            self.assertIn("settings", stats["tables"])

            dest_blob = dest.read_bytes()
            home_text = str(Path.home())
            for sensitive in (
                SECRET_SK,
                "abcdef1234567890ABCDEF",
                SECRET_TOKEN_VALUE,
                "MIIEowIBAAKCAQEA",
                home_text,
                r"C:\Users\Alice",
                "/home/bob",
                "private-workspace",
            ):
                self.assertTrue(
                    sensitive.encode("utf-8") not in dest_blob,
                    f"dest leaked sensitive value: {sensitive[:24]}",
                )

            conn = sqlite3.connect(str(dest))
            try:
                msg_body = conn.execute("SELECT body FROM messages").fetchone()[0]
                self.assertIn("[SECRET_REDACTED]", msg_body)
                self.assertIn("[USER_HOME]", msg_body)
                event_meta = json.loads(conn.execute("SELECT meta_json FROM events").fetchone()[0])
                self.assertEqual(event_meta["apiKey"], "[SECRET_REDACTED]")
                self.assertEqual(event_meta["safe"], "keep-me")
                setting = json.loads(conn.execute("SELECT value_json FROM settings WHERE key='hosts'").fetchone()[0])
                self.assertEqual(setting["token"], "[SECRET_REDACTED]")
                self.assertEqual(setting["safe"], [1, 2])
                self.assertNotIn(home_text, setting["homeDir"])
                self.assertIn("[USER_HOME]", setting["homeDir"])
                run_row = conn.execute("SELECT title, spec_json, workspace_path FROM runs").fetchone()
                self.assertNotIn(SECRET_SK, run_row[0])
                self.assertNotIn(home_text, run_row[1])
                self.assertNotIn("Alice", run_row[2])
                task_row = conn.execute("SELECT title, summary, review_feedback FROM tasks").fetchone()
                self.assertNotIn("/home/bob", task_row[1])
                self.assertNotIn(SECRET_TOKEN_VALUE, task_row[2])
                counts = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
                self.assertEqual(counts, 1)
            finally:
                conn.close()

    def test_current_home_with_spaces_is_redacted_before_generic_path_regex(self) -> None:
        home = Path("C:/Users/Alice Smith")
        with patch.object(preview_sandbox.Path, "home", return_value=home):
            sanitized = preview_sandbox.sanitize_sandbox_value(r"C:\Users\Alice Smith\private\secret.txt")
        self.assertEqual(sanitized, "[USER_HOME]")
        self.assertNotIn("Alice Smith", sanitized)
        self.assertNotIn("private", sanitized)

    def test_same_path_and_missing_source_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "real.sqlite3"
            _create_source_db(source)
            with self.assertRaises(ValueError):
                preview_sandbox.create_sanitized_sandbox_db(source, source)
            with self.assertRaises(ValueError):
                preview_sandbox.create_sanitized_sandbox_db(source, source.parent / "." / source.name)
            with self.assertRaises(FileNotFoundError):
                preview_sandbox.create_sanitized_sandbox_db(tmp_path / "missing.sqlite3", tmp_path / "out.sqlite3")

    def test_existing_destination_is_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "real.sqlite3"
            dest = tmp_path / "dest.sqlite3"
            _create_source_db(source)
            dest.write_text("stale plaintext secret", encoding="utf-8")
            stats = preview_sandbox.create_sanitized_sandbox_db(source, dest)
            self.assertTrue(stats["vacuumed"])
            blob = dest.read_bytes()
            self.assertTrue(b"stale plaintext secret" not in blob, "stale destination content was not replaced")

    def test_wal_without_shm_uses_temporary_copy_after_readonly_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            source = tmp_path / "wal.sqlite3"
            dest = tmp_path / "sandbox.sqlite3"
            wal = Path(str(source) + "-wal")
            shm = Path(str(source) + "-shm")
            conn = sqlite3.connect(str(source))
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA wal_autocheckpoint = 0")
                conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, body TEXT)")
                conn.execute("INSERT INTO messages(body) VALUES (?)", (f"token={SECRET_TOKEN_VALUE}",))
                conn.commit()
                source_bytes = source.read_bytes()
                wal_bytes = wal.read_bytes()
            finally:
                conn.close()
            source.write_bytes(source_bytes)
            wal.write_bytes(wal_bytes)
            shm.unlink(missing_ok=True)
            self.assertTrue(wal.is_file())
            self.assertFalse(shm.exists())

            real_connect = sqlite3.connect

            class ReadOnlyVacuumFailure:
                def __init__(self, target: str) -> None:
                    self.conn = real_connect(target, uri=True, isolation_level=None)

                def execute(self, sql: str, parameters=()):
                    if sql == "VACUUM INTO ?":
                        raise sqlite3.OperationalError("readonly WAL database has no SHM")
                    return self.conn.execute(sql, parameters)

                def close(self) -> None:
                    self.conn.close()

            def fake_connect(target, *args, **kwargs):
                if kwargs.get("uri") and str(target).endswith("?mode=ro"):
                    return ReadOnlyVacuumFailure(str(target))
                return real_connect(target, *args, **kwargs)

            with patch.object(preview_sandbox.sqlite3, "connect", new=fake_connect):
                stats = preview_sandbox.create_sanitized_sandbox_db(source, dest)

            self.assertTrue(stats["vacuumed"])
            self.assertEqual(source.read_bytes(), source_bytes)
            self.assertEqual(wal.read_bytes(), wal_bytes)
            self.assertFalse(shm.exists())
            conn = sqlite3.connect(str(dest))
            try:
                body = conn.execute("SELECT body FROM messages").fetchone()[0]
                self.assertNotIn(SECRET_TOKEN_VALUE, body)
                self.assertIn("[SECRET_REDACTED]", body)
            finally:
                conn.close()

    def test_prepare_only_cli_outputs_json_and_sandbox_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "real.sqlite3"
            _create_source_db(source)
            buffer = _CapturedOutput()
            error_buffer = _CapturedOutput()
            with redirect_stdout(buffer), redirect_stderr(error_buffer):
                code = preview_sandbox.main(["--source-db", str(source), "--prepare-only"])
            self.assertEqual(code, 0, error_buffer.getvalue())
            payload = json.loads(buffer.getvalue())
            sandbox_root = Path(payload["sandboxDir"])
            try:
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["mode"], "prepare-only")
                self.assertTrue((sandbox_root / "data" / "teamup.sqlite3").is_file())
                self.assertTrue(payload["previewUrl"].startswith("http://127.0.0.1:"))
                self.assertGreaterEqual(int(payload["port"]), 1)
                self.assertGreater(payload["stats"]["fieldsSanitized"], 0)
            finally:
                shutil.rmtree(sandbox_root, ignore_errors=True)

    def test_sandbox_env_and_status_helpers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = preview_sandbox.sandbox_env(root, root / "data")
            self.assertEqual(env["TEAMUP_SANDBOX"], "1")
            self.assertEqual(env["TEAMUP_DATA_ROOT"], str(root / "data"))
            self.assertEqual(env["TEAMUP_QUOTA_PROVIDER"], "none")
            self.assertEqual(env["TEAMUP_KEEP_AWAKE"], "0")
            self.assertTrue(env["PYTHONPATH"])
            self.assertIn(str(SRC), env["PYTHONPATH"])
        self.assertTrue(preview_sandbox._status_reports_sandbox({"sandboxMode": True}))
        self.assertTrue(
            preview_sandbox._status_reports_sandbox({"statusCard": {"sandboxMode": True}})
        )
        self.assertFalse(preview_sandbox._status_reports_sandbox({"statusCard": {"sandboxMode": False}}))
        port = preview_sandbox.resolve_free_port()
        self.assertGreaterEqual(port, 1)
        self.assertLessEqual(port, 65535)


class UiSnapshotTests(unittest.TestCase):
    def test_parse_themes_and_viewports(self) -> None:
        self.assertEqual(ui_snapshot.parse_themes("light,dark"), ["light", "dark"])
        self.assertEqual(ui_snapshot.parse_themes(" Dark , LIGHT , dark "), ["dark", "light"])
        with self.assertRaises(ValueError):
            ui_snapshot.parse_themes(" , ")
        with self.assertRaises(ValueError):
            ui_snapshot.parse_themes("../../evil")
        self.assertEqual(ui_snapshot.parse_viewports("1440x900,900x760"), [(1440, 900), (900, 760)])
        self.assertEqual(ui_snapshot.parse_viewports("1440X900, 1440x900"), [(1440, 900)])
        for bad in ("abc", "1440*900", "0x900", "-10x20"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    ui_snapshot.parse_viewports(bad)

    def test_build_comparison_html_escapes_all_fields_and_links_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            before_dir = tmp_path / "before"
            after_dir = tmp_path / "after"
            before_dir.mkdir()
            after_dir.mkdir()
            (before_dir / "light-1440x900.png").write_bytes(b"\x89PNG\r\n\x1a\nbefore")
            (after_dir / "light-1440x900.png").write_bytes(b"\x89PNG\r\n\x1a\nafter")
            (after_dir / "dark-900x760.png").write_bytes(b"\x89PNG\r\n\x1a\nnew")
            hostile = '<script>alert("xss")</script>"><img src=x onerror=alert(1)>'
            after_manifest = {
                "url": f"http://127.0.0.1:9999/?q={hostile}",
                "generatedAt": "2026-01-02T00:00:00Z",
                "outDir": str(after_dir),
                "shots": [
                    {
                        "theme": "light",
                        "viewport": "1440x900",
                        "file": "light-1440x900.png",
                        "title": hostile,
                        "pageErrors": [hostile],
                        "consoleErrors": [f"console: {hostile}"],
                    },
                    {
                        "theme": "dark",
                        "viewport": "900x760",
                        "file": "dark-900x760.png",
                        "pageErrors": [],
                        "consoleErrors": [],
                    },
                ],
            }
            before_manifest = {
                "url": f"http://127.0.0.1:9998/?old={hostile}",
                "generatedAt": "2026-01-01T00:00:00Z",
                "outDir": str(before_dir),
                "shots": [
                    {
                        "theme": "light",
                        "viewport": "1440x900",
                        "file": "light-1440x900.png",
                        "pageErrors": [],
                        "consoleErrors": [],
                    }
                ],
            }
            out_html = after_dir / "nested" / "comparison.html"
            result = ui_snapshot.build_comparison_html(after_manifest, before_manifest, out_html)
            self.assertEqual(result, out_html)
            self.assertTrue(out_html.is_file())
            text = out_html.read_text(encoding="utf-8")
            self.assertNotIn(hostile, text)
            self.assertNotIn("<script>", text)
            self.assertNotIn("<img src=x", text)
            self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", text)
            self.assertIn("before", text)
            self.assertIn("after", text)
            self.assertIn("Before", text)
            self.assertIn("After", text)
            self.assertIn("light", text)
            self.assertIn("1440x900", text)
            self.assertIn("dark", text)
            self.assertIn("900x760", text)
            self.assertIn("light-1440x900.png", text)
            self.assertIn("dark-900x760.png", text)
            self.assertIn("../before/light-1440x900.png", text)
            self.assertIn("../light-1440x900.png", text)
            self.assertNotIn("http://external.example", text)

    def test_build_comparison_html_without_before_or_shots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_html = Path(tmp) / "out" / "comparison.html"
            after = {
                "url": "http://127.0.0.1:8766/",
                "generatedAt": "2026-01-02T00:00:00Z",
                "shots": [
                    {
                        "theme": "light",
                        "viewport": {"width": 1440, "height": 900},
                        "path": "missing/<b>file.png",
                        "consoleErrors": [],
                        "pageErrors": [],
                    }
                ],
            }
            result = ui_snapshot.build_comparison_html(after, None, out_html)
            self.assertEqual(result, out_html)
            text = out_html.read_text(encoding="utf-8")
            self.assertIn("1440x900", text)
            self.assertIn("missing/&lt;b&gt;file.png", text)
            self.assertNotIn("<b>file.png", text)
            self.assertIn("No snapshot", text)

            empty_out = Path(tmp) / "empty.html"
            ui_snapshot.build_comparison_html({}, None, empty_out)
            self.assertIn("No snapshots captured.", empty_out.read_text(encoding="utf-8"))

    def test_manifest_with_absolute_existing_image_uses_relative_reference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            img = tmp_path / "shots" / "theme.png"
            img.parent.mkdir()
            img.write_bytes(b"png")
            out_html = tmp_path / "report" / "comparison.html"
            manifest = {
                "shots": [
                    {"theme": "light", "viewport": "800x600", "file": str(img), "pageErrors": [], "consoleErrors": []}
                ]
            }
            ui_snapshot.build_comparison_html(manifest, None, out_html)
            text = out_html.read_text(encoding="utf-8")
            self.assertIn("../shots/theme.png", text)

    def test_image_ref_rejects_schemes_encodes_relative_paths_and_uses_uri_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_html = tmp_path / "report" / "comparison.html"
            for raw in ("javascript:alert(1)", "http://example.test/a.png", "data:image/png;base64,AAAA"):
                with self.subTest(raw=raw):
                    self.assertEqual(ui_snapshot._image_ref({}, {"file": raw}, out_html), "")

            image = tmp_path / "shots" / "a #% b.png"
            image.parent.mkdir()
            image.write_bytes(b"png")
            manifest = {"outDir": str(image.parent)}
            shot = {"file": image.name}
            self.assertEqual(
                ui_snapshot._image_ref(manifest, shot, out_html),
                "../shots/a%20%23%25%20b.png",
            )
            self.assertEqual(
                ui_snapshot._image_ref(manifest, {"file": "missing #?% b.png"}, out_html),
                "../shots/missing%20%23%3F%25%20b.png",
            )
            expected_uri = image.resolve().as_uri()
            with patch.object(ui_snapshot.os.path, "relpath", side_effect=ValueError("different drives")):
                self.assertEqual(ui_snapshot._image_ref(manifest, shot, out_html), expected_uri)

    def test_main_returns_error_and_exit_one_when_capture_fails(self) -> None:
        manifest = {
            "shotCount": 1,
            "shots": [{"file": "", "error": "截图失败"}],
            "pageErrors": ["capture failed: 截图失败"],
            "consoleErrors": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            stdout = _CapturedOutput()
            stderr = _CapturedOutput()
            with (
                patch.object(ui_snapshot, "capture_snapshots", return_value=manifest) as capture,
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = ui_snapshot.main(["--url", "http://127.0.0.1:8766/", "--out-dir", tmp])
            payload = json.loads(stdout.getvalue())
            self.assertEqual(code, 1)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["shotCount"], 1)
            self.assertEqual(stderr.getvalue(), "")
            self.assertEqual(capture.call_args.kwargs["wait_until"], "networkidle")
            self.assertEqual(capture.call_args.kwargs["settle_ms"], 400)


if __name__ == "__main__":
    unittest.main()
