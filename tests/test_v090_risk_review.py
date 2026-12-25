"""Offline unit tests for Team Up v0.9.0 risk-triggered heterogeneous review module."""
from __future__ import annotations

from pathlib import Path
import unittest

from teamupd.risk_review import (
    ROLE_MODEL_FAMILIES,
    assess_change_risk,
    evaluate_auto_rework_policy,
    role_model_family,
    select_heterogeneous_reviewers,
)


class TestRoleModelFamilies(unittest.TestCase):
    def test_known_roles_mapping(self) -> None:
        expected = {
            "codex": "openai",
            "antigravity": "google",
            "gemini": "google",
            "geminiweb": "google",
            "kimicode": "moonshot",
            "kimiwork": "moonshot",
            "dsh": "multi",
            "opencode": "multi",
            "zcode": "multi",
            "codebuddy": "multi",
        }
        for role, family in expected.items():
            self.assertEqual(ROLE_MODEL_FAMILIES[role], family)
            self.assertEqual(role_model_family(role), family)
            self.assertEqual(role_model_family(f" {role.upper()} "), family)
        self.assertNotIn("claude", ROLE_MODEL_FAMILIES)

    def test_unknown_role_fallback(self) -> None:
        self.assertEqual(role_model_family("CustomBot"), "unknown:custombot")
        self.assertEqual(role_model_family("  "), "unknown:")


class TestAssessChangeRisk(unittest.TestCase):
    def test_low_risk_change(self) -> None:
        res = assess_change_risk(["docs/ROADMAP.md", "window/styles.css"], diff_text="+/* spacing tweak */")
        self.assertEqual(res["riskLevel"], "low")
        self.assertFalse(res["triggersReview"])
        self.assertEqual(res["requiredEvidenceLevel"], "L1")
        self.assertEqual(res["riskSurfaces"], [])
        self.assertEqual(res["score"], 0)

    def test_security_auth_surface_path_and_diff(self) -> None:
        by_path = assess_change_risk(["src/teamupd/remote_access.py"])
        self.assertEqual(by_path["riskLevel"], "high")
        self.assertTrue(by_path["triggersReview"])
        self.assertEqual(by_path["requiredEvidenceLevel"], "L3")
        self.assertIn("security_auth", by_path["riskSurfaces"])

        by_diff = assess_change_risk(
            ["src/teamupd/helper.py"],
            diff_text="+# enforce OAuth bearer 鉴权 and SSRF check",
        )
        self.assertEqual(by_diff["riskLevel"], "high")
        self.assertIn("security_auth", by_diff["riskSurfaces"])

    def test_concurrency_lifecycle_surface(self) -> None:
        by_path = assess_change_risk(["src/teamupd/scheduler.py"])
        self.assertEqual(by_path["riskLevel"], "high")
        self.assertEqual(by_path["requiredEvidenceLevel"], "L3")
        self.assertIn("concurrency_lifecycle", by_path["riskSurfaces"])

        by_diff = assess_change_risk(
            ["src/teamupd/helper.py"],
            diff_text="+lock = threading.Lock()\n+conn.execute('BEGIN IMMEDIATE')",
        )
        self.assertEqual(by_diff["riskLevel"], "high")
        self.assertIn("concurrency_lifecycle", by_diff["riskSurfaces"])

    def test_schema_migration_surface(self) -> None:
        by_path = assess_change_risk(["src/teamupd/store.py"])
        self.assertEqual(by_path["riskLevel"], "high")
        self.assertEqual(by_path["requiredEvidenceLevel"], "L3")
        self.assertIn("schema_migration", by_path["riskSurfaces"])

        by_diff = assess_change_risk(
            ["src/teamupd/helper.py"],
            diff_text="+ALTER TABLE cards ADD COLUMN risk_level TEXT;",
        )
        self.assertEqual(by_diff["riskLevel"], "high")
        self.assertIn("schema_migration", by_diff["riskSurfaces"])

    def test_cross_module_core_subsystems(self) -> None:
        res = assess_change_risk(
            [
                "src/teamupd/risk_review.py",
                "window/boot.js",
                "desktop/ui/index.html",
            ]
        )
        self.assertEqual(res["riskLevel"], "medium")
        self.assertTrue(res["triggersReview"])
        self.assertEqual(res["requiredEvidenceLevel"], "L2")
        self.assertIn("cross_module_core", res["riskSurfaces"])

    def test_cross_module_core_four_backend_modules(self) -> None:
        res = assess_change_risk(
            [
                "src/teamupd/a.py",
                "src/teamupd/b.py",
                "src/teamupd/c.py",
                "src/teamupd/d.py",
            ]
        )
        self.assertEqual(res["riskLevel"], "medium")
        self.assertTrue(res["triggersReview"])
        self.assertEqual(res["requiredEvidenceLevel"], "L2")
        self.assertIn("cross_module_core", res["riskSurfaces"])

    def test_v090_wave3_leading_dot_docs_and_new_high_risk_paths(self) -> None:
        dot_res = assess_change_risk(
            [".github/workflows/ci.yml", ".teamup/config.json", "src/teamupd/helper.py"]
        )
        self.assertEqual(dot_res["riskLevel"], "low")
        self.assertFalse(dot_res["triggersReview"])

        doc_res = assess_change_risk(
            ["docs/auth_guide.md", "tests/test_oauth.py", "notes/security.txt"]
        )
        self.assertEqual(doc_res["riskLevel"], "low")
        self.assertEqual(doc_res["riskSurfaces"], [])

        for path, expected_surface in (
            ("src/teamupd/mcp_bridge.py", "security_auth"),
            ("src/teamupd/mcp_fs.py", "security_auth"),
            ("src/teamupd/worker_protocol.py", "security_auth"),
            ("src/teamupd/headless_job.py", "concurrency_lifecycle"),
            ("src/teamupd/project_memory.py", "schema_migration"),
        ):
            r = assess_change_risk([path])
            self.assertEqual(r["riskLevel"], "high", path)
            self.assertIn(expected_surface, r["riskSurfaces"], path)


