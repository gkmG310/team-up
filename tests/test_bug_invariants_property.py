"""Zero-dependency deterministic-seed Property-Based Testing suite for historical & P2/P3 bug invariants."""
from __future__ import annotations

from datetime import date
import hashlib
import json
import math
import os
from pathlib import Path
import random
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from trisession import (  # noqa: E402
    chat_events,
    im_notify,
    lead_router,
    notify_sinks,
    ops_engine,
    policy_bridge,
    project_store,
    quota_collector,
    quota_telemetry,
    readable_diff,
    review_runner,
    verify_hooks,
)

NODE = os.environ.get("NODE_BINARY", "node")
OPENSSL = Path(r"C:\Program Files\Git\usr\bin\openssl.exe")
SVG_NS = "http://www.w3.org/2000/svg"
VENDOR_DIR = ROOT / "window" / "kimi_vendor"
BRIDGE_JS = ROOT / "dsh-host-bridge" / "index.js"


class _CommitFailureConn:
    """SQLite connection proxy that can fail commit() on demand."""

    def __init__(self, inner: sqlite3.Connection) -> None:
        self._inner = inner
        self.fail_next_commit = False

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def commit(self) -> None:
        if self.fail_next_commit:
            self.fail_next_commit = False
            raise sqlite3.OperationalError("simulated_commit_failure")
        self._inner.commit()


