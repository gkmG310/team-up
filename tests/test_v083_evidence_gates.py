"""Offline unit tests for L1-L4 evidence gates and artifacts integration."""
from __future__ import annotations

import unittest

from teamupd.artifacts import evaluate_artifact_evidence
from teamupd.evidence_gates import (
    EVIDENCE_LEVELS,
    check_evidence_gate,
    classify_check_level,
    evaluate_evidence_ladder,
    format_evidence_badge,
    normalize_evidence_level,
)


class TestEvidenceGates(unittest.TestCase):
    def test_classify_check_level(self) -> None:
        self.assertEqual(classify_check_level("py_compile", ["python", "-m", "py_compile", "a.py"]), "L1")
        self.assertEqual(classify_check_level("typecheck", ["tsc", "--noEmit"]), "L1")
        self.assertEqual(classify_check_level("lint", ["ruff", "check", "src"]), "L1")

        self.assertEqual(classify_check_level("unit_tests", ["python", "-m", "unittest", "tests.test_foo"]), "L2")
        self.assertEqual(classify_check_level("backend", ["pytest", "-q"]), "L2")
        self.assertEqual(classify_check_level("frontend", ["vitest", "run"]), "L2")

        self.assertEqual(classify_check_level("docker_verify", ["docker", "run", "img"]), "L3")
        self.assertEqual(classify_check_level("live_smoke", ["python", "smoke.py"]), "L3")

    def test_full_ladder_l0_to_l4(self) -> None:
        self.assertEqual(EVIDENCE_LEVELS, ("L0", "L1", "L2", "L3", "L4"))

        # L0: no checks
        r0 = evaluate_evidence_ladder(checks=[])
        self.assertEqual(r0["level"], "L0")
        self.assertEqual(r0["badge"], format_evidence_badge("L0"))
        self.assertEqual(r0["tiers"], {"L1": False, "L2": False, "L3": False, "L4": False})

        # L1: static compile only
        r1 = evaluate_evidence_ladder(
            checks=[{"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "passed": True}]
        )
        self.assertEqual(r1["level"], "L1")
        self.assertTrue(r1["tiers"]["L1"])
        self.assertFalse(r1["tiers"]["L2"])

        # L2: static + unit tests
        checks_l2 = [
            {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "passed": True},
            {"checkName": "unittest_suite", "argv": ["python", "-m", "unittest"], "exitCode": 0},
        ]
        r2 = evaluate_evidence_ladder(checks=checks_l2)
        self.assertEqual(r2["level"], "L2")
        self.assertTrue(r2["tiers"]["L1"])
        self.assertTrue(r2["tiers"]["L2"])
        self.assertFalse(r2["tiers"]["L3"])

        # L3: L2 + isolated_verified
        r3 = evaluate_evidence_ladder(checks=checks_l2, isolated_verified=True)
        self.assertEqual(r3["level"], "L3")
        self.assertTrue(r3["tiers"]["L3"])
        self.assertFalse(r3["tiers"]["L4"])

        # L4: L3 + adversarial_approved
        r4 = evaluate_evidence_ladder(checks=checks_l2, isolated_verified=True, adversarial_approved=True)
        self.assertEqual(r4["level"], "L4")
        self.assertTrue(r4["tiers"]["L4"])
        self.assertEqual(r4["badge"], "L4 · 终审放行")

        # Continuous ladder: isolated_verified alone without L2 cannot jump to L3
        r_skip = evaluate_evidence_ladder(
            checks=[{"name": "py_compile", "passed": True}],
            isolated_verified=True,
            adversarial_approved=True,
        )
        self.assertEqual(r_skip["level"], "L1")
        self.assertFalse(r_skip["tiers"]["L3"])
        self.assertFalse(r_skip["tiers"]["L4"])

    def test_fail_closed_degradation_on_l2_failure(self) -> None:
        checks = [
            {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "passed": True},
            {"name": "unit_tests", "argv": ["pytest", "-q"], "passed": False},
        ]
        res = evaluate_evidence_ladder(
            checks=checks,
            isolated_verified=True,
            adversarial_approved=True,
            human_approved=True,
        )
        self.assertEqual(res["level"], "L1")
        self.assertTrue(res["tiers"]["L1"])
        self.assertFalse(res["tiers"]["L2"])
        self.assertFalse(res["tiers"]["L3"])
        self.assertFalse(res["tiers"]["L4"])
        self.assertEqual(len(res["failedChecks"]), 1)
        self.assertTrue(len(res["blockers"]) >= 1)

        gate = check_evidence_gate(res["level"], "L3")
        self.assertFalse(gate["passed"])
        self.assertEqual(gate["gap"], 2)

        # L1 failure caps at L0
        res_l1_fail = evaluate_evidence_ladder(
            checks=[{"name": "ruff", "passed": False}, {"name": "pytest", "passed": True}],
            isolated_verified=True,
            adversarial_approved=True,
        )
        self.assertEqual(res_l1_fail["level"], "L0")

    def test_check_evidence_gate_and_invalid_levels(self) -> None:
        self.assertEqual(normalize_evidence_level(" l2 "), "L2")
        ok_gate = check_evidence_gate("l3", "L2")
        self.assertEqual(ok_gate, {"passed": True, "achieved": "L3", "required": "L2", "gap": 0})

        short_gate = check_evidence_gate("L1", "L4")
        self.assertEqual(short_gate, {"passed": False, "achieved": "L1", "required": "L4", "gap": 3})

        for bad in ("", "L5", "tier1", None, 2):
            with self.assertRaises(ValueError):
                normalize_evidence_level(bad)
            with self.assertRaises(ValueError):
                check_evidence_gate("L2", bad)  # type: ignore[arg-type]

    def test_artifacts_evaluate_artifact_evidence_integration(self) -> None:
        res = evaluate_artifact_evidence(
            checks=[
                {"name": "py_compile", "passed": True},
                {"name": "unittest", "passed": True},
            ],
            isolated_verified=True,
            required_level="L3",
        )
        self.assertEqual(res["level"], "L3")
        self.assertEqual(res["badge"], "L3 · 隔离/实机验证")
        self.assertIn("tiers", res)
        self.assertIn("gate", res)
        self.assertTrue(res["gate"]["passed"])
        self.assertEqual(res["gate"]["gap"], 0)


if __name__ == "__main__":
    unittest.main()