class TestSelectHeterogeneousReviewers(unittest.TestCase):
    def test_prefers_heterogeneous_families(self) -> None:
        res = select_heterogeneous_reviewers(
            author_roles=["antigravity"],
            candidate_roles=["geminiweb", "kimicode", "codex"],
            max_reviewers=2,
        )
        self.assertTrue(res["heterogeneous"])
        self.assertEqual(res["selected"], ["codex", "kimicode"])
        self.assertEqual(res["authorFamilies"], ["google"])
        self.assertEqual(res["reviewerFamilies"], ["openai", "moonshot"])
        self.assertEqual(res["fallbackReason"], "")

    def test_same_family_fallback_is_honest(self) -> None:
        res = select_heterogeneous_reviewers(
            author_roles=["antigravity"],
            candidate_roles=["geminiweb", "gemini"],
            max_reviewers=2,
        )
        self.assertFalse(res["heterogeneous"])
        self.assertEqual(res["selected"], ["geminiweb", "gemini"])
        self.assertEqual(res["fallbackReason"], "same_family_only")

    def test_no_available_candidates(self) -> None:
        res = select_heterogeneous_reviewers(
            author_roles=["codex"],
            candidate_roles=["codex"],
        )
        self.assertFalse(res["heterogeneous"])
        self.assertEqual(res["selected"], [])
        self.assertEqual(res["reviewerFamilies"], [])
        self.assertEqual(res["fallbackReason"], "no_candidates")

    def test_respects_distinct_family_diversity(self) -> None:
        res = select_heterogeneous_reviewers(
            author_roles=["codex"],
            candidate_roles=["geminiweb", "antigravity", "kimicode"],
            preferred_order=("antigravity", "geminiweb", "kimicode"),
            max_reviewers=2,
        )
        self.assertTrue(res["heterogeneous"])
        self.assertEqual(res["selected"], ["antigravity", "kimicode"])
        self.assertEqual(res["reviewerFamilies"], ["google", "moonshot"])


