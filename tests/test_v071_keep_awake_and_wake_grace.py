"""Tests for v0.7.1 E5: KeepAwakeController and WakeJumpDetector wake grace."""
from __future__ import annotations

from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import keep_awake as keep_awake_mod
from teamupd.keep_awake import (
    DEFAULT_WAKE_JUMP_THRESHOLD_SEC,
    WAKE_GRACE_SEC,
    WakeJumpDetector,
    KeepAwakeController,
)
from trisession import headless_job
from trisession.headless_job import run_headless_process

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_DISPLAY_REQUIRED = 0x00000002


def _wait_until(predicate, timeout=2.5, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class _PowerBox:
    def __init__(self, value=True):
        self.value = value
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            self.calls += 1
            return self.value

    def set(self, value):
        with self._lock:
            self.value = value


class _StateRecorder:
    def __init__(self, result=1):
        self.result = result
        self.calls = []
        self._lock = threading.Lock()

    def __call__(self, flags):
        with self._lock:
            self.calls.append((int(flags), threading.get_ident()))
        return self.result

    def snapshot(self):
        with self._lock:
            return list(self.calls)


class _FakeCaffeinate:
    def __init__(self, argv, kwargs):
        self.argv = argv
        self.kwargs = kwargs
        self.terminated = 0
        self.waited = 0
        self.killed = 0
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated += 1

    def wait(self, timeout=None):
        self.waited += 1
        return 0 if self.returncode is None else self.returncode

    def kill(self):
        self.killed += 1


class _CaffeinateSpawner:
    def __init__(self, result="ok"):
        self.result = result
        self.calls = []
        self.procs = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), dict(kwargs)))
        if self.result == "fail":
            raise OSError("spawn failed")
        if self.result is None:
            return None
        proc = _FakeCaffeinate(list(argv), dict(kwargs))
        self.procs.append(proc)
        return proc


class _FakeClocks:
    def __init__(self, wall=1_700_000_000.0, mono=100.0):
        self.wall = float(wall)
        self.mono = float(mono)

    def wall_fn(self):
        return self.wall

    def mono_fn(self):
        return self.mono


class KeepAwakeEnvTests(unittest.TestCase):
    def test_env_disable_values_and_default_enabled(self):
        for raw in ("0", "false", "FALSE", "off", "no", " No "):
            with self.subTest(raw=raw):
                ctrl = KeepAwakeController(platform_name="linux", env={"TEAMUP_KEEP_AWAKE": raw})
                self.addCleanup(ctrl.close)
                self.assertFalse(ctrl.status()["enabled"])
        for raw in (None, "", "1", "true", "on", "yes"):
            with self.subTest(raw=raw):
                env = {} if raw is None else {"TEAMUP_KEEP_AWAKE": raw}
                ctrl = KeepAwakeController(platform_name="linux", env=env)
                self.addCleanup(ctrl.close)
                self.assertTrue(ctrl.status()["enabled"])

    def test_env_allow_on_battery_default_and_truthy(self):
        ctrl = KeepAwakeController(platform_name="linux", env={})
        self.addCleanup(ctrl.close)
        self.assertFalse(ctrl.status()["allowOnBattery"])
        for raw in ("0", "false", "off", "no", ""):
            with self.subTest(raw=raw):
                ctrl = KeepAwakeController(
                    platform_name="linux",
                    env={"TEAMUP_KEEP_AWAKE_ON_BATTERY": raw},
                )
                self.addCleanup(ctrl.close)
                self.assertFalse(ctrl.status()["allowOnBattery"])
        for raw in ("1", "true", "TRUE", "on", "yes", " yes "):
            with self.subTest(raw=raw):
                ctrl = KeepAwakeController(
                    platform_name="linux",
                    env={"TEAMUP_KEEP_AWAKE_ON_BATTERY": raw},
                )
                self.addCleanup(ctrl.close)
                self.assertTrue(ctrl.status()["allowOnBattery"])

    def test_from_env_and_status_shape(self):
        ctrl = KeepAwakeController.from_env(
            platform_name="linux",
            env={"TEAMUP_KEEP_AWAKE": "off", "TEAMUP_KEEP_AWAKE_ON_BATTERY": "1"},
        )
        self.addCleanup(ctrl.close)
        status = ctrl.status()
        for key in ("enabled", "supported", "active", "onAcPower", "allowOnBattery", "mode"):
            self.assertIn(key, status)
        self.assertFalse(status["enabled"])
        self.assertFalse(status["supported"])
        self.assertFalse(status["active"])
        self.assertTrue(status["onAcPower"])
        self.assertTrue(status["allowOnBattery"])
        self.assertTrue(status["mode"])


