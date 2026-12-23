"""Offline unit tests for v0.8.5 Feishu task cards context, turbo dedup, and auto-accept chime."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.feishu_bot import FeishuBotConfig, FeishuBotService, build_event_card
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
            "kind": "task_accepted", "taskRef": "TASK-8", "projectName": "SampleApp",
        })
        self.assertEqual(proj_only["header"]["title"]["content"], "[已完成] SampleApp")

    def test_raw_enum_conclusions_replaced_with_human_text(self) -> None:
        expected = {
            "ready_to_accept": "全部执行与检查已完成，待确认合并",
            "task_accepted": "已自动验收合入完成，无需手动操作",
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
            "projectName": "SampleApp",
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


if __name__ == "__main__":
    unittest.main()
