"""Six-branch Plan A closure using a temporary ledger and simulated hosts."""
from contextlib import ExitStack, closing, nullcontext
from copy import copy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from tests import test_shared_task_start as start_fixture
from trisession import shared_task_start as start
from trisession.approval import WRITE_TOOLS, register_connection
from trisession.core import canonical, canonical_identity, digest, utcnow
from trisession.mcp_server import ToolServer


class SixProductionFlowTests(unittest.TestCase):
    def test_five_policy_handbacks_and_two_high_approval_cards(self):
        self.run_flow(start.ROLES)

    def test_subset_policy_handbacks_and_two_high_approval_cards(self):
        self.run_flow(("opencode", "kimicode"))

    def test_installed_codex_worker_preserves_default_multirole_summary(self):
        self.run_flow(("opencode", "kimicode"), codex_pin=True)

    def test_headless_policy_jobs_consume_only_one_claim_and_handback(self):
        self.run_flow(("kimicode", "antigravity"), headless=True)

    def test_codex_worker_from_draft_to_isolated_git_commit_and_independent_p256_acceptance(self):
        self.run_flow(("codex",), headless=True)

    def test_dsh_and_opencode_workers_from_cold_bindings_to_independent_acceptance(self):
        self.run_flow(("dsh", "opencode"), headless=True)

    def test_dsh_exclusive_file_with_codex_summary_to_independent_acceptance(self):
        self.run_flow(("dsh",), headless=True, codex_pin=True, exclusive_paths={"dsh": ["artifact.txt"]})

    def test_business_repo_pinned_handback_signature_and_git_fetch(self):
        self.run_flow(("dsh",), headless=True, codex_pin=True, exclusive_paths={"dsh": ["artifact.txt"]},
                      external_project=True)

    def test_pool_card_from_approval_to_signed_bundle(self):
        self.run_flow(("dsh",), headless=True, codex_pin=True, external_project=True, pool=True)

    def test_antigravity_led_pool_with_sealed_diff_and_reissued_final_approval(self):
        self.run_flow(("dsh",), headless=True, codex_pin=True, lead="antigravity",
                      external_project=True, pool=True, final_reapply=True)

    def test_solo_antigravity_pool_to_independent_acceptance(self):
        self.run_flow(("antigravity",), headless=True, lead="antigravity", pool=True)

    def test_pool_retry_rescue_and_partial_signed_export(self):
        self.run_flow(("dsh", "opencode", "codex"), headless=True, codex_pin=True,
                      external_project=True, pool="partial")

    def test_all_blocked_legacy_run_releases_one_queued_start_after_seal(self):
        self.run_flow(("dsh",), headless=True, close_failed="automatic")

    def test_active_cancel_waits_for_runner_and_releases_one_queued_start(self):
        self.run_flow(("dsh",), headless=True, close_failed="explicit")

    def test_expired_result_can_close_queue_slot_but_cannot_hand_back(self):
        self.run_flow(("dsh",), headless=True, close_failed="deadline")

    def test_failed_result_replay_recovers_interrupted_hold_without_missing_fifo(self):
        self.run_flow(("dsh",), headless=True, close_failed="split_hold")

    def test_long_runner_and_slow_finish_keep_the_original_fifo_head_ready(self):
        self.run_flow(("dsh",), headless=True, close_failed="heartbeat")

    def test_restarted_coordinator_retains_the_interrupted_finish_receipt(self):
        self.run_flow(("dsh",), headless=True, close_failed="restart_finish")

    def test_all_failed_pool_releases_one_queued_start_without_final_approval(self):
        self.run_flow(("dsh",), headless=True, codex_pin=True, external_project=True, pool=True,
                      close_failed="pool")

    def test_pool_verify_material_timeout_before_claim_releases_only_after_seal(self):
        self.run_flow(("dsh",), headless=True, codex_pin=True, external_project=True, pool=True,
                      close_failed="pool_preclaim")

    @unittest.skipUnless(sys.platform == "win32", "requires Windows file-handle checks")
    def test_accepted_dsh_and_codex_close_writes_then_promote_same_approved_request(self):
        self.run_flow(("dsh",), headless=True, codex_pin=True, exclusive_paths={"dsh": ["artifact.txt"]},
                      closeout=True)

    def test_zcode_from_pinned_blueprint_to_verified_git_artifact_and_independent_signature(self):
        self.run_flow(("zcode",), headless=True, exclusive_paths={"zcode": ["src/worktrees/zcode_slice_1.py"]})

    def test_zcode_pool_pin_is_bound_to_independent_p256_signature(self):
        self.run_flow(("zcode",), headless=True, pool=True,
                      exclusive_paths={"zcode": ["src/worktrees/zcode_slice_1.py"]})

    def test_pool_card_freezes_repo_and_card_checks_together_before_signed_handback(self):
        self.run_flow(("zcode",), headless=True, pool="merged_checks",
                      exclusive_paths={"zcode": ["src/worktrees/zcode_slice_1.py"]})

    def test_timed_out_pool_card_requires_independent_verification_before_signed_handback(self):
        self.run_flow(("zcode",), headless=True, pool="salvage",
                      exclusive_paths={"zcode": ["src/worktrees/zcode_slice_1.py"]})

    def test_antigravity_summary_and_isolated_codex_writer_to_independent_signature(self):
        self.run_flow(("codex",), headless=True, lead="antigravity", exclusive_paths={"codex": ["artifact.txt"]})

    def test_antigravity_summary_and_readonly_codex_to_independent_signature(self):
        self.run_flow(("dsh",), headless=True, lead="antigravity", exclusive_paths={"dsh": ["artifact.txt"]})

    def test_antigravity_bakeoff_waits_for_explicit_codex_manuscript(self):
        from trisession.bakeoff_projection import detect_bound_bakeoff, read_sealed_bakeoff_proposals
        from trisession.shared_diff import _public_ref

        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc = fixture.service
        svc._headless_runner_roles = ("codex",)
        fixture.deployment["trusted_issuers"]["shared-setup"]["allowed_roles"].append("antigravity")
        with svc.store.connect() as db:
            db.execute("INSERT INTO bindings(role,generation,transport,revoked_at,harness,host,session_id,verified) "
                       "VALUES ('antigravity','1','mcp-claim','','antigravity','ag-desktop','ag-session','1')")
        switch = {"op": "approval_switch_controller", "expected_role": "codex", "expected_generation": 1,
                  "new_role": "antigravity"}
        self.assertTrue(svc.handle_coordinator_pipe_request(switch, fixture.high)["ok"])
        fixture.draft.update(leadRole="antigravity", taskKind="bakeoff",
                             plan={"antigravity": "Aggregate proposals", "codex": "Write independently",
                                   "dsh": "Write independently"},
                             exclusivePaths={r: [f"docs/proposals/bakeoff-1234abcd-{r}.md"] for r in ("dsh", "codex")})
        self.assertTrue(fixture.propose()["ok"])
        task_id = fixture.decide(fixture.card())["taskId"]
        with svc.store.connect() as db:
            self.assertEqual(set(detect_bound_bakeoff(svc, db, task_id)["participants"]), {"codex", "dsh"})
            projection = read_sealed_bakeoff_proposals(svc, db, _public_ref("TASK", task_id), roles=["codex"])
            self.assertEqual(projection["proposals"]["codex"]["state"], "pending")
            self.assertFalse(projection["proposals"]["codex"]["returned"])

    def test_codex_only_draft_requires_enrolled_worker_and_eligible_policy(self):
        from trisession.core import DomainError

        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.draft["plan"] = {"codex": "Implement the change in the assigned worktree"}
        self.assertEqual(fixture.propose()["code"], "bad_task_draft")
        svc = fixture.service
        svc._headless_runner_roles = ("codex",)
        with svc.store.connect() as conn:
            start.set_approval_policy(conn, "strict")
        self.assertEqual(fixture.propose()["code"], "bad_task_draft")
        with self.assertRaises(DomainError) as denied:
            svc._load_coordinator_mcp_tool("list_mcp_tasks", {"endpoint_id": "codex", "tool_args": {}},
                                           fixture.medium, approval_setup=True)
        self.assertEqual(denied.exception.code, "approval_endpoint_disabled")

    def run_flow(self, executors, *, headless=False, live=None, codex_pin=False, exclusive_paths=None,
                 lead="codex", closeout=False, external_project=False, pool=False, close_failed=None,
                 final_reapply=False, parallel_wave=False):
        fixture = start_fixture.SharedTaskStartTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        svc = fixture.service
        parent = svc.store.db_path.parent.parent
        # Match the real ledger namespace for the cross-namespace lock scan.
        svc.store.root.rename(parent / "real")
        svc.store.root = parent / "real"
        svc.store.db_path = svc.store.root / "hub.sqlite3"
        config = parent / "config"
        (config / "mcp").mkdir(parents=True)
        summary = parent / "codex-summary"
        summary.mkdir()
        codex_worker = headless and "codex" in executors and not pool
        broker_worktrees = headless and all(role in ("codex", "dsh", "opencode", "antigravity", "zcode") for role in executors)
        zcode_worker = "zcode" in executors
        artifact_relpath = exclusive_paths["zcode"][0] if zcode_worker else "artifact.txt"
        roles = tuple(dict.fromkeys((lead, *executors) if pool else ("codex", lead, *executors)))
        fixture.draft["plan"] = {role: fixture.draft["plan"].get(role, "Write the isolated artifact") for role in roles}
        if exclusive_paths is not None:
            fixture.draft["exclusivePaths"] = exclusive_paths
        if pool:
            worker = executors[0]
            if parallel_wave:
                fixture.draft["plan"] = {role: fixture.draft["plan"][role] for role in (lead, worker)}
            fixture.draft.update(exclusivePaths={}, executionModes={worker: "cli"}, rescueByLead=False,
                                 allowPartialAcceptance=False, cards=[{
                                     "cardId": "test-card", "title": "Write a marker", "eligibleRoles": [worker],
                                     "paths": [artifact_relpath], "summary": "Write a marker", "maxAttempts": 1,
                                 }])
        if pool == "salvage":
            fixture.draft["cards"][0].update(timeoutSeconds=300, verifyCommands=[["python", "-V"]], maxAttempts=2)
        if pool == "merged_checks":
            fixture.draft["cards"][0].update(
                verifyCommands=[["python", "verify_card.py"]], verifyPythonPath=["verify_support"],
            )
        if pool == "partial":
            fixture.draft.update(executionModes={role: "cli" for role in executors}, rescueByLead=True,
                                 allowPartialAcceptance=True, cards=[
                                     {"cardId": "retry-card", "title": "Retry then rescue",
                                      "eligibleRoles": ["dsh"], "paths": ["rescue.txt"],
                                      "summary": "Write rescue.txt", "maxAttempts": 3},
                                     {"cardId": "failed-card", "title": "Fail after rescue",
                                      "eligibleRoles": ["opencode"], "paths": ["failed.txt"],
                                      "summary": "Write failed.txt", "maxAttempts": 1},
                                     *fixture.draft["cards"],
                                 ])
        if live is not None:
            fixture.draft.update(live.draft)
        manual = {"kimiwork", "kimicode", "antigravity"}
        public = "ab" * 64
        if broker_worktrees:
            from trisession.intent_signing import EphemeralReceiptSigner
            signing_key = self.enterContext(EphemeralReceiptSigner())
            public = signing_key.public_key_hex
        fingerprint = hashlib.sha256(bytes.fromhex(public)).hexdigest()
        signer_sid = "S-1-5-21-100-100-100-1100"
        signer = replace(fixture.medium, user_sid=signer_sid, session_id=0,
                         admin_group_present=False, admin_group_deny_only=False)
        host, session = canonical_identity("codex-desktop", "fixture-session")
        session_sha = digest({"host": host, "session_id": session})
        dep = fixture.deployment
        dep.update(production_mode=True, state_root=str(parent), service_sid="fixture-coordinator",
                   acceptor_client_sid=signer_sid, attempt_worktree={"pilot_base": live.base if live else "0" * 40})
        if pool == "salvage":
            verifier_sid = "S-1-5-21-1000-1000-1000-2999"
            dep["verifier_client_sid"] = verifier_sid
            verifier = replace(signer, user_sid=verifier_sid, app_container=False)
        if broker_worktrees:
            def git(*args):
                return subprocess.run(["git", *map(str, args)], check=True, capture_output=True,
                                      text=True, cwd=parent).stdout.strip()

            repo_parent = parent.resolve()
            main, staging, attempts_dir = repo_parent / "main", repo_parent / "staging.git", repo_parent / "attempts"
            git("init", main)
            (main / "source.txt").write_text("base", encoding="utf-8")
            if zcode_worker and pool != "salvage":
                import sys

                verify_config = {"version": 1, "checks": [{
                    "name": "artifact-content", "required": True,
                    "command": [sys.executable, "-c", "from pathlib import Path; "
                                f"assert Path({artifact_relpath!r}).read_text() == 'zcode isolated CLI edit'"],
                }]}
                if pool == "merged_checks":
                    (main / "verify_support").mkdir()
                    (main / "verify_support" / "expected_marker.py").write_text(
                        "EXPECTED = 'zcode isolated CLI edit'\n", encoding="utf-8",
                    )
                    (main / "verify_base.py").write_text(
                        "from pathlib import Path\nfrom expected_marker import EXPECTED\n"
                        f"assert Path({artifact_relpath!r}).read_text() == EXPECTED\n", encoding="utf-8",
                    )
                    (main / "verify_card.py").write_text(
                        "from expected_marker import EXPECTED\nassert EXPECTED\n", encoding="utf-8",
                    )
                    verify_config["checks"][0]["command"] = ["python", "verify_base.py"]
                (main / "teamup-verify.json").write_text(json.dumps(verify_config), encoding="utf-8")
            git("-C", main, "add", ".")
            git("-C", main, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                "commit", "-m", "Fixture baseline")
            git("init", "--bare", staging)
            git("-C", main, "push", staging, "HEAD:refs/heads/pilot-base")
            base = git("-C", main, "rev-parse", "HEAD")
            attempts_dir.mkdir()
            policy = dict(staging_repo=str(staging), worktree_parent=str(attempts_dir), main_repo=str(main))
            dep["attempt_worktree"] = {**policy, "pilot_base": base}
            if external_project:
                business = parent / "business"
                git("init", business)
                (business / "business.md").write_text("distinct source", encoding="utf-8")
                git("-C", business, "add", ".")
                git("-C", business, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                    "commit", "-m", "Independent business history")
                repo_path, base = fixture.bind_project("proj-business", business)
                self.assertNotEqual(base, dep["attempt_worktree"]["pilot_base"])
                (repo_parent / "projects").mkdir()
                dep.update(config_path=str(config / "deployment.json"), dsh_medium_client_sid=fixture.sid)
            dep.update(allowed_mcp_client_sids=[fixture.sid], protected_config_root_raw=str(config))
            svc.adapters.config_dir = config
            # SCM constructs Service without an injected token. The isolated fixture
            # supplies the process identity at the OS boundary, like Session 0.
            self.assertIsNone(svc._service_token)
            service_identity = replace(signer, user_sid=dep["service_sid"], source="windows_process_token")
            from trisession.admin_auth import read_path_security_info
            svc._trusted_config_owners = (read_path_security_info(config)["ownerSid"],)
        dep["trusted_issuers"]["codex-independent"] = {
            "acceptor_p256": public, "acceptor_session_sha256": session_sha,
            "fingerprint_sha256": fingerprint, "allowed_roles": ["codex"],
        }
        issuer = dep["trusted_issuers"]["shared-setup"]
        issuer["fingerprint_sha256"] = hashlib.sha256(issuer["key_material"].encode()).hexdigest()
        svc._coordinator_service = True
        if codex_pin:
            svc._headless_runner_roles = ("codex",)
        svc._opencode_pilot = {
            "host_version": "fixture", "session_sha256": hashlib.sha256(b"fixture-opencode").hexdigest(),
        }
        if broker_worktrees:
            dep["opencode_pilot"] = svc._opencode_pilot
            dep["dsh_session_sha256"] = hashlib.sha256(b"fixture-dsh").hexdigest()
        for role in manual:
            runtime = Mock()
            runtime.matches_attempt.side_effect = lambda _server, _binding, attempt, tool: (
                attempt["state"] == ("manual_awaiting_claim" if tool == "trisession_claim_task" else "claimed"))
            svc._manual_runtimes[role] = runtime

        if headless:
            from trisession.kimiwork_coordinator import KimiWorkCoordinator

            broker_proof = digest("fixture-broker-credential")
            svc._headless_runner_credential_sha = hashlib.sha256(broker_proof.encode()).hexdigest()
            svc._headless_runner_roles = tuple(dict.fromkeys((*executors, "codex"))) if codex_pin else executors
            svc._headless_runner_live = {}
            if zcode_worker:
                import shutil
                from trisession import headless_coordinator

                node = shutil.which("node.exe")
                if not node:
                    self.skipTest("the isolated Z-Code CLI fixture requires Node.js")
                (repo_parent / "zcode-profile").mkdir()
                zcode_exe = repo_parent / "Zcode" / "ZCode.exe"
                zcode_entry = zcode_exe.parent / "resources" / "glm" / "zcode.cjs"
                zcode_entry.parent.mkdir(parents=True)
                provider = zcode_exe.parent / "resources" / "config" / "provider" / "zcode-builtin.json"
                provider.parent.mkdir(parents=True)
                provider.write_text("{}", encoding="utf-8")
                shutil.copyfile(node, zcode_exe)
                zcode_entry.write_text(
                    "const fs = require('node:fs'); const path = require('node:path');\n"
                    "const argv = process.argv.slice(2); const root = argv[argv.indexOf('--cwd') + 1];\n"
                    "const profile = path.join(path.dirname(path.dirname(root)), 'zcode-profile');\n"
                    "if (fs.readFileSync(process.env.ZCODE_BUILTIN_PROVIDER_CONFIG_FILE, 'utf8') !== '{}' || "
                    "process.env.ZCODE_PERSONAL_PROVIDER_CONFIG_FILE !== path.join(profile,'.zcode','v2','provider_config.json')) process.exit(8);\n"
                    "if (path.resolve(root) !== process.cwd() || process.env.ELECTRON_RUN_AS_NODE !== '1' || "
                    "process.env.ZCODE_DATA_BASE_DIR !== profile || argv[argv.indexOf('--mode') + 1] !== 'guarded') process.exit(7);\n"
                    f"const output = path.join(root, {json.dumps(artifact_relpath)});\n"
                    "fs.mkdirSync(path.dirname(output), {recursive:true});\n"
                    "fs.writeFileSync(output, 'zcode isolated CLI edit');\n"
                    "console.log(JSON.stringify({type:'result',projection:{status:'idle'},"
                    "sessionId:'fixture-zcode-job',response:'Fixture result'}));\n",
                    encoding="utf-8",
                )
                zcode_pin = {"path": str(zcode_exe), "sha256": hashlib.sha256(zcode_exe.read_bytes()).hexdigest(),
                             "entrySha256": hashlib.sha256(zcode_entry.read_bytes()).hexdigest(),
                             "providerSha256": hashlib.sha256(provider.read_bytes()).hexdigest(), "version": "1.0"}
                dep["dsh_medium_client_sid"] = fixture.sid
                zcode_endpoint = headless_coordinator.zcode_endpoint(dep, zcode_pin)
                (config / "mcp" / "zcode.json").write_text(json.dumps(zcode_endpoint), encoding="utf-8")
                private_runner = {
                    "credentialSha256": hashlib.sha256(broker_proof.encode()).hexdigest(),
                    "roles": [*headless_coordinator.ROLES, "zcode"],
                }
                registration = config / "headless-runner.json"
                registration.write_text(json.dumps(private_runner), encoding="utf-8")
                self.assertEqual(fixture.propose().get("code"), "bad_task_draft")
                with patch("trisession.admin_auth.verify_protected_path", return_value=True):
                    with self.assertRaisesRegex(ValueError, "include its CLI pins"):
                        headless_coordinator.initialize(svc, dep, config)
                    legacy_pin = {k: v for k, v in zcode_pin.items() if k != "providerSha256"}
                    registration.write_text(json.dumps({**private_runner, "zcodePin": legacy_pin}), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "lacks providerSha256"):
                        headless_coordinator.initialize(svc, dep, config)
                    registration.write_text(json.dumps({**private_runner, "zcodePin": zcode_pin}), encoding="utf-8")
                    headless_coordinator.initialize(svc, dep, config)
            for role in set(executors) & manual:
                runtime = svc._manual_runtimes[role]
                runtime.endpoint_id = role
                runtime.matches_attempt.side_effect = (
                    lambda *args, ref=runtime: KimiWorkCoordinator.matches_attempt(ref, *args))

        workspaces = {}
        desktop_workspace = parent / "codex-desktop" if exclusive_paths is not None else summary
        desktop_workspace.mkdir(exist_ok=True)
        with svc.store.connect() as db:
            db.execute("UPDATE bindings SET workspace=?,account='fixture' WHERE role='codex'", (str(desktop_workspace),))
            if codex_worker or codex_pin:
                db.execute("UPDATE bindings SET verified='0',host_version='fixture' WHERE role='codex'")
            db.execute("UPDATE acceptor_trust_root SET token_sha256=?,public_session_sha256=? WHERE id=1",
                       (fingerprint, session_sha))
            for role in executors:
                if role == "codex":
                    workspaces[role] = summary
                    continue
                endpoint = zcode_endpoint if role == "zcode" else {
                    "host": role + "-desktop", "sessionId": "fixture-" + role, "account": "fixture",
                    "workspace": str(parent / role),
                }
                workspace = workspaces[role] = Path(endpoint["workspace"])
                workspace.mkdir(exist_ok=True)
                db.execute("INSERT INTO bindings(role,harness,host,session_id,account,workspace,host_version,"
                           "transport,verified,verified_at,revoked_at,generation) VALUES (?,?,?,?,?,?,"
                           "?,'mcp-claim',?,?,'','1')",
                           (role, role, endpoint["host"], endpoint["sessionId"], endpoint["account"], str(workspace),
                            (zcode_pin["version"] if role == "zcode" else
                             "0.2.2-rc.5" if broker_worktrees and role == "dsh" else "fixture"),
                            "0" if broker_worktrees else "1", "" if broker_worktrees else utcnow()))
        def verify_codex_heartbeat():
            binding = svc.binding("codex")
            endpoint = {"sessionKey": "codex", "hostType": "codex", "endpointId": "codex",
                        "host": binding["host"], "account": binding["account"], "workspace": binding["workspace"],
                        "sessionId": binding["session_id"]}
            result = svc._verify_shared_live_binding("codex", endpoint, method="protected-desktop-cli-broker")
            self.assertEqual(result["state"], "binding_verified")
            self.assertEqual(svc.binding("codex")["generation"], binding["generation"])

        if broker_worktrees and codex_pin:
            verify_codex_heartbeat()
        if pool:
            from time import monotonic

            identity = {"cliSha256": "a" * 64, "cliVersion": "0.2.2-rc.5", "trustMode": "pinned_sha256",
                        "cliIdentityDigest": "b" * 64}
            if zcode_worker:
                from scripts import headless_desktop

                with patch("trisession.cli_trust._expected_path", return_value=zcode_exe), \
                        headless_desktop.verified_cli("zcode", zcode_pin, allow_opt_in=True) as held:
                    identity = headless_desktop._execution_identity("zcode", held)
            svc._headless_cli_identities = {}
            for role in executors:
                binding = svc.binding(role)
                endpoint = {"sessionKey": role, "hostType": role, "endpointId": role,
                            "host": binding["host"], "account": binding["account"], "workspace": binding["workspace"],
                            "sessionId": binding["session_id"]}
                if role == "antigravity":
                    dep["antigravity_manual"] = {
                        "host_version": binding["host_version"],
                        "session_sha256": hashlib.sha256(binding["session_id"].encode()).hexdigest(),
                    }
                svc._verify_shared_live_binding(role, zcode_endpoint if role == "zcode" else endpoint,
                                                method="protected-desktop-cli-broker")
                svc._headless_runner_live[role] = monotonic()
                svc._headless_cli_identities[role] = (monotonic(), identity)
        if lead != "codex":
            from trisession.lead_router import compute_blueprint_digest

            issuer["allowed_roles"] = ["codex", "antigravity"]
            if svc.binding(lead) is None:
                lead_workspace = parent / lead
                lead_workspace.mkdir()
                with svc.store.connect() as db:
                    db.execute("INSERT INTO bindings(role,harness,host,session_id,account,workspace,host_version,"
                               "transport,verified,verified_at,revoked_at,generation) VALUES (?,?,?,?,'fixture',?,"
                               "'fixture','mcp-claim','1',?,'','1')",
                               (lead, lead, lead + "-desktop", "fixture-" + lead, str(lead_workspace), utcnow()))
            workflow = {"strategyId": "dual", "complexityTier": "L1", "maxReviewRounds": 2,
                        "gates": {f"gate{i}": True for i in range(1, 5)}}
            fixture.draft.update(leadRole=lead, projectId=fixture.draft.get("projectId", "proj-default"),
                                 blueprintId="bp-fixture", revision=1, expectedRevision=1, workflow=workflow, baseCommit=base)
            fixture.draft["blueprintDigest"] = compute_blueprint_digest({**fixture.draft, **workflow})
            switch = {"op": "approval_switch_controller", "expected_role": "codex",
                      "expected_generation": 1, "new_role": lead}
            self.assertFalse(svc.handle_coordinator_pipe_request(switch, fixture.medium)["ok"])
            self.assertFalse(fixture.propose()["ok"])
            self.assertEqual(svc._read_live_control_state(), ("codex", 1))
            switched = svc.handle_coordinator_pipe_request(switch, fixture.high)
            self.assertEqual(switched.get("generation"), 2, switched)
            self.assertEqual(svc.handle_coordinator_pipe_request(switch, fixture.high)["code"], "stale")
            revision = {k: fixture.draft[k] for k in ("projectId", "blueprintId", "revision", "blueprintDigest")}
            registered = svc.handle_coordinator_pipe_request(
                {**revision, "op": "register_blueprint_revision", "expectedRevision": 0}, fixture.medium)
            self.assertTrue(registered.get("ok"), registered)
        if zcode_worker:
            from trisession.lead_router import build_blueprint, compute_blueprint_digest

            args = {"lead_role": lead, "strategy_id": "dual", "project_id": "proj-default",
                    "blueprint_id": "bp-zcode", "base_commit": base}
            prompt = "Use Z-Code to write the isolated worker artifact"
            self.assertNotIn("zcode", build_blueprint(prompt, **args)["plan"])
            blueprint = build_blueprint(prompt, **args, allow_zcode=True)
            self.assertEqual(blueprint["exclusivePaths"], exclusive_paths)
            keys = ("title", "scope", "leadRole", "projectId", "blueprintId", "revision", "baseCommit",
                    "plan", "exclusivePaths", "blueprintDigest")
            fixture.draft.update({key: blueprint[key] for key in keys},
                                 expectedRevision=blueprint["revision"],
                                 workflow={key: blueprint[key] for key in
                                           ("strategyId", "complexityTier", "maxReviewRounds", "gates")})
            if pool:
                fixture.draft["exclusivePaths"] = {}
                fixture.draft["blueprintDigest"] = compute_blueprint_digest({**fixture.draft, **fixture.draft["workflow"]})
            revision = {k: fixture.draft[k] for k in ("projectId", "blueprintId", "revision", "blueprintDigest")}
            self.assertTrue(svc.handle_coordinator_pipe_request(
                {**revision, "op": "register_blueprint_revision", "expectedRevision": 0}, fixture.medium)["ok"])
            with svc.store.connect() as conn:
                start.set_approval_policy(conn, "strict")
            self.assertEqual(fixture.propose().get("code"), "bad_task_draft")
            with svc.store.connect() as conn:
                start.set_approval_policy(conn, "auto")
        proposed = fixture.propose()
        self.assertEqual(proposed.get("state"), "pending", proposed)
        self.assertEqual(svc.store.rows("tasks"), [])
        start_card = fixture.card()
        if codex_pin:
            self.assertFalse(start_card.get("codexWorker"))
        self.assertEqual(start_card["tool"], "start_task")
        self.assertFalse(fixture.decide(start_card, token=fixture.medium)["ok"])
        if zcode_worker:
            self.assertEqual(start_card["zcodePinDigest"], digest(zcode_pin))
            with patch.object(svc, "_headless_zcode_pin", {**zcode_pin, "entrySha256": "0" * 64}):
                self.assertFalse(fixture.decide(start_card)["ok"])
        if external_project:
            from trisession.project_repository import ProjectRepositoryError
            with patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                    patch("trisession.worktree_acl.WindowsWorktreeAcl"):
                with patch("trisession.project_repository.import_project_repository",
                           side_effect=ProjectRepositoryError("project_repo_unreadable")):
                    self.assertEqual(fixture.decide(start_card).get("code"), "project_repo_unreadable")
                self.assertFalse(svc.store.rows("tasks"))
                self.assertFalse(svc.store.rows("attempts"))
                decision = fixture.decide(start_card)
                if parallel_wave:
                    from trisession.lead_router import compute_blueprint_digest

                    extra = {**fixture.draft, "request_id": "start-" + "e" * 32,
                             "blueprintId": "bp-parallel-wave",
                             "plan": {lead: "Summarize the second wave", "opencode": "Write the next marker"},
                             "executionModes": {"opencode": "cli"},
                             "cards": [{**fixture.draft["cards"][0], "eligibleRoles": ["opencode"],
                                        "paths": ["wave-b.txt"]}]}
                    extra["blueprintDigest"] = compute_blueprint_digest({**extra, **extra["workflow"]})
                    revision = {key: extra[key] for key in ("projectId", "blueprintId", "revision", "blueprintDigest")}
                    self.assertTrue(svc.handle_coordinator_pipe_request(
                        {**revision, "op": "register_blueprint_revision", "expectedRevision": 0}, fixture.medium)["ok"])
                    proposed_b = svc.handle_coordinator_pipe_request(extra, fixture.medium)
                    self.assertEqual(proposed_b.get("state"), "pending", proposed_b)
                    started_b = fixture.decide(fixture.card(extra["request_id"]))
                    self.assertEqual(started_b.get("state"), "committed", started_b)
                    task_b = started_b["taskId"]
                    with svc.store.connect() as conn:
                        self.assertEqual(start.queue_projection(conn, 5), {"pendingCount": 0, "queuedCount": 0})
            # Once approved, execution and export are independent of later source changes.
            git("-C", business, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                "commit", "--allow-empty", "-m", "Work continues outside Team Up")
            advanced = git("-C", business, "rev-parse", "HEAD")
            self.assertNotEqual(advanced, base)
        else:
            decision = fixture.decide(start_card)
        self.assertEqual(decision.get("state"), "committed", decision)
        self.assertEqual(fixture.decide(start_card), decision)
        task = decision["taskId"]
        self.assertTrue(svc._plan_confirmed(task))

        if lead != "codex":
            reverse = {"op": "approval_switch_controller", "expected_role": lead,
                       "expected_generation": 2, "new_role": "codex"}
            self.assertEqual(svc.handle_coordinator_pipe_request(reverse, fixture.high)["code"], "active_task_exists")
            if not codex_worker and "codex" in roles:
                from trisession.core import DomainError

                with self.assertRaises(DomainError) as readonly:
                    svc._dispatch_in_worktree(svc.task(task), "codex", {"expected_attempt": 0, "base": base},
                                              actor=lead)
                self.assertEqual(readonly.exception.code, "worktree_role_read_only")
                self.assertFalse(svc.store.rows("attempts", task_id=task, role="codex"))

        # Simulated host delivery sets only the frozen attempt and workspace.
        for role in roles:
            if broker_worktrees:
                continue  # The real production scheduler must reserve the first isolated attempt.
            binding = svc.binding(role)
            workspace = summary if role == "codex" else workspaces[role]
            dispatch = f"{task}/{role}/a1"
            if live is not None and role != "codex":
                workspace, live_meta = live.reserve(dispatch)
                workspaces[role] = workspace
            physical = svc._require_workspace_physical_identity(str(workspace))
            mode = ("manual_wake" if role in manual else
                    "opencode_native" if role == "opencode" else "fixture_native")
            state = "manual_awaiting_claim" if role in manual else "delivered"
            attempt = {
                "task_id": task, "role": role, "attempt_no": "1", "dispatch_id": dispatch,
                "delivery_id": "DEL-" + digest({"dispatch": dispatch})[:24],
                "target_host": binding["host"], "target_session_id": binding["session_id"],
                "target_workspace": str(workspace), "binding_generation": "1",
                "target_workspace_real": physical["realPath"], "target_workspace_dev": str(physical["device"]),
                "target_workspace_ino": str(physical["inode"]), "state": state,
                "write_state": "writing" if role == "dsh" else "not_delivered",
                "worktree_json": canonical({"dispatch_mode": mode}) if role != "codex" else "",
            }
            if headless and role != "codex":
                attempt["worktree_json"] = canonical({
                    **(live_meta if live is not None else {}),
                    "dispatch_mode": mode, "execution_origin": "headless_cli",
                })
            if role == "opencode":
                attempt["native_delivery_json"] = canonical({"state": "verified", "native_message_id": "fixture"})
            svc.store.record("fixture.host_delivery", rows={
                "attempts": attempt, "branches": svc._branch_put(task, role, status=state, current_attempt="1"),
            }, task_id=task, role=role)

        servers = {}
        credentials = {}
        with patch.dict("os.environ", {"TRISESSION_ALLOW_REAL_DELIVERY": "1"}):
            for role in executors:
                binding = svc.binding(role)
                proof = parent / f"proof-{role}.sqlite3"
                proof.touch()
                (config / "mcp" / f"{role}.json").write_text(json.dumps({
                    "endpointId": role, "hostType": role, "sessionKey": role, "sessionId": binding["session_id"],
                    "host": binding["host"], "account": binding["account"], "workspace": binding["workspace"],
                    "roots": [str(attempts_dir) if broker_worktrees else binding["workspace"]],
                    "allowedClientSids": [fixture.sid], "proofDb": str(proof),
                    **({"expectedConvDigest": digest(role)} if broker_worktrees and role in manual else {}),
                }), encoding="utf-8")
                server = servers[role] = ToolServer(
                    parent, config, role, source="real", mode="native", proof_db=proof,
                    expected_conv_digest=digest(role), _coordinator_service=svc,
                    _caller_token=fixture.medium, _kimiwork_runtime=svc._manual_runtime_for(role),
                    _codex_worker_internal=codex_worker and role == "codex",
                    _zcode_worker_internal=zcode_worker and role == "zcode",
                )
                credential = credentials[role] = {
                    "connection_id": "fixture-" + role, "connection_proof": digest("credential-" + role),
                }
                if not broker_worktrees or role in manual:
                    register_connection(server, connection_id=credential["connection_id"],
                                        credential_sha=hashlib.sha256(credential["connection_proof"].encode()).hexdigest())

                if headless and role in manual:
                    runtime = svc._manual_runtimes[role]
                    runtime.server.side_effect = lambda *_a, ref=server, **_kw: copy(ref)
                    runtime.config = credentials[role]
                    runtime.credentials.return_value = credentials[role]

            acl = Mock()

            def pin(attempt, _files):
                acl.seal(Path(attempt["target_workspace"]))
                return {**json.loads(attempt["worktree_json"]), "commit": digest(attempt["role"])[:40]}

            def call(role, tool, args):
                server = servers[role]
                ticket = svc._approval_queue.request(server, tool=tool, args=args, call_id=role + "-" + tool,
                                                     hook_evidence="registered" if role in manual else "host_completed",
                                                     **credentials[role])
                intent = svc._approval_queue.intents[ticket["requestId"]]
                if role in manual:
                    self.assertEqual(ticket["state"], "approved", ticket)
                    # Model an enrolled host callback's already verified durable link.
                    intent.durable_link_guard = lambda _intent: nullcontext()
                    svc._approval_queue.issue(intent)
                else:
                    self.assertEqual(ticket["state"], "issued", ticket)
                self.assertTrue(intent.policy_preauthorized)
                self.assertFalse(intent.human_confirmed)
                self.assertEqual(svc._approval_queue.pending()["requests"], [])
                result = server.call(tool, args, proof_nonce=intent.nonce, approval_request_id=intent.request_id,
                                     **credentials[role])
                self.assertFalse(result.get("isError"), (role, tool, result))
                expected = "claimed" if tool == "trisession_claim_task" else "accepted"
                self.assertEqual(result["structuredContent"]["state"], expected, (role, tool, result))
                return result["structuredContent"]

            with ExitStack() as mocks:
                if broker_worktrees:
                    mocks.enter_context(patch("trisession.admin_auth.get_current_windows_token_identity",
                                              return_value=service_identity))
                    mocks.enter_context(patch("trisession.admin_auth.verify_medium_dsh_layout", return_value=True))
                else:
                    mocks.enter_context(patch.object(svc, "_load_coordinator_mcp_tool",
                        side_effect=lambda _op, request, *_a, **_kw: (servers[request["endpoint_id"]], {}, {}, {})))
                mocks.enter_context(patch("trisession.admin_auth.verify_protected_path", return_value=True))
                if not broker_worktrees:
                    mocks.enter_context(patch("trisession.admin_auth._verify_p256_signature", return_value=True))
                if external_project:
                    mocks.enter_context(patch("trisession.worktree_acl.WindowsWorktreeAcl", return_value=acl))
                elif broker_worktrees:
                    mocks.enter_context(patch.object(svc, "_worktree_policy", return_value=(policy, acl)))
                elif live is not None:
                    mocks.enter_context(patch.object(svc, "_worktree_policy", return_value=(live.policy, live.acl)))
                else:
                    mocks.enter_context(patch.object(svc, "_worktree_validate", return_value={
                        "staging_repo": str(parent), "branch": "teamup/fixture", "base": "0" * 40,
                    }))
                    mocks.enter_context(patch.object(svc, "_assert_pinned_worktree"))
                    mocks.enter_context(patch.object(svc, "_pin_attempt_worktree", side_effect=pin))
                    mocks.enter_context(patch.object(svc, "_manual_worktree_acl", side_effect=lambda attempt:
                        (Path(attempt["target_workspace"]), acl, None)))
                if pool == "partial":
                    self._exercise_partial_pool(svc, dep, fixture.medium, broker_proof, identity, acl, task)
                for role in (() if pool == "partial" else executors):
                    artifact = workspaces[role] / "artifact.txt"
                    if headless:
                        def broker(op, token=fixture.medium, **kwargs):
                            if pool and op == "headless_take":
                                kwargs["cliIdentity"] = identity
                            return svc.handle_coordinator_pipe_request({
                                "op": op, "role": role, "runnerProof": broker_proof, **kwargs,
                            }, token)

                        run_id = digest(role)
                        self.assertFalse(broker("headless_take", token=fixture.high, runId=run_id)["ok"])
                        if codex_worker and lead == "codex":
                            bypass = svc._execute_shared_pilot_step({
                                "op": "shared_pilot_step", "action": "codex_handback", "task_id": task,
                                "step_id": "summary-instead-of-worker", "payload": {"attempt_no": 1},
                            }, dep)
                            self.assertEqual(bypass.get("code"), "task_preauthorization_required")
                        if pool:
                            self.assertFalse(svc.store.rows("attempts", task_id=task))
                        elif broker_worktrees:
                            heartbeat = broker("headless_take", runId=run_id)
                            self.assertTrue(heartbeat.get("ok"), heartbeat)
                            self.assertIsNone(heartbeat.get("run"))
                            self.assertEqual(svc.binding(role)["transport"], "self" if codex_worker else "mcp-claim")
                            self.assertEqual(svc.binding(role)["generation"], "1")
                            self.assertEqual(svc.binding(role)["verified"], "1")
                            if role == "dsh":
                                from trisession.core import DomainError

                                spec = {"expected_attempt": 0, "base": base, "manual_wake": True}
                                with patch("trisession.admin_auth.get_current_windows_token_identity",
                                           return_value=fixture.medium), self.assertRaises(DomainError) as denied:
                                    svc._dispatch_in_worktree(svc.task(task), role, spec, actor="codex")
                                self.assertEqual(denied.exception.code, "service_identity_required")
                                self.assertEqual(svc.branch(task, role)["current_attempt"], "0")
                            for _ in range(3):
                                start.advance(svc, dep)
                            attempt = svc.store.row("attempts", task_id=task, role=role, attempt_no="1")
                            self.assertTrue(attempt, (svc.branch(task, role), svc.store.rows("shared_pilot_steps", task_id=task)))
                            self.assertEqual(attempt["state"], "manual_awaiting_claim",
                                             svc.store.rows("shared_pilot_steps", task_id=task))
                            workspace = Path(attempt["target_workspace"])
                            self.assertEqual(workspace.parent, attempts_dir)
                            self.assertRegex(workspace.name, "^[0-9a-f]{32}$")
                            self.assertEqual(git("-C", workspace, "rev-parse", "HEAD"), base)
                            artifact = workspace / artifact_relpath
                            if role != "codex":
                                from trisession.core import DomainError

                                cred = credentials[role]
                                register_connection(servers[role], connection_id=cred["connection_id"],
                                                    credential_sha=hashlib.sha256(cred["connection_proof"].encode()).hexdigest())
                                for evidence, code in (("headless_job", "headless_proof_required"),
                                                       ("host_completed", "approval_dispatch_required")):
                                    with self.assertRaises(DomainError) as denied:
                                        svc._approval_queue.request(
                                            servers[role], tool="trisession_claim_task", args={"taskId": task},
                                            call_id="untrusted-transport", hook_evidence=evidence, **credentials[role],
                                        )
                                    self.assertEqual(denied.exception.code, code)
                        if close_failed == "pool_preclaim":
                            from trisession.verify_hooks import VerifyHookError

                            with patch("trisession.headless_coordinator._export_attempt_verify_material",
                                       side_effect=VerifyHookError("verify_hook_timeout")), \
                                    patch.object(svc, "_hold_manual_worktree", side_effect=OSError("fixture hold write")):
                                failed = broker("headless_take", runId=run_id)
                            self.assertEqual(failed.get("code"), "headless_storage_unavailable")
                            with svc.store.connect() as db:
                                execution, = db.execute("SELECT execution_task_id FROM dispatch_pool_runs "
                                                        "WHERE task_id=?", (task,)).fetchone()
                            initial = svc.attempt(execution, role, 1)
                            self.assertEqual(initial["state"], "manual_awaiting_claim")
                            self.assertEqual(json.loads(initial["native_delivery_json"])["diagnostic"],
                                             {"reasonCode": "verify_hook_timeout"})
                            self.assertFalse(svc._attempt_receipt(execution, role, 1, "claim", "accepted"))
                            self._exercise_stop_closeout(svc, dep, fixture, task, run_id, broker, acl, None,
                                                         mode=close_failed, execution=execution)
                            return
                        take = broker("headless_take", runId=run_id)
                        self.assertTrue(take.get("run"), take)
                        if pool:
                            self.assertEqual(take["run"]["poolCardId"], "test-card")
                            self.assertEqual(take["run"]["maxReworkTurns"], 3 if take["run"]["verifyMaterial"] else 1)
                            wave_id = task_b if parallel_wave and role == "opencode" else task
                            marker_path = "wave-b.txt" if wave_id != task else artifact_relpath
                            artifact = Path(take["run"]["workspace"]) / marker_path
                            if parallel_wave and role == "dsh":
                                other_take = svc.handle_coordinator_pipe_request({
                                    "op": "headless_take", "role": "opencode", "runnerProof": broker_proof,
                                    "runId": digest("opencode"), "cliIdentity": identity,
                                }, fixture.medium)
                                self.assertTrue(other_take.get("run"), other_take)
                                self.assertNotEqual(other_take["run"]["workspace"], take["run"]["workspace"])
                            if parallel_wave and role == "opencode":
                                self.assertEqual(take, other_take)
                            from trisession.snapshot import build_shared_snapshot

                            active = build_shared_snapshot(svc, production=True, task_id=wave_id,
                                                           zcode_enrolled=zcode_worker)["task"]["dispatchPool"]
                            self.assertEqual((active["mode"], active["counts"]["running"], active["terminal"]),
                                             ("dynamic_pool", 1, False))
                            self.assertIsNone(active["windowEndAt"])
                            self.assertIsInstance(active["cards"][0]["runs"][0]["startedAt"], int)
                            self.assertNotIn(take["run"]["taskId"], canonical(active))
                        take_id, run_id = run_id, take["run"]["id"]
                        self.assertTrue(broker("headless_status", runId=run_id)["active"])
                        self.assertEqual(broker("headless_take", runId=take_id), take)
                        waiting = broker("headless_take", runId=digest(role + "-different"))
                        self.assertEqual(waiting, {"ok": True, "run": None, "waitSeconds": 5})
                        with patch("trisession.headless_coordinator._active", return_value=False):
                            self.assertEqual(broker("headless_status", runId=run_id),
                                             {"ok": True, "active": False})
                        readback = {"outcome": "completed", "exitCode": 0,
                                    "outputSha256": digest("output"), "sessionSha256": digest("cli-session")}
                        if pool:
                            readback["cliIdentity"] = identity
                        if close_failed:
                            self._exercise_stop_closeout(svc, dep, fixture, task, run_id, broker, acl,
                                                         readback, mode=close_failed, execution=take["run"]["taskId"])
                            return
                        self.assertEqual(broker("headless_finish", runId=run_id,
                                               result={**readback, "hostCompletion": "verified"})["code"],
                                         "headless_result_unverified")
                        if role == "zcode":
                            import threading
                            from scripts import headless_desktop

                            if pool == "salvage":
                                from trisession.headless_coordinator import _lease

                                run_spec = take["run"]
                                self.assertEqual(run_spec["maxReworkTurns"], 3)
                                self.assertEqual(run_spec["timeoutSeconds"], 300)
                                failure = {"checkName": "card-verify-1", "exitCode": 1, "mutatedWorktree": False,
                                           "timedOut": False, "outputPreview": "expected fixture marker"}
                                refused = {**readback, "outcome": "cli_failed", "reasonCode": "verify_hook_failed",
                                           "sessionSha256": "", "verifyFailure": failure}
                                blocked = broker("headless_finish", runId=run_id, result=refused)
                                self.assertEqual(blocked["code"], "verify_hook_failed", blocked)
                                start.advance(svc, dep)
                                from trisession.snapshot import build_shared_snapshot

                                card, = build_shared_snapshot(svc, production=True, task_id=task, zcode_enrolled=True)[
                                    "task"]["dispatchPool"]["cards"]
                                self.assertEqual(card["verifyFailure"], failure)
                                self.assertEqual(card["runs"][0]["verifyFailure"], failure)
                                self.assertEqual(card["status"], "queued")
                                take = broker("headless_take", runId=digest("salvage-retry"))
                                self.assertIn("expected fixture marker", take["run"]["reworkFeedback"])
                                self.assertNotEqual(run_spec["workspace"], take["run"]["workspace"])
                                self.assertEqual(_lease(svc.attempt(run_spec["taskId"], role, 1))["state"], "failed")
                                run_id = take["run"]["id"]
                                artifact = Path(take["run"]["workspace"]) / artifact_relpath

                            from trisession.headless_job import HeadlessProcessResult

                            def write_then_timeout(*args, **kwargs):
                                artifact.parent.mkdir(parents=True, exist_ok=True)
                                artifact.write_text("zcode isolated CLI edit", encoding="utf-8")
                                return HeadlessProcessResult("timeout", 1, b"", b"")

                            with patch("trisession.cli_trust._expected_path", return_value=zcode_exe), \
                                    patch.object(headless_desktop, "_zcode_expected_exe", return_value=zcode_exe), \
                                    (patch.object(headless_desktop, "run_headless_process", side_effect=write_then_timeout)
                                     if pool == "salvage" else nullcontext()):
                                tampered = headless_desktop.run_job(
                                    role, {**zcode_pin, "entrySha256": "0" * 64}, repo_parent, take["run"],
                                    threading.Event(), allow_opt_in=True,
                                )
                                self.assertEqual(tampered.get("reasonCode"), "cli_pin")
                                self.assertFalse(artifact.exists())
                                readback = headless_desktop.run_job(
                                    role, zcode_pin, repo_parent, take["run"], threading.Event(), allow_opt_in=True,
                                )
                            self.assertEqual(readback["outcome"], "completed", readback)
                            self.assertEqual(readback["verifyRequiredPassed"], 2 if pool == "merged_checks" else 1)
                            self.assertEqual(readback["verifyRunId"], run_id)
                            finish = broker("headless_finish", runId=run_id, result=readback)
                            if pool == "salvage":
                                from trisession import verifier_runner, verify_hooks
                                from trisession.verifier_sandbox import lease_package_sid

                                self.assertIs(readback["salvagedAfterTimeout"], True)
                                self.assertEqual(finish, {"ok": True, "state": "verifying"})
                                self.assertEqual(broker("headless_finish", runId=run_id, result=readback), finish)
                                self.assertEqual(broker("headless_finish", runId=run_id,
                                                       result={**readback, "outputSha256": "f" * 64})["code"],
                                                 "headless_result_changed")
                                execution_id = take["run"]["taskId"]
                                self.assertIsNone(svc._attempt_receipt(execution_id, role, 1, "handback", "accepted"))
                                acl_calls = acl.seal.call_count
                                svc._headless_salvage_callers.clear()
                                svc.recover_manual_worktrees()
                                recovered = svc.attempt(execution_id, role, 1)
                                self.assertEqual(recovered["state"], "claimed")
                                self.assertIs(_lease(recovered)["salvageCoordinatorInterrupted"], True)
                                self.assertEqual(acl.seal.call_count, acl_calls)

                                def independent_check(lease, **kwargs):
                                    self.assertEqual(lease["verifyMaterial"]["checks"][0]["command"], ["python", "-V"])
                                    checked = verify_hooks.run_lease_verify_hooks(
                                        lease["worktreeRoot"], lease["verifyMaterial"],
                                    )
                                    return {"ok": checked["ok"], "passed": checked["passed"], "verifyRunId": lease["runId"],
                                            "verifyConfigSha256": checked["configSha256"],
                                            "verifyWorktreeSha256": checked["worktreeSha256"],
                                            "verifyPassedCount": checked["passedCount"],
                                            "verifyRequiredPassed": checked["requiredPassedCount"],
                                            "sandboxSid": lease_package_sid(lease["runId"])}

                                self.assertFalse(svc.handle_coordinator_pipe_request({"op": "verify_take"}, fixture.medium)["ok"])
                                with patch.object(verifier_runner, "execute_lease", side_effect=independent_check):
                                    verified = verifier_runner.run_once(
                                        lambda req: svc.handle_coordinator_pipe_request(req, verifier))
                                self.assertEqual(verified.get("state"), "finished", verified)
                                start.advance(svc, dep)
                                self.assertIsNone(svc._attempt_receipt(execution_id, role, 1, "handback", "accepted"))
                                self.assertEqual(broker("headless_finish", runId=run_id, result=readback)["state"], "accepted")
                                start.advance(svc, dep)
                                with svc.store.connect() as conn:
                                    states = conn.execute("SELECT state FROM native_verify_leases").fetchall()
                                    self.assertEqual([row[0] for row in states], ["consumed"])
                                hooks = json.loads(svc.attempt(execution_id, role, 1)["worktree_json"])["verificationHooks"]
                                self.assertEqual(hooks["declarativeAttestation"], "independent_low_priv_verifier_bound")
                                finish = broker("headless_status", runId=run_id)
                        elif broker_worktrees:
                            artifact.write_text("isolated worker edit", encoding="utf-8")
                            finish = broker("headless_finish", runId=run_id, result=readback)
                        elif live is not None:
                            readback = live.execute(take["run"])
                            finish = broker("headless_finish", runId=run_id, result=readback)
                        else:
                            artifact.write_text(f"isolated CLI fixture for {role}", encoding="utf-8")
                            with patch("trisession.attempt_worktree._worktree_metadata"), \
                                 patch("trisession.attempt_worktree._git",
                                       side_effect=[b"", b"artifact.txt\0", b""]):
                                finish = broker("headless_finish", runId=run_id, result=readback)
                        self.assertEqual(finish.get("state"), "accepted", finish)
                        if live is not None:
                            live.verify(workspaces[role], svc.attempt(task, role, 1), finish)
                        self.assertEqual(broker("headless_finish", runId=run_id, result=readback), finish)
                        self.assertEqual(broker("headless_status", runId=run_id), finish)
                        changed = dict(readback, outputSha256=digest("different"))
                        self.assertEqual(broker("headless_finish", runId=run_id, result=changed)["code"],
                                         "headless_result_changed")
                    else:
                        claim = call(role, "trisession_claim_task", {"taskId": task})
                        artifact.write_text(f"isolated fixture for {role}", encoding="utf-8")
                        item = {"path": str(artifact), "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest()}
                        call(role, "trisession_submit_result", {
                            "taskId": task, "claimReceiptId": claim["claimReceiptId"], "summary": "Fixture result",
                            "artifacts": [item], "evidence": [item], "assertions": [{"name": "fixture", "passed": True}],
                        })
                    with closing(sqlite3.connect(servers[role].proof_db)) as proof:
                        rows = proof.execute(
                            "SELECT tool_name,approval_mode,used,approval_receipt_id FROM proofs").fetchall()
                    self.assertEqual({row[0] for row in rows}, WRITE_TOOLS)
                    self.assertTrue(all(row[1:3] == ("policy_preauthorized", 1) and row[3] for row in rows))

                # The service advances reviews and the Codex summary independently.
                for _ in range(7):
                    start.advance(svc, dep)
                for branch in svc.store.rows("branches", task_id=task):
                    if branch["write_scope"] == "scope:readonly":
                        self.assertEqual(branch["current_attempt"], "0")
                        self.assertEqual(branch["review_state"], "pending")
                    else:
                        self.assertEqual(branch["review_state"], "accepted",
                                         (branch, svc.store.rows("shared_pilot_steps", task_id=task)))
                if live is None and not broker_worktrees:
                    self.assertEqual(acl.seal.call_count, len(executors) * (2 if headless else 1))

                intent_request = {"op": "accept_intent", "args": {"task_id": task}}
                import time
                from trisession.shared_final import FINAL_APPROVAL_TTL_SECONDS

                initial_clock = (patch("trisession.shared_final_approvals.time.time",
                                       return_value=time.time() - FINAL_APPROVAL_TTL_SECONDS - 2)
                                 if final_reapply else nullcontext())
                with initial_clock:
                    pending = svc.handle_coordinator_pipe_request(intent_request, signer)
                    self.assertEqual(pending.get("state"), "pending_human_approval", pending)
                    self.assertNotIn("statement", pending)
                    final = fixture.card()
                self.assertEqual(final["tool"], "accept_task")
                if parallel_wave:
                    from base64 import b64decode
                    from trisession.snapshot import _public_ref

                    discovery = svc.handle_coordinator_pipe_request({"op": "accept_ready"}, signer)
                    self.assertEqual(discovery["taskIds"], [task_b, task])
                    second_intent = {"op": "accept_intent", "args": {"task_id": task_b}}
                    prepared = svc.handle_coordinator_pipe_request(second_intent, signer)
                    self.assertEqual(prepared.get("state"), "pending_human_approval", prepared)
                    final_b = fixture.card(prepared["requestId"])
                    self.assertNotEqual(final_b["argsSha"], final["argsSha"])
                    self.assertEqual(fixture.decide(final_b)["state"], "approved")
                    discovery = svc.handle_coordinator_pipe_request({"op": "accept_ready"}, signer)
                    self.assertEqual(discovery["taskIds"], [task_b, task])
                    proof_b = svc.handle_coordinator_pipe_request(second_intent, signer)
                    grant_b = {**proof_b["statement"], "signature": signing_key.sign(b64decode(proof_b["canonical_b64"]))}
                    accepted_b = svc.handle_coordinator_pipe_request({"op": "accept_task", "args": {
                        "task_id": task_b, "actor": "codex", "acceptor_grant": grant_b,
                    }}, signer)
                    self.assertTrue(accepted_b.get("applied"), accepted_b)
                    self.assertNotEqual(svc.task(task)["acceptance_state"], "accepted")
                    bundle_b = svc.handle_coordinator_pipe_request({
                        "op": "export_project_bundle", "task_id": _public_ref("TASK", task_b), "card": "test-card",
                    }, fixture.medium)
                    self.assertTrue(bundle_b.get("ok"), bundle_b)
                    second_bundle = parent / "wave-b.bundle"
                    second_bundle.write_bytes(b64decode(bundle_b["bundleBase64"], validate=True))
                    git("-C", business, "bundle", "verify", second_bundle)
                    ref_b, = bundle_b["refs"]
                    git("-C", business, "fetch", second_bundle, ref_b)
                    self.assertEqual(git("-C", business, "show", "FETCH_HEAD:wave-b.txt"), "isolated worker edit")
                    self.assertEqual(git("-C", business, "status", "--porcelain"), "")
                if final_reapply:
                    from trisession.shared_diff import read_sealed_diff
                    from trisession.snapshot import _public_ref, build_shared_snapshot

                    ref = _public_ref("TASK", task)
                    with svc.store.connect() as db:
                        db.execute("BEGIN")
                        diff = read_sealed_diff(svc, db, ref, card_id="test-card", readable=True)
                    self.assertTrue(diff["ok"], diff)
                    self.assertEqual(diff["cardId"], "test-card")
                    self.assertIn("isolated worker edit", diff["files"][0]["unified"])
                    self.assertFalse(any(item.get("path", "").startswith("teamup-headless-") for item in diff["files"]))
                    renew = {"op": "task_final_reapply", "task_ref": ref}
                    self.assertFalse(svc.handle_coordinator_pipe_request(renew, fixture.high)["ok"])
                    audited = build_shared_snapshot(svc, production=True)
                    from trisession.kimi_contract import to_kimi_2_2

                    self.assertEqual(to_kimi_2_2(audited)["pilot"]["controlRole"], lead)
                    before = audited["task"]["finalApproval"]
                    self.assertEqual((before["state"], before["canReapply"]), ("expired", True))
                    renewed = svc.handle_coordinator_pipe_request(renew, fixture.medium)
                    self.assertTrue(renewed.get("reapplied"), renewed)
                    self.assertNotEqual(renewed["requestId"], final["requestId"])
                    self.assertFalse(fixture.decide(final)["ok"])
                    replay = svc.handle_coordinator_pipe_request(renew, fixture.medium)
                    self.assertEqual((replay["reapplied"], replay["requestId"]), (False, renewed["requestId"]))
                    final = fixture.card()
                    self.assertEqual(final["requestId"], renewed["requestId"])
                if pool:
                    states = {item["cardId"]: item["state"] for item in final["poolFinal"]["cards"]}
                    expected = {"test-card": "passed"}
                    if pool == "partial":
                        expected.update({"retry-card": "rescued_passed", "failed-card": "rescue_failed"})
                    self.assertEqual(states, expected)
                    self.assertEqual(final["poolFinal"]["partialSuccess"], pool == "partial")
                if lead != "codex":
                    self.assertEqual(final["leadRole"], lead)
                    self.assertEqual(final["blueprintDigest"], fixture.draft["blueprintDigest"])
                    expected_read_only = sorted(set(executors) - {lead}) if pool else ([] if codex_worker else ["codex"])
                    self.assertEqual(final.get("readOnlyRoles", []), expected_read_only)
                if codex_worker:
                    branch, = [row for row in final["branches"] if row["role"] == "codex"]
                    self.assertEqual(branch["execution_origin"], "headless_cli")
                    self.assertEqual(branch["commit_sha"], git("-C", staging, "rev-parse",
                                                               "refs/heads/teamup/" + task + "/codex/a1"))
                    self.assertEqual(git("-C", staging, "show", branch["commit_sha"] + ":artifact.txt"), "isolated worker edit")
                    status = start.draft_status(svc, {"op": "draft_status", "request_id": fixture.draft["request_id"]}, 5)
                    self.assertEqual(status["returnedRoles"], ["codex"])
                if zcode_worker:
                    self.assertEqual(final["blueprintDigest"], fixture.draft["blueprintDigest"])
                    self.assertEqual(final["zcodePinDigest"], digest(zcode_pin))
                    if pool:
                        item, = final["poolFinal"]["cards"]
                        commit, execution = item["commit"], item["executionTaskId"]
                    else:
                        branch, = [row for row in final["branches"] if row["role"] == "zcode"]
                        self.assertEqual(branch["execution_origin"], "headless_cli")
                        commit, execution = branch["commit_sha"], task
                        status = start.draft_status(svc, {"op": "draft_status", "request_id": fixture.draft["request_id"]}, 5)
                        self.assertEqual(status["returnedRoles"], ["zcode"])
                    self.assertEqual(commit, git("-C", staging, "rev-parse", f"refs/heads/teamup/{execution}/zcode/a1"))
                    self.assertEqual(git("-C", staging, "show", f'{commit}:{artifact_relpath}'),
                                     "zcode isolated CLI edit")
                    self.assertEqual(git("-C", main, "rev-parse", "HEAD"), base)
                self.assertEqual({row["name"] for row in final["artifacts"] if
                                  row.get("approvalMode") == "policy_preauthorized"},
                                 ({"test-card", "retry-card"} if pool == "partial" else
                                  {"test-card"} if pool else set(executors)))
                self.assertFalse(fixture.decide(final, token=fixture.medium)["ok"])
                self.assertEqual(fixture.decide(final).get("state"), "approved")
                if zcode_worker and not pool:
                    from trisession.core import DomainError

                    with svc.store.connect() as db:
                        db.execute("BEGIN IMMEDIATE")
                        db.execute("UPDATE tasks SET status='pool_closed' WHERE task_id=?", (task,))
                        with self.assertRaises(DomainError) as closed:
                            svc._public_acceptor_intent(task, signer, _shared_internal=True, _conn_override=db)
                        self.assertEqual(closed.exception.code, "accept_intent_not_ready")
                        db.rollback()
                intent = svc.handle_coordinator_pipe_request(intent_request, signer)
                if final_reapply:
                    from trisession.shared_final_approvals import decision_status

                    statement_expiry = intent["statement"]["expires_at"]
                    with patch("trisession.core.time.time", return_value=statement_expiry + 1):
                        expired = svc.handle_coordinator_pipe_request(intent_request, signer)
                    self.assertEqual(expired.get("code"), "approval_expired", expired)
                    with svc.store.connect() as db:
                        db.execute("BEGIN")
                        self.assertEqual(decision_status(db, final["requestId"], final["displayedDigest"],
                                                         now=statement_expiry + 1), "expired")
                import base64
                signature = signing_key.sign(base64.b64decode(intent["canonical_b64"])) if broker_worktrees else "a" * 128
                self.assertEqual(intent["statement"]["issuer_id"], "codex-independent")
                self.assertEqual(intent["statement"]["role"], "codex")
                self.assertEqual(intent["statement"]["evidence_sha256"], final["argsSha"])
                grant = {**intent["statement"], "signature": signature}
                request = {"op": "accept_task", "args": {"task_id": task, "actor": "codex", "acceptor_grant": grant}}
                self.assertFalse(svc.handle_coordinator_pipe_request(request, fixture.high)["ok"])
                if zcode_worker:
                    with svc.store.connect() as db:
                        old_card, = db.execute("SELECT card_json FROM shared_task_drafts WHERE task_id=?", (task,)).fetchone()
                        edited = json.loads(old_card)
                        old_digest = edited.pop("displayedDigest")
                        edited["zcodePinDigest"] = "c" * 64
                        edited["displayedDigest"] = digest(edited)
                        db.execute("UPDATE shared_task_drafts SET card_json=? WHERE task_id=?", (canonical(edited), task))
                        db.execute("UPDATE task_preauthorizations SET displayed_digest=? WHERE task_id=?",
                                   (edited["displayedDigest"], task))
                    with svc.store.connect() as db:
                        db.execute("BEGIN")
                        self.assertNotEqual(svc._acceptance_evidence_digest(db, task), grant["evidence_sha256"])
                    self.assertFalse(svc.handle_coordinator_pipe_request(request, signer)["ok"])
                    with svc.store.connect() as db:
                        db.execute("UPDATE shared_task_drafts SET card_json=? WHERE task_id=?", (old_card, task))
                        db.execute("UPDATE task_preauthorizations SET displayed_digest=? WHERE task_id=?", (old_digest, task))
                if codex_worker:
                    invalid = {**request, "args": {**request["args"], "acceptor_grant": {**grant, "signature": "0" * 128}}}
                    self.assertFalse(svc.handle_coordinator_pipe_request(invalid, signer)["ok"])
                if lead != "codex":
                    with svc.store.connect() as db:
                        old_card, = db.execute("SELECT card_json FROM shared_task_drafts WHERE task_id=?", (task,)).fetchone()
                        edited = json.loads(old_card)
                        edited["draft"]["blueprintDigest"] = "c" * 64
                        edited.pop("displayedDigest")
                        edited["displayedDigest"] = digest(edited)
                        db.execute("UPDATE shared_task_drafts SET card_json=? WHERE task_id=?", (canonical(edited), task))
                    stale = svc.handle_coordinator_pipe_request(request, signer)
                    self.assertEqual(stale.get("code"), "approval_decision_required", stale)
                    with svc.store.connect() as db:
                        db.execute("UPDATE shared_task_drafts SET card_json=? WHERE task_id=?", (old_card, task))
                if closeout:
                    queued_id = "start-" + "b" * 32
                    fixture.draft["request_id"] = queued_id
                    later = fixture._legacy_propose()
                    self.assertEqual(later.get("state"), "pending", later)
                    self.assertEqual(fixture._seed_legacy_approval(fixture.card(queued_id))["position"], 1)
                applied = svc.handle_coordinator_pipe_request(request, signer)
                self.assertTrue(applied.get("applied"), applied)
                self.assertFalse(svc.handle_coordinator_pipe_request(request, signer)["ok"])
                if pool == "partial":
                    response = svc.handle_coordinator_pipe_request({
                        "op": "task_draft_status", "request_id": fixture.draft["request_id"],
                        "include_project": True, "include_retry": True,
                    }, fixture.medium)
                    self.assertTrue(response["ok"], response)
                    retry = response["retry"]
                    self.assertEqual(retry["leadRole"], lead)
                    card, = retry["spec"]["cards"]
                    original = next(item for item in start_card["draft"]["cards"] if item["cardId"] == "failed-card")
                    self.assertEqual({key: card[key] for key in ("cardId", "paths", "eligibleRoles", "maxAttempts")},
                                     {key: original[key] for key in ("cardId", "paths", "eligibleRoles", "maxAttempts")})
                    self.assertIn("上轮失败", card["summary"])
                if external_project:
                    from trisession.snapshot import _public_ref
                    from trisession.shared_diff import read_sealed_diff

                    self.assertEqual(start_card["projectWorkspace"], repo_path)
                    self.assertEqual(start_card["baseCommit"], base)
                    task_ref = _public_ref("TASK", task)
                    if not pool:
                        with svc.store.connect() as db:
                            diff = read_sealed_diff(svc, db, task_ref, "dsh")
                            self.assertTrue(diff["ok"], diff)
                    selector = {"card": "test-card"} if pool else {"role": "dsh"}
                    query = {"op": "export_project_bundle", "task_id": task_ref, **selector}
                    invalid_selection = {"card": "missing-card"} if pool else {"role": "opencode"}
                    for invalid in (invalid_selection, {"task_id": "TASK-00000000"}, {"out": str(business)}):
                        self.assertFalse(svc.handle_coordinator_pipe_request({**query, **invalid}, fixture.medium)["ok"])
                    self.assertFalse(svc.handle_coordinator_pipe_request(query, fixture.high)["ok"])
                    # A subsequent physical rebind changes current generations,
                    # not the accepted project's signed historical routing.
                    with svc.store.connect() as db:
                        db.execute("UPDATE control_state SET generation=generation+1 WHERE id=1")
                    with svc.store.connect() as db, self.assertRaisesRegex(ValueError, "routing changed"):
                        svc._acceptance_evidence_digest(db, task)
                    result = svc.handle_coordinator_pipe_request(query, fixture.medium)
                    self.assertTrue(result.get("ok"), result)
                    if pool == "partial":
                        self.assertEqual(svc.handle_coordinator_pipe_request(
                            {**query, "card": "failed-card"}, fixture.medium,
                        )["code"], "project_export_card_not_found")
                        bundle_all = svc.handle_coordinator_pipe_request(
                            {"op": "export_project_bundle", "task_id": task_ref}, fixture.medium,
                        )
                        self.assertEqual(set(bundle_all["signedCommits"].values()), {
                            item["commit"] for item in final["poolFinal"]["cards"] if "commit" in item
                        })
                        self.assertEqual(set(bundle_all["refs"].keys()), set(bundle_all["signedCommits"].keys()))
                        with svc.store.connect() as db:
                            dropped = db.execute(
                                "SELECT * FROM dispatch_pool_runs WHERE task_id=? AND card_id='retry-card' "
                                "AND attempt=1 AND rescue=0", (task,),
                            ).fetchone()
                            db.execute("DELETE FROM dispatch_pool_runs WHERE run_key=?", (dropped["run_key"],))
                        self.assertFalse(svc.handle_coordinator_pipe_request(query, fixture.medium)["ok"])
                        with svc.store.connect() as db:
                            db.execute("INSERT INTO dispatch_pool_runs VALUES (" + ",".join("?" for _ in dropped) + ")",
                                       tuple(dropped))
                    data = base64.b64decode(result["bundleBase64"], validate=True)
                    self.assertEqual(hashlib.sha256(data).hexdigest(), result["sha256"])
                    file = parent / "accepted.bundle"
                    file.write_bytes(data)
                    self.assertEqual(git("-C", business, "status", "--porcelain"), "")
                    self.assertFalse((business / ".git/worktrees").exists())
                    git("-C", business, "bundle", "verify", file)
                    ref, = result["refs"]
                    git("-C", business, "fetch", file, ref)
                    self.assertEqual(git("-C", business, "rev-parse", "FETCH_HEAD"), result["refs"][ref])
                    self.assertEqual(git("-C", business, "show", "FETCH_HEAD:artifact.txt"), "isolated worker edit")
                    self.assertEqual(git("-C", business, "rev-parse", "HEAD"), advanced)
                    with svc.store.connect() as db:
                        nonce, raw = db.execute("SELECT nonce,proof_json FROM consumed_grants "
                                                "WHERE action='accept_task' AND json_extract(proof_json,'$.grant.task_id')=?",
                                                (task,)).fetchone()
                        proof = json.loads(raw)
                        proof["grant"]["signature"] = "0" * 128
                        db.execute("UPDATE consumed_grants SET proof_json=? WHERE nonce=?", (canonical(proof), nonce))
                    self.assertFalse(svc.handle_coordinator_pipe_request(query, fixture.medium)["ok"])
                    with svc.store.connect() as db:
                        db.execute("UPDATE consumed_grants SET proof_json=? WHERE nonce=?", (raw, nonce))
                        db.execute("UPDATE control_state SET generation=generation-1 WHERE id=1")
                    if pool == "partial":
                        self.assertFalse(svc._unconfirmed_write_locks())
                        with svc.store.connect() as db:
                            db.execute("BEGIN")
                            valid = start._can_start(svc, db)
                        self.assertTrue(valid)
                if closeout:
                    self._verify_terminal_closeout(svc, dep, task, queued_id, summary, acl)
        self.assertEqual(svc.task(task)["acceptance_state"], "accepted")
        if pool:
            from trisession.kimi_contract import to_kimi_2_2
            from trisession.snapshot import build_shared_snapshot, _public_ref

            view = to_kimi_2_2(build_shared_snapshot(svc, production=True, task_id=task, zcode_enrolled=zcode_worker))
            timeline = view["task"]["dispatchPool"]
            self.assertEqual(timeline["taskRef"], _public_ref("TASK", task))
            self.assertEqual(timeline["counts"]["green"], 2 if pool == "partial" else 1)
            self.assertTrue(timeline["terminal"])
            marker = next(item for item in timeline["cards"] if item["cardId"] == "test-card")
            signed = next(item for item in final["poolFinal"]["cards"] if item["cardId"] == "test-card")
            self.assertEqual(marker["commitSha"], signed["commit"])
            self.assertLessEqual(timeline["windowStartAt"], timeline["windowEndAt"])
        if exclusive_paths is not None and not closeout:
            from trisession.snapshot import build_shared_snapshot

            projected_snapshot = build_shared_snapshot(svc, production=True, zcode_enrolled=svc._zcode_registered())
            if zcode_worker:
                self.assertEqual({row["id"] for row in projected_snapshot["agents"]}, {"codex", "zcode"})
                self.assertEqual(len(projected_snapshot["bindingSessions"]), 7)
            projected = projected_snapshot["task"]
            self.assertEqual(projected["stage"]["label"], "已验收")
            self.assertEqual(projected["historyVerification"]["current"], "not_checked")
        if codex_pin:
            verify_codex_heartbeat()
        with svc.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM task_policy_uses WHERE task_id=?", (task,)).fetchone()[0],
                             0 if pool else 2 * len(executors))
            self.assertEqual(db.execute("SELECT sum(used) FROM final_acceptance_approvals").fetchone()[0],
                             2 if parallel_wave else 1)

    def _exercise_stop_closeout(self, svc, deployment, fixture, task, run, broker, acl, readback, *, mode, execution):
        from trisession.snapshot import _public_ref

        explicit = mode == "explicit"
        pool_failure = mode in ("pool", "pool_preclaim")
        req = fixture.draft["request_id"]
        queued = "start-" + "d" * 32
        if pool_failure:
            fixture.draft = {key: fixture.draft[key] for key in ("op", "title", "scope", "plan")}
        if mode == "heartbeat":
            import time
            from trisession import headless_coordinator

            clock = Mock(wraps=time)
            origin = time.monotonic()
            clock.monotonic.return_value = origin
            self.enterContext(patch.object(headless_coordinator, "time", clock))
            identity = {"cliSha256": "a" * 64, "cliVersion": "1.0", "trustMode": "pinned_sha256",
                        "cliIdentityDigest": "b" * 64}
            fixture.draft["executionModes"] = {"dsh": "cli"}
            svc._headless_require_cli_identity = True
            svc._headless_cli_identities = {"dsh": (origin, identity)}
            svc._headless_runner_live["dsh"] = origin
        fixture.draft["request_id"] = queued
        self.assertEqual(fixture._legacy_propose()["state"], "pending")
        self.assertEqual(fixture._seed_legacy_approval(fixture.card(queued))["state"], "queued")
        cancel = {"op": "cancel_managed_task", "task_ref": _public_ref("TASK", task), "reason": "fixture stop"}
        if explicit:
            blocked = svc.handle_coordinator_pipe_request(cancel, fixture.medium)
            self.assertEqual(blocked["code"], "cancel_stop_unconfirmed", blocked)
            self.assertEqual(blocked["state"], "cancel_requested")
            readback = {**readback, "outcome": "cancelled", "exitCode": 1,
                        "sessionSha256": "", "reasonCode": "cancelled"}
        if mode == "deadline":
            import time

            active = svc.attempt(execution, "dsh", 1)
            lease = json.loads(active["native_delivery_json"])
            lease["deadline"] = time.time() - 1
            svc.store.record("fixture.expired_lease", rows={
                "attempts": {**active, "native_delivery_json": canonical(lease)},
            }, task_id=task, role="dsh")
            start.advance(svc, deployment)
            self.assertEqual(svc.attempt(execution, "dsh", 1)["write_state"], "unknown")
            self.assertEqual(start.draft_status(svc, {"op": "task_draft_status", "request_id": queued}, 5)["state"], "queued")
        if mode == "split_hold":
            readback = {**readback, "outcome": "cli_failed", "exitCode": 7, "sessionSha256": "",
                        "reasonCode": "cli_exit"}
            with patch.object(svc, "_hold_manual_worktree", side_effect=OSError("fixture hold write")):
                lost_hold = broker("headless_finish", runId=run, result=readback)
            self.assertEqual(lost_hold["code"], "headless_storage_unavailable")
            saved = svc.attempt(execution, "dsh", 1)
            self.assertEqual(saved["state"], "claimed")
            self.assertEqual(json.loads(saved["native_delivery_json"])["result"], readback)
            changed = {**readback, "outputSha256": digest("another receipt")}
            self.assertEqual(broker("headless_finish", runId=run, result=changed)["code"], "headless_result_changed")
            self.assertEqual(svc.attempt(execution, "dsh", 1)["write_state"], "writing")
        if mode == "heartbeat":
            clock.monotonic.return_value = origin + 76.0
            self.assertIsNone(headless_coordinator.registered_cli_identity(svc, "dsh"))
            pong = broker("headless_status", runId=run, cliIdentity=identity)
            self.assertEqual(pong, {"ok": True, "active": True})
            self.assertEqual(headless_coordinator.registered_cli_identity(svc, "dsh"), identity)
            clock.monotonic.return_value = origin + 90.0
            original_finish = headless_coordinator._finish

            def slow_finish(*args):
                try:
                    return original_finish(*args)
                finally:
                    clock.monotonic.return_value = origin + 110.0

            with patch.object(headless_coordinator, "_finish", side_effect=slow_finish):
                reply = broker("headless_finish", runId=run, result=readback, cliIdentity=identity)
            self.assertEqual(reply["code"], "headless_no_project_changes")
            self.assertTrue(headless_coordinator.runner_online(svc, "dsh"))
            self.assertEqual(svc._headless_cli_identities["dsh"], (origin + 90.0, identity))
            current = {**identity, "cliVersion": "2.0"}
            svc._headless_cli_identities["dsh"] = (origin + 111.0, current)
            svc._headless_runner_live["dsh"] = origin + 111.0
            clock.monotonic.return_value = origin + 112.0
            self.assertEqual(broker("headless_finish", runId=run, result=readback, cliIdentity=identity)["state"], "blocked")
            self.assertEqual(svc._headless_cli_identities["dsh"], (origin + 111.0, current))
            self.assertEqual(svc._headless_runner_live["dsh"], origin + 111.0)
            svc._headless_cli_identities["dsh"] = (origin + 111.0, identity)
        elif mode == "restart_finish":
            active = svc.attempt(execution, "dsh", 1)
            lease = json.loads(active["native_delivery_json"])
            svc.store.record("fixture.finish_committed_before_restart", rows={
                "attempts": {**active, "native_delivery_json": canonical({
                    **lease, "state": "finished", "result": readback,
                })},
            }, task_id=task, role="dsh")
            svc.recover_manual_worktrees()
            after_restart = svc.attempt(execution, "dsh", 1)
            self.assertEqual(after_restart["state"], "needs_verification")
            self.assertEqual(json.loads(after_restart["native_delivery_json"])["diagnostic"],
                             {"reasonCode": "headless_coordinator_interrupted"})
            expected = {"ok": True, "state": "blocked", "code": "headless_coordinator_interrupted"}
            self.assertEqual(broker("headless_finish", runId=run, result=readback), expected)
            self.assertEqual(broker("headless_finish", runId=run, result=readback), expected)
            altered = {**readback, "outputSha256": digest("different finish")}
            self.assertEqual(broker("headless_finish", runId=run, result=altered)["code"], "headless_result_changed")
        elif readback is not None:
            reply = broker("headless_finish", runId=run, result=readback)
            self.assertEqual(reply["code"], "headless_interrupted_hold" if explicit else
                             "headless_result_overdue" if mode == "deadline" else
                             "headless_cli_exit_7" if mode == "split_hold" else "headless_no_project_changes")
        self.assertFalse(svc._attempt_receipt(execution, "dsh", 1, "handback", "accepted"))
        with patch.object(acl, "verify", side_effect=PermissionError("open writer")):
            start.advance(svc, deployment)
        self.assertEqual(svc.attempt(execution, "dsh", 1)["write_state"], "unknown")
        self.assertEqual(start.draft_status(svc, {"op": "task_draft_status", "request_id": queued}, 5)["state"], "queued")
        start.advance(svc, deployment)
        if pool_failure:
            self.assertEqual(start.draft_status(svc, {"op": "task_draft_status", "request_id": queued}, 5)["state"], "queued")
            start.advance(svc, deployment)
        first = start.draft_status(svc, {"op": "task_draft_status", "request_id": queued}, 5)
        self.assertEqual(first["state"], "committed", first)
        self.assertEqual(svc.task(task)["status"], "cancelled" if explicit else "pool_closed")
        self.assertEqual(svc.branch(task, "codex")["status"], "cancelled" if explicit else "stopped")
        self.assertEqual(svc.attempt(execution, "dsh", 1)["write_state"], "stopped")
        attempts = start.draft_status(svc, {"op": "task_draft_status", "request_id": req}, 5)
        self.assertEqual(attempts["taskCancelled"] if explicit else attempts["taskFailure"],
                         True if explicit else "all_cards_failed" if pool_failure else "all_workers_blocked")
        if explicit:
            self.assertEqual(svc.handle_coordinator_pipe_request(cancel, fixture.medium)["state"], "cancelled")
        start.advance(svc, deployment)
        self.assertEqual(start.draft_status(svc, {"op": "task_draft_status", "request_id": queued}, 5), first)

    def _exercise_partial_pool(self, svc, deployment, caller, proof, identity, acl, parent):
        from trisession.snapshot import build_shared_snapshot

        def broker(role, op, run, **fields):
            return svc.handle_coordinator_pipe_request(
                {"op": op, "role": role, "runnerProof": proof, "runId": run, **fields}, caller,
            )

        def take(role, serial, card):
            result = broker(role, "headless_take", digest(serial), cliIdentity=identity)
            self.assertTrue(result.get("ok"), result)
            if card is None:
                self.assertIsNone(result["run"])
                return
            self.assertEqual(result["run"]["poolCardId"], card)
            self.assertEqual(result["run"]["maxReworkTurns"], 1)
            return result["run"]

        def finish(role, run, edit=None):
            if edit:
                (Path(run["workspace"]) / edit).write_text("isolated worker edit", encoding="utf-8")
            result = broker(role, "headless_finish", run["id"], result={
                "outcome": "completed", "exitCode": 0, "outputSha256": digest("output"),
                "sessionSha256": digest("session"), "cliIdentity": identity,
            })
            return result

        quick = take("dsh", "infra-preface", "retry-card")
        outcome = broker("dsh", "headless_finish", quick["id"], result={
            "outcome": "cli_failed", "reasonCode": "cli_exit", "exitCode": 3, "runtimeMs": 1200,
            "outputSha256": digest("output"), "sessionSha256": "", "cliIdentity": identity,
        })
        self.assertEqual(outcome.get("reasonCode") or outcome.get("code"), "headless_cli_exit_3", outcome)
        start.advance(svc, deployment)
        with svc.store.connect() as db:
            recording = db.execute("SELECT infra_retry,verified_no_changes FROM dispatch_pool_runs WHERE run_key=?",
                                   (quick["id"],)).fetchone()
        self.assertEqual(tuple(recording), (1, 1))
        with patch("trisession.dispatch_pool._RETRY_COOLDOWN_SECONDS", (0, 0, 0)):
            first = take("dsh", "round1", "retry-card")
        slow = take("opencode", "slow1", "failed-card")
        take("codex", "before-rescue", None)
        outcome = finish("dsh", first)
        self.assertEqual(outcome.get("reasonCode") or outcome.get("code"), "headless_no_project_changes", outcome)
        with patch.object(acl, "verify", side_effect=PermissionError("open writer")):
            start.advance(svc, deployment)
        take("dsh", "blocked-by-open-write", None)
        start.advance(svc, deployment)
        self.assertEqual(svc.attempt(first["taskId"], "dsh", 1)["write_state"], "stopped")
        second = take("dsh", "round2", "retry-card")
        self.assertEqual(second["reworkFeedback"], "headless_no_project_changes")
        self.assertNotEqual(first["workspace"], second["workspace"])
        finish("dsh", second, "out-of-scope.py")
        start.advance(svc, deployment)
        third = take("dsh", "round3", "retry-card")
        self.assertNotIn(third["workspace"], {first["workspace"], second["workspace"]})
        finish("dsh", third)
        start.advance(svc, deployment)
        fast = take("dsh", "fast1", "test-card")
        self.assertEqual(finish("dsh", fast, "artifact.txt")["state"], "accepted")
        start.advance(svc, deployment)
        take("codex", "still-too-early", None)
        finish("opencode", slow)
        start.advance(svc, deployment)
        rescue = take("codex", "rescue1", "retry-card")
        self.assertEqual(finish("codex", rescue, "rescue.txt")["state"], "accepted")
        start.advance(svc, deployment)
        failed = take("codex", "rescue2", "failed-card")
        outcome = finish("codex", failed, "artifact.txt")
        self.assertEqual(outcome.get("code"), "exclusive_path_violation", outcome)
        start.advance(svc, deployment)
        take("codex", "no-more-rescues", None)
        snapshot = build_shared_snapshot(svc, production=True, task_id=parent)
        pool = snapshot["task"]["dispatchPool"]
        self.assertTrue(pool["terminal"])
        self.assertEqual((pool["counts"]["green"], pool["counts"]["red"]), (2, 1))
        self.assertEqual([run["status"] for run in pool["cards"][0]["runs"]],
                         ["rework_failed", "rework_failed", "rework_failed", "failed_exhausted", "rescued_passed"])
        self.assertEqual(pool["cards"][1]["reasonCode"], "headless_write_scope_mismatch")

        from trisession import dispatch_pool, pool_runtime
        from trisession.core import DomainError

        with svc.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            approved = start.approved_card(db, parent)["draft"]
            signed_material = dispatch_pool.final_material(db, parent, approved)
            db.execute("UPDATE dispatch_pool_runs SET verified_no_changes=NULL WHERE run_key=?", (quick["id"],))
            with self.assertRaisesRegex(ValueError, "pool_run_history_changed"):
                dispatch_pool.final_material(db, parent, approved)
            db.rollback()
        drift = Path(quick["workspace"]) / "out-of-scope.py"
        drift.write_text("drift in released checkout", encoding="utf-8")
        try:
            with svc.store.connect() as db:
                db.execute("BEGIN")
                self.assertEqual(dispatch_pool.final_material(db, parent, approved), signed_material)
                with self.assertRaises(DomainError) as failure:
                    pool_runtime.verify_final_worktrees(svc, db, parent, approved)
                self.assertEqual(failure.exception.code, "pool_infra_worktree_changed")
        finally:
            drift.unlink()

    def _verify_terminal_closeout(self, svc, dep, task, queued_id, summary_root, acl):
        from trisession.core import Store
        from trisession.worktree_acl import WindowsWorktreeAcl

        summary, = summary_root.glob(f"{task}-*.json")
        artifact = Path(svc.attempt(task, "dsh", 1)["target_workspace"]) / "artifact.txt"
        watcher = WindowsWorktreeAcl("S-1-5-18", "S-1-5-21-1-2-3-1001")

        def check(path, *, writable, expected_root, require_no_write_handles=False):
            if require_no_write_handles:
                self.assertFalse(writable)
                watcher._check_no_writers(path, expected_root=expected_root)

        def readback():
            with svc.store.connect() as db:
                return tuple(db.execute(
                    "SELECT state,task_id FROM shared_task_drafts WHERE request_id=?", (queued_id,)
                ).fetchone())

        # Recreate the two pre-fix write states on an actually signed ledger.
        with svc.store.connect() as db:
            db.execute("UPDATE attempts SET write_state='writing' WHERE task_id=?", (task,))
        before = {role: svc.attempt(task, role, 1) for role in ("codex", "dsh")}
        self.assertEqual([attempt["write_state"] for attempt in before.values()], ["writing", "writing"])
        acl.verify.side_effect = check
        with svc.store.connect() as db:
            nonce, original_proof = db.execute(
                "SELECT nonce,proof_json FROM consumed_grants WHERE action='accept_task'"
            ).fetchone()
            proof = json.loads(original_proof)
            proof["grant"]["signature"] = "0" * 128
            db.execute("UPDATE consumed_grants SET proof_json=? WHERE nonce=?", (canonical(proof), nonce))
        start.advance(svc, dep)
        self.assertEqual(readback(), ("queued", None))
        self.assertEqual(svc.attempt(task, "codex", 1)["write_state"], "writing")
        self.assertEqual(svc.attempt(task, "dsh", 1)["write_state"], "writing")
        with svc.store.connect() as db:
            db.execute("UPDATE consumed_grants SET proof_json=? WHERE nonce=?", (original_proof, nonce))
        with artifact.open("r+b"):
            with summary.open("r+b"):
                start.advance(svc, dep)
                self.assertEqual(readback(), ("queued", None))
                self.assertEqual(svc.attempt(task, "codex", 1)["write_state"], "writing")
                self.assertEqual(svc.attempt(task, "dsh", 1)["write_state"], "writing")
            start.advance(svc, dep)
            self.assertEqual(readback(), ("queued", None))
            self.assertEqual(svc.attempt(task, "codex", 1)["write_state"], "closed")
            self.assertEqual(svc.attempt(task, "dsh", 1)["write_state"], "writing")

        # Reopen the persisted store with a new lock owner. Keep the
        # isolated coordinator's substituted platform and host identities.
        restarted = copy(svc)
        restarted.store = Store(svc.root, source="real", create=False)
        start.advance(restarted, dep)
        state, original_promotion = readback()
        self.assertEqual(state, "committed")
        self.assertTrue(original_promotion)
        # Calling the normal promotion path again cannot make a second task.
        start._promote(restarted, dep, restarted._current_desktop_session())
        self.assertEqual(readback(), ("committed", original_promotion))
        self.assertEqual(len(svc.store.rows("tasks")), 2)
        with svc.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM shared_task_queue").fetchone()[0], 0)
            kinds = db.execute(
                "SELECT role,type FROM events WHERE task_id=? AND type IN ('attempt.write_access_closed','task.accepted')",
                (task,),
            ).fetchall()
            self.assertEqual(sorted(tuple(event) for event in kinds if event[1] == "attempt.write_access_closed"),
                             [("codex", "attempt.write_access_closed"), ("dsh", "attempt.write_access_closed")])
            self.assertEqual(sum(event[1] == "task.accepted" for event in kinds), 1)
        for role in before:
            attempt = svc.attempt(task, role, 1)
            self.assertEqual(attempt["write_state"], "closed")
            for key in ("state", "stop_state", "children_stop_state", "receipt_id"):
                self.assertEqual(attempt[key], before[role][key])

    def test_production_publish_prepared_shared_with_two_headless_clis_and_native_opencode(self):
        import shutil
        import ssl
        import subprocess
        import tempfile
        from scripts import six_host_shared_pilot as pilot
        from trisession.admin_auth import AdminTokenContext

        openssl = Path(r"C:\Program Files\Git\usr\bin\openssl.exe")
        if not openssl.is_file():
            openssl = Path(shutil.which("openssl") or "")
        if not openssl.is_file():
            self.skipTest("OpenSSL required to verify TLS certificate fingerprint")

        with tempfile.TemporaryDirectory(prefix="prod-pub-") as tmp:
            prog_data = Path(tmp)
            tag = "a1b2c3d4"
            root = prog_data / f"TeamUpR9SixProd-{tag}"
            prep = prog_data / f"TeamUpR9SixProdPrep-{tag}"
            for sub in (
                root / "private" / "mcp",
                root / "public" / "mcp",
                root / "public" / "dsh-runtime",
                root / "public" / "plugins" / "kimiwork",
                root / "public" / "plugins" / "kimicode",
                root / "public" / "plugins" / "antigravity" / "teamupagr9pilot",
                root / "public" / "client" / "runtime",
                root / "signer-config",
                prep / "tls",
            ):
                sub.mkdir(parents=True, exist_ok=True)

            subprocess.run(
                [
                    str(openssl),
                    "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-nodes", "-keyout", str(prep / "tls" / "dsh-bridge.key"),
                    "-out", str(prep / "tls" / "dsh-bridge.crt"),
                    "-days", "1", "-subj", "/CN=127.0.0.1",
                ],
                check=True,
                capture_output=True,
            )
            cert_bytes = (prep / "tls" / "dsh-bridge.crt").read_bytes()
            cert_pin = hashlib.sha256(
                ssl.PEM_cert_to_DER_cert(cert_bytes.decode("ascii"))
            ).hexdigest()
            (root / "private" / "dsh-bridge.crt").write_bytes(cert_bytes)
            (root / "public" / "dsh-runtime" / "dsh-bridge.crt").write_bytes(cert_bytes)

            targets = {
                "codex": {
                    "sessionId": "prod-codex-sess",
                    "host": "codex-desktop",
                    "workspace": str(pilot._CODEX_WORKSPACE),
                    "account": "prod-acct",
                    "hostVersion": "0.171.0-alpha.13.2",
                },
                "dsh": {
                    "sessionId": "prod-dsh-sess",
                    "host": "dsh-desktop",
                    "workspace": str(root),
                    "account": "prod-acct",
                    "hostVersion": "0.2.2-rc.5",
                },
                "opencode": {
                    "sessionId": "prod-opencode-sess",
                    "host": "opencode-desktop",
                    "workspace": str(root),
                    "account": "prod-acct",
                    "hostVersion": "2.4.2",
                    "projectId": "proj-prod",
                    "nativeDb": str(root / "native.db"),
                },
                "kimiwork": {
                    "sessionId": "prod-kw-sess",
                    "host": "kimi-work-desktop",
                    "workspace": str(root),
                    "account": "prod-acct",
                    "hostVersion": pilot._VERSIONS["kimiwork"],
                },
                "kimicode": {
                    "sessionId": "prod-kc-sess",
                    "host": "kimi-code-desktop",
                    "workspace": str(root),
                    "account": "prod-acct",
                    "hostVersion": pilot._VERSIONS["kimicode"],
                },
                "antigravity": {
                    "sessionId": "prod-ag-sess",
                    "host": "antigravity-desktop",
                    "workspace": str(root),
                    "account": "prod-acct",
                    "hostVersion": pilot._VERSIONS["antigravity"],
                },
            }
            targets_file = prep / "preflight-targets.json"
            targets_file.write_text(json.dumps(targets), encoding="utf-8")
            targets_sha = pilot.shared_targets_digest(targets)
            sha = lambda role: hashlib.sha256(targets[role]["sessionId"].encode("utf-8")).hexdigest()

            desktop_sid = "S-1-5-21-1000-1000-1000-1001"
            service_sid = "S-1-5-21-1000-1000-1000-1002"
            signer_sid = "S-1-5-21-1000-1000-1000-1003"
            caller = AdminTokenContext(
                desktop_sid,
                True,
                True,
                "High",
                "windows_process_token",
                session_id=1,
                identity_complete=True,
                admin_group_present=True,
                admin_group_enabled=True,
                admin_group_deny_only=False,
                ui_access=False,
            )

            headless_cli = {
                "antigravity": {
                    "path": r"C:\Users\Administrator\AppData\Local\agy\bin\agy.exe",
                    "sha256": "1" * 64,
                    "version": "2.35.2.0",
                },
                "kimicode": {
                    "path": r"C:\Users\Administrator\.kimi-code\bin\kimi.exe",
                    "sha256": "2" * 64,
                    "version": "1.5.1",
                },
            }
            req = {
                "targets_file": str(targets_file),
                "targets_sha256": targets_sha,
                "service_sid": service_sid,
                "signer_sid": signer_sid,
                "desktop_sid": desktop_sid,
                "desktop_session": 1,
                "codex_public_key": "a" * 128,
                "manual_public_keys": {"kimiwork": "1" * 128, "kimicode": "2" * 128, "antigravity": "3" * 128},
                "pilot_base": "b" * 40,
                "dsh_port": 32123,
                "dsh_cert_sha256": cert_pin,
                "headless_cli": headless_cli,
            }

            def _write_phase(path: Path, data: bytes, _primary: str, additional_read_sids=()):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)

            enrolled_profile = prog_data / "enrolled-desktop-fixture"
            with patch.object(pilot, "_PROGRAM_DATA", prog_data), \
                 patch.object(pilot, "_CODEX_SESSION_SHA", sha("codex")), \
                 patch.object(pilot, "_DSH_SESSION_SHA", sha("dsh")), \
                 patch.object(pilot, "_read_initial_phase_input", side_effect=lambda p: Path(p).read_bytes()), \
                 patch.object(pilot, "_write_protected_phase_temp", side_effect=_write_phase), \
                 patch("trisession.admin_auth.get_current_windows_token_identity", return_value=caller), \
                 patch("trisession.admin_auth.verify_protected_path", return_value=True), \
                 patch("trisession.admin_auth._path_access_is_protected", return_value=True), \
                 patch("trisession.antigravity_bridge.enrolled_desktop_profile", return_value=enrolled_profile) as lookup:
                res = pilot.publish_prepared_shared(req, root=root)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["deploymentId"], f"DEP-SIX-PROD-{tag}")
                lookup.assert_called_once_with(desktop_sid)
                published_plugin = root / "public/plugins/antigravity/teamupagr9pilot"
                installed_launcher = enrolled_profile / ".gemini/config/plugins/teamupagr9pilot/hook_launcher.cmd"
                hook = json.loads((published_plugin / "hooks.json").read_bytes())["teamup-protected-pilot"]
                self.assertEqual(hook["PreToolUse"][0]["hooks"][0]["command"], f'"{installed_launcher}" pre')
                self.assertTrue((published_plugin / "hook_launcher.cmd").is_file())
                self.assertFalse(enrolled_profile.exists())

                enrolled = json.loads((root / "private" / "deployment.shared.input.json").read_text(encoding="utf-8"))
                self.assertEqual(enrolled["trusted_issuers"]["shared-setup"]["allowed_roles"], ["codex", "antigravity"])
                self.assertEqual(enrolled["trusted_issuers"]["codex-independent"]["allowed_roles"], ["codex"])

                pub_runner = json.loads((root / "public" / "headless-runner.json").read_text(encoding="utf-8"))
                priv_runner = json.loads((root / "private" / "headless-runner.json").read_text(encoding="utf-8"))
                self.assertEqual(set(pub_runner["cli"]), {"antigravity", "kimicode"})
                self.assertEqual(
                    hashlib.sha256(pub_runner["credential"].encode("ascii")).hexdigest(),
                    priv_runner["credentialSha256"],
                )

                opencode_cfg = json.loads((root / "public" / "opencode-config.json").read_text(encoding="utf-8"))
                self.assertTrue(opencode_cfg["plugins"][0]["options"]["sessionRebind"])

                dsh_cfg = json.loads((root / "public" / "dsh-shared-config.json").read_text(encoding="utf-8"))
                self.assertTrue(dsh_cfg["bridge"]["tls_required"])
                self.assertTrue(dsh_cfg["bridge"]["allow_real_delivery"])
                self.assertTrue(dsh_cfg["bridge"]["session_rebind"])

                bad_with_kw = {
                    **req,
                    "headless_cli": {
                        **headless_cli,
                        "kimiwork": {
                            "path": r"C:\Users\Administrator\AppData\Local\Programs\kimi\kimi.exe",
                            "sha256": "3" * 64,
                            "version": "2.4.2",
                        },
                    },
                }
                with self.assertRaisesRegex(ValueError, "invalid pinned desktop CLI definitions"):
                    pilot.publish_prepared_shared(bad_with_kw, root=root)

                bad_missing_kc = {**req, "headless_cli": {"antigravity": headless_cli["antigravity"]}}
                with self.assertRaisesRegex(ValueError, "invalid pinned desktop CLI definitions"):
                    pilot.publish_prepared_shared(bad_missing_kc, root=root)

                from scripts import headless_desktop
                from trisession import headless_coordinator

                exe = prog_data.resolve() / "Zcode" / "ZCode.exe"
                entry = exe.parent / "resources" / "glm" / "zcode.cjs"
                entry.parent.mkdir(parents=True)
                exe.write_bytes(b"Z-Code executable fixture")
                entry.write_bytes(b"Z-Code entrypoint fixture")
                provider = exe.parent / "resources" / "config" / "provider" / "zcode-builtin.json"
                provider.parent.mkdir(parents=True)
                provider.write_text("{}", encoding="utf-8")
                zcode_pin = {"path": str(exe), "sha256": hashlib.sha256(exe.read_bytes()).hexdigest(),
                             "entrySha256": hashlib.sha256(entry.read_bytes()).hexdigest(),
                             "providerSha256": hashlib.sha256(provider.read_bytes()).hexdigest(), "version": "0.18.0"}
                with patch.object(headless_desktop, "_zcode_expected_exe", return_value=exe):
                    worker_request = {**req, "headless_cli": {**headless_cli, "zcode": zcode_pin}}
                    self.assertTrue(pilot.publish_prepared_shared(worker_request, root=root)["ok"])
                    _, roles, pin = headless_coordinator.read_registration(enrolled, root / "private")
                    self.assertEqual(set(roles), {"antigravity", "kimicode", "zcode"})
                    self.assertEqual(pin, zcode_pin)
                    endpoint_path = root / "private/mcp/zcode.json"
                    self.assertEqual(json.loads(endpoint_path.read_text(encoding="utf-8")),
                                     headless_coordinator.zcode_endpoint(enrolled, zcode_pin))
                    self.assertFalse((root / "public/mcp/zcode.json").exists())
                    entry.write_bytes(b"tampered entrypoint")
                    with self.assertRaisesRegex(ValueError, "invalid pinned desktop CLI definitions"):
                        pilot.publish_prepared_shared(worker_request, root=root)

                program_files = (prog_data / "Program Files").resolve()
                official = program_files / "WindowsApps/OpenAI.Codex_1.2.3_x64__fixture/app/resources/codex.exe"
                official.parent.mkdir(parents=True)
                official.write_bytes(b"test executable identity only")
                codex_cli = {"path": str(official), "sha256": hashlib.sha256(official.read_bytes()).hexdigest(),
                             "version": "1.2.3"}
                with patch.dict("os.environ", {"ProgramFiles": str(program_files)}):
                    worker_request = {**req, "headless_cli": {**headless_cli, "codex": codex_cli}}
                    self.assertTrue(pilot.publish_prepared_shared(worker_request, root=root)["ok"])
                    endpoint = json.loads((root / "private/mcp/codex.json").read_text(encoding="utf-8"))
                    self.assertEqual(endpoint["sessionId"], targets["codex"]["sessionId"])
                    self.assertEqual(Path(endpoint["proofDb"]).name, "proof-codex.sqlite3")
                    self.assertFalse((root / "public/mcp/codex.json").exists())
                    with patch("trisession.admin_auth.directory_physical_identity",
                               return_value={"ok": True, "hasReparseAncestor": True}):
                        with self.assertRaisesRegex(ValueError, "invalid pinned desktop CLI definitions"):
                            pilot.publish_prepared_shared(worker_request, root=root)
                    official.write_bytes(b"changed after preflight")
                    with self.assertRaisesRegex(ValueError, "invalid pinned desktop CLI definitions"):
                        pilot.publish_prepared_shared(worker_request, root=root)
