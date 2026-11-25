"""三类配置拆分：Harness 配置 / 会话绑定 / 派工单；第四端合成与职责切换。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from trisession.adapters import build_registry, load_harnesses  # noqa: E402
from trisession.core import DomainError, Service  # noqa: E402
from trisession.snapshot import build_snapshot  # noqa: E402

PROJECT = Path(__file__).resolve().parents[1]


def evidence(session_id: str, host: str) -> dict:
    return {"method": "fixture", "checked_at": datetime.now(timezone.utc).isoformat(),
            "host_version": "fixture", "host": host, "session_id": session_id, "verified": True}


def bind_defaults(service: Service) -> None:
    service.bind(role="codex", host="codex-desktop", session_id="c1", account="a",
                 workspace="w", host_version="v", transport="self", harness="codex", actor="codex")
    for role, host, sid in (("dsh", "dsh-desktop", "d1"), ("kimi", "kimi-desktop", "k1")):
        service.bind(role=role, host=host, session_id=sid, account="a", workspace="w",
                     host_version="v", transport="synthetic", harness=role,
                     evidence=evidence(sid, host), verified=True, actor="codex")


def make_service(root: Path, config: Path) -> Service:
    registry = build_registry(root / "synthetic", config, mode="synthetic")
    return Service(root, registry, source="synthetic")


class ParticipantsTest(unittest.TestCase):
    def test_harness_config_decides_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config"
            config.mkdir()
            (config / "harnesses.json").write_text(json.dumps({
                "codex": {"transport": "self"},
                "dsh": {"transport": "synthetic"},
                "kimi": {"transport": "bridge"},
            }), encoding="utf-8")
            harnesses = load_harnesses(config)
            self.assertEqual(harnesses["dsh"]["transport"], "synthetic")
            self.assertEqual(harnesses["kimi"]["transport"], "bridge")
            registry = build_registry(Path(tmp) / "state", config, mode="synthetic")
            # synthetic 模式覆盖非 self：kimi 也走合成，不接触真实桥
            self.assertIsNotNone(registry._get("kimi", "kimi"))

    def test_fourth_participant_synthetic_flows_to_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            config = Path(tmp) / "config"
            config.mkdir()
            (config / "harnesses.json").write_text(json.dumps({
                "synthetic-extra": {"transport": "synthetic"},
            }), encoding="utf-8")
            service = make_service(root, config)
            bind_defaults(service)
            service.bind(role="extra", host="synthetic-desktop", session_id="x1", account="a",
                         workspace="w", host_version="v", transport="synthetic",
                         harness="synthetic-extra", evidence=evidence("x1", "synthetic-desktop"),
                         verified=True, actor="codex")
            plan = [
                {"participant": "codex", "harness": "codex", "session": "codex",
                 "task_role": "派工与合并", "write_scope": "scope:merge"},
                {"participant": "dsh", "harness": "dsh", "session": "dsh",
                 "task_role": "实现", "write_scope": "scope:branch"},
                {"participant": "kimi", "harness": "kimi", "session": "kimi",
                 "task_role": "证据核对", "write_scope": "scope:evidence"},
                {"participant": "extra", "harness": "synthetic-extra", "session": "extra",
                 "task_role": "合成扩展端 · 非试点", "write_scope": "scope:demo"},
            ]
            task = service.create_task(title="四端", plan=plan)["task"]["task_id"]
            self.assertEqual(service.participants(task), ["codex", "dsh", "kimi", "extra"])
            result = service.dispatch(task_id=task)
            self.assertTrue(result["ok"], result)
            self.assertEqual(len(result["outcomes"]), 4)
            snapshot = build_snapshot(service, task)
            self.assertEqual(len(snapshot["agents"]), 4)
            extra = next(agent for agent in snapshot["agents"] if agent.get("name") == "extra")
            self.assertEqual(extra["harness"], "synthetic-extra")
            self.assertIn("非试点", extra["role"])
            self.assertEqual(extra["assignment"]["writeScope"], "scope:demo")

    def test_role_switch_keeps_session_and_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            config = Path(tmp) / "config"
            config.mkdir()
            service = make_service(root, config)
            bind_defaults(service)
            task_a = service.create_task(title="DSH 实现", plan=[
                {"participant": "codex", "harness": "codex", "session": "codex",
                 "task_role": "派工与合并", "write_scope": "scope:merge"},
                {"participant": "dsh", "harness": "dsh", "session": "dsh",
                 "task_role": "实现", "write_scope": "scope:branch"},
            ])["task"]["task_id"]
            task_b = service.create_task(title="DSH 隔离验证", plan=[
                {"participant": "codex", "harness": "codex", "session": "codex",
                 "task_role": "派工与合并", "write_scope": "scope:merge"},
                {"participant": "dsh", "harness": "dsh", "session": "dsh",
                 "task_role": "隔离验证", "write_scope": "scope:readonly"},
            ], allow_multiple=True)["task"]["task_id"]
            binding_before = service.binding("dsh")
            self.assertEqual(service.branch(task_a, "dsh")["session_key"], "dsh")
            self.assertEqual(service.branch(task_b, "dsh")["session_key"], "dsh")
            self.assertEqual(service.branch(task_a, "dsh")["task_role"], "实现")
            self.assertEqual(service.branch(task_b, "dsh")["task_role"], "隔离验证")
            self.assertEqual(service.binding("dsh")["session_id"], binding_before["session_id"])
            self.assertEqual(service.binding("dsh")["host"], binding_before["host"])
            self.assertNotEqual(service.branch(task_a, "dsh")["write_scope"],
                                service.branch(task_b, "dsh")["write_scope"])
            # 换职责不扩大权限：dsh 仍不能派工/评审
            with self.assertRaises(DomainError):
                service.dispatch(task_id=task_a, actor="dsh")
            with self.assertRaises(DomainError):
                service.review(task_id=task_a, role="dsh", decision="accept",
                               attempt_no=1, handback_id="x", actor="dsh")

    def test_rebind_archives_old_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            config = Path(tmp) / "config"
            config.mkdir()
            service = make_service(root, config)
            bind_defaults(service)
            task = service.create_task(title="换绑")["task"]["task_id"]
            service.dispatch(task_id=task)
            service.adapters.synthetic("dsh").set_status("busy")
            sent = service.send_message(task_id=task, from_role="codex", to_role="dsh",
                                        kind="question", body="旧会话问题")
            self.assertEqual(sent["message"]["state"], "queued")
            service.timeout(task_id=task, role="dsh")
            service.adapters.synthetic("dsh").mark_stopped(task, 1)
            service.stop_confirm(task_id=task, role="dsh", evidence="fixture",
                                 children_stopped=True, children_evidence="fixture")
            service.bind(role="dsh", host="dsh-desktop", session_id="d2", account="a",
                         workspace="w", host_version="v", transport="synthetic",
                         harness="dsh", evidence=evidence("d2", "dsh-desktop"), verified=True,
                         actor="codex")
            message = service.store.row("messages", msg_id=sent["message"]["msg_id"])
            self.assertEqual(message["state"], "archived")
            self.assertEqual(service.binding("dsh")["session_id"], "d2")


if __name__ == "__main__":
    unittest.main(verbosity=2)
