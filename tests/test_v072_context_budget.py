import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from teamupd.advisor import _sanitize_full_text, build_advisor_brief, format_advisor_plan, AdvisorVerdict
from teamupd.context_budget import (
    _verify_failure_summary,
    compact_task_inspect_payload,
    extract_first_line_conclusion,
    format_bounded_payload,
    render_bounded_block,
    summarize_handoff_context,
)
from teamupd.review_committee import (
    aggregate_committee_verdict,
    build_reviewer_prompt,
    build_rework_plan_from_review,
    parse_reviewer_verdict,
)
from teamupd.runtime import WorktreeHandle


class TestContextBudgetPrimitives(unittest.TestCase):
    def test_extract_first_line_strips_noise_and_markdown(self) -> None:
        self.assertEqual(extract_first_line_conclusion("\n\n   \n## 结论：已通过\n细节"), "结论：已通过")
        self.assertEqual(extract_first_line_conclusion("```markdown\n# 修复完成\n正文\n```"), "修复完成")
        self.assertEqual(extract_first_line_conclusion("> ### **中文结论 ✅**\nmore"), "中文结论 ✅")
        self.assertEqual(extract_first_line_conclusion(""), "")
        self.assertEqual(extract_first_line_conclusion("\n#\n---\n"), "")

    def test_extract_first_line_truncates_word_and_unicode_safely(self) -> None:
        long_en = "First line conclusion with several readable words that should be truncated gracefully"
        out_en = extract_first_line_conclusion(long_en, max_chars=30)
        self.assertLessEqual(len(out_en), 30)
        self.assertTrue(out_en.endswith("…"))
        long_zh = "首行结论" + "很长的中文内容" * 40
        out_zh = extract_first_line_conclusion(long_zh, max_chars=20)
        self.assertLessEqual(len(out_zh), 20)
        self.assertTrue(out_zh.endswith("…"))
        self.assertEqual(extract_first_line_conclusion("abc", max_chars=0), "")
        self.assertEqual(extract_first_line_conclusion("abc", max_chars=1), "…")

    def test_format_bounded_payload_short_and_long(self) -> None:
        short = "## 结论\n完整正文"
        payload = format_bounded_payload(short, max_chars=100, full_ref="ref-full")
        self.assertEqual(
            set(payload),
            {"conclusion", "preview", "truncated", "totalChars", "omittedChars", "fullRef"},
        )
        self.assertEqual(payload["preview"], short)
        self.assertFalse(payload["truncated"])
        self.assertEqual(payload["omittedChars"], 0)
        self.assertEqual(payload["totalChars"], len(short))
        self.assertEqual(payload["conclusion"], "结论")
        self.assertEqual(payload["fullRef"], "ref-full")

        long = "结论行\n" + ("x" * 100)
        bounded = format_bounded_payload(long, max_chars=40, full_ref="teamup task inspect --full")
        self.assertTrue(bounded["truncated"])
        self.assertGreater(bounded["omittedChars"], 0)
        self.assertEqual(bounded["totalChars"], len(long))
        self.assertLessEqual(len(bounded["preview"]), 40)
        self.assertEqual(bounded["omittedChars"], len(long) - len(bounded["preview"]))
        self.assertEqual(bounded["conclusion"], "结论行")

    def test_render_bounded_block_unified_format_and_footer(self) -> None:
        short = "第一行结论\n第二行正文"
        rendered = render_bounded_block(short, max_chars=200, full_ref="ref-1")
        self.assertTrue(rendered.startswith("[首行结论] 第一行结论\n"))
        self.assertIn(short, rendered)
        self.assertNotIn("[已按预算截断", rendered)

        long = "摘要结论\n" + ("内容" * 200)
        rendered = render_bounded_block(long, max_chars=60, full_ref="ref-full")
        self.assertTrue(rendered.startswith("[首行结论] 摘要结论\n"))
        self.assertIn("[已按预算截断，省略 ", rendered)
        self.assertIn("字；按需查看全文：ref-full]", rendered)

    def test_summarize_handoff_context_bounded_and_fields(self) -> None:
        self.assertEqual(summarize_handoff_context(None), "")
        self.assertEqual(summarize_handoff_context({}), "")
        handoff = {
            "originalRole": "codex",
            "failureReason": "verify_failed",
            "changedFiles": ["src/a.py", "src/b.py"],
            "verifyOutput": "AssertionError: 期望 1 实际 2",
            "summary": "已完成核心实现但单测失败",
        }
        out = summarize_handoff_context(handoff, max_chars=1800)
        self.assertTrue(out.startswith("[首行结论] 已完成核心实现但单测失败\n"))
        for token in ("codex", "verify_failed", "src/a.py", "src/b.py", "AssertionError", "已完成核心实现但单测失败"):
            self.assertIn(token, out)

        huge = {
            "role": "opencode",
            "reasonCode": "failed",
            "changedFiles": [f"src/file_{i}.py" for i in range(50)],
            "verifyFailure": {"checkName": "pytest", "exitCode": 1, "outputPreview": "错误" * 3000},
            "summary": "长摘要" * 500,
            "diff": "diff" * 3000,
        }
        bounded = summarize_handoff_context(huge, max_chars=400)
        self.assertTrue(bounded.startswith("[首行结论] "))
        self.assertLessEqual(len(bounded), 400)
        self.assertIn("[已按预算截断", bounded)


