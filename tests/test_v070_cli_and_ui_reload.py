"""E1 graceful reload CLI subcommand and workbench Ops UI tests."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _load_teamup_cli():
    spec = importlib.util.spec_from_file_location("teamup_cli_v070_reload", ROOT / "scripts" / "teamup_cli.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeWorkbench:
    def __init__(self, pid=1001, port=8766, data_dir=None, session_data_dir=None):
        self.session = {"pid": pid, "port": port, "token": "a" * 64}
        if session_data_dir is not None:
            self.session["dataDir"] = session_data_dir
        self.data_dir = data_dir
        self.calls = []
        self.call_timeouts = []
        self.refresh_flags = []
        self.drain_response = {"ok": True, "state": "draining"}
        self.upgrade_status = {
            "ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
        }
        self.reload_steps = []
        self.reload_error = None
        self.reload_count = 0
        self.on_drain = None
        self.upgrade_status_steps = []

    def call(self, path, *, data=None, query=None, timeout=None, idempotency_key=None,
             _retried_stale=False, allow_session_refresh=True):
        self.calls.append({
            "path": path, "data": data, "pid": self.session.get("pid"), "port": self.session.get("port"),
        })
        self.call_timeouts.append((path, timeout))
        self.refresh_flags.append((path, allow_session_refresh))
        if path == "/api/ops/drain":
            if data and data.get("action") == "start" and callable(self.on_drain):
                self.on_drain(self)
            return dict(self.drain_response)
        if path == "/api/ops/upgrade-status":
            if self.upgrade_status_steps:
                return dict(self.upgrade_status_steps.pop(0))
            return dict(self.upgrade_status)
        return dict(self.drain_response)

    def _reload_session(self):
        self.reload_count += 1
        if self.reload_error is not None:
            raise self.reload_error
        if self.reload_steps:
            step = self.reload_steps.pop(0)
            if isinstance(step, Exception):
                raise step
            if callable(step):
                step = step(self)
            self.session = step


class FlatWorkbench:
    """Mirrors scripts/teamup_cli.py Workbench's real flat attributes (no .session)."""

    def __init__(self, pid=1001, port=8766, data_dir=None):
        self.pid = pid
        self.port = port
        self.token = "a" * 64
        self.data_dir = data_dir
        self.calls = []
        self.call_timeouts = []
        self.refresh_flags = []
        self.drain_response = {"ok": True, "state": "draining"}
        self.upgrade_status = {
            "ok": True, "state": "draining", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
        }
        self.rotation = None
        self.rotated = False

    def call(self, path, *, data=None, query=None, timeout=None, idempotency_key=None,
             _retried_stale=False, allow_session_refresh=True):
        self.calls.append({
            "path": path, "data": data, "pid": self.pid, "port": self.port,
        })
        self.call_timeouts.append((path, timeout))
        self.refresh_flags.append((path, allow_session_refresh))
        if path == "/api/ops/upgrade-status":
            return dict(self.upgrade_status)
        return dict(self.drain_response)

    def _reload_session(self):
        if self.rotation and not self.rotated:
            self.rotated = True
            self.pid = self.rotation["pid"]
            self.port = self.rotation["port"]
            self.token = self.rotation["token"]
            self.data_dir = self.rotation.get("data_dir", self.data_dir)


