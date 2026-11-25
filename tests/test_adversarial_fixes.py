"""对抗性审查确认问题的回归：取消门控、取消期间派工、草稿交回、换绑留档、证据实算。"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))

from trisession.adapters import build_registry  # noqa: E402
from trisession.core import DomainError, Service  # noqa: E402

EVIDENCE = IMPL / "tests" / "_adversarial_evidence.log"
EVIDENCE.write_text("adversarial-evidence", encoding="utf-8")
EVIDENCE_SHA = hashlib.sha256(EVIDENCE.read_bytes()).hexdigest()
ARTIFACT = IMPL / "tests" / "_adversarial_artifact.bin"
ARTIFACT.write_bytes(b"adversarial-artifact")
ARTIFACT_SHA = hashlib.sha256(ARTIFACT.read_bytes()).hexdigest()


def evidence_payload(session_id: str, host: str) -> dict:
    return {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
            "host_version": "fixture", "host": host, "session_id": session_id, "verified": True}


def make_service(root: Path) -> Service:
    service = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
    service.bind(role="codex", host="codex-desktop", session_id="c1", account="a",
                 workspace="w", host_version="v", transport="self", actor="codex")
    for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
        service.bind(role=role, host=host, session_id=sid, account="a", workspace="w",
                     host_version="v", transport="synthetic",
                     evidence=evidence_payload(sid, host), verified=True, actor="codex")
    return service


def handback(service: Service, task: str, role: str, state: str = "final") -> dict:
    return service.handback(
        task_id=task, role=role, attempt_no=1, handback_state=state, summary="交回",
        assertions=[{"name": "a", "passed": True}],
        evidence=[{"path": str(EVIDENCE), "sha256": EVIDENCE_SHA}],
        artifacts=[{"name": "a.bin", "path": str(ARTIFACT), "sha256": ARTIFACT_SHA}],
        run_no=1)


class CancelGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = make_service(Path(self.tmp.name))
        self.task = self.service.create_task(title="取消门控")["task"]["task_id"]
        self.service.dispatch(task_id=self.task, roles=["dsh"])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_handed_back_attempt_cannot_release_without_stop(self) -> None:
        handback(self.service, self.task, "dsh")
        self.service.cancel_request(task_id=self.task)
        with self.assertRaises(DomainError) as ctx:
            self.service.cancel_confirm(task_id=self.task)
        self.assertEqual(ctx.exception.code, "cancel_stop_unconfirmed")
        with self.assertRaises(DomainError):
            self.service.cancel_stop(task_id=self.task, role="dsh", evidence="未带子任务确认")
        self.service.adapters.synthetic("dsh").mark_stopped(self.task, 1)
        stopped = self.service.cancel_stop(task_id=self.task, role="dsh", evidence="进程已退出",
                                           children_stopped=True,
                                           children_evidence="子任务已退出")
        self.assertTrue(stopped["ok"])
        confirmed = self.service.cancel_confirm(task_id=self.task)
        self.assertTrue(confirmed["applied"])
        self.assertEqual(self.service.task(self.task)["status"], "cancelled")

    def test_dispatch_rejected_during_cancel_request(self) -> None:
        self.service.cancel_request(task_id=self.task)
        with self.assertRaises(DomainError) as ctx:
            self.service.dispatch(task_id=self.task, roles=["kimi"])
        self.assertEqual(ctx.exception.code, "task_closed")
        self.assertEqual(self.service.task(self.task)["status"], "cancel_requested")


class ReviewGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = make_service(Path(self.tmp.name))
        self.task = self.service.create_task(title="评审门控")["task"]["task_id"]
        self.service.dispatch(task_id=self.task, roles=["dsh"])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_draft_handback_cannot_be_reviewed(self) -> None:
        handback(self.service, self.task, "dsh", state="draft")
        receipt = next(r for r in self.service.store.rows("receipts", task_id=self.task, role="dsh")
                       if r["kind"] == "handback")
        with self.assertRaises(DomainError) as ctx:
            self.service.review(task_id=self.task, role="dsh", decision="accept",
                                attempt_no=1, handback_id=receipt["receipt_id"])
        self.assertIn(ctx.exception.code, ("not_awaiting_review", "handback_not_final"))

    def test_rebind_preserves_old_receipts_and_blocks_old_acceptance(self) -> None:
        handback(self.service, self.task, "dsh")
        receipt = self.service._latest_receipt(self.task, "dsh", "handback", "accepted")
        self.service.review(task_id=self.task, role="dsh", decision="accept",
                            attempt_no=1, handback_id=receipt["receipt_id"])
        with self.assertRaises(DomainError) as lock_err:
            self.service.bind(role="dsh", host="dsh-desktop", session_id="d2", account="a",
                              workspace="w", host_version="v", transport="synthetic",
                              evidence=evidence_payload("d2", "dsh-desktop"), verified=True,
                              actor="codex")
        self.assertEqual(lock_err.exception.code, "claim_active_owner")
        self.service.adapters.synthetic("dsh").mark_stopped(self.task, 1)
        self.service.stop_confirm(task_id=self.task, role="dsh", attempt_no=1,
                                  evidence="rebind-stop", children_stopped=True,
                                  children_evidence="rebind-child-stop", actor="codex")
        self.service.bind(role="dsh", host="dsh-desktop", session_id="d2", account="a",
                          workspace="w", host_version="v", transport="synthetic",
                          evidence=evidence_payload("d2", "dsh-desktop"), verified=True,
                          actor="codex")
        branch = self.service.branch(self.task, "dsh")
        self.assertEqual(branch["status"], "rework")
        self.assertEqual(branch["review_state"], "pending")
        old = self.service.binding("dsh")
        self.assertEqual(old["session_id"], "d2")
        self.assertEqual(self.service.store.row("receipts", receipt_id=receipt["receipt_id"]), receipt)
        with self.assertRaises(DomainError):
            self.service.review(task_id=self.task, role="dsh", decision="accept",
                                attempt_no=1, handback_id=receipt["receipt_id"])
        with self.assertRaises(DomainError):
            self.service.accept_task(task_id=self.task)


class EvidenceStrictnessTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = make_service(Path(self.tmp.name))
        self.task = self.service.create_task(title="证据门控")["task"]["task_id"]
        self.service.dispatch(task_id=self.task, roles=["dsh"])

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_artifact_without_path_is_needs_verification(self) -> None:
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(
                task_id=self.task, role="dsh", attempt_no=1, handback_state="final",
                summary="幽灵工件",
                assertions=[{"name": "a", "passed": True}],
                evidence=[{"path": str(EVIDENCE), "sha256": EVIDENCE_SHA}],
                artifacts=[{"name": "ghost.bin", "sha256": "b" * 64}], run_no=1)
        self.assertEqual(ctx.exception.code, "needs_verification")
        self.assertTrue(any("工件缺少路径" in gap for gap in ctx.exception.gaps))

    def test_evidence_without_path_is_needs_verification(self) -> None:
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(
                task_id=self.task, role="dsh", attempt_no=1, handback_state="final",
                summary="幽灵证据",
                assertions=[{"name": "a", "passed": True}],
                evidence=[{"sha256": "c" * 64}],
                artifacts=[{"name": "a.bin", "path": str(ARTIFACT), "sha256": ARTIFACT_SHA}],
                run_no=1)
        self.assertEqual(ctx.exception.code, "needs_verification")

    def test_failed_assertion_blocks_acceptance(self) -> None:
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(
                task_id=self.task, role="dsh", attempt_no=1, handback_state="final",
                summary="断言失败",
                assertions=[{"name": "must-fail", "passed": False}],
                evidence=[{"path": str(EVIDENCE), "sha256": EVIDENCE_SHA}],
                artifacts=[{"name": "a.bin", "path": str(ARTIFACT), "sha256": ARTIFACT_SHA}],
                run_no=1)
        self.assertEqual(ctx.exception.code, "needs_verification")


class CandidateConfigTest(unittest.TestCase):
    def test_commit_only_candidate_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            with self.assertRaises(DomainError) as ctx:
                service.create_task(title="只冻结 commit",
                                    candidate={"commit": "only-commit"})
            self.assertEqual(ctx.exception.code, "incomplete_candidate")

    def test_real_source_with_synthetic_cli_mode_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd = [sys.executable, "-m", "trisession.cli", "--state-dir", tmp,
                   "--source", "real", "--mode", "synthetic", "task", "create",
                   "--title", "混合模式"]
            env = {"PYTHONPATH": str(IMPL / "src"), "PYTHONIOENCODING": "utf-8",
                   "PYTHONDONTWRITEBYTECODE": "1"}
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                  env={**env}, cwd=str(IMPL))
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("real_requires_native", proc.stdout)


class ReadOnlyStartupTest(unittest.TestCase):
    def test_window_check_does_not_create_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "state"
            cmd = [sys.executable, "-m", "trisession.cli", "--state-dir", str(target),
                   "--source", "synthetic", "window-check"]
            env = {"PYTHONPATH": str(IMPL / "src"), "PYTHONIOENCODING": "utf-8",
                   "PYTHONDONTWRITEBYTECODE": "1"}
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                                  env={**env}, cwd=str(IMPL))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertFalse(target.exists(), "只读命令不应创建状态目录或数据库")


class PlanAndSnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.service = make_service(Path(self.tmp.name))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_fourth_participant_blocked_still_projects(self) -> None:
        from trisession.snapshot import build_snapshot

        plan = [
            {"participant": "codex", "harness": "codex", "session": "codex"},
            {"participant": "dsh", "harness": "dsh", "session": "dsh"},
            {"participant": "extra", "harness": "synthetic-extra", "session": "extra"},
        ]
        task = self.service.create_task(title="第四端未绑定", plan=plan)["task"]["task_id"]
        dispatched = self.service.dispatch(task_id=task)
        self.assertFalse(dispatched["ok"])
        snapshot = build_snapshot(self.service, task)
        self.assertEqual(len(snapshot["agents"]), 3)
        extra = next(agent for agent in snapshot["agents"] if agent.get("name") == "extra")
        self.assertTrue(extra["assignment"]["currentAttemptId"].startswith(("ATT-", "TASK-")))

    def test_duplicate_session_plan_rejected(self) -> None:
        plan = [
            {"participant": "codex", "harness": "codex", "session": "codex"},
            {"participant": "dsh", "harness": "dsh", "session": "dsh"},
            {"participant": "kimi", "harness": "kimi", "session": "dsh"},
        ]
        with self.assertRaises(DomainError) as ctx:
            self.service.create_task(title="重复会话", plan=plan)
        self.assertEqual(ctx.exception.code, "bad_plan")

    def test_harness_plan_binding_mismatch_rejected(self) -> None:
        self.service.bind(role="extra", host="x", session_id="x1", account="a",
                          workspace="w", host_version="v", transport="synthetic",
                          harness="synthetic-extra",
                          evidence=evidence_payload("x1", "x"), verified=True, actor="codex")
        plan = [
            {"participant": "codex", "harness": "codex", "session": "codex"},
            {"participant": "extra", "harness": "dsh", "session": "extra"},
        ]
        with self.assertRaises(DomainError) as ctx:
            self.service.create_task(title="Harness 不一致", plan=plan)
        self.assertEqual(ctx.exception.code, "bad_plan")

    def test_readonly_scope_rejects_write_artifacts(self) -> None:
        task = self.service.create_task(title="只读职责", plan=[
            {"participant": "codex", "harness": "codex", "session": "codex"},
            {"participant": "dsh", "harness": "dsh", "session": "dsh",
             "task_role": "隔离验证", "write_scope": "scope:readonly"},
        ])["task"]["task_id"]
        self.service.dispatch(task_id=task, roles=["dsh"])
        with self.assertRaises(DomainError) as ctx:
            handback(self.service, task, "dsh")
        self.assertEqual(ctx.exception.code, "needs_verification")
        self.assertTrue(any("只读职责" in gap for gap in ctx.exception.gaps))


class RebindAcceptedTest(unittest.TestCase):
    def test_rebind_after_accept_preserves_completed_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = make_service(Path(tmp))
            task = service.create_task(title="已验收换绑")["task"]["task_id"]
            for role in ("codex", "dsh", "kimi"):
                service.dispatch(task_id=task, roles=[role])
                receipt = handback(service, task, role)["receipt"]
                service.review(task_id=task, role=role, decision="accept",
                               attempt_no=1, handback_id=receipt["receipt_id"])
            self.assertTrue(service.accept_task(task_id=task)["applied"])
            with self.assertRaises(DomainError) as lock_err:
                service.bind(role="dsh", host="dsh-desktop", session_id="d2", account="a",
                             workspace="w", host_version="v", transport="synthetic",
                             evidence=evidence_payload("d2", "dsh-desktop"), verified=True,
                             actor="codex")
            self.assertEqual(lock_err.exception.code, "claim_active_owner")
            service.adapters.synthetic("dsh").mark_stopped(task, 1)
            service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                 evidence="post-accept-rebind-stop", children_stopped=True,
                                 children_evidence="post-accept-rebind-child", actor="codex")
            history = service.store.rows("receipts", task_id=task)
            service.bind(role="dsh", host="dsh-desktop", session_id="d2", account="a",
                         workspace="w", host_version="v", transport="synthetic",
                         evidence=evidence_payload("d2", "dsh-desktop"), verified=True,
                         actor="codex")
            task_row = service.task(task)
            self.assertEqual(task_row["acceptance_state"], "accepted")
            self.assertEqual(task_row["status"], "accepted")
            self.assertEqual(service.store.rows("receipts", task_id=task), history)
            self.assertEqual(sum(e["type"] == "task.accepted" for e in service.store.events(task_id=task)), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)

