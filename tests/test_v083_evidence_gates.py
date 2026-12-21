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

    def test_no_tier_jump_without_l1_l2_even_with_live_smoke_passed(self) -> None:
        # No checks + live_smoke_passed=True -> MUST stay L0 (never jump to L3/L4).
        r_empty = evaluate_evidence_ladder(
            checks=[],
            live_smoke_passed=True,
            adversarial_approved=True,
            human_approved=True,
        )
        self.assertEqual(r_empty["level"], "L0")
        self.assertEqual(r_empty["tiers"], {"L1": False, "L2": False, "L3": False, "L4": False})
        self.assertTrue(r_empty["blockers"])

        # L1 only + live_smoke_passed=True -> MUST stay L1 (no L2 -> no L3).
        r_l1 = evaluate_evidence_ladder(
            checks=[{"name": "py_compile", "passed": True}],
            live_smoke_passed=True,
            adversarial_approved=True,
        )
        self.assertEqual(r_l1["level"], "L1")
        self.assertTrue(r_l1["tiers"]["L1"])
        self.assertFalse(r_l1["tiers"]["L2"])
        self.assertFalse(r_l1["tiers"]["L3"])
        self.assertFalse(r_l1["tiers"]["L4"])

        # L2 only without L1 -> MUST stay L0 (cannot light up L1/L2 without L1 evidence).
        r_l2_only = evaluate_evidence_ladder(
            checks=[{"name": "pytest", "argv": ["pytest", "-q"], "passed": True}],
            isolated_verified=True,
            live_smoke_passed=True,
        )
        self.assertEqual(r_l2_only["level"], "L0")
        self.assertFalse(r_l2_only["tiers"]["L1"])
        self.assertFalse(r_l2_only["tiers"]["L2"])
        self.assertFalse(r_l2_only["tiers"]["L3"])
        self.assertTrue(r_l2_only["blockers"])

    def test_reject_self_reported_level_elevation_and_invalid_levels(self) -> None:
        # Self-reported L3 on L1 check cannot elevate to L3 (and L3 check name alone cannot light L3).
        r_spoof_l3 = evaluate_evidence_ladder(
            checks=[
                {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "passed": True, "level": "L3"},
                {"name": "unittest", "argv": ["python", "-m", "unittest"], "passed": True, "level": "L3"},
                {"name": "live_smoke", "passed": True, "level": "L3"},
            ],
        )
        self.assertEqual(r_spoof_l3["level"], "L2")
        self.assertFalse(r_spoof_l3["tiers"]["L3"])

        # Self-reported L4 / L9 -> fail-closed passed=False + recorded in blockers.
        for bad_lvl in ("L4", "L9", "L0", "invalid", 3):
            r_bad = evaluate_evidence_ladder(
                checks=[
                    {"name": "py_compile", "passed": True, "level": bad_lvl},
                    {"name": "unittest", "passed": True},
                ],
                isolated_verified=True,
            )
            self.assertEqual(r_bad["level"], "L0")
            self.assertEqual(len(r_bad["failedChecks"]), 1)
            self.assertFalse(r_bad["failedChecks"][0]["passed"])
            self.assertTrue(r_bad["blockers"])

    def test_verdict_fields_logical_and_and_strict_int_exit_code(self) -> None:
        # passed=True but exitCode=1 -> MUST fail.
        r_conflict = evaluate_evidence_ladder(
            checks=[{"name": "py_compile", "passed": True, "exitCode": 1}]
        )
        self.assertEqual(r_conflict["level"], "L0")
        self.assertEqual(len(r_conflict["failedChecks"]), 1)

        # ok=True but passed=False -> MUST fail.
        r_conflict2 = evaluate_evidence_ladder(
            checks=[{"name": "py_compile", "ok": True, "passed": False}]
        )
        self.assertEqual(r_conflict2["level"], "L0")

        # Float 0.0 and bool False MUST be rejected as exitCode / exit_code.
        for bad_code in (0.0, False, True, "0", None):
            r_bad_code = evaluate_evidence_ladder(
                checks=[{"name": "py_compile", "exitCode": bad_code}]
            )
            self.assertEqual(r_bad_code["level"], "L0")
            r_bad_snake = evaluate_evidence_ladder(
                checks=[{"name": "py_compile", "exit_code": bad_code}]
            )
            self.assertEqual(r_bad_snake["level"], "L0")

        # Strict int 0 + passed=True -> passes.
        r_ok = evaluate_evidence_ladder(
            checks=[{"name": "py_compile", "passed": True, "ok": True, "exitCode": 0, "exit_code": 0}]
        )
        self.assertEqual(r_ok["level"], "L1")

    def test_classify_check_level_ignores_paths_and_args_and_fails_closed_unknown(self) -> None:
        # File paths and -k arguments must NOT trigger false elevation to L3 or L2.
        self.assertEqual(
            classify_check_level("py_compile", ["python", "-m", "py_compile", "src/docker/foo.py"]),
            "L1",
        )
        self.assertEqual(
            classify_check_level("lint", ["eslint", "playwright.config.ts"]),
            "L1",
        )
        self.assertEqual(
            classify_check_level("unit_tests", ["pytest", "-k", "smoke"]),
            "L2",
        )
        self.assertEqual(
            classify_check_level("read_file", ["cat", "tests.txt"]),
            "L0",
        )
        self.assertEqual(classify_check_level("", None), "L0")
        self.assertEqual(classify_check_level("   ", []), "L0")
        self.assertEqual(classify_check_level("unknown_step", ["echo", "ok"]), "L0")

        # Unknown / empty check name fails closed and does NOT count as L1 pass.
        r_unk = evaluate_evidence_ladder(
            checks=[{"name": "", "passed": True}]
        )
        self.assertEqual(r_unk["level"], "L0")
        self.assertFalse(r_unk["tiers"]["L1"])
        self.assertTrue(r_unk["blockers"])

    def test_invalid_checks_container_and_non_mapping_elements(self) -> None:
        for bad_checks in ("abc", b"abc", {"name": "py_compile", "passed": True}, 42):
            res = evaluate_evidence_ladder(
                checks=bad_checks,  # type: ignore[arg-type]
                isolated_verified=True,
                live_smoke_passed=True,
                adversarial_approved=True,
            )
            self.assertEqual(res["level"], "L0")
            self.assertEqual(res["tiers"], {"L1": False, "L2": False, "L3": False, "L4": False})
            self.assertTrue(res["blockers"])

        # Non-Mapping element inside checks fails closed.
        res_elem = evaluate_evidence_ladder(
            checks=[
                {"name": "py_compile", "passed": True},
                "not-a-mapping",  # type: ignore[list-item]
            ]
        )
        self.assertEqual(res_elem["level"], "L0")
        self.assertEqual(len(res_elem["failedChecks"]), 1)
        self.assertTrue(res_elem["blockers"])

    def test_artifacts_rejects_legacy_readback_confirmed_record(self) -> None:
        res = evaluate_artifact_evidence(
            checks=[
                {"kind": "readback_confirmed", "ok": True, "outcome": "applied", "readbackState": "confirmed"}
            ],
            required_level="L1",
        )
        self.assertEqual(res["level"], "L0")
        self.assertEqual(res["badge"], format_evidence_badge("L0"))
        self.assertFalse(res["tiers"]["L1"])
        self.assertFalse(res["gate"]["passed"])
        self.assertEqual(res["gate"]["gap"], 1)
        self.assertTrue(res["blockers"])
        self.assertEqual(res["failedChecks"][0]["name"], "readback_confirmed")
        self.assertNotEqual(res["failedChecks"][0]["name"], "check-1")


if __name__ == "__main__":
    unittest.main()
