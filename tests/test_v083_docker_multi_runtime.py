"""Unit tests for v0.8.3 Option A Item 2: multi-runtime Docker isolated verification."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from teamupd import docker_verify


class DockerMultiRuntimeTests(unittest.TestCase):
    def test_select_docker_verify_image_default_routing(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TEAMUP_DOCKER_VERIFY_IMAGE", None)
            os.environ.pop("TEAMUP_DOCKER_NODE_VERIFY_IMAGE", None)
            for exe in ("python", "pytest", "ruff", "mypy", "cargo", "go"):
                self.assertEqual(
                    docker_verify.select_docker_verify_image(exe),
                    "python:3.12-slim",
                    msg=f"expected python:3.12-slim for {exe}",
                )
            for exe in ("node", "npm", "pnpm", "yarn", "npx", "tsc", "vite", "vitest", "jest"):
                self.assertEqual(
                    docker_verify.select_docker_verify_image(exe),
                    "node:22-slim",
                    msg=f"expected node:22-slim for {exe}",
                )

    def test_select_docker_verify_image_env_and_explicit_overrides(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "TEAMUP_DOCKER_NODE_VERIFY_IMAGE": "node:20-bookworm-slim",
                "TEAMUP_DOCKER_VERIFY_IMAGE": "python:3.11-slim",
            },
            clear=False,
        ):
            self.assertEqual(docker_verify.configured_docker_node_verify_image(), "node:20-bookworm-slim")
            self.assertEqual(docker_verify.select_docker_verify_image("node"), "node:20-bookworm-slim")
            self.assertEqual(docker_verify.select_docker_verify_image("vitest"), "node:20-bookworm-slim")
            self.assertEqual(docker_verify.select_docker_verify_image("python"), "python:3.11-slim")
            # explicit_image overrides both env vars
            self.assertEqual(
                docker_verify.select_docker_verify_image("node", explicit_image="custom/all:1.0"),
                "custom/all:1.0",
            )
            self.assertEqual(
                docker_verify.select_docker_verify_image("python", explicit_image="custom/all:1.0"),
                "custom/all:1.0",
            )

        # When TEAMUP_DOCKER_NODE_VERIFY_IMAGE is unset, custom TEAMUP_DOCKER_VERIFY_IMAGE applies to Node too
        with mock.patch.dict(os.environ, {"TEAMUP_DOCKER_VERIFY_IMAGE": "custom/unified:latest"}, clear=False):
            os.environ.pop("TEAMUP_DOCKER_NODE_VERIFY_IMAGE", None)
            self.assertEqual(docker_verify.select_docker_verify_image("node"), "custom/unified:latest")
            self.assertEqual(docker_verify.select_docker_verify_image("python"), "custom/unified:latest")

    def test_select_docker_verify_image_rejects_invalid_names(self) -> None:
        invalid_names = ("node:../bad", "Node:22-slim", "node:22 slim", "")
        for bad in invalid_names:
            with self.assertRaises(ValueError, msg=f"expected ValueError for explicit {bad!r}"):
                docker_verify.select_docker_verify_image("node", explicit_image=bad)
        for bad in ("node:../bad", "Node:22-slim", "node:22 slim"):
            with mock.patch.dict(os.environ, {"TEAMUP_DOCKER_NODE_VERIFY_IMAGE": bad}, clear=False):
                with self.assertRaises(ValueError, msg=f"expected ValueError for node env {bad!r}"):
                    docker_verify.configured_docker_node_verify_image()
                with self.assertRaises(ValueError, msg=f"expected ValueError for select with node env {bad!r}"):
                    docker_verify.select_docker_verify_image("node")

    def test_run_isolated_verify_mixed_python_and_node_commands(self) -> None:
        probed_images: list[str | None] = []
        launched_argvs: list[list[str]] = []

        def fake_probe(image: str | None = None, *, timeout: float = 5.0, deadline: float | None = None):
            probed_images.append(image)
            return {
                "ok": True,
                "dockerExe": "docker",
                "image": image or docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE,
                "osType": "linux",
                "reason": "",
            }

        def fake_run_headless(argv, cwd, **kwargs):
            launched_argvs.append(list(argv))
            return SimpleNamespace(status="exited", exit_code=0, stdout=b"ok\n", stderr=b"")

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / "a.js").write_text("console.log('hi');\n", encoding="utf-8")
            commands = [
                {"name": "py-check", "argv": ["python", "-B", "-m", "unittest", "tests.sample"]},
                {"name": "js-check", "argv": ["node", "--check", "a.js"]},
            ]
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TEAMUP_DOCKER_VERIFY_IMAGE", None)
                os.environ.pop("TEAMUP_DOCKER_NODE_VERIFY_IMAGE", None)
                with (
                    mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=fake_probe),
                    mock.patch.object(docker_verify, "run_headless_process", side_effect=fake_run_headless),
                    mock.patch.object(docker_verify, "_force_remove_container", return_value=True),
                ):
                    res = docker_verify.run_isolated_docker_verification(wt, commands, [])

        self.assertTrue(res.ok, msg=str(res))
        self.assertEqual(res.passed_count, 2)
        self.assertEqual(res.total_count, 2)
        self.assertEqual(probed_images, ["python:3.12-slim", "node:22-slim"])
        self.assertEqual(len(launched_argvs), 2)
        self.assertIn("python:3.12-slim", launched_argvs[0])
        self.assertNotIn("node:22-slim", launched_argvs[0])
        self.assertIn("node:22-slim", launched_argvs[1])
        self.assertNotIn("python:3.12-slim", launched_argvs[1])

    def test_run_isolated_verify_fails_fast_when_node_image_missing(self) -> None:
        probed_images: list[str | None] = []

        def fake_probe(image: str | None = None, *, timeout: float = 5.0, deadline: float | None = None):
            probed_images.append(image)
            if image == "node:22-slim":
                return {
                    "ok": False,
                    "dockerExe": "docker",
                    "image": "node:22-slim",
                    "osType": "linux",
                    "reason": "docker_image_missing: node:22-slim",
                }
            return {
                "ok": True,
                "dockerExe": "docker",
                "image": image or docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE,
                "osType": "linux",
                "reason": "",
            }

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / "a.js").write_text("console.log('hi');\n", encoding="utf-8")
            commands = [
                {"name": "py-check", "argv": ["python", "-B", "-c", "print(1)"]},
                {"name": "js-check", "argv": ["node", "--check", "a.js"]},
            ]
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TEAMUP_DOCKER_VERIFY_IMAGE", None)
                os.environ.pop("TEAMUP_DOCKER_NODE_VERIFY_IMAGE", None)
                with (
                    mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=fake_probe),
                    mock.patch.object(docker_verify, "run_headless_process") as run_mock,
                    mock.patch.object(docker_verify, "seal_worktree_snapshot") as seal_mock,
                ):
                    res = docker_verify.run_isolated_docker_verification(wt, commands, [])

        self.assertFalse(res.ok)
        self.assertEqual(res.reason_code, "isolated_verify_unavailable")
        self.assertEqual(res.passed_count, 0)
        self.assertEqual(res.total_count, 2)
        self.assertEqual(probed_images, ["python:3.12-slim", "node:22-slim"])
        self.assertIsNotNone(res.failure)
        self.assertEqual(res.failure["checkName"], "isolated-docker-preflight")
        self.assertIn("node:22-slim", res.failure["outputPreview"])
        run_mock.assert_not_called()
        seal_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
