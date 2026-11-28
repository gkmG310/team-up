"""Synthetic transaction tests; these do not authenticate a Windows caller."""
import copy
import base64
from contextlib import closing
import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
import unittest
from unittest.mock import patch

from trisession.shared_final import FINAL_APPROVAL_TTL_SECONDS, build_shared_final_card
from trisession import shared_final_approvals as gate
from trisession.core import Service
from trisession.core import DomainError, canonical_identity, digest
from trisession.admin_auth import AdminTokenContext, canonical_json
from trisession.adapters import build_registry


class SharedFinalApprovalTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        gate.ensure_table(self.conn)
        self.conn.execute('CREATE TABLE tasks(task_id TEXT, acceptance_state TEXT)')
        self.conn.execute('CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, type TEXT, payload TEXT)')
        self.conn.commit()
        roles = ('codex', 'dsh', 'kimiwork', 'kimicode', 'opencode', 'antigravity')
        self.summary = {'deployment_id': 'DEP-SIX-TEST-01234567', 'ledger_id': 'LEDGER-SIX-TEST-01234567',
                        'task_id': 'T-20261128-123456-abcdef', 'binding_generation': '1', 'control_generation': 1,
                        'material_sha256': 'f' * 64, 'session_digest': 'c' * 64, 'evidence_sha256': 'd' * 64,
                        'expires_at': 1180,
                        'branches': [{'role': r, 'attempt': 1, 'handback_id': 'H-' + r, 'review_id': 'R-' + r,
                                      'commit_sha': '' if r == 'codex' else 'a' * 40,
                                      'artifact_sha256': '' if r == 'codex' else 'b' * 64} for r in roles]}
        self.statement = {'issuer_id': 'codex-independent', 'role': 'codex', 'action': 'accept_task',
                          'deployment_id': self.summary['deployment_id'], 'ledger_id': self.summary['ledger_id'],
                          'task_id': self.summary['task_id'], 'binding_generation': '1', 'control_generation': 1,
                          'material_sha256': 'f' * 64, 'session_digest': 'c' * 64, 'evidence_sha256': 'd' * 64,
                          'root_generation': 1, 'nonce': 'e' * 32, 'issued_at': 1002, 'expires_at': 1060}
        self.live = patch('trisession.shared_final_approvals._same_live_summary',
                          side_effect=lambda _conn, summary, now: build_shared_final_card(summary, now=now))
        self.live.start()
        self.addCleanup(self.live.stop)

    def begin(self):
        self.conn.execute('BEGIN IMMEDIATE')

    def test_expiry_during_preparation_creates_no_card(self):
        self.begin()
        clock = iter((1000, 1181))
        with self.assertRaisesRegex(PermissionError, 'expired'):
            gate.prepare(self.conn, self.summary, _clock=lambda: next(clock))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM final_acceptance_approvals').fetchone()[0], 0)
        self.conn.rollback()

    def test_abandon_and_consumption_two_transaction_orders(self):
        for consume_first in (True, False):
            with self.subTest(consume_first=consume_first):
                self.begin()
                card = gate.prepare(self.conn, self.summary, now=1000)
                gate.decide(self.conn, card['requestId'], card['displayedDigest'], 'approve', now=1001)
                gate.freeze_statement(self.conn, card['requestId'], self.statement, now=1003)
                self.conn.commit()
                self.begin()
                if consume_first:
                    gate.consume(self.conn, card['requestId'], self.statement, now=1004)
                    self.conn.commit()
                    self.begin()
                    changed = self.conn.execute("UPDATE final_acceptance_approvals SET state='stale' "
                                                "WHERE request_id=? AND used=0 AND state='approved'",
                                                (card['requestId'],)).rowcount
                    self.assertEqual(changed, 0)
                else:
                    changed = self.conn.execute("UPDATE final_acceptance_approvals SET state='stale' "
                                                "WHERE request_id=? AND used=0 AND state='approved'",
                                                (card['requestId'],)).rowcount
                    self.assertEqual(changed, 1)
                    self.conn.commit()
                    self.begin()
                    with self.assertRaises(PermissionError):
                        gate.consume(self.conn, card['requestId'], self.statement, now=1004)
                self.conn.rollback()
                self.conn.execute('DELETE FROM final_acceptance_approvals')
                self.conn.commit()

    def test_existing_incomplete_schema_is_rejected(self):
        other = sqlite3.connect(':memory:')
        try:
            other.execute('CREATE TABLE final_acceptance_approvals(request_id TEXT PRIMARY KEY)')
            with self.assertRaisesRegex(PermissionError, 'schema'):
                gate.ensure_table(other)
        finally:
            other.close()

    def test_shared_public_acceptance_rolls_back_and_commits_once(self):
        # Six real Service API handbacks on an isolated synthetic ledger. The
        # five native host proofs, Windows ACL and crypto verifier are mocked.
        from datetime import datetime, timezone
        from scripts.six_host_shared_pilot import make_test_plan
        self.live.stop()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            svc = Service(root, build_registry(root, mode='synthetic'), source='synthetic')
            roles = ('codex', 'dsh', 'kimiwork', 'kimicode', 'opencode', 'antigravity')
            for role in roles:
                workspace = root / role
                workspace.mkdir()
                host, session = ('codex-desktop' if role == 'codex' else role + '-synthetic'), role + '-session'
                evidence = {'method': 'fixture', 'checked_at': datetime.now(timezone.utc).isoformat(),
                            'host_version': 'fixture', 'host': host, 'session_id': session, 'verified': True}
                svc.bind(role=role, harness=role, host=host, session_id=session, account='fixture',
                         workspace=str(workspace), host_version='fixture',
                         transport='self' if role == 'codex' else 'synthetic',
                         evidence=evidence, verified=True)
            task = svc.create_task(title='isolated shared fixture', plan=make_test_plan(),
                                   require_plan_confirm=True)['task']['task_id']
            svc.confirm_plan(task_id=task, expected_version=1)
            svc.dispatch(task_id=task)
            for role in roles[1:]:
                artifact = root / role / 'fixture.txt'
                artifact.write_text('synthetic-' + role, encoding='utf-8')
                sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
                receipt = svc.handback(task_id=task, role=role, attempt_no=1, handback_state='final',
                    summary='synthetic', run_no=1, assertions=[{'name': 'fixture', 'passed': True}],
                    evidence=[{'path': str(artifact), 'sha256': sha}],
                    artifacts=[{'name': 'fixture', 'path': str(artifact), 'sha256': sha}],
                    authorized_roots=[str(artifact.parent)])['receipt']
                svc.review(task_id=task, role=role, decision='accept', attempt_no=1,
                           handback_id=receipt['receipt_id'])
            public = 'ab' * 64
            fingerprint = hashlib.sha256(bytes.fromhex(public)).hexdigest()
            signer_sid = 'S-1-5-21-100-200-300-1100'
            token = AdminTokenContext(signer_sid, False, False, 'Medium', 'windows_named_pipe_client_token',
                                      identity_complete=True)
            host, session = canonical_identity('codex-desktop', 'codex-session')
            session_sha = digest({'host': host, 'session_id': session})
            dep_id, ledger = self.summary['deployment_id'], self.summary['ledger_id']
            secret = 'fixture-shared-setup'
            dep = {'deployment_id': dep_id, 'ledger_instance_id': ledger, 'acceptor_client_sid': signer_sid,
                   'state_root': str(root), 'service_sid': 'fixture-service',
                   'trusted_issuers': {'codex-independent': {'acceptor_p256': public,
                     'acceptor_session_sha256': session_sha, 'allowed_roles': ['codex']},
                     'shared-setup': {'key_material': secret, 'allowed_roles': ['codex'],
                                      'fingerprint_sha256': hashlib.sha256(secret.encode()).hexdigest()}}}
            svc.source = 'real'
            svc._shared_ledger_test = True
            svc._load_deployment = unittest.mock.Mock(return_value=(dep, ''))
            svc._approval_deployment_matches = unittest.mock.Mock(return_value=True)
            desk = 'S-1-5-21-100-200-300-1001'
            svc._approval_sid = svc._medium_dsh_sid = desk
            svc._medium_dsh_session = 1
            svc._approval_desktop_mode = 'same_desktop_high'
            svc._approval_queue = unittest.mock.Mock()
            high = AdminTokenContext(desk, True, True, 'High', 'windows_named_pipe_client_token',
                session_id=1, identity_complete=True, admin_group_present=True,
                admin_group_enabled=True, admin_group_deny_only=False, ui_access=False)
            summary_root = root / 'codex-summary'
            summary_root.mkdir()
            summary_identity = svc._require_workspace_physical_identity(str(summary_root))
            with svc.store.connect() as db:
                svc._ensure_control_tables(db)
                db.execute("INSERT INTO ledger_meta(id,deployment_id,ledger_instance_id,initialized_at) VALUES(1,?,?,'fixture') "
                           "ON CONFLICT(id) DO UPDATE SET deployment_id=excluded.deployment_id,ledger_instance_id=excluded.ledger_instance_id",
                           (dep_id, ledger))
                db.execute("INSERT INTO acceptor_trust_root(id,token_sha256,updated_at,issuer_id,deployment_id,"
                           "ledger_instance_id,public_session_sha256) VALUES(1,?,'now',?,?,?,?)",
                           (fingerprint, 'codex-independent', dep_id, ledger, session_sha))
                db.execute("UPDATE tasks SET source='real' WHERE task_id=?", (task,))
                db.execute("UPDATE bindings SET transport='mcp-claim' WHERE role<>'codex'")
                db.execute("UPDATE attempts SET target_workspace=?,target_workspace_real=?,target_workspace_dev=?,"
                           "target_workspace_ino=? WHERE task_id=? AND role='codex'",
                           (str(summary_root), summary_identity['realPath'], str(summary_identity['device']),
                            str(summary_identity['inode']), task))
                for role in roles[1:]:
                    worktree = {'commit': 'a' * 40}
                    db.execute('UPDATE attempts SET worktree_json=? WHERE task_id=? AND role=?',
                               (json.dumps(worktree), task, role))
                    hb = db.execute("SELECT receipt_id,evidence_json,artifacts_json,assertions_json,refs FROM receipts "
                                    "WHERE task_id=? AND role=? AND kind='handback' AND state='accepted'", (task, role)).fetchone()
                    refs = json.loads(hb['refs'])
                    refs['worktree'] = worktree
                    content = digest({'evidence': json.loads(hb['evidence_json']), 'artifacts': json.loads(hb['artifacts_json']),
                                      'assertions': json.loads(hb['assertions_json']), 'refs': refs})
                    db.execute('UPDATE receipts SET refs=?,content_sha256=? WHERE receipt_id=?',
                               (json.dumps(refs), content, hb['receipt_id']))
            with patch('trisession.admin_auth.verify_protected_path', return_value=True), \
                 patch.object(svc, '_assert_pinned_worktree'):
                summary_step = {'op': 'shared_pilot_step', 'step_id': 'codex-summary-1', 'task_id': task,
                                'action': 'codex_handback', 'payload': {'attempt_no': 1}}
                self.assertEqual(svc.handle_coordinator_pipe_request(summary_step, high)['state'], 'committed')
                codex_hb = svc._latest_receipt(task, 'codex', 'handback', 'accepted')
                review_step = {'op': 'shared_pilot_step', 'step_id': 'codex-review-1', 'task_id': task,
                               'action': 'review', 'payload': {'role': 'codex', 'decision': 'accept',
                                   'attempt_no': 1, 'handback_id': codex_hb['receipt_id']}}
                self.assertEqual(svc.handle_coordinator_pipe_request(review_step, high)['state'], 'committed')
            with svc.store.connect() as db:
                event = db.execute("SELECT actor FROM events WHERE type='handback.received' AND task_id=? AND role='codex'",
                                   (task,)).fetchone()
                self.assertEqual(event[0], 'coordinator')
            pending = svc._shared_final_intent(task, token)
            self.assertEqual(pending['state'], 'pending_human_approval')
            with svc.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                card_json = db.execute('SELECT card_json FROM final_acceptance_approvals WHERE request_id=?',
                                       (pending['requestId'],)).fetchone()[0]
                card = json.loads(card_json)
                gate.decide(db, pending['requestId'], card['displayedDigest'], 'approve')
                db.execute('COMMIT')
            intent = svc._shared_final_intent(task, token)
            grant = {**intent['statement'], 'signature': 'a' * 128}
            with patch('trisession.admin_auth._verify_p256_signature', return_value=True), \
                 patch.object(svc, '_verify_shared_handback') as host_proof, \
                 patch.object(svc, '_assert_pinned_worktree'), \
                 patch('trisession.shared_final_approvals.link_result', side_effect=PermissionError('fixture failure')):
                with self.assertRaises(PermissionError):
                    svc.accept_task(task_id=task, actor='codex', acceptor_grant=grant, pipe_caller_token=token)
            self.assertEqual(svc.task(task)['acceptance_state'], 'pending')
            with svc.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM consumed_grants WHERE action='accept_task'").fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT used FROM final_acceptance_approvals').fetchone()[0], 0)
            with patch('trisession.admin_auth._verify_p256_signature', return_value=True), \
                 patch.object(svc, '_verify_shared_handback') as host_proof, \
                 patch.object(svc, '_assert_pinned_worktree'):
                result = svc.accept_task(task_id=task, actor='codex', acceptor_grant=grant, pipe_caller_token=token)
                self.assertTrue(result['applied'])
                self.assertEqual(host_proof.call_count, 5)
                with self.assertRaises(DomainError):
                    svc.accept_task(task_id=task, actor='codex', acceptor_grant=grant, pipe_caller_token=token)
            with svc.store.connect() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM events WHERE type='task.accepted' AND task_id=?", (task,)).fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM consumed_grants WHERE action='accept_task'").fetchone()[0], 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows CNG is required')
    def test_shared_acceptor_gate_uses_signer_approval_and_one_nonce(self):
        # Isolated CNG key and synthetic Windows tokens; not a real service account.
        script = r"""
$ErrorActionPreference = 'Stop'
$key = [Security.Cryptography.ECDsaCng]::new(256)
try {
    function Hex([byte[]] $buf) { [BitConverter]::ToString($buf).Replace('-', '').ToLowerInvariant() }
    $q = $key.ExportParameters($false).Q
    [Console]::Out.WriteLine((Hex ([byte[]]($q.X + $q.Y))))
    while (($line = [Console]::In.ReadLine()) -ne $null) {
        $sig = $key.SignData([Convert]::FromBase64String($line), [Security.Cryptography.HashAlgorithmName]::SHA256)
        [Console]::Out.WriteLine((Hex $sig))
    }
} finally { $key.Dispose() }
"""
        signer_proc = subprocess.Popen(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
            creationflags=subprocess.CREATE_NO_WINDOW)
        def stop():
            if signer_proc.stdin:
                signer_proc.stdin.close()
            try:
                signer_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                signer_proc.kill()
                signer_proc.wait(timeout=5)
            if signer_proc.stdout:
                signer_proc.stdout.close()
            if signer_proc.stderr:
                signer_proc.stderr.close()
        self.addCleanup(stop)
        from concurrent.futures import ThreadPoolExecutor
        def read_line():
            with ThreadPoolExecutor(max_workers=1) as pool:
                try:
                    return pool.submit(signer_proc.stdout.readline).result(timeout=10).strip()
                except TimeoutError:
                    signer_proc.kill()
                    raise
        public = read_line()
        self.assertEqual(len(public), 128)
        with tempfile.TemporaryDirectory() as directory:
            svc = Service(Path(directory))
            svc.bind(role='codex', harness='codex', host='codex-desktop', session_id='fixture-session',
                     workspace=directory, transport='self', verified=False)
            host, session = canonical_identity('codex-desktop', 'fixture-session')
            session_sha = digest({'host': host, 'session_id': session})
            fingerprint = hashlib.sha256(bytes.fromhex(public)).hexdigest()
            signer_sid = 'S-1-5-21-100-200-300-1100'
            dep_id, ledger = self.summary['deployment_id'], self.summary['ledger_id']
            dep = {'deployment_id': dep_id, 'ledger_instance_id': ledger, 'acceptor_client_sid': signer_sid,
                   'trusted_issuers': {'codex-independent': {'acceptor_p256': public,
                     'acceptor_session_sha256': session_sha, 'allowed_roles': ['codex']}}}
            svc.source = 'real'
            svc._shared_ledger_test = True
            svc._load_deployment = unittest.mock.Mock(return_value=(dep, ''))
            svc._acceptance_evidence_digest = unittest.mock.Mock(return_value='d' * 64)
            token = AdminTokenContext(signer_sid, False, False, 'Medium', 'windows_named_pipe_client_token',
                                      identity_complete=True)
            wrong_token = AdminTokenContext('S-1-5-21-100-200-300-1200', False, False, 'Medium',
                                            'windows_named_pipe_client_token', identity_complete=True)
            now = time.time()
            summary = {**self.summary, 'material_sha256': fingerprint, 'session_digest': session_sha,
                       'expires_at': now + 120}
            statement = {**self.statement, 'material_sha256': fingerprint, 'session_digest': session_sha,
                         'issued_at': now - 0.5, 'expires_at': now + 50}
            signer_proc.stdin.write(base64.b64encode(canonical_json(statement).encode()).decode() + '\n')
            signer_proc.stdin.flush()
            grant = {**statement, 'signature': read_line()}
            self.assertEqual(len(grant['signature']), 128)
            with svc.store.connect() as db:
                svc._ensure_control_tables(db)
                db.execute("UPDATE ledger_meta SET deployment_id=?,ledger_instance_id=? WHERE id=1", (dep_id, ledger))
                db.execute("INSERT INTO acceptor_trust_root(id,token_sha256,updated_at,issuer_id,deployment_id,"
                           "ledger_instance_id,public_session_sha256) VALUES(1,?,'now',?,?,?,?)",
                           (fingerprint, 'codex-independent', dep_id, ledger, session_sha))
            def check(db, candidate=grant, caller=token, consume=False):
                return svc._verify_acceptor_trust_root_in_tx(db, live_role='codex', live_gen=1,
                    acceptor_token='', acceptor_grant=candidate, pipe_caller_token=caller,
                    task_id=statement['task_id'], consume_nonce=consume)
            with svc.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                with self.assertRaises(DomainError) as no_approval:
                    check(db)
                self.assertEqual(no_approval.exception.code, 'approval_decision_required')
                db.rollback()
                with self.assertRaises(DomainError) as public_no_approval:
                    svc.accept_task(task_id=statement['task_id'], actor='codex', acceptor_grant=grant,
                                    pipe_caller_token=token)
                self.assertEqual(public_no_approval.exception.code, 'approval_decision_required')
                db.execute('BEGIN IMMEDIATE')
                card = gate.prepare(db, summary, now=now - 2)
                gate.decide(db, card['requestId'], card['displayedDigest'], 'approve', now=now - 1)
                gate.freeze_statement(db, card['requestId'], statement, now=now)
                db.commit()
                for change in ({'evidence_sha256': '0' * 64}, {'session_digest': '0' * 64},
                               {'binding_generation': '2'}, {'deployment_id': 'DEP-OLD'}):
                    db.execute('BEGIN IMMEDIATE')
                    with self.subTest(change=change), self.assertRaises(DomainError):
                        check(db, {**grant, **change})
                    db.rollback()
                    with self.subTest(public_change=change), self.assertRaises(DomainError):
                        svc.accept_task(task_id=statement['task_id'], actor='codex',
                                        acceptor_grant={**grant, **change}, pipe_caller_token=token)
                db.execute('BEGIN IMMEDIATE')
                with self.assertRaises(DomainError) as wrong:
                    check(db, caller=wrong_token)
                self.assertEqual(wrong.exception.code, 'acceptor_signer_unauthorized')
                db.rollback()
                with self.assertRaises(DomainError) as public_wrong:
                    svc.accept_task(task_id=statement['task_id'], actor='codex', acceptor_grant=grant,
                                    pipe_caller_token=wrong_token)
                self.assertEqual(public_wrong.exception.code, 'acceptor_signer_unauthorized')
                with patch('time.time', return_value=now + 181), self.assertRaises(DomainError):
                    svc.accept_task(task_id=statement['task_id'], actor='codex', acceptor_grant=grant,
                                    pipe_caller_token=token)
                db.execute('BEGIN IMMEDIATE')
                self.assertEqual(check(db, consume=True), card['requestId'])
                db.commit()
                db.execute('BEGIN IMMEDIATE')
                with self.assertRaises(DomainError):
                    check(db, consume=True)
                self.assertEqual(db.execute('SELECT count(*) FROM consumed_grants').fetchone()[0], 1)
                db.rollback()
                with self.assertRaises(DomainError):
                    svc.accept_task(task_id=statement['task_id'], actor='codex', acceptor_grant=grant,
                                    pipe_caller_token=token)

    def test_final_card_uses_existing_high_approval_path(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(Path(directory))
            desk = 'S-1-5-21-1000-1000-1000-1001'
            service._shared_ledger_test = True
            service._approval_sid = desk
            service._approval_desktop_mode = 'same_desktop_high'
            service._medium_dsh_session = 1
            service._approval_queue = unittest.mock.Mock()
            service._approval_queue.pending.side_effect = lambda: {'ok': True, 'requests': []}
            service._load_deployment = unittest.mock.Mock(return_value=({'ok': True}, ''))
            service._approval_deployment_matches = unittest.mock.Mock(return_value=True)
            now = time.time()
            summary = {**self.summary, 'expires_at': now + FINAL_APPROVAL_TTL_SECONDS}
            with service.store.connect() as db:
                service._ensure_control_tables(db)
                db.execute('BEGIN IMMEDIATE')
                card = gate.prepare(db, summary, now=now)
                db.execute('COMMIT')
            medium = AdminTokenContext(desk, False, False, 'Medium', 'windows_named_pipe_client_token',
                                       session_id=1, identity_complete=True, admin_group_present=True,
                                       admin_group_enabled=False, admin_group_deny_only=True, ui_access=False)
            high = AdminTokenContext(desk, True, True, 'High', 'windows_named_pipe_client_token',
                                     session_id=1, identity_complete=True, admin_group_present=True,
                                     admin_group_enabled=True, admin_group_deny_only=False, ui_access=False)
            request = {'op': 'approval_decide', 'request_id': card['requestId'],
                       'displayed_digest': card['displayedDigest'], 'decision': 'approve'}
            self.assertEqual(service._handle_approval('approval_decide', request, medium)['code'], 'approval_high_token_required')
            pending = service._handle_approval('approval_pending', {'op': 'approval_pending'}, high)
            self.assertEqual(pending['requests'], [card])
            self.assertEqual(service._handle_approval('approval_decide', request, high)['state'], 'approved')
            status = {**request, 'decision': 'status'}
            self.assertEqual(service._handle_approval('approval_decide', status, high)['state'], 'approved')

    def test_signer_receives_no_statement_until_high_approval_and_then_same_statement(self):
        with tempfile.TemporaryDirectory() as directory:
            service = Service(Path(directory))
            desk, signer_sid = 'S-1-5-21-1000-1000-1000-1001', 'S-1-5-21-1000-1000-1000-1002'
            service.source = 'real'
            service._shared_ledger_test = True
            service._approval_sid = desk
            service._approval_desktop_mode = 'same_desktop_high'
            service._medium_dsh_session = 1
            service._approval_queue = unittest.mock.Mock()
            service._approval_queue.pending.side_effect = lambda: {'ok': True, 'requests': []}
            dep = {'acceptor_client_sid': signer_sid, 'deployment_id': self.summary['deployment_id'],
                   'ledger_instance_id': self.summary['ledger_id']}
            service._load_deployment = unittest.mock.Mock(return_value=(dep, ''))
            service._approval_deployment_matches = unittest.mock.Mock(return_value=True)
            signer = AdminTokenContext(signer_sid, False, False, 'Medium', 'windows_named_pipe_client_token',
                                       identity_complete=True)
            high = AdminTokenContext(desk, True, True, 'High', 'windows_named_pipe_client_token',
                                     session_id=1, identity_complete=True, admin_group_present=True,
                                     admin_group_enabled=True, admin_group_deny_only=False, ui_access=False)
            def summary(_conn, _task, **kw):
                return {**self.summary, 'expires_at': kw['now'] + FINAL_APPROVAL_TTL_SECONDS}
            def make_statement(*args, **kwargs):
                now = time.time()
                return {'statement': {**self.statement, 'issued_at': now, 'expires_at': now + 60}}
            with patch('trisession.shared_final.shared_final_summary_from_snapshot', side_effect=summary), \
                 patch.object(service, '_public_acceptor_intent', side_effect=make_statement) as generator:
                request_intent = {'op': 'accept_intent', 'args': {'task_id': self.summary['task_id']}}
                first = service.handle_coordinator_pipe_request(request_intent, signer)
                self.assertEqual(first['state'], 'pending_human_approval')
                self.assertNotIn('statement', first)
                generator.assert_not_called()
                rejected_caller = service.handle_coordinator_pipe_request(request_intent, high)
                self.assertFalse(rejected_caller['ok'])
                pending = service._handle_approval('approval_pending', {'op': 'approval_pending'}, high)['requests'][0]
                request = {'op': 'approval_decide', 'request_id': pending['requestId'],
                           'displayed_digest': pending['displayedDigest'], 'decision': 'approve'}
                self.assertEqual(service._handle_approval('approval_decide', request, high)['state'], 'approved')
                approved = service._shared_final_intent(self.summary['task_id'], signer)
                again = service._shared_final_intent(self.summary['task_id'], signer)
                self.assertEqual(approved['statement'], again['statement'])
                self.assertEqual(generator.call_count, 1)
                with self.assertRaises(Exception):
                    service._shared_final_intent(self.summary['task_id'], signer, reapply=True)
                # Expired statement requires an explicit new request and a fresh approval.
                with patch('trisession.core.time.time', return_value=approved['statement']['expires_at'] + 1):
                    renewed = service.handle_coordinator_pipe_request(
                        {'op': 'accept_intent', 'args': {'task_id': self.summary['task_id'], 'reapply': True}}, signer)
                    self.assertEqual(renewed['state'], 'pending_human_approval')
                    self.assertNotEqual(renewed['requestId'], first['requestId'])
                    self.assertNotIn('statement', renewed)
                    with service.store.connect() as db:
                        self.assertEqual(db.execute('SELECT state FROM final_acceptance_approvals WHERE request_id=?',
                                                    (first['requestId'],)).fetchone()[0], 'stale')
                        db.execute('BEGIN IMMEDIATE')
                        with self.assertRaises(PermissionError):
                            gate.verify_candidate(db, approved['statement'])
                        db.rollback()
                    next_card = service._handle_approval('approval_pending', {'op': 'approval_pending'}, high)['requests'][0]
                    rejected = {'op': 'approval_decide', 'request_id': next_card['requestId'],
                                'displayed_digest': next_card['displayedDigest'], 'decision': 'reject'}
                    self.assertEqual(service._handle_approval('approval_decide', rejected, high)['state'], 'rejected')
                    with patch('trisession.core.time.time', return_value=approved['statement']['expires_at'] + 2):
                        after_reject = service._shared_final_intent(self.summary['task_id'], signer, reapply=True)
                        self.assertEqual(after_reject['state'], 'pending_human_approval')
                        self.assertNotEqual(after_reject['requestId'], renewed['requestId'])
                        self.assertNotIn('statement', after_reject)
                        third = service._handle_approval('approval_pending', {'op': 'approval_pending'}, high)['requests'][0]
                        self.assertEqual(service._handle_approval('approval_decide', {
                            'op': 'approval_decide', 'request_id': third['requestId'],
                            'displayed_digest': third['displayedDigest'], 'decision': 'approve'}, high)['state'], 'approved')
                        frozen = service._shared_final_intent(self.summary['task_id'], signer)
                        bad = {'op': 'accept_intent', 'args': {'task_id': self.summary['task_id'], 'reapply': True,
                                                               'abandon_request_id': 'final-' + '0' * 24}}
                        self.assertFalse(service.handle_coordinator_pipe_request(bad, signer)['ok'])
                        with patch('trisession.core.time.time', return_value=approved['statement']['expires_at'] + 3):
                            bad['args']['abandon_request_id'] = third['requestId']
                            replacement = service.handle_coordinator_pipe_request(bad, signer)
                            self.assertEqual(replacement['state'], 'pending_human_approval')
                            self.assertNotEqual(replacement['requestId'], third['requestId'])
                            with service.store.connect() as db:
                                db.execute('BEGIN IMMEDIATE')
                                with self.assertRaises(PermissionError):
                                    gate.verify_candidate(db, frozen['statement'])
                                db.rollback()
                wrong = AdminTokenContext(desk, False, False, 'Medium', 'windows_named_pipe_client_token', identity_complete=True)
                with self.assertRaises(Exception):
                    service._shared_final_intent(self.summary['task_id'], wrong)

    def test_changed_check_literal_and_invalid_consumed_row_are_rejected(self):
        other = sqlite3.connect(':memory:')
        try:
            other.execute(gate._SCHEMA.replace("'approved'", "' approved '"))
            with self.assertRaisesRegex(PermissionError, 'schema'):
                gate.ensure_table(other)
        finally:
            other.close()
        other = sqlite3.connect(':memory:')
        try:
            gate.ensure_table(other)
            other.execute('CREATE TRIGGER injected AFTER INSERT ON final_acceptance_approvals BEGIN SELECT 1; END')
            with self.assertRaisesRegex(PermissionError, 'schema'):
                gate.ensure_table(other)
        finally:
            other.close()
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("INSERT INTO final_acceptance_approvals(request_id,task_id,deployment_id,ledger_id,"
                              "evidence_sha256,summary_json,card_json,state,created_at,approved_at,expires_at,used,used_at) "
                              "VALUES('r','t','d','l','e','{}','{}','approved',1,2,10,1,3)")

    def test_approval_freezes_one_statement_and_consumes_atomically(self):
        self.begin()
        card = gate.prepare(self.conn, self.summary, now=1000)
        self.assertEqual(gate.pending_cards(self.conn, now=1000), [card])
        self.assertEqual(gate.decision_status(self.conn, card['requestId'], card['displayedDigest'], now=1000), 'pending')
        ticks = iter((1179, 1181))
        self.assertEqual(gate.pending_cards(self.conn, _clock=lambda: next(ticks)), [])
        ticks = iter((1179, 1181))
        self.assertEqual(gate.decision_status(self.conn, card['requestId'], card['displayedDigest'], _clock=lambda: next(ticks)), 'expired')
        with self.assertRaises(PermissionError):
            gate.freeze_statement(self.conn, card['requestId'], self.statement, now=1002)
        self.conn.commit()
        self.begin()
        self.assertEqual(gate.decide(self.conn, card['requestId'], card['displayedDigest'], 'approve', now=1001), 'approved')
        self.assertEqual(gate.pending_cards(self.conn, now=1001), [])
        self.assertEqual(gate.decision_status(self.conn, card['requestId'], card['displayedDigest'], now=1001), 'approved')
        self.conn.commit()
        self.begin()
        self.assertEqual(gate.freeze_statement(self.conn, card['requestId'], self.statement, now=1003), self.statement)
        changed_nonce = {**self.statement, 'nonce': '1' * 32}
        self.assertEqual(gate.freeze_statement(self.conn, card['requestId'], changed_nonce, now=1004), self.statement)
        self.conn.commit()
        self.begin()
        gate.consume(self.conn, card['requestId'], self.statement, now=1005)
        self.conn.rollback()  # Simulates an error in the containing acceptance transaction.
        self.assertEqual(self.conn.execute('SELECT used FROM final_acceptance_approvals').fetchone()[0], 0)
        self.begin()
        with self.assertRaises(PermissionError):
            gate.consume(self.conn, card['requestId'], changed_nonce, now=1006)
        gate.consume(self.conn, card['requestId'], self.statement, now=1006)
        self.conn.commit()
        self.assertEqual(gate.decision_status(self.conn, card['requestId'], card['displayedDigest'], now=1007), 'needs_verification')
        self.conn.execute('INSERT INTO tasks VALUES(?,?)', (self.summary['task_id'], 'accepted'))
        self.conn.execute('INSERT INTO events(task_id,type) VALUES(?,?)', (self.summary['task_id'], 'task.accepted'))
        self.conn.commit()
        self.assertEqual(gate.decision_status(self.conn, card['requestId'], card['displayedDigest'], now=1007), 'needs_verification')
        self.begin()
        with self.assertRaises(PermissionError):
            gate.consume(self.conn, card['requestId'], self.statement, now=1007)
        self.conn.rollback()

    def test_wrong_digest_expiry_and_changed_snapshot_never_approve(self):
        self.begin()
        card = gate.prepare(self.conn, self.summary, now=1000)
        with self.assertRaises(PermissionError):
            gate.decide(self.conn, card['requestId'], '0' * 64, 'approve', now=1001)
        with patch('trisession.shared_final_approvals._same_live_summary', side_effect=PermissionError('drift')):
            with self.assertRaises(PermissionError):
                gate.decide(self.conn, card['requestId'], card['displayedDigest'], 'approve', now=1001)
        with self.assertRaises(PermissionError):
            gate.decide(self.conn, card['requestId'], card['displayedDigest'], 'approve', now=1180)
        self.assertEqual(self.conn.execute('SELECT state,used FROM final_acceptance_approvals').fetchone(), ('pending', 0))
        self.conn.rollback()

    def test_distinct_active_card_for_same_task_is_rejected(self):
        self.begin()
        gate.prepare(self.conn, self.summary, now=1000)
        changed = copy.deepcopy(self.summary)
        changed['expires_at'] += 1
        with self.assertRaises(PermissionError):
            gate.prepare(self.conn, changed, now=1000)
        self.conn.rollback()

    def test_changed_snapshot_marks_old_card_stale_before_new_card(self):
        self.begin()
        old_card = gate.prepare(self.conn, self.summary, now=1000)
        changed = copy.deepcopy(self.summary)
        changed['evidence_sha256'] = '1' * 64
        changed['expires_at'] += 1
        def current(_conn, summary, now):
            if summary['evidence_sha256'] != changed['evidence_sha256']:
                raise PermissionError('snapshot changed')
            return build_shared_final_card(summary, now=now)
        with patch('trisession.shared_final_approvals._same_live_summary', side_effect=current):
            new_card = gate.prepare(self.conn, changed, now=1001)
            with self.assertRaises(PermissionError):
                gate.decide(self.conn, old_card['requestId'], old_card['displayedDigest'], 'approve', now=1001)
        self.assertNotEqual(old_card['requestId'], new_card['requestId'])
        self.assertEqual(self.conn.execute('SELECT state FROM final_acceptance_approvals ORDER BY rowid').fetchall(),
                         [('stale',), ('pending',)])
        self.conn.rollback()

    def test_two_connections_cannot_decide_at_the_same_time(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'approval.sqlite3'
            first = sqlite3.connect(path, isolation_level=None, timeout=0)
            second = sqlite3.connect(path, isolation_level=None, timeout=0)
            try:
                gate.ensure_table(first)
                first.execute('BEGIN IMMEDIATE')
                card = gate.prepare(first, self.summary, now=1000)
                with self.assertRaises(sqlite3.OperationalError):
                    second.execute('BEGIN IMMEDIATE')
                first.execute('COMMIT')
                second.execute('BEGIN IMMEDIATE')
                self.assertEqual(gate.decide(second, card['requestId'], card['displayedDigest'], 'approve', now=1001), 'approved')
                second.execute('COMMIT')
                self.assertEqual(first.execute('SELECT state FROM final_acceptance_approvals').fetchone()[0], 'approved')
            finally:
                first.close()
                second.close()

    def test_expiry_at_actual_update_does_not_apply_decision_or_consumption(self):
        self.begin()
        card = gate.prepare(self.conn, self.summary, now=1000)
        ticks = iter((1178, 1179, 1181, 1181))
        with self.assertRaises(PermissionError):
            gate.decide(self.conn, card['requestId'], card['displayedDigest'], 'approve', _clock=lambda: next(ticks))
        self.assertEqual(self.conn.execute('SELECT state FROM final_acceptance_approvals').fetchone()[0], 'pending')
        ticks = iter((1178, 1179, 1179, 1181, 1181))
        with self.assertRaises(PermissionError):
            gate.decide(self.conn, card['requestId'], card['displayedDigest'], 'approve', _clock=lambda: next(ticks))
        self.assertEqual(self.conn.execute('SELECT state FROM final_acceptance_approvals').fetchone()[0], 'pending')
        ticks = iter((1178, 1179, 1179, 1181, 1181))
        with self.assertRaises(PermissionError):
            gate.decide(self.conn, card['requestId'], card['displayedDigest'], 'reject', _clock=lambda: next(ticks))
        self.assertEqual(self.conn.execute('SELECT state FROM final_acceptance_approvals').fetchone()[0], 'pending')
        gate.decide(self.conn, card['requestId'], card['displayedDigest'], 'approve', now=1001)
        gate.freeze_statement(self.conn, card['requestId'], self.statement, now=1003)
        ticks = iter((1058, 1059, 1061, 1061))
        with self.assertRaises(PermissionError):
            gate.consume(self.conn, card['requestId'], self.statement, _clock=lambda: next(ticks))
        self.assertEqual(self.conn.execute('SELECT used FROM final_acceptance_approvals').fetchone()[0], 0)
        ticks = iter((1058, 1059, 1059, 1059, 1061, 1061))
        with self.assertRaises(PermissionError):
            gate.consume(self.conn, card['requestId'], self.statement, _clock=lambda: next(ticks))
        self.assertEqual(self.conn.execute('SELECT used FROM final_acceptance_approvals').fetchone()[0], 0)
        self.conn.rollback()

    def test_outcome_readback_requires_exact_linked_acceptance_event(self):
        self.begin()
        card = gate.prepare(self.conn, self.summary, now=1000)
        gate.decide(self.conn, card['requestId'], card['displayedDigest'], 'approve', now=1001)
        gate.freeze_statement(self.conn, card['requestId'], self.statement, now=1003)
        gate.consume(self.conn, card['requestId'], self.statement, now=1004)
        self.conn.execute('INSERT INTO tasks VALUES(?,?)', (self.summary['task_id'], 'accepted'))
        stamp = {'request_id': card['requestId'], 'nonce_sha256': hashlib.sha256(self.statement['nonce'].encode()).hexdigest()}
        payload = json.dumps({'tasks': {'_final_approval': stamp}})
        event = self.conn.execute('INSERT INTO events(task_id,type,payload) VALUES(?,?,?)',
                                  (self.summary['task_id'], 'task.accepted', payload)).lastrowid
        with self.assertRaises(PermissionError):
            gate.link_result(self.conn, card['requestId'], event, task_id=self.summary['task_id'], kind='drift')
        self.conn.execute('UPDATE events SET payload=? WHERE seq=?', (json.dumps({'tasks': {'_final_approval': {**stamp, 'request_id': 'other'}}}), event))
        with self.assertRaises(PermissionError):
            gate.link_result(self.conn, card['requestId'], event, task_id=self.summary['task_id'], kind='accepted')
        self.conn.execute('UPDATE events SET payload=? WHERE seq=?', (payload, event))
        gate.link_result(self.conn, card['requestId'], event, task_id=self.summary['task_id'], kind='accepted')
        self.conn.commit()
        self.assertEqual(gate.decision_status(self.conn, card['requestId'], card['displayedDigest'], now=1005), 'committed')
        # Exercise the signer readback path against a separate on-disk snapshot.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'readback.sqlite'
            with closing(sqlite3.connect(path)) as disk:
                self.conn.backup(disk)
            service = Service.__new__(Service)
            service.store = unittest.mock.Mock()
            service.store.connect.side_effect = lambda: closing(sqlite3.connect(path))
            service._load_deployment = unittest.mock.Mock(return_value=(
                {'deployment_id': self.summary['deployment_id'], 'ledger_instance_id': self.summary['ledger_id']}, ''))
            service._approval_deployment_matches = unittest.mock.Mock(return_value=True)
            service._require_acceptor_signer = unittest.mock.Mock()
            before = path.read_bytes()
            result = service._shared_final_intent(self.summary['task_id'], object())
            self.assertEqual(result['state'], 'historical_committed')
            self.assertEqual(result['currentVerification'], 'needs_verification')
            self.assertEqual(result['consumedNonceSha256'], stamp['nonce_sha256'])
            self.assertNotIn('statement', result)
            self.assertEqual(path.read_bytes(), before)
            with closing(sqlite3.connect(path)) as disk:
                disk.execute("UPDATE events SET type='task.artifact_drift' WHERE seq=?", (event,))
                disk.commit()
            self.assertEqual(service._shared_final_intent(self.summary['task_id'], object())['state'], 'needs_verification')
        self.conn.execute("UPDATE events SET type='task.artifact_drift' WHERE seq=?", (event,))
        self.conn.commit()
        self.assertEqual(gate.decision_status(self.conn, card['requestId'], card['displayedDigest'], now=1005), 'needs_verification')
