"""Offline unit tests for v0.9.0 verified & invalidatable SQLite project memory."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import types
import unittest
from unittest import mock

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from teamupd import project_memory as pm
from teamupd.project_memory import (
    MAX_EXTRACTED_MEMORIES,
    MAX_SUMMARY_CHARS,
    VALID_MEMORY_KINDS,
    VerifiedMemoryStore,
    extract_memories_from_accepted_run,
)


class TestVerifiedProjectMemory(unittest.TestCase):
    def test_valid_memory_kinds_constant(self) -> None:
        self.assertEqual(
            VALID_MEMORY_KINDS,
            ("convention", "pitfall", "verify_hint", "architecture_note"),
        )

    def test_schema_wal_mode_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "memory.db"
            store = VerifiedMemoryStore(db_path)
            self.assertEqual(store.db_path, db_path)

            conn = sqlite3.connect(str(db_path))
            try:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")

                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(project_memories)").fetchall()
                }
                self.assertTrue(
                    {
                        "memory_id",
                        "project_id",
                        "kind",
                        "summary",
                        "summary_norm",
                        "anchor_paths_json",
                        "source_task_ref",
                        "source_commit_sha",
                        "created_at",
                        "verified_at",
                        "invalidated_at",
                        "invalidated_reason",
                    }.issubset(cols)
                )

                indexes = {
                    row[1]
                    for row in conn.execute("PRAGMA index_list(project_memories)").fetchall()
                }
                self.assertIn("idx_project_memories_active", indexes)
            finally:
                conn.close()

    def test_db_path_security_and_darwin_os_ancestor_allowance(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            # UNC paths rejected
            with self.assertRaises(ValueError):
                VerifiedMemoryStore(r"\\server\share\memory.db")
            with self.assertRaises(ValueError):
                VerifiedMemoryStore("//server/share/memory.db")
            # Empty / NUL / directory rejected
            with self.assertRaises(ValueError):
                VerifiedMemoryStore("")
            with self.assertRaises(ValueError):
                VerifiedMemoryStore(Path(tmpdir) / "bad\x00.db")
            with self.assertRaises(ValueError):
                VerifiedMemoryStore(Path(tmpdir))

            # Symlink target rejected via lstat simulation (cross-platform)
            target_db = Path(tmpdir) / "link.db"
            fake_lnk_stat = types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=1000, st_file_attributes=0)
            real_lstat = pm.os.lstat

            def fake_lstat_target(p: Path) -> object:
                if Path(p) == target_db:
                    return fake_lnk_stat
                return real_lstat(p)

            with mock.patch.object(pm.os, "lstat", side_effect=fake_lstat_target):
                with self.assertRaises(ValueError):
                    VerifiedMemoryStore(target_db)

            # macOS root-owned /var, /tmp, /etc ancestor symlink allowed when allow_darwin_os_ancestor=True
            root_lnk_stat = types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=0, st_file_attributes=0)
            nonroot_lnk_stat = types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=501, st_file_attributes=0)
            with mock.patch.object(pm.sys, "platform", "darwin"):
                with mock.patch.object(pm.os, "lstat", return_value=root_lnk_stat):
                    self.assertFalse(
                        pm._is_symlink_or_reparse_point(Path("/var"), allow_darwin_os_ancestor=True)
                    )
                    self.assertFalse(
                        pm._is_symlink_or_reparse_point(Path("/tmp"), allow_darwin_os_ancestor=True)
                    )
                    self.assertFalse(
                        pm._is_symlink_or_reparse_point(Path("/etc"), allow_darwin_os_ancestor=True)
                    )
                    # Final target itself is never allowed even if /var
                    self.assertTrue(
                        pm._is_symlink_or_reparse_point(Path("/var"), allow_darwin_os_ancestor=False)
                    )
                    # Non-OS symlink still rejected
                    self.assertTrue(
                        pm._is_symlink_or_reparse_point(Path("/opt/custom"), allow_darwin_os_ancestor=True)
                    )
                with mock.patch.object(pm.os, "lstat", return_value=nonroot_lnk_stat):
                    self.assertTrue(
                        pm._is_symlink_or_reparse_point(Path("/var"), allow_darwin_os_ancestor=True)
                    )

    def test_provenance_kind_and_anchor_path_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = VerifiedMemoryStore(Path(tmpdir) / "memory.db")

            # Missing/blank source_task_ref
            with self.assertRaises(ValueError):
                store.record_verified_memory(
                    "proj-1",
                    kind="convention",
                    summary="Use pure LF",
                    source_task_ref="   ",
                    source_commit_sha="abcdef1",
                )

            # Invalid commit SHA (too short, non-hex, too long)
            for bad_sha in ("", "abc123", "zzzzzzz", "a" * 41):
                with self.assertRaises(ValueError):
                    store.record_verified_memory(
                        "proj-1",
                        kind="convention",
                        summary="Use pure LF",
                        source_task_ref="TASK-001",
                        source_commit_sha=bad_sha,
                    )

            # Invalid kind
            with self.assertRaises(ValueError):
                store.record_verified_memory(
                    "proj-1",
                    kind="random_note",
                    summary="Use pure LF",
                    source_task_ref="TASK-001",
                    source_commit_sha="abcdef1",
                )

            # Unsafe anchor paths
            for bad_path in ("../secret.py", "/etc/passwd", "C:\\Windows\\win.ini", "src/a\x00b.py", "src/a:b.py"):
                with self.assertRaises(ValueError):
                    store.record_verified_memory(
                        "proj-1",
                        kind="convention",
                        summary="Use pure LF",
                        anchor_paths=(bad_path,),
                        source_task_ref="TASK-001",
                        source_commit_sha="abcdef1",
                    )

    def test_redaction_nul_stripping_truncation_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = VerifiedMemoryStore(Path(tmpdir) / "memory.db")

            secret_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
            raw_summary = f"Use\x00 token {secret_token} " + ("x" * 350)
            rec = store.record_verified_memory(
                "proj-1",
                kind="pitfall",
                summary=raw_summary,
                anchor_paths=("./src\\teamupd\\store.py",),
                source_task_ref="TASK-100",
                source_commit_sha="ABCDEF1234",
            )
            self.assertNotIn("\x00", rec["summary"])
            self.assertNotIn(secret_token, rec["summary"])
            self.assertLessEqual(len(rec["summary"]), MAX_SUMMARY_CHARS)
            self.assertEqual(rec["source_commit_sha"], "abcdef1234")
            self.assertEqual(rec["anchor_paths"], ["src/teamupd/store.py"])

            # Idempotent dedup for same (project_id, kind, summary_norm)
            first = store.record_verified_memory(
                "proj-1",
                kind="convention",
                summary="Always keep files pure LF",
                anchor_paths=("src/teamupd/project_memory.py",),
                source_task_ref="TASK-101",
                source_commit_sha="1111111",
            )
            second = store.record_verified_memory(
                "proj-1",
                kind="convention",
                summary="  always   keep files PURE lf ",
                anchor_paths=("tests/test_v090_project_memory.py", "SRC/TEAMUPD/PROJECT_MEMORY.PY"),
                source_task_ref="TASK-102",
                source_commit_sha="2222222",
            )
            self.assertEqual(first["memory_id"], second["memory_id"])
            self.assertEqual(second["source_task_ref"], "TASK-102")
            self.assertEqual(second["source_commit_sha"], "2222222")
            self.assertEqual(
                second["anchor_paths"],
                ["src/teamupd/project_memory.py", "tests/test_v090_project_memory.py"],
            )
            self.assertGreaterEqual(second["verified_at"], first["verified_at"])

            # Only 2 active records total in proj-1 (pitfall + deduped convention)
            listed = store.list_memories("proj-1")
            self.assertEqual(len(listed), 2)

    def test_manual_and_path_overlap_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = VerifiedMemoryStore(Path(tmpdir) / "memory.db")

            m_file = store.record_verified_memory(
                "proj-1",
                kind="verify_hint",
                summary="Run memory unit tests",
                anchor_paths=("src/teamupd/project_memory.py",),
                source_task_ref="TASK-201",
                source_commit_sha="aaaaaaa",
            )
            m_dir = store.record_verified_memory(
                "proj-1",
                kind="architecture_note",
                summary="Adapters share base protocol",
                anchor_paths=("src/teamupd/adapters/",),
                source_task_ref="TASK-202",
                source_commit_sha="bbbbbbb",
            )
            m_unrelated_prefix = store.record_verified_memory(
                "proj-1",
                kind="convention",
                summary="Unrelated prefix must stay valid",
                anchor_paths=("src/team/other.py",),
                source_task_ref="TASK-203",
                source_commit_sha="ccccccc",
            )
            m_other_proj = store.record_verified_memory(
                "proj-2",
                kind="verify_hint",
                summary="Other project memory untouched",
                anchor_paths=("src/teamupd/project_memory.py",),
                source_task_ref="TASK-204",
                source_commit_sha="ddddddd",
            )

            # Case-insensitive exact match + directory prefix match
            count = store.invalidate_stale_for_paths(
                "proj-1",
                ["SRC/TEAMUPD/PROJECT_MEMORY.PY", "src/teamupd/adapters/codex.py"],
            )
            self.assertEqual(count, 2)

            active_p1 = store.list_memories("proj-1", include_invalidated=False)
            self.assertEqual([m["memory_id"] for m in active_p1], [m_unrelated_prefix["memory_id"]])

            all_p1 = store.list_memories("proj-1", include_invalidated=True)
            self.assertEqual(len(all_p1), 3)
            by_id = {m["memory_id"]: m for m in all_p1}
            self.assertIsNotNone(by_id[m_file["memory_id"]]["invalidated_at"])
            self.assertEqual(by_id[m_file["memory_id"]]["invalidated_reason"], "anchored_files_changed")
            self.assertIsNotNone(by_id[m_dir["memory_id"]]["invalidated_at"])

            # Other project untouched
            self.assertEqual(len(store.list_memories("proj-2")), 1)
            self.assertEqual(store.list_memories("proj-2")[0]["memory_id"], m_other_proj["memory_id"])

            # Manual invalidation
            self.assertTrue(store.invalidate_memory(m_unrelated_prefix["memory_id"], reason="superseded"))
            self.assertFalse(store.invalidate_memory(m_unrelated_prefix["memory_id"], reason="again"))
            self.assertFalse(store.invalidate_memory("mem-nonexistent"))
            self.assertEqual(store.list_memories("proj-1"), [])

    def test_build_memory_context_block_priority_and_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = VerifiedMemoryStore(Path(tmpdir) / "memory.db")
            self.assertEqual(store.build_memory_context_block("proj-empty"), "")

            store.record_verified_memory(
                "proj-1",
                kind="convention",
                summary="General repo rule: zero third-party runtime deps",
                anchor_paths=(),
                source_task_ref="TASK-301",
                source_commit_sha="1111111",
            )
            store.record_verified_memory(
                "proj-1",
                kind="verify_hint",
                summary="Run python -m unittest tests/test_v090_project_memory.py",
                anchor_paths=("src/teamupd/project_memory.py",),
                source_task_ref="TASK-302",
                source_commit_sha="2222222",
            )
            store.record_verified_memory(
                "proj-1",
                kind="pitfall",
                summary="Avoid symlinks in SQLite DB paths",
                anchor_paths=("src/teamupd/store.py",),
                source_task_ref="TASK-303",
                source_commit_sha="3333333",
            )

            block = store.build_memory_context_block(
                "proj-1",
                target_paths=("src/teamupd/project_memory.py",),
                max_items=2,
                max_chars=1600,
            )
            self.assertTrue(block.startswith("## Verified Project Memory\n"))
            lines = block.splitlines()
            self.assertEqual(len(lines), 3)  # header + 2 items
            self.assertIn("verify_hint", lines[1])
            self.assertIn("General repo rule", lines[2])

            # Strict max_chars truncation
            tight = store.build_memory_context_block(
                "proj-1",
                target_paths=("src/teamupd/project_memory.py",),
                max_items=6,
                max_chars=95,
            )
            self.assertTrue(tight)
            self.assertLessEqual(len(tight), 95)

    def test_extract_memories_from_accepted_run_only_accepted_and_bounded(self) -> None:
        base_detail = {
            "taskRef": "TASK-900",
            "status": "accepted",
            "mergeResult": {"commitSha": "abcdef1234567890"},
            "cards": [
                {
                    "cardId": "card-1",
                    "status": "passed",
                    "commitSha": "1234567890abcdef",
                    "verifyCommands": [["python", "-m", "unittest", "tests/test_v090_project_memory.py"]],
                    "delivery": {
                        "deliverySummary": "Added SQLite WAL project memory module with path invalidation.",
                        "changedPaths": ["src/teamupd/project_memory.py", "tests/test_v090_project_memory.py"],
                    },
                },
                {
                    "cardId": "card-2",
                    "status": "passed",
                    "commitSha": "fedcba0987654321",
                    "verifyCommands": [["python", "-m", "unittest", "tests/test_other.py"]],
                    "delivery": {
                        "deliverySummary": "Pitfall: never allow UNC paths in SQLite storage.",
                        "changedPaths": ["src/teamupd/store.py"],
                    },
                },
                {
                    "cardId": "card-3",
                    "status": "passed",
                    "commitSha": "0011223344556677",
                    "verifyCommands": [["python", "-m", "unittest", "tests/test_third.py"]],
                    "delivery": {
                        "deliverySummary": "Keep all scripts pure LF.",
                        "changedPaths": ["src/teamupd/runtime.py"],
                    },
                },
                {
                    "cardId": "card-failed",
                    "status": "failed_exhausted",
                    "commitSha": "9999999",
                    "verifyCommands": [["python", "-m", "unittest", "tests/test_bad.py"]],
                    "delivery": {
                        "deliverySummary": "Should be ignored because card did not pass.",
                        "changedPaths": ["src/teamupd/bad.py"],
                    },
                },
            ],
        }

        # Non-accepted statuses must always return []
        for non_accepted in ("pending_approval", "running", "ready_to_accept", "failed", "cancelled", ""):
            detail = dict(base_detail, status=non_accepted)
            self.assertEqual(extract_memories_from_accepted_run(detail), [])

        extracted = extract_memories_from_accepted_run(base_detail)
        self.assertGreater(len(extracted), 0)
        self.assertLessEqual(len(extracted), MAX_EXTRACTED_MEMORIES)
        self.assertEqual(extracted[0]["kind"], "verify_hint")
        self.assertIn("python -m unittest tests/test_v090_project_memory.py", extracted[0]["summary"])
        self.assertTrue(any(item["kind"] == "pitfall" for item in extracted))
        self.assertFalse(any("test_bad.py" in item["summary"] for item in extracted))

        # Every extracted item must be directly recordable in VerifiedMemoryStore
        with tempfile.TemporaryDirectory() as tmpdir:
            store = VerifiedMemoryStore(Path(tmpdir) / "memory.db")
            for item in extracted:
                saved = store.record_verified_memory("proj-900", **item)
                self.assertEqual(saved["source_task_ref"], "TASK-900")
            self.assertEqual(len(store.list_memories("proj-900")), len(extracted))

    def test_thread_safety_concurrent_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = VerifiedMemoryStore(Path(tmpdir) / "concurrent.db")

            def worker(idx: int) -> str:
                rec = store.record_verified_memory(
                    "proj-mt",
                    kind="convention",
                    summary=f"Concurrent verified rule {idx}",
                    anchor_paths=(f"src/mod_{idx % 4}.py",),
                    source_task_ref=f"TASK-{idx:03d}",
                    source_commit_sha=f"{idx + 1:07x}",
                )
                return rec["memory_id"]

            with ThreadPoolExecutor(max_workers=6) as pool:
                ids = list(pool.map(worker, range(24)))
            self.assertEqual(len(set(ids)), 24)
            self.assertEqual(len(store.list_memories("proj-mt", limit=50)), 24)

    def test_v090_wave3_idor_glob_control_chars_and_empty_card_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = VerifiedMemoryStore(Path(tmpdir) / "wave3.db")

            # Glob suffix normalization and overlap invalidation
            m_glob = store.record_verified_memory(
                "proj-a",
                kind="architecture_note",
                summary="Keep teamupd modules stdlib-only",
                anchor_paths=("src/teamupd/**", "docs/notes/*"),
                source_task_ref="TASK-W3-1",
                source_commit_sha="aaaa111",
            )
            self.assertEqual(m_glob["anchor_paths"], ["src/teamupd", "docs/notes"])

            # IDOR guard: wrong project_id cannot invalidate proj-a memory
            self.assertFalse(
                store.invalidate_memory(m_glob["memory_id"], reason="idor", project_id="proj-b")
            )
            self.assertEqual(len(store.list_memories("proj-a")), 1)
            with self.assertRaises(ValueError):
                store.invalidate_memory(m_glob["memory_id"], project_id="   ")

            # Glob overlap triggers stale invalidation for nested file change
            invalidated = store.invalidate_stale_for_paths("proj-a", ["src/teamupd/server.py"])
            self.assertEqual(invalidated, 1)
            self.assertEqual(store.list_memories("proj-a"), [])

            # Matching project_id succeeds for manual invalidation
            m_a2 = store.record_verified_memory(
                "proj-a",
                kind="convention",
                summary="Use pure LF",
                anchor_paths=("README.md",),
                source_task_ref="TASK-W3-2",
                source_commit_sha="bbbb222",
            )
            self.assertTrue(
                store.invalidate_memory(m_a2["memory_id"], reason="owner", project_id="proj-a")
            )

            # Control-char insertion before secret redaction must not bypass redaction
            ctrl_secret = "sk-\x07proj-\x081234567890abcdefghijklmnop"
            rec_ctrl = store.record_verified_memory(
                "proj-a",
                kind="pitfall",
                summary=f"Never commit {ctrl_secret}",
                source_task_ref="TASK-W3-3",
                source_commit_sha="cccc333",
            )
            self.assertNotIn("1234567890abcdefghijklmnop", rec_ctrl["summary"])
            self.assertNotIn("\x07", rec_ctrl["summary"])

            # Empty card status must be ignored by extract_memories_from_accepted_run
            empty_status_detail = {
                "taskRef": "TASK-W3-4",
                "status": "accepted",
                "mergeResult": {"commitSha": "dddd444455556666"},
                "cards": [
                    {
                        "cardId": "card-no-status",
                        "delivery": {
                            "deliverySummary": "Should be skipped because status is empty.",
                            "changedPaths": ["src/teamupd/a.py"],
                        },
                    }
                ],
            }
            self.assertEqual(extract_memories_from_accepted_run(empty_status_detail), [])

    def test_source_and_test_files_are_pure_lf(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        for rel in ("src/teamupd/project_memory.py", "tests/test_v090_project_memory.py"):
            raw = (repo_root / rel).read_bytes()
            self.assertNotIn(b"\r\n", raw, f"{rel} must use pure LF line endings")


if __name__ == "__main__":
    unittest.main()
