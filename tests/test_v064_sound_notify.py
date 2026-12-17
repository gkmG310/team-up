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
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from teamupd import DEPLOYMENT_ID, SUPPORTED_ROLES, VERSION
from teamupd import sound_notify as sound_notify_mod
from teamupd.quota_bridge import QuotaAndModelBridge
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.sound_notify import SystemSoundNotifier, classify_sound_event
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo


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


class _StubRuntime:
    name = "local_worktree"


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
    SND_ASYNC = 0x0001
    SND_NODEFAULT = 0x0002
    MB_ICONASTERISK = 0x00000040
    MB_ICONEXCLAMATION = 0x00000030
    MB_OK = 0x00000000

    def __init__(self, *, fail_play: bool = False) -> None:
        self.fail_play = fail_play
        self.play_calls: list[tuple[str, int]] = []
        self.beeps: list[int] = []

    def PlaySound(self, alias: str, flags: int) -> None:
        self.play_calls.append((alias, flags))
        if self.fail_play:
            raise RuntimeError("PlaySound failed")

    def MessageBeep(self, kind: int) -> None:
        self.beeps.append(kind)


class WindowsWinsoundTests(unittest.TestCase):
    def test_play_sound_flags_and_aliases(self) -> None:
        fake = _FakeWinsound()
        with patch.object(sound_notify_mod, "winsound", fake):
            sound_notify_mod._play_windows("ready")
            sound_notify_mod._play_windows("attention")
        expected_flags = fake.SND_ALIAS | fake.SND_ASYNC | fake.SND_NODEFAULT
        self.assertEqual(
            fake.play_calls,
            [("SystemAsterisk", expected_flags), ("SystemExclamation", expected_flags)],
        )
        self.assertEqual(fake.beeps, [])

    def test_play_sound_failure_falls_back_to_message_beep(self) -> None:
        fake = _FakeWinsound(fail_play=True)
        with patch.object(sound_notify_mod, "winsound", fake):
            sound_notify_mod._play_windows("ready")
            sound_notify_mod._play_windows("attention")
        self.assertEqual(len(fake.play_calls), 2)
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
        self.assertEqual(fake.play_calls[0][0], "SystemAsterisk")

    def test_default_windows_player_is_native(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows-only default player check")
        notifier = SystemSoundNotifier.from_env(env={})
        self.addCleanup(notifier.close)
        self.assertTrue(notifier.status()["supported"])
        self.assertIs(notifier._player, sound_notify_mod._play_windows)


class VersionAnchorTests(unittest.TestCase):
    def test_version_is_064(self) -> None:
        self.assertEqual(VERSION, "0.6.4")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V064-LOCAL")


if __name__ == "__main__":
    unittest.main()