class TestCompactTaskInspectPayload(unittest.TestCase):
    def _detail(self) -> dict:
        return {
            "taskRef": "TASK-ABCD1234",
            "title": "上下文预算协议",
            "scope": "实现 E4",
            "status": "failed",
            "reviewResult": {"summary": "评审结论" * 50, "verdict": "blocker"},
            "cards": [
                {
                    "cardId": "c1",
                    "title": "核心模块",
                    "summary": "卡片摘要" * 40,
                    "errorDetail": "错误详情" * 40,
                    "delivery": {"deliverySummary": "交付总结" * 40, "diffStats": {"files": 2}},
                    "status": "failed_exhausted",
                    "paths": ["src/a.py"],
                }
            ],
        }

    def test_compact_truncates_without_mutating_source(self) -> None:
        detail = self._detail()
        snapshot = copy.deepcopy(detail)
        out = compact_task_inspect_payload(detail, full=False, max_summary_chars=50)
        self.assertEqual(detail, snapshot)
        self.assertEqual(out["taskRef"], "TASK-ABCD1234")
        self.assertIn("conclusion", out)
        self.assertTrue(out["fullAvailable"])
        self.assertTrue(out["truncated"])
        self.assertGreater(out["omittedChars"], 0)
        self.assertEqual(out["fullHint"], "teamup task inspect --task TASK-ABCD1234 --full")
        self.assertLessEqual(len(out["reviewResult"]["summary"]), 50)

        card = out["cards"][0]
        self.assertIn("conclusion", card)
        self.assertTrue(card["fullAvailable"])
        self.assertTrue(card["truncated"])
        self.assertGreater(card["omittedChars"], 0)
        self.assertEqual(card["fullHint"], "teamup task inspect --task TASK-ABCD1234 --full")
        self.assertLessEqual(len(card["delivery"]["deliverySummary"]), 50)
        self.assertLessEqual(len(card["summary"]), 50)
        self.assertLessEqual(len(card["errorDetail"]), 50)
        self.assertEqual(card["paths"], ["src/a.py"])
        self.assertEqual(card["delivery"]["diffStats"], {"files": 2})

    def test_full_preserves_complete_fields_and_marks_not_truncated(self) -> None:
        detail = self._detail()
        out = compact_task_inspect_payload(detail, full=True, max_summary_chars=50)
        self.assertEqual(out["reviewResult"]["summary"], detail["reviewResult"]["summary"])
        card = out["cards"][0]
        self.assertFalse(out["truncated"])
        self.assertFalse(card["truncated"])
        self.assertEqual(out["omittedChars"], 0)
        self.assertEqual(card["omittedChars"], 0)
        self.assertEqual(card["summary"], detail["cards"][0]["summary"])
        self.assertEqual(card["errorDetail"], detail["cards"][0]["errorDetail"])
        self.assertEqual(card["delivery"]["deliverySummary"], detail["cards"][0]["delivery"]["deliverySummary"])
        self.assertIn("conclusion", out)
        self.assertIn("conclusion", card)
        self.assertTrue(out["fullAvailable"])
        self.assertTrue(card["fullAvailable"])

    def test_short_payload_not_marked_truncated(self) -> None:
        detail = {
            "taskRef": "TASK-SHORT001",
            "title": "短任务",
            "cards": [{"cardId": "c1", "summary": "短摘要", "delivery": {"deliverySummary": "短交付"}}],
        }
        out = compact_task_inspect_payload(detail, full=False, max_summary_chars=100)
        self.assertFalse(out["truncated"])
        self.assertEqual(out["omittedChars"], 0)
        self.assertFalse(out["cards"][0]["truncated"])
        self.assertEqual(out["cards"][0]["conclusion"], "短交付")

    def test_verify_failure_summary_formats_and_omits_empty_preview(self) -> None:
        self.assertEqual(_verify_failure_summary(None), "")
        self.assertEqual(_verify_failure_summary("not-a-dict"), "")
        self.assertEqual(
            _verify_failure_summary({"checkName": "pytest", "exitCode": 1}),
            "pytest (exitCode=1)",
        )
        self.assertEqual(
            _verify_failure_summary({
                "checkName": "pytest",
                "exitCode": 2,
                "outputPreview": "\nFAILED tests/test_x.py::test_a\nmore detail",
            }),
            "pytest (exitCode=2): FAILED tests/test_x.py::test_a",
        )

    def test_conclusion_priority_verify_failure_dispatch_and_failed_cards(self) -> None:
        detail = {
            "taskRef": "TASK-PRIO0001",
            "title": "优先级",
            "cards": [
                {
                    "cardId": "c1",
                    "title": "t1",
                    "status": "blocked_non_retryable",
                    "verifyFailure": {
                        "checkName": "pytest",
                        "exitCode": 2,
                        "outputPreview": "ERROR collecting\nmore",
                    },
                    "dispatches": [{"summary": "dispatch 摘要", "reasonZh": "dispatch 原因"}],
                },
                {
                    "cardId": "c2",
                    "title": "t2",
                    "status": "failed",
                    "dispatches": [{"reasonZh": "dispatch 原因"}],
                },
                {
                    "cardId": "c3",
                    "title": "t3",
                    "status": "failed",
                    "reasonCode": "should_not_appear",
                },
            ],
        }
        out = compact_task_inspect_payload(detail, full=False, max_summary_chars=100)
        self.assertEqual(out["cards"][0]["conclusion"], "pytest (exitCode=2): ERROR collecting")
        self.assertEqual(out["cards"][1]["conclusion"], "dispatch 原因")
        self.assertEqual(
            out["conclusion"],
            "c1: pytest (exitCode=2): ERROR collecting; c2: dispatch 原因",
        )

    def test_compact_real_inspect_failure_card_truncates_dispatches_and_fields(self) -> None:
        detail = {
            "ok": True,
            "taskRef": "TASK-REAL0001",
            "title": "真实 inspect 任务",
            "status": "running",
            "cards": [
                {
                    "cardId": "card-1",
                    "title": "失败卡",
                    "status": "blocked_non_retryable",
                    "dbStatus": "blocked_failed",
                    "reasonCode": "verify_hook_failed",
                    "reasonZh": "验收命令未通过",
                    "worktreePath": "",
                    "worktreeDiffStat": " src/a.py | 2 +-\n" * 120,
                    "verifyFailure": {
                        "checkName": "pytest",
                        "exitCode": 1,
                        "outputPreview": "FAILED tests/test_x.py::test_a\n" + ("日志详情" * 500),
                    },
                    "delivery": None,
                    "dispatches": [
                        {
                            "dispatchId": f"d{i}",
                            "attempt": i,
                            "role": "opencode",
                            "status": "failed",
                            "summary": "历史摘要" * 200,
                            "stdoutTail": f"attempt-{i}-" + ("stdout line\n" * 400),
                            "stderrTail": "错误输出" * 400,
                            "verifyFailure": {
                                "checkName": "pytest",
                                "exitCode": 1,
                                "outputPreview": f"preview-{i}-" + ("x" * 1000),
                            },
                        }
                        for i in range(1, 6)
                    ],
                }
            ],
        }
        snapshot = copy.deepcopy(detail)
        out = compact_task_inspect_payload(detail, full=False, max_summary_chars=1200)
        self.assertEqual(detail, snapshot)
        card = out["cards"][0]
        expected_conclusion = "pytest (exitCode=1): FAILED tests/test_x.py::test_a"
        self.assertEqual(card["conclusion"], expected_conclusion)
        self.assertEqual(out["conclusion"], f"card-1: {expected_conclusion}")
        self.assertLessEqual(len(card["worktreeDiffStat"]), 600)
        self.assertLessEqual(len(card["verifyFailure"]["outputPreview"]), 600)
        self.assertEqual(len(card["dispatches"]), 1)
        self.assertEqual(card["dispatches"][0]["dispatchId"], "d5")
        self.assertEqual(card["omittedDispatches"], 4)
        kept = card["dispatches"][0]
        self.assertLessEqual(len(kept["stdoutTail"]), 400)
        self.assertLessEqual(len(kept["stderrTail"]), 400)
        self.assertLessEqual(len(kept["summary"]), 400)
        self.assertLessEqual(len(kept["verifyFailure"]["outputPreview"]), 400)
        self.assertTrue(card["truncated"])
        self.assertGreater(card["omittedChars"], 0)
        self.assertEqual(card["fullHint"], "teamup task inspect --task TASK-REAL0001 --full")
        self.assertTrue(out["truncated"])
        self.assertGreater(out["omittedChars"], 0)
        self.assertEqual(out["fullHint"], "teamup task inspect --task TASK-REAL0001 --full")

        full = compact_task_inspect_payload(detail, full=True, max_summary_chars=1200)
        full_card = full["cards"][0]
        self.assertFalse(full["truncated"])
        self.assertEqual(full["omittedChars"], 0)
        self.assertFalse(full_card["truncated"])
        self.assertEqual(full_card["omittedChars"], 0)
        self.assertEqual(len(full_card["dispatches"]), 5)
        self.assertNotIn("omittedDispatches", full_card)
        self.assertEqual(full_card["worktreeDiffStat"], detail["cards"][0]["worktreeDiffStat"])
        self.assertEqual(
            full_card["verifyFailure"]["outputPreview"],
            detail["cards"][0]["verifyFailure"]["outputPreview"],
        )
        self.assertEqual(
            full_card["dispatches"][0]["stdoutTail"],
            detail["cards"][0]["dispatches"][0]["stdoutTail"],
        )
        self.assertEqual(
            full_card["dispatches"][4]["summary"],
            detail["cards"][0]["dispatches"][4]["summary"],
        )
        self.assertEqual(full_card["conclusion"], expected_conclusion)
        self.assertEqual(full["conclusion"], f"card-1: {expected_conclusion}")


