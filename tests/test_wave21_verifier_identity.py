"""Wave 2.1 verification: isolated low-privilege TeamUpVerifier identity, ACL scoping, and native verify_hooks."""
from __future__ import annotations

from dataclasses import replace
import json
import os
import subprocess
import uuid
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import six_host_shared_pilot as pilot
from tests import test_verify_hooks as hook_fixtures
from trisession import verifier_runner
from trisession.admin_auth import AdminTokenContext, directory_physical_identity
from trisession.core import DomainError, utcnow
from trisession.verify_hooks import compute_worktree_content_sha256
from trisession.worktree_acl import WindowsWorktreeAcl, _FILE_ALL_ACCESS, _READ_EXECUTE


class Wave21VerifierIdentityTests(unittest.TestCase):
    VERIFIER_SID = "S-1-5-21-1000-1000-1000-2999"

    def _verifier_token(self, sid: str = VERIFIER_SID) -> AdminTokenContext:
        return AdminTokenContext(
            source="windows_named_pipe_client_token",
            user_sid=sid,
            session_id=0,
            integrity_level="Medium",
            is_admin=False,
            elevated=False,
            identity_complete=True,
            ui_access=False,
            app_container=False,
        )

    def test_shared_pilot_policy_and_descriptor_enforce_distinct_verifier_sid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "TeamUpR9SixProd-a1b2c3d4"
            root.mkdir()
            manual = {
                role: {"public_key_hex": (f"{idx:02x}" * 64), "session_sha256": (f"{idx + 10:02x}" * 32)}
                for idx, role in enumerate(("kimiwork", "kimicode", "antigravity"), start=1)
            }
            codex_key = "44" * 64
            kwargs = dict(
                service_sid="S-1-5-21-1000-1000-1000-1001",
                signer_sid="S-1-5-21-1000-1000-1000-1002",
                desktop_sid="S-1-5-21-1000-1000-1000-1003",
                desktop_session=1,
                codex_key=codex_key,
                codex_session_digest="aa" * 32,
                manual_hosts=manual,
                opencode_session_digest="bb" * 32,
                targets_sha256="cc" * 32,
            )
            with self.assertRaises(ValueError):
                pilot.make_policy(root, "a1b2c3d4", verifier_sid=kwargs["service_sid"], **kwargs)
            with self.assertRaises(ValueError):
                pilot.make_policy(root, "a1b2c3d4", verifier_sid=kwargs["desktop_sid"], **kwargs)
            dep = pilot.make_policy(root, "a1b2c3d4", verifier_sid=self.VERIFIER_SID, **kwargs)
            self.assertEqual(dep["verifier_client_sid"], self.VERIFIER_SID)
            desc = pilot.make_shared_verifier_descriptor(dep)
            self.assertEqual(desc["verifierSid"], self.VERIFIER_SID)
            self.assertEqual(desc["pipeName"], dep["coordinator_pipe"])

    def test_worktree_acl_grant_read_only_skips_git_and_revoke_restores_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "att"
            root.mkdir()
            (root / ".git").write_text("gitdir: C:/tmp/repo\n", encoding="utf-8")
            (root / "file.txt").write_text("hello", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "nested.py").write_text("print(1)\n", encoding="utf-8")

            acl = WindowsWorktreeAcl("S-1-5-21-1000-1000-1000-1001", "S-1-5-21-1000-1000-1000-1003")
            current_acls = {}

            class FakeCtx:
                def __init__(self, path: Path):
                    self.path = path
                    self.directory = path.is_dir()

                def __enter__(self):
                    return (hash(str(self.path)), self.directory)

                def __exit__(self, *args):
                    return False

            def fake_open(path: Path, **kw):
                return FakeCtx(path)

            def fake_set(handle, entries):
                current_acls[handle] = list(entries)

            def fake_read(handle):
                return ("S-1-5-18", True, sorted(current_acls.get(handle, [])))

            with (
                patch("trisession.worktree_acl._open", side_effect=fake_open),
                patch("trisession.worktree_acl._assert_handle_identity"),
                patch("trisession.worktree_acl._set_acl", side_effect=fake_set),
                patch("trisession.worktree_acl._read_acl", side_effect=fake_read),
                patch("trisession.worktree_acl._check_ntfs"),
                patch.object(WindowsWorktreeAcl, "_prepare"),
            ):
                acl.seal(root, require_no_write_handles=False, expected_root=(1, 2))
                git_handle = hash(str(root / ".git"))
                acl.grant_read_only(root, self.VERIFIER_SID, expected_root=(1, 2))
                # .git must never receive verifier SID access; root & files only get _READ_EXECUTE
                self.assertNotIn(self.VERIFIER_SID, {sid for sid, _, _ in current_acls[git_handle]})
                file_entries = dict((sid, rights) for sid, rights, _ in current_acls[hash(str(root / "file.txt"))])
                self.assertEqual(file_entries[self.VERIFIER_SID], _READ_EXECUTE)
                self.assertNotEqual(file_entries[self.VERIFIER_SID], _FILE_ALL_ACCESS)

                acl.revoke_sid(root, self.VERIFIER_SID, expected_root=(1, 2))
                acl.verify(root, writable=False, expected_root=(1, 2))
                self.assertNotIn(self.VERIFIER_SID, {sid for sid, _, _ in current_acls[hash(str(root / "file.txt"))]})

    def test_pipe_isolation_and_native_verify_lease_lifecycle(self):
        from tests.test_shared_task_start import SharedTaskStartTests

        fixture = SharedTaskStartTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)

        project = hook_fixtures.VerifyHooksTests()
        project.setUp()
        self.addCleanup(project.doCleanups)
        declaration = {"version": 1, "checks": [{"command": ["python", "--version"], "name": "python-ver"}]}
        project.freeze({"teamup-verify.json": json.dumps(declaration).encode()})
        wt_resolved = project.worktree.resolve()
        (wt_resolved / "teamup-verify.json").unlink()
        (wt_resolved / "feature.txt").write_bytes(b"clean native change\n")
        feature_sha = compute_worktree_content_sha256(wt_resolved)

        service = fixture.service
        assert fixture.propose()["ok"]
        tid = fixture.decide(fixture.card())["taskId"]
        dep = dict(fixture.deployment, production_mode=True, verifier_client_sid=self.VERIFIER_SID)
        service._deployment = dep
        service._production_mode = True
        ident = directory_physical_identity(str(wt_resolved))

        meta = {"staging_repo": str(project.repo.resolve()), "branch": project.branch, "base": project.base}
        service._worktree_validate = lambda att, **kw: meta
        service._attempt_receipt = lambda *a, **kw: {"receipt_id": "rcp-claim-1"}
        service._assert_isolated_lock = lambda *a, **kw: None
        attempt = {
            "task_id": tid,
            "role": "dsh",
            "attempt_no": "1",
            "target_workspace": str(wt_resolved),
            "target_workspace_dev": str(ident["dev"]),
            "target_workspace_ino": str(ident["ino"]),
            "worktree_json": json.dumps(meta),
        }

        class NoopAcl:
            def __init__(self):
                self.granted = []
                self.revoked = []

            def seal(self, *a, **kw):
                pass

            def verify(self, *a, **kw):
                pass

            def grant_read_only(self, path, sid, *, expected_root, package_sid=None):
                self.granted.append((str(path), sid, expected_root))

            def revoke_sid(self, path, sid, *, expected_root):
                self.revoked.append((str(path), sid, expected_root))

        fake_acl = NoopAcl()
        actual_attempt = service.attempt
        service.attempt = lambda task_id, role, no: (
            attempt if (task_id, role, int(no)) == (tid, "dsh", 1) else actual_attempt(task_id, role, no)
        )
        service._worktree_policy = lambda *a, **kw: ({}, fake_acl)
        service._manual_worktree_acl = lambda att: (
            Path(att["target_workspace"]),
            fake_acl,
            (int(att["target_workspace_dev"]), int(att["target_workspace_ino"])),
        )

        # Step 1: initial pin attempt enqueues pending native_verify_leases and raises native_verify_pending
        with self.assertRaises(DomainError) as exc1:
            service._pin_attempt_worktree(attempt, [])
        self.assertEqual(exc1.exception.code, "native_verify_pending")
        self.assertEqual(len(fake_acl.granted), 1)
        self.assertEqual(fake_acl.granted[0][1], self.VERIFIER_SID)

        # Scope boundary: verifier SID is denied on every non-verifier pipe op
        v_tok = self._verifier_token()
        for forbidden_op in ("list_mcp_tasks", "board_snapshot", "approval_decide", "status", "propose_task", "accept_task"):
            res = service.handle_coordinator_pipe_request({"op": forbidden_op}, v_tok)
            self.assertFalse(res["ok"], forbidden_op)
            self.assertEqual(res["code"], "verifier_scope_denied")

        # Desktop/signer/admin SIDs are denied on verify_take / verify_finish
        signer_sid = dep.get("acceptor_client_sid") or dep.get("service_sid") or "S-1-5-21-1000-1000-1000-1002"
        for bad_tok in (fixture.medium, fixture.high, replace(v_tok, user_sid=signer_sid),
                        replace(v_tok, app_container=True), replace(v_tok, app_container=None)):
            res = service.handle_coordinator_pipe_request({"op": "verify_take"}, bad_tok)
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "verifier_scope_denied")

        # Step 2: TeamUpVerifier polls via verify_take, executes isolated run_lease_verify_hooks, calls verify_finish
        rpc = lambda req: service.handle_coordinator_pipe_request(req, v_tok)
        from trisession.verifier_sandbox import lease_package_sid

        expired_lease = rpc({"op": "verify_take"})["lease"]
        with service.store.connect() as conn:
            conn.execute("UPDATE native_verify_leases SET updated_at='2000-01-01T00:00:00+00:00' "
                         "WHERE lease_id=?", (expired_lease["leaseId"],))
        self.assertEqual(rpc({"op": "verify_take"})["expiredLease"]["runId"], expired_lease["runId"])
        self.assertFalse(fake_acl.revoked)
        from trisession import verifier_sandbox
        with (
            patch.object(service, "attempt", return_value=attempt),
            patch.object(verifier_sandbox, "reap_lease_profile", return_value=False),
        ):
            self.assertIsNone(verifier_runner.run_once(rpc))
        self.assertFalse(fake_acl.revoked)
        with patch.object(service, "attempt", return_value=attempt):
            cleaned = verifier_runner.run_once(rpc)
        self.assertEqual(cleaned["reasonCode"], "verify_lease_expired")
        # A result from a previous build without the sandbox attestation cannot
        # block replacement or be consumed by the current release.
        with service.store.connect() as conn:
            conn.execute("UPDATE native_verify_leases SET state='finished',result_json=? WHERE lease_id=?",
                         ('{"passed":true}', expired_lease["leaseId"]))
        self.assertEqual(fake_acl.revoked[0][1], self.VERIFIER_SID)
        late = rpc({"op": "verify_finish", "leaseId": expired_lease["leaseId"],
                    "runId": expired_lease["runId"], "result": {}})
        self.assertEqual(late["code"], "verify_lease_stale")
        with self.assertRaises(DomainError) as requeued:
            service._pin_attempt_worktree(attempt, [])
        self.assertEqual(requeued.exception.code, "native_verify_pending")
        with service.store.connect() as conn:
            queued_run = conn.execute("SELECT run_id FROM native_verify_leases WHERE state='pending'").fetchone()[0]
        self.assertNotEqual(queued_run, expired_lease["runId"])

        def read_isolated_worker(lease, **kwargs):
            return {"ok": True, "passed": True, "verifyRunId": lease["runId"],
                    "verifyWorktreeSha256": lease["worktreeSha256"],
                    "verifyConfigSha256": lease["configSha256"], "verifyRequiredPassed": 1,
                    "verifyPassedCount": 1, "sandboxSid": lease_package_sid(lease["runId"])}

        with patch.object(fake_acl, "revoke_sid", side_effect=PermissionError("Transient mirror ACL failure")):
            claimed = rpc({"op": "verify_take", "worker_id": "test-verifier"})["lease"]
            with service.store.connect() as conn:
                entry = conn.execute("SELECT material_json FROM native_verify_leases WHERE lease_id=?",
                                     (claimed["leaseId"],)).fetchone()
                material = json.loads(entry[0])
                material["readonlyMounts"] = {"dependencies": str(Path(claimed["worktreeRoot"]).parent / "protected-mirror")}
                conn.execute("UPDATE native_verify_leases SET material_json=? WHERE lease_id=?",
                             (json.dumps(material), claimed["leaseId"]))
            result = read_isolated_worker(claimed)
            finish = {"op": "verify_finish", "leaseId": claimed["leaseId"], "runId": claimed["runId"], "result": result}
            self.assertEqual(rpc(finish)["code"], "verify_worktree_acl_cleanup_pending")
            with service.store.connect() as conn:
                self.assertEqual(conn.execute("SELECT state FROM native_verify_leases WHERE lease_id=?",
                                              (claimed["leaseId"],)).fetchone()[0], "claimed")
        out = rpc(finish)
        self.assertIsNotNone(out)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["state"], "finished")
        self.assertEqual(len(fake_acl.revoked), 2)

        # Replay of verify_finish with same runId/leaseId must fail stale
        replay = rpc({"op": "verify_finish", "leaseId": out["leaseId"], "runId": "a" * 64, "result": {}})
        self.assertFalse(replay["ok"])

        # Step 3: retry pin commits and records independent_low_priv_verifier_bound, consuming single-use lease
        pinned = service._pin_attempt_worktree(attempt, [])
        self.assertIn("verificationHooks", pinned)
        vh = pinned["verificationHooks"]
        self.assertEqual(vh["declarativeAttestation"], "independent_low_priv_verifier_bound")
        self.assertEqual(vh["declarativeWorktreeSha256"], feature_sha)
        self.assertEqual(vh["declarativeRequiredChecked"], 1)

        # The exact Git pin is reserved, but can't spend the lease before
        # the business transaction commits the handback.
        with service.store.connect() as conn:
            row = conn.execute("SELECT state FROM native_verify_leases WHERE lease_id=?",
                               (out["leaseId"],)).fetchone()
            self.assertEqual(row[0], "finished")
            conn.execute("BEGIN IMMEDIATE")
            verifier_runner.consume_pin(conn, attempt, pinned, utcnow())
            self.assertEqual(conn.execute("SELECT state FROM native_verify_leases WHERE lease_id=?", (out["leaseId"],)).fetchone()[0], "consumed")
            conn.execute("ROLLBACK")
            self.assertEqual(conn.execute("SELECT state FROM native_verify_leases WHERE lease_id=?", (out["leaseId"],)).fetchone()[0], "finished")
            self.assertEqual(conn.execute("SELECT count(*) FROM native_verify_pin_intents").fetchone()[0], 1)
            conn.execute("BEGIN IMMEDIATE")
            verifier_runner.consume_pin(conn, attempt, pinned, utcnow())
            conn.execute("COMMIT")
            self.assertEqual(conn.execute("SELECT count(*) FROM native_verify_pin_intents").fetchone()[0], 0)
            with self.assertRaises(PermissionError):
                verifier_runner.consume_pin(conn, attempt, pinned, utcnow())

    @unittest.skipUnless(os.name == "nt", "requires a Windows AppContainer")
    def test_kernel_appcontainer_can_read_fixture_and_only_write_its_disposable_temp(self):
        from trisession.headless_job import run_headless_process
        from trisession.verifier_sandbox import appcontainer_profile, profile_path, verification_environment

        windows = Path(os.environ["SystemRoot"]) / "System32"
        with tempfile.TemporaryDirectory() as tmp, appcontainer_profile(
            "TeamUpVerify." + uuid.uuid4().hex, provision=True, disposable=True,
        ) as sandbox:
            root = Path(tmp).resolve()
            (root / "marker.txt").write_bytes(b"marker")
            subprocess.run([str(windows / "icacls.exe"), str(root), "/grant",
                            "*" + sandbox.sid + ":(OI)(CI)(RX)"], capture_output=True, check=True)
            env = verification_environment(sandbox, windows.parent)
            def run(command):
                return run_headless_process([str(windows / "cmd.exe"), "/d", "/c", command],
                                            root, timeout=5, appcontainer=sandbox, env=env)
            self.assertEqual(run("type marker.txt").stdout, b"marker")
            self.assertEqual(run("echo test>%TMP%\\teamup-test.txt").exit_code, 0)
            self.assertNotEqual(run("echo denied>marker.txt").exit_code, 0)
            self.assertEqual((root / "marker.txt").read_bytes(), b"marker")
            profile = profile_path(sandbox)
            self.assertTrue((profile / "Temp" / "teamup-test.txt").is_file())
        self.assertFalse(profile.exists())

    def test_verifier_service_pins_coordinator_sid_with_call_admin_pipe(self):
        from scripts import verifier_service

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "verifier-config"
            cfg.mkdir()
            (cfg.parent / "verifier-runtime").mkdir()
            (cfg / "connection.json").write_text(
                json.dumps({
                    "pipeName": r"\\.\pipe\teamup-test",
                    "verifierSid": self.VERIFIER_SID,
                    "coordinatorSid": "S-1-5-21-1-1-1-1001",
                    "deploymentId": "DEP-SIX-PROD-a1b2c3d4",
                }),
                encoding="utf-8",
            )
            with (
                patch.object(verifier_service, "verify_protected_path", return_value=True),
                patch.object(verifier_service, "call_admin_pipe", return_value={"ok": True, "lease": None}) as pipe_call,
            ):
                rc = verifier_service.serve_verifier(cfg, once=True)
                self.assertEqual(rc, 0)
                pipe_call.assert_called_once()
                kw = pipe_call.call_args.kwargs
                self.assertEqual(kw["expected_server_sid"], "S-1-5-21-1-1-1-1001")
                self.assertEqual(kw["expected_server_mode"], "token_user")
                self.assertTrue(kw["require_server_identity"])
