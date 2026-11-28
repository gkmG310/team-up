"""P0-02/P0-03: active claim cannot be rebound; inbox is frozen-target and attempt scoped."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from test_mcp import make_service, make_task, write_registration
from trisession.core import DomainError


def endpoint(config: Path, *, host="kimi-work-desktop", session="kw1"):
    return {
        "endpointId": "kimiwork", "hostType": "kimi-work", "sessionKey": "kimiwork",
        "host": host, "workspace": "pilot-workspace", "sessionId": session,
        "roots": [str(config)],
    }


class RepairBindingMessageTest(unittest.TestCase):
    def test_message_call_identity_distinguishes_equal_text_and_rejects_changed_replay(self):
        with tempfile.TemporaryDirectory() as raw:
            service, _, task, ep, _ = self._setup(Path(raw))
            def send(call, body="same"):
                return service.send_mcp_message(endpoint=ep, task_id=task, to_role="codex",
                                                kind="question", body=body, _verified_call_id=call)
            first = send("a" * 64)
            replay = send("a" * 64)
            second = send("b" * 64)
            self.assertTrue(replay["duplicate"])
            self.assertEqual(first["message"]["msg_id"], replay["message"]["msg_id"])
            self.assertNotEqual(first["message"]["msg_id"], second["message"]["msg_id"])
            with self.assertRaises(DomainError) as err:
                send("a" * 64, "changed")
            self.assertEqual(err.exception.code, "message_conflict")
            self.assertEqual(len(service.store.rows("messages", task_id=task)), 2)

    def _setup(self, root: Path):
        config = root / "config"
        write_registration(config)
        service = make_service(root, config)
        task = make_task(service)
        ep = endpoint(config)
        claimed = service.claim_mcp_task(endpoint=ep, task_id=task)
        return service, config, task, ep, claimed

    def _rebind(self, service):
        evidence = {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
                    "host_version": "v", "host": "new-host", "session_id": "new-session",
                    "verified": True}
        return service.bind(role="kimiwork", host="new-host", session_id="new-session",
                            account="a", workspace="pilot-workspace", host_version="v",
                            transport="mcp-claim", harness="kimi-work",
                            evidence=evidence, verified=True)

    def test_active_claim_rejects_rebind_and_keeps_old_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            service, _, task, ep, claimed = self._setup(Path(raw))
            old_binding = service.binding("kimiwork")
            with self.assertRaises(DomainError) as ctx:
                self._rebind(service)
            self.assertEqual(ctx.exception.code, "claim_active_owner")
            self.assertEqual(service.binding("kimiwork"), old_binding)
            self.assertEqual(service.claim_mcp_task(endpoint=ep, task_id=task)["claimReceiptId"],
                             claimed["claimReceiptId"])

    def test_two_commit_orders_between_bind_and_claim(self) -> None:
        for claim_first in (True, False):
            with self.subTest(claim_first=claim_first), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                config = root / "config"
                write_registration(config)
                service = make_service(root, config)
                task = make_task(service)
                # Separate service instances acquire the same OS-backed state lock.
                from trisession.core import Service
                competing = Service(root, service.adapters, source="synthetic")
                started = Event()

                def second():
                    started.set()
                    if claim_first:
                        return self._rebind(competing)
                    return competing.claim_mcp_task(endpoint=endpoint(config), task_id=task)

                with ThreadPoolExecutor(max_workers=1) as workers:
                    with service.store.lock():
                        future = workers.submit(second)
                        self.assertTrue(started.wait(2))
                        if claim_first:
                            service.claim_mcp_task(endpoint=endpoint(config), task_id=task)
                        else:
                            self._rebind(service)
                    with self.assertRaises(DomainError) as ctx:
                        future.result(timeout=5)
                self.assertEqual(ctx.exception.code, "claim_active_owner" if claim_first
                                 else "mcp_host_mismatch")
                if not claim_first:
                    service.claim_mcp_task(endpoint=endpoint(config, host="new-host",
                                                             session="new-session"), task_id=task)
                attempts = service.store.rows("attempts", task_id=task, role="kimi-work")
                self.assertEqual(len(attempts), 1)
                self.assertEqual(attempts[0]["target_session_id"],
                                 "kw1" if claim_first else "new-session")

    def test_safe_rebind_keeps_receipt_and_scopes_inbox(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            service, config, task, old, first = self._setup(root)
            note = root / "fixture.md"
            note.write_text("fixture", encoding="utf-8")
            old["roots"] = [str(root)]
            sent = service.send_message(task_id=task, from_role="codex",
                                        to_role="kimi-work", kind="question", body="旧目标问题")
            self.assertTrue(sent["ok"], sent)
            self.assertEqual(len(service.read_mcp_inbox(endpoint=old, task_id=task)), 1)
            submitted = service.submit_mcp_result(
                endpoint=old, task_id=task, claim_receipt_id=first["claimReceiptId"],
                summary="done", assertions=[{"name": "done", "passed": True}],
                evidence=[{"path": str(note)}], artifacts=[{"path": str(note)}],
            )
            self.assertTrue(submitted["ok"], submitted)
            receipt = submitted["receipt"]
            with self.assertRaises(DomainError) as lock_err:
                self._rebind(service)
            self.assertEqual(lock_err.exception.code, "claim_active_owner")
            service.adapters.synthetic("kimiwork").mark_stopped(task, 1)
            service.stop_confirm(task_id=task, role="kimi-work", attempt_no=1,
                                 evidence="safe-rebind-stop", children_stopped=True,
                                 children_evidence="safe-rebind-child", actor="codex")
            self.assertTrue(self._rebind(service)["ok"])
            new = endpoint(config, host="new-host", session="new-session")
            new.update(endpointId="kimiwork-new", roots=[str(root)])
            self.assertEqual(service.list_mcp_tasks(endpoint=new)[0]["claimReceiptId"], "")
            second = service.claim_mcp_task(endpoint=new, task_id=task)
            self.assertEqual(second["attempt"], 2)
            self.assertEqual(service.store.row("receipts", receipt_id=receipt["receipt_id"]), receipt)
            self.assertEqual(service.read_mcp_inbox(endpoint=new, task_id=task, include_archived=True), [])
            self.assertEqual(service.read_mcp_inbox(endpoint=new, include_archived=True), [])
            with self.assertRaises(DomainError):
                service.send_mcp_message(endpoint=new, task_id=task, to_role="codex", kind="answer",
                                         body="answer", reply_to=sent["message"]["msg_id"])
            with self.assertRaises(DomainError):
                service.read_mcp_inbox(endpoint=old)
            completed = service.submit_mcp_result(
                endpoint=new, task_id=task, claim_receipt_id=second["claimReceiptId"],
                summary="done", assertions=[{"name": "done", "passed": True}],
                evidence=[{"path": str(note)}], artifacts=[{"path": str(note)}],
            )
            self.assertTrue(completed["ok"], completed)


    def test_account_change_does_not_reuse_same_endpoint_claim(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            service, _, task, ep, first = self._setup(root)
            note = root / "fixture.md"
            note.write_text("fixture", encoding="utf-8")
            ep["roots"] = [str(root)]
            result = service.submit_mcp_result(
                endpoint=ep, task_id=task, claim_receipt_id=first["claimReceiptId"],
                summary="done", assertions=[{"name": "done", "passed": True}],
                evidence=[{"path": str(note)}], artifacts=[{"path": str(note)}])
            self.assertTrue(result["ok"])
            service.adapters.synthetic("kimiwork").mark_stopped(task, 1)
            service.stop_confirm(task_id=task, role="kimi-work", attempt_no=1,
                                 evidence="acct-rebind-stop", children_stopped=True,
                                 children_evidence="acct-rebind-child", actor="codex")
            self.assertTrue(service.bind(
                role="kimiwork", host=ep["host"], session_id=ep["sessionId"],
                account="different-account", workspace=ep["workspace"], host_version="v",
                transport="mcp-claim", harness="kimi-work", verified=True,
                evidence={"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
                          "host_version": "v", "host": ep["host"], "session_id": ep["sessionId"]})["ok"])
            self.assertEqual(service.list_mcp_tasks(endpoint=ep)[0]["claimReceiptId"], "")
            self.assertEqual(service.claim_mcp_task(endpoint=ep, task_id=task)["attempt"], 2)


if __name__ == "__main__":
    unittest.main()
