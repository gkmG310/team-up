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

    def test_claim_probes_per_card_required_images_and_skips_unavailable_node_card(self) -> None:
        from teamupd.runtime import LocalWorktreeRuntime
        from test_v083_remote_policy_routing import RemotePolicyRoutingTests

        # Pure Node card with only node:22-slim -> probes node:22-slim only, claimed=True.
        t1 = RemotePolicyRoutingTests()
        t1.setUp()
        try:
            verify_js = [{"name": "js", "argv": ["node", "--check", "src/target.js"]}]
            t1._create_run(
                eligible_roles=["geminiweb"],
                cards=[{
                    "cardId": "card-1",
                    "title": "node card",
                    "summary": "js",
                    "paths": ["src/target.js"],
                    "verifyCommands": verify_js,
                    "eligibleRoles": ["geminiweb"],
                }],
            )
            t1.runtime.is_isolated_verify_ready = LocalWorktreeRuntime().is_isolated_verify_ready
            calls: list[str] = []
            in_tx = {"active": False}
            orig_tx = t1.store._tx

            from contextlib import contextmanager

            @contextmanager
            def _tracked_tx():
                in_tx["active"] = True
                try:
                    with orig_tx() as val:
                        yield val
                finally:
                    in_tx["active"] = False

            t1.store._tx = _tracked_tx

            def _probe_node_only(image=None, **kw):
                self.assertFalse(in_tx["active"], msg="Docker probe must not run inside store._tx()")
                img = image or docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE
                calls.append(img)
                return {"ok": img == "node:22-slim", "reason": "" if img == "node:22-slim" else "missing", "image": img}

            with mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=_probe_node_only):
                res = t1.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
            self.assertTrue(res.get("claimed"))
            self.assertEqual(calls, ["node:22-slim"])
        finally:
            t1.doCleanups()

        # Pure Node card + healthy Python card in queue when only python:3.12-slim exists ->
        # skips Node card (0 attempts burned) and claims the healthy Python card!
        t2 = RemotePolicyRoutingTests()
        t2.setUp()
        try:
            r_node = t2._create_run(
                eligible_roles=["geminiweb"],
                cards=[{
                    "cardId": "card-1",
                    "title": "node card",
                    "summary": "js",
                    "paths": ["src/target.js"],
                    "verifyCommands": [{"name": "js", "argv": ["node", "--check", "src/target.js"]}],
                    "eligibleRoles": ["geminiweb"],
                }],
            )
            r_py = t2._create_run(
                eligible_roles=["geminiweb"],
                cards=[{
                    "cardId": "card-1",
                    "title": "py card",
                    "summary": "py",
                    "paths": ["src/ok.py"],
                    "verifyCommands": [{"name": "py", "argv": ["python", "-B", "-m", "py_compile", "src/ok.py"]}],
                    "eligibleRoles": ["geminiweb"],
                }],
            )
            t2.runtime.is_isolated_verify_ready = LocalWorktreeRuntime().is_isolated_verify_ready

            def _probe_py_only(image=None, **kw):
                img = image or docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE
                return {"ok": img == "python:3.12-slim", "reason": "" if img == "python:3.12-slim" else "missing", "image": img}

            with mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=_probe_py_only):
                res = t2.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
            self.assertTrue(res.get("claimed"))
            self.assertEqual(res["card"]["taskRef"], r_py["taskRef"])
            node_row = t2._read_task_row(r_node["runId"], "card-1")
            self.assertEqual(node_row["status"], "queued")
            self.assertEqual(int(node_row["attempt"]), 0)
        finally:
            t2.doCleanups()

    def test_p2_3_call_isolated_verify_checker_signature_and_no_typeerror_fallback(self) -> None:
        # Legacy 0-arg callable succeeds without passing commands.
        legacy_calls: list[int] = []

        def legacy_checker() -> tuple[bool, str]:
            legacy_calls.append(1)
            return True, ""

        self.assertEqual(
            docker_verify.call_isolated_verify_checker(legacy_checker, [{"argv": ["python", "-V"]}]),
            (True, ""),
        )
        self.assertEqual(len(legacy_calls), 1)

        # Commands-accepting callable that raises internal TypeError MUST fail closed
        # and MUST NOT be retried with 0 arguments.
        modern_calls: list[object] = []

        def broken_modern_checker(commands=None) -> tuple[bool, str]:
            modern_calls.append(commands)
            raise TypeError("internal type bug")

        ok, reason = docker_verify.call_isolated_verify_checker(
            broken_modern_checker, [{"argv": ["node", "--check", "a.js"]}],
        )
        self.assertFalse(ok)
        self.assertEqual(reason, "isolated_probe_error: TypeError")
        self.assertEqual(len(modern_calls), 1)

        # Var-positional callable raising TypeError also fails closed without retry.
        var_calls: list[tuple[object, ...]] = []

        def broken_varargs(*args) -> tuple[bool, str]:
            var_calls.append(args)
            raise TypeError("varargs bug")

        ok_v, reason_v = docker_verify.call_isolated_verify_checker(broken_varargs, [{"argv": ["python", "-V"]}])
        self.assertFalse(ok_v)
        self.assertEqual(reason_v, "isolated_probe_error: TypeError")
        self.assertEqual(len(var_calls), 1)

        # None checker falls back to probe_docker_verify_for_commands.
        with mock.patch.object(
            docker_verify,
            "probe_docker_verify_for_commands",
            return_value={"ok": False, "reason": "docker_cli_not_found"},
        ) as probe_mock:
            self.assertEqual(
                docker_verify.call_isolated_verify_checker(None, [{"argv": ["python", "-V"]}]),
                (False, "docker_cli_not_found"),
            )
            probe_mock.assert_called_once()

    def test_p2_2_dag_blocked_js_card_not_probed_when_py_card_ready(self) -> None:
        from teamupd.runtime import LocalWorktreeRuntime
        from test_v083_remote_policy_routing import RemotePolicyRoutingTests

        t = RemotePolicyRoutingTests()
        t.setUp()
        try:
            run = t._create_run(
                eligible_roles=["geminiweb"],
                cards=[
                    {
                        "cardId": "card-py",
                        "title": "ready py",
                        "summary": "py",
                        "paths": ["src/ok.py"],
                        "verifyCommands": [{"name": "py", "argv": ["python", "-B", "-m", "py_compile", "src/ok.py"]}],
                        "eligibleRoles": ["geminiweb"],
                    },
                    {
                        "cardId": "card-js",
                        "title": "blocked js",
                        "summary": "js",
                        "paths": ["src/target.py"],
                        "dependsOn": ["card-py"],
                        "verifyCommands": [{"name": "js", "argv": ["node", "--check", "src/target.js"]}],
                        "eligibleRoles": ["geminiweb"],
                    },
                ],
            )
            # list_claimable_ready_candidates must only surface card-py (not DAG-blocked card-js)
            ready = t.store.list_claimable_ready_candidates(available_roles={"geminiweb"})
            self.assertEqual([c["cardId"] for c in ready], ["card-py"])
            self.assertEqual(ready[0]["isolatedRoles"], ["geminiweb"])
            self.assertEqual(ready[0]["nonIsolatedRoles"], [])

            t.runtime.is_isolated_verify_ready = LocalWorktreeRuntime().is_isolated_verify_ready
            probed_images: list[str] = []

            def _probe(image=None, **kw):
                img = image or docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE
                probed_images.append(img)
                return {"ok": img == "python:3.12-slim", "reason": "" if img == "python:3.12-slim" else "missing", "image": img}

            with mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=_probe):
                res = t.mgr.wait_for_card(role="geminiweb", timeout_sec=0, auto_claim=True)
            self.assertTrue(res.get("claimed"))
            self.assertEqual(res["card"]["cardId"], "card-py")
            self.assertEqual(probed_images, ["python:3.12-slim"])
            js_row = t._read_task_row(run["runId"], "card-js")
            self.assertEqual(js_row["status"], "queued")
            self.assertEqual(int(js_row["attempt"]), 0)
        finally:
            t.doCleanups()

    def test_p1_2_kimiwork_inherited_isolated_admission_and_recovery(self) -> None:
        from teamupd.runtime import LocalWorktreeRuntime
        from test_v083_remote_policy_routing import RemotePolicyRoutingTests

        t = RemotePolicyRoutingTests()
        t.setUp()
        try:
            # Run 1: upstream card-1 passed by geminiweb -> downstream card-2 inherits isolation for kimiwork.
            r_inh = t._create_run(
                eligible_roles=["geminiweb", "kimiwork"],
                cards=[
                    {
                        "cardId": "card-1",
                        "title": "remote upstream",
                        "summary": "upstream",
                        "paths": ["src/ok.py"],
                        "verifyCommands": [{"name": "py", "argv": ["python", "-B", "-m", "py_compile", "src/ok.py"]}],
                        "eligibleRoles": ["geminiweb"],
                    },
                    {
                        "cardId": "card-2",
                        "title": "downstream kimiwork",
                        "summary": "downstream",
                        "paths": ["src/target.py"],
                        "dependsOn": ["card-1"],
                        "verifyCommands": [{"name": "js", "argv": ["node", "--check", "src/target.js"]}],
                        "eligibleRoles": ["kimiwork"],
                    },
                ],
            )
            # Simulate card-1 passed by geminiweb without calling git binary.
            up_job = t.store.claim_next_dispatch(available_roles={"geminiweb"})
            self.assertIsNotNone(up_job)
            t.store.finish_dispatch(up_job["dispatchId"], passed=True, commit_sha="b" * 40, summary="ok")

            # Verify _queued_cards and _queued_cards_fallback both mark isolatedVerifyRequired=True for kimiwork.
            queued_sql = t.mgr._queued_cards("kimiwork")
            self.assertEqual(len(queued_sql), 1)
            self.assertTrue(queued_sql[0]["isolatedVerifyRequired"])
            queued_fb = t.mgr._queued_cards_fallback("kimiwork")
            self.assertEqual(len(queued_fb), 1)
            self.assertTrue(queued_fb[0]["isolatedVerifyRequired"])

            t.runtime.is_isolated_verify_ready = LocalWorktreeRuntime().is_isolated_verify_ready

            # Docker down for node:22-slim -> kimiwork wait_for_card times out cleanly without burning attempt.
            def _probe_down(image=None, **kw):
                img = image or docker_verify.DEFAULT_DOCKER_VERIFY_IMAGE
                return {"ok": False, "reason": f"docker_image_missing: {img}", "image": img}

            with mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=_probe_down):
                res_wait = t.mgr.wait_for_card(role="kimiwork", timeout_sec=0, auto_claim=True)
            self.assertFalse(res_wait.get("claimed"))
            self.assertTrue(res_wait.get("timeout"))
            c2_row = t._read_task_row(r_inh["runId"], "card-2")
            self.assertEqual(c2_row["status"], "queued")
            self.assertEqual(int(c2_row["attempt"]), 0)

            # Add a non-isolated kimiwork run -> kimiwork skips inherited card-2 and claims non-isolated card!
            r_plain = t._create_run(
                eligible_roles=["kimiwork"],
                cards=[{
                    "cardId": "card-plain",
                    "title": "plain kimiwork",
                    "summary": "plain",
                    "paths": ["src/plain.py"],
                    "verifyCommands": [{"name": "py", "argv": ["python", "-B", "-m", "py_compile", "src/ok.py"]}],
                    "eligibleRoles": ["kimiwork"],
                }],
            )
            with mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=_probe_down):
                res_plain = t.mgr.wait_for_card(role="kimiwork", timeout_sec=0, auto_claim=True)
            self.assertTrue(res_plain.get("claimed"))
            self.assertEqual(res_plain["card"]["taskRef"], r_plain["taskRef"])
            c2_row = t._read_task_row(r_inh["runId"], "card-2")
            self.assertEqual(c2_row["status"], "queued")
            self.assertEqual(int(c2_row["attempt"]), 0)
        finally:
            t.doCleanups()

    def test_p1_2_codex_scheduler_admission_and_execute_job_drift_requeue_recovery(self) -> None:
        import threading
        from teamupd.scheduler import DispatchScheduler
        from teamupd.workers import HostCliInfo, WorkerRunOutcome
        from test_v083_remote_policy_routing import RemotePolicyRoutingTests

        t = RemotePolicyRoutingTests()
        t.setUp()
        try:
            r_inh = t._create_run(
                eligible_roles=["geminiweb", "codex"],
                cards=[
                    {
                        "cardId": "card-1",
                        "title": "remote upstream",
                        "summary": "upstream",
                        "paths": ["src/ok.py"],
                        "verifyCommands": [{"name": "py", "argv": ["python", "-B", "-m", "py_compile", "src/ok.py"]}],
                        "eligibleRoles": ["geminiweb"],
                    },
                    {
                        "cardId": "card-2",
                        "title": "downstream codex",
                        "summary": "downstream",
                        "paths": ["src/target.py"],
                        "dependsOn": ["card-1"],
                        "verifyCommands": [{"name": "js", "argv": ["node", "--check", "src/target.js"]}],
                        "eligibleRoles": ["codex"],
                    },
                ],
            )
            up_job = t.store.claim_next_dispatch(available_roles={"geminiweb"})
            self.assertIsNotNone(up_job)
            t.store.finish_dispatch(up_job["dispatchId"], passed=True, commit_sha="c" * 40, summary="ok")

            docker_ready = {"ok": False}
            worker_calls: list[str] = []
            prepare_calls: list[str] = []

            def _iso_check(commands=None):
                if docker_ready["ok"]:
                    return True, ""
                return False, "docker_image_missing: node:22-slim"

            orig_prepare = t.runtime.prepare_worktree

            def _tracked_prepare(*args, **kwargs):
                prepare_calls.append("prepare")
                return orig_prepare(*args, **kwargs)

            t.runtime.is_isolated_verify_ready = _iso_check
            t.runtime.prepare_worktree = _tracked_prepare

            def _fake_worker(cli, **kwargs):
                worker_calls.append(cli.role)
                return WorkerRunOutcome(completed=False, reason_code="headless_cli_failed", summary="stub")

            codex_cli = HostCliInfo(role="codex", configured=True, exe="codex", status="ready", version="1.0.0")
            sched = DispatchScheduler(
                store=t.store,
                runtime=t.runtime,
                data_root=t.root / "sched_data",
                clis={"codex": codex_cli},
                worker_runner=_fake_worker,
            )

            # 1) _dispatch_available skips inherited-isolated card-2 when Docker is unavailable (0 attempts burned).
            sched._dispatch_available()
            c2_row = t._read_task_row(r_inh["runId"], "card-2")
            self.assertEqual(c2_row["status"], "queued")
            self.assertEqual(int(c2_row["attempt"]), 0)
            self.assertEqual(prepare_calls, [])
            self.assertEqual(worker_calls, [])

            # 2) Direct _execute_job drift: card-2 was claimed while ready, then Docker went down before prepare_worktree.
            drifted_job = t.store.claim_next_dispatch(available_roles={"codex"})
            self.assertIsNotNone(drifted_job)
            self.assertTrue(drifted_job["isolatedVerifyRequired"])
            docker_ready["ok"] = False
            sched._execute_job(drifted_job, threading.Event(), codex_cli, None)

            # Must requeue cleanly without calling prepare_worktree, launching worker, or burning an attempt!
            self.assertEqual(prepare_calls, [])
            self.assertEqual(worker_calls, [])
            c2_after_drift = t._read_task_row(r_inh["runId"], "card-2")
            self.assertEqual(c2_after_drift["status"], "queued")
            self.assertEqual(int(c2_after_drift["attempt"]), 0)

            # 3) Recovery: Docker becomes ready -> _dispatch_available claims and runs card-2.
            docker_ready["ok"] = True
            sched._dispatch_available()
            with sched._lock:
                threads = list(sched._active_threads.values())
            for th in threads:
                th.join(timeout=5.0)
            self.assertEqual(len(prepare_calls), 1)
            self.assertEqual(worker_calls, ["codex"])
        finally:
            t.doCleanups()


if __name__ == "__main__":
    unittest.main()
