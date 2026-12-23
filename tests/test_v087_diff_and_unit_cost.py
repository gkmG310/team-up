"""Unit tests for bounded text line counting, live_diff_metrics hardening, and unit cost / cache telemetry."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from teamupd.runtime import LocalWorktreeRuntime, _count_text_file_lines_bounded
from teamupd.store import TeamUpStore

REPO_ROOT = Path(__file__).resolve().parents[1]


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

    def test_nul_within_first_8192_bytes_detected_with_small_chunk_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fp = Path(tmp) / "late_nul.bin"
            fp.write_bytes((b"a" * 4000) + b"\x00" + (b"b\n" * 50))

            lines, truncated = _count_text_file_lines_bounded(fp, chunk_size=64)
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

    def test_live_diff_metrics_aggregate_cap_and_symlink_skip(self) -> None:
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "repo"
            wt.mkdir()

            # Create two untracked files totaling 200 bytes; cap at 120 bytes -> truncated=True
            (wt / "u1.txt").write_bytes(b"1234\n" * 20)  # 100 bytes, 20 lines
            (wt / "u2.txt").write_bytes(b"1234\n" * 20)  # 100 bytes, 20 lines

            # Symlink pointing outside worktree must be skipped via lstat()
            sym_created = False
            sym_target = Path(tmp) / "outside.txt"
            sym_target.write_bytes(b"secret\n" * 50)
            sym_path = wt / "leak_link.txt"
            try:
                os.symlink(str(sym_target), str(sym_path))
                sym_created = True
            except OSError:
                sym_created = False

            untracked_names = ["leak_link.txt", "u1.txt", "u2.txt"] if sym_created else ["u1.txt", "u2.txt"]

            def fake_run_git(_cwd: Path, *args: str, **_kwargs: object) -> SimpleNamespace:
                if args[:2] == ("diff", "--numstat"):
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if args[:2] == ("ls-files", "--others"):
                    return SimpleNamespace(returncode=0, stdout="\n".join(untracked_names) + "\n", stderr="")
                raise AssertionError(f"unexpected git args: {args}")

            with (
                mock.patch("teamupd.runtime._run_git", side_effect=fake_run_git),
                mock.patch.object(LocalWorktreeRuntime, "LIVE_DIFF_UNTRACKED_CAP_BYTES", 120),
            ):
                metrics = LocalWorktreeRuntime.live_diff_metrics(wt)

            self.assertTrue(metrics["truncated"])
            self.assertEqual(metrics["files"], 2)
            self.assertEqual(metrics["insertions"], 24)  # 20 lines from u1 + 4 lines (20 bytes) from u2
            if sym_created:
                self.assertNotIn("leak_link.txt", metrics["changedPaths"])
                self.assertEqual(_count_text_file_lines_bounded(sym_path), (0, False))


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
            self.assertEqual(res["costByCurrency"], {"USD": 0.1})
            self.assertFalse(res["hasNonUsdCosts"])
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
            # Even with input_includes_cache=False, tot_in = inp = 1000 (never re-adds cr + cw!)
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-1",
                dispatch_id="dsp-1",
                call_id="c2",
                role="codex",
                model="m1",
                input_tokens=1000,
                cache_read_tokens=600,
                cache_write_tokens=200,
                input_includes_cache=False,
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
                cache_read_tokens=500,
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

    def test_out_of_bounds_tokens_negative_or_empty_currency_and_non_usd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store(tmp)
            self._insert_accepted_run(store, "run-1", "TASK-1")

            # Out-of-bounds: cache_read > input_tokens (even with input_includes_cache=False) -> unknown
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-1",
                dispatch_id="dsp-oob1",
                role="codex",
                model="m1",
                input_tokens=200,
                cache_read_tokens=600,
                cache_write_tokens=100,
                input_includes_cache=False,
                cost_amount=0.5,
                cost_currency="",  # empty currency MUST NOT be treated as USD
            )
            # Negative cache_write and negative cost_amount -> both rejected
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-1",
                dispatch_id="dsp-oob2",
                role="codex",
                model="m1",
                input_tokens=1000,
                cache_read_tokens=100,
                cache_write_tokens=-5,
                input_includes_cache=True,
                cost_amount=-1.25,
                cost_currency="USD",
            )
            # Valid USD row
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-1",
                dispatch_id="dsp-ok",
                role="codex",
                model="m1",
                input_tokens=1000,
                cache_read_tokens=500,
                input_includes_cache=True,
                cost_amount=0.4,
                cost_currency="USD",
            )
            # Non-USD row -> tracked in costByCurrency, sets hasNonUsdCosts=True, disables unitCostPerAccepted
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-1",
                dispatch_id="dsp-eur",
                role="claude",
                model="m2",
                input_tokens=1000,
                cache_read_tokens=500,
                input_includes_cache=True,
                cost_amount=0.3,
                cost_currency="EUR",
            )

            res = store.unit_cost_and_cache_summary(window_hours=168)
            self.assertEqual(res["knownCostUsd"], 0.4)
            self.assertEqual(res["costByCurrency"], {"EUR": 0.3, "USD": 0.4})
            self.assertTrue(res["hasNonUsdCosts"])
            self.assertIsNone(res["unitCostPerAccepted"])
            self.assertEqual(res["knownTotalInputTokens"], 2000)
            self.assertEqual(res["knownCacheReadTokens"], 1000)
            self.assertEqual(res["cacheHitRate"], 0.5)
            self.assertEqual(res["unknownCalls"], 2)
            self.assertEqual(res["unknownCostCalls"], 2)

    def test_since_ts_summary_cost_fallback_and_empty_dispatch_id_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store(tmp)
            now = datetime.now(timezone.utc)
            t_old = (now - timedelta(hours=3)).isoformat()
            t_cut = (now - timedelta(hours=1)).isoformat()
            t_new = (now - timedelta(minutes=10)).isoformat()

            self._insert_accepted_run(store, "run-old", "TASK-OLD", updated_at=t_old)
            self._insert_accepted_run(store, "run-new", "TASK-NEW", updated_at=t_new)

            # Per-call row without cost + session_summary row WITH cost -> summary cost preserved!
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-NEW",
                dispatch_id="dsp-sum",
                call_id="c1",
                role="codex",
                model="m1",
                granularity="call",
                input_tokens=1000,
                cache_read_tokens=500,
                cost_amount=None,
            )
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-NEW",
                dispatch_id="dsp-sum",
                call_id="summary",
                role="codex",
                model="m1",
                granularity="session_summary",
                input_tokens=1000,
                cache_read_tokens=500,
                cost_amount=0.25,
                cost_currency="USD",
            )

            # Two distinct session_summary rows with empty dispatch_id must NOT collapse into one key
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-NEW",
                dispatch_id="",
                turn=1,
                call_id="lead-1",
                role="codex",
                model="m1",
                granularity="session_summary",
                input_tokens=500,
                cache_read_tokens=250,
                cost_amount=0.1,
                cost_currency="USD",
            )
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-NEW",
                dispatch_id="",
                turn=2,
                call_id="lead-2",
                role="codex",
                model="m1",
                granularity="session_summary",
                input_tokens=500,
                cache_read_tokens=250,
                cost_amount=0.15,
                cost_currency="USD",
            )

            # Old row before since_ts (should be excluded when since_ts=t_cut)
            store.record_usage_call(
                project_id="proj-1",
                task_ref="TASK-OLD",
                dispatch_id="dsp-old",
                role="codex",
                model="m1",
                input_tokens=1000,
                cache_read_tokens=0,
                cost_amount=9.99,
                cost_currency="USD",
            )
            with store._tx() as (conn, _):
                conn.execute("UPDATE usage_records SET created_at = ? WHERE dispatch_id = 'dsp-old'", (t_old,))
                conn.execute("UPDATE usage_records SET created_at = ? WHERE dispatch_id != 'dsp-old'", (t_new,))

            res = store.unit_cost_and_cache_summary(window_hours=168, since_ts=t_cut)
            self.assertEqual(res["acceptedRunCount"], 1)
            # 0.25 (summary fallback) + 0.1 + 0.15 = 0.50
            self.assertEqual(res["knownCostUsd"], 0.5)
            self.assertEqual(res["unitCostPerAccepted"], 0.5)
            self.assertEqual(res["calls"], 3)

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
                input_tokens=1000,
                cache_read_tokens=500,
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

    def test_files_are_pure_lf(self) -> None:
        for rel in (
            "src/teamupd/store_telemetry.py",
            "src/teamupd/runtime.py",
            "tests/test_v087_diff_and_unit_cost.py",
        ):
            raw = (REPO_ROOT / rel).read_bytes()
            self.assertNotIn(b"\r", raw, f"CR byte found in {rel}")


if __name__ == "__main__":
    unittest.main()
