"""Offline unit tests for Feishu enterprise long-connection bot (v0.8.4)."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import unittest.mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.feishu_bot import (
    FeishuBotConfig,
    FeishuBotService,
    LarkOapiTransport,
    SUBSCRIBED_EVENTS,
    build_feishu_callbacks,
    parse_command,
    sanitize_feishu_text,
)
from teamupd.store import StoreError, TeamUpStore


class _FakeTransport:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.sent_cards: list[tuple[str, str, dict[str, object]]] = []
        self.sent_texts: list[tuple[str, str, str]] = []

    def start(self, *, on_message, on_card_action) -> tuple[bool, str]:  # type: ignore[no-untyped-def]
        del on_message, on_card_action
        self.started = True
        return True, "started"

    def stop(self) -> None:
        self.stopped = True

    def send_card(self, target_id: str, card: dict[str, object], *, receive_id_type: str = "chat_id") -> tuple[bool, str]:
        self.sent_cards.append((receive_id_type, target_id, card))
        return True, "sent"

    def send_text(self, target_id: str, text: str, *, receive_id_type: str = "chat_id") -> tuple[bool, str]:
        self.sent_texts.append((receive_id_type, target_id, text))
        return True, "sent"


class TestFeishuBot(unittest.TestCase):
    def test_empty_credentials_and_missing_lark_oapi_graceful_degradation(self) -> None:
        # 1) Empty credentials degrade cleanly without raising.
        cfg_empty = FeishuBotConfig.from_mapping({"enabled": True}, env={})
        svc_empty = FeishuBotService(cfg_empty)
        ok, reason = svc_empty.start()
        self.assertFalse(ok)
        self.assertEqual(reason, "missing_credentials")
        self.assertEqual(svc_empty.redacted_status()["state"], "disabled")

        # 2) Missing lark_oapi degrades cleanly to dependency_missing without uncaught exception.
        def _missing_importer(name: str) -> object:
            raise ModuleNotFoundError(f"No module named {name!r}")

        cfg_creds = FeishuBotConfig.from_mapping(
            {"enabled": True, "allowedOpenIds": ["ou_1"]},
            env={"TEAMUP_FEISHU_APP_ID": "cli_a1b2c3d4", "TEAMUP_FEISHU_APP_SECRET": "super_secret_xyz_999"},
        )
        transport = LarkOapiTransport(cfg_creds.app_id, cfg_creds.app_secret, importer=_missing_importer)
        svc_missing = FeishuBotService(cfg_creds, transport=transport)
        ok2, reason2 = svc_missing.start()
        self.assertFalse(ok2)
        self.assertEqual(reason2, "dependency_missing")
        self.assertEqual(svc_missing.redacted_status()["state"], "dependency_missing")

        # send_card / send_text also fail gracefully without throwing.
        self.assertEqual(transport.send_card("oc_1", {"header": {}}), (False, "dependency_missing"))
        self.assertEqual(transport.send_text("oc_1", "hi"), (False, "dependency_missing"))

    def test_redacted_status_and_config_load_never_leak_app_secret(self) -> None:
        secret = "feishu_very_secret_token_987654321"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = FeishuBotConfig(
                enabled=True,
                app_id="cli_abcdef123456",
                app_secret=secret,
                allowed_open_ids=("ou_alice",),
                allowed_chat_ids=("oc_team",),
                base_url="https://my-host.tail1234.ts.net/",
                rate_limit_per_min=15,
            )
            cfg.save(root)
            loaded = FeishuBotConfig.load(root, env={})
            self.assertEqual(loaded.app_id, "cli_abcdef123456")
            self.assertEqual(loaded.app_secret, secret)
            self.assertEqual(loaded.base_url, "https://my-host.tail1234.ts.net")
            self.assertEqual(loaded.rate_limit_per_min, 15)

            status = loaded.redacted_status(state="running")
            serialized = json.dumps(status, ensure_ascii=False)
            self.assertNotIn(secret, serialized)
            self.assertNotIn("appSecret", status)
            self.assertTrue(status["hasAppSecret"])
            self.assertTrue(status["whitelistConfigured"])

    def test_fail_closed_empty_whitelist_and_unauthorized_rejection(self) -> None:
        calls: list[str] = []
        transport = _FakeTransport()
        # Empty whitelist denies all inbound messages, card callbacks, and outbound push.
        cfg_none = FeishuBotConfig(enabled=True, app_id="cli_1", app_secret="sec_1")
        svc_none = FeishuBotService(
            cfg_none,
            transport=transport,
            callbacks={"status": lambda: calls.append("status") or "ok"},
        )
        self.assertTrue(svc_none.start()[0])
        r_msg = svc_none.handle_inbound_message({"open_id": "ou_any", "chat_id": "oc_any", "text": "/status"})
        self.assertFalse(r_msg["accepted"])
        self.assertEqual(r_msg["reason"], "unauthorized")
        r_card = svc_none.handle_card_action(
            {"open_id": "ou_any", "chat_id": "oc_any", "action": "approve", "target_id": "TASK-1"}
        )
        self.assertFalse(r_card["accepted"])
        self.assertEqual(r_card["reason"], "unauthorized")
        r_push = svc_none.handle_teamup_event({"kind": "ready_to_accept", "taskRef": "TASK-1"})
        self.assertFalse(r_push["sent"])
        self.assertEqual(r_push["reason"], "whitelist_empty")
        self.assertEqual(calls, [])

        # Non-empty whitelist rejects out-of-list open_id and out-of-list chat_id.
        cfg_wl = FeishuBotConfig(
            enabled=True,
            app_id="cli_1",
            app_secret="sec_1",
            allowed_open_ids=("ou_allowed",),
            allowed_chat_ids=("oc_allowed",),
        )
        svc_wl = FeishuBotService(
            cfg_wl,
            transport=transport,
            callbacks={"status": lambda: calls.append("status") or "healthy"},
        )
        self.assertTrue(svc_wl.start()[0])
        self.assertEqual(
            svc_wl.handle_inbound_message({"open_id": "ou_stranger", "chat_id": "oc_allowed", "text": "/status"})["reason"],
            "unauthorized",
        )
        self.assertEqual(
            svc_wl.handle_inbound_message({"open_id": "ou_allowed", "chat_id": "oc_other", "text": "/status"})["reason"],
            "unauthorized",
        )
        self.assertEqual(calls, [])
        ok_res = svc_wl.handle_inbound_message({"open_id": "ou_allowed", "chat_id": "oc_allowed", "text": "/status"})
        self.assertTrue(ok_res["ok"])
        self.assertEqual(calls, ["status"])

    def test_four_subscribed_events_redaction_and_deduplication(self) -> None:
        self.assertEqual(
            SUBSCRIBED_EVENTS,
            {"ready_to_accept", "approval_required", "review_blocked", "task_failed", "task_accepted"},
        )
        transport = _FakeTransport()
        cfg = FeishuBotConfig(
            enabled=True,
            app_id="cli_1",
            app_secret="sec_1",
            allowed_chat_ids=("oc_ops",),
            base_url="https://teamup.tailnet.ts.net",
        )
        svc = FeishuBotService(cfg, transport=transport)
        self.assertTrue(svc.start()[0])

        dirty_summary = (
            "结论含敏感值 sk-proj-1234567890abcdef "
            "cli_token=tok_secret_9999 "
            "Cookie: session=abc12345 "
            "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG\n-----END PRIVATE KEY-----\n"
            "```python\nprint('raw_source_code_leak')\n```\n"
            "第二行不应出现在首行结论"
        )
        for idx, kind in enumerate(sorted(SUBSCRIBED_EVENTS), start=1):
            ev = {
                "kind": kind,
                "taskRef": f"TASK-{idx}",
                "requestId": f"req-{idx}",
                "title": f"构建任务 sk-live-secret999999 {idx}",
                "summary": dirty_summary,
            }
            res1 = svc.handle_teamup_event(ev)
            self.assertTrue(res1["sent"])
            self.assertFalse(res1["deduplicated"])
            card_str = json.dumps(res1["card"], ensure_ascii=False)
            self.assertNotIn("sk-proj-1234567890abcdef", card_str)
            self.assertNotIn("sk-live-secret999999", card_str)
            self.assertNotIn("tok_secret_9999", card_str)
            self.assertNotIn("BEGIN PRIVATE KEY", card_str)
            self.assertNotIn("MIIEvQIBADANBgkqhkiG", card_str)
            self.assertNotIn("abc12345", card_str)
            self.assertNotIn("raw_source_code_leak", card_str)
            self.assertNotIn("第二行不应出现在首行结论", card_str)
            self.assertIn(f"https://teamup.tailnet.ts.net/?task=TASK-{idx}", card_str)

            # Exact duplicate (same kind, taskRef, requestId) is deduplicated.
            res_dup = svc.handle_teamup_event(ev)
            self.assertFalse(res_dup["sent"])
            self.assertTrue(res_dup["deduplicated"])

        # Real store code acceptance (approval_decided status=accepted) & artifact acceptance map to task_accepted
        # and deduplicate across event shapes for the same task, while non-accepted approval_decided is ignored.
        ignored = svc.handle_teamup_event({
            "kind": "approval_decided",
            "taskRef": "TASK-ACC-1",
            "text": "起跑已批准",
            "meta": {"status": "running", "outcome": "approved"},
        })
        self.assertFalse(ignored["sent"])
        self.assertEqual(ignored["reason"], "unsubscribed_event")

        acc_code = svc.handle_teamup_event({
            "kind": "approval_decided",
            "taskRef": "TASK-ACC-1",
            "text": "任务 TASK-ACC-1 验收合入完成",
            "meta": {"finalRequestId": "final-1", "status": "accepted", "outcome": "approved"},
        })
        self.assertTrue(acc_code["sent"])
        self.assertIn("[已完成] TASK-ACC-1", json.dumps(acc_code["card"], ensure_ascii=False))

        acc_dup = svc.handle_teamup_event({
            "kind": "workbench_sync",
            "taskRef": "TASK-ACC-1",
            "text": "已合入",
            "meta": {"status": "accepted"},
        })
        self.assertFalse(acc_dup["sent"])
        self.assertTrue(acc_dup["deduplicated"])

        acc_art = svc.handle_teamup_event({
            "kind": "artifact_accepted",
            "taskRef": "TASK-ACC-2",
            "text": "产物验收完成",
            "meta": {"artifactType": "doc", "status": "accepted"},
        })
        self.assertTrue(acc_art["sent"])
        self.assertIn("[已完成] TASK-ACC-2", json.dumps(acc_art["card"], ensure_ascii=False))

        self.assertEqual(len(transport.sent_cards), 7)

        # Unsubscribed event is ignored.
        r_unsub = svc.handle_teamup_event({"kind": "heartbeat_tick", "taskRef": "TASK-9"})
        self.assertFalse(r_unsub["sent"])
        self.assertEqual(r_unsub["reason"], "unsubscribed_event")

    def test_event_normalization_requires_task_and_current_approval_identity(self) -> None:
        cfg = FeishuBotConfig(
            enabled=True, app_id="cli_1", app_secret="secret", allowed_chat_ids=("oc_ops",),
            base_url="https://teamup.tailnet.ts.net",
        )
        svc = FeishuBotService(cfg, transport=_FakeTransport())
        self.assertTrue(svc.start()[0])
        meta = {"task_id": "TASK/a+b", "status": "pending_approval", "approvalId": "req-1", "roundSeq": 0}
        event = {"kind": "workbench_sync", "taskId": "  ", "text": "等待批准", "meta": meta}
        first = svc.handle_teamup_event(event)
        self.assertTrue(first["sent"])
        actions = first["card"]["elements"][-1]["actions"]
        self.assertEqual([button["value"]["targetId"] for button in actions[:2]], ["req-1", "req-1"])
        self.assertEqual(actions[-1]["url"], "https://teamup.tailnet.ts.net/?task=TASK%2Fa%2Bb")
        replay = {"kind": "approval_required", "taskRef": "TASK/a+b", "requestId": "req-1",
                  "status": "pending_approval", "roundSeq": 0}
        self.assertTrue(svc.handle_teamup_event(replay)["deduplicated"])
        self.assertTrue(svc.handle_teamup_event({**event, "meta": {**meta, "roundSeq": 1}})["sent"])

        for bad_event in (
            {"kind": "approval_required", "taskRef": "TASK-1", "requestId": "req-1"},
            {"kind": "approval_required", "taskRef": "TASK-2", "status": "pending_approval"},
            {"kind": "approval_required", "taskRef": "TASK-3", "status": "pending_approval", "requestId": "[REDACTED]"},
            {"kind": "ready_to_accept", "taskRef": "TASK-4", "status": "pending_approval", "requestId": "req-1"},
        ):
            with self.subTest(event=bad_event):
                result = svc.handle_teamup_event(bad_event)
                self.assertTrue(result["sent"])
                self.assertEqual(len(result["card"]["elements"][-1]["actions"]), 1)
        for event_id in ("evt-1", "evt-2"):
            result = svc.handle_teamup_event({"kind": "review_blocked", "id": event_id, "taskId": "  "})
            self.assertEqual(result, {"ok": False, "sent": False, "reason": "missing_task_ref"})

    def test_event_delivery_requires_successful_start_and_running_service(self) -> None:
        class FailingTransport(_FakeTransport):
            def start(self, **kwargs):
                return False, "start_failed"

        cfg = FeishuBotConfig(enabled=True, app_id="cli_1", app_secret="secret", allowed_chat_ids=("oc_ops",))
        event = {"kind": "review_blocked", "taskRef": "TASK-1"}
        inactive = {"ok": False, "sent": False, "reason": "disabled_or_not_running"}
        for config, transport in ((replace(cfg, enabled=False), _FakeTransport()), (cfg, FailingTransport())):
            with self.subTest(config_enabled=config.enabled):
                svc = FeishuBotService(config, transport=transport)
                self.assertFalse(svc.start()[0])
                self.assertEqual(svc.handle_teamup_event(event), inactive)
                self.assertEqual(transport.sent_cards, [])

        transport = _FakeTransport()
        svc = FeishuBotService(cfg, transport=transport)
        self.assertEqual(svc.handle_teamup_event(event), inactive)
        self.assertEqual(transport.sent_cards, [])
        self.assertTrue(svc.start()[0])
        svc.stop()
        self.assertEqual(svc.handle_teamup_event(event), inactive)
        self.assertEqual(transport.sent_cards, [])

    def test_card_callback_approve_reject_idempotency(self) -> None:
        actions: list[tuple[str, str, str]] = []
        cfg = FeishuBotConfig(
            enabled=True,
            app_id="cli_1",
            app_secret="sec_1",
            allowed_open_ids=("ou_owner",),
        )
        svc = FeishuBotService(
            cfg,
            transport=_FakeTransport(),
            callbacks={
                "approve": lambda tid, actor="": actions.append(("approve", tid, actor)) or f"approved {tid}",
                "reject": lambda tid, actor="": actions.append(("reject", tid, actor)) or f"rejected {tid}",
            },
        )
        self.assertTrue(svc.start()[0])
        r1 = svc.handle_card_action(
            {"open_id": "ou_owner", "action_id": "act-100", "action": "approve", "target_id": "TASK-10"}
        )
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["accepted"])
        # Duplicate action_id is ignored idempotently.
        r1_dup = svc.handle_card_action(
            {"open_id": "ou_owner", "action_id": "act-100", "action": "approve", "target_id": "TASK-10"}
        )
        self.assertTrue(r1_dup["deduplicated"])
        self.assertFalse(r1_dup["accepted"])

        r2 = svc.handle_card_action(
            {"open_id": "ou_owner", "action_id": "act-101", "action": "reject", "target_id": "TASK-11"}
        )
        self.assertTrue(r2["ok"])
        self.assertEqual(actions, [("approve", "TASK-10", "ou_owner"), ("reject", "TASK-11", "ou_owner")])

    def test_five_bidirectional_commands_dedup_and_rate_limiting(self) -> None:
        now = [1000.0]
        transport = _FakeTransport()
        invoked: list[tuple[str, tuple[object, ...]]] = []
        cfg = FeishuBotConfig(
            enabled=True,
            app_id="cli_1",
            app_secret="sec_1",
            allowed_open_ids=("ou_dev",),
            rate_limit_per_min=5,
        )
        svc = FeishuBotService(
            cfg,
            transport=transport,
            clock=lambda: now[0],
            callbacks={
                "status": lambda: invoked.append(("status", ())) or "status ok",
                "tasks": lambda: invoked.append(("tasks", ())) or "2 active tasks",
                "approve": lambda tid, actor="": invoked.append(("approve", (tid, actor))) or f"approved {tid}",
                "reject": lambda tid, actor="": invoked.append(("reject", (tid, actor))) or f"rejected {tid}",
                "dispatch": lambda proj, prompt, actor="": invoked.append(("dispatch", (proj, prompt, actor)))
                or f"dispatched {proj}",
            },
        )
        ok_start, _ = svc.start()
        self.assertTrue(ok_start)
        self.assertTrue(transport.started)

        cmds = [
            ("ev-1", "@_user_1 /status"),
            ("ev-2", "/tasks"),
            ("ev-3", "/approve TASK-1"),
            ("ev-4", "/reject TASK-2"),
            ("ev-5", "/dispatch proj-alpha fix unit tests"),
        ]
        for eid, txt in cmds:
            res = svc.handle_inbound_message({"event_id": eid, "open_id": "ou_dev", "chat_id": "oc_dm", "text": txt})
            self.assertTrue(res["ok"], f"failed for {txt}: {res}")
            self.assertTrue(res["accepted"])

        self.assertEqual(
            invoked,
            [
                ("status", ()),
                ("tasks", ()),
                ("approve", ("TASK-1", "ou_dev")),
                ("reject", ("TASK-2", "ou_dev")),
                ("dispatch", ("proj-alpha", "fix unit tests", "ou_dev")),
            ],
        )

        # Duplicate event_id is deduplicated (does not trigger callback).
        r_dup = svc.handle_inbound_message({"event_id": "ev-1", "open_id": "ou_dev", "text": "/status"})
        self.assertTrue(r_dup["deduplicated"])
        self.assertEqual(len(invoked), 5)

        # 6th command within 60s hits rate limit (limit=5).
        r_rl = svc.handle_inbound_message({"event_id": "ev-6", "open_id": "ou_dev", "text": "/status"})
        self.assertFalse(r_rl["accepted"])
        self.assertEqual(r_rl["reason"], "rate_limited")

        # After 61s window slides, next command succeeds.
        now[0] += 61.0
        r_after = svc.handle_inbound_message({"event_id": "ev-7", "open_id": "ou_dev", "text": "/status"})
        self.assertTrue(r_after["ok"])
        self.assertEqual(len(invoked), 6)

        # Verify parse_command & sanitize_feishu_text edge cases.
        self.assertIsNone(parse_command("hello world"))
        self.assertIn("error", parse_command("/approve") or {})
        self.assertNotIn("sk-secret12345678", sanitize_feishu_text("key sk-secret12345678"))
        svc.stop()
        self.assertTrue(transport.stopped)

    def test_security_hardening_redaction_base_url_dedup_and_bool_rl(self) -> None:
        # Multi-segment Cookie, JSON keys, env prefix, unclosed PEM & code fence.
        samples = [
            ("Cookie: a=1; session=secretval; token2=xyz999", ("secretval", "xyz999")),
            ('{"appSecret": "myjsonsec1", "cliToken": "myclitok2", "apiKey": "myapikey3"}', ("myjsonsec1", "myclitok2", "myapikey3")),
            ("TEAMUP_FEISHU_APP_SECRET=envsec456 db_pass=SuperSecret99", ("envsec456", "SuperSecret99")),
            ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n", ("MIIEowIBAAKCAQEA",)),
            ("```py\nsecret = 123\n", ("secret = 123",)),
        ]
        for raw, secrets_list in samples:
            cleaned = sanitize_feishu_text(raw)
            for sec in secrets_list:
                self.assertNotIn(sec, cleaned, (raw, cleaned))

        # baseUrl rejects userinfo, plain HTTP, quotes, and non-*.ts.net domains.
        for bad_url in (
            "https://user:pass@demo.tail000000.ts.net",
            "http://demo.tail000000.ts.net",
            "https://evil.example.com",
            'https://demo.tail000000.ts.net" onclick=alert(1)',
        ):
            c_bad = FeishuBotConfig.from_mapping({"baseUrl": bad_url})
            self.assertEqual(c_bad.base_url, "", bad_url)
        c_ok = FeishuBotConfig.from_mapping({"baseUrl": "https://demo.tail000000.ts.net", "rateLimitPerMin": True})
        self.assertEqual(c_ok.base_url, "https://demo.tail000000.ts.net")
        self.assertEqual(c_ok.rate_limit_per_min, 20)

        # redacted_status erases raw app_secret inside detail.
        c_sec = FeishuBotConfig.from_mapping({"appId": "cli_x123456", "appSecret": "baresecretvalue999"})
        st = c_sec.redacted_status(detail="err with baresecretvalue999")
        self.assertNotIn("baresecretvalue999", json.dumps(st))

        # Card buttons include unique actionId; empty action_id falls back to hash dedup; failed send does not lock dedup.
        from teamupd.feishu_bot import build_event_card
        card = build_event_card({"kind": "approval_required", "taskRef": "T-9", "requestId": "req-9",
                                 "status": "pending_approval"}, base_url="https://demo.tail000000.ts.net")
        action_btns = [el for el in card["elements"] if el.get("tag") == "action"][0]["actions"]
        self.assertTrue(action_btns[0]["value"]["actionId"].startswith("act-"))
        self.assertNotEqual(action_btns[0]["value"]["actionId"], action_btns[1]["value"]["actionId"])

        calls: list[str] = []
        fail_first = [True]

        class _FlakyTransport:
            def start(self, *, on_message=None, on_card_action=None):
                return True, "ok"

            def stop(self):
                return None

            def send_card(self, target_id, card, *, receive_id_type="chat_id"):
                if fail_first[0]:
                    return False, "network_down"
                return True, "ok"

            def send_text(self, target_id, text, *, receive_id_type="chat_id"):
                return True, "ok"

        cfg2 = FeishuBotConfig.from_mapping({
            "enabled": True,
            "appId": "cli_1",
            "appSecret": "sec_1",
            "allowedOpenIds": ["ou_1"],
            "allowedChatIds": ["oc_1"],
        })
        svc2 = FeishuBotService(cfg2, transport=_FlakyTransport(), callbacks={"approve": lambda tid, actor="": calls.append(tid) or "ok"})
        self.assertTrue(svc2.start()[0])
        r_fail = svc2.handle_teamup_event({"kind": "ready_to_accept", "taskRef": "T-10", "requestId": "r1"})
        self.assertFalse(r_fail["sent"])
        fail_first[0] = False
        r_retry = svc2.handle_teamup_event({"kind": "ready_to_accept", "taskRef": "T-10", "requestId": "r1"})
        self.assertTrue(r_retry["sent"])
        r_dup_ev = svc2.handle_teamup_event({"kind": "ready_to_accept", "taskRef": "T-10", "requestId": "r1"})
        self.assertTrue(r_dup_ev["deduplicated"])

        r_c1 = svc2.handle_card_action({"open_id": "ou_1", "chat_id": "oc_1", "action": "approve", "target_id": "T-10"})
        r_c2 = svc2.handle_card_action({"open_id": "ou_1", "chat_id": "oc_1", "action": "approve", "target_id": "T-10"})
        self.assertTrue(r_c1["accepted"])
        self.assertTrue(r_c2["deduplicated"])
        self.assertEqual(calls, ["T-10"])

    def test_post_fix_audit_redaction_url_dedup_ttl_and_inflight(self) -> None:
        # P1-3: Authorization Basic/Token, JSON Authorization/Cookie, standalone secret, spaced quoted values, PEM hyphen.
        samples = [
            ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
            ('{"Authorization": "Basic dXNlcjpwYXNz"}', "dXNlcjpwYXNz"),
            ("Authorization: Token tok_abc12345", "tok_abc12345"),
            ('{"Cookie": "sid=123456; app_secret=xyz999"}', "sid=123456"),
            ('{"password": "my secret pass"}', "secret pass"),
            ('client_secret=super_cs_val webhook_secret=wh_val jwt_secret=jwt_val secret=bare_s_val', "bare_s_val"),
            ("-----BEGIN AGE-SECRET-KEY-----\nAGE-SECRET-KEY-1ABCDEFGH", "AGE-SECRET-KEY-1ABCDEFGH"),
        ]
        for raw, secret in samples:
            cleaned = sanitize_feishu_text(raw, max_len=500)
            self.assertNotIn(secret, cleaned, f"{raw!r} -> {cleaned!r}")

        # P2-10: _normalize_base_url rejects empty userinfo, query, fragment, backslash, control chars, port 0.
        for bad_url in (
            "https://@demo.tail000000.ts.net",
            "https://demo.tail000000.ts.net?",
            "https://demo.tail000000.ts.net#",
            "https://demo.tail000000.ts.net\\foo",
            "https://demo.tail000000.ts.net:0",
            "https://demo.tail000000.ts.net:70000",
            "https://demo.tail000000.ts.net\x01",
        ):
            self.assertEqual(FeishuBotConfig.from_mapping({"baseUrl": bad_url}).base_url, "", bad_url)

        # P1-4: fallback dedup expires after 60s TTL; invalid/rate-limited calls do not poison valid action_id.
        now = [500.0]
        calls: list[str] = []
        cfg = FeishuBotConfig.from_mapping({
            "enabled": True,
            "appId": "cli_1",
            "appSecret": "sec_1",
            "allowedOpenIds": ["ou_1"],
            "allowedChatIds": ["oc_1"],
            "rateLimitPerMin": 1,
        })
        svc = FeishuBotService(
            cfg,
            transport=_FakeTransport(),
            clock=lambda: now[0],
            callbacks={
                "status": lambda: calls.append("status") or "ok",
                "approve": lambda tid, actor="": calls.append(f"approve:{tid}") or "ok",
            },
        )
        # Malformed card action must NOT consume action_id
        self.assertTrue(svc.start()[0])
        r_bad = svc.handle_card_action({"open_id": "ou_1", "chat_id": "oc_1", "action_id": "act-reuse", "action": "bogus", "target_id": "T-1"})
        self.assertEqual(r_bad["reason"], "invalid_card_action")
        # Valid call with same action_id succeeds
        r_ok = svc.handle_card_action({"open_id": "ou_1", "chat_id": "oc_1", "action_id": "act-reuse", "action": "approve", "target_id": "T-1"})
        self.assertTrue(r_ok["ok"])
        # Rate-limited call with new action_id must NOT poison it
        r_rl = svc.handle_card_action({"open_id": "ou_1", "chat_id": "oc_1", "action_id": "act-rl", "action": "approve", "target_id": "T-2"})
        self.assertEqual(r_rl["reason"], "rate_limited")
        now[0] += 61.0
        r_after_rl = svc.handle_card_action({"open_id": "ou_1", "chat_id": "oc_1", "action_id": "act-rl", "action": "approve", "target_id": "T-2"})
        self.assertTrue(r_after_rl["ok"])
        # Fallback message dedup expires after 60s
        now[0] += 61.0
        self.assertTrue(svc.handle_inbound_message({"open_id": "ou_1", "chat_id": "oc_1", "text": "/status"})["ok"])
        self.assertTrue(svc.handle_inbound_message({"open_id": "ou_1", "chat_id": "oc_1", "text": "/status"})["deduplicated"])
        now[0] += 61.0
        self.assertTrue(svc.handle_inbound_message({"open_id": "ou_1", "chat_id": "oc_1", "text": "/status"})["ok"])

        # P1-5: concurrent handle_teamup_event deduplicates via _event_inflight.
        entered = threading.Event()
        release = threading.Event()
        sent_count = [0]

        class _SlowTransport:
            def start(self, *, on_message=None, on_card_action=None):
                return True, "ok"
            def stop(self):
                return None
            def send_card(self, target_id, card, *, receive_id_type="chat_id"):
                entered.set()
                release.wait(timeout=2.0)
                sent_count[0] += 1
                return True, "ok"
            def send_text(self, target_id, text, *, receive_id_type="chat_id"):
                return True, "ok"

        svc3 = FeishuBotService(cfg, transport=_SlowTransport())
        self.assertTrue(svc3.start()[0])
        ev = {"kind": "ready_to_accept", "taskRef": "T-RACE", "requestId": "req-race"}
        res1: list[dict] = []
        t1 = threading.Thread(target=lambda: res1.append(svc3.handle_teamup_event(ev)))
        t1.start()
        self.assertTrue(entered.wait(timeout=2.0))
        res2 = svc3.handle_teamup_event(ev)
        self.assertTrue(res2["deduplicated"])
        release.set()
        t1.join(timeout=2.0)
        self.assertTrue(res1[0]["sent"])
        self.assertEqual(sent_count[0], 1)

        # P2-13: _last_error surfaced in redacted_status.
        svc3._transport._last_error = "ws_loop_failed:RuntimeError"
        self.assertIn("ws_loop_failed:RuntimeError", svc3.redacted_status()["detail"])

        # P2-11: save refuses symlink target.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real = root / "real.json"
            real.write_text("{}", encoding="utf-8")
            link = root / "feishu_bot.json"
            try:
                link.symlink_to(real)
            except OSError:
                pass
            else:
                with self.assertRaises(ValueError):
                    cfg.save(root)

    def test_review_blocked_distinct_review_ids_same_epoch_both_sent(self) -> None:
        transport = _FakeTransport()
        cfg = FeishuBotConfig(
            enabled=True, app_id="cli_1", app_secret="sec_1", allowed_chat_ids=("oc_ops",),
        )
        svc = FeishuBotService(cfg, transport=transport)
        self.assertTrue(svc.start()[0])
        base = {"kind": "review_blocked", "taskRef": "TASK-R1", "notifyEpoch": 1, "roundSeq": 2}
        r1 = svc.handle_teamup_event({**base, "reviewId": "rev-001"})
        r2 = svc.handle_teamup_event({**base, "reviewId": "rev-002"})
        dup = svc.handle_teamup_event({**base, "reviewId": "rev-001"})
        self.assertTrue(r1["sent"])
        self.assertTrue(r2["sent"])
        self.assertFalse(r2["deduplicated"])
        self.assertTrue(dup["deduplicated"])
        self.assertEqual(len(transport.sent_cards), 2)

    def test_disabled_or_stopped_blocks_inbound_card_and_reply(self) -> None:
        calls: list[str] = []
        payload_msg = {"open_id": "ou_1", "chat_id": "oc_1", "event_id": "ev-x", "text": "/status"}
        payload_card = {
            "open_id": "ou_1", "chat_id": "oc_1", "action_id": "act-x",
            "action": "approve", "target_id": "req-x",
        }
        callbacks = {
            "status": lambda: calls.append("status") or "ok",
            "approve": lambda tid, actor="": calls.append(f"approve:{tid}") or "ok",
        }
        cfg = FeishuBotConfig(
            enabled=True, app_id="cli_1", app_secret="sec_1",
            allowed_open_ids=("ou_1",), allowed_chat_ids=("oc_1",),
        )

        for mode in ("unstarted", "disabled", "stopped"):
            with self.subTest(mode=mode):
                transport = _FakeTransport()
                svc = FeishuBotService(replace(cfg, enabled=mode != "disabled"), transport=transport, callbacks=callbacks)
                if mode != "unstarted":
                    svc.start()
                if mode == "disabled":
                    svc._state = "running"
                if mode == "stopped":
                    svc.stop()
                    transport.sent_texts.clear()
                    transport.sent_cards.clear()

                r_msg = svc.handle_inbound_message(dict(payload_msg))
                r_card = svc.handle_card_action(dict(payload_card))
                self.assertFalse(r_msg["accepted"])
                self.assertFalse(r_msg["ok"])
                self.assertFalse(r_card["accepted"])
                self.assertFalse(r_card["ok"])
                svc._reply_text(chat_id="oc_1", open_id="ou_1", text="direct reply")
                self.assertEqual(transport.sent_texts, [])
                self.assertEqual(transport.sent_cards, [])
        self.assertEqual(calls, [])

    def test_approval_toctou_expected_status_pending_approval_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")
            created1 = store.create_run(
                project_id="proj-default", title="TOCTOU reject", scope="s",
                cards=[{"cardId": "c1", "title": "t", "summary": "s", "paths": []}],
                artifact_type="consult", approval_mode="strict", request_id="req-toctou-rej",
            )
            tref1 = created1["taskRef"]
            real_cancel = store.cancel_run

            def racing_cancel(ref, runtime=None, **kwargs):
                store.approve_run(ref, expected_status="pending_approval")
                return real_cancel(ref, runtime=runtime, **kwargs)

            class _Sched:
                def __init__(self) -> None:
                    self.wakes = 0
                def wake(self) -> None:
                    self.wakes += 1

            sched = _Sched()
            with unittest.mock.patch.object(store, "cancel_run", side_effect=racing_cancel):
                cbs = build_feishu_callbacks(store, scheduler=sched)
                res_rej = cbs["reject"]("req-toctou-rej", task_ref=tref1)
            self.assertFalse(res_rej["ok"])
            self.assertIn("状态已变更", res_rej["message"])
            self.assertEqual(store.get_run_detail(tref1)["status"], "running")

            with self.assertRaises(StoreError) as ctx:
                store.cancel_run("req-toctou-rej", expected_status="pending_approval", prune=False)
            self.assertEqual(ctx.exception.code, "invalid_run_state")
            self.assertEqual(ctx.exception.status, 409)

            created2 = store.create_run(
                project_id="proj-default", title="TOCTOU approve", scope="s",
                cards=[{"cardId": "c1", "title": "t", "summary": "s", "paths": []}],
                artifact_type="consult", approval_mode="strict", request_id="req-toctou-app",
            )
            tref2 = created2["taskRef"]
            real_approve = store.approve_run

            def racing_approve(ref, **kwargs):
                store.cancel_run(ref, reason="web_cancel", prune=False)
                return real_approve(ref, **kwargs)

            with unittest.mock.patch.object(store, "approve_run", side_effect=racing_approve):
                cbs2 = build_feishu_callbacks(store, scheduler=sched)
                res_app = cbs2["approve"]("req-toctou-app", task_ref=tref2)
            self.assertFalse(res_app["ok"])
            self.assertEqual(store.get_run_detail(tref2)["status"], "cancelled")
            self.assertEqual(sched.wakes, 0)

            with self.assertRaises(StoreError) as ctx2:
                store.approve_run("req-toctou-app", expected_status="pending_approval")
            self.assertEqual(ctx2.exception.code, "invalid_run_state")
            self.assertEqual(ctx2.exception.status, 409)


    def test_p1_2_dispatch_prompt_verbatim_and_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")
            project = store.create_project(name="P12", workspace_path=str(Path(td) / "repo"))
            pid = project["project_id"]
            cbs = build_feishu_callbacks(store)
            cfg = FeishuBotConfig(
                enabled=True, app_id="cli_p12", app_secret="sec",
                allowed_open_ids=("ou_1",), rate_limit_per_min=60,
            )
            svc = FeishuBotService(cfg, transport=_FakeTransport(), callbacks=cbs)
            self.assertTrue(svc.start()[0])

            tail = "DO NOT edit app.py"
            body = (
                "实现登录页改造，保留围栏代码原样：\n```python\ndef hello():\n    return 1\n```\n"
                + "补充说明：执行端必须遵守完整上下文约束。\n" * 40
                + tail
            )
            self.assertGreater(len(body), 510)
            res = svc.handle_inbound_message({
                "message_id": "om_p12_1", "open_id": "ou_1", "text": f"/dispatch {pid} {body}",
            })
            self.assertTrue(res["ok"], res)
            runs = store.list_runs()
            self.assertEqual(len(runs), 1)
            detail = store.get_run_detail(runs[0]["taskRef"])
            self.assertEqual(detail["scope"], body)
            self.assertTrue(detail["scope"].endswith(tail))
            self.assertEqual(detail["cards"][0]["summary"], body)
            self.assertIn("```python", detail["scope"])

            # Over-limit, real secret patterns, and unsafe control chars must be rejected without creating runs.
            for idx, bad_prompt in enumerate((
                "x" * 4001,
                "帮我配置 sk-proj-1234567890abcdef 到环境变量",
                "使用 api_key=mysecretvalue123 调用接口",
                "包含控制字符\x00或\x07响铃",
            )):
                bad = svc.handle_inbound_message({
                    "message_id": f"om_bad_{idx}", "open_id": "ou_1", "text": f"/dispatch {pid} {bad_prompt}",
                })
                self.assertFalse(bad["ok"], bad)
                self.assertEqual(len(store.list_runs()), 1)
            direct = cbs["dispatch"](pid, "请使用 token=tok_live_123456789 访问")
            self.assertFalse(direct["ok"])
            self.assertEqual(len(store.list_runs()), 1)

    def test_p1_3_cross_restart_request_id_dedup_after_reject(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")
            store.set_setting("approval_policy", "strict")
            project = store.create_project(name="P13", workspace_path=str(Path(td) / "repo"))
            pid = project["project_id"]
            cfg = FeishuBotConfig(
                enabled=True, app_id="cli_p13", app_secret="sec",
                allowed_open_ids=("ou_1",), rate_limit_per_min=60,
            )

            class _Sched:
                def __init__(self) -> None:
                    self.wakes = 0
                def wake(self) -> None:
                    self.wakes += 1

            sched1 = _Sched()
            svc1 = FeishuBotService(
                cfg, transport=_FakeTransport(), callbacks=build_feishu_callbacks(store, scheduler=sched1),
            )
            self.assertTrue(svc1.start()[0])
            cmd = f"/dispatch {pid} 重构鉴权模块并保持接口兼容"
            r1 = svc1.handle_inbound_message({"message_id": "om_stable_1", "event_id": "ev_stable_1", "open_id": "ou_1", "text": cmd})
            self.assertTrue(r1["ok"], r1)
            self.assertEqual(len(store.list_runs()), 1)
            self.assertEqual(sched1.wakes, 1)
            ref = store.list_runs()[0]["taskRef"]
            req_id = store.get_run_detail(ref)["startRequestId"]

            # Reject/cancel the task, then rebuild service (restart clears in-memory action dedup).
            rejected = svc1._callbacks["reject"](req_id)
            self.assertTrue(rejected["ok"], rejected)
            self.assertEqual(store.get_run_detail(ref)["status"], "cancelled")
            svc1.stop()

            sched2 = _Sched()
            svc2 = FeishuBotService(
                cfg, transport=_FakeTransport(), callbacks=build_feishu_callbacks(store, scheduler=sched2),
            )
            self.assertTrue(svc2.start()[0])
            replay = svc2.handle_inbound_message({
                "message_id": "om_stable_1", "event_id": "ev_stable_1", "open_id": "ou_1", "text": cmd,
            })
            self.assertTrue(replay["ok"], replay)
            self.assertIn("不重复建单", replay["reply"])
            self.assertEqual(len(store.list_runs()), 1)
            self.assertEqual(sched2.wakes, 0)

            # Event_id-only identity also survives restart dedup; new message_id with same body creates new run.
            ev_only = {"event_id": "ev_only_1", "open_id": "ou_1", "text": cmd}
            self.assertTrue(svc2.handle_inbound_message(ev_only)["ok"])
            self.assertEqual(len(store.list_runs()), 2)
            open_run = next(r for r in store.list_runs() if r["phase"] != "cancelled")
            store.cancel_run(open_run["taskRef"], reason="cleanup_for_fresh_msg")
            svc2.stop()

            svc3 = FeishuBotService(
                cfg, transport=_FakeTransport(), callbacks=build_feishu_callbacks(store, scheduler=sched2),
            )
            self.assertTrue(svc3.start()[0])
            self.assertTrue(svc3.handle_inbound_message(dict(ev_only))["ok"])
            self.assertEqual(len(store.list_runs()), 2)

            fresh_msg = svc3.handle_inbound_message({
                "message_id": "om_stable_2", "event_id": "ev_stable_2", "open_id": "ou_1", "text": cmd,
            })
            self.assertTrue(fresh_msg["ok"], fresh_msg)
            self.assertEqual(len(store.list_runs()), 3)

    def test_p1_4_async_ws_failure_marks_failed_and_blocks_traffic(self) -> None:
        cfg = FeishuBotConfig(
            enabled=True, app_id="cli_p14", app_secret="sec",
            allowed_open_ids=("ou_1",), allowed_chat_ids=("oc_1",),
        )
        callbacks = {
            "status": lambda: "ok",
            "approve": lambda tid, actor="": "ok",
        }

        # Case 1: transport invokes on_failure synchronously before start() returns True.
        class _SyncFailTransport(_FakeTransport):
            def start(self, *, on_message, on_card_action, on_failure=None, on_exit=None):
                super().start(on_message=on_message, on_card_action=on_card_action)
                if on_failure is not None:
                    on_failure("ws_loop_failed:RuntimeError")
                return True, "started"

        svc_sync = FeishuBotService(cfg, transport=_SyncFailTransport(), callbacks=callbacks)
        self.assertFalse(svc_sync.start()[0])
        self.assertEqual(svc_sync.redacted_status()["state"], "failed")

        # Case 2: real LarkOapiTransport background ws.Client.start() raises RuntimeError after running.
        import types
        ws_entered = threading.Event()
        ws_release = threading.Event()

        class _BoomWS:
            def __init__(self, *args, **kwargs) -> None:
                pass
            def start(self) -> None:
                ws_entered.set()
                ws_release.wait(timeout=3.0)
                raise RuntimeError("simulated ws crash")
            def stop(self) -> None:
                pass

        class _SdkBuilder:
            def app_id(self, *a): return self
            def app_secret(self, *a): return self
            def build(self): return object()

        fake_lark = types.SimpleNamespace(
            Client=types.SimpleNamespace(builder=lambda: _SdkBuilder()),
            EventDispatcherHandler=types.SimpleNamespace(builder=lambda *a, **k: types.SimpleNamespace(build=lambda: object())),
            ws=types.SimpleNamespace(Client=_BoomWS),
        )
        transport = LarkOapiTransport(cfg.app_id, cfg.app_secret, importer=lambda name: fake_lark)
        svc = FeishuBotService(cfg, transport=transport, callbacks=callbacks)
        self.assertTrue(svc.start()[0])
        self.assertTrue(ws_entered.wait(timeout=2.0))
        self.assertEqual(svc.redacted_status()["state"], "running")
        ws_release.set()

        deadline = threading.Event()
        for _ in range(100):
            if svc.redacted_status()["state"] == "failed":
                break
            deadline.wait(0.02)
        status = svc.redacted_status()
        self.assertEqual(status["state"], "failed")
        self.assertIn("ws_loop_failed:RuntimeError", status["detail"])

        inactive = {"ok": False, "sent": False, "reason": "disabled_or_not_running"}
        self.assertEqual(svc.handle_teamup_event({"kind": "ready_to_accept", "taskRef": "TASK-1"}), inactive)
        r_msg = svc.handle_inbound_message({"open_id": "ou_1", "message_id": "m-fail", "text": "/status"})
        self.assertFalse(r_msg["accepted"])
        self.assertFalse(r_msg["ok"])
        r_card = svc.handle_card_action({"open_id": "ou_1", "action_id": "a-fail", "action": "approve", "target_id": "T-1"})
        self.assertFalse(r_card["accepted"])
        self.assertFalse(r_card["ok"])

    def test_p2_1_stop_barrier_no_deadlock_and_rolls_back_inflight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")
            project = store.create_project(name="P21", workspace_path=str(Path(td) / "repo"))
            pid = project["project_id"]
            cfg = FeishuBotConfig(
                enabled=True, app_id="cli_p21", app_secret="sec",
                allowed_open_ids=("ou_1",), rate_limit_per_min=60,
            )
            callbacks = build_feishu_callbacks(store)

            for kind in ("message", "card"):
                svc = FeishuBotService(cfg, transport=_FakeTransport(), callbacks=callbacks)
                self.assertTrue(svc.start()[0])
                orig_remember = svc._remember_action_id
                entered = threading.Event()
                release = threading.Event()

                def gated_remember(dedup_id, *, ttl_sec=None, _orig=orig_remember, _entered=entered, _release=release):
                    added = _orig(dedup_id, ttl_sec=ttl_sec)
                    _entered.set()
                    _release.wait(timeout=5.0)
                    return added

                svc._remember_action_id = gated_remember  # type: ignore[method-assign]
                results: list[dict] = []
                if kind == "message":
                    payload = {"open_id": "ou_1", "message_id": f"m-barrier-{id(svc)}", "text": f"/dispatch {pid} 屏障测试需求"}
                    target = lambda: results.append(svc.handle_inbound_message(payload))
                else:
                    payload = {"open_id": "ou_1", "action_id": f"act-barrier-{id(svc)}", "action": "approve", "target_id": "req-x"}
                    target = lambda: results.append(svc.handle_card_action(payload))

                worker = threading.Thread(target=target)
                worker.start()
                self.assertTrue(entered.wait(timeout=2.0))

                # Main thread calls stop() while worker is blocked inside _remember_action_id: must not deadlock.
                before_runs = len(store.list_runs())
                svc.stop()
                self.assertEqual(svc.redacted_status()["state"], "stopped")
                release.set()
                worker.join(timeout=3.0)
                self.assertFalse(worker.is_alive(), f"{kind} worker stuck")
                self.assertFalse(results[0]["accepted"], results)
                self.assertFalse(results[0]["ok"])
                self.assertEqual(results[0]["reason"], "disabled_or_not_running")
                self.assertEqual(len(store.list_runs()), before_runs)

            # Restarting a fresh generation on the same service still works normally.
            svc_new = FeishuBotService(cfg, transport=_FakeTransport(), callbacks=callbacks)
            self.assertTrue(svc_new.start()[0])
            self.assertTrue(svc_new.handle_inbound_message({
                "open_id": "ou_1", "message_id": "m-after-restart", "text": f"/dispatch {pid} 重启后正常建单",
            })["ok"])
            self.assertEqual(len(store.list_runs()), 1)


    @staticmethod
    def _fake_lark_sdk(ws_cls):
        import types

        class _SdkBuilder:
            def app_id(self, *a): return self
            def app_secret(self, *a): return self
            def build(self): return object()

        return types.SimpleNamespace(
            Client=types.SimpleNamespace(builder=lambda: _SdkBuilder()),
            EventDispatcherHandler=types.SimpleNamespace(
                builder=lambda *a, **k: types.SimpleNamespace(build=lambda: object())
            ),
            ws=types.SimpleNamespace(Client=ws_cls),
        )

    def test_ws_restart_clears_stale_error_and_offline_sdk_stays_running(self) -> None:
        cfg = FeishuBotConfig(enabled=True, app_id="cli_r1", app_secret="sec_r1", allowed_open_ids=("ou_1",))
        release_1 = threading.Event()
        entered_1 = threading.Event()

        class _BoomFirstWS:
            def __init__(self, *a, **k) -> None:
                pass
            def start(self) -> None:
                entered_1.set()
                release_1.wait(timeout=3.0)
                raise RuntimeError("first_round_crash")
            def stop(self) -> None:
                pass

        transport = LarkOapiTransport(cfg.app_id, cfg.app_secret, importer=lambda name: self._fake_lark_sdk(_BoomFirstWS))
        svc = FeishuBotService(cfg, transport=transport)
        self.assertTrue(svc.start()[0])
        self.assertTrue(entered_1.wait(timeout=2.0))
        release_1.set()
        for _ in range(100):
            if svc.redacted_status()["state"] == "failed":
                break
            threading.Event().wait(0.02)
        self.assertEqual(svc.redacted_status()["state"], "failed")
        self.assertIn("ws_loop_failed:RuntimeError", svc.redacted_status()["detail"])

        svc.stop()
        transport._lark = self._fake_lark_sdk(
            type("_IdleWS", (), {
                "__init__": lambda self, *a, **k: None,
                "start": lambda self: None,
                "stop": lambda self: None,
            })
        )
        ok, reason = svc.start()
        self.assertTrue(ok, reason)
        self.assertEqual(svc.redacted_status()["state"], "running")
        self.assertNotIn("ws_loop_failed", svc.redacted_status()["detail"])
        threading.Event().wait(0.05)
        self.assertEqual(svc.redacted_status()["state"], "running")
        svc.stop()

    def test_stop_start_while_old_thread_alive_creates_isolated_generation(self) -> None:
        cfg = FeishuBotConfig(enabled=True, app_id="cli_r2", app_secret="sec_r2", allowed_open_ids=("ou_1",))
        ev_old_entered = threading.Event()
        ev_old_release = threading.Event()
        ev_new_entered = threading.Event()
        ev_new_release = threading.Event()
        instances: list[object] = []

        class _OldWS:
            def __init__(self, *a, **k) -> None:
                instances.append(self)
            def start(self) -> None:
                if len(instances) == 1:
                    ev_old_entered.set()
                    ev_old_release.wait(timeout=3.0)
                    raise RuntimeError("stale_old_thread_error")
                ev_new_entered.set()
                ev_new_release.wait(timeout=3.0)
                raise ValueError("new_generation_crash")
            def stop(self) -> None:
                pass

        transport = LarkOapiTransport(cfg.app_id, cfg.app_secret, importer=lambda name: self._fake_lark_sdk(_OldWS))
        svc = FeishuBotService(cfg, transport=transport)
        self.assertTrue(svc.start()[0])
        self.assertTrue(ev_old_entered.wait(timeout=2.0))
        old_thread = transport._ws_thread
        old_ws_client = transport._ws_client

        svc.stop()
        self.assertTrue(old_thread.is_alive())
        ok, reason = svc.start()
        self.assertTrue(ok)
        self.assertEqual(reason, "started")
        self.assertIsNot(transport._ws_thread, old_thread)
        self.assertIsNot(transport._ws_client, old_ws_client)
        self.assertTrue(ev_new_entered.wait(timeout=2.0))

        ev_old_release.set()
        old_thread.join(timeout=2.0)
        self.assertFalse(old_thread.is_alive())
        threading.Event().wait(0.05)
        self.assertEqual(svc.redacted_status()["state"], "running")
        self.assertNotIn("ws_loop_failed", svc.redacted_status()["detail"])

        ev_new_release.set()
        for _ in range(100):
            if svc.redacted_status()["state"] == "failed":
                break
            threading.Event().wait(0.02)
        status = svc.redacted_status()
        self.assertEqual(status["state"], "failed")
        self.assertIn("ws_loop_failed:ValueError", status["detail"])

    def test_p1_2_stale_callbacks_rejected_without_polluting_dedup(self) -> None:
        class _RecordingTransport(_FakeTransport):
            def __init__(self) -> None:
                super().__init__()
                self.messages = []
                self.cards = []

            def start(self, *, on_message, on_card_action):  # type: ignore[no-untyped-def]
                self.messages.append(on_message)
                self.cards.append(on_card_action)
                return super().start(on_message=on_message, on_card_action=on_card_action)

        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")
            pid_msg = store.create_project(name="P12Msg", workspace_path=str(Path(td) / "repo-msg"))["project_id"]
            pid_card = store.create_project(name="P12Card", workspace_path=str(Path(td) / "repo-card"))["project_id"]
            approval_run = store.create_run(
                project_id=pid_card, title="待审批任务", scope="s",
                cards=[{"cardId": "c1", "title": "t", "summary": "s", "paths": ["src/a.py"]}],
                artifact_type="consult", approval_mode="strict", request_id="req-p12-1",
            )
            req_id = approval_run["startRequestId"]
            baseline_runs = len(store.list_runs())

            transport = _RecordingTransport()
            cfg = FeishuBotConfig(
                enabled=True, app_id="cli_p12", app_secret="sec",
                allowed_open_ids=("ou_1",), rate_limit_per_min=60,
            )
            svc = FeishuBotService(cfg, transport=transport, callbacks=build_feishu_callbacks(store))
            self.assertEqual(svc.start(), (True, "started"))
            old_on_message = transport.messages[-1]
            old_on_card_action = transport.cards[-1]
            gen_1 = svc._state_gen

            svc.stop()
            self.assertEqual(svc.start(), (True, "started"))
            self.assertGreater(svc._state_gen, gen_1)

            msg_payload = {"open_id": "ou_1", "message_id": "om_p12_reuse", "text": f"/dispatch {pid_msg} 代次隔离消息"}
            card_payload = {
                "open_id": "ou_1", "actionId": "act_p12_reuse", "action": "approve",
                "targetId": req_id, "taskRef": approval_run["taskRef"],
            }
            stale_msg = old_on_message(dict(msg_payload))
            stale_card = old_on_card_action(dict(card_payload))
            for res in (stale_msg, stale_card):
                self.assertFalse(res["ok"], res)
                self.assertFalse(res["accepted"], res)
                self.assertEqual(res["reason"], "stale_connection_generation")
            self.assertEqual(len(store.list_runs()), baseline_runs)
            self.assertEqual(store.get_run_detail(approval_run["taskRef"])["status"], "pending_approval")
            self.assertNotIn("msg:om_p12_reuse", svc._action_dedup)
            self.assertNotIn("card:act_p12_reuse", svc._action_dedup)

            new_msg = transport.messages[-1](dict(msg_payload))
            new_card = transport.cards[-1](dict(card_payload))
            self.assertTrue(new_msg["ok"] and new_msg["accepted"], new_msg)
            self.assertTrue(new_card["ok"] and new_card["accepted"], new_card)
            self.assertEqual(len(store.list_runs()), baseline_runs + 1)
            self.assertEqual(store.get_run_detail(approval_run["taskRef"])["status"], "running")

    def test_p1_2_repeated_start_idempotent_and_same_gen_failure_marks_failed(self) -> None:
        cfg = FeishuBotConfig(enabled=True, app_id="cli_p12_b", app_secret="sec", allowed_open_ids=("ou_1",))
        entered = threading.Event()
        release = threading.Event()
        instances: list[object] = []

        class _BoomWS:
            def __init__(self, *a, **k) -> None:
                instances.append(self)

            def start(self) -> None:
                entered.set()
                release.wait(timeout=3.0)
                raise RuntimeError("simulated ws crash after repeated start")

            def stop(self) -> None:
                pass

        transport = LarkOapiTransport(cfg.app_id, cfg.app_secret, importer=lambda name: self._fake_lark_sdk(_BoomWS))
        svc = FeishuBotService(cfg, transport=transport)
        self.assertEqual(svc.start(), (True, "started"))
        self.assertTrue(entered.wait(timeout=2.0))
        ws_thread = transport._ws_thread
        gen = svc._state_gen

        self.assertEqual(svc.start(), (True, "already_running"))
        self.assertEqual(svc._state_gen, gen)
        self.assertIs(transport._ws_thread, ws_thread)
        self.assertEqual(len(instances), 1)

        release.set()
        ws_thread.join(timeout=3.0)
        self.assertFalse(ws_thread.is_alive())
        for _ in range(100):
            if svc.redacted_status()["state"] == "failed":
                break
            threading.Event().wait(0.02)
        self.assertEqual(svc.redacted_status()["state"], "failed")
        pushed = svc.handle_teamup_event({"kind": "ready_to_accept", "taskRef": "TASK-1"})
        self.assertFalse(pushed["sent"])

    def test_dispatch_prompt_allows_code_identifiers_and_rejects_real_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = TeamUpStore(Path(td) / "teamup.sqlite3")
            project = store.create_project(name="CodePrompt", workspace_path=str(Path(td) / "repo"))
            pid = project["project_id"]
            svc = FeishuBotService(
                FeishuBotConfig(
                    enabled=True, app_id="cli_cp", app_secret="sec",
                    allowed_open_ids=("ou_1",), rate_limit_per_min=60,
                ),
                transport=_FakeTransport(),
                callbacks=build_feishu_callbacks(store),
            )
            self.assertTrue(svc.start()[0])

            allowed = (
                "def f(token=None):",
                "bypass=True",
                "session=db.session()",
                "pass: true",
            )
            proj_ids = [
                store.create_project(name=f"CodePrompt-{i}", workspace_path=str(Path(td) / f"repo-{i}"))["project_id"]
                for i in range(len(allowed))
            ]
            for idx, prompt in enumerate(allowed):
                res = svc.handle_inbound_message({
                    "message_id": f"om_code_{idx}", "open_id": "ou_1", "text": f"/dispatch {proj_ids[idx]} {prompt}",
                })
                self.assertTrue(res["ok"], (prompt, res))

            for idx, bad in enumerate((
                "请使用 sk-1234567890abcdef 作为密钥",
                "api_key=mysecretvalue123 不要外泄",
                "token=tok_live_123456789",
            )):
                res_bad = svc.handle_inbound_message({
                    "message_id": f"om_sec_{idx}", "open_id": "ou_1", "text": f"/dispatch {pid} {bad}",
                })
                self.assertFalse(res_bad["ok"], (bad, res_bad))
                self.assertEqual(res_bad["reason"], "secret_detected")
            self.assertEqual(len(store.list_runs()), len(allowed))


if __name__ == "__main__":
    unittest.main()
