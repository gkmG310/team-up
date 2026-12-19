from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.quota_bridge import QuotaAndModelBridge  # noqa: E402
from teamupd.workers import HostCliInfo, clean_worker_summary, run_worker_cli  # noqa: E402
from trisession import quota_pool  # noqa: E402
from trisession.headless_job import HeadlessProcessResult  # noqa: E402


_GO_URL = "https://opencode.ai/zen/go/v1"
_GO_KEY = "fixture-zcode-local-direct-shared-key"


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_zcode_profile(profile: Path, *, verified: bool | None) -> None:
    _write_json(profile / ".zcode" / "v2" / "provider_config.json", {
        "schemaVersion": 1,
        "config": {
            "defaultModelSelection": {"providerId": "opencode-go-chat", "modelId": "deepseek-flash"},
            "providerConfigRules": {"providerRules": [{
                "providerId": "opencode-go-chat",
                "enabled": True,
                "config": {
                    "api": {"baseUrl": _GO_URL},
                    "access": {"type": "api-key", "apiKey": _GO_KEY},
                    "personalModelIds": ["deepseek-flash"],
                },
            }]},
        },
    })
    if verified is not None:
        _write_json(profile / "host-credentials-status.json", {
            "role": "zcode", "configured": True, "verified": verified,
            "providerId": "opencode-go-chat", "modelId": "deepseek-flash", "baseUrl": _GO_URL,
        })


