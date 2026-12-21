"""Pure-Python unit tests for Gemini Web official usage pool & workbench entry links."""
from __future__ import annotations

from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from trisession import quota_pool

WORKBENCH_JS = REPO / "window" / "kimi_vendor" / "workbench.js"


def _offline_stub_fetcher(url: str, **kwargs: object) -> tuple[int, dict[str, str], bytes]:
    del kwargs
    raise AssertionError(f"unexpected external HTTP request in offline test: {url}")


def _extract_js_if_block(source: str, header: str) -> str:
    start = source.find(header)
    if start < 0:
        raise AssertionError(f"missing JS block header: {header}")
    brace_open = source.find("{", start)
    if brace_open < 0:
        raise AssertionError(f"missing opening brace after: {header}")
    depth = 0
    in_str: str | None = None
    escaped = False
    for idx in range(brace_open, len(source)):
        ch = source[idx]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start : idx + 1]
    raise AssertionError(f"unterminated JS block starting at: {header}")


class TestGeminiWebUsageQuotaAndUi(unittest.TestCase):
    def setUp(self) -> None:
        quota_pool.clear_quota_pool_cache()

    def tearDown(self) -> None:
        quota_pool.clear_quota_pool_cache()

    def test_read_quota_pools_exposes_geminiweb_remote_pool_and_urls(self) -> None:
        self.assertEqual(quota_pool.GEMINIWEB_USAGE_URL, "https://gemini.google.com/usage")
        self.assertEqual(
            quota_pool.GEMINIWEB_CONNECTORS_URL,
            "https://gemini.google.com/customize/connectors",
        )
        with tempfile.TemporaryDirectory() as tmp:
            cc_dir = Path(tmp) / "cc_switch"
            cc_dir.mkdir(parents=True, exist_ok=True)
            result = quota_pool.read_quota_pools(
                cc_dir,
                force_refresh=True,
                http_fetcher=_offline_stub_fetcher,
            )

        pools = result["pools"]
        bindings = result["bindings"]
        self.assertIn("geminiweb-remote", pools)
        self.assertEqual(bindings.get("geminiweb"), "geminiweb-remote")

        pool = pools["geminiweb-remote"]
        self.assertEqual(pool["id"], "geminiweb-remote")
        self.assertEqual(pool["provider"], "geminiweb")
        self.assertEqual(pool["title"], "Gemini Web")
        self.assertEqual(pool["status"], "unsupported")
        self.assertEqual(pool["statusText"], "额度由 Gemini 官方页管理")
        self.assertIs(pool["ok"], False)
        self.assertEqual(pool["subPools"], [])
        self.assertIs(pool["stale"], False)
        self.assertEqual(pool["source"], "remote_mcp_managed")
        self.assertEqual(pool["sharedByRoles"], ["geminiweb"])
        self.assertEqual(pool["usageUrl"], "https://gemini.google.com/usage")
        self.assertEqual(pool["connectorsUrl"], "https://gemini.google.com/customize/connectors")

    def test_geminiweb_pool_assigns_reauth_role_with_isolated_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cc_dir = base / "cc_switch"
            fake_home = base / "home"
            cc_dir.mkdir(parents=True, exist_ok=True)
            fake_home.mkdir(parents=True, exist_ok=True)
            with (
                mock.patch.object(quota_pool, "_is_default_cc_switch_dir", return_value=True),
                mock.patch.object(quota_pool.Path, "home", return_value=fake_home),
            ):
                result = quota_pool.read_quota_pools(
                    cc_dir,
                    force_refresh=True,
                    http_fetcher=_offline_stub_fetcher,
                )

        self.assertEqual(result["pools"]["geminiweb-remote"].get("reauthRole"), "geminiweb")
        self.assertEqual(result["pools"]["kimiwork-desktop"].get("reauthRole"), "kimiwork")

    def test_workbench_geminiweb_actions_include_usage_and_connectors_links(self) -> None:
        content = WORKBENCH_JS.read_text(encoding="utf-8")
        block = _extract_js_if_block(content, 'if (pool.provider === "geminiweb")')

        self.assertIn('"查看官方额度页"', block)
        self.assertIn('"https://gemini.google.com/usage"', block)
        self.assertIn('"打开 Gemini 自定义连接器"', block)
        self.assertIn('"https://gemini.google.com/customize/connectors"', block)
        self.assertLess(
            block.index('"查看官方额度页"'),
            block.index('"打开 Gemini 自定义连接器"'),
        )

        usage_match = re.search(
            r'const\s+(\w+)\s*=\s*node\(\s*"a"\s*,\s*"查看官方额度页"',
            block,
        )
        connector_match = re.search(
            r'const\s+(\w+)\s*=\s*node\(\s*"a"\s*,\s*"打开 Gemini 自定义连接器"',
            block,
        )
        self.assertIsNotNone(usage_match)
        self.assertIsNotNone(connector_match)
        assert usage_match is not None
        assert connector_match is not None

        usage_var = usage_match.group(1)
        connector_var = connector_match.group(1)

        self.assertIn(f'{usage_var}.href = "https://gemini.google.com/usage";', block)
        self.assertIn(f'{usage_var}.target = "_blank";', block)
        self.assertIn(f'{usage_var}.rel = "noopener noreferrer";', block)

        self.assertIn(
            f'{connector_var}.href = "https://gemini.google.com/customize/connectors";',
            block,
        )
        self.assertIn(f'{connector_var}.target = "_blank";', block)
        self.assertIn(f'{connector_var}.rel = "noopener noreferrer";', block)
        self.assertNotIn("pool.usageUrl", block)


if __name__ == "__main__":
    unittest.main()
