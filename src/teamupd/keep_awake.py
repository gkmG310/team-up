"""Cross-platform keep-awake controller and wake-from-sleep grace detector.

Zero third-party dependencies:
- Windows: SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) inside a
  dedicated daemon thread (never ES_DISPLAY_REQUIRED, so the display still sleeps).
- macOS: ``caffeinate -i -w <pid>`` while active.
- Linux/other: graceful no-op with ``supported=False``.

``WakeJumpDetector`` detects system suspend/resume by comparing wall-clock and
monotonic-clock deltas (plus an optional polling-interval ceiling for Windows
where the monotonic clock may also advance during sleep) and grants a wake grace
window during which callers can defer inactivity watchdogs.
"""
from __future__ import annotations

import ctypes
import math
import os
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Mapping

WAKE_GRACE_SEC = 120.0
DEFAULT_WAKE_JUMP_THRESHOLD_SEC = 15.0
_ENV_KEEP_AWAKE = "TEAMUP_KEEP_AWAKE"
_ENV_ON_BATTERY = "TEAMUP_KEEP_AWAKE_ON_BATTERY"

_DISABLED_VALUES = frozenset({"0", "false", "off", "no"})
_ENABLED_VALUES = frozenset({"1", "true", "on", "yes"})

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
# ES_DISPLAY_REQUIRED (0x00000002) is intentionally never requested.

_POWER_POLL_INTERVAL_SEC = 30.0


def _env_enabled(env: Mapping[str, str] | None) -> bool:
    source: Mapping[str, str] = os.environ if env is None else env
    raw = source.get(_ENV_KEEP_AWAKE)
    if raw is None:
        return True
    return str(raw).strip().lower() not in _DISABLED_VALUES


def _env_allow_on_battery(env: Mapping[str, str] | None) -> bool:
    source: Mapping[str, str] = os.environ if env is None else env
    raw = source.get(_ENV_ON_BATTERY)
    if raw is None:
        return False
    return str(raw).strip().lower() in _ENABLED_VALUES


def _windows_acline_status_to_bool(status: int) -> bool:
    # 0 = battery, 1 = AC line, 255 = no battery / desktop (treat as AC).
    return int(status) != 0


def _read_windows_acline_status() -> int | None:
    try:
        class _SystemPowerStatus(ctypes.Structure):
            _fields_ = [
                ("ACLineStatus", ctypes.c_ubyte),
                ("BatteryFlag", ctypes.c_ubyte),
                ("BatteryLifePercent", ctypes.c_ubyte),
                ("SystemStatusFlag", ctypes.c_ubyte),
                ("BatteryLifeTime", ctypes.c_uint32),
                ("BatteryFullLifeTime", ctypes.c_uint32),
            ]

        status = _SystemPowerStatus()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_status = kernel32.GetSystemPowerStatus
        get_status.argtypes = [ctypes.POINTER(_SystemPowerStatus)]
        get_status.restype = ctypes.c_int
        if not get_status(ctypes.byref(status)):
            return None
        return int(status.ACLineStatus)
    except Exception:
        return None


def _windows_on_ac_power() -> bool:
    status = _read_windows_acline_status()
    if status is None:
        return True
    return _windows_acline_status_to_bool(status)


def _default_windows_set_state(flags: int) -> bool:
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        set_state = kernel32.SetThreadExecutionState
        set_state.argtypes = [ctypes.c_uint32]
        set_state.restype = ctypes.c_uint32
        return bool(set_state(int(flags)))
    except Exception:
        return False


def _macos_pmset_on_ac(output: str) -> bool:
    text = str(output or "")
    if "Battery Power" in text:
        return False
    # "AC Power", desktop / no InternalBattery output, or unknown -> best effort True.
    return True


