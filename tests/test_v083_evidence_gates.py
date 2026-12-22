"""Offline unit tests for L1-L4 evidence gates and artifacts integration."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.artifacts import evaluate_artifact_evidence
from teamupd.evidence_gates import (
    EVIDENCE_LEVELS,
    check_evidence_gate,
    classify_check_level,
    evaluate_evidence_ladder,
    format_evidence_badge,
    normalize_evidence_level,
    run_python_test_check,
)


class TestEvidenceGates(unittest.TestCase):
    def real_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "test_pass.py").write_text(
                "import unittest\nclass TestPass(unittest.TestCase):\n    def test_ok(self): pass\n",
                encoding="utf-8",
            )
            return run_python_test_check("unittest", ["test_pass"], cwd=Path(tmp))

    def assert_unverified(self, result):
        self.assertEqual(result["level"], "L1", result)
        self.assertFalse(result["gate"]["passed"], result)
        self.assertEqual(result["failedChecks"][0]["verdict"], "unverified", result)
        self.assertIn("没法确认", " ".join(result["blockers"]))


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
            self.real_check(),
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
                self.real_check(),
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
            checks=[self.real_check()],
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
                self.real_check(),
                {"name": "live_smoke", "passed": True, "level": "L3"},
            ],
        )
        self.assertEqual(r_spoof_l3["level"], "L2")
        self.assertFalse(r_spoof_l3["tiers"]["L3"])

        # Self-reported L4 / L9 -> fail-closed passed=False + recorded in blockers.
        actual = self.real_check()
        for bad_lvl in ("L4", "L9", "L0", "invalid", 3):
            r_bad = evaluate_evidence_ladder(
                checks=[
                    {"name": "py_compile", "passed": True, "level": bad_lvl},
                    actual,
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

    def test_reject_version_and_help_probes_regardless_of_check_name(self) -> None:
        # ruff --version + pytest --version (exitCode=0) MUST NOT pass L2.
        r_ver = evaluate_artifact_evidence(
            checks=[
                {"name": "lint", "argv": ["ruff", "--version"], "exitCode": 0},
                {"name": "unit_tests", "argv": ["pytest", "--version"], "exitCode": 0},
            ],
            required_level="L2",
        )
        self.assertEqual(r_ver["level"], "L0")
        self.assertFalse(r_ver["tiers"]["L1"])
        self.assertFalse(r_ver["tiers"]["L2"])
        self.assertFalse(r_ver["gate"]["passed"])

        # python -V + python -V (exitCode=0, names lint/unit_tests) MUST NOT pass L2.
        r_py_v = evaluate_artifact_evidence(
            checks=[
                {"name": "lint", "argv": ["python", "-V"], "exitCode": 0},
                {"name": "unit_tests", "argv": ["python", "-V"], "exitCode": 0},
            ],
            required_level="L2",
        )
        self.assertEqual(r_py_v["level"], "L0")
        self.assertFalse(r_py_v["tiers"]["L1"])
        self.assertFalse(r_py_v["tiers"]["L2"])
        self.assertFalse(r_py_v["gate"]["passed"])

        # Additional help/version probes (python --help, tsc -v, ruff help, python -m pytest --version).
        for name, argv in (
            ("lint", ["python", "--help"]),
            ("unit_tests", ["python", "-h"]),
            ("typecheck", ["tsc", "-v"]),
            ("lint", ["eslint", "-v"]),
            ("lint", ["ruff", "help"]),
            ("lint", ["ruff", "-v"]),
            ("unit_tests", ["python", "-m", "pytest", "--version"]),
            ("unit_tests", ["uv", "run", "pytest", "--help"]),
        ):
            self.assertEqual(classify_check_level(name, argv), "L0", msg=f"{name}: {argv}")

    def test_reject_legacy_readback_confirmed_even_with_lint_name(self) -> None:
        entry = {"kind": "readback_confirmed", "name": "lint", "ok": True}
        r_art = evaluate_artifact_evidence(checks=[entry], required_level="L1")
        self.assertEqual(r_art["level"], "L0")
        self.assertFalse(r_art["tiers"]["L1"])
        self.assertFalse(r_art["gate"]["passed"])

        r_lad = evaluate_evidence_ladder(checks=[entry])
        self.assertEqual(r_lad["level"], "L0")
        self.assertFalse(r_lad["tiers"]["L1"])
        self.assertTrue(r_lad["blockers"])

    def test_reject_unknown_executable_and_malformed_argv_from_l1_l2(self) -> None:
        bad_argvs: list[object] = [
            ["echo", "ok"],
            ["true"],
            [],
            "ruff check .",
            123,
            ["ruff", 123],
            ["ruff", ""],
            ["   "],
        ]
        for bad_argv in bad_argvs:
            r_l1 = evaluate_artifact_evidence(
                checks=[{"name": "lint", "argv": bad_argv, "exitCode": 0}],
                required_level="L1",
            )
            self.assertEqual(r_l1["level"], "L0", msg=f"L1 should reject argv={bad_argv!r}")
            self.assertFalse(r_l1["tiers"]["L1"])
            self.assertFalse(r_l1["gate"]["passed"])

            r_l2 = evaluate_artifact_evidence(
                checks=[
                    {"name": "lint", "argv": ["ruff", "check", "."], "exitCode": 0},
                    {"name": "unit_tests", "argv": bad_argv, "exitCode": 0},
                ],
                required_level="L2",
            )
            self.assertEqual(r_l2["level"], "L0", msg=f"L2 should reject argv={bad_argv!r}")
            self.assertFalse(r_l2["tiers"]["L2"])
            self.assertFalse(r_l2["gate"]["passed"])

    def test_exit_zero_without_receipt_is_unknown_and_nonzero_exit_fails(self) -> None:
        # A command name and exit status alone are not execution evidence.
        r_pass = evaluate_artifact_evidence(
            checks=[
                {"name": "lint", "argv": ["ruff", "check", "."], "exitCode": 0},
                {"name": "unit_tests", "argv": ["pytest", "-q"], "exitCode": 0},
            ],
            required_level="L2",
        )
        self.assert_unverified(r_pass)

        # The same applies to module invocations.
        r_py = evaluate_artifact_evidence(
            checks=[
                {"name": "compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0},
                {"name": "unit_tests", "argv": ["python", "-B", "-m", "unittest", "tests.test_foo", "-v"], "exitCode": 0},
            ],
            required_level="L2",
        )
        self.assert_unverified(r_py)
        r_fail = evaluate_artifact_evidence(
            checks=[
                {"name": "lint", "argv": ["ruff", "check", "."], "exitCode": 0},
                {"name": "unit_tests", "argv": ["pytest", "-q"], "exitCode": 1},
            ],
            required_level="L2",
        )
        self.assertEqual(r_fail["level"], "L1")
        self.assertTrue(r_fail["tiers"]["L1"])
        self.assertFalse(r_fail["tiers"]["L2"])
        self.assertFalse(r_fail["gate"]["passed"])

    def test_reject_dry_run_info_subcommands_and_bare_targets(self) -> None:
        non_exec = (
            ["pytest", "--collect-only"],
            ["pytest", "--co"],
            ["pytest", "--fixtures"],
            ["pytest", "--markers"],
            ["python", "-m", "pytest", "--collect-only"],
            ["cargo", "test", "--no-run"],
            ["docker", "-v"],
            ["podman", "-v"],
            ["docker", "info"],
            ["ruff", "rule", "E501"],
            ["ruff", "linter"],
            ["ruff", "--show-settings"],
            ["ruff"],
            ["tsc", "--showConfig"],
            ["node", "-c"],
            ["python", "-m", "py_compile"],
        )
        for argv in non_exec:
            self.assertEqual(classify_check_level("check", argv), "L0", msg=f"should be L0: {argv}")
            res = evaluate_artifact_evidence(
                checks=[{"name": "check", "argv": argv, "exitCode": 0}],
                required_level="L1",
            )
            self.assertEqual(res["level"], "L0", msg=f"should stay L0: {argv}")
            self.assertFalse(res["gate"]["passed"])

        # Real invocations with targets still classify properly.
        self.assertEqual(classify_check_level("check", ["node", "-c", "app.js"]), "L1")
        self.assertEqual(classify_check_level("check", ["python", "-m", "py_compile", "app.py"]), "L1")
        self.assertEqual(classify_check_level("check", ["docker", "run", "--rm", "alpine", "echo", "ok"]), "L3")

    def test_reject_plan_and_enumeration_flags_and_equals_prefixes(self) -> None:
        non_exec_l2 = (
            ["pytest", "--setup-plan", "-q"],
            ["python", "-m", "pytest", "--setup-plan", "-q"],
            ["pytest", "--setup-only"],
            ["pytest", "--fixtures-per-test"],
            ["pytest", "--cache-show"],
            ["pytest", "--trace-config"],
            ["pytest", "--list"],
            ["jest", "--listTests"],
            ["vitest", "--list-tests"],
            ["cargo", "test", "--list"],
            ["go", "test", "-list", ".*"],
            ["go", "test", "-list=.*"],
            ["pytest", "--setup-plan=foo"],
            ["pytest", "--cache-show=bar"],
            ["pytest", "--collect-only=1"],
        )
        for argv in non_exec_l2:
            self.assertEqual(classify_check_level("unit_tests", argv), "L0", msg=f"should be L0: {argv}")
            res = evaluate_artifact_evidence(
                checks=[
                    {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0},
                    {"name": "unit_tests", "argv": argv, "exitCode": 0},
                ],
                required_level="L2",
            )
            self.assertEqual(res["level"], "L0", msg=f"should stay L0: {argv}")
            self.assertFalse(res["tiers"]["L2"])
            self.assertFalse(res["gate"]["passed"])

        for ok_argv in (["pytest", "-q"], ["pytest", "-v"], ["python", "-m", "pytest", "-q"]):
            self.assertEqual(classify_check_level("unit_tests", ok_argv), "L2")
            res_ok = evaluate_artifact_evidence(
                checks=[
                    {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0},
                    {"name": "unit_tests", "argv": ok_argv, "exitCode": 0},
                ],
                required_level="L2",
            )
            self.assert_unverified(res_ok)

    def test_reject_zero_executed_l2_counts_and_output_markers(self) -> None:
        l1_check = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        bad_extras: tuple[dict[str, object], ...] = (
            {"testsRun": 0},
            {"tests_run": 0},
            {"executedCount": -1},
            {"executed_count": 0},
            {"ran": False},
            {"testsRun": True},
            {"testsRun": 1.0},
            {"ran": "1"},
            {"stdout": "no tests ran in 0.01s"},
            {"stdout": "collected 0 items\n"},
            {"stdout": "Ran 0 tests in 0.000s\n\nOK"},
            {"output": "No Tests Ran"},
            {"output": "Collected 0 items"},
            {"output": "Ran 0 tests in 0.001s"},
        )
        for extra in bad_extras:
            l2_check: dict[str, object] = {
                "name": "unit_tests",
                "argv": ["pytest", "-q"],
                "exitCode": 0,
            }
            l2_check.update(extra)
            res = evaluate_artifact_evidence(
                checks=[l1_check, l2_check],
                required_level="L2",
            )
            self.assertEqual(res["level"], "L1", msg=f"should degrade to L1 for {extra!r}")
            self.assertTrue(res["tiers"]["L1"])
            self.assertFalse(res["tiers"]["L2"])
            self.assertFalse(res["gate"]["passed"])
            self.assertEqual(len(res["failedChecks"]), 1)
            self.assertEqual(res["failedChecks"][0].get("reason"), "missing_framework_result")

        for good_extra in ({"testsRun": 3}, {"ran": 1}, {"testsRun": None}, {"stdout": "2 passed in 0.05s"}):
            l2_ok: dict[str, object] = {
                "name": "unit_tests",
                "argv": ["pytest", "-q"],
                "exitCode": 0,
            }
            l2_ok.update(good_extra)
            res_ok = evaluate_artifact_evidence(
                checks=[l1_check, l2_ok],
                required_level="L2",
            )
            self.assert_unverified(res_ok)

    def test_subprocess_pytest_setup_plan_and_failing_test_rejected_for_l2(self) -> None:
        if importlib.util.find_spec("pytest") is None:
            self.skipTest("pytest is not installed in this environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            import os

            sample = Path(tmpdir) / "test_sample.py"
            sample.write_text("def test_false():\n    assert False\n", encoding="utf-8")
            env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}

            py_compile_argv = [sys.executable, "-m", "py_compile", str(sample)]
            r_compile = subprocess.run(py_compile_argv, cwd=tmpdir, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r_compile.returncode, 0)

            setup_plan_argv = [sys.executable, "-m", "pytest", "--setup-plan", "-q", str(sample)]
            r_plan = subprocess.run(setup_plan_argv, cwd=tmpdir, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r_plan.returncode, 0)

            ev_plan = evaluate_artifact_evidence(
                checks=[
                    {"name": "py_compile", "argv": py_compile_argv, "exitCode": r_compile.returncode},
                    {
                        "name": "unit_tests",
                        "argv": setup_plan_argv,
                        "exitCode": r_plan.returncode,
                        "stdout": r_plan.stdout,
                    },
                ],
                required_level="L2",
            )
            self.assertEqual(ev_plan["level"], "L0")
            self.assertFalse(ev_plan["tiers"]["L2"])
            self.assertFalse(ev_plan["gate"]["passed"])

            pytest_argv = [sys.executable, "-m", "pytest", "-q", str(sample)]
            r_pytest = subprocess.run(pytest_argv, cwd=tmpdir, env=env, capture_output=True, text=True, check=False)
            self.assertEqual(r_pytest.returncode, 1)

            ev_real = evaluate_artifact_evidence(
                checks=[
                    {"name": "py_compile", "argv": py_compile_argv, "exitCode": r_compile.returncode},
                    {
                        "name": "unit_tests",
                        "argv": pytest_argv,
                        "exitCode": r_pytest.returncode,
                        "stdout": r_pytest.stdout,
                    },
                ],
                required_level="L2",
            )
            self.assertEqual(ev_real["level"], "L1")
            self.assertFalse(ev_real["tiers"]["L2"])
            self.assertFalse(ev_real["gate"]["passed"])

    def test_reject_stderr_preview_deselected_and_addopts_bypasses(self) -> None:
        base_compile = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        for bad_l2 in (
            {"name": "unit_tests", "argv": ["python", "-m", "unittest", "discover"], "exitCode": 0, "stderr": "Ran 0 tests in 0.000s\n\nOK"},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-q"], "exitCode": 0, "outputPreview": "no tests ran in 0.01s"},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-q"], "exitCode": 0, "stdout": "5 deselected in 0.01s"},
            {"name": "unit_tests", "argv": ["go", "test", "-run", "^$", "./..."], "exitCode": 0, "stdout": "ok pkg 0.001s [no tests to run]"},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-o", "addopts=--setup-plan", "-q"], "exitCode": 0},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-o", "addopts=--collect-only"], "exitCode": 0},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "--override-ini=addopts=--setup-plan"], "exitCode": 0},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "--funcargs"], "exitCode": 0},
        ):
            ev = evaluate_artifact_evidence(checks=[base_compile, bad_l2], required_level="L2")
            self.assertFalse(ev["tiers"]["L2"], msg=f"should reject L2: {bad_l2!r}")
            self.assertFalse(ev["gate"]["passed"], msg=f"should fail gate: {bad_l2!r}")

        # Text alone cannot establish a framework outcome.
        ev_mixed = evaluate_artifact_evidence(
            checks=[
                base_compile,
                {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-q"], "exitCode": 0, "stdout": "3 passed, 2 deselected in 0.12s"},
            ],
            required_level="L2",
        )
        self.assert_unverified(ev_mixed)

    def test_r4_collectonly_pytest_ini_and_partial_k_consistency(self) -> None:
        import importlib.util
        import os
        import subprocess
        import sys
        import tempfile

        if importlib.util.find_spec("pytest") is None:
            self.skipTest("pytest is not installed in this environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir)
            (p / "test_sample.py").write_text(
                "def test_yes(): assert True\ndef test_no(): assert False\n",
                encoding="utf-8",
            )
            env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONPATH": "", "PYTEST_ADDOPTS": ""}

            def _run(module: str, args: list[str]):
                if module == "pytest":
                    return run_python_test_check(module, args, cwd=p, env=env)
                argv = [sys.executable, "-B", "-m", module, *args]
                r = subprocess.run(argv, cwd=tmpdir, env=env, capture_output=True, text=True, check=False)
                return {
                    "name": module,
                    "argv": argv,
                    "exitCode": r.returncode,
                    "stdout": r.stdout,
                    "stderr": r.stderr,
                }

            compile_rec = _run("py_compile", ["test_sample.py"])
            for opts, want_level, want_pass in (
                (["--collectonly"], "L1", False),
                (["-oaddopts=--collect-only"], "L1", False),
                (["-k", "yes"], "L2", True),
                (["-k", "yes", "-q"], "L2", True),
                (["-q"], "L1", False),
            ):
                rec = _run("pytest", opts)
                out = evaluate_artifact_evidence(checks=[compile_rec, rec], required_level="L2")
                self.assertEqual(out["level"], want_level, msg=f"opts={opts} out={out}")
                self.assertEqual(out["gate"]["passed"], want_pass, msg=f"opts={opts} out={out}")

            # pytest.ini addopts=--collect-only + `pytest -q` must NOT promote to L2.
            (p / "pytest.ini").write_text("[pytest]\naddopts=--collect-only\n", encoding="utf-8")
            rec_ini = _run("pytest", ["-q"])
            out_ini = evaluate_artifact_evidence(checks=[compile_rec, rec_ini], required_level="L2")
            self.assertEqual(out_ini["level"], "L1", msg=f"ini out={out_ini}")
            self.assertFalse(out_ini["gate"]["passed"])

            # pytest.ini addopts=--collect-only + `pytest -qq` (prints only `file.py: N`) must NOT promote to L2.
            rec_ini_qq = _run("pytest", ["-qq"])
            out_ini_qq = evaluate_artifact_evidence(checks=[compile_rec, rec_ini_qq], required_level="L2")
            self.assertEqual(out_ini_qq["level"], "L1", msg=f"ini -qq out={out_ini_qq}")
            self.assertFalse(out_ini_qq["gate"]["passed"])

    def test_r4_adversarial_addopts_quoting_and_collect_spoof(self) -> None:
        base_compile = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        for bad_l2 in (
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-o=addopts=--collect-only"], "exitCode": 0},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-o", "addopts='--collect-only'"], "exitCode": 0},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-o", 'addopts="--co"'], "exitCode": 0},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "--override-ini=addopts='--collect-only'"], "exitCode": 0},
            {"name": "unit_tests", "argv": ["python", "-B", "-m", "pytest", "-qq"], "exitCode": 0, "stdout": "test_a.py: 2\n\n"},
            {
                "name": "unit_tests",
                "argv": ["python", "-m", "pytest", "-q"],
                "exitCode": 0,
                "stdout": "test_a.py::test_x[1 passed]\n\n1 test collected in 0.01s\n",
            },
        ):
            ev = evaluate_artifact_evidence(checks=[base_compile, bad_l2], required_level="L2")
            self.assertFalse(ev["tiers"]["L2"], msg=f"should reject L2: {bad_l2!r}")
            self.assertFalse(ev["gate"]["passed"], msg=f"should fail gate: {bad_l2!r}")

        # Text alone cannot establish a framework outcome.
        ev_qq = evaluate_artifact_evidence(
            checks=[
                base_compile,
                {"name": "unit_tests", "argv": ["python", "-B", "-m", "pytest", "-qq"], "exitCode": 0, "stdout": "..   [100%]\n"},
            ],
            required_level="L2",
        )
        self.assert_unverified(ev_qq)

    def test_r5_empty_output_skipped_and_filename_spoof_unit(self) -> None:
        base_compile = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}

        # All-skipped outputs (default, -q, -qq, -qq -s, ANSI colored), filename spoofs, and empty output fields MUST fail L2.
        for bad_l2 in (
            {"name": "unit_tests", "argv": ["python", "-m", "pytest"], "exitCode": 0, "stdout": "=== 1 skipped in 0.01s ===\n"},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-q"], "exitCode": 0, "stdout": "s [100%]\n1 skipped in 0.01s\n"},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-qq"], "exitCode": 0, "stdout": "s [100%]\n"},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-qq", "-s"], "exitCode": 0, "stdout": "s\n"},
            {
                "name": "unit_tests",
                "argv": ["python", "-m", "pytest", "--color=yes"],
                "exitCode": 0,
                "stdout": "\x1b[33m1 skipped in 0.01s\x1b[0m\n",
            },
            {
                "name": "unit_tests",
                "argv": ["python", "-m", "pytest", "-q"],
                "exitCode": 0,
                "stdout": "1 passed-test_test.py::test_yes\n\n1/2 tests collected (1 deselected) in 0.01s\n",
            },
            {
                "name": "unit_tests",
                "argv": ["python", "-m", "pytest", "-q"],
                "exitCode": 0,
                "stdout": "1 passed-test_test.py::test_yes\ncollected 2 items / 1 deselected / 1 selected\n",
            },
            {
                "name": "unit_tests",
                "argv": ["python", "-m", "pytest", "-q"],
                "exitCode": 0,
                "stdout": "1 passed-test_test.py::test_yes\n",
            },
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-q"], "exitCode": 0, "stdout": ""},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-q"], "exitCode": 0, "stdout": "", "stderr": ""},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-q"], "exitCode": 0, "output": "   \n\t"},
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-q"], "exitCode": 0, "outputPreview": ""},
            {
                "name": "unit_tests",
                "argv": ["python", "-m", "pytest", "-q"],
                "exitCode": 0,
                "stdout": "\x1b[32m\x1b[0m",
            },
        ):
            ev = evaluate_artifact_evidence(checks=[base_compile, bad_l2], required_level="L2")
            self.assertEqual(ev["level"], "L1", msg=f"should degrade to L1: {bad_l2!r}")
            self.assertFalse(ev["tiers"]["L2"], msg=f"should reject L2: {bad_l2!r}")
            self.assertFalse(ev["gate"]["passed"], msg=f"should fail gate: {bad_l2!r}")
            self.assertEqual(ev["failedChecks"][0].get("reason"), "missing_framework_result")

        # Omitted output fields, explicit testsRun=2 overriding empty stdout/stderr, and real passing formats cannot establish L2.
        for good_l2 in (
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-q"], "exitCode": 0},
            {
                "name": "unit_tests",
                "argv": ["python", "-m", "pytest", "-q"],
                "exitCode": 0,
                "stdout": "",
                "stderr": "",
                "testsRun": 2,
            },
            {
                "name": "unit_tests",
                "argv": ["python", "-m", "pytest", "--color=yes"],
                "exitCode": 0,
                "stdout": "\x1b[32m.\x1b[0m\x1b[32m [100%]\x1b[0m\n\x1b[32m1 passed in 0.01s\x1b[0m\n",
            },
            {"name": "unit_tests", "argv": ["python", "-m", "pytest", "-qq", "-s"], "exitCode": 0, "stdout": ".\n"},
            {
                "name": "unit_tests",
                "argv": ["python", "-m", "pytest", "-qq", "-o", "console_output_style=count"],
                "exitCode": 0,
                "stdout": ". [1/1]\n",
            },
            {
                "name": "unit_tests",
                "argv": ["python", "-m", "pytest", "-q"],
                "exitCode": 0,
                "stdout": "s. [100%]\n1 passed, 1 skipped in 0.01s\n",
            },
        ):
            ev = evaluate_artifact_evidence(checks=[base_compile, good_l2], required_level="L2")
            self.assert_unverified(ev)

    def test_r5_subprocess_pytest_all_skipped_spoof_and_passing_modes(self) -> None:
        import os

        if importlib.util.find_spec("pytest") is None:
            self.skipTest("pytest is not installed in this environment")

        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir)
            marker = p / "executed.marker"
            env = {
                **os.environ,
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTHONPATH": "",
                "PYTEST_ADDOPTS": "",
            }

            def _run(module: str, args: list[str]):
                if module == "pytest":
                    return run_python_test_check(module, args, cwd=p, env=env)
                argv = [sys.executable, "-B", "-m", module, *args]
                r = subprocess.run(argv, cwd=tmpdir, env=env, capture_output=True, text=True, check=False)
                return {
                    "name": module,
                    "argv": argv,
                    "exitCode": r.returncode,
                    "stdout": r.stdout,
                    "stderr": r.stderr,
                }

            # 1. All-skipped tests ('', '-q', '-qq'): marker MUST NOT exist and level MUST stay L1.
            skip_file = p / "test_all_skipped.py"
            skip_file.write_text(
                "from pathlib import Path\n"
                "import pytest\n\n"
                "@pytest.mark.skip(reason='always skipped')\n"
                "def test_skipped():\n"
                f"    Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
                "    assert True\n",
                encoding="utf-8",
            )
            compile_skip = _run("py_compile", [skip_file.name])
            self.assertEqual(compile_skip["exitCode"], 0)
            for flag in ("", "-q", "-qq"):
                if marker.exists():
                    marker.unlink()
                args = [skip_file.name] if not flag else [flag, skip_file.name]
                rec = _run("pytest", args)
                self.assertFalse(marker.exists(), msg=f"skipped test must not execute ({flag!r})")
                out = evaluate_artifact_evidence(checks=[compile_skip, rec], required_level="L2")
                self.assertEqual(out["level"], "L1", msg=f"all-skipped flag={flag!r} out={out}")
                self.assertFalse(out["gate"]["passed"], msg=f"all-skipped flag={flag!r} out={out}")

            # 2. Filename spoof '1 passed-test_test.py' with and without --collect-only.
            spoof_file = p / "1 passed-test_test.py"
            spoof_file.write_text(
                "from pathlib import Path\n\n"
                "def test_yes():\n"
                f"    Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
                "    assert True\n\n"
                "def test_no():\n"
                "    assert False\n",
                encoding="utf-8",
            )
            compile_spoof = _run("py_compile", [spoof_file.name])
            self.assertEqual(compile_spoof["exitCode"], 0)

            # No results from collection alone -> L1, marker absent.
            if marker.exists():
                marker.unlink()
            rec_co = _run("pytest", ["--collect-only", "-q", spoof_file.name])
            self.assertFalse(marker.exists())
            out_co = evaluate_artifact_evidence(checks=[compile_spoof, rec_co], required_level="L2")
            self.assertEqual(out_co["level"], "L1", msg=f"direct collect-only out={out_co}")
            self.assertFalse(out_co["gate"]["passed"])

            # Hidden --collect-only via pytest.ini (with -k yes fractional collected) -> L1, marker absent.
            ini_file = p / "pytest.ini"
            ini_file.write_text("[pytest]\naddopts=--collect-only\n", encoding="utf-8")
            for extra_args in (["-q", spoof_file.name], ["-q", "-k", "yes", spoof_file.name]):
                if marker.exists():
                    marker.unlink()
                rec_ini = _run("pytest", extra_args)
                self.assertFalse(marker.exists(), msg=f"collect-only ini must not run: {extra_args}")
                out_ini = evaluate_artifact_evidence(checks=[compile_spoof, rec_ini], required_level="L2")
                self.assertEqual(out_ini["level"], "L1", msg=f"spoof ini args={extra_args} out={out_ini}")
                self.assertFalse(out_ini["gate"]["passed"])
            ini_file.unlink()

            # Without --collect-only, running test_yes actually executes -> marker present AND L2 passes.
            if marker.exists():
                marker.unlink()
            rec_real_spoof = _run("pytest", ["-q", "-k", "yes", spoof_file.name])
            self.assertTrue(marker.exists())
            out_real_spoof = evaluate_artifact_evidence(checks=[compile_spoof, rec_real_spoof], required_level="L2")
            self.assertEqual(out_real_spoof["level"], "L2", msg=f"real spoof run out={out_real_spoof}")
            self.assertTrue(out_real_spoof["gate"]["passed"])

            # 3. Real passing modes: '--color=yes', '-qq -s', '-qq -o console_output_style=count'.
            pass_file = p / "test_passing_modes.py"
            pass_file.write_text(
                "from pathlib import Path\n\n"
                "def test_ok():\n"
                f"    Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
                "    assert True\n",
                encoding="utf-8",
            )
            compile_pass = _run("py_compile", [pass_file.name])
            self.assertEqual(compile_pass["exitCode"], 0)
            for mode_args in (
                ["--color=yes", pass_file.name],
                ["-qq", "-s", pass_file.name],
                ["-qq", "-o", "console_output_style=count", pass_file.name],
            ):
                if marker.exists():
                    marker.unlink()
                rec_mode = _run("pytest", mode_args)
                self.assertEqual(rec_mode["exitCode"], 0, msg=f"mode_args={mode_args} rec={rec_mode}")
                self.assertTrue(marker.exists(), msg=f"test must actually execute for {mode_args}")
                out_mode = evaluate_artifact_evidence(checks=[compile_pass, rec_mode], required_level="L2")
                self.assertEqual(out_mode["level"], "L2", msg=f"mode_args={mode_args} out={out_mode}")
                self.assertTrue(out_mode["gate"]["passed"], msg=f"mode_args={mode_args} out={out_mode}")

    def test_r5b_is_pytest_consistency_name_and_js_runners(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        # name='pytest' with argv=None and JS wrappers cannot substitute for a run.
        cases = [
            {"name": "pytest", "exitCode": 0, "stdout": "test_a.py::test_one\n"},
            {"name": "run", "argv": ["pnpm", "exec", "pytest"], "exitCode": 0, "stdout": "test_a.py::test_one\n"},
            {"name": "run", "argv": ["yarn", "dlx", "pytest"], "exitCode": 0, "stdout": "test_a.py::test_one\n"},
            {"name": "run", "argv": ["npm", "run", "pytest"], "exitCode": 0, "stdout": "test_a.py::test_one\n"},
            {"name": "run", "argv": ["pnpm", "run", "pytest"], "exitCode": 0, "stdout": "test_a.py::test_one\n"},
            {"name": "run", "argv": ["yarn", "run", "pytest"], "exitCode": 0, "stdout": "test_a.py::test_one\n"},
        ]
        for rec in cases:
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assertEqual(out["level"], "L1", msg=f"rec={rec} out={out}")
            self.assertFalse(out["gate"]["passed"], msg=f"rec={rec} out={out}")

        # Neither stdout nor a wrapper name proves execution.
        passing_cases = [
            {"name": "pytest", "exitCode": 0, "stdout": "1 passed in 0.01s\n"},
            {"name": "run", "argv": ["pnpm", "exec", "pytest"], "exitCode": 0, "stdout": ". [100%]\n"},
            {"name": "run", "argv": ["yarn", "dlx", "pytest"], "exitCode": 0, "stdout": "2 passed in 0.02s\n"},
            {"name": "run", "argv": ["npm", "run", "pytest"], "exitCode": 0, "stdout": "1 passed in 0.01s\n"},
        ]
        for rec in passing_cases:
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assert_unverified(out)

    def test_r5b_collect_only_bypasses_and_qq_print_dot(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        bypasses = [
            # Collect-only on stdout with trailing stderr warning
            {
                "name": "pytest",
                "argv": ["pytest", "-q"],
                "exitCode": 0,
                "stdout": "2 tests collected in 0.01s\n",
                "stderr": "DeprecationWarning: legacy hook\n",
            },
            # Collect-only standalone line mid-stream
            {
                "name": "pytest",
                "argv": ["pytest", "-q"],
                "exitCode": 0,
                "stdout": "collected 2 items\n2 tests collected in 0.01s\ntrailing info\n",
            },
            # Collect-only with warnings before 'in Xs'
            {
                "name": "pytest",
                "argv": ["pytest", "-q"],
                "exitCode": 0,
                "stdout": "2 tests collected, 1 warning in 0.02s\n",
            },
            {
                "name": "pytest",
                "argv": ["pytest", "-q"],
                "exitCode": 0,
                "stdout": "1 test collected, 2 warnings in 0.01s\n",
            },
            # pytest -qq --collect-only with print('.') in module
            {
                "name": "pytest",
                "argv": ["pytest", "-qq"],
                "exitCode": 0,
                "stdout": ".\ntest_spoof.py: 2\n",
            },
        ]
        for rec in bypasses:
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assertEqual(out["level"], "L1", msg=f"rec={rec} out={out}")
            self.assertFalse(out["gate"]["passed"], msg=f"rec={rec} out={out}")

    def test_r5b_zero_executed_non_pytest_and_zero_passed_summaries(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        rejected = [
            {"name": "pytest", "argv": ["pytest"], "exitCode": 0, "stdout": "0 passed, 2 skipped in 0.01s\n"},
            {"name": "pytest", "argv": ["pytest"], "exitCode": 0, "stdout": "0 passed, 1 skipped, 1 warning in 0.02s\n"},
            {
                "name": "unittest",
                "argv": ["python", "-m", "unittest"],
                "exitCode": 0,
                "stderr": "sss\n----------------------------------------------------------------------\nRan 3 tests in 0.001s\n\nOK (skipped=3)\n",
            },
            {
                "name": "cargo_test",
                "argv": ["cargo", "test"],
                "exitCode": 0,
                "stdout": "test result: ok. 0 passed; 0 failed; 2 ignored; 0 measured; 0 filtered out\n",
            },
            {
                "name": "vitest",
                "argv": ["vitest", "run"],
                "exitCode": 0,
                "stdout": " Test Files  1 skipped (1)\n      Tests  2 skipped (2)\n",
            },
            {
                "name": "jest",
                "argv": ["jest"],
                "exitCode": 0,
                "stdout": "Test Suites: 1 skipped, 1 total\nTests:       2 skipped, 2 total\n",
            },
            {
                "name": "mocha",
                "argv": ["mocha"],
                "exitCode": 0,
                "stdout": "\n  0 passing (2ms)\n",
            },
        ]
        for rec in rejected:
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assertEqual(out["level"], "L1", msg=f"rec={rec} out={out}")
            self.assertFalse(out["gate"]["passed"], msg=f"rec={rec} out={out}")

        # Text alone cannot establish a framework outcome.
        accepted = [
            {
                "name": "unittest",
                "argv": ["python", "-m", "unittest"],
                "exitCode": 0,
                "stderr": "..s\n----------------------------------------------------------------------\nRan 3 tests in 0.001s\n\nOK (skipped=1)\n",
            },
            {
                "name": "cargo_test",
                "argv": ["cargo", "test"],
                "exitCode": 0,
                "stdout": "test result: ok. 2 passed; 0 failed; 1 ignored; 0 measured; 0 filtered out\n",
            },
        ]
        for rec in accepted:
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assert_unverified(out)

    def test_r5b_pytest_qq_subtests_and_times_style(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        for stdout in (
            "u [100%]\n",
            ".u [100%]\n",
            ". 0.01s\n",
            ".. 12.3ms\n",
            ". 500\u00b5s\n",
            ". 500us\n",
            ". 100ns\n",
            ".u [2/2] 0.02s\n",
        ):
            rec = {"name": "pytest", "argv": ["pytest", "-qq"], "exitCode": 0, "stdout": stdout}
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assert_unverified(out)

        # Skipped-only progress with times style must still be rejected.
        rec_skip = {"name": "pytest", "argv": ["pytest", "-qq"], "exitCode": 0, "stdout": "ss 0.01s\n"}
        out_skip = evaluate_artifact_evidence(checks=[l1, rec_skip], required_level="L2")
        self.assertEqual(out_skip["level"], "L1", msg=f"out={out_skip}")
        self.assertFalse(out_skip["gate"]["passed"])

    def test_r5b_failed_or_error_summary_with_exit_code_zero(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        failed_cases = [
            {"name": "pytest", "argv": ["pytest"], "exitCode": 0, "passed": True, "stdout": "1 failed, 2 passed in 0.05s\n"},
            {"name": "pytest", "argv": ["pytest"], "exitCode": 0, "passed": True, "stdout": "1 error in 0.02s\n"},
            {"name": "pytest", "argv": ["pytest"], "exitCode": 0, "passed": True, "stdout": "2 errors in 0.03s\n"},
            {
                "name": "cargo_test",
                "argv": ["cargo", "test"],
                "exitCode": 0,
                "passed": True,
                "stdout": "test result: FAILED. 1 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n",
            },
        ]
        for rec in failed_cases:
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assertEqual(out["level"], "L1", msg=f"rec={rec} out={out}")
            self.assertFalse(out["gate"]["passed"], msg=f"rec={rec} out={out}")
            self.assertTrue(
                any(c.get("reason") == "missing_framework_result" for c in out["failedChecks"]),
                msg=f"rec={rec} out={out}",
            )

    def test_r5b_trailing_stderr_warning_ansi_only_and_jest_colon(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        # Text alone cannot establish a framework outcome.
        rec_warn = {
            "name": "pytest",
            "argv": ["pytest"],
            "exitCode": 0,
            "stdout": "1 passed in 0.01s\n",
            "stderr": "1 warning\n",
        }
        out_warn = evaluate_artifact_evidence(checks=[l1, rec_warn], required_level="L2")
        self.assert_unverified(out_warn)

        # Text alone cannot establish a framework outcome.
        rec_ansi_ok = {
            "name": "pytest",
            "argv": ["pytest"],
            "exitCode": 0,
            "stdout": "\x1b[32m\x1b[0m",
            "testsRun": 2,
        }
        out_ansi_ok = evaluate_artifact_evidence(checks=[l1, rec_ansi_ok], required_level="L2")
        self.assert_unverified(out_ansi_ok)

        rec_ansi_bad = {
            "name": "pytest",
            "argv": ["pytest"],
            "exitCode": 0,
            "stdout": "\x1b[32m\x1b[0m",
        }
        out_ansi_bad = evaluate_artifact_evidence(checks=[l1, rec_ansi_bad], required_level="L2")
        self.assertEqual(out_ansi_bad["level"], "L1", msg=f"out={out_ansi_bad}")
        self.assertFalse(out_ansi_bad["gate"]["passed"])

        # Text alone cannot establish a framework outcome.
        for jest_out in (
            "Test Suites: 1 passed, 1 total\nTests:       3 passed, 3 total\n",
            "Test Suites: 1 passed, 1 total\nTests:       1 skipped, 2 passed, 3 total\n",
        ):
            rec_jest = {"name": "jest", "argv": ["jest"], "exitCode": 0, "stdout": jest_out}
            out_jest = evaluate_artifact_evidence(checks=[l1, rec_jest], required_level="L2")
            self.assert_unverified(out_jest)

    def test_r5c_non_last_line_collected_items_header_and_collect_only(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        # Default pytest output with leading 'collected 2 items / 1 deselected / 1 selected'
        # Text alone cannot establish a framework outcome.
        passing_outputs = [
            (
                "============================= test session starts =============================\n"
                "collected 2 items / 1 deselected / 1 selected\n\n"
                "test_sample.py .                                                         [100%]\n\n"
                "=== 1 passed, 1 deselected in 0.02s ===\n"
            ),
            (
                "\x1b[1m============================= test session starts =============================\x1b[0m\n"
                "\x1b[1mcollected 2 items / 1 deselected / 1 selected\x1b[0m\n\n"
                "test_sample.py \x1b[32m.\x1b[0m                                                         \x1b[32m[100%]\x1b[0m\n\n"
                "\x1b[32m\x1b[1m=== 1 passed, 1 deselected in 0.02s ===\x1b[0m\n"
            ),
        ]
        for stdout in passing_outputs:
            rec = {"name": "pytest", "argv": ["pytest", "-k", "yes", "--color=yes"], "exitCode": 0, "stdout": stdout}
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assert_unverified(out)

        # '1 test collected, 1 warning in 0.01s' anywhere in a stream still fails L2.
        rec_mid_collect_only = {
            "name": "pytest",
            "argv": ["pytest", "-q"],
            "exitCode": 0,
            "stdout": "1 test collected, 1 warning in 0.01s\ntrailing info\n",
        }
        out_mid = evaluate_artifact_evidence(checks=[l1, rec_mid_collect_only], required_level="L2")
        self.assertEqual(out_mid["level"], "L1", msg=f"out={out_mid}")
        self.assertFalse(out_mid["gate"]["passed"])

        # Trailing 'collected 2 items' still fails L2.
        rec_trailing_collected = {
            "name": "pytest",
            "argv": ["pytest"],
            "exitCode": 0,
            "stdout": "test_a.py::test_one\ncollected 2 items\n",
        }
        out_trailing = evaluate_artifact_evidence(checks=[l1, rec_trailing_collected], required_level="L2")
        self.assertEqual(out_trailing["level"], "L1", msg=f"out={out_trailing}")
        self.assertFalse(out_trailing["gate"]["passed"])

    def test_r6_p1_1_xfail_run_false_and_xfailed_only(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        # Synthetic xfail(run=False) / bare x / xfailed-only must NOT promote to L2.
        l1_cases = [
            {
                "name": "pytest",
                "argv": ["pytest", "-q"],
                "exitCode": 0,
                "stdout": "x                                                                        [100%]\n1 xfailed in 0.01s\n",
            },
            {
                "name": "pytest",
                "argv": ["pytest", "-qq", "-s"],
                "exitCode": 0,
                "stdout": "x\n",
            },
            {
                "name": "pytest",
                "argv": ["pytest", "-q", "-rx"],
                "exitCode": 0,
                "stdout": (
                    "x                                                                        [100%]\n"
                    "=========================== short test summary info ============================\n"
                    "XFAIL test_x.py::test_notrun - reason: not run [NOTRUN]\n"
                    "1 xfailed in 0.01s\n"
                ),
            },
            {
                "name": "pytest",
                "argv": ["pytest", "-q"],
                "exitCode": 0,
                "stdout": "XFAIL test_x.py::test_notrun [NOTRUN]\n",
            },
        ]
        for rec in l1_cases:
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assertEqual(out["level"], "L1", msg=f"rec={rec} out={out}")
            self.assertFalse(out["gate"]["passed"], msg=f"rec={rec} out={out}")
            self.assertTrue(
                any(c.get("reason") == "missing_framework_result" for c in out["failedChecks"]),
                msg=f"rec={rec} out={out}",
            )

        # Mixed passing + xfailed is only a log without a receipt.
        rec_mixed = {
            "name": "pytest",
            "argv": ["pytest", "-q"],
            "exitCode": 0,
            "stdout": ".x                                                                       [100%]\n1 passed, 1 xfailed in 0.02s\n",
        }
        out_mixed = evaluate_artifact_evidence(checks=[l1, rec_mixed], required_level="L2")
        self.assert_unverified(out_mixed)

        # Real pytest subprocess checks when pytest is installed.
        if importlib.util.find_spec("pytest") is not None:
            import os

            env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONPATH": "", "PYTEST_ADDOPTS": ""}
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
                xfail_only_file = tmp_path / "test_xfail_only.py"
                xfail_only_file.write_text(
                    "import pytest\n\n"
                    "@pytest.mark.xfail(run=False, reason='skip body')\n"
                    "def test_not_executed():\n"
                    "    assert False\n",
                    encoding="utf-8",
                )
                for flags in (["-q"], ["-qq", "-s"], ["-q", "-rx"]):
                    argv = [sys.executable, "-m", "pytest", *flags, "test_xfail_only.py"]
                    rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), env=env, timeout=30)
                    self.assertEqual(rec.exit_code, 0, msg=rec.stderr)
                    out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                    self.assertEqual(out["level"], "L1", msg=f"flags={flags} rec={rec} out={out}")
                    self.assertFalse(out["gate"]["passed"], msg=f"flags={flags} out={out}")

                mixed_file = tmp_path / "test_xfail_mixed.py"
                mixed_file.write_text(
                    "import pytest\n\n"
                    "def test_real_pass():\n"
                    "    assert True\n\n"
                    "@pytest.mark.xfail(run=False, reason='skip body')\n"
                    "def test_not_executed():\n"
                    "    assert False\n",
                    encoding="utf-8",
                )
                argv_mixed = [sys.executable, "-m", "pytest", "-q", "test_xfail_mixed.py"]
                rec_m = run_python_test_check(argv_mixed[2], argv_mixed[3:], cwd=Path(tmp), env=env, timeout=30)
                self.assertEqual(rec_m.exit_code, 0, msg=rec_m.stderr)
                out_m = evaluate_artifact_evidence(checks=[l1, rec_m], required_level="L2")
                self.assertEqual(out_m["level"], "L2", msg=f"rec={rec_m} out={out_m}")
                self.assertTrue(out_m["gate"]["passed"])

    def test_r6_p2_2_unittest_passing_method_with_skipped_subtests(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        # Text alone cannot establish a framework outcome.
        passing_subtest_outputs = [
            ".ss\n----------------------------------------------------------------------\nRan 1 test in 0.001s\n\nOK (skipped=2)\n",
            (
                "test_core (test_sub.TestSub.test_core) ... ok\n"
                "test_core (test_sub.TestSub.test_core) (i=0) ... skipped 'skip 0'\n"
                "test_core (test_sub.TestSub.test_core) (i=1) ... skipped 'skip 1'\n\n"
                "----------------------------------------------------------------------\n"
                "Ran 1 test in 0.001s\n\n"
                "OK (skipped=2)\n"
            ),
        ]
        for stderr in passing_subtest_outputs:
            rec = {
                "name": "unittest",
                "argv": ["python", "-m", "unittest", "test_sub"],
                "exitCode": 0,
                "stderr": stderr,
            }
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assert_unverified(out)

        # Pure 2-skipped unittest (default 'ss' and verbose all-skipped) must remain L1.
        all_skipped_outputs = [
            "ss\n----------------------------------------------------------------------\nRan 2 tests in 0.001s\n\nOK (skipped=2)\n",
            (
                "test_a (test_skip.TestSkip.test_a) ... skipped 'nope'\n"
                "test_b (test_skip.TestSkip.test_b) ... skipped 'nope'\n\n"
                "----------------------------------------------------------------------\n"
                "Ran 2 tests in 0.001s\n\n"
                "OK (skipped=2)\n"
            ),
        ]
        for stderr in all_skipped_outputs:
            rec = {
                "name": "unittest",
                "argv": ["python", "-m", "unittest", "test_skip"],
                "exitCode": 0,
                "stderr": stderr,
            }
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assertEqual(out["level"], "L1", msg=f"stderr={stderr!r} out={out}")
            self.assertFalse(out["gate"]["passed"])
            self.assertTrue(
                any(c.get("reason") == "missing_framework_result" for c in out["failedChecks"]),
                msg=f"stderr={stderr!r} out={out}",
            )

        # Real unittest subprocess verification (default and -v).
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            subtest_file = tmp_path / "test_subtests_real.py"
            subtest_file.write_text(
                "import unittest\n\n"
                "class TestSub(unittest.TestCase):\n"
                "    def test_core(self):\n"
                "        self.assertEqual(1 + 1, 2)\n\n"
                "    def test_subtests(self):\n"
                "        for i in range(2):\n"
                "            with self.subTest(i=i):\n"
                "                self.skipTest(f'skip {i}')\n",
                encoding="utf-8",
            )
            for extra in ([], ["-v"]):
                argv = [sys.executable, "-m", "unittest", *extra, "test_subtests_real"]
                rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), timeout=30)
                out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                self.assertEqual(out["level"], "L2", msg=f"extra={extra} rec={rec} out={out}")
                self.assertTrue(out["gate"]["passed"])

            all_skip_file = tmp_path / "test_all_skipped_real.py"
            all_skip_file.write_text(
                "import unittest\n\n"
                "class TestAllSkip(unittest.TestCase):\n"
                "    @unittest.skip('skip a')\n"
                "    def test_a(self):\n"
                "        self.assertTrue(True)\n\n"
                "    @unittest.skip('skip b')\n"
                "    def test_b(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            for extra in ([], ["-v"]):
                argv = [sys.executable, "-m", "unittest", *extra, "test_all_skipped_real"]
                rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), timeout=30)
                out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                self.assertEqual(out["level"], "L1", msg=f"extra={extra} rec={rec} out={out}")
                self.assertFalse(out["gate"]["passed"])

    def test_r7_unittest_per_stream_attribution_and_stdout_noise(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        noisy_stdout = "...\nEnvironment check ... ok\nInitializing cache\n"
        all_skipped_default = (
            "ss\n----------------------------------------------------------------------\n"
            "Ran 2 tests in 0.001s\n\nOK (skipped=2)\n"
        )
        all_skipped_verbose = (
            "test_a (test_skip.TestSkip.test_a) ... skipped 'skip a'\n"
            "test_b (test_skip.TestSkip.test_b) ... skipped 'skip b'\n\n"
            "----------------------------------------------------------------------\n"
            "Ran 2 tests in 0.001s\n\nOK (skipped=2)\n"
        )
        for stderr in (all_skipped_default, all_skipped_verbose):
            rec = {
                "name": "unittest",
                "argv": ["python", "-m", "unittest", "test_skip"],
                "exitCode": 0,
                "stdout": noisy_stdout,
                "stderr": stderr,
            }
            out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
            self.assertEqual(out["level"], "L1", msg=f"stderr={stderr!r} out={out}")
            self.assertFalse(out["gate"]["passed"])
            self.assertTrue(
                any(c.get("reason") == "missing_framework_result" for c in out["failedChecks"]),
                msg=f"stderr={stderr!r} out={out}",
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            noisy_skip_file = tmp_path / "test_noisy_skip.py"
            noisy_skip_file.write_text(
                "import unittest\n\n"
                "class TestNoisySkip(unittest.TestCase):\n"
                "    @classmethod\n"
                "    def setUpClass(cls):\n"
                "        print('...')\n"
                "        print('Environment check ... ok')\n"
                "        print('Initializing cache')\n"
                "    @unittest.skip('skip a')\n"
                "    def test_a(self):\n"
                "        pass\n"
                "    @unittest.skip('skip b')\n"
                "    def test_b(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            for extra in ([], ["-v"]):
                argv = [sys.executable, "-m", "unittest", *extra, "test_noisy_skip"]
                rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), timeout=30)
                out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                self.assertEqual(out["level"], "L1", msg=f"extra={extra} rec={rec} out={out}")
                self.assertFalse(out["gate"]["passed"])

            one_pass_one_skip_file = tmp_path / "test_one_pass_one_skip.py"
            one_pass_one_skip_file.write_text(
                "import unittest\n\n"
                "class TestOnePassOneSkip(unittest.TestCase):\n"
                "    def test_pass(self):\n"
                "        self.assertEqual(2 + 2, 4)\n"
                "    @unittest.skip('skip b')\n"
                "    def test_skip(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            for extra in ([], ["-v"]):
                argv = [sys.executable, "-m", "unittest", *extra, "test_one_pass_one_skip"]
                rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), timeout=30)
                out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                self.assertEqual(out["level"], "L2", msg=f"extra={extra} rec={rec} out={out}")
                self.assertTrue(out["gate"]["passed"])

    def test_r7_pytest_mixed_notrun_and_xfail_only_flags(self) -> None:
        if importlib.util.find_spec("pytest") is None:
            self.skipTest("pytest is not installed in this environment")
        import os

        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": "", "PYTHONPATH": ""}
        flag_sets = (["-q", "-rx"], ["-qq"], ["-qq", "-rx"], ["-qq", "-ra"])
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

            xfail_only_file = tmp_path / "test_r7_xfail_only.py"
            xfail_only_file.write_text(
                "import pytest\n\n"
                "@pytest.mark.xfail(run=False, reason='not executed')\n"
                "def test_notrun():\n"
                "    assert False\n",
                encoding="utf-8",
            )
            for flags in flag_sets:
                argv = [sys.executable, "-m", "pytest", *flags, "test_r7_xfail_only.py"]
                rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), env=env, timeout=30)
                self.assertEqual(rec.exit_code, 0, msg=rec.stderr)
                out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                self.assertEqual(out["level"], "L1", msg=f"flags={flags} rec={rec} out={out}")
                self.assertFalse(out["gate"]["passed"], msg=f"flags={flags} out={out}")

            mixed_file = tmp_path / "test_r7_mixed.py"
            mixed_file.write_text(
                "import pytest\n\n"
                "def test_pass():\n"
                "    assert True\n\n"
                "@pytest.mark.xfail(run=False, reason='not executed')\n"
                "def test_notrun():\n"
                "    assert False\n",
                encoding="utf-8",
            )
            for flags in flag_sets:
                argv = [sys.executable, "-m", "pytest", *flags, "test_r7_mixed.py"]
                rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), env=env, timeout=30)
                self.assertEqual(rec.exit_code, 0, msg=rec.stderr)
                out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                self.assertEqual(out["level"], "L2", msg=f"flags={flags} rec={rec} out={out}")
                self.assertTrue(out["gate"]["passed"], msg=f"flags={flags} out={out}")

    def test_r8_p2_1_unittest_docstring_two_line_and_noisy_skip(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        # Text alone cannot establish a framework outcome.
        doc_two_line_stderr = (
            "test_core (test_doc.TestDoc.test_core)\n"
            "Core is ready. ... ok\n"
            "test_subtests (test_doc.TestDoc.test_subtests) (i=0) ... skipped 'skip 0'\n"
            "test_subtests (test_doc.TestDoc.test_subtests) (i=1) ... skipped 'skip 1'\n\n"
            "----------------------------------------------------------------------\n"
            "Ran 2 tests in 0.001s\n\n"
            "OK (skipped=2)\n"
        )
        rec_doc = {
            "name": "unittest",
            "argv": ["python", "-m", "unittest", "-v", "test_doc"],
            "exitCode": 0,
            "stderr": doc_two_line_stderr,
        }
        out_doc = evaluate_artifact_evidence(checks=[l1, rec_doc], required_level="L2")
        self.assert_unverified(out_doc)

        # Unattributed 'Environment check ... ok' in same stream without header -> still L1.
        unattributed_stderr = (
            "Environment check ... ok\n"
            "test_a (test_skip.TestSkip.test_a) ... skipped 'skip a'\n"
            "test_b (test_skip.TestSkip.test_b) ... skipped 'skip b'\n\n"
            "----------------------------------------------------------------------\n"
            "Ran 2 tests in 0.001s\n\n"
            "OK (skipped=2)\n"
        )
        rec_unattr = {
            "name": "unittest",
            "argv": ["python", "-m", "unittest", "-v", "test_skip"],
            "exitCode": 0,
            "stderr": unattributed_stderr,
        }
        out_unattr = evaluate_artifact_evidence(checks=[l1, rec_unattr], required_level="L2")
        self.assertEqual(out_unattr["level"], "L1", msg=f"out={out_unattr}")
        self.assertFalse(out_unattr["gate"]["passed"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Real unittest & unittest -v with docstring "Core is ready." on passing test_core + 2 skipped subTests -> L2.
            doc_file = tmp_path / "test_r8_doc_subtests.py"
            doc_file.write_text(
                "import unittest\n\n"
                "class TestDocSub(unittest.TestCase):\n"
                "    def test_core(self):\n"
                '        """Core is ready."""\n'
                "        self.assertEqual(1 + 1, 2)\n\n"
                "    def test_subtests(self):\n"
                "        for i in range(2):\n"
                "            with self.subTest(i=i):\n"
                "                self.skipTest(f'skip {i}')\n",
                encoding="utf-8",
            )
            # Plain no-docstring passing test_core + 2 skipped subTests -> L2.
            plain_file = tmp_path / "test_r8_plain_subtests.py"
            plain_file.write_text(
                "import unittest\n\n"
                "class TestPlainSub(unittest.TestCase):\n"
                "    def test_core(self):\n"
                "        self.assertEqual(1 + 1, 2)\n\n"
                "    def test_subtests(self):\n"
                "        for i in range(2):\n"
                "            with self.subTest(i=i):\n"
                "                self.skipTest(f'skip {i}')\n",
                encoding="utf-8",
            )
            for mod_name in ("test_r8_doc_subtests", "test_r8_plain_subtests"):
                for extra in ([], ["-v"]):
                    argv = [sys.executable, "-m", "unittest", *extra, mod_name]
                    rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), timeout=30)
                    self.assertEqual(rec.exit_code, 0, msg=rec.stderr)
                    out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                    self.assertEqual(out["level"], "L2", msg=f"mod={mod_name} extra={extra} rec={rec} out={out}")
                    self.assertTrue(out["gate"]["passed"], msg=f"mod={mod_name} extra={extra} out={out}")

            # Noisy stdout all-skipped -> L1.
            noisy_file = tmp_path / "test_r8_noisy_all_skip.py"
            noisy_file.write_text(
                "import unittest\n\n"
                "class TestNoisyAllSkip(unittest.TestCase):\n"
                "    @classmethod\n"
                "    def setUpClass(cls):\n"
                "        print('...')\n"
                "        print('test_fake (mod.Cls.test_fake)')\n"
                "        print('Core is ready. ... ok')\n\n"
                "    @unittest.skip('skip a')\n"
                "    def test_a(self):\n"
                "        pass\n\n"
                "    @unittest.skip('skip b')\n"
                "    def test_b(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            for extra in ([], ["-v"]):
                argv = [sys.executable, "-m", "unittest", *extra, "test_r8_noisy_all_skip"]
                rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), timeout=30)
                self.assertEqual(rec.exit_code, 0, msg=rec.stderr)
                out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                self.assertEqual(out["level"], "L1", msg=f"extra={extra} rec={rec} out={out}")
                self.assertFalse(out["gate"]["passed"], msg=f"extra={extra} out={out}")

    def test_r8_p1_1_pytest_anchored_progress_and_stray_dots(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        # Synthetic anchored progress checks:
        # 1) Stray '...' on stdout before 'x' + short test summary info -> L1.
        # 2) Stray '...' on stderr while stdout holds 'x' + short test summary info -> L1.
        # 3) pytest -qq with 'x [100%]' / 's [100%]' -> L1.
        for bad_rec in (
            {
                "name": "pytest",
                "argv": ["pytest", "-qq", "-s", "-rx"],
                "exitCode": 0,
                "stdout": (
                    "...\n"
                    "x\n"
                    "=========================== short test summary info ============================\n"
                    "XFAIL test_x.py::test_notrun - reason: not run [NOTRUN]\n"
                ),
            },
            {
                "name": "pytest",
                "argv": ["pytest", "-qq", "-s", "-ra"],
                "exitCode": 0,
                "stdout": (
                    "x\n"
                    "=========================== short test summary info ============================\n"
                    "XFAIL test_x.py::test_notrun - reason: not run [NOTRUN]\n"
                ),
                "stderr": "...\n",
            },
            {"name": "pytest", "argv": ["pytest", "-qq"], "exitCode": 0, "stdout": "x [100%]\n"},
            {"name": "pytest", "argv": ["pytest", "-qq"], "exitCode": 0, "stdout": "s [100%]\n"},
        ):
            out = evaluate_artifact_evidence(checks=[l1, bad_rec], required_level="L2")
            self.assertEqual(out["level"], "L1", msg=f"rec={bad_rec} out={out}")
            self.assertFalse(out["gate"]["passed"], msg=f"rec={bad_rec} out={out}")

        # Even plausible pytest output needs a receipt.
        for good_stdout in (". [100%]\n", ". [1/1]\n", "x. [100%]\n"):
            good_rec = {"name": "pytest", "argv": ["pytest", "-qq"], "exitCode": 0, "stdout": good_stdout}
            out = evaluate_artifact_evidence(checks=[l1, good_rec], required_level="L2")
            self.assert_unverified(out)

        # Real pytest subprocess checks for -qq -s -rx and -qq -s -ra with '', print('...'), print('...', file=sys.stderr).
        if importlib.util.find_spec("pytest") is None:
            self.skipTest("pytest is not installed in this environment")
        import os

        env = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTEST_ADDOPTS": "", "PYTHONPATH": ""}
        noise_variants = (
            ("none", ""),
            ("stdout_dots", "print('...')\n"),
            ("stderr_dots", "import sys\nprint('...', file=sys.stderr)\n"),
        )
        flag_sets = (["-qq", "-s", "-rx"], ["-qq", "-s", "-ra"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

            for label, preamble in noise_variants:
                xfail_fname = f"test_r8_xfail_{label}.py"
                (tmp_path / xfail_fname).write_text(
                    "import pytest\n"
                    f"{preamble}\n"
                    "@pytest.mark.xfail(run=False, reason='not executed')\n"
                    "def test_notrun():\n"
                    "    assert False\n",
                    encoding="utf-8",
                )
                mixed_fname = f"test_r8_mixed_{label}.py"
                (tmp_path / mixed_fname).write_text(
                    "import pytest\n"
                    f"{preamble}\n"
                    "@pytest.mark.xfail(run=False, reason='not executed')\n"
                    "def test_notrun():\n"
                    "    assert False\n\n"
                    "def test_real():\n"
                    "    assert True\n",
                    encoding="utf-8",
                )

                for flags in flag_sets:
                    argv_xf = [sys.executable, "-m", "pytest", *flags, xfail_fname]
                    rec_xf = run_python_test_check(argv_xf[2], argv_xf[3:], cwd=Path(tmp), env=env, timeout=30)
                    self.assertEqual(rec_xf.exit_code, 0, msg=rec_xf.stderr)
                    out_xf = evaluate_artifact_evidence(checks=[l1, rec_xf], required_level="L2")
                    self.assertEqual(out_xf["level"], "L1", msg=f"label={label} flags={flags} rec={rec_xf} out={out_xf}")
                    self.assertFalse(out_xf["gate"]["passed"], msg=f"label={label} flags={flags} out={out_xf}")

                    argv_mx = [sys.executable, "-m", "pytest", *flags, mixed_fname]
                    rec_mx = run_python_test_check(argv_mx[2], argv_mx[3:], cwd=Path(tmp), env=env, timeout=30)
                    self.assertEqual(rec_mx.exit_code, 0, msg=rec_mx.stderr)
                    out_mx = evaluate_artifact_evidence(checks=[l1, rec_mx], required_level="L2")
                    self.assertEqual(out_mx["level"], "L2", msg=f"label={label} flags={flags} rec={rec_mx} out={out_mx}")
                    self.assertTrue(out_mx["gate"]["passed"], msg=f"label={label} flags={flags} out={out_mx}")

    def test_r9_p1_1_unittest_terminal_outcome_and_subtest_conservation(self) -> None:
        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}

        # Synthetic spoofed dotted header + '... ok' with zero skipped subTests -> L1.
        spoof_dotted = (
            "test_fake (pkg.mod.Cls.test_fake)\n"
            "Database ... ok\n"
            "test_a (pkg.mod.Cls.test_a) ... skipped 'skip a'\n\n"
            "----------------------------------------------------------------------\n"
            "Ran 1 test in 0.001s\n\n"
            "OK (skipped=1)\n"
        )
        rec_spoof = {
            "name": "unittest",
            "argv": ["python", "-m", "unittest", "-v", "test_spoof"],
            "exitCode": 0,
            "stderr": spoof_dotted,
        }
        out_spoof = evaluate_artifact_evidence(checks=[l1, rec_spoof], required_level="L2")
        self.assertEqual(out_spoof["level"], "L1", msg=f"out={out_spoof}")
        self.assertFalse(out_spoof["gate"]["passed"])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 1) init-log: Environment (local) + Database ... ok, and empty + Database ... ok with @unittest.skip -> L1.
            for label, preamble in (
                (
                    "env_header",
                    "import sys\nprint('Environment (local)', file=sys.stderr)\nprint('Database ... ok', file=sys.stderr)\n",
                ),
                (
                    "empty_header",
                    "import sys\nprint('', file=sys.stderr)\nprint('Database ... ok', file=sys.stderr)\n",
                ),
            ):
                mod_name = f"test_r9_initlog_{label}"
                (tmp_path / f"{mod_name}.py").write_text(
                    "import unittest\n"
                    f"{preamble}\n"
                    "class TestInitLog(unittest.TestCase):\n"
                    "    @unittest.skip('not enabled')\n"
                    "    def test_skip(self):\n"
                    "        self.assertTrue(True)\n",
                    encoding="utf-8",
                )
                for extra in ([], ["-v"]):
                    argv = [sys.executable, "-m", "unittest", *extra, mod_name]
                    rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), timeout=30)
                    self.assertEqual(rec.exit_code, 0, msg=rec.stderr)
                    out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                    self.assertEqual(out["level"], "L1", msg=f"label={label} extra={extra} rec={rec} out={out}")
                    self.assertFalse(out["gate"]["passed"], msg=f"label={label} extra={extra} out={out}")

            # 2) SQLite PRAGMA integrity_check logging 'ok' to stderr inside setUp before skipTest on docstring method -> L1.
            sqlite_mod = "test_r9_sqlite_setup_skip"
            (tmp_path / f"{sqlite_mod}.py").write_text(
                "import sqlite3\n"
                "import sys\n"
                "import unittest\n\n"
                "class TestSqliteSkip(unittest.TestCase):\n"
                "    def setUp(self):\n"
                "        con = sqlite3.connect(':memory:')\n"
                "        row = con.execute('PRAGMA integrity_check').fetchone()\n"
                "        con.close()\n"
                "        print(row[0], file=sys.stderr, flush=True)\n"
                "        self.skipTest('GEOPOLY unavailable')\n\n"
                "    def test_polygon(self):\n"
                '        """Polygon spatial index check"""\n'
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            for extra in ([], ["-v"]):
                argv = [sys.executable, "-m", "unittest", *extra, sqlite_mod]
                rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), timeout=30)
                self.assertEqual(rec.exit_code, 0, msg=rec.stderr)
                out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                self.assertEqual(out["level"], "L1", msg=f"extra={extra} rec={rec} out={out}")
                self.assertFalse(out["gate"]["passed"], msg=f"extra={extra} out={out}")

            # 3) Docstring passing method + 2 skipped subTests -> L2.
            doc_sub_mod = "test_r9_doc_pass_subtests"
            (tmp_path / f"{doc_sub_mod}.py").write_text(
                "import unittest\n\n"
                "class TestDocPassSub(unittest.TestCase):\n"
                "    def test_core(self):\n"
                '        """Core invariant holds"""\n'
                "        self.assertEqual(2 * 3, 6)\n\n"
                "    def test_platform(self):\n"
                '        """Platform matrix subtests"""\n'
                "        for idx in range(2):\n"
                "            with self.subTest(idx=idx):\n"
                "                self.skipTest(f'platform {idx} unavailable')\n",
                encoding="utf-8",
            )
            for extra in ([], ["-v"]):
                argv = [sys.executable, "-m", "unittest", *extra, doc_sub_mod]
                rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), timeout=30)
                self.assertEqual(rec.exit_code, 0, msg=rec.stderr)
                out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                self.assertEqual(out["level"], "L2", msg=f"extra={extra} rec={rec} out={out}")
                self.assertTrue(out["gate"]["passed"], msg=f"extra={extra} out={out}")

    def test_r9_p2_1_pytest_wrapped_progress_blocks_and_durations(self) -> None:
        if importlib.util.find_spec("pytest") is None:
            self.skipTest("pytest is not installed in this environment")
        import os

        l1 = {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"], "exitCode": 0}
        env = {
            **os.environ,
            "COLUMNS": "80",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            "PYTHONPATH": "",
        }
        flag_sets = (
            ["-qq"],
            ["-qq", "-ra"],
            ["-qq", "-o", "console_output_style=count"],
            ["-qq", "--durations=2"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")

            variants = (
                ("all_skip", "L1", False, "pytest.skip('skip all')"),
                ("pass_first", "L2", True, "if idx != 0: pytest.skip('skip rest')"),
                ("pass_last", "L2", True, "if idx != 100: pytest.skip('skip earlier')"),
            )
            for label, expected_level, expected_pass, body in variants:
                fname = f"test_r9_wrap_{label}.py"
                (tmp_path / fname).write_text(
                    "import pytest\n\n"
                    "@pytest.mark.parametrize('idx', range(101))\n"
                    "def test_item(idx):\n"
                    f"    {body}\n"
                    "    assert idx >= 0\n",
                    encoding="utf-8",
                )
                for flags in flag_sets:
                    argv = [sys.executable, "-m", "pytest", *flags, fname]
                    rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), env=env, timeout=30)
                    self.assertEqual(rec.exit_code, 0, msg=rec.stderr)
                    out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                    self.assertEqual(
                        out["level"],
                        expected_level,
                        msg=f"label={label} flags={flags} rec={rec} out={out}",
                    )
                    self.assertEqual(
                        out["gate"]["passed"],
                        expected_pass,
                        msg=f"label={label} flags={flags} out={out}",
                    )

            # Single pass with -qq and -qq --durations=1 -> L2.
            single_fname = "test_r9_single_pass.py"
            (tmp_path / single_fname).write_text(
                "def test_only():\n    assert True\n",
                encoding="utf-8",
            )
            for flags in (["-qq"], ["-qq", "--durations=1"]):
                argv = [sys.executable, "-m", "pytest", *flags, single_fname]
                rec = run_python_test_check(argv[2], argv[3:], cwd=Path(tmp), env=env, timeout=30)
                self.assertEqual(rec.exit_code, 0, msg=rec.stderr)
                out = evaluate_artifact_evidence(checks=[l1, rec], required_level="L2")
                self.assertEqual(out["level"], "L2", msg=f"flags={flags} rec={rec} out={out}")
                self.assertTrue(out["gate"]["passed"], msg=f"flags={flags} out={out}")


class FrameworkOutcomeTests(unittest.TestCase):
    baseline = {"name": "py_compile", "exitCode": 0}

    def run_case(self, framework, source, args=(), timeout=30):
        import os

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "test_sample.py").write_text(source, encoding="utf8")
            env = {**os.environ, "COLUMNS": "80", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                   "PYTEST_ADDOPTS": "", "PYTHONPATH": ""}
            return run_python_test_check(framework, [*args, "test_sample.py"],
                                         cwd=root, env=env, timeout=timeout)

    def outcome(self, record, expected):
        result = evaluate_artifact_evidence(checks=[self.baseline, record], required_level="L2")
        self.assertEqual(result["details"]["testResults"][0]["verdict"], expected, result)
        self.assertEqual(result["gate"]["passed"], expected == "passed", result)
        self.assertEqual(result["level"], "L2" if expected == "passed" else "L1", result)
        if expected == "unverified":
            self.assertIn("没法确认", " ".join(result["blockers"]))

    def test_json_cannot_relabel_checks(self):
        for label in ("L2", "L3", "L4"):
            fake = {"name": "unittest", "argv": ["python", "-m", "unittest"],
                    "level": label, "passed": True, "exitCode": 0}
            result = evaluate_artifact_evidence(checks=[self.baseline, fake], required_level="L2")
            self.assertFalse(result["gate"]["passed"])

    def test_only_original_framework_results_can_promote(self):
        record = self.run_case("unittest", "import unittest\nclass T(unittest.TestCase):\n def test_a(self): pass")
        self.outcome(record, "passed")
        for plain in (dict(record), {"name": "docker", "argv": ["docker", "ps"], "level": "L2"},
                      {"name": "unittest", "testsRun": 1}, {"argv": ["go", "test"]}):
            self.outcome({**plain, "exitCode": 0, "passed": True, "testResults": [{"verdict": "passed"}],
                          "counts": record.counts._asdict(), "stdout": "123 passed"}, "unverified")
        for unknown in (dict(record), {"name": "pytest", "passed": True}):
            result = evaluate_artifact_evidence(checks=[self.baseline, record, unknown],
                                                isolated_verified=True, human_approved=True, required_level="L4")
            self.assertEqual(result["level"], "L1")
        self.outcome({"name": "unittest", "exitCode": 1}, "failed")

    def test_channel_schema_and_binding(self):
        import json
        from teamupd.framework_results import _read_counts

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "receipt"
            def read():
                return _read_counts(path, "fresh", "pytest", 0)

            self.assertIsNone(read())
            for malformed in (b"{", b" " * 1200, b"[]"):
                path.write_bytes(malformed)
                self.assertIsNone(read())
            good = [1, 0, 0, 0, 0]
            for receipt in (["stale", "pytest", 0, good], ["fresh", "unittest", 0, good],
                            ["fresh", "pytest", 1, good], ["fresh", "pytest", False, good],
                            ["fresh", "pytest", 0, good[:-1]]):
                path.write_text(json.dumps(receipt))
                self.assertIsNone(read())
            for i in range(len(good)):
                for invalid in (None, -1, "1", 1.0, False, True):
                    counts = good.copy()
                    counts[i] = invalid
                    path.write_text(json.dumps(["fresh", "pytest", 0, counts]))
                    self.assertIsNone(read())

    def test_unittest_outcomes_do_not_depend_on_log_layout(self):
        source = """import unittest, sys, sqlite3
