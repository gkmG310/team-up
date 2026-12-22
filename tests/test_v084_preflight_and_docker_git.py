"""Unit tests for v0.8.4 items #2 and #3: Python+git Docker verify image & geminiweb preflight."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd import docker_verify, mcp_bridge


class DockerPythonGitVerifyImageTests(unittest.TestCase):
    """Verify Python+git Docker image selection, command detection, and probing (no real docker/git)."""

    def test_commands_need_git_binary_detection(self) -> None:
        self.assertFalse(docker_verify.commands_need_git_binary(None))
        self.assertFalse(docker_verify.commands_need_git_binary([]))
        self.assertFalse(
            docker_verify.commands_need_git_binary([
                {"name": "py_compile", "argv": ["python", "-m", "py_compile", "a.py"]},
                {"name": "vitest", "argv": ["npx", "vitest", "run"]},
            ])
        )
        self.assertTrue(
            docker_verify.commands_need_git_binary([
                {"name": "py_git", "argv": ["python", "-m", "unittest"], "requiresGit": True},
            ])
        )
        self.assertTrue(
            docker_verify.commands_need_git_binary([
                {"name": "py_git_snake", "argv": ["pytest", "tests"], "requires_git": True},
            ])
        )
        self.assertTrue(
            docker_verify.commands_need_git_binary([
                {"name": "git_diff", "argv": ["git", "status", "--short"]},
            ])
        )
        self.assertTrue(
            docker_verify.commands_need_git_binary([
                {"name": "git_win", "argv": ["GIT.EXE", "rev-parse", "HEAD"]},
            ])
        )
        # Invalid command entries should be skipped gracefully, even with requiresGit=True.
        self.assertFalse(
            docker_verify.commands_need_git_binary([
                {"name": "bad", "argv": []},
                {"name": "bad_git", "argv": [], "requiresGit": True},
                {"name": "bad_exe", "argv": ["bash", "-c", "git status"], "requires_git": True},
            ])
        )

    def test_select_docker_verify_image_node_not_routed_to_python_git(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (
                "TEAMUP_DOCKER_VERIFY_IMAGE",
                "TEAMUP_DOCKER_NODE_VERIFY_IMAGE",
                "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE",
            )
        }
        with patch.dict(os.environ, clean_env, clear=True):
            self.assertEqual(
                docker_verify.select_docker_verify_image("node", needs_git=True),
                docker_verify.DEFAULT_DOCKER_NODE_VERIFY_IMAGE,
            )
            self.assertEqual(
                docker_verify.select_docker_verify_image("npm", needs_git=True),
                docker_verify.DEFAULT_DOCKER_NODE_VERIFY_IMAGE,
            )

    def test_probe_python_git_verify_image_respects_default_image_env(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE", "TEAMUP_DOCKER_VERIFY_IMAGE")
        }
        seen: list[str | None] = []

        def ok_probe(*, image: str | None = None, timeout: float = 5.0, deadline: float | None = None) -> dict[str, object]:
            seen.append(image)
            return {"ok": True, "image": image, "reason": ""}

        with patch.dict(
            os.environ,
            {**clean_env, "TEAMUP_DOCKER_VERIFY_IMAGE": "custom-all:3.12"},
            clear=True,
        ):
            res = docker_verify.probe_python_git_verify_image(probe_fn=ok_probe)
            self.assertTrue(res["ok"])
            self.assertEqual(res["image"], "custom-all:3.12")
            self.assertEqual(seen, ["custom-all:3.12"])

    def test_select_docker_verify_image_defaults_and_overrides(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (
                "TEAMUP_DOCKER_VERIFY_IMAGE",
                "TEAMUP_DOCKER_NODE_VERIFY_IMAGE",
                "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE",
            )
        }
        with patch.dict(os.environ, clean_env, clear=True):
            self.assertEqual(
                docker_verify.select_docker_verify_image("python"),
                docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE,
            )
            self.assertEqual(
                docker_verify.select_docker_verify_image("node"),
                docker_verify.DEFAULT_DOCKER_NODE_VERIFY_IMAGE,
            )
            self.assertEqual(
                docker_verify.select_docker_verify_image("git"),
                docker_verify.DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE,
            )
            self.assertEqual(
                docker_verify.select_docker_verify_image("python", needs_git=True),
                docker_verify.DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE,
            )
            self.assertEqual(
                docker_verify.select_docker_verify_image("python", explicit_image="custom:1.0", needs_git=True),
                "custom:1.0",
            )

        # TEAMUP_DOCKER_VERIFY_IMAGE acts as fallback when TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE is unset.
        with patch.dict(
            os.environ,
            {**clean_env, "TEAMUP_DOCKER_VERIFY_IMAGE": "my-python-all:3.12"},
            clear=True,
        ):
            self.assertEqual(
                docker_verify.select_docker_verify_image("python", needs_git=True),
                "my-python-all:3.12",
            )
            self.assertEqual(
                docker_verify.select_docker_verify_image("git"),
                "my-python-all:3.12",
            )

        # Explicit TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE takes precedence over TEAMUP_DOCKER_VERIFY_IMAGE.
        with patch.dict(
            os.environ,
            {
                **clean_env,
                "TEAMUP_DOCKER_VERIFY_IMAGE": "my-python:3.12",
                "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE": "my-python-git:3.12",
            },
            clear=True,
        ):
            self.assertEqual(
                docker_verify.select_docker_verify_image("python"),
                "my-python:3.12",
            )
            self.assertEqual(
                docker_verify.select_docker_verify_image("python", needs_git=True),
                "my-python-git:3.12",
            )
            self.assertEqual(
                docker_verify.select_docker_verify_image("git"),
                "my-python-git:3.12",
            )

    def test_invalid_python_git_image_rejected(self) -> None:
        with patch.dict(os.environ, {"TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE": "bad..image:latest"}):
            with self.assertRaises(ValueError):
                docker_verify.configured_docker_python_git_verify_image()
            with self.assertRaises(ValueError):
                docker_verify.select_docker_verify_image("python", needs_git=True)
        with patch.dict(os.environ, {"TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE": "UPPERCASE/IMG"}):
            with self.assertRaises(ValueError):
                docker_verify.configured_docker_python_git_verify_image()
        with self.assertRaises(ValueError):
            docker_verify.select_docker_verify_image("python", explicit_image="../evil", needs_git=True)

    def test_required_docker_verify_images_routes_git_and_requires_git(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (
                "TEAMUP_DOCKER_VERIFY_IMAGE",
                "TEAMUP_DOCKER_NODE_VERIFY_IMAGE",
                "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE",
            )
        }
        with patch.dict(os.environ, clean_env, clear=True):
            cmds = [
                {"name": "py", "argv": ["python", "-m", "py_compile", "a.py"]},
                {"name": "py_git", "argv": ["python", "-m", "unittest"], "requiresGit": True},
                {"name": "node_test", "argv": ["node", "-v"]},
            ]
            imgs = docker_verify.required_docker_verify_images(cmds)
            self.assertEqual(
                imgs,
                [
                    docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE,
                    docker_verify.DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE,
                    docker_verify.DEFAULT_DOCKER_NODE_VERIFY_IMAGE,
                ],
            )
            git_only = docker_verify.required_docker_verify_images([
                {"name": "git_check", "argv": ["git", "status"]},
                {"name": "py_git_snake", "argv": ["pytest"], "requires_git": True},
            ])
            self.assertEqual(git_only, [docker_verify.DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE])

    def test_probe_python_git_verify_image_with_mock_probe(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k != "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE"
        }
        seen_calls: list[dict[str, object]] = []

        def ok_probe(*, image: str | None = None, timeout: float = 5.0, deadline: float | None = None) -> dict[str, object]:
            seen_calls.append({"image": image, "timeout": timeout, "deadline": deadline})
            return {"ok": True, "image": image, "reason": ""}

        def missing_probe(*, image: str | None = None, timeout: float = 5.0, deadline: float | None = None) -> dict[str, object]:
            return {"ok": False, "image": image, "reason": "docker_image_not_found"}

        with patch.dict(os.environ, clean_env, clear=True):
            res_ok = docker_verify.probe_python_git_verify_image(timeout=3.0, probe_fn=ok_probe)
            self.assertTrue(res_ok["ok"])
            self.assertTrue(res_ok["hasGitImage"])
            self.assertEqual(res_ok["image"], docker_verify.DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE)
            self.assertEqual(res_ok["reason"], "")
            self.assertEqual(seen_calls[0]["timeout"], 3.0)

            res_miss = docker_verify.probe_python_git_verify_image(probe_fn=missing_probe)
            self.assertFalse(res_miss["ok"])
            self.assertFalse(res_miss["hasGitImage"])
            self.assertEqual(res_miss["reason"], "docker_image_not_found")

        with patch.dict(os.environ, {"TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE": "bad..img"}):
            res_invalid = docker_verify.probe_python_git_verify_image(probe_fn=ok_probe)
            self.assertFalse(res_invalid["ok"])
            self.assertFalse(res_invalid["hasGitImage"])
            self.assertIn("invalid TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE", res_invalid["reason"])


class PreflightRemoteCardTests(unittest.TestCase):
    """Verify pre-dispatch preflight checks for geminiweb cards (no real docker/git)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        (self.repo / "src").mkdir(parents=True, exist_ok=True)
        (self.repo / "src" / "clean.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        (self.repo / ".env").write_text("SAMPLE=1\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_clean_file_and_missing_new_file_pass(self) -> None:
        cmds = [{"name": "py_compile", "argv": ["python", "-m", "py_compile", "src/clean.py"]}]
        res = mcp_bridge.preflight_remote_card(
            self.repo,
            role="geminiweb",
            paths=["src/clean.py", "tests/new_unit_test.py", "src/*.py", "src/"],
            verify_commands=cmds,
            verify_checker=lambda _cmds: {"ok": True, "reason": ""},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["role"], "geminiweb")
        self.assertEqual(res["blockers"], [])
        self.assertEqual(res["warnings"], [])
        self.assertFalse(res["needsGit"])
        self.assertEqual(res["requiredImages"], [docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE])

    def test_sensitive_env_path_blocked(self) -> None:
        res = mcp_bridge.preflight_remote_card(
            self.repo,
            role="geminiweb",
            paths=[".env"],
        )
        self.assertFalse(res["ok"])
        codes = [b["code"] for b in res["blockers"]]
        self.assertIn("sensitive_path_denied", codes)

    def test_file_too_large_blocked(self) -> None:
        big_file = self.repo / "src" / "large.txt"
        big_file.write_text("x" * 128, encoding="utf-8")
        with patch.object(mcp_bridge, "_WS_MAX_READ_BYTES", 64):
            res = mcp_bridge.preflight_remote_card(
                self.repo,
                role="geminiweb",
                paths=["src/large.txt"],
            )
        self.assertFalse(res["ok"])
        codes = [b["code"] for b in res["blockers"]]
        self.assertIn("file_too_large", codes)

    def test_ambiguous_redaction_blocked(self) -> None:
        with patch.object(mcp_bridge, "_redact_document_checked", return_value=("redacted", True)):
            res = mcp_bridge.preflight_remote_card(
                self.repo,
                role="geminiweb",
                paths=["src/clean.py"],
            )
        self.assertFalse(res["ok"])
        codes = [b["code"] for b in res["blockers"]]
        self.assertIn("ambiguous_redaction_denied", codes)

    def test_missing_git_and_node_images_blocked_via_mocked_verify_checker(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (
                "TEAMUP_DOCKER_VERIFY_IMAGE",
                "TEAMUP_DOCKER_NODE_VERIFY_IMAGE",
                "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE",
            )
        }
        with patch.dict(os.environ, clean_env, clear=True):
            git_cmds = [{"name": "git_test", "argv": ["python", "-m", "unittest"], "requiresGit": True}]
            res_git = mcp_bridge.preflight_remote_card(
                self.repo,
                role="geminiweb",
                paths=["src/clean.py"],
                verify_commands=git_cmds,
                verify_checker=lambda _cmds: {"ok": False, "reason": "git image missing"},
            )
            self.assertFalse(res_git["ok"])
            self.assertTrue(res_git["needsGit"])
            self.assertEqual(res_git["requiredImages"], [docker_verify.DEFAULT_DOCKER_PYTHON_GIT_VERIFY_IMAGE])
            self.assertEqual(res_git["blockers"][0]["code"], "git_verify_image_unavailable")
            self.assertEqual(res_git["blockers"][0]["message"], "git image missing")

            # Tuple-returning verify_checker also works for non-git images (e.g. Node).
            node_cmds = [{"name": "node_test", "argv": ["node", "-e", "console.log(1)"]}]
            res_node = mcp_bridge.preflight_remote_card(
                self.repo,
                role="geminiweb",
                paths=["src/clean.py"],
                verify_commands=node_cmds,
                verify_checker=lambda _cmds: (False, "node image missing"),
            )
            self.assertFalse(res_node["ok"])
            self.assertFalse(res_node["needsGit"])
            self.assertEqual(res_node["requiredImages"], [docker_verify.DEFAULT_DOCKER_NODE_VERIFY_IMAGE])
            self.assertEqual(res_node["blockers"][0]["code"], "isolated_verify_unavailable")
            self.assertEqual(res_node["blockers"][0]["message"], "node image missing")

            # Without verify_checker, needsGit emits a warning instead of failing.
            res_warn = mcp_bridge.preflight_remote_card(
                self.repo,
                role="geminiweb",
                paths=["src/clean.py"],
                verify_commands=git_cmds,
                verify_checker=None,
            )
            self.assertTrue(res_warn["ok"])
            self.assertTrue(res_warn["needsGit"])
            self.assertEqual(res_warn["warnings"][0]["code"], "requires_git_verify_image")

    def test_preflight_blocks_sensitive_dirs_globs_traversal_and_control_chars(self) -> None:
        res_sens = mcp_bridge.preflight_remote_card(
            self.repo,
            role="geminiweb",
            paths=[".git/", ".git/**", ".ssh/", ".aws/", ".env*", "secrets/*.pem"],
        )
        self.assertFalse(res_sens["ok"])
        self.assertEqual(len(res_sens["blockers"]), 6)
        self.assertTrue(all(b["code"] == "sensitive_path_denied" for b in res_sens["blockers"]))

        res_outside = mcp_bridge.preflight_remote_card(
            self.repo,
            role="geminiweb",
            paths=["../etc/passwd", "../dir/", "/etc/hosts", "C:/Windows/win.ini", "src/clean.py\n", "src/a\x00b.py"],
        )
        self.assertFalse(res_outside["ok"])
        self.assertEqual(len(res_outside["blockers"]), 6)
        self.assertTrue(all(b["code"] == "path_outside_workspace" for b in res_outside["blockers"]))

    def test_preflight_empty_verify_commands_skips_verify_checker(self) -> None:
        called: list[object] = []

        def _should_not_run(cmds: object) -> dict[str, object]:
            called.append(cmds)
            return {"ok": False, "reason": "should not be invoked"}

        res = mcp_bridge.preflight_remote_card(
            self.repo,
            role="geminiweb",
            paths=["src/clean.py"],
            verify_commands=[],
            verify_checker=_should_not_run,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(called, [])
        self.assertEqual(res["blockers"], [])

    def test_preflight_empty_verify_commands_checked_when_enabled(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (
                "TEAMUP_DOCKER_VERIFY_IMAGE",
                "TEAMUP_DOCKER_NODE_VERIFY_IMAGE",
                "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE",
            )
        }
        called: list[object] = []

        def _missing_default_img(cmds: object) -> dict[str, object]:
            called.append(cmds)
            return {"ok": False, "reason": "default python image missing"}

        with patch.dict(os.environ, clean_env, clear=True):
            res = mcp_bridge.preflight_remote_card(
                self.repo,
                role="geminiweb",
                paths=["src/clean.py"],
                verify_commands=[],
                check_verify_when_empty=True,
                verify_checker=_missing_default_img,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(called, [[]])
            self.assertEqual(res["requiredImages"], [docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE])
            self.assertEqual(res["blockers"][0]["code"], "isolated_verify_unavailable")
            self.assertEqual(res["blockers"][0]["message"], "default python image missing")

        # Invalid default image config is also rejected when check_verify_when_empty=True.
        with patch.dict(os.environ, {**clean_env, "TEAMUP_DOCKER_VERIFY_IMAGE": "bad..img"}, clear=True):
            res_bad = mcp_bridge.preflight_remote_card(
                self.repo,
                role="geminiweb",
                paths=["src/clean.py"],
                verify_commands=[],
                check_verify_when_empty=True,
                verify_checker=lambda _cmds: {"ok": True, "reason": ""},
            )
            self.assertFalse(res_bad["ok"])
            self.assertEqual(res_bad["blockers"][0]["code"], "isolated_verify_unavailable")
            self.assertIn("invalid TEAMUP_DOCKER_VERIFY_IMAGE", res_bad["blockers"][0]["message"])

    def test_non_remote_role_bypassed(self) -> None:
        res = mcp_bridge.preflight_remote_card(
            self.repo,
            role="codex",
            paths=[".env"],
            verify_commands=[{"name": "git_check", "argv": ["git", "status"]}],
            verify_checker=lambda _cmds: {"ok": False, "reason": "should not run"},
        )
        self.assertEqual(
            res,
            {
                "ok": True,
                "role": "codex",
                "blockers": [],
                "warnings": [],
                "requiredImages": [],
                "needsGit": False,
            },
        )

    def test_verify_commands_defensive_type_guard(self) -> None:
        seen: list[object] = []

        def _capture_checker(cmds: object) -> dict[str, object]:
            seen.append(cmds)
            return {"ok": True, "reason": ""}

        # Passing a single string command must NOT iterate character-by-character.
        res_str = mcp_bridge.preflight_remote_card(
            self.repo,
            role="geminiweb",
            paths=["src/clean.py"],
            verify_commands="python -m py_compile src/clean.py",  # type: ignore[arg-type]
            verify_checker=_capture_checker,
        )
        self.assertTrue(res_str["ok"])
        self.assertEqual(seen, [["python -m py_compile src/clean.py"]])
        self.assertEqual(res_str["requiredImages"], [docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE])

        # Passing bytes behaves like a single string command.
        seen.clear()
        res_bytes = mcp_bridge.preflight_remote_card(
            self.repo,
            role="geminiweb",
            paths=["src/clean.py"],
            verify_commands=b"node -v",  # type: ignore[arg-type]
            verify_checker=_capture_checker,
        )
        self.assertTrue(res_bytes["ok"])
        self.assertEqual(seen, [["node -v"]])
        self.assertEqual(res_bytes["requiredImages"], [docker_verify.DEFAULT_DOCKER_NODE_VERIFY_IMAGE])

        # Passing a non-sequence (e.g. int) does not raise TypeError and degrades to empty commands.
        seen.clear()
        res_int = mcp_bridge.preflight_remote_card(
            self.repo,
            role="geminiweb",
            paths=["src/clean.py"],
            verify_commands=12345,  # type: ignore[arg-type]
            verify_checker=_capture_checker,
        )
        self.assertTrue(res_int["ok"])
        self.assertEqual(seen, [])
        self.assertEqual(res_int["requiredImages"], [])
        self.assertFalse(res_int["needsGit"])

    def test_node_command_with_requires_git_emits_explicit_warning(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (
                "TEAMUP_DOCKER_VERIFY_IMAGE",
                "TEAMUP_DOCKER_NODE_VERIFY_IMAGE",
                "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE",
            )
        }
        node_git_cmds = [
            {"name": "node_git", "argv": ["npm", "test"], "requiresGit": True},
        ]
        self.assertTrue(docker_verify.commands_have_node_git_requirement(node_git_cmds))
        self.assertFalse(
            docker_verify.commands_have_node_git_requirement([
                {"name": "py_git", "argv": ["python", "-m", "unittest"], "requiresGit": True},
                {"name": "node_plain", "argv": ["node", "-v"]},
            ])
        )
        with patch.dict(os.environ, clean_env, clear=True):
            # Even without verify_checker, Node + requiresGit=True emits explicit node_git_verify_unsupported warning.
            res_no_chk = mcp_bridge.preflight_remote_card(
                self.repo,
                role="geminiweb",
                paths=["src/clean.py"],
                verify_commands=node_git_cmds,
                verify_checker=None,
            )
            self.assertTrue(res_no_chk["ok"])
            self.assertTrue(res_no_chk["needsGit"])
            self.assertEqual(res_no_chk["requiredImages"], [docker_verify.DEFAULT_DOCKER_NODE_VERIFY_IMAGE])
            warn_codes = [w["code"] for w in res_no_chk["warnings"]]
            self.assertIn("node_git_verify_unsupported", warn_codes)
            self.assertNotIn("requires_git_verify_image", warn_codes)

            # Even when verify_checker reports node:22-slim present, warning is still surfaced.
            res_with_chk = mcp_bridge.preflight_remote_card(
                self.repo,
                role="geminiweb",
                paths=["src/clean.py"],
                verify_commands=node_git_cmds,
                verify_checker=lambda _cmds: {"ok": True, "reason": ""},
            )
            self.assertTrue(res_with_chk["ok"])
            self.assertEqual([w["code"] for w in res_with_chk["warnings"]], ["node_git_verify_unsupported"])

    def test_p1_7_python_image_unavailable_blocked_via_mock_verify_checker(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in (
                "TEAMUP_DOCKER_VERIFY_IMAGE",
                "TEAMUP_DOCKER_NODE_VERIFY_IMAGE",
                "TEAMUP_DOCKER_PYTHON_GIT_VERIFY_IMAGE",
            )
        }
        with patch.dict(os.environ, clean_env, clear=True):
            py_cmds = [{"name": "py_unit", "argv": ["python", "-m", "unittest"]}]
            res = mcp_bridge.preflight_remote_card(
                self.repo,
                role="geminiweb",
                paths=["src/clean.py"],
                verify_commands=py_cmds,
                verify_checker=lambda _cmds: {"ok": False, "reason": "python image missing"},
            )
            self.assertFalse(res["ok"])
            self.assertFalse(res["needsGit"])
            self.assertEqual(res["requiredImages"], [docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE])
            self.assertEqual(res["blockers"][0]["code"], "isolated_verify_unavailable")
            self.assertEqual(res["blockers"][0]["message"], "python image missing")


class McpScopeMismatchDetailsTests(unittest.TestCase):
    """Verify P2-7: MCP scope rejection reuses format_scope_mismatch_summary & returns redacted details."""

    def test_scope_conclusion_and_redacted_details_preserve_line_ending_and_verify_stage(self) -> None:
        from teamupd.runtime import ScopedDiffResult

        secret_tok = "sk-" + "Z" * 32
        raw_details = [
            {"path": "src/a.py", "changeKind": "line_ending_only", "stage": "verify"},
            {"path": f"src/{secret_tok}.log", "changeKind": "untracked", "stage": "verify"},
        ]
        scope_res = ScopedDiffResult(
            ok=False,
            changed_paths=["src/allowed.py", "src/a.py", f"src/{secret_tok}.log"],
            out_of_scope_paths=["src/a.py", f"src/{secret_tok}.log"],
            out_of_scope_details=raw_details,
            reason_code="headless_write_scope_mismatch",
        )
        sanitized = mcp_bridge.McpLeaseManager._resolve_scope_mismatch_details(scope_res)
        self.assertEqual(sanitized[0], {"path": "src/a.py", "changeKind": "line_ending_only", "stage": "verify"})
        self.assertNotIn(secret_tok, sanitized[1]["path"])
        self.assertEqual(sanitized[1]["stage"], "verify")

        conclusion = mcp_bridge.McpLeaseManager._scope_conclusion(scope_res, sanitized)
        self.assertIn("仅行尾CRLF/LF", conclusion)
        self.assertIn("验收阶段", conclusion)
        self.assertNotIn(secret_tok, conclusion)

        retry_payload = mcp_bridge.McpLeaseManager._retry_in_place_response(
            submit_attempt=1,
            max_submit_attempts=3,
            reason_code="headless_write_scope_mismatch",
            conclusion=conclusion,
            out_of_scope_paths=scope_res.out_of_scope_paths,
            scope_mismatch_details=sanitized,
            worktree_path="D:/fake/wt",
        )
        self.assertEqual(retry_payload["scopeMismatchDetails"], sanitized)

        settled_payload = mcp_bridge.McpLeaseManager._settled_failure_response(
            submit_attempt=3,
            max_submit_attempts=3,
            reason_code="headless_write_scope_mismatch",
            conclusion=conclusion,
            out_of_scope_paths=scope_res.out_of_scope_paths,
            scope_mismatch_details=sanitized,
        )
        self.assertEqual(settled_payload["scopeMismatchDetails"], sanitized)
        self.assertTrue(all(secret_tok not in p for p in retry_payload["outOfScopePaths"]))
        self.assertTrue(all(secret_tok not in p for p in settled_payload["outOfScopePaths"]))
        self.assertIn("[新增未追踪·验收阶段]", conclusion)

    def test_out_of_scope_paths_redacted_and_conclusion_preserves_tag_for_secret_path(self) -> None:
        from teamupd.runtime import ScopedDiffResult

        secret_tok = "ghp" + "_" + "Y" * 36
        raw_path = f"src/{secret_tok}.log"
        scope_res = ScopedDiffResult(
            ok=False,
            changed_paths=["src/allowed.py", raw_path],
            out_of_scope_paths=[raw_path],
            out_of_scope_details=[{"path": raw_path, "changeKind": "untracked", "stage": "verify"}],
            reason_code="headless_write_scope_mismatch",
        )
        sanitized = mcp_bridge.McpLeaseManager._resolve_scope_mismatch_details(scope_res)
        self.assertEqual(len(sanitized), 1)
        self.assertNotIn(secret_tok, sanitized[0]["path"])

        conclusion = mcp_bridge.McpLeaseManager._scope_conclusion(scope_res, sanitized)
        self.assertNotIn(secret_tok, conclusion)
        self.assertIn("[新增未追踪·验收阶段]", conclusion)

        retry_payload = mcp_bridge.McpLeaseManager._retry_in_place_response(
            submit_attempt=1,
            max_submit_attempts=3,
            reason_code="headless_write_scope_mismatch",
            conclusion=conclusion,
            out_of_scope_paths=scope_res.out_of_scope_paths,
            scope_mismatch_details=sanitized,
            worktree_path="D:/fake/wt",
        )
        self.assertEqual(len(retry_payload["outOfScopePaths"]), 1)
        self.assertNotIn(secret_tok, retry_payload["outOfScopePaths"][0])

        settled_payload = mcp_bridge.McpLeaseManager._settled_failure_response(
            submit_attempt=3,
            max_submit_attempts=3,
            reason_code="headless_write_scope_mismatch",
            conclusion=conclusion,
            out_of_scope_paths=scope_res.out_of_scope_paths,
            scope_mismatch_details=sanitized,
        )
        self.assertEqual(len(settled_payload["outOfScopePaths"]), 1)
        self.assertNotIn(secret_tok, settled_payload["outOfScopePaths"][0])

    def test_submit_code_passes_pre_verify_changed_to_commit_scoped_changes(self) -> None:
        import time as _time
        from teamupd.runtime import ScopedDiffResult, VerifyResult, WorktreeHandle

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / "src").mkdir(parents=True, exist_ok=True)
            (wt / "src" / "allowed.py").write_text("ok = True\n", encoding="utf-8")

            captured: dict[str, object] = {}

            class _FakeRuntime:
                name = "fake_runtime"

                def check_scoped_changes(self, handle: WorktreeHandle, exclusive_paths: list[str]) -> ScopedDiffResult:
                    return ScopedDiffResult(ok=True, changed_paths=["src/allowed.py"])

                def run_verify(
                    self,
                    handle: WorktreeHandle,
                    commands: list[object],
                    *,
                    extra_pythonpath: list[str] | None = None,
                    **kwargs: object,
                ) -> VerifyResult:
                    (wt / "src" / "verify_created.log").write_text("created during verify\n", encoding="utf-8")
                    return VerifyResult(ok=True, passed_count=1, total_count=len(commands))

                def commit_scoped_changes(
                    self,
                    handle: WorktreeHandle,
                    exclusive_paths: list[str],
                    message: str,
                    *,
                    expected_blob_hashes: dict[str, set[str]] | None = None,
                    expected_modes: dict[str, str] | None = None,
                    pre_verify_changed: set[str] | frozenset[str] | None = None,
                ) -> ScopedDiffResult:
                    captured["pre_verify_changed"] = set(pre_verify_changed) if pre_verify_changed is not None else None
                    rel = "src/verify_created.log"
                    stage = "verify" if (pre_verify_changed is not None and rel not in pre_verify_changed) else "worker"
                    return ScopedDiffResult(
                        ok=False,
                        changed_paths=["src/allowed.py", rel],
                        out_of_scope_paths=[rel],
                        out_of_scope_details=[{"path": rel, "changeKind": "untracked", "stage": stage}],
                        reason_code="headless_write_scope_mismatch",
                    )

                def cleanup_worktree(self, handle: WorktreeHandle) -> None:
                    return None

            class _FakeStore:
                def get_dispatch(self, dispatch_id: str) -> dict[str, object]:
                    return {"dispatchId": dispatch_id, "status": "running", "procMeta": {}}

                def is_dispatch_cancelled(self, dispatch_id: str) -> bool:
                    return False

                def is_dispatch_drain_held(self, dispatch_id: str) -> bool:
                    return False

                def mark_dispatch_runtime(self, *args: object, **kwargs: object) -> None:
                    return None

            class _FakeScheduler:
                def _finish_dispatch(self, dispatch_id: str, **kwargs: object) -> dict[str, object]:
                    captured["finish_kwargs"] = dict(kwargs)
                    return {"dispatchId": dispatch_id, "status": "failed"}

            mgr = mcp_bridge.McpLeaseManager(
                store=_FakeStore(),
                runtime=_FakeRuntime(),
                scheduler=_FakeScheduler(),
                broadcaster=None,
                data_root=wt,
            )
            handle = WorktreeHandle(
                repo_path=wt,
                worktree_dir=wt,
                branch_name="b-test",
                base_commit="deadbeef",
                effective_base="deadbeef",
            )
            now_ts = _time.time()
            lease = mcp_bridge.McpLease(
                dispatch_id="dsp-test-verify-stage",
                role="kimiwork",
                card_id="c-test",
                task_ref="TASK-TEST",
                run_id="run-test",
                job={
                    "cardTitle": "test card",
                    "paths": ["src/allowed.py"],
                    "verifyCommands": ["python -m py_compile src/allowed.py"],
                    "verifyPythonPath": [],
                },
                handle=handle,
                worktree_path=str(wt),
                branch_name="b-test",
                artifact_type="code",
                created_at=now_ts,
                lease_expires_at=now_ts + 1800.0,
            )
            mgr._leases[lease.dispatch_id] = lease

            res = mgr._submit_code(
                lease,
                role="kimiwork",
                summary="done",
                attempt_no=1,
                max_attempts=3,
            )
            self.assertEqual(captured.get("pre_verify_changed"), {"src/allowed.py"})
            self.assertFalse(res["accepted"])
            self.assertEqual(res["reasonCode"], "headless_write_scope_mismatch")
            self.assertEqual(
                res["scopeMismatchDetails"],
                [{"path": "src/verify_created.log", "changeKind": "untracked", "stage": "verify"}],
            )
            self.assertIn("[新增未追踪·验收阶段]", res["conclusion"])


if __name__ == "__main__":
    unittest.main()
