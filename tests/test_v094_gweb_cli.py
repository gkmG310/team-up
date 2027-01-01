"""Offline unit tests for scripts/gweb_cli.py (v0.9.4 universal geminiweb CLI)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

REPO = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import gweb_cli  # noqa: E402


def _capture_main(argv: list[str], *, stdin_text: str | None = None) -> tuple[int, str, str]:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    if stdin_text is not None:
        fake_stdin = io.StringIO(stdin_text)
        fake_stdin.isatty = lambda: False  # type: ignore[method-assign]
        stdin_ctx = patch.object(sys, "stdin", fake_stdin)
    else:
        fake_stdin = io.StringIO("")
        fake_stdin.isatty = lambda: True  # type: ignore[method-assign]
        stdin_ctx = patch.object(sys, "stdin", fake_stdin)

    with patch.object(sys, "stdout", stdout_buf), patch.object(sys, "stderr", stderr_buf), stdin_ctx:
        rc = gweb_cli.main(argv)
    return rc, stdout_buf.getvalue(), stderr_buf.getvalue()


class GwebStatusTests(unittest.TestCase):
    def test_status_healthy_human_and_json(self) -> None:
        daemon_resp = {
            "ok": True,
            "servicesOk": True,
            "deploymentId": "dep-123",
            "approvalPolicy": "auto",
            "controlRole": "codex",
            "cli": {"geminiweb": {"ready": True, "mode": "remote_mcp"}},
        }
        gw_resp = {
            "ok": True,
            "url": "http://127.0.0.1:8767/healthz",
            "status": 200,
            "payload": {"ok": True},
        }
        with (
            patch.object(gweb_cli, "run_teamup_cli", return_value=daemon_resp) as m_cli,
            patch.object(gweb_cli, "probe_gateway_health", return_value=gw_resp) as m_gw,
        ):
            rc, out, err = _capture_main(["status"])
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertIn("Team Up Daemon: OK", out)
            self.assertIn("Remote Gateway: OK", out)
            self.assertIn("remote_mcp", out)
            m_cli.assert_called_once_with(["status"], timeout=30.0)
            m_gw.assert_called_once_with(gweb_cli.DEFAULT_GATEWAY_URL, timeout=2.0)

        with (
            patch.object(gweb_cli, "run_teamup_cli", return_value=daemon_resp),
            patch.object(gweb_cli, "probe_gateway_health", return_value=gw_resp),
        ):
            rc, out, err = _capture_main(["status", "--json", "--gateway-url", "http://127.0.0.1:9999"])
            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            data = json.loads(out)
            self.assertTrue(data["ok"])
            self.assertTrue(data["daemonOk"])
            self.assertTrue(data["gatewayOk"])
            self.assertEqual(data["geminiweb"], {"ready": True, "mode": "remote_mcp"})

    def test_status_gateway_offline(self) -> None:
        daemon_resp = {
            "ok": True,
            "servicesOk": True,
            "cli": {"geminiweb": {"ready": True}},
        }
        gw_resp = {
            "ok": False,
            "url": "http://127.0.0.1:8767/healthz",
            "code": "gateway_unreachable",
            "error": "connection refused",
        }
        with (
            patch.object(gweb_cli, "run_teamup_cli", return_value=daemon_resp),
            patch.object(gweb_cli, "probe_gateway_health", return_value=gw_resp),
        ):
            rc, out, err = _capture_main(["status", "--json"])
            self.assertEqual(rc, 1)
            self.assertEqual(err, "")
            data = json.loads(out)
            self.assertFalse(data["ok"])
            self.assertTrue(data["daemonOk"])
            self.assertFalse(data["gatewayOk"])
            self.assertEqual(data["gateway"]["code"], "gateway_unreachable")


class GwebAskTests(unittest.TestCase):
    def test_ask_stdin_inbox_and_conclusion_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "inbox"
            captured_specs: list[dict] = []
            spec_paths_seen: list[Path] = []

            def fake_cli(args: list[str], *, timeout: float = 120.0) -> dict:
                if args[:2] == ["projects", "list"]:
                    return {"ok": True, "projects": []}
                if args[:2] == ["projects", "create"]:
                    return {"ok": True, "project": {"project_id": "proj-inbox-1"}}
                if args[0] == "dispatch":
                    spec_idx = args.index("--spec-file") + 1
                    sp = Path(args[spec_idx])
                    spec_paths_seen.append(sp)
                    captured_specs.append(json.loads(sp.read_text(encoding="utf-8")))
                    return {"ok": True, "taskRef": "TASK-11112222"}
                if args[0] == "wait":
                    return {"ok": True, "event": "collect_ready", "taskRef": "TASK-11112222"}
                if args[:2] == ["task", "status"]:
                    return {
                        "ok": True,
                        "conclusions": [],
                        "task": {
                            "cards": [
                                {"delivery": {"deliverySummary": "Fallback delivery summary text"}}
                            ]
                        },
                    }
                if args[:2] == ["task", "accept"]:
                    return {"ok": True}
                raise AssertionError(f"Unexpected teamup_cli call: {args}")

            with (
                patch.dict(os.environ, {"GWEB_INBOX_DIR": str(inbox)}),
                patch.object(gweb_cli, "run_teamup_cli", side_effect=fake_cli) as m_cli,
            ):
                rc, out, err = _capture_main(["ask"], stdin_text="Explain quantum annealing briefly")

            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertEqual(out.strip(), "Fallback delivery summary text")
            self.assertTrue((inbox / ".git").is_dir())
            self.assertEqual(len(captured_specs), 1)
            self.assertEqual(captured_specs[0]["artifactType"], "consult")
            self.assertEqual(captured_specs[0]["cards"][0]["eligibleRoles"], ["geminiweb"])
            self.assertFalse(spec_paths_seen[0].exists(), "Temp spec file must be deleted in finally")
            calls = [c.args[0] for c in m_cli.call_args_list]
            self.assertIn(["task", "accept", "--task", "TASK-11112222"], calls)

    def test_ask_prompt_file_multi_files_staging_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            in_repo = repo / "src" / "a.py"
            in_repo.parent.mkdir(parents=True)
            in_repo.write_text("print('in repo')\n", encoding="utf-8")

            ext_file = root / "external_notes.md"
            ext_file.write_text("# External Notes\nhello\n", encoding="utf-8")

            prompt_file = root / "prompt.txt"
            prompt_file.write_text("Summarize these files", encoding="utf-8")

            staged_exists_during_dispatch: list[bool] = []
            staged_job_dirs: list[Path] = []
            captured_spec: dict = {}

            def fake_cli(args: list[str], *, timeout: float = 120.0) -> dict:
                if args[:2] == ["projects", "list"]:
                    return {"ok": True, "projects": [{"project_id": "proj-repo-1", "workspace_path": str(repo)}]}
                if args[0] == "dispatch":
                    sp = Path(args[args.index("--spec-file") + 1])
                    captured_spec.update(json.loads(sp.read_text(encoding="utf-8")))
                    jobs_root = repo / gweb_cli.GWEB_JOBS_DIRNAME
                    if jobs_root.is_dir():
                        for child in jobs_root.iterdir():
                            staged_job_dirs.append(child)
                            staged_exists_during_dispatch.append(any(child.iterdir()))
                    return {"ok": True, "taskRef": "TASK-AAAABBBB"}
                if args[0] == "wait":
                    return {"ok": True, "event": "collect_ready", "taskRef": "TASK-AAAABBBB"}
                if args[:2] == ["task", "status"]:
                    return {"ok": True, "conclusions": [{"conclusion": "Primary conclusion body"}]}
                if args[:2] == ["task", "accept"]:
                    return {"ok": True}
                raise AssertionError(f"Unexpected args: {args}")

            with patch.object(gweb_cli, "run_teamup_cli", side_effect=fake_cli):
                rc, out, err = _capture_main([
                    "ask",
                    "--repo", str(repo),
                    "--prompt-file", str(prompt_file),
                    "--file", str(in_repo),
                    "--file", str(ext_file),
                    "--json",
                ])

            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            data = json.loads(out)
            self.assertTrue(data["ok"])
            self.assertEqual(data["taskRef"], "TASK-AAAABBBB")
            self.assertEqual(data["projectId"], "proj-repo-1")
            self.assertEqual(data["conclusion"], "Primary conclusion body")
            self.assertTrue(data["accepted"])
            self.assertIn("src/a.py", data["files"])
            self.assertTrue(any(f.startswith(".gweb-jobs/") and f.endswith("external_notes.md") for f in data["files"]))
            self.assertEqual(staged_exists_during_dispatch, [True])
            self.assertEqual(len(staged_job_dirs), 1)
            self.assertFalse(staged_job_dirs[0].exists(), ".gweb-jobs/<job_id> must be cleaned up in finally")
            self.assertIn("src/a.py", captured_spec["goal"])

    def test_ask_rejects_symlink_and_oversized_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            target = root / "real.txt"
            target.write_text("hello", encoding="utf-8")

            big_file = root / "big.txt"
            big_file.write_bytes(b"a" * (gweb_cli.MAX_FILE_BYTES + 1))

            fake_lstat = MagicMock()
            fake_lstat.st_mode = stat.S_IFLNK | 0o777
            fake_lstat.st_file_attributes = 0

            with (
                patch.object(
                    gweb_cli,
                    "run_teamup_cli",
                    return_value={"ok": True, "projects": [{"project_id": "proj-1", "workspace_path": str(repo)}]},
                ),
                patch.object(Path, "lstat", return_value=fake_lstat),
            ):
                rc, out, err = _capture_main(["ask", "check", "--repo", str(repo), "--file", str(target), "--json"])
            self.assertNotEqual(rc, 0)
            self.assertEqual(json.loads(out)["code"], "symlink_not_allowed")

            with patch.object(
                gweb_cli,
                "run_teamup_cli",
                return_value={"ok": True, "projects": [{"project_id": "proj-1", "workspace_path": str(repo)}]},
            ):
                rc, out, err = _capture_main(["ask", "check", "--repo", str(repo), "--file", str(big_file), "--json"])
            self.assertNotEqual(rc, 0)
            self.assertEqual(json.loads(out)["code"], "file_too_large")

    def test_ask_no_wait_and_keep_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            calls: list[list[str]] = []

            def fake_cli(args: list[str], *, timeout: float = 120.0) -> dict:
                calls.append(args)
                if args[:2] == ["projects", "list"]:
                    return {"ok": True, "projects": [{"project_id": "proj-nw", "workspace_path": str(repo)}]}
                if args[0] == "dispatch":
                    return {"ok": True, "taskRef": "TASK-99990000"}
                raise AssertionError(f"Should not call {args} when --no-wait is set")

            with patch.object(gweb_cli, "run_teamup_cli", side_effect=fake_cli):
                rc, out, err = _capture_main(["ask", "quick question", "--repo", str(repo), "--no-wait"])

            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertEqual(out.strip(), "TASK-99990000")
            self.assertEqual([c[0] for c in calls], ["projects", "dispatch"])


class GwebReviewTests(unittest.TestCase):
    def test_review_creates_project_and_reuses_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "myrepo"
            repo.mkdir()
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "b.py").write_text("y = 2\n", encoding="utf-8")

            captured_specs: list[dict] = []
            created_count = 0

            def fake_cli_create(args: list[str], *, timeout: float = 120.0) -> dict:
                nonlocal created_count
                if args[:2] == ["projects", "list"]:
                    return {"ok": True, "projects": []}
                if args[:2] == ["projects", "create"]:
                    created_count += 1
                    return {"ok": True, "project": {"project_id": "proj-new-review"}}
                if args[0] == "dispatch":
                    sp = Path(args[args.index("--spec-file") + 1])
                    captured_specs.append(json.loads(sp.read_text(encoding="utf-8")))
                    return {"ok": True, "taskRef": "TASK-REV00001"}
                if args[0] == "wait":
                    return {"ok": True, "event": "collect_ready", "taskRef": "TASK-REV00001"}
                if args[:2] == ["task", "status"]:
                    return {"ok": True, "conclusions": [{"conclusion": "FINAL VERDICT: GO\nNo blockers."}]}
                if args[:2] == ["task", "accept"]:
                    return {"ok": True}
                raise AssertionError(f"Unexpected args: {args}")

            with patch.object(gweb_cli, "run_teamup_cli", side_effect=fake_cli_create):
                rc, out, err = _capture_main([
                    "review", "--repo", str(repo), "--files", "a.py,b.py", "Focus on security",
                ])

            self.assertEqual(rc, 0)
            self.assertEqual(err, "")
            self.assertEqual(created_count, 1)
            self.assertIn("FINAL VERDICT: GO", out)
            spec = captured_specs[0]
            self.assertEqual(spec["artifactType"], "consult")
            self.assertEqual(spec["cards"][0]["eligibleRoles"], ["geminiweb"])
            self.assertIn("FINAL VERDICT: GO", spec["goal"])
            self.assertIn("a.py", spec["goal"])
            self.assertIn("b.py", spec["goal"])
            self.assertIn("Focus on security", spec["goal"])

            # Second run: reuse existing project (projects create must NOT be called)
            def fake_cli_reuse(args: list[str], *, timeout: float = 120.0) -> dict:
                if args[:2] == ["projects", "list"]:
                    return {"ok": True, "projects": [{"project_id": "proj-existing", "workspace_path": str(repo)}]}
                if args[:2] == ["projects", "create"]:
                    raise AssertionError("Should reuse existing project")
                if args[0] == "dispatch":
                    return {"ok": True, "taskRef": "TASK-REV00002"}
                if args[0] == "wait":
                    return {"ok": True, "event": "collect_ready", "taskRef": "TASK-REV00002"}
                if args[:2] == ["task", "status"]:
                    return {"ok": True, "conclusions": [{"conclusion": "FINAL VERDICT: NO-GO\nBLOCKER a.py:1"}]}
                if args[:2] == ["task", "accept"]:
                    return {"ok": True}
                raise AssertionError(f"Unexpected args: {args}")

            with patch.object(gweb_cli, "run_teamup_cli", side_effect=fake_cli_reuse):
                rc, out, err = _capture_main(["review", "--repo", str(repo), "--files", "a.py", "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(out)
            self.assertEqual(data["projectId"], "proj-existing")
            self.assertIn("FINAL VERDICT: NO-GO", data["conclusion"])


class GwebErrorAndSubprocessTests(unittest.TestCase):
    def test_error_propagation_on_wait_timeout_and_dispatch_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()

            def fake_dispatch_fail(args: list[str], *, timeout: float = 120.0) -> dict:
                if args[:2] == ["projects", "list"]:
                    return {"ok": True, "projects": [{"project_id": "proj-err", "workspace_path": str(repo)}]}
                if args[0] == "dispatch":
                    return {"ok": False, "code": "max_active_tasks_reached", "error": "too many active tasks"}
                raise AssertionError(f"Unexpected args: {args}")

            with patch.object(gweb_cli, "run_teamup_cli", side_effect=fake_dispatch_fail):
                rc, out, err = _capture_main(["ask", "hi", "--repo", str(repo)])
            self.assertNotEqual(rc, 0)
            self.assertEqual(out, "")
            self.assertIn("max_active_tasks_reached", err)

            def fake_wait_timeout(args: list[str], *, timeout: float = 120.0) -> dict:
                if args[:2] == ["projects", "list"]:
                    return {"ok": True, "projects": [{"project_id": "proj-err", "workspace_path": str(repo)}]}
                if args[0] == "dispatch":
                    return {"ok": True, "taskRef": "TASK-TIMEOUT1"}
                if args[0] == "wait":
                    return {"ok": False, "event": "timeout", "code": "wait_timeout", "error": "timed out"}
                raise AssertionError(f"Unexpected args: {args}")

            with patch.object(gweb_cli, "run_teamup_cli", side_effect=fake_wait_timeout):
                rc, out, err = _capture_main(["ask", "hi", "--repo", str(repo), "--json"])
            self.assertNotEqual(rc, 0)
            self.assertEqual(err, "")
            data = json.loads(out)
            self.assertFalse(data["ok"])
            self.assertEqual(data["code"], "wait_timeout")
            self.assertEqual(data["taskRef"], "TASK-TIMEOUT1")

    def test_windows_subprocess_uses_create_no_window(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            args=["python"], returncode=0, stdout='{"ok": true}\n', stderr=""
        )
        with (
            patch.object(gweb_cli.os, "name", "nt"),
            patch.object(gweb_cli.subprocess, "run", return_value=fake_proc) as m_run,
        ):
            res = gweb_cli.run_teamup_cli(["status"], timeout=10.0)
        self.assertTrue(res["ok"])
        expected_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        self.assertEqual(m_run.call_args.kwargs.get("creationflags"), expected_flag)
        self.assertEqual(m_run.call_args.kwargs.get("timeout"), 10.0)


if __name__ == "__main__":
    unittest.main()
