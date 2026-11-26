from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.kimiwork_intents import Binding, IntentError, IntentLedger, receipt_bytes


CLAIM = "trisession_claim_task"
SUBMIT = "trisession_submit_result"
TASK = {"taskId": "T-SYNTHETIC-001"}
SIGNING_KEY = b"synthetic fixture only"
CLAIM_RECEIPT = "CLM-" + ("a" * 20)
HANDBACK_RECEIPT = "R-" + ("b" * 16)
TARGET = Binding("kimiwork", 1, "1" * 64)
WRONG = Binding("kimiwork", 1, "2" * 64)


class KimiWorkIntentContractTests(unittest.TestCase):
    def setUp(self):
        sandbox = TemporaryDirectory(prefix="kimiwork-intents-")
        self.addCleanup(sandbox.cleanup)
        self.db = Path(sandbox.name) / "ledger.sqlite3"
        self.now = 1_000.0
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE fixture_attempt (value INTEGER NOT NULL);
                INSERT INTO fixture_attempt VALUES (1);
                CREATE TABLE fixture_write (tool TEXT NOT NULL, attempt INTEGER NOT NULL);
            """)
        self.ledger = self.open_ledger()
        self.ledger.register_binding(TARGET)

    def open_ledger(self, sign=None):
        return IntentLedger(
            self.db,
            sign=sign or self.sign,
            resolve_attempt=self.resolve_attempt,
            execute=self.execute,
            clock=lambda: self.now,
        )

    @staticmethod
    def sign(data):
        return hmac.new(SIGNING_KEY, data, hashlib.sha512).hexdigest()

    @staticmethod
    def resolve_attempt(conn, tool, args):
        return conn.execute("SELECT value FROM fixture_attempt").fetchone()[0]

    @staticmethod
    def execute(conn, tool, args, attempt):
        conn.execute("INSERT INTO fixture_write VALUES (?, ?)", (tool, attempt))
        if tool == CLAIM:
            return {"claim_receipt": CLAIM_RECEIPT}
        return {"handback_receipt": HANDBACK_RECEIPT, "commit_sha": "3" * 40,
                "artifact_digest": "4" * 64}

    def writes(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            return conn.execute("SELECT tool, attempt FROM fixture_write ORDER BY rowid").fetchall()

    def pre(self, call="native-A", *, binding=TARGET, tool=CLAIM, args=None, completed_at=None, deadline=None):
        self.ledger.record_pre(
            binding, call, tool, TASK if args is None else args,
            completed_at=self.now if completed_at is None else completed_at,
            deadline=self.now + 15 if deadline is None else deadline,
        )

    def receive(self, *, tool=CLAIM, args=None):
        return self.ledger.receive("kimiwork", tool, TASK if args is None else args)

    def post(self, intent, call="native-A", *, binding=TARGET, tool=CLAIM,
             args=None, completed_at=None, deadline=None):
        return self.ledger.record_post(
            binding, call, tool, TASK if args is None else args, json.dumps(intent),
            completed_at=self.now if completed_at is None else completed_at,
            deadline=self.now + 15 if deadline is None else deadline,
        )

    def decide(self, ticket, *, approve=True, displayed_digest=None, ledger=None):
        return (ledger or self.ledger).decide(
            ticket["intent_id"], ticket["nonce"],
            ticket["displayed_digest"] if displayed_digest is None else displayed_digest,
            approve=approve,
        )

    def pair(self, call="native-A", *, tool=CLAIM, args=None):
        self.pre(call, tool=tool, args=args)
        return self.post(self.receive(tool=tool, args=args), call, tool=tool, args=args)

    def assert_not_executed(self, operation):
        try:
            result = operation()
        except IntentError:
            return
        self.assertNotEqual("executed", result.get("receipt", {}).get("decision"))

    def test_stage_two_only_receives_intent_under_host_output_limit(self):
        self.pre()
        intent = self.receive()
        self.assertEqual("intent_id", next(iter(intent)))
        self.assertRegex(intent["intent_id"], r"^[a-f0-9]{64}$")
        self.assertLess(len(json.dumps(intent, separators=(",", ":")).encode("utf-8")), 512)
        self.assertNotIn("nonce", intent)
        self.assertEqual([], self.writes())
        result = self.ledger.read_result(TARGET, intent["intent_id"])
        self.assertEqual("received_unverified", result["status"])
        self.assertNotIn("receipt", result)
        self.assertNotIn("nonce", result)
        ticket = self.post(intent)
        self.assertEqual([], self.writes())
        self.assertEqual(
            "awaiting_human_approval", self.ledger.read_result(TARGET, intent["intent_id"])["status"]
        )
        terminal = self.decide(ticket)
        self.assertEqual("executed", terminal["receipt"]["decision"])
        self.assertEqual(terminal, self.ledger.read_result(TARGET, intent["intent_id"]))
        self.assertEqual([(CLAIM, 1)], self.writes())

    def test_both_write_tools_commit_only_after_approval(self):
        claim = self.decide(self.pair("native-claim"))
        self.assertEqual("executed", claim["receipt"]["decision"])
        args = {
            **TASK, "claimReceiptId": CLAIM_RECEIPT, "summary": "done", "artifacts": [],
        }
        handback = self.pair("native-handback", tool=SUBMIT, args=args)
        self.assertEqual([(CLAIM, 1)], self.writes())
        terminal = self.decide(handback)
        self.assertEqual("executed", terminal["receipt"]["decision"])
        self.assertEqual(CLAIM_RECEIPT, claim["receipt"]["claim_receipt"])
        self.assertEqual(HANDBACK_RECEIPT, terminal["receipt"]["handback_receipt"])
        self.assertEqual("3" * 40, terminal["receipt"]["commit_sha"])
        self.assertEqual("4" * 64, terminal["receipt"]["artifact_digest"])
        self.assertEqual([(CLAIM, 1), (SUBMIT, 1)], self.writes())

    def test_wrong_session_identical_args_arrive_first(self):
        self.pre()
        with self.assertRaises(IntentError):
            self.pre("native-wrong", binding=WRONG)
        intercepted = self.receive()
        with self.assertRaises(IntentError):
            self.post(intercepted, "native-wrong", binding=WRONG)
        self.assertEqual([], self.writes())
        legit = self.receive()
        self.assertNotEqual(intercepted["intent_id"], legit["intent_id"])
        self.assertEqual("executed", self.decide(self.post(legit))["receipt"]["decision"])
        self.assertEqual([(CLAIM, 1)], self.writes())

    def test_same_session_without_pre_identical_args_arrives_first(self):
        self.pre()
        unpaired = self.receive()
        with self.assertRaises(IntentError):
            self.post(unpaired, "native-no-pre")
        with self.assertRaises(IntentError):
            self.pre("native-no-pre")
        self.assertEqual([], self.writes())
        self.assertEqual("executed", self.decide(self.post(self.receive()))["receipt"]["decision"])
        self.assertEqual([(CLAIM, 1)], self.writes())

    def test_two_legitimate_identical_calls_arrive_reversed(self):
        self.pre("native-A")
        self.pre("native-B")
        for call in ("native-B", "native-A"):
            intent = self.receive()
            terminal = self.decide(self.post(intent, call))
            self.assertEqual(call, terminal["receipt"]["tool_call_id"])
            self.assertEqual(intent["intent_id"], terminal["receipt"]["intent_id"])
        self.assertEqual([(CLAIM, 1), (CLAIM, 1)], self.writes())

    def test_late_pre_after_received_intent_cannot_pair(self):
        intent = self.receive()
        self.pre()
        with self.assertRaises(IntentError):
            self.post(intent)
        self.assertEqual([], self.writes())

    def test_pre_deadline_observation_and_remaining_ttl(self):
        with self.assertRaises(IntentError):
            self.pre("native-missed", completed_at=self.now, deadline=self.now - 1)
        self.pre()
        self.now += 60.1
        with self.assertRaises(IntentError):
            self.post(self.receive())
        self.assertEqual([], self.writes())

    def test_late_post_and_failure_deny_without_affecting_another_pre(self):
        self.pre("native-expiring")
        expired = self.receive()
        self.pre("native-live")
        self.pre("native-error")
        unsuccessful = self.receive()
        self.ledger.record_failure(TARGET, "native-error")
        with self.assertRaises(IntentError):
            self.post(unsuccessful, "native-error")
        self.now += 10.1
        with self.assertRaises(IntentError):
            self.post(expired, "native-expiring")
        self.assertEqual([], self.writes())
        self.assertEqual(
            "executed", self.decide(self.post(self.receive(), "native-live"))["receipt"]["decision"]
        )

    def test_missing_post_never_executes_or_exposes_a_proof(self):
        self.pre()
        intent = self.receive()
        self.now += 10.1
        self.assert_not_executed(lambda: self.ledger.read_result(TARGET, intent["intent_id"]))
        self.assertEqual([], self.writes())

    def test_stale_epoch_rejects_pre_post_approval_and_read(self):
        ticket = self.pair("native-paired")
        self.pre("native-unpaired")
        intent = self.receive()
        new = Binding("kimiwork", 2, TARGET.session_digest)
        self.ledger.register_binding(new)
        with self.assertRaises(IntentError):
            self.pre("native-stale")
        with self.assertRaises(IntentError):
            self.post(intent, "native-unpaired")
        self.assert_not_executed(lambda: self.decide(ticket))
        with self.assertRaises(IntentError):
            self.ledger.read_result(TARGET, ticket["intent_id"])
        self.assertEqual([], self.writes())
        self.pre("native-fresh", binding=new)
        result = self.decide(self.post(self.receive(), "native-fresh", binding=new))
        self.assertEqual("executed", result["receipt"]["decision"])
        self.assertEqual([(CLAIM, 1)], self.writes())

    def test_replay_tool_call_intent_and_nonce_cannot_add_writes(self):
        original = self.pair()
        after = self.decide(original)
        with self.assertRaises(IntentError):
            self.pre()
        with self.assertRaises(IntentError):
            self.post(self.receive())
        self.pre("native-B")
        with self.assertRaises(IntentError):
            self.post({"intent_id": original["intent_id"]}, "native-B")
        self.assert_not_executed(lambda: self.decide(original))
        self.assertEqual(after, self.ledger.read_result(TARGET, original["intent_id"]))
        self.assertEqual([(CLAIM, 1)], self.writes())

    def test_transport_retry_creates_two_unverified_intents_one_post(self):
        self.pre()
        interrupted = self.receive()
        delivered = self.receive()
        self.assertNotEqual(interrupted["intent_id"], delivered["intent_id"])
        self.assertEqual([], self.writes())
        terminal = self.decide(self.post(delivered))
        self.assertEqual(delivered["intent_id"], terminal["receipt"]["intent_id"])
        with self.assertRaises(IntentError):
            self.post(interrupted)
        self.assertEqual([(CLAIM, 1)], self.writes())

    def test_changed_arguments_and_malformed_output_do_not_consume_legitimate_record(self):
        self.pre()
        changed = self.receive(args={"taskId": "T-CHANGED"})
        with self.assertRaises(IntentError):
            self.post(changed)
        with self.assertRaises(IntentError):
            self.ledger.record_post(
                TARGET, "native-A", CLAIM, TASK, "untrusted text before JSON",
                completed_at=self.now, deadline=self.now + 15,
            )
        self.assertEqual([], self.writes())
        result = self.decide(self.post(self.receive()))
        self.assertEqual("executed", result["receipt"]["decision"])
        self.assertEqual([(CLAIM, 1)], self.writes())

    def test_duplicate_json_key_is_rejected_without_consuming_pre(self):
        self.pre()
        intent = self.receive()
        raw = json.dumps(intent)
        duplicate = '{"intent_id":' + json.dumps(intent["intent_id"]) + "," + raw[1:]
        with self.assertRaises(IntentError):
            self.ledger.record_post(
                TARGET, "native-A", CLAIM, TASK, duplicate,
                completed_at=self.now, deadline=self.now + 15,
            )
        self.assertEqual([], self.writes())
        approved = self.decide(self.post(intent))
        self.assertEqual("executed", approved["receipt"]["decision"])

    def test_failure_after_pairing_aborts_pending_approval(self):
        ticket = self.pair()
        self.ledger.record_failure(TARGET, "native-A")
        result = self.ledger.read_result(TARGET, ticket["intent_id"])
        self.assertEqual("rejected", result["receipt"]["decision"])
        self.assertEqual("host_tool_failed", result["receipt"]["reason_code"])
        self.assert_not_executed(lambda: self.decide(ticket))
        self.assertEqual([], self.writes())

    def test_terminal_signature_covers_binding_attempt_and_result(self):
        approved = self.decide(self.pair())
        signature = approved["signature"]
        receipt = approved["receipt"]
        self.assertEqual(signature, self.sign(receipt_bytes(receipt)))
        for key, value in (
            ("session_digest", WRONG.session_digest), ("attempt_id", 2), ("decision", "denied")
        ):
            with self.subTest(field=key):
                self.assertNotEqual(signature, self.sign(receipt_bytes({**receipt, key: value})))

    def test_approval_display_binding_and_wrong_scope(self):
        ticket = self.pair()
        self.assert_not_executed(lambda: self.decide(ticket, displayed_digest="0" * 64))
        self.assert_not_executed(lambda: self.decide(ticket, approve="false"))
        self.assertEqual([], self.writes())
        with self.assertRaises(IntentError):
            self.ledger.read_result(WRONG, ticket["intent_id"])
        with self.assertRaises(IntentError):
            self.ledger.read_result(Binding("other", 1, TARGET.session_digest), ticket["intent_id"])
        self.assertEqual("executed", self.decide(ticket)["receipt"]["decision"])
        with self.assertRaises(IntentError):
            self.ledger.read_result(WRONG, ticket["intent_id"])

    def test_approval_rejects_attempt_change_and_expired_and_denied(self):
        stale = self.pair("native-stale-attempt")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE fixture_attempt SET value=2")
        self.assert_not_executed(lambda: self.decide(stale))
        expired = self.pair("native-approval-timeout")
        self.now += 150.1
        self.assert_not_executed(lambda: self.decide(expired))
        denied = self.decide(self.pair("native-human-denial"), approve=False)
        self.assertEqual("denied", denied["receipt"]["decision"])
        self.assertEqual([], self.writes())

    def test_concurrent_approval_by_independent_connections_writes_once(self):
        ticket = self.pair()
        workers = [self.open_ledger() for _ in range(4)]
        barrier = Barrier(len(workers))

        def approve(ledger):
            barrier.wait(timeout=5)
            return self.assert_not_executed_or_readback(ticket, ledger)

        with ThreadPoolExecutor(max_workers=len(workers)) as pool:
            list(pool.map(approve, workers))
        self.assertEqual([(CLAIM, 1)], self.writes())
        self.assertEqual(
            "executed", self.ledger.read_result(TARGET, ticket["intent_id"])["receipt"]["decision"]
        )

    def assert_not_executed_or_readback(self, ticket, ledger):
        try:
            ledger.decide(
                ticket["intent_id"], ticket["nonce"], ticket["displayed_digest"], approve=True
            )
        except IntentError:
            pass

    def test_boolean_binding_and_resolver_fail_closed(self):
        bool_epoch = Binding(TARGET.endpoint, True, TARGET.session_digest)
        with self.assertRaises(IntentError):
            self.pre("native-bool", binding=bool_epoch)
        ticket = self.pair()
        with self.assertRaises(IntentError):
            self.ledger.read_result(bool_epoch, ticket["intent_id"])
        confused = self.open_ledger()
        confused.resolve_attempt = lambda *_: True
        self.assert_not_executed(lambda: self.decide(ticket, ledger=confused))
        self.assertEqual([], self.writes())

    def test_late_failure_preserves_paired_and_executed_history(self):
        ticket = self.pair()
        before = self.decide(ticket)
        try:
            self.ledger.record_failure(TARGET, "native-A")
        except IntentError:
            pass
        with closing(sqlite3.connect(self.db)) as conn:
            proof = conn.execute(
                "SELECT state FROM kwi_pre WHERE endpoint=? AND call_id=?",
                (TARGET.endpoint, "native-A"),
            ).fetchone()
        self.assertEqual(("paired",), proof)
        self.assertEqual(before, self.ledger.read_result(TARGET, ticket["intent_id"]))
        self.assertEqual([(CLAIM, 1)], self.writes())

    def test_blank_signature_rolls_back(self):
        ticket = self.pair()
        with self.assertRaises(IntentError):
            self.decide(ticket, ledger=self.open_ledger(sign=lambda _: ""))
        self.assertEqual([], self.writes())
        self.assertEqual("executed", self.decide(ticket)["receipt"]["decision"])

    def test_expired_post_completion_does_not_pair(self):
        self.pre()
        intent = self.receive()
        with self.assertRaises(IntentError):
            self.post(intent, completed_at=self.now, deadline=self.now)
        self.assertEqual([], self.writes())
        self.assertEqual(
            "received_unverified", self.ledger.read_result(TARGET, intent["intent_id"])["status"]
        )

    def test_signing_failure_cannot_leave_business_write(self):
        ticket = self.pair()

        def fail(_):
            raise OSError("synthetic signer unavailable")

        with self.assertRaises((OSError, IntentError)):
            self.decide(ticket, ledger=self.open_ledger(sign=fail))
        self.assertEqual([], self.writes())
        self.assertEqual("executed", self.decide(ticket)["receipt"]["decision"])
        self.assertEqual([(CLAIM, 1)], self.writes())


if __name__ == "__main__":
    unittest.main()