class TestCliReload(unittest.TestCase):
    def setUp(self):
        self.mod = _load_teamup_cli()

    def parse(self, argv):
        return self.mod.parser().parse_args(argv)

    def assert_cli_error(self, argv, code="invalid_arguments"):
        with self.assertRaises(self.mod.CliError) as ctx:
            self.mod.run(self.parse(argv), FakeWorkbench())
        self.assertEqual(ctx.exception.code, code)

    @staticmethod
    def _write_release_state(directory, payload):
        (Path(directory) / "release-state.json").write_text(json.dumps(payload), encoding="utf-8")

    def _clock_patch(self, clock):
        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds

        return (
            patch.object(self.mod.time, "monotonic", side_effect=fake_monotonic),
            patch.object(self.mod.time, "sleep", side_effect=fake_sleep),
        )

    def test_parser_defaults_and_status(self):
        args = self.parse(["reload"])
        self.assertEqual(args.command, "reload")
        self.assertFalse(args.status)
        self.assertFalse(args.drain_only)
        self.assertFalse(args.cancel)
        self.assertFalse(args.wait)
        self.assertEqual(args.timeout, 1800)
        self.assertEqual(args.reason, "")

        args = self.parse(["reload", "--status", "--timeout", "5", "--reason", "check"])
        self.assertTrue(args.status)
        self.assertEqual(args.timeout, 5)
        self.assertEqual(args.reason, "check")

    def test_status_read_only(self):
        wb = FakeWorkbench()
        result = self.mod.run(self.parse(["reload", "--status"]), wb)
        self.assertEqual(result, wb.upgrade_status)
        self.assertEqual(wb.calls, [{"path": "/api/ops/upgrade-status", "data": None, "pid": 1001, "port": 8766}])

    def test_cancel_drain(self):
        wb = FakeWorkbench()
        result = self.mod.run(self.parse(["reload", "--cancel"]), wb)
        self.assertEqual(result, wb.drain_response)
        self.assertEqual(len(wb.calls), 1)
        self.assertEqual(wb.calls[0]["path"], "/api/ops/drain")
        self.assertEqual(wb.calls[0]["data"], {"action": "cancel"})

    def test_drain_only_truncates_reason_and_passes_timeout(self):
        wb = FakeWorkbench()
        long_reason = "  " + ("r" * 200) + "  "
        result = self.mod.run(
            self.parse(["reload", "--drain-only", "--reason", long_reason, "--timeout", "42"]), wb,
        )
        self.assertEqual(result, wb.drain_response)
        self.assertEqual(len(wb.calls), 1)
        self.assertEqual(wb.calls[0]["path"], "/api/ops/drain")
        self.assertEqual(wb.calls[0]["data"], {
            "action": "start", "reload": False, "reason": "r" * 160, "timeoutSeconds": 42,
        })

    def test_default_reload_without_wait_returns_drain_response_and_passes_timeout(self):
        wb = FakeWorkbench()
        result = self.mod.run(self.parse(["reload", "--reason", "manual", "--timeout", "30"]), wb)
        self.assertEqual(result, wb.drain_response)
        self.assertEqual(wb.reload_count, 0)
        self.assertEqual(wb.calls, [{
            "path": "/api/ops/drain",
            "data": {"action": "start", "reload": True, "reason": "manual", "timeoutSeconds": 30},
            "pid": 1001, "port": 8766,
        }])

    def test_mutually_exclusive_flags(self):
        for argv in (
            ["reload", "--status", "--cancel"],
            ["reload", "--status", "--drain-only"],
            ["reload", "--cancel", "--drain-only"],
            ["reload", "--status", "--cancel", "--drain-only"],
        ):
            with self.subTest(argv=argv):
                self.assert_cli_error(argv)

    def test_wait_conflicts_with_other_reload_actions(self):
        for argv in (
            ["reload", "--wait", "--status"],
            ["reload", "--wait", "--cancel"],
            ["reload", "--wait", "--drain-only"],
        ):
            with self.subTest(argv=argv):
                self.assert_cli_error(argv)

    def test_timeout_range_validation(self):
        for value in ("4", "7201", "not-an-int"):
            with self.subTest(value=value):
                with self.assertRaises(self.mod.CliError) as ctx:
                    args = self.parse(["reload", "--timeout", value])
                    self.mod.run(args, FakeWorkbench())
                self.assertEqual(ctx.exception.code, "invalid_arguments")
        # Boundaries parse cleanly.
        for value in ("5", "7200"):
            args = self.parse(["reload", "--wait", "--timeout", value])
            self.assertEqual(args.timeout, int(value))

    def test_wait_success_tracks_new_pid_and_session_rotation(self):
        wb = FakeWorkbench(pid=1001, port=8766, data_dir="/nonexistent/teamup-data")
        wb.upgrade_status = {
            "ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
            "pid": 2042, "rollbackActive": False, "supervisedAccepted": True,
        }
        old_session = dict(wb.session)
        new_session = {"pid": 2042, "port": 8767, "token": "b" * 64}
        wb.reload_steps = [
            lambda _wb: dict(old_session),
            lambda _wb: dict(new_session),
            lambda _wb: dict(new_session),
            lambda _wb: dict(new_session),
        ]
        clock = [100.0]
        probe_calls = []
        monotonic_patch, sleep_patch = self._clock_patch(clock)

        def fake_probe(pid, port, timeout_sec=1.0, expected_data_dir=None):
            probe_calls.append((pid, port, timeout_sec, expected_data_dir))
            return "recovering" if len(probe_calls) == 1 else "ready"

        with (
            monotonic_patch,
            sleep_patch,
            patch.object(self.mod, "probe_cli_ready", side_effect=fake_probe),
        ):
            result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5", "--reason", "upgrade"]), wb)

        self.assertEqual(result, {
            "ok": True,
            "reloaded": True,
            "oldPid": 1001,
            "pid": 2042,
            "version": "0.7.0",
            "deploymentId": "TEAMUP-V070-LOCAL",
            "upgradeStatus": {
                "ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
                "pid": 2042, "rollbackActive": False, "supervisedAccepted": True,
            },
        })
        self.assertEqual(probe_calls, [
            (2042, 8767, 1.0, "/nonexistent/teamup-data"),
            (2042, 8767, 1.0, "/nonexistent/teamup-data"),
        ])
        self.assertEqual(wb.reload_count, 4)
        self.assertEqual(wb.calls, [
            {"path": "/api/ops/drain",
             "data": {"action": "start", "reload": True, "reason": "upgrade", "timeoutSeconds": 5},
             "pid": 1001, "port": 8766},
            {"path": "/api/ops/upgrade-status", "data": None, "pid": 2042, "port": 8767},
        ])
        self.assertEqual(wb.call_timeouts[0], ("/api/ops/drain", None))
        self.assertEqual(wb.call_timeouts[1][0], "/api/ops/upgrade-status")
        self.assertAlmostEqual(wb.call_timeouts[1][1], 4.5)
        self.assertEqual(wb.refresh_flags, [
            ("/api/ops/drain", True),
            ("/api/ops/upgrade-status", False),
        ])

    def test_wait_probe_uses_session_data_dir_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            wb = FakeWorkbench(pid=1001, port=8766, data_dir=None, session_data_dir=tmp)
            wb.upgrade_status = {
                "ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
                "pid": 2042, "rollbackActive": False, "supervisedAccepted": True,
            }
            new_session = {"pid": 2042, "port": 8767, "token": "b" * 64, "dataDir": tmp}
            wb.reload_steps = [dict(new_session), dict(new_session)]
            with (
                patch.object(self.mod, "probe_cli_ready", return_value="ready") as probe,
            ):
                result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)
            self.assertTrue(result["ok"])
            self.assertTrue(result["reloaded"])
            self.assertEqual(probe.call_args.kwargs["expected_data_dir"], tmp)
            self.assertEqual(probe.call_args.kwargs["timeout_sec"], 1.0)
            self.assertEqual(wb.calls[0]["data"]["timeoutSeconds"], 5)

    def test_wait_success_with_real_flat_workbench_attributes_and_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write_release_state(tmp, {"upgrade": {"state": "idle"}})
            wb = FlatWorkbench(pid=1001, port=8766, data_dir=tmp)
            wb.rotation = {"pid": 3003, "port": 8770, "token": "c" * 64, "data_dir": tmp}
            wb.upgrade_status = {
                "ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
                "pid": 3003, "rollbackActive": False, "supervisedAccepted": True,
            }
            probe_calls = []

            def fake_probe(pid, port, timeout_sec=1.0, expected_data_dir=None):
                probe_calls.append((pid, port, timeout_sec, expected_data_dir))
                return "ready"

            with patch.object(self.mod, "probe_cli_ready", side_effect=fake_probe):
                result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)

            self.assertEqual(result, {
                "ok": True, "reloaded": True, "oldPid": 1001, "pid": 3003,
                "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL", "upgradeStatus": wb.upgrade_status,
            })
            self.assertEqual(probe_calls[0][:2], (3003, 8770))
            self.assertEqual(probe_calls[0][3], tmp)
            self.assertEqual(wb.calls, [
                {"path": "/api/ops/drain",
                 "data": {"action": "start", "reload": True, "reason": "", "timeoutSeconds": 5},
                 "pid": 1001, "port": 8766},
                {"path": "/api/ops/upgrade-status", "data": None, "pid": 3003, "port": 8770},
            ])

    def test_wait_rolled_back_and_rollback_active_return_failure(self):
        old_session = {"pid": 1001, "port": 8766, "token": "a" * 64}
        new_session = {"pid": 2042, "port": 8767, "token": "b" * 64}
        for status in (
            {
                "ok": True, "state": "rolled_back", "version": "0.6.9", "deploymentId": "TEAMUP-V070-LOCAL",
                "pid": 2042, "rollbackActive": True,
                "lastRollback": {"version": "0.6.9", "commitSha": "oldsha", "reason": "health_probe_failed"},
                "reason": "health_probe_failed",
            },
            {
                "ok": True, "state": "idle", "version": "0.6.9", "deploymentId": "TEAMUP-V070-LOCAL",
                "pid": 2042, "rollbackActive": True,
            },
        ):
            with self.subTest(state=status["state"], rollbackActive=status["rollbackActive"]):
                wb = FakeWorkbench(pid=1001, port=8766)
                wb.upgrade_status = status
                wb.reload_steps = [dict(old_session), dict(new_session)]
                with patch.object(self.mod, "probe_cli_ready", return_value="ready"):
                    result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)
                self.assertEqual(result, {
                    "ok": False,
                    "reloaded": False,
                    "rolledBack": True,
                    "code": "reload_rolled_back",
                    "oldPid": 1001,
                    "pid": 2042,
                    "version": "0.6.9",
                    "deploymentId": "TEAMUP-V070-LOCAL",
                    "upgradeStatus": status,
                })
                self.assertFalse(result["ok"])
                self.assertFalse(result["reloaded"])

    def test_wait_fast_fails_on_updated_failed_release_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write_release_state(tmp, {"upgrade": {"state": "failed", "reason": "historical_failure"}})
            wb = FakeWorkbench(pid=1001, port=8766, data_dir=tmp)
            wb.upgrade_status = {
                "ok": True, "state": "draining", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
            }

            def mark_failed(_wb):
                self._write_release_state(tmp, {"upgrade": {"state": "failed", "reason": "candidate_start_failed"}})

            wb.on_drain = mark_failed
            clock = [0.0]
            monotonic_patch, sleep_patch = self._clock_patch(clock)
            with (
                monotonic_patch,
                sleep_patch,
                patch.object(self.mod, "probe_cli_ready") as probe,
            ):
                result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)

            self.assertEqual(result, {
                "ok": False, "reloaded": False, "code": "reload_failed",
                "reason": "candidate_start_failed", "oldPid": 1001,
            })
            self.assertLess(clock[0], 5.0)
            probe.assert_not_called()
            self.assertEqual([call["path"] for call in wb.calls], ["/api/ops/drain"])

    def test_wait_ignores_preexisting_failed_release_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write_release_state(tmp, {"upgrade": {"state": "failed", "reason": "historical_failure"}})
            wb = FakeWorkbench(pid=1001, port=8766, data_dir=tmp)
            wb.upgrade_status = {
                "ok": True, "state": "draining", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
            }
            clock = [10.0]
            monotonic_patch, sleep_patch = self._clock_patch(clock)
            with (
                monotonic_patch,
                sleep_patch,
                patch.object(self.mod, "probe_cli_ready") as probe,
            ):
                result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)

            self.assertEqual(result, {"ok": False, "code": "reload_wait_timeout", "oldPid": 1001})
            probe.assert_not_called()
            self.assertTrue(any(call["path"] == "/api/ops/upgrade-status" for call in wb.calls))

    def test_wait_fast_fails_when_old_daemon_reports_cancel_or_failed(self):
        for status, expected in (
            (
                {"ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL"},
                {"ok": False, "reloaded": False, "code": "reload_cancelled", "oldPid": 1001},
            ),
            (
                {"ok": True, "state": "failed", "reason": "rollback_snapshot_unavailable",
                 "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL"},
                {"ok": False, "reloaded": False, "code": "reload_failed",
                 "reason": "rollback_snapshot_unavailable", "oldPid": 1001},
            ),
        ):
            with self.subTest(state=status["state"]):
                wb = FakeWorkbench(pid=1001, port=8766)
                wb.upgrade_status = dict(status)
                clock = [0.0]
                monotonic_patch, sleep_patch = self._clock_patch(clock)
                with (
                    monotonic_patch,
                    sleep_patch,
                    patch.object(self.mod, "probe_cli_ready") as probe,
                ):
                    result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)
                self.assertEqual(result, expected)
                self.assertLess(clock[0], 5.0)
                probe.assert_not_called()
                self.assertEqual(
                    [call["path"] for call in wb.calls],
                    ["/api/ops/drain", "/api/ops/upgrade-status"],
                )

    def test_wait_timeout_returns_reload_wait_timeout(self):
        wb = FakeWorkbench(pid=1001, port=8766)
        wb.upgrade_status = {
            "ok": True, "state": "draining", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
        }
        clock = [50.0]
        monotonic_patch, sleep_patch = self._clock_patch(clock)
        with (
            monotonic_patch,
            sleep_patch,
            patch.object(self.mod, "probe_cli_ready") as probe,
        ):
            result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)

        self.assertEqual(result, {"ok": False, "code": "reload_wait_timeout", "oldPid": 1001})
        probe.assert_not_called()
        self.assertGreater(wb.reload_count, 0)
        paths = [call["path"] for call in wb.calls]
        self.assertEqual(paths[0], "/api/ops/drain")
        self.assertTrue(paths[1:])
        self.assertTrue(all(path == "/api/ops/upgrade-status" for path in paths[1:]))
        self.assertGreaterEqual(clock[0], 55.0)
        self.assertLess(clock[0], 55.5)

    def test_wait_retries_transient_session_read_error_then_times_out(self):
        wb = FakeWorkbench(pid=1001, port=8766)
        wb.upgrade_status = {
            "ok": True, "state": "draining", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
        }
        wb.reload_error = self.mod.CliError("cli_session_unavailable")
        clock = [10.0]
        monotonic_patch, sleep_patch = self._clock_patch(clock)
        with (
            monotonic_patch,
            sleep_patch,
            patch.object(self.mod, "probe_cli_ready") as probe,
        ):
            result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)

        self.assertEqual(result, {"ok": False, "code": "reload_wait_timeout", "oldPid": 1001})
        probe.assert_not_called()
        self.assertGreater(wb.reload_count, 0)

    def test_wait_fast_fails_when_candidate_dies_after_new_pid_and_rollback_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._write_release_state(tmp, {"upgrade": {"state": "idle"}})
            old_session = {"pid": 1001, "port": 8766, "token": "a" * 64, "dataDir": tmp}
            new_session = {"pid": 2042, "port": 8767, "token": "b" * 64, "dataDir": tmp}
            wb = FakeWorkbench(pid=1001, port=8766, data_dir=tmp, session_data_dir=tmp)
            wb.upgrade_status = {
                "ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
                "pid": 2042, "rollbackActive": False,
            }

            def publish_and_die(_wb):
                self._write_release_state(
                    tmp, {"upgrade": {"state": "failed", "reason": "rollback_failed"}},
                )
                return dict(new_session)

            wb.reload_steps = [dict(old_session), publish_and_die]
            clock = [0.0]
            monotonic_patch, sleep_patch = self._clock_patch(clock)
            probe_calls = []

            def fake_probe(pid, port, timeout_sec=1.0, expected_data_dir=None):
                probe_calls.append((pid, port, timeout_sec, expected_data_dir))
                return "not_ready"

            with (
                monotonic_patch,
                sleep_patch,
                patch.object(self.mod, "probe_cli_ready", side_effect=fake_probe),
            ):
                result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)

            self.assertEqual(result, {
                "ok": False, "reloaded": False, "code": "reload_failed",
                "reason": "rollback_failed", "oldPid": 1001,
            })
            self.assertEqual(probe_calls[0][:2], (2042, 8767))
            self.assertLess(clock[0], 2.0)
            self.assertEqual([call["path"] for call in wb.calls], ["/api/ops/drain"])

    def test_wait_pinned_status_rejects_session_drift_and_failed_state(self):
        new_session = {"pid": 2042, "port": 8767, "token": "b" * 64}
        # Session switches after the ready handshake before the pinned status GET returns.
        wb = FakeWorkbench(pid=1001, port=8766)
        wb.upgrade_status = {
            "ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
            "pid": 2042, "rollbackActive": False,
        }
        wb.reload_steps = [dict(new_session)]
        drift_session = {"pid": 3003, "port": 8770, "token": "c" * 64}
        drift_mutated = []

        def drifting_probe(pid, port, timeout_sec=1.0, expected_data_dir=None):
            if not drift_mutated:
                drift_mutated.append(True)
                wb.session = dict(drift_session)
            return "ready"

        clock = [0.0]
        monotonic_patch, sleep_patch = self._clock_patch(clock)
        with (
            monotonic_patch,
            sleep_patch,
            patch.object(self.mod, "probe_cli_ready", side_effect=drifting_probe),
        ):
            drift_result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)
        self.assertEqual(drift_result, {
            "ok": False, "code": "reload_wait_timeout", "oldPid": 1001,
        })
        self.assertTrue(drift_mutated)
        status_flags = [flag for path, flag in wb.refresh_flags if path == "/api/ops/upgrade-status"]
        self.assertTrue(status_flags)
        self.assertTrue(all(flag is False for flag in status_flags))

        # Status PID that does not match the handshake-verified PID never succeeds.
        wb = FakeWorkbench(pid=1001, port=8766)
        wb.upgrade_status = {
            "ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
            "pid": 9999, "rollbackActive": False,
        }
        wb.reload_steps = [dict(new_session)]
        clock = [0.0]
        monotonic_patch, sleep_patch = self._clock_patch(clock)
        with (
            monotonic_patch,
            sleep_patch,
            patch.object(self.mod, "probe_cli_ready", return_value="ready"),
        ):
            mismatch_result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)
        self.assertEqual(mismatch_result, {
            "ok": False, "code": "reload_wait_timeout", "oldPid": 1001,
        })

        # An explicit failed terminal state is reported as failure, never success.
        wb = FakeWorkbench(pid=1001, port=8766)
        wb.upgrade_status = {
            "ok": True, "state": "failed", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
            "pid": 2042, "rollbackActive": False, "reason": "candidate_crashed",
        }
        wb.reload_steps = [dict(new_session)]
        clock = [0.0]
        monotonic_patch, sleep_patch = self._clock_patch(clock)
        with (
            monotonic_patch,
            sleep_patch,
            patch.object(self.mod, "probe_cli_ready", return_value="ready"),
        ):
            failed_result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)
        self.assertEqual(failed_result, {
            "ok": False, "reloaded": False, "code": "reload_failed",
            "reason": "candidate_crashed", "oldPid": 1001,
        })

    def test_wait_idle_with_supervised_accepted_false_is_not_success(self):
        new_session = {"pid": 2042, "port": 8767, "token": "b" * 64}
        wb = FakeWorkbench(pid=1001, port=8766)
        wb.upgrade_status = {
            "ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
            "pid": 2042, "rollbackActive": False, "supervisedAccepted": False,
        }
        wb.reload_steps = [dict(new_session)]
        clock = [0.0]
        monotonic_patch, sleep_patch = self._clock_patch(clock)
        with (
            monotonic_patch,
            sleep_patch,
            patch.object(self.mod, "probe_cli_ready", return_value="ready"),
        ):
            result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)
        self.assertEqual(result, {"ok": False, "code": "reload_wait_timeout", "oldPid": 1001})
        status_calls = [call for call in wb.calls if call["path"] == "/api/ops/upgrade-status"]
        self.assertGreaterEqual(len(status_calls), 2)
        self.assertGreaterEqual(clock[0], 5.0)

    def test_wait_idle_requires_strict_supervised_accepted_flag(self):
        new_session = {"pid": 2042, "port": 8767, "token": "b" * 64}
        cases = (
            ("missing", {}),
            ("none", {"supervisedAccepted": None}),
            ("int_one", {"supervisedAccepted": 1}),
            ("string_true", {"supervisedAccepted": "true"}),
        )
        for label, extra in cases:
            with self.subTest(label=label):
                wb = FakeWorkbench(pid=1001, port=8766)
                wb.upgrade_status = {
                    "ok": True, "state": "idle", "version": "0.7.0",
                    "deploymentId": "TEAMUP-V070-LOCAL", "pid": 2042,
                    "rollbackActive": False, **extra,
                }
                wb.reload_steps = [dict(new_session)]
                clock = [0.0]
                monotonic_patch, sleep_patch = self._clock_patch(clock)
                with (
                    monotonic_patch,
                    sleep_patch,
                    patch.object(self.mod, "probe_cli_ready", return_value="ready"),
                ):
                    result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)
                self.assertEqual(result, {"ok": False, "code": "reload_wait_timeout", "oldPid": 1001})
                self.assertGreaterEqual(clock[0], 5.0)

    def test_wait_pending_rollback_stays_reloading_until_rolled_back_terminal(self):
        new_session = {"pid": 2042, "port": 8767, "token": "b" * 64}
        pending_status = {
            "ok": True, "state": "reloading", "version": "0.7.0",
            "deploymentId": "TEAMUP-V070-LOCAL", "pid": 2042, "rollbackActive": True,
            "supervisedAccepted": False,
            "pendingRollback": {"version": "0.6.9", "commitSha": "oldsha", "reason": "boot_timeout"},
        }
        candidate_status = {
            "ok": True, "state": "reloading", "version": "0.7.0",
            "deploymentId": "TEAMUP-V070-LOCAL", "pid": 2042, "rollbackActive": False,
            "supervisedAccepted": False,
        }
        rolled_back_status = {
            "ok": True, "state": "rolled_back", "version": "0.6.9",
            "deploymentId": "TEAMUP-V070-LOCAL", "pid": 2042, "rollbackActive": True,
            "supervisedAccepted": True,
            "lastRollback": {"version": "0.6.9", "commitSha": "oldsha", "reason": "boot_timeout"},
            "reason": "boot_timeout",
        }
        wb = FakeWorkbench(pid=1001, port=8766)
        wb.upgrade_status_steps = [
            dict(pending_status), dict(candidate_status), dict(rolled_back_status),
        ]
        wb.reload_steps = [dict(new_session)]
        clock = [0.0]
        monotonic_patch, sleep_patch = self._clock_patch(clock)
        with (
            monotonic_patch,
            sleep_patch,
            patch.object(self.mod, "probe_cli_ready", return_value="ready"),
        ):
            result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)
        self.assertEqual(result, {
            "ok": False,
            "reloaded": False,
            "rolledBack": True,
            "code": "reload_rolled_back",
            "oldPid": 1001,
            "pid": 2042,
            "version": "0.6.9",
            "deploymentId": "TEAMUP-V070-LOCAL",
            "upgradeStatus": rolled_back_status,
        })
        status_calls = [call for call in wb.calls if call["path"] == "/api/ops/upgrade-status"]
        self.assertEqual(len(status_calls), 3)
        self.assertLess(clock[0], 5.0)


