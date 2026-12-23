"""Pure-stdlib static contract tests for v0.8.7 Layer 2 unit cost KPI, evidence pill, and Create PR UI."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKBENCH_JS = REPO_ROOT / "window" / "kimi_vendor" / "workbench.js"
STYLES_CSS = REPO_ROOT / "window" / "kimi_vendor" / "styles.css"
I18N_JS = REPO_ROOT / "window" / "kimi_vendor" / "i18n.js"


class TestV087UiCostAndPr(unittest.TestCase):
    def test_frontend_files_are_pure_lf(self) -> None:
        for path in (WORKBENCH_JS, STYLES_CSS, I18N_JS, Path(__file__)):
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CR byte found in {path.name}")

    def test_workbench_js_unit_cost_evidence_and_create_pr_wiring(self) -> None:
        text = WORKBENCH_JS.read_text(encoding="utf-8")
        # Layer 2 unit cost KPI row
        self.assertIn("unitCostPerAccepted", text)
        self.assertIn("acceptedRunCount", text)
        self.assertIn("cacheHitRate", text)
        self.assertIn("unit-cost-kpi-row", text)
        self.assertIn("unit-cost-kpi-item", text)
        self.assertIn("单次验收成本", text)
        self.assertIn("已验收任务", text)
        self.assertIn("严格缓存命中率", text)
        # P0: loadAnalyticsSummary preserves res.data?.unitCost and forwards to renderAnalyticsSummary
        self.assertIn("function renderAnalyticsSummary(summary, unitCostArg)", text)
        self.assertIn("res.data?.unitCost", text)
        self.assertIn("latestAnalyticsUnitCost", text)
        self.assertIn("renderAnalyticsSummary(latestAnalyticsSummary, latestAnalyticsUnitCost)", text)
        self.assertIn('unitCostArg && typeof unitCostArg === "object"', text)
        # Task evidence tier pill & Create PR button
        self.assertIn("evidenceSummary", text)
        self.assertIn("evidence-tier-pill", text)
        self.assertIn("create-pr", text)
        self.assertIn("/create-pr", text)
        self.assertIn("ready_to_accept", text)
        self.assertIn("dryRun: false", text)
        # P1: 60s timeout & code-only artifactType gate on Create PR
        self.assertIn("timeoutMs: 60000", text)
        pr_fn_match = re.search(
            r"function syncCreatePrButton\(task, effSnap\)\s*\{[\s\S]*?\n  \}",
            text,
        )
        self.assertIsNotNone(pr_fn_match, "syncCreatePrButton function not found")
        pr_fn_body = pr_fn_match.group(0)
        self.assertIn("timeoutMs: 60000", pr_fn_body)
        self.assertIn("artifactType", pr_fn_body)
        self.assertIn('=== "code"', pr_fn_body)
        # P2: button disabled state aligns with global creatingPrTaskRef lock across task switches
        self.assertIn("prBtn.disabled = Boolean(creatingPrTaskRef);", pr_fn_body)
        self.assertNotIn("creatingPrTaskRef && creatingPrTaskRef === taskRef", pr_fn_body)
        # Existing key anchors preserved
        self.assertIn("function renderActiveWorkspace()", text)
        self.assertIn("真实缓存与协作开销账本", text)

    def test_styles_css_liquid_glass_and_reduced_motion(self) -> None:
        css = STYLES_CSS.read_text(encoding="utf-8")
        self.assertIn(".unit-cost-kpi-row", css)
        self.assertIn(".unit-cost-kpi-item", css)
        self.assertIn(".evidence-tier-pill", css)
        self.assertIn('.evidence-tier-pill[data-level="L3"]', css)
        self.assertIn('.evidence-tier-pill[data-level="L4"]', css)
        self.assertIn('data-theme="dark"', css)
        self.assertIn("prefers-reduced-motion: reduce", css)

    def test_i18n_contains_all_v087_bilingual_entries(self) -> None:
        text = I18N_JS.read_text(encoding="utf-8")
        expected = {
            "单次验收成本": "Cost / Accepted",
            "已验收任务": "Accepted Runs",
            "严格缓存命中率": "Strict Cache Hit",
            "创建 PR": "Create PR",
            "PR 创建成功": "PR Created",
            "PR 已更新": "PR Updated",
            "证据等级": "Evidence",
        }
        for zh, en in expected.items():
            self.assertIn(f'"{zh}": "{en}"', text, f"Missing i18n mapping {zh} -> {en}")
        # Preserve existing anchor
        self.assertIn("var ZH_TO_EN = {", text)
        self.assertIn("var ZH_EN_RULES = [", text)

    def test_i18n_zh_en_rules_cover_dynamic_pr_and_evidence_strings(self) -> None:
        text = I18N_JS.read_text(encoding="utf-8")
        rules_match = re.search(r"var ZH_EN_RULES = \[([\s\S]*?)\n  \];", text)
        self.assertIsNotNone(rules_match, "ZH_EN_RULES block not found")
        rules_block = rules_match.group(1)

        expected_fragments = [
            "PR 创建成功",
            "PR Created: $1",
            "PR 已更新",
            "PR Updated: $1",
            "创建 PR 失败",
            "PR creation failed: $1",
            "证据等级",
            "Evidence $1",
            "无有效证据",
            "静态/编译",
            "单测通过",
            "隔离/实机验证",
            "终审放行",
        ]
        for frag in expected_fragments:
            self.assertIn(frag, rules_block, f"Missing dynamic ZH_EN_RULES fragment: {frag}")


if __name__ == "__main__":
    unittest.main()
