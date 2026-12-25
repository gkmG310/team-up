"""Tests for Gemini Web remote MCP skill template and documentation consistency."""
from __future__ import annotations

from pathlib import Path
import re
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = str(REPO_ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from teamupd import mcp_remote
from teamupd.docker_verify import DEFAULT_DOCKER_VERIFY_CONCURRENCY
from teamupd.mcp_bridge import (
    GEMINIWEB_MAX_CONCURRENCY,
    GEMINIWEB_MAX_PROJECTS,
    GEMINIWEB_PER_PROJECT_CONCURRENCY,
    _MAX_SUBMIT_ATTEMPTS,
    _WS_MAX_EDIT_BYTES,
    _WS_MAX_EDIT_FILE_BYTES,
    _WS_MAX_OUTPUT_BYTES,
    _WS_MAX_READ_LINES,
)
from trisession.readable_diff import redact_secrets_only


SKILL_PATH = REPO_ROOT / "plugins" / "geminiweb-skill" / "SKILL.md"
DOC_PATH = REPO_ROOT / "docs" / "GEMINI-WEB-MCP.md"

_SENSITIVE_MARKERS = (
    re.compile(r"C:\\Users\\", re.IGNORECASE),
    re.compile(r"/Users/[A-Za-z0-9._-]+/"),
    re.compile(r"-----BEGIN [A-Z ]+PRIVATE KEY-----"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
)


class TestGeminiWebSkillDocs(unittest.TestCase):
    def test_skill_and_doc_list_all_remote_tool_names(self) -> None:
        skill_text = SKILL_PATH.read_text(encoding="utf-8")
        doc_text = DOC_PATH.read_text(encoding="utf-8")

        remote_tools = tuple(mcp_remote.REMOTE_TOOL_NAMES)
        self.assertEqual(len(remote_tools), 10)
        for tool_name in remote_tools:
            self.assertIn(tool_name, doc_text, f"{tool_name} missing from docs/GEMINI-WEB-MCP.md")
            self.assertIn(tool_name, skill_text, f"{tool_name} missing from plugins/geminiweb-skill/SKILL.md")

    def test_concurrency_and_edit_limits_match_real_constants(self) -> None:
        skill_text = SKILL_PATH.read_text(encoding="utf-8")
        doc_text = DOC_PATH.read_text(encoding="utf-8")

        edit_file_mib = _WS_MAX_EDIT_FILE_BYTES // (1024 * 1024)
        edit_growth_kib = _WS_MAX_EDIT_BYTES // 1024
        read_output_kib = _WS_MAX_OUTPUT_BYTES // 1024

        # Concurrency constants in docs/GEMINI-WEB-MCP.md
        self.assertIn(f"{GEMINIWEB_MAX_PROJECTS}×{GEMINIWEB_PER_PROJECT_CONCURRENCY}", doc_text)
        self.assertIn(str(GEMINIWEB_MAX_CONCURRENCY), doc_text)
        self.assertIn(str(DEFAULT_DOCKER_VERIFY_CONCURRENCY), doc_text)

        # Read/edit/submit limits in docs/GEMINI-WEB-MCP.md
        self.assertIn(str(_WS_MAX_READ_LINES), doc_text)
        self.assertIn(f"{read_output_kib} KiB", doc_text)
        self.assertIn(f"{edit_file_mib} MiB", doc_text)
        self.assertIn(f"{edit_growth_kib} KiB", doc_text)
        self.assertIn(str(_MAX_SUBMIT_ATTEMPTS), doc_text)

        # Edit/submit limits in plugins/geminiweb-skill/SKILL.md
        self.assertIn(f"{edit_file_mib} MiB", skill_text)
        self.assertIn(f"{edit_growth_kib} KiB", skill_text)
        self.assertIn(str(_MAX_SUBMIT_ATTEMPTS), skill_text)

    def test_non_code_card_restrictions_and_no_evidence_param_documented(self) -> None:
        for path in (SKILL_PATH, DOC_PATH):
            text = path.read_text(encoding="utf-8")
            self.assertIn("verify_requires_code_worktree", text)
            self.assertIn("readonly_artifact_write_denied", text)
            self.assertIn("teamup_release_card", text)
            self.assertIn("evidence", text)
            self.assertIn("file", text)
            self.assertIn("controlled_op", text)

    def test_docs_and_skill_contain_no_sensitive_markers(self) -> None:
        for path in (SKILL_PATH, DOC_PATH):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(
                redact_secrets_only(text),
                text,
                f"Sensitive secret-like pattern detected in {path.name}",
            )
            for pattern in _SENSITIVE_MARKERS:
                self.assertIsNone(
                    pattern.search(text),
                    f"Sensitive marker {pattern.pattern!r} detected in {path.name}",
                )


if __name__ == "__main__":
    unittest.main()