def _run_git(repo: Path, *args: str, stdin_text: str | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        input=stdin_text,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout.strip()


def _commit_git(repo: Path, msg: str) -> str:
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-m", msg)
    return _run_git(repo, "rev-parse", "HEAD")


class _CountingRaisesCM:
    """Context manager wrapper that counts a completed assertRaises check."""

    def __init__(self, inner, recorder) -> None:
        self._inner = inner
        self._recorder = recorder

    def __enter__(self):
        return self._inner.__enter__()

    def __exit__(self, exc_type, exc_val, exc_tb):
        handled = self._inner.__exit__(exc_type, exc_val, exc_tb)
        self._recorder(1)
        return handled

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


class BugInvariantsPropertyTests(unittest.TestCase):
    """Deterministic property tests covering BE-01..BE-09, Track C, and Kimi vendor contract."""

    _assertion_counts: dict[str, int] = {}

    @classmethod
    def setUpClass(cls) -> None:
        cls._assertion_counts = {}

    @classmethod
    def tearDownClass(cls) -> None:
        total = sum(cls._assertion_counts.values())
        print(
            f"\n[PropertySummary] tests={len(cls._assertion_counts)} "
            f"total_property_assertions={total}",
            flush=True,
        )
        if total < 1500:
            raise AssertionError(
                f"Expected >= 1500 real property assertions across suite, recorded {total}"
            )

    def setUp(self) -> None:
        super().setUp()
        self._assert_depth = 0

    def _record_assertions(self, count: int = 1) -> None:
        key = getattr(self, "_testMethodName", "unknown")
        self._assertion_counts[key] = self._assertion_counts.get(key, 0) + count

    def _run_counted(self, fn, *args, **kwargs):
        self._assert_depth += 1
        try:
            res = fn(*args, **kwargs)
        finally:
            self._assert_depth -= 1
        if self._assert_depth == 0:
            self._record_assertions(1)
        return res

    def _wrap_raises_cm(self, res):
        if hasattr(res, "__enter__") and hasattr(res, "__exit__"):
            return _CountingRaisesCM(res, self._record_assertions)
        self._record_assertions(1)
        return res

    def assertEqual(self, *args, **kwargs):
        return self._run_counted(super().assertEqual, *args, **kwargs)

    def assertNotEqual(self, *args, **kwargs):
        return self._run_counted(super().assertNotEqual, *args, **kwargs)

    def assertTrue(self, *args, **kwargs):
        return self._run_counted(super().assertTrue, *args, **kwargs)

    def assertFalse(self, *args, **kwargs):
        return self._run_counted(super().assertFalse, *args, **kwargs)

    def assertIs(self, *args, **kwargs):
        return self._run_counted(super().assertIs, *args, **kwargs)

    def assertIsNone(self, *args, **kwargs):
        return self._run_counted(super().assertIsNone, *args, **kwargs)

    def assertIsNotNone(self, *args, **kwargs):
        return self._run_counted(super().assertIsNotNone, *args, **kwargs)

    def assertIn(self, *args, **kwargs):
        return self._run_counted(super().assertIn, *args, **kwargs)

    def assertNotIn(self, *args, **kwargs):
        return self._run_counted(super().assertNotIn, *args, **kwargs)

    def assertLessEqual(self, *args, **kwargs):
        return self._run_counted(super().assertLessEqual, *args, **kwargs)

    def assertGreater(self, *args, **kwargs):
        return self._run_counted(super().assertGreater, *args, **kwargs)

    def assertGreaterEqual(self, *args, **kwargs):
        return self._run_counted(super().assertGreaterEqual, *args, **kwargs)

    def assertIsInstance(self, *args, **kwargs):
        return self._run_counted(super().assertIsInstance, *args, **kwargs)

    def assertRegex(self, *args, **kwargs):
        return self._run_counted(super().assertRegex, *args, **kwargs)

    def assertRaises(self, *args, **kwargs):
        return self._wrap_raises_cm(super().assertRaises(*args, **kwargs))

    def assertRaisesRegex(self, *args, **kwargs):
        return self._wrap_raises_cm(super().assertRaisesRegex(*args, **kwargs))

    # ------------------------------------------------------------------
    # 1. BE-01: Read queries never commit/alter caller's open transaction
    # ------------------------------------------------------------------
    def test_01_be01_read_queries_preserve_caller_transaction(self) -> None:
        rng = random.Random(20261101)
        with tempfile.TemporaryDirectory(prefix="pbt-ps-read-") as tmp:
            conn = sqlite3.connect(Path(tmp) / "projects.db")
            try:
                project_store.ensure_schema(conn)
                project_store.create_project(conn, "Seed", "D:/Work/seed", project_id="proj-seed")
                project_store.assign_task_project(conn, "T-SEED", "proj-seed")
                project_store.append_message(
                    conn, "proj-seed", "T-SEED", "codex", "dispatch", body="init"
                )

                for trial in range(50):
                    pid = f"proj-tx-{trial}"
                    tid = f"T-TX-{trial}"
                    conn.execute("BEGIN")
                    self.assertTrue(conn.in_transaction)

                    conn.execute(
                        "INSERT INTO projects (project_id, name, workspace_path, repo_branch, archived, created_at) "
                        "VALUES (?, ?, ?, '', 0, '2026-11-30T00:00:00+00:00')",
                        (pid, f"Tx-{trial}", f"D:/Tx/ws_{trial}"),
                    )
                    conn.execute(
                        "INSERT INTO task_projects (task_id, project_id, assigned_at) "
                        "VALUES (?, ?, '2026-11-30T00:00:00+00:00')",
                        (tid, pid),
                    )
                    conn.execute(
                        "INSERT INTO task_messages (project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at) "
                        "VALUES (?, ?, 'dsh', 'progress', 't', ?, '{}', '2026-11-30T00:00:00+00:00')",
                        (pid, tid, f"body-{trial}"),
                    )

                    # Randomized read sequence inside open caller transaction.
                    for _ in range(4):
                        op = rng.choice(["get_project", "list_projects", "list_messages"])
                        if op == "get_project":
                            cand = rng.choice([pid, "proj-seed", "proj-none"])
                            got = project_store.get_project(conn, cand)
                            if cand == "proj-none":
                                self.assertIsNone(got)
                            else:
                                self.assertIsNotNone(got)
                                self.assertEqual(got["project_id"], cand)
                        elif op == "list_projects":
                            projs = project_store.list_projects(conn, include_archived=rng.choice([False, True]))
                            self.assertTrue(any(p["project_id"] == pid for p in projs))
                        else:
                            msgs = project_store.list_messages(
                                conn,
                                rng.choice([pid, "proj-seed"]),
                                since_id=0,
                                limit=rng.randint(1, 50),
                            )
                            self.assertIsInstance(msgs, list)
                        self.assertTrue(conn.in_transaction)

                    conn.rollback()
                    self.assertFalse(conn.in_transaction)
                    self.assertIsNone(project_store.get_project(conn, pid))
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 2. BE-01: Simulated commit failures roll back cleanly; savepoints intact
    # ------------------------------------------------------------------
    def test_02_be01_commit_failure_rollback_and_savepoint_isolation(self) -> None:
        rng = random.Random(20261102)
        with tempfile.TemporaryDirectory(prefix="pbt-ps-tx-") as tmp:
            conn = sqlite3.connect(Path(tmp) / "projects.db")
            try:
                project_store.ensure_schema(conn)
                project_store.create_project(conn, "Base", "D:/Work/base", project_id="proj-base")
                proxy = _CommitFailureConn(conn)

                for trial in range(50):
                    # Part A: standalone _write_tx commit failure must leave no partial row & no open tx.
                    pid_fail = f"proj-fail-{trial}"
                    tid_fail = f"T-FAIL-{trial}"
                    proxy.fail_next_commit = True
                    mode = rng.choice(["create_project", "assign_task", "append_message"])
                    with self.assertRaises(sqlite3.OperationalError):
                        if mode == "create_project":
                            project_store.create_project(proxy, f"Fail-{trial}", f"D:/Fail/{trial}", project_id=pid_fail)
                        elif mode == "assign_task":
                            project_store.assign_task_project(proxy, tid_fail, "proj-base")
                        else:
                            project_store.append_message(proxy, "proj-base", tid_fail, "codex", "note", body=f"lost-{trial}")
                    self.assertFalse(conn.in_transaction)
                    self.assertIsNone(project_store.get_project(conn, pid_fail))
                    self.assertFalse(
                        any(m["task_id"] == tid_fail for m in project_store.list_messages(conn, "proj-base"))
                    )

                    # Part B: caller outer tx must remain intact if inner savepoint fails.
                    outer_pid = f"proj-outer-{trial}"
                    conn.execute("BEGIN")
                    project_store.create_project(conn, f"Outer-{trial}", f"D:/Outer/{trial}", project_id=outer_pid)
                    self.assertTrue(conn.in_transaction)
                    with self.assertRaises(ValueError):
                        project_store.append_message(
                            conn, f"proj-missing-{trial}", f"T-OUT-{trial}", "dsh", "note", body="bad"
                        )
                    self.assertTrue(conn.in_transaction)
                    conn.commit()
                    self.assertFalse(conn.in_transaction)
                    self.assertIsNotNone(project_store.get_project(conn, outer_pid))
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 3. BE-01: Cross-project isolation + migrate_unassigned_tasks
    # ------------------------------------------------------------------
    def test_03_be01_cross_project_isolation_and_migration(self) -> None:
        rng = random.Random(20261103)
        with tempfile.TemporaryDirectory(prefix="pbt-ps-iso-") as tmp:
            for trial in range(30):
                db_path = Path(tmp) / f"iso_{trial}.db"
                conn = sqlite3.connect(db_path)
                try:
                    project_store.ensure_schema(conn)
                    pids = [f"proj-a-{trial}", f"proj-b-{trial}"]
                    for pid in pids:
                        project_store.create_project(conn, pid, f"D:/Work/{pid}", project_id=pid)

                    bound_tasks: dict[str, str] = {}
                    for i in range(4):
                        tid = f"T-BOUND-{trial}-{i}"
                        owner = rng.choice(pids)
                        other = pids[1] if owner == pids[0] else pids[0]
                        project_store.assign_task_project(conn, tid, owner)
                        project_store.append_message(
                            conn, owner, tid, "codex", "dispatch", body=f"msg-{tid}"
                        )
                        bound_tasks[tid] = owner

                        # Cross-project append must fail.
                        with self.assertRaisesRegex(ValueError, "task_project_mismatch"):
                            project_store.append_message(conn, other, tid, "dsh", "note", body="hijack")
                        # Rebinding task with history must fail.
                        with self.assertRaisesRegex(ValueError, "task_has_history_cannot_rebind"):
                            project_store.assign_task_project(conn, tid, other)

                    # Inject legacy tasks table + unassigned historical messages + stale cross-project row.
                    conn.execute("CREATE TABLE IF NOT EXISTS tasks (task_id TEXT PRIMARY KEY, title TEXT)")
                    legacy_tids = [f"T-LEG-{trial}-{j}" for j in range(3)]
                    orphan_tid = f"T-ORPHAN-{trial}"
                    for ltid in legacy_tids:
                        conn.execute("INSERT INTO tasks (task_id, title) VALUES (?, ?)", (ltid, "legacy"))
                    conn.commit()
                    conn.execute("PRAGMA foreign_keys = OFF")
                    for ltid in legacy_tids:
                        conn.execute(
                            "INSERT INTO task_messages (project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at) "
                            "VALUES ('legacy-proj', ?, 'worker', 'note', 'old', ?, '{}', '2026-11-28T00:00:00+00:00')",
                            (ltid, f"hist-{ltid}"),
                        )
                    conn.execute(
                        "INSERT INTO task_messages (project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at) "
                        "VALUES (?, ?, 'worker', 'note', 'orphan', 'orphan-body', '{}', '2026-11-28T00:01:00+00:00')",
                        (pids[0], orphan_tid),
                    )
                    # Stale cross-project message for a bound task must NOT leak and must stay untouched.
                    sample_bound = next(iter(bound_tasks))
                    other_proj = pids[1] if bound_tasks[sample_bound] == pids[0] else pids[0]
                    conn.execute(
                        "INSERT INTO task_messages (project_id, task_id, sender_role, msg_kind, title, body, meta_json, created_at) "
                        "VALUES (?, ?, 'spoof', 'note', 'stale', 'stale-body', '{}', '2026-11-28T00:02:00+00:00')",
                        (other_proj, sample_bound),
                    )
                    conn.commit()
                    conn.execute("PRAGMA foreign_keys = ON")

                    migrated = project_store.migrate_unassigned_tasks(conn)
                    self.assertEqual(migrated, len(legacy_tids) + 1)

                    default_msgs = project_store.list_messages(conn, project_store.DEFAULT_PROJECT_ID)
                    default_tids = {m["task_id"] for m in default_msgs}
                    for ltid in legacy_tids + [orphan_tid]:
                        self.assertIn(ltid, default_tids)

                    for pid in pids:
                        msgs = project_store.list_messages(conn, pid)
                        for m in msgs:
                            self.assertEqual(bound_tasks.get(m["task_id"]), pid)
                            self.assertNotEqual(m["body"], "stale-body")
                finally:
                    conn.close()

    # ------------------------------------------------------------------
    # 4. BE-01: Fuzzing invalid Windows workspace paths
    # ------------------------------------------------------------------
    def test_04_be01_invalid_windows_workspace_paths_fuzzed(self) -> None:
        rng = random.Random(20261104)
        reserved = ["CON", "PRN", "AUX", "NUL"] + [f"COM{i}" for i in range(1, 10)] + [f"LPT{i}" for i in range(1, 10)]
        forbidden_chars = list('<>:"|?*')

        with tempfile.TemporaryDirectory(prefix="pbt-ps-path-") as tmp:
            conn = sqlite3.connect(Path(tmp) / "paths.db")
            try:
                project_store.ensure_schema(conn)

                for i in range(220):
                    drive = rng.choice(["C", "D", "E", "Z"])
                    seg = f"dir{rng.randint(1, 999)}"
                    kind = i % 9
                    if kind == 0:  # UNC
                        bad = rf"\\srv{i}\share\{seg}" if i % 2 == 0 else f"//srv{i}/share/{seg}"
                    elif kind == 1:  # Device namespace
                        bad = rf"\\?\{drive}:\{seg}" if i % 2 == 0 else rf"\\.\{drive}:\{seg}"
                    elif kind == 2:  # Drive-relative
                        bad = f"{drive}:{seg}\\sub"
                    elif kind == 3:  # DOS reserved device name
                        dev = rng.choice(reserved)
                        if rng.choice([True, False]):
                            dev = dev.lower()
                        ext = rng.choice(["", ".txt", ".json", ".py"])
                        bad = f"{drive}:\\work\\{dev}{ext}"
                    elif kind == 4:  # Trailing space or dot in segment
                        affix = rng.choice([" ", "."])
                        bad = f"{drive}:\\work\\{seg}{affix}\\sub"
                    elif kind == 5:  # Forbidden Windows filename chars
                        ch = rng.choice(forbidden_chars)
                        bad = f"{drive}:\\work\\bad{ch}name"
                    elif kind == 6:  # Traversal
                        trav = rng.choice(["..", "."])
                        bad = f"{drive}:\\work\\{trav}\\sub"
                    elif kind == 7:  # Leading/trailing whitespace or relative
                        bad = rng.choice([f" {drive}:\\{seg}", f"{drive}:\\{seg} ", f"rel/{seg}", ""])
                    else:  # Control chars or overlength
                        bad = f"{drive}:\\work\\a\x00b" if i % 2 == 0 else f"{drive}:\\" + ("a" * 1025)

                    with self.assertRaises(ValueError):
                        project_store.create_project(conn, f"Bad{i}", bad)

                # Positive control: valid randomized Windows paths must succeed.
                for j in range(20):
                    good = f"D:\\Work_Dir\\proj_{j}_{rng.randint(10, 99)}\\repo"
                    created = project_store.create_project(conn, f"Good{j}", good, project_id=f"proj-ok-{j}")
                    self.assertEqual(created["workspace_path"], good)
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 5. BE-03: Randomized secret non-leak invariant
    # ------------------------------------------------------------------
    def test_05_be03_secret_non_leak_invariant(self) -> None:
        rng = random.Random(20261105)

        def _rand_token(prefix: str, n: int = 20) -> str:
            alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
            return prefix + "".join(rng.choice(alphabet) for _ in range(n))

        # Fast in-memory randomized document redaction trials (100 trials).
        for trial in range(100):
            sk_tok = _rand_token("sk-proj-", 24)
            gh_tok = _rand_token("ghp_", 24)
            aws_tok = "AKIA" + "".join(rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") for _ in range(16))
            gcp_tok = _rand_token("AIza", 24)
            slack_tok = "xoxb-" + _rand_token("", 18)
            jwt_tok = f"eyJ{_rand_token('', 12)}.eyJ{_rand_token('', 12)}.{_rand_token('', 12)}"
            dsn_pw = _rand_token("dsnPw", 12)
            pem_b64 = _rand_token("MIIEvQIBADANBgkqhkiG", 44)
            pem_line2 = _rand_token("pemBodySecret", 20)
            yaml_sec1 = _rand_token("yamlBlockSec", 14)
            yaml_sec2 = _rand_token("yamlFoldSec", 14)
            json_u_sec = _rand_token("jsonUKeySec", 14)
            json_obj_sec = _rand_token("inlineObjSec", 12)
            json_arr_sec = _rand_token("inlineArrSec", 12)
            esc_quote_sec = _rand_token("sk-", 18)

            doc = "\n".join([
                "-----BEGIN RSA PRIVATE KEY-----",
                pem_b64,
                pem_line2,
                "-----END RSA PRIVATE KEY-----",
                f'escaped = "prefix\\"{esc_quote_sec}\\""',
                f"dsn = postgres://svcuser:{dsn_pw}@db.internal:5432/prod",
                f'tokens = ["{sk_tok}", "{gh_tok}", "{aws_tok}", "{gcp_tok}", "{slack_tok}", "{jwt_tok}"]',
                '{"pass\\u0077ord": "' + json_u_sec + '", "api_key": {"nested": "' + json_obj_sec + '"}, "secret": ["' + json_arr_sec + '"], "ok": 1}',
                "api_key: |",
                f"  {yaml_sec1}",
                "password: >-",
                f"  {yaml_sec2}",
                "normal_var = 42",
            ])
            redacted = readable_diff.redact_document(doc)
            self.assertIn("[SECRET_REDACTED]", redacted)
            secrets_list = [
                sk_tok, gh_tok, aws_tok, gcp_tok, slack_tok, jwt_tok, dsn_pw,
                pem_b64, pem_line2, yaml_sec1, yaml_sec2, json_u_sec,
                json_obj_sec, json_arr_sec, esc_quote_sec,
            ]
            for sec in secrets_list:
                self.assertNotIn(sec, redacted)

            # Unclosed PEM block must also redact everything below it and set ambiguous=True.
            unclosed_pem = f"ok = 1\n-----BEGIN PRIVATE KEY-----\n{pem_b64}\n{pem_line2}\n"
            masked_unclosed, ambig = readable_diff._redact_document_checked(unclosed_pem, suffix=".py")
            self.assertTrue(ambig)
            self.assertNotIn(pem_b64, masked_unclosed)
            self.assertNotIn(pem_line2, masked_unclosed)

        # End-to-end Git diff trials: secret filename, symlinks, unclosed PEM, YAML/JSON/tokens.
        with tempfile.TemporaryDirectory(prefix="pbt-diff-sec-") as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _run_git(repo, "init")
            _run_git(repo, "config", "user.name", "PBT")
            _run_git(repo, "config", "user.email", "pbt@example.com")
            (repo / "base.py").write_text("x = 0\n", encoding="utf-8")
            base = _commit_git(repo, "base")

            for trial in range(6):
                fname_tok = _rand_token("sk-file", 16)
                secret_path = repo / f"{fname_tok}.py"
                val_tok = _rand_token("ghp_", 20)
                secret_path.write_text(
                    f'API_KEY = "{val_tok}"\n'
                    f'URL = "redis://user:{_rand_token("pw", 10)}@10.0.0.5:6379/0"\n',
                    encoding="utf-8",
                )
                (repo / f"unclosed_{trial}.py").write_text(
                    "-----BEGIN EC PRIVATE KEY-----\n"
                    + _rand_token("unclosedPemData", 24) + "\n",
                    encoding="utf-8",
                )
                (repo / f"cfg_{trial}.json").write_text(
                    '{"sec\\u0072et": "' + _rand_token("uJson", 12) + '", "safe": 1}\n',
                    encoding="utf-8",
                )
                # Git symlink entry (mode 120000) — stage explicit files so git add -A doesn't drop the index-only symlink.
                sym_target = f"/etc/secret_{trial}"
                blob_oid = _run_git(repo, "hash-object", "-w", "--stdin", stdin_text=sym_target)
                _run_git(repo, "update-index", "--add", "--cacheinfo", f"120000,{blob_oid},sym_{trial}.py")
                _run_git(
                    repo,
                    "add",
                    f"{fname_tok}.py",
                    f"unclosed_{trial}.py",
                    f"cfg_{trial}.json",
                )
                _run_git(repo, "commit", "-m", f"trial-{trial}")
                commit = _run_git(repo, "rev-parse", "HEAD")

                files, truncated = readable_diff.project_readable_diff(repo, base, commit)
                dumped = json.dumps(files, ensure_ascii=False)
                self.assertTrue(truncated)
                self.assertNotIn(fname_tok, dumped)
                self.assertNotIn(val_tok, dumped)
                self.assertNotIn("unclosedPemData", dumped)
                self.assertNotIn("uJson", dumped)
                self.assertNotIn(sym_target, dumped)
                by_path = {f["path"]: f for f in files}
                self.assertEqual(by_path[f"unclosed_{trial}.py"]["rows"], [])
                self.assertEqual(by_path[f"sym_{trial}.py"]["rows"], [])
                base = commit

    # ------------------------------------------------------------------
    # 6. BE-03: Line number preservation & strict MAX_DIFF_BYTES bound
    # ------------------------------------------------------------------
    def test_06_be03_line_number_preservation_and_max_diff_bytes(self) -> None:
        rng = random.Random(20261106)

        with tempfile.TemporaryDirectory(prefix="pbt-diff-budget-") as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _run_git(repo, "init")
            _run_git(repo, "config", "user.name", "PBT")
            _run_git(repo, "config", "user.email", "pbt@example.com")
            (repo / "init.py").write_text("init = 0\n", encoding="utf-8")
            base = _commit_git(repo, "init")

            # Part A: 20 randomized line-number preservation trials with PEM blocks + --/++ lines.
            for trial in range(20):
                pem_start = rng.randint(1, 5)
                total_lines = pem_start + rng.randint(12, 20)
                lines = [f"v_{k} = {k}" for k in range(1, total_lines + 1)]
                lines[pem_start] = "-----BEGIN PRIVATE KEY-----"
                lines[pem_start + 1] = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC12345"
                lines[pem_start + 2] = "pem_secret_line_body"
                lines[pem_start + 3] = "-----END PRIVATE KEY-----"
                fpath = repo / f"mod_{trial}.py"
                fpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
                c1 = _commit_git(repo, f"pem-base-{trial}")

                idx_plus = pem_start + 7
                idx_minus = pem_start + 8
                lines[idx_plus] = f"++inc_line_{trial}"
                lines[idx_minus] = f"--dec_line_{trial}"
                fpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
                c2 = _commit_git(repo, f"pem-edit-{trial}")

                files, truncated = readable_diff.project_readable_diff(repo, c1, c2)
                self.assertFalse(truncated)
                payload_bytes = len(
                    json.dumps({"files": files, "truncated": truncated}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                )
                self.assertLessEqual(payload_bytes, readable_diff.MAX_DIFF_BYTES)
                rows = files[0]["rows"]
                plus_nums = [r["newNumber"] for r in rows if r["newText"] == f"++inc_line_{trial}"]
                minus_nums = [r["newNumber"] for r in rows if r["newText"] == f"--dec_line_{trial}"]
                self.assertEqual(plus_nums, [idx_plus + 1])
                self.assertEqual(minus_nums, [idx_minus + 1])
                base = c2

            # Part B: 8 randomized multi-file payload-budget trials (small & huge -> truncated=False & True).
            for trial in range(8):
                n_files = rng.randint(1, 18) if trial % 2 == 0 else rng.randint(10, 18)
                lines_per_file = rng.randint(5, 20) if trial % 2 == 0 else rng.randint(120, 200)
                for fi in range(n_files):
                    body = "\n".join(f"item_{fi}_{li} = '{'x' * rng.randint(20, 75)}'" for li in range(lines_per_file)) + "\n"
                    (repo / f"bulk_{trial}_{fi:02d}.py").write_text(body, encoding="utf-8")
                c_bulk = _commit_git(repo, f"bulk-{trial}")

                files, truncated = readable_diff.project_readable_diff(repo, base, c_bulk)
                envelope = json.dumps(
                    {"files": files, "truncated": truncated},
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                self.assertLessEqual(len(envelope), readable_diff.MAX_DIFF_BYTES)
                self.assertLessEqual(len(files), readable_diff.MAX_FILES)
                self.assertLessEqual(sum(len(f["rows"]) for f in files), readable_diff.MAX_ROWS)
                base = c_bulk

    # ------------------------------------------------------------------
    # 7. BE-05: Fail-closed window focusing across tamper mutations
    # ------------------------------------------------------------------
    def test_07_be05_fail_closed_window_focusing(self) -> None:
        rng = random.Random(20261107)

        def _base_fixture(seed_idx: int) -> tuple[dict, dict, dict]:
            pid = 4000 + seed_idx
            hwnd = 90000 + seed_idx
            ctime = 133700000000000000 + seed_idx
            exe = r"C:\Program Files\TeamUp\approval_window.exe"
            reg_path = r"C:\ProgramData\TeamUp\approval-window.json"
            reg_win = {
                "protected": True,
                "pid": pid,
                "hwnd": hwnd,
                "title": policy_bridge.WINDOW_TITLE,
                "creation_time": ctime,
                "executable_path": exe,
                "registration_path": reg_path,
            }
            file_payload = dict(reg_win)
            probe_info = {
                "alive": True,
                "creation_time": ctime,
                "executable_path": exe,
                "integrity_rid": 0x3000,
                "window_pid": pid,
                "window_visible": True,
                "window_title": policy_bridge.WINDOW_TITLE,
            }
            return reg_win, file_payload, probe_info

        mutation_kinds = [
            "bare_pid",
            "protected_false",
            "omitted_reg_path",
            "empty_reg_path",
            "untrusted_reg_file",
            "tampered_reg_file_pid",
            "tampered_reg_file_bad_json",
            "creation_time_mismatch",
            "low_medium_il",
            "untrusted_exe",
            "mismatched_hwnd",
            "mismatched_window_title",
            "mismatched_window_pid",
            "window_not_visible",
            "process_not_alive",
        ]

        for trial in range(150):
            reg_win, file_payload, probe_info = _base_fixture(trial)
            kind = mutation_kinds[trial % len(mutation_kinds)]
            trusted_paths = {
                os.path.normcase(os.path.abspath(reg_win["registration_path"])),
                os.path.normcase(os.path.abspath(reg_win["executable_path"])),
            }
            bad_json = False
            pass_reg: dict | None = reg_win
            pass_pid: int | None = reg_win["pid"]

            if kind == "bare_pid":
                pass_reg = None
            elif kind == "protected_false":
                reg_win["protected"] = rng.choice([False, 0, "true", None])
            elif kind == "omitted_reg_path":
                reg_win.pop("registration_path")
            elif kind == "empty_reg_path":
                reg_win["registration_path"] = rng.choice(["", "   "])
            elif kind == "untrusted_reg_file":
                trusted_paths.discard(os.path.normcase(os.path.abspath(reg_win["registration_path"])))
            elif kind == "tampered_reg_file_pid":
                file_payload["pid"] = reg_win["pid"] + 1
            elif kind == "tampered_reg_file_bad_json":
                bad_json = True
            elif kind == "creation_time_mismatch":
                probe_info["creation_time"] = reg_win["creation_time"] + rng.randint(1, 500)
            elif kind == "low_medium_il":
                probe_info["integrity_rid"] = rng.choice([0x0000, 0x1000, 0x2000, 0x2FFF, None, True])
            elif kind == "untrusted_exe":
                trusted_paths.discard(os.path.normcase(os.path.abspath(reg_win["executable_path"])))
            elif kind == "mismatched_hwnd":
                file_payload["hwnd"] = reg_win["hwnd"] + 1
            elif kind == "mismatched_window_title":
                probe_info["window_title"] = f"Fake-{trial}"
            elif kind == "mismatched_window_pid":
                probe_info["window_pid"] = reg_win["pid"] + 7
            elif kind == "window_not_visible":
                probe_info["window_visible"] = False
            elif kind == "process_not_alive":
                probe_info["alive"] = False

            focus_called = False

            def _focus_stub(_p: int, _t: str, _h: int) -> dict:
                nonlocal focus_called
                focus_called = True
                return {"ok": True}

            def _read_reg(_p: Path):
                if bad_json:
                    raise json.JSONDecodeError("bad", "{", 0)
                return file_payload

            def _verify(p: int, w: dict | None) -> tuple[bool, str]:
                return policy_bridge._verify_high_il_process(
                    p,
                    w,
                    _probe_process=lambda _pid, _hwnd: probe_info,
                    _path_trusted=lambda path: os.path.normcase(os.path.abspath(str(path))) in trusted_paths,
                    _read_registration=_read_reg,
                )

            res = policy_bridge.focus_high_il_window(
                pid=pass_pid,
                title=policy_bridge.WINDOW_TITLE,
                registered_window=pass_reg,
                verify_identity=_verify,
                _focus_impl=_focus_stub,
            )
            self.assertIs(res.get("ok"), False, f"trial={trial} kind={kind} res={res}")
            self.assertEqual(res.get("hint"), policy_bridge.MANUAL_SWITCH_HINT)
            self.assertFalse(focus_called)

        # Positive control verifies full chain succeeds when untampered.
        reg_win, file_payload, probe_info = _base_fixture(999)
        trusted_paths = {
            os.path.normcase(os.path.abspath(reg_win["registration_path"])),
            os.path.normcase(os.path.abspath(reg_win["executable_path"])),
        }
        res_ok = policy_bridge.focus_high_il_window(
            pid=reg_win["pid"],
            title=policy_bridge.WINDOW_TITLE,
            registered_window=reg_win,
            verify_identity=lambda p, w: policy_bridge._verify_high_il_process(
                p,
                w,
                _probe_process=lambda _pid, _hwnd: probe_info,
                _path_trusted=lambda path: os.path.normcase(os.path.abspath(str(path))) in trusted_paths,
                _read_registration=lambda _p: file_payload,
            ),
            _focus_impl=lambda p, t, h: {"ok": True, "pid": p, "title": t, "hwnd": h},
        )
        self.assertIs(res_ok.get("ok"), True)

    # ------------------------------------------------------------------
    # 8. BE-02: SSE framing, 4000-char clamp, control-char strip, dedup, cursor
    # ------------------------------------------------------------------
    def test_08_be02_sse_header_safety_and_ring_cursor_invariants(self) -> None:
        rng = random.Random(20261108)
        kinds = sorted(chat_events.EVENT_KINDS)

        # Part A: SSE injection rejection & text sanitization / clamping.
        for trial in range(80):
            bus = chat_events.ChatEventBus(capacity=16)
            ctrl = rng.choice(["\x00", "\x01", "\x07", "\x0b", "\x1f", "\x7f"])
            raw_len = rng.randint(10, 4800)
            raw_text = (f"hi{ctrl}there\n" * ((raw_len // 8) + 1))[:raw_len]
            evt = bus.publish(
                project_id="proj-sse",
                task_id=f"T-{trial}",
                sender_role="codex",
                kind=rng.choice(kinds),
                text=raw_text,
                event_id=f"evt-fixed-{trial}",
            )
            self.assertLessEqual(len(evt["text"]), chat_events.MAX_TEXT_LEN)
            self.assertFalse(any((ord(c) < 32 and c not in "\n\t") or ord(c) == 127 for c in evt["text"]))

            # Re-publishing same event_id must be idempotent and keep same seq.
            dup = bus.publish(
                project_id="proj-sse",
                task_id=f"T-{trial}",
                sender_role="codex",
                kind=rng.choice(kinds),
                text="mutated-duplicate",
                event_id=f"evt-fixed-{trial}",
            )
            self.assertEqual(dup["seq"], evt["seq"])
            self.assertEqual(dup["text"], evt["text"])

            frame = chat_events.format_sse(evt)
            lines = frame.splitlines()
            id_lines = [ln for ln in lines if ln.startswith("id:")]
            ev_lines = [ln for ln in lines if ln.startswith("event:")]
            self.assertEqual(len(id_lines), 1)
            self.assertEqual(len(ev_lines), 1)
            self.assertRegex(id_lines[0], r"^id: [0-9]+$")
            self.assertRegex(ev_lines[0], r"^event: [a-z_]+$")

            # Header injection attempts must raise ValueError.
            inj = rng.choice(["\r", "\n", "\x00", "\x7f"])
            bad_id_evt = dict(evt, id=f"evt{inj}event: fake")
            with self.assertRaises(ValueError):
                chat_events.format_sse(bad_id_evt)
            with self.assertRaises(ValueError):
                bus.publish(
                    project_id=f"proj{inj}bad",
                    task_id="T-1",
                    sender_role="codex",
                    kind="lead_plan",
                    text="x",
                )

        # Part B: Monotonic since cursor across ring wraparound + caught-up / ahead cursor invariants.
        for trial in range(40):
            cap = rng.randint(5, 15)
            total = cap * rng.randint(2, 5)
            bus = chat_events.ChatEventBus(capacity=cap)
            seqs: list[int] = []
            for k in range(total):
                e = bus.publish(
                    project_id="proj-ring",
                    task_id=f"T-{k % 3}",
                    sender_role=rng.choice(["codex", "dsh", "kimicode"]),
                    kind=rng.choice(kinds),
                    text=f"msg-{trial}-{k}",
                )
                seqs.append(e["seq"])
            self.assertEqual(seqs, list(range(1, total + 1)))

            cursor = rng.randint(0, total - 1)
            info = bus.replay_info(cursor)
            returned_seqs = [e["seq"] for e in info["events"]]
            self.assertEqual(returned_seqs, sorted(returned_seqs))
            self.assertTrue(all(s > cursor for s in returned_seqs))
            if cursor < info["evicted_through_seq"]:
                self.assertTrue(info["fell_behind"])
                self.assertFalse(info["resetRequired"])

            caught_up = bus.replay_info(total)
            self.assertFalse(caught_up["fell_behind"])
            self.assertFalse(caught_up["resetRequired"])
            self.assertEqual(caught_up["events"], [])

            ahead = bus.replay_info(total + rng.randint(1, 25))
            self.assertTrue(ahead["fell_behind"])
            self.assertTrue(ahead["resetRequired"])

        # Part C: persist_fn invoked outside lock so re-entering bus from persist_fn never deadlocks.
        for trial in range(20):
            persisted: list[dict] = []
            observed_reentrant_seqs: list[int] = []
            bus_holder: dict[str, chat_events.ChatEventBus] = {}

            def _reentrant_persist(evt: dict) -> None:
                persisted.append(evt)
                replayed = bus_holder["bus"].replay_info(0)
                observed_reentrant_seqs.append(replayed["latest_seq"])

            bus = chat_events.ChatEventBus(capacity=8, persist_fn=_reentrant_persist)
            bus_holder["bus"] = bus
            for k in range(4):
                bus.publish(
                    project_id="proj-reentrant",
                    task_id=f"T-RE-{trial}-{k}",
                    sender_role="codex",
                    kind=rng.choice(kinds),
                    text=f"reentrant-{trial}-{k}",
                )
            self.assertEqual(len(persisted), 4)
            self.assertEqual(observed_reentrant_seqs, [1, 2, 3, 4])

    # ------------------------------------------------------------------
    # 9. BE-04: collect_quotas schema, invalid ratio drops, non-fabrication
    # ------------------------------------------------------------------
    def test_09_be04_collect_quotas_schema_and_non_fabrication(self) -> None:
        rng = random.Random(20261109)
        today = date(2026, 11, 30)
        bad_ratios = [
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            -0.01,
            -100,
            1.01,
            2.5,
            "0.5",
            None,
            [],
        ]

        for trial in range(100):
            probes = {}
            expected_present: set[str] = set()
            expected_absent: set[str] = set()

            for role in quota_collector.ROLES:
                mode = rng.choice(["valid_native", "valid_manual", "bad_ratios_only", "mixed_bad_good", "raise", "stale", "omit"])
                if mode == "omit":
                    expected_absent.add(role)
                    continue
                if mode == "raise":
                    def _boom():
                        raise RuntimeError("probe exploded")
                    probes[role] = _boom
                    expected_absent.add(role)
                elif mode == "stale":
                    probes[role] = lambda: {"source": "native", "ratio": 0.5, "stale": True}
                    expected_absent.add(role)
                elif mode == "bad_ratios_only":
                    bad_v = rng.choice(bad_ratios)
                    bad_c = rng.choice(bad_ratios)
                    probes[role] = lambda rv=bad_v, cv=bad_c: {
                        "source": "native",
                        "ratio": rv,
                        "context_ratio": cv,
                    }
                    expected_absent.add(role)
                elif mode == "mixed_bad_good":
                    good_r = round(rng.uniform(0.0, 1.0), 4)
                    bad_c = rng.choice(bad_ratios)
                    probes[role] = lambda gr=good_r, bc=bad_c: {
                        "source": "native",
                        "ratio": gr,
                        "context_ratio": bc,
                    }
                    expected_present.add(role)
                elif mode == "valid_manual":
                    good_r = round(rng.uniform(0.0, 1.0), 4)
                    probes[role] = lambda gr=good_r: {"source": "manual", "ratio": gr}
                    expected_present.add(role)
                else:
                    good_r = round(rng.uniform(0.0, 1.0), 4)
                    good_c = round(rng.uniform(0.0, 1.0), 4)
                    probes[role] = lambda gr=good_r, gc=good_c: {
                        "source": "native",
                        "ratio": gr,
                        "context_ratio": gc,
                    }
                    expected_present.add(role)

            summary = quota_collector.collect_quotas(probes, timeout_sec=0.5, today=today)
            self.assertEqual(summary["_format"], "teamup-quotas-v2")
            projected = quota_telemetry.project_quota(summary, today=today)

            for role in expected_absent:
                self.assertNotIn(role, summary["entries"])
                self.assertNotIn(role, projected)
            for role in expected_present:
                self.assertIn(role, summary["entries"])
                self.assertIn(role, projected)
                for k, v in projected[role].items():
                    if k != "source":
                        self.assertIsInstance(v, float)
                        self.assertTrue(math.isfinite(v) and 0.0 <= v <= 1.0)

    # ------------------------------------------------------------------
    # 10. BE-06: SSRF Feishu webhook rejection + deliver_notification purity
    # ------------------------------------------------------------------
    def test_10_be06_ssrf_webhook_rejection_and_card_purity(self) -> None:
        rng = random.Random(20261110)
        token = "abcDEF_012345"
        hook_path = f"/open-apis/bot/v2/hook/{token}"

        bad_templates = [
            lambda: f"http://open.feishu.cn{hook_path}",
            lambda: f"https://127.0.0.1{hook_path}",
            lambda: f"https://169.254.169.254{hook_path}",
            lambda: f"https://10.{rng.randint(0,255)}.{rng.randint(0,255)}.1{hook_path}",
            lambda: f"https://[::1]{hook_path}",
            lambda: f"https://[::ffff:127.0.0.1]{hook_path}",
            lambda: f"https://open.feishu.cn@evil{rng.randint(1,99)}.com{hook_path}",
            lambda: f"https://user:pass@open.feishu.cn{hook_path}",
            lambda: f"https://open.feishu.cn:{rng.choice([80, 8080, 8443, 9000])}{hook_path}",
            lambda: f"https://sub{rng.randint(1,99)}.open.feishu.cn{hook_path}",
            lambda: f"https://open.feishu.cn.attacker.com{hook_path}",
            lambda: f"https://open-feishu.cn{hook_path}",
            lambda: f"https://open.feishu.cn{hook_path}?redirect=http://127.0.0.1",
            lambda: f"https://open.feishu.cn{hook_path}#frag",
            lambda: f"https://open.feishu.cn\\open-apis\\bot\\v2\\hook\\{token}",
            lambda: f"https://open.feishu.cn/api/other/{token}",
        ]

        for trial in range(150):
            url = bad_templates[trial % len(bad_templates)]()
            with self.assertRaises(ValueError):
                notify_sinks.validate_feishu_webhook_url(url)
            with self.assertRaises(ValueError):
                notify_sinks.build_feishu_sink(url, _sender=lambda *_a: True)

        # Positive control for official Feishu / Lark hosts.
        for host in ("open.feishu.cn", "open.larksuite.com"):
            norm = notify_sinks.validate_feishu_webhook_url(f"https://{host}{hook_path}")
            self.assertEqual(norm, f"https://{host}{hook_path}")

        # deliver_notification card purity checks.
        for trial in range(60):
            sink_calls: list[dict] = []
            task_ref = f"TASK-{trial:08X}"
            kind = rng.choice(["pending_approval", "blocked", "completed"])
            valid_card = im_notify._card(kind, "" if kind == "pending_approval" else task_ref)
            self.assertTrue(im_notify.deliver_notification(valid_card, lambda c: sink_calls.append(c) or True))
            self.assertEqual(len(sink_calls), 1)
            self.assertEqual(sink_calls[0], valid_card)

            # Mutated / non-canonical cards must be rejected before reaching sink.
            sink_calls.clear()
            bad_cards = [
                {**valid_card, "title": "Injected Title"},
                {**valid_card, "body": "secret leak body"},
                {**valid_card, "extra": "1"},
                {**valid_card, "taskRef": "BAD-REF"},
                {**valid_card, "kind": "unknown_kind"},
                "not-a-dict",
            ]
            bad = bad_cards[trial % len(bad_cards)]
            self.assertFalse(im_notify.deliver_notification(bad, lambda c: sink_calls.append(c) or True))
            self.assertEqual(sink_calls, [])

    # ------------------------------------------------------------------
    # 11. BE-07: Incremental dispatch preserves unmentioned & pinned; switches depleted
    # ------------------------------------------------------------------
    def test_11_be07_incremental_dispatch_preservation_and_quota_switch(self) -> None:
        rng = random.Random(20261111)
        pool_peers = {
            "dsh": ("opencode", "codex"),
            "opencode": ("dsh", "codex"),
            "codex": ("dsh", "opencode"),
            "kimicode": ("kimiwork",),
            "kimiwork": ("kimicode",),
        }

        for trial in range(80):
            base_roles = rng.sample(["dsh", "opencode", "kimicode", "kimiwork"], k=3)
            turn1 = lead_router.plan_task_dispatch(
                f"实现后端接口与前端看板联调任务 #{trial}",
                target_roles=base_roles,
                local_planner=lambda _p, _c: {
                    "title": f"Task {trial}",
                    "scope": "fullstack",
                    "plannerUsed": "codex",
                    "subtasks": [
                        {"role": r, "deliverable": f"orig-{r}-{trial}"}
                        for r in base_roles
                    ],
                },
            )
            pinned = {rng.choice(base_roles)}
            mutable_candidates = [r for r in base_roles if r not in pinned]
            targeted_role = rng.choice(mutable_candidates)
            unmentioned_roles = {r for r in base_roles if r != targeted_role}

            # Deplete targeted_role while keeping at least one peer healthy.
            quotas: dict[str, dict] = {}
            if trial % 2 == 0:
                quotas[targeted_role] = {"remainingRatio": round(rng.uniform(0.0, 0.14), 3), "contextRatio": 0.30}
            else:
                quotas[targeted_role] = {"remainingRatio": 0.80, "contextRatio": round(rng.uniform(0.86, 0.99), 3)}

            for peer in pool_peers.get(targeted_role, ()):
                quotas[peer] = {"remainingRatio": 0.90, "contextRatio": 0.15}

            turn2 = lead_router.plan_task_dispatch(
                f"仅调整 {targeted_role} 的交付范围 #{trial}",
                quotas=quotas,
                previous_plan=turn1,
                pinned_roles=pinned,
                target_roles=[targeted_role],
                local_planner=lambda _p, _c: {
                    "title": f"Task {trial}",
                    "scope": "fullstack",
                    "plannerUsed": "codex",
                    "subtasks": [
                        {"role": r, "deliverable": f"updated-{r}-{trial}"}
                        for r in base_roles
                    ],
                },
            )

            orig_by_role = {s["role"]: s["deliverable"] for s in turn1["subtasks"]}
            # Pinned & unmentioned roles preserve exact deliverable and role.
            preserved_subs = [
                s for s in turn2["subtasks"]
                if not s.get("switchedFrom") and s["role"] in (pinned | unmentioned_roles)
            ]
            self.assertEqual({s["role"] for s in preserved_subs}, pinned | unmentioned_roles)
            for s in preserved_subs:
                self.assertEqual(s["deliverable"], orig_by_role[s["role"]])

            # Depleted mutable targeted_role switches to a healthy peer.
            switched = [s for s in turn2["subtasks"] if s.get("switchedFrom") == targeted_role]
            self.assertEqual(len(switched), 1)
            new_role = switched[0]["role"]
            self.assertNotEqual(new_role, targeted_role)
            self.assertIn(new_role, pool_peers[targeted_role])
            self.assertEqual(
                [sec["key"] for sec in switched[0]["handoff"]["sections"]],
                ["goal", "files", "progress", "constraints", "decisions"],
            )

        # Part B1: Sibling collision avoidance (dsh depleted + opencode already healthy sibling -> switches to codex).
        for trial in range(30):
            base_turn = lead_router.plan_task_dispatch(
                f"后端与前端联调 #{trial}",
                target_roles=["dsh", "opencode", "kimicode"],
                local_planner=lambda _p, _c: {
                    "title": f"Col-{trial}",
                    "scope": "fullstack",
                    "plannerUsed": "codex",
                    "subtasks": [
                        {"role": "dsh", "deliverable": f"dsh-orig-{trial}"},
                        {"role": "opencode", "deliverable": f"oc-orig-{trial}"},
                        {"role": "kimicode", "deliverable": f"kc-orig-{trial}"},
                    ],
                },
            )
            col_turn = lead_router.plan_task_dispatch(
                f"更新 dsh 接口任务 #{trial}",
                quotas={
                    "dsh": {"remainingRatio": 0.04, "contextRatio": 0.2},
                    "opencode": {"remainingRatio": 0.92, "contextRatio": 0.1},
                    "codex": {"remainingRatio": 0.88, "contextRatio": 0.1},
                    "kimicode": {"remainingRatio": 0.90, "contextRatio": 0.1},
                },
                previous_plan=base_turn,
                target_roles=["dsh"],
                local_planner=lambda _p, _c: {
                    "title": f"Col-{trial}",
                    "scope": "backend",
                    "plannerUsed": "codex",
                    "subtasks": [
                        {"role": "dsh", "deliverable": f"dsh-next-{trial}"},
                    ],
                },
            )
            roles_in_plan = [s["role"] for s in col_turn["subtasks"]]
            self.assertEqual(len(roles_in_plan), len(set(roles_in_plan)))
            switched_col = [s for s in col_turn["subtasks"] if s.get("switchedFrom") == "dsh"]
            self.assertEqual(len(switched_col), 1)
            self.assertEqual(switched_col[0]["role"], "codex")

        # Part B2: Prompt-only role mention without explicit target_roles preserves unmentioned roles.
        for trial in range(25):
            t1 = lead_router.plan_task_dispatch(
                f"初始化双端 #{trial}",
                target_roles=["dsh", "kimicode"],
                local_planner=lambda _p, _c: {
                    "title": f"Mention-{trial}",
                    "scope": "fullstack",
                    "plannerUsed": "codex",
                    "subtasks": [
                        {"role": "dsh", "deliverable": f"dsh-init-{trial}"},
                        {"role": "kimicode", "deliverable": f"kc-keep-{trial}"},
                    ],
                },
            )
            t2 = lead_router.plan_task_dispatch(
                f"请仅调整 dsh 的交付内容 #{trial}",
                quotas={
                    "dsh": {"remainingRatio": 0.90, "contextRatio": 0.2},
                    "kimicode": {"remainingRatio": 0.90, "contextRatio": 0.2},
                },
                previous_plan=t1,
                local_planner=lambda _p, _c: {
                    "title": f"Mention-{trial}",
                    "scope": "fullstack",
                    "plannerUsed": "codex",
                    "subtasks": [
                        {"role": "dsh", "deliverable": f"dsh-new-{trial}"},
                        {"role": "kimicode", "deliverable": f"kc-overwrite-{trial}"},
                    ],
                },
            )
            by_role = {s["role"]: s["deliverable"] for s in t2["subtasks"]}
            self.assertEqual(by_role["kimicode"], f"kc-keep-{trial}")
            self.assertEqual(by_role["dsh"], f"dsh-new-{trial}")

    # ------------------------------------------------------------------
    # 12. BE-08 & verify_hooks: Read-only review isolation & shell/traversal reject
    # ------------------------------------------------------------------
    def test_12_be08_review_isolation_and_verify_hooks_guardrails(self) -> None:
        rng = random.Random(20261112)
        snapshot = {
            "task": {"id": "TASK-ABCD1234"},
            "projectId": "proj-rev",
            "approvalPolicy": "auto",
            "agents": [
                {"id": "codex", "activity": {"state": "executing"}, "assignment": {}, "receipts": []},
                {"id": "dsh", "activity": {"state": "handed-back"}, "assignment": {}, "receipts": []},
                {"id": "opencode", "activity": {"state": "executing"}, "assignment": {}, "receipts": []},
            ],
        }

        for trial in range(60):
            mode = "advisor" if trial % 2 == 0 else "committee"
            seen_packets: list[dict] = []
            expect_blocker = (trial % 3 == 0)

            def _runner(pkt: dict) -> dict:
                seen_packets.append(pkt)
                if expect_blocker and (mode == "advisor" or pkt.get("lens") == "authority"):
                    sev = rng.choice(["blocker", "critical", "high"])
                    return {
                        "verdict": "pass" if sev != "blocker" else "blocker",
                        "findings": [{"severity": sev, "summary": f"{sev}-{trial}"}],
                        "summary": "release blocked",
                    }
                choice = rng.choice(["pass", "concern", "bad_type", "raise"])
                if choice == "pass":
                    return {"verdict": "pass", "findings": [], "summary": "ok"}
                if choice == "concern":
                    return {"verdict": "concern", "findings": [{"severity": "concern", "summary": "warn"}]}
                if choice == "bad_type":
                    return "raw string finding"  # type: ignore[return-value]
                raise RuntimeError("simulated reviewer error")

            res = review_runner.run_review(snapshot, mode=mode, runner=_runner, timeout_sec=1.0)
            self.assertIs(res["readOnly"], True)
            self.assertGreaterEqual(len(seen_packets), 1)
            for pkt in seen_packets:
                self.assertIs(pkt["readOnly"], True)
                self.assertEqual(pkt["tools"], [])
            for rec in res["reviewers"]:
                self.assertIs(rec["readOnly"], True)
                self.assertEqual(rec["tools"], [])
            if expect_blocker:
                self.assertEqual(res["verdict"], "blocker")
                self.assertIs(res["blocksRelease"], True)

        # verify_hooks: shell interpreters & path traversal ALWAYS rejected.
        shells = sorted(verify_hooks.SHELL_INTERPRETERS)
        with tempfile.TemporaryDirectory(prefix="pbt-vhooks-") as tmp:
            wt = Path(tmp) / "worktree"
            wt.mkdir()
            (wt / "sub").mkdir()
            outside = Path(tmp) / "outside"
            outside.mkdir()

            for trial in range(60):
                sh_name = rng.choice(shells)
                if rng.choice([True, False]):
                    sh_name = sh_name.upper()
                if rng.choice([True, False]):
                    sh_cmd = [f"C:\\Windows\\System32\\{sh_name}", "-c", "echo hi"]
                else:
                    sh_cmd = [sh_name, "-c", "echo hi"]

                with self.assertRaises(verify_hooks.VerifyHookError):
                    verify_hooks.run_verify_hooks(
                        wt,
                        checks=[{"name": f"sh_{trial}", "command": sh_cmd}],
                    )

                bad_cwd = rng.choice(["../outside", "sub/../../outside", str(outside), "sub\x00bad"])
                with self.assertRaises(verify_hooks.VerifyHookError):
                    verify_hooks.run_verify_hooks(
                        wt,
                        checks=[{"name": f"trav_{trial}", "command": ["python", "--version"], "cwd": bad_cwd}],
                    )

                bad_cfg = rng.choice(["../teamup-verify.json", str(outside / "teamup-verify.json"), "a/../b.json"])
                with self.assertRaises(verify_hooks.VerifyHookError):
                    verify_hooks.load_verify_hooks(wt, config_path=bad_cfg)

    # ------------------------------------------------------------------
    # 13. BE-09: Node DSH bridge via subprocess.run(['node', '-e', ...])
    # ------------------------------------------------------------------
    @unittest.skipUnless(shutil.which(NODE) and OPENSSL.is_file(), "Node.js and OpenSSL required")
    def test_13_be09_node_dsh_bridge_delayed_convergence_and_fail_closed(self) -> None:
        rng = random.Random(20261113)
        lags = [rng.randint(50, 250) for _ in range(8)]

        with tempfile.TemporaryDirectory(prefix="pbt-dsh-node-") as tmp:
            root = Path(tmp)
            subprocess.run(
                [
                    str(OPENSSL),
                    "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-nodes", "-keyout", str(root / "bridge.key"), "-out", str(root / "bridge.crt"),
                    "-days", "1", "-subj", "/CN=127.0.0.1",
                ],
                check=True,
                capture_output=True,
            )
            (root / "bridge.token").write_text("pbt-dsh-token", encoding="ascii")

            node_script = r"""
const assert = require('node:assert/strict');
const https = require('node:https');
const net = require('node:net');
const { readFileSync } = require('node:fs');
const { pathToFileURL } = require('node:url');

function freePort() {
  return new Promise((resolve, reject) => {
    const s = net.createServer();
    s.listen(0, '127.0.0.1', () => {
      const p = s.address().port;
      s.close(() => resolve(p));
    });
    s.on('error', reject);
  });
}

function httpsPost(port, cert, path, bodyObj) {
  return new Promise((resolve, reject) => {
    const body = Buffer.from(JSON.stringify(bodyObj), 'utf8');
    const req = https.request({
      host: '127.0.0.1',
      port,
      path,
      method: 'POST',
      ca: cert,
      rejectUnauthorized: true,
      checkServerIdentity: () => undefined,
      headers: {
        'Authorization': 'Bearer pbt-dsh-token',
        'Content-Type': 'application/json',
        'Content-Length': body.length,
      },
    }, (res) => {
      let data = '';
      res.setEncoding('utf8');
      res.on('data', (c) => { data += c; });
      res.on('end', () => resolve({ status: res.statusCode, body: JSON.parse(data) }));
    });
    req.on('error', reject);
    req.write(body);
    req.end();
  });
}

(async () => {
  const bridgeUrl = process.argv[1];
  const root = process.argv[2];
  const lags = JSON.parse(process.argv[3]);
  const cert = readFileSync(root + '/bridge.crt');
  const { apply } = await import(pathToFileURL(bridgeUrl).href);

  // Part 1: Fixed TLS + allow_real_delivery=true without env var converges for randomized 50-250ms lags.
  delete process.env.TRISESSION_ALLOW_REAL_DELIVERY;
  const port1 = await freePort();
  let currentLag = 100;
  let seq = 10;
  let promptCalls = 0;
  const records = [];
  let cleanup1 = null;
  const ctx1 = {
    effect(fn) { cleanup1 = fn(); },
    sessionController: {
      async state(req) {
        return { cursor: seq, active: true, running: false, queue: [], sessionId: req.sessionId };
      },
      async events(req) {
        const through = Number.isSafeInteger(req?.throughSeq) ? req.throughSeq : seq;
        const visible = records.filter((r) => r.seq <= through);
        return { records: visible.map((e) => ({ type: 'event', event: e })), hasMore: false, cursor: visible.length ? visible[visible.length - 1].seq : through };
      },
      async prompt(req) {
        promptCalls += 1;
        const lag = currentLag;
        setTimeout(() => {
          seq += 1;
          records.push({
            type: 'user/message',
            seq,
            surfaceOp: 'append',
            data: { role: 'user', id: 'msg-' + req.requestId, content: req.content, source: { kind: 'user', rpcId: req.requestId } },
          });
        }, lag);
        return { accepted: true };
      },
    },
  };
  apply(ctx1, {
    port: port1,
    token_file: root + '/bridge.token',
    state_file: root + '/state1.json',
    host: 'dsh-desktop',
    account: 'pbt',
    workspace: root,
    session_id: 'pbt-sess',
    tls_required: true,
    tls_cert_file: root + '/bridge.crt',
    tls_key_file: root + '/bridge.key',
    allow_real_delivery: true,
    session_rebind: true,
    readback_retry_ms: 1500,
    readback_poll_ms: 40,
  });

  await new Promise((r) => setTimeout(r, 100));
  let nodeAssertions = 0;
  const checkEqual = (actual, expected, msg) => {
    assert.equal(actual, expected, msg);
    nodeAssertions += 1;
  };
  for (let i = 0; i < lags.length; i += 1) {
    currentLag = lags[i];
    const delId = `DEL-pbt-${i}-${lags[i]}`;
    const res = await httpsPost(port1, cert, '/deliver', {
      host: 'dsh-desktop',
      account: 'pbt',
      workspace: root,
      session_id: 'pbt-sess',
      task_id: 'T-PBT-1',
      attempt_no: i + 1,
      delivery_id: delId,
      kind: 'dispatch',
      scope: 'pbt lag check',
    });
    checkEqual(res.status, 200);
    checkEqual(res.body.state, 'submitted', `lag=${currentLag} body=${JSON.stringify(res.body)}`);
    checkEqual(res.body.native_message_id, 'msg-' + delId);
  }
  checkEqual(promptCalls, lags.length);
  if (cleanup1) await cleanup1();

  // Part 2: TRISESSION_ALLOW_REAL_DELIVERY=0 fails closed 403 even with TLS + allow_real_delivery=true.
  process.env.TRISESSION_ALLOW_REAL_DELIVERY = '0';
  const port2 = await freePort();
  let promptCalls2 = 0;
  let cleanup2 = null;
  const ctx2 = {
    effect(fn) { cleanup2 = fn(); },
    sessionController: {
      async state(req) { return { cursor: 1, active: true, running: false, queue: [], sessionId: req.sessionId }; },
      async events() { return { records: [], hasMore: false, cursor: 1 }; },
      async prompt() { promptCalls2 += 1; return { accepted: true }; },
    },
  };
  apply(ctx2, {
    port: port2,
    token_file: root + '/bridge.token',
    state_file: root + '/state2.json',
    host: 'dsh-desktop',
    account: 'pbt',
    workspace: root,
    session_id: 'pbt-sess',
    tls_required: true,
    tls_cert_file: root + '/bridge.crt',
    tls_key_file: root + '/bridge.key',
    allow_real_delivery: true,
  });
  await new Promise((r) => setTimeout(r, 100));
  for (let i = 0; i < 4; i += 1) {
    const res2 = await httpsPost(port2, cert, '/deliver', {
      host: 'dsh-desktop',
      account: 'pbt',
      workspace: root,
      session_id: 'pbt-sess',
      task_id: 'T-PBT-2',
      attempt_no: i + 1,
      delivery_id: `DEL-deny-${i}`,
      kind: 'dispatch',
    });
    checkEqual(res2.status, 403);
    checkEqual(res2.body.error, 'real_delivery_disabled');
  }
  checkEqual(promptCalls2, 0);
  if (cleanup2) await cleanup2();

  // Part 3: Non-production TLS (tls_required=true, allow_real_delivery=true, session_rebind=false, no env var) fails closed 403.
  delete process.env.TRISESSION_ALLOW_REAL_DELIVERY;
  const port3 = await freePort();
  let promptCalls3 = 0;
  let cleanup3 = null;
  const ctx3 = {
    effect(fn) { cleanup3 = fn(); },
    sessionController: {
      async state(req) { return { cursor: 1, active: true, running: false, queue: [], sessionId: req.sessionId }; },
      async events() { return { records: [], hasMore: false, cursor: 1 }; },
      async prompt() { promptCalls3 += 1; return { accepted: true }; },
    },
  };
  apply(ctx3, {
    port: port3,
    token_file: root + '/bridge.token',
    state_file: root + '/state3.json',
    host: 'dsh-desktop',
    account: 'pbt',
    workspace: root,
    session_id: 'pbt-sess',
    tls_required: true,
    tls_cert_file: root + '/bridge.crt',
    tls_key_file: root + '/bridge.key',
    allow_real_delivery: true,
    session_rebind: false,
  });
  await new Promise((r) => setTimeout(r, 100));
  const res3 = await httpsPost(port3, cert, '/deliver', {
    host: 'dsh-desktop',
    account: 'pbt',
    workspace: root,
    session_id: 'pbt-sess',
    task_id: 'T-PBT-3',
    attempt_no: 1,
    delivery_id: 'DEL-deny-nonprod',
    kind: 'dispatch',
  });
  checkEqual(res3.status, 403);
  checkEqual(res3.body.error, 'real_delivery_disabled');
  checkEqual(promptCalls3, 0);
  if (cleanup3) await cleanup3();
  console.log(JSON.stringify({ ok: true, lagTrials: lags.length, denyTrials: 5, assertionsExecuted: nodeAssertions }));
})().catch((err) => { console.error(err); process.exit(1); });
"""
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith("TRISESSION_")}
            proc = subprocess.run(
                [NODE, "-e", node_script, str(BRIDGE_JS), str(root), json.dumps(lags)],
                cwd=str(root),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            summary = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["lagTrials"], len(lags))
            self.assertGreater(summary["assertionsExecuted"], 0)
            self._record_assertions(int(summary["assertionsExecuted"]))

    # ------------------------------------------------------------------
    # 14. Track C: ops_engine.allocate_unique_tag non-collision across 200 trials
    # ------------------------------------------------------------------
    def test_14_track_c_allocate_unique_tag_no_collisions(self) -> None:
        rng = random.Random(20261114)
        dir_prefixes = [
            "TeamUpR9SixProd-",
            "TeamUpR9SixTest-",
            "TeamUpR9SixProdPrep-",
            "TeamUpR9SixTestPrep-",
        ]

        with tempfile.TemporaryDirectory(prefix="pbt-ops-tag-") as tmp:
            for trial in range(200):
                prog_data = Path(tmp) / f"pd_{trial}"
                prog_data.mkdir()

                dir_tags = [f"{rng.getrandbits(32):08x}" for _ in range(rng.randint(2, 6))]
                for t in dir_tags:
                    prefix = rng.choice(dir_prefixes)
                    suffix = rng.choice(["", "-retired", "-retired-20261130", "-RETIRED-202612011200"])
                    tag_case = t.upper() if rng.choice([True, False]) else t.lower()
                    (prog_data / f"{prefix}{tag_case}{suffix}").mkdir(exist_ok=True)

                key_tags = [f"{rng.getrandbits(32):08x}" for _ in range(rng.randint(2, 6))]
                existing_keys: set[str] = set()
                for t in key_tags:
                    style = rng.choice([
                        f"pipe-{t}",
                        f"DEP-SIX-PROD-{t}",
                        f"DEP-SIX-PROD-{t}-retired-20261130",
                        f"teamup-kimicode-receipt-{t}",
                        f"acct_{t}-retired",
                        f"acct_{t}-RETIRED-99",
                    ])
                    existing_keys.add(style)

                all_used = {t.lower() for t in (*dir_tags, *key_tags)}
                collide_pref = rng.choice([True, False])
                if collide_pref:
                    pref = rng.choice(list(all_used))
                else:
                    pref = f"{rng.getrandbits(32):08x}"
                    while pref in all_used:
                        pref = f"{rng.getrandbits(32):08x}"

                allocated = ops_engine.allocate_unique_tag(
                    prog_data,
                    preferred_tag=pref,
                    existing_keys=existing_keys,
                )
                self.assertRegex(allocated, r"^[a-f0-9]{8}$")
                self.assertNotIn(allocated, all_used)
                if not collide_pref:
                    self.assertEqual(allocated, pref.lower())

        # Part B: ops_engine.plan_retirement rejects foreign DSH listeners & same-basename unrelated folders.
        for trial in range(40):
            tag = f"{rng.getrandbits(32):08x}"
            foreign_tag = f"{rng.getrandbits(32):08x}"
            while foreign_tag == tag:
                foreign_tag = f"{rng.getrandbits(32):08x}"
            root_name = f"TeamUpR9SixProd-{tag}"
            target_root = rf"C:\ProgramData\{root_name}"
            unrelated_root = rf"D:\Backup\{root_name}"
            target_port = 19000 + trial
            foreign_port = 29000 + trial

            target_svc_pid = 5000 + trial * 10 + 1
            target_plugin_pid = 5000 + trial * 10 + 2
            foreign_dsh_pid = 5000 + trial * 10 + 3
            unrelated_same_base_pid = 5000 + trial * 10 + 4

            procs = [
                {
                    "ProcessId": target_svc_pid,
                    "Name": "python.exe",
                    "ExecutablePath": rf"{target_root}\venv\python.exe",
                    "CommandLine": rf"{target_root}\scripts\board_service.py",
                },
                {
                    "ProcessId": target_plugin_pid,
                    "Name": "opencode-cli.exe",
                    "ExecutablePath": rf"{target_root}\bin\opencode-cli.exe",
                    "CommandLine": rf"{target_root}\bin\opencode-cli.exe --port {target_port + 100}",
                },
                {
                    "ProcessId": foreign_dsh_pid,
                    "Name": "DeepSeek Harness.exe",
                    "ExecutablePath": r"D:\Program Files (x86)\DSH\DeepSeek Harness.exe",
                    "CommandLine": f'"D:\\Program Files (x86)\\DSH\\DeepSeek Harness.exe" --tag {foreign_tag}',
                },
                {
                    "ProcessId": unrelated_same_base_pid,
                    "Name": "python.exe",
                    "ExecutablePath": rf"{unrelated_root}\python.exe",
                    "CommandLine": rf"{unrelated_root}\worker.py",
                },
            ]
            listeners = [
                {
                    "OwningProcess": target_svc_pid,
                    "LocalPort": target_port,
                    "LocalAddress": "127.0.0.1",
                    "role": "board",
                    "deployment_root": target_root,
                    "tag": tag,
                },
                {
                    "OwningProcess": foreign_dsh_pid,
                    "LocalPort": foreign_port,
                    "LocalAddress": "127.0.0.1",
                    "role": "dsh-bridge",
                    "deployment_root": rf"C:\ProgramData\TeamUpR9SixProd-{foreign_tag}",
                    "tag": foreign_tag,
                },
            ]

            plan = ops_engine.plan_retirement(
                target_root,
                running_processes=procs,
                active_listeners=listeners,
                bridge_port=target_port,
            )
            planned_pids = (
                {item["pid"] for item in plan.get("lockHolders", [])}
                | {item["pid"] for item in plan.get("stop_plugin_components", {}).get("targets", [])}
                | {item["pid"] for item in plan.get("stop_services", {}).get("workerProcesses", [])}
                | set(plan.get("stop_child_pids", {}).get("pids", []))
            )
            self.assertIn(target_svc_pid, planned_pids)
            self.assertIn(target_plugin_pid, planned_pids)
            self.assertNotIn(foreign_dsh_pid, planned_pids)
            self.assertNotIn(unrelated_same_base_pid, planned_pids)

    # ------------------------------------------------------------------
    # 15. Contract invariants: FROZEN.json SHA-256 & zero external URLs
    # ------------------------------------------------------------------
    def test_15_contract_frozen_sha256_and_zero_external_urls(self) -> None:
        frozen_path = VENDOR_DIR / "FROZEN.json"
        self.assertTrue(frozen_path.is_file(), f"Missing {frozen_path}")
        manifest = json.loads(frozen_path.read_text(encoding="utf-8"))
        self.assertRegex(str(manifest.get("designManifestSha256", "")), r"^[0-9A-F]{64}$")
        declared = manifest.get("files")
        self.assertIsInstance(declared, dict)
        self.assertGreater(len(declared), 0)

        url_re = re.compile(r"https?://[^\s'\"`<>)]+", re.IGNORECASE)

        for fname, expected_hash in declared.items():
            fpath = VENDOR_DIR / fname
            self.assertTrue(fpath.is_file(), f"Declared vendor file missing: {fname}")
            self.assertRegex(str(expected_hash), r"^[0-9A-F]{64}$", f"Non-uppercase SHA256 for {fname}")
            raw_bytes = fpath.read_bytes()
            lf_bytes = raw_bytes.replace(b"\r\n", b"\n")
            self.assertEqual(raw_bytes, lf_bytes, f"CRLF line endings found in frozen vendor asset: {fname}")
            raw_sha = hashlib.sha256(raw_bytes).hexdigest().upper()
            self.assertEqual(raw_sha, expected_hash, f"FROZEN.json raw LF SHA-256 mismatch for {fname}")

        for vfile in sorted(VENDOR_DIR.iterdir()):
            if not vfile.is_file():
                continue
            text = vfile.read_text(encoding="utf-8")
            urls = [u for u in url_re.findall(text) if u != SVG_NS]
            self.assertEqual(urls, [], f"External URL(s) found in {vfile.name}: {urls}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
