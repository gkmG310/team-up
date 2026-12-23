"""Tests for v0.8.7 Slack Block Kit and Discord Embed webhook task cards."""
from __future__ import annotations

import ipaddress
import json
from pathlib import Path
import sys
import unittest

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from teamupd.notify_hooks import (
    _format_webhook_body,
    _is_feishu_webhook,
    _is_global_public_ip,
    _validate_webhook_url,
    build_discord_embed_payload,
    build_slack_card_payload,
    detect_webhook_provider,
)


def _sample_payload(**overrides):
    payload = {
        "taskRef": "TASK-5DC77C45",
        "projectId": "team-up",
        "status": "ready_to_accept",
        "title": "支持 Slack 与 Discord 卡片",
        "goalSummary": "扩展通知卡片并保留 SSRF 防护",
        "summary": "全部检查已通过，等待确认合并",
        "assistants": ["Kimi Code", "Codex"],
        "diffStats": {"files": 2, "insertions": 120, "deletions": 8},
        "cacheHitRate": 0.852,
    }
    payload.update(overrides)
    return payload


class DetectWebhookProviderTests(unittest.TestCase):
    def test_provider_recognition(self):
        cases = {
            "https://hooks.slack.com/services/T123/B456/xyz": "slack",
            "https://hooks.gov.slack.com/services/T1/B2/xyz": "slack",
            "https://HOOKS.SLACK.COM:443/services/T1/B2/xyz": "slack",
            "https://hooks.slack.com/other": "generic",
            "https://hooks.slack.com.evil.com/services/T1/B2/xyz": "generic",
            "https://evil.com/hooks.slack.com/services/T1/B2/xyz": "generic",
            "https://hooks.slack.com@evil.com/services/T1/B2/x": "generic",
            "https://discord.com/api/webhooks/123/token": "discord",
            "https://discordapp.com/api/webhooks/123/token": "discord",
            "https://discord.com/api/webhooks/123/token": "discord",
            "https://discord.com.evil.com/api/webhooks/1/t": "generic",
            "https://discordapp.com.evil.org/api/webhooks/1/t": "generic",
            "https://discord.com/api/v10/channels/1/messages": "generic",
            "https://canary.discord.com/api/webhooks/1/t": "generic",
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc": "feishu",
            "https://open.larksuite.com/open-apis/bot/v2/hook/abc": "feishu",
            "https://feishu.cn/open-apis/bot/v2/hook/abc": "feishu",
            "https://tenant-123.feishu.cn/open-apis/bot/v2/hook/abc": "feishu",
            "https://sub.larksuite.com/open-apis/bot/v2/hook/abc": "feishu",
            "https://open.feishu.cn/other/open-apis/bot/v2/hook/abc": "generic",
            "https://open.feishu.cn/open-apis/bot/v2/hook": "generic",
            "https://open.feishu.cn/": "generic",
            "https://evilfeishu.cn/open-apis/bot/v2/hook/abc": "generic",
            "https://open.feishu.cn.evil.com/open-apis/bot/v2/hook/abc": "generic",
            "https://hooks.example.com/notify": "generic",
            "": "generic",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(detect_webhook_provider(url), expected)
                self.assertEqual(_is_feishu_webhook(url), expected == "feishu")

    def test_nat64_prefix_rejected_as_non_public(self):
        self.assertFalse(_is_global_public_ip(ipaddress.ip_address("64:ff9b::7f00:1")))
        self.assertFalse(_is_global_public_ip(ipaddress.ip_address("64:ff9b::808:808")))
        self.assertTrue(_is_global_public_ip(ipaddress.ip_address("2001:4860:4860::8888")))
        with self.assertRaises(ValueError):
            _validate_webhook_url("https://[64:ff9b::7f00:1]/hook")


class SlackCardPayloadTests(unittest.TestCase):
    def test_block_kit_structure(self):
        body = build_slack_card_payload(_sample_payload())
        self.assertIn("text", body)
        self.assertNotIn("\n", body["text"])
        self.assertIn("[", body["text"])
        self.assertIn("]", body["text"])
        self.assertIn("team-up", body["text"])
        self.assertIn("支持 Slack 与 Discord 卡片", body["text"])

        blocks = body["blocks"]
        types = [b["type"] for b in blocks]
        self.assertIn("header", types)
        self.assertIn("section", types)
        self.assertIn("context", types)
        header = next(b for b in blocks if b["type"] == "header")
        self.assertEqual(header["text"]["type"], "plain_text")
        self.assertLessEqual(len(header["text"]["text"]), 150)

        section_with_fields = [b for b in blocks if b["type"] == "section" and "fields" in b]
        self.assertTrue(section_with_fields)
        field_texts = [f["text"] for f in section_with_fields[0]["fields"]]
        joined_fields = "\n".join(field_texts)
        self.assertIn("状态", joined_fields)
        self.assertIn("参与助手", joined_fields)
        self.assertIn("Kimi Code", joined_fields)
        self.assertIn("改动文件", joined_fields)
        self.assertIn("+120", joined_fields)
        self.assertIn("-8", joined_fields)
        self.assertIn("缓存命中率", joined_fields)
        self.assertIn("85.2%", joined_fields)

        context = next(b for b in blocks if b["type"] == "context")
        self.assertIn("TASK-5DC77C45", json.dumps(context, ensure_ascii=False))

    def test_enum_filtering_and_secret_redaction(self):
        secret = "sk-1234567890abcdefghijklmnopqrstuv"
        body = build_slack_card_payload(_sample_payload(
            summary=f"状态已更新为 ready_to_accept，密钥 {secret}",
            title=f"标题 ready_to_accept {secret}",
        ))
        raw = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("ready_to_accept", raw)
        self.assertNotIn(secret, raw)
        self.assertIn("[SECRET_REDACTED]", raw)

        enum_only = build_slack_card_payload(_sample_payload(summary="ready_to_accept"))
        enum_raw = json.dumps(enum_only, ensure_ascii=False)
        self.assertNotIn("ready_to_accept", enum_raw)
        self.assertIn("等待确认验收", enum_raw)

    def test_length_limits(self):
        body = build_slack_card_payload(_sample_payload(
            title="长" * 500,
            summary="结" * 6000,
            goalSummary="目" * 2000,
            assistants=["助手" + str(i) for i in range(100)],
        ))
        for block in body["blocks"]:
            if block["type"] == "header":
                self.assertLessEqual(len(block["text"]["text"]), 150)
            if block["type"] == "section" and "text" in block:
                self.assertLessEqual(len(block["text"]["text"]), 3000)
            for field in block.get("fields", []):
                self.assertLessEqual(len(field["text"]), 2000)

    def test_mrkdwn_and_top_text_escape_injection(self):
        body = build_slack_card_payload(_sample_payload(
            title="标题 <https://evil.example|伪造链接> & <!here>",
            goalSummary="目标 <!channel> & <http://a.b>",
            summary="结论 <b>加粗</b> & <!everyone> <https://phish.example|点我>",
            assistants=["助手A", "<!channel> & <tag>"],
            taskRef="TASK-<&>",
        ))
        mrkdwn_texts = [body["text"]]
        for block in body["blocks"]:
            if block.get("text", {}).get("type") == "mrkdwn":
                mrkdwn_texts.append(block["text"]["text"])
            for field in block.get("fields", []):
                self.assertEqual(field["type"], "mrkdwn")
                mrkdwn_texts.append(field["text"])
            for el in block.get("elements", []):
                if el.get("type") == "mrkdwn":
                    mrkdwn_texts.append(el["text"])
        joined = "\n".join(mrkdwn_texts)
        for raw_payload in ("<!channel>", "<!here>", "<!everyone>", "<https://", "<http://", "<b>", "<tag>"):
            self.assertNotIn(raw_payload, joined)
        self.assertIn("&lt;!channel&gt;", joined)
        self.assertIn("&lt;https://evil.example|伪造链接&gt;", joined)
        self.assertIn("&amp;", joined)

    def test_cache_rate_non_finite_omitted_and_nul_redaction(self):
        for bad_rate in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(rate=bad_rate):
                body = build_slack_card_payload(_sample_payload(cacheHitRate=bad_rate))
                raw = json.dumps(body, ensure_ascii=False)
                self.assertNotIn("缓存命中率", raw)
                self.assertNotIn("nan%", raw)
                self.assertNotIn("inf%", raw)
        # NUL byte embedded inside token must not bypass secret redaction.
        body = build_slack_card_payload(_sample_payload(
            summary="密钥 sk-\x001234567890abcdefghijklmnopqrstuv 已泄漏",
        ))
        raw = json.dumps(body, ensure_ascii=False)
        self.assertNotIn("1234567890abcdefghijklmnopqrstuv", raw)
        self.assertIn("[SECRET_REDACTED]", raw)


class DiscordEmbedPayloadTests(unittest.TestCase):
    def test_embed_colors_and_fields(self):
        expected_colors = {
            "accepted": 0x10B981,
            "ready_to_accept": 0x4F46E5,
            "review_blocked": 0xF59E0B,
            "failed": 0xEF4444,
            "cancelled": 0x64748B,
        }
        for status, color in expected_colors.items():
            with self.subTest(status=status):
                body = build_discord_embed_payload(_sample_payload(status=status))
                self.assertIn("content", body)
                self.assertNotIn("\n", body["content"])
                self.assertEqual(len(body["embeds"]), 1)
                embed = body["embeds"][0]
                self.assertEqual(embed["color"], color)
                self.assertTrue(embed["title"])
                self.assertTrue(embed["description"])
                self.assertTrue(embed["fields"])
                self.assertEqual(embed["footer"]["text"], "Team Up · TASK-5DC77C45")
                self.assertEqual(body["allowed_mentions"], {"parse": []})

    def test_enum_filtering_and_secret_redaction(self):
        secret = "sk-abcdef1234567890abcdef1234567890"
        body = build_discord_embed_payload(_sample_payload(
            summary=f"ready_to_accept api_key={secret}",
            goalSummary="实现功能，当前状态：review_blocked",
        ))
        embed_text = json.dumps(body["embeds"], ensure_ascii=False)
        self.assertNotIn("ready_to_accept", embed_text)
        self.assertNotIn("review_blocked", embed_text)
        self.assertNotIn(secret, body["content"])
        self.assertNotIn(secret, embed_text)

    def test_optional_cache_field(self):
        payload = _sample_payload()
        del payload["cacheHitRate"]
        body = build_discord_embed_payload(payload)
        names = [f["name"] for f in body["embeds"][0]["fields"]]
        self.assertNotIn("缓存命中率", names)


class WebhookDispatchRoutingTests(unittest.TestCase):
    def test_format_webhook_body_routes_by_provider(self):
        payload = _sample_payload()
        slack = _format_webhook_body("https://hooks.slack.com/services/T/B/x", payload)
        self.assertIn("blocks", slack)

        discord = _format_webhook_body("https://discord.com/api/webhooks/1/tok", payload)
        self.assertIn("embeds", discord)
        self.assertEqual(discord["allowed_mentions"], {"parse": []})

        generic = _format_webhook_body("https://hooks.example.com/notify", payload)
        self.assertEqual(generic, payload)

        feishu = _format_webhook_body(
            "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
            payload,
        )
        self.assertEqual(feishu["msg_type"], "text")
        self.assertIn("ready_to_accept", feishu["content"]["text"])
        self.assertIn("TASK-5DC77C45", feishu["content"]["text"])


if __name__ == "__main__":
    unittest.main()
