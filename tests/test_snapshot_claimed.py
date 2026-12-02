"""Murphy's Law unit tests for persisted-claim anchored `claimed` receipt projection."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))
sys.path.insert(0, str(IMPL / "tests"))

from test_round8 import make_service  # noqa: E402
from trisession.core import utcnow  # noqa: E402
from trisession.snapshot import build_snapshot  # noqa: E402


class SnapshotClaimedProjectionTest(unittest.TestCase):
    def _create_dispatched_task(self, root: Path):
        service = make_service(root / "state")
        task_id = service.create_task(title="Claimed projection test")["task"]["task_id"]
        service.dispatch(task_id=task_id)
        return service, task_id

    def test_write_state_writing_without_claim_receipt_never_emits_claimed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task_id = self._create_dispatched_task(Path(raw))
            with service.store.connect() as conn:
                conn.execute(
                    "UPDATE attempts SET state='claimed', write_state='writing' WHERE task_id=? AND role='dsh' AND attempt_no='1'",
                    (task_id,),
                )
                conn.commit()
            snap = build_snapshot(service, task_id)
            dsh = next(a for a in snap["agents"] if a["id"] == "dsh")
            self.assertEqual([r for r in dsh["receipts"] if r["kind"] == "claimed"], [])

    def test_non_accepted_or_mismatched_attempt_claim_does_not_emit_claimed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task_id = self._create_dispatched_task(Path(raw))
            with service.store.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO receipts (
                        receipt_id, task_id, role, attempt_no, kind,
                        payload_sha256, content_sha256, detail,
                        assertions_json, evidence_json, artifacts_json,
                        refs, state, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', '[]', '{}', ?, ?)
                    """,
                    ("CLM-11111111111111111111", task_id, "dsh", "1", "claim", "a" * 64, "", "rejected claim", "rejected", utcnow()),
                )
                conn.execute(
                    """
                    INSERT INTO receipts (
                        receipt_id, task_id, role, attempt_no, kind,
                        payload_sha256, content_sha256, detail,
                        assertions_json, evidence_json, artifacts_json,
                        refs, state, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', '[]', '{}', ?, ?)
                    """,
                    ("CLM-22222222222222222222", task_id, "dsh", "2", "claim", "b" * 64, "", "wrong attempt", "accepted", utcnow()),
                )
                conn.commit()
            snap = build_snapshot(service, task_id)
            dsh = next(a for a in snap["agents"] if a["id"] == "dsh")
            self.assertEqual([r for r in dsh["receipts"] if r["kind"] == "claimed"], [])
            # Existing delivered progress receipt must remain intact.
            self.assertEqual([r["kind"] for r in dsh["receipts"]], ["progress"])

    def test_claim_activating_does_not_emit_claimed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task_id = self._create_dispatched_task(Path(raw))
            with service.store.connect() as conn:
                conn.execute(
                    "UPDATE attempts SET state='claim_activating', write_state='unknown' WHERE task_id=? AND role='dsh' AND attempt_no='1'",
                    (task_id,),
                )
                conn.execute(
                    """
                    INSERT INTO receipts (
                        receipt_id, task_id, role, attempt_no, kind,
                        payload_sha256, content_sha256, detail,
                        assertions_json, evidence_json, artifacts_json,
                        refs, state, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', '[]', '{}', ?, ?)
                    """,
                    ("CLM-33333333333333333333", task_id, "dsh", "1", "claim", "c" * 64, "", "activating", "accepted", utcnow()),
                )
                conn.commit()
            snap = build_snapshot(service, task_id)
            dsh = next(a for a in snap["agents"] if a["id"] == "dsh")
            self.assertEqual([r for r in dsh["receipts"] if r["kind"] == "claimed"], [])

    def test_persisted_claim_receipt_emits_once_with_dedup_and_r8_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, task_id = self._create_dispatched_task(Path(raw))
            raw_clm_1 = "CLM-aaaaaaaaaaaaaaaaaaaa"
            raw_clm_2 = "CLM-bbbbbbbbbbbbbbbbbbbb"
            with service.store.connect() as conn:
                conn.execute(
                    "UPDATE attempts SET state='claimed', write_state='writing' WHERE task_id=? AND role='dsh' AND attempt_no='1'",
                    (task_id,),
                )
                for rid in (raw_clm_1, raw_clm_2):
                    conn.execute(
                        """
                        INSERT INTO receipts (
                            receipt_id, task_id, role, attempt_no, kind,
                            payload_sha256, content_sha256, detail,
                            assertions_json, evidence_json, artifacts_json,
                            refs, state, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', '[]', '[]', '{}', ?, ?)
                        """,
                        (rid, task_id, "dsh", "1", "claim", "d" * 64, "", "SECRET_SUMMARY_DO_NOT_EXPOSE", "accepted", utcnow()),
                    )
                conn.commit()

            snap = build_snapshot(service, task_id)
            dsh = next(a for a in snap["agents"] if a["id"] == "dsh")
            claimed = [r for r in dsh["receipts"] if r["kind"] == "claimed"]
            self.assertEqual(len(claimed), 1)
            self.assertRegex(claimed[0]["publicRef"], r"^RCP-[0-9A-F]{8}$")
            self.assertRegex(claimed[0]["attemptId"], r"^ATT-[0-9A-F]{8}$")

            dumped = json.dumps(snap, ensure_ascii=False)
            self.assertNotIn(raw_clm_1, dumped)
            self.assertNotIn(raw_clm_2, dumped)
            self.assertNotIn(task_id, dumped)
            self.assertNotIn("SECRET_SUMMARY_DO_NOT_EXPOSE", dumped)


if __name__ == "__main__":
    unittest.main(verbosity=2)