class 测试(unittest.TestCase):
    def setUp(self):
        if self._testMethodName == "test_core" and SKIP_CORE:
            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            print(db.execute("PRAGMA integrity_check").fetchone()[0], file=sys.stderr)
            print(sqlite3.sqlite_version, file=sys.stderr)
            self.skipTest("unavailable")
    def test_core(self):
        'Core is ready.'
        pass
    def test_matrix(self):
        for i in range(2):
            with self.subTest("platform", idx=i):
                self.skipTest("unsupported")
class Extra(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("no device")
    def test_never(self):
        self.fail()
"""
        for flags in ([], ["-v"]):
            for skip in (True, False):
                rec = self.run_case("unittest", source.replace("SKIP_CORE", str(skip)), flags)
                self.outcome(rec, "unverified" if skip else "passed")
                self.assertEqual(rec.counts.passed, int(not skip))
            mixed = source.replace("SKIP_CORE", "True").replace("self.skipTest(\"unsupported\")",
                                                               "if i: self.skipTest(\"unsupported\")")
            self.outcome(self.run_case("unittest", mixed, flags), "passed")

    def test_unittest_expected_failure_error_and_abnormal_end(self):
        for body, expected in (
            ("@unittest.expectedFailure\n def test_a(self): self.fail()", "unverified"),
            ("@unittest.expectedFailure\n def test_a(self): pass", "failed"),
            ("@unittest.expectedFailure\n def test_a(self):\n  with self.subTest(): pass\n  self.fail()", "unverified"),
            ("def test_a(self): raise ValueError()", "failed"),
            ("def test_a(self): self.fail()", "failed"),
            ("def test_a(self): os._exit(0)", "unverified"),
        ):
            self.outcome(self.run_case("unittest", "import os, unittest\nclass T(unittest.TestCase):\n "+body),
                         expected)
        rec = self.run_case("unittest", "import time; time.sleep(10)", timeout=0.5)
        self.outcome(rec, "unverified")

    @unittest.skipUnless(importlib.util.find_spec("pytest"), "pytest not installed")
    def test_pytest_only_finished_runs_count(self):
        for source, flags, expected in (
            ("def test_version(): pass", ["-k", "version"], "passed"),
            ("def test_ok(): pass", ["-k", "absent"], "unverified"),
            ("def test_ok(): pass", ["--collect-only"], "unverified"),
            ("def test_ok(): pass", ["--setup-only"], "unverified"),
            ("@pytest.mark.xfail\ndef test_x(): assert False", [], "unverified"),
            ("@pytest.mark.xfail\ndef test_x(): pass", [], "failed"),
            ("def test_a(): pass\ndef test_b(): pytest.exit('stop', returncode=0)", [], "unverified"),
            ("def test_a(): pass\ndef test_b(): assert False", [], "failed"),
            ("def test_a(): pass\ndef teardown_function(): raise RuntimeError()", [], "failed"),
            ("def test_a(): print('0 passed, 2 failed')", ["-qq", "-s"], "passed"),
        ):
            self.outcome(self.run_case("pytest", "import pytest\n"+source, flags), expected)

    @unittest.skipUnless(importlib.util.find_spec("pytest"), "pytest not installed")
    def test_pytest_subtests_and_repeated_integer_percentages(self):
        import pytest

        if int(pytest.__version__.split(".")[0]) < 9:
            self.skipTest("requires pytest's native subtests")
        subs = """import pytest
def test_sub(subtests):
    for i in range(20):
        with subtests.test(i=i):
            if SKIP: pytest.skip("pending")
"""
        skip = """@pytest.mark.parametrize('i', range(80))
@pytest.mark.skip(reason="unsupported")
def test_skip(i): pass
"""
        self.outcome(self.run_case("pytest", subs.replace("SKIP", "True")), "unverified")
        for style in ("count", "times", "progress"):
            flags = ["-qq", "-o", "console_output_style="+style]
            self.outcome(self.run_case("pytest", subs.replace("SKIP", "False") + skip, flags), "passed")
        large = "import pytest\ndef test_a(): pass\n" + skip.replace("range(80)", "range(8000)")
        self.outcome(self.run_case("pytest", large, ["-qq"]), "passed")

    def test_p1_1_unittest_subtest_disqualification_and_partial_skip(self):
        # Passing subTest followed by parent skipTest in body or tearDown -> unverified (L1).
        for src in (
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_body_skip(self):\n"
            "        with self.subTest(i=0):\n"
            "            self.assertTrue(True)\n"
            "        self.skipTest('parent skipped in body')\n",
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def tearDown(self):\n"
            "        self.skipTest('parent skipped in tearDown')\n"
            "    def test_teardown_skip(self):\n"
            "        with self.subTest(i=0):\n"
            "            self.assertTrue(True)\n",
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    @unittest.expectedFailure\n"
            "    def test_xfail_teardown_skip(self):\n"
            "        with self.subTest(i=0):\n"
            "            self.assertTrue(True)\n"
            "        self.fail('expected')\n",
        ):
            rec = self.run_case("unittest", src)
            self.assertIsNotNone(rec.counts)
            self.assertEqual(rec.counts.passed, 0, msg=f"rec={rec}")
            self.outcome(rec, "unverified")

        # subTest(0) fail + subTest(1) pass -> failed with counts.passed == 0.
        rec_fail_then_pass = self.run_case(
            "unittest",
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_mixed_fail(self):\n"
            "        with self.subTest(i=0):\n"
            "            self.fail('boom')\n"
            "        with self.subTest(i=1):\n"
            "            self.assertTrue(True)\n",
        )
        self.assertIsNotNone(rec_fail_then_pass.counts)
        self.assertEqual(rec_fail_then_pass.counts.passed, 0, msg=f"rec={rec_fail_then_pass}")
        self.outcome(rec_fail_then_pass, "failed")

        # subTest(0) pass + subTest(1) skip -> passed (L2).
        rec_pass_and_skip = self.run_case(
            "unittest",
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_pass_and_skip_sub(self):\n"
            "        with self.subTest(i=0):\n"
            "            self.assertTrue(True)\n"
            "        with self.subTest(i=1):\n"
            "            self.skipTest('sub skipped')\n",
        )
        self.assertIsNotNone(rec_pass_and_skip.counts)
        self.assertEqual(rec_pass_and_skip.counts.passed, 1, msg=f"rec={rec_pass_and_skip}")
        self.outcome(rec_pass_and_skip, "passed")

    def test_p1_2_tristate_failed_vs_unverified_errors_and_interrupts(self):
        import os

        # unittest shouldStop while wasSuccessful() -> unverified.
        rec_ut_stop = self.run_case(
            "unittest",
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def run(self, result=None):\n"
            "        if result is not None:\n"
            "            result.stop()\n"
            "        return super().run(result)\n"
            "    def test_a(self):\n"
            "        pass\n",
        )
        self.outcome(rec_ut_stop, "unverified")

        # unittest os._exit(1) -> failed, os._exit(0) -> unverified.
        self.outcome(
            self.run_case("unittest", "import os, unittest\nclass T(unittest.TestCase):\n    def test_a(self): os._exit(1)\n"),
            "failed",
        )
        self.outcome(
            self.run_case("unittest", "import os, unittest\nclass T(unittest.TestCase):\n    def test_a(self): os._exit(0)\n"),
            "unverified",
        )

        # unittest invalid CLI flag -> failed.
        self.outcome(
            self.run_case("unittest", "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n", ["--bad-flag"]),
            "failed",
        )

        if importlib.util.find_spec("pytest") is None:
            self.skipTest("pytest is not installed in this environment")

        # pytest collection ImportError / SyntaxError, os._exit(1), pytest.exit(returncode=1), invalid flag -> failed.
        for src, flags in (
            ("import nonexistent_pkg_xyz_999\ndef test_a(): pass\n", []),
            ("def test_a(:\n    pass\n", []),
            ("import os\ndef test_a(): os._exit(1)\n", []),
            ("import pytest\ndef test_a(): pytest.exit('stop', returncode=1)\n", []),
            ("def test_a(): pass\n", ["--bad-flag"]),
        ):
            self.outcome(self.run_case("pytest", src, flags), "failed")

        # pytest.exit(returncode=0) and os._exit(0) -> unverified.
        for src in (
            "import pytest\ndef test_a(): pass\ndef test_b(): pytest.exit('stop', returncode=0)\n",
            "import os\ndef test_a(): os._exit(0)\n",
        ):
            self.outcome(self.run_case("pytest", src), "unverified")

        # conftest.py SyntaxError and conftest.py pytest_sessionfinish forcing session.exitstatus = 1 -> failed.
        env = {
            **os.environ,
            "COLUMNS": "80",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            "PYTHONPATH": "",
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "conftest.py").write_text("def broken(:\n    pass\n", encoding="utf8")
            (root / "test_sample.py").write_text("def test_a(): pass\n", encoding="utf8")
            rec_cf_syn = run_python_test_check("pytest", ["test_sample.py"], cwd=root, env=env, timeout=30)
            self.outcome(rec_cf_syn, "failed")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "conftest.py").write_text(
                "def pytest_sessionfinish(session, exitstatus):\n"
                "    session.exitstatus = 1\n",
                encoding="utf8",
            )
            (root / "test_sample.py").write_text("def test_a(): pass\n", encoding="utf8")
            rec_cf_exit = run_python_test_check("pytest", ["test_sample.py"], cwd=root, env=env, timeout=30)
            self.outcome(rec_cf_exit, "failed")

    @unittest.skipUnless(importlib.util.find_spec("pytest"), "pytest not installed")
    def test_p1_3_pytest9_subtests_inside_xfail(self):
        import pytest

        if int(pytest.__version__.split(".")[0]) < 9:
            self.skipTest("requires pytest's native subtests")
        src = (
            "import pytest\n\n"
            "def test_real_pass():\n"
            "    assert True\n\n"
            "@pytest.mark.xfail\n"
            "def test_xfail_with_subtest(subtests):\n"
            "    with subtests.test(i=0):\n"
            "        assert True\n"
            "    assert False\n"
        )
        rec = self.run_case("pytest", src)
        self.assertIsNotNone(rec.counts)
        self.assertEqual(rec.counts.unexpected, 0, msg=f"rec={rec}")
        self.assertEqual(rec.counts.passed, 1, msg=f"rec={rec}")
        self.outcome(rec, "passed")

    def test_p1_4_pythonsafepath_preserves_pythonpath(self):
        import os

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_dir = root / "ext_lib"
            lib_dir.mkdir()
            (lib_dir / "helper_mod_p14.py").write_text("VALUE = 42\n", encoding="utf8")
            (root / "test_ut_p14.py").write_text(
                "import unittest\n"
                "import helper_mod_p14\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_val(self):\n"
                "        self.assertEqual(helper_mod_p14.VALUE, 42)\n",
                encoding="utf8",
            )
            (root / "test_pt_p14.py").write_text(
                "import helper_mod_p14\n\n"
                "def test_val():\n"
                "    assert helper_mod_p14.VALUE == 42\n",
                encoding="utf8",
            )
            env = {
                **os.environ,
                "PYTHONSAFEPATH": "1",
                "PYTHONPATH": os.pathsep.join([str(lib_dir), str(root)]),
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTEST_ADDOPTS": "",
            }
            rec_ut = run_python_test_check("unittest", ["test_ut_p14"], cwd=root, env=env, timeout=30)
            self.outcome(rec_ut, "passed")
            if importlib.util.find_spec("pytest") is not None:
                rec_pt = run_python_test_check("pytest", ["test_pt_p14.py"], cwd=root, env=env, timeout=30)
                self.outcome(rec_pt, "passed")

    def test_r2_p1_pythonsafepath_exact_python_m_parity(self):
        import os

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lib_dir = root / "ext_lib"
            lib_dir.mkdir()

            # 1) cwd-only unittest module under PYTHONSAFEPATH=1 + PYTHONPATH=lib_dir (no root) -> fails like native python -B -m.
            (root / "test_cwd_only.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
                encoding="utf8",
            )
            env_safe = {
                **os.environ,
                "PYTHONSAFEPATH": "1",
                "PYTHONPATH": str(lib_dir),
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTEST_ADDOPTS": "",
            }
            native_cwd_only = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "test_cwd_only"],
                cwd=root,
                env=env_safe,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(native_cwd_only.returncode, 0)
            rec_cwd_only = run_python_test_check("unittest", ["test_cwd_only"], cwd=root, env=env_safe, timeout=30)
            self.outcome(rec_cwd_only, "failed")

            # 2) Same-name test_sample.py: lib fails vs root passes.
            (lib_dir / "test_sample.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_s(self): self.fail('from lib')\n",
                encoding="utf8",
            )
            (root / "test_sample.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_s(self): self.assertTrue(True)\n",
                encoding="utf8",
            )
            native_safe = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "test_sample"],
                cwd=root,
                env=env_safe,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(native_safe.returncode, 0)
            rec_safe = run_python_test_check("unittest", ["test_sample"], cwd=root, env=env_safe, timeout=30)
            self.outcome(rec_safe, "failed")

            env_unsafe = {**env_safe, "PYTHONSAFEPATH": ""}
            native_unsafe = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", "test_sample"],
                cwd=root,
                env=env_unsafe,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(native_unsafe.returncode, 0)
            rec_unsafe = run_python_test_check("unittest", ["test_sample"], cwd=root, env=env_unsafe, timeout=30)
            self.outcome(rec_unsafe, "passed")

            # 3) Same-name dependency fixturedata.py under pytest --import-mode=importlib.
            if importlib.util.find_spec("pytest") is not None:
                (lib_dir / "fixturedata.py").write_text("value = False\n", encoding="utf8")
                (root / "fixturedata.py").write_text("value = True\n", encoding="utf8")
                (root / "test_import.py").write_text(
                    "import fixturedata\n\ndef test_dep():\n    assert fixturedata.value is True\n",
                    encoding="utf8",
                )
                pt_args = ["--import-mode=importlib", "-p", "no:cacheprovider", "test_import.py"]
                native_pt_safe = subprocess.run(
                    [sys.executable, "-B", "-m", "pytest", *pt_args],
                    cwd=root,
                    env=env_safe,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(native_pt_safe.returncode, 0)
                rec_pt_safe = run_python_test_check("pytest", pt_args, cwd=root, env=env_safe, timeout=30)
                self.outcome(rec_pt_safe, "failed")

                native_pt_unsafe = subprocess.run(
                    [sys.executable, "-B", "-m", "pytest", *pt_args],
                    cwd=root,
                    env=env_unsafe,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(native_pt_unsafe.returncode, 0)
                rec_pt_unsafe = run_python_test_check("pytest", pt_args, cwd=root, env=env_unsafe, timeout=30)
                self.outcome(rec_pt_unsafe, "passed")

    def test_r2_p2_keyboard_interrupt_parity_unittest_and_pytest(self):
        # 1) unittest: test_a passes + test_b raises KeyboardInterrupt -> unverified (receipt_state='interrupted').
        rec_ut_int = self.run_case(
            "unittest",
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_a(self): self.assertTrue(True)\n"
            "    def test_b(self): raise KeyboardInterrupt()\n",
        )
        self.assertEqual(rec_ut_int.receipt_state, "interrupted", msg=f"rec={rec_ut_int}")
        self.outcome(rec_ut_int, "unverified")

        # 2) unittest: test_a fails + test_b raises KeyboardInterrupt -> failed (counts.failed >= 1).
        rec_ut_fail_int = self.run_case(
            "unittest",
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_a(self): self.fail('prior failure')\n"
            "    def test_b(self): raise KeyboardInterrupt()\n",
        )
        self.assertIsNotNone(rec_ut_fail_int.counts)
        self.assertGreaterEqual(rec_ut_fail_int.counts.failed, 1, msg=f"rec={rec_ut_fail_int}")
        self.outcome(rec_ut_fail_int, "failed")

        # 3) Verify invalid flag, os._exit(1) -> failed, normal @unittest.skip -> unverified.
        self.outcome(
            self.run_case("unittest", "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n", ["--bad-flag"]),
            "failed",
        )
        self.outcome(
            self.run_case("unittest", "import os, unittest\nclass T(unittest.TestCase):\n    def test_a(self): os._exit(1)\n"),
            "failed",
        )
        self.outcome(
            self.run_case("unittest", "import unittest\nclass T(unittest.TestCase):\n    @unittest.skip('s')\n    def test_a(self): pass\n"),
            "unverified",
        )

        # 4) pytest parity for KeyboardInterrupt after pass vs after failure.
        if importlib.util.find_spec("pytest") is not None:
            rec_pt_int = self.run_case(
                "pytest",
                "def test_a(): assert True\ndef test_b(): raise KeyboardInterrupt()\n",
            )
            self.assertEqual(rec_pt_int.receipt_state, "interrupted", msg=f"rec={rec_pt_int}")
            self.outcome(rec_pt_int, "unverified")

            rec_pt_fail_int = self.run_case(
                "pytest",
                "def test_a(): assert False\ndef test_b(): raise KeyboardInterrupt()\n",
            )
            self.assertIsNotNone(rec_pt_fail_int.counts)
            self.assertGreaterEqual(rec_pt_fail_int.counts.failed, 1, msg=f"rec={rec_pt_fail_int}")
            self.outcome(rec_pt_fail_int, "failed")

    def test_p2_1_early_return_details_include_test_results(self):
        res_bad = evaluate_evidence_ladder(checks="not-a-sequence")  # type: ignore[arg-type]
        self.assertEqual(res_bad["level"], "L0")
        self.assertEqual(res_bad["details"]["testResults"], [])

        res_legacy = evaluate_artifact_evidence(
            checks=[{"kind": "readback_confirmed", "ok": True}],
            required_level="L1",
        )
        self.assertEqual(res_legacy["level"], "L0")
        self.assertEqual(res_legacy["details"]["testResults"], [])

    def test_p2_2_no_non_l1_relabel_to_l1(self):
        real_l2 = self.run_case(
            "unittest",
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
        )
        # docker (L3) trying to relabel as L1 + real L2 must stay L0 (cannot light L1).
        res_docker = evaluate_artifact_evidence(
            checks=[
                {"name": "docker_run", "argv": ["docker", "run", "alpine"], "level": "L1", "exitCode": 0},
                real_l2,
            ],
            required_level="L2",
        )
        self.assertEqual(res_docker["level"], "L0", msg=f"res={res_docker}")
        self.assertFalse(res_docker["tiers"]["L1"])
        self.assertFalse(res_docker["gate"]["passed"])

        # pytest (L2) trying to relabel as L1 produces only L2 unverified blocker (no L1 blocker).
        res_pytest = evaluate_artifact_evidence(
            checks=[
                self.baseline,
                {"name": "pytest", "argv": ["pytest", "-q"], "level": "L1", "exitCode": 0},
            ],
            required_level="L2",
        )
        self.assertEqual(res_pytest["level"], "L1", msg=f"res={res_pytest}")
        self.assertFalse(any("L1 静态/编译检查未通过" in b for b in res_pytest["blockers"]), msg=f"res={res_pytest}")
        self.assertTrue(any("L2 没法确认" in b for b in res_pytest["blockers"]), msg=f"res={res_pytest}")

    def test_p2_3_run_python_test_check_accepts_custom_sequence(self):
        from collections import UserList

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "test_seq.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n",
                encoding="utf8",
            )
            rec = run_python_test_check("unittest", UserList(["test_seq"]), cwd=root, timeout=30)
            self.outcome(rec, "passed")


if __name__ == "__main__":
    unittest.main()
