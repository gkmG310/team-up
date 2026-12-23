"""Unit tests for bounded text line counting and unit cost / cache telemetry."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from teamupd.runtime import _count_text_file_lines_bounded
from teamupd.store import TeamUpStore


class TestCountTextFileLinesBounded(unittest.TestCase):
    def test_600kib_text_file_exact_count(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "large.txt"
            line = b"a" * 63 + b"\n"  # 64 bytes per line
            expected_lines = (600 * 1024) // len(line)  # 9600 lines = 600 KiB exactly
            fp.write_bytes(line * expected_lines)

            lines, truncated = _count_text_file_lines_bounded(fp)
            self.assertEqual(lines, expected_lines)
            self.assertFalse(truncated)

    def test_text_file_without_trailing_newline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "no_nl.txt"
            fp.write_bytes(b"line1\nline2\nline3")

            lines, truncated = _count_text_file_lines_bounded(fp)
            self.assertEqual(lines, 3)
            self.assertFalse(truncated)

    def test_binary_file_returns_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "blob.bin"
            fp.write_bytes(b"hdr\x00\x01\x02\nline2\nline3\n")

            lines, truncated = _count_text_file_lines_bounded(fp)
            self.assertEqual(lines, 0)
            self.assertFalse(truncated)

    def test_exceeding_max_bytes_sets_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "over.txt"
            fp.write_bytes(b"1234\n" * 100)  # 500 bytes, 100 lines

            lines, truncated = _count_text_file_lines_bounded(
                fp, max_bytes=100, chunk_size=32
            )
            self.assertEqual(lines, 20)
            self.assertTrue(truncated)

    def test_exact_max_bytes_not_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "exact.txt"
            fp.write_bytes(b"1234\n" * 20)  # 100 bytes exact

            lines, truncated = _count_text_file_lines_bounded(
                fp, max_bytes=100, chunk_size=32
            )
            self.assertEqual(lines, 20)
            self.assertFalse(truncated)


class TestUnitCostAndCacheSummary(unittest.TestCase):
    def _make_store(self, tmp: str) -> TeamUpStore:
        return TeamUpStore(Path(tmp) / "teamup.db")

    def _insert_accepted_run(
        self, store: TeamUpStore, run_id: str, task_ref: str, *, project_id: str = "proj-1", updated_at: str | None = None
    ) -> None:
        now = updated_at or datetime.now(timezone.utc).isoformat()
        with store._tx() as (conn, _):
            conn.execute(
                "INSERT OR IGNORE INTO projects(project_id, name, workspace_path, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (project_id, "Test Project", "/tmp/ws", now, now),
            )
            conn.execute(
                "INSERT INTO runs(run_id, task_ref, project_id, title, status, deleted, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'accepted', 0, ?, ?)",
                (run_id, task_ref, project_id, "Run " + run_id, now, now),
            )

    def test_no_accepted_runs_returns_none_unit_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store(tmp)
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-1",
                dispatch_id="dsp-1",
                role="codex",
                model="m1",
                input_tokens=1000,
                cache_read_tokens=250,
                input_includes_cache=True,
                cost_amount=0.1,
                cost_currency="USD",
            )
            res = store.unit_cost_and_cache_summary(window_hours=24)
            self.assertEqual(res["acceptedRunCount"], 0)
            self.assertEqual(res["knownCostUsd"], 0.1)
            self.assertIsNone(res["unitCostPerAccepted"])
            self.assertEqual(res["cacheHitRate"], 0.25)

    def test_decimal_precision_strict_cache_and_by_role(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store(tmp)
            self._insert_accepted_run(store, "run-1", "TASK-1")
            self._insert_accepted_run(store, "run-2", "TASK-2")

            # Classic float drift pair: 0.1 + 0.2 == 0.3 with Decimal
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-1",
                dispatch_id="dsp-1",
                call_id="c1",
                role="codex",
                model="m1",
                input_tokens=1000,
                cache_read_tokens=400,
                input_includes_cache=True,
                cost_amount=0.1,
                cost_currency="USD",
            )
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-1",
                dispatch_id="dsp-1",
                call_id="c2",
                role="codex",
                model="m1",
                input_tokens=200,
                cache_read_tokens=600,
                cache_write_tokens=200,
                input_includes_cache=False,  # total_in = 200 + 600 + 200 = 1000
                cost_amount=0.2,
                cost_currency="USD",
            )
            # Unknown cache & cost row must NOT enter denominator or fake 0 cost
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-2",
                dispatch_id="dsp-2",
                call_id="c1",
                role="claude",
                model="m2",
                input_tokens=500,
                cache_read_tokens=None,
                cost_amount=None,
            )
            # Cumulative duplicate turns for another role: keep only latest turn
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-2",
                dispatch_id="dsp-3",
                turn=1,
                call_id="s1",
                role="geminiweb",
                model="m3",
                input_tokens=1000,
                cache_read_tokens=100,
                input_includes_cache=True,
                is_cumulative=True,
                cost_amount=0.05,
                cost_currency="USD",
            )
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-2",
                dispatch_id="dsp-3",
                turn=2,
                call_id="s2",
                role="geminiweb",
                model="m3",
                input_tokens=2000,
                cache_read_tokens=1000,
                input_includes_cache=True,
                is_cumulative=True,
                cost_amount=0.15,
                cost_currency="USD",
            )

            res = store.unit_cost_and_cache_summary(window_hours=168)
            self.assertEqual(res["acceptedRunCount"], 2)
            # 0.1 + 0.2 + 0.15 = 0.45 exact
            self.assertEqual(res["knownCostUsd"], 0.45)
            # 0.45 / 2 = 0.225
            self.assertEqual(res["unitCostPerAccepted"], 0.225)
            # Known cache read = 400 + 600 + 1000 = 2000; known total input = 1000 + 1000 + 2000 = 4000
            self.assertEqual(res["knownCacheReadTokens"], 2000)
            self.assertEqual(res["knownTotalInputTokens"], 4000)
            self.assertEqual(res["cacheHitRate"], 0.5)
            self.assertEqual(res["calls"], 4)
            self.assertEqual(res["unknownCalls"], 1)

            by_role = res["byRole"]
            self.assertEqual(by_role["codex"]["knownCostUsd"], 0.3)
            self.assertEqual(by_role["codex"]["cacheHitRate"], 0.5)
            self.assertEqual(by_role["codex"]["calls"], 2)
            self.assertEqual(by_role["codex"]["unknownCalls"], 0)

            self.assertIsNone(by_role["claude"]["knownCostUsd"])
            self.assertIsNone(by_role["claude"]["cacheHitRate"])
            self.assertEqual(by_role["claude"]["calls"], 1)
            self.assertEqual(by_role["claude"]["unknownCalls"], 1)

            self.assertEqual(by_role["geminiweb"]["knownCostUsd"], 0.15)
            self.assertEqual(by_role["geminiweb"]["cacheHitRate"], 0.5)
            self.assertEqual(by_role["geminiweb"]["calls"], 1)

    def test_window_filters_old_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store(tmp)
            old_ts = (datetime.now(timezone.utc) - timedelta(hours=200)).isoformat()
            self._insert_accepted_run(store, "run-old", "TASK-OLD", updated_at=old_ts)
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-OLD",
                dispatch_id="dsp-old",
                role="codex",
                model="m1",
                input_tokens=100,
                cache_read_tokens=50,
                input_includes_cache=True,
                cost_amount=1.0,
                cost_currency="USD",
            )
            with store._tx() as (conn, _):
                conn.execute("UPDATE usage_records SET created_at = ?", (old_ts,))

            res = store.unit_cost_and_cache_summary(window_hours=168)
            self.assertEqual(res["acceptedRunCount"], 0)
            self.assertIsNone(res["knownCostUsd"])
            self.assertIsNone(res["unitCostPerAccepted"])
            self.assertIsNone(res["cacheHitRate"])
            self.assertEqual(res["calls"], 0)


if __name__ == "__main__":
    unittest.main()
