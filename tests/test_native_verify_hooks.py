"""Exercise native pin admission, frozen declarations and per-run host model evidence."""
import hashlib
from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from scripts import headless_desktop as desktop
from tests.test_headless_desktop import fixture_cli
from tests import test_verify_hooks as hook_fixtures
from trisession import headless_coordinator as broker
from trisession.admin_auth import directory_physical_identity
from trisession.core import DomainError, Service
from trisession.headless_job import HeadlessProcessResult


class NativeVerifyTests(unittest.TestCase):
    def fixture(self, declarations):
        project = hook_fixtures.VerifyHooksTests()
        project.setUp()
        self.addCleanup(project.doCleanups)
        project.freeze(declarations)
        service = Mock(source="real", _production_mode=True, _shared_ledger_test=True)
        meta = {"staging_repo": str(project.repo), "branch": project.branch, "base": project.base}
        service._worktree_validate.return_value = meta
        service._worktree_policy.return_value = {}, Mock()
        attempt = {"task_id": "T-native", "role": "opencode", "attempt_no": "1",
                   "target_workspace": str(project.worktree), "worktree_json": json.dumps(meta)}
        return project, service, attempt

    def test_frozen_native_declaration_cannot_be_satisfied_by_submitter(self):
        declaration = {"version": 1, "checks": [{"command": ["git", "--version"], "name": "required"}]}
        project, service, attempt = self.fixture({"teamup-verify.json": json.dumps(declaration).encode()})
        (project.worktree / "teamup-verify.json").unlink()
        for claimed in ({}, {"verifyRunId": "a" * 64, "verifyRequiredPassed": 1,
                             "verifyPassedCount": 1, "verifyWorktreeSha256": "a" * 64}):
            with self.subTest(claimed=claimed), patch("trisession.verify_hooks._run_bounded_check") as execute:
                attempt["native_delivery_json"] = json.dumps({"result": claimed})
                with self.assertRaises(DomainError) as caught:
                    Service._pin_attempt_worktree(service, attempt, [])
                self.assertEqual(caught.exception.code, "native_verifier_unavailable")
                service._hold_manual_worktree.assert_called_with(attempt, reason_code="native_verifier_unavailable")
                execute.assert_not_called()
                self.assertEqual(project.git(project.repo, "rev-parse", project.branch), project.base)

    def test_native_worktree_without_frozen_declarations_pins(self):
        project, service, attempt = self.fixture({})
        f = project.worktree / "feature.txt"
        f.write_bytes(b"local change\n")
        pinned = Service._pin_attempt_worktree(service, attempt, [
            {"path": str(f), "sha256": hashlib.sha256(f.read_bytes()).hexdigest()}])
        self.assertNotEqual(pinned["commit"], project.base)
        self.assertEqual(project.git(project.repo, "rev-parse", project.branch), pinned["commit"])
        self.assertNotIn("verificationHooks", pinned)


