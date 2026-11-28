"""核心状态机与场景夹具测试（标准库 unittest，无第三方依赖）。"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.adapters import SyntheticAdapter, build_registry  # noqa: E402
from trisession.board import BoardApp  # noqa: E402
from trisession.core import DomainError, Service  # noqa: E402


def evidence(session_id: str, host: str = "dsh-desktop") -> dict:
    return {"method": "manual-check", "checked_at": datetime.now(timezone.utc).isoformat(),
            "host_version": "fixture-0.1", "host": host, "session_id": session_id, "verified": True}


HB_ASSERTIONS = [{"name": "fixture-assert", "passed": True, "detail": "synthetic fixture"}]
HB_EVIDENCE = [{"path": "runs/fixture/evidence.json", "sha256": "a" * 64}]


def make_service(root: Path) -> Service:
    registry = build_registry(root, mode="synthetic")
    return Service(root, registry)


def bind_all(service: Service) -> None:
    service.bind(role="codex", host="codex-desktop", session_id="codex-session-1",
                 title="调研官 | 新能力", account="licensee", workspace="pilot",
                 host_version="fixture", transport="self", actor="codex")
    for role, host, sid, title in (
            ("dsh", "dsh-desktop", "dsh-session-1", "调研 | SampleApp"),
            ("kimi", "kimi-desktop", "kimi-session-1", "你是谁")):
        service.bind(role=role, host=host, session_id=sid, title=title,
                     account="licensee", workspace="pilot", host_version="fixture",
                     transport="synthetic", evidence=evidence(sid, host), verified=True,
                     actor="codex")


def dispatch_and_handback(service: Service, task_id: str) -> None:
    service.dispatch(task_id=task_id)
    for role in ("codex", "dsh", "kimi"):
        service.handback(task_id=task_id, role=role, attempt_no=1, handback_state="final",
                         summary=f"{role} 完成", refs=[f"ev://{role}/1"])


class CoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.service = make_service(self.root)
        bind_all(self.service)
        self._install_fixture_defaults()

    def _install_fixture_defaults(self) -> None:
        """旧用例不关心断言/证据字段；统一补夹具默认值，专门用例可直接调类方法验证必填。"""
        service = self.service
        original_handback = service.handback
        original_review = service.review

        evidence_file = self.root / "fixture-evidence.log"
        evidence_file.write_text("fixture-evidence", encoding="utf-8")
        import hashlib as _hashlib

        digest_hex = _hashlib.sha256(evidence_file.read_bytes()).hexdigest()
        fixture_evidence = [{"path": str(evidence_file), "sha256": digest_hex}]
        fixture_artifacts = [{"name": "fixture.txt", "path": str(evidence_file),
                              "sha256": digest_hex}]

        def handback_with_evidence(*args, **kwargs):
            kwargs.setdefault("assertions", list(HB_ASSERTIONS))
            kwargs.setdefault("evidence", list(fixture_evidence))
            kwargs.setdefault("artifacts", list(fixture_artifacts))
            kwargs.setdefault("run_no", 1)
            return original_handback(*args, **kwargs)

        def review_with_binding(*args, **kwargs):
            if kwargs.get("attempt_no") is None:
                task_id = kwargs.get("task_id")
                role = kwargs.get("role")
                rows = [r for r in service.store.rows("receipts", task_id=task_id, role=role)
                        if r["kind"] == "handback" and r["state"] == "accepted"]
                rows.sort(key=lambda r: r["created_at"])
                if rows:
                    kwargs["attempt_no"] = int(rows[-1]["attempt_no"])
                    kwargs["handback_id"] = rows[-1]["receipt_id"]
            return original_review(*args, **kwargs)

        service.handback = handback_with_evidence  # type: ignore[method-assign]
        service.review = review_with_binding  # type: ignore[method-assign]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def new_task(self, **kwargs) -> str:
        return self.service.create_task(title=kwargs.pop("title", "试点主任务"), **kwargs)["task"]["task_id"]

    def test_parallel_dispatch_and_accept(self) -> None:
        task = self.new_task()
        result = self.service.dispatch(task_id=task)
        self.assertTrue(result["ok"], result)
        states = {o["role"]: o["code"] for o in result["outcomes"]}
        self.assertEqual(states, {"codex": "delivered", "dsh": "delivered", "kimi": "delivered"})
        for role in ("codex", "dsh", "kimi"):
            service = self.service
            service.handback(task_id=task, role=role, attempt_no=1, handback_state="final",
                             summary=f"{role} 交回")
            service.review(task_id=task, role=role, decision="accept", note="通过")
        accepted = self.service.accept_task(task_id=task)
        self.assertTrue(accepted["applied"])
        status = self.service.status(task)
        self.assertEqual(status["task"]["acceptance_state"], "accepted")
        self.assertEqual([b["review"] for b in status["branches"]], ["accepted"] * 3)

    def test_handback_and_acceptance_are_separate(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final", summary="交回")
        status = self.service.status(task)
        dsh = next(b for b in status["branches"] if b["role"] == "dsh")
        self.assertEqual(dsh["handback"], "final")
        self.assertEqual(dsh["review"], "pending")
        with self.assertRaises(DomainError) as ctx:
            self.service.accept_task(task_id=task)
        self.assertEqual(ctx.exception.code, "branches_not_accepted")

    def test_duplicate_receipt_does_not_advance(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        first = self.service.handback(task_id=task, role="dsh", attempt_no=1,
                                      handback_state="final", summary="第一次")
        self.assertTrue(first["applied"])
        second = self.service.handback(task_id=task, role="dsh", attempt_no=1,
                                       handback_state="final", summary="第一次")
        self.assertFalse(second["applied"])
        self.assertTrue(second["duplicate"])
        # 内容不同但同 ID：冲突拒绝
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final",
                                 summary="改了内容", receipt_id=first["receipt"]["receipt_id"])
        self.assertEqual(ctx.exception.code, "receipt_conflict")

    def test_wrong_attempt_and_stale_receipt_rejected(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(task_id=task, role="dsh", attempt_no=2, handback_state="final", summary="错轮次")
        self.assertEqual(ctx.exception.code, "wrong_attempt")
        self.service.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final", summary="正常")
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final", summary="迟到")
        self.assertIn(ctx.exception.code, ("stale_attempt", "duplicate"))

    def test_timeout_requires_stop_confirm_before_new_attempt(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.timeout(task_id=task, role="dsh", note="超过 10 分钟")
        with self.assertRaises(DomainError) as paused:
            self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertEqual(paused.exception.code, "task_closed")
        with self.assertRaises(DomainError) as ctx:
            self.service.stop_confirm(task_id=task, role="dsh", evidence="进程已退出")
        self.assertEqual(ctx.exception.code, "children_stop_unconfirmed")
        self.service.adapters.synthetic("dsh").mark_stopped(task, 1)
        self.service.stop_confirm(task_id=task, role="dsh", evidence="进程已退出",
                                  children_stopped=True, children_evidence="子任务同步退出")
        stopped = self.service.attempt(task, "dsh", 1)
        self.assertEqual(stopped["state"], "stopped")
        self.assertEqual(stopped["children_stop_state"], "confirmed")
        again = self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["outcomes"][0]["attempt"], 2)

    def test_unknown_delivery_requires_readback(self) -> None:
        task = self.new_task()
        adapter = self.service.adapters.synthetic("dsh")
        adapter.inject_unknown()
        result = self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcomes"][0]["code"], "unknown")
        verified = self.service.verify_delivery(task_id=task, role="dsh")
        self.assertEqual(verified["state"], "not_delivered")
        blocked = self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertFalse(blocked["ok"], blocked)
        self.assertEqual(blocked["outcomes"][0]["code"], "stop_unconfirmed")
        self.service.adapters.synthetic("dsh").mark_stopped(task, 1)
        self.service.stop_confirm(task_id=task, role="dsh", evidence="读回确认未送达且已停写",
                                  children_stopped=True,
                                  children_evidence="子任务已退出")
        again = self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["outcomes"][0]["attempt"], 2)

    def test_frozen_candidate_hash_checked_on_dispatch_and_handback(self) -> None:
        task = self.new_task(candidate={"commit": "abc123", "exe_sha256": "a" * 64, "asar_sha256": "b" * 64})
        wrong = {"commit": "deadbeef", "exe_sha256": "a" * 64, "asar_sha256": "b" * 64}
        result = self.service.dispatch(task_id=task, roles=["dsh"], observed_candidate=wrong)
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcomes"][0]["code"], "candidate_mismatch")
        good = {"commit": "abc123", "exe_sha256": "a" * 64, "asar_sha256": "b" * 64}
        ok = self.service.dispatch(task_id=task, roles=["dsh"], observed_candidate=good)
        self.assertTrue(ok["ok"], ok)
        with self.assertRaises(DomainError) as ctx:
            self.service.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final",
                                  summary="交回", observed_candidate=wrong)
        self.assertEqual(ctx.exception.code, "candidate_mismatch")

    def test_wrong_session_blocks_delivery(self) -> None:
        task = self.new_task()
        adapter = self.service.adapters.synthetic("dsh")
        adapter.set_expectation(host="dsh-desktop", session_id="dsh-right-session")
        result = self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["outcomes"][0]["code"], "blocked")
        self.assertIn("错会话", result["outcomes"][0]["detail"])
        status = self.service.status(task)
        dsh = next(b for b in status["branches"] if b["role"] == "dsh")
        self.assertEqual(dsh["status"], "blocked")

    def test_single_active_task(self) -> None:
        self.new_task(title="第一条")
        with self.assertRaises(DomainError) as ctx:
            self.new_task(title="第二条")
        self.assertEqual(ctx.exception.code, "active_task_exists")

    def test_collect_aggregates_handbacks_and_gaps(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        partial = self.service.collect(task)
        self.assertFalse(partial["ready_for_acceptance"])
        self.assertTrue(partial["gaps"])
        for role in ("codex", "dsh", "kimi"):
            self.service.handback(task_id=task, role=role, attempt_no=1,
                                  handback_state="final", summary=f"{role} 交回",
                                  refs=[f"ev://{role}/1"])
            self.service.review(task_id=task, role=role, decision="accept", note="通过",
                                receipt_id=f"V-{role}-1")
        collected = self.service.collect(task)
        self.assertTrue(collected["ready_for_acceptance"], collected["gaps"])
        self.assertEqual(len(collected["artifacts"]), 3)

    def test_rejected_receipts_are_archived(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        with self.assertRaises(DomainError):
            self.service.handback(task_id=task, role="dsh", attempt_no=9, handback_state="final",
                                  summary="错轮次")
        receipts = self.service.status(task)["receipts"]
        rejected = [r for r in receipts if r["state"] == "rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertIn("错轮次", rejected[0]["detail"])

    def test_board_shows_pending_and_artifacts(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        board = self.service.board(task)
        self.assertEqual(board["pending"], [])  # 三端绑定均已核验、无阻塞
        self.assertIn("candidate", board["artifacts"])
        adapter = self.service.adapters.synthetic("dsh")
        adapter.set_expectation(session_id="other")
        self.service.timeout(task_id=task, role="dsh", note="卡住")
        board = self.service.board(task)
        pending_types = {item["type"] for item in board["pending"]}
        self.assertIn("stop_unconfirmed", pending_types)
        self.service.handback(task_id=task, role="kimi", attempt_no=1,
                              handback_state="final", summary="Kimi 交回")
        board = self.service.board(task)
        self.assertEqual(len(board["artifacts"]["handbacks"]), 1)
        self.assertEqual(board["artifacts"]["handbacks"][0]["role"], "kimi")
        self.service.send_message(task_id=task, from_role="codex", to_role="kimi",
                                  kind="summary", body="含正文的摘要不应进看板")
        latest = self.service.board(task)["messages"]["latest"]
        self.assertTrue(latest)
        self.assertNotIn("body", latest[0])
        self.assertNotIn("refs", latest[0])
        self.assertEqual(latest[0]["body_len"], len("含正文的摘要不应进看板"))

    def test_messages_roundtrip(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        sent = self.service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                         kind="question", body="这条的客群证据在哪？")
        self.assertTrue(sent["ok"], sent)
        msg_id = sent["message"]["msg_id"]
        answered = self.service.answer_message(task_id=task, msg_id=msg_id, from_role="dsh",
                                               body="证据在 ev://dsh/2")
        self.assertTrue(answered["ok"], answered)
        messages = self.service.status(task)["messages"]
        kinds = sorted(m["kind"] for m in messages)
        self.assertEqual(kinds, ["answer", "question"])
        question = next(m for m in messages if m["kind"] == "question")
        self.assertEqual(question["state"], "delivered")

    def test_message_to_blocked_branch_is_blocked(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.handback(task_id=task, role="dsh", attempt_no=1, handback_state="final", summary="交回")
        result = self.service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                           kind="question", body="还能补一条证据吗？")
        self.assertFalse(result["ok"])
        self.assertEqual(result["message"]["state"], "blocked")

    def test_restart_recovery_and_rebuild(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                  kind="question", body="重启前的问题")
        self.service.handback(task_id=task, role="dsh", attempt_no=1, handback_state="draft", summary="草稿")

        def snapshot(service: Service) -> dict:
            status = service.status(task)
            return {"task": status["task"], "branches": status["branches"],
                    "messages": status["messages"], "receipts": status["receipts"],
                    "candidate": status["candidate"]}

        before = snapshot(self.service)
        reopened = make_service(self.root)
        self.assertEqual(before, snapshot(reopened))
        first = reopened.rebuild()
        self.assertGreater(first["replayed_events"], 0)
        self.assertEqual(before, snapshot(reopened))
        second = reopened.rebuild()
        self.assertEqual(first["replayed_events"], second["replayed_events"])
        self.assertEqual(before, snapshot(reopened))
        attempts = reopened.store.rows("attempts", task_id=task)
        self.assertEqual(len(attempts), 3)
        self.assertEqual({row["state"] for row in attempts}, {"delivered", "handed_back"})

    def test_binding_evidence_gate(self) -> None:
        service = make_service(self.root / "gate")
        result = service.bind(role="dsh", host="dsh-desktop", session_id="x", verified=True, evidence={})
        self.assertFalse(result["verified"])
        self.assertEqual(service.binding("dsh")["verified"], "0")
        task = service.create_task(title="t")["task"]["task_id"]
        out = service.dispatch(task_id=task, roles=["dsh"])
        self.assertFalse(out["ok"])
        self.assertEqual(out["outcomes"][0]["code"], "binding_blocked")

    def test_role_permissions(self) -> None:
        with self.assertRaises(DomainError) as ctx:
            self.service.create_task(title="x", actor="dsh")
        self.assertEqual(ctx.exception.code, "only_codex")
        task = self.new_task()
        self.service.dispatch(task_id=task)
        with self.assertRaises(DomainError) as ctx2:
            self.service.review(task_id=task, role="dsh", decision="accept", actor="dsh")
        self.assertEqual(ctx2.exception.code, "only_codex")

    def test_board_minimal_fields(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        board = self.service.board(task)
        self.assertEqual(board["task"]["task_id"], task)
        self.assertIn("acceptance", board["task"])
        self.assertEqual(len(board["branches"]), 3)
        for branch in board["branches"]:
            self.assertIn("status", branch)
            self.assertIn("attempt", branch)
            self.assertNotIn("body", branch)  # 最小字段：不塞聊天正文

    def test_board_app_read_only(self) -> None:
        task = self.new_task()
        app = BoardApp(self.root, self.root / "config", token="")
        code, payload = app.handle("GET", f"/api/board/snapshot?task={task}")
        self.assertEqual(code, 200)
        self.assertTrue(payload["snapshot"]["task"]["id"].startswith("TASK-"))
        self.assertNotIn(task, payload["snapshot"]["task"]["id"])
        self.assertEqual(payload["snapshot"]["contractVersion"], "2.2.0")
        code, _ = app.handle("POST", "/api/board")
        self.assertEqual(code, 405)
        code, _ = app.handle("GET", "/nope")
        self.assertEqual(code, 404)
        guarded = BoardApp(self.root, self.root / "config", token="secret")
        code, _ = guarded.handle("GET", "/api/board")
        self.assertEqual(code, 401)
        code, _ = guarded.handle("GET", "/api/board", {"X-Board-Token": "secret"})
        self.assertEqual(code, 200)


    def test_stop_confirm_rejects_unknown_delivery(self) -> None:
        task = self.new_task()
        adapter = self.service.adapters.synthetic("dsh")
        adapter.inject_unknown()
        self.service.dispatch(task_id=task, roles=["dsh"])
        with self.assertRaises(DomainError) as ctx:
            self.service.stop_confirm(task_id=task, role="dsh", evidence="进程已退出",
                                      children_stopped=True, children_evidence="子任务已退出")
        self.assertEqual(ctx.exception.code, "verify_first")

    def test_message_id_conflict(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        first = self.service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                          kind="question", body="原问题", msg_id="M-fixed")
        self.assertTrue(first["ok"])
        with self.assertRaises(DomainError) as ctx:
            self.service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                      kind="question", body="不同内容", msg_id="M-fixed")
        self.assertEqual(ctx.exception.code, "message_conflict")

    def test_legacy_schema_is_upgraded(self) -> None:
        legacy = self.root / "legacy"
        legacy.mkdir()
        conn = sqlite3.connect(str(legacy / "hub.sqlite3"))
        conn.execute(
            "CREATE TABLE attempts(task_id TEXT, role TEXT, attempt_no TEXT, dispatch_id TEXT, state TEXT,"
            " detail TEXT, target_host TEXT, target_session_id TEXT, stop_state TEXT, created_at TEXT,"
            " updated_at TEXT, PRIMARY KEY(task_id, role, attempt_no))")
        conn.commit()
        conn.close()
        from trisession.core import Store

        store = Store(legacy)
        with store.connect() as live:
            columns = {row[1] for row in live.execute("PRAGMA table_info(attempts)")}
        self.assertIn("children_stop_state", columns)

    def test_accept_rejects_blocked_branch(self) -> None:
        task = self.new_task()
        adapter = self.service.adapters.synthetic("dsh")
        adapter.set_expectation(session_id="other-session")
        self.service.dispatch(task_id=task)
        for role in ("codex", "kimi"):
            self.service.handback(task_id=task, role=role, attempt_no=1, handback_state="final",
                                  summary="交回")
            self.service.review(task_id=task, role=role, decision="accept", note="ok")
        with self.assertRaises(DomainError) as ctx:
            self.service.accept_task(task_id=task)
        self.assertTrue(any("阻塞" in gap for gap in ctx.exception.gaps), ctx.exception.gaps)


    def test_evidence_time_and_host_are_strict(self) -> None:
        service = make_service(self.root / "strict")
        bad = {"method": "m", "checked_at": "not-a-time", "host_version": "1",
               "host": "dsh-desktop", "session_id": "s1", "verified": True}
        result = service.bind(role="dsh", host="dsh-desktop", session_id="s1",
                              evidence=bad, verified=True)
        self.assertFalse(result["verified"])
        self.assertTrue(any("checked_at" in gap for gap in result["gaps"]), result["gaps"])
        future = dict(bad, checked_at="2099-01-01T00:00:00+00:00")
        result = service.bind(role="dsh", host="dsh-desktop", session_id="s1",
                              evidence=future, verified=True)
        self.assertFalse(result["verified"])
        wrong_host = evidence("s1")
        wrong_host["host"] = "other-host"
        result = service.bind(role="dsh", host="dsh-desktop", session_id="s1",
                              evidence=wrong_host, verified=True)
        self.assertFalse(result["verified"])
        self.assertTrue(any("host" in gap for gap in result["gaps"]), result["gaps"])

    def test_affected_items_block_binding(self) -> None:
        service = make_service(self.root / "affected")
        result = service.bind(role="kimi", host="kimi-desktop", session_id="k1",
                              evidence=evidence("k1"), verified=True,
                              affected=["规则", "审批"], blocked_reason="入口要求改审批")
        self.assertFalse(result["verified"])
        self.assertEqual(result["affected"], ["规则", "审批"])
        self.assertEqual(service.binding("kimi")["verified"], "0")
        self.assertTrue(service.binding("kimi")["blocked_reason"])

    def test_stop_confirm_requires_adapter_confirmation(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.timeout(task_id=task, role="dsh", note="卡住")
        with self.assertRaises(DomainError) as ctx:
            self.service.stop_confirm(task_id=task, role="dsh", evidence="进程已退出",
                                      children_stopped=True, children_evidence="子任务已退出")
        self.assertEqual(ctx.exception.code, "stop_unverified")
        attempt = self.service.attempt(task, "dsh", 1)
        self.assertEqual(attempt["state"], "timed_out")
        self.assertEqual(self.service.branch(task, "dsh")["status"], "blocked")

    def test_invalid_roles_have_no_side_effects(self) -> None:
        task = self.new_task()
        with self.assertRaises(DomainError) as ctx:
            self.service.dispatch(task_id=task, roles=["dsh", "foo"])
        self.assertEqual(ctx.exception.code, "bad_role")
        self.assertEqual(self.service.store.rows("attempts", task_id=task), [])
        self.assertEqual(self.service.branch(task, "dsh")["status"], "pending")
        with self.assertRaises(DomainError):
            self.service.dispatch(task_id=task, roles=["dsh", "dsh"])

    def test_verify_delivered_refreshes_task_status(self) -> None:
        task = self.new_task()
        adapter = self.service.adapters.synthetic("dsh")
        adapter.inject_unknown()
        self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertEqual(self.service.status(task)["task"]["status"], "blocked")
        data = adapter.snapshot()
        data["delivered"].append(self.service.attempt(task, "dsh", 1)["delivery_id"])
        adapter._save(data)
        verified = self.service.verify_delivery(task_id=task, role="dsh")
        self.assertEqual(verified["state"], "delivered")
        status = self.service.status(task)
        self.assertEqual(status["task"]["status"], "dispatched")
        self.assertEqual(next(b for b in status["branches"] if b["role"] == "dsh")["status"], "running")

    def test_message_conflict_includes_sender(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.assertTrue(self.service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                                  kind="question", body="同一个正文",
                                                  msg_id="M-same")["ok"])
        with self.assertRaises(DomainError) as ctx:
            self.service.send_message(task_id=task, from_role="kimi", to_role="dsh",
                                      kind="question", body="同一个正文", msg_id="M-same")
        self.assertEqual(ctx.exception.code, "message_conflict")

    def test_board_missing_state_returns_503_without_creating(self) -> None:
        empty = self.root / "board-empty"
        app = BoardApp(empty, self.root / "config", token="")
        code, payload = app.handle("GET", "/api/board")
        self.assertEqual(code, 503)
        self.assertFalse((empty / "synthetic").exists())


    def test_inflight_crash_requires_verify_before_retry(self) -> None:
        """崩溃窗口：适配器已投递但回执未落库，attempt 停在 delivering；必须先读回核实。"""

        task = self.new_task()
        inner = self.service.adapters.synthetic("dsh")

        class Crashing:
            def probe(self, binding):
                return inner.probe(binding)

            def deliver(self, envelope):
                inner.deliver(envelope)  # 副作用已发生
                raise RuntimeError("模拟进程在落库前崩溃")

            def poll(self, envelope):
                return inner.poll(envelope)

            def verify(self, envelope):
                return inner.verify(envelope)

            def stop(self, envelope):
                return inner.stop(envelope)

        self.service.adapters._cache[("dsh", "dsh")] = Crashing()
        with self.assertRaises(RuntimeError):
            self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertEqual(self.service.attempt(task, "dsh", 1)["state"], "delivering")
        with self.assertRaises(DomainError) as ctx:
            self.service.stop_confirm(task_id=task, role="dsh", evidence="进程退出",
                                      children_stopped=True, children_evidence="子任务已退出")
        self.assertEqual(ctx.exception.code, "verify_first")
        verified = self.service.verify_delivery(task_id=task, role="dsh")
        self.assertEqual(verified["state"], "delivered")
        self.assertEqual(self.service.attempt(task, "dsh", 1)["state"], "delivered")


    def test_timeout_rejects_unknown_delivery(self) -> None:
        task = self.new_task()
        self.service.adapters.synthetic("dsh").inject_unknown()
        self.service.dispatch(task_id=task, roles=["dsh"])
        with self.assertRaises(DomainError) as ctx:
            self.service.timeout(task_id=task, role="dsh", note="卡住")
        self.assertEqual(ctx.exception.code, "verify_first")

    def test_create_task_is_atomic(self) -> None:
        original = self.service._record

        def boom(*args, **kwargs):
            raise RuntimeError("模拟建任务中途崩溃")

        self.service._record = boom  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            self.service.create_task(title="半成品")
        self.service._record = original  # type: ignore[method-assign]
        self.assertEqual(self.service.store.rows("tasks"), [])
        self.assertEqual(self.service.store.rows("branches"), [])
        self.assertTrue(self.service.create_task(title="完整任务")["ok"])

    def test_cancel_requires_confirmed_stop_before_release(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        requested = self.service.cancel_request(task_id=task, reason="尝试耗尽")
        self.assertTrue(requested["ok"])
        self.assertEqual(self.service.status(task)["task"]["status"], "cancel_requested")
        with self.assertRaises(DomainError) as ctx:
            self.new_task(title="取消未确认前的新任务")
        self.assertEqual(ctx.exception.code, "active_task_exists")
        with self.assertRaises(DomainError) as ctx2:
            self.service.cancel_confirm(task_id=task)
        self.assertEqual(ctx2.exception.code, "cancel_stop_unconfirmed")
        with self.assertRaises(DomainError) as ctx3:
            self.service.cancel_stop(task_id=task, role="dsh", evidence="进程退出",
                                     children_stopped=True)
        self.assertEqual(ctx3.exception.code, "children_evidence_missing")
        with self.assertRaises(DomainError) as ctx4:
            self.service.cancel_stop(task_id=task, role="dsh", evidence="进程退出",
                                     children_stopped=True,
                                     children_evidence="子任务已退出")
        self.assertEqual(ctx4.exception.code, "stop_unverified")
        self.service.cancel_stop(task_id=task, role="codex", evidence="Codex 主会话停止本轮",
                                 children_stopped=True, children_evidence="窗口分支已停止")
        self.service.adapters.synthetic("dsh").mark_stopped(task, 1)
        self.service.cancel_stop(task_id=task, role="dsh", evidence="DSH 进程退出",
                                 children_stopped=True,
                                 children_evidence="DSH 子任务全部退出")
        with self.assertRaises(DomainError):
            self.service.cancel_confirm(task_id=task)
        self.service.adapters.synthetic("kimi").mark_stopped(task, 1)
        self.service.cancel_stop(task_id=task, role="kimi", evidence="Kimi 进程退出",
                                 children_stopped=True,
                                 children_evidence="Kimi 子任务全部退出")
        confirmed = self.service.cancel_confirm(task_id=task)
        self.assertTrue(confirmed["ok"])
        self.assertEqual(self.service.status(task)["task"]["status"], "cancelled")
        self.assertTrue(self.service.create_task(title="取消后新任务")["ok"])

    def test_cancel_with_delivery_unknown_requires_readback(self) -> None:
        task = self.new_task()
        self.service.adapters.synthetic("dsh").inject_unknown()
        self.service.dispatch(task_id=task, roles=["dsh"])
        self.service.cancel_request(task_id=task, reason="投递未知")
        with self.assertRaises(DomainError) as ctx:
            self.service.cancel_stop(task_id=task, role="dsh", evidence="疑似停止",
                                     children_stopped=True, children_evidence="子任务已退出")
        self.assertEqual(ctx.exception.code, "verify_first")
        with self.assertRaises(DomainError) as ctx2:
            self.service.cancel_confirm(task_id=task)
        self.assertTrue(any("dsh" in gap for gap in ctx2.exception.gaps))

    def test_cancel_timeout_unconfirmed_blocks_release(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.timeout(task_id=task, role="dsh", note="卡住")
        self.service.cancel_request(task_id=task, reason="超时")
        with self.assertRaises(DomainError) as ctx:
            self.service.cancel_confirm(task_id=task)
        self.assertEqual(ctx.exception.code, "cancel_stop_unconfirmed")
        with self.assertRaises(DomainError) as ctx2:
            self.service.cancel_stop(task_id=task, role="dsh", evidence="进程退出")
        self.assertEqual(ctx2.exception.code, "children_stop_unconfirmed")
        self.service.adapters.synthetic("dsh").mark_stopped(task, 1)
        self.service.cancel_stop(task_id=task, role="dsh", evidence="进程退出",
                                 children_stopped=True,
                                 children_evidence="DSH 子任务已退出")
        stopped = self.service.attempt(task, "dsh", 1)
        self.assertEqual(stopped["state"], "stopped")
        self.assertEqual(stopped["children_stop_state"], "confirmed")
        with self.assertRaises(DomainError):
            self.service.cancel_confirm(task_id=task)  # codex/kimi 仍未停止

    def test_dispatch_after_handback_requires_review(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.handback(task_id=task, role="dsh", attempt_no=1,
                              handback_state="final", summary="交回")
        rejected = self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["outcomes"][0]["code"], "branch_state_not_dispatchable")
        self.service.review(task_id=task, role="dsh", decision="reject", note="返工")
        locked = self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertFalse(locked["ok"])
        self.assertEqual(locked["outcomes"][0]["code"], "stop_unconfirmed")
        self.service.adapters.synthetic("dsh").mark_stopped(task, 1)
        self.service.stop_confirm(task_id=task, role="dsh", attempt_no=1,
                                  evidence="rework-stop", children_stopped=True,
                                  children_evidence="rework-child-stop")
        again = self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertTrue(again["ok"], again)
        self.assertEqual(again["outcomes"][0]["attempt"], 2)

    def test_legacy_children_stop_state_requires_reconfirm(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.timeout(task_id=task, role="dsh", note="卡住")
        self.service.adapters.synthetic("dsh").mark_stopped(task, 1)
        self.service.stop_confirm(task_id=task, role="dsh", evidence="进程退出",
                                  children_stopped=True, children_evidence="子任务已退出")
        attempt = dict(self.service.attempt(task, "dsh", 1))
        attempt["children_stop_state"] = ""  # 模拟旧库/旧事件缺失该语义
        self.service._record("legacy.fixture", rows={"attempts": attempt}, task_id=task, role="dsh")
        blocked = self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["outcomes"][0]["code"], "stop_unconfirmed")
        self.service.stop_confirm(task_id=task, role="dsh", evidence="进程退出",
                                  children_stopped=True, children_evidence="子任务已退出")
        ok = self.service.dispatch(task_id=task, roles=["dsh"])
        self.assertTrue(ok["ok"], ok)

    def test_answer_message_task_and_duplicate(self) -> None:
        first = self.new_task()
        second = self.service.create_task(title="第二个任务", allow_multiple=True)["task"]["task_id"]
        self.service.dispatch(task_id=first)
        sent = self.service.send_message(task_id=first, from_role="codex", to_role="dsh",
                                         kind="question", body="问题")
        msg_id = sent["message"]["msg_id"]
        with self.assertRaises(DomainError) as ctx:
            self.service.answer_message(task_id=second, msg_id=msg_id, from_role="dsh", body="串任务回答")
        self.assertEqual(ctx.exception.code, "task_mismatch")
        self.service.answer_message(task_id=first, msg_id=msg_id, from_role="dsh", body="正常回答")
        with self.assertRaises(DomainError) as ctx2:
            self.service.answer_message(task_id=first, msg_id=msg_id, from_role="dsh", body="重复回答")
        self.assertEqual(ctx2.exception.code, "already_answered")

    def test_answered_message_id_prefix_does_not_block_another_question(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        for mid in ("M-a", "M-abc"):
            self.service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                      kind="question", body=mid, msg_id=mid)
        self.service.answer_message(task_id=task, msg_id="M-abc", from_role="dsh", body="first")
        second = self.service.answer_message(task_id=task, msg_id="M-a", from_role="dsh", body="second")
        self.assertTrue(second["ok"])

    def test_review_retry_returns_duplicate(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.handback(task_id=task, role="dsh", attempt_no=1,
                              handback_state="final", summary="交回")
        first = self.service.review(task_id=task, role="dsh", decision="accept",
                                    note="通过", receipt_id="V-fixed")
        second = self.service.review(task_id=task, role="dsh", decision="accept",
                                     note="通过", receipt_id="V-fixed")
        self.assertTrue(first["applied"])
        self.assertFalse(second["applied"])
        self.assertTrue(second["duplicate"])

    def test_stop_confirm_rejects_stale_attempt(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.timeout(task_id=task, role="dsh", note="卡住")
        with self.assertRaises(DomainError) as ctx:
            self.service.stop_confirm(task_id=task, role="dsh", attempt_no=99,
                                      evidence="旧轮次", children_stopped=True, children_evidence="子任务已退出")
        self.assertEqual(ctx.exception.code, "stale_attempt")

    def test_message_queued_delivers_on_poll(self) -> None:
        task = self.new_task()
        self.service.dispatch(task_id=task)
        self.service.adapters.synthetic("dsh").set_status("busy")
        queued = self.service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                           kind="question", body="排队的问题")
        self.assertEqual(queued["message"]["state"], "queued")
        retry = self.service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                          kind="question", body="排队的问题")
        self.assertFalse(retry["ok"])
        self.assertEqual(retry["code"], "message_not_delivered")
        self.service.adapters.synthetic("dsh").set_status("idle")
        self.service.poll(task)
        messages = self.service.status(task)["messages"]
        self.assertEqual(messages[0]["state"], "delivered")


class AdapterTest(unittest.TestCase):
    def test_synthetic_busy_then_waiting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            adapter = SyntheticAdapter("dsh", root)
            adapter.set_status("busy")
            envelope = {"dispatch_id": "T/a1", "kind": "dispatch", "role": "dsh"}
            self.assertEqual(adapter.deliver(envelope)["state"], "queued")
            adapter.set_status("idle")
            self.assertEqual(adapter.poll(envelope)["state"], "delivered")
            self.assertEqual(adapter.verify(envelope)["state"], "delivered")

    def test_synthetic_stop_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = SyntheticAdapter("kimi", Path(tmp))
            envelope = {"task_id": "T1", "role": "kimi", "attempt_no": 1}
            self.assertEqual(adapter.stop(envelope)["state"], "unconfirmed")
            adapter.mark_stopped("T1", 1)
            self.assertEqual(adapter.stop(envelope)["state"], "confirmed")

    def test_gated_native_blocked_without_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            registry = build_registry(Path(tmp), Path(tmp) / "config", mode="native")
            gaps = registry.probe("dsh", "dsh", {"verified": "1", "session_id": "s", "host": "h"})
            self.assertTrue(gaps)
            result = registry.deliver("dsh", "dsh", {"host": "h", "session_id": "s"})
            self.assertEqual(result["state"], "blocked")
            self.assertTrue(result["detail"])


if __name__ == "__main__":
    unittest.main(verbosity=2)






