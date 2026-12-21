"""Offline unit tests for teamup-worker Gemini Skill template and docs/GEMINI-WEB-MCP.md."""
from __future__ import annotations

from pathlib import Path
import re
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL_PATH = REPO_ROOT / "plugins" / "geminiweb-skill" / "SKILL.md"
DOC_PATH = REPO_ROOT / "docs" / "GEMINI-WEB-MCP.md"


class TestGeminiWebSkillAndDocs(unittest.TestCase):
    def test_skill_template_exists_and_contains_protocol_keywords(self) -> None:
        self.assertTrue(SKILL_PATH.is_file(), f"Missing Skill template: {SKILL_PATH}")
        text = SKILL_PATH.read_text(encoding="utf-8")

        self.assertRegex(text, r"(?ms)^---\s*\n.*?^name:\s*teamup-worker\s*$.*?^---\s*$")
        required_tokens = (
            "teamup_wait_for_card",
            "timeout_sec=0",
            "auto_claim=True",
            "teamup_heartbeat",
            "teamup_run_verify",
            "teamup_submit_card",
            "card.paths",
            "card.confirmedDecisions",
            "无单退出",
            "2 MiB",
            "512 KiB",
        )
        for token in required_tokens:
            self.assertIn(token, text, f"SKILL.md missing required protocol token: {token}")

    def test_skill_template_contains_no_leaked_secrets(self) -> None:
        text = SKILL_PATH.read_text(encoding="utf-8")
        forbidden_markers = (
            "tail000000",
            "teamup-ec7393ce02d5",
            "loM5s1Ew",
            "35013136",
            "tma_",
            "tmr_",
        )
        for marker in forbidden_markers:
            self.assertNotIn(marker, text, f"SKILL.md must not contain leaked marker: {marker}")

    def test_gemini_web_mcp_doc_contains_skill_link_schedule_concurrency_and_usage(self) -> None:
        self.assertTrue(DOC_PATH.is_file(), f"Missing doc: {DOC_PATH}")
        text = DOC_PATH.read_text(encoding="utf-8")

        # Relative link to Skill template must exist and resolve to a real file
        rel_target = "../plugins/geminiweb-skill/SKILL.md"
        self.assertIn(f"({rel_target})", text)
        resolved = (DOC_PATH.parent / rel_target).resolve()
        self.assertTrue(resolved.is_file(), f"Broken relative link in GEMINI-WEB-MCP.md: {resolved}")

        # Staggered 10-way minute schedule
        for minute in (":00", ":06", ":12", ":18", ":24", ":30", ":36", ":42", ":48", ":54"):
            self.assertIn(minute, text, f"GEMINI-WEB-MCP.md missing staggered minute: {minute}")

        # 10x10 concurrency, 2 MiB edit limit, and official usage URL
        self.assertTrue(
            bool(re.search(r"10\s*[×xX]\s*10", text)),
            "GEMINI-WEB-MCP.md missing 10×10 concurrency documentation",
        )
        self.assertIn("2 MiB", text)
        self.assertIn("https://gemini.google.com/usage", text)


if __name__ == "__main__":
    unittest.main()