class RunnerModelTests(unittest.TestCase):
    def test_role_model_flag_injection_uses_current_profile_and_separate_argv(self):
        models = {"availableModels": [{"id": "provider/fast"}]}
        roles = {role: models for role in ("codex", "opencode", "kimicode")}
        with patch.object(desktop, "probe_host_models", return_value={"roles": roles}):
            for role, flag in {"codex": "-m", "opencode": "-m", "kimicode": "--model"}.items():
                with self.subTest(role=role):
                    argv = desktop.command(role, Path("runner.exe"), Path("work"), {"requestedModel": "provider/fast"})
                    self.assertEqual(argv[argv.index(flag) + 1], "provider/fast")
            for role, bad in (("codex", "-oops"), ("kimicode", "provider/stale"), ("antigravity", "provider/fast")):
                with self.subTest(role=role, bad=bad), self.assertRaisesRegex(ValueError, "bad_model_override"):
                    desktop.command(role, Path("runner.exe"), Path("work"), {"requestedModel": bad})

        current_dsh = {"defaultModel": "provider/fast", "availableModels": [
            {"id": "provider/fast", "supportedEfforts": ["max"], "defaultEffort": "max"},
        ]}
        with patch.object(desktop, "_probe_dsh_headless", return_value=current_dsh):
            self.assertEqual(desktop._dsh_model_patch({"requestedModel": "provider/fast", "requestedEffort": "max"}), [
                {"id": "agent-default-model", "config": {"provider": "provider", "model": "fast", "reasoningEffort": "max"}},
            ])
            with self.assertRaisesRegex(ValueError, "bad_model_override"):
                desktop._dsh_model_patch({"requestedModel": "provider/fast", "requestedEffort": "low"})
        cli_patch = Path("isolated-model.json")
        dsh = desktop.command("dsh", Path("runner.exe"), Path("work"), {"requestedModel": "provider/fast"}, dsh_patch=cli_patch)
        self.assertEqual(dsh[dsh.index("--patch") + 1], str(cli_patch))
        self.assertLess(dsh.index("--patch"), dsh.index("--json"))
        self.assertNotIn("--model", dsh)

    def test_completed_cli_receipt_uses_structured_model_and_preserves_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            work = root / "attempts" / ("a" * 32)
            work.mkdir(parents=True)
            identity = directory_physical_identity(str(work))
            run = {"taskId": "T", "id": "a" * 64, "workspace": str(work),
                   "workspaceIdentity": [str(identity["dev"]), str(identity["ino"])],
                   "requestedModel": "alpha/small"}
            binary = root / "opencode.exe"
            sid = "session-model"
            obj = {"type": "message.updated", "properties": {"info": {"role": "assistant", "sessionID": sid,
                   "providerID": "beta", "modelID": "small"}}}
            done = {"type": "step_finish", "sessionID": sid}
            out = (json.dumps(obj) + "\n" + json.dumps(done)).encode()
            with (patch.object(desktop, "verified_cli", return_value=fixture_cli(binary)),
                  patch.object(desktop, "probe_host_models", return_value={
                      "roles": {"opencode": {"availableModels": ["alpha/small"]}}}),
                  patch.object(desktop, "run_headless_process",
                               return_value=HeadlessProcessResult("exited", 0, out, b"")) as cli):
                receipt = desktop.run_job("opencode", {}, root, run, threading.Event(), allow_opt_in=True)
                self.assertIn("alpha/small", cli.call_args.args[0])
            self.assertTrue(broker._result_valid(receipt), receipt)
            self.assertEqual(receipt["actualModel"], "beta/small")
            for raw in ({"type": "text", "text": json.dumps(obj)}, done, {"type": "message.updated", "properties": {
                    "info": {"role": "assistant", "sessionID": "wrong", "providerID": "beta", "modelID": "small"}}}):
                self.assertIsNone(desktop._actual_model("opencode", json.dumps(raw).encode(), sid))
            self.assertFalse(broker._result_valid(dict(receipt, actualModel="--flag")))

    def test_runner_catalog_expires_and_is_role_specific(self):
        service = Mock(_headless_model_catalogs={"codex": (time.monotonic(), frozenset({"fast"}))})
        self.assertEqual(broker.registered_models(service, "codex"), {"fast"})
        self.assertFalse(broker.registered_models(service, "dsh"))
        with patch.object(broker.time, "monotonic", return_value=time.monotonic() + broker.MODEL_CATALOG_TTL):
            self.assertFalse(broker.registered_models(service, "codex"))

    def test_only_authenticated_active_runner_can_advertise_models(self):
        from tests.test_shared_task_start import SharedTaskStartTests

        fixture = SharedTaskStartTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        service = fixture.service
        secret = "a" * 64
        service._headless_runner_roles = ("codex",)
        service._headless_runner_credential_sha = hashlib.sha256(secret.encode()).hexdigest()
        request = {"op": "headless_take", "role": "codex", "runId": "b" * 64,
                   "runnerProof": secret, "availableModels": ["fast"]}
        with (patch.object(broker, "_headless_runtime_for", return_value=Mock()),
              patch.object(broker, "_take", return_value={"ok": True, "run": None}) as take):
            for wrong, token in ((dict(request, runnerProof="c" * 64), fixture.medium),
                                 (request, fixture.high), (dict(request, availableModels=["--flag"]), fixture.medium)):
                self.assertFalse(service.handle_coordinator_pipe_request(wrong, token)["ok"])
                self.assertFalse(broker.registered_models(service, "codex"))
            self.assertTrue(service.handle_coordinator_pipe_request(request, fixture.medium)["ok"])
            self.assertEqual(broker.registered_models(service, "codex"), {"fast"})
            take.return_value = {"ok": False, "code": "headless_run_stale"}
            self.assertFalse(service.handle_coordinator_pipe_request(dict(request, availableModels=["other"]),
                                                                     fixture.medium)["ok"])
            self.assertEqual(broker.registered_models(service, "codex"), {"fast"})

    def test_inactive_and_ambiguous_provider_catalogs_are_not_authorized(self):
        from tests.test_model_probe import _seed_host_env
        from trisession.model_probe import probe_host_models

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _seed_host_env(home)
            cc = home / ".cc-switch"
            with closing(sqlite3.connect(cc / "cc-switch.db")) as conn:
                conn.execute("INSERT INTO providers VALUES ('off','dsh','off',?,2,0)",
                             (json.dumps({"model": "inactive-model"}),))
                conn.commit()
                self.assertNotIn("inactive-model", str(probe_host_models(home, cc)["roles"]["dsh"]["availableModels"]))
                conn.execute("UPDATE providers SET is_current=1 WHERE id='off'")
                conn.commit()
            self.assertEqual(probe_host_models(home, cc)["roles"]["dsh"]["availableModels"], [])
            cfg = home / ".config" / "opencode" / "opencode.json"
            data = json.loads(cfg.read_bytes())
            data["provider"]["off"] = {"models": {"opencode-go/fake-active": {}}}
            cfg.write_text(json.dumps(data), encoding="utf-8")
            self.assertNotIn("fake-active", str(probe_host_models(home, cc)["roles"]["opencode"]["availableModels"]))


