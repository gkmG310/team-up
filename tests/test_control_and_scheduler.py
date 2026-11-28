"""Unit tests for configurable control_role and built-in quota/difficulty scheduler."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from trisession.adapters import build_registry
from trisession.core import DomainError, Service
from trisession.scheduler import (
    BUILTIN_TEMPLATES,
    list_templates,
    load_quotas,
    save_quotas,
    schedule_plan,
    sync_quotas_from_ccswitch,
)


class ControlRoleTests(unittest.TestCase):
    def test_switch_control_role_to_antigravity_and_enforce_exclusivity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            svc = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
            self.assertEqual(svc.control_role, "codex")

            # Non-controller cannot switch control_role
            with self.assertRaises(DomainError) as ctx:
                svc.set_control_role("antigravity", actor="dsh")
            self.assertEqual(ctx.exception.code, "only_codex")

            # Target controller must have a valid binding before handoff
            svc.bind(
                role="antigravity",
                host="antigravity-desktop",
                session_id="sess-antigravity",
                workspace=str(tmp),
                transport="self",
                verified=True,
                actor="codex",
            )

            # Current controller hands off to antigravity
            svc.bind(
                role="codex",
                host="codex-desktop",
                session_id="sess-codex",
                workspace=str(tmp),
                transport="self",
                verified=True,
                actor="codex",
            )
            switched = svc.set_control_role("antigravity", actor="codex")
            self.assertTrue(switched["ok"])
            self.assertEqual(switched["control_role"], "antigravity")

            # Persisted across reload
            svc2 = Service(root, build_registry(root, mode="synthetic"), source="synthetic")
            self.assertEqual(svc2.control_role, "antigravity")

            # Former controller (codex) is now denied control actions
            with self.assertRaises(DomainError) as ctx2:
                svc2.bind(role="dsh", host="dsh-desktop", session_id="s-dsh", actor="codex")
            self.assertEqual(ctx2.exception.code, "only_codex")

            # Rotated controller (antigravity) cannot tamper with protected codex binding
            with self.assertRaises(DomainError) as prot_err:
                svc2.bind(role="codex", host="codex-desktop", session_id="sess-codex-fake",
                          workspace=str(tmp), transport="self", verified=True, actor="antigravity")
            self.assertEqual(prot_err.exception.code, "codex_binding_protected")

            # New controller (antigravity) binds, creates task from scheduled plan, and dispatches
            for r in ("antigravity", "opencode", "kimiwork"):
                svc2.bind(
                    role=r,
                    host=f"{r}-desktop",
                    session_id=f"sess-{r}",
                    workspace=str(tmp),
                    transport="self" if r == "antigravity" else "synthetic",
                    verified=True,
                    actor="antigravity",
                )
            sched = schedule_plan(
                "rapid_bugfix",
                control_role="antigravity",
                difficulty="high",
                quotas={"antigravity": 0.85, "opencode": 0.90, "codex": 0.80, "kimiwork": 0.05},
                available_agents=["antigravity", "opencode", "codex", "kimiwork"],
            )
            self.assertEqual(sched["plan"][0]["participant"], "antigravity")
            self.assertEqual(sched["plan"][0]["write_scope"], "scope:merge")
            self.assertTrue(any(s["agent"] == "kimiwork" for s in sched["skipped"]))

            task = svc2.create_task(
                title="Antigravity 主控派单测试",
                scope="由 Antigravity 拆单并派发",
                plan=sched["plan"],
                actor="antigravity",
            )["task"]["task_id"]

            # Active task blocks mid-flight controller switch
            with self.assertRaises(DomainError) as ctx3:
                svc2.set_control_role("codex", actor="antigravity")
            self.assertEqual(ctx3.exception.code, "active_task_exists")

            board = svc2.board(task)
            ag_branch = [b for b in board["branches"] if b["role"] == "antigravity"][0]
            self.assertEqual(ag_branch["wake_state"], "not_required")


class SchedulerTests(unittest.TestCase):
    def test_builtin_templates_and_quota_difficulty_routing(self) -> None:
        templates = list_templates()
        self.assertEqual(len(templates), len(BUILTIN_TEMPLATES))
        self.assertGreaterEqual(len(templates), 4)

        # High difficulty prefers high-tier coding agent with ample quota
        high_res = schedule_plan(
            "rapid_bugfix",
            control_role="antigravity",
            difficulty="high",
            quotas={"opencode": 0.85, "zcode": 0.90, "dsh": 0.50, "kimiwork": 0.80},
            available_agents=["antigravity", "opencode", "zcode", "dsh", "kimiwork"],
        )
        fix_slot = [a for a in high_res["assignments"] if a["slot"] == "fix_primary"][0]
        self.assertEqual(fix_slot["participant"], "opencode")

        # Low difficulty conserves high-tier tokens when quotas are similar
        low_res = schedule_plan(
            "research_review",
            control_role="codex",
            difficulty="low",
            quotas={"antigravity": 0.50, "kimiwork": 0.90, "zcode": 0.95, "dsh": 0.60},
            available_agents=["codex", "antigravity", "kimiwork", "zcode", "dsh"],
        )
        chosen_roles = [p["participant"] for p in low_res["plan"]]
        self.assertEqual(chosen_roles[0], "codex")
        self.assertIn("kimiwork", chosen_roles)
        self.assertIn("zcode", chosen_roles)

        # Low-quota circuit breaker skips paid agents below 10%, keeps free-unlimited opencode
        tight = schedule_plan(
            "full_delivery",
            control_role="antigravity",
            difficulty="medium",
            quotas={"opencode": 0.04, "dsh": 0.08, "kimiwork": 0.80, "zcode": 0.0},
            available_agents=["antigravity", "opencode", "dsh", "kimiwork", "zcode"],
        )
        skipped_agents = {s["agent"] for s in tight["skipped"]}
        self.assertEqual(skipped_agents, {"dsh", "zcode"})

        # DemoApp real-quota auto-rotation: codex=10% -> antigravity takes controller, zcode=0 skipped, kimiwork does not cross-fill backend_simple_3
        demoapp = schedule_plan(
            "demoapp_full_feature",
            control_role="auto",
            difficulty="high",
            quotas={"codex": 0.10, "antigravity": 0.85, "opencode": 1.0, "dsh": 0.90, "kimicode": 0.80, "kimiwork": 0.80, "zcode": 0.0},
        )
        self.assertEqual(demoapp["control_role"], "antigravity")
        slots = {a["slot"]: a["participant"] for a in demoapp["assignments"]}
        self.assertEqual(slots["frontend_main"], "kimicode")
        self.assertEqual(slots["backend_simple_1"], "opencode")
        self.assertEqual(slots["backend_simple_2"], "dsh")
        self.assertNotIn("backend_simple_3", slots)
        self.assertTrue(any(s["agent"] == "zcode" for s in demoapp["skipped"]))

        # Context limit guard: 250K context skips opencode (200K limit) and routes backend_simple_1 to dsh (1M)
        big_ctx = schedule_plan(
            "demoapp_backend_parallel",
            control_role="antigravity",
            difficulty="medium",
            quotas={"opencode": 1.0, "dsh": 0.9, "codex": 0.1, "zcode": 0.0},
            estimated_context=250_000,
        )
        self.assertTrue(any(s["agent"] == "opencode" and "context_exceeds_limit" in s["reason"] for s in big_ctx["skipped"]))
        b_slots = {a["slot"]: a["participant"] for a in big_ctx["assignments"]}
        self.assertEqual(b_slots["backend_fast_1"], "dsh")

        # Quota persistence round-trip
        with tempfile.TemporaryDirectory() as tmp:
            qpath = Path(tmp) / "quotas.json"
            save_quotas(qpath, {"codex": 0.10, "antigravity": 0.85})
            save_quotas(qpath, {"zcode": 0.0, "dsh": 0.90}, merge=True)
            loaded = load_quotas(qpath)
            self.assertEqual(loaded, {"codex": 0.10, "antigravity": 0.85, "zcode": 0.0, "dsh": 0.90})

    def test_ccswitch_readonly_quota_sync(self) -> None:
        from contextlib import closing
        import sqlite3
        today = datetime.now(timezone.utc).date()
        since = today - timedelta(days=7)

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "cc-switch.db"
            qpath = Path(tmp) / "quotas.json"
            save_quotas(qpath, {"antigravity": 0.85, "zcode": 0.0, "opencode": 1.0})
            with closing(sqlite3.connect(str(db))) as conn:
                with conn:
                    conn.execute(
                        "CREATE TABLE usage_daily_rollups ("
                        "date TEXT, app_type TEXT, request_count INTEGER, total_cost_usd REAL)"
                    )
                    conn.executemany(
                        "INSERT INTO usage_daily_rollups VALUES (?, ?, ?, ?)",
                        [
                            ((today - timedelta(days=3)).isoformat(), "codex", 100, 90.0),
                            ((today - timedelta(days=2)).isoformat(), "dsh", 50, 25.0),
                            ((today - timedelta(days=1)).isoformat(), "kimi", 30, 7.0),
                            ((since - timedelta(days=1)).isoformat(), "codex", 500, 999.0),
                        ],
                    )
            res = sync_quotas_from_ccswitch(db, qpath, since_date=since.isoformat())
            self.assertAlmostEqual(res["quotas"]["codex"], 0.10, places=3)
            self.assertAlmostEqual(res["quotas"]["dsh"], 0.75, places=3)
            self.assertAlmostEqual(res["quotas"]["kimicode"], 0.50, places=3)
            self.assertAlmostEqual(res["quotas"]["kimiwork"], 0.50, places=3)
            # Unsynced bucket (antigravity) and excluded agents (opencode/zcode) preserved untouched
            self.assertAlmostEqual(res["quotas"]["antigravity"], 0.85, places=3)
            self.assertEqual(res["quotas"]["zcode"], 0.0)
            self.assertEqual(res["quotas"]["opencode"], 1.0)
            self.assertFalse(res["buckets"]["antigravity"]["synced"])


if __name__ == "__main__":
    unittest.main()
