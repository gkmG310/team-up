"""Synthetic durable step tests; no real host calls or Windows tokens."""
import sqlite3
import json
import tempfile
from pathlib import Path
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
from contextlib import closing

from trisession import shared_pilot_steps as steps
from trisession.core import DomainError, Service
from trisession.admin_auth import AdminTokenContext


class SharedPilotStepTests(unittest.TestCase):
    def test_opencode_preregistration_requires_empty_store_and_unverified_target(self):
        from trisession.approval import register_connection
        from trisession.core import DomainError
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger, proof = root / 'ledger.sqlite', root / 'proof.sqlite'
            proof.touch()
            with closing(sqlite3.connect(ledger)) as db:
                db.execute('CREATE TABLE bindings(role TEXT, revoked_at TEXT, verified TEXT, generation TEXT, transport TEXT)')
                db.execute("INSERT INTO bindings VALUES('opencode','','0','1','mcp-claim')")
                db.commit()
            binding = {'harness': 'opencode', 'host': 'opencode-desktop', 'session_id': 'target',
                       'account': 'fixture', 'workspace': 'fixture', 'generation': '1', 'verified': '0'}
            endpoint = {'endpointId': 'opencode', 'hostType': 'opencode', 'sessionKey': 'opencode',
                        'host': binding['host'], 'sessionId': 'target', 'account': 'fixture',
                        'workspace': 'fixture', 'allowedClientSids': ['S-1-5-21-1']}
            service = Mock(source='real', _shared_ledger_test=True)
            service.binding.return_value = binding
            service._opencode_matches.return_value = True
            service.store.db_path = ledger
            service.store.rows.return_value = []
            service.store.connect.side_effect = lambda: closing(sqlite3.connect(ledger, uri=True))
            server = SimpleNamespace(service=service, endpoint=endpoint, endpoint_id='opencode',
                                     expected_conv_digest='a'*64, proof_db=proof)
            def reject_commit(_conn):
                raise RuntimeError('injected before commit')
            with self.assertRaisesRegex(RuntimeError, 'injected'):
                register_connection(server, connection_id='OC-'+'1'*24, credential_sha='b'*64,
                                    _shared_preflight=True, _after_insert=reject_commit)
            with closing(sqlite3.connect(proof)) as db:
                table = db.execute("SELECT 1 FROM sqlite_master WHERE name='trusted_connections'").fetchone()
                if table:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM trusted_connections').fetchone()[0], 0)
            result = register_connection(server, connection_id='OC-'+'1'*24, credential_sha='b'*64,
                                         _shared_preflight=True)
            self.assertEqual(result['bindingGeneration'], '1')
            with closing(sqlite3.connect(proof)) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM proofs').fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM trusted_connections').fetchone()[0], 1)
            with self.assertRaises(DomainError):
                register_connection(server, connection_id='OC-'+'2'*24, credential_sha='c'*64,
                                    _shared_preflight=True)
            binding['session_id'] = 'other'
            with self.assertRaises(DomainError):
                register_connection(server, connection_id='OC-'+'3'*24, credential_sha='d'*64,
                                    _shared_preflight=True)

    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        steps.ensure_tables(self.db)
        self.db.commit()

    def begin(self, step='s1', action='dispatch', args=None):
        return steps.begin(self.db, step_id=step, task_id='T-test', action=action,
                           args={'roles': ['dsh']} if args is None else args)

    def test_unknown_replay_and_overlapping_dispatch_are_not_resent(self):
        self.db.execute('BEGIN IMMEDIATE')
        first = self.begin()
        self.db.commit()
        self.db.execute('BEGIN IMMEDIATE')
        self.assertEqual(self.begin()['state'], 'unknown')
        self.assertFalse(self.begin()['new'])
        with self.assertRaisesRegex(ValueError, 'step_args_changed'):
            self.begin(args={'roles': ['opencode']})
        with self.assertRaisesRegex(PermissionError, 'dispatch_already_reserved'):
            self.begin(step='s2')
        steps.finish(self.db, step_id='s1', fingerprint=first['argsSha256'],
                     state='committed', result={'ok': True})
        self.db.commit()
        self.db.execute('BEGIN IMMEDIATE')
        self.assertEqual(self.begin()['state'], 'committed')
        with self.assertRaises(PermissionError):
            self.begin(step='s3')
        self.db.rollback()

    def test_failed_preparation_rolls_back_role_reservation(self):
        self.db.execute('BEGIN IMMEDIATE')
        self.begin()
        self.db.rollback()
        self.db.execute('BEGIN IMMEDIATE')
        self.assertTrue(self.begin(step='s2')['new'])
        self.db.rollback()

    def test_untrusted_or_modified_schema_is_rejected(self):
        self.db.execute('CREATE TRIGGER injected AFTER INSERT ON shared_pilot_steps BEGIN SELECT 1; END')
        with self.assertRaises(PermissionError):
            steps.ensure_tables(self.db)

    def test_high_only_dispatch_unknown_never_reinvokes(self):
        with tempfile.TemporaryDirectory() as directory:
            svc = Service(Path(directory))
            svc._shared_ledger_test = True
            desk = 'S-1-5-21-1000-1000-1000-1001'
            svc._approval_sid = svc._medium_dsh_sid = desk
            svc._approval_desktop_mode = 'same_desktop_high'
            svc._medium_dsh_session = 1
            svc._approval_queue = Mock()
            secret = 'secret-for-synthetic-step'
            import hashlib
            dep = {'trusted_issuers': {'shared-setup': {'key_material': secret,
                    'fingerprint_sha256': hashlib.sha256(secret.encode()).hexdigest(), 'allowed_roles': ['codex']}},
                   'ledger_instance_id': 'synthetic', 'deployment_id': 'synthetic',
                   'attempt_worktree': {'pilot_base': 'a' * 40}}
            svc._load_deployment = Mock(return_value=(dep, ''))
            svc._approval_deployment_matches = Mock(return_value=True)
            real_rows = svc.store.rows
            svc.store.rows = lambda table, **kw: ([{'task_id': 'T-test', 'source': 'real'}]
                                                   if table == 'tasks' else real_rows(table, **kw))
            svc.plan = Mock(return_value=[])
            svc._require_six_host_plan = Mock()
            svc._read_live_control_state = Mock(return_value=('codex', 1))
            svc._controller_binding_problem = Mock(return_value=('', ''))
            svc.binding = Mock(return_value={'generation': 1, 'verified': '1',
                                             'verified_at': datetime.now(timezone.utc).isoformat()})
            svc._shared_codex_summary_root = Mock(return_value=Path(directory))
            def dispatch(**_kwargs):
                svc._verify_controller_operation_grant(None, 'codex', 1, '派发', task_id='T-test')
                return {'ok': True, 'delivery': 'unknown'}
            svc.dispatch = Mock(side_effect=dispatch)
            medium = AdminTokenContext(desk, False, False, 'Medium', 'windows_named_pipe_client_token',
                                       session_id=1, identity_complete=True, admin_group_present=True,
                                       admin_group_enabled=False, admin_group_deny_only=True, ui_access=False)
            high = AdminTokenContext(desk, True, True, 'High', 'windows_named_pipe_client_token',
                                     session_id=1, identity_complete=True, admin_group_present=True,
                                     admin_group_enabled=True, admin_group_deny_only=False, ui_access=False)
            req = {'op': 'shared_pilot_step', 'step_id': 'one', 'task_id': 'T-test',
                   'action': 'dispatch', 'payload': {'roles': ['codex']}}
            self.assertEqual(svc.handle_coordinator_pipe_request(req, medium)['code'], 'approval_high_token_required')
            external = {**req, 'payload': {'roles': ['dsh']}}
            self.assertEqual(svc.handle_coordinator_pipe_request(external, high)['code'], 'worktree_dispatch_not_ready')
            self.assertEqual(svc.dispatch.call_count, 0)
            self.assertEqual(svc.handle_coordinator_pipe_request(req, high)['state'], 'unknown')
            self.assertEqual(svc.handle_coordinator_pipe_request(req, high)['state'], 'unknown')
            changed = {**req, 'payload': {'roles': ['codex', 'codex']}}
            self.assertEqual(svc.handle_coordinator_pipe_request(changed, high)['code'], 'step_args_changed')
            self.assertEqual(svc.handle_coordinator_pipe_request({**req, 'step_id': 'two'}, high)['code'],
                             'dispatch_already_reserved')
            self.assertEqual(svc.dispatch.call_count, 1)
            self.assertIsNone(svc._active_operation_grant)
            isolated = {**req, 'step_id': 'dsh', 'payload': {'roles': ['dsh'],
                        'isolated_retry': {'expected_attempt': 0, 'base': 'a' * 40}}}
            svc._worktree_policy = Mock(return_value=({'staging_repo': directory}, None))
            saved_binding = svc.binding.return_value
            svc.binding.return_value = {**saved_binding, 'verified': '0'}
            self.assertEqual(svc.handle_coordinator_pipe_request(isolated, high)['code'], 'mcp_binding_unverified')
            with svc.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM shared_pilot_steps WHERE step_id='dsh'").fetchone()[0], 0)
            svc.binding.return_value = saved_binding
            with patch('trisession.attempt_worktree._git', return_value=b'b' * 40):
                self.assertEqual(svc.handle_coordinator_pipe_request(isolated, high)['code'], 'worktree_base_mismatch')
            with patch('trisession.attempt_worktree._git', return_value=b'a' * 40):
                self.assertEqual(svc.handle_coordinator_pipe_request(isolated, high)['state'], 'unknown')
                self.assertEqual(svc.handle_coordinator_pipe_request(isolated, high)['state'], 'unknown')
            with patch('trisession.attempt_worktree._git', return_value=b'b' * 40):
                self.assertEqual(svc.handle_coordinator_pipe_request(isolated, high)['state'], 'unknown')
            self.assertEqual(svc.dispatch.call_count, 2)
            def manual_dispatch(**_kwargs):
                svc._verify_controller_operation_grant(None, 'codex', 1, '派发', task_id='T-test')
                return {'ok': True, 'outcomes': [{'role': 'kimiwork', 'attempt': 1, 'code': 'manual_awaiting_claim'}]}
            svc.dispatch.side_effect = manual_dispatch
            manual = {**req, 'step_id': 'kw', 'payload': {'roles': ['kimiwork'], 'isolated_retry':
                      {'expected_attempt': 0, 'base': 'a' * 40, 'manual_wake': True}}}
            with patch('trisession.attempt_worktree._git', return_value=b'a' * 40):
                observed = svc.handle_coordinator_pipe_request(manual, high)
            self.assertEqual(observed['result']['phase'], 'manual_awaiting_claim')
            self.assertFalse(observed['result']['wakeConfirmed'])
            self.assertFalse(observed['result']['claimConfirmed'])
            svc._shared_ledger_test = False
            self.assertEqual(svc.handle_coordinator_pipe_request(req, high)['code'], 'approval_endpoint_disabled')

    def test_codex_dispatch_freezes_summary_root_without_opening_desktop_workspace(self):
        from scripts.six_host_shared_pilot import make_test_plan
        from trisession.core import DomainError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            svc = Service(root)
            summary = root / 'codex-summary'
            summary.mkdir()
            desktop = root / 'desktop-original'
            svc.bind(role='codex', harness='codex', host='codex-desktop', session_id='codex-original',
                     account='desktop', workspace=str(desktop), transport='self')
            task = svc.create_task(title='Shared test', plan=make_test_plan())['task']['task_id']
            svc.confirm_plan(task_id=task, expected_version=1)
            svc._shared_ledger_test = True
            require_identity = svc._require_workspace_physical_identity

            def identity(workspace):
                if workspace == str(desktop):
                    raise DomainError('workspace_physical_identity_unverified', 'Service cannot open desktop workspace')
                return require_identity(workspace)

            svc._require_workspace_physical_identity = Mock(side_effect=identity)
            svc._shared_pilot_step_context = {'action': 'dispatch', 'task_id': task,
                                              'role': 'codex', 'summary_root': str(summary)}
            result = svc.dispatch(task_id=task, roles=['codex'], actor='codex')
            self.assertTrue(result['ok'], result)
            attempt = svc.attempt(task, 'codex', 1)
            self.assertEqual(attempt['target_workspace'], str(summary))
            self.assertEqual(svc.binding('codex')['workspace'], str(desktop))
            self.assertNotIn(str(desktop), [call.args[0] for call in svc._require_workspace_physical_identity.call_args_list])
            svc._assert_frozen_workspace_identity(attempt, str(summary))

    def test_coordinator_summary_respects_frozen_workspace_with_dsh_exclusive_path(self):
        import hashlib
        from scripts.six_host_shared_pilot import make_test_plan
        from trisession.adapters import build_registry
        from trisession.core import DomainError

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            svc = Service(root, build_registry(root, mode='synthetic'))
            desktop, worker, summary = root / 'desktop', root / 'worker', root / 'codex-summary'
            for workspace in (desktop, worker, summary):
                workspace.mkdir()
            for role, workspace, transport in [('codex', desktop, 'self'), ('dsh', worker, 'synthetic')]:
                host, session = f'{role}-synthetic', f'{role}-original'
                evidence = {'method': 'fixture', 'checked_at': datetime.now(timezone.utc).isoformat(),
                            'host_version': 'fixture', 'host': host, 'session_id': session, 'verified': True}
                svc.bind(role=role, harness=role, host=host, session_id=session, account='fixture',
                         workspace=str(workspace), transport=transport, host_version='fixture',
                         evidence=evidence, verified=True)
            plan = [entry for entry in make_test_plan() if entry['participant'] in ('codex', 'dsh')]
            plan[1]['exclusive_paths'] = ['marker.txt']
            task = svc.create_task(title='Aggregate DSH receipt', plan=plan)['task']['task_id']
            svc.confirm_plan(task_id=task, expected_version=1)
            dispatched = svc.dispatch(task_id=task, roles=['dsh'])
            self.assertTrue(dispatched['ok'], dispatched)
            artifact = worker / 'marker.txt'
            artifact.write_bytes(b'DSH marker')
            sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
            handback = dict(task_id=task, attempt_no=1, handback_state='final', run_no=1, summary='fixture',
                            assertions=[{'name': 'marker', 'passed': True}],
                            evidence=[{'path': str(artifact), 'sha256': sha}],
                            artifacts=[{'name': 'marker', 'path': str(artifact), 'sha256': sha}])
            receipt = svc.handback(role='dsh', authorized_roots=[str(worker)], **handback)['receipt']
            svc.review(task_id=task, role='dsh', attempt_no=1, decision='accept',
                       handback_id=receipt['receipt_id'])
            svc._production_mode = svc._shared_ledger_test = True
            svc._shared_pilot_step_context = {'action': 'dispatch', 'task_id': task,
                                              'role': 'codex', 'summary_root': str(summary)}
            self.assertTrue(svc.dispatch(task_id=task, roles=['codex'])['ok'])
            with svc.store.connect() as db:
                db.execute("UPDATE attempts SET worktree_json=? WHERE task_id=? AND role='dsh'",
                           (json.dumps({'commit': 'a' * 40}), task))
            svc._shared_pilot_step_context = {'action': 'codex_handback', 'task_id': task}
            # An unrelated worker artifact cannot be submitted as the coordinator summary.
            with self.assertRaises(DomainError) as rejected:
                svc.handback(role='codex', actor='coordinator', authorized_roots=[str(summary)], **handback)
            self.assertEqual(rejected.exception.code, 'exclusive_path_violation')
            with patch('trisession.admin_auth.verify_protected_path', return_value=True), \
                    patch.object(svc, '_assert_pinned_worktree'):
                result = svc._shared_codex_handback(task, 1, 'summary-dsh',
                                                    {'state_root': str(root), 'service_sid': 'fixture'})
            self.assertTrue(result['ok'], result)
            summary_path = summary / f'{task}-summary-dsh.json'
            data = json.loads(summary_path.read_bytes())
            self.assertEqual([(p['role'], p['handback'], p['artifact_sha256']) for p in data['branches']],
                             [('dsh', receipt['receipt_id'], sha)])
            self.assertEqual(svc._latest_receipt(task, 'codex', 'handback', 'accepted')['receipt_id'],
                             result['receipt']['receipt_id'])

    def test_coordinator_summary_uses_five_current_reviewed_handbacks(self):
        with tempfile.TemporaryDirectory() as directory:
            svc = Service(Path(directory))
            svc.participants = Mock(return_value=["codex", "dsh", "opencode", "kimiwork", "kimicode", "antigravity"])
            summary_dir = Path(directory) / 'codex-summary'
            summary_dir.mkdir()
            physical = svc._require_workspace_physical_identity(str(summary_dir))
            svc.branch = Mock(side_effect=lambda task, role: {'status': 'reviewed', 'review_state': 'accepted',
                'handback_state': 'final', 'current_attempt': '1'})
            svc.attempt = Mock(side_effect=lambda task, role, number: {'state': 'delivered' if role == 'codex' else 'handed_back',
                'worktree_json': json.dumps({'commit': 'a' * 40}), 'target_workspace_real': physical['realPath'],
                'target_workspace_dev': str(physical['device']), 'target_workspace_ino': str(physical['inode'])})
            svc.binding = Mock(return_value={'transport': 'self'})
            svc._same_attempt_target = Mock(return_value=True)
            def receipt(task, role, kind, state):
                return {'attempt_no': '1', 'receipt_id': ('R-' if kind == 'handback' else 'V-') + role,
                        'handback_id': 'R-' + role, 'artifacts_json': json.dumps([{'sha256': 'b' * 64}])}
            svc._latest_receipt = Mock(side_effect=receipt)
            svc._assert_pinned_worktree = Mock()
            svc._historical_digest_gaps = Mock(return_value=[])
            svc._historical_artifact_gaps = Mock(return_value=[])
            svc.handback = Mock(return_value={'ok': True})
            with patch('trisession.admin_auth.verify_protected_path', return_value=True):
                svc._shared_codex_handback('T-20261128-123456-abcdef', 1, 'summary1',
                                           {'state_root': directory, 'service_sid': 'synthetic'})
            request = svc.handback.call_args.kwargs
            self.assertEqual(request['actor'], 'coordinator')
            path = Path(request['artifacts'][0]['path'])
            report = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(report['origin'], 'coordinator_aggregate_not_codex_session')
            self.assertEqual(len(report['branches']), 5)
            self.assertEqual({part['role'] for part in report['branches']},
                             {'dsh', 'kimiwork', 'opencode', 'kimicode', 'antigravity'})
            self.assertEqual(report['branches'][0]['handback'], 'R-dsh')
            self.assertEqual(svc._assert_pinned_worktree.call_count, 5)
            svc._latest_receipt.side_effect = lambda task, role, kind, state: None if role == 'opencode' else receipt(task, role, kind, state)
            with patch('trisession.admin_auth.verify_protected_path', return_value=True), self.assertRaises(Exception):
                svc._shared_codex_handback('T-20261128-123456-abcdef', 1, 'summary2',
                                           {'state_root': directory, 'service_sid': 'synthetic'})
            self.assertEqual(len(list(summary_dir.iterdir())), 1)
            self.assertEqual(svc.handback.call_count, 1)

            svc.participants.return_value = ['codex', 'zcode']
            svc._latest_receipt.side_effect = receipt
            with patch('trisession.admin_auth.verify_protected_path', return_value=True):
                svc._shared_codex_handback('T-20261128-123456-abcdef', 1, 'summary-zcode',
                                           {'state_root': directory, 'service_sid': 'synthetic'})
            path = Path(svc.handback.call_args.kwargs['artifacts'][0]['path'])
            self.assertEqual(json.loads(path.read_bytes())['branches'], [
                {'role': 'zcode', 'attempt': 1, 'handback': 'R-zcode', 'review': 'V-zcode',
                 'commit': 'a' * 40, 'artifact_sha256': 'b' * 64},
            ])
            svc._latest_receipt.return_value = None
            svc._latest_receipt.side_effect = None
            with patch('trisession.admin_auth.verify_protected_path', return_value=True), \
                    self.assertRaises(DomainError) as missing:
                svc._shared_codex_handback('T-20261128-123456-abcdef', 1, 'summary-zcode-incomplete',
                                           {'state_root': directory, 'service_sid': 'synthetic'})
            self.assertEqual(missing.exception.code, 'branches_not_accepted')
            self.assertEqual(svc.handback.call_count, 2)


if __name__ == '__main__':
    unittest.main()