class PrivateConclusionTests(unittest.TestCase):
    def test_current_accepted_handback_is_scoped_and_private_on_real_endpoint(self):
        from tests.test_shared_board import load_window
        from tests.test_shared_task_start import SharedTaskStartTests
        from trisession.snapshot import _public_ref, build_shared_snapshot

        fixture = SharedTaskStartTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        service = fixture.service
        fixture.bind_project("proj-m")
        self.assertTrue(fixture.propose()["ok"])
        with patch.object(service, "_worktree_policy"):
            tid = fixture.decide(fixture.card())["taskId"]
        task_ref = _public_ref("TASK", tid)
        rpc = service.handle_coordinator_pipe_request
        query = {"op": "task_conclusions_summary", "task_ref": task_ref, "project_id": "proj-m", "since_seq": 0}
        self.assertEqual(rpc(query, fixture.medium)["conclusions"], [])
        self.assertFalse(rpc(query, fixture.high)["ok"])
        self.assertFalse(rpc(query, replace(fixture.medium, session_id=7))["ok"])
        self.assertFalse(rpc(dict(query, project_id="proj-other"), fixture.medium)["ok"])
        secret = "secret-private-run-fixture"
        returned = {"task_id": tid, "role": "dsh", "attempt_no": "1", "receipt_id": "H-private",
                    "kind": "handback", "state": "accepted", "detail": "Bearer " + secret,
                    "created_at": "2026-12-01T03:00:00Z", "refs": "{}", "artifacts_json": "[]",
                    "assertions_json": '[{"name":"unit","passed":true}]'}
        lease = {"run": "a" * 64, "source": "headless_cli_job", "state": "finished", "pathsSha256": "c" * 64,
                 "changedPaths": ["src/widget.py"], "result": {"outcome": "completed", "exitCode": 0,
                 "sessionSha256": "f" * 64, "outputSha256": "e" * 64, "actualModel": "provider/private-model"}}
        attempt = {"task_id": tid, "role": "dsh", "attempt_no": "1", "state": "handed_back",
                   "worktree_json": '{"execution_origin":"headless_cli"}', "native_delivery_json": json.dumps(lease)}
        branch = service._branch_put(tid, "dsh", current_attempt="1", handback_state="final", status="handed_back")
        seq = service.store.record("handback.received", rows={"receipts": returned, "attempts": attempt,
                                   "branches": branch}, task_id=tid, role="dsh")
        self.assertEqual(rpc(dict(query, since_seq=seq), fixture.medium)["conclusions"], [])
        window = load_window()
        state = window.WindowState("", "", "", 0, snapshot_reader=lambda: {})
        stop = threading.Event()
        handler = window.make_handler(state, False, shared=True, shared_config_dir=service.root,
                                      deployment_id=fixture.deployment["deployment_id"],
                                      workbench_db_path=service.root / "board.db", stop_event=stop,
                                      draft_call=lambda op, **kw: rpc({"op": op, **kw}, fixture.medium))
        server = window.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            def get(path, same_origin=True):
                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", path, headers={"Sec-Fetch-Site": "same-origin" if same_origin else "cross-site"})
                    resp = conn.getresponse()
                    return resp.status, resp.read()
                finally:
                    conn.close()
            endpoint = f"/api/tasks/{task_ref}/conclusions?project_id=proj-m"
            status, body = get(endpoint)
            self.assertEqual(status, 200, body)
            result = json.loads(body)["conclusions"][0]
            self.assertEqual(result["model"]["id"], "provider/private-model")
            self.assertTrue(result["checkPassed"])
            self.assertEqual(result["files"], ["src/widget.py"])
            self.assertNotIn(secret.encode(), body)
            self.assertEqual(get(endpoint, False)[0], 403)
            self.assertEqual(get(endpoint.replace("proj-m", "proj-other"))[0], 404)
            projected = json.dumps(build_shared_snapshot(service, production=True))
            self.assertNotIn("private-model", projected)
            self.assertNotIn(secret, projected)
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            thread.join(2)