class TestZCodeLocalDirectQuota(unittest.TestCase):
    def setUp(self) -> None:
        quota_pool.clear_quota_pool_cache()

    def tearDown(self) -> None:
        quota_pool.clear_quota_pool_cache()

    def _read_shared_pool(self, home: Path, *, verified: bool | None):
        cc_dir = home / ".cc-switch"
        cc_dir.mkdir()
        profile = home / "zcode-profile"
        _write_zcode_profile(profile, verified=verified)
        _write_json(home / ".config" / "opencode" / "opencode.json", {
            "model": "opencode-go/deepseek-flash",
            "provider": {"opencode": {
                "options": {"baseURL": _GO_URL, "apiKey": _GO_KEY},
                "models": {"deepseek-flash": {}},
            }},
        })
        credentials = home / ".dsh" / ".credentials.yaml"
        credentials.parent.mkdir(parents=True)
        credentials.write_text(
            f'version: 1\nrefs:\n  OPENCODE_GO_API_KEY: "{_GO_KEY}"\n', encoding="utf-8",
        )
        calls = []

        def fetch(url, **options):
            calls.append((url, options))
            return 200, {}, {"usage": {"rolling": {"percent": 20}}}

        with (patch.object(quota_pool, "_is_default_cc_switch_dir", return_value=True),
              patch.object(Path, "home", return_value=home),
              patch("trisession.model_probe._probe_dsh_headless", return_value={
                  "source": "dsh_headless_profile", "quotaService": "opencode_go",
                  "quotaKeyRef": "OPENCODE_GO_API_KEY",
              })):
            snapshot = quota_pool.read_quota_pools(
                cc_dir, zcode_profile_dir=profile, http_fetcher=fetch, force_refresh=True,
            )
        return snapshot, calls

    def test_missing_host_status_automatically_joins_opencode_dsh_shared_pool(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            snapshot, calls = self._read_shared_pool(Path(folder), verified=None)

        shared = snapshot["pools"]["opencode-go-shared"]
        self.assertEqual(snapshot["bindings"]["zcode"], "opencode-go-shared")
        self.assertEqual(set(shared["sharedByRoles"]), {"opencode", "dsh", "zcode"})
        self.assertEqual(shared["subPools"][0]["pct"], 80.0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["headers"]["Authorization"], "Bearer " + _GO_KEY)
        self.assertNotIn(_GO_KEY, json.dumps(snapshot))

    def test_existing_unverified_host_status_still_rejects_zcode(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            snapshot, calls = self._read_shared_pool(Path(folder), verified=False)

        shared = snapshot["pools"]["opencode-go-shared"]
        self.assertIsNone(snapshot["bindings"]["zcode"])
        self.assertEqual(set(shared["sharedByRoles"]), {"opencode", "dsh"})
        self.assertNotIn("opencode-go-zcode", snapshot["pools"])
        self.assertEqual(len(calls), 1)
        self.assertNotIn(_GO_KEY, json.dumps(snapshot))

    def test_teamupd_bridge_passes_real_home_and_refresh_flag(self) -> None:
        from teamupd.quota_bridge import CcSwitchQuotaProvider, NoopQuotaProvider, resolve_quota_provider

        home = Path("fixture-home")
        payload = {"bindings": {}, "pools": {}, "localUsage": {}}
        with (patch.object(Path, "home", return_value=home),
              patch("trisession.quota_pool.read_quota_pools", return_value=payload) as read):
            # Explicit configured cc-switch provider reads with real home and force_refresh
            result = QuotaAndModelBridge(provider=CcSwitchQuotaProvider(home_dir=home)).get_quota_pools(force_refresh=True)
            read.assert_called_once_with(force_refresh=True, zcode_profile_dir=home, internal_meta={})
            self.assertTrue(result["ok"])
            # Auto mode without a local cc-switch DB degrades cleanly to NoopQuotaProvider (no extra read)
            auto_prov = resolve_quota_provider(home_dir=home)
            self.assertIsInstance(auto_prov, NoopQuotaProvider)
            degraded = QuotaAndModelBridge(provider=auto_prov).get_quota_pools(force_refresh=True)
            self.assertTrue(degraded["ok"])
            self.assertTrue(degraded.get("degraded"))
            read.assert_called_once()


class TestCleanWorkerSummary(unittest.TestCase):
    def test_literal_newlines_think_blocks_and_blank_lines_are_cleaned(self) -> None:
        raw = (
            "<think>private reasoning</think>\\n\\n## 交付摘要\\n"
            "已完成两项修复\\n\\n\\n- 验收测试通过"
        )
        self.assertEqual(
            clean_worker_summary(raw), "## 交付摘要\n已完成两项修复\n\n- 验收测试通过",
        )

    def test_real_newlines_disable_literal_escape_conversion(self) -> None:
        raw = '第一行\nprint("a\\nb")'
        self.assertEqual(clean_worker_summary(raw), raw)

    def test_truncated_english_reasoning_yields_to_chinese_summary(self) -> None:
        raw = "e final response should mention both fixes.\n\n已完成交付。\n\n1. 共享池\n2. 摘要清洗"
        self.assertEqual(clean_worker_summary(raw), "已完成交付。\n\n1. 共享池\n2. 摘要清洗")

    def test_first_person_reasoning_yields_to_structured_summary(self) -> None:
        raw = "I should now provide the result.\n\nSummary:\n- Quota fixed\n- Tests passed"
        self.assertEqual(clean_worker_summary(raw), "Summary:\n- Quota fixed\n- Tests passed")

    def test_contracted_and_multiple_reasoning_paragraphs_are_removed(self) -> None:
        cases = (
            ("I'll now provide the result.\n\nSummary:\n- Done", "Summary:\n- Done"),
            ("I should fix this.\n\nI need to verify the tests.\n\nSummary:\n- Done", "Summary:\n- Done"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(clean_worker_summary(raw), expected)

    def test_legitimate_english_delivery_is_not_discarded(self) -> None:
        for raw in (
            "Implemented shared quota pooling.\n\n- Added Z-Code\n- Added tests",
            "implemented shared quota pooling.\n\n- Added Z-Code\n- Added tests",
            "implemented the quota fix; users should no longer see stale values.\n\n- Added tests",
            "added validation to make sure quota values stay bounded.\n\n- Added tests",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(clean_worker_summary(raw), raw)

    def test_unclosed_think_block_does_not_leak_reasoning(self) -> None:
        self.assertEqual(clean_worker_summary("<think>private reasoning without an end"), "")

    def test_truncation_respects_budget_including_ellipsis(self) -> None:
        cleaned = clean_worker_summary("甲" * 600)
        self.assertEqual(len(cleaned), 500)
        self.assertTrue(cleaned.endswith("..."))
        for limit in (-1, 0, 1, 2, 3, 4):
            with self.subTest(limit=limit):
                self.assertLessEqual(len(clean_worker_summary("abcdef", limit)), max(0, limit))
        self.assertEqual(clean_worker_summary(""), "")

    def test_run_worker_cli_cleans_delivered_summary(self) -> None:
        response = (
            "e final response should be concise.\\n\\n<think>" + "x" * 590
            + "</think>\\n\\n已完成交付\\n\\n\\n- 测试通过"
        )
        raw = (json.dumps({
            "type": "result", "sessionId": "z1", "status": "completed", "response": response,
        }, ensure_ascii=False) + "\n").encode("utf-8")

        def fake_process(_argv, _workspace, **_kwargs):
            return HeadlessProcessResult("exited", 0, raw, b"")

        cli = HostCliInfo(
            role="zcode", configured=True, exe="zcode.exe", status="ready", extra={"cjs": "zcode.cjs"},
        )
        with patch("teamupd.workers.run_headless_process", side_effect=fake_process):
            outcome = run_worker_cli(cli, workspace=Path.cwd(), prompt="test")
        self.assertTrue(outcome.completed)
        self.assertEqual(outcome.summary, "已完成交付\n\n- 测试通过")

    def test_run_worker_cli_cleans_fallback_summary(self) -> None:
        raw = (json.dumps({
            "type": "error", "message": "<think>private reasoning</think> 已完成",
        }, ensure_ascii=False) + "\n").encode("utf-8")

        def fake_process(_argv, _workspace, **_kwargs):
            return HeadlessProcessResult("exited", 0, raw, b"")

        cli = HostCliInfo(
            role="zcode", configured=True, exe="zcode.exe", status="ready", extra={"cjs": "zcode.cjs"},
        )
        with patch("teamupd.workers.run_headless_process", side_effect=fake_process):
            outcome = run_worker_cli(cli, workspace=Path.cwd(), prompt="test")
        self.assertFalse(outcome.completed)
        self.assertEqual(outcome.reason_code, "headless_cli_failed")
        self.assertIn("已完成", outcome.summary)
        self.assertNotIn("private reasoning", outcome.summary)
        self.assertNotIn("<think>", outcome.summary)


if __name__ == "__main__":
    unittest.main(verbosity=2)
