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

    def test_r5c_call_isolated_verify_checker_mock_side_effect_signature(self) -> None:
        class _DummyRuntime:
            def is_isolated_verify_ready(self, commands=None) -> tuple[bool, str]:
                return False, "unpatched"

        rt = _DummyRuntime()
        zero_calls: list[int] = []

        def zero_arg_fn() -> tuple[bool, str]:
            zero_calls.append(1)
            return True, ""

        with mock.patch.object(rt, "is_isolated_verify_ready", side_effect=zero_arg_fn) as m_zero:
            res_zero = docker_verify.call_isolated_verify_checker(
                rt.is_isolated_verify_ready,
                [{"argv": ["python", "-V"]}],
            )
        self.assertEqual(res_zero, (True, ""))
        self.assertEqual(len(zero_calls), 1)
        m_zero.assert_called_once_with()

        seen_cmds: list[object] = []

        def cmds_fn(commands=None) -> tuple[bool, str]:
            seen_cmds.append(commands)
            return True, "ok"

        sample_cmds = [{"argv": ["node", "--check", "a.js"]}]
        with mock.patch.object(rt, "is_isolated_verify_ready", side_effect=cmds_fn) as m_cmds:
            res_cmds = docker_verify.call_isolated_verify_checker(
                rt.is_isolated_verify_ready,
                sample_cmds,
            )
        self.assertEqual(res_cmds, (True, "ok"))
        self.assertEqual(seen_cmds, [sample_cmds])
        m_cmds.assert_called_once_with(sample_cmds)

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

            # 3) Recovery: once requeue cooldown elapses and Docker is ready -> _dispatch_available claims and runs card-2.
            with sched._lock:
                sched._iso_requeue_cooldown.clear()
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

    def test_r5b_call_isolated_verify_checker_kwonly_partial_kwargs_and_uninspectable(self) -> None:
        import functools

        sample_cmds = [{"argv": ["node", "--check", "a.js"]}]

        # Keyword-only `commands` parameter receives commands as keyword argument.
        kw_seen: list[object] = []

        def kwonly_checker(*, commands=None) -> tuple[bool, str]:
            kw_seen.append(commands)
            return True, ""

        self.assertEqual(docker_verify.call_isolated_verify_checker(kwonly_checker, sample_cmds), (True, ""))
        self.assertEqual(kw_seen, [sample_cmds])

        # Internal TypeError inside kwonly checker must fail closed without retrying 0-arg.
        kw_err_calls: list[object] = []

        def broken_kwonly(*, commands=None) -> tuple[bool, str]:
            kw_err_calls.append(commands)
            raise TypeError("kwonly internal bug")

        self.assertEqual(
            docker_verify.call_isolated_verify_checker(broken_kwonly, sample_cmds),
            (False, "isolated_probe_error: TypeError"),
        )
        self.assertEqual(len(kw_err_calls), 1)

        # functools.partial binding first positional arg, leaving keyword-only `commands`.
        partial_seen: list[tuple[str, object]] = []

        def _base_kw(tag: str, *, commands=None) -> tuple[bool, str]:
            partial_seen.append((tag, commands))
            return True, ""

        p_kw = functools.partial(_base_kw, "p1")
        self.assertEqual(docker_verify.call_isolated_verify_checker(p_kw, sample_cmds), (True, ""))
        self.assertEqual(partial_seen, [("p1", sample_cmds)])

        # **kwargs checker receives commands=commands.
        kwargs_seen: list[dict[str, object]] = []

        def kwargs_checker(**kwargs: object) -> tuple[bool, str]:
            kwargs_seen.append(dict(kwargs))
            return True, ""

        self.assertEqual(docker_verify.call_isolated_verify_checker(kwargs_checker, sample_cmds), (True, ""))
        self.assertEqual(kwargs_seen, [{"commands": sample_cmds}])

        # Uninspectable checker fails closed without dropping commands or calling checker().
        called = {"n": 0}

        def uninspectable() -> tuple[bool, str]:
            called["n"] += 1
            return True, ""

        with mock.patch.object(docker_verify.inspect, "signature", side_effect=ValueError("no signature")):
            ok_u, reason_u = docker_verify.call_isolated_verify_checker(uninspectable, sample_cmds)
        self.assertFalse(ok_u)
        self.assertEqual(reason_u, "isolated_probe_error: uninspectable_checker")
        self.assertEqual(called["n"], 0)

    def test_r5b_busy_role_starvation_in_list_claimable_and_scheduler(self) -> None:
        from teamupd.scheduler import DispatchScheduler
        from teamupd.workers import HostCliInfo, WorkerRunOutcome
        from test_v083_remote_policy_routing import RemotePolicyRoutingTests

        t = RemotePolicyRoutingTests()
        t.setUp()
        try:
            # Make codex busy with an active dispatch on a separate run.
            t._create_run(
                eligible_roles=["codex"],
                cards=[{
                    "cardId": "card-busy",
                    "title": "busy codex",
                    "summary": "busy",
                    "paths": ["src/busy.py"],
                    "eligibleRoles": ["codex"],
                }],
            )
            busy_job = t.store.claim_next_dispatch(available_roles={"codex"})
            self.assertIsNotNone(busy_job)

            # Queue a codex-only non-isolated card FIRST, followed by an inherited-isolated claude card.
            r_codex_q = t._create_run(
                eligible_roles=["codex"],
                cards=[{
                    "cardId": "card-codex-q",
                    "title": "queued codex",
                    "summary": "queued",
                    "paths": ["src/codex_q.py"],
                    "eligibleRoles": ["codex"],
                }],
            )
            r_claude_iso = t._create_run(
                eligible_roles=["geminiweb", "claude"],
                cards=[
                    {
                        "cardId": "card-up",
                        "title": "remote up",
                        "summary": "up",
                        "paths": ["src/ok.py"],
                        "eligibleRoles": ["geminiweb"],
                    },
                    {
                        "cardId": "card-claude-iso",
                        "title": "inherited claude",
                        "summary": "down",
                        "paths": ["src/target.py"],
                        "dependsOn": ["card-up"],
                        "verifyCommands": [{"name": "js", "argv": ["node", "--check", "src/target.js"]}],
                        "eligibleRoles": ["claude"],
                    },
                ],
            )
            up_job = t.store.claim_next_dispatch(available_roles={"geminiweb"})
            self.assertIsNotNone(up_job)
            t.store.finish_dispatch(up_job["dispatchId"], passed=True, commit_sha="d" * 40, summary="ok")

            # list_claimable_ready_candidates with per_role_concurrency=1 must skip busy codex card
            # and expose claude's inherited-isolated card so scheduler probes its image.
            cands = t.store.list_claimable_ready_candidates(
                available_roles={"codex", "claude"},
                per_role_concurrency=1,
            )
            self.assertEqual([c["cardId"] for c in cands], ["card-claude-iso"])
            self.assertEqual(cands[0]["isolatedRoles"], ["claude"])
            self.assertEqual(cands[0]["nonIsolatedRoles"], [])

            # max_concurrency=1 (with 1 active codex dispatch) returns [] immediately.
            self.assertEqual(
                t.store.list_claimable_ready_candidates(
                    available_roles={"codex", "claude"},
                    per_role_concurrency=1,
                    max_concurrency=1,
                ),
                [],
            )
            # skip_card_keys skips the specified card.
            self.assertEqual(
                t.store.list_claimable_ready_candidates(
                    available_roles={"codex", "claude"},
                    per_role_concurrency=1,
                    skip_card_keys={(r_claude_iso["runId"], "card-claude-iso")},
                ),
                [],
            )

            # Scheduler _dispatch_available must probe and claim card-claude-iso without starving claude.
            probed: list[object] = []
            worker_roles: list[str] = []

            def _iso_ok(commands=None):
                probed.append(commands)
                return True, ""

            def _fake_worker(cli, **kwargs):
                worker_roles.append(cli.role)
                return WorkerRunOutcome(completed=False, reason_code="headless_cli_failed", summary="stub")

            t.runtime.is_isolated_verify_ready = _iso_ok
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, exe="codex", status="ready", version="1.0.0"),
                "claude": HostCliInfo(role="claude", configured=True, exe="claude", status="ready", version="1.0.0"),
            }
            sched = DispatchScheduler(
                store=t.store,
                runtime=t.runtime,
                data_root=t.root / "sched_busy",
                clis=clis,
                worker_runner=_fake_worker,
                per_role_concurrency=1,
                max_concurrency=4,
            )
            sched._dispatch_available()
            with sched._lock:
                threads = list(sched._active_threads.values())
            for th in threads:
                th.join(timeout=5.0)
            self.assertGreaterEqual(len(probed), 1)
            self.assertEqual(worker_roles, ["claude"])
            # Busy codex's queued card remains untouched.
            self.assertEqual(t._read_task_row(r_codex_q["runId"], "card-codex-q")["status"], "queued")
        finally:
            t.doCleanups()

    def test_r5b_failed_roles_multi_role_fallback_when_isolated_role_blocked(self) -> None:
        from test_v083_remote_policy_routing import RemotePolicyRoutingTests

        t = RemotePolicyRoutingTests()
        t.setUp()
        try:
            run = t._create_run(
                eligible_roles=["geminiweb", "kimiwork"],
                cards=[{
                    "cardId": "card-1",
                    "title": "multi-role card",
                    "summary": "work",
                    "paths": ["src/ok.py"],
                    "eligibleRoles": ["geminiweb", "kimiwork"],
                    "maxAttempts": 3,
                }],
            )
            # First attempt: kimiwork claims and fails -> failed_roles={'kimiwork'}, card re-queued.
            first = t.store.claim_next_dispatch(available_roles={"kimiwork"})
            self.assertIsNotNone(first)
            t.store.finish_dispatch(
                first["dispatchId"],
                passed=False,
                reason_code="verify_hook_failed",
                summary="failed once",
            )
            self.assertEqual(t._read_task_row(run["runId"], "card-1")["status"], "queued")

            # Both roles available, but Docker is unavailable (isolated_verify_filter returns False):
            # geminiweb is isolation-blocked and MUST NOT suppress fallback to previously failed kimiwork!
            second = t.store.claim_next_dispatch(
                available_roles={"geminiweb", "kimiwork"},
                isolated_verify_filter=lambda _run_row, _task_row: False,
            )
            self.assertIsNotNone(second)
            self.assertEqual(second["role"], "kimiwork")
            self.assertEqual(int(second["attempt"]), 2)
        finally:
            t.doCleanups()

    def test_r5b_flapping_docker_requeue_cooldown_and_recovery(self) -> None:
        import threading
        import time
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
                        "title": "remote up",
                        "summary": "up",
                        "paths": ["src/ok.py"],
                        "eligibleRoles": ["geminiweb"],
                    },
                    {
                        "cardId": "card-2",
                        "title": "downstream codex",
                        "summary": "down",
                        "paths": ["src/target.py"],
                        "dependsOn": ["card-1"],
                        "verifyCommands": [{"name": "js", "argv": ["node", "--check", "src/target.js"]}],
                        "eligibleRoles": ["codex"],
                    },
                ],
            )
            up_job = t.store.claim_next_dispatch(available_roles={"geminiweb"})
            self.assertIsNotNone(up_job)
            t.store.finish_dispatch(up_job["dispatchId"], passed=True, commit_sha="e" * 40, summary="ok")

            docker_ready = {"ok": False}
            worker_calls: list[str] = []
            probe_calls: list[int] = []

            def _iso_check(commands=None):
                probe_calls.append(1)
                return (True, "") if docker_ready["ok"] else (False, "docker_image_missing: node:22-slim")

            def _fake_worker(cli, **kwargs):
                worker_calls.append(cli.role)
                return WorkerRunOutcome(completed=False, reason_code="headless_cli_failed", summary="stub")

            t.runtime.is_isolated_verify_ready = _iso_check
            codex_cli = HostCliInfo(role="codex", configured=True, exe="codex", status="ready", version="1.0.0")
            sched = DispatchScheduler(
                store=t.store,
                runtime=t.runtime,
                data_root=t.root / "sched_cooldown",
                clis={"codex": codex_cli},
                worker_runner=_fake_worker,
            )

            # Simulate drift in _execute_job -> requeues and sets 5.0s cooldown for (run_id, card-2).
            drifted_job = t.store.claim_next_dispatch(available_roles={"codex"})
            self.assertIsNotNone(drifted_job)
            sched._execute_job(drifted_job, threading.Event(), codex_cli, None)
            card_key = (r_inh["runId"], "card-2")
            self.assertIn(card_key, sched._iso_requeue_cooldown)
            self.assertGreater(sched._iso_requeue_cooldown[card_key], time.monotonic())

            # Immediately flapping back to ok=True during active cooldown must NOT re-claim or tight-loop.
            docker_ready["ok"] = True
            probes_before = len(probe_calls)
            sched._dispatch_available()
            self.assertEqual(len(probe_calls), probes_before)
            self.assertEqual(worker_calls, [])
            self.assertEqual(t._read_task_row(r_inh["runId"], "card-2")["status"], "queued")

            # Once cooldown expires, _dispatch_available probes, clears cooldown, and runs card-2.
            with sched._lock:
                sched._iso_requeue_cooldown[card_key] = time.monotonic() - 1.0
            sched._dispatch_available()
            with sched._lock:
                threads = list(sched._active_threads.values())
            for th in threads:
                th.join(timeout=5.0)
            self.assertNotIn(card_key, sched._iso_requeue_cooldown)
            self.assertEqual(worker_calls, ["codex"])
        finally:
            t.doCleanups()

    def test_r5b_wait_for_card_ttl_cache_and_queued_cards_fail_closed(self) -> None:
        from teamupd import mcp_bridge
        from test_v083_remote_policy_routing import RemotePolicyRoutingTests

        t = RemotePolicyRoutingTests()
        t.setUp()
        try:
            # Part 1: _queued_cards fails closed (isolatedVerifyRequired=True) if inheritance check raises.
            t._create_run(
                eligible_roles=["kimiwork"],
                cards=[{
                    "cardId": "card-k",
                    "title": "kimi card",
                    "summary": "work",
                    "paths": ["src/ok.py"],
                    "eligibleRoles": ["kimiwork"],
                }],
            )
            with mock.patch.object(
                t.store,
                "_card_inherits_isolated_verify_conn",
                side_effect=RuntimeError("db read error"),
            ):
                queued = t.mgr._queued_cards("kimiwork")
            self.assertEqual(len(queued), 1)
            self.assertTrue(queued[0]["isolatedVerifyRequired"])

            # Part 2: wait_for_card hoists wait_probe_cache with a 2.0s monotonic TTL so rapid live ticks
            # do not trigger repeated blocking Docker probes, while expiry triggers a fresh probe.
            t._create_run(
                eligible_roles=["geminiweb"],
                cards=[{
                    "cardId": "card-node",
                    "title": "node card",
                    "summary": "js",
                    "paths": ["src/target.py"],
                    "verifyCommands": [{"name": "js", "argv": ["node", "--check", "src/target.js"]}],
                    "eligibleRoles": ["geminiweb"],
                }],
            )
            probe_calls: list[float] = []
            clock = {"now": 100.0}

            def _fake_monotonic() -> float:
                return clock["now"]

            def _fake_iso_ready(commands=None) -> tuple[bool, str]:
                probe_calls.append(clock["now"])
                return False, "docker_image_missing: node:22-slim"

            tick_advances = iter([0.3, 0.3, 0.3, 1.3, 4.0])

            def _fake_wait_after(seq: int, tick: int, timeout: float) -> tuple[int, int]:
                step = next(tick_advances, 10.0)
                clock["now"] += step
                return seq, tick + 1

            t.runtime.is_isolated_verify_ready = _fake_iso_ready
            with (
                mock.patch.object(mcp_bridge.time, "monotonic", side_effect=_fake_monotonic),
                mock.patch.object(t.mgr, "_wait_after", side_effect=_fake_wait_after),
            ):
                res = t.mgr.wait_for_card(role="geminiweb", timeout_sec=5, auto_claim=True)
            self.assertTrue(res.get("timeout"))
            self.assertFalse(res.get("claimed"))
            # 1st probe at t=100.0 (cached through t=100.3, 100.6, 100.9), 2nd probe at t=102.2 (>2.0s TTL).
            self.assertEqual(len(probe_calls), 2, msg=f"probe timestamps: {probe_calls}")
            self.assertAlmostEqual(probe_calls[0], 100.0)
            self.assertAlmostEqual(probe_calls[1], 102.2)
        finally:
            t.doCleanups()

    def test_r6_fallback_unknown_verify_commands_probes_node_and_claims(self) -> None:
        import sqlite3
        from teamupd import docker_verify
        from teamupd.runtime import LocalWorktreeRuntime
        from test_v083_remote_policy_routing import RemotePolicyRoutingTests

        t = RemotePolicyRoutingTests()
        t.setUp()
        try:
            run = t._create_run(
                eligible_roles=["geminiweb", "kimiwork"],
                cards=[
                    {
                        "cardId": "card-1",
                        "title": "remote up",
                        "summary": "up",
                        "paths": ["src/ok.py"],
                        "eligibleRoles": ["geminiweb"],
                    },
                    {
                        "cardId": "card-2",
                        "title": "inherited node downstream",
                        "summary": "down",
                        "paths": ["src/target.js"],
                        "dependsOn": ["card-1"],
                        "verifyCommands": [{"name": "js", "argv": ["node", "--check", "src/target.js"]}],
                        "eligibleRoles": ["kimiwork"],
                    },
                ],
            )
            up_job = t.store.claim_next_dispatch(available_roles={"geminiweb"})
            self.assertIsNotNone(up_job)
            t.store.finish_dispatch(up_job["dispatchId"], passed=True, commit_sha="f" * 40, summary="ok")

            # Verify fallback directly marks verifyCommands as unknown (None, verifyCommandsKnown=False).
            fb = t.mgr._queued_cards_fallback("kimiwork")
            self.assertEqual(len(fb), 1)
            self.assertIsNone(fb[0]["verifyCommands"])
            self.assertFalse(fb[0]["verifyCommandsKnown"])

            probed_images: list[str] = []

            def _fake_probe(image: str = "", **kwargs):
                del kwargs
                img = str(image or "")
                probed_images.append(img)
                if img == "node:22-slim":
                    return {"ok": True, "reason": "", "image": img, "dockerVersion": "27.0"}
                return {"ok": False, "reason": f"docker_image_missing: {img}", "image": img}

            t.runtime.is_isolated_verify_ready = LocalWorktreeRuntime().is_isolated_verify_ready
            orig_read = t.store._read
            failed_once = {"done": False}

            def _flaky_read():
                if not failed_once["done"]:
                    failed_once["done"] = True
                    raise sqlite3.OperationalError("simulated primary queued_cards SQL error")
                return orig_read()

            with (
                mock.patch.object(t.store, "_read", side_effect=_flaky_read),
                mock.patch.object(docker_verify, "probe_docker_verify_runtime", side_effect=_fake_probe),
            ):
                res = t.mgr.wait_for_card(role="kimiwork", timeout_sec=0, auto_claim=True)

            self.assertTrue(failed_once["done"])
            self.assertTrue(res.get("claimed"), msg=f"unexpected wait_for_card result: {res}")
            self.assertEqual(res.get("card", {}).get("cardId") or res.get("cardId"), "card-2")
            self.assertIn("node:22-slim", probed_images)
            self.assertNotIn("python:3.12-slim", probed_images)
        finally:
            t.doCleanups()


if __name__ == "__main__":
    unittest.main()