def _macos_on_ac_power() -> bool:
    try:
        result = subprocess.run(
            ["pmset", "-g", "batt"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if int(getattr(result, "returncode", 1)) != 0:
            return True
        return _macos_pmset_on_ac(getattr(result, "stdout", "") or "")
    except Exception:
        return True


def _terminate_process(proc: Any) -> None:
    if proc is None:
        return
    try:
        terminate = getattr(proc, "terminate", None)
        if callable(terminate):
            terminate()
    except Exception:
        pass
    wait = getattr(proc, "wait", None)
    if callable(wait):
        try:
            wait(timeout=2.0)
            return
        except TypeError:
            try:
                wait()
                return
            except Exception:
                pass
        except Exception:
            pass
    try:
        kill = getattr(proc, "kill", None)
        if callable(kill):
            kill()
    except Exception:
        pass
    if callable(wait):
        try:
            wait(timeout=2.0)
        except TypeError:
            try:
                wait()
            except Exception:
                pass
        except Exception:
            pass


class KeepAwakeController:
    """Prevent idle system sleep while work is active (display may still turn off)."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        allow_on_battery: bool | None = None,
        platform_name: str | None = None,
        ac_power_fn: Callable[[], Any] | None = None,
        windows_set_state_fn: Callable[[int], Any] | None = None,
        caffeinate_spawner: Callable[..., Any] | None = None,
        env: Mapping[str, str] | None = None,
        poll_interval_sec: float | None = None,
    ) -> None:
        resolved_platform = platform_name
        if resolved_platform is None:
            if os.name == "nt":
                resolved_platform = "nt"
            elif sys.platform == "darwin":
                resolved_platform = "darwin"
            else:
                resolved_platform = sys.platform or os.name
        self._platform = str(resolved_platform)
        if self._platform == "nt":
            self._supported = True
            self._mode = "windows_execution_state"
        elif self._platform == "darwin":
            self._supported = True
            self._mode = "macos_caffeinate"
        else:
            self._supported = False
            self._mode = "unsupported"

        self._enabled = _env_enabled(env) if enabled is None else bool(enabled)
        self._allow_on_battery = (
            _env_allow_on_battery(env) if allow_on_battery is None else bool(allow_on_battery)
        )
        self._ac_power_fn = ac_power_fn
        self._windows_set_state_fn = windows_set_state_fn
        self._caffeinate_spawner = caffeinate_spawner

        interval = _POWER_POLL_INTERVAL_SEC if poll_interval_sec is None else poll_interval_sec
        try:
            interval_value = float(interval)
        except (TypeError, ValueError):
            interval_value = _POWER_POLL_INTERVAL_SEC
        if not math.isfinite(interval_value) or interval_value <= 0:
            interval_value = _POWER_POLL_INTERVAL_SEC
        self._poll_interval = interval_value

        self._cond = threading.Condition()
        self._worker: threading.Thread | None = None
        self._worker_exited = False
        self._active_requested = False
        self._active_applied = False
        self._closed = False
        self._req_seq = 0
        self._applied_seq = 0
        self._on_ac_power = True
        self._power_queried = False

    @classmethod
    def from_env(cls, **kwargs: Any) -> "KeepAwakeController":
        return cls(**kwargs)

    def _read_on_ac_power(self) -> bool:
        if self._ac_power_fn is not None:
            try:
                value = self._ac_power_fn()
            except Exception:
                return True
            if value is None:
                return True
            if isinstance(value, int) and not isinstance(value, bool):
                return _windows_acline_status_to_bool(value)
            return bool(value)
        if self._platform == "nt":
            return _windows_on_ac_power()
        if self._platform == "darwin":
            return _macos_on_ac_power()
        return True

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and not self._worker_exited:
            return
        self._worker_exited = False
        worker = threading.Thread(
            target=self._worker_main,
            name="teamupd-keep-awake",
            daemon=True,
        )
        self._worker = worker
        worker.start()

    def _apply_windows_state(self, flags: int) -> bool:
        fn = self._windows_set_state_fn or _default_windows_set_state
        try:
            result = fn(flags)
        except Exception:
            return False
        if result is None:
            return True
        if isinstance(result, bool):
            return result
        if isinstance(result, int):
            return result != 0
        return bool(result)

    def _start_caffeinate(self) -> Any:
        spawner = self._caffeinate_spawner or subprocess.Popen
        argv = ["caffeinate", "-i", "-w", str(os.getpid())]
        try:
            return spawner(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            return None

    def _worker_main(self) -> None:
        holding = False
        caffeinate: Any = None
        try:
            while True:
                with self._cond:
                    active_wanted = bool(self._active_requested and not self._closed)
                    target_seq = self._req_seq
                    if (
                        self._closed
                        and self._applied_seq >= self._req_seq
                        and caffeinate is None
                    ):
                        break

                on_ac = True
                if active_wanted:
                    on_ac = self._read_on_ac_power()
                desired = bool(active_wanted and (on_ac or self._allow_on_battery))

                if self._platform == "nt":
                    if desired and not holding:
                        if self._apply_windows_state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED):
                            holding = True
                    elif holding and not desired:
                        if self._apply_windows_state(_ES_CONTINUOUS):
                            holding = False
                    effective = holding
                elif self._platform == "darwin":
                    if (
                        caffeinate is not None
                        and callable(getattr(caffeinate, "poll", None))
                        and caffeinate.poll() is not None
                    ):
                        _terminate_process(caffeinate)
                        caffeinate = None
                    if desired and caffeinate is None:
                        caffeinate = self._start_caffeinate()
                    elif not desired and caffeinate is not None:
                        _terminate_process(caffeinate)
                        caffeinate = None
                    effective = caffeinate is not None
                else:
                    effective = False

                with self._cond:
                    if active_wanted:
                        self._on_ac_power = bool(on_ac)
                        self._power_queried = True
                    if self._req_seq != target_seq:
                        # A newer request (or close) arrived while state was being
                        # applied outside the lock: never publish stale applied
                        # state or block in wait(); loop immediately to catch up.
                        self._cond.notify_all()
                        continue
                    self._active_applied = bool(effective)
                    if target_seq > self._applied_seq:
                        self._applied_seq = target_seq
                    self._cond.notify_all()
                    if self._closed:
                        continue
                    if not active_wanted:
                        if holding or caffeinate is not None:
                            # Release is still pending (e.g. Windows release
                            # failed): retry on a bounded poll interval instead
                            # of waiting forever in the idle branch.
                            self._cond.wait(timeout=self._poll_interval)
                        else:
                            self._cond.wait()
                        continue
                    if self._req_seq == target_seq and not self._closed:
                        self._cond.wait(timeout=self._poll_interval)
        finally:
            if holding:
                self._apply_windows_state(_ES_CONTINUOUS)
            if caffeinate is not None:
                _terminate_process(caffeinate)
            with self._cond:
                self._active_applied = False
                self._worker_exited = True
                self._cond.notify_all()

    def set_active(self, active: bool) -> bool:
        requested = bool(active)
        with self._cond:
            if self._closed or not self._enabled or not self._supported:
                return False
            self._active_requested = requested
            self._req_seq += 1
            seq = self._req_seq
            if requested:
                self._ensure_worker_locked()
            self._cond.notify_all()
            if self._worker is None:
                self._applied_seq = max(self._applied_seq, seq)
                self._active_applied = False
                return False
            deadline = time.monotonic() + 5.0
            while (
                self._applied_seq < seq
                and not self._worker_exited
                and not self._closed
            ):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=min(0.25, remaining))
            if self._closed:
                return False
            return bool(self._active_applied)

    def status(self) -> dict[str, Any]:
        with self._cond:
            need_power_query = (
                self._supported and not self._closed and not self._power_queried
            )
        if need_power_query:
            power = self._read_on_ac_power()
            with self._cond:
                if not self._power_queried:
                    self._on_ac_power = bool(power)
                    self._power_queried = True
        with self._cond:
            closed = self._closed
            return {
                "enabled": bool(self._enabled and not closed),
                "supported": bool(self._supported),
                "active": bool(self._active_applied and not closed),
                "onAcPower": bool(self._on_ac_power),
                "allowOnBattery": bool(self._allow_on_battery),
                "mode": self._mode,
            }

    def close(self) -> None:
        with self._cond:
            if self._closed:
                return
            self._closed = True
            self._active_requested = False
            self._req_seq += 1
            self._cond.notify_all()
            worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=5.0)
        with self._cond:
            self._active_applied = False


class WakeJumpDetector:
    """Detect wall-clock jumps caused by system sleep/resume and grant a grace window."""

    def __init__(
        self,
        wall_fn: Callable[[], float] | None = None,
        mono_fn: Callable[[], float] | None = None,
        jump_threshold_sec: float = DEFAULT_WAKE_JUMP_THRESHOLD_SEC,
        grace_sec: float = WAKE_GRACE_SEC,
        max_total_grace_sec: float = WAKE_GRACE_SEC * 2,
    ) -> None:
        # Resolve the clock functions lazily so tests can patch time.time/time.monotonic.
        self._wall_fn = wall_fn if wall_fn is not None else (lambda: time.time())
        self._mono_fn = mono_fn if mono_fn is not None else (lambda: time.monotonic())
        self._jump_threshold_sec = float(jump_threshold_sec)
        self._grace_sec = float(grace_sec)
        self.max_total_grace_sec = max(0.0, float(max_total_grace_sec))
        self.total_grace_granted = 0.0
        self._last_wall: float | None = None
        self._last_mono: float | None = None
        self._grace_until = float("-inf")

    def observe(self, *, max_expected_interval_sec: float | None = None) -> bool:
        now_wall = float(self._wall_fn())
        now_mono = float(self._mono_fn())
        if self._last_wall is None or self._last_mono is None:
            self._last_wall = now_wall
            self._last_mono = now_mono
            return False
        wall_delta = now_wall - self._last_wall
        mono_delta = now_mono - self._last_mono
        self._last_wall = now_wall
        self._last_mono = now_mono

        jumped = (wall_delta - mono_delta) >= self._jump_threshold_sec
        if max_expected_interval_sec is not None:
            threshold = max(
                self._jump_threshold_sec,
                float(max_expected_interval_sec) + self._jump_threshold_sec,
            )
            if wall_delta >= threshold:
                jumped = True
        if jumped:
            base = max(now_mono, self._grace_until)
            requested = max(0.0, now_mono + self._grace_sec - base)
            remaining_budget = max(0.0, self.max_total_grace_sec - self.total_grace_granted)
            granted = min(requested, remaining_budget)
            if granted > 0.0:
                self._grace_until = base + granted
                self.total_grace_granted += granted
        return jumped

    def in_wake_grace(self, now_mono: float | None = None) -> bool:
        now = float(self._mono_fn()) if now_mono is None else float(now_mono)
        return now < self._grace_until

    def grace_remaining(self, now_mono: float | None = None) -> float:
        now = float(self._mono_fn()) if now_mono is None else float(now_mono)
        return max(0.0, self._grace_until - now)
