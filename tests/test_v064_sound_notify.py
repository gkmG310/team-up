"""Tests for Team Up v0.6.4 native system sound notifications.

Covers:
- classify_sound_event positive/negative matrix (ready vs attention vs silent)
- per-(category, task_id) cooldown + global min_interval throttle with injectable clock
- env kill switch, idempotent close(), non-blocking async playback + exception isolation
- real TeamUpStore + TeamUpApp end-to-end event wiring (strict, ready_to_accept, failed,
  review_blocked, cancelled, silent default sound_notifier=None)
- Windows winsound.PlaySound flags and MessageBeep fallback
- VERSION 0.6.4 and /api/ops/status capabilities.notifySinks.systemSound contract
"""
from __future__ import annotations

import http.client
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import wave

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from teamupd import DEPLOYMENT_ID, SUPPORTED_ROLES, VERSION
from teamupd import sound_notify as sound_notify_mod
from teamupd.quota_bridge import QuotaAndModelBridge
from teamupd.runtime import LocalWorktreeRuntime
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.sound_notify import SystemSoundNotifier, classify_sound_event
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _RecordingPlayer:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.fail = fail
        self._lock = threading.Lock()

    def __call__(self, category: str) -> None:
        if self.fail:
            raise RuntimeError("player exploded")
        with self._lock:
            self.calls.append(category)

    def snapshot(self) -> list[str]:
        with self._lock:
            return list(self.calls)


