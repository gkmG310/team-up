"""Offline unit tests for v0.8.5 Feishu task cards context, turbo dedup, and auto-accept chime."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from types import SimpleNamespace
from unittest.mock import patch

from teamupd.feishu_bot import (
    FeishuBotConfig,
    FeishuBotService,
    _normalize_event,
    build_event_card,
)
from teamupd.server import TeamUpApp
from teamupd.sound_notify import classify_sound_event
from teamupd.store import TeamUpStore


class _FakeTransport:
    def __init__(self) -> None:
        self.started = False
        self.sent_cards: list[tuple[str, str, dict]] = []

    def start(self, *, on_message, on_card_action):
        del on_message, on_card_action
        self.started = True
        return True, "started"

    def stop(self) -> None:
        self.stopped = True

    def send_card(self, target_id: str, card: dict, *, receive_id_type: str = "chat_id"):
        self.sent_cards.append((receive_id_type, target_id, card))
        return True, "sent"

    def send_text(self, target_id: str, text: str, *, receive_id_type: str = "chat_id"):
        return True, "sent"


def _make_running_bot() -> tuple[FeishuBotService, _FakeTransport]:
    transport = _FakeTransport()
    cfg = FeishuBotConfig(
        enabled=True,
        app_id="cli_test",
        app_secret="sec_test",
        allowed_chat_ids=("oc_ops",),
        base_url="https://teamup.tailnet.ts.net",
    )
    svc = FeishuBotService(cfg, transport=transport)
    assert svc.start()[0]
    return svc, transport


def _body_content(card: dict) -> str:
    divs = [
        el["text"]["content"]
        for el in card["elements"]
        if el.get("tag") == "div" and el.get("text", {}).get("tag") == "lark_md"
    ]
    assert len(divs) == 1
    return divs[0]


class TestFeishuRichCards(unittest.TestCase):
    def test_rich_context_title_and_layered_body(self) -> None:
        card = build_event_card({
            "kind": "ready_to_accept",
            "taskRef": "TASK-100",
            "projectName": "Sample App",
            "title": "实现飞书卡片人话升级",
            "goalSummary": "让任务卡更易读，避免内部枚举泄漏\n第二行目标不展示",
            "approvalMode": "auto",
            "participantsSummary": "参与助手：opencode、kimicode；完成卡数：2/2；改动 4 个文件（+180/-25）",
            "conclusion": "任务状态更新为 ready_to_accept",
        })
        heading = card["header"]["title"]["content"]
        self.assertEqual(heading, "[待验收] Sample App · 实现飞书卡片人话升级")

        body = _body_content(card)
        self.assertIn("**项目**：Sample App", body)
        self.assertIn("**做了什么**", body)
        self.assertIn("实现飞书卡片人话升级", body)
        self.assertIn("让任务卡更易读，避免内部枚举泄漏", body)
        self.assertNotIn("第二行目标不展示", body)
        self.assertIn("**改动与检查**", body)
        self.assertIn("opencode、kimicode", body)
        self.assertIn("2/2", body)
        self.assertIn("+180/-25", body)
        self.assertIn("**结论**：全部执行与检查已完成，待确认合并", body)
        self.assertNotIn("任务状态更新为 ready_to_accept", body)
        self.assertNotIn("ready_to_accept", body)

        self.assertFalse(body.startswith("任务："))
        self.assertNotIn("**任务**：", body)
        notes = [el for el in card["elements"] if el.get("tag") == "note"]
        self.assertEqual(len(notes), 1)
        note_text = json.dumps(notes[0], ensure_ascii=False)
        self.assertIn("任务编号：TASK-100", note_text)

    def test_title_fallbacks(self) -> None:
        no_proj = build_event_card({
            "kind": "task_failed", "taskRef": "TASK-7", "title": "修复登录失败",
        })
        self.assertEqual(no_proj["header"]["title"]["content"], "[任务失败] 修复登录失败")

        only_ref = build_event_card({"kind": "task_failed", "taskRef": "TASK-7"})
        self.assertEqual(only_ref["header"]["title"]["content"], "[任务失败] TASK-7")

        proj_only = build_event_card({
            "kind": "task_accepted", "taskRef": "TASK-8", "projectName": "Sample App",
        })
        self.assertEqual(proj_only["header"]["title"]["content"], "[已完成] Sample App")

    def test_raw_enum_conclusions_replaced_with_human_text(self) -> None:
        expected = {
            "ready_to_accept": "全部执行与检查已完成，待确认合并",
            "task_accepted": "已验收合入完成",
            "review_blocked": "复核发现阻断项，已暂停自动合入",
            "task_failed": "任务执行失败，请查看异常原因",
            "approval_required": "等待你确认后继续执行",
        }
        for kind, human in expected.items():
            for conclusion in ("", "任务状态更新为 " + (kind if kind != "task_accepted" else "accepted"), kind):
                with self.subTest(kind=kind, conclusion=conclusion):
                    ev = {
                        "kind": kind,
                        "taskRef": f"T-{kind}",
                        "conclusion": conclusion,
                    }
                    if kind == "approval_required":
                        ev["status"] = "pending_approval"
                    card = build_event_card(ev)
                    body = _body_content(card)
                    self.assertIn(f"**结论**：{human}", body)
                    self.assertNotIn("任务状态更新为", body)
                    if conclusion:
                        self.assertNotIn(conclusion, body)

        for mode in ("turbo", "auto", "strict", ""):
            ev = {
                "kind": "approval_decided",
                "taskRef": "T-TURBO-CONCL",
                "conclusion": "任务状态更新为 accepted",
                "meta": {"status": "accepted"},
            }
            if mode:
                ev["approvalMode"] = mode
            body = _body_content(build_event_card(ev))
            want = "已自动验收合入完成，无需手动操作" if mode == "turbo" else "已验收合入完成"
            self.assertIn(f"**结论**：{want}", body)

    def test_raw_status_text_extended_patterns_replaced(self) -> None:
        for conclusion in (
            "状态已更新为 ready_to_accept",
            "status: ready_to_accept",
            "Status: ready_to_accept",
            "status=ready_to_accept",
            "**状态已更新为 ready_to_accept**",
            "任务状态已更新为 ready_to_accept。",
        ):
            with self.subTest(conclusion=conclusion):
                body = _body_content(build_event_card({
                    "kind": "ready_to_accept",
                    "taskRef": "T-RAW-1",
                    "conclusion": conclusion,
                }))
                self.assertIn("**结论**：全部执行与检查已完成，待确认合并", body)
                self.assertNotIn("ready_to_accept", body)

    def test_extended_raw_status_enums_replaced_with_human_text(self) -> None:
        for raw_status in (
            "in_progress", "queued", "verifying", "blocked_failed",
            "passed", "approved", "rejected", "completed",
        ):
            for conclusion in (f"任务状态更新为 {raw_status}", raw_status):
                with self.subTest(raw_status=raw_status, conclusion=conclusion):
                    body = _body_content(build_event_card({
                        "kind": "ready_to_accept",
                        "taskRef": "T-ENUM-1",
                        "conclusion": conclusion,
                    }))
                    self.assertIn("**结论**：全部执行与检查已完成，待确认合并", body)
                    self.assertNotIn(raw_status, body)

    def test_sensitive_info_redaction_across_context_fields(self) -> None:
        dirty = (
            "apiKey=sk-live-abcdef123456789 token=tok_secret_123456 "
            "Cookie: sid=supersecretcookie ```py\nleak_code_line()\n```"
        )
        card = build_event_card({
            "kind": "task_failed",
            "taskRef": "TASK-SEC",
            "projectName": f"项目 {dirty}",
            "title": f"标题 {dirty}",
            "goalSummary": f"目标 {dirty}",
            "participantsSummary": f"参与助手：opencode {dirty}",
            "conclusion": f"结论 {dirty}",
        })
        raw = json.dumps(card, ensure_ascii=False)
        for leaked in ("sk-live-abcdef123456789", "tok_secret_123456", "supersecretcookie", "leak_code_line", "```"):
            self.assertNotIn(leaked, raw)

    def test_approval_buttons_still_work_with_bottom_note(self) -> None:
        svc, transport = _make_running_bot()
        res = svc.handle_teamup_event({
            "kind": "approval_required",
            "taskRef": "TASK-AP1",
            "status": "pending_approval",
            "requestId": "req-ap-1",
            "projectName": "Sample App",
            "title": "上线前审批",
        })
        self.assertTrue(res["sent"])
        last_el = res["card"]["elements"][-1]
        self.assertEqual(last_el["tag"], "action")
        self.assertEqual(len(last_el["actions"]), 3)
        self.assertEqual(transport.sent_cards[-1][2], res["card"])

    def test_turbo_double_card_suppression_and_non_turbo_preserved(self) -> None:
        svc, transport = _make_running_bot()

        skipped = svc.handle_teamup_event({
            "kind": "workbench_sync",
            "taskRef": "TASK-T1",
            "seq": 11,
            "approvalMode": "turbo",
            "meta": {"status": "ready_to_accept"},
        })
        self.assertEqual(skipped, {"ok": True, "sent": False, "reason": "turbo_auto_accept_pending"})
        self.assertEqual(len(transport.sent_cards), 0)

        # Direct kind with approvalMode nested in meta also skips.
        skipped_meta = svc.handle_teamup_event({
            "kind": "ready_to_accept",
            "taskRef": "TASK-T1B",
            "meta": {"approvalMode": "turbo"},
        })
        self.assertEqual(skipped_meta["reason"], "turbo_auto_accept_pending")

        # Final accepted card still arrives once (suppressed event did not poison dedup).
        final = svc.handle_teamup_event({
            "kind": "approval_decided",
            "taskRef": "TASK-T1",
            "title": "全自动改造",
            "meta": {"status": "accepted"},
        })
        self.assertTrue(final["sent"])
        self.assertIn("[已完成] 全自动改造", json.dumps(final["card"], ensure_ascii=False))

        # Turbo with autoAcceptError keeps the intermediate card.
        err_res = svc.handle_teamup_event({
            "kind": "workbench_sync",
            "taskRef": "TASK-T2",
            "seq": 12,
            "approvalMode": "turbo",
            "meta": {"status": "ready_to_accept", "autoAcceptError": "merge conflict"},
        })
        self.assertTrue(err_res["sent"])

        # Turbo with review_blocked status keeps the intermediate card.
        rb_res = svc.handle_teamup_event({
            "kind": "ready_to_accept",
            "taskRef": "TASK-T2B",
            "approvalMode": "turbo",
            "meta": {"status": "review_blocked"},
        })
        self.assertTrue(rb_res["sent"])

        for mode in ("auto", "strict"):
            for idx, m in enumerate(("auto", "strict"), start=1):
                if m != mode:
                    continue
                r = svc.handle_teamup_event({
                    "kind": "ready_to_accept",
                    "taskRef": f"TASK-{mode.upper()}",
                    "requestId": f"r-{m}-{idx}",
                    "approvalMode": mode,
                })
                self.assertTrue(r["sent"], r)
                self.assertIn("[待验收]", r["card"]["header"]["title"]["content"])

    def test_turbo_suppression_respects_turbo_auto_accept_eligible(self) -> None:
        svc, _ = _make_running_bot()
        for idx, ev in enumerate((
            {
                "kind": "workbench_sync", "taskRef": "TASK-ELIG-NEVER-0", "approvalMode": "turbo",
                "turboAutoAcceptEligible": False, "meta": {"status": "ready_to_accept"},
            },
            {
                "kind": "workbench_sync", "taskRef": "TASK-ELIG-NEVER-1", "approvalMode": "turbo",
                "meta": {"status": "ready_to_accept", "turboAutoAcceptEligible": False},
            },
        )):
            res = svc.handle_teamup_event(ev)
            self.assertTrue(res["sent"], res)
            self.assertIn("[待验收]", res["card"]["header"]["title"]["content"])

        # Missing flag keeps legacy True default; explicit True also suppresses.
        for idx, flag in enumerate((None, True)):
            ev = {
                "kind": "ready_to_accept",
                "taskRef": f"TASK-ELIG-YES-{idx}",
                "approvalMode": "turbo",
            }
            if flag is not None:
                ev["turboAutoAcceptEligible"] = flag
            res = svc.handle_teamup_event(ev)
            self.assertEqual(res, {"ok": True, "sent": False, "reason": "turbo_auto_accept_pending"})

    def test_workbench_sync_auto_accept_error_without_status_maps_ready_and_sends(self) -> None:
        svc, _ = _make_running_bot()
        ev = {
            "kind": "workbench_sync",
            "taskRef": "TASK-ERR-NOSTATUS",
            "approvalMode": "turbo",
            "meta": {"autoAcceptError": "merge conflict on src/a.py"},
        }
        self.assertEqual(_normalize_event(ev).kind, "ready_to_accept")
        res = svc.handle_teamup_event(ev)
        self.assertTrue(res["sent"], res)
        self.assertIn("[待验收]", res["card"]["header"]["title"]["content"])


class TestAutoAcceptSound(unittest.TestCase):
    def test_auto_accepted_events_play_ready_chime(self) -> None:
        cases = [
            {"kind": "artifact_accepted", "taskId": "T1", "meta": {"status": "accepted", "autoAccepted": True}},
            {"kind": "approval_decided", "taskId": "T2", "meta": {"status": "accepted", "autoAccepted": True}},
            {"kind": "artifact_accepted", "taskId": "T3", "meta": {"status": "accepted", "approvalMode": "turbo"}},
            {"kind": "approval_decided", "taskId": "T4", "meta": {"status": "accepted", "approvalMode": "turbo"}},
        ]
        for ev in cases:
            with self.subTest(ev=ev):
                self.assertEqual(classify_sound_event(ev), "ready")

    def test_manual_accept_without_auto_flag_stays_silent_and_existing_logic_kept(self) -> None:
        self.assertIsNone(classify_sound_event({
            "kind": "approval_decided", "meta": {"status": "accepted"},
        }))
        self.assertIsNone(classify_sound_event({
            "kind": "approval_decided", "meta": {"status": "accepted", "autoAccepted": False},
        }))
        self.assertIsNone(classify_sound_event({
            "kind": "approval_decided", "meta": {"status": "approved", "autoAccepted": True},
        }))
        self.assertIsNone(classify_sound_event({
            "kind": "workbench_sync", "meta": {"status": "accepted", "autoAccepted": True},
        }))
        self.assertEqual(classify_sound_event({
            "kind": "workbench_sync", "meta": {"status": "ready_to_accept"},
        }), "ready")
        self.assertEqual(classify_sound_event({
            "kind": "review_blocked", "meta": {},
        }), "attention")

    def test_turbo_ready_to_accept_silent_until_auto_accept_completes(self) -> None:
        turbo_ready = {
            "kind": "workbench_sync",
            "taskId": "T-TURBO-SND",
            "meta": {"status": "ready_to_accept", "approvalMode": "turbo"},
        }
        self.assertIsNone(classify_sound_event(turbo_ready))
        self.assertIsNone(classify_sound_event({
            "kind": "workbench_sync",
            "meta": {"status": "ready_to_accept", "approvalMode": "turbo", "turboAutoAcceptEligible": True},
        }))
        # Non-eligible or error turbo ready_to_accept is NOT silenced by the turbo-pending rule.
        self.assertEqual(classify_sound_event({
            "kind": "workbench_sync",
            "meta": {"status": "ready_to_accept", "approvalMode": "turbo", "turboAutoAcceptEligible": False},
        }), "ready")
        self.assertEqual(classify_sound_event({
            "kind": "workbench_sync",
            "meta": {"status": "ready_to_accept", "approvalMode": "turbo", "autoAcceptError": "merge conflict"},
        }), "attention")
        self.assertEqual(classify_sound_event({
            "kind": "workbench_sync",
            "meta": {"status": "ready_to_accept", "approvalMode": "auto"},
        }), "ready")
        # Top-level enriched turbo context suppresses intermediate ready_to_accept chime.
        self.assertIsNone(classify_sound_event({
            "kind": "workbench_sync",
            "taskId": "T-TURBO-TOP",
            "approvalMode": "turbo",
            "turboAutoAcceptEligible": True,
            "meta": {"status": "ready_to_accept"},
        }))
        self.assertEqual(classify_sound_event({
            "kind": "workbench_sync",
            "taskId": "T-TURBO-TOP",
            "approvalMode": "turbo",
            "turboAutoAcceptEligible": False,
            "meta": {"status": "ready_to_accept"},
        }), "ready")
        self.assertIsNone(classify_sound_event({
            "kind": "workbench_sync",
            "taskId": "T-TURBO-TOP",
            "approvalMode": "turbo",
            "turboAutoAcceptEligible": False,
            "meta": {"status": "ready_to_accept", "turboAutoAcceptEligible": True},
        }))

        # Full turbo auto-accept flow produces exactly one ready chime (at final completion).
        seq = [
            turbo_ready,
            {
                "kind": "approval_decided",
                "taskId": "T-TURBO-SND",
                "meta": {"status": "accepted", "approvalMode": "turbo", "autoAccepted": True},
            },
        ]
        self.assertEqual([classify_sound_event(ev) for ev in seq], [None, "ready"])

    def test_store_accept_events_carry_approval_mode_and_auto_accepted_meta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TeamUpStore(Path(tmp) / "teamup.sqlite3")
            pid = store.create_project(name="音效项目", workspace_path=str(Path(tmp) / "repo"))["project_id"]
            for mode, want_auto in (("turbo", True), ("strict", False)):
                run = store.create_run(
                    project_id=pid,
                    title=f"{mode} 任务",
                    scope="demo",
                    approval_mode=mode,
                    cards=[{"cardId": "c1", "title": "c1", "summary": "s", "paths": ["a.py"], "eligibleRoles": ["opencode"]}],
                )
                tref = run["taskRef"]
                with store._tx() as (conn, _):
                    conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE task_ref = ?", (tref,))
                events: list[dict] = []
                prev_hook = store._on_event
                store._on_event = lambda ev: (events.append(ev), prev_hook(ev) if prev_hook else None)
                try:
                    store.mark_run_accepted(tref, merge_result={"mergedCards": []})
                finally:
                    store._on_event = prev_hook
                dec = next(
                    e for e in events
                    if e.get("kind") == "approval_decided" and (e.get("meta") or {}).get("status") == "accepted"
                )
                self.assertEqual(dec["meta"]["approvalMode"], mode)
                self.assertIs(dec["meta"]["autoAccepted"], want_auto)
                self.assertEqual(classify_sound_event(dec), "ready" if want_auto else None)

            for mode, want_auto in (("turbo", True), ("auto", False)):
                run = store.create_run(
                    project_id=pid,
                    title=f"{mode} 产物",
                    scope="demo",
                    approval_mode=mode,
                    artifact_type="research",
                    cards=[{"cardId": "c1", "title": "c1", "summary": "s", "paths": ["a.md"], "eligibleRoles": ["opencode"]}],
                )
                tref = run["taskRef"]
                with store._tx() as (conn, _):
                    conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE task_ref = ?", (tref,))
                events = []
                prev_hook = store._on_event
                store._on_event = lambda ev: (events.append(ev), prev_hook(ev) if prev_hook else None)
                try:
                    with patch("teamupd.store.evaluate_artifact_acceptance", return_value={
                        "passed": True, "code": "accepted", "reasonZh": "产物验收通过",
                    }):
                        store.record_artifact_acceptance(tref, evidence={"summary": "report"})
                finally:
                    store._on_event = prev_hook
                acc = next(e for e in events if e.get("kind") == "artifact_accepted")
                self.assertEqual(acc["meta"]["approvalMode"], mode)
                self.assertIs(acc["meta"]["autoAccepted"], want_auto)
                self.assertEqual(classify_sound_event(acc), "ready" if want_auto else None)


class TestServerEventContextEnrichment(unittest.TestCase):
    def test_on_store_event_enriches_copy_without_mutating_original(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = TeamUpStore(Path(tmp) / "teamup.sqlite3")
            pid = store.create_project(name="真实项目", workspace_path=str(Path(tmp) / "repo"))["project_id"]
            run = store.create_run(
                project_id=pid,
                title="人类可读任务标题",
                scope="首行任务目标摘要\n第二行详细背景",
                approval_mode="turbo",
                cards=[
                    {"cardId": "c1", "title": "c1", "summary": "s1", "paths": ["src/a.py"], "eligibleRoles": ["opencode"]},
                    {"cardId": "c2", "title": "c2", "summary": "s2", "paths": ["src/b.py"], "eligibleRoles": ["kimicode"]},
                ],
            )
            tref = run["taskRef"]

            received: list[dict] = []

            class _FakeFeishu:
                def handle_teamup_event(self, ev: dict) -> dict:
                    received.append(ev)
                    return {"ok": True, "sent": False}

            app = TeamUpApp.__new__(TeamUpApp)
            app.store = store
            from teamupd.server import EventBroadcaster
            app.broadcaster = EventBroadcaster()
            app.sound_notifier = None
            app.feishu_bot = _FakeFeishu()
            app.terminal_notifier = None
            app._telemetry_summary_cache_lock = threading.Lock()
            app._telemetry_summary_cache = {}
            app._telemetry_summary_cache_gen = 0

            original = {
                "kind": "ready_to_accept",
                "taskId": tref,
                "projectId": pid,
                "text": "任务状态更新为 ready_to_accept",
                "meta": {"status": "ready_to_accept"},
            }
            snapshot = json.loads(json.dumps(original, ensure_ascii=False))
            app._on_store_event(original)

            self.assertEqual(original, snapshot)
            self.assertEqual(len(received), 1)
            fev = received[0]
            self.assertIsNot(fev, original)
            self.assertEqual(fev["projectName"], "真实项目")
            self.assertEqual(fev["title"], "人类可读任务标题")
            self.assertEqual(fev["goalSummary"], "首行任务目标摘要")
            self.assertEqual(fev["approvalMode"], "turbo")
            self.assertIn("完成卡数：", fev["participantsSummary"])

            # Store failures must not prevent Feishu dispatch.
            class _BrokenStore:
                def get_run_detail(self, ref):
                    raise RuntimeError("db locked")

                def get_project(self, pid):
                    raise RuntimeError("db locked")

            app.store = _BrokenStore()
            app._on_store_event(original)
            self.assertEqual(len(received), 2)
            self.assertIsNot(received[1], original)


class TestServerEventRoutingAndEligibility(unittest.TestCase):
    def _bare_app(self, *, store, feishu=None, term=None) -> TeamUpApp:
        from teamupd.server import EventBroadcaster

        app = TeamUpApp.__new__(TeamUpApp)
        app.store = store
        app.broadcaster = EventBroadcaster()
        app.sound_notifier = None
        app.feishu_bot = feishu
        app.terminal_notifier = term
        app._telemetry_summary_cache_lock = threading.Lock()
        app._telemetry_summary_cache = {}
        app._telemetry_summary_cache_gen = 0
        return app

    def test_terminal_notifier_called_with_original_ev_and_isolated_from_errors(self) -> None:
        class _Term:
            def __init__(self) -> None:
                self.seen: list[dict] = []

            def handle_event(self, ev: dict) -> None:
                self.seen.append(ev)

        term = _Term()
        app = self._bare_app(store=None, feishu=None, term=term)
        ev1 = {"kind": "workbench_sync", "taskId": "T-N1", "meta": {"status": "running"}}
        ev2 = {"kind": "custom_heartbeat", "meta": {}}
        app._on_store_event(ev1)
        app._on_store_event(ev2)
        self.assertEqual(len(term.seen), 2)
        self.assertIs(term.seen[0], ev1)
        self.assertIs(term.seen[1], ev2)

        class _BoomFeishu:
            _config = SimpleNamespace(enabled=True)
            _state = "running"

            def handle_teamup_event(self, ev: dict) -> dict:
                raise RuntimeError("feishu transport down")

        app.feishu_bot = _BoomFeishu()
        app._on_store_event(ev1)
        self.assertIs(term.seen[-1], ev1)

        class _BoomTerm:
            def handle_event(self, ev: dict) -> None:
                raise RuntimeError("webhook down")

        app.terminal_notifier = _BoomTerm()
        app._on_store_event(ev2)  # must not raise

    def test_feishu_enrichment_gated_by_running_state_and_subscribed_kind(self) -> None:
        class _CountingStore:
            def __init__(self) -> None:
                self.detail_calls = 0

            def get_run_detail(self, ref: str) -> dict:
                self.detail_calls += 1
                return {
                    "projectId": "p1", "title": "标题", "scope": "目标摘要",
                    "approvalMode": "turbo", "artifactType": "code",
                    "passedCount": 1, "totalCards": 1, "failedCount": 0,
                    "cards": [{"status": "passed"}],
                }

            def get_project(self, pid: str) -> dict:
                return {"name": "项目A"}

        class _RecFeishu:
            def __init__(self) -> None:
                self._config = SimpleNamespace(enabled=True)
                self._state = "running"
                self.evs: list[dict] = []

            def handle_teamup_event(self, ev: dict) -> dict:
                self.evs.append(ev)
                return {"ok": True, "sent": False}

        store = _CountingStore()
        feishu = _RecFeishu()
        app = self._bare_app(store=store, feishu=feishu, term=None)

        # Non-subscribed workbench_sync does not hit SQLite enrichment.
        app._on_store_event({"kind": "workbench_sync", "taskId": "T-G1", "meta": {"status": "running"}})
        self.assertEqual(store.detail_calls, 0)
        self.assertNotIn("turboAutoAcceptEligible", feishu.evs[-1])
        self.assertEqual(feishu.evs[-1]["meta"], {"status": "running"})

        # Subscribed event is enriched and computes turboAutoAcceptEligible.
        app._on_store_event({"kind": "ready_to_accept", "taskId": "T-G1", "meta": {"status": "ready_to_accept"}})
        self.assertEqual(store.detail_calls, 1)
        self.assertTrue(feishu.evs[-1]["turboAutoAcceptEligible"])
        self.assertEqual(feishu.evs[-1]["projectName"], "项目A")

        # workbench_sync with autoAcceptError (no status) is enriched too.
        app._on_store_event({
            "kind": "workbench_sync", "taskId": "T-G1", "meta": {"autoAcceptError": "merge conflict"},
        })
        self.assertEqual(store.detail_calls, 2)
        self.assertEqual(_normalize_event(feishu.evs[-1]).kind, "ready_to_accept")
        self.assertTrue(feishu.evs[-1]["turboAutoAcceptEligible"])

        # Stopped or disabled feishu skips enrichment but still forwards and never blocks terminal notify.
        term_calls: list[dict] = []
        app.terminal_notifier = SimpleNamespace(handle_event=lambda ev: term_calls.append(ev))
        feishu._state = "stopped"
        ev_stopped = {"kind": "ready_to_accept", "taskId": "T-G2", "meta": {"status": "ready_to_accept"}}
        app._on_store_event(ev_stopped)
        self.assertEqual(store.detail_calls, 2)
        self.assertEqual(feishu.evs[-1], ev_stopped)
        self.assertNotIn("turboAutoAcceptEligible", feishu.evs[-1])
        self.assertEqual(len(term_calls), 1)

        feishu._state = "running"
        feishu._config.enabled = False
        ev_disabled = {"kind": "ready_to_accept", "taskId": "T-G3", "meta": {"status": "ready_to_accept"}}
        app._on_store_event(ev_disabled)
        self.assertEqual(store.detail_calls, 2)
        self.assertEqual(feishu.evs[-1], ev_disabled)
        self.assertNotIn("turboAutoAcceptEligible", feishu.evs[-1])
        self.assertEqual(len(term_calls), 2)

    def test_turbo_auto_accept_eligible_matrix_and_real_store_pending_decisions(self) -> None:
        base_detail = {
            "projectId": "p1", "title": "t", "approvalMode": "turbo", "artifactType": "code",
            "passedCount": 2, "totalCards": 2, "failedCount": 0,
            "cards": [{"status": "passed"}, {"status": "passed"}],
        }

        class _StubStore:
            def __init__(self, detail: dict) -> None:
                self.detail = detail

            def get_run_detail(self, ref: str) -> dict:
                return self.detail

            def get_project(self, pid: str) -> dict:
                return {"name": "P"}

        app = self._bare_app(store=_StubStore(base_detail), feishu=None, term=None)
        self.assertTrue(app._enrich_feishu_event_context({"kind": "ready_to_accept", "taskId": "T1"})["turboAutoAcceptEligible"])
        for at in ("consult", "research"):
            app.store = _StubStore({**base_detail, "artifactType": at})
            self.assertTrue(app._enrich_feishu_event_context({"kind": "ready_to_accept", "taskId": "T1"})["turboAutoAcceptEligible"])

        import copy

        bad_variants = [
            {**base_detail, "approvalMode": "auto"},
            {**base_detail, "failedCount": 1},
            {**base_detail, "cards": [{"status": "passed"}, {"status": "failed_exhausted"}]},
            {**base_detail, "pendingDecisions": [{"decisionId": "d1"}]},
            {**base_detail, "artifactType": "controlled_op"},
            {**base_detail, "artifactType": "other"},
            {**base_detail, "salvaged": True},
            {
                **base_detail,
                "cards": [{"status": "passed", "delivery": {"salvaged": True}}, {"status": "passed"}],
            },
        ]
        for idx, detail in enumerate(bad_variants):
            with self.subTest(idx=idx):
                app.store = _StubStore(copy.deepcopy(detail))
                out = app._enrich_feishu_event_context({"kind": "ready_to_accept", "taskId": "T1"})
                self.assertIs(out["turboAutoAcceptEligible"], False)

        # Real store: all cards passed + turbo -> True unless _decisions_state_conn reports pending decisions.
        with tempfile.TemporaryDirectory() as tmp:
            store = TeamUpStore(Path(tmp) / "teamup.sqlite3")
            pid = store.create_project(name="P", workspace_path=str(Path(tmp) / "repo"))["project_id"]
            run = store.create_run(
                project_id=pid, title="turbo run", approval_mode="turbo",
                cards=[{"cardId": "c1", "title": "c1", "summary": "s", "paths": ["a.py"], "eligibleRoles": ["opencode"]}],
            )
            tref = run["taskRef"]
            with store._tx() as (conn, _):
                conn.execute("UPDATE tasks SET status = 'passed' WHERE run_id = ?", (run["runId"],))
                conn.execute("UPDATE runs SET status = 'ready_to_accept' WHERE run_id = ?", (run["runId"],))
            app.store = store
            out_true = app._enrich_feishu_event_context({"kind": "workbench_sync", "taskId": tref, "meta": {"status": "ready_to_accept"}})
            self.assertIs(out_true["turboAutoAcceptEligible"], True)
            with patch.object(store, "_decisions_state_conn", return_value=([{"decisionId": "d1"}], [])):
                out_pend = app._enrich_feishu_event_context({"kind": "workbench_sync", "taskId": tref, "meta": {"status": "ready_to_accept"}})
            self.assertIs(out_pend["turboAutoAcceptEligible"], False)


if __name__ == "__main__":
    unittest.main()
