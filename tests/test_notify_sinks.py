import os
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import URLError

from trisession.im_notify import deliver_notification, notification_cards
from trisession.notify_sinks import (
    NotificationThrottle,
    build_feishu_sink,
    build_toast_sink,
    validate_feishu_webhook_url,
)


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class NotifySinksTests(unittest.TestCase):
    def test_validate_feishu_webhook_url_blocks_ssrf_vectors(self):
        good_feishu = "https://open.feishu.cn/open-apis/bot/v2/hook/abc-123_XYZ"
        good_lark = "https://open.larksuite.com:443/open-apis/bot/v2/hook/hook_01"
        self.assertEqual(validate_feishu_webhook_url(good_feishu), good_feishu)
        self.assertEqual(
            validate_feishu_webhook_url(good_lark),
            "https://open.larksuite.com/open-apis/bot/v2/hook/hook_01",
        )

        unsafe_urls = [
            "",
            "   ",
            "http://open.feishu.cn/open-apis/bot/v2/hook/abc-123",
            "ftp://open.feishu.cn/open-apis/bot/v2/hook/abc-123",
            "file:///etc/passwd",
            "https://127.0.0.1/open-apis/bot/v2/hook/abc-123",
            "https://169.254.169.254/open-apis/bot/v2/hook/abc-123",
            "https://10.0.0.1/open-apis/bot/v2/hook/abc-123",
            "https://[::1]/open-apis/bot/v2/hook/abc-123",
            "https://localhost/open-apis/bot/v2/hook/abc-123",
            "https://evil.com@open.feishu.cn/open-apis/bot/v2/hook/abc-123",
            "https://open.feishu.cn@evil.com/open-apis/bot/v2/hook/abc-123",
            "https://open.feishu.cn.evil.com/open-apis/bot/v2/hook/abc-123",
            "https://evil.open.feishu.cn/open-apis/bot/v2/hook/abc-123",
            "https://open.feishu.cn:8443/open-apis/bot/v2/hook/abc-123",
            "https://open.feishu.cn:80/open-apis/bot/v2/hook/abc-123",
            "https://open.feishu.cn:/open-apis/bot/v2/hook/abc-123",
            "https://open.feishu.cn/open-apis/bot/v2/hook/",
            "https://open.feishu.cn/open-apis/bot/v2/hook/..",
            "https://open.feishu.cn/open-apis/bot/v2/hook/a/../../admin",
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc-123?redirect=http://127.0.0.1",
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc-123#frag",
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc-123\n",
            "https://open.feishu.cn\\open-apis\\bot\\v2\\hook\\abc-123",
        ]
        for url in unsafe_urls:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    validate_feishu_webhook_url(url)
                with self.assertRaises(ValueError):
                    build_feishu_sink(url)

    def test_feishu_sink_integrates_with_im_notify_and_strips_actions_and_secrets(self):
        sent = []

        def fake_sender(url, payload, timeout):
            sent.append((url, payload, timeout))
            return True

        sink = build_feishu_sink(
            "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook-1",
            timeout=2.5,
            _sender=fake_sender,
        )
        snapshot = {
            "task": {
                "id": "TASK-CAFEBABE",
                "title": "SECRET_TITLE",
                "historyVerification": {"historicalAccepted": True},
            },
            "agents": [{"activity": {"state": "blocked", "detail": "SECRET_DETAIL"}}],
            "userActions": [{"type": "approval", "token": "SECRET_TOKEN"}],
        }
        (card,) = notification_cards(snapshot)
        self.assertTrue(deliver_notification(card, sink))
        self.assertEqual(len(sent), 1)
        url, payload, timeout = sent[0]
        self.assertEqual(url, "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook-1")
        self.assertEqual(timeout, 2.5)
        self.assertEqual(payload["msg_type"], "interactive")
        elements = payload["card"]["elements"]
        self.assertEqual(len(elements), 1)
        self.assertEqual(elements[0]["tag"], "div")
        self.assertEqual(elements[0]["text"]["tag"], "plain_text")
        serialized = str(payload)
        self.assertIn("TASK-CAFEBABE", serialized)
        self.assertNotIn("SECRET_", serialized)
        self.assertNotIn("button", serialized.lower())
        self.assertNotIn("action", serialized.lower())
        self.assertNotIn("http://", serialized.lower())

        # Direct call with extra poisoned fields and non-canonical taskRef must redact safely.
        sent.clear()
        self.assertTrue(
            sink(
                {
                    "kind": "blocked",
                    "title": "任务待核\x1b[31m",
                    "body": "请查看\x00",
                    "taskRef": "C:\\Users\\secret\\token=xyz",
                    "actions": [{"tag": "button", "url": "https://evil.example"}],
                    "token": "Bearer supersecret",
                }
            )
        )
        payload_direct = sent[0][1]
        serialized_direct = str(payload_direct)
        self.assertIn("[REDACTED]", serialized_direct)
        self.assertNotIn("supersecret", serialized_direct)
        self.assertNotIn("evil.example", serialized_direct)
        self.assertNotIn("\x1b", serialized_direct)
        self.assertNotIn("\x00", serialized_direct)

    def test_feishu_sink_isolates_network_and_timeout_failures(self):
        for exc in (TimeoutError("timed out"), URLError("refused"), OSError("network down"), RuntimeError("boom")):
            sink = build_feishu_sink(
                "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook-2",
                _sender=Mock(side_effect=exc),
            )
            (card,) = notification_cards({}, awaiting_approval=True)
            self.assertFalse(deliver_notification(card, sink))
            self.assertFalse(sink(card))

        false_sink = build_feishu_sink(
            "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook-3",
            _sender=lambda url, payload, timeout: False,
        )
        (card,) = notification_cards({}, awaiting_approval=True)
        self.assertFalse(deliver_notification(card, false_sink))

    def test_notification_throttle_deduplicates_per_kind_and_task_ref(self):
        clock = FakeClock(start=0.0)  # boundary: clock starting at 0.0 must still allow first send
        throttle = NotificationThrottle(cooldown_seconds=60.0, clock=clock)
        sender = Mock(return_value=True)
        sink = build_feishu_sink(
            "https://open.feishu.cn/open-apis/bot/v2/hook/test-throttle",
            throttle=throttle,
            _sender=sender,
        )

        card_a = notification_cards({"task": {"id": "TASK-11112222"}, "agents": [{"activity": {"state": "blocked"}}]})[0]
        card_b = notification_cards({"task": {"id": "TASK-33334444"}, "agents": [{"activity": {"state": "blocked"}}]})[0]
        card_a_done = notification_cards(
            {"task": {"id": "TASK-11112222", "historyVerification": {"historicalAccepted": True}}}
        )[0]

        self.assertTrue(deliver_notification(card_a, sink))
        self.assertFalse(deliver_notification(card_a, sink))  # throttled
        self.assertTrue(deliver_notification(card_b, sink))   # different taskRef
        self.assertTrue(deliver_notification(card_a_done, sink))  # different kind
        self.assertEqual(sender.call_count, 3)

        clock.now = 59.9
        self.assertFalse(deliver_notification(card_a, sink))
        clock.now = 60.0
        self.assertTrue(deliver_notification(card_a, sink))
        self.assertEqual(sender.call_count, 4)

    def test_notification_throttle_thread_safety(self):
        throttle = NotificationThrottle(cooldown_seconds=60.0)
        allowed = []
        lock = threading.Lock()

        def hit():
            res = throttle.allow("blocked", "TASK-ABCDEF01")
            with lock:
                allowed.append(res)

        threads = [threading.Thread(target=hit) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(allowed.count(True), 1)
        self.assertEqual(allowed.count(False), 11)

    def test_toast_sink_xml_escaping_control_strip_and_headless_safety(self):
        captured = []

        def fake_runner(title, body, xml_text):
            captured.append((title, body, xml_text))
            return True

        clock = FakeClock(10.0)
        throttle = NotificationThrottle(cooldown_seconds=30.0, clock=clock)
        toast = build_toast_sink(title_prefix="Team & <up>", throttle=throttle, _runner=fake_runner)

        self.assertTrue(
            toast(
                {
                    "kind": "blocked",
                    "title": "Alert <script>&\"'\x00\x1b",
                    "body": "Check 1 < 2 & 'ok'\n\r\t",
                    "taskRef": "TASK-AABBCCDD",
                }
            )
        )
        self.assertFalse(
            toast(
                {
                    "kind": "blocked",
                    "title": "Alert",
                    "body": "Duplicate",
                    "taskRef": "TASK-AABBCCDD",
                }
            )
        )
        self.assertEqual(len(captured), 1)
        title, body, xml_text = captured[0]
        self.assertNotIn("\x00", title)
        self.assertNotIn("\x1b", title)
        self.assertNotIn("\r", body)
        self.assertIn("&lt;script&gt;&amp;&quot;&apos;", xml_text)
        self.assertIn("Team &amp; &lt;up&gt;", xml_text)
        self.assertIn("TASK-AABBCCDD", xml_text)

        # Integration with im_notify + failure isolation
        (card,) = notification_cards({}, awaiting_approval=True)
        failing_toast = build_toast_sink(_runner=Mock(side_effect=OSError("no desktop session")))
        self.assertFalse(deliver_notification(card, failing_toast))

        with patch.dict(os.environ, {"TEAMUP_HEADLESS": "1"}):
            headless_toast = build_toast_sink()
            self.assertFalse(deliver_notification(card, headless_toast))


if __name__ == "__main__":
    unittest.main()
