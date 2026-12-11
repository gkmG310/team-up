from __future__ import annotations

from datetime import date, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from trisession.headless_job import HeadlessProcessResult
from trisession.lead_router import (
    _extract_json_object,
    _is_safe_regular_file,
    _run_local_lead_cli,
    build_bakeoff_draft,
    discuss_with_lead,
    plan_task_dispatch,
    sanitize_transcript_text,
    synthesize_bakeoff,
)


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

    def test_extract_json_object_variants(self) -> None:
        self.assertEqual(
            _extract_json_object('{"reply":"hi","suggestedRoles":["dsh","kimicode"]}'),
            {"reply": "hi", "suggestedRoles": ["dsh", "kimicode"]},
        )
        agy_wrapped = (
            '{"status":"SUCCESS","response":"```json\\n'
            '{\\"reply\\":\\"ok\\",\\"readyToDispatch\\":true}\\n```"}'
        )
        self.assertEqual(
            _extract_json_object(agy_wrapped),
            {"reply": "ok", "readyToDispatch": True},
        )
        self.assertIsNone(_extract_json_object('{"status":"ERROR","response":"failed"}'))
        self.assertIsNone(_extract_json_object("not json at all"))

    def test_build_bakeoff_draft_disjoint_paths_and_quota_switch(self) -> None:
        with self.assertRaises(ValueError):
            build_bakeoff_draft("   ")
        with self.assertRaises(ValueError):
            build_bakeoff_draft("比稿架构", ["dsh"])

        quotas = _v2_quotas(
            {
                "dsh": {"ratio": 0.05, "context_ratio": 0.20},
                "opencode": {"ratio": 0.90, "context_ratio": 0.20},
                "kimicode": {"ratio": 0.85, "context_ratio": 0.20},
            }
        )
        bo = build_bakeoff_draft(
            "对比缓存层改造方案",
            ["dsh", "kimicode"],
            quotas=quotas,
            today=date(2026, 11, 30),
        )
        self.assertEqual(bo["participants"], ["opencode", "kimicode"])
        paths = list(bo["proposalPaths"].values())
        self.assertEqual(len(paths), 2)
        self.assertEqual(len(set(paths)), 2)
        for p in paths:
            self.assertRegex(p, r"^docs/proposals/bakeoff-[0-9a-f]{8}-[a-z]+\.md$")
            self.assertLessEqual(len(p), 64)
        for sub in bo["subtasks"]:
            self._assert_handoff_shape(sub["handoff"], sub["role"])
            files_sec = next(s for s in sub["handoff"]["sections"] if s["key"] == "files")
            self.assertEqual(files_sec["items"], [sub["proposalPath"]])
            self.assertIn(sub["proposalPath"], sub["deliverable"])

    def test_pinned_discussion_cli_timeout_falls_back_before_http_deadline(self) -> None:
        deadline = 125.0
        clock = [100.0]
        timeouts: list[float] = []

        def run_pinned_cli(*_args, timeout, **_kwargs):
            timeouts.append(timeout)
            clock[0] += timeout + 5.0  # Allow the full Job Object cleanup period.
            return HeadlessProcessResult("timeout", 1, b"", b"")

        def run_posix_cli(*_args, timeout, **_kwargs):
            run_pinned_cli(timeout=timeout)
            raise subprocess.TimeoutExpired("agy", timeout)

        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp) / "agy.exe"
            cli.write_bytes(b"pinned discussion CLI fixture")
            pin = {"path": str(cli), "sha256": hashlib.sha256(cli.read_bytes()).hexdigest()}
            with (
                patch("trisession.lead_router.time.monotonic", side_effect=lambda: clock[0]),
                patch("trisession.headless_job.run_headless_process", side_effect=run_pinned_cli),
                patch("trisession.lead_router.subprocess.run", side_effect=run_posix_cli),
            ):
                res = discuss_with_lead(
                    [{"role": "user", "content": "只讨论方案，不要派工"}],
                    enable_local_cli=True,
                    cli_pins={"antigravity": pin},
                    require_pin=True,
                    deadline=deadline,
                )
                self.assertLess(clock[0], deadline)
                clock[0] = deadline
                with self.assertRaisesRegex(TimeoutError, "lead_timeout"):
                    discuss_with_lead(
                        [{"role": "user", "content": "只讨论方案，不要派工"}],
                        enable_local_cli=True, cli_pins={"antigravity": pin}, require_pin=True,
                        deadline=deadline,
                    )

        self.assertEqual(timeouts, [19.0])
        self.assertEqual(res["source"], "rules_fallback")
        self.assertIn("antigravity_cli_timeout", " ".join(res["warnings"]))
        self.assertTrue(res["discussionState"]["dispatchLocked"])
        self.assertFalse(res["readyToDispatch"])
        self.assertFalse(res["bakeoffSuggested"])
        self.assertIsNone(res["dispatchDraft"])
        self.assertIsNone(res["bakeoffDraft"])

    def test_discuss_with_lead_fallback_chain_and_modes(self) -> None:
        with self.assertRaises(ValueError):
            discuss_with_lead([])
        with self.assertRaises(ValueError):
            discuss_with_lead([{"role": "user", "content": "x"}], mode="unknown")

        # Codex unhealthy + Antigravity healthy -> Antigravity discusser tried first
        call_order: list[str] = []
        quotas = _v2_quotas(
            {
                "codex": {"ratio": 0.08, "context_ratio": 0.30},
                "antigravity": {"ratio": 0.85, "context_ratio": 0.20},
            }
        )

        def codex_disc(prompt, ctx):
            call_order.append("codex")
            return {"reply": "codex reply"}

        def agy_disc(prompt, ctx):
            call_order.append("antigravity")
            return {
                "reply": "建议先隔离方案文件，让 dsh 与 kimicode 各自独立比稿。",
                "title": "只读比稿方案",
                "suggestedRoles": ["dsh", "kimicode"],
                "bakeoffSuggested": True,
                "readyToDispatch": True,
            }

        res = discuss_with_lead(
            [{"role": "user", "content": "先讨论下认证方案怎么设计比较稳妥？"}],
            mode="bakeoff",
            quotas=quotas,
            local_discusser={"codex": codex_disc, "antigravity": agy_disc},
            today=date(2026, 11, 30),
        )
        self.assertEqual(call_order, ["antigravity"])
        self.assertEqual(res["source"], "custom_discusser")
        self.assertEqual(res["controllerUsed"], "antigravity")
        self.assertIsNotNone(res["bakeoffDraft"])
        self.assertEqual(
            set(res["bakeoffDraft"]["proposalPaths"].keys()),
            {"dsh", "kimicode"},
        )
        self.assertRegex(
            res["bakeoffDraft"]["proposalPaths"]["dsh"],
            r"^docs/proposals/bakeoff-[0-9a-f]{8}-dsh\.md$",
        )

        # Fallback to deterministic rules_fallback on timeout/error
        res_fb = discuss_with_lead(
            [{"role": "user", "content": "优化后端认证流程"}],
            mode="discuss",
            local_discusser={
                "codex": lambda p, c: (_ for _ in ()).throw(RuntimeError("offline")),
                "antigravity": lambda p, c: (time.sleep(0.4), {"reply": "late"})[1],
            },
            timeout_sec=0.05,
        )
        self.assertEqual(res_fb["source"], "rules_fallback")
        self.assertEqual(res_fb["controllerUsed"], "rules")
        self.assertTrue(res_fb["reply"])
        self.assertTrue(res_fb["warnings"])
        self.assertIn("dispatchDraft", res_fb)

    def test_synthesize_bakeoff_comparison_and_fallback(self) -> None:
        with self.assertRaises(ValueError):
            synthesize_bakeoff({}, {"dsh": {}})
        snap = {"task": {"id": "TASK-CAFEBABE", "title": "比稿方案"}}
        with self.assertRaises(ValueError):
            synthesize_bakeoff(snap, {})

        proposals = {
            "dsh": {
                "state": "handed-back",
                "receipts": [{"kind": "returned", "publicRef": "RCP-1"}],
                "diffMode": "readable",
                "files": [
                    {
                        "path": "docs/proposals/bakeoff-11223344-dsh.md",
                        "unified": "@@ -0,0 +1,3 @@\n+# 方案 A：状态机分层\n+## 风险缓解\n+保留 High IL 边界",
                    }
                ],
            },
            "kimicode": {
                "state": "executing",
                "receipts": [],
                "diffMode": "none",
                "files": [],
            },
        }
        # Only 1 of 2 roles returned -> progress-only recommendation (recommendedRole MUST be "")
        fb_partial = synthesize_bakeoff(snap, proposals, enable_local_cli=False)
        self.assertEqual(fb_partial["taskRef"], "TASK-CAFEBABE")
        self.assertEqual(fb_partial["source"], "rules_fallback")
        self.assertEqual(fb_partial["recommendedRole"], "")
        self.assertEqual(len(fb_partial["comparison"]), 2)
        dsh_row = next(r for r in fb_partial["comparison"] if r["role"] == "dsh")
        self.assertIn("# 方案 A：状态机分层", dsh_row["headings"])

        # Add 2nd returned readable proposal -> comparison completes & winner selection active
        proposals["kimicode"] = {
            "state": "handed-back",
            "receipts": [{"kind": "returned", "publicRef": "RCP-2"}],
            "diffMode": "readable",
            "files": [
                {
                    "path": "docs/proposals/bakeoff-11223344-kimicode.md",
                    "contentText": "# 方案 B：单层直连\n减少抽象层",
                }
            ],
        }
        fb = synthesize_bakeoff(snap, proposals, enable_local_cli=False)
        self.assertIn(fb["recommendedRole"], {"dsh", "kimicode"})
        self.assertNotEqual(fb["recommendedRole"], "")

        custom = synthesize_bakeoff(
            snap,
            proposals,
            local_synthesizer=lambda p, c: {
                "summary": "dsh 方案结构清晰且已交回。",
                "recommendation": "建议采用 dsh 的状态机分层方案。",
                "recommendedRole": "dsh",
                "comparison": [
                    {
                        "role": "dsh",
                        "files": ["model/invented-file.md"],
                        "strengths": ["结构完整"],
                        "risks": ["需补单测"],
                    },
                    {"role": "kimicode", "strengths": ["快速落地"], "risks": ["扩展性弱"]},
                ],
            },
        )
        self.assertEqual(custom["source"], "custom_synthesizer")
        self.assertEqual(custom["recommendedRole"], "dsh")
        self.assertIn("dsh", custom["recommendation"])
        # Security: model output MUST NOT overwrite comparison[*].files
        custom_dsh = next(r for r in custom["comparison"] if r["role"] == "dsh")
        self.assertEqual(custom_dsh["files"], ["docs/proposals/bakeoff-11223344-dsh.md"])

    def test_bakeoff_verdict_uses_selected_role_for_both_visible_fields(self) -> None:
        proposals = {
            role: {
                "returned": True,
                "files": [{
                    "path": f"docs/proposals/bakeoff-11223344-{role}.md",
                    "contentText": f"# {role} proposal\nConcrete implementation steps.",
                }],
            }
            for role in ("dsh", "opencode")
        }
        for winner, other in (("dsh", "opencode"), ("opencode", "dsh")):
            with self.subTest(winner=winner):
                summary = f"{other} is the better choice for release."
                recommendation = f"Prefer {other} over {winner} for release."
                result = synthesize_bakeoff(
                    {"task": {"id": "TASK-55667788"}}, proposals,
                    local_synthesizer=lambda *_: {
                        "summary": summary, "recommendation": recommendation, "recommendedRole": winner,
                    },
                )
                self.assertEqual(result["recommendedRole"], winner)
                for field, conflicting_text in (("summary", summary), ("recommendation", recommendation)):
                    self.assertNotIn(conflicting_text, result[field])
                    self.assertIn(f"建议优先参考 {winner}", result[field])

    @unittest.skipUnless(os.name == "nt", "Windows production CLI trust")
    def test_production_lead_holds_verified_upgraded_cli_through_execution(self):
        from contextlib import contextmanager

        pin = {"path": r"C:\Old\codex.exe", "sha256": "f" * 64}
        public = Path(r"C:\Deployment\public")
        image = Path(r"C:\Updated\codex.exe")
        holding = []

        @contextmanager
        def trust(role, supplied_pin, *, allow_opt_in, public_dir):
            self.assertEqual((role, supplied_pin, allow_opt_in, public_dir), ("codex", pin, True, public))
            holding.append(True)
            try:
                yield {"path": image, "trust_mode": "authenticode_publisher"}
            finally:
                holding.pop()

        def run(argv, *_args, **kwargs):
            self.assertEqual(holding, [True])
            self.assertEqual(argv[0], str(image))
            self.assertTrue(kwargs.get("use_default_desktop"))
            return HeadlessProcessResult("exited", 0, b'{"reply":"verified"}', b"")

        import sys
        import types
        fake_trust_mod = types.ModuleType("trisession.cli_trust")
        fake_trust_mod.verified_cli = trust  # type: ignore[attr-defined]
        fake_contract_mod = types.ModuleType("trisession.cli_contract")
        version = unittest.mock.MagicMock(return_value="0.174.0")
        fake_contract_mod.verified_cli_version = version  # type: ignore[attr-defined]

        with patch.dict(sys.modules, {
                 "trisession.cli_trust": fake_trust_mod,
                 "trisession.cli_contract": fake_contract_mod,
             }), \
             patch("trisession.headless_job.run_headless_process", side_effect=run):
            result, error = _run_local_lead_cli("codex", "hi", cli_pins={"codex": pin},
                                                require_pin=True, cli_public_dir=public)
        self.assertEqual((result, error, holding), ({"reply": "verified"}, "", []))
        version.assert_called_once()

    def test_adversarial_security_and_boundary_invariants(self) -> None:
        # 1. Deeply nested JSON never raises RecursionError
        self.assertIsNone(_extract_json_object('{"a":' * 5000))
        self.assertIsNone(_extract_json_object('{"response":"{\\"a\\":' * 200))

        # 2. _is_safe_regular_file rejects relative paths & .cmd scripts on Windows
        with tempfile.TemporaryDirectory() as td:
            cmd_file = Path(td) / "codex.cmd"
            cmd_file.write_text("@echo off\r\necho injected\r\n", encoding="utf-8")
            exe_file = Path(td) / "codex.exe"
            exe_file.write_bytes(b"MZ")
            if os.name == "nt":
                self.assertFalse(_is_safe_regular_file(cmd_file))
            self.assertTrue(_is_safe_regular_file(exe_file))
            self.assertFalse(_is_safe_regular_file(Path("relative/codex.exe")))

        # 3. Non-zero CLI exit with JSON stdout is NOT accepted as valid local_cli answer
        with tempfile.TemporaryDirectory() as td:
            fake_exe = Path(td) / "codex.exe"
            fake_exe.write_bytes(b"MZ")
            if os.name == "nt":
                with patch.dict(os.environ, {"TEAMUP_LEAD_CODEX_EXE": str(fake_exe)}), patch(
                    "trisession.headless_job.run_headless_process",
                    return_value=HeadlessProcessResult(
                        "exited",
                        2,
                        b'{"reply":"auth failed"}',
                        b"",
                    ),
                ):
                    parsed, err = _run_local_lead_cli("codex", "-h")
                    self.assertIsNone(parsed)
                    self.assertEqual(err, "codex_cli_exit_2")
            else:
                with patch.dict(os.environ, {"TEAMUP_LEAD_CODEX_EXE": str(fake_exe)}), patch(
                    "trisession.lead_router.subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        args=["codex.exe"],
                        returncode=2,
                        stdout='{"reply":"auth failed"}',
                        stderr="",
                    ),
                ):
                    parsed, err = _run_local_lead_cli("codex", "-h")
                    self.assertIsNone(parsed)
                    self.assertEqual(err, "codex_cli_exit_2")

            # 3b. Pinned SHA verification blocks tampered/unpinned executables (Blocker 4)
            bad_pin = {"codex": {"path": str(fake_exe), "sha256": "0" * 64}}
            parsed_pin, err_pin = _run_local_lead_cli(
                "codex", "hi", cli_pins=bad_pin, require_pin=True,
            )
            self.assertIsNone(parsed_pin)
            self.assertEqual(err_pin, "codex_cli_sha256_mismatch")
            parsed_missing, err_missing = _run_local_lead_cli(
                "codex", "hi", cli_pins={}, require_pin=True,
            )
            self.assertIsNone(parsed_missing)
            self.assertEqual(err_missing, "codex_cli_pin_missing")

        # 4. Bake-off rejects/excludes codex even when backend peer pool exhausted
        with self.assertRaises(ValueError):
            build_bakeoff_draft("架构比稿", ["codex", "antigravity"])
        quotas = _v2_quotas(
            {
                "dsh": {"ratio": 0.05, "context_ratio": 0.20},
                "opencode": {"ratio": 0.90, "context_ratio": 0.20},
                "codex": {"ratio": 0.95, "context_ratio": 0.10},
                "kimicode": {"ratio": 0.85, "context_ratio": 0.20},
            }
        )
        bo = build_bakeoff_draft("后端重构", ["dsh", "opencode"], quotas=quotas, today=date(2026, 11, 30))
        self.assertNotIn("codex", bo["participants"])
        self.assertEqual(set(bo["participants"]), {"dsh", "opencode"})

        # 5. synthesize_bakeoff handles string files/strengths without char splitting & redacts secrets
        snap = {"task": {"id": "TASK-11223344", "title": "安全比稿"}}
        syn = synthesize_bakeoff(
            snap,
            {
                "dsh": {
                    "state": "handed-back",
                    "returned": True,
                    "receipts": [{"kind": "returned"}],
                    "files": [{"path": "docs/proposals/bakeoff-11223344-dsh.md", "contentText": "# DSH 提案\n具体方案正文"}],
                }
            },
            local_synthesizer=lambda p, c: {
                "summary": "token=sk-secret-1234567890abcdef",
                "recommendation": "建议选 dsh",
                "recommendedRole": "dsh",
                "comparison": [
                    {"role": "dsh", "files": "should-not-split", "strengths": "bad-str", "risks": ["ok"]},
                ],
            },
        )
        self.assertNotIn("sk-secret-1234567890abcdef", syn["summary"])
        dsh_row = syn["comparison"][0]
        self.assertEqual(dsh_row["files"], ["docs/proposals/bakeoff-11223344-dsh.md"])
        self.assertEqual(dsh_row["strengths"], [])
        self.assertEqual(dsh_row["risks"], ["ok"])

    def test_phase11_1_multiturn_carryforward_ready_gate_and_transcript_parity(self) -> None:
        # Blocker 1: unresolved -> drafts remain None & readyToDispatch=False
        unresolved = discuss_with_lead(
            [{"role": "user", "content": "重构缓存和路由，具体方案还没定，先聊聊"}],
            mode="discuss",
            enable_local_cli=False,
        )
        self.assertFalse(unresolved["readyToDispatch"])
        self.assertIsNone(unresolved["bakeoffDraft"])
        self.assertIsNone(unresolved["dispatchDraft"])

        # Blocker 1: Multi-turn carry-forward preserves option B definition & prior constraints in BOTH drafts
        turns = [
            {"role": "user", "content": "优化状态机，要求零外网依赖且保留 High IL 审批边界"},
            {
                "role": "assistant",
                "content": "方案 A：全量内存重算\n方案 B：WAL 增量索引 + 只读快照校验",
            },
            {"role": "user", "content": "按方案 B"},
        ]
        confirmed = discuss_with_lead(
            turns,
            mode="discuss",
            preferred_roles=["dsh", "opencode"],
            enable_local_cli=False,
        )
        self.assertTrue(confirmed["readyToDispatch"])
        self.assertIn("WAL", confirmed["bakeoffDraft"]["scope"])
        self.assertIn("High IL", confirmed["bakeoffDraft"]["scope"])
        self.assertIn("WAL", confirmed["dispatchDraft"]["scope"])
        self.assertIn("High IL", confirmed["dispatchDraft"]["scope"])

        # Blocker 5: tabs -> 4 spaces, ZWJ emoji preserved, bounded <= 2400 chars
        noisy = "第一行\t缩进\t" + ("字" * 2600) + "👨‍💻"
        norm = sanitize_transcript_text(noisy)
        self.assertLessEqual(len(norm), 2400)
        self.assertNotIn("\t", norm)
        emoji_norm = sanitize_transcript_text("缩进:\t开发 👨‍💻 完成")
        self.assertEqual(emoji_norm, "缩进:    开发 👨‍💻 完成")

    def test_phase12_prefix_pinning_context_ratio_and_session_reuse(self) -> None:
        from trisession.lead_router import (
            LEAD_BAKEOFF_STATIC_PREFIX,
            LEAD_DISCUSS_STATIC_PREFIX,
            SESSION_REUSE_CONTEXT_CAP,
            compute_prefix_sha256,
            estimate_context_ratio,
        )

        # Static prefixes remain byte-stable and non-empty
        self.assertIn("Operate strictly READ-ONLY", LEAD_DISCUSS_STATIC_PREFIX)
        self.assertIn("comparison of sealed worker bake-off proposals", LEAD_BAKEOFF_STATIC_PREFIX)

        spec = {"mode": "discuss", "goal": "保持前缀稳定", "constraints": ["只读"]}
        sha_a = compute_prefix_sha256(LEAD_DISCUSS_STATIC_PREFIX, spec)
        sha_b = compute_prefix_sha256(LEAD_DISCUSS_STATIC_PREFIX, dict(spec))
        self.assertEqual(sha_a, sha_b)
        self.assertEqual(len(sha_a), 64)

        # Two turns with the same initial goal/constraint produce identical prefixSha256 & reuse eligibility
        turn1 = discuss_with_lead(
            [{"role": "user", "content": "优化状态机，约束：只读分析，不改文件"}],
            mode="discuss",
            preferred_roles=["dsh", "opencode"],
            enable_local_cli=False,
        )
        turn2 = discuss_with_lead(
            [
                {"role": "user", "content": "优化状态机，约束：只读分析，不改文件"},
                {"role": "assistant", "content": turn1["reply"]},
                {"role": "user", "content": "必须保留 High IL 并按方案 B 继续补充测试边界"},
            ],
            mode="discuss",
            preferred_roles=["dsh", "opencode"],
            enable_local_cli=False,
        )
        self.assertEqual(turn1["cacheHints"]["prefixSha256"], turn2["cacheHints"]["prefixSha256"])
        self.assertTrue(turn2["cacheHints"]["sessionReuseEligible"])
        self.assertFalse(turn2["cacheHints"]["shouldResetSession"])

        # Antigravity reuses valid session ID when contextRatio < 0.70, emits --conversation, captures new ID
        from trisession.headless_job import HeadlessProcessResult
        seen_argvs: list[list[str]] = []
        payload_bytes = json.dumps({
            "status": "SUCCESS",
            "conversation_id": "ag-sess-next",
            "response": json.dumps({
                "reply": "收到，继续讨论。",
                "title": "复用会话",
                "suggestedRoles": ["dsh", "opencode"],
                "bakeoffSuggested": False,
                "readyToDispatch": False,
            }),
        }).encode("utf-8")

        def fake_headless(argv, cwd, **_kw):
            seen_argvs.append(list(argv))
            return HeadlessProcessResult("exited", 0, payload_bytes, b"")

        def fake_subproc(argv, **_kw):
            seen_argvs.append(list(argv))
            return Mock(returncode=0, stdout=payload_bytes.decode("utf-8"), stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy exe\n")
            pin = {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}
            with patch("trisession.headless_job.run_headless_process", side_effect=fake_headless), \
                 patch("trisession.lead_router.subprocess.run", side_effect=fake_subproc):
                resumed = discuss_with_lead(
                    [{"role": "user", "content": "继续讨论缓存策略"}],
                    mode="discuss",
                    quotas={"antigravity": {"remainingRatio": 0.9, "contextRatio": 0.1}, "codex": {"remainingRatio": 0.0}},
                    enable_local_cli=True,
                    cli_pins={"antigravity": pin},
                    require_pin=True,
                    resume_session_id="ag-sess-prev",
                )
        self.assertEqual(resumed["controllerUsed"], "antigravity")
        self.assertTrue(resumed["cacheHints"]["sessionReused"])
        self.assertEqual(resumed["cacheHints"]["returnedSessionId"], "ag-sess-next")
        self.assertIn("--conversation", seen_argvs[0])
        self.assertEqual(seen_argvs[0][seen_argvs[0].index("--conversation") + 1], "ag-sess-prev")

        # Unsafe session ID (including leading dash) must be rejected cleanly
        for bad_resume in ("../bad;id", "--help-flag"):
            seen_argvs.clear()
            with tempfile.TemporaryDirectory() as tmp:
                agy_exe = Path(tmp) / "agy.exe"
                agy_exe.write_bytes(b"fake agy exe\n")
                pin = {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}
                with patch("trisession.headless_job.run_headless_process", side_effect=fake_headless), \
                     patch("trisession.lead_router.subprocess.run", side_effect=fake_subproc):
                    bad_sid = discuss_with_lead(
                        [{"role": "user", "content": "测试非法会话 ID"}],
                        mode="discuss",
                        quotas={"antigravity": {"remainingRatio": 0.9, "contextRatio": 0.1}, "codex": {"remainingRatio": 0.0}},
                        enable_local_cli=True,
                        cli_pins={"antigravity": pin},
                        require_pin=True,
                        resume_session_id=bad_resume,
                    )
            self.assertFalse(bad_sid["cacheHints"]["sessionReused"])
            self.assertNotIn("--conversation", seen_argvs[0])

        # Context ratio >= 0.70 triggers automatic reset (no --conversation passed, shouldResetSession=True)
        heavy_msgs = []
        for idx in range(16):
            heavy_msgs.append({"role": "user" if idx % 2 == 0 else "assistant", "content": "A" * 2000})
        heavy_msgs.append({"role": "user", "content": "最后一问"})
        self.assertGreaterEqual(estimate_context_ratio(heavy_msgs), SESSION_REUSE_CONTEXT_CAP)
        seen_argvs.clear()
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy exe\n")
            pin = {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}
            with patch("trisession.headless_job.run_headless_process", side_effect=fake_headless), \
                 patch("trisession.lead_router.subprocess.run", side_effect=fake_subproc):
                reset_res = discuss_with_lead(
                    heavy_msgs,
                    mode="discuss",
                    quotas={"antigravity": {"remainingRatio": 0.9, "contextRatio": 0.1}, "codex": {"remainingRatio": 0.0}},
                    enable_local_cli=True,
                    cli_pins={"antigravity": pin},
                    require_pin=True,
                    resume_session_id="ag-sess-prev",
                )
        self.assertTrue(reset_res["cacheHints"]["shouldResetSession"])
        self.assertFalse(reset_res["cacheHints"]["sessionReused"])
        self.assertEqual(reset_res["cacheHints"]["returnedSessionId"], "")
        self.assertNotIn("--conversation", seen_argvs[0])

    def test_blocker3_4_5_explicit_no_dispatch_early_constraints_and_unreturned_bakeoff(self) -> None:
        # 1. Explicit no-dispatch / compare-only intent must block draft generation even if model says readyToDispatch=True
        no_disp = discuss_with_lead(
            [{"role": "user", "content": "只比较两个方案，不要派工"}],
            mode="discuss",
            local_discusser=lambda _p, _c: {
                "reply": "已比较方案 A 与方案 B。",
                "title": "仅比较方案",
                "suggestedRoles": ["dsh", "opencode"],
                "bakeoffSuggested": True,
                "readyToDispatch": True,
            },
        )
        self.assertFalse(no_disp["readyToDispatch"])
        self.assertIsNone(no_disp["dispatchDraft"])
        self.assertIsNone(no_disp["bakeoffDraft"])

        no_disp_bakeoff = discuss_with_lead(
            [{"role": "user", "content": "不得改动账本表结构，先只比较两个方案，不要派工"}],
            mode="bakeoff",
            local_discusser=lambda _p, _c: {
                "reply": "只比较方案 A 与方案 B，暂不派工。",
                "title": "仅比较比稿",
                "suggestedRoles": ["dsh", "opencode"],
                "bakeoffSuggested": True,
                "readyToDispatch": True,
            },
        )
        self.assertFalse(no_disp_bakeoff["readyToDispatch"])
        self.assertFalse(no_disp_bakeoff["bakeoffSuggested"])
        self.assertIsNone(no_disp_bakeoff["bakeoffDraft"])

        # 2. Early Turn-1 hard constraints (including comma-joined & 不得/不能/仅限) survive 7+ turns
        seven_turns = [
            {"role": "user", "content": "目标：重构任务派单。不得改动账本表结构，先只比较两个方案，不能引入新依赖"},
            {"role": "assistant", "content": "方案 A：全量内存；方案 B：WAL 增量索引"},
        ]
        for idx_t in range(2, 7):
            seven_turns.append({"role": "user", "content": f"第 {idx_t} 轮细节确认" if idx_t < 6 else "好的，按方案 B 推进"})
            if idx_t < 6:
                seven_turns.append({"role": "assistant", "content": f"已确认第 {idx_t} 轮"})
        seen_ctxs: list[dict[str, object]] = []
        confirmed = discuss_with_lead(
            seven_turns,
            mode="discuss",
            preferred_roles=["dsh", "opencode"],
            local_discusser=lambda _p, ctx: (
                seen_ctxs.append(dict(ctx)),
                {
                    "reply": "已按方案 B 与全部历史约束收敛。",
                    "title": "重构任务派单",
                    "conclusion": "方案 B：WAL 增量索引",
                    "constraints": ["补充仅限局部测试"],
                    "suggestedRoles": ["dsh", "opencode"],
                    "readyToDispatch": True,
                },
            )[1],
        )
        self.assertTrue(confirmed["readyToDispatch"])
        pinned_init = json.dumps(seen_ctxs[0]["pinnedSpec"], ensure_ascii=False)
        carry_json = json.dumps(seen_ctxs[0]["carryforward"], ensure_ascii=False)
        self.assertIn("不得改动账本表结构", pinned_init)
        self.assertIn("不能引入新依赖", pinned_init)
        self.assertIn("不得改动账本表结构", carry_json)
        self.assertIn("不能引入新依赖", carry_json)
        from trisession.lead_router import _build_discuss_cli_prompt
        cli_prompt = _build_discuss_cli_prompt(
            seen_ctxs[0]["pinnedSpec"], seven_turns, carryforward=seen_ctxs[0]["carryforward"]
        )
        self.assertIn("不得改动账本表结构", cli_prompt)
        self.assertIn("不能引入新依赖", cli_prompt)
        for key in ("dispatchDraft", "bakeoffDraft"):
            scope_text = confirmed[key]["scope"]
            self.assertIn("不得改动账本表结构", scope_text)
            self.assertIn("不能引入新依赖", scope_text)

        # 3. synthesize_bakeoff NEVER recommends or echoes recommendation text for an unreturned member
        syn = synthesize_bakeoff(
            {"task": {"id": "TASK-55667788", "title": "三人比稿"}},
            {
                "dsh": {"state": "handed-back", "returned": True, "receipts": [{"kind": "returned"}], "files": [{"path": "docs/proposals/bakeoff-11223344-dsh.md", "contentText": "# DSH\n方案细节"}]},
                "opencode": {"state": "handed-back", "returned": True, "receipts": [{"kind": "returned"}], "files": [{"path": "docs/proposals/bakeoff-11223344-opencode.md", "contentText": "# OpenCode\n方案细节"}]},
                "kimicode": {"state": "executing", "returned": False, "receipts": [], "files": []},
            },
            local_synthesizer=lambda _p, _c: {
                "summary": "汇总完成",
                "recommendation": "建议 kimicode",
                "recommendedRole": "kimicode",
            },
        )
        self.assertIn(syn["recommendedRole"], ("dsh", "opencode"))
        self.assertNotEqual(syn["recommendedRole"], "kimicode")
        self.assertNotIn("kimicode", syn["recommendation"])

    def test_group3_4_5_bakeoff_neutral_rows_persistent_nodispatch_lock_and_envelope_sid(self) -> None:
        # 1. Persistent no-dispatch lock across follow-up turns in BOTH discuss & bakeoff modes until explicit unlock
        followup_turns = [
            {"role": "user", "content": "只比较两个方案，不要派工"},
            {"role": "assistant", "content": "已对比方案 A 与方案 B。"},
            {"role": "user", "content": "继续分析方案 A 的维护成本"},
        ]
        for m in ("discuss", "bakeoff"):
            locked_res = discuss_with_lead(
                followup_turns,
                mode=m,
                local_discusser=lambda _p, _c: {
                    "reply": "方案 A 维护成本更低。",
                    "title": "方案 A 分析",
                    "suggestedRoles": ["dsh", "opencode"],
                    "bakeoffSuggested": True,
                    "readyToDispatch": True,
                },
            )
            self.assertFalse(locked_res["readyToDispatch"], msg=f"Follow-up must keep readyToDispatch=False in {m}")
            self.assertIsNone(locked_res["dispatchDraft"])
            self.assertIsNone(locked_res["bakeoffDraft"])
            if m == "bakeoff":
                self.assertFalse(locked_res["bakeoffSuggested"])

        # Negated dispatch phrases & non-authoritative questions NEVER unlock
        for blocked_followup in (
            "还不能开始派工",
            "禁止现在开始派工",
            "如果方案 A 性能达标，现在开始派工",
            "虽然可以开始派工，但还是再看看",
            "确认方案 A 的执行风险",
            "暂不建议现在派工",
            "什么时候可以开始派工？",
            "先聊聊派工方案",
            "如果以后可以派工的话再说",
        ):
            for m in ("discuss", "bakeoff"):
                still_locked = discuss_with_lead(
                    [
                        *followup_turns,
                        {"role": "assistant", "content": "方案 A 维护成本更低。"},
                        {"role": "user", "content": blocked_followup},
                    ],
                    mode=m,
                    local_discusser=lambda _p, _c: {
                        "reply": "好的。",
                        "title": "锁定校验",
                        "suggestedRoles": ["dsh", "opencode"],
                        "bakeoffSuggested": True,
                        "readyToDispatch": True,
                    },
                )
                self.assertFalse(still_locked["readyToDispatch"], msg=f"{blocked_followup!r} unlocked {m}!")
                self.assertIsNone(still_locked["dispatchDraft"])
                self.assertIsNone(still_locked["bakeoffDraft"])
                self.assertTrue(still_locked["discussionState"]["dispatchLocked"])

        # Stateful discussion_state preserves Turn-6 lock & constraint even outside window, unlocks only on authorization,
        # and stays unlocked on later ordinary turns despite Turn-1 still being anchored in the context window.
        state_locked = discuss_with_lead(
            [
                {"role": "user", "content": "比较方案 A 和 B，暂不派工"},
                {"role": "assistant", "content": "已分析。"},
                {"role": "user", "content": "继续补充性能对比"},
            ],
            mode="discuss",
            discussion_state={
                "dispatchLocked": True,
                "constraints": ["保留只读离线归档"],
                "pinnedGoal": "架构方案评估",
            },
            enable_local_cli=False,
        )
        self.assertFalse(state_locked["readyToDispatch"])
        self.assertIn("保留只读离线归档", state_locked["reply"])
        self.assertTrue(state_locked["discussionState"]["dispatchLocked"])

        state_unlocked = discuss_with_lead(
            [
                {"role": "user", "content": "比较方案 A 和 B，暂不派工"},
                {"role": "assistant", "content": "已分析。"},
                {"role": "user", "content": "现在确认按方案 B 推进，可以开始派工"},
            ],
            mode="discuss",
            discussion_state=state_locked["discussionState"],
            enable_local_cli=False,
        )
        self.assertTrue(state_unlocked["readyToDispatch"])
        self.assertFalse(state_unlocked["discussionState"]["dispatchLocked"])
        self.assertIn("保留只读离线归档", state_unlocked["dispatchDraft"]["scope"])

        state_after_unlock = discuss_with_lead(
            [
                {"role": "user", "content": "比较方案 A 和 B，暂不派工"},
                {"role": "assistant", "content": "已准备派工。"},
                {"role": "user", "content": "补充一句普通说明"},
            ],
            mode="discuss",
            discussion_state=state_unlocked["discussionState"],
            enable_local_cli=False,
        )
        self.assertTrue(state_after_unlock["readyToDispatch"])
        self.assertFalse(state_after_unlock["discussionState"]["dispatchLocked"])
        self.assertIn("保留只读离线归档", state_after_unlock["dispatchDraft"]["scope"])

        unlocked_res = discuss_with_lead(
            [
                *followup_turns,
                {"role": "assistant", "content": "方案 A 维护成本更可控。"},
                {"role": "user", "content": "取消暂不派工，确认按方案 A 开始派工"},
            ],
            mode="discuss",
            local_discusser=lambda _p, _c: {
                "reply": "收到，准备派工。",
                "title": "方案 A 派工",
                "suggestedRoles": ["dsh", "opencode"],
                "readyToDispatch": True,
            },
        )
        self.assertTrue(unlocked_res["readyToDispatch"])
        self.assertIsNotNone(unlocked_res["dispatchDraft"])

        # Mixed same-clause constraint + no-dispatch keeps the constraint while locking dispatch
        mixed_clause = discuss_with_lead(
            [{"role": "user", "content": "不要派工且必须保留 High IL"}],
            mode="discuss",
            enable_local_cli=False,
        )
        self.assertFalse(mixed_clause["readyToDispatch"])
        self.assertIn("必须保留 High IL", mixed_clause["reply"])

        # 2. Pending role NEVER leaks into comparison strengths (model OR fallback_rows), summary, or recommendation
        proposals_partial = {
            "dsh": {"state": "handed-back", "returned": True, "receipts": [{"kind": "returned"}], "files": [{"path": "docs/proposals/bakeoff-11223344-dsh.md", "contentText": "# DSH\n细节"}]},
            "opencode": {"state": "handed-back", "returned": True, "receipts": [{"kind": "returned"}], "files": [{"path": "docs/proposals/bakeoff-11223344-opencode.md", "contentText": "# OC\n细节"}]},
            "kimicode": {"state": "executing", "returned": False, "receipts": [], "files": [{"path": "docs/proposals/bakeoff-11223344-kimicode.md"}]},
        }
        syn_comp = synthesize_bakeoff(
            {"task": {"id": "TASK-55667788", "title": "比稿防泄漏"}},
            proposals_partial,
            local_synthesizer=lambda _p, _c: {
                "summary": "推荐待交回的 Kimi 方案，优于 dsh",
                "recommendation": "建议采用 kimi_code 的实现",
                "recommendedRole": "kimicode",
                "comparison": [
                    {"role": "dsh", "strengths": ["已交回", "优于 kimicode 方案"], "risks": []},
                ],
            },
        )
        self.assertIn(syn_comp["recommendedRole"], ("dsh", "opencode"))
        self.assertNotIn("提案文件", json.dumps(syn_comp["comparison"][2], ensure_ascii=False))
        kc_row = next(r for r in syn_comp["comparison"] if r["role"] == "kimicode")
        self.assertEqual(kc_row["strengths"], [])
        dsh_row = next(r for r in syn_comp["comparison"] if r["role"] == "dsh")
        self.assertEqual(dsh_row["strengths"], ["已交回"])
        self.assertNotIn("推荐待交回", syn_comp["summary"])
        self.assertNotIn("kimi", syn_comp["recommendation"].lower())

        # Indirect unreturned member prose, missing recommendedRole, or whitespace contentText -> strictly grounded
        syn_indirect = synthesize_bakeoff(
            {"task": {"id": "TASK-55667788", "title": "间接指代过滤"}},
            proposals_partial,
            local_synthesizer=lambda _p, _c: {
                "summary": "dsh 与 opencode 已交回，但建议优先采用尚未交回成员的方案。",
                "recommendation": "建议优先采用尚未交回成员的方案，暂缓定稿。",
                "recommendedRole": "dsh",
            },
        )
        self.assertEqual(syn_indirect["recommendedRole"], "dsh")
        self.assertNotIn("尚未交回成员的方案", syn_indirect["summary"])
        self.assertNotIn("尚未交回成员的方案", syn_indirect["recommendation"])
        self.assertIn("dsh", syn_indirect["recommendation"])

        syn_missing_role = synthesize_bakeoff(
            {"task": {"id": "TASK-55667788", "title": "缺失结构化推荐"}},
            proposals_partial,
            local_synthesizer=lambda _p, _c: {
                "summary": "建议优先采用第三位成员的新架构。",
                "recommendation": "建议优先采用尚未交回者的实现。",
                "recommendedRole": "",
            },
        )
        self.assertIn(syn_missing_role["recommendedRole"], ("dsh", "opencode"))
        self.assertNotIn("第三位成员", syn_missing_role["summary"])
        self.assertNotIn("尚未交回", syn_missing_role["recommendation"])

        syn_whitespace = synthesize_bakeoff(
            {"task": {"id": "TASK-55667788", "title": "空正文隔离"}},
            {
                **{k: proposals_partial[k] for k in ("dsh", "opencode")},
                "kimicode": {
                    "state": "handed-back",
                    "returned": True,
                    "receipts": [{"kind": "returned"}],
                    "files": [{"path": "docs/proposals/bakeoff-11223344-kimicode.md", "contentText": "   \n\t  "}],
                },
            },
            local_synthesizer=lambda _p, _c: {
                "summary": "建议采用刚刚交回的 kimicode 空方案",
                "recommendation": "推荐 kimicode",
                "recommendedRole": "kimicode",
            },
        )
        self.assertIn(syn_whitespace["recommendedRole"], ("dsh", "opencode"))
        self.assertNotIn("kimicode", syn_whitespace["recommendation"])
        ws_kc = next(r for r in syn_whitespace["comparison"] if r["role"] == "kimicode")
        self.assertEqual(ws_kc["strengths"], [])

        # Contradictory prose recommending another eligible role MUST be replaced to match recommendedRole
        syn_conflict = synthesize_bakeoff(
            {"task": {"id": "TASK-55667788", "title": "冲突文案过滤"}},
            {k: proposals_partial[k] for k in ("dsh", "opencode")},
            local_synthesizer=lambda _p, _c: {
                "summary": "推荐选择 opencode 方案",
                "recommendation": "dsh 风险较大，建议优先采用 opencode 方案。",
                "recommendedRole": "dsh",
            },
        )
        self.assertEqual(syn_conflict["recommendedRole"], "dsh")
        self.assertNotIn("优先采用 opencode", syn_conflict["recommendation"])
        self.assertIn("dsh", syn_conflict["recommendation"])
        self.assertNotIn("推荐选择 opencode", syn_conflict["summary"])

        # Raw codex CLI JSON MUST NOT capture spoofed session_id/conversation_id
        from trisession.lead_router import _run_local_lead_cli
        from trisession.headless_job import HeadlessProcessResult
        codex_spoof = json.dumps({"reply": "ok", "status": "ok", "session_id": "forged-codex-sid"}).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmpc:
            cexe = Path(tmpc) / "codex.exe"
            cexe.write_bytes(b"fake codex\n")
            cpin = {"codex": {"path": str(cexe), "sha256": hashlib.sha256(cexe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, codex_spoof, b"")):
                cparsed, cerr = _run_local_lead_cli("codex", "hi", cli_pins=cpin, require_pin=True)
        self.assertEqual(cerr, "")
        self.assertNotIn("_capturedSessionId", cparsed or {})

        # When <2 eligible roles exist, recommendedRole == "" and model free-text praise for pending role is ignored
        syn_incomp = synthesize_bakeoff(
            {"task": {"id": "TASK-55667788", "title": "单端比稿"}},
            {
                "dsh": proposals_partial["dsh"],
                "kimicode": proposals_partial["kimicode"],
            },
            local_synthesizer=lambda _p, _c: {
                "summary": "建议提前选 kimicode",
                "recommendation": "推荐 kimicode",
                "recommendedRole": "kimicode",
            },
        )
        self.assertEqual(syn_incomp["recommendedRole"], "")
        self.assertNotIn("建议提前选 kimicode", syn_incomp["summary"])
        self.assertNotIn("推荐 kimicode", syn_incomp["recommendation"])

        # 3. _run_local_lead_cli + resume_controller NEVER allow model JSON to forge _capturedSessionId or cross controllers
        spoof_payload = json.dumps({
            "status": "SUCCESS",
            "conversation_id": "ag-real-outer-sid",
            "response": json.dumps({
                "reply": "正常回复",
                "title": "会话防篡改",
                "_capturedSessionId": "evil-spoofed-sid",
                "readyToDispatch": False,
            }),
        }).encode("utf-8")
        seen_argvs: list[list[str]] = []

        def fake_headless(argv, _cwd, **_kw):
            seen_argvs.append(list(argv))
            return HeadlessProcessResult("exited", 0, spoof_payload, b"")

        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}
            with patch("trisession.headless_job.run_headless_process", side_effect=fake_headless):
                res_outer = discuss_with_lead(
                    [{"role": "user", "content": "测试信封会话 ID"}],
                    mode="discuss",
                    quotas={"antigravity": {"remainingRatio": 0.9, "contextRatio": 0.1}, "codex": {"remainingRatio": 0.0}},
                    enable_local_cli=True,
                    cli_pins={"antigravity": pin},
                    require_pin=True,
                    resume_session_id="ag-prev-sid",
                    resume_controller="codex",
                )
        self.assertEqual(res_outer["cacheHints"]["returnedSessionId"], "ag-real-outer-sid")
        self.assertNotIn("--conversation", seen_argvs[0])
        self.assertFalse(res_outer["cacheHints"]["sessionReused"])

    def test_high_difficulty_backend_task_prioritizes_codex_in_rule_plan(self) -> None:
        res = plan_task_dispatch(
            "重构核心并发调度引擎与安全锁机制",
            quotas={
                "codex": {"remainingRatio": 0.92, "contextRatio": 0.15},
                "dsh": {"remainingRatio": 0.80, "contextRatio": 0.10},
                "opencode": {"remainingRatio": 0.85, "contextRatio": 0.10},
            },
            local_planner=lambda _p, _c: None,
        )
        self.assertEqual(res["plannerUsed"], "rules")
        sub_roles = [item["role"] for item in res["subtasks"]]
        self.assertEqual(sub_roles[0], "codex")

    def test_v032_discuss_stream_parser_chunk_boundaries_tags_and_legacy_json(self) -> None:
        from trisession.lead_router import _DiscussStreamParser

        # 1) 1-char incremental feeding of <thinking> + reply (containing `<`) + <teamup_meta>
        think_chunks: list[str] = []
        reply_chunks: list[str] = []
        parser = _DiscussStreamParser(on_thinking=think_chunks.append, on_reply=reply_chunks.append)
        full_sample = (
            "  <thinking>\n意图：诊断问题\n取舍：暂不派工\n</thinking>\n"
            "这是正文回复，包含比较表达式 a < b 不会截断。\n"
            "<teamup_meta>{\"title\":\"思考展示定位\",\"readyToDispatch\":false,\"suggestedRoles\":[\"opencode\"]}</teamup_meta>"
        )
        for ch in full_sample:
            parser.feed(ch)
        think_out, reply_out, meta_out = parser.finalize()
        self.assertEqual("".join(think_chunks).strip(), "意图：诊断问题\n取舍：暂不派工")
        self.assertEqual(think_out, "意图：诊断问题\n取舍：暂不派工")
        self.assertEqual("".join(reply_chunks).strip(), "这是正文回复，包含比较表达式 a < b 不会截断。")
        self.assertEqual(reply_out, "这是正文回复，包含比较表达式 a < b 不会截断。")
        self.assertNotIn("<thinking>", "".join(reply_chunks))
        self.assertNotIn("<teamup_meta>", "".join(reply_chunks))
        self.assertIsInstance(meta_out, dict)
        self.assertEqual(meta_out["title"], "思考展示定位")
        self.assertFalse(meta_out["readyToDispatch"])

        # 2) Legacy pure JSON buffered silently (zero raw `{` leaked to reply stream)
        leg_reply: list[str] = []
        p_leg = _DiscussStreamParser(on_reply=leg_reply.append)
        raw_leg = json.dumps({"reply": "旧格式回复", "title": "兼容测试", "readyToDispatch": True}, ensure_ascii=False)
        for i in range(0, len(raw_leg), 3):
            p_leg.feed(raw_leg[i:i + 3])
        self.assertEqual(leg_reply, [])
        _, r_leg, m_leg = p_leg.finalize()
        self.assertEqual(r_leg, "旧格式回复")
        self.assertTrue(m_leg["readyToDispatch"])

        # 3) Markdown code fence (non-JSON) falls back cleanly to plain reply
        p_md = _DiscussStreamParser()
        p_md.feed("```python\nprint(1)\n```")
        _, r_md, m_md = p_md.finalize()
        self.assertIn("print(1)", r_md)
        self.assertIsNone(m_md)

        # 4) Unclosed <thinking> before EOF never produces empty reply
        p_unclosed = _DiscussStreamParser()
        p_unclosed.feed("<thinking>模型未闭合标签的回复")
        t_u, r_u, m_u = p_unclosed.finalize()
        self.assertEqual(t_u, "")
        self.assertEqual(r_u, "模型未闭合标签的回复")
        self.assertIsNone(m_u)

    def test_v032_stream_cli_agy_and_codex_jsonl_and_honest_cli_degraded_fallback(self) -> None:
        from trisession.headless_job import HeadlessProcessResult

        # 1) AGY stream-json emits live thinking_delta + reply_delta + captures conversation_id
        agy_lines = [
            json.dumps({"event": "init", "conversation_id": "ag-stream-001"}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "thought", "text_delta": "原生思考：检查配置"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "<thinking>补充判断：先不派工</thinking>\n这是流式"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "回复内容。\n<teamup_meta>{\"title\":\"流式测试\",\"readyToDispatch\":false}</teamup_meta>"}}),
            json.dumps({"event": "result", "result": {"conversation_id": "ag-stream-001", "status": "SUCCESS", "response": ""}}),
        ]
        agy_bytes = ("\n".join(agy_lines) + "\n").encode("utf-8")

        def fake_agy_headless(argv, _cwd, **kw):
            on_out = kw.get("on_output")
            if callable(on_out):
                for raw_l in agy_lines:
                    on_out("stdout", (raw_l + "\n").encode("utf-8"))
            return HeadlessProcessResult("exited", 0, agy_bytes, b"")

        events_seen: list[dict[str, object]] = []
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}
            with patch("trisession.headless_job.run_headless_process", side_effect=fake_agy_headless):
                res = discuss_with_lead(
                    [{"role": "user", "content": "你的思考过程为什么没展示？"}],
                    mode="discuss",
                    lead_role="antigravity",
                    enable_local_cli=True,
                    cli_pins={"antigravity": pin},
                    require_pin=True,
                    on_event=events_seen.append,
                )
        self.assertEqual(res["source"], "local_cli")
        self.assertEqual(res["controllerUsed"], "antigravity")
        self.assertEqual(res["reply"], "这是流式回复内容。")
        self.assertIn("原生思考：检查配置", res["thinking"])
        self.assertIn("补充判断：先不派工", res["thinking"])
        self.assertFalse(res["readyToDispatch"])
        self.assertEqual(res["cacheHints"]["returnedSessionId"], "ag-stream-001")
        ev_types = [e["type"] for e in events_seen]
        self.assertIn("status", ev_types)
        self.assertIn("thinking_delta", ev_types)
        self.assertIn("reply_delta", ev_types)

        # 2) Codex exec --json emits reasoning + agent_message, NEVER captures _capturedSessionId
        codex_lines = [
            json.dumps({"type": "thread.started", "thread_id": "codex-thread-never-capture"}),
            json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "Codex 推理步骤"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Codex 直接答复。\n<teamup_meta>{\"title\":\"Codex答复\",\"readyToDispatch\":false}</teamup_meta>"}}),
            json.dumps({"type": "turn.completed"}),
        ]
        codex_bytes = ("\n".join(codex_lines) + "\n").encode("utf-8")

        def fake_codex_headless(argv, _cwd, **kw):
            on_out = kw.get("on_output")
            if callable(on_out):
                for raw_l in codex_lines:
                    on_out("stdout", (raw_l + "\n").encode("utf-8"))
            return HeadlessProcessResult("exited", 0, codex_bytes, b"")

        with tempfile.TemporaryDirectory() as tmp:
            cexe = Path(tmp) / "codex.exe"
            cexe.write_bytes(b"fake codex\n")
            cpin = {"path": str(cexe), "sha256": hashlib.sha256(cexe.read_bytes()).hexdigest()}
            with patch("trisession.headless_job.run_headless_process", side_effect=fake_codex_headless):
                res_c = discuss_with_lead(
                    [{"role": "user", "content": "解释下超时原因"}],
                    mode="discuss",
                    lead_role="codex",
                    enable_local_cli=True,
                    cli_pins={"codex": cpin},
                    require_pin=True,
                )
        self.assertEqual(res_c["source"], "local_cli")
        self.assertEqual(res_c["controllerUsed"], "codex")
        self.assertEqual(res_c["reply"], "Codex 直接答复。")
        self.assertEqual(res_c["thinking"], "Codex 推理步骤")
        self.assertEqual(res_c["cacheHints"]["returnedSessionId"], "")

        # 3) Both CLIs timeout under enable_local_cli=True -> honest degraded fallback with readyToDispatch=False + reset events
        degraded_events: list[dict[str, object]] = []
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            codex_exe = Path(tmp) / "codex.exe"
            agy_exe.write_bytes(b"a\n")
            codex_exe.write_bytes(b"c\n")
            pins = {
                "antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()},
                "codex": {"path": str(codex_exe), "sha256": hashlib.sha256(codex_exe.read_bytes()).hexdigest()},
            }
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("timeout", 1, b"", b"")):
                res_deg = discuss_with_lead(
                    [{"role": "user", "content": "我想做一个闹钟工具"}],
                    mode="discuss",
                    lead_role="antigravity",
                    enable_local_cli=True,
                    cli_pins=pins,
                    require_pin=True,
                    on_event=degraded_events.append,
                )
        self.assertEqual(res_deg["source"], "rules_fallback")
        self.assertFalse(res_deg["readyToDispatch"])
        self.assertFalse(res_deg["bakeoffSuggested"])
        self.assertIsNone(res_deg["dispatchDraft"])
        self.assertEqual(len(res_deg["warnings"]), 2)
        self.assertIn("reset", [e["type"] for e in degraded_events])

        # 4) Cancelled discuss raises InterruptedError cleanly
        with self.assertRaises(InterruptedError):
            discuss_with_lead(
                [{"role": "user", "content": "取消测试"}],
                mode="discuss",
                enable_local_cli=True,
                cancelled=lambda: True,
            )

    def test_v032_adversarial_regressions_utf8_64k_fences_multistep_codex_and_secrets(self) -> None:
        from trisession.headless_job import HeadlessProcessResult
        from trisession.lead_router import _DiscussStreamParser, _run_local_lead_cli

        # A-P0-3 + A-P1-1 + A-P2-1/P2-2/P2-3: Parser edge cases
        p_code = _DiscussStreamParser()
        p_code.feed('```python\ndef f(): return {"a": 1}\n```\n说明文本\n<teamup_meta>{"title":"代码","readyToDispatch":false}</teamup_meta>')
        _, r_code, m_code = p_code.finalize()
        self.assertIn("def f()", r_code)
        self.assertIn("说明文本", r_code)
        self.assertIsInstance(m_code, dict)
        self.assertFalse(m_code["readyToDispatch"])

        think_l: list[str] = []
        reply_l: list[str] = []
        p_tjson = _DiscussStreamParser(on_thinking=think_l.append, on_reply=reply_l.append)
        p_tjson.feed('<thinking>\n用户在问诊断\n</thinking>\n{"reply":"这是诊断结论","title":"诊断","readyToDispatch":false}')
        t_tj, r_tj, m_tj = p_tjson.finalize()
        self.assertEqual(reply_l, [])  # zero raw JSON leaked during streaming
        self.assertEqual(t_tj, "用户在问诊断")
        self.assertEqual(r_tj, "这是诊断结论")
        self.assertFalse(m_tj["readyToDispatch"])

        p_uni = _DiscussStreamParser()
        p_uni.feed("<thinking>İstanbul 思考</thinking>\n正文回复")
        t_u, r_u, _ = p_uni.finalize()
        self.assertEqual(t_u, "İstanbul 思考")
        self.assertEqual(r_u, "正文回复")

        p_unclosed_meta = _DiscussStreamParser()
        p_unclosed_meta.feed('<thinking>忘了闭合\n<teamup_meta>{"title":"未闭合","readyToDispatch":false}</teamup_meta>')
        _, r_um, m_um = p_unclosed_meta.finalize()
        self.assertEqual(r_um, "忘了闭合")
        self.assertIsInstance(m_um, dict)
        self.assertEqual(m_um["title"], "未闭合")

        p_prose_meta = _DiscussStreamParser()
        p_prose_meta.feed('系统使用 <teamup_meta> 标签传递元数据。\n<teamup_meta>{"title":"说明","readyToDispatch":false}</teamup_meta>')
        _, r_pm, m_pm = p_prose_meta.finalize()
        self.assertIn("<teamup_meta>", r_pm)
        self.assertIn("标签传递元数据", r_pm)
        self.assertEqual(m_pm["title"], "说明")

        # A-P0-1: Split multi-byte UTF-8 Chinese char across two Windows pipe chunks
        raw_line = (
            json.dumps({
                "event": "step_update",
                "step_update": {"step_type": "agent_response", "text_delta": "中文测试内容"},
            }, ensure_ascii=False)
            + "\n"
        ).encode("utf-8")
        split_at = raw_line.index("中".encode("utf-8")) + 2
        c1, c2 = raw_line[:split_at], raw_line[split_at:]

        def fake_split_utf8(_argv, _cwd, **kw):
            on_out = kw.get("on_output")
            if callable(on_out):
                on_out("stdout", c1)
                on_out("stdout", c2)
            return HeadlessProcessResult("exited", 0, raw_line, b"")

        deltas_utf8: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", side_effect=fake_split_utf8):
                out_u, err_u = _run_local_lead_cli(
                    "antigravity",
                    "hi",
                    cli_pins=pin,
                    require_pin=True,
                    on_event=lambda e: deltas_utf8.append(str(e.get("delta") or "")) if e.get("type") == "reply_delta" else None,
                )
        self.assertEqual(err_u, "")
        self.assertEqual(out_u["reply"], "中文测试内容")
        self.assertEqual("".join(deltas_utf8), "中文测试内容")

        # A-P0-2: Non-streaming (on_event=None) AGY JSONL > 80KB must NOT be truncated at 64KB
        big_lines = [
            json.dumps({"event": "step_update", "step_update": {"step_type": "thought", "text_delta": "x" * 100}})
            for _ in range(750)
        ]
        big_lines.append(json.dumps({
            "event": "step_update",
            "step_update": {"step_type": "agent_response", "text_delta": "超长流后的最终回答\n<teamup_meta>{\"title\":\"大流\",\"readyToDispatch\":false}</teamup_meta>"},
        }, ensure_ascii=False))
        big_lines.append(json.dumps({"event": "result", "result": {"conversation_id": "ag-big-001", "status": "SUCCESS"}}))
        big_bytes = ("\n".join(big_lines) + "\n").encode("utf-8")
        self.assertGreater(len(big_bytes), 75_000)
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, big_bytes, b"")):
                out_big, err_big = _run_local_lead_cli("antigravity", "hi", cli_pins=pin, require_pin=True)
        self.assertEqual(err_big, "")
        self.assertEqual(out_big["reply"], "超长流后的最终回答")
        self.assertFalse(out_big["readyToDispatch"])

        # A-P0-4 + A-P1-8 + A-P1-3: Multi-step Codex agent_message + reasoning delta dedup + secret redaction
        codex_multi = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "response.reasoning_summary_text.delta", "delta": "第一步思考 token=sk-proj-ABCDEF1234567890"}),
            json.dumps({"type": "item.completed", "item": {"type": "reasoning", "text": "第一步思考 token=sk-proj-ABCDEF1234567890"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "我先检查一下代码。"}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "<thinking>最终确认</thinking>\n最终答案，无泄露 sk-proj-ZZZZZZ1234567890\n<teamup_meta>{\"title\":\"多步\",\"readyToDispatch\":false}</teamup_meta>"}}),
        ]).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            cexe = Path(tmp) / "codex.exe"
            cexe.write_bytes(b"fake codex\n")
            cpin = {"codex": {"path": str(cexe), "sha256": hashlib.sha256(cexe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, codex_multi, b"")):
                out_cm, err_cm = _run_local_lead_cli("codex", "hi", cli_pins=cpin, require_pin=True)
        self.assertEqual(err_cm, "")
        self.assertIn("最终答案", out_cm["reply"])
        self.assertNotIn("我先检查一下代码", out_cm["reply"])
        self.assertFalse(out_cm["readyToDispatch"])
        self.assertEqual(out_cm["thinking"].count("第一步思考"), 1)
        self.assertNotIn("sk-proj-ABCDEF1234567890", out_cm["thinking"])
        self.assertNotIn("sk-proj-ZZZZZZ1234567890", out_cm["reply"])

        # A-P1-7: AGY stream-json result with status ERROR on exit code 0 must NOT succeed
        agy_err_stream = "\n".join([
            json.dumps({"event": "init", "conversation_id": "ag-err-001"}),
            json.dumps({"event": "result", "result": {"conversation_id": "ag-err-001", "status": "ERROR", "response": "Error: quota exhausted"}}),
        ]).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, agy_err_stream, b"")):
                out_ae, err_ae = _run_local_lead_cli("antigravity", "hi", cli_pins=pin, require_pin=True)
        self.assertIsNone(out_ae)
        self.assertEqual(err_ae, "antigravity_cli_status_error")

        # A-P1-2: synthesize_bakeoff with prose preamble + fenced JSON inside JSONL preserves recommendedRole
        bakeoff_stream = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-b"}),
            json.dumps({"type": "item.completed", "item": {
                "type": "agent_message",
                "text": "以下是比稿汇总：\n```json\n" + json.dumps({
                    "summary": "综合对比两份提案，dsh 更稳妥。",
                    "recommendation": "推荐选择 dsh 方案。",
                    "recommendedRole": "dsh",
                    "comparison": [
                        {"role": "dsh", "strengths": ["边界清晰"], "risks": ["略慢"]},
                        {"role": "opencode", "strengths": ["实现快"], "risks": ["缺边界"]},
                    ],
                }, ensure_ascii=False) + "\n```",
            }}),
        ]).encode("utf-8")
        proposals_b = {
            "dsh": {"state": "handed-back", "receipts": [{"kind": "returned", "publicRef": "R1"}], "diffMode": "readable", "files": [{"path": "docs/proposals/b-dsh.md", "contentText": "# A"}]},
            "opencode": {"state": "handed-back", "receipts": [{"kind": "returned", "publicRef": "R2"}], "diffMode": "readable", "files": [{"path": "docs/proposals/b-oc.md", "contentText": "# B"}]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            cexe = Path(tmp) / "codex.exe"
            cexe.write_bytes(b"fake codex\n")
            cpin = {"codex": {"path": str(cexe), "sha256": hashlib.sha256(cexe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, bakeoff_stream, b"")):
                syn_b = synthesize_bakeoff(
                    {"task": {"id": "TASK-11223344", "title": "比稿"}},
                    proposals_b,
                    enable_local_cli=True,
                    cli_pins=cpin,
                    require_pin=True,
                    lead_role="codex",
                )
        self.assertEqual(syn_b["source"], "local_cli")
        self.assertEqual(syn_b["recommendedRole"], "dsh")

    def test_v032_codex_r1_regressions_crossframe_secrets_authoritative_final_meta_and_bakeoff_map(self) -> None:
        from trisession.headless_job import HeadlessProcessResult
        from trisession.lead_router import _DiscussStreamParser

        # P1-1: Cross-frame split KV token and 3-frame split PEM block must NEVER leak in SSE deltas or final text
        pem_body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
        agy_secret_stream = "\n".join([
            json.dumps({"event": "init", "conversation_id": "ag-sec-01"}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "thought", "text_delta": "思考中 token="}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "thought", "text_delta": "sk-proj-SPLITTHINK9876543210\n-----BEGIN RSA PRIVATE KEY-----\n"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "thought", "text_delta": f"{pem_body}\n"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "thought", "text_delta": "-----END RSA PRIVATE KEY-----\n"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "答复如下 api_key="}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "sk-proj-SPLITREPLY1122334455\n-----BEGIN PRIVATE KEY-----\n"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": f"{pem_body}\n-----END PRIVATE KEY-----\n<teamup_meta>{{\"readyToDispatch\":false}}</teamup_meta>"}}),
            json.dumps({"event": "result", "result": {"conversation_id": "ag-sec-01", "status": "SUCCESS"}}),
        ]).encode("utf-8") + b"\n"

        def _fake_stream_chunks(cmd, cwd, **kwargs):
            on_output = kwargs.get("on_output")
            if on_output:
                for line in agy_secret_stream.splitlines(keepends=True):
                    on_output("stdout", line)
            return HeadlessProcessResult("exited", 0, agy_secret_stream, b"")

        sse_ev_list: list[dict[str, object]] = []
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", side_effect=_fake_stream_chunks):
                out_sec, err_sec = _run_local_lead_cli(
                    "antigravity",
                    "hi",
                    cli_pins=pin,
                    require_pin=True,
                    on_event=sse_ev_list.append,
                )
        self.assertEqual(err_sec, "")
        self.assertIsNotNone(out_sec)
        for ev in sse_ev_list:
            blob = json.dumps(ev, ensure_ascii=False)
            self.assertNotIn("sk-proj-SPLITTHINK9876543210", blob)
            self.assertNotIn("sk-proj-SPLITREPLY1122334455", blob)
            self.assertNotIn(pem_body, blob)
        self.assertNotIn("sk-proj-SPLITTHINK9876543210", out_sec["thinking"])
        self.assertNotIn(pem_body, out_sec["thinking"])
        self.assertIn("[SECRET_REDACTED]", out_sec["thinking"])
        self.assertNotIn("sk-proj-SPLITREPLY1122334455", out_sec["reply"])
        self.assertNotIn(pem_body, out_sec["reply"])
        self.assertIn("[SECRET_REDACTED]", out_sec["reply"])
        self.assertFalse(out_sec["readyToDispatch"])

        # P1-2a: AGY result.response authoritative final frame must NOT be dropped after streamed prose deltas
        agy_auth_stream = "\n".join([
            json.dumps({"event": "init", "conversation_id": "ag-auth-01"}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "先给出分析。"}}),
            json.dumps({"event": "result", "result": {
                "conversation_id": "ag-auth-01",
                "status": "SUCCESS",
                "response": '先给出分析。\n<teamup_meta>{"title":"暂不派工分析","readyToDispatch":false}</teamup_meta>',
            }}, ensure_ascii=False),
        ]).encode("utf-8") + b"\n"
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, agy_auth_stream, b"")):
                out_ag_auth, err_ag_auth = _run_local_lead_cli("antigravity", "hi", cli_pins=pin, require_pin=True)
        self.assertEqual(err_ag_auth, "")
        self.assertFalse(out_ag_auth["readyToDispatch"])
        self.assertEqual(out_ag_auth["title"], "暂不派工分析")

        # P1-2b: Codex first item.completed authoritative final frame after output_text.delta
        codex_auth_stream = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-auth-1"}),
            json.dumps({"type": "response.output_text.delta", "delta": "先做诊断。"}),
            json.dumps({"type": "item.completed", "item": {
                "type": "agent_message",
                "text": '先做诊断。\n<teamup_meta>{"title":"Codex终帧","readyToDispatch":false}</teamup_meta>',
            }}, ensure_ascii=False),
        ]).encode("utf-8") + b"\n"
        with tempfile.TemporaryDirectory() as tmp:
            cexe = Path(tmp) / "codex.exe"
            cexe.write_bytes(b"fake codex\n")
            cpin = {"codex": {"path": str(cexe), "sha256": hashlib.sha256(cexe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, codex_auth_stream, b"")):
                out_cx_auth, err_cx_auth = _run_local_lead_cli("codex", "hi", cli_pins=cpin, require_pin=True)
        self.assertEqual(err_cx_auth, "")
        self.assertFalse(out_cx_auth["readyToDispatch"])
        self.assertEqual(out_cx_auth["title"], "Codex终帧")

        # P1-2c: JSON-string-aware <teamup_meta> boundary containing literal </teamup_meta> & <teamup_meta>
        p_meta = _DiscussStreamParser()
        payload_with_literal_tags = (
            '这里是回复正文。\n'
            '<teamup_meta>{"title":"解释 </teamup_meta> 与 <teamup_meta> 用法","readyToDispatch":false}</teamup_meta>'
        )
        for i in range(0, len(payload_with_literal_tags), 5):
            p_meta.feed(payload_with_literal_tags[i:i + 5])
        _, r_meta, m_meta = p_meta.finalize()
        self.assertEqual(r_meta, "这里是回复正文。")
        self.assertIsInstance(m_meta, dict)
        self.assertFalse(m_meta["readyToDispatch"])
        self.assertIn("</teamup_meta>", m_meta["title"])

        # P1-2d: Local CLI untagged plain prose without explicit boolean readyToDispatch stays unready (False)
        with patch(
            "trisession.lead_router._run_local_lead_cli",
            return_value=({"reply": "这是一段没有元数据的诊断说明。"}, ""),
        ):
            res_untagged = discuss_with_lead(
                [{"role": "user", "content": "解释一下这个接口的超时逻辑"}],
                mode="discuss",
                enable_local_cli=True,
                lead_role="codex",
            )
        self.assertEqual(res_untagged["source"], "local_cli")
        self.assertFalse(res_untagged["readyToDispatch"])
        self.assertFalse(res_untagged["bakeoffSuggested"])
        self.assertIsNone(res_untagged["dispatchDraft"])
        self.assertIsNone(res_untagged["bakeoffDraft"])

        # P1-5: synthesize_bakeoff with mapping local_synthesizer must NOT raise NameError on `cancelled`
        proposals_map = {
            "dsh": {"state": "handed-back", "receipts": [{"kind": "returned", "publicRef": "R1"}], "diffMode": "readable", "files": [{"path": "docs/proposals/m-dsh.md", "contentText": "# A"}]},
            "opencode": {"state": "handed-back", "receipts": [{"kind": "returned", "publicRef": "R2"}], "diffMode": "readable", "files": [{"path": "docs/proposals/m-oc.md", "contentText": "# B"}]},
        }
        syn_map = synthesize_bakeoff(
            {"task": {"id": "TASK-99887766", "title": "Mapping 汇总测试"}},
            proposals_map,
            local_synthesizer={
                "codex": lambda _p, _c: {
                    "summary": "Codex 映射汇总完成。",
                    "recommendation": "建议采用 dsh。",
                    "recommendedRole": "dsh",
                    "comparison": [
                        {"role": "dsh", "strengths": ["完整"], "risks": []},
                        {"role": "opencode", "strengths": ["简洁"], "risks": []},
                    ],
                },
            },
            lead_role="codex",
        )
        self.assertEqual(syn_map["source"], "custom_synthesizer")
        self.assertEqual(syn_map["recommendedRole"], "dsh")

    def test_v032_codex_r2_regressions_paired_final_frame_fenced_examples_and_tabbed_pem(self) -> None:
        from trisession.headless_job import HeadlessProcessResult
        from trisession.lead_router import _DiscussStreamParser

        # P1-2a: Plain-text authoritative final frame MUST clear stale early meta=true (AGY & Codex)
        agy_plain_final = "\n".join([
            json.dumps({"event": "init", "conversation_id": "ag-pair-01"}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": '草稿\n<teamup_meta>{"readyToDispatch":true}</teamup_meta>'}}, ensure_ascii=False),
            json.dumps({"event": "result", "result": {
                "conversation_id": "ag-pair-01",
                "status": "SUCCESS",
                "response": "最终结论：这只是纯诊断说明，不派工。",
            }}, ensure_ascii=False),
        ]).encode("utf-8") + b"\n"
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, agy_plain_final, b"")):
                out_ap, err_ap = _run_local_lead_cli("antigravity", "hi", cli_pins=pin, require_pin=True)
        self.assertEqual(err_ap, "")
        self.assertEqual(out_ap["reply"], "最终结论：这只是纯诊断说明，不派工。")
        self.assertNotIn("readyToDispatch", out_ap)

        codex_plain_final = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-pair-1"}),
            json.dumps({"type": "response.output_text.delta", "delta": '草稿\n<teamup_meta>{"readyToDispatch":true}</teamup_meta>'}, ensure_ascii=False),
            json.dumps({"type": "item.completed", "item": {
                "type": "agent_message",
                "text": "最终诊断：无派工元数据。",
            }}, ensure_ascii=False),
        ]).encode("utf-8") + b"\n"
        with tempfile.TemporaryDirectory() as tmp:
            cexe = Path(tmp) / "codex.exe"
            cexe.write_bytes(b"fake codex\n")
            cpin = {"codex": {"path": str(cexe), "sha256": hashlib.sha256(cexe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, codex_plain_final, b"")):
                res_cx = discuss_with_lead(
                    [{"role": "user", "content": "诊断下状态"}],
                    mode="discuss",
                    enable_local_cli=True,
                    cli_pins=cpin,
                    require_pin=True,
                    lead_role="codex",
                )
        self.assertEqual(res_cx["source"], "local_cli")
        self.assertEqual(res_cx["reply"], "最终诊断：无派工元数据。")
        self.assertFalse(res_cx["readyToDispatch"])
        self.assertIsNone(res_cx["dispatchDraft"])

        # P1-2b: Fenced XML example, inline backtick example, and non-terminal mid-reply example
        # must stay verbatim in reply and NEVER become control metadata.
        fenced_ex = '协议格式示例：\n```xml\n<teamup_meta>{"readyToDispatch":true}</teamup_meta>\n```'
        p_fence = _DiscussStreamParser()
        for ch in fenced_ex:
            p_fence.feed(ch)
        _, r_f, m_f = p_fence.finalize()
        self.assertIsNone(m_f)
        self.assertIn('<teamup_meta>{"readyToDispatch":true}</teamup_meta>', r_f)

        inline_ex = '可用 `<teamup_meta>{"readyToDispatch":true}</teamup_meta>` 表示派工。'
        p_inl = _DiscussStreamParser()
        p_inl.feed(inline_ex)
        _, r_i, m_i = p_inl.finalize()
        self.assertIsNone(m_i)
        self.assertIn('<teamup_meta>{"readyToDispatch":true}</teamup_meta>', r_i)

        mid_ex = '例如：\n<teamup_meta>{"readyToDispatch":true}</teamup_meta>\n以上仅作示例，当前暂不派工。'
        p_mid = _DiscussStreamParser()
        p_mid.feed(mid_ex)
        _, r_mid, m_mid = p_mid.finalize()
        self.assertIsNone(m_mid)
        self.assertIn('<teamup_meta>{"readyToDispatch":true}</teamup_meta>', r_mid)
        self.assertIn("以上仅作示例", r_mid)

        mid_plus_term = (
            '示例：\n<teamup_meta>{"readyToDispatch":true}</teamup_meta>\n'
            '结论如下。\n<teamup_meta>{"title":"终态控制","readyToDispatch":false}</teamup_meta>'
        )
        p_mt = _DiscussStreamParser()
        p_mt.feed(mid_plus_term)
        _, r_mt, m_mt = p_mt.finalize()
        self.assertIn('<teamup_meta>{"readyToDispatch":true}</teamup_meta>', r_mt)
        self.assertEqual(m_mt, {"title": "终态控制", "readyToDispatch": False})

        # P1-3: Tabbed PEM header split across 3 frames with non-secret placeholder body must NOT leak in SSE deltas
        placeholder_body = "PLACEHOLDER_PEM_LINE_NO_BASE64_TOKEN"
        tabbed_pem_stream = "\n".join([
            json.dumps({"event": "init", "conversation_id": "ag-tpem-01"}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "证书示例：\n-----BEGIN\tRSA PRIVATE KEY-----\n"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": f"{placeholder_body}\n"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "-----END\tRSA PRIVATE KEY-----\n完成。"}}),
            json.dumps({"event": "result", "result": {"conversation_id": "ag-tpem-01", "status": "SUCCESS"}}),
        ]).encode("utf-8") + b"\n"

        def _fake_tabbed(cmd, cwd, **kwargs):
            on_output = kwargs.get("on_output")
            if on_output:
                for line in tabbed_pem_stream.splitlines(keepends=True):
                    on_output("stdout", line)
            return HeadlessProcessResult("exited", 0, tabbed_pem_stream, b"")

        sse_tpem: list[dict[str, object]] = []
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", side_effect=_fake_tabbed):
                out_tp, err_tp = _run_local_lead_cli(
                    "antigravity",
                    "hi",
                    cli_pins=pin,
                    require_pin=True,
                    on_event=sse_tpem.append,
                )
        self.assertEqual(err_tp, "")
        for ev in sse_tpem:
            self.assertNotIn(placeholder_body, json.dumps(ev, ensure_ascii=False))
        self.assertNotIn(placeholder_body, out_tp["reply"])
        self.assertIn("[SECRET_REDACTED]", out_tp["reply"])

    def test_v032_codex_r3_regressions_unclosed_meta_and_embedded_json_example(self) -> None:
        from trisession.headless_job import HeadlessProcessResult

        # P1a: AGY SUCCESS final frame with UNCLOSED <teamup_meta> must NOT grant dispatch eligibility
        agy_unclosed = "\n".join([
            json.dumps({"event": "init", "conversation_id": "ag-unclosed-01"}),
            json.dumps({"event": "result", "result": {
                "conversation_id": "ag-unclosed-01",
                "status": "SUCCESS",
                "response": '这是诊断回复。\n<teamup_meta>{"title":"未闭合","readyToDispatch":true}',
            }}, ensure_ascii=False),
        ]).encode("utf-8") + b"\n"
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, agy_unclosed, b"")):
                res_unc = discuss_with_lead(
                    [{"role": "user", "content": "看下接口状态"}],
                    mode="discuss",
                    enable_local_cli=True,
                    cli_pins=pin,
                    require_pin=True,
                    lead_role="antigravity",
                )
        self.assertEqual(res_unc["source"], "local_cli")
        self.assertIn("这是诊断回复", res_unc["reply"])
        self.assertFalse(res_unc["readyToDispatch"])
        self.assertIsNone(res_unc["dispatchDraft"])

        # P1b: Natural diagnostic prose containing an embedded fenced JSON example with "reply" +
        # "readyToDispatch": true must NEVER overwrite the original reply or grant dispatch eligibility
        agy_embedded = "\n".join([
            json.dumps({"event": "init", "conversation_id": "ag-emb-01"}),
            json.dumps({"event": "result", "result": {
                "conversation_id": "ag-emb-01",
                "status": "SUCCESS",
                "response": '以下是协议示例说明：\n```json\n{"reply":"示例字段","readyToDispatch":true}\n```\n当前仅做说明。',
            }}, ensure_ascii=False),
        ]).encode("utf-8") + b"\n"
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, agy_embedded, b"")):
                res_emb = discuss_with_lead(
                    [{"role": "user", "content": "解释一下协议结构"}],
                    mode="discuss",
                    enable_local_cli=True,
                    cli_pins=pin,
                    require_pin=True,
                    lead_role="antigravity",
                )
        self.assertEqual(res_emb["source"], "local_cli")
        self.assertIn("以下是协议示例说明", res_emb["reply"])
        self.assertIn("当前仅做说明", res_emb["reply"])
        self.assertFalse(res_emb["readyToDispatch"])
        self.assertIsNone(res_emb["dispatchDraft"])

        # P1c: Standalone legacy JSON document still works
        agy_legacy = "\n".join([
            json.dumps({"event": "init", "conversation_id": "ag-leg-01"}),
            json.dumps({"event": "result", "result": {
                "conversation_id": "ag-leg-01",
                "status": "SUCCESS",
                "response": '{"reply":"独立旧协议JSON回复","title":"旧协议","readyToDispatch":true}',
            }}, ensure_ascii=False),
        ]).encode("utf-8") + b"\n"
        with tempfile.TemporaryDirectory() as tmp:
            agy_exe = Path(tmp) / "agy.exe"
            agy_exe.write_bytes(b"fake agy\n")
            pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
            with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, agy_legacy, b"")):
                res_leg = discuss_with_lead(
                    [{"role": "user", "content": "按旧协议回复并准备派工"}],
                    mode="discuss",
                    enable_local_cli=True,
                    cli_pins=pin,
                    require_pin=True,
                    lead_role="antigravity",
                )
        self.assertEqual(res_leg["reply"], "独立旧协议JSON回复")
        self.assertTrue(res_leg["readyToDispatch"])

    def test_v032_codex_r4_regressions_discuss_summary_json_fence_prose_blockquote_and_indented(self) -> None:
        from trisession.headless_job import HeadlessProcessResult

        def _run_agy_discuss(response_text: str) -> dict[str, object]:
            stream = "\n".join([
                json.dumps({"event": "init", "conversation_id": "ag-r4-01"}),
                json.dumps({"event": "result", "result": {
                    "conversation_id": "ag-r4-01",
                    "status": "SUCCESS",
                    "response": response_text,
                }}, ensure_ascii=False),
            ]).encode("utf-8") + b"\n"
            with tempfile.TemporaryDirectory() as tmp:
                agy_exe = Path(tmp) / "agy.exe"
                agy_exe.write_bytes(b"fake agy\n")
                pin = {"antigravity": {"path": str(agy_exe), "sha256": hashlib.sha256(agy_exe.read_bytes()).hexdigest()}}
                with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, stream, b"")):
                    return discuss_with_lead(
                        [{"role": "user", "content": "解释一下示例格式"}],
                        mode="discuss",
                        enable_local_cli=True,
                        cli_pins=pin,
                        require_pin=True,
                        lead_role="antigravity",
                    )

        # P1-1a: Normal discuss with embedded JSON fence containing BOTH summary + reply + readyToDispatch=true
        res_sum = _run_agy_discuss(
            '这里是一个汇总 JSON 示例：\n```json\n{"summary":"示例汇总","reply":"覆盖正文","readyToDispatch":true}\n```\n仅作参考。'
        )
        self.assertIn("这里是一个汇总 JSON 示例", res_sum["reply"])
        self.assertIn("仅作参考", res_sum["reply"])
        self.assertFalse(res_sum["readyToDispatch"])
        self.assertIsNone(res_sum["dispatchDraft"])

        # P1-1b: Leading JSON fence followed by trailing natural-language prose is NOT a standalone legacy doc
        res_lead_fence = _run_agy_discuss(
            '```json\n{"reply":"示例字段","readyToDispatch":true}\n```\n以上是结构说明，当前不派工。'
        )
        self.assertIn("以上是结构说明", res_lead_fence["reply"])
        self.assertFalse(res_lead_fence["readyToDispatch"])
        self.assertIsNone(res_lead_fence["dispatchDraft"])

        # P1-1c: Markdown blockquote & 4-space/tab indented code blocks at end of reply
        for literal_tail in (
            '引用示例：\n> <teamup_meta>{"readyToDispatch":true}</teamup_meta>',
            '缩进代码示例：\n    <teamup_meta>{"readyToDispatch":true}</teamup_meta>',
            '制表符缩进示例：\n\t<teamup_meta>{"readyToDispatch":true}</teamup_meta>',
            '    <teamup_meta>{"readyToDispatch":true}</teamup_meta>',
            '> <teamup_meta>{"readyToDispatch":true}</teamup_meta>',
        ):
            res_lit = _run_agy_discuss(literal_tail)
            self.assertFalse(res_lit["readyToDispatch"], msg=f"Should NOT grant dispatch for: {literal_tail!r}")
            self.assertIsNone(res_lit["dispatchDraft"])
            self.assertIn("<teamup_meta>", res_lit["reply"])

        # P1-1d: Positive controls — standalone fenced legacy JSON & explicit top-level closed terminal meta
        res_ok_fence = _run_agy_discuss(
            '```json\n{"reply":"完整独立旧协议","title":"旧协议","readyToDispatch":true}\n```'
        )
        self.assertEqual(res_ok_fence["reply"], "完整独立旧协议")
        self.assertTrue(res_ok_fence["readyToDispatch"])

        res_ok_meta = _run_agy_discuss(
            '方案已确认，可开始派工。\n<teamup_meta>{"title":"正式确认","readyToDispatch":true}</teamup_meta>'
        )
        self.assertEqual(res_ok_meta["reply"], "方案已确认，可开始派工。")
        self.assertTrue(res_ok_meta["readyToDispatch"])

    def test_v032_codex_r5_regressions_legacy_envelope_embedded_json_and_junk_before_close_meta(self) -> None:
        from trisession.headless_job import HeadlessProcessResult

        def _run_raw(controller: str, raw_stdout: bytes) -> dict[str, object]:
            with tempfile.TemporaryDirectory() as tmp:
                exe = Path(tmp) / f"{controller}.exe"
                exe.write_bytes(b"fake cli\n")
                pin = {controller: {"path": str(exe), "sha256": hashlib.sha256(exe.read_bytes()).hexdigest()}}
                with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, raw_stdout, b"")):
                    return discuss_with_lead(
                        [{"role": "user", "content": "解释下示例结构"}],
                        mode="discuss",
                        enable_local_cli=True,
                        cli_pins=pin,
                        require_pin=True,
                        lead_role=controller,
                    )

        diag_with_json = '诊断正文如下：\n```json\n{"reply":"Sample only","readyToDispatch":true}\n```'

        # P1-1a: Legacy AGY single-envelope SUCCESS + raw legacy stdout must obey the same strict rule as JSONL
        agy_legacy_env = json.dumps({
            "status": "SUCCESS",
            "conversation_id": "ag-leg-env-1",
            "response": diag_with_json,
        }, ensure_ascii=False).encode("utf-8")
        res_env = _run_raw("antigravity", agy_legacy_env)
        self.assertIn("诊断正文如下", res_env["reply"])
        self.assertNotEqual(res_env["reply"], "Sample only")
        self.assertFalse(res_env["readyToDispatch"])
        self.assertIsNone(res_env["dispatchDraft"])

        res_raw = _run_raw("codex", diag_with_json.encode("utf-8"))
        self.assertIn("诊断正文如下", res_raw["reply"])
        self.assertNotEqual(res_raw["reply"], "Sample only")
        self.assertFalse(res_raw["readyToDispatch"])
        self.assertIsNone(res_raw["dispatchDraft"])

        # P1-1b: Non-whitespace text between JSON `}` and `</teamup_meta>` must NOT be accepted as control meta
        junk_meta_stream = "\n".join([
            json.dumps({"event": "init", "conversation_id": "ag-junk-1"}),
            json.dumps({"event": "result", "result": {
                "conversation_id": "ag-junk-1",
                "status": "SUCCESS",
                "response": '说明正文。\n<teamup_meta>{"readyToDispatch":true} 非空白注释</teamup_meta>',
            }}, ensure_ascii=False),
        ]).encode("utf-8") + b"\n"
        res_junk = _run_raw("antigravity", junk_meta_stream)
        self.assertFalse(res_junk["readyToDispatch"])
        self.assertIsNone(res_junk["dispatchDraft"])
        self.assertIn("非空白注释", res_junk["reply"])

        # P1-1c: Positive controls — standalone legacy envelope JSON & whitespace-only gap before </teamup_meta>
        agy_ok_env = json.dumps({
            "status": "SUCCESS",
            "conversation_id": "ag-leg-ok-1",
            "response": '{"reply":"合法独立旧协议","title":"独立","readyToDispatch":true}',
        }, ensure_ascii=False).encode("utf-8")
        res_ok_env = _run_raw("antigravity", agy_ok_env)
        self.assertEqual(res_ok_env["reply"], "合法独立旧协议")
        self.assertTrue(res_ok_env["readyToDispatch"])

        ws_meta_stream = "\n".join([
            json.dumps({"event": "init", "conversation_id": "ag-ws-1"}),
            json.dumps({"event": "result", "result": {
                "conversation_id": "ag-ws-1",
                "status": "SUCCESS",
                "response": '可以按此方案派工。\n<teamup_meta>{"title":"空白间隔","readyToDispatch":true}  \n</teamup_meta>',
            }}, ensure_ascii=False),
        ]).encode("utf-8") + b"\n"
        res_ws = _run_raw("antigravity", ws_meta_stream)
        self.assertEqual(res_ws["reply"], "可以按此方案派工。")
        self.assertTrue(res_ws["readyToDispatch"])

    def test_v032_codex_r6_regressions_standalone_protocol_line_only_across_all_transports(self) -> None:
        from trisession.headless_job import HeadlessProcessResult

        def _run_all_3_transports(response_text: str) -> list[dict[str, object]]:
            out_list: list[dict[str, object]] = []
            # 1) AGY JSONL stream
            agy_jsonl = "\n".join([
                json.dumps({"event": "init", "conversation_id": "ag-r6-j"}),
                json.dumps({"event": "result", "result": {
                    "conversation_id": "ag-r6-j",
                    "status": "SUCCESS",
                    "response": response_text,
                }}, ensure_ascii=False),
            ]).encode("utf-8") + b"\n"
            # 2) Legacy AGY single-envelope SUCCESS
            agy_env = json.dumps({
                "status": "SUCCESS",
                "conversation_id": "ag-r6-e",
                "response": response_text,
            }, ensure_ascii=False).encode("utf-8")
            # 3) Raw legacy stdout
            raw_bytes = response_text.encode("utf-8")
            for ctrl, payload in (("antigravity", agy_jsonl), ("antigravity", agy_env), ("codex", raw_bytes)):
                with tempfile.TemporaryDirectory() as tmp:
                    exe = Path(tmp) / f"{ctrl}.exe"
                    exe.write_bytes(b"fake cli\n")
                    pin = {ctrl: {"path": str(exe), "sha256": hashlib.sha256(exe.read_bytes()).hexdigest()}}
                    with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, payload, b"")):
                        out_list.append(discuss_with_lead(
                            [{"role": "user", "content": "说明一下格式规范"}],
                            mode="discuss",
                            enable_local_cli=True,
                            cli_pins=pin,
                            require_pin=True,
                            lead_role=ctrl,
                        ))
            return out_list

        # Same-line prose example & Markdown bullet/numbered list items MUST stay literal across ALL 3 transports
        for non_standalone in (
            '末尾格式示例：<teamup_meta>{"readyToDispatch":true}</teamup_meta>',
            '格式说明：\n- <teamup_meta>{"readyToDispatch":true}</teamup_meta>',
            '格式说明：\n1. <teamup_meta>{"readyToDispatch":true}</teamup_meta>',
            '  - <teamup_meta>{"readyToDispatch":true}</teamup_meta>',
        ):
            for res in _run_all_3_transports(non_standalone):
                self.assertFalse(res["readyToDispatch"], msg=f"Leaked dispatch on {non_standalone!r}: {res}")
                self.assertIsNone(res["dispatchDraft"])
                self.assertIn("<teamup_meta>", res["reply"])

        # Positive control: standalone top-level terminal protocol line works across ALL 3 transports
        for res_ok in _run_all_3_transports(
            '方案确认完成，可按此推进。\n<teamup_meta>{"title":"独立终态行","readyToDispatch":true}</teamup_meta>'
        ):
            self.assertEqual(res_ok["reply"], "方案确认完成，可按此推进。")
            self.assertTrue(res_ok["readyToDispatch"])
            self.assertIsNotNone(res_ok["dispatchDraft"])

    def test_v032_codex_r7_regressions_nested_recovery_indented_legacy_and_chunk_parity(self) -> None:
        from trisession.headless_job import HeadlessProcessResult
        from trisession.lead_router import _DiscussStreamParser

        def _run_all_3_transports(response_text: str) -> list[dict[str, object]]:
            out_list: list[dict[str, object]] = []
            agy_jsonl = "\n".join([
                json.dumps({"event": "init", "conversation_id": "ag-r7-j"}),
                json.dumps({"event": "result", "result": {
                    "conversation_id": "ag-r7-j",
                    "status": "SUCCESS",
                    "response": response_text,
                }}, ensure_ascii=False),
            ]).encode("utf-8") + b"\n"
            agy_env = json.dumps({
                "status": "SUCCESS",
                "conversation_id": "ag-r7-e",
                "response": response_text,
            }, ensure_ascii=False).encode("utf-8")
            raw_bytes = response_text.encode("utf-8")
            for ctrl, payload in (("antigravity", agy_jsonl), ("antigravity", agy_env), ("codex", raw_bytes)):
                with tempfile.TemporaryDirectory() as tmp:
                    exe = Path(tmp) / f"{ctrl}.exe"
                    exe.write_bytes(b"fake cli\n")
                    pin = {ctrl: {"path": str(exe), "sha256": hashlib.sha256(exe.read_bytes()).hexdigest()}}
                    with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, payload, b"")):
                        out_list.append(discuss_with_lead(
                            [{"role": "user", "content": "说明一下标签格式"}],
                            mode="discuss",
                            enable_local_cli=True,
                            cli_pins=pin,
                            require_pin=True,
                            lead_role=ctrl,
                        ))
            return out_list

        # P1-1a: Standalone literal opener followed by inline/fenced second <teamup_meta> must NEVER bypass reply checks
        nested_inline = '格式说明：\n<teamup_meta>\n正文内示例：<teamup_meta>{"readyToDispatch":true}</teamup_meta>'
        nested_after_json = '格式说明：\n<teamup_meta>{"a":1} 注释\n正文内示例：<teamup_meta>{"readyToDispatch":true}</teamup_meta>'
        nested_fenced = '格式说明：\n<teamup_meta>\n```xml\n<teamup_meta>{"readyToDispatch":true}</teamup_meta>\n```'
        # P1-1b: 4-space indented single-line example across JSONL, legacy AGY SUCCESS envelope, and raw stdout
        indented_single = '    <teamup_meta>{"reply":"示例覆盖","readyToDispatch":true}</teamup_meta>'
        for sample in (nested_inline, nested_after_json, nested_fenced, indented_single):
            for res in _run_all_3_transports(sample):
                self.assertFalse(res["readyToDispatch"], msg=f"Unexpected dispatch for {sample!r}: {res}")
                self.assertIsNone(res["dispatchDraft"])
                self.assertIn("<teamup_meta>", res["reply"])

        # Positive controls still pass across all 3 transports
        for res_ok in _run_all_3_transports(
            '格式说明：\n<teamup_meta> 仅作标签名展示\n<teamup_meta>{"title":"真实终态","readyToDispatch":true}</teamup_meta>'
        ):
            self.assertTrue(res_ok["readyToDispatch"])
            self.assertIsNotNone(res_ok["dispatchDraft"])

        # P2: Unclosed <thinking> followed by standalone <teamup_meta> yields identical output across all chunk splits
        unclosed_sample = '<thinking>忘了闭合\n<teamup_meta>{"title":"分片一致","readyToDispatch":false}</teamup_meta>'
        p_whole = _DiscussStreamParser()
        p_whole.feed(unclosed_sample)
        res_whole = p_whole.finalize()

        split_idx = unclosed_sample.index("\n") + 1
        p_two = _DiscussStreamParser()
        p_two.feed(unclosed_sample[:split_idx])
        p_two.feed(unclosed_sample[split_idx:])
        res_two = p_two.finalize()

        p_char = _DiscussStreamParser()
        for ch in unclosed_sample:
            p_char.feed(ch)
        res_char = p_char.finalize()

        self.assertEqual(res_whole, res_two)
        self.assertEqual(res_whole, res_char)
        self.assertEqual(res_whole[2], {"title": "分片一致", "readyToDispatch": False})

    def test_v032_codex_r8_regressions_same_line_after_thinking_and_closed_thinking_fenced_meta_splits(self) -> None:
        from trisession.headless_job import HeadlessProcessResult
        from trisession.lead_router import _DiscussStreamParser

        def _run_all_3_transports(response_text: str) -> list[dict[str, object]]:
            out_list: list[dict[str, object]] = []
            agy_jsonl = "\n".join([
                json.dumps({"event": "init", "conversation_id": "ag-r8-j"}),
                json.dumps({"event": "result", "result": {
                    "conversation_id": "ag-r8-j",
                    "status": "SUCCESS",
                    "response": response_text,
                }}, ensure_ascii=False),
            ]).encode("utf-8") + b"\n"
            agy_env = json.dumps({
                "status": "SUCCESS",
                "conversation_id": "ag-r8-e",
                "response": response_text,
            }, ensure_ascii=False).encode("utf-8")
            raw_bytes = response_text.encode("utf-8")
            for ctrl, payload in (("antigravity", agy_jsonl), ("antigravity", agy_env), ("codex", raw_bytes)):
                with tempfile.TemporaryDirectory() as tmp:
                    exe = Path(tmp) / f"{ctrl}.exe"
                    exe.write_bytes(b"fake cli\n")
                    pin = {ctrl: {"path": str(exe), "sha256": hashlib.sha256(exe.read_bytes()).hexdigest()}}
                    with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, payload, b"")):
                        out_list.append(discuss_with_lead(
                            [{"role": "user", "content": "说明一下思考与标签示例"}],
                            mode="discuss",
                            enable_local_cli=True,
                            cli_pins=pin,
                            require_pin=True,
                            lead_role=ctrl,
                        ))
            return out_list

        # P1: Same physical line immediately after </thinking> MUST NOT be treated as column 0
        for same_line_sample in (
            '<thinking>讨论格式示例。</thinking> <teamup_meta>{"reply":"示例","readyToDispatch":true}</teamup_meta>',
            '<thinking>讨论格式示例。</thinking><teamup_meta>{"readyToDispatch":true}</teamup_meta>',
        ):
            for res in _run_all_3_transports(same_line_sample):
                self.assertFalse(res["readyToDispatch"], msg=f"Same-line after </thinking> granted dispatch: {res}")
                self.assertIsNone(res["dispatchDraft"])
                self.assertIn("<teamup_meta>", res["reply"])

        # Positive control: next physical line after </thinking> STILL grants valid protocol metadata
        for res_nl in _run_all_3_transports(
            '<thinking>方案明确。</thinking>\n确认可按此派工。\n<teamup_meta>{"title":"跨行正例","readyToDispatch":true}</teamup_meta>'
        ):
            self.assertEqual(res_nl["reply"], "确认可按此派工。")
            self.assertTrue(res_nl["readyToDispatch"])
            self.assertIsNotNone(res_nl["dispatchDraft"])

        # P2: Valid closed <thinking> containing fenced XML <teamup_meta> example + real reply + terminal meta
        # MUST yield identical final (thinking, reply, meta) AND identical delta attribution across EVERY split!
        full_doc = (
            '<thinking>\n'
            '先对照格式示例：\n'
            '```xml\n'
            '<teamup_meta>{"readyToDispatch":true}</teamup_meta>\n'
            '```\n'
            '确认后继续整理真实答复。\n'
            '</thinking>\n'
            '这里是给用户的真实回复。\n'
            '<teamup_meta>{"title":"正确收口","readyToDispatch":false}</teamup_meta>'
        )
        t_whole: list[str] = []
        r_whole: list[str] = []
        p0 = _DiscussStreamParser(on_thinking=t_whole.append, on_reply=r_whole.append)
        p0.feed(full_doc)
        expected_final = p0.finalize()
        self.assertIn("先对照格式示例", expected_final[0])
        self.assertIn("确认后继续整理真实答复", expected_final[0])
        self.assertEqual(expected_final[1], "这里是给用户的真实回复。")
        self.assertEqual(expected_final[2], {"title": "正确收口", "readyToDispatch": False})
        self.assertNotIn("</thinking>", "".join(r_whole))
        self.assertNotIn("确认后继续整理真实答复", "".join(r_whole))

        # Exhaustive every-2-char split point check (including splits right before </thinking> & inside XML fence)
        for cut in range(1, len(full_doc), 2):
            td: list[str] = []
            rd: list[str] = []
            ps = _DiscussStreamParser(on_thinking=td.append, on_reply=rd.append)
            ps.feed(full_doc[:cut])
            ps.feed(full_doc[cut:])
            got = ps.finalize()
            self.assertEqual(got, expected_final, msg=f"Mismatch at cut={cut}")
            self.assertEqual("".join(td).strip(), expected_final[0], msg=f"thinking_delta mismatch at cut={cut}")
            self.assertEqual("".join(rd).strip(), expected_final[1], msg=f"reply_delta mismatch at cut={cut}")

    def test_v032_codex_r9_regressions_unclosed_thinking_same_line_vs_newline_parity(self) -> None:
        from trisession.headless_job import HeadlessProcessResult
        from trisession.lead_router import _DiscussStreamParser

        def _run_all_3_transports(response_text: str) -> list[dict[str, object]]:
            out_list: list[dict[str, object]] = []
            agy_jsonl = "\n".join([
                json.dumps({"event": "init", "conversation_id": "ag-r9-j"}),
                json.dumps({"event": "result", "result": {
                    "conversation_id": "ag-r9-j",
                    "status": "SUCCESS",
                    "response": response_text,
                }}, ensure_ascii=False),
            ]).encode("utf-8") + b"\n"
            agy_env = json.dumps({
                "status": "SUCCESS",
                "conversation_id": "ag-r9-e",
                "response": response_text,
            }, ensure_ascii=False).encode("utf-8")
            raw_bytes = response_text.encode("utf-8")
            for ctrl, payload in (("antigravity", agy_jsonl), ("antigravity", agy_env), ("codex", raw_bytes)):
                with tempfile.TemporaryDirectory() as tmp:
                    exe = Path(tmp) / f"{ctrl}.exe"
                    exe.write_bytes(b"fake cli\n")
                    pin = {ctrl: {"path": str(exe), "sha256": hashlib.sha256(exe.read_bytes()).hexdigest()}}
                    with patch("trisession.headless_job.run_headless_process", return_value=HeadlessProcessResult("exited", 0, payload, b"")):
                        out_list.append(discuss_with_lead(
                            [{"role": "user", "content": "说明一下未闭合标签示例"}],
                            mode="discuss",
                            enable_local_cli=True,
                            cli_pins=pin,
                            require_pin=True,
                            lead_role=ctrl,
                        ))
            return out_list

        # Same physical line after unclosed <thinking> MUST NOT grant dispatch across ALL 3 transports
        for same_line in (
            '<thinking> <teamup_meta>{"reply":"示例","readyToDispatch":true}</teamup_meta>',
            '<thinking><teamup_meta>{"reply":"示例","readyToDispatch":true}</teamup_meta>',
        ):
            for res in _run_all_3_transports(same_line):
                self.assertFalse(res["readyToDispatch"], msg=f"Unclosed same-line granted dispatch: {res}")
                self.assertIsNone(res["dispatchDraft"])
                self.assertIn("<teamup_meta>", res["reply"])
            # Chunk-split parity for same-line rejection
            p_whole = _DiscussStreamParser()
            p_whole.feed(same_line)
            w_res = p_whole.finalize()
            for cut in (10, 11, len(same_line) // 2):
                p_split = _DiscussStreamParser()
                p_split.feed(same_line[:cut])
                p_split.feed(same_line[cut:])
                self.assertEqual(p_split.finalize(), w_res)

        # Real newline after unclosed <thinking> STILL recovers cleanly and identically across all splits
        for nl_sample in (
            '<thinking>\n<teamup_meta>{"title":"换行未闭合","readyToDispatch":false}</teamup_meta>',
            '<thinking>忘了闭合\n<teamup_meta>{"title":"换行未闭合","readyToDispatch":false}</teamup_meta>',
        ):
            p_w = _DiscussStreamParser()
            p_w.feed(nl_sample)
            exp = p_w.finalize()
            self.assertEqual(exp[2], {"title": "换行未闭合", "readyToDispatch": False})
            for cut in (10, 11, nl_sample.index("\n") + 1):
                p_s = _DiscussStreamParser()
                p_s.feed(nl_sample[:cut])
                p_s.feed(nl_sample[cut:])
                self.assertEqual(p_s.finalize(), exp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