class TestWorkbenchOpsReloadUi(unittest.TestCase):
    def test_render_ops_card_upgrade_status_and_buttons(self):
        node_script = textwrap.dedent(r"""
            const fs = require("fs");
            const vm = require("vm");
            const assert = require("assert");
            const workbench = fs.readFileSync(process.argv[1], "utf8");
            function sourceBetween(start, end) {
              const from = workbench.indexOf(start);
              assert.ok(from >= 0, "missing source start: " + start);
              const to = workbench.indexOf(end, from);
              assert.ok(to > from, "missing source end: " + end);
              return workbench.slice(from, to);
            }
            const renderSrc = sourceBetween("  function renderOpsCard(card) {", "  let latestRewireStatus = null;");
            const testSource = `
              function makeEl(tag, text, className) {
                const el = {
                  tag,
                  textContent: text == null ? "" : String(text),
                  className: className || "",
                  children: [],
                  listeners: {},
                  disabled: false,
                  type: "",
                  append(...kids) {
                    for (const kid of kids) {
                      if (kid != null) el.children.push(kid);
                    }
                  },
                  replaceChildren(...kids) {
                    el.children = kids.filter((kid) => kid != null);
                  },
                  addEventListener(type, fn) {
                    (el.listeners[type] || (el.listeners[type] = [])).push(fn);
                  },
                  click() {
                    const fns = el.listeners.click || [];
                    return Promise.all(fns.map((fn) => fn({ target: el })));
                  },
                };
                return el;
              }
              const node = (tag, text, className) => makeEl(tag, text, className);
              let opsStatusCard = makeEl("div", "", "ops-status-card");
              let opsRebindRequestBtn = null;
              let sidebarOpsPill = null;
              const opsOverallLabels = {};
              const opsHostLabels = {};
              const cliRepinSending = new Map();
              let hostsCatalog = null;
              let reloadingHostsCatalog = false;
              let activeView = "quota";
              let activeDrawer = "ops";
              const opsDrawer = { hidden: false };
              let latestOpsCard = null;
              let latestUpgradeStatus = null;
              const apiCalls = [];
              const toastCalls = [];
              let opsLoadCalls = 0;
              let apiHandler = async () => ({ ok: true, status: 200, data: { ok: true } });
              async function apiJson(url, options = {}) {
                apiCalls.push({ url, options });
                return apiHandler(url, options);
              }
              function showToast(text, tone) { toastCalls.push({ text, tone }); }
              async function loadOpsStatus() { opsLoadCalls += 1; }
              function syncReviewRunButtonState() {}
              function syncOpsRebindZcodeOption() {}
              function activeDisplayRoles() { return []; }
              function svgIcon() { return makeEl("svg"); }
              function cliHealthLine() { return ""; }
              function requestCliRepin() {}
              async function loadHostsCatalog() { return null; }
              async function loadHostModes() {}
              async function loadModelsCatalog() {}
              function renderQuotaDashboard() {}
              function renderActiveWorkspace() {}

              let fakeNow = 100000;
              Date.now = () => fakeNow;
              let nextTimerId = 1;
              const timers = new Map();
              const window = {
                setTimeout(fn, ms) {
                  const id = nextTimerId++;
                  timers.set(id, { fn, at: fakeNow + Number(ms || 0) });
                  return id;
                },
                clearTimeout(id) { timers.delete(id); },
              };
              async function runNextTimer() {
                const entries = [...timers.entries()].sort((a, b) => a[1].at - b[1].at);
                if (!entries.length) return false;
                const [id, entry] = entries[0];
                timers.delete(id);
                fakeNow = Math.max(fakeNow, entry.at);
                entry.fn();
                for (let i = 0; i < 16; i += 1) await Promise.resolve();
                return true;
              }

              ${renderSrc}

              function walk(el, out = []) {
                if (!el || typeof el !== "object") return out;
                out.push(el);
                for (const child of el.children || []) walk(child, out);
                return out;
              }
              function upgradeItem() {
                const all = walk(opsStatusCard);
                return all.find((el) => el.className === "ops-lock-item"
                  && walk(el).some((child) => child.tag === "strong" && child.textContent === "版本升级状态"));
              }
              function upgradeStatusText() {
                const item = upgradeItem();
                if (!item) return null;
                const status = walk(item).find((el) => el.tag === "span" && el.className === "ops-host-reason");
                return status ? status.textContent : null;
              }
              function upgradeButton() {
                const item = upgradeItem();
                if (!item) return null;
                return walk(item).find((el) => el.tag === "button") || null;
              }
              function cardText() {
                return walk(opsStatusCard).map((el) => el.textContent || "").join(" | ");
              }
              function serverUpgradeStatus(overrides = {}) {
                return {
                  ok: true,
                  state: "idle",
                  version: "0.7.0",
                  deploymentId: "TEAMUP-V070-LOCAL",
                  pid: 4242,
                  rollbackActive: false,
                  active: { workers: 0, reviews: 0, turboMerges: 0, kimiRenewal: 0, total: 0 },
                  drain: { reason: "", startedAt: null, reload: false },
                  lastGood: { version: "0.7.0", commitSha: "abc123", snapshotDir: "snap", snapshotReady: true },
                  lastRollback: null,
                  reason: "",
                  pathSync: {},
                  ...overrides,
                };
              }
              function resetOps() {
                timers.clear();
                latestOpsCard = null;
                latestUpgradeStatus = null;
                activeDrawer = "ops";
                opsDrawer.hidden = false;
                opsStatusCard.replaceChildren();
                apiCalls.length = 0;
                toastCalls.length = 0;
                opsLoadCalls = 0;
                apiHandler = async () => ({ ok: true, status: 200, unavailable: false, networkError: false, data: { ok: true } });
              }
              function renderUpgrade(us, capabilities = { gracefulReload: { wired: true } }, extra = {}) {
                resetOps();
                const card = {
                  overallStatus: "healthy",
                  servicesOk: true,
                  deploymentId: "TEAMUP-V070-LOCAL",
                  hosts: {},
                  capabilities,
                  upgradeStatus: us,
                  ...extra,
                };
                latestOpsCard = card;
                latestUpgradeStatus = us;
                renderOpsCard(card);
              }

              (async () => {
                renderUpgrade(serverUpgradeStatus({ state: "idle", version: "0.7.0", lastGood: { snapshotReady: true } }));
                assert.strictEqual(upgradeStatusText(), "运行正常（v0.7.0） · 回滚快照就绪");
                assert.strictEqual(upgradeButton() && upgradeButton().textContent, "优雅换版重启");
                renderUpgrade(serverUpgradeStatus({ state: "idle", version: "0.7.0", lastGood: { snapshotReady: false } }));
                assert.strictEqual(upgradeStatusText(), "运行正常（v0.7.0）");
                renderUpgrade(serverUpgradeStatus({ state: "draining", active: { total: 3 } }));
                assert.strictEqual(upgradeStatusText(), "排空中（等待 3 项在跑任务落盘）");
                assert.strictEqual(upgradeButton() && upgradeButton().textContent, "取消排空");
                renderUpgrade(serverUpgradeStatus({ state: "reloading" }));
                assert.strictEqual(upgradeStatusText(), "正在原地换版重启…");
                assert.strictEqual(upgradeButton(), null);
                renderUpgrade(serverUpgradeStatus({
                  state: "rolled_back",
                  version: "0.7.0",
                  lastRollback: { version: "0.6.9", commitSha: "oldsha", reason: "health_probe_failed" },
                  reason: "health_probe_failed",
                }));
                assert.strictEqual(upgradeStatusText(), "已自动回滚至稳定版 0.6.9（health_probe_failed）");
                assert.strictEqual(upgradeButton() && upgradeButton().textContent, "优雅换版重启");
                renderUpgrade(serverUpgradeStatus({
                  state: "rolled_back",
                  lastRollback: { version: "0.6.9" },
                  rolledBackToVersion: "0.6.7",
                  lastGood: { version: "0.6.6", snapshotReady: true },
                  reason: "",
                }));
                assert.strictEqual(upgradeStatusText(), "已自动回滚至稳定版 0.6.9");
                renderUpgrade(serverUpgradeStatus({
                  state: "rolled_back",
                  lastRollback: null,
                  rolledBackToVersion: "0.6.8",
                  lastGood: { version: "0.6.10" },
                  reason: "",
                }));
                assert.strictEqual(upgradeStatusText(), "已自动回滚至稳定版 0.6.8");
                renderUpgrade(serverUpgradeStatus({ state: "failed", reason: "new_version_crash" }));
                assert.strictEqual(upgradeStatusText(), "换版失败：new_version_crash");
                assert.strictEqual(upgradeButton() && upgradeButton().textContent, "优雅换版重启");
                renderUpgrade(serverUpgradeStatus({ state: "failed", reason: "" }));
                assert.strictEqual(upgradeStatusText(), "换版失败：请检查日志");
                for (const us of [
                  serverUpgradeStatus({ state: "idle" }),
                  serverUpgradeStatus({ state: "draining", active: { total: 1 } }),
                ]) {
                  renderUpgrade(us, { gracefulReload: { wired: false } });
                  assert.strictEqual(upgradeButton(), null);
                }
                renderUpgrade(serverUpgradeStatus({ state: "idle" }), {});
                assert.strictEqual(upgradeButton(), null);

                // Click success merges POST /api/ops/drain payload immediately and schedules bounded polling.
                renderUpgrade(serverUpgradeStatus({ state: "idle" }));
                const drainingPayload = serverUpgradeStatus({
                  state: "draining",
                  active: { workers: 2, reviews: 0, turboMerges: 0, kimiRenewal: 0, total: 2 },
                  drain: { reason: "workbench_ops", startedAt: "2026-12-18T00:00:00Z", reload: true },
                });
                apiHandler = async (url) => {
                  if (url === "/api/ops/drain") return { ok: true, status: 200, data: drainingPayload };
                  return { ok: true, status: 200, data: { ok: true } };
                };
                await upgradeButton().click();
                assert.strictEqual(apiCalls.length, 1);
                assert.strictEqual(apiCalls[0].url, "/api/ops/drain");
                assert.strictEqual(apiCalls[0].options.method, "POST");
                assert.strictEqual(JSON.stringify(apiCalls[0].options.body),
                  JSON.stringify({ action: "start", reload: true, reason: "workbench_ops" }));
                assert.strictEqual(upgradeStatusText(), "排空中（等待 2 项在跑任务落盘）");
                assert.strictEqual(latestUpgradeStatus.state, "draining");
                assert.strictEqual(latestOpsCard.upgradeStatus.state, "draining");
                assert.strictEqual(toastCalls.length, 1);
                assert.strictEqual(toastCalls[0].tone, "ok");
                assert.strictEqual(opsLoadCalls, 1);
                assert.strictEqual(timers.size, 1);
                assert.strictEqual([...timers.values()][0].at - fakeNow, 1500);

                renderUpgrade(serverUpgradeStatus({ state: "draining", active: { total: 1 }, drain: { reload: false } }));
                const idlePayload = serverUpgradeStatus({ state: "idle", lastGood: { snapshotReady: true } });
                apiHandler = async () => ({ ok: true, status: 200, data: idlePayload });
                await upgradeButton().click();
                assert.strictEqual(JSON.stringify(apiCalls[0].options.body), JSON.stringify({ action: "cancel" }));
                assert.strictEqual(upgradeStatusText(), "运行正常（v0.7.0） · 回滚快照就绪");
                assert.strictEqual(toastCalls[0].text, "已取消排空，恢复认领新任务");
                assert.strictEqual(opsLoadCalls, 1);
                assert.strictEqual(timers.size, 0);

                // Click error reads data.code; 409 refreshes ops status automatically.
                renderUpgrade(serverUpgradeStatus({ state: "idle" }));
                apiHandler = async () => ({
                  ok: false, status: 409, unavailable: false, networkError: false,
                  data: { ok: false, code: "reload_already_in_progress" },
                });
                await upgradeButton().click();
                assert.strictEqual(toastCalls.length, 1);
                assert.strictEqual(toastCalls[0].tone, "warn");
                assert.strictEqual(toastCalls[0].text, "reload_already_in_progress");
                assert.strictEqual(opsLoadCalls, 1);
                assert.strictEqual(upgradeButton().disabled, false);

                renderUpgrade(serverUpgradeStatus({ state: "failed", reason: "crash" }));
                apiHandler = async () => ({
                  ok: false, status: 500, unavailable: false, networkError: false,
                  data: { ok: false, error: "busy" },
                });
                await upgradeButton().click();
                assert.strictEqual(toastCalls[0].text, "busy");
                assert.strictEqual(opsLoadCalls, 0);
                assert.strictEqual(upgradeButton().disabled, false);
                renderUpgrade(serverUpgradeStatus({ state: "idle" }));
                apiHandler = async () => ({
                  ok: false, status: 500, unavailable: false, networkError: false, data: { ok: false },
                });
                await upgradeButton().click();
                assert.strictEqual(toastCalls[0].text, "操作失败");
                assert.strictEqual(opsLoadCalls, 0);

                // Restart transient networkError keeps reloading copy and recovers via loadOpsStatus.
                renderUpgrade(serverUpgradeStatus({ state: "idle" }));
                const drainPayload = serverUpgradeStatus({
                  state: "draining",
                  active: { workers: 1, reviews: 0, turboMerges: 0, kimiRenewal: 0, total: 1 },
                  drain: { reason: "workbench_ops", startedAt: "2026-12-18T00:00:00Z", reload: true },
                });
                apiHandler = async (url) => {
                  if (url === "/api/ops/drain") return { ok: true, status: 200, data: drainPayload };
                  return { ok: true, status: 200, data: { ok: true } };
                };
                await upgradeButton().click();
                assert.strictEqual(opsLoadCalls, 1);
                assert.strictEqual(upgradeStatusText(), "排空中（等待 1 项在跑任务落盘）");
                assert.strictEqual(timers.size, 1);
                const pollCalls = [];
                let pollStep = 0;
                apiHandler = async (url) => {
                  pollCalls.push(url);
                  pollStep += 1;
                  if (pollStep === 1) {
                    return { ok: false, status: 0, unavailable: true, networkError: true, data: null };
                  }
                  return {
                    ok: true, status: 200, unavailable: false, networkError: false,
                    data: serverUpgradeStatus({ state: "idle" }),
                  };
                };
                assert.strictEqual(await runNextTimer(), true);
                assert.deepStrictEqual(pollCalls, ["/api/ops/upgrade-status"]);
                assert.strictEqual(upgradeStatusText(), "正在原地换版重启…");
                assert.ok(!cardText().includes("离线"));
                assert.ok(!cardText().includes("未连接"));
                assert.strictEqual(opsLoadCalls, 1);
                assert.strictEqual(timers.size, 1);
                assert.strictEqual(await runNextTimer(), true);
                assert.deepStrictEqual(pollCalls, ["/api/ops/upgrade-status", "/api/ops/upgrade-status"]);
                assert.strictEqual(upgradeStatusText(), "运行正常（v0.7.0） · 回滚快照就绪");
                assert.strictEqual(opsLoadCalls, 2);
                assert.strictEqual(timers.size, 0);

                // Leaving Ops view stops polling on next tick; 120s cap also stops polling.
                renderUpgrade(serverUpgradeStatus({ state: "reloading" }));
                assert.strictEqual(timers.size, 1);
                activeDrawer = "review";
                apiHandler = async () => { throw new Error("poll should not run after leaving ops view"); };
                assert.strictEqual(await runNextTimer(), true);
                assert.strictEqual(timers.size, 0);
                assert.strictEqual(apiCalls.length, 0);
                activeDrawer = "ops";
                renderUpgrade(serverUpgradeStatus({ state: "reloading" }));
                fakeNow += 120001;
                assert.strictEqual(await runNextTimer(), true);
                assert.strictEqual(timers.size, 0);
                assert.strictEqual(apiCalls.length, 0);
              })().then(
                () => console.log("WORKBENCH_RELOAD_UI_OK"),
                (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); },
              );
            `;
            const ctx = vm.createContext({ console, assert });
            const result = vm.runInContext(testSource, ctx, { filename: "workbench-reload-ui-vm.js" });
            Promise.resolve(result).then(
              () => console.log("WORKBENCH_RELOAD_UI_DONE"),
              (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); },
            );
        """)
        proc = subprocess.run(
            ["node", "-e", node_script, str(ROOT / "window" / "kimi_vendor" / "workbench.js")],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("WORKBENCH_RELOAD_UI_OK", proc.stdout)

    def test_ops_upgrade_poll_recovers_after_close_reopen_during_inflight_request(self):
        node_script = textwrap.dedent(r"""
            const fs = require("fs");
            const vm = require("vm");
            const assert = require("assert");
            const workbench = fs.readFileSync(process.argv[1], "utf8");
            const from = workbench.indexOf("  const OPS_UPGRADE_POLL_INTERVAL_MS = 1500;");
            assert.ok(from >= 0, "missing upgrade poll section");
            const to = workbench.indexOf("  let latestRewireStatus = null;", from);
            assert.ok(to > from, "missing upgrade poll section end");
            const pollSrc = workbench.slice(from, to);
            const testSource = `
              let opsStatusCard = {};
              const opsDrawer = { hidden: false };
              let activeDrawer = "ops";
              let latestOpsCard = null;
              let latestUpgradeStatus = null;
              let opsLoadCalls = 0;
              let renderCalls = 0;
              function renderOpsCard(card) {
                latestOpsCard = card;
                renderCalls += 1;
              }
              async function loadOpsStatus() { opsLoadCalls += 1; }
              let fakeNow = 100000;
              Date.now = () => fakeNow;
              let nextTimerId = 1;
              const timers = new Map();
              const window = {
                setTimeout(fn, ms) {
                  const id = nextTimerId++;
                  timers.set(id, { fn, at: fakeNow + Number(ms || 0) });
                  return id;
                },
                clearTimeout(id) { timers.delete(id); },
              };
              const apiCalls = [];
              let apiHandler = async () => ({ ok: true, status: 200, data: { ok: true } });
              async function apiJson(url, options = {}) {
                apiCalls.push({ url, options });
                return apiHandler(url, options);
              }
              async function flush() {
                for (let i = 0; i < 64; i += 1) await Promise.resolve();
              }
              async function runNextTimer() {
                const entries = [...timers.entries()].sort((a, b) => a[1].at - b[1].at);
                if (!entries.length) return false;
                const [id, entry] = entries[0];
                timers.delete(id);
                fakeNow = Math.max(fakeNow, entry.at);
                entry.fn();
                await flush();
                return true;
              }
              function status(overrides = {}) {
                return {
                  ok: true, state: "reloading", version: "0.7.0",
                  deploymentId: "TEAMUP-V070-LOCAL", pid: 4242, rollbackActive: false,
                  ...overrides,
                };
              }
              ${pollSrc}

              (async () => {
                // Scenario A: reopen schedules the new generation while the old fetch is still pending.
                let pendingFirst = null;
                let firstCall = 0;
                apiHandler = async () => {
                  firstCall += 1;
                  if (firstCall === 1) {
                    return new Promise((resolve) => { pendingFirst = resolve; });
                  }
                  return { ok: true, status: 200, data: status({ state: "idle" }) };
                };
                latestUpgradeStatus = status({ state: "reloading" });
                latestOpsCard = { overallStatus: "healthy", hosts: {}, upgradeStatus: latestUpgradeStatus };
                activeDrawer = "ops";
                opsDrawer.hidden = false;
                scheduleOpsUpgradePoll();
                assert.strictEqual(timers.size, 1, "initial poll should be scheduled");
                assert.strictEqual(await runNextTimer(), true);
                assert.strictEqual(apiCalls.length, 1);
                assert.ok(pendingFirst, "first status request should be pending");
                activeDrawer = "review";
                stopOpsUpgradePoll();
                activeDrawer = "ops";
                scheduleOpsUpgradePoll();
                assert.strictEqual(timers.size, 1, "new generation must schedule while old request is in flight");
                assert.strictEqual(await runNextTimer(), true);
                assert.strictEqual(apiCalls.length, 2);
                assert.strictEqual(opsLoadCalls, 1);
                assert.strictEqual(latestUpgradeStatus.state, "idle");
                assert.strictEqual(timers.size, 0, "terminal idle must stop polling");
                pendingFirst({ ok: true, status: 200, data: status({ state: "reloading" }) });
                await flush();
                assert.strictEqual(latestUpgradeStatus.state, "idle");
                assert.strictEqual(timers.size, 0, "stale response must not restart polling");

                // Scenario B: reopen does not reschedule; the stale request's finally must resume the newest generation.
                timers.clear();
                apiCalls.length = 0;
                opsLoadCalls = 0;
                renderCalls = 0;
                opsUpgradePollTimer = null;
                opsUpgradePollStartedAt = 0;
                opsUpgradePollGeneration = 1;
                opsUpgradePollInFlightGen = 0;
                latestUpgradeStatus = status({ state: "reloading" });
                latestOpsCard = { overallStatus: "healthy", hosts: {}, upgradeStatus: latestUpgradeStatus };
                activeDrawer = "ops";
                opsDrawer.hidden = false;
                let pendingSecond = null;
                let secondCall = 0;
                apiHandler = async () => {
                  secondCall += 1;
                  if (secondCall === 1) {
                    return new Promise((resolve) => { pendingSecond = resolve; });
                  }
                  return {
                    ok: true, status: 200,
                    data: status({ state: "rolled_back", rollbackActive: true, reason: "health_probe_failed" }),
                  };
                };
                scheduleOpsUpgradePoll();
                assert.strictEqual(timers.size, 1);
                assert.strictEqual(await runNextTimer(), true);
                assert.strictEqual(apiCalls.length, 1);
                assert.ok(pendingSecond);
                activeDrawer = "review";
                stopOpsUpgradePoll();
                activeDrawer = "ops";
                assert.strictEqual(timers.size, 0);
                pendingSecond({ ok: true, status: 200, data: status({ state: "reloading" }) });
                await flush();
                assert.strictEqual(timers.size, 1, "stale request completion must reschedule the newest generation");
                assert.strictEqual(await runNextTimer(), true);
                assert.strictEqual(apiCalls.length, 2);
                assert.strictEqual(opsLoadCalls, 1);
                assert.strictEqual(timers.size, 0);
                assert.strictEqual(latestUpgradeStatus.state, "rolled_back");
                console.log("WORKBENCH_POLL_GEN_OK");
              })().then(
                () => console.log("WORKBENCH_POLL_GEN_DONE"),
                (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); },
              );
            `;
            const ctx = vm.createContext({ console, assert });
            const result = vm.runInContext(testSource, ctx, { filename: "workbench-poll-generation-vm.js" });
            Promise.resolve(result).then(
              () => console.log("WORKBENCH_POLL_GEN_VM_DONE"),
              (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); },
            );
        """)
        proc = subprocess.run(
            ["node", "-e", node_script, str(ROOT / "window" / "kimi_vendor" / "workbench.js")],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("WORKBENCH_POLL_GEN_OK", proc.stdout)

    def test_sync_server_epoch_refreshes_ops_status_after_restart(self):
        node_script = textwrap.dedent(r"""
            const fs = require("fs");
            const vm = require("vm");
            const assert = require("assert");
            const workbench = fs.readFileSync(process.argv[1], "utf8");
            const from = workbench.indexOf("  function syncServerEpoch(nextEpoch) {");
            assert.ok(from >= 0, "missing syncServerEpoch");
            const to = workbench.indexOf("  async function loadTaskConclusions(task) {", from);
            assert.ok(to > from, "missing loadTaskConclusions");
            const syncSrc = workbench.slice(from, to);
            const testSource = `
              let lastServerEpoch = "";
              let lastEventSeq = 7;
              const seenPostEventIds = new Set(["x"]);
              let activeDrawer = "review";
              let latestOpsCard = null;
              let opsLoadCalls = 0;
              function findActiveTask() { return null; }
              async function loadOpsStatus() { opsLoadCalls += 1; }
              async function loadTaskMessages() {}
              ${syncSrc}
              assert.strictEqual(syncServerEpoch("epoch-a"), false);
              activeDrawer = "review";
              latestOpsCard = null;
              assert.strictEqual(syncServerEpoch("epoch-b"), true);
              assert.strictEqual(opsLoadCalls, 0);
              latestOpsCard = { upgradeStatus: { state: "reloading" } };
              assert.strictEqual(syncServerEpoch("epoch-c"), true);
              assert.strictEqual(opsLoadCalls, 1);
              activeDrawer = "ops";
              latestOpsCard = null;
              assert.strictEqual(syncServerEpoch("epoch-d"), true);
              assert.strictEqual(opsLoadCalls, 2);
              assert.strictEqual(lastEventSeq, 0);
              assert.strictEqual(seenPostEventIds.size, 0);
              console.log("SYNC_EPOCH_OK");
            `;
            vm.runInContext(testSource, vm.createContext({ console, assert }), { filename: "workbench-sync-epoch.js" });
        """)
        proc = subprocess.run(
            ["node", "-e", node_script, str(ROOT / "window" / "kimi_vendor" / "workbench.js")],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("SYNC_EPOCH_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
