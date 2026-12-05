"""Synthetic service-ledger tests; no actual CLI inspection or host operations."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import time
import unittest

from trisession import cli_repin
from trisession.core import Service, digest


class RepinTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.service = Service(self.root)
        self.dep = {"deployment_id": "DEP-TEST", "ledger_instance_id": "LEDGER-TEST",
                    "approval_client_sid": "S-1-5-21-1-2-3-500"}
        self.pin = {"path": str(self.root / "DeepSeek Harness.exe"), "sha256": "a" * 64,
                    "asarSha256": "b" * 64, "version": "1"}
        self.new = {**self.pin, "sha256": "c" * 64, "asarSha256": "d" * 64, "version": "2"}
        self.identity = {"pin": self.new, "publisher": "trusted synthetic publisher", "files": {
            "sha256": {"path": self.new["path"], "sha256": self.new["sha256"], "device": "1", "inode": "2"},
            "asarSha256": {"path": str(self.root / "resources/app.asar"), "sha256": self.new["asarSha256"],
                           "device": "1", "inode": "3"},
        }}

    @contextmanager
    def observe(self, _role):
        yield self.identity

    def propose(self):
        return cli_repin.propose(self.service, self.dep, role="dsh", initial_pin=self.pin,
                                 desktop_session=2, observe=self.observe, verify_idle=lambda _: True)

    def decide(self, card, decision="approve", **changes):
        args = dict(request_id=card["requestId"], displayed_digest=card["displayedDigest"], decision=decision,
                    desktop_session=2, approver_sid=self.dep["approval_client_sid"],
                    initial_pin=self.pin, observe=self.observe, verify_idle=lambda _: True)
        return cli_repin.decide(self.service, self.dep, **{**args, **changes})

    def test_atomic_approval_replay_and_readback(self):
        card = self.propose()
        result = self.decide(card)
        self.assertEqual(result["state"], "approved")
        self.assertEqual(self.decide(card), result)
        with self.service.store.connect() as conn:
            self.assertEqual(cli_repin.effective(conn, 'dsh', self.pin)['pinDigest'], digest(self.new))
            self.assertEqual(cli_repin.read_request(conn, self.dep, request_id=card['requestId'],
                                                    desktop_session=2)['receipt'], result['receipt'])
            self.assertEqual(conn.execute('SELECT count(*) FROM cli_repin_overlay').fetchone()[0], 1)

    def test_expiry_changed_identity_and_wrong_approver_fail(self):
        card = self.propose()
        with self.assertRaisesRegex(ValueError, 'repin_invalid_request'):
            self.decide(card, approver_sid='wrong')
        with self.assertRaisesRegex(ValueError, 'repin_request_mismatch'):
            self.decide(card, desktop_session=3)
        self.identity['files']['sha256']['inode'] = '123'
        with self.assertRaisesRegex(ValueError, 'repin_identity_changed'):
            self.decide(card)
        with self.service.store.connect() as conn:
            conn.execute('UPDATE cli_repin_requests SET expires_at=? WHERE request_id=?', (time.time()-1, card['requestId']))
        with self.assertRaisesRegex(ValueError, 'repin_expired'):
            self.decide(card)
        with self.service.store.connect() as conn:
            self.assertEqual(cli_repin.effective(conn, 'dsh', self.pin)['generation'], 0)

    def test_two_requests_cannot_both_advance_generation(self):
        a, b = self.propose(), self.propose()
        self.decide(a)
        with self.assertRaisesRegex(ValueError, 'repin_stale'):
            self.decide(b)

    def test_concurrent_two_cards_advance_once(self):
        a, b = self.propose(), self.propose()
        barrier = threading.Barrier(2)
        def run(card):
            barrier.wait(timeout=5)
            try:
                return self.decide(card)['state']
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(run, (a, b)))
        self.assertCountEqual(outcomes, ['approved', 'repin_stale'])
        with self.service.store.connect() as conn:
            self.assertEqual(cli_repin.effective(conn, 'dsh', self.pin)['generation'], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM cli_repin_requests WHERE state='approved'").fetchone()[0], 1)

    def test_reject_does_not_update_pin_and_base_drift_blocks(self):
        card = self.propose()
        self.assertEqual(self.decide(card, 'reject')['state'], 'rejected')
        with self.service.store.connect() as conn:
            self.assertEqual(cli_repin.effective(conn, 'dsh', self.pin)['generation'], 0)
        next_card = self.propose()
        with self.assertRaisesRegex(ValueError, 'repin_stale'):
            self.decide(next_card, initial_pin={**self.pin, 'sha256': 'e'*64})

    def test_invalid_observation_and_unconfirmed_write_lock_fail_closed(self):
        self.identity['files']['sha256']['inode'] = '0'
        with self.assertRaisesRegex(ValueError, 'repin_invalid_identity'):
            self.propose()
        self.identity['files']['sha256']['inode'] = '2'
        self.service._unconfirmed_write_locks = lambda **_: ['synthetic lock']
        with self.assertRaisesRegex(ValueError, 'repin_write_locked'):
            self.propose()

    def test_unknown_runtime_idle_is_blocked(self):
        with self.assertRaisesRegex(ValueError, 'repin_runtime_unverified'):
            cli_repin.propose(self.service, self.dep, role='dsh', initial_pin=self.pin,
                              desktop_session=2, observe=self.observe, verify_idle=lambda _: None)
        card = self.propose()
        with self.assertRaisesRegex(ValueError, 'repin_runtime_unverified'):
            self.decide(card, verify_idle=lambda _: False)

    def test_pool_closed_releases_repin_but_unconfirmed_writes_still_block(self):
        task_id = self.service.create_task(title="Pool run", scope="Fixture")["task"]["task_id"]
        with self.assertRaisesRegex(ValueError, "repin_active_task"):
            self.propose()
        with self.service.store.connect() as conn:
            conn.execute("UPDATE tasks SET status='pool_closed' WHERE task_id=?", (task_id,))
        self.assertEqual(self.decide(self.propose())["state"], "approved")
        self.service._unconfirmed_write_locks = lambda **_: ["retained write lock"]
        with self.assertRaisesRegex(ValueError, "repin_write_locked"):
            self.propose()

    def test_browser_replay_reuses_the_pending_card_without_approving_it(self):
        kwargs = dict(role="dsh", initial_pin=self.pin, desktop_session=2, observe=self.observe,
                      verify_idle=lambda _: True, reuse_pending=True)
        first = cli_repin.propose(self.service, self.dep, **kwargs)
        second = cli_repin.propose(self.service, self.dep, **kwargs)
        self.assertEqual(first, second)
        with self.service.store.connect() as conn:
            pending = cli_repin.pending(conn, self.dep, 2)
            self.assertEqual([row["requestId"] for row in pending], [first["requestId"]])
            self.assertEqual(pending[0]["tool"], "cli_repin")
            self.assertEqual(cli_repin.pending(conn, self.dep, 3), [])
            self.assertEqual(cli_repin.runtime_pin(conn, "dsh", self.pin)["generation"], 0)
