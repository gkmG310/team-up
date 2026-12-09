from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import ANY, Mock, patch

from scripts import headless_desktop as desktop
from trisession import headless_coordinator as coordinator
from trisession.admin_auth import directory_physical_identity
from trisession.headless_job import HeadlessProcessResult, run_headless_process
from trisession.core import DomainError


def fixture_cli(path, pin=None):
    return nullcontext({"path": Path(path), "pin": pin or {}, "sha256": "a" * 64,
                        "version": "1.0", "trust_mode": "pinned_sha256", "dependencies": {}})


class HeadlessDesktopTests(unittest.TestCase):
    def test_approved_cli_identity_held_during_version_probe_process_and_verify(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            workspace = root / "attempts" / ("a" * 32)
            workspace.mkdir(parents=True)
            location = directory_physical_identity(str(workspace))
            run = {"id": "a" * 64, "workspace": str(workspace), "verifyMaterial": {},
                   "workspaceIdentity": [str(location["dev"]), str(location["ino"])]}
            held = {"path": root / "codex.exe", "sha256": "1" * 64, "version": "",
                    "trust_mode": "authenticode_publisher", "dependencies": {}, "pin": {}}
            events = []

            @contextmanager
            def hold(*_args, **_kwargs):
                events.append("open")
                try:
                    yield held
                finally:
                    events.append("close")

            def version(*_args):
                events.append("version")
                return "2.1"

            def launch(argv, *_args, **_kwargs):
                self.assertEqual(argv[0], str(held["path"]))
                events.append("child")
                return HeadlessProcessResult("exited", 0, b'{"type":"thread.started","thread_id":"sess-123"}\n'
                                             b'{"type":"turn.completed"}', b"")

            def verify(*_args, **_kwargs):
                events.append("verify")
                return {"configured": False}

            approved = {"cliSha256": held["sha256"], "cliVersion": "2.1", "trustMode": held["trust_mode"],
                        "cliIdentityDigest": desktop.digest({"role": "codex", "sha256": held["sha256"],
                            "version": "2.1", "trustMode": held["trust_mode"], "dependencies": {}})}
            with (patch.object(desktop, "verified_cli", side_effect=hold),
                  patch.object(desktop, "verified_cli_version", side_effect=version),
                  patch.object(desktop, "run_headless_process", side_effect=launch),
                  patch.object(desktop.verify_hooks, "run_lease_verify_hooks", side_effect=verify)):
                for change in ({}, {"cliIdentity": None}, {"cliIdentity": {**approved, "cliVersion": "1.0"}}):
                    events.clear()
                    receipt = desktop.run_job("codex", {}, root, {**run, **change}, threading.Event(), allow_opt_in=True)
                    self.assertEqual(receipt["reasonCode"], "cli_pin")
                    self.assertNotIn("cliIdentity", receipt)
                    self.assertEqual(events, ["open", "version", "close"])
                events.clear()
                receipt = desktop.run_job("codex", {}, root, {**run, "cliIdentity": approved},
                                          threading.Event(), allow_opt_in=True)
                self.assertEqual(receipt["outcome"], "completed", receipt)
                self.assertEqual(receipt["cliIdentity"], approved)
                self.assertEqual(events, ["open", "version", "child", "verify", "close"])
                from trisession.headless_job import JobDrainUnverified
                from trisession.task_stop_closeout import managed_runner_finished

                with patch.object(desktop.verify_hooks, "run_lease_verify_hooks", side_effect=JobDrainUnverified()):
                    undrained = desktop.run_job("codex", {}, root, {**run, "cliIdentity": approved},
                                               threading.Event(), allow_opt_in=True)
                self.assertTrue(coordinator._result_valid(undrained), undrained)
                self.assertEqual((undrained["outcome"], undrained["reasonCode"]), ("launch_failed", "spawn_error"))
                self.assertFalse(managed_runner_finished({"state": "failed", "result": undrained}))
                held["dependencies"]["asarSha256"] = {"sha256": "3" * 64}
                events.clear()
                receipt = desktop.run_job("codex", {}, root, {**run, "cliIdentity": approved},
                                          threading.Event(), allow_opt_in=True)
                self.assertEqual(receipt["reasonCode"], "cli_pin")
                self.assertNotIn("cliIdentity", receipt)
                self.assertEqual(events, ["open", "version", "close"])

    def test_cli_upgrade_health_is_redacted_and_failed_reprobe_forgets_identity(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            exe, dep = root / "host.exe", root / "app.asar"
            exe.write_bytes(b"fixture")
            dep.write_bytes(b"dependency")
            held = {"path": exe, "sha256": "2" * 64, "version": "", "trust_mode": "authenticode_publisher",
                    "dependencies": {"asarSha256": {"path": dep, "sha256": "3" * 64}}}
            observations = {}
            args = {"health_path": root / "health.json", "observations": observations}
            config = {"cli": {"dsh": {"version": "1.0"}}}
            with (patch.object(desktop, "verified_cli", return_value=nullcontext(held)),
                  patch.object(desktop, "verified_cli_version", return_value="2.0")):
                report = desktop.probe_configured_clis(config, **args)
            role = report["roles"]["dsh"]
            self.assertEqual((role["status"], role["version"], role["pinnedVersion"]), ("ready", "2.0", "1.0"))
            self.assertFalse(role["pinVerified"])
            self.assertEqual(role["trustMode"], "authenticode_publisher")
            observed, paths, state = observations["dsh"]
            self.assertNotIn(observed["cliSha256"], args["health_path"].read_text())
            self.assertNotIn(str(root), args["health_path"].read_text())
            with (patch.object(desktop, "verified_cli", return_value=nullcontext(held)),
                  patch.object(desktop, "verified_cli_version", return_value="2.0"),
                  patch.object(desktop.tempfile, "mkstemp", side_effect=PermissionError)):
                self.assertEqual(desktop.probe_configured_clis(config, **args)["verifiedCount"], 1)
            self.assertEqual(observations["dsh"][0], observed)
            dep.write_bytes(b"changed dependency")
            self.assertNotEqual(desktop._cli_file_state(paths), state)
            for failure, status, code in (("repin_required", "needs_review", "repin_required"),
                                          ("publisher_mismatch", "unavailable", "signature_invalid"),
                                          ("cli_incompatible_flags", "unavailable", "cli_incompatible_flags")):
                with patch.object(desktop, "verified_cli", side_effect=ValueError(failure)):
                    role = desktop.probe_configured_clis(config, **args)["roles"]["dsh"]
                self.assertNotIn("dsh", observations)
                self.assertEqual((role["status"], role["version"], role["errorCode"]), (status, "", code))

    def test_kimi_effort_is_scoped_to_the_approved_model_and_child(self):
        model = {"id": "kimi-pro", "cliModelAlias": "local-alias", "supportedEfforts": ["low", "max"]}
        catalog = {"roles": {"kimicode": {"supportsEffortOverride": True, "availableModels": [model]}}}
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            workspace = root / "attempts" / ("a" * 32)
            workspace.mkdir(parents=True)
            ident = directory_physical_identity(str(workspace))
            run = {"id": "a" * 64, "workspace": str(workspace),
                   "workspaceIdentity": [str(ident["dev"]), str(ident["ino"])], "requestedModel": model["id"]}
            with (patch.dict(os.environ, {"KIMI_MODEL_THINKING_EFFORT": "outside"}),
                  patch.object(desktop, "probe_host_models", return_value=catalog),
                  patch.object(desktop, "verified_cli", return_value=fixture_cli("kimi.exe")),
                  patch.object(desktop, "run_headless_process",
                               return_value=HeadlessProcessResult("exited", 1, b"", b"")) as spawn):
                for fields, expected in (({}, None), ({"requestedEffort": "max"}, "max")):
                    desktop.run_job("kimicode", {}, root, {**run, **fields}, threading.Event())
                    argv = spawn.call_args.args[0]
                    self.assertIn("local-alias", argv)
                    self.assertNotIn("--effort", argv)
                    self.assertEqual(spawn.call_args.kwargs["env"].get("KIMI_MODEL_THINKING_EFFORT"), expected)
                count = spawn.call_count
                for fields in ({"requestedEffort": "high"}, {"requestedEffort": "low", "requestedModel": "other"}):
                    failed = desktop.run_job("kimicode", {}, root, {**run, **fields}, threading.Event())
                    self.assertEqual(failed["reasonCode"], "bad_model_override")
                self.assertEqual(spawn.call_count, count)
                self.assertEqual(os.environ["KIMI_MODEL_THINKING_EFFORT"], "outside")

    def test_zcode_verified_default_effort_copy_and_cleanup(self):
        provider, model = "fixture", "test-model"
        selection = {"providerId": provider, "modelId": model, "reasoningLevel": "off",
                     "options": {"reasoningLevel": "off", "keep": True}}
        provider_rule = {"providerId": provider, "config": {"api": {"baseUrl": "https://example.invalid"},
                         "access": {"apiKey": "fixture-private-key"}, "personalModelIds": [model, "other"]}}
        data = {"config": {"defaultModelSelection": selection,
                           "providerConfigRules": {"providerRules": [provider_rule]}}}
        builtin = {"templateModelRules": [{"templateId": provider, "modelId": model,
                   "config": {"optionSpecs": {"reasoningLevel": {"values": ["off", "high"]}}}}]}
        status = {"configured": True, "verified": True, "role": "zcode", "modelId": model,
                  "providerId": provider, "baseUrl": "https://example.invalid", "profileDigest": desktop.digest(data)}
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            profile = root / "zcode-profile"
            source = profile / ".zcode" / "v2" / "provider_config.json"
            source.parent.mkdir(parents=True)
            original = json.dumps(data).encode()
            source.write_bytes(original)
            stamp = profile / "host-credentials-status.json"
            stamp.write_text(json.dumps(status), encoding="utf-8")
            workspace = root / "attempts" / ("a" * 32)
            workspace.mkdir(parents=True)
            ident = directory_physical_identity(str(workspace))
            pin = {"fixture": "isolated"}
            run = {"id": "b" * 64, "workspace": str(workspace), "cliPinDigest": desktop.digest(pin),
                   "workspaceIdentity": [str(ident["dev"]), str(ident["ino"])],
                   "requestedModel": model, "requestedEffort": "high",
                   "zcodeSelectionDigest": desktop.digest(data)}
            copies = []
            held = []
            def launch(argv, cwd, *, env, **_):
                self.assertEqual(cwd, workspace)
                self.assertNotIn("--effort", argv)
                target = Path(env["ZCODE_PERSONAL_PROVIDER_CONFIG_FILE"])
                self.assertNotEqual(target, source)
                self.assertTrue(target.is_relative_to(profile))
                self.assertFalse(target.is_relative_to(workspace))
                # Use the same Node file reader as the vendor (including Win32
                # sharing semantics), without running any provider requests.
                read = subprocess.run(["node", "-e", "const fs=require('fs');"
                    "let v=JSON.parse(fs.readFileSync(process.env.ZCODE_PERSONAL_PROVIDER_CONFIG_FILE));"
                    "console.log(JSON.stringify(v.config.defaultModelSelection))"],
                    cwd=cwd, env=env, capture_output=True, check=True, timeout=10)
                self.assertEqual(json.loads(read.stdout), {**selection, "reasoningLevel": "high",
                                 "options": {"reasoningLevel": "high", "keep": True}})
                self.assertEqual(source.read_bytes(), original)
                copies.append(target)
                (target.parent / "vendor.lock").touch()
                desktop._recover_zcode_attempts(profile)
                self.assertTrue(target.is_file(), "recovery must skip the active worker")
                if len(copies) == 2:
                    raise OSError("spawn failed")
                if len(copies) == 3:
                    held.append(target.open("rb"))
                return HeadlessProcessResult("exited", 0, b'{"type":"result","sessionId":"unit-session","projection":{"status":"idle"},"response":"done"}', b"")

            with (patch.object(desktop, "verified_cli", return_value=fixture_cli("ZCode.exe", pin)),
                  patch.object(desktop.model_probe, "_zcode_pinned_builtin_rules", return_value=builtin),
                  patch.object(desktop, "run_headless_process", side_effect=launch) as spawn):
                for expected in ("completed", "launch_failed"):
                    receipt = desktop.run_job("zcode", pin, root, run, threading.Event(), allow_opt_in=True)
                    self.assertEqual(receipt["outcome"], expected, receipt)
                    self.assertNotIn("fixture-private-key", json.dumps(receipt))
                    self.assertFalse(copies[-1].exists())
                    self.assertFalse(copies[-1].parent.exists())
                self.assertNotEqual(*copies)
                expected_calls = 2
                if os.name == "nt":
                    try:
                        receipt = desktop.run_job("zcode", pin, root, run, threading.Event(), allow_opt_in=True)
                        self.assertEqual((receipt["outcome"], receipt.get("win32Error")), ("launch_failed", 32), receipt)
                        desktop._recover_zcode_attempts(profile)
                        self.assertTrue(copies[-1].exists())
                    finally:
                        for handle in held:
                            handle.close()
                    desktop._recover_zcode_attempts(profile)
                    self.assertFalse(copies[-1].parent.exists())
                    self.assertFalse(list(source.parent.glob("*.cleanup")))
                    expected_calls += 1
                with patch.object(desktop, "_zcode_attempt_directory", side_effect=AssertionError("unauthorized copy")):
                    for fields in ({"requestedModel": "other"}, {"requestedEffort": "max"},
                                   {"zcodeSelectionDigest": None},
                                   {"zcodeSelectionDigest": desktop.digest(["previous-provider", model, status["baseUrl"]])},
                                   {"zcodeSelectionDigest": desktop.digest([provider, model, "https://previous.invalid"])}):
                        receipt = desktop.run_job("zcode", pin, root, {**run, **fields}, threading.Event(), allow_opt_in=True)
                        self.assertEqual(receipt["reasonCode"], "bad_model_override")
                    for key, value in (("api", {"baseUrl": status["baseUrl"], "type": "another-api"}),
                                       ("access", {"apiKey": "rotated-fixture-key"})):
                        changed = json.loads(original)
                        changed["config"]["providerConfigRules"]["providerRules"][0]["config"][key] = value
                        source.write_text(json.dumps(changed), encoding="utf-8")
                        # Neither a stale verification nor a newly verified configuration can substitute for the lease.
                        for proof in (status, {**status, "profileDigest": desktop.digest(changed)}):
                            stamp.write_text(json.dumps(proof), encoding="utf-8")
                            failed = desktop.run_job("zcode", pin, root, run, threading.Event(), allow_opt_in=True)
                            self.assertEqual(failed["reasonCode"], "bad_model_override")
                    source.write_bytes(original)
                stamp.write_text(json.dumps({**status, "verified": False}), encoding="utf-8")
                receipt = desktop.run_job("zcode", pin, root, run, threading.Event(), allow_opt_in=True)
                self.assertEqual(receipt["reasonCode"], "bad_model_override")
                stamp.write_text(json.dumps(status), encoding="utf-8")
                os.link(source, root / "existing-hardlink")
                receipt = desktop.run_job("zcode", pin, root, run, threading.Event(), allow_opt_in=True)
                self.assertEqual(receipt["reasonCode"], "bad_model_override")
                self.assertEqual(spawn.call_count, expected_calls)
                self.assertEqual(source.read_bytes(), original)

    def test_zcode_recovery_leaves_unregistered_and_replaced_directories_untouched(self):
        with tempfile.TemporaryDirectory() as name:
            profile = Path(name).resolve()
            parent = profile / ".zcode" / "v2"
            parent.mkdir(parents=True)
            for suffix in ("a", "b"):
                target = parent / ("teamup-effort-" + suffix * 32)
                target.mkdir()
                (target / "keep").write_text("fixture", encoding="utf-8")
            target.with_suffix(".cleanup").write_bytes(b"0:1")
            desktop._recover_zcode_attempts(profile)
            self.assertEqual(len(list(parent.glob("*/keep"))), 2)
            with self.assertRaises(OSError):
                with desktop._zcode_attempt_directory(parent) as attempt:
                    nested = attempt / "unexpected"
                    nested.mkdir()
                    (nested / "preserve").write_bytes(b"inspection")
            desktop._recover_zcode_attempts(profile)
            self.assertTrue((nested / "preserve").is_file())
            self.assertTrue(attempt.with_suffix(".cleanup").exists())
            self.assertTrue((target / "keep").is_file())

    def test_worker_future_exception_is_scoped_to_its_lease(self):
        from concurrent.futures import Future

        failed, succeeding = Future(), Future()
        failed.set_exception(OSError("private worker diagnostics"))
        result = desktop._completed_worker_result(failed)
        self.assertTrue(coordinator._result_valid(result), result)
        self.assertEqual((result["outcome"], result["reasonCode"]), ("launch_failed", "spawn_error"))
        self.assertNotIn("private", json.dumps(result))
        succeeding.set_result({"outcome": "completed"})
        self.assertIs(desktop._completed_worker_result(succeeding), succeeding.result())

    def test_worker_finish_retries_the_same_receipt_until_storage_recovers(self):
        from concurrent.futures import Future

        future = Future()
        receipt = {"outcome": "cancelled", "reasonCode": "cancelled", "exitCode": 1,
                   "sessionSha256": "", "outputSha256": "a" * 64}
        future.set_result(receipt)
        run = desktop._WorkerRun("e" * 64, future, threading.Event())
        unavailable = {"ok": False, "code": "headless_storage_unavailable"}
        call = Mock(side_effect=[unavailable, {}, {"ok": False, "code": "pipe_handler_error"},
                                 unavailable, {"ok": True, "state": "blocked"}])
        with (
            patch.object(desktop.time, "monotonic") as clock,
            patch.object(desktop, "_completed_worker_result", wraps=desktop._completed_worker_result) as completed,
        ):
            for when, calls, settled in ((0, 1, False), (0.9, 1, False), (1, 2, False), (2.9, 2, False),
                                         (3, 3, False), (6.9, 3, False), (7, 4, False), (11.9, 4, False),
                                         (12, 5, True)):
                clock.return_value = when
                self.assertEqual(run.poll(call, "antigravity"), settled)
                self.assertEqual(call.call_count, calls)
            completed.assert_called_once_with(future)
        for sent in call.call_args_list:
            self.assertEqual(sent.args, ("antigravity", "headless_finish"))
            self.assertEqual(sent.kwargs["runId"], run.run_id)
            self.assertIs(sent.kwargs["result"], receipt)
        self.assertFalse(run.stop.is_set())

    def test_worker_poll_preserves_cancellation_and_definitive_finish_reply(self):
        from concurrent.futures import Future

        future = Future()
        run = desktop._WorkerRun("f" * 64, future, threading.Event())
        stale = {"ok": False, "code": "headless_run_stale"}
        call = Mock(side_effect=[None, {"ok": False, "code": "pipe_handler_error"},
                                 {"ok": False, "code": "headless_storage_unavailable"}, stale, None, stale])
        for _ in range(3):
            self.assertFalse(run.poll(call, "antigravity"))
            self.assertFalse(run.stop.is_set())
        self.assertFalse(run.poll(call, "antigravity"))
        self.assertTrue(run.stop.is_set())
        call.assert_called_with("antigravity", "headless_status", runId=run.run_id)
        receipt = {"outcome": "cancelled"}
        future.set_result(receipt)
        self.assertFalse(run.poll(call, "antigravity"))
        self.assertEqual(run.finish_retry_at, 0)
        self.assertTrue(run.poll(call, "antigravity"))
        call.assert_called_with("antigravity", "headless_finish", runId=run.run_id, result=receipt)
        self.assertEqual(desktop._runner_pipe_timeout("headless_status", 20), 2)
        self.assertEqual(desktop._runner_pipe_timeout("headless_take", 8), 15)
        self.assertEqual(desktop._runner_pipe_timeout("headless_finish", 20), 20)

    def test_antigravity_permission_refusal_remains_a_bounded_failure(self):
        log = b"permission check failed for command dir: user denied permission to run command"
        multiline = b"permission check failed for edit tool:\nfile selection\nuser denied permission to edit"
        error = b'{"status":"ERROR","error":{"code":"tool_permission_denied"}}'
        reply = json.dumps({"status": "SUCCESS", "conversation_id": "fixture", "response": log.decode()}).encode()
        for child in (HeadlessProcessResult("exited", 1, b"", multiline),
                      HeadlessProcessResult("exited", 1, log, b""),
                      HeadlessProcessResult("exited", 1, error, b""),
                      HeadlessProcessResult("exited", 0, error, b""),
                      HeadlessProcessResult("exited", 1, b'{"status":"FAILURE","message":"User denied permission"}', b""),
                      HeadlessProcessResult("exited", 1, b'{"message":"User denied permission"}', b"")):
            self.assertEqual(desktop._worker_outcome("antigravity", child),
                             ("cli_failed", "tool_permission_denied", None))
            for role in desktop.SUPPORTED_CLI_ROLES:
                self.assertEqual(desktop._worker_outcome(role, child)[1], "tool_permission_denied")
        child = HeadlessProcessResult("exited", 0, reply, b"")
        self.assertEqual(desktop._worker_outcome("antigravity", child), ("completed", "completed", "fixture"))
        self.assertIsNone(desktop._worker_diagnostic(child))
        sandbox = HeadlessProcessResult("exited", 1, b'{"type":"error","error":{"data":{"message":"Windows sandbox failed"}}}', b"")
        self.assertEqual(desktop._worker_outcome("opencode", sandbox), ("cli_failed", "sandbox_failed", None))
        tool = {"type": "tool_use", "part": {"state": {"status": "error", "error": "User denied permission"}}}
        child = HeadlessProcessResult("exited", 1, json.dumps(tool).encode(), b"")
        self.assertEqual(desktop._worker_diagnostic(child), "tool_permission_denied")
        tool["part"]["state"]["status"] = "completed"
        child = HeadlessProcessResult("exited", 0, json.dumps(tool).encode(), b"")
        self.assertIsNone(desktop._worker_diagnostic(child))
        stalled = HeadlessProcessResult("stalled", 1, b"", b"")
        self.assertEqual(desktop._worker_outcome("codex", stalled), ("stalled", "stalled", None))

    def test_antigravity_cli_permission_observation_does_not_override_scoped_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            workspace = root / "attempts" / ("a" * 32)
            workspace.mkdir(parents=True)
            identity = directory_physical_identity(str(workspace))
            run = {"id": "f" * 64, "workspace": str(workspace),
                   "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])]}
            log = b"permission check failed for edit tool:\nuser denied permission"
            reply = json.dumps({"status": "SUCCESS", "conversation_id": "fixture", "response": log.decode()}).encode()
            attempt = {"task_id": "T-fixture", "role": "antigravity", "attempt_no": "1", "state": "claimed"}
            service = Mock()
            service._manual_worktree_acl.return_value = (workspace, Mock(), (1, 2))
            service._worktree_validate.return_value = {"staging_repo": str(root), "branch": "fixture", "base": "0" * 40}
            service._attempt_receipt.return_value = {"receipt_id": "CLAIM"}
            with (
                patch.object(desktop, "verified_cli", side_effect=lambda *_a, **_kw: fixture_cli(root / "agy.exe")),
                patch.object(desktop, "run_headless_process") as launch,
                patch("trisession.attempt_worktree._verify_tree_paths"),
                patch("trisession.attempt_worktree._worktree_metadata"),
                patch("trisession.attempt_worktree._git", return_value=b"ok.py\0"),
                patch("trisession.attempt_worktree._headless_untracked_files", return_value=[]),
                patch.object(coordinator, "pin_material", side_effect=[("one.json", ""), ("two.json", "")]),
                patch.object(coordinator, "_run_tool", return_value={"state": "accepted", "receiptId": "RCP"}),
            ):
                for stderr in (b"", log):
                    launch.return_value = HeadlessProcessResult("exited", 0, reply, stderr)
                    receipt = desktop.run_job("antigravity", {}, root, run, threading.Event())
                    self.assertTrue(coordinator._result_valid(receipt), receipt)
                    self.assertEqual(receipt.get("toolPermissionDeniedObserved", False), bool(stderr))
                    self.assertFalse(coordinator._result_valid({**receipt, "toolPermissionDeniedObserved": 1}))
                    (workspace / "ok.py").write_text("value = 1\n", encoding="utf-8")
                    result = coordinator._finish(service, Mock(), Mock(), attempt,
                                                 {"source": "headless_cli_job", "run": run["id"]}, receipt)
                    self.assertEqual(result, {"ok": True, "state": "accepted", "receiptId": "RCP"})
            service._hold_manual_worktree.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "requires a real Windows Job Object")
    def test_pre_resume_timeout_drains_windows_job_before_returning(self):
        from trisession import headless_job

        with tempfile.TemporaryDirectory() as folder:
            workspace = Path(folder) / "work"
            workspace.mkdir()
            create = headless_job._create_suspended

            def delayed_create(*args, **kwargs):
                create(*args, **kwargs)
                time.sleep(0.08)

            with patch.object(headless_job, "_create_suspended", side_effect=delayed_create), \
                    patch.object(headless_job, "_stop_and_wait", wraps=headless_job._stop_and_wait) as drain:
                result = run_headless_process(
                    [sys.executable, "-c", "raise SystemExit(99)"], workspace, timeout=0.01,
                )
            self.assertEqual((result.status, result.exit_code), ("timeout", 1))
            drain.assert_called_once()
            workspace.rmdir()

    def test_zcode_advertises_only_unlocked_verified_default(self):
        catalog = {"defaultModel": "current", "source": "zcode_verified_profile", "supportsEffortOverride": True,
                   "effortSelectionDigest": "f" * 64,
                   "availableModels": [{"id": model, "supportedEfforts": ["off", "high"]} for model in ("other", "current")]}
        models, levels, selected = desktop._advertised_models({"zcode": catalog})
        self.assertEqual(models, {"zcode": ["current"]})
        self.assertEqual(levels, {"zcode": {"current": ["off", "high"]}})
        self.assertEqual(selected, catalog["effortSelectionDigest"])
        for overrides in ({"source": "zcode_unverified_profile"}, {"stale": True}, {"supportsEffortOverride": False},
                          {"effortSelectionDigest": None},
                          {"availableModels": [{"id": "current", "supportedEfforts": ["high"], "effortLocked": True}]}):
            models, levels, selected = desktop._advertised_models({"zcode": {**catalog, **overrides}})
            self.assertFalse(models.get("zcode"))
            self.assertFalse(levels.get("zcode"))
            self.assertIsNone(selected)

    def test_registered_manual_cli_cold_start_verifies_before_business_access(self):
        from tests.test_shared_task_start import SharedTaskStartTests
        from trisession.core import digest
        from trisession.kimiwork_coordinator import KimiWorkCoordinator

        fixture = SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        service = fixture.service
        config = service.root / "private"
        (config / "mcp").mkdir(parents=True)
        service.adapters.config_dir = config
        service._coordinator_service = True
        service._service_token = fixture.medium
        deployment = fixture.deployment
        deployment.update(production_mode=True, service_sid="fixture-coordinator",
                          protected_config_root_raw=str(config), allowed_mcp_client_sids=[fixture.sid])
        issuer = deployment["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()
        runner_proof = digest("isolated runner fixture")
        service._headless_runner_credential_sha = hashlib.sha256(runner_proof.encode()).hexdigest()
        service._headless_runner_roles = coordinator.ROLES
        service._headless_runner_live = {}

        for role in coordinator.ROLES:
            with self.subTest(role=role):
                workspace = service.root / role
                workspace.mkdir()
                session = "fixture-" + role
                host = "kimi-code-desktop" if role == "kimicode" else "antigravity-desktop"
                settings = {"host_version": "fixture",
                            "session_sha256": hashlib.sha256(session.encode()).hexdigest()}
                deployment[role + "_manual"] = settings
                runtime = object.__new__(KimiWorkCoordinator)
                runtime.service = service
                runtime.shared_ledger = True
                runtime.endpoint_id = role
                runtime.config = settings
                service._manual_runtimes[role] = runtime
                proof = service.root / f"proof-{role}.sqlite3"
                proof.touch()
                endpoint = {"endpointId": role, "hostType": role, "sessionKey": role, "sessionId": session,
                            "host": host, "account": "fixture", "workspace": str(workspace),
                            "roots": [str(workspace)], "allowedClientSids": [fixture.sid], "proofDb": str(proof)}
                endpoint_path = config / "mcp" / f"{role}.json"
                endpoint_path.write_text(json.dumps(endpoint), encoding="utf-8")
                with service.store.connect() as db:
                    db.execute("INSERT INTO bindings(role,harness,host,session_id,account,workspace,"
                               "host_version,transport,verified,revoked_at,generation) "
                               "VALUES (?,?,?,?,'fixture',?,'fixture','mcp-claim','0','','1')",
                               (role, role, host, session, str(workspace)))
                request = {"op": "headless_take", "role": role, "runnerProof": runner_proof,
                           "runId": digest(role)}
                with (patch("trisession.admin_auth.verify_medium_dsh_layout", return_value=True),
                      patch("trisession.admin_auth.verify_protected_path", return_value=True)):
                    for setup in (False, True):
                        with self.assertRaises(DomainError) as raised:
                            runtime.server(fixture.medium, setup=setup)
                        self.assertEqual(raised.exception.code, "mcp_binding_unverified")
                    self.assertFalse(service.handle_coordinator_pipe_request(request, fixture.high)["ok"])
                    self.assertFalse(service.handle_coordinator_pipe_request(
                        request, replace(fixture.medium, session_id=6))["ok"])
                    self.assertEqual(service.handle_coordinator_pipe_request(
                        dict(request, runnerProof="0" * 64), fixture.medium)["code"], "headless_runner_denied")
                    endpoint_path.write_text(json.dumps(dict(endpoint, account="other")), encoding="utf-8")
                    self.assertEqual(service.handle_coordinator_pipe_request(request, fixture.medium)["code"],
                                     "mcp_binding_unverified")
                    self.assertEqual(service.binding(role)["verified"], "0")
                    self.assertFalse(coordinator.runner_online(service, role))

                    endpoint_path.write_text(json.dumps(endpoint), encoding="utf-8")
                    for phase in ("new", "expired", "refreshed"):
                        if phase == "expired":
                            with service.store.connect() as db:
                                db.execute("UPDATE bindings SET verified_at='2000-01-01T00:00:00+00:00' "
                                           "WHERE role=?", (role,))
                        result = service.handle_coordinator_pipe_request(request, fixture.medium)
                        self.assertEqual(result, {"ok": True, "run": None, "waitSeconds": 5})
                        binding = service.binding(role)
                        self.assertEqual((binding["verified"], binding["generation"]), ("1", "1"))
                        self.assertTrue(coordinator._binding_fresh(binding))
                    self.assertTrue(coordinator.runner_online(service, role))
                    self.assertEqual(runtime.server(fixture.medium).endpoint["endpointId"], role)
                    self.assertEqual(service.store.rows("attempts", role=role), [])
                    with service.store.connect() as db:
                        db.execute("UPDATE bindings SET revoked_at='2000-01-01T00:00:00+00:00' "
                                   "WHERE role=?", (role,))
                    self.assertEqual(service.handle_coordinator_pipe_request(request, fixture.medium)["code"],
                                     "mcp_binding_unverified")

    def test_vendor_arguments_and_native_readback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            worktree = root / "attempts" / ("a" * 32)
            worktree.mkdir(parents=True)
            identity = directory_physical_identity(str(worktree))
            run = {"id": "b" * 64, "taskId": "task", "title": "fixture", "scope": "project",
                   "taskRole": "edit", "workspace": str(worktree),
                   "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])]}
            for role, readback, mode, output in (
                ("antigravity", {"status": "SUCCESS", "conversation_id": "ag-session"}, "--sandbox", "stream-json"),
                ("kimicode", [{"role": "assistant", "content": "Done"},
                             {"type": "session.resume_hint", "session_id": "kc-session"}], "--prompt", "stream-json"),
            ):
                with self.subTest(role=role):
                    cli = root / desktop.CLI_PATHS[role]
                    cli.parent.mkdir(parents=True)
                    cli.write_bytes(b"pinned test command")
                    pin = {"path": str(cli), "sha256": hashlib.sha256(cli.read_bytes()).hexdigest(), "version": "1.0"}
                    data = readback if isinstance(readback, list) else [readback]
                    result = HeadlessProcessResult("exited", 0, "\n".join(map(json.dumps, data)).encode(), b"")
                    with patch.object(Path, "home", return_value=root), \
                         patch.object(desktop, "run_headless_process", return_value=result) as process:
                        receipt = desktop.run_job(role, pin, root, run, threading.Event())
                        self.assertEqual(receipt["outcome"], "completed")
                        argv, cwd = process.call_args.args
                        self.assertEqual((argv[0], cwd), (str(cli), worktree))
                        self.assertIn(mode, argv)
                        self.assertNotIn("--auto", argv)
                        self.assertTrue(argv[2].startswith("Non-interactive Team up job approved"))
                        self.assertIn("Do not ask clarifying questions", argv[2])
                        self.assertEqual(argv[argv.index("--output-format") + 1], output)
                        self.assertEqual(argv[-2:], ["--add-dir", str(worktree)])
                        outside = desktop.run_job(role, pin, root, {**run, "workspace": str(root)}, threading.Event())
                        self.assertEqual(outside["reasonCode"], "worktree_identity")
                        with patch.object(desktop, "directory_physical_identity", return_value={"ok": False}):
                            inaccessible = desktop.run_job(role, pin, root, run, threading.Event())
                        self.assertEqual(inaccessible["reasonCode"], "worktree_identity")
                        process.assert_called_once()

    def test_model_text_or_partial_transcript_is_not_success(self):
        self.assertIsNone(desktop.session_id("antigravity", '{"status":"ERROR","conversation_id":"x"}'))
        self.assertIsNone(desktop.session_id("kimicode", '{"role":"assistant","content":"Done"}'))
        self.assertIsNone(desktop.session_id("kimicode", '{"type":"session.resume_hint","session_id":"x"}'))

    def test_failure_codes_are_bounded_and_do_not_publish_private_result(self):
        result = {"outcome": "cli_failed", "reasonCode": "cli_exit", "exitCode": 1,
                  "outputSha256": "f" * 64, "sessionSha256": ""}
        self.assertTrue(coordinator._result_valid(result))
        diagnostic = coordinator._result_diagnostic(result)
        self.assertEqual(diagnostic, {"reasonCode": "headless_cli_exit_1"})
        self.assertEqual(coordinator.public_diagnostic("antigravity", "headless_cli_exit_1",
                         {"diagnostic": diagnostic, "result": result, "run": "private-run"}), diagnostic)
        for patch in ({"reasonCode": "private raw error"}, {"exitCode": 0}, {"win32Error": 5},
                      {"toolPermissionDeniedObserved": True}):
            self.assertFalse(coordinator._result_valid({**result, **patch}))
        self.assertIsNone(coordinator.public_diagnostic("antigravity", "unregistered blocker", {}))

    def test_overdue_and_interrupted_lease_can_record_failure_without_cli_identity(self):
        role, run_id, proof = "antigravity", "e" * 64, "f" * 64
        with fixture_cli(Path("agy.exe")) as held:
            identity = desktop._execution_identity(role, held)
        wrong = {**identity, "cliVersion": "2.0"}
        result = {"outcome": "launch_failed", "reasonCode": "cli_pin", "exitCode": 0,
                  "outputSha256": "a" * 64, "sessionSha256": ""}
        completed = {**result, "outcome": "completed", "reasonCode": "completed", "sessionSha256": "b" * 64}
        request = {"op": "headless_finish", "role": role, "runnerProof": proof, "runId": run_id}
        service = Mock()
        service.store.lock.return_value = nullcontext()
        service.op_lock = nullcontext()
        service._load_deployment.return_value = ({"id": "fixture"}, {})
        service._headless_runner_roles = (role,)
        service._headless_runner_credential_sha = hashlib.sha256(proof.encode()).hexdigest()
        service._headless_runner_live = {}
        service._headless_cli_identities = {}
        caller = Mock(session_id=7)
        with (
            patch.object(coordinator, "enabled", return_value=True),
            patch.object(coordinator, "require_medium_dsh"),
            patch.object(coordinator, "_headless_runtime_for"),
            patch.object(coordinator, "_finish") as finish,
            patch.object(coordinator.time, "time", return_value=50),
        ):
            for state, deadline, code in (("claimed", 49, "headless_result_overdue"),
                                           ("needs_verification", 51, "headless_coordinator_interrupted")):
                with self.subTest(state=state):
                    lease = {"source": "headless_cli_job", "state": "issued", "run": run_id,
                             "deadline": deadline, "desktopSession": 7, "cliIdentity": identity}
                    attempt = {"task_id": "T-fixture", "role": role, "attempt_no": "1", "state": state,
                               "worktree_json": '{"execution_origin":"headless_cli"}',
                               "native_delivery_json": json.dumps(lease)}
                    service.store.rows.return_value = [attempt]
                    service._hold_manual_worktree.reset_mock()
                    for denied in ({**result, "cliIdentity": wrong}, completed):
                        response = coordinator.handle(service, {**request, "result": denied}, caller)
                        self.assertEqual(response, {"ok": False, "code": "headless_cli_identity_unverified"})
                    service._hold_manual_worktree.assert_not_called()
                    for readback in (result, {**result, "reasonCode": "spawn_error"}, {**completed, "cliIdentity": identity}):
                        response = coordinator.handle(service, {**request, "result": readback}, caller)
                        self.assertEqual(response, {"ok": True, "state": "blocked", "code": code})
                        persisted = service._hold_manual_worktree.call_args.args[0]
                        self.assertEqual(coordinator._lease(persisted), {
                            **lease, "state": "failed", "diagnostic": {"reasonCode": code}, "result": readback,
                        })
            finish.assert_not_called()

    def test_successful_cli_with_no_changes_has_distinct_diagnostic(self):
        service = Mock()
        attempt = {"task_id": "T-fixture", "role": "antigravity", "attempt_no": "1", "state": "claimed"}
        service.attempt.return_value = attempt
        root = Path.cwd()
        service._manual_worktree_acl.return_value = (root, Mock(), (1, 2))
        service._worktree_validate.return_value = {"staging_repo": str(root), "branch": "fixture", "base": "0" * 40}
        result = {"outcome": "completed", "reasonCode": "completed", "exitCode": 0,
                  "outputSha256": "f" * 64, "sessionSha256": "a" * 64}
        with patch("trisession.attempt_worktree._verify_tree_paths"), \
             patch("trisession.attempt_worktree._worktree_metadata"), \
             patch("trisession.attempt_worktree._git", return_value=b""):
            with self.assertRaises(DomainError) as raised:
                coordinator._finish(service, Mock(), Mock(), attempt, {"source": "headless_cli_job"}, result)
        self.assertEqual(raised.exception.code, "headless_no_project_changes")
        service._hold_manual_worktree.assert_called_once()
        self.assertEqual(service._hold_manual_worktree.call_args.kwargs,
                         {"reason_code": "headless_no_project_changes"})
        self.assertIsNotNone(coordinator.public_diagnostic("antigravity", raised.exception.code, {}))

        service._hold_manual_worktree.reset_mock()
        with patch("trisession.attempt_worktree._verify_tree_paths"), \
             patch("trisession.attempt_worktree._worktree_metadata"), \
             patch("trisession.attempt_worktree._git", return_value=b""):
            with self.assertRaises(DomainError) as denied:
                coordinator._finish(service, Mock(), Mock(), attempt, {"source": "headless_cli_job"},
                                    {**result, "toolPermissionDeniedObserved": True})
        self.assertEqual(denied.exception.code, "headless_tool_permission_denied")
        service._hold_manual_worktree.assert_called_once_with(ANY, reason_code="headless_tool_permission_denied")
        self.assertIsNotNone(coordinator.public_diagnostic("antigravity", denied.exception.code, {}))

        service._hold_manual_worktree.reset_mock()
        service._check_exclusive_paths.side_effect = DomainError("exclusive_path_violation", "outside scope")
        with patch("trisession.attempt_worktree._verify_tree_paths"), \
             patch("trisession.attempt_worktree._worktree_metadata"), \
             patch("trisession.attempt_worktree._git", return_value=b"out-of-scope.py\0"):
            with self.assertRaises(DomainError) as raised:
                coordinator._finish(service, Mock(), Mock(), attempt, {"source": "headless_cli_job"}, result)
        self.assertEqual(raised.exception.code, "exclusive_path_violation")
        service._hold_manual_worktree.assert_called_once()
        held = service._hold_manual_worktree.call_args
        self.assertEqual(held.args[0]["task_id"], attempt["task_id"])
        self.assertEqual(held.kwargs, {"reason_code": "headless_write_scope_mismatch"})
        self.assertEqual(coordinator.public_diagnostic("antigravity", "headless_write_scope_mismatch", {}),
                         {"reasonCode": "headless_write_scope_mismatch"})

    @unittest.skipUnless(os.name == "nt", "requires Windows CreateProcessW")
    def test_utf8_child_env_isolated_and_passed_via_unicode_env_block(self):
        before = dict(os.environ)
        child_env = desktop._utf8_child_env()
        self.assertIsNot(child_env, os.environ)
        for key, expected in (
            ("PYTHONUTF8", "1"),
            ("PYTHONIOENCODING", "utf-8"),
            ("PYTHONDONTWRITEBYTECODE", "1"),
            ("LANG", "C.UTF-8"),
            ("LC_ALL", "C.UTF-8"),
            ("NO_COLOR", "1"),
        ):
            self.assertEqual(child_env[key], expected)
        self.assertEqual(dict(os.environ), before)

        with tempfile.TemporaryDirectory() as temp:
            custom_env = {**child_env, "TRISESSION_TEST_UNICODE": "中文环境_UTF8"}
            result = run_headless_process(
                [sys.executable, "-S", "-c",
                 "import os, sys; assert sys.dont_write_bytecode; "
                 "sys.stdout.buffer.write((os.environ['PYTHONUTF8'] + '|' + os.environ['TRISESSION_TEST_UNICODE']).encode('utf-8'))"],
                Path(temp),
                timeout=10,
                env=custom_env,
            )
            self.assertEqual(result.status, "exited")
            self.assertEqual(result.exit_code, 0)
            self.assertEqual(result.stdout.decode("utf-8"), "1|中文环境_UTF8")
            self.assertNotIn("TRISESSION_TEST_UNICODE", os.environ)
            self.assertEqual(dict(os.environ), before)

    def test_requested_effort_uses_only_native_whitelisted_model_options(self):
        opencode = "opencode-go/deepseek-v4.1-flash"
        availability = {"roles": {
            "codex": {"availableModels": [{"id": "gpt-6.2-sol", "supportedEfforts": ["high", "xhigh"]}]},
            "opencode": {"availableModels": [{"id": opencode, "supportedEfforts": ["max"]}]},
            "kimicode": {"availableModels": [{"id": "kimi-k3.1-pro", "effortLocked": True}]},
        }}
        calls = {"taskId": "task", "goal": "Write smoke marker"}
        dsh = desktop.command("dsh", Path("DeepSeek Harness.exe"), Path.cwd(), calls,
                              dsh_patch=Path("isolated-model.json"))
        self.assertLess(dsh.index("--patch"), dsh.index("--json"))
        self.assertNotIn("--model", dsh)
        with patch.object(desktop, "probe_host_models", return_value=availability):
            codex = desktop.command("codex", Path("codex.exe"), Path.cwd(),
                                    {**calls, "requestedModel": "gpt-6.2-sol", "requestedEffort": "xhigh"})
            self.assertEqual(codex[codex.index("-c") + 1], "model_reasoning_effort=xhigh")
            oc = desktop.command("opencode", Path("opencode.exe"), Path.cwd(),
                                 {**calls, "requestedModel": opencode, "requestedEffort": "max"})
            self.assertEqual(oc[oc.index("-m") + 1], f"{opencode}#max")
            for role, mid, bad in (("opencode", opencode, "max#other"),
                                   ("codex", "gpt-6.2-sol", "low"),
                                   ("kimicode", "kimi-k3.1-pro", "off")):
                with self.subTest(role=role), self.assertRaisesRegex(ValueError, "bad_model_override"):
                    desktop.command(role, Path(role + ".exe"), Path.cwd(),
                                    {**calls, "requestedModel": mid, "requestedEffort": bad})

    def test_antigravity_model_and_effort_follow_one_approved_native_variant(self):
        exe = Path("agy.exe")
        model = "claude-sonnet-5-5-high"
        with fixture_cli(exe) as held:
            cli_identity = desktop._execution_identity("antigravity", held)
        approval = {"model": model, "effort": "high", "cliIdentityDigest": cli_identity["cliIdentityDigest"]}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "attempts" / ("4" * 32)
            workspace.mkdir(parents=True)
            physical = directory_physical_identity(str(workspace))
            run = {"id": "5" * 64, "taskId": "task-agy", "workspace": str(workspace),
                   "workspaceIdentity": [str(physical["dev"]), str(physical["ino"])],
                   "requestedModel": model, "requestedEffort": "high", "cliIdentity": cli_identity,
                   "approvedModelOverride": approval}
            with (patch.object(desktop, "probe_host_models", side_effect=TimeoutError) as probe,
                  patch.object(desktop, "verified_cli", side_effect=lambda *_a, **_kw: fixture_cli(exe)),
                  patch.object(desktop, "run_headless_process", return_value=HeadlessProcessResult(
                      "exited", 0, b'{"status":"SUCCESS","conversation_id":"session-agy"}', b"")) as launch):
                receipt = desktop.run_job("antigravity", {}, root, run, threading.Event())
                self.assertEqual(receipt["outcome"], "completed", receipt)
                argv = launch.call_args.args[0]
                self.assertEqual(argv[1:3], ["--model", model])
                self.assertNotIn("--effort", argv)
                for change in ({"requestedModel": "unknown-model"}, {"requestedEffort": "medium"},
                               {"approvedModelOverride": None}, {"cliIdentity": None},
                               {"approvedModelOverride": {**approval, "cliIdentityDigest": "0" * 64}},
                               {"requestedModel": "--help", "approvedModelOverride": {**approval, "model": "--help"}},
                               {"requestedEffort": "invalid", "approvedModelOverride": {**approval, "effort": "invalid"}}):
                    with self.subTest(change=change):
                        failure = desktop.run_job("antigravity", {}, root, {**run, **change}, threading.Event())
                        self.assertEqual(failure["outcome"], "launch_failed", failure)
                        self.assertIn(failure["reasonCode"], ("cli_pin", "bad_model_override", "bad_effort_override"))
                launch.assert_called_once()
                probe.assert_not_called()
        model_only = {**run, "approvedModelOverride": {**approval, "effort": None}}
        del model_only["requestedEffort"]
        argv = desktop.command("antigravity", exe, workspace, model_only)
        self.assertEqual(argv[1:3], ["--model", model])
        self.assertNotIn("--effort", argv)

    def test_antigravity_lease_carries_only_the_frozen_pin_and_model_pair(self):
        role = "antigravity"
        model = "claude-sonnet-5-5-high"
        with fixture_cli(Path("agy.exe")) as held:
            cli_identity = desktop._execution_identity(role, held)
        attempt = {"task_id": "task-agy", "role": role, "attempt_no": "1",
                   "state": "manual_awaiting_claim", "target_workspace": "fixture",
                   "target_workspace_dev": "1", "target_workspace_ino": "2",
                   "worktree_json": '{"execution_origin":"headless_cli"}'}
        service = Mock()
        service._headless_require_cli_identity = False
        service._headless_runner_live = {}
        service.store.rows.return_value = [attempt]
        service.store.connect.return_value = nullcontext(Mock())
        service.task.return_value = {"title": "Fixture", "scope": "Fixture"}
        service.branch.return_value = {"task_role": "Edit"}
        service.plan.return_value = []
        card = {"draft": {"modelOverrides": {role: model}, "effortOverrides": {role: "high"}},
                "cliExecutionIdentities": {role: cli_identity}}
        runtime, caller = Mock(), Mock(session_id=5)
        with (patch("trisession.shared_task_start.approved_card", return_value=card) as approved,
              patch.object(coordinator, "_binding_fresh", return_value=True),
              patch.object(coordinator, "_active", return_value=True),
              patch.object(coordinator, "_record", return_value=attempt) as record,
              patch.object(coordinator, "_run_tool", return_value={"state": "claimed", "workspace": "fixture"})):
            approved.return_value = {**card, "cliExecutionIdentities": {}}
            denied = coordinator._take(service, {}, role, runtime, caller, "f" * 64, cli_identity=cli_identity)
            self.assertEqual(denied["code"], "headless_cli_identity_unverified")
            record.assert_not_called()
            approved.return_value = card
            denied = coordinator._take(service, {}, role, runtime, caller, "f" * 64,
                                       cli_identity={**cli_identity, "cliVersion": "2.0"})
            self.assertEqual(denied["code"], "headless_cli_identity_changed")
            record.assert_not_called()
            returned = coordinator._take(service, {}, role, runtime, caller, "f" * 64, cli_identity=cli_identity)
            self.assertEqual(returned["run"]["approvedModelOverride"], {
                "model": model, "effort": "high", "cliIdentityDigest": cli_identity["cliIdentityDigest"],
            })
            self.assertEqual(returned["run"]["requestedModel"], model)
            self.assertEqual(returned["run"]["requestedEffort"], "high")
            record.assert_called_once()

    def test_antigravity_advertisement_requires_native_model_flag(self):
        probe = desktop.model_probe._parse_agy_catalog
        output = b"claude-sonnet-5-5-high\tClaude Sonnet\n"
        without_help = probe(output, b"")
        self.assertFalse(without_help["stale"])
        self.assertEqual(desktop._advertised_models({"antigravity": without_help}), ({}, {}, None))
        supported = probe(output, b"  --model  Model name\n  --effort  Reasoning (low|medium|high|xhigh|max)\n")
        self.assertEqual(desktop._advertised_models({"antigravity": supported}), (
            {"antigravity": ["claude-sonnet-5-5-high"]},
            {"antigravity": {"claude-sonnet-5-5-high": ["high"]}}, None,
        ))

    def test_dsh_headless_command_env_pins_and_session_readback(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            worktree = root / "attempts" / ("c" * 32)
            worktree.mkdir(parents=True)
            identity = directory_physical_identity(str(worktree))
            run = {"id": "d" * 64, "taskId": "task-dsh", "title": "dsh job", "scope": "project",
                   "taskRole": "edit", "workspace": str(worktree),
                   "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])]}

            dsh_dir = root / "DSH"
            cli = dsh_dir / "DeepSeek Harness.exe"
            asar = dsh_dir / "resources" / "app.asar"
            asar.parent.mkdir(parents=True)
            cli.write_bytes(b"pinned dsh electron host")
            asar.write_bytes(b"asar archive bytes")
            pin = {
                "path": str(cli),
                "sha256": hashlib.sha256(cli.read_bytes()).hexdigest(),
                "asarSha256": hashlib.sha256(asar.read_bytes()).hexdigest(), "version": "1.0",
            }

            before_env = dict(os.environ)
            with patch.dict(os.environ, {"NODE_OPTIONS": "--require evil.js", "ELECTRON_RUN_AS_NODE": "0"}):
                dsh_env = desktop._child_env("dsh")
                ag_env = desktop._child_env("antigravity")
                self.assertEqual(dsh_env["ELECTRON_RUN_AS_NODE"], "1")
                self.assertNotIn("NODE_OPTIONS", dsh_env)
                self.assertNotIn("ELECTRON_RUN_AS_NODE", ag_env)
                self.assertNotIn("NODE_OPTIONS", ag_env)
            self.assertEqual(dict(os.environ), before_env)

            ndjson = "\n".join([
                json.dumps({"type": "session", "sessionId": "session-dsh-1", "cwd": str(worktree)}),
                json.dumps({"type": "text", "text": "done"}),
                json.dumps({"type": "final", "sessionId": "session-dsh-1", "reason": {"kind": "completed"}, "text": "OK"}),
            ]).encode("utf-8")
            with patch.object(desktop, "run_headless_process",
                              return_value=HeadlessProcessResult("exited", 0, ndjson, b"")) as process:
                receipt = desktop.run_job("dsh", pin, root, run, threading.Event())
            self.assertEqual(receipt["outcome"], "completed")
            self.assertEqual(receipt["sessionSha256"], hashlib.sha256(b"session-dsh-1").hexdigest())
            argv, cwd = process.call_args.args
            self.assertEqual(cwd, worktree)
            self.assertEqual(argv[:2], [str(cli), "--expose-internals"])
            self.assertTrue(argv[2].endswith("cli.js"))
            self.assertIn("--profile", argv)
            self.assertEqual(argv[argv.index("--profile") + 1], "headless")
            self.assertIn("--json", argv)
            self.assertEqual(argv[argv.index("--approval-policy") + 1], "never")
            self.assertEqual(argv[-3:-1], ["--add-dir", str(worktree)])
            self.assertEqual(process.call_args.kwargs["env"]["ELECTRON_RUN_AS_NODE"], "1")

            # Murphy's Law negative pin checks
            asar.unlink()
            missing_asar = desktop.run_job("dsh", pin, root, run, threading.Event())
            self.assertEqual(missing_asar["outcome"], "launch_failed")
            self.assertEqual(missing_asar["reasonCode"], "cli_pin")
            asar.write_bytes(b"asar archive bytes")

            bad_asar_hash = desktop.run_job("dsh", {**pin, "asarSha256": "0" * 64}, root, run, threading.Event())
            self.assertEqual(bad_asar_hash["outcome"], "launch_failed")
            self.assertEqual(bad_asar_hash["reasonCode"], "cli_pin")

            bad_name = dsh_dir / "other.exe"
            bad_name.write_bytes(cli.read_bytes())
            wrong_exe = desktop.run_job("dsh", {"path": str(bad_name), "sha256": pin["sha256"]}, root, run, threading.Event())
            self.assertEqual(wrong_exe["reasonCode"], "cli_pin")

            wrong_sha = desktop.run_job("dsh", {"path": str(cli), "sha256": "0" * 64}, root, run, threading.Event())
            self.assertEqual(wrong_sha["reasonCode"], "cli_pin")

            # Negative session_id parses
            self.assertIsNone(desktop.session_id("dsh", json.dumps({"type": "text", "text": "OK"})))
            self.assertIsNone(desktop.session_id("dsh", json.dumps({"type": "final", "sessionId": "session-1", "reason": {"kind": "error"}})))
            self.assertIsNone(desktop.session_id("dsh", "\n".join([
                json.dumps({"type": "session", "sessionId": "session-a"}),
                json.dumps({"type": "final", "sessionId": "session-b", "reason": {"kind": "completed"}}),
            ])))

    def test_headless_coordinator_optional_dsh_initialize_runtime_and_approval(self):
        from trisession import approval as approval_mod

        with tempfile.TemporaryDirectory() as temp:
            cfg = Path(temp)
            secret = "e" * 64
            (cfg / "headless-runner.json").write_text(json.dumps({"credentialSha256": secret}), encoding="utf-8")
            svc_legacy = Mock()
            with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                coordinator.initialize(svc_legacy, {"production_mode": True, "service_sid": "S-1-5-18"}, cfg)
            self.assertEqual(svc_legacy._headless_runner_roles, ("antigravity", "kimicode"))
            svc_legacy._manual_runtime_for.return_value = None
            self.assertIsNone(coordinator._headless_runtime_for(svc_legacy, "dsh"))

            for bad_roles in (["antigravity"], ["antigravity", "kimicode", "kimiwork"], ["antigravity", "antigravity", "kimicode"]):
                (cfg / "headless-runner.json").write_text(
                    json.dumps({"credentialSha256": secret, "roles": bad_roles}), encoding="utf-8"
                )
                with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                    with self.assertRaises(ValueError):
                        coordinator.initialize(Mock(), {"production_mode": True, "service_sid": "S-1-5-18"}, cfg)

            (cfg / "headless-runner.json").write_text(
                json.dumps({"credentialSha256": secret, "roles": ["antigravity", "kimicode", "dsh", "opencode", "codex"]}),
                encoding="utf-8",
            )
            with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                svc_all = Mock()
                coordinator.initialize(svc_all, {"production_mode": True, "service_sid": "S-1-5-18"}, cfg)
                self.assertEqual(svc_all._headless_runner_roles, ("antigravity", "kimicode", "dsh", "opencode", "codex"))

            (cfg / "headless-runner.json").write_text(
                json.dumps({"credentialSha256": secret, "roles": ["antigravity", "kimicode", "dsh"]}),
                encoding="utf-8",
            )
            svc = Mock()
            svc._manual_runtime_for.return_value = None
            svc.binding.return_value = {"generation": "2"}
            mock_mcp_server = Mock()
            svc._load_coordinator_mcp_tool.return_value = (mock_mcp_server, "", {}, "")
            with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                coordinator.initialize(svc, {"production_mode": True, "service_sid": "S-1-5-18"}, cfg)
            self.assertEqual(svc._headless_runner_roles, ("antigravity", "kimicode", "dsh"))
            self.assertIsNotNone(coordinator.public_diagnostic("dsh", "dsh_headless_bridge_unavailable", {}))
            self.assertIsNotNone(coordinator.public_diagnostic("dsh", "headless_cli_exit_2", {}))

            rt = coordinator._headless_runtime_for(svc, "dsh")
            self.assertIsNotNone(rt)
            creds = rt.credentials()
            self.assertEqual(creds["connection_id"], "headless-dsh-g2")
            mock_srv = Mock(proof_db=cfg / "missing.sqlite")
            with patch.object(approval_mod, "register_connection") as reg_conn:
                rt._register_initial_connection(mock_srv)
            reg_conn.assert_called_once()
            self.assertIs(rt.server("caller", setup=True), mock_mcp_server)
            svc._load_coordinator_mcp_tool.assert_called_once_with(
                "list_mcp_tasks",
                {"endpoint_id": "dsh", "tool_args": {}},
                "caller",
                approval_setup=True,
                kimiwork_internal=False,
            )

    def test_dsh_headless_e2e_dispatch_claim_handback_and_external_connection_isolation(self):
        from copy import copy
        import sqlite3
        from tests import test_shared_task_start as start_fixture
        from trisession import shared_task_start as start
        from trisession.core import canonical, digest, utcnow
        from trisession.mcp_server import EndpointError, ToolServer

        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc = fixture.service
        parent = svc.store.db_path.parent.parent
        svc.store.root.rename(parent / "real")
        svc.store.root = parent / "real"
        svc.store.db_path = svc.store.root / "hub.sqlite3"
        config = parent / "config"
        (config / "mcp").mkdir(parents=True)
        workspace = parent / "dsh-ws"
        workspace.mkdir()
        worktree_parent = parent / "attempts"
        worktree_parent.mkdir()

        fixture.draft["plan"] = {
            "codex": fixture.draft["plan"]["codex"],
            "dsh": fixture.draft["plan"]["dsh"],
        }
        dep = fixture.deployment
        dep.update(
            production_mode=True,
            state_root=str(parent),
            service_sid="fixture-coordinator",
            attempt_worktree={"pilot_base": "0" * 40, "worktree_parent": str(worktree_parent)},
        )
        issuer = dep["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()

        broker_proof = digest("broker-secret")
        pub_cfg = {"credentialSha256": hashlib.sha256(broker_proof.encode()).hexdigest(), "roles": ["antigravity", "kimicode", "dsh"]}
        (config / "headless-runner.json").write_text(json.dumps(pub_cfg), encoding="utf-8")
        with patch("trisession.admin_auth.verify_protected_path", return_value=True):
            coordinator.initialize(svc, dep, config)
        self.assertEqual(svc._headless_runner_roles, ("antigravity", "kimicode", "dsh"))

        with svc.store.connect() as db:
            db.execute("UPDATE bindings SET workspace=?,account='fixture' WHERE role='codex'", (str(parent / "codex"),))
            db.execute(
                "INSERT INTO bindings(role,harness,host,session_id,account,workspace,host_version,"
                "transport,verified,verified_at,revoked_at,generation) VALUES ('dsh','dsh','dsh-desktop','fixture-dsh','fixture',?,"
                "'fixture','mcp-claim','1',?,'','1')",
                (str(workspace), utcnow()),
            )

        self.assertEqual(fixture.propose().get("state"), "pending")
        decision = fixture.decide(fixture.card())
        self.assertEqual(decision.get("state"), "committed", decision)
        task_id = decision["taskId"]

        proof_db = parent / "proof-dsh.sqlite3"
        proof_db.touch()
        (config / "mcp" / "dsh.json").write_text(json.dumps({
            "endpointId": "dsh", "hostType": "dsh", "sessionKey": "dsh", "sessionId": "fixture-dsh",
            "host": "dsh-desktop", "workspace": str(workspace), "roots": [str(workspace)],
            "allowedClientSids": [fixture.sid],
        }), encoding="utf-8")
        with patch.dict("os.environ", {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
            base_server = ToolServer(
                parent, config, "dsh", source="real", mode="native", proof_db=proof_db,
                expected_conv_digest=digest("dsh"), _coordinator_service=svc, _caller_token=fixture.medium,
            )

        # 1) Dispatch dsh in auto mode with manual_wake=True without calling DSH desktop worktree_idle
        att_dir = worktree_parent / ("e" * 32)
        att_dir.mkdir()
        phys = directory_physical_identity(str(att_dir))
        acl = Mock()
        attempt_row = {
            "task_id": task_id, "role": "dsh", "attempt_no": "1",
            "dispatch_id": f"{task_id}/dsh/a1", "delivery_id": "DEL-" + digest({"d": task_id})[:24],
            "target_host": "dsh-desktop", "target_session_id": "fixture-dsh", "binding_generation": "1",
            "target_workspace": str(att_dir), "target_workspace_real": phys["realPath"],
            "target_workspace_dev": str(phys["dev"]), "target_workspace_ino": str(phys["ino"]),
            "state": "manual_awaiting_claim", "write_state": "not_delivered",
            "worktree_json": canonical({"dispatch_mode": "manual_wake", "execution_origin": "headless_cli",
                                        "staging_repo": str(parent), "branch": "teamup/dsh-fixture", "base": "0" * 40}),
            "created_at": utcnow(), "updated_at": utcnow(),
        }
        with patch.object(svc, "_load_coordinator_mcp_tool", return_value=(copy(base_server), {}, {}, "")), \
             patch.object(svc, "_assert_pinned_worktree"), \
             patch.object(svc, "_worktree_validate", return_value={"staging_repo": str(parent), "branch": "teamup/dsh-fixture", "base": "0" * 40}), \
             patch.object(svc, "_manual_worktree_acl", return_value=(att_dir, acl, None)), \
             patch.object(svc, "_pin_attempt_worktree", side_effect=lambda att, _f: {**json.loads(att["worktree_json"]), "commit": digest("dsh-commit")[:40]}), \
             patch("trisession.admin_auth.verify_protected_path", return_value=True):
            # 1) Verify _execute_shared_pilot_step skips worktree_idle for manual_wake before dispatch
            svc.adapters.worktree_idle = Mock(side_effect=AssertionError("worktree_idle must not run for headless manual_wake"))
            svc._worktree_policy = Mock(return_value=({"staging_repo": str(parent), "worktree_parent": str(worktree_parent)}, acl))
            with patch("trisession.attempt_worktree._git", return_value=b"0" * 40), \
                 patch.object(svc, "dispatch", return_value={"ok": True, "outcomes": [{"ok": True, "role": "dsh"}]}) as dispatch_spy:
                busy_check = svc._execute_shared_pilot_step({
                    "op": "shared_pilot_step", "action": "dispatch", "task_id": task_id,
                    "step_id": "probe-skip-idle",
                    "payload": {"roles": ["dsh"], "isolated_retry": {"expected_attempt": 0, "base": "0" * 40, "manual_wake": True}},
                }, dep)
            self.assertTrue(busy_check.get("ok"), busy_check)
            svc.adapters.worktree_idle.assert_not_called()
            dispatch_spy.assert_called_once()

            svc.store.record(
                "fixture.dsh_headless_dispatch",
                rows={"attempts": attempt_row, "branches": svc._branch_put(task_id, "dsh", status="manual_awaiting_claim", current_attempt="1")},
                task_id=task_id, role="dsh",
            )

            # 2) Real headless_take runs ApprovalQueue.request + durable_link_guard + _claim_manual_worktree
            run_id = digest("dsh-run-1")
            take = svc.handle_coordinator_pipe_request({"op": "headless_take", "role": "dsh", "runnerProof": broker_proof, "runId": run_id}, fixture.medium)
            self.assertEqual(take["run"]["id"], run_id, take)
            self.assertEqual(svc.attempt(task_id, "dsh", 1)["state"], "claimed")

            # 3) External Medium IL caller trying to abuse headless-dsh-g1 credentials is blocked
            rt = coordinator._headless_runtime_for(svc, "dsh")
            creds = rt.credentials()
            self.assertNotIn(pub_cfg["credentialSha256"], json.dumps(creds))
            ext_srv = copy(base_server)
            ext_srv._protected_headless = False
            with self.assertRaises(DomainError):
                svc._approval_queue.connection(ext_srv, creds["connection_id"], creds["connection_proof"], "1")
            with self.assertRaises(DomainError):
                svc._approval_queue.request(ext_srv, tool="trisession_list_tasks", args={"taskId": task_id}, call_id="ext-1", **creds)
            with self.assertRaises(EndpointError):
                with sqlite3.connect(proof_db) as pconn:
                    ext_srv._verify_trusted_connection(pconn, eff_conn=creds["connection_id"], expected_gen="1", now=0.0, connection_proof=creds["connection_proof"])

            # 4) Real headless_finish seals, submits, and passes _verify_shared_handback
            (att_dir / "change.txt").write_text("dsh headless edit", encoding="utf-8")
            with patch("trisession.attempt_worktree._verify_tree_paths"), \
                 patch("trisession.attempt_worktree._worktree_metadata"), \
                 patch("trisession.attempt_worktree._git", return_value=b"change.txt\0"):
                finish = svc.handle_coordinator_pipe_request({
                    "op": "headless_finish", "role": "dsh", "runnerProof": broker_proof, "runId": run_id,
                    "result": {"outcome": "completed", "exitCode": 0, "outputSha256": digest("dsh-out"), "sessionSha256": digest("dsh-cli-sess")},
                }, fixture.medium)
            self.assertTrue(finish.get("ok"), finish)
            self.assertEqual(finish.get("state"), "accepted")
            handback = svc._attempt_receipt(task_id, "dsh", 1, "handback", "accepted")
            with svc.store.connect() as conn:
                conn.execute("BEGIN")
                svc._verify_shared_handback(conn, task_id, "dsh", svc.binding("dsh"), svc.attempt(task_id, "dsh", 1), handback)

            # 5) Subsequent task under strict after broker verification does NOT stall on advance() (calls verify_binding)
            with svc.store.connect() as conn:
                conn.execute("BEGIN")
                start.set_approval_policy(conn, "strict")
                conn.execute("COMMIT")
            svc._record(
                "fixture.finish_t1",
                rows={
                    "tasks": svc._task_put(task_id, status="accepted"),
                    "attempts": dict(svc.attempt(task_id, "dsh", 1), write_state="sealed", stop_state="confirmed", children_stop_state="confirmed"),
                    "branches": svc._branch_put(task_id, "dsh", status="reviewed", review_state="accepted"),
                },
                task_id=task_id,
                consume_proof=False,
            )
            fixture.draft["request_id"] = "start-" + ("b" * 32)
            self.assertEqual(fixture.propose().get("state"), "pending")
            strict_decision = fixture.decide(fixture.card())
            self.assertEqual(strict_decision.get("state"), "committed", strict_decision)
            svc._record("fixture.broker_refresh", rows={"bindings": dict(svc.binding("dsh"), evidence_json=canonical({"method": "protected-desktop-cli-broker"}))}, actor="codex", consume_proof=False)
            with patch.object(svc, "_execute_shared_pilot_step", return_value={"ok": False}) as step_spy:
                start.advance(svc, dep)
            self.assertTrue(any(c.args[0].get("action") == "verify_binding" and c.args[0].get("payload", {}).get("role") == "dsh" for c in step_spy.call_args_list), step_spy.call_args_list)

    def test_phase12_worker_session_reuse_prefix_fingerprint_and_verify_gate(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            worktree = root / "attempts" / ("e" * 32)
            worktree.mkdir(parents=True)
            identity = directory_physical_identity(str(worktree))
            base_run = {
                "id": "e" * 64,
                "taskId": "TASK-P12",
                "title": "Prefix & Reuse",
                "scope": "only src/trisession",
                "taskRole": "edit",
                "base": "f" * 40,
                "workspace": str(worktree),
                "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])],
            }

            self.assertIn("Non-interactive Team up job approved", desktop.WORKER_STATIC_PREFIX)
            self.assertIn("zero-context OpenCode CLI job approved", desktop.OPENCODE_STATIC_PREFIX)
            fp1 = desktop.prefix_fingerprint("antigravity", base_run)
            fp2 = desktop.prefix_fingerprint("antigravity", {**base_run, "attemptNo": 2})
            self.assertEqual(fp1, fp2)
            self.assertEqual(len(fp1), 64)
            scoped_run = {**base_run, "writePaths": ["src/worker.py"]}
            self.assertNotEqual(desktop.prefix_fingerprint("antigravity", scoped_run), fp1)
            scoped_command = desktop.command("antigravity", Path("agy.exe"), worktree, scoped_run)
            self.assertIn('"writePaths":["src/worker.py"]', scoped_command[2])

            ag_cli = root / desktop.CLI_PATHS["antigravity"]
            kc_cli = root / desktop.CLI_PATHS["kimicode"]
            ag_cli.parent.mkdir(parents=True, exist_ok=True)
            kc_cli.parent.mkdir(parents=True, exist_ok=True)
            ag_cli.write_bytes(b"pinned agy")
            kc_cli.write_bytes(b"pinned kimi")
            ag_pin = {"path": str(ag_cli), "sha256": hashlib.sha256(ag_cli.read_bytes()).hexdigest(), "version": "1.0"}
            kc_pin = {"path": str(kc_cli), "sha256": hashlib.sha256(kc_cli.read_bytes()).hexdigest(), "version": "1.0"}

            # command() places --conversation / --session BEFORE --add-dir, preserving trailing [--add-dir, workspace]
            ag_cmd = desktop.command("antigravity", ag_cli, worktree, {**base_run, "resumeSessionId": "ag-s1", "resumeTaskId": "TASK-P12", "resumeWorkspace": str(worktree)})
            self.assertIn("--conversation", ag_cmd)
            self.assertEqual(ag_cmd[ag_cmd.index("--conversation") + 1], "ag-s1")
            self.assertEqual(ag_cmd[-2:], ["--add-dir", str(worktree)])

            kc_cmd = desktop.command("kimicode", kc_cli, worktree, {**base_run, "resumeSessionId": "kc-s1", "resumeTaskId": "TASK-P12", "resumeWorkspace": str(worktree)})
            self.assertIn("--session", kc_cmd)
            self.assertEqual(kc_cmd[kc_cmd.index("--session") + 1], "kc-s1")
            self.assertEqual(kc_cmd[-2:], ["--add-dir", str(worktree)])

            # Unsafe session ID (including leading dash) is ignored cleanly
            for unsafe_sid in ("bad;sid", "--inject-flag"):
                bad_cmd = desktop.command("antigravity", ag_cli, worktree, {**base_run, "resumeSessionId": unsafe_sid, "resumeTaskId": "TASK-P12"})
                self.assertNotIn("--conversation", bad_cmd)

            # run_job executes lease verifyMaterial ZERO staging.git reads + supports within-lease multi-turn rework
            session_cache = {}
            verify_mat = {
                "configSha256": "1" * 64,
                "minRequired": 1,
                "checks": [{"name": "c1", "command": ["python", "-V"], "timeoutSec": 5.0, "required": True}],
            }
            mat_run = {**base_run, "verifyMaterial": verify_mat, "maxReworkTurns": 3, "remainingSeconds": 300.0}
            ag_out = json.dumps({"status": "SUCCESS", "conversation_id": "ag-s-new"}).encode("utf-8")
            # Simulate production staging.git ACL denial by ensuring run_frozen_verify_hooks is NEVER called!
            with patch.object(Path, "home", return_value=root), \
                 patch.object(desktop.verify_hooks, "run_frozen_verify_hooks", side_effect=AssertionError("staging.git ACL denied")), \
                 patch.object(desktop, "run_headless_process", return_value=HeadlessProcessResult("exited", 0, ag_out, b"")) as proc_spy, \
                 patch.object(
                     desktop.verify_hooks,
                     "run_lease_verify_hooks",
                     return_value={
                         "configured": True, "ok": True, "passed": True, "blockedHandback": False,
                         "reasonCode": "", "configSha256": "1" * 64, "passedCount": 2, "requiredPassedCount": 1, "failedSummary": "",
                     },
                 ):
                # Even without verifyMaterial (base without checks), zero staging.git read happens
                r_nomat = desktop.run_job("antigravity", ag_pin, root, base_run, threading.Event(), session_cache=session_cache)
                self.assertEqual(r_nomat["outcome"], "completed")
                self.assertNotIn("verifyConfigSha256", r_nomat)

                # With verifyMaterial: passes & attaches 5-tuple attestation
                simulated_clock = [desktop.time.monotonic()]
                hook = desktop.verify_hooks.run_lease_verify_hooks
                def model_call(*_args, **_kwargs):
                    simulated_clock[0] += 1.25
                    return proc_spy.return_value
                def verify_call(*_args, **_kwargs):
                    simulated_clock[0] += 90.0
                    return hook.return_value

                with patch.object(desktop.time, "monotonic", side_effect=lambda: simulated_clock[0]), \
                        patch.object(proc_spy, "side_effect", model_call), patch.object(hook, "side_effect", verify_call):
                    r1 = desktop.run_job("antigravity", ag_pin, root, mat_run, threading.Event(), session_cache=session_cache)
                self.assertEqual(r1["outcome"], "completed")
                self.assertEqual(r1["runtimeMs"], 1250)
                self.assertEqual(r1["verifyConfigSha256"], "1" * 64)
                self.assertEqual(r1["verifyPassedCount"], 2)
                self.assertEqual(r1["verifyRequiredPassed"], 1)
                self.assertEqual(r1["verifyRunId"], base_run["id"])
                self.assertTrue(re.fullmatch(r"[a-f0-9]{64}", r1["verifyWorktreeSha256"]))
                saved = dict(session_cache["antigravity"])
                self.assertEqual(round(saved.pop("contextRatio") * 1000), r1["contextRatioMilli"])
                self.assertEqual(saved, {
                    "taskId": "TASK-P12", "sessionId": "ag-s-new", "turns": 2,
                    "workspace": str(worktree), "workspaceIdentity": base_run["workspaceIdentity"],
                })

                # Different task clears prior session_cache entry and does NOT inject --conversation
                other_task_run = {**base_run, "taskId": "TASK-OTHER"}
                desktop.run_job("antigravity", ag_pin, root, other_task_run, threading.Event(), session_cache=session_cache)
                argv3 = proc_spy.call_args_list[2].args[0]
                self.assertNotIn("--conversation", argv3)

            # Within-lease multi-turn rework: Turn 1 fails verify -> Turn 2 reuses --conversation with feedback & passes!
            ag_t1 = json.dumps({"status": "SUCCESS", "conversation_id": "ag-rw-1", "usage": {"context_ratio": 0.25}}).encode("utf-8")
            ag_t2 = json.dumps({"status": "SUCCESS", "conversation_id": "ag-rw-1", "usage": {"context_ratio": 0.45}}).encode("utf-8")
            with patch.object(Path, "home", return_value=root), \
                 patch.object(desktop, "run_headless_process", side_effect=[
                     HeadlessProcessResult("exited", 0, ag_t1, b""),
                     HeadlessProcessResult("exited", 0, ag_t2, b""),
                 ]) as rework_proc, \
                 patch.object(desktop.verify_hooks, "run_lease_verify_hooks", side_effect=[
                     {"configured": True, "ok": False, "passed": False, "blockedHandback": True, "reasonCode": "verify_hook_failed", "configSha256": "1" * 64, "passedCount": 0, "requiredPassedCount": 0, "failedSummary": "c1 failed"},
                     {"configured": True, "ok": True, "passed": True, "blockedHandback": False, "reasonCode": "", "configSha256": "1" * 64, "passedCount": 1, "requiredPassedCount": 1, "failedSummary": ""},
                 ]):
                rework_rcp = desktop.run_job("antigravity", ag_pin, root, mat_run, threading.Event())
            self.assertEqual(rework_rcp["outcome"], "completed")
            self.assertEqual(rework_rcp["reworkTurns"], 2)
            self.assertEqual(rework_rcp["sessionReusedCount"], 1)
            self.assertEqual(rework_rcp["sessionResetCount"], 0)
            self.assertEqual(rework_rcp["contextRatioMilli"], 450)
            rw_argv2 = rework_proc.call_args_list[1].args[0]
            self.assertIn("--conversation", rw_argv2)
            self.assertEqual(rw_argv2[rw_argv2.index("--conversation") + 1], "ag-rw-1")
            self.assertIn("[VERIFY_REWORK_FEEDBACK]", rw_argv2[rw_argv2.index("--print") + 1])

            # A plain exception launching the next turn must not reuse the first turn's reason.
            with patch.object(Path, "home", return_value=root), \
                 patch.object(desktop, "run_headless_process", side_effect=[
                     HeadlessProcessResult("exited", 0, ag_t1, b""), OSError("private spawn exception"),
                 ]), \
                 patch.object(desktop.verify_hooks, "run_lease_verify_hooks", return_value={
                     "configured": True, "blockedHandback": True, "reasonCode": "verify_hook_failed",
                 }):
                failed = desktop.run_job("antigravity", ag_pin, root, mat_run, threading.Event())
            self.assertTrue(coordinator._result_valid(failed), failed)
            self.assertEqual((failed["outcome"], failed["reasonCode"]), ("launch_failed", "spawn_error"))

            # When contextRatio >= 0.70 on Turn 1, Turn 2 RESETS fresh session (no --conversation)
            ag_high = json.dumps({"status": "SUCCESS", "conversation_id": "ag-hi-1", "usage": {"context_ratio": 0.75}}).encode("utf-8")
            ag_fresh = json.dumps({"status": "SUCCESS", "conversation_id": "ag-fresh-2", "usage": {"context_ratio": 0.20}}).encode("utf-8")
            with patch.object(Path, "home", return_value=root), \
                 patch.object(desktop, "run_headless_process", side_effect=[
                     HeadlessProcessResult("exited", 0, ag_high, b""),
                     HeadlessProcessResult("exited", 0, ag_fresh, b""),
                 ]) as reset_proc, \
                 patch.object(desktop.verify_hooks, "run_lease_verify_hooks", side_effect=[
                     {"configured": True, "ok": False, "passed": False, "blockedHandback": True, "reasonCode": "verify_hook_failed", "configSha256": "1" * 64, "passedCount": 0, "requiredPassedCount": 0, "failedSummary": "c1 failed"},
                     {"configured": True, "ok": True, "passed": True, "blockedHandback": False, "reasonCode": "", "configSha256": "1" * 64, "passedCount": 1, "requiredPassedCount": 1, "failedSummary": ""},
                 ]):
                reset_rcp = desktop.run_job("antigravity", ag_pin, root, mat_run, threading.Event())
            self.assertEqual(reset_rcp["outcome"], "completed")
            self.assertEqual(reset_rcp["reworkTurns"], 2)
            self.assertEqual(reset_rcp["sessionReusedCount"], 0)
            self.assertEqual(reset_rcp["sessionResetCount"], 1)
            self.assertNotIn("--conversation", reset_proc.call_args_list[1].args[0])

            # Single-turn lease verify failure blocks completion and clears cache
            session_cache["kimicode"] = {"taskId": "TASK-P12", "sessionId": "kc-old", "turns": 1}
            kc_out = ("\n".join([
                json.dumps({"role": "assistant", "content": "Done"}),
                json.dumps({"type": "session.resume_hint", "session_id": "kc-s2"}),
            ])).encode("utf-8")
            with patch.object(Path, "home", return_value=root), \
                 patch.object(desktop, "run_headless_process", return_value=HeadlessProcessResult("exited", 0, kc_out, b"")), \
                 patch.object(desktop.verify_hooks, "run_lease_verify_hooks", return_value={"configured": True, "ok": False, "passed": False, "blockedHandback": True, "reasonCode": "verify_hook_failed", "configSha256": "2" * 64, "passedCount": 0, "requiredPassedCount": 0, "failedSummary": "c1 failed"}):
                failed_receipt = desktop.run_job("kimicode", kc_pin, root, {**base_run, "verifyMaterial": verify_mat, "maxReworkTurns": 1}, threading.Event(), session_cache=session_cache)
            self.assertEqual(failed_receipt["outcome"], "cli_failed")
            self.assertEqual(failed_receipt["reasonCode"], "verify_hook_failed")
            self.assertEqual(failed_receipt["sessionSha256"], "")
            self.assertNotIn("verifyConfigSha256", failed_receipt)
            self.assertNotIn("kimicode", session_cache)

    def test_group1_invalid_verify_config_blocks_before_claim_activation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            attempt_ws = root / "attempts" / ("a" * 32)
            attempt_ws.mkdir(parents=True)
            staging_repo = root / "missing_repo"
            task_id = "T-20261201-000001-abcdef"
            attempt = {
                "task_id": task_id,
                "role": "antigravity",
                "attempt_no": "1",
                "state": "manual_awaiting_claim",
                "target_workspace": str(attempt_ws),
                "target_workspace_dev": "1",
                "target_workspace_ino": "2",
                "worktree_json": json.dumps({
                    "execution_origin": "headless_cli",
                    "staging_repo": str(staging_repo),
                    "base": "a" * 40,
                }),
                "native_delivery_json": "",
            }
            service = Mock()
            service.binding.return_value = {"generation": "1"}
            service.branch.return_value = {"task_role": "worker", "pause_state": "", "pause_reason": "", "blocker": "", "current_attempt": "1"}
            service.branch_pause_reason.return_value = ""
            service.attempt.return_value = attempt
            service.store.rows.return_value = [attempt]
            service._manual_runtime_for.return_value = None
            service._headless_runner_roles = ("antigravity",)
            service._headless_runner_live = {}
            runtime = Mock()
            caller = Mock(session_id=5)
            deployment = {}

            with patch.object(coordinator, "_binding_fresh", return_value=True), \
                 patch.object(coordinator, "_active", return_value=True), \
                 patch.object(coordinator, "_run_tool") as run_tool_spy, \
                 patch.object(coordinator, "_record", side_effect=lambda _s, att, lease, _ev: dict(att, native_delivery_json=json.dumps(lease))), \
                 patch.object(coordinator, "_emit_event") as emit_spy:
                with self.assertRaises(DomainError) as err:
                    coordinator._take(service, deployment, "antigravity", runtime, caller, "1" * 64)
            self.assertEqual(err.exception.code, "verify_hook_config_invalid")
            run_tool_spy.assert_not_called()
            service._hold_manual_worktree.assert_called_once()
            self.assertEqual(service._hold_manual_worktree.call_args.kwargs.get("reason_code"), "verify_hook_config_invalid")
            emit_spy.assert_called_once()
            self.assertEqual(emit_spy.call_args.kwargs.get("kind"), "worker_blocked")

    def test_group2_lease_expiry_during_hash_and_pin_rejects_and_seals(self):
        from trisession.attempt_worktree import _git_binary, create_worktree
        from trisession.core import Service
        from trisession.verify_hooks import compute_worktree_content_sha256, declarative_config_info

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            repo = root / "staging.git"
            seed = root / "seed"
            seed.mkdir()
            git_exe = _git_binary()
            subprocess.run([git_exe, "init", "--bare", "-q", str(repo)], check=True, capture_output=True)
            subprocess.run([git_exe, "init", "-q", str(seed)], check=True, capture_output=True)
            (seed / "teamup-verify.json").write_text(
                json.dumps({"checks": [{"name": "ok", "command": [sys.executable, "-V"], "timeout_sec": 5}]}),
                encoding="utf-8",
            )
            (seed / "app.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run([git_exe, "add", "."], cwd=seed, check=True, capture_output=True)
            subprocess.run([git_exe, "-c", "user.name=Tester", "-c", "user.email=tester@localhost", "commit", "-qm", "init"], cwd=seed, check=True, capture_output=True)
            base_oid = subprocess.run([git_exe, "rev-parse", "HEAD"], cwd=seed, check=True, capture_output=True).stdout.decode().strip()
            subprocess.run([git_exe, "push", "-q", str(repo), "HEAD:refs/heads/main"], cwd=seed, check=True, capture_output=True)

            wt = root / "attempts" / ("b" * 32)
            wt.parent.mkdir(parents=True, exist_ok=True)
            branch = "teamup/test/antigravity/a1"
            create_worktree(repo, wt, branch, base_oid)
            (wt / "app.txt").write_text("v2\n", encoding="utf-8")

            decl_sha, min_req = declarative_config_info(repo, base_oid)
            wt_sha = compute_worktree_content_sha256(wt)
            run_id = "2" * 64
            base_time = 2000000.0
            deadline = base_time + 10.0

            proof_plain = "3" * 64
            proof_sha = hashlib.sha256(proof_plain.encode()).hexdigest()

            class _MemStore:
                def __init__(self, row):
                    self.row_data = row
                def lock(self):
                    return threading.RLock()
                def rows(self, tbl, **flt):
                    return [dict(self.row_data)] if tbl == "attempts" and flt.get("role") == "antigravity" else []
                def connect(self):
                    from contextlib import nullcontext
                    return nullcontext(None)

            lease = {
                "source": "headless_cli_job",
                "state": "issued",
                "run": run_id,
                "desktopSession": 7,
                "deadline": deadline,
            }
            attempt = {
                "task_id": "T-20261201-000002-abcdef",
                "role": "antigravity",
                "attempt_no": "1",
                "state": "claimed",
                "target_workspace": str(wt),
                "target_workspace_dev": "1",
                "target_workspace_ino": "2",
                "worktree_json": json.dumps({
                    "execution_origin": "headless_cli",
                    "staging_repo": str(repo),
                    "branch": branch,
                    "base": base_oid,
                }),
                "native_delivery_json": json.dumps(lease),
            }
            acl_mock = Mock()
            acl_mock.seal.return_value = None
            acl_mock.verify.return_value = None
            svc = Mock()
            svc.store = _MemStore(attempt)
            svc.op_lock = threading.RLock()
            svc._headless_runner_roles = ("antigravity",)
            svc._headless_runner_credential_sha = proof_sha
            svc._medium_dsh_sid = "S-1-5-21-1"
            svc._headless_runner_live = {}
            svc.attempt.side_effect = lambda *_a: dict(svc.store.row_data)
            svc.branch.return_value = {"current_attempt": "1", "task_role": "worker"}
            svc.branch_pause_reason.return_value = ""
            svc._manual_worktree_acl.return_value = (wt, acl_mock, (1, 2))
            svc._worktree_validate.return_value = {
                "staging_repo": str(repo), "branch": branch, "base": base_oid, "execution_origin": "headless_cli",
            }
            svc._load_deployment.return_value = ({"id": "d1"}, {})
            svc._current_desktop_session.return_value = 7
            svc._attempt_receipt.side_effect = lambda _t, _r, _a, kind, _s: {"receipt_id": "CLM-1"} if kind == "claim" else None

            def rec_side(_ev, *, rows, **_kw):
                att_upd = rows.get("attempts")
                if att_upd:
                    svc.store.row_data = dict(att_upd)
                return dict(svc.store.row_data)

            def hold_side(att, *, reason_code=""):
                svc.store.row_data = dict(att, state="needs_verification", write_state="unknown")
                return True

            svc._record.side_effect = rec_side
            svc._hold_manual_worktree.side_effect = hold_side

            result = {
                "outcome": "completed",
                "reasonCode": "completed",
                "exitCode": 0,
                "outputSha256": "a" * 64,
                "sessionSha256": "b" * 64,
                "verifyRunId": run_id,
                "verifyConfigSha256": decl_sha,
                "verifyPassedCount": min_req,
                "verifyRequiredPassed": min_req,
                "verifyWorktreeSha256": wt_sha,
            }
            req = {"op": "headless_finish", "role": "antigravity", "runnerProof": proof_plain, "runId": run_id, "result": result}
            caller = Mock(session_id=7)

            # (a) Enter before deadline, cross deadline DURING compute_worktree_content_sha256 in _finish -> rejected as overdue & held
            clock = {"t": deadline - 1.0}
            real_hash = compute_worktree_content_sha256

            def hash_crossing_deadline(*a, **kw):
                clock["t"] = deadline + 5.0
                return real_hash(*a, **kw)

            with patch.object(coordinator, "enabled", return_value=True), \
                 patch.object(coordinator, "require_medium_dsh"), \
                 patch.object(coordinator, "_require_approved_plan", return_value=(("antigravity",), "auto")), \
                 patch.object(coordinator, "_headless_runtime_for", return_value=Mock(server=Mock(return_value=Mock()))), \
                 patch.object(coordinator, "_run_tool") as tool_spy, \
                 patch("trisession.headless_coordinator.time.time", side_effect=lambda: clock["t"]), \
                 patch("trisession.verify_hooks.time.time", side_effect=lambda: clock["t"]), \
                 patch("trisession.verify_hooks.compute_worktree_content_sha256", side_effect=hash_crossing_deadline):
                resp = coordinator.handle(svc, req, caller)

            self.assertEqual(resp, {"ok": False, "code": "headless_result_overdue"})
            tool_spy.assert_not_called()
            acl_mock.seal.assert_called()
            self.assertEqual(svc.store.row_data["state"], "needs_verification")
            self.assertEqual(svc._hold_manual_worktree.call_args.kwargs.get("reason_code"), "headless_result_overdue")

            # (b) Seal failure inside _finish -> blocked as headless_seal_unverified & held
            svc.store.row_data = dict(attempt)
            acl_mock.seal.side_effect = [OSError("handle busy"), None]
            with patch.object(coordinator, "enabled", return_value=True), \
                 patch.object(coordinator, "require_medium_dsh"), \
                 patch.object(coordinator, "_require_approved_plan", return_value=(("antigravity",), "auto")), \
                 patch.object(coordinator, "_headless_runtime_for", return_value=Mock(server=Mock(return_value=Mock()))), \
                 patch.object(coordinator, "_run_tool") as tool_spy2, \
                 patch("trisession.headless_coordinator.time.time", return_value=deadline - 5.0):
                resp_seal = coordinator.handle(svc, req, caller)
            self.assertFalse(resp_seal["ok"])
            self.assertNotEqual(resp_seal.get("code"), "accepted")
            tool_spy2.assert_not_called()
            self.assertEqual(svc.store.row_data["state"], "needs_verification")
            self.assertEqual(svc._hold_manual_worktree.call_args.kwargs.get("reason_code"), "headless_seal_unverified")

            # (c) Coordinator core._pin_attempt_worktree crosses deadline during sha256 -> rejects with headless_result_overdue
            broker_rel = coordinator.pin_material({**attempt, "native_delivery_json": json.dumps({**lease, "state": "finished", "pathsSha256": "c" * 64, "result": result})})[0]
            (wt / broker_rel).write_text("{}", encoding="utf-8")
            clock2 = {"t": deadline - 1.0}

            def pin_hash_crossing(*a, **kw):
                clock2["t"] = deadline + 5.0
                return real_hash(*a, **kw)

            class _RealPinStub:
                source = "real"
                control_role = "codex"
                _production_mode = True
                _shared_ledger_test = True
                def _worktree_validate(self_s, _att):
                    return {"staging_repo": str(repo), "branch": branch, "base": base_oid, "execution_origin": "headless_cli"}
                def _worktree_policy(self_s, _meta, saved=True):
                    return {}, None
                def _attempt_receipt(self_s, *_a):
                    return {"receipt_id": "CLM-1"}
                def _assert_isolated_lock(self_s, _att):
                    return None
                def _check_exclusive_paths(self_s, *_a, **_kw):
                    return None
                def _protected_headless_artifact_paths(self_s, _att, _root):
                    return set()
                def _branch_put(self_s, task_id, role, **kw):
                    return {"task_id": task_id, "role": role, **kw}
                def _record(self_s, *_a, **_kw):
                    return None

            from trisession.core import digest
            changed_sha = digest(["app.txt"])
            pin_att = {
                **attempt,
                "native_delivery_json": json.dumps({**lease, "state": "finished", "pathsSha256": changed_sha, "result": result}),
            }
            pin_items = [
                {"path": str(wt / broker_rel), "sha256": hashlib.sha256((wt / broker_rel).read_bytes()).hexdigest()},
            ]
            with patch("trisession.core.time.time", side_effect=lambda: clock2["t"]), \
                 patch("trisession.verify_hooks.time.time", side_effect=lambda: clock2["t"]), \
                 patch("trisession.verify_hooks.compute_worktree_content_sha256", side_effect=pin_hash_crossing):
                with self.assertRaises(DomainError) as pin_err:
                    Service._pin_attempt_worktree(_RealPinStub(), pin_att, pin_items)
            self.assertEqual(pin_err.exception.code, "headless_result_overdue")
            self.assertLessEqual(coordinator._lease_remaining_sec({"deadline": float("nan")}), 0.0)
            self.assertLessEqual(coordinator._lease_remaining_sec({"deadline": float("inf")}), 0.0)

    def test_resume_never_replays_work_or_an_ambiguous_exit(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            workspace = root / "attempts" / ("a" * 32)
            workspace.mkdir(parents=True)
            identity = directory_physical_identity(str(workspace))
            run = {"id": "b" * 64, "taskId": "T-A", "workspace": str(workspace),
                   "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])]}
            record = {"workspace": str(workspace), "workspaceIdentity": run["workspaceIdentity"],
                      "taskId": "T-A", "sessionId": "session-abc", "turns": 1, "contextRatio": 0.25}
            for label, code, out, err, mutate in (
                ("exit zero", 0, b"{}", b"session expired", False),
                ("progress", 1, b"started", b"session expired", False),
                ("unrelated error", 1, b"", b"write failed: session expired", False),
                ("changed bytes", 1, b"", b"session expired", True),
            ):
                def launch(*args, **kwargs):
                    if mutate:
                        (workspace / "ignored.bin").write_bytes(b"output")
                    return HeadlessProcessResult("exited", code, out, err)
                with self.subTest(label=label), patch.object(desktop, "verified_cli", return_value=fixture_cli("agy")), \
                        patch.object(desktop, "run_headless_process", side_effect=launch) as process:
                    result = desktop.run_job("antigravity", {}, root, run, threading.Event(),
                                             session_cache={"antigravity": dict(record)})
                    self.assertEqual(result["outcome"], "cli_failed")
                    self.assertIn("--conversation", process.call_args.args[0])
                    self.assertEqual(process.call_count, 1)
            stopped = threading.Event()
            make_command = desktop.command
            def command_for_retry(*args, **kwargs):
                if process.call_count:
                    stopped.set()
                return make_command(*args, **kwargs)
            with patch.object(desktop, "verified_cli", return_value=fixture_cli("agy")), \
                    patch.object(desktop, "command", side_effect=command_for_retry), \
                    patch.object(desktop, "run_headless_process",
                                 return_value=HeadlessProcessResult("exited", 1, b"", b"session expired")) as process:
                receipt = desktop.run_job("antigravity", {}, root, run, stopped,
                                          session_cache={"antigravity": dict(record)})
                self.assertEqual(process.call_count, 1)
                self.assertEqual(receipt["outcome"], "cancelled")

            for change, changed_record in (
                ({"initialContextRatio": .95}, {}), ({"contextRatio": .70}, {}),
                ({}, {"contextRatio": .80}), ({"taskId": "T-B"}, {}),
                ({}, {"workspaceIdentity": ["other", "directory"]}),
            ):
                with self.subTest(change=change, cached=changed_record), \
                        patch.object(desktop, "verified_cli", return_value=fixture_cli("agy")), \
                        patch.object(desktop, "run_headless_process",
                                     return_value=HeadlessProcessResult("exited", 1, b"", b"session expired")) as process:
                    desktop.run_job("antigravity", {}, root, {**run, **change, "resumeSessionId": "foreign"},
                                    threading.Event(), session_cache={"antigravity": {**record, **changed_record}})
                    self.assertEqual(process.call_count, 1)
                    self.assertNotIn("--conversation", process.call_args.args[0])

    def test_five_cli_roles_resume_and_health_probe(self):
        self.assertEqual(coordinator.ALL_ROLES, ("antigravity", "kimicode", "dsh", "opencode", "codex"))
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            worktree = root / "attempts" / ("9" * 32)
            worktree.mkdir(parents=True)
            identity = directory_physical_identity(str(worktree))

            prog_files = root / "Program Files"
            codex_exe = prog_files / "WindowsApps" / "OpenAI.Codex_26.1120.0.0_x64__2p2nqsd0c76g0" / "app" / "resources" / "codex.exe"
            codex_exe.parent.mkdir(parents=True)
            codex_exe.write_bytes(b"pinned codex cli bytes")
            oc_exe = root / desktop.OPT_IN_ALT_PATHS["opencode"][1]
            oc_exe.parent.mkdir(parents=True)
            oc_exe.write_bytes(b"pinned opencode cli bytes")
            ag_exe = root / desktop.CLI_PATHS["antigravity"]
            ag_exe.parent.mkdir(parents=True)
            ag_exe.write_bytes(b"pinned agy cli")
            kc_exe = root / desktop.CLI_PATHS["kimicode"]
            kc_exe.parent.mkdir(parents=True)
            kc_exe.write_bytes(b"pinned kimi cli")
            dsh_exe = root / "DSH" / "DeepSeek Harness.exe"
            dsh_asar = dsh_exe.parent / "resources" / "app.asar"
            dsh_asar.parent.mkdir(parents=True)
            dsh_exe.write_bytes(b"pinned dsh cli")
            dsh_asar.write_bytes(b"pinned dsh asar")

            cfg = {
                "cli": {
                    "antigravity": {"path": str(ag_exe), "sha256": hashlib.sha256(ag_exe.read_bytes()).hexdigest(), "version": "1.5.20"},
                    "kimicode": {"path": str(kc_exe), "sha256": hashlib.sha256(kc_exe.read_bytes()).hexdigest(), "version": "2.8.1"},
                    "dsh": {"path": str(dsh_exe), "sha256": hashlib.sha256(dsh_exe.read_bytes()).hexdigest(),
                            "asarSha256": hashlib.sha256(dsh_asar.read_bytes()).hexdigest(), "version": "0.2.2"},
                    "opencode": {"path": str(oc_exe), "sha256": hashlib.sha256(oc_exe.read_bytes()).hexdigest(), "version": "2.4.2"},
                    "codex": {"path": str(codex_exe), "sha256": hashlib.sha256(codex_exe.read_bytes()).hexdigest(), "version": "26.1120"},
                }
            }
            self.enterContext(patch("trisession.cli_trust._registered_codex", return_value=codex_exe))
            from trisession.cli_trust import _hold_file

            self.enterContext(patch("trisession.cli_trust._hold_registered_codex",
                                    side_effect=lambda path, _public: _hold_file(path)))
            self.enterContext(patch("trisession.cli_authenticode.verify_cli_publisher",
                                    return_value="synthetic Codex publisher"))
            health_path = root / "cli-health.json"
            with patch.object(Path, "home", return_value=root), \
                 patch.dict(os.environ, {"ProgramFiles": str(prog_files)}):
                health = desktop.probe_configured_clis(cfg, deployment_id="DEP-SIX-PROD-62b3fb19", health_path=health_path)
            self.assertEqual(health["cliCount"], 5)
            self.assertEqual(health["verifiedCount"], 5)
            self.assertNotIn("onlineCount", health)
            self.assertTrue(
                all(
                    v["pinVerified"] and v["availability"] == "pin_verified_on_demand" and "online" not in v
                    for v in health["roles"].values()
                )
            )
            self.assertEqual(json.loads(health_path.read_text(encoding="utf-8"))["verifiedCount"], 5)

            run = {"id": "a" * 64, "taskId": "TASK-5CLI", "title": "5cli", "scope": "s",
                   "taskRole": "edit", "workspace": str(worktree),
                   "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])]}
            # Fresh + Resume commands for codex, opencode, dsh; leading '-' blocked
            argv_codex_1 = desktop.command("codex", codex_exe, worktree, run)
            self.assertEqual(argv_codex_1[:4], [str(codex_exe), "exec", "--json", "-s"])
            argv_codex_2 = desktop.command("codex", codex_exe, worktree, {
                **run, "resumeSessionId": "thread-1234", "resumeTaskId": "TASK-5CLI", "resumeWorkspace": str(worktree), "resumeTurns": 1, "contextRatio": 0.2,
            })
            self.assertEqual(
                argv_codex_2[:7],
                [str(codex_exe), "exec", "resume", "--json", "--skip-git-repo-check",
                 "-c", 'sandbox_mode="workspace-write"'],
            )
            self.assertEqual(argv_codex_2[-2], "thread-1234")
            for argv in (argv_codex_1, argv_codex_2):
                self.assertIn('windows.sandbox="mxc"', argv)
                self.assertIn('sandbox_workspace_write.writable_roots=[]', argv)
                self.assertIn('approval_policy="never"', argv)
                self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
            argv_oc_2 = desktop.command("opencode", oc_exe, worktree, {
                **run, "resumeSessionId": "ses_oc_99", "resumeTaskId": "TASK-5CLI", "resumeWorkspace": str(worktree), "resumeTurns": 1,
            })
            self.assertEqual(argv_oc_2[-3:-1], ["--session", "ses_oc_99"])
            argv_dsh_2 = desktop.command("dsh", dsh_exe, worktree, {
                **run, "resumeSessionId": "session-dsh-9", "resumeTaskId": "TASK-5CLI", "resumeWorkspace": str(worktree), "resumeTurns": 1,
            })
            self.assertEqual(argv_dsh_2[-3:-1], ["--session-id", "session-dsh-9"])
            # Unsafe leading '-' session id ignored
            self.assertEqual(desktop._valid_resume_session_id("codex", {**run, "resumeSessionId": "--evil", "resumeTaskId": "TASK-5CLI"}), "")

            codex_out = "\n".join([
                json.dumps({"type": "thread.started", "thread_id": "thr-abc-123"}),
                json.dumps({"type": "turn.completed"}),
            ]).encode("utf-8")
            with patch.object(Path, "home", return_value=root), \
                 patch.dict(os.environ, {"ProgramFiles": str(prog_files)}), \
                 patch.object(desktop, "run_headless_process", return_value=HeadlessProcessResult("exited", 0, codex_out, b"")) as launch:
                session_cache = {}
                rec = desktop.run_job("codex", cfg["cli"]["codex"], root, run, threading.Event(), allow_opt_in=True, session_cache=session_cache)
            self.assertTrue(launch.call_args.kwargs["use_default_desktop"])
            self.assertEqual(rec["outcome"], "completed")
            self.assertEqual(session_cache["codex"]["sessionId"], "thr-abc-123")

            # Noisy non-JSON stdout warning line must not break session_id parsing
            noisy_codex_out = "WARNING: harmless banner\n" + codex_out.decode("utf-8")
            self.assertEqual(desktop.session_id("codex", noisy_codex_out), "thr-abc-123")

            # Stale cached resume fails Turn 1 -> retries Turn 1 once fresh without resumeSessionId
            calls = []
            def fail_resume_then_ok(argv, *_a, **_kw):
                calls.append(list(argv))
                if "resume" in argv:
                    return HeadlessProcessResult("exited", 1, b"", b"thread expired")
                return HeadlessProcessResult("exited", 0, codex_out, b"")

            with patch.object(Path, "home", return_value=root), \
                 patch.dict(os.environ, {"ProgramFiles": str(prog_files)}), \
                 patch.object(desktop, "run_headless_process", side_effect=fail_resume_then_ok):
                rec2 = desktop.run_job("codex", cfg["cli"]["codex"], root, run, threading.Event(), allow_opt_in=True, session_cache=session_cache)
            self.assertEqual(rec2["outcome"], "completed")
            self.assertEqual(len(calls), 2)
            self.assertIn("resume", calls[0])
            self.assertNotIn("resume", calls[1])

    def test_codex_0xc0000142_detection_live_abort_and_job_error_mode(self):
        from trisession import headless_job

        # 1. Direct exit code 0xC0000142 and JSONL command_execution exit_code -1073741502 -> sandbox_failed
        self.assertEqual(desktop._worker_diagnostic(HeadlessProcessResult("exited", 0xC0000142, b"", b"")), "sandbox_failed")
        jsonl_neg = json.dumps({
            "type": "item.completed",
            "item": {"type": "command_execution", "exit_code": -1073741502, "aggregated_output": ""},
        }).encode("utf-8")
        self.assertEqual(desktop._worker_diagnostic(HeadlessProcessResult("exited", 1, jsonl_neg, b"")), "sandbox_failed")
        self.assertEqual(
            desktop._worker_diagnostic(HeadlessProcessResult("exited", 1, b"", "应用程序无法正常启动(0xc0000142)".encode("utf-8"))),
            "sandbox_failed",
        )

        # 2. Live watcher ignores assistant prose, normal test stdout, and unhashable exit_code;
        #    aborts only on 2 structured sandbox/DLL-init failures
        abort = threading.Event()
        watch = desktop._codex_sandbox_watcher(abort, threshold=2)
        prose = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "0xc0000142 STATUS_DLL_INIT_FAILED"}}) + "\n"
        test_fail = json.dumps({"type": "item.completed", "item": {"type": "command_execution", "exit_code": 1, "aggregated_output": "AssertionError: sandbox_failed"}}) + "\n"
        bad_ec = json.dumps({"type": "item.completed", "item": {"type": "command_execution", "exit_code": {"nested": 1}}}) + "\n"
        for line in (prose, prose, test_fail, test_fail, bad_ec):
            watch("stdout", line.encode("utf-8"))
        self.assertFalse(abort.is_set())
        self.assertIsNone(desktop._worker_diagnostic(HeadlessProcessResult("exited", 0, bad_ec.encode("utf-8"), b"")))
        fail_line = json.dumps({"type": "item.completed", "item": {"type": "command_execution", "exit_code": -1073741502}}) + "\n"
        watch("stdout", fail_line[:20].encode("utf-8"))
        watch("stdout", fail_line[20:].encode("utf-8"))
        self.assertFalse(abort.is_set())
        watch("stderr", b"MXC failed: 0xc0000142\n")
        self.assertTrue(abort.is_set())

        # 3. Real Windows child process inherits SEM_NOGPFAULTERRORBOX (0x0002) via process-wide SetErrorMode
        if os.name == "nt":
            with tempfile.TemporaryDirectory() as tmp:
                res = headless_job.run_headless_process(
                    [sys.executable, "-c", "import ctypes; print(ctypes.windll.kernel32.GetErrorMode())"],
                    Path(tmp),
                    timeout=10,
                )
            self.assertEqual(res.status, "exited")
            self.assertEqual(res.exit_code, 0)
            child_mode = int(res.stdout.decode("utf-8").strip())
            self.assertTrue(child_mode & 0x0002, f"Expected SEM_NOGPFAULTERRORBOX in child mode, got {hex(child_mode)}")
