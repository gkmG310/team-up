"""Pure-stdlib static contract tests for v0.8.7 Layer 2 unit cost KPI, evidence pill, and Create PR UI."""
from __future__ import annotations

from pathlib import Path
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
        # Task evidence tier pill & Create PR button
        self.assertIn("evidenceSummary", text)
        self.assertIn("evidence-tier-pill", text)
        self.assertIn("create-pr", text)
        self.assertIn("/create-pr", text)
        self.assertIn("ready_to_accept", text)
        self.assertIn("dryRun: false", text)
        # Existing key anchors preserved
        self.assertIn("function renderAnalyticsSummary(summary)", text)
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


if __name__ == "__main__":
    unittest.main()