class TestEvaluateAutoReworkPolicy(unittest.TestCase):
    def setUp(self) -> None:
        self.high_risk = {"riskLevel": "high", "triggersReview": True, "requiredEvidenceLevel": "L3"}

    def test_eligible_with_rework_targets(self) -> None:
        res = evaluate_auto_rework_policy(
            review_result={
                "blocksRelease": True,
                "reworkTargets": ["src/teamupd/risk_review.py"],
            },
            risk_assessment=self.high_risk,
            prior_auto_rework_rounds=0,
            max_auto_rework_rounds=1,
            enabled=True,
        )
        self.assertTrue(res["shouldAutoRework"])
        self.assertEqual(res["nextRound"], 1)
        self.assertEqual(res["remainingRounds"], 0)
        self.assertEqual(res["reason"], "blocker_auto_rework_eligible")
        self.assertEqual(res["targetFiles"], ["src/teamupd/risk_review.py"])

    def test_eligible_with_blocker_finding_file(self) -> None:
        res = evaluate_auto_rework_policy(
            review_result={
                "blocksRelease": True,
                "findings": [
                    {"severity": "minor", "file": "docs/README.md"},
                    {"severity": "blocker", "file": "src/teamupd/remote_access.py"},
                ],
            },
            risk_assessment=self.high_risk,
        )
        self.assertTrue(res["shouldAutoRework"])
        self.assertEqual(res["targetFiles"], ["src/teamupd/remote_access.py"])

    def test_disabled_guard(self) -> None:
        res = evaluate_auto_rework_policy(
            review_result={"blocksRelease": True, "reworkTargets": ["src/teamupd/a.py"]},
            risk_assessment=self.high_risk,
            enabled=False,
        )
        self.assertFalse(res["shouldAutoRework"])
        self.assertEqual(res["reason"], "disabled")

    def test_not_blocked_guard(self) -> None:
        res = evaluate_auto_rework_policy(
            review_result={"blocksRelease": False, "reworkTargets": ["src/teamupd/a.py"]},
            risk_assessment=self.high_risk,
        )
        self.assertFalse(res["shouldAutoRework"])
        self.assertEqual(res["reason"], "not_blocked")

    def test_cap_reached_and_hard_clamp(self) -> None:
        default_cap = evaluate_auto_rework_policy(
            review_result={"blocksRelease": True, "reworkTargets": ["src/teamupd/a.py"]},
            risk_assessment=self.high_risk,
            prior_auto_rework_rounds=1,
            max_auto_rework_rounds=1,
        )
        self.assertFalse(default_cap["shouldAutoRework"])
        self.assertEqual(default_cap["reason"], "auto_rework_cap_reached")
        self.assertEqual(default_cap["remainingRounds"], 0)

        # Hard clamp upper bound to 2 even if caller requests 5
        clamped_upper = evaluate_auto_rework_policy(
            review_result={"blocksRelease": True, "reworkTargets": ["src/teamupd/a.py"]},
            risk_assessment=self.high_risk,
            prior_auto_rework_rounds=2,
            max_auto_rework_rounds=5,
        )
        self.assertFalse(clamped_upper["shouldAutoRework"])
        self.assertEqual(clamped_upper["reason"], "auto_rework_cap_reached")

        # Hard clamp lower bound to 0 even if caller requests -1
        clamped_lower = evaluate_auto_rework_policy(
            review_result={"blocksRelease": True, "reworkTargets": ["src/teamupd/a.py"]},
            risk_assessment=self.high_risk,
            prior_auto_rework_rounds=0,
            max_auto_rework_rounds=-1,
        )
        self.assertFalse(clamped_lower["shouldAutoRework"])
        self.assertEqual(clamped_lower["reason"], "auto_rework_cap_reached")

    def test_no_actionable_targets_guard(self) -> None:
        res = evaluate_auto_rework_policy(
            review_result={
                "blocksRelease": True,
                "findings": [{"severity": "blocker", "message": "missing file"}],
            },
            risk_assessment=self.high_risk,
        )
        self.assertFalse(res["shouldAutoRework"])
        self.assertEqual(res["reason"], "no_actionable_targets")
        self.assertEqual(res["targetFiles"], [])


class TestLineEndings(unittest.TestCase):
    def test_pure_lf(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        for rel in ("src/teamupd/risk_review.py", "tests/test_v090_risk_review.py"):
            raw = (repo_root / rel).read_bytes()
            self.assertNotIn(b"\r", raw, f"Expected pure LF line endings in {rel}")


if __name__ == "__main__":
    unittest.main()