class TestReviewCommitteeAndAdvisorIntegration(unittest.TestCase):
    def test_review_verdict_and_aggregate_expose_conclusion(self) -> None:
        parsed = parse_reviewer_verdict(
            '{"verdict":"pass","summary":"首行结论：逻辑通过\\n补充说明","findings":[]}',
            role="codex", lens_key="correctness", lens_title="正确性",
        )
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["conclusion"], "首行结论：逻辑通过")
        agg = aggregate_committee_verdict(
            [{
                "role": "codex", "lens": "correctness", "lensLabel": "正确性",
                "status": "completed", "verdict": "pass", "summary": "长评语" * 400, "findings": [],
            }],
            task_ref="TASK-ABCD1234", mode="advisor", diff_fingerprint="fp1",
            triggered_by="manual", expected_reviewers=1,
        )
        self.assertIn("conclusion", agg)
        self.assertTrue(agg["conclusion"])
        self.assertEqual(agg["conclusion"], extract_first_line_conclusion(agg["summary"]))
        self.assertLessEqual(len(agg["reviewers"][0]["summary"]), 600)
        self.assertIn("conclusion", agg["reviewers"][0])
        prompt = build_reviewer_prompt("review-brief.md", lens_key="k", lens_title="t", lens_focus="f")
        self.assertIn("首行结论", prompt)

    def test_rework_plan_uses_first_line_conclusion_and_budget(self) -> None:
        detail = {
            "taskRef": "TASK-ABCD1234",
            "cards": [{"cardId": "c1", "status": "passed", "paths": ["src/a.py"]}],
        }
        review = {
            "summary": "阻断结论" + "很长的评审说明" * 300,
            "findings": [{
                "severity": "blocker", "file": "src/a.py", "line": 3, "cardId": "c1",
                "summary": "边界条件未处理" * 20, "suggestion": "补齐边界检查",
            }],
        }
        feedback = build_rework_plan_from_review(detail, review)
        self.assertIn("c1", feedback)
        text = feedback["c1"]
        self.assertIn("[REVIEW_COMMITTEE_FEEDBACK]", text)
        self.assertIn("[首行结论]", text)
        self.assertLessEqual(len(text), 1800)
        self.assertIn("边界条件未处理", text)

        no_items = build_rework_plan_from_review(
            detail, {"summary": "只有总览" + "长文本" * 300, "findings": []},
        )
        self.assertIn("[首行结论]", no_items["c1"])
        self.assertLessEqual(len(no_items["c1"]), 1800)

    def test_advisor_brief_and_plan_bounded_with_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            handle = WorktreeHandle(repo_path=root, worktree_dir=root, branch_name="b", base_commit="HEAD")
            huge_failure = {
                "checkName": "pytest",
                "exitCode": 1,
                "outputPreview": "FAILED test_x\n" + ("失败日志很长" * 2000) + "\nSECRET_KEY = \"\"\"\nmultiline_secret_999\n\"\"\"",
            }
            job = {
                "taskRef": "TASK-ABCD1234",
                "cardId": "c1",
                "cardTitle": "修复测试",
                "cardSummary": "修复失败断言",
                "role": "opencode",
                "paths": ["src/a.py"],
                "handoffContext": {
                    "role": "codex",
                    "failureReason": "verify_failed",
                    "changedFiles": ["src/a.py"],
                    "verifyOutput": "AssertionError " + ("x" * 2000),
                    "summary": "上一轮交接摘要" + "细节" * 500,
                },
            }
            with patch("teamupd.advisor._collect_worktree_diff_for_advisor", return_value=""), \
                    patch("teamupd.advisor.extract_stack_file_slices", return_value=[]):
                brief = build_advisor_brief(
                    job=job,
                    handle=handle,
                    verify_failure=huge_failure,
                    repo_map_text="",
                )
            self.assertIn("[首行结论]", brief)
            self.assertIn("[已按预算截断", brief)
            self.assertNotIn("multiline_secret_999", brief)
            self.assertIn("## Cross-End Handoff Context", brief)
            self.assertIn("上一轮交接摘要", brief)
            self.assertLess(len(brief), 6000)

        plan = format_advisor_plan(
            AdvisorVerdict(verdict="patch_plan", root_cause="根因：空输入未校验\n第二行细节", steps=[{"file": "src/a.py", "change": "加校验"}], verify_hint="pytest"),
            advisor_role="codex",
        )
        self.assertIn("[ADVISOR_TECHNICAL_PLAN]", plan)
        self.assertIn("[首行结论] 根因：空输入未校验", plan)
        self.assertLessEqual(len(plan), 2000)

    def test_sanitize_full_text_preserves_redaction(self) -> None:
        raw = 'SECRET_KEY = """\nmultiline_secret_888\n"""\n'
        cleaned = _sanitize_full_text(raw)
        self.assertNotIn("multiline_secret_888", cleaned)


if __name__ == "__main__":
    unittest.main()