def _wait_until(predicate, *, timeout: float = 2.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (repo / "src" / "auth.py").write_text("def check_token(t: str) -> bool:\n    return bool(t)\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


class ClassifySoundEventTests(unittest.TestCase):
    def test_ready_category(self) -> None:
        ev = {"kind": "workbench_sync", "taskId": "TASK-1", "meta": {"status": "ready_to_accept"}}
        self.assertEqual(classify_sound_event(ev), "ready")

    def test_attention_categories(self) -> None:
        cases = [
            {"kind": "workbench_sync", "taskId": "TASK-1", "meta": {"status": "failed"}},
            {"kind": "lead_plan", "taskId": "TASK-1", "meta": {"status": "pending_approval"}},
            {"kind": "review_blocked", "taskId": "TASK-1", "meta": {"autoReviewError": "review_no_configured_reviewer"}},
            {"kind": "review_blocked", "taskId": "TASK-1", "meta": {}},
            {"kind": "workbench_sync", "taskId": "TASK-1", "meta": {"autoAcceptError": "conflict"}},
        ]
        for ev in cases:
            with self.subTest(ev=ev):
                self.assertEqual(classify_sound_event(ev), "attention")

    def test_silent_events(self) -> None:
        cases = [
            {"kind": "workbench_sync", "taskId": "TASK-1", "meta": {"status": "running"}},
            {"kind": "workbench_sync", "taskId": "TASK-1", "meta": {"status": "accepted"}},
            {"kind": "workbench_sync", "taskId": "TASK-1", "meta": {"status": "cancelled"}},
            {"kind": "workbench_sync", "taskId": "TASK-1", "meta": {"cardId": "c1"}},
            {"kind": "workbench_sync", "taskId": "TASK-1", "meta": {"autoAcceptError": ""}},
            {"kind": "lead_plan", "taskId": "TASK-1", "meta": {"status": "running"}},
            {"kind": "review_committee", "taskId": "TASK-1", "meta": {"blocksRelease": False}},
            {"kind": "live_progress", "taskId": "TASK-1", "meta": {}},
            {"kind": "worker_handback", "taskId": "TASK-1", "meta": {}},
        ]
        for ev in cases:
            with self.subTest(ev=ev):
                self.assertIsNone(classify_sound_event(ev))

    def test_malformed_inputs_are_silent(self) -> None:
        self.assertIsNone(classify_sound_event(None))  # type: ignore[arg-type]
        self.assertIsNone(classify_sound_event({"kind": "workbench_sync", "meta": "not-a-dict"}))
        self.assertIsNone(classify_sound_event({}))


class DebounceAndLifecycleTests(unittest.TestCase):
    def _make_notifier(self, clock: _FakeClock, player: _RecordingPlayer, **kw) -> SystemSoundNotifier:
        notifier = SystemSoundNotifier(
            player=player,
            clock=clock,
            cooldown_sec=kw.pop("cooldown_sec", 3.0),
            min_interval_sec=kw.pop("min_interval_sec", 0.8),
            env=kw.pop("env", {}),
            **kw,
        )
        self.addCleanup(notifier.close)
        return notifier

    def test_same_task_cooldown_and_recovery_after_cooldown(self) -> None:
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = self._make_notifier(clock, player)
        ev = {"kind": "workbench_sync", "taskId": "TASK-A", "meta": {"status": "ready_to_accept"}}
        notifier.on_event(ev)
        self.assertTrue(_wait_until(lambda: len(player.snapshot()) == 1, timeout=2.0))
        # Past global min_interval (0.8s) but inside per-task cooldown (3.0s) -> suppressed
        clock.advance(1.0)
        notifier.on_event(ev)
        time.sleep(0.15)
        self.assertEqual(player.snapshot(), ["ready"])
        # Past cooldown -> plays again
        clock.advance(2.5)
        notifier.on_event(ev)
        self.assertTrue(_wait_until(lambda: len(player.snapshot()) == 2, timeout=2.0))
        self.assertEqual(player.snapshot(), ["ready", "ready"])

    def test_cross_task_global_min_interval_throttle(self) -> None:
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = self._make_notifier(clock, player)
        ev_b = {"kind": "workbench_sync", "taskId": "TASK-B", "meta": {"status": "ready_to_accept"}}
        ev_c = {"kind": "workbench_sync", "taskId": "TASK-C", "meta": {"status": "ready_to_accept"}}
        notifier.on_event(ev_b)
        self.assertTrue(_wait_until(lambda: len(player.snapshot()) == 1, timeout=2.0))
        clock.advance(0.2)
        notifier.on_event(ev_c)
        time.sleep(0.15)
        self.assertEqual(player.snapshot(), ["ready"])
        clock.advance(0.7)  # 0.9s since last global play
        notifier.on_event(ev_c)
        self.assertTrue(_wait_until(lambda: len(player.snapshot()) == 2, timeout=2.0))

    def test_distinct_categories_same_task_are_not_merged(self) -> None:
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = self._make_notifier(clock, player)
        notifier.on_event({"kind": "workbench_sync", "taskId": "TASK-D", "meta": {"status": "ready_to_accept"}})
        self.assertTrue(_wait_until(lambda: len(player.snapshot()) == 1, timeout=2.0))
        clock.advance(1.0)
        notifier.on_event({"kind": "workbench_sync", "taskId": "TASK-D", "meta": {"status": "failed"}})
        self.assertTrue(_wait_until(lambda: len(player.snapshot()) == 2, timeout=2.0))
        self.assertEqual(player.snapshot(), ["ready", "attention"])

    def test_env_disable_values(self) -> None:
        for raw in ("0", "false", "FALSE", "off", "no"):
            with self.subTest(raw=raw):
                clock = _FakeClock()
                player = _RecordingPlayer()
                notifier = SystemSoundNotifier(
                    player=player, clock=clock, env={"TEAMUP_SOUND_NOTIFY": raw},
                )
                self.addCleanup(notifier.close)
                self.assertFalse(notifier.status()["enabled"])
                notifier.on_event({"kind": "review_blocked", "taskId": "TASK-1", "meta": {}})
                time.sleep(0.1)
                self.assertEqual(player.snapshot(), [])

    def test_env_default_enabled_and_from_env(self) -> None:
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = SystemSoundNotifier.from_env(clock=clock, player=player, env={})
        self.addCleanup(notifier.close)
        status = notifier.status()
        self.assertTrue(status["enabled"])
        self.assertTrue(status["supported"])
        self.assertEqual(status["mode"], "system_sound")
        self.assertEqual(status["triggers"], ["ready", "attention"])

    def test_close_is_idempotent_and_stops_playback(self) -> None:
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = self._make_notifier(clock, player)
        ev = {"kind": "workbench_sync", "taskId": "TASK-E", "meta": {"status": "ready_to_accept"}}
        notifier.on_event(ev)
        self.assertTrue(_wait_until(lambda: len(player.snapshot()) == 1, timeout=2.0))
        notifier.close()
        notifier.close()
        clock.advance(10.0)
        notifier.on_event(ev)
        time.sleep(0.15)
        self.assertEqual(player.snapshot(), ["ready"])

    def test_on_event_is_non_blocking_when_player_is_slow(self) -> None:
        clock = _FakeClock()
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def _slow_player(category: str) -> None:
            calls.append(category)
            started.set()
            release.wait(timeout=2.0)

        notifier = SystemSoundNotifier(
            player=_slow_player, clock=clock, env={}, cooldown_sec=0.0, min_interval_sec=0.0,
        )
        self.addCleanup(notifier.close)
        t0 = time.monotonic()
        notifier.on_event({"kind": "workbench_sync", "taskId": "TASK-S", "meta": {"status": "ready_to_accept"}})
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.2)
        self.assertTrue(started.wait(timeout=2.0))
        release.set()
        self.assertTrue(_wait_until(lambda: len(calls) == 1, timeout=2.0))

    def test_cooldown_map_pruning_and_attention_upgrade(self) -> None:
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = self._make_notifier(clock, player, cooldown_sec=3.0, min_interval_sec=0.8)
        # Seed >512 stale keys and ensure map is pruned properly (not kept forever by cutoff bug)
        for i in range(520):
            notifier._last_by_key[("ready", f"OLD-{i}")] = clock.now - 10.0
        notifier.on_event({"kind": "workbench_sync", "taskId": "TASK-NEW", "meta": {"status": "ready_to_accept"}})
        self.assertLessEqual(len(notifier._last_by_key), 2)
        self.assertTrue(_wait_until(lambda: len(player.snapshot()) == 1, timeout=2.0))

        # Pending 'ready' is upgraded to 'attention' if review_blocked arrives within min_interval
        clock.advance(5.0)
        entered = threading.Event()
        gate = threading.Event()
        played: list[str] = []

        def _gated_player(cat: str) -> None:
            entered.set()
            gate.wait(timeout=2.0)
            played.append(cat)

        notifier2 = SystemSoundNotifier(
            player=_gated_player, clock=clock, env={}, cooldown_sec=3.0, min_interval_sec=0.8,
        )
        self.addCleanup(notifier2.close)
        notifier2.on_event({"kind": "workbench_sync", "taskId": "TASK-T0", "meta": {"status": "ready_to_accept"}})
        self.assertTrue(entered.wait(timeout=2.0))
        clock.advance(1.0)
        notifier2.on_event({"kind": "workbench_sync", "taskId": "TASK-T", "meta": {"status": "ready_to_accept"}})
        clock.advance(0.05)
        notifier2.on_event({"kind": "review_blocked", "taskId": "TASK-T", "meta": {}})
        with notifier2._cond:
            self.assertEqual(notifier2._pending, "attention")
        gate.set()
        self.assertTrue(_wait_until(lambda: len(played) == 2, timeout=2.0))
        self.assertEqual(played, ["ready", "attention"])

    def test_attention_upgrades_untaken_ready_in_place(self) -> None:
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = self._make_notifier(clock, player)
        ready = {"kind": "workbench_sync", "taskId": "TASK-UP", "meta": {"status": "ready_to_accept"}}
        blocked = {"kind": "review_blocked", "taskId": "TASK-UP", "meta": {}}
        with notifier._cond:
            notifier.on_event(ready)
            self.assertEqual(notifier._pending, "ready")
            clock.advance(0.2)
            notifier.on_event(blocked)
            self.assertEqual(notifier._pending, "attention")
            self.assertIsNone(notifier._pending_due_at)
        self.assertTrue(_wait_until(lambda: player.snapshot() == ["attention"], timeout=2.0))
        time.sleep(0.12)
        self.assertEqual(player.snapshot(), ["attention"])

    def test_deferred_attention_after_ready_consumed_at_boundaries(self) -> None:
        cases = [
            (0.015, "review_blocked", {"kind": "review_blocked", "taskId": "TASK-BND", "meta": {}}),
            (0.79, "review_blocked", {"kind": "review_blocked", "taskId": "TASK-BND", "meta": {}}),
            (
                0.015,
                "autoAcceptError",
                {"kind": "workbench_sync", "taskId": "TASK-BND", "meta": {"autoAcceptError": "auto merge failed"}},
            ),
            (
                0.79,
                "autoAcceptError",
                {"kind": "workbench_sync", "taskId": "TASK-BND", "meta": {"autoAcceptError": "auto merge failed"}},
            ),
        ]
        for offset, label, attention_ev in cases:
            with self.subTest(offset=offset, kind=label):
                clock = _FakeClock()
                player = _RecordingPlayer()
                notifier = self._make_notifier(clock, player)
                ready = {"kind": "workbench_sync", "taskId": "TASK-BND", "meta": {"status": "ready_to_accept"}}
                notifier.on_event(ready)
                self.assertTrue(_wait_until(lambda: player.snapshot() == ["ready"], timeout=2.0))
                with notifier._cond:
                    self.assertIsNone(notifier._pending)
                    last_global = notifier._last_global
                    self.assertEqual(last_global, clock.now)
                clock.advance(offset)
                notifier.on_event(attention_ev)
                with notifier._cond:
                    self.assertEqual(notifier._pending, "attention")
                    due = notifier._pending_due_at
                    self.assertIsNotNone(due)
                    self.assertAlmostEqual(due or 0.0, (last_global or 0.0) + 0.8, places=6)
                    self.assertEqual(notifier._last_global, last_global)
                # No third event and a frozen clock: the deferred attention must stay silent.
                time.sleep(0.08)
                self.assertEqual(player.snapshot(), ["ready"])
                # Advance the clock to the due boundary; the worker must wake on its own.
                clock.advance(0.8 - offset)
                self.assertTrue(
                    _wait_until(lambda: player.snapshot() == ["ready", "attention"], timeout=2.0),
                    f"deferred attention never played for {label} at {offset}s",
                )
                self.assertEqual(player.snapshot(), ["ready", "attention"])
                with notifier._cond:
                    self.assertIsNotNone(notifier._last_global)
                    self.assertGreaterEqual(notifier._last_global or 0.0, (last_global or 0.0) + 0.8 - 1e-6)
                notifier.close()

    def test_pending_attention_not_overwritten_by_ready(self) -> None:
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = self._make_notifier(clock, player)
        ready_a = {"kind": "workbench_sync", "taskId": "TASK-A", "meta": {"status": "ready_to_accept"}}
        ready_b = {"kind": "workbench_sync", "taskId": "TASK-B", "meta": {"status": "ready_to_accept"}}
        blocked_a = {"kind": "review_blocked", "taskId": "TASK-A", "meta": {}}
        notifier.on_event(ready_a)
        self.assertTrue(_wait_until(lambda: player.snapshot() == ["ready"], timeout=2.0))
        clock.advance(0.1)
        notifier.on_event(blocked_a)
        with notifier._cond:
            self.assertEqual(notifier._pending, "attention")
            due = notifier._pending_due_at
            self.assertIsNotNone(due)
        # During the wait window a ready cue is throttled and must leave attention untouched.
        clock.advance(0.2)
        notifier.on_event(ready_b)
        with notifier._cond:
            self.assertEqual(notifier._pending, "attention")
            self.assertEqual(notifier._pending_due_at, due)
        # Right at/after the window edge, while the worker is still waiting, ready still cannot overwrite attention.
        with notifier._cond:
            clock.advance(0.8)
            self.assertGreater(clock.now, due or 0.0)
            notifier.on_event(ready_b)
            self.assertEqual(notifier._pending, "attention")
            self.assertEqual(notifier._pending_due_at, due)
        self.assertTrue(_wait_until(lambda: player.snapshot() == ["ready", "attention"], timeout=2.0))
        time.sleep(0.1)
        self.assertEqual(player.snapshot(), ["ready", "attention"])
        notifier.close()

    def test_short_window_attention_repeats_play_only_once(self) -> None:
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = self._make_notifier(clock, player)
        blocked = {"kind": "review_blocked", "taskId": "TASK-DUP", "meta": {}}
        auto_err = {
            "kind": "workbench_sync", "taskId": "TASK-DUP", "meta": {"autoAcceptError": "merge conflict"},
        }
        notifier.on_event(blocked)
        self.assertTrue(_wait_until(lambda: player.snapshot() == ["attention"], timeout=2.0))
        clock.advance(0.1)
        notifier.on_event(blocked)
        clock.advance(0.1)
        notifier.on_event(auto_err)
        # Even past the global 0.8s window, the same-task 3.0s cooldown still suppresses repeats.
        clock.advance(1.0)
        notifier.on_event(auto_err)
        time.sleep(0.15)
        self.assertEqual(player.snapshot(), ["attention"])
        # Once the 3.0s cooldown expires, attention plays again.
        clock.advance(2.0)
        notifier.on_event(blocked)
        self.assertTrue(_wait_until(lambda: player.snapshot() == ["attention", "attention"], timeout=2.0))
        self.assertEqual(player.snapshot(), ["attention", "attention"])
        notifier.close()

        # A second short-window attention for another task coalesces into the already pending deferred attention.
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = self._make_notifier(clock, player)
        notifier.on_event({"kind": "workbench_sync", "taskId": "TASK-FIRST", "meta": {"status": "ready_to_accept"}})
        self.assertTrue(_wait_until(lambda: player.snapshot() == ["ready"], timeout=2.0))
        clock.advance(0.1)
        notifier.on_event({"kind": "review_blocked", "taskId": "TASK-FIRST", "meta": {}})
        with notifier._cond:
            due = notifier._pending_due_at
            self.assertEqual(notifier._pending, "attention")
        clock.advance(0.1)
        notifier.on_event({"kind": "workbench_sync", "taskId": "TASK-OTHER", "meta": {"autoAcceptError": "boom"}})
        with notifier._cond:
            self.assertEqual(notifier._pending, "attention")
            self.assertEqual(notifier._pending_due_at, due)
        clock.advance(0.6)
        self.assertTrue(_wait_until(lambda: player.snapshot() == ["ready", "attention"], timeout=2.0))
        time.sleep(0.12)
        self.assertEqual(player.snapshot(), ["ready", "attention"])
        notifier.close()

    def test_close_wakes_and_discards_deferred_attention(self) -> None:
        clock = _FakeClock()
        player = _RecordingPlayer()
        notifier = self._make_notifier(clock, player)
        notifier.on_event({"kind": "workbench_sync", "taskId": "TASK-CLOSE", "meta": {"status": "ready_to_accept"}})
        self.assertTrue(_wait_until(lambda: player.snapshot() == ["ready"], timeout=2.0))
        clock.advance(0.1)
        notifier.on_event({"kind": "review_blocked", "taskId": "TASK-CLOSE", "meta": {}})
        with notifier._cond:
            self.assertEqual(notifier._pending, "attention")
            self.assertIsNotNone(notifier._pending_due_at)
            worker = notifier._worker
        self.assertIsNotNone(worker)
        # Let the worker settle into its bounded wait on the future due timestamp.
        time.sleep(0.08)
        started = time.monotonic()
        notifier.close()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5)
        assert worker is not None
        self.assertFalse(worker.is_alive())
        with notifier._cond:
            self.assertTrue(notifier._closed)
            self.assertIsNone(notifier._pending)
            self.assertIsNone(notifier._pending_due_at)
        # Even after crossing the original due timestamp, the discarded cue must never play.
        clock.advance(10.0)
        time.sleep(0.15)
        self.assertEqual(player.snapshot(), ["ready"])


