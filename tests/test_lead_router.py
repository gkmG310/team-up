from __future__ import annotations

from datetime import date, timedelta
import time
import unittest

from trisession.lead_router import plan_task_dispatch


def _v2_quotas(entries: dict[str, dict], today: date = date(2026, 11, 30)) -> dict:
    as_of = today.isoformat()
    expires = (today + timedelta(days=1)).isoformat()
    return {
        "_format": "teamup-quotas-v2",
        "generated_at": f"{as_of}T00:00:00+00:00",
        "entries": {
            role: {"source": "native", "as_of_date": as_of, "expires_at": expires, **vals}
            for role, vals in entries.items()
        },
    }


class LeadRouterTests(unittest.TestCase):
    def _assert_handoff_shape(self, handoff: dict, expected_role: str) -> None:
        self.assertEqual(handoff["kind"], "handoff")
        self.assertRegex(handoff["taskRef"], r"^TASK-[A-F0-9]{8}$")
        self.assertEqual(handoff["role"], expected_role)
        self.assertEqual(
            [sec["key"] for sec in handoff["sections"]],
            ["goal", "files", "progress", "constraints", "decisions"],
        )
        for sec in handoff["sections"]:
            self.assertIsInstance(sec["title"], str)
            self.assertTrue(sec["items"])

    def test_controller_preference_codex_then_antigravity_then_rule_fallback(self) -> None:
        def codex_ok(prompt, ctx):
            return {
                "thinkingSummary": "Codex 拆单完成",
                "title": "接口联调",
                "scope": "backend",
                "subtasks": [{"role": "dsh", "deliverable": "完成后端路由"}],
            }

        def agy_ok(prompt, ctx):
            return {
                "thinkingSummary": "Antigravity 接替拆单",
                "title": "前端改版",
                "scope": "frontend",
                "subtasks": [{"role": "kimicode", "deliverable": "实现暗色主题"}],
            }

        res1 = plan_task_dispatch(
            "实现后端接口",
            local_planner={"codex": codex_ok, "antigravity": agy_ok},
        )
        self.assertEqual(res1["plannerUsed"], "codex")
        self.assertEqual(res1["subtasks"][0]["role"], "dsh")
        self._assert_handoff_shape(res1["subtasks"][0]["handoff"], "dsh")

        # Codex times out -> falls back to Antigravity within bounded timeout.
        def codex_hang(prompt, ctx):
            time.sleep(2.0)
            return {}

        start = time.monotonic()
        res2 = plan_task_dispatch(
            "调整前端样式",
            local_planner={"codex": codex_hang, "antigravity": agy_ok},
            timeout_sec=0.15,
        )
        self.assertLess(time.monotonic() - start, 0.8)
        self.assertEqual(res2["plannerUsed"], "antigravity")
        self.assertTrue(res2["warnings"])

        # Both controllers fail/hang -> deterministic rule fallback.
        start = time.monotonic()
        res3 = plan_task_dispatch(
            "编写后端接口与前端页面",
            local_planner={
                "codex": codex_hang,
                "antigravity": lambda p, c: (_ for _ in ()).throw(RuntimeError("offline")),
            },
            timeout_sec=0.15,
        )
        self.assertLess(time.monotonic() - start, 0.8)
        self.assertEqual(res3["plannerUsed"], "rules")
        self.assertGreaterEqual(len(res3["subtasks"]), 2)
        for sub in res3["subtasks"]:
            self._assert_handoff_shape(sub["handoff"], sub["role"])

    def test_quota_threshold_switches_exhausted_backend_and_frontend_to_healthy_peer(self) -> None:
        quotas = _v2_quotas(
            {
                "dsh": {"ratio": 0.10, "context_ratio": 0.40},
                "opencode": {"ratio": 0.92, "context_ratio": 0.20},
                "codex": {"ratio": 0.85, "context_ratio": 0.30},
                "kimicode": {"ratio": 0.70, "context_ratio": 0.91},
                "kimiwork": {"ratio": 0.80, "context_ratio": 0.25},
            }
        )

        def planner(prompt, ctx):
            return {
                "thinkingSummary": "初始拆单",
                "title": "双端联调",
                "scope": "fullstack",
                "subtasks": [
                    {"role": "dsh", "deliverable": "完成后端 API"},
                    {"role": "kimicode", "deliverable": "完成前端看板"},
                ],
            }

        plan = plan_task_dispatch(
            "完成后端 API 和前端看板",
            quotas=quotas,
            local_planner=planner,
            today=date(2026, 11, 30),
        )
        by_switch = {sub["switchedFrom"]: sub for sub in plan["subtasks"]}
        self.assertEqual(by_switch["dsh"]["role"], "opencode")
        self.assertIn("0.10", by_switch["dsh"]["quotaNote"])
        self._assert_handoff_shape(by_switch["dsh"]["handoff"], "opencode")

        self.assertEqual(by_switch["kimicode"]["role"], "kimiwork")
        self.assertIn("0.91", by_switch["kimicode"]["quotaNote"])
        self._assert_handoff_shape(by_switch["kimicode"]["handoff"], "kimiwork")

    def test_multi_turn_preserves_unmentioned_and_pinned_roles(self) -> None:
        initial = plan_task_dispatch(
            "开发后端接口与前端页面",
            local_planner=lambda p, c: {
                "thinkingSummary": "首轮拆单",
                "title": "全栈任务",
                "scope": "fullstack",
                "subtasks": [
                    {"role": "dsh", "deliverable": "用户手改：保留 dsh SQLite 存储方案"},
                    {"role": "kimicode", "deliverable": "初版前端表格"},
                ],
            },
        )
        dsh_before = initial["subtasks"][0]

        # Even if planner tries to rewrite everything, only kimicode is targeted.
        updated = plan_task_dispatch(
            "把 kimicode 的任务改成增加只读 Diff 抽屉",
            previous_plan=initial,
            pinned_roles={"dsh"},
            local_planner=lambda p, c: {
                "thinkingSummary": "第二轮增量更新",
                "title": "全栈任务",
                "scope": "fullstack",
                "subtasks": [
                    {"role": "dsh", "deliverable": "试图覆盖 dsh 的内容"},
                    {"role": "kimicode", "deliverable": "实现只读 Diff 抽屉并接入 API"},
                ],
            },
        )
        sub_map = {sub["role"]: sub for sub in updated["subtasks"]}
        self.assertEqual(sub_map["dsh"]["deliverable"], dsh_before["deliverable"])
        self.assertEqual(sub_map["dsh"]["handoff"], dsh_before["handoff"])
        self.assertEqual(sub_map["kimicode"]["deliverable"], "实现只读 Diff 抽屉并接入 API")
        self._assert_handoff_shape(sub_map["kimicode"]["handoff"], "kimicode")

        # Also works via single-role prompt mention WITHOUT pinned_roles.
        updated_single = plan_task_dispatch(
            "让 dsh 补充连接池关闭逻辑",
            previous_plan=updated,
            local_planner=lambda p, c: {
                "thinkingSummary": "单点修改 dsh",
                "title": "全栈任务",
                "scope": "fullstack",
                "subtasks": [
                    {"role": "dsh", "deliverable": "SQLite 存储方案 + 连接池关闭"},
                    {"role": "kimicode", "deliverable": "试图覆盖 kimicode"},
                ],
            },
        )
        sub_single = {sub["role"]: sub for sub in updated_single["subtasks"]}
        self.assertEqual(sub_single["dsh"]["deliverable"], "SQLite 存储方案 + 连接池关闭")
        self.assertEqual(sub_single["kimicode"]["deliverable"], "实现只读 Diff 抽屉并接入 API")
        self.assertEqual(sub_single["kimicode"]["handoff"], sub_map["kimicode"]["handoff"])

        # Also works via explicit target_roles without pinned_roles.
        updated2 = plan_task_dispatch(
            "补充更多测试断言",
            previous_plan=updated,
            target_roles={"opencode"},
            local_planner=lambda p, c: {
                "thinkingSummary": "追加 opencode",
                "title": "全栈任务",
                "scope": "fullstack",
                "subtasks": [
                    {"role": "dsh", "deliverable": "覆盖失败"},
                    {"role": "kimicode", "deliverable": "覆盖失败"},
                    {"role": "opencode", "deliverable": "补充边界单元测试"},
                ],
            },
        )
        sub_map2 = {sub["role"]: sub for sub in updated2["subtasks"]}
        self.assertEqual(sub_map2["dsh"]["deliverable"], dsh_before["deliverable"])
        self.assertEqual(sub_map2["dsh"]["handoff"], dsh_before["handoff"])
        self.assertEqual(sub_map2["kimicode"]["deliverable"], "实现只读 Diff 抽屉并接入 API")
        self.assertEqual(sub_map2["opencode"]["deliverable"], "补充边界单元测试")
        self._assert_handoff_shape(sub_map2["opencode"]["handoff"], "opencode")

    def test_projected_quota_boundaries_and_controller_rotation(self) -> None:
        # Exactly 0.15 remaining and 0.85 context are still healthy (no switch).
        healthy_edge = {
            "dsh": {"remainingRatio": 0.15, "contextRatio": 0.85},
            "opencode": {"remainingRatio": 0.90, "contextRatio": 0.10},
        }
        plan_edge = plan_task_dispatch(
            "更新后端接口",
            quotas=healthy_edge,
            local_planner=lambda p, c: {
                "title": "边界测试",
                "scope": "backend",
                "subtasks": [{"role": "dsh", "deliverable": "实现接口"}],
            },
        )
        self.assertEqual(plan_edge["subtasks"][0]["role"], "dsh")
        self.assertIsNone(plan_edge["subtasks"][0]["switchedFrom"])
        self.assertEqual(plan_edge["subtasks"][0]["quotaNote"], "")

        # When codex is low on quota and antigravity is healthy, prefer antigravity controller.
        calls: list[str] = []

        def codex_fn(p, c):
            calls.append("codex")
            return {"subtasks": [{"role": "opencode", "deliverable": "by codex"}]}

        def agy_fn(p, c):
            calls.append("antigravity")
            return {"subtasks": [{"role": "opencode", "deliverable": "by agy"}]}

        rotated = plan_task_dispatch(
            "实现接口",
            quotas={
                "codex": {"remainingRatio": 0.08},
                "antigravity": {"remainingRatio": 0.88},
            },
            local_planner={"codex": codex_fn, "antigravity": agy_fn},
        )
        self.assertEqual(calls, ["antigravity"])
        self.assertEqual(rotated["plannerUsed"], "antigravity")

    def test_empty_prompt_rejected(self) -> None:
        with self.assertRaises(ValueError):
            plan_task_dispatch("   ")

    def test_sibling_collision_avoidance_fresh_and_incremental(self) -> None:
        quotas = _v2_quotas(
            {
                "dsh": {"ratio": 0.05, "context_ratio": 0.20},
                "opencode": {"ratio": 0.90, "context_ratio": 0.20},
                "codex": {"ratio": 0.85, "context_ratio": 0.20},
            }
        )

        # Fresh plan: dsh is depleted, opencode is healthy, codex is healthy.
        # dsh must switch to codex rather than colliding onto opencode.
        fresh = plan_task_dispatch(
            "完成后端脚本与模块单测",
            quotas=quotas,
            local_planner=lambda p, c: {
                "title": "后端双路",
                "scope": "backend",
                "subtasks": [
                    {"role": "dsh", "deliverable": "脚本桥接"},
                    {"role": "opencode", "deliverable": "模块单测"},
                ],
            },
            today=date(2026, 11, 30),
        )
        fresh_roles = [sub["role"] for sub in fresh["subtasks"]]
        self.assertEqual(fresh_roles, ["codex", "opencode"])
        self.assertEqual(fresh["subtasks"][0]["switchedFrom"], "dsh")
        self.assertIsNone(fresh["subtasks"][1]["switchedFrom"])

        # Incremental update with previous_plan where both dsh and opencode are targeted:
        # healthy sibling opencode must be pre-seeded so depleted dsh switches to codex.
        prev_plan = {
            "title": "后端双路",
            "scope": "backend",
            "subtasks": [
                {"role": "dsh", "deliverable": "旧脚本", "handoff": {"taskRef": "TASK-12345678"}},
                {"role": "opencode", "deliverable": "旧单测", "handoff": {"taskRef": "TASK-12345678"}},
            ],
        }
        updated = plan_task_dispatch(
            "更新 dsh 与 opencode 任务",
            quotas=quotas,
            previous_plan=prev_plan,
            target_roles={"dsh", "opencode"},
            local_planner=lambda p, c: {
                "title": "后端双路",
                "scope": "backend",
                "subtasks": [
                    {"role": "dsh", "deliverable": "新脚本"},
                    {"role": "opencode", "deliverable": "新单测"},
                ],
            },
            today=date(2026, 11, 30),
        )
        updated_roles = [sub["role"] for sub in updated["subtasks"]]
        self.assertEqual(updated_roles, ["codex", "opencode"])
        self.assertEqual(updated["subtasks"][0]["switchedFrom"], "dsh")
        self.assertIsNone(updated["subtasks"][1]["switchedFrom"])

    def test_planner_signature_dispatch_and_internal_typeerror_propagation(self) -> None:
        # 1-arg planner works cleanly via signature inspection.
        one_arg_calls = 0

        def one_arg_planner(prompt):
            nonlocal one_arg_calls
            one_arg_calls += 1
            return {
                "title": "单参规划",
                "scope": "backend",
                "subtasks": [{"role": "opencode", "deliverable": f"执行：{prompt}"}],
            }

        res_one = plan_task_dispatch("单参测试", local_planner=one_arg_planner)
        self.assertEqual(one_arg_calls, 1)
        self.assertEqual(res_one["subtasks"][0]["role"], "opencode")

        # 2-arg planner raising internal TypeError must NOT be double-invoked or masked.
        bad_calls = 0

        def buggy_two_arg(prompt, ctx):
            nonlocal bad_calls
            bad_calls += 1
            raise TypeError("internal bug inside planner")

        res_bug = plan_task_dispatch(
            "实现后端接口",
            local_planner={"codex": buggy_two_arg},
        )
        self.assertEqual(bad_calls, 1)
        self.assertEqual(res_bug["plannerUsed"], "rules")
        self.assertTrue(any("TypeError: internal bug inside planner" in w for w in res_bug["warnings"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