class KeepAwakeWindowsTests(unittest.TestCase):
    def test_acl_status_and_desktop_255_recognition(self):
        self.assertTrue(keep_awake_mod._windows_acline_status_to_bool(255))
        self.assertTrue(keep_awake_mod._windows_acline_status_to_bool(1))
        self.assertFalse(keep_awake_mod._windows_acline_status_to_bool(0))
        for raw, expected in ((255, True), (1, True), (0, False), (None, True)):
            with self.subTest(raw=raw):
                with patch.object(keep_awake_mod, "_read_windows_acline_status", return_value=raw):
                    self.assertIs(keep_awake_mod._windows_on_ac_power(), expected)

        recorder = _StateRecorder()
        ctrl = KeepAwakeController(
            platform_name="nt",
            ac_power_fn=lambda: 255,
            windows_set_state_fn=recorder,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl.close)
        self.assertTrue(ctrl.set_active(True))
        self.assertTrue(_wait_until(lambda: len(recorder.snapshot()) == 1))
        self.assertTrue(ctrl.status()["onAcPower"])
        self.assertTrue(ctrl.status()["active"])

    def test_windows_acquire_release_same_thread_never_display_required(self):
        power = _PowerBox(True)
        recorder = _StateRecorder()
        ctrl = KeepAwakeController(
            platform_name="nt",
            ac_power_fn=power,
            windows_set_state_fn=recorder,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl.close)

        self.assertTrue(ctrl.set_active(True))
        calls = recorder.snapshot()
        self.assertEqual(len(calls), 1)
        flags, worker_tid = calls[0]
        self.assertEqual(flags, _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
        self.assertFalse(flags & _ES_DISPLAY_REQUIRED)
        self.assertNotEqual(worker_tid, threading.get_ident())
        status = ctrl.status()
        self.assertTrue(status["enabled"])
        self.assertTrue(status["supported"])
        self.assertTrue(status["active"])
        self.assertTrue(status["onAcPower"])
        self.assertFalse(status["allowOnBattery"])

        self.assertFalse(ctrl.set_active(False))
        calls = recorder.snapshot()
        self.assertEqual([c[0] for c in calls], [
            _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED,
            _ES_CONTINUOUS,
        ])
        self.assertEqual(calls[1][1], worker_tid)
        self.assertFalse(any(flags & _ES_DISPLAY_REQUIRED for flags, _ in calls))

        # Reactivating after idle must wake the existing worker and re-apply state.
        self.assertTrue(ctrl.set_active(True))
        calls = recorder.snapshot()
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2], (_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED, worker_tid))

        ctrl.close()
        calls = recorder.snapshot()
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[3], (_ES_CONTINUOUS, worker_tid))
        self.assertFalse(any(flags & _ES_DISPLAY_REQUIRED for flags, _ in calls))

    def test_windows_power_switch_demotes_and_promotes_automatically(self):
        power = _PowerBox(True)
        recorder = _StateRecorder()
        ctrl = KeepAwakeController(
            platform_name="nt",
            ac_power_fn=power,
            windows_set_state_fn=recorder,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl.close)
        self.assertTrue(ctrl.set_active(True))
        self.assertTrue(_wait_until(lambda: len(recorder.snapshot()) >= 1))
        worker_tid = recorder.snapshot()[0][1]

        power.set(False)
        self.assertTrue(_wait_until(
            lambda: len(recorder.snapshot()) >= 2 and not ctrl.status()["active"]
        ))
        calls = recorder.snapshot()
        self.assertEqual(calls[1], (_ES_CONTINUOUS, worker_tid))
        self.assertFalse(ctrl.status()["onAcPower"])

        power.set(True)
        self.assertTrue(_wait_until(
            lambda: len(recorder.snapshot()) >= 3 and ctrl.status()["active"]
        ))
        calls = recorder.snapshot()
        self.assertEqual(calls[2], (_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED, worker_tid))
        self.assertTrue(ctrl.status()["onAcPower"])
        self.assertEqual(len({tid for _, tid in calls}), 1)

    def test_windows_battery_gate_and_allow_on_battery(self):
        power = _PowerBox(False)
        recorder = _StateRecorder()
        ctrl = KeepAwakeController(
            platform_name="nt",
            ac_power_fn=power,
            windows_set_state_fn=recorder,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl.close)
        self.assertFalse(ctrl.set_active(True))
        time.sleep(0.05)
        self.assertEqual(recorder.snapshot(), [])
        self.assertFalse(ctrl.status()["active"])
        self.assertFalse(ctrl.status()["onAcPower"])

        power.set(True)
        self.assertTrue(_wait_until(lambda: len(recorder.snapshot()) >= 1))
        self.assertTrue(ctrl.status()["active"])

        recorder2 = _StateRecorder()
        ctrl2 = KeepAwakeController(
            platform_name="nt",
            allow_on_battery=True,
            ac_power_fn=lambda: False,
            windows_set_state_fn=recorder2,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl2.close)
        self.assertTrue(ctrl2.set_active(True))
        self.assertTrue(ctrl2.status()["allowOnBattery"])

    def test_windows_close_is_idempotent_and_releases_in_worker_thread(self):
        recorder = _StateRecorder()
        ctrl = KeepAwakeController(
            platform_name="nt",
            ac_power_fn=lambda: True,
            windows_set_state_fn=recorder,
            poll_interval_sec=0.02,
        )
        self.assertTrue(ctrl.set_active(True))
        acquire = recorder.snapshot()[0]
        ctrl.close()
        ctrl.close()
        calls = recorder.snapshot()
        self.assertEqual(calls, [acquire, (_ES_CONTINUOUS, acquire[1])])
        self.assertFalse(ctrl.set_active(True))
        self.assertEqual(len(recorder.snapshot()), 2)
        self.assertFalse(ctrl.status()["active"])
        self.assertFalse(ctrl.status()["enabled"])

        idle = KeepAwakeController(
            platform_name="nt",
            ac_power_fn=lambda: True,
            windows_set_state_fn=_StateRecorder(),
        )
        idle.close()
        idle.close()
        self.assertFalse(idle.status()["active"])

    def test_default_windows_set_state_propagates_zero_return(self):
        class _FakeSetState:
            def __init__(self, result):
                self.result = result
                self.calls = []
                self.argtypes = None
                self.restype = None

            def __call__(self, flags):
                self.calls.append(flags)
                return self.result

        class _FakeKernel32:
            def __init__(self, result):
                self.SetThreadExecutionState = _FakeSetState(result)

        for result, expected in ((0, False), (1, True), (0x80000000, True)):
            with self.subTest(result=result):
                fake_kernel = _FakeKernel32(result)
                with patch.object(
                    keep_awake_mod.ctypes, "WinDLL", create=True, return_value=fake_kernel
                ):
                    self.assertIs(keep_awake_mod._default_windows_set_state(0x80000001), expected)
                self.assertEqual(fake_kernel.SetThreadExecutionState.calls, [0x80000001])

    def test_windows_zero_set_state_does_not_mark_active(self):
        recorder = _StateRecorder(result=0)
        ctrl = KeepAwakeController(
            platform_name="nt",
            ac_power_fn=lambda: True,
            windows_set_state_fn=recorder,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl.close)
        self.assertFalse(ctrl.set_active(True))
        self.assertFalse(ctrl.status()["active"])
        self.assertTrue(_wait_until(lambda: len(recorder.snapshot()) >= 1))
        self.assertEqual(recorder.snapshot()[0][0], _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
        self.assertEqual([c[0] for c in recorder.snapshot()], [_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED])

        recorder.result = 1
        self.assertTrue(_wait_until(lambda: ctrl.status()["active"]))
        self.assertTrue(_wait_until(lambda: len(recorder.snapshot()) >= 2))
        self.assertEqual(recorder.snapshot()[-1][0], _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)

    def test_windows_release_failure_keeps_holding_and_retries_until_success(self):
        power = _PowerBox(True)
        calls = []
        calls_lock = threading.Lock()
        allow_success = threading.Event()
        release_attempts = [0]

        def set_state(flags):
            with calls_lock:
                calls.append((int(flags), threading.get_ident()))
            if int(flags) == (_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED):
                return 1
            with calls_lock:
                release_attempts[0] += 1
                attempt = release_attempts[0]
            if attempt == 1:
                return 0
            allow_success.wait(2.0)
            return 1

        ctrl = KeepAwakeController(
            platform_name="nt",
            ac_power_fn=power,
            windows_set_state_fn=set_state,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl.close)
        self.addCleanup(allow_success.set)

        self.assertTrue(ctrl.set_active(True))
        # First release attempt fails: must remain holding/active.
        self.assertTrue(ctrl.set_active(False))
        self.assertTrue(ctrl.status()["active"])
        self.assertTrue(_wait_until(lambda: release_attempts[0] >= 2))
        self.assertTrue(ctrl.status()["active"])

        allow_success.set()
        self.assertTrue(_wait_until(lambda: not ctrl.status()["active"]))
        with calls_lock:
            snapshot = list(calls)
        self.assertEqual([flags for flags, _ in snapshot], [
            _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED,
            _ES_CONTINUOUS,
            _ES_CONTINUOUS,
        ])
        self.assertEqual(len({tid for _, tid in snapshot}), 1)

    def test_windows_concurrent_activation_during_release_is_not_lost(self):
        power = _PowerBox(True)
        calls = []
        calls_lock = threading.Lock()
        release_started = threading.Event()
        proceed_release = threading.Event()

        def set_state(flags):
            with calls_lock:
                calls.append((int(flags), threading.get_ident()))
            if int(flags) == _ES_CONTINUOUS:
                release_started.set()
                proceed_release.wait(2.0)
            return 1

        ctrl = KeepAwakeController(
            platform_name="nt",
            ac_power_fn=power,
            windows_set_state_fn=set_state,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl.close)
        self.addCleanup(proceed_release.set)

        self.assertTrue(ctrl.set_active(True))
        release_result = {}

        def request_release():
            release_result["value"] = ctrl.set_active(False)

        releaser = threading.Thread(target=request_release, daemon=True)
        releaser.start()
        self.assertTrue(release_started.wait(2.0))

        activation_result = {}

        def request_activation():
            activation_result["value"] = ctrl.set_active(True)

        activator = threading.Thread(target=request_activation, daemon=True)
        activator.start()
        self.assertTrue(_wait_until(lambda: ctrl._req_seq >= 3))

        proceed_release.set()
        releaser.join(timeout=2.0)
        activator.join(timeout=2.0)
        self.assertFalse(releaser.is_alive())
        self.assertFalse(activator.is_alive())
        self.assertTrue(activation_result.get("value"))
        self.assertTrue(ctrl.status()["active"])
        with ctrl._cond:
            self.assertEqual(ctrl._req_seq, ctrl._applied_seq)
            self.assertEqual(ctrl._req_seq, 3)
        with calls_lock:
            snapshot = list(calls)
        self.assertEqual([flags for flags, _ in snapshot], [
            _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED,
            _ES_CONTINUOUS,
            _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED,
        ])
        self.assertEqual(len({tid for _, tid in snapshot}), 1)

    def test_disabled_or_unsupported_set_active_is_noop(self):
        recorder = _StateRecorder()
        ctrl = KeepAwakeController(
            platform_name="nt",
            enabled=False,
            ac_power_fn=lambda: True,
            windows_set_state_fn=recorder,
        )
        self.addCleanup(ctrl.close)
        self.assertFalse(ctrl.set_active(True))
        self.assertEqual(recorder.snapshot(), [])
        self.assertFalse(ctrl.status()["enabled"])


class KeepAwakeMacTests(unittest.TestCase):
    def test_pmset_parsing_and_failure_best_effort(self):
        self.assertFalse(keep_awake_mod._macos_pmset_on_ac("Now drawing from 'Battery Power'\n"))
        self.assertTrue(keep_awake_mod._macos_pmset_on_ac("Now drawing from 'AC Power'\n"))
        self.assertTrue(keep_awake_mod._macos_pmset_on_ac("No batteries are present"))
        with patch.object(keep_awake_mod.subprocess, "run", side_effect=OSError("missing")):
            self.assertTrue(keep_awake_mod._macos_on_ac_power())
        with patch.object(
            keep_awake_mod.subprocess,
            "run",
            return_value=type("R", (), {"returncode": 0, "stdout": "Now drawing from 'Battery Power'"})(),
        ):
            self.assertFalse(keep_awake_mod._macos_on_ac_power())

    def test_caffeinate_start_stop_reap_and_close(self):
        spawner = _CaffeinateSpawner()
        ctrl = KeepAwakeController(
            platform_name="darwin",
            ac_power_fn=lambda: True,
            caffeinate_spawner=spawner,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl.close)
        self.assertTrue(ctrl.set_active(True))
        self.assertEqual(len(spawner.calls), 1)
        argv, kwargs = spawner.calls[0]
        self.assertEqual(argv, ["caffeinate", "-i", "-w", str(os.getpid())])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertTrue(ctrl.status()["active"])
        self.assertTrue(ctrl.status()["supported"])
        first = spawner.procs[0]
        self.assertEqual((first.terminated, first.waited), (0, 0))

        self.assertFalse(ctrl.set_active(False))
        self.assertEqual(first.terminated, 1)
        self.assertGreaterEqual(first.waited, 1)
        self.assertFalse(ctrl.status()["active"])

        self.assertTrue(ctrl.set_active(True))
        self.assertEqual(len(spawner.procs), 2)
        second = spawner.procs[1]
        ctrl.close()
        ctrl.close()
        self.assertEqual(second.terminated, 1)
        self.assertGreaterEqual(second.waited, 1)
        self.assertEqual(len(spawner.calls), 2)
        self.assertFalse(ctrl.status()["active"])
        self.assertFalse(ctrl.set_active(True))

    def test_caffeinate_unexpected_exit_is_reaped_and_respawned(self):
        spawner = _CaffeinateSpawner()
        ctrl = KeepAwakeController(
            platform_name="darwin",
            ac_power_fn=lambda: True,
            caffeinate_spawner=spawner,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl.close)
        self.assertTrue(ctrl.set_active(True))
        self.assertEqual(len(spawner.procs), 1)
        first = spawner.procs[0]

        first.returncode = 0
        self.assertTrue(_wait_until(lambda: len(spawner.procs) == 2))
        self.assertGreaterEqual(first.terminated, 1)
        self.assertGreaterEqual(first.waited, 1)
        self.assertTrue(ctrl.status()["active"])
        second = spawner.procs[1]
        self.assertEqual(second.terminated, 0)

        second.returncode = -9
        self.assertTrue(_wait_until(lambda: len(spawner.procs) == 3))
        self.assertGreaterEqual(second.terminated, 1)
        self.assertTrue(ctrl.status()["active"])

    def test_caffeinate_battery_gate_and_spawn_failure(self):
        spawner = _CaffeinateSpawner()
        ctrl = KeepAwakeController(
            platform_name="darwin",
            ac_power_fn=lambda: False,
            caffeinate_spawner=spawner,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl.close)
        self.assertFalse(ctrl.set_active(True))
        self.assertEqual(spawner.calls, [])
        self.assertFalse(ctrl.status()["active"])

        battery_ok = _CaffeinateSpawner()
        ctrl2 = KeepAwakeController(
            platform_name="darwin",
            allow_on_battery=True,
            ac_power_fn=lambda: False,
            caffeinate_spawner=battery_ok,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl2.close)
        self.assertTrue(ctrl2.set_active(True))
        self.assertEqual(len(battery_ok.procs), 1)

        failing = _CaffeinateSpawner(result="fail")
        ctrl3 = KeepAwakeController(
            platform_name="darwin",
            ac_power_fn=lambda: True,
            caffeinate_spawner=failing,
            poll_interval_sec=0.02,
        )
        self.addCleanup(ctrl3.close)
        self.assertFalse(ctrl3.set_active(True))
        self.assertFalse(ctrl3.status()["active"])


class KeepAwakeLinuxTests(unittest.TestCase):
    def test_linux_graceful_degradation(self):
        spawner = _CaffeinateSpawner()
        recorder = _StateRecorder()
        ctrl = KeepAwakeController(
            platform_name="linux",
            ac_power_fn=lambda: True,
            windows_set_state_fn=recorder,
            caffeinate_spawner=spawner,
        )
        self.addCleanup(ctrl.close)
        self.assertFalse(ctrl.set_active(True))
        self.assertFalse(ctrl.status()["supported"])
        self.assertFalse(ctrl.status()["active"])
        self.assertEqual(recorder.snapshot(), [])
        self.assertEqual(spawner.calls, [])
        ctrl.close()
        ctrl.close()


class WakeJumpDetectorTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(WAKE_GRACE_SEC, 120.0)
        self.assertEqual(DEFAULT_WAKE_JUMP_THRESHOLD_SEC, 15.0)

    def test_wall_minus_monotonic_jump_grants_grace_window(self):
        clocks = _FakeClocks(wall=1000.0, mono=10.0)
        detector = WakeJumpDetector(
            wall_fn=clocks.wall_fn,
            mono_fn=clocks.mono_fn,
            jump_threshold_sec=15.0,
            grace_sec=120.0,
        )
        self.assertFalse(detector.observe())
        self.assertFalse(detector.in_wake_grace())
        self.assertEqual(detector.grace_remaining(), 0.0)

        clocks.wall += 10.0
        clocks.mono += 10.0
        self.assertFalse(detector.observe())
        self.assertFalse(detector.in_wake_grace())

        # POSIX suspend: wall advances 300s while monotonic pauses.
        clocks.wall += 300.0
        self.assertTrue(detector.observe())
        self.assertTrue(detector.in_wake_grace())
        self.assertEqual(detector.grace_remaining(), 120.0)

        clocks.mono += 119.5
        self.assertTrue(detector.in_wake_grace())
        self.assertAlmostEqual(detector.grace_remaining(), 0.5)
        clocks.mono += 0.5
        self.assertFalse(detector.in_wake_grace())
        self.assertEqual(detector.grace_remaining(), 0.0)

    def test_threshold_boundary_and_repeat_extends_grace(self):
        clocks = _FakeClocks(wall=50.0, mono=1.0)
        detector = WakeJumpDetector(
            wall_fn=clocks.wall_fn,
            mono_fn=clocks.mono_fn,
            jump_threshold_sec=15.0,
            grace_sec=120.0,
        )
        detector.observe()
        clocks.wall += 24.9
        clocks.mono += 10.0
        self.assertFalse(detector.observe())
        clocks.wall += 25.0
        clocks.mono += 10.0
        self.assertTrue(detector.observe())
        self.assertEqual(detector.grace_remaining(), 120.0)
        clocks.mono += 100.0
        clocks.wall += 100.0 + 20.0
        self.assertTrue(detector.observe())
        self.assertEqual(detector.grace_remaining(), 120.0)

    def test_max_expected_interval_detects_windows_style_large_poll_gap(self):
        clocks = _FakeClocks(wall=200.0, mono=20.0)
        detector = WakeJumpDetector(
            wall_fn=clocks.wall_fn,
            mono_fn=clocks.mono_fn,
            jump_threshold_sec=15.0,
            grace_sec=120.0,
        )
        detector.observe(max_expected_interval_sec=5.0)
        # Normal poll interval: wall and mono both advance 5s, below max(15, 5+15)=20.
        clocks.wall += 5.0
        clocks.mono += 5.0
        self.assertFalse(detector.observe(max_expected_interval_sec=5.0))
        # Windows sleep: GetTickCount64 also advances with wall, so wall-mono delta is 0.
        clocks.wall += 20.0
        clocks.mono += 20.0
        self.assertTrue(detector.observe(max_expected_interval_sec=5.0))
        self.assertEqual(detector.grace_remaining(), 120.0)

        clocks2 = _FakeClocks(wall=200.0, mono=20.0)
        detector2 = WakeJumpDetector(
            wall_fn=clocks2.wall_fn,
            mono_fn=clocks2.mono_fn,
            jump_threshold_sec=15.0,
            grace_sec=120.0,
        )
        detector2.observe(max_expected_interval_sec=10.0)
        clocks2.wall += 25.0
        clocks2.mono += 25.0
        self.assertTrue(detector2.observe(max_expected_interval_sec=10.0))

    def test_total_grace_budget_caps_repeated_jumps(self):
        default_detector = WakeJumpDetector()
        self.assertEqual(default_detector.max_total_grace_sec, WAKE_GRACE_SEC * 2)

        clocks = _FakeClocks(wall=1000.0, mono=0.0)
        detector = WakeJumpDetector(
            wall_fn=clocks.wall_fn,
            mono_fn=clocks.mono_fn,
            jump_threshold_sec=15.0,
            grace_sec=120.0,
            max_total_grace_sec=200.0,
        )
        detector.observe()

        clocks.wall += 300.0
        self.assertTrue(detector.observe())
        self.assertAlmostEqual(detector.total_grace_granted, 120.0)
        self.assertEqual(detector.grace_remaining(), 120.0)

        clocks.mono += 50.0
        clocks.wall += 70.0
        self.assertTrue(detector.observe())
        self.assertAlmostEqual(detector.total_grace_granted, 170.0)
        self.assertEqual(detector.grace_remaining(), 120.0)

        clocks.mono += 50.0
        clocks.wall += 70.0
        self.assertTrue(detector.observe())
        self.assertAlmostEqual(detector.total_grace_granted, 200.0)
        self.assertAlmostEqual(detector.grace_remaining(), 100.0)

        # Budget exhausted: further jumps must not extend _grace_until.
        clocks.mono += 50.0
        clocks.wall += 70.0
        self.assertTrue(detector.observe())
        self.assertAlmostEqual(detector.total_grace_granted, 200.0)
        self.assertAlmostEqual(detector.grace_remaining(), 50.0)

        for _ in range(5):
            clocks.mono += 50.0
            clocks.wall += 70.0
            self.assertTrue(detector.observe())
            self.assertAlmostEqual(detector.total_grace_granted, 200.0)
        self.assertFalse(detector.in_wake_grace())
        self.assertEqual(detector.grace_remaining(), 0.0)


class _FakeHarnessWakeDetector:
    trigger_on_observe = 2
    instances = []

    def __init__(self):
        self.grace_until = float("-inf")
        self.observed_intervals = []
        self.observe_count = 0
        self.triggered = False
        self.total_grace_granted = 0.0
        _FakeHarnessWakeDetector.instances.append(self)

    def observe(self, *, max_expected_interval_sec=None):
        self.observe_count += 1
        self.observed_intervals.append(max_expected_interval_sec)
        if not self.triggered and self.observe_count >= _FakeHarnessWakeDetector.trigger_on_observe:
            self.triggered = True
            self.grace_until = time.monotonic() + 120.0
            self.total_grace_granted += 120.0
            return True
        return False

    def in_wake_grace(self, now_mono=None):
        now = time.monotonic() if now_mono is None else now_mono
        return now < self.grace_until

    def grace_remaining(self, now_mono=None):
        now = time.monotonic() if now_mono is None else now_mono
        return max(0.0, self.grace_until - now)


@unittest.skipUnless(os.name == "nt", "requires Windows Job Objects for headless process test")
class HeadlessWakeGraceIntegrationTests(unittest.TestCase):
    def setUp(self):
        _FakeHarnessWakeDetector.instances = []
        _FakeHarnessWakeDetector.trigger_on_observe = 2

    def test_simulated_wake_jump_defers_headless_stalled(self):
        with tempfile.TemporaryDirectory() as path:
            with patch.object(headless_job, "WakeJumpDetector", _FakeHarnessWakeDetector):
                started = time.monotonic()
                result = run_headless_process(
                    [sys.executable, "-I", "-B", "-c", "import time; time.sleep(1.0)"],
                    Path(path),
                    timeout=5.0,
                    stall_timeout=0.3,
                )
                elapsed = time.monotonic() - started
            self.assertEqual(result.status, "exited", result)
            self.assertGreaterEqual(elapsed, 0.8)
            self.assertTrue(_FakeHarnessWakeDetector.instances)
            detector = _FakeHarnessWakeDetector.instances[0]
            self.assertTrue(detector.triggered)
            self.assertGreaterEqual(detector.observe_count, 2)
            self.assertTrue(detector.observed_intervals)
            self.assertTrue(all(v is not None and v >= 5.0 for v in detector.observed_intervals))

    def test_simulated_wake_jump_defers_soft_timeout_silent_truncation(self):
        with tempfile.TemporaryDirectory() as path:
            with patch.object(headless_job, "WakeJumpDetector", _FakeHarnessWakeDetector):
                started = time.monotonic()
                result = run_headless_process(
                    [sys.executable, "-I", "-B", "-c", "import time; time.sleep(1.0)"],
                    Path(path),
                    timeout=0.35,
                    active_grace_seconds=0.1,
                    grace_idle_timeout=0.1,
                )
                elapsed = time.monotonic() - started
            self.assertEqual(result.status, "exited", result)
            self.assertGreaterEqual(elapsed, 0.8)
            self.assertTrue(_FakeHarnessWakeDetector.instances)
            self.assertTrue(_FakeHarnessWakeDetector.instances[0].triggered)


class _SleepSelector:
    def register(self, fileobj, events, data=None):
        pass

    def unregister(self, fileobj):
        pass

    def select(self, timeout=None):
        if timeout is not None and timeout > 0:
            time.sleep(min(float(timeout), 0.02))
        return []

    def close(self):
        pass


class _ScriptedPollProc:
    def __init__(self, pid, exit_after=None):
        self.pid = pid
        self.stdout = None
        self.stderr = None
        self.returncode = None
        self.terminated = 0
        self.killed = 0
        self.waited = 0
        self._exit_at = None if exit_after is None else time.monotonic() + exit_after

    def poll(self):
        if (
            self.returncode is None
            and self._exit_at is not None
            and time.monotonic() >= self._exit_at
        ):
            self.returncode = 0
        return self.returncode

    def terminate(self):
        self.terminated += 1
        if self.returncode is None:
            self.returncode = 1

    def kill(self):
        self.killed += 1
        if self.returncode is None:
            self.returncode = 1

    def wait(self, timeout=None):
        self.waited += 1
        return self.returncode if self.returncode is not None else 1


class _TopObserveWakeDetector:
    def __init__(self):
        self.observe_calls = 0
        self.total_grace_granted = 0.0
        self._active = False

    def observe(self, *, max_expected_interval_sec=None):
        self.observe_calls += 1
        self.total_grace_granted = 120.0
        self._active = True
        return True

    def in_wake_grace(self, now_mono=None):
        return self._active

    def grace_remaining(self, now_mono=None):
        return 120.0 if self._active else 0.0


class _AlwaysGraceWakeDetector:
    def __init__(self, total_grace_granted):
        self.total_grace_granted = float(total_grace_granted)
        self.observe_calls = 0

    def observe(self, *, max_expected_interval_sec=None):
        self.observe_calls += 1
        return True

    def in_wake_grace(self, now_mono=None):
        return True

    def grace_remaining(self, now_mono=None):
        return 120.0


class HeadlessPosixWakeGraceTests(unittest.TestCase):
    def _run_posix_fake(self, detector, *, timeout, proc_exit_after, patches=()):
        with tempfile.TemporaryDirectory() as path:
            proc = _ScriptedPollProc(pid=2_000_000_000, exit_after=proc_exit_after)

            def _fake_stop(process, pgid):
                if process.returncode is None:
                    process.returncode = 1

            stack = ExitStack()
            try:
                stack.enter_context(
                    patch.object(headless_job.selectors, "DefaultSelector", return_value=_SleepSelector())
                )
                stack.enter_context(
                    patch.object(headless_job.subprocess, "Popen", return_value=proc)
                )
                stack.enter_context(
                    patch.object(headless_job, "_make_wake_detector", return_value=detector)
                )
                stack.enter_context(
                    patch.object(headless_job, "_stop_posix_process_group", side_effect=_fake_stop)
                )
                for target, name, value in patches:
                    stack.enter_context(patch.object(target, name, value))
                result = headless_job._run_headless_process_posix(
                    ["fake-posix-child"], Path(path), timeout=timeout, active_grace_seconds=0.0
                )
            finally:
                stack.close()
            return result

    def test_posix_loop_top_observes_wake_before_hard_deadline_check(self):
        detector = _TopObserveWakeDetector()
        past = time.monotonic() - 0.05
        result = self._run_posix_fake(
            detector,
            timeout=5.0,
            proc_exit_after=0.05,
            patches=(
                (
                    headless_job,
                    "_compute_grace_deadlines",
                    lambda loop_started, timeout, active_grace_seconds: (past, past),
                ),
            ),
        )
        self.assertGreaterEqual(detector.observe_calls, 1)
        self.assertEqual(result.status, "exited", result)

    def test_posix_effective_hard_deadline_bounded_cap_cannot_be_bypassed(self):
        for total_grace, patched_wake_grace in ((9999.0, 0.25), (0.05, 120.0)):
            with self.subTest(total_grace=total_grace, patched_wake_grace=patched_wake_grace):
                detector = _AlwaysGraceWakeDetector(total_grace)
                started = time.monotonic()
                result = self._run_posix_fake(
                    detector,
                    timeout=0.15,
                    proc_exit_after=2.0,
                    patches=(
                        (headless_job, "WAKE_GRACE_SEC", patched_wake_grace),
                    ),
                )
                elapsed = time.monotonic() - started
                self.assertEqual(result.status, "timeout", result)
                self.assertGreaterEqual(elapsed, 0.12)
                self.assertLess(elapsed, 1.5)
                self.assertGreaterEqual(detector.observe_calls, 2)


if __name__ == "__main__":
    unittest.main()