class _StubRuntime:
    name = "local_worktree"


class _StaticQuotaBridge:
    def role_quota_score(self, role: str) -> float:
        return 80.0

    def get_quota_pools(self, *, force_refresh: bool = False, roles: list[str] | None = None) -> dict:
        return {"ok": True, "pools": {}, "bindings": {}, "cache": {"stale": False}}

    def get_cached_quota_pools(self) -> dict:
        return {"ok": True, "pools": {}, "bindings": {}, "cache": {"stale": False}}

    def get_models(self, *, force_refresh: bool = False, defaults: dict | None = None) -> dict:
        return {"ok": True, "roles": {}}


class StoreAppWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.clock = _FakeClock()
        self.player = _RecordingPlayer()

    def _build(self, *, sound_notifier: SystemSoundNotifier | None) -> tuple[TeamUpStore, TeamUpApp]:
        data_dir = self.root / "data"
        store = TeamUpStore(data_dir / "teamup.sqlite3")
        runtime = _StubRuntime()
        quota = QuotaAndModelBridge()
        clis = {
            role: HostCliInfo(role=role, configured=True, exe=f"{role}.exe", status="ready", version="local")
            for role in SUPPORTED_ROLES
        }
        scheduler = DispatchScheduler(
            store=store,
            runtime=runtime,
            data_root=data_dir,
            quota_bridge=quota,
            clis=clis,
        )
        app = TeamUpApp(
            store=store,
            runtime=runtime,
            scheduler=scheduler,
            quota_bridge=quota,
            static_dir=REPO / "window" / "kimi_vendor",
            port=0,
            sound_notifier=sound_notifier,
        )
        return store, app

    def _card(self, path: str = "src/app.py") -> list[dict[str, object]]:
        return [{
            "cardId": "c1",
            "title": "卡片 c1",
            "summary": "edit app",
            "paths": [path],
            "eligibleRoles": ["opencode"],
            "maxAttempts": 1,
        }]

    def test_end_to_end_event_to_sound_mapping(self) -> None:
        notifier = SystemSoundNotifier(
            player=self.player,
            clock=self.clock,
            cooldown_sec=3.0,
            min_interval_sec=0.8,
            env={},
        )
        self.addCleanup(notifier.close)
        store, app = self._build(sound_notifier=notifier)
        self.assertIs(app.sound_notifier, notifier)
        project = store.create_project(name="v064", workspace_path=str(self.root / "repo"))

        def _await_count(count: int) -> None:
            self.assertTrue(
                _wait_until(lambda: len(self.player.snapshot()) >= count, timeout=2.0),
                f"expected >= {count} sounds, got {self.player.snapshot()}",
            )

        # 1) strict mode create_run -> pending_approval -> attention
        strict_run = store.create_run(
            project_id=project["project_id"], title="strict", base_commit="a" * 40,
            approval_mode="strict", cards=self._card("src/strict.py"),
        )
        _await_count(1)
        self.assertEqual(self.player.snapshot(), ["attention"])
        self.clock.advance(5.0)

        # 2) auto run finishes all green -> ready_to_accept -> ready
        ready_run = store.create_run(
            project_id=project["project_id"], title="ready", base_commit="a" * 40,
            approval_mode="auto", cards=self._card("src/ready.py"),
        )
        job = store.claim_next_dispatch(available_roles={"opencode"})
        self.assertIsNotNone(job)
        store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="b" * 40, summary="ok")
        self.assertEqual(store.get_run_detail(ready_run["taskRef"])["status"], "ready_to_accept")
        _await_count(2)
        self.assertEqual(self.player.snapshot()[-1], "ready")
        self.clock.advance(5.0)

        # 3) review_blocked via save_run_review_result(blocksRelease=True) -> attention
        detail = store.get_run_detail(ready_run["taskRef"])
        store.save_run_review_result(
            ready_run["taskRef"],
            {
                "verdict": "blocker",
                "blocksRelease": True,
                "summary": "blocked",
                "findings": [],
                "reviewers": [],
                "diffFingerprint": detail.get("diffFingerprint") or "",
            },
        )
        _await_count(3)
        self.assertEqual(self.player.snapshot()[-1], "attention")
        self.clock.advance(5.0)

        # 4) whole-run failure -> attention
        fail_run = store.create_run(
            project_id=project["project_id"], title="fail", base_commit="a" * 40,
            approval_mode="auto", cards=self._card("src/fail.py"),
        )
        assert fail_run
        job_f = store.claim_next_dispatch(available_roles={"opencode"})
        self.assertIsNotNone(job_f)
        store.finish_dispatch(job_f["dispatchId"], passed=False, reason_code="failed", exit_code=1, summary="boom")
        self.assertEqual(store.get_run_detail(fail_run["taskRef"])["status"], "failed")
        _await_count(4)
        self.assertEqual(self.player.snapshot()[-1], "attention")
        self.clock.advance(5.0)

        # 5) cancelled run is silent
        cancel_run = store.create_run(
            project_id=project["project_id"], title="cancel", base_commit="a" * 40,
            approval_mode="auto", cards=self._card("src/cancel.py"),
        )
        store.cancel_run(cancel_run["taskRef"])
        self.clock.advance(5.0)
        time.sleep(0.15)
        self.assertEqual(self.player.snapshot(), ["attention", "ready", "attention", "attention"])

    def test_default_sound_notifier_is_none_and_silent(self) -> None:
        store, app = self._build(sound_notifier=None)
        self.assertIsNone(app.sound_notifier)
        project = store.create_project(name="silent", workspace_path=str(self.root / "repo"))
        store.create_run(
            project_id=project["project_id"], title="strict", base_commit="a" * 40,
            approval_mode="strict", cards=self._card(),
        )
        # Status contract falls back to disabled system sound
        card = app.build_status_card()
        self.assertEqual(
            card["capabilities"]["notifySinks"]["systemSound"],
            {"enabled": False, "supported": os.name == "nt", "mode": "system_sound"},
        )
        self.assertTrue(card["capabilities"]["notifySinks"]["wired"])
        self.assertEqual(card["capabilities"]["notifySinks"]["mode"], "browser_notification")

    def test_player_exception_never_breaks_broadcaster(self) -> None:
        failing = _RecordingPlayer(fail=True)
        notifier = SystemSoundNotifier(
            player=failing, clock=self.clock, cooldown_sec=0.0, min_interval_sec=0.0, env={},
        )
        self.addCleanup(notifier.close)
        store, app = self._build(sound_notifier=notifier)
        ev = store.emit_event(
            kind="workbench_sync",
            task_ref="TASK-X",
            meta={"status": "ready_to_accept"},
        )
        self.assertTrue(_wait_until(lambda: notifier._last_global is not None, timeout=2.0))
        # Broadcaster still received the event even though player raises asynchronously
        self.assertGreaterEqual(app.broadcaster._seq, int(ev["seq"]))
        time.sleep(0.1)

    def test_turbo_dual_card_zero_reviewers_defers_attention_after_ready(self) -> None:
        repo = self.root / "turbo_repo"
        base = _init_git_repo(repo)
        data_dir = self.root / "turbo_data"
        store = TeamUpStore(self.root / "turbo.sqlite3")
        runtime = LocalWorktreeRuntime(cache_dir=self.root / "turbo_cache")
        project = store.create_project(name="v064-turbo", workspace_path=str(repo), repo_branch="main")

        def _fake_worker(cli, workspace, prompt, **kw):
            if cli.role == "kimicode":
                (Path(workspace) / "src" / "auth.py").write_text(
                    "def check_token(t: str) -> bool:\n    return len(t) > 5\n", encoding="utf-8",
                )
            else:
                (Path(workspace) / "src" / "app.py").write_text(
                    "def add(a: int, b: int) -> int:\n    return a + b + 3\n", encoding="utf-8",
                )
            return WorkerRunOutcome(
                completed=True, exit_code=0, reason_code="completed",
                summary="ok", parsed_completed=True, elapsed_sec=0.1,
            )

        clis = {
            "opencode": HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready"),
            "kimicode": HostCliInfo(role="kimicode", configured=True, exe="kimi.exe", status="ready"),
        }
        scheduler = DispatchScheduler(
            store, runtime, data_dir,
            quota_bridge=_StaticQuotaBridge(), clis=clis,
            worker_runner=_fake_worker,
            advisor_contract_verifier=lambda c: (True, "ok"),
        )

        ready_started = threading.Event()
        release_ready = threading.Event()
        calls: list[str] = []
        calls_lock = threading.Lock()

        def _gated_player(category: str) -> None:
            with calls_lock:
                calls.append(category)
            if category == "ready" and not ready_started.is_set():
                ready_started.set()
                release_ready.wait(timeout=3.0)

        def _calls_snapshot() -> list[str]:
            with calls_lock:
                return list(calls)

        notifier = SystemSoundNotifier(player=_gated_player, env={})
        self.addCleanup(notifier.close)
        app = TeamUpApp(
            store=store, runtime=runtime, scheduler=scheduler,
            quota_bridge=_StaticQuotaBridge(),
            static_dir=REPO / "window" / "kimi_vendor",
            port=0, sound_notifier=notifier,
        )
        self.assertIs(app.sound_notifier, notifier)
        # Synchronize only to guarantee the ready cue was genuinely consumed by the sound worker
        # (empty slot) before the turbo gate emits review_blocked milliseconds later on the same thread.
        base_store_hook = store._on_event
        assert base_store_hook is not None

        def _sync_store_hook(ev: dict) -> None:
            base_store_hook(ev)
            if classify_sound_event(ev) == "ready":
                self.assertTrue(ready_started.wait(timeout=2.0), "ready sound did not start promptly")

        store._on_event = _sync_store_hook
        scheduler.start()
        try:
            run = store.create_run(
                project_id=project["project_id"], title="Turbo Dual Card", scope="two cards",
                base_commit=base, approval_mode="turbo",
                cards=[
                    {"cardId": "c1", "title": "c1", "summary": "edit c1", "paths": ["src/app.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "c2", "title": "c2", "summary": "edit c2", "paths": ["src/auth.py"], "eligibleRoles": ["kimicode"]},
                ],
            )
            task_ref = run["taskRef"]
            scheduler.wake()
            self.assertTrue(ready_started.wait(timeout=5.0), f"ready sound never started; calls={_calls_snapshot()}")
            t_ready = time.monotonic()
            blocked_ev: dict | None = None
            for _ in range(100):
                evs, _ = store.list_events(since=0, project_id=project["project_id"])
                for ev in evs:
                    if (
                        ev.get("taskId") == task_ref
                        and ev.get("kind") == "review_blocked"
                        and (ev.get("meta") or {}).get("autoReviewError") == "review_no_configured_reviewer"
                    ):
                        blocked_ev = ev
                        break
                if blocked_ev is not None:
                    break
                time.sleep(0.01)
            elapsed = time.monotonic() - t_ready
            self.assertIsNotNone(blocked_ev, "expected review_blocked with review_no_configured_reviewer")
            self.assertLess(elapsed, 0.8, f"review_blocked took {elapsed:.3f}s, expected sub-throttle arrival")
            # Auto-merge is paused and the attention slot is deferred behind the just-played ready cue.
            self.assertEqual(store.get_run_detail(task_ref)["status"], "ready_to_accept")
            self.assertEqual(_calls_snapshot(), ["ready"])
            with notifier._cond:
                self.assertEqual(notifier._pending, "attention")
                self.assertIsNotNone(notifier._pending_due_at)
            release_ready.set()
            self.assertTrue(
                _wait_until(lambda: _calls_snapshot() == ["ready", "attention"], timeout=2.5),
                f"expected deferred attention after ready, got {_calls_snapshot()}",
            )
            time.sleep(0.15)
            self.assertEqual(_calls_snapshot(), ["ready", "attention"])
            self.assertEqual(store.get_run_detail(task_ref)["status"], "ready_to_accept")
        finally:
            release_ready.set()
            scheduler.stop()
            notifier.close()

    def _http_request(self, port: int, path: str) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", path, headers={"Origin": f"http://127.0.0.1:{port}"})
            resp = conn.getresponse()
            body = resp.read()
            return int(resp.status), json.loads(body.decode("utf-8")) if body else {}
        finally:
            conn.close()

    def test_ops_status_notify_sinks_http_contract(self) -> None:
        notifier = SystemSoundNotifier.from_env(clock=self.clock, player=self.player, env={})
        self.addCleanup(notifier.close)
        store, app = self._build(sound_notifier=notifier)
        httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
        port = int(httpd.server_address[1])
        app.port = port
        thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True,
        )
        thread.start()
        try:
            status, body = self._http_request(port, "/api/ops/status")
            self.assertEqual(status, 200)
            sinks = body["capabilities"]["notifySinks"]
            self.assertTrue(sinks["wired"])
            self.assertTrue(sinks["wiredToProduction"])
            self.assertEqual(sinks["mode"], "browser_notification")
            ss = sinks["systemSound"]
            self.assertTrue(ss["enabled"])
            self.assertTrue(ss["supported"])
            self.assertEqual(ss["mode"], "system_sound")
            self.assertEqual(ss["triggers"], ["ready", "attention"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)


class _FakeWinsound:
    SND_ALIAS = 0x00010000
    SND_MEMORY = 0x0004
    SND_ASYNC = 0x0001
    SND_NODEFAULT = 0x0002
    MB_ICONASTERISK = 0x00000040
    MB_ICONEXCLAMATION = 0x00000030
    MB_OK = 0x00000000

    def __init__(self, *, fail_play: bool = False) -> None:
        self.fail_play = fail_play
        self.play_calls: list[tuple[bytes, int]] = []
        self.beeps: list[int] = []

    def PlaySound(self, payload: bytes, flags: int) -> None:
        self.play_calls.append((payload, flags))
        if self.fail_play:
            raise RuntimeError("PlaySound failed")

    def MessageBeep(self, kind: int) -> None:
        self.beeps.append(kind)


class WindowsWinsoundTests(unittest.TestCase):
    def _assert_valid_chime(self, payload: bytes, *, min_sec: float, max_sec: float) -> None:
        self.assertIsInstance(payload, bytes)
        with wave.open(io.BytesIO(payload), "rb") as wav:
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getsampwidth(), 2)
            self.assertEqual(wav.getframerate(), 22050)
            duration = wav.getnframes() / wav.getframerate()
        self.assertGreaterEqual(duration, min_sec)
        self.assertLessEqual(duration, max_sec)

    def test_play_sound_memory_flags_and_chime_payloads(self) -> None:
        fake = _FakeWinsound()
        with patch.object(sound_notify_mod, "winsound", fake):
            sound_notify_mod._play_windows("ready")
            sound_notify_mod._play_windows("attention")
            sound_notify_mod._play_windows("ready")
        expected_flags = fake.SND_MEMORY | fake.SND_NODEFAULT
        self.assertEqual(len(fake.play_calls), 3)
        ready_payload, ready_flags = fake.play_calls[0]
        attention_payload, attention_flags = fake.play_calls[1]
        cached_ready_payload, cached_ready_flags = fake.play_calls[2]
        for flags in (ready_flags, attention_flags, cached_ready_flags):
            self.assertEqual(flags, expected_flags)
            self.assertFalse(flags & fake.SND_ALIAS)
            self.assertFalse(flags & fake.SND_ASYNC)
        self._assert_valid_chime(ready_payload, min_sec=0.4, max_sec=0.7)
        self._assert_valid_chime(attention_payload, min_sec=0.35, max_sec=0.65)
        self.assertNotEqual(ready_payload, attention_payload)
        # Repeated playback reuses the exact cached bytes object (stable memory pointer).
        self.assertIs(cached_ready_payload, ready_payload)
        self.assertEqual(fake.beeps, [])

    def test_unknown_category_falls_back_to_attention_chime(self) -> None:
        fake = _FakeWinsound()
        with patch.object(sound_notify_mod, "winsound", fake):
            sound_notify_mod._play_windows("attention")
            sound_notify_mod._play_windows("unknown-category")
        self.assertEqual(len(fake.play_calls), 2)
        self.assertEqual(fake.play_calls[0][0], fake.play_calls[1][0])
        self.assertIs(fake.play_calls[0][0], fake.play_calls[1][0])
        self.assertEqual(
            fake.play_calls[1][1],
            fake.SND_MEMORY | fake.SND_NODEFAULT,
        )
        self.assertEqual(fake.beeps, [])

    def test_play_sound_failure_falls_back_to_message_beep(self) -> None:
        fake = _FakeWinsound(fail_play=True)
        with patch.object(sound_notify_mod, "winsound", fake):
            sound_notify_mod._play_windows("ready")
            sound_notify_mod._play_windows("attention")
        self.assertEqual(len(fake.play_calls), 2)
        for payload, flags in fake.play_calls:
            self.assertIsInstance(payload, bytes)
            self.assertEqual(flags, fake.SND_MEMORY | fake.SND_NODEFAULT)
        self.assertEqual(fake.beeps, [fake.MB_ICONASTERISK, fake.MB_ICONEXCLAMATION])

    def test_notifier_dispatch_through_winsound_player(self) -> None:
        fake = _FakeWinsound()
        with patch.object(sound_notify_mod, "winsound", fake):
            notifier = SystemSoundNotifier(
                player=sound_notify_mod._play_windows,
                clock=_FakeClock(),
                cooldown_sec=0.0,
                min_interval_sec=0.0,
                env={},
            )
            self.addCleanup(notifier.close)
            notifier.on_event({"kind": "workbench_sync", "taskId": "TASK-W", "meta": {"status": "ready_to_accept"}})
            self.assertTrue(_wait_until(lambda: len(fake.play_calls) == 1, timeout=2.0))
        payload, flags = fake.play_calls[0]
        self.assertIs(payload, sound_notify_mod._synthesize_chime_wav("ready"))
        self.assertEqual(flags, fake.SND_MEMORY | fake.SND_NODEFAULT)

    def test_default_windows_player_is_native(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows-only default player check")
        notifier = SystemSoundNotifier.from_env(env={})
        self.addCleanup(notifier.close)
        self.assertTrue(notifier.status()["supported"])
        self.assertIs(notifier._player, sound_notify_mod._play_windows)


class VersionAnchorTests(unittest.TestCase):
    def test_version_is_064(self) -> None:
        self.assertEqual(VERSION, "0.8.2")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V082-LOCAL")


if __name__ == "__main__":
    unittest.main()
