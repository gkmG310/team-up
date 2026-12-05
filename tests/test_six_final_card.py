"""Synthetic validation of the shared final approval's bound display."""
import copy
import json
import sqlite3
import unittest

from scripts.codex_final_pilot import build_shared_final_card, verify_shared_final_decision, shared_final_summary_from_snapshot
from trisession.core import canonical_identity, digest
from trisession import shared_final_approvals as approval_gate
from scripts.approval_window import approval_details_viewed, validated_pending_cards
from scripts.six_host_shared_pilot import make_test_plan


class SharedFinalCardTests(unittest.TestCase):
    def test_same_readonly_snapshot_binds_receipt_contents_and_display(self):
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        conn.executescript('''
            CREATE TABLE ledger_meta(id, deployment_id, ledger_instance_id);
            CREATE TABLE tasks(task_id,source,cancel_state,acceptance_state,scope,candidate_json,plan_json,status);
            CREATE TABLE plan_confirmations(task_id,confirmed,plan_version,plan_digest);
            CREATE TABLE acceptor_trust_root(id,token_sha256,public_session_sha256,generation,revoked_at,issuer_id);
            CREATE TABLE bindings(role,host,session_id,generation,transport,revoked_at);
            CREATE TABLE control_state(id,generation);
            CREATE TABLE messages(task_id,state);
            CREATE TABLE branches(task_id,role,status,review_state,handback_state,current_attempt,session_key);
            CREATE TABLE attempts(task_id,role,attempt_no,state,worktree_json,binding_generation,receipt_id);
            CREATE TABLE receipts(task_id,role,attempt_no,kind,state,receipt_id,handback_id,artifacts_json,
                                  evidence_json,assertions_json,refs,content_sha256,payload_sha256,created_at);
        ''')
        dep, ledger = self.summary['deployment_id'], self.summary['ledger_id']
        task = self.summary['task_id']
        host, session = canonical_identity('codex-desktop', 'fixture-session')
        session_digest = digest({'host': host, 'session_id': session})
        conn.execute('INSERT INTO ledger_meta VALUES(1,?,?)', (dep, ledger))
        conn.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?)',
                     (task, 'real', 'none', '', '{}', '{}', json.dumps(make_test_plan()), 'collecting'))
        conn.execute('INSERT INTO plan_confirmations VALUES(?,1,1,?)', (task, 'a' * 64))
        conn.execute('INSERT INTO acceptor_trust_root VALUES(1,?,?,1,?,?)', ('f' * 64, session_digest, '', 'codex-independent'))
        conn.execute('INSERT INTO bindings VALUES(?,?,?,?,?,?)', ('codex', host, session, '1', 'self', ''))
        conn.execute('INSERT INTO control_state VALUES(1,1)')
        for branch in self.summary['branches']:
            role = branch['role']
            worktree = {} if role == 'codex' else {'commit': branch['commit_sha']}
            artifacts = [] if role == 'codex' else [{'sha256': branch['artifact_sha256']}]
            refs = {} if role == 'codex' else {'worktree': worktree}
            content = digest({'evidence': [], 'artifacts': artifacts, 'assertions': [], 'refs': refs})
            conn.execute('INSERT INTO branches VALUES(?,?,?,?,?,?,?)', (task, role, 'reviewed', 'accepted', 'final', '1', role))
            conn.execute('INSERT INTO attempts VALUES(?,?,?,?,?,?,?)', (task, role, '1', 'handed_back', json.dumps(worktree), '1', ''))
            conn.execute('INSERT INTO receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                         (task, role, '1', 'handback', 'accepted', branch['handback_id'], branch['handback_id'],
                          json.dumps(artifacts), '[]', '[]', json.dumps(refs), content, 'b' * 64, '1'))
            conn.execute('INSERT INTO receipts VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                         (task, role, '1', 'review', 'accepted', branch['review_id'], branch['handback_id'],
                          '[]', '[]', '[]', '{}', '', 'c' * 64, '2'))
        conn.commit()
        conn.execute('PRAGMA query_only=ON')
        with self.assertRaisesRegex(ValueError, 'read-only transaction'):
            shared_final_summary_from_snapshot(conn, task, deployment_id=dep, ledger_id=ledger, now=1000)
        conn.execute('BEGIN')
        summary = shared_final_summary_from_snapshot(conn, task, deployment_id=dep, ledger_id=ledger, now=1000)
        self.assertEqual(summary['expires_at'], 1600)
        self.assertEqual(len(build_shared_final_card(summary, now=1000)['branches']), 6)
        conn.execute('ROLLBACK')
        conn.execute('PRAGMA query_only=OFF')
        approval_gate.ensure_table(conn)
        conn.commit()
        conn.execute('BEGIN IMMEDIATE')
        write_summary = shared_final_summary_from_snapshot(conn, task, deployment_id=dep, ledger_id=ledger,
                                                          now=1000, _internal_write_transaction=True)
        card = approval_gate.prepare(conn, write_summary, now=1000)
        self.assertEqual(approval_gate.pending_cards(conn, now=1599), [card])
        self.assertEqual(approval_gate.pending_cards(conn, now=1600), [])
        self.assertEqual(approval_gate.decide(conn, card['requestId'], card['displayedDigest'], 'approve', now=1001), 'approved')
        statement = {'issuer_id': 'codex-independent', 'role': 'codex', 'action': 'accept_task',
                     'deployment_id': dep, 'ledger_id': ledger, 'task_id': task, 'binding_generation': '1',
                     'control_generation': 1, 'material_sha256': 'f' * 64, 'session_digest': session_digest,
                     'evidence_sha256': write_summary['evidence_sha256'], 'root_generation': 1,
                     'nonce': 'e' * 32, 'issued_at': 1002, 'expires_at': 1060}
        approval_gate.freeze_statement(conn, card['requestId'], statement, now=1003)
        approval_gate.consume(conn, card['requestId'], statement, now=1004)
        conn.rollback()
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM final_acceptance_approvals').fetchone()[0], 0)
        conn.execute("UPDATE receipts SET artifacts_json='[]' WHERE role='dsh' AND kind='handback'")
        conn.commit()
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        with self.assertRaisesRegex(ValueError, 'artifact evidence'):
            shared_final_summary_from_snapshot(conn, task, deployment_id=dep, ledger_id=ledger, now=1000)
        conn.rollback()
        conn.execute('PRAGMA query_only=OFF')
        conn.execute("UPDATE tasks SET status='pool_closed'")
        conn.commit()
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        with self.assertRaisesRegex(ValueError, 'shared final task is not ready'):
            shared_final_summary_from_snapshot(conn, task, deployment_id=dep, ledger_id=ledger, now=1000)

    def setUp(self):
        roles = ('codex', 'dsh', 'kimiwork', 'kimicode', 'opencode', 'antigravity')
        branches = [{'role': role, 'attempt': 1, 'handback_id': 'H-' + role, 'review_id': 'R-' + role,
                     'commit_sha': '' if role == 'codex' else 'a' * 40,
                     'artifact_sha256': '' if role == 'codex' else 'b' * 64} for role in roles]
        self.summary = {'deployment_id': 'DEP-SIX-TEST-01234567', 'ledger_id': 'LEDGER-SIX-TEST-01234567',
                        'task_id': 'T-20261128-123456-abcdef', 'binding_generation': '1',
                        'control_generation': 1, 'material_sha256': 'f' * 64,
                        'session_digest': 'c' * 64, 'evidence_sha256': 'd' * 64,
                        'expires_at': 1200, 'branches': branches}
        self.card = build_shared_final_card(self.summary, now=1000)
        self.decision = {'state': 'approved', 'decisionAt': 1001, 'summary': self.summary, 'card': self.card}
        self.statement = {'issuer_id': 'codex-independent', 'role': 'codex', 'action': 'accept_task',
                          'deployment_id': self.summary['deployment_id'], 'ledger_id': self.summary['ledger_id'],
                          'task_id': self.summary['task_id'], 'binding_generation': '1',
                          'control_generation': 1, 'material_sha256': 'f' * 64,
                          'session_digest': self.summary['session_digest'], 'evidence_sha256': self.summary['evidence_sha256'],
                          'root_generation': 1, 'nonce': 'e' * 32, 'issued_at': 1002, 'expires_at': 1060}

    def test_matching_decision_and_current_statement(self):
        self.assertIsNone(verify_shared_final_decision(self.decision, self.statement, now=1003))
        self.assertEqual(len(self.card['branches']), 6)
        self.assertEqual(len(self.card['artifacts']), 6)
        self.assertFalse(approval_details_viewed(self.card, 0.5))
        self.assertTrue(approval_details_viewed(self.card, 1.0))
        self.assertTrue(approval_details_viewed({'tool': 'trisession_claim_task'}, 0.5))
        self.assertEqual(validated_pending_cards({'ok': True, 'requests': [self.card]}, now=1000), [self.card])

    def test_invalid_success_response_is_unavailable(self):
        for response in ({'ok': True}, {'ok': True, 'requests': None},
                         {'ok': True, 'requests': [{}]}, {'ok': True, 'requests': [None]}):
            with self.subTest(response=response), self.assertRaises(ValueError):
                validated_pending_cards(response)

    def test_no_approval_old_deployment_or_mutations_fail(self):
        for field, value in (('issuer_id', 'codex-independent-pilot'), ('deployment_id', 'DEP-CODEX-FINAL-OLD'),
                             ('ledger_id', 'other'), ('evidence_sha256', '0' * 64), ('binding_generation', '2'),
                             ('session_digest', '0' * 64), ('root_generation', 2), ('control_generation', 2),
                             ('material_sha256', '0' * 64), ('nonce', 'bad')):
            with self.subTest(field=field), self.assertRaises(PermissionError):
                verify_shared_final_decision(self.decision, {**self.statement, field: value}, now=1003)
        for state in ('rejected', 'pending'):
            with self.assertRaises(PermissionError):
                verify_shared_final_decision({**self.decision, 'state': state}, self.statement, now=1003)
        changed = copy.deepcopy(self.decision)
        changed['card']['artifacts'][0]['handback'] = 'different'
        with self.assertRaises(PermissionError):
            verify_shared_final_decision(changed, self.statement, now=1003)
        with self.assertRaises(PermissionError):
            verify_shared_final_decision(self.decision, self.statement, now=1201)

    def test_incomplete_or_fake_branches_rejected(self):
        for change in ('missing', 'duplicate', 'bad_commit', 'invented_codex'):
            summary = copy.deepcopy(self.summary)
            if change == 'missing': summary['branches'].pop()
            if change == 'duplicate': summary['branches'][1]['role'] = 'codex'
            if change == 'bad_commit': summary['branches'][1]['commit_sha'] = 'a' * 41
            if change == 'invented_codex': summary['branches'][0]['commit_sha'] = 'a' * 40
            with self.subTest(change=change), self.assertRaises(ValueError):
                build_shared_final_card(summary, now=1000)
