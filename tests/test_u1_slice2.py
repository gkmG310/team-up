"""Comprehensive regression tests for Team Up U1 Slice 2.

Covers:
1. Honest per-call true cache ledger (OpenAI/Anthropic accounting, streaming dedupe,
   unknown excluded from denominator, session_summary non-splitting, zero-input, cost guards).
2. Multi-artifact acceptance paths (non-Git research with citations, corrupted/replaced file
   blocking, controlled_op readback guard, explicit missing capability notice).
3. Real @mention targeted delivery receipts (local_note / undelivered / queued -> delivered
   at safe boundary, disabled host blocking, cross-project & cross-task reply isolation).
4. /api/tasks/<ref>/conclusions projection, zero-model deterministic brief, and issueVersion-guarded
   decision confirmation (409 stale_issue_version).
5. Real Node.js VM frontend checks (brief toggle zero model calls, decision preview vs confirm
   separation, honest receipt pills, collapsible system events, in-place progress refresh,
   and true cache ledger analytics UI).
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
VENDOR = REPO_ROOT / "window" / "kimi_vendor"

from teamupd.adapters import (
    AdapterCapabilities,
    CliAdapter,
    HostCliInfo,
    UsageRecord,
    extract_usage_from_jsonl_events,
    get_registry,
)
from teamupd.artifacts import evaluate_artifact_acceptance
from teamupd.quota_bridge import QuotaAndModelBridge
from teamupd.runtime import LocalWorktreeRuntime
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import StoreError, TeamUpStore
from teamupd.telemetry import build_telemetry_summary, build_usage_ledger
from teamupd.workers import WorkerRunOutcome


def _http_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers: dict[str, str] = {} if headers else {"Origin": base_url}
    if headers:
        req_headers.update(headers)
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = Request(f"{base_url}{path}", data=data, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


class TestU1Slice2TrueCacheLedger(unittest.TestCase):
    def test_openai_and_anthropic_usage_extraction_no_double_counting_and_streaming_dedupe(self) -> None:
        # OpenAI / Codex style: input_tokens already includes cached_input_tokens
        oa_events = [
            {"type": "response.output_text.delta", "call_id": "c1", "turn": 1, "usage": {"input_tokens": 12000, "cached_input_tokens": 6000, "output_tokens": 100}},
            # Final receipt for same call_id/turn must overwrite, NOT double-accumulate
            {"type": "turn.completed", "call_id": "c1", "turn": 1, "model": "gpt-5.2", "usage": {"input_tokens": 12000, "cached_input_tokens": 9000, "output_tokens": 450}, "total_cost_usd": 0.04},
        ]
        oa_recs = extract_usage_from_jsonl_events(oa_events, role="codex", purpose="implement", forward_bytes=2048)
        self.assertEqual(len(oa_recs), 1)
        self.assertEqual(oa_recs[0].input_tokens, 12000)
        self.assertEqual(oa_recs[0].cache_read_tokens, 9000)
        self.assertTrue(oa_recs[0].input_includes_cache)
        self.assertEqual(oa_recs[0].precision, "exact")
        self.assertEqual(oa_recs[0].cost_currency, "USD")
        self.assertEqual(oa_recs[0].forward_bytes, 2048, "Streaming dedupe must preserve forward_bytes")

        # Claude Code stream-json: assistant per-call + trailing cumulative result must NOT 2x double-count!
        cc_events = [
            {
                "type": "assistant",
                "message": {
                    "id": "msg_01",
                    "model": "claude-sonnet",
                    "usage": {"input_tokens": 3000, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 1000, "output_tokens": 300},
                },
            },
            {
                "type": "result",
                "num_turns": 1,
                "usage": {"input_tokens": 3000, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 1000, "output_tokens": 300},
                "total_cost_usd": 0.05,
            },
        ]
        cc_recs = extract_usage_from_jsonl_events(cc_events, role="claudecode", purpose="review", forward_bytes=1024)
        per_call = [r for r in cc_recs if r.granularity == "call"]
        sess_sum = [r for r in cc_recs if r.granularity == "session_summary"]
        self.assertEqual(len(per_call), 1, "Trailing result must be classified as session_summary, not double-counted call")
        self.assertEqual(len(sess_sum), 1)
        self.assertEqual(per_call[0].input_tokens, 13000)
        self.assertEqual(per_call[0].forward_bytes, 1024)

        # Invalid Anthropic cache_creation_input_tokens=-500 and non-finite cost must NOT be coerced!
        bad_an = extract_usage_from_jsonl_events(
            [{"call_id": "bad-an", "turn": 1, "usage": {"input_tokens": 100, "cache_read_input_tokens": 50, "cache_creation_input_tokens": -500}, "total_cost_usd": float("inf")}],
            role="claudecode",
        )
        self.assertEqual(bad_an[0].precision, "unknown")
        self.assertIsNone(bad_an[0].input_tokens)
        self.assertIsNone(bad_an[0].cost_amount)

        # Anthropic style: total input = uncached input_tokens + cache_read + cache_creation
        an_events = [
            {
                "type": "message_stop",
                "call_id": "m1",
                "turn": 1,
                "model": "claude-sonnet",
                "usage": {
                    "input_tokens": 3000,
                    "cache_read_input_tokens": 9000,
                    "cache_creation_input_tokens": 1000,
                    "output_tokens": 300,
                },
            }
        ]
        an_recs = extract_usage_from_jsonl_events(an_events, role="claudecode", purpose="review")
        self.assertEqual(len(an_recs), 1)
        self.assertEqual(an_recs[0].input_tokens, 13000)
        self.assertEqual(an_recs[0].cache_read_tokens, 9000)
        self.assertEqual(an_recs[0].cache_write_tokens, 1000)
        self.assertFalse(an_recs[0].input_includes_cache)
        self.assertEqual(an_recs[0].precision, "exact")

        # Contradictory schema or out-of-bounds cache_read > input -> unknown, never coerced to 0
        bad_events = [
            {"call_id": "b1", "turn": 1, "usage": {"input_tokens": 500, "cached_input_tokens": 800}},
            {"call_id": "b2", "turn": 2, "usage": {"input_tokens": 500, "cached_input_tokens": 100, "cache_read_input_tokens": 100}},
        ]
        bad_recs = extract_usage_from_jsonl_events(bad_events, role="opencode")
        self.assertEqual(len(bad_recs), 2)
        for rec in bad_recs:
            self.assertEqual(rec.precision, "unknown")
            self.assertIsNone(rec.input_tokens)
            self.assertIsNone(rec.cache_read_tokens)

        # Missing usage -> explicit unknown record, never 0
        none_recs = extract_usage_from_jsonl_events([{"type": "text", "text": "hello"}], role="dsh", forward_bytes=512)
        self.assertEqual(len(none_recs), 1)
        self.assertEqual(none_recs[0].precision, "unknown")
        self.assertIsNone(none_recs[0].input_tokens)
        self.assertIsNone(none_recs[0].cache_read_tokens)
        self.assertEqual(none_recs[0].forward_bytes, 512)

    def test_cache_ledger_3_of_4_known_unknown_excluded_session_summary_and_cost_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "teamup.sqlite3"
            store = TeamUpStore(db)
            # Exact TeamUp-Plan.md §4 example: 3 known calls summing 32,000 input / 24,000 cache read + 1 unknown call
            store.record_usage_call(
                project_id="p1", task_ref="TASK-11112222", dispatch_id="d1", attempt=1, turn=1, call_id="c1",
                role="codex", model="gpt-5.2", purpose="implement",
                input_tokens=10000, cache_read_tokens=8000, output_tokens=200,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.10, cost_currency="USD", forward_bytes=1200,
            )
            store.record_usage_call(
                project_id="p1", task_ref="TASK-11112222", dispatch_id="d1", attempt=1, turn=2, call_id="c2",
                role="codex", model="gpt-5.2", purpose="implement",
                input_tokens=12000, cache_read_tokens=9000, output_tokens=200,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.12, cost_currency="USD", forward_bytes=800,
            )
            store.record_usage_call(
                project_id="p1", task_ref="TASK-11112222", dispatch_id="d2", attempt=1, turn=1, call_id="c3",
                role="opencode", model="ds-v4", purpose="review",
                input_tokens=10000, cache_read_tokens=7000, output_tokens=150,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.08, cost_currency="USD", forward_bytes=600,
            )
            # 4th call: unknown usage (MUST NOT be coerced to 0 or included in denominator!)
            store.record_usage_call(
                project_id="p1", task_ref="TASK-11112222", dispatch_id="d3", attempt=1, turn=1, call_id="c4",
                role="kimicode", model="kimi-k2", purpose="implement",
                input_tokens=None, cache_read_tokens=None,
                granularity="call", source="unknown", precision="unknown",
                forward_bytes=900, unknown_reason="usage_not_reported_by_cli",
            )
            # Idempotent re-write of c1 must NOT double-count!
            store.record_usage_call(
                project_id="p1", task_ref="TASK-11112222", dispatch_id="d1", attempt=1, turn=1, call_id="c1",
                role="codex", model="gpt-5.2", purpose="implement",
                input_tokens=10000, cache_read_tokens=8000, output_tokens=200,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.10, cost_currency="USD", forward_bytes=1200,
            )
            # Separate session_summary record must NOT be split into fake calls
            store.record_usage_call(
                project_id="p1", task_ref="TASK-11112222", dispatch_id="d4", attempt=1, turn=1, call_id="sess-1",
                role="dsh", model="ds-v4", purpose="discuss",
                input_tokens=50000, cache_read_tokens=40000,
                granularity="session_summary", source="cli_jsonl", precision="exact",
                is_cumulative=True,
            )

            ledger = build_usage_ledger(db, task_ref="TASK-11112222")
            mc = ledger["modelCache"]
            self.assertEqual(mc["knownInputTokens"], 32000)
            self.assertEqual(mc["knownCacheReadTokens"], 24000)
            self.assertEqual(mc["cacheHitRate"], 0.75)
            self.assertEqual(mc["coveredCalls"], 3)
            self.assertEqual(mc["unknownCalls"], 1)
            self.assertEqual(mc["totalCalls"], 4)
            self.assertEqual(mc["sessionSummaryCalls"], 1)
            self.assertEqual(mc["displayText"], "可观测输入命中 75% · 覆盖 3/4")
            self.assertEqual(mc["sessionSummaryNote"], "会话汇总，调用覆盖未知")
            self.assertTrue(mc["unknownExcludedFromDenominator"])

            cc = ledger["collaborationCost"]
            self.assertEqual(cc["totalForwardBytes"], 3500)
            self.assertEqual(cc["costByCurrency"], {"USD": 0.3})
            self.assertEqual(cc["costCoveredCalls"], 3)
            self.assertEqual(cc["costMissingCalls"], 1, "session_summary must NOT pollute per-call costMissingCalls (only c4 is missing)")
            self.assertIsNone(cc["costPerQualifiedDelivery"])
            self.assertEqual(cc["costPerQualifiedDeliveryReason"], "no_qualified_deliveries")

            # Also check all-unknown and zero-input edge cases
            db_unk = Path(tmp) / "unk.sqlite3"
            s_unk = TeamUpStore(db_unk)
            s_unk.record_usage_call(
                project_id="p1", task_ref="TASK-U1", dispatch_id="d1", attempt=1, turn=1, call_id="c1",
                role="dsh", granularity="call", precision="unknown", unknown_reason="uncalibrated",
            )
            l_unk = build_usage_ledger(db_unk, task_ref="TASK-U1")
            self.assertIsNone(l_unk["modelCache"]["cacheHitRate"])
            self.assertEqual(l_unk["modelCache"]["displayText"], "未知 · 覆盖 0/1")

            db_zero = Path(tmp) / "zero.sqlite3"
            s_zero = TeamUpStore(db_zero)
            s_zero.record_usage_call(
                project_id="p1", task_ref="TASK-Z1", dispatch_id="d1", attempt=1, turn=1, call_id="c1",
                role="codex", input_tokens=0, cache_read_tokens=0, granularity="call", precision="exact",
            )
            l_zero = build_usage_ledger(db_zero, task_ref="TASK-Z1")
            self.assertIsNone(l_zero["modelCache"]["cacheHitRate"])
            self.assertEqual(l_zero["modelCache"]["displayText"], "无可计算输入")


class TestU1Slice2MultiArtifactAcceptance(unittest.TestCase):
    def test_file_corrupted_replaced_traversal_and_controlled_op_and_missing_capability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "non_git_workspace"
            ws.mkdir()

            # 1. Non-Git research without citations blocked, with citations passes
            v_no_cite = evaluate_artifact_acceptance("research", evidence={"conclusion": "结论 A", "citations": []})
            self.assertFalse(v_no_cite["passed"])
            self.assertEqual(v_no_cite["code"], "missing_citations")
            v_ok_res = evaluate_artifact_acceptance(
                "research",
                evidence={"conclusion": "结论 A", "citations": [{"source": "https://example.com/spec", "excerpt": "Section 2"}]},
            )
            self.assertTrue(v_ok_res["passed"])

            # 2. File deliverable counterexamples: empty, corrupted JSON, replaced SHA, path traversal, valid pinned
            empty_f = ws / "empty.md"
            empty_f.write_bytes(b"")
            self.assertEqual(
                evaluate_artifact_acceptance("file", evidence={"deliverables": [{"path": "empty.md"}]}, workspace=ws)["code"],
                "artifact_corrupted",
            )

            bad_json = ws / "bad.json"
            bad_json.write_text("{not valid json", encoding="utf-8")
            self.assertEqual(
                evaluate_artifact_acceptance("file", evidence={"deliverables": [{"path": "bad.json"}]}, workspace=ws)["code"],
                "artifact_corrupted",
            )

            report_f = ws / "report.md"
            report_f.write_text("# Report v1\nReal content", encoding="utf-8")
            sha_v1 = hashlib.sha256(report_f.read_bytes()).hexdigest()
            v_file_ok = evaluate_artifact_acceptance(
                "file",
                evidence={"deliverables": [{"path": "report.md", "expectedSha256": sha_v1}]},
                workspace=ws,
            )
            self.assertTrue(v_file_ok["passed"])
            self.assertIn("Report v1", v_file_ok["preview"]["files"][0]["previewText"])

            # Tamper / replace file -> MUST block acceptance
            report_f.write_text("# Report v2 TAMPERED", encoding="utf-8")
            v_tampered = evaluate_artifact_acceptance(
                "file",
                evidence={"deliverables": [{"path": "report.md", "expectedSha256": sha_v1}]},
                workspace=ws,
            )
            self.assertFalse(v_tampered["passed"])
            self.assertEqual(v_tampered["code"], "artifact_version_mismatch")

            # Spec pin bypass attempt: evidence substitutes another file without expectedSha256 -> MUST STILL fail!
            other_f = ws / "other.md"
            other_f.write_text("unrelated file", encoding="utf-8")
            v_bypass = evaluate_artifact_acceptance(
                "file",
                spec={"deliverables": [{"path": "report.md", "expectedSha256": sha_v1}]},
                evidence={"deliverables": [{"path": "other.md"}]},
                workspace=ws,
            )
            self.assertFalse(v_bypass["passed"])
            self.assertEqual(v_bypass["code"], "artifact_version_mismatch")

            # Path traversal outside workspace -> blocked
            v_trav = evaluate_artifact_acceptance(
                "file",
                evidence={"deliverables": [{"path": "../outside.txt"}]},
                workspace=ws,
            )
            self.assertFalse(v_trav["passed"])
            self.assertEqual(v_trav["code"], "artifact_path_unsafe")

            # 3. Controlled external op: unknown OR failed outcome MUST block!
            v_op_unk = evaluate_artifact_acceptance(
                "controlled_op",
                evidence={"action": "deploy_webhook", "outcome": "unknown", "readbackVerified": False},
            )
            self.assertFalse(v_op_unk["passed"])
            self.assertEqual(v_op_unk["code"], "readback_required_before_retry")

            v_op_fail = evaluate_artifact_acceptance(
                "controlled_op",
                evidence={"action": "deploy_webhook", "outcome": "failed", "readbackVerified": True, "readbackState": "confirmed"},
            )
            self.assertFalse(v_op_fail["passed"])
            self.assertEqual(v_op_fail["code"], "controlled_op_not_confirmed")

            v_op_ok = evaluate_artifact_acceptance(
                "controlled_op",
                evidence={"action": "deploy_webhook", "outcome": "ok", "readbackVerified": True, "readbackState": "confirmed", "readbackSummary": "HTTP 200 verified"},
            )
            self.assertTrue(v_op_ok["passed"])

            # 4. Missing capability explicitly flagged
            v_cap = evaluate_artifact_acceptance(
                "research",
                spec={"requiredCapabilities": ["browser_fetch", "readonlyAdvisor"]},
                evidence={"conclusion": "x", "citations": ["ref1"]},
                declared_capabilities={"readonlyAdvisor": True},
            )
            self.assertFalse(v_cap["passed"])
            self.assertEqual(v_cap["code"], "capability_missing")
            self.assertEqual(v_cap["missingCapabilities"], ["browser_fetch"])


class TestU1Slice2HttpAndSchedulerE2E(unittest.TestCase):
    def test_non_git_research_mentions_conclusions_decisions_and_scheduler_usage_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir()
            ws_non_git = Path(tmp) / "plain_research_dir"
            ws_non_git.mkdir()
            ws_other = Path(tmp) / "other_dir"
            ws_other.mkdir()

            store = TeamUpStore(data_dir / "teamup.sqlite3")
            store.create_project(name="Research Proj", workspace_path=str(ws_non_git), project_id="proj-res")
            store.create_project(name="Other Proj", workspace_path=str(ws_other), project_id="proj-other")

            received_prompts: list[str] = []

            def fake_worker(cli, **kwargs):
                received_prompts.append(str(kwargs.get("prompt") or ""))
                return WorkerRunOutcome(
                    completed=True,
                    exit_code=0,
                    reason_code="completed",
                    actual_model="ds-v4",
                    summary="基于本地调研材料完成结论，来源详见 doc-1",
                    parsed_completed=True,
                    forward_bytes=len(str(kwargs.get("prompt") or "").encode("utf-8")),
                    usage_records=[
                        UsageRecord(
                            call_id="res-call-1",
                            turn=1,
                            role=cli.role,
                            model="ds-v4",
                            purpose="discuss",
                            input_tokens=4000,
                            cache_read_tokens=3000,
                            output_tokens=250,
                            input_includes_cache=True,
                            granularity="call",
                            source="cli_jsonl",
                            precision="exact",
                            cost_amount=0.02,
                            cost_currency="USD",
                            forward_bytes=len(str(kwargs.get("prompt") or "").encode("utf-8")),
                        )
                    ],
                )

            fake_clis = {
                "opencode": HostCliInfo(role="opencode", configured=True, exe="fake_opencode", status="ready"),
                "codex": HostCliInfo(role="codex", configured=True, exe="fake_codex", status="ready"),
                "dsh": HostCliInfo(role="dsh", configured=False, exe="", status="missing"),
            }
            sched = DispatchScheduler(
                store=store,
                runtime=LocalWorktreeRuntime(),
                data_root=data_dir,
                clis=fake_clis,
                worker_runner=fake_worker,
            )
            app = TeamUpApp(
                store=store,
                runtime=LocalWorktreeRuntime(),
                scheduler=sched,
                quota_bridge=QuotaAndModelBridge(),
                static_dir=VENDOR,
                port=0,
                enable_local_lead_cli=False,
            )
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            app.port = httpd.server_address[1]
            srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            srv_thread.start()
            base_url = f"http://127.0.0.1:{app.port}"
            try:
                # 1. Propose non-Git research task (NO Git repo required, NO paths required!)
                st, prop = _http_json(
                    base_url,
                    "/api/drafts/propose",
                    method="POST",
                    body={
                        "projectId": "proj-res",
                        "title": "无 Git 资料调研试点",
                        "scope": "对比本地方案与外部竞品",
                        "artifactType": "research",
                        "approvalPolicy": "auto",
                        "cards": [
                            {"cardId": "R-1", "title": "收集引用并给出结论", "summary": "输出结论与引用", "paths": [], "eligibleRoles": ["opencode"]},
                        ],
                        "decisions": [
                            {
                                "decisionId": "dec-onboarding",
                                "title": "首次打开先试用还是先登录？",
                                "impact": "先试用可降流失，但未登录草稿仅存本机",
                                "options": [{"id": "trial_first", "label": "先试用"}, {"id": "login_first", "label": "先登录"}],
                                "recommendedOption": "trial_first",
                            }
                        ],
                    },
                )
                self.assertEqual(st, 200, f"Propose non-Git research failed: {prop}")
                task_ref = prop["taskId"]

                # 2. Regular followup -> honest local_note
                st, m_local = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/messages",
                    method="POST",
                    body={"project_id": "proj-res", "body": "普通补充备注，没有点名"},
                )
                self.assertEqual(st, 201)
                self.assertEqual(m_local["message"]["deliveryState"], "local_note")
                local_msg_id = m_local["message"]["id"]

                # 3. @dsh (unavailable/missing) -> honest undelivered
                st, m_unavail = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/messages",
                    method="POST",
                    body={"project_id": "proj-res", "body": "@dsh 请补充意见"},
                )
                self.assertEqual(st, 201)
                self.assertEqual(m_unavail["message"]["recipientRole"], "dsh")
                self.assertEqual(m_unavail["message"]["deliveryState"], "undelivered")
                self.assertTrue(m_unavail["message"]["deliveryReason"].startswith("host_unavailable:"))

                # 4. @opencode (ready, active task) -> queued with replyToId, plus CJK @opencode请补充 & @Kimi Code alias check
                st, m_queued = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/messages",
                    method="POST",
                    body={"project_id": "proj-res", "body": "@opencode请补充两条外部引用", "replyToId": local_msg_id},
                )
                self.assertEqual(st, 201)
                self.assertEqual(m_queued["message"]["recipientRole"], "opencode")
                self.assertEqual(m_queued["message"]["deliveryState"], "queued")
                self.assertEqual(m_queued["message"]["replyToId"], local_msg_id)
                queued_msg_id = m_queued["message"]["id"]

                # Multi-word display name @Kimi Code resolves to kimicode (not truncated "kimi")
                st_kc, m_kc = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/messages",
                    method="POST",
                    body={"project_id": "proj-res", "body": "@Kimi Code 请看下"},
                )
                self.assertEqual(st_kc, 201)
                self.assertEqual(m_kc["message"]["recipientRole"], "kimicode")

                # 5. Cross-project write & read blocked (403)
                st_x, _ = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/messages",
                    method="POST",
                    body={"project_id": "proj-other", "body": "跨项目写入"},
                )
                self.assertEqual(st_x, 403)
                st_xr, _ = _http_json(base_url, f"/api/tasks/{task_ref}/messages?project_id=proj-other")
                self.assertEqual(st_xr, 403)

                # 6. P1-3: Start scheduler BEFORE confirming dec-onboarding -> blocked card MUST NOT execute!
                sched.start()
                sched.wake()
                time.sleep(0.35)
                self.assertEqual(len(received_prompts), 0, "Pending blocking decision must gate worker execution before confirmation")

                # 7. Confirm decision: invalid option -> 400, unknown id -> 404, valid v1 -> 200 (v2), stale v1 -> 409!
                st_badopt, _ = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/decisions/confirm",
                    method="POST",
                    body={"projectId": "proj-res", "decisionId": "dec-onboarding", "selectedOption": "invented_opt", "expectedIssueVersion": 1},
                )
                self.assertEqual(st_badopt, 400)
                st_badid, _ = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/decisions/confirm",
                    method="POST",
                    body={"projectId": "proj-res", "decisionId": "dec-missing", "selectedOption": "trial_first", "expectedIssueVersion": 1},
                )
                self.assertEqual(st_badid, 404)

                st, dec_ok = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/decisions/confirm",
                    method="POST",
                    body={
                        "projectId": "proj-res",
                        "decisionId": "dec-onboarding",
                        "selectedOption": "trial_first",
                        "expectedIssueVersion": 1,
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(dec_ok["decision"]["issueVersion"], 2)

                st_stale, dec_stale = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/decisions/confirm",
                    method="POST",
                    body={
                        "projectId": "proj-res",
                        "decisionId": "dec-onboarding",
                        "selectedOption": "login_first",
                        "expectedIssueVersion": 1,
                    },
                )
                self.assertEqual(st_stale, 409)
                self.assertEqual(dec_stale["code"], "stale_issue_version")

                # Already-confirmed decision rejected even with current v2!
                st_dup, dec_dup = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/decisions/confirm",
                    method="POST",
                    body={
                        "projectId": "proj-res",
                        "decisionId": "dec-onboarding",
                        "selectedOption": "login_first",
                        "expectedIssueVersion": 2,
                    },
                )
                self.assertEqual(st_dup, 409)
                self.assertEqual(dec_dup["code"], "decision_already_confirmed")

                # 8. Scheduler now executes non-Git research card, injects BOTH confirmed decision AND @opencode mention!
                deadline = time.time() + 10.0
                while time.time() < deadline:
                    run_now = store.get_run_detail(task_ref)
                    if run_now and run_now["status"] in ("ready_to_accept", "accepted", "failed"):
                        break
                    time.sleep(0.05)
                sched.stop()

                self.assertTrue(received_prompts, "Non-Git research worker should have executed after decision confirmation")
                self.assertIn("请补充两条外部引用", received_prompts[0], "Queued @opencode mention must be delivered into turn prompt")
                self.assertIn("trial_first", received_prompts[0], "Confirmed decision option must be injected into worker prompt")
                self.assertIn("dec-onboarding", received_prompts[0], "Confirmed decision ID must be injected into worker prompt")

                st, msgs_after = _http_json(base_url, f"/api/tasks/{task_ref}/messages?project_id=proj-res")
                self.assertEqual(st, 200)
                rec_after = next(m for m in msgs_after["messages"] if m["id"] == queued_msg_id)
                self.assertEqual(rec_after["deliveryState"], "delivered")
                self.assertTrue(rec_after["deliveredAt"])
                # P1-7: @Kimi Code was never selected for card-r1 and run is now ready_to_accept -> settled undelivered!
                kc_after = next(m for m in msgs_after["messages"] if m["id"] == m_kc["message"]["id"])
                self.assertEqual(kc_after["deliveryState"], "undelivered")

                # 9. GET /conclusions returns projected conclusions + zero-model brief + issueVersion=2 + real deliverySummary!
                st, conc = _http_json(base_url, f"/api/tasks/{task_ref}/conclusions?project_id=proj-res")
                self.assertEqual(st, 200)
                self.assertEqual(conc["issueVersion"], 2)
                self.assertEqual(conc["brief"]["modelCalls"], 0)
                self.assertTrue(len(conc["conclusions"]) >= 1)
                self.assertEqual(conc["artifactType"], "research")
                detail_now = store.get_run_detail(task_ref)
                self.assertIn("基于本地调研材料完成结论", detail_now["cards"][0]["delivery"]["deliverySummary"])

                # 10. Non-Git research artifact acceptance: missing citations -> 409, with citations -> 200 & accepted!
                st_nc, acc_nc = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/artifact-accept",
                    method="POST",
                    body={"projectId": "proj-res", "evidence": {"conclusion": "先试用更优", "citations": []}},
                )
                self.assertEqual(st_nc, 409)
                self.assertEqual(acc_nc["code"], "missing_citations")

                st_ok, acc_ok = _http_json(
                    base_url,
                    f"/api/tasks/{task_ref}/artifact-accept",
                    method="POST",
                    body={
                        "projectId": "proj-res",
                        "evidence": {
                            "conclusion": "先试用更优，访客草稿留本机",
                            "citations": [{"source": "local://doc-1", "excerpt": "调研样本对比"}],
                        },
                    },
                )
                self.assertEqual(st_ok, 200)
                self.assertEqual(acc_ok["run"]["status"], "accepted")

                # 10. Usage ledger HTTP endpoint + telemetry summary reflect exact 75% (3000/4000, 1/1)
                st_u, u_resp = _http_json(base_url, f"/api/telemetry/usage?task_ref={task_ref}")
                self.assertEqual(st_u, 200)
                self.assertEqual(u_resp["usage"]["modelCache"]["cacheHitRate"], 0.75)
                self.assertEqual(u_resp["usage"]["modelCache"]["displayText"], "可观测输入命中 75% · 覆盖 1/1")
                self.assertEqual(u_resp["usage"]["collaborationCost"]["costPerQualifiedDelivery"], 0.02)

                st_sum, sum_resp = _http_json(base_url, "/api/telemetry/summary?window_hours=24")
                self.assertEqual(st_sum, 200)
                self.assertIn("cacheLedger", sum_resp["summary"])
                self.assertEqual(sum_resp["summary"]["cacheLedger"]["modelCache"]["cacheHitRate"], 0.75)
            finally:
                sched.stop()
                httpd.shutdown()
                httpd.server_close()


class TestU1Slice2FrontendVM(unittest.TestCase):
    def test_workbench_js_brief_decision_preview_confirm_receipts_sys_fold_and_cache_ledger_vm(self) -> None:
        """Real Node.js VM check for U1 Slice 2 frontend contracts."""
        script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const jsPath = process.argv[1];
const src = fs.readFileSync(jsPath, "utf8");
const SIBLING_MODS = [
  "workbench-catalog.js",
  "workbench-sse.js",
  "workbench-blueprint.js",
  "workbench-gantt.js",
  "workbench-diff.js",
  "workbench-chat-views.js",
  "workbench-ops-quota.js",
];
function runWorkbenchWithModules(targetCtx) {
  const dir = path.dirname(jsPath);
  for (const mod of SIBLING_MODS) {
    vm.runInContext(fs.readFileSync(path.join(dir, mod), "utf8"), targetCtx, { filename: mod });
  }
  vm.runInContext(src, targetCtx, { filename: "workbench.js" });
}

function makeClassList() {
  const s = new Set();
  return {
    add(...xs) { xs.forEach((x) => s.add(x)); },
    remove(...xs) { xs.forEach((x) => s.delete(x)); },
    contains(x) { return s.has(x); },
    toggle(x, force) {
      if (force === undefined) {
        if (s.has(x)) { s.delete(x); return false; }
        s.add(x); return true;
      }
      if (force) s.add(x); else s.delete(x);
      return Boolean(force);
    },
    _set: s,
  };
}

function makeEl(id = "", tag = "div") {
  const attrs = new Map();
  const listeners = new Map();
  const styleProps = new Map();
  const cl = makeClassList();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    classList: cl,
    get className() { return Array.from(cl._set).join(" "); },
    set className(v) {
      cl._set.clear();
      String(v || "").split(/\s+/).filter(Boolean).forEach((c) => cl._set.add(c));
    },
    dataset: {},
    style: {
      setProperty(k, v) { styleProps.set(k, String(v)); },
      getPropertyValue(k) { return styleProps.get(k) || ""; },
      removeProperty(k) { styleProps.delete(k); },
    },
    hidden: false,
    disabled: false,
    value: "",
    textContent: "",
    innerHTML: "",
    title: "",
    children: [],
    options: [],
    scrollTop: 0,
    scrollHeight: 400,
    clientHeight: 300,
    offsetWidth: 0,
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    removeAttribute(k) { attrs.delete(k); },
    addEventListener(t, fn) {
      if (!listeners.has(t)) listeners.set(t, []);
      listeners.get(t).push(fn);
    },
    removeEventListener(t, fn) {
      if (!listeners.has(t)) return;
      listeners.set(t, listeners.get(t).filter((x) => x !== fn));
    },
    dispatch(t, ev = {}) {
      const e = Object.assign({ type: t, target: el, currentTarget: el, preventDefault() {}, stopPropagation() {} }, ev);
      for (const fn of (listeners.get(t) || [])) fn(e);
      return e;
    },
    querySelector(sel) { return el.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => {
        if (!n || typeof n !== "object") return;
        if (sel.startsWith(".") && n.classList?.contains(sel.slice(1))) out.push(n);
        else if (!sel.startsWith(".") && String(n.tagName || "").toLowerCase() === sel.toLowerCase()) out.push(n);
        for (const c of (n.children || [])) walk(c);
      };
      for (const c of el.children) walk(c);
      return out;
    },
    closest() { return null; },
    contains(other) { return other === el; },
    append(...nodes) { el.children.push(...nodes); },
    appendChild(n) { el.children.push(n); return n; },
    replaceChildren(...nodes) { el.children = [...nodes]; },
    remove() {},
    focus() {},
    blur() {},
    getBoundingClientRect() { return { left: 0, top: 0, width: 1200, height: 800, right: 1200, bottom: 800 }; },
    setPointerCapture() {},
    releasePointerCapture() {},
  };
  return el;
}

const byId = new Map();
function getEl(id, tag = "div") {
  if (!byId.has(id)) byId.set(id, makeEl(id, tag));
  return byId.get(id);
}

const bodyEl = makeEl("body", "body");
const historyEl = getEl("draft-history", "ol");
const chatBriefBtn = getEl("chat-brief-btn", "button");
const chatBriefPanel = getEl("chat-brief-panel", "section");
const chatDecisionStrip = getEl("chat-decision-strip", "section");
const analyticsContent = getEl("analytics-content", "div");
const navAnalyticsBtn = getEl("nav-analytics-btn", "button");
const projectTree = getEl("project-tree", "div");

const fetchLog = [];
const lsStore = new Map();
const win = {
  innerWidth: 1440,
  innerHeight: 900,
  localStorage: {
    getItem(k) { return lsStore.has(k) ? lsStore.get(k) : null; },
    setItem(k, v) { lsStore.set(k, String(v)); },
    removeItem(k) { lsStore.delete(k); },
  },
  matchMedia() { return { matches: false, addEventListener() {} }; },
  addEventListener() {},
  dispatchEvent() {},
  setTimeout() { return 1; },
  clearTimeout() {},
  requestAnimationFrame(fn) { fn(); return 1; },
  fetch: async (url, init = {}) => {
    const s = String(url || "");
    fetchLog.push({ method: init.method || "GET", url: s, body: init.body || "" });
    if (s.includes("/api/projects")) {
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true,
          projects: [{ project_id: "proj-ui", name: "UI", workspace_path: "/tmp/ui", archived: false }],
          taskStates: {
            "TASK-S2": { task_ref: "TASK-S2", project_id: "proj-ui", title: "Slice 2 Task", status: "running", archived: false },
          },
        }),
      };
    }
    if (s.includes("/api/tasks/TASK-S2/conclusions")) {
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true,
          issueVersion: 1,
          artifactType: "research",
          conclusions: [],
          decisions: [
            {
              decisionId: "dec-1",
              title: "首次打开先试用还是先登录？",
              impact: "先试用可降流失，未登录仅本机保存",
              options: [{ id: "trial_first", label: "先试用" }, { id: "login_first", label: "先登录" }],
              status: "pending",
              issueVersion: 1,
            },
          ],
          gateStates: { status: "running", issueVersion: 1 },
          brief: {
            changed: ["C-1（opencode）已通过验证"],
            pendingDecisions: [{ decisionId: "dec-1", title: "首次打开先试用还是先登录？" }],
            blocked: [],
            nextSteps: ["有 1 项待拍板决定需确认"],
            issueVersion: 1,
            modelCalls: 0,
          },
        }),
      };
    }
    if (s.includes("/api/tasks/TASK-S2/decisions/confirm")) {
      return {
        ok: true, status: 200,
        json: async () => ({ ok: true, decision: { decisionId: "dec-1", selectedOption: "trial_first", issueVersion: 2 } }),
      };
    }
    if (s.includes("/api/tasks/TASK-S2/messages")) {
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true, cursor: 6,
          messages: [
            // Out-of-order: mention_delivered arrives BEFORE user_followup #1, AND duplicate SSE user_followup #1 arrives after!
            { id: "ev-deliv-1", task_ref: "TASK-S2", kind: "mention_delivered", sender_role: "opencode", text: "@opencode 已在安全边界接收定向消息 #1", meta: { messageId: 1, recipientRole: "opencode", deliveredAt: "2026-12-13T10:01:00Z" }, created_at: "2026-12-13T10:01:00Z" },
            { id: 1, messageId: 1, task_ref: "TASK-S2", kind: "user_followup", body: "@opencode 核对来源", recipientRole: "opencode", deliveryState: "queued", deliveryReason: "queued_for_next_safe_boundary", created_at: "2026-12-13T10:00:00Z" },
            { id: "ev-dup-1", task_ref: "TASK-S2", kind: "user_followup", sender_role: "user", text: "@opencode 核对来源", meta: { messageId: 1, recipientRole: "opencode", deliveryState: "queued" }, created_at: "2026-12-13T10:00:00Z" },
            { id: 3, task_ref: "TASK-S2", kind: "worker_progress", sender_role: "opencode", text: "进度 1：读取资料", meta: { cardId: "C-1" }, created_at: "2026-12-13T10:01:10Z" },
            { id: 4, task_ref: "TASK-S2", kind: "worker_progress", sender_role: "opencode", text: "进度 2：整理结论", meta: { cardId: "C-1" }, created_at: "2026-12-13T10:01:20Z" },
          ],
        }),
      };
    }
    if (s.includes("/api/telemetry/summary")) {
      return {
        ok: true, status: 200,
        json: async () => ({
          ok: true,
          summary: {
            kpis: { dispatchConversionRate: 0.5, prefixStabilityRate: 0.8, sessionReuseRate: 0.6 },
            cacheLedger: {
              modelCache: {
                cacheHitRate: 0.75,
                knownCacheReadTokens: 24000,
                knownInputTokens: 32000,
                coveredCalls: 3,
                unknownCalls: 1,
                totalCalls: 4,
                sessionSummaryCalls: 0,
                displayText: "可观测输入命中 75% · 覆盖 3/4",
              },
              collaborationCost: {
                totalForwardBytes: 3500,
                costByCurrency: { USD: 0.3 },
                costCoveredCalls: 3,
                costMissingCalls: 1,
                byPurpose: [{ purpose: "implement", calls: 3, coveredCalls: 2, unknownCalls: 1, cacheHitRate: 0.75, forwardBytes: 2900 }],
              },
            },
            funnel: [],
            breakpoints: [],
            hostReliability: [],
          },
        }),
      };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] }) };
  },
  EventSource: undefined,
  location: { href: "http://127.0.0.1:8766/", origin: "http://127.0.0.1:8766", protocol: "http:" },
  navigator: { clipboard: { writeText: async () => {} } },
  Notification: undefined,
};
win.window = win;

const doc = {
  body: bodyEl,
  documentElement: makeEl("html", "html"),
  head: makeEl("head", "head"),
  activeElement: null,
  getElementById(id) { return getEl(id); },
  querySelector(sel) {
    if (sel === ".workbench-v3") return bodyEl;
    if (sel === ".v4-shell") return getEl("teamup-workbench");
    if (sel === ".todos-split") return getEl("todos-split");
    return null;
  },
  querySelectorAll() { return []; },
  createElement(tag) { return makeEl("", tag); },
  createElementNS(_ns, tag) { return makeEl("", tag); },
  createTextNode(t) { return { textContent: t }; },
  addEventListener() {},
};

const ctx = vm.createContext({
  window: win,
  document: doc,
  localStorage: win.localStorage,
  navigator: win.navigator,
  location: win.location,
  fetch: win.fetch,
  setTimeout: win.setTimeout,
  clearTimeout: win.clearTimeout,
  requestAnimationFrame: win.requestAnimationFrame,
  Event: class Event { constructor(t) { this.type = t; } },
  AbortSignal: globalThis.AbortSignal,
  AbortController: globalThis.AbortController,
  URLSearchParams,
  console, Map, Set, Date, Math, JSON, Array, Object, Number, String, Boolean, RegExp, Promise, Error,
  encodeURIComponent, decodeURIComponent,
});

(async () => {
  runWorkbenchWithModules(ctx);
  const settle = async () => { for (let i = 0; i < 6; i += 1) await new Promise((r) => setImmediate(r)); };
  await settle();

  // Select TASK-S2
  const item = projectTree.querySelectorAll(".task-nav-item").find((el) => JSON.stringify(el).includes("Slice 2 Task"));
  assert.ok(item, "TASK-S2 item rendered");
  item.dispatch("click");
  await settle();

  // 1. Toggle zero-model brief: MUST render brief without making ANY /lead/discuss or model API call
  const callsBeforeBrief = fetchLog.length;
  chatBriefBtn.dispatch("click");
  assert.strictEqual(chatBriefPanel.hidden, false, "Brief panel opens");
  assert.ok(JSON.stringify(chatBriefPanel).includes("零模型调用"), "Brief shows zero-model badge");
  assert.ok(JSON.stringify(chatBriefPanel).includes("C-1（opencode）已通过验证"), "Brief shows projected change");
  assert.strictEqual(fetchLog.length, callsBeforeBrief, "Opening brief makes 0 extra network/model calls");

  // 2. Decision preview vs confirm separation
  assert.strictEqual(chatDecisionStrip.hidden, false, "Decision strip visible");
  const optBtns = chatDecisionStrip.querySelectorAll(".decision-option-btn");
  assert.strictEqual(optBtns.length, 2, "2 decision options rendered");
  const confirmsBeforePreview = fetchLog.filter((x) => x.url.includes("/decisions/confirm")).length;
  optBtns[0].dispatch("click"); // preview ONLY
  assert.strictEqual(
    fetchLog.filter((x) => x.url.includes("/decisions/confirm")).length,
    confirmsBeforePreview,
    "Previewing option must NOT confirm decision",
  );
  assert.ok(JSON.stringify(chatDecisionStrip).includes("尚未拍板"), "Preview shows uncommitted notice");

  const confirmBtn = chatDecisionStrip.querySelectorAll("button").find((b) => b.textContent === "确认拍板");
  assert.ok(confirmBtn && !confirmBtn.disabled, "Confirm button enabled after selecting preview");
  confirmBtn.dispatch("click");
  await settle();
  const confirmCalls = fetchLog.filter((x) => x.url.includes("/decisions/confirm"));
  assert.strictEqual(confirmCalls.length, 1, "Explicit confirm posts once");
  assert.ok(confirmCalls[0].body.includes('"expectedIssueVersion":1'), "Sends expectedIssueVersion");

  // 3. Honest @mention receipt upgraded to delivered even out-of-order + ZERO duplicate user bubbles + collapsible system fold + in-place progress refresh
  const userBubbles = historyEl.querySelectorAll(".chat-user-bubble");
  assert.strictEqual(userBubbles.length, 1, "SSE user_followup with meta.messageId=1 must dedupe cleanly with message row #1 (no duplicate bubble)");
  const histDump = JSON.stringify(historyEl);
  assert.ok(histDump.includes("已送达 @OpenCode"), "Out-of-order mention_delivered reconciles receipt pill to delivered");
  const folds = historyEl.querySelectorAll(".chat-sys-fold");
  assert.strictEqual(folds.length, 2, "mention_delivered before user + worker_progress after user collapse cleanly without crossing user bubble");
  assert.ok(histDump.includes("进度 2：整理结论"), "Latest progress retained");
  assert.ok(!histDump.includes("进度 1：读取资料"), "Old progress updated in-place instead of spamming duplicate rows");

  // 4. True cache ledger rendered separately from session continuity in Analytics drawer
  navAnalyticsBtn.dispatch("click");
  await settle();
  const anaDump = JSON.stringify(analyticsContent);
  assert.ok(anaDump.includes("真实缓存命中（逐调用）"), "Dedicated true cache KPI card rendered");
  assert.ok(anaDump.includes("可观测输入命中 75% · 覆盖 3/4"), "Exact 75% 3/4 coverage displayed");
  assert.ok(anaDump.includes("会话连续性（前缀 / 续接）"), "Session continuity separated from cache hit rate");
  assert.ok(anaDump.includes("非 Token"), "Forward bytes explicitly distinguished from tokens");

  console.log("U1_SLICE2_VM_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        res = subprocess.run(
            ["node", "-e", script, str(VENDOR / "workbench.js")],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"Node VM Slice 2 test failed:\nOUT:{res.stdout}\nERR:{res.stderr}")
        self.assertIn("U1_SLICE2_VM_OK", res.stdout)


class TestU1Slice2CodexR2Regressions(unittest.TestCase):
    """Exact counterexample regressions for every finding in Codex-U1-Slice2-R1-Review.md (1 P0 + 9 P1 + 3 P2)."""

    def test_p0_1_and_p1_1_controlled_op_never_repeats_on_exception_or_restart_and_single_use_readback(self) -> None:
        """P0-1 & P1-1: controlled_op with maxAttempts=2 enters ONCE on RuntimeError/restart, blocks auto-retry, unlocks single-use manual retry after confirmed_not_applied readback."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r2_p0_") as td:
            root = Path(td)
            ws = root / "non_git_ops"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="Ops", workspace_path=str(ws), project_id="proj-ops")
            runtime = LocalWorktreeRuntime()

            # (a) Worker raises RuntimeError("lost reply") -> enter_count MUST stay 1!
            detail = store.create_run(
                project_id="proj-ops",
                title="Controlled Op Exception Test",
                scope="Trigger webhook once",
                lead_role="codex",
                base_commit="",
                artifact_type="controlled_op",
                artifact_spec={"operationKind": "webhook", "rollbackHint": "cancel order"},
                cards=[{"cardId": "card-op1", "title": "Webhook 1", "summary": "Send once", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 2}],
                approval_mode="auto",
            )
            task_ref = detail["taskRef"]
            enter_count = 0

            def _exploding_worker(cli, **kwargs):
                nonlocal enter_count
                enter_count += 1
                if enter_count == 1:
                    raise RuntimeError("lost reply after external POST")
                return WorkerRunOutcome(completed=True, exit_code=0, reason_code="completed", summary="Retry succeeded cleanly")

            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            sched = DispatchScheduler(
                store=store,
                runtime=runtime,
                data_root=root,
                quota_bridge=fast_qb,
                worker_runner=_exploding_worker,
                clis=clis,
            )
            sched.start()
            sched.wake()
            try:
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    now_run = store.get_run_detail(task_ref)
                    if now_run and now_run["status"] in ("failed", "ready_to_accept", "accepted"):
                        break
                    time.sleep(0.05)
                time.sleep(0.25)
            finally:
                sched.stop()

            self.assertEqual(enter_count, 1, "P0-1: controlled_op MUST NEVER auto-re-enter after RuntimeError!")
            run_after = store.get_run_detail(task_ref)
            self.assertEqual(run_after["status"], "failed")
            self.assertEqual(run_after["cards"][0]["reasonCode"], "readback_required_before_retry")
            self.assertIsNone(store.claim_next_dispatch(available_roles=["opencode"]), "No auto re-claim allowed")

            # Manual retry WITHOUT readback MUST be rejected (409)!
            with self.assertRaises(StoreError) as cm_no_rb:
                store.retry_card(task_ref, card_id="card-op1")
            self.assertEqual(cm_no_rb.exception.code, "readback_required_before_retry")

            # P1-1: Register confirmed_not_applied readback on FAILED run via record_artifact_acceptance (explicit attempt=1 per R3 P0-2)
            rb_out = store.record_artifact_acceptance(
                task_ref,
                project_id="proj-ops",
                evidence={
                    "cardId": "card-op1",
                    "attempt": 1,
                    "readbackVerified": True,
                    "readbackState": "confirmed_not_applied",
                    "readbackSummary": "Confirmed external order was not created",
                },
            )
            self.assertEqual(rb_out["verdict"]["code"], "readback_confirmed_not_applied")

            # Now manual retry succeeds ONCE and consumes the single-use grant!
            retried, _, _ = store.retry_card(task_ref, card_id="card-op1")
            self.assertEqual(retried["status"], "running")

            # Execute attempt 2 -> succeeds
            sched2 = DispatchScheduler(
                store=store,
                runtime=runtime,
                data_root=root,
                quota_bridge=fast_qb,
                worker_runner=_exploding_worker,
                clis=clis,
            )
            sched2.start()
            sched2.wake()
            try:
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    now_run = store.get_run_detail(task_ref)
                    if now_run and now_run["status"] == "ready_to_accept":
                        break
                    time.sleep(0.05)
            finally:
                sched2.stop()
            self.assertEqual(enter_count, 2, "Single-use readback grant should allow exactly 1 explicit manual retry")

            # Attempting another retry on attempt 2 MUST fail because attempt 1's grant is consumed & bound to attempt 1!
            with self.assertRaises(StoreError) as cm_reuse:
                store.retry_card(task_ref, card_id="card-op1")
            self.assertEqual(cm_reuse.exception.code, "readback_required_before_retry")

            # (b) Simulated restart interruption (`recover_orphaned_dispatches`) on controlled_op MUST NOT re-queue!
            detail_r = store.create_run(
                project_id="proj-ops",
                title="Controlled Op Restart Test",
                scope="External op interrupted by daemon restart",
                lead_role="codex",
                base_commit="",
                artifact_type="controlled_op",
                cards=[{"cardId": "card-r1", "title": "Restart Op", "summary": "Send", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 2}],
                approval_mode="auto",
            )
            job_r = store.claim_next_dispatch(available_roles=["opencode"], incarnation_id="old-inc")
            self.assertIsNotNone(job_r)
            store.mark_dispatch_runtime(job_r["dispatchId"], proc_meta={"state": "launching", "workerEntered": True})
            rec_cnt, _ = store.recover_orphaned_dispatches(
                drain_orphan=lambda _info: (True, []),
                current_incarnation_id="new-inc",
            )
            self.assertEqual(rec_cnt, 1)
            run_r = store.get_run_detail(detail_r["taskRef"])
            self.assertEqual(run_r["status"], "failed")
            self.assertEqual(run_r["cards"][0]["reasonCode"], "readback_required_before_retry")
            self.assertIsNone(store.claim_next_dispatch(available_roles=["opencode"]), "Restart must NEVER auto-requeue controlled_op!")

    def test_p1_2_file_acceptance_51_deliverables_and_oversized_unparsed_json_fail_closed(self) -> None:
        """P1-2: >50 deliverables fails closed (deliverables_limit_exceeded) and >2MiB invalid JSON fails closed (artifact_unverified_too_large)."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r2_p12_") as td:
            ws = Path(td)
            # 51 deliverables where 50 exist and 51st is missing -> MUST NOT silently pass!
            files_51 = []
            for i in range(50):
                p = ws / f"f{i}.txt"
                p.write_text(f"ok-{i}", encoding="utf-8")
                files_51.append(f"f{i}.txt")
            files_51.append("missing_51.txt")
            v51 = evaluate_artifact_acceptance("file", spec={"deliverables": files_51}, evidence={}, workspace=ws)
            self.assertFalse(v51["passed"])
            self.assertEqual(v51["code"], "deliverables_limit_exceeded")

            # Invalid JSON > 256KiB (e.g. 300KiB) MUST be parsed and rejected as artifact_corrupted!
            bad_300k = ws / "bad300k.json"
            bad_300k.write_bytes(b"{" + b"a" * 300000)
            v300 = evaluate_artifact_acceptance("file", spec={"deliverables": ["bad300k.json"]}, evidence={}, workspace=ws)
            self.assertFalse(v300["passed"])
            self.assertEqual(v300["code"], "artifact_corrupted")

            # Invalid JSON > 2MiB MUST fail closed as artifact_unverified_too_large (NEVER silently pass)!
            huge_bad = ws / "huge_bad.json"
            huge_bad.write_bytes(b"{" + b"x" * (2 * 1024 * 1024 + 128))
            v_huge = evaluate_artifact_acceptance("file", spec={"deliverables": ["huge_bad.json"]}, evidence={}, workspace=ws)
            self.assertFalse(v_huge["passed"])
            self.assertEqual(v_huge["code"], "artifact_unverified_too_large")

    def test_p1_4_duplicate_decision_id_and_cli_non_git_research_p1_5(self) -> None:
        """P1-4 & P1-5: Duplicate decisionId rejected (400); spec.artifactType honored in store.create_run & CLI /api/cli/dispatch dryRun+create on non-Git folder."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r2_p145_") as td:
            root = Path(td)
            ws = root / "plain_docs"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="Plain Docs", workspace_path=str(ws), project_id="proj-docs")

            # P1-4: Duplicate decisionId rejected
            with self.assertRaises(StoreError) as cm_dup:
                store.create_run(
                    project_id="proj-docs",
                    title="Dup Decision",
                    scope="scope",
                    lead_role="codex",
                    base_commit="",
                    artifact_type="research",
                    cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                    spec={
                        "decisions": [
                            {"decisionId": "d1", "title": "T1", "options": [{"id": "a", "label": "A"}]},
                            {"decisionId": "d1", "title": "T2", "options": [{"id": "b", "label": "B"}]},
                        ],
                    },
                )
            self.assertEqual(cm_dup.exception.code, "duplicate_decision_id")

            # P1-5: store.create_run without explicit artifact_type honors spec["artifactType"]="research"
            d_spec = store.create_run(
                project_id="proj-docs",
                title="Spec Artifact Type",
                scope="scope",
                lead_role="codex",
                base_commit="",
                cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                spec={"artifactType": "research"},
            )
            self.assertEqual(d_spec["artifactType"], "research")

            # P1-5: CLI /api/cli/dispatch with spec.artifactType="research" & paths=[] on non-Git folder (dryRun + real create)
            runtime = LocalWorktreeRuntime()
            sched = DispatchScheduler(store=store, runtime=runtime, data_root=root, clis={
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            })
            cli_tok = "a" * 64
            app = TeamUpApp(
                store=store,
                runtime=runtime,
                scheduler=sched,
                quota_bridge=QuotaAndModelBridge(),
                static_dir=VENDOR,
                port=0,
                cli_token=cli_tok,
                enable_local_lead_cli=False,
            )
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            app.port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
            try:
                cli_headers = {"X-TeamUp-CLI-Token": cli_tok}
                st_dry, dry_res = _http_json(
                    base_url,
                    "/api/cli/dispatch",
                    method="POST",
                    headers=cli_headers,
                    body={
                        "projectId": "proj-docs",
                        "dryRun": True,
                        "spec": {
                            "title": "CLI Non-Git DryRun",
                            "artifactType": "research",
                            "cards": [{"cardId": "c-r", "title": "R", "summary": "Research", "paths": [], "eligibleRoles": ["opencode"]}],
                        },
                    },
                )
                self.assertEqual(st_dry, 200, f"dryRun failed: {dry_res}")
                self.assertEqual(dry_res["artifactType"], "research")

                st_go, go_res = _http_json(
                    base_url,
                    "/api/cli/dispatch",
                    method="POST",
                    headers=cli_headers,
                    body={
                        "projectId": "proj-docs",
                        "spec": {
                            "title": "CLI Non-Git Research",
                            "artifactType": "research",
                            "cards": [{"cardId": "c-r", "title": "R", "summary": "Research", "paths": [], "eligibleRoles": ["opencode"]}],
                        },
                    },
                )
                self.assertEqual(st_go, 200, f"CLI create failed: {go_res}")
                created_detail = store.get_run_detail(go_res["taskRef"])
                self.assertEqual(created_detail["artifactType"], "research")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_p1_6_and_p1_7_mention_overflow_launch_failure_zero_false_delivered_and_unreachable_settle(self) -> None:
        """P1-6 & P1-7 & P2-2: 11 queued mentions -> only 10 in prompt & delivered; headless_launch_failed -> 0 mention_delivered & forward_bytes=0."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r2_p167_") as td:
            root = Path(td)
            ws = root / "docs"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="Docs", workspace_path=str(ws), project_id="proj-m")
            runtime = LocalWorktreeRuntime()

            # (a) Launch failure -> ZERO mention_delivered events, forward_bytes == 0!
            d_fail = store.create_run(
                project_id="proj-m",
                title="Launch Fail Mention Test",
                scope="Check mention honesty",
                lead_role="codex",
                base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c1", "title": "C1", "summary": "Consult", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 1}],
                approval_mode="auto",
            )
            m_lf = store.add_message(
                project_id="proj-m",
                task_ref=d_fail["taskRef"],
                sender_role="user",
                body="@opencode 务必先看这条",
                recipient_role="opencode",
                delivery_state="queued",
            )
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }

            def _launch_fail_runner(cli, **kwargs):
                return WorkerRunOutcome(
                    completed=False,
                    exit_code=1,
                    reason_code="headless_launch_failed",
                    summary="spawn failed",
                    forward_bytes=0,
                )

            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            sched_lf = DispatchScheduler(store=store, runtime=runtime, data_root=root, quota_bridge=fast_qb, worker_runner=_launch_fail_runner, clis=clis)
            sched_lf.start()
            try:
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    rn = store.get_run_detail(d_fail["taskRef"])
                    if rn and rn["status"] == "failed":
                        break
                    time.sleep(0.05)
            finally:
                sched_lf.stop()

            evs_lf, _ = store.list_events(since=0, limit=200, project_id="proj-m")
            deliv_evs = [e for e in evs_lf if e["taskId"] == d_fail["taskRef"] and e["kind"] == "mention_delivered"]
            self.assertEqual(len(deliv_evs), 0, "P1-6: headless_launch_failed MUST emit ZERO mention_delivered events!")
            msgs_lf = store.list_messages(d_fail["taskRef"])
            m_lf_now = next(m for m in msgs_lf if m["id"] == m_lf["id"])
            self.assertEqual(m_lf_now["deliveryState"], "undelivered", "P1-7: undelivered after run failed")
            u_lf = build_usage_ledger(root / "teamup.sqlite3", task_ref=d_fail["taskRef"])
            self.assertEqual(u_lf["collaborationCost"]["totalForwardBytes"], 0, "P2-2: forward_bytes MUST be 0 on headless_launch_failed")

            # P2-2: Win32 cmdline trimming reports exact post-trim UTF-8 bytes (not raw 24000-quote pre-trim length)
            from teamupd.workers import _fit_win32_cmdline_with_bytes
            raw_quotes = '"' * 24000
            cmd_trimmed, actual_bytes = _fit_win32_cmdline_with_bytes(
                clis["opencode"],
                workspace=ws,
                prompt=raw_quotes,
                model=None,
                effort=None,
                resume_session_id="",
            )
            self.assertGreater(actual_bytes, 0)
            self.assertLess(actual_bytes, 24000, "Win32 trimmed prompt bytes must match actual transmitted bytes, not 24000")
            self.assertTrue(any(len(arg.encode("utf-8")) == actual_bytes for arg in cmd_trimmed))

            # (b) 11 queued mentions -> prompt includes exact 10, ONLY those 10 marked delivered (11th settled undelivered, NEVER falsely delivered)!
            d_11 = store.create_run(
                project_id="proj-m",
                title="Eleven Mentions Test",
                scope="Check 10-cap honesty",
                lead_role="codex",
                base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c11", "title": "C11", "summary": "Consult 11", "paths": [], "eligibleRoles": ["opencode"]}],
                approval_mode="auto",
            )
            ids_11 = []
            for i in range(1, 12):
                mm = store.add_message(
                    project_id="proj-m",
                    task_ref=d_11["taskRef"],
                    sender_role="user",
                    body=f"@opencode 第{i}条精准指令_TOKEN_{i}",
                    recipient_role="opencode",
                    delivery_state="queued",
                )
                ids_11.append(mm["id"])
            captured_p = []

            def _ok_runner(cli, **kwargs):
                captured_p.append(kwargs.get("prompt", ""))
                return WorkerRunOutcome(completed=True, exit_code=0, reason_code="completed", summary="ok 11")

            sched_11 = DispatchScheduler(store=store, runtime=runtime, data_root=root, quota_bridge=fast_qb, worker_runner=_ok_runner, clis=clis)
            sched_11.start()
            try:
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    rn = store.get_run_detail(d_11["taskRef"])
                    if rn and rn["status"] == "ready_to_accept":
                        break
                    time.sleep(0.05)
            finally:
                sched_11.stop()

            self.assertEqual(len(captured_p), 1)
            for i in range(1, 11):
                self.assertIn(f"TOKEN_{i}", captured_p[0])
            self.assertNotIn("TOKEN_11", captured_p[0], "11th mention exceeds 10-item cap and is not in prompt")
            msgs_11 = store.list_messages(d_11["taskRef"])
            by_id = {m["id"]: m for m in msgs_11}
            for i in range(10):
                self.assertEqual(by_id[ids_11[i]]["deliveryState"], "delivered")
            self.assertEqual(by_id[ids_11[10]]["deliveryState"], "undelivered", "11th overflow mention MUST NEVER be falsely marked delivered!")

    def test_p1_8_and_p1_9_cumulative_deltas_null_and_conflict_guards_and_cross_dispatch_session_summary(self) -> None:
        """P1-8 & P1-9: Cumulative turn.completed delta normalization, null/conflicting cache fields -> unknown, missing usage turn in denominator, standalone session_summary cost/bytes."""
        # 1. Cumulative OpenAI turn.completed: (100/90/$0.10) then (300/90/$0.30) -> deltas (100/90/$0.10) + (200/0/$0.20) = total 300/90/$0.30 (30%, NOT 45%)!
        cum_events = [
            {"type": "turn.completed", "turn_id": "t1", "model": "gpt-5", "is_cumulative": True, "usage": {"input_tokens": 100, "cached_input_tokens": 90, "output_tokens": 10, "cost_usd": 0.10}},
            {"type": "turn.completed", "turn_id": "t2", "model": "gpt-5", "is_cumulative": True, "usage": {"input_tokens": 300, "cached_input_tokens": 90, "output_tokens": 25, "cost_usd": 0.30}},
        ]
        recs_cum = extract_usage_from_jsonl_events(cum_events, role="codex", model="gpt-5")
        self.assertEqual(len(recs_cum), 2)
        self.assertEqual((recs_cum[0].input_tokens, recs_cum[0].cache_read_tokens), (100, 90))
        self.assertEqual((recs_cum[1].input_tokens, recs_cum[1].cache_read_tokens), (200, 0))
        self.assertAlmostEqual(sum(r.cost_amount for r in recs_cum), 0.30, places=6)

        # 2. Anthropic explicit null cache_creation_input_tokens -> unknown (NEVER assume 0!)
        null_ev = [
            {"type": "message_start", "message": {"id": "m-null", "model": "claude-sonnet", "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "cache_creation_input_tokens": None}}},
            {"type": "message_stop"},
        ]
        recs_null = extract_usage_from_jsonl_events(null_ev, role="dsh")
        self.assertEqual(len(recs_null), 1)
        self.assertEqual(recs_null[0].precision, "unknown")
        self.assertEqual(recs_null[0].unknown_reason, "invalid_or_null_anthropic_cache_creation")

        # 3. Conflicting OpenAI cached token fields (90 vs 10) -> unknown!
        conflict_ev = [
            {"type": "response.completed", "response": {"id": "r-conf", "model": "gpt-5", "usage": {"input_tokens": 100, "cached_input_tokens": 90, "input_tokens_details": {"cached_tokens": 10}}}},
        ]
        recs_conf = extract_usage_from_jsonl_events(conflict_ev, role="codex")
        self.assertEqual(len(recs_conf), 1)
        self.assertEqual(recs_conf[0].precision, "unknown")
        self.assertEqual(recs_conf[0].unknown_reason, "contradictory_cached_token_fields")

        # 4. Two distinct turns where 2nd turn lacks `usage` -> 2 records (1 known, 1 unknown -> 1/2 coverage)!
        missing_ev = [
            {"type": "turn.completed", "turn_id": "a1", "model": "gpt-5", "usage": {"input_tokens": 100, "cached_input_tokens": 80, "cost_usd": 0.10}},
            {"type": "turn.completed", "turn_id": "a2", "model": "gpt-5"},
        ]
        recs_miss = extract_usage_from_jsonl_events(missing_ev, role="codex")
        self.assertEqual(len(recs_miss), 2)
        self.assertEqual(recs_miss[0].precision, "exact")
        self.assertEqual(recs_miss[1].precision, "unknown")

        # 5. Cross-dispatch standalone session_summary cost & forward_bytes MUST be included while marking costComplete=False!
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r2_p19_") as td:
            db = Path(td) / "teamup.sqlite3"
            store = TeamUpStore(db)
            store.create_project(name="Ledger", workspace_path=td, project_id="proj-l")
            run_l = store.create_run(
                project_id="proj-l",
                title="Ledger Mix",
                scope="scope",
                lead_role="codex",
                base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["codex"]}],
            )
            # Mark run accepted so qualifiedDeliveries == 1
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'accepted' WHERE task_ref = ?", (run_l["taskRef"],))
            # Dispatch 1: per-call ($0.10, 1024B)
            store.record_usage_call(
                project_id="proj-l", task_ref=run_l["taskRef"], dispatch_id="disp-1", attempt=1, turn=1, call_id="c1",
                role="codex", model="gpt-5", purpose="implement",
                input_tokens=100, cache_read_tokens=80, input_includes_cache=True,
                granularity="call", source="provider_usage", precision="exact",
                cost_amount=0.10, cost_currency="USD", forward_bytes=1024,
            )
            # Dispatch 2: standalone session_summary ($0.90, 1024B)
            store.record_usage_call(
                project_id="proj-l", task_ref=run_l["taskRef"], dispatch_id="disp-2", attempt=1, turn=1, call_id="sum-1",
                role="opencode", model="ds", purpose="implement",
                input_tokens=500, cache_read_tokens=400, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.90, cost_currency="USD", forward_bytes=1024,
            )
            led = build_usage_ledger(db, task_ref=run_l["taskRef"])
            self.assertEqual(led["collaborationCost"]["totalForwardBytes"], 2048)
            self.assertEqual(led["collaborationCost"]["costByCurrency"], {"USD": 1.0})
            self.assertFalse(led["collaborationCost"]["costComplete"])
            self.assertIsNone(led["collaborationCost"]["costPerQualifiedDelivery"])
            self.assertEqual(led["collaborationCost"]["costPerQualifiedDeliveryReason"], "session_summary_coverage_unknown")
            self.assertIn("仅包含 Worker", led["scopeNote"])

    def test_p1_4_p2_1_p2_3_frontend_vm_version_invalidation_full_text_merge_and_by_role_calls(self) -> None:
        """Node VM regression for P1-4 (v1->v2 preview invalidation + option impact/evidence), P1-5 (non-code summary + artifact-accept), P1-7 (mention_undelivered), P2-1 (404-char STOP body merge), P2-3 (byRole/calls/scopeNote)."""
        script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const jsPath = process.argv[1];
const src = fs.readFileSync(jsPath, "utf8");
const SIBLING_MODS = [
  "workbench-catalog.js",
  "workbench-sse.js",
  "workbench-blueprint.js",
  "workbench-gantt.js",
  "workbench-diff.js",
  "workbench-chat-views.js",
  "workbench-ops-quota.js",
];
function runWorkbenchWithModules(targetCtx) {
  const dir = path.dirname(jsPath);
  for (const mod of SIBLING_MODS) {
    vm.runInContext(fs.readFileSync(path.join(dir, mod), "utf8"), targetCtx, { filename: mod });
  }
  vm.runInContext(src, targetCtx, { filename: "workbench.js" });
}
const elements = new Map();
function makeEl(id = "", tag = "div") {
  const listeners = new Map();
  const children = [];
  const classSet = new Set();
  const attrs = new Map();
  let _id = id;
  const el = {
    get id() { return _id; },
    set id(v) { _id = String(v || ""); if (_id) elements.set(_id, this); },
    tagName: tag.toUpperCase(), hidden: false, disabled: false, value: "", checked: false,
    textContent: "", scrollTop: 0, scrollHeight: 400, clientHeight: 200, open: false,
    dataset: {}, style: { setProperty() {}, removeProperty() {} },
    options: [],
    classList: {
      add(...xs) { xs.forEach((x) => classSet.add(x)); },
      remove(...xs) { xs.forEach((x) => classSet.delete(x)); },
      toggle(x, f) { if (f === undefined ? !classSet.has(x) : f) classSet.add(x); else classSet.delete(x); },
      contains(x) { return classSet.has(x); },
    },
    set className(v) { classSet.clear(); String(v || "").split(/\s+/).filter(Boolean).forEach((x) => classSet.add(x)); },
    get className() { return [...classSet].join(" "); },
    get children() { return children; },
    append(...nodes) { for (const n of nodes) if (n) { children.push(n); if (tag === "select" && n.tagName === "OPTION") this.options.push(n); } },
    replaceChildren(...nodes) { children.length = 0; this.options.length = 0; this.append(...nodes); },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) ?? null; },
    removeAttribute(k) { attrs.delete(k); },
    addEventListener(t, fn) { if (!listeners.has(t)) listeners.set(t, []); listeners.get(t).push(fn); },
    dispatch(t, ev = {}) { for (const fn of (listeners.get(t) || [])) fn({ preventDefault() {}, stopPropagation() {}, target: this, currentTarget: this, ...ev }); },
    focus() {}, blur() {}, remove() {}, contains() { return false; }, closest() { return null; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => {
        if (!n || !Array.isArray(n.children)) return;
        for (const c of n.children) {
          if (
            (sel.startsWith(".") && c.classList?.contains(sel.slice(1)))
            || (sel.startsWith("#") && c.id === sel.slice(1))
            || (sel.toUpperCase() === c.tagName)
          ) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    },
  };
  if (id) elements.set(id, el);
  return el;
}
function getEl(id) {
  if (!elements.has(id)) {
    const tag = id.includes("select") || id.includes("artifact-type") ? "select" : (id.includes("message") ? "textarea" : "div");
    makeEl(id, tag);
  }
  return elements.get(id);
}

const bodyEl = makeEl("", "body");
const projectTree = getEl("project-tree");
const chatDecisionStrip = getEl("chat-decision-strip");
const historyEl = getEl("draft-history");
const analyticsContent = getEl("analytics-content");
const navAnalyticsBtn = getEl("nav-analytics-btn");
const composerArtifactType = getEl("composer-artifact-type");
composerArtifactType.value = "research";
const draftMessage = getEl("draft-message");
const approvalAlertBtn = getEl("approval-alert-btn");
const approvalModal = getEl("approval-modal");
const approvalModalConfirm = getEl("approval-modal-confirm");
const approvalModalArtifactForm = getEl("approval-modal-artifact-form");

const longMsg404 = "@opencode " + "A".repeat(390) + "STOP";
assert.strictEqual(longMsg404.length, 404);
const fetchLog = [];
let issueVer = 1;
const decStates = { d0: "pending", d1: "pending" };
let esHandlers = new Map();

const win = {
  SANYUAN_SAMPLE: {
    ok: true, online: true, scenarioId: "live", projectId: "proj-r2",
    task: {
      id: "TASK-R2", projectId: "proj-r2", title: "Research R2", status: "ready_to_accept",
      collectReady: true, artifactType: "research", issueVersion: 1,
      stage: { code: "collect_ready", label: "待验收" },
      dispatchPool: {
        mode: "dynamic_pool", terminal: true,
        counts: { total: 1, green: 1, red: 0, running: 0, queued: 0 },
        cards: [{
          cardId: "card-r1", title: "调研卡", status: "passed", assignedRole: "opencode",
          delivery: { deliverySummary: "真实非代码调研结论：先试用更优", artifactType: "research" },
        }],
      },
    },
    agents: [{ id: "opencode", role: "opencode", cardId: "card-r1", status: "passed", activity: { state: "returned" } }],
  },
  matchMedia: () => ({ matches: true, addEventListener() {} }),
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  navigator: { clipboard: { writeText: async () => {} } },
  location: { search: "", href: "http://127.0.0.1:8766/" },
  innerWidth: 1440,
  addEventListener() {},
  dispatchEvent() {},
  setTimeout: (fn) => { return 1; },
  clearTimeout() {},
  requestAnimationFrame: (fn) => { fn(); return 1; },
  EventSource: class FakeES {
    constructor() { esHandlers = new Map(); }
    addEventListener(k, fn) { esHandlers.set(k, fn); }
    close() {}
  },
  fetch: async (url, opts = {}) => {
    const u = String(url);
    fetchLog.push({ url: u, method: opts.method || "GET", body: opts.body || "" });
    const mk = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data, text: async () => JSON.stringify(data) });
    if (u.startsWith("/api/projects")) {
      return mk({
        ok: true,
        projects: [{ project_id: "proj-r2", name: "R2 Research", workspace_path: "D:\\non-git-r2" }],
        taskStates: { "TASK-R2": { task_id: "TASK-R2", project_id: "proj-r2", title: "Research R2", start_state: "committed" } },
      });
    }
    if (u.startsWith("/api/tasks/TASK-R2/conclusions")) {
      return mk({
        ok: true, issueVersion: issueVer, artifactType: "research",
        conclusions: [{ receiptId: "r1", cardId: "card-r1", roleId: "opencode", summary: "真实非代码调研结论：先试用更优" }],
        decisions: [
          {
            decisionId: "d0", title: "决策 0", status: decStates.d0, issueVersion: issueVer,
            options: [
              { id: "a0", label: "方案A0", impact: "A0专属影响", reason: "A0依据", evidenceRefs: ["ref://a0"] },
              { id: "b0", label: "方案B0", impact: "B0专属影响", reason: "B0依据", evidenceRefs: ["ref://b0"] },
            ],
          },
          {
            decisionId: "d1", title: "决策 1", status: decStates.d1, issueVersion: issueVer,
            options: [{ id: "a1", label: "方案A1", impact: "A1影响" }, { id: "b1", label: "方案B1", impact: "B1影响" }],
          },
        ],
        brief: { changed: ["真实非代码调研结论：先试用更优"], pendingDecisions: [], blocked: [], nextSteps: [], issueVersion: issueVer, modelCalls: 0 },
      });
    }
    if (u.startsWith("/api/tasks/TASK-R2/decisions/confirm")) {
      const b = JSON.parse(opts.body);
      decStates[b.decisionId] = "confirmed";
      issueVer += 1;
      return mk({ ok: true, decision: { decisionId: b.decisionId, selectedOption: b.selectedOption, issueVersion: issueVer } });
    }
    if (u.startsWith("/api/tasks/TASK-R2/messages")) {
      return mk({
        ok: true,
        messages: [
          { id: 10, messageId: 10, msg_kind: "user_followup", sender_role: "user", body: longMsg404, recipientRole: "opencode", deliveryState: "queued" },
        ],
        cursor: 10,
      });
    }
    if (u.startsWith("/api/tasks/TASK-R2/artifact-accept")) {
      return mk({ ok: true, verdict: { passed: true, code: "accepted" }, run: { status: "accepted" } });
    }
    if (u.startsWith("/api/telemetry/summary")) {
      return mk({
        ok: true,
        summary: {
          kpis: { verifyPassRate: 1, verifyTotalCount: 1, verifyFailedCount: 0, prefixStabilityRate: 1, sessionReuseRate: 1 },
          funnel: [], breakpoints: [], hostReliability: [],
          cacheLedger: {
            scopeNote: "统计范围：仅包含 Worker 执行派发（不含主控讨论、只读顾问与独立复核调用）",
            modelCache: { cacheHitRate: 0.75, knownCacheReadTokens: 300, knownInputTokens: 400, coveredCalls: 1, unknownCalls: 0, totalCalls: 1, displayText: "可观测输入命中 75% · 覆盖 1/1" },
            collaborationCost: {
              totalForwardBytes: 512, costByCurrency: { USD: 0.05 }, costCoveredCalls: 1, costMissingCalls: 0, costComplete: true,
              byPurpose: [{ purpose: "implement", calls: 1, coveredCalls: 1, unknownCalls: 0, knownCacheReadTokens: 300, knownInputTokens: 400, cacheHitRate: 0.75, forwardBytes: 512 }],
              byRole: [{ role: "opencode", calls: 1, coveredCalls: 1, unknownCalls: 0, knownCacheReadTokens: 300, knownInputTokens: 400, cacheHitRate: 0.75, forwardBytes: 512 }],
            },
            calls: [{ role: "opencode", purpose: "implement", status: "known", inputTokens: 400, cacheReadTokens: 300, forwardBytes: 512, costAmount: 0.05, costCurrency: "USD" }],
          },
        },
      });
    }
    if (u.startsWith("/api/ops/status")) return mk({ ok: true, statusCard: { hosts: {}, capabilities: { approvalFocus: { wired: false } } } });
    if (u.startsWith("/api/hosts/catalog")) return mk({ ok: true, hosts: [{ id: "codex", label: "Codex", enabled: true }, { id: "opencode", label: "OpenCode", enabled: true }], roles: ["codex", "opencode"] });
    return mk({ ok: true });
  },
};

const doc = {
  body: bodyEl, head: makeEl("", "head"), documentElement: makeEl("", "html"),
  getElementById(id) { return getEl(id); },
  querySelector(sel) {
    if (sel === ".workbench-v3") return bodyEl;
    if (sel === ".v4-shell") return getEl("teamup-workbench");
    if (sel === ".todos-split") return getEl("todos-split");
    return null;
  },
  querySelectorAll() { return []; },
  createElement(tag) { return makeEl("", tag); },
  createElementNS(_ns, tag) { return makeEl("", tag); },
  createTextNode(t) { return { textContent: t }; },
  addEventListener() {},
};

const ctx = vm.createContext({
  window: win, document: doc, localStorage: win.localStorage, navigator: win.navigator, location: win.location,
  fetch: win.fetch, setTimeout: win.setTimeout, clearTimeout: win.clearTimeout, requestAnimationFrame: win.requestAnimationFrame,
  Event: class Event { constructor(t) { this.type = t; } },
  AbortSignal: globalThis.AbortSignal, AbortController: globalThis.AbortController, URLSearchParams, TextEncoder,
  console, Map, Set, Date, Math, JSON, Array, Object, Number, String, Boolean, RegExp, Promise, Error,
  encodeURIComponent, decodeURIComponent,
});

(async () => {
  runWorkbenchWithModules(ctx);
  const settle = async () => { for (let i = 0; i < 8; i += 1) await new Promise((r) => setImmediate(r)); };
  await settle();

  // P1-5: Real non-code summary shown instead of "已完成改动并通过封存核验"
  const histStr1 = JSON.stringify(historyEl);
  assert.ok(histStr1.includes("真实非代码调研结论：先试用更优"), "Real non-code summary rendered");
  assert.ok(!histStr1.includes("已完成改动并通过封存核验"), "Never show hardcoded code verification fallback on non-code task");

  // P2-1: Simulate 400-char truncated SSE user_followup arriving BEFORE GET /messages full 404-char body!
  // Wait: GET /messages already loaded id=10 with 404 chars; verify STOP suffix is intact!
  assert.ok(histStr1.includes("STOP"), "P2-1: Full 404-char message ending with STOP preserved");

  // Simulate another message #20 arriving as 400-char SSE preview, then full 404-char row, then mention_undelivered SSE!
  const ufHandler = esHandlers.get("user_followup");
  const undelivHandler = esHandlers.get("mention_undelivered");
  assert.ok(ufHandler && undelivHandler, "SSE registers user_followup & mention_undelivered listeners");
  ufHandler({ data: JSON.stringify({ id: "ev-20", seq: 20, kind: "user_followup", taskId: "TASK-R2", projectId: "proj-r2", text: longMsg404.slice(0, 400), meta: { messageId: 20, recipientRole: "opencode", deliveryState: "queued" } }) });
  assert.ok(!JSON.stringify(historyEl).includes("ev-20-missing"));
  // Now full 404-char message arrives with same messageId=20 -> MUST merge full text ending with STOP!
  ufHandler({ data: JSON.stringify({ id: 20, messageId: 20, kind: "user_followup", taskId: "TASK-R2", projectId: "proj-r2", body: longMsg404 + "_END20", recipientRole: "opencode", deliveryState: "queued" }) });
  assert.ok(JSON.stringify(historyEl).includes("STOP_END20"), "P2-1: Full message text merged over 400-char SSE preview");
  // Now mention_undelivered arrives -> receipt flips to 未送达!
  undelivHandler({ data: JSON.stringify({ id: "ev-21", seq: 21, kind: "mention_undelivered", taskId: "TASK-R2", projectId: "proj-r2", text: "未送达", meta: { messageId: 20, recipientRole: "opencode", deliveryReason: "no_remaining_turn_for_role" } }) });
  assert.ok(JSON.stringify(historyEl).includes("未送达"), "P1-7: mention_undelivered updates receipt pill");

  // P1-4: Preview d0 option A0 vs B0 switches impact/reason/evidence; preview d1 at v1, confirm d0 (v1->v2), d1 preview MUST clear!
  const cards = chatDecisionStrip.querySelectorAll(".decision-card");
  assert.strictEqual(cards.length, 2, "Both d0 and d1 rendered");
  cards[0].querySelectorAll(".decision-option-btn")[0].dispatch("click");
  assert.ok(JSON.stringify(chatDecisionStrip).includes("A0专属影响"), "A0 impact shown");
  assert.ok(JSON.stringify(chatDecisionStrip).includes("ref://a0"), "A0 evidence shown");
  chatDecisionStrip.querySelectorAll(".decision-card")[0].querySelectorAll(".decision-option-btn")[1].dispatch("click");
  assert.ok(JSON.stringify(chatDecisionStrip).includes("B0专属影响"), "Switching preview updates to B0 impact");
  assert.ok(JSON.stringify(chatDecisionStrip).includes("ref://b0"), "Switching preview updates to B0 evidence");
  // Preview d1 under v1
  chatDecisionStrip.querySelectorAll(".decision-card")[1].querySelectorAll(".decision-option-btn")[0].dispatch("click");
  let d1Confirm = chatDecisionStrip.querySelectorAll(".decision-card")[1].querySelectorAll("button").find((b) => b.textContent === "确认拍板");
  assert.strictEqual(d1Confirm.disabled, false, "d1 confirm enabled at v1");
  // Now confirm d0 (advances v1 -> v2)
  const d0Confirm = chatDecisionStrip.querySelectorAll(".decision-card")[0].querySelectorAll("button").find((b) => b.textContent === "确认拍板");
  d0Confirm.dispatch("click");
  await settle();
  // Remaining card is d1 at v2; its v1 preview MUST have been invalidated so confirm button is disabled!
  const remCards = chatDecisionStrip.querySelectorAll(".decision-card");
  assert.strictEqual(remCards.length, 1, "Only d1 remains pending");
  d1Confirm = remCards[0].querySelectorAll("button").find((b) => b.textContent === "确认拍板");
  assert.strictEqual(d1Confirm.disabled, true, "P1-4: d1 v1 preview MUST be invalidated after issueVersion advances to v2!");

  // P1-5: Opening approval modal on non-code ready_to_accept task shows "验收产物" & submits to /artifact-accept!
  approvalAlertBtn.dispatch("click");
  await settle();
  assert.strictEqual(approvalModalConfirm.textContent, "确认验收产物", "Non-code modal button says 确认验收产物 (not 验收并合入代码)");
  const citEl = elements.get("artifact-accept-citations");
  assert.ok(citEl, "Research citations input rendered inside modal");
  citEl.value = "https://example.com/r2";
  approvalModalConfirm.dispatch("click");
  await settle();
  assert.ok(fetchLog.some((x) => x.url.includes("/api/tasks/TASK-R2/artifact-accept")), "Non-code acceptance posts to /artifact-accept");

  // P2-3: Analytics renders scopeNote, byRole, and collapsible calls details!
  navAnalyticsBtn.dispatch("click");
  await settle();
  const anaStr = JSON.stringify(analyticsContent);
  assert.ok(anaStr.includes("仅包含 Worker"), "P2-3: scopeNote rendered");
  assert.ok(anaStr.includes("按执行端核对"), "P2-3: byRole section rendered");
  assert.ok(anaStr.includes("最近调用明细"), "P2-3: collapsible calls details rendered");

  console.log("U1_SLICE2_R2_VM_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        res = subprocess.run(
            ["node", "-e", script, str(VENDOR / "workbench.js")],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"Node VM Slice 2 R2 test failed:\nOUT:{res.stdout}\nERR:{res.stderr}")
        self.assertIn("U1_SLICE2_R2_VM_OK", res.stdout)


class TestU1Slice2CodexR3Regressions(unittest.TestCase):
    """Exact counterexample regression tests for all 13 Codex R2 findings (2 P0, 7 P1, 4 P2)."""

    def test_r3_p0_1_downstream_controlled_op_replay_and_rework_bypass_blocked(self) -> None:
        """P0-1: Retrying upstream A in A->B controlled_op MUST require readback for executed B without consuming A's grant; rework_cards_from_review enforces the same gate; never-executed downstream needs no grant."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r3_p01_") as td:
            root = Path(td)
            ws = root / "ops_ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="OpsDAG", workspace_path=str(ws), project_id="proj-dag")
            runtime = LocalWorktreeRuntime()
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }

            # (1) A -> B controlled_op: both execute and pass attempt 1
            detail = store.create_run(
                project_id="proj-dag",
                title="Controlled Op DAG A->B",
                scope="External side effect A then B",
                lead_role="codex",
                base_commit="",
                artifact_type="controlled_op",
                cards=[
                    {"cardId": "A", "title": "Op A", "summary": "Run A", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 2},
                    {"cardId": "B", "title": "Op B", "summary": "Run B", "paths": [], "dependsOn": ["A"], "eligibleRoles": ["opencode"], "maxAttempts": 2},
                ],
                approval_mode="auto",
            )
            task_ref = detail["taskRef"]
            exec_log: list[tuple[str, int]] = []

            def _runner(cli, **kwargs):
                p = str(kwargs.get("prompt") or "")
                cur = store.get_run_detail(task_ref)
                running_card = next((c for c in cur["cards"] if c["status"] == "executing"), None)
                cid = running_card["cardId"] if running_card else ("A" if "Op A" in p else "B")
                att = running_card["attempt"] if running_card else 1
                exec_log.append((cid, att))
                return WorkerRunOutcome(completed=True, exit_code=0, reason_code="completed", summary=f"{cid}@{att} done")

            sched = DispatchScheduler(store=store, runtime=runtime, data_root=root, quota_bridge=fast_qb, worker_runner=_runner, clis=clis)
            sched.start()
            try:
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    rn = store.get_run_detail(task_ref)
                    if rn and rn["status"] == "ready_to_accept":
                        break
                    time.sleep(0.05)
            finally:
                sched.stop()

            self.assertEqual(exec_log, [("A", 1), ("B", 1)])
            self.assertEqual(sum(1 for cid, _ in exec_log if cid == "B"), 1)

            # Register confirmed_not_applied ONLY for A:1 (NOT B:1)
            store.record_controlled_op_readback(
                task_ref,
                project_id="proj-dag",
                card_id="A",
                attempt=1,
                readback_verified=True,
                readback_state="confirmed_not_applied",
                readback_summary="Verified A did not apply",
            )

            # Retry A MUST be rejected because downstream B was executed (attempt=1) and lacks readback grant!
            with self.assertRaises(StoreError) as cm_ab:
                store.retry_card(task_ref, card_id="A")
            self.assertEqual(cm_ab.exception.code, "readback_required_before_retry")
            self.assertIn("B", str(cm_ab.exception.details.get("missingCards")))

            # Verify A's grant was NOT consumed (atomic all-or-nothing check)
            after_reject = store.get_run_detail(task_ref)
            self.assertFalse(after_reject["readbackGrants"]["A:1"].get("used"), "A:1 grant must NOT be consumed when B:1 is missing")

            # Verify rework_cards_from_review CANNOT bypass controlled_op readback gate either!
            with self.assertRaises(StoreError) as cm_rw:
                store.rework_cards_from_review(task_ref, feedback_by_card={"A": "please redo"})
            self.assertEqual(cm_rw.exception.code, "readback_required_before_retry")
            self.assertFalse(store.get_run_detail(task_ref)["readbackGrants"]["A:1"].get("used"))

            # B's execution count MUST still be 1 (no replay happened!)
            self.assertIsNone(store.claim_next_dispatch(available_roles=["opencode"]))
            self.assertEqual(sum(1 for cid, _ in exec_log if cid == "B"), 1)

            # Now register B:1 as well -> retry_card(A) succeeds & consumes BOTH A:1 and B:1 grants atomically!
            store.record_controlled_op_readback(
                task_ref,
                project_id="proj-dag",
                card_id="B",
                attempt=1,
                readback_verified=True,
                readback_state="confirmed_not_applied",
                readback_summary="Verified B did not apply",
            )
            retried, _, _ = store.retry_card(task_ref, card_id="A")
            self.assertEqual(retried["status"], "running")
            self.assertTrue(retried["readbackGrants"]["A:1"].get("used"))
            self.assertTrue(retried["readbackGrants"]["B:1"].get("used"))

            sched2 = DispatchScheduler(store=store, runtime=runtime, data_root=root, quota_bridge=fast_qb, worker_runner=_runner, clis=clis)
            sched2.start()
            try:
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    rn = store.get_run_detail(task_ref)
                    if rn and rn["status"] == "ready_to_accept":
                        break
                    time.sleep(0.05)
            finally:
                sched2.stop()
            self.assertEqual(exec_log, [("A", 1), ("B", 1), ("A", 2), ("B", 2)])

            # (2) Never-executed downstream card (attempt == 0, blocked_failed) MUST NOT require readback!
            d_unexec = store.create_run(
                project_id="proj-dag",
                title="Unexecuted Downstream Test",
                scope="A fails before B ever executes",
                lead_role="codex",
                base_commit="",
                artifact_type="controlled_op",
                cards=[
                    {"cardId": "A", "title": "Op A", "summary": "Run A", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 2},
                    {"cardId": "B", "title": "Op B", "summary": "Run B", "paths": [], "dependsOn": ["A"], "eligibleRoles": ["opencode"], "maxAttempts": 2},
                ],
                approval_mode="auto",
            )
            j_a1 = store.claim_next_dispatch(available_roles=["opencode"])
            self.assertIsNotNone(j_a1)
            store.finish_dispatch(j_a1["dispatchId"], passed=False, exit_code=1, reason_code="headless_cli_failed", summary="A failed", commit_sha="", stats={})
            # Rework on failed card A without readback MUST be rejected
            with self.assertRaises(StoreError) as cm_rw2:
                store.rework_cards_from_review(d_unexec["taskRef"], feedback_by_card={"A": "retry"})
            self.assertEqual(cm_rw2.exception.code, "readback_required_before_retry")
            # Register readback ONLY for A:1 (B never executed -> attempt == 0)
            store.record_controlled_op_readback(
                d_unexec["taskRef"], project_id="proj-dag", card_id="A", attempt=1,
                readback_verified=True, readback_state="confirmed_not_applied", readback_summary="A not applied",
            )
            retried2, _, _ = store.retry_card(d_unexec["taskRef"], card_id="A")
            self.assertEqual(retried2["status"], "running")

    def test_r3_p0_2_and_p1_1_stale_readback_replay_running_prereg_and_confirmed_acceptance_http(self) -> None:
        """P0-2 & P1-1: Reject bare/running/stale/reused readback grants; separate 200 readback registration from accepted=True; accept confirmed+outcome=applied."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r3_p02_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="OpHTTP", workspace_path=str(ws), project_id="proj-op")
            runtime = LocalWorktreeRuntime()
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }
            sched = DispatchScheduler(store=store, runtime=runtime, data_root=root, quota_bridge=fast_qb, clis=clis)
            app = TeamUpApp(store=store, runtime=runtime, scheduler=sched, quota_bridge=QuotaAndModelBridge(), static_dir=VENDOR, port=0, enable_local_lead_cli=False)
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            app.port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            base_url = f"http://127.0.0.1:{app.port}"
            headers = {"Origin": base_url, "Sec-Fetch-Site": "same-origin"}
            try:
                d = store.create_run(
                    project_id="proj-op",
                    title="Stale Replay Guard",
                    scope="Verify readback identity",
                    lead_role="codex",
                    base_commit="",
                    artifact_type="controlled_op",
                    cards=[{"cardId": "op1", "title": "Op1", "summary": "Execute", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 3}],
                    approval_mode="auto",
                )
                ref = d["taskRef"]
                j1 = store.claim_next_dispatch(available_roles=["opencode"])
                assert j1 is not None
                disp1 = j1["dispatchId"]

                # (a) Pre-registering readback WHILE op1 attempt 1 is still running MUST fail 409!
                st_run, body_run = _http_json(
                    base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers,
                    body={"projectId": "proj-op", "cardId": "op1", "attempt": 1, "dispatchId": disp1, "readbackVerified": True, "readbackState": "confirmed_not_applied", "readbackSummary": "pre"},
                )
                self.assertEqual(st_run, 409)
                self.assertEqual(body_run["code"], "readback_card_still_running")

                # Fail attempt 1
                store.finish_dispatch(disp1, passed=False, exit_code=1, reason_code="headless_cli_failed", summary="fail #1", commit_sha="", stats={})

                # (b) Bare readback without attempt or dispatchId MUST fail 400 readback_identity_required!
                st_bare, body_bare = _http_json(
                    base_url, f"/api/tasks/{ref}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-op", "evidence": {"readbackVerified": True, "readbackState": "confirmed_not_applied", "readbackSummary": "bare"}},
                )
                self.assertEqual(st_bare, 400)
                self.assertEqual(body_bare["code"], "readback_identity_required")

                # (c) Valid attempt=1 readback via /artifact-accept returns HTTP 200 with readbackRecorded=True, accepted=False!
                st_rb1, body_rb1 = _http_json(
                    base_url, f"/api/tasks/{ref}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-op", "evidence": {"cardId": "op1", "attempt": 1, "dispatchId": disp1, "readbackVerified": True, "readbackState": "confirmed_not_applied", "readbackSummary": "checked #1"}},
                )
                self.assertEqual(st_rb1, 200)
                self.assertTrue(body_rb1.get("readbackRecorded"))
                self.assertFalse(body_rb1.get("accepted"))
                self.assertEqual(store.get_run_detail(ref)["status"], "failed")

                # Manual retry succeeds -> attempt 2 executes and fails
                store.retry_card(ref, card_id="op1")
                j2 = store.claim_next_dispatch(available_roles=["opencode"])
                assert j2 is not None
                disp2 = j2["dispatchId"]
                store.finish_dispatch(disp2, passed=False, exit_code=1, reason_code="headless_cli_failed", summary="fail #2", commit_sha="", stats={})

                # (d) Replaying exact same attempt=1 or disp1 payload MUST fail 409 and MUST NOT unlock attempt 3!
                st_rep1, body_rep1 = _http_json(
                    base_url, f"/api/tasks/{ref}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-op", "evidence": {"cardId": "op1", "attempt": 1, "readbackVerified": True, "readbackState": "confirmed_not_applied", "readbackSummary": "checked #1"}},
                )
                self.assertEqual(st_rep1, 409)
                self.assertEqual(body_rep1["code"], "readback_attempt_mismatch")

                st_rep_d, body_rep_d = _http_json(
                    base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers,
                    body={"projectId": "proj-op", "cardId": "op1", "dispatchId": disp1, "readbackVerified": True, "readbackState": "confirmed_not_applied", "readbackSummary": "stale disp"},
                )
                self.assertEqual(st_rep_d, 409)
                self.assertEqual(body_rep_d["code"], "readback_dispatch_mismatch")

                with self.assertRaises(StoreError) as cm_no3:
                    store.retry_card(ref, card_id="op1")
                self.assertEqual(cm_no3.exception.code, "readback_required_before_retry")

                # (e) Unknown readback via /readback returns HTTP 200 (recorded) but does NOT unlock retry!
                st_unk, body_unk = _http_json(
                    base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers,
                    body={"projectId": "proj-op", "cardId": "op1", "attempt": 2, "dispatchId": disp2, "readbackVerified": True, "readbackState": "unknown", "readbackSummary": "uncertain"},
                )
                self.assertEqual(st_unk, 200)
                self.assertFalse(body_unk.get("accepted"))
                with self.assertRaises(StoreError):
                    store.retry_card(ref, card_id="op1")

                # (f) Fresh attempt=2 confirmed_not_applied with expectedReadbackRev=1 (after unknown rev 0->1) unlocks attempt 3!
                st_rb2, _ = _http_json(
                    base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers,
                    body={"projectId": "proj-op", "cardId": "op1", "attempt": 2, "dispatchId": disp2, "expectedReadbackRev": 1, "readbackVerified": True, "readbackState": "confirmed_not_applied", "readbackSummary": "checked #2"},
                )
                self.assertEqual(st_rb2, 200)
                store.retry_card(ref, card_id="op1")
                j3 = store.claim_next_dispatch(available_roles=["opencode"])
                assert j3 is not None
                disp3 = j3["dispatchId"]
                store.finish_dispatch(disp3, passed=True, exit_code=0, reason_code="completed", summary="applied #3", commit_sha="", stats={})

                # Missing outcome rejected 409
                st_no_out, _ = _http_json(
                    base_url, f"/api/tasks/{ref}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-op", "evidence": {"cardId": "op1", "attempt": 3, "dispatchId": disp3, "readbackVerified": True, "readbackState": "confirmed", "readbackSummary": "missing outcome"}},
                )
                self.assertEqual(st_no_out, 409)

                # Canonical confirmed + outcome=applied WITH explicit current identity -> HTTP 200 accepted!
                st_ok, body_ok = _http_json(
                    base_url, f"/api/tasks/{ref}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-op", "evidence": {"cardId": "op1", "attempt": 3, "dispatchId": disp3, "readbackVerified": True, "readbackState": "confirmed", "outcome": "applied", "readbackSummary": "verified live"}},
                )
                self.assertEqual(st_ok, 200, f"confirmed acceptance failed: {body_ok}")
                self.assertTrue(body_ok.get("ok"))
                self.assertEqual(store.get_run_detail(ref)["status"], "accepted")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_r3_p1_3_invalid_decision_targets_and_options_rejected_everywhere(self) -> None:
        """P1-3: Reject nonexistent cardIds, empty/null/string options, non-bool blocking in create_run & CLI dryRun; confirm rejects empty options."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r3_p13_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="DecVal", workspace_path=str(ws), project_id="proj-dv")

            # (a) Nonexistent cardIds=["c11"] on 1-card ["c1"] run rejected in create_run
            with self.assertRaises(StoreError) as cm_bad_card:
                store.create_run(
                    project_id="proj-dv", title="Bad Card Target", scope="s", lead_role="codex", base_commit="",
                    artifact_type="consult",
                    cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                    spec={"decisions": [{"decisionId": "d1", "title": "D1", "blocking": True, "cardIds": ["c11"], "options": [{"id": "a", "label": "A"}]}]},
                )
            self.assertEqual(cm_bad_card.exception.code, "invalid_decision_target_card")

            # (b) Empty / null / string options rejected
            for bad_opts in ([], None, "not-a-list", [""]):
                with self.assertRaises(StoreError) as cm_opt:
                    store.create_run(
                        project_id="proj-dv", title="Bad Opts", scope="s", lead_role="codex", base_commit="",
                        artifact_type="consult",
                        cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                        spec={"decisions": [{"decisionId": "d1", "title": "D1", "options": bad_opts}]},
                    )
                self.assertEqual(cm_opt.exception.code, "invalid_decision_options")

            # (c) Non-bool blocking rejected
            with self.assertRaises(StoreError) as cm_blk:
                store.create_run(
                    project_id="proj-dv", title="Bad Blocking", scope="s", lead_role="codex", base_commit="",
                    artifact_type="consult",
                    cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                    spec={"decisions": [{"decisionId": "d1", "title": "D1", "blocking": "false", "options": [{"id": "a", "label": "A"}]}]},
                )
            self.assertEqual(cm_blk.exception.code, "invalid_decisions")

            # (d) CLI /api/cli/dispatch dryRun also rejects invalid cardIds & options
            runtime = LocalWorktreeRuntime()
            sched = DispatchScheduler(store=store, runtime=runtime, data_root=root, clis={
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            })
            cli_tok = "b" * 64
            app = TeamUpApp(store=store, runtime=runtime, scheduler=sched, quota_bridge=QuotaAndModelBridge(), static_dir=VENDOR, port=0, cli_token=cli_tok, enable_local_lead_cli=False)
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            app.port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            try:
                st_dry, res_dry = _http_json(
                    f"http://127.0.0.1:{app.port}", "/api/cli/dispatch", method="POST",
                    headers={"X-TeamUp-CLI-Token": cli_tok},
                    body={
                        "projectId": "proj-dv", "dryRun": True,
                        "spec": {
                            "title": "CLI Bad Dec", "artifactType": "consult",
                            "cards": [{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                            "decisions": [{"decisionId": "d1", "title": "D1", "cardIds": ["c11"], "options": [{"id": "a", "label": "A"}]}],
                        },
                    },
                )
                self.assertEqual(st_dry, 400)
                self.assertEqual(res_dry["code"], "invalid_decision_target_card")
            finally:
                httpd.shutdown()
                httpd.server_close()

            # (e) Legacy DB row with options=[] MUST fail closed on confirm_task_decision (cannot invent option)
            valid_run = store.create_run(
                project_id="proj-dv", title="Legacy Empty Opts", scope="s", lead_role="codex", base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                spec={"decisions": [{"decisionId": "d-leg", "title": "Legacy", "options": [{"id": "a", "label": "A"}]}]},
            )
            with store._tx() as (conn, _):
                row = conn.execute("SELECT spec_json FROM runs WHERE task_ref = ?", (valid_run["taskRef"],)).fetchone()
                sp = json.loads(row["spec_json"])
                sp["decisions"][0]["options"] = []
                conn.execute("UPDATE runs SET spec_json = ? WHERE task_ref = ?", (json.dumps(sp), valid_run["taskRef"]))
            with self.assertRaises(StoreError) as cm_leg:
                store.confirm_task_decision(valid_run["taskRef"], decision_id="d-leg", selected_option="invented", expected_issue_version=1)
            self.assertEqual(cm_leg.exception.code, "invalid_decision_options")

    def test_r3_p1_4_and_p2_2_mandatory_inputs_intact_win32_receipt_honesty_and_oversized_mention_no_starve(self) -> None:
        """P1-4 & P2-2: 13 confirmed decisions + 2020-char artifactSpec delivered in full; Win32 trim never drops mandatory blocks or marks trimmed mentions delivered; 3100-char mention #1 does not starve short mention #2."""
        from teamupd.workers import (
            PromptBudgetExceededError,
            _fit_win32_cmdline_full,
            build_worker_prompt,
            filter_transmitted_mention_ids,
            pack_targeted_mentions,
        )

        # (a) P2-2: 3100-char mention #1 + short mention #2 -> #2 IS packed & NOT starved!
        packed_lines, packed_ids = pack_targeted_mentions([
            {"id": 101, "body": "X" * 3100, "createdAt": "2026-12-13T10:00:00Z"},
            {"id": 102, "body": "@opencode SHORT_TOKEN_2", "createdAt": "2026-12-13T10:00:01Z"},
        ])
        self.assertEqual(packed_ids, [102])
        self.assertIn("SHORT_TOKEN_2", "\n".join(packed_lines))

        # (b) P1-4: 13 confirmed decisions + 2020-char artifactSpec -> ALL 13 and full 2020-char tail present in prompt!
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r3_p14_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="PromptFull", workspace_path=str(ws), project_id="proj-pf")
            decs_13 = [
                {"decisionId": f"d{i:02d}", "title": f"Decision {i:02d}", "blocking": True, "options": [{"id": f"opt{i:02d}", "label": f"Choice {i:02d}"}]}
                for i in range(1, 14)
            ]
            long_spec_tail = "SPEC_TAIL_END_MARKER_2020"
            long_spec_val = ("S" * 2020) + long_spec_tail
            d_full = store.create_run(
                project_id="proj-pf",
                title="13 Decisions Full Prompt",
                scope="Check zero truncation",
                lead_role="codex",
                base_commit="",
                artifact_type="research",
                artifact_spec={"notes": long_spec_val},
                cards=[{"cardId": "c1", "title": "C1", "summary": "Run", "paths": [], "eligibleRoles": ["opencode"]}],
                spec={"decisions": decs_13},
                approval_mode="auto",
            )
            ver = 1
            for i in range(1, 14):
                res_c = store.confirm_task_decision(
                    d_full["taskRef"], decision_id=f"d{i:02d}", selected_option=f"opt{i:02d}", expected_issue_version=ver,
                )
                ver = int(res_c.get("issueVersion") or (ver + 1))

            # Also add 3100-char mention #1 + short mention #2 to verify end-to-end scheduler delivery
            m_huge = store.add_message(project_id="proj-pf", task_ref=d_full["taskRef"], sender_role="user", body="@opencode " + ("Z" * 3100), recipient_role="opencode", delivery_state="queued")
            m_short = store.add_message(project_id="proj-pf", task_ref=d_full["taskRef"], sender_role="user", body="@opencode KEEP_ME_ALIVE", recipient_role="opencode", delivery_state="queued")

            captured: list[str] = []
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()

            def _capture_runner(cli, **kwargs):
                p = str(kwargs.get("prompt") or "")
                captured.append(p)
                return WorkerRunOutcome(completed=True, exit_code=0, reason_code="completed", summary="ok", transmitted_prompt=p)

            sched = DispatchScheduler(store=store, runtime=LocalWorktreeRuntime(), data_root=root, quota_bridge=fast_qb, worker_runner=_capture_runner, clis=clis)
            sched.start()
            try:
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    rn = store.get_run_detail(d_full["taskRef"])
                    if rn and rn["status"] == "ready_to_accept":
                        break
                    time.sleep(0.05)
            finally:
                sched.stop()

            self.assertEqual(len(captured), 1)
            for i in range(1, 14):
                self.assertIn(f"opt{i:02d}", captured[0], f"Decision d{i:02d} missing from worker prompt!")
            self.assertIn(long_spec_tail, captured[0], "2020-char artifactSpec tail was truncated!")
            self.assertIn("KEEP_ME_ALIVE", captured[0], "P2-2: short mention starved by 3100-char mention!")
            msgs_by_id = {m["id"]: m for m in store.list_messages(d_full["taskRef"])}
            self.assertEqual(msgs_by_id[m_short["id"]]["deliveryState"], "delivered")
            self.assertEqual(msgs_by_id[m_huge["id"]]["deliveryState"], "undelivered")

            # (c) Win32 16,000-quote summary + mandatory decision + artifactSpec + @opencode TOKEN_WIN32:
            # mandatory blocks MUST survive intact; if TOKEN_WIN32 is dropped by Win32 trim, filter_transmitted_mention_ids MUST exclude it!
            prompt_win = (
                build_worker_prompt(
                    task_ref="TASK-W32",
                    card_id="c1",
                    card_title="Win32 Test",
                    card_summary=('"' * 16000),
                    workspace=ws,
                    exclusive_paths=["src/a.py"],
                    verify_commands=[],
                    targeted_mentions=["[#777] @opencode TOKEN_WIN32"],
                    confirmed_decisions=[{"decisionId": "d1", "title": "MustKeep", "selectedOption": "OPT_MUST_SURVIVE", "issueVersion": 1}],
                )
                + "\n\n[产物验收规格]\n"
                + json.dumps({"marker": "SPEC_MUST_SURVIVE"}, ensure_ascii=False)
            )
            _, transmitted, tx_bytes = _fit_win32_cmdline_full(
                clis["opencode"], workspace=ws, prompt=prompt_win, model=None, effort=None, resume_session_id="",
            )
            self.assertEqual(tx_bytes, len(transmitted.encode("utf-8")))
            self.assertIn("OPT_MUST_SURVIVE", transmitted, "Mandatory decision MUST survive Win32 trimming!")
            self.assertIn("SPEC_MUST_SURVIVE", transmitted, "Mandatory artifactSpec MUST survive Win32 trimming!")
            surviving = filter_transmitted_mention_ids(transmitted, [(777, "[#777] @opencode TOKEN_WIN32")])
            if "TOKEN_WIN32" in transmitted:
                self.assertEqual(surviving, [777])
            else:
                self.assertEqual(surviving, [], "Trimmed mention MUST NOT be confirmed as delivered!")

            # (d) Mandatory block itself exceeding Win32 30k budget fails closed with PromptBudgetExceededError!
            huge_mandatory_prompt = (
                "任务: TASK-OVF\n\n[产物验收规格]\n"
                + json.dumps({"blob": '"' * 18000}, ensure_ascii=False)
            )
            with self.assertRaises(PromptBudgetExceededError):
                _fit_win32_cmdline_full(
                    clis["opencode"], workspace=ws, prompt=huge_mandatory_prompt, model=None, effort=None, resume_session_id="",
                )

    def test_r3_p1_5_cancel_and_post_messages_race_atomic_undelivered(self) -> None:
        """P1-5: Cancelling a run right before store.add_message(..., delivery_state='queued') commits atomically downgrades to undelivered and emits mention_undelivered."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r3_p15_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="Race", workspace_path=str(ws), project_id="proj-rc")
            d = store.create_run(
                project_id="proj-rc", title="Cancel Mention Race", scope="s", lead_role="codex", base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                approval_mode="auto",
            )
            ref = d["taskRef"]
            # Simulate cancel committing right after POST /messages pre-check decided delivery_state="queued"
            store.cancel_run(ref)
            msg = store.add_message(
                project_id="proj-rc",
                task_ref=ref,
                sender_role="user",
                body="@opencode late mention during cancel",
                recipient_role="opencode",
                delivery_state="queued",
            )
            self.assertEqual(msg["deliveryState"], "undelivered")
            self.assertEqual(msg["deliveryReason"], "task_cancelled")
            persisted = next(m for m in store.list_messages(ref) if m["id"] == msg["id"])
            self.assertEqual(persisted["deliveryState"], "undelivered")
            evs, _ = store.list_events(since=0, limit=100, project_id="proj-rc")
            undeliv = [e for e in evs if e["taskId"] == ref and e["kind"] == "mention_undelivered" and e["meta"].get("messageId") == msg["id"]]
            self.assertEqual(len(undeliv), 1, "mention_undelivered event MUST be emitted atomically")

    def test_r3_p1_6_cumulative_dedupe_before_delta_independent_baselines_and_dual_details_conflict(self) -> None:
        """P1-6: Dedupe (call_id, turn) before cumulative deltas; missing cache_read in b never inflates cost to $0.50; dual input_tokens_details vs prompt_tokens_details conflict -> unknown."""
        # (a) a, b, b_dup, c -> 99/300 = 33%, coverage 3/3, $0.30!
        evs_dup = [
            {"type": "turn.completed", "call_id": "a", "turn": 1, "is_cumulative": True, "usage": {"input_tokens": 100, "cached_input_tokens": 90, "cost_usd": 0.10}},
            {"type": "turn.completed", "call_id": "b", "turn": 2, "is_cumulative": True, "usage": {"input_tokens": 200, "cached_input_tokens": 95, "cost_usd": 0.20}},
            {"type": "turn.completed", "call_id": "b", "turn": 2, "is_cumulative": True, "usage": {"input_tokens": 200, "cached_input_tokens": 95, "cost_usd": 0.20}},
            {"type": "turn.completed", "call_id": "c", "turn": 3, "is_cumulative": True, "usage": {"input_tokens": 300, "cached_input_tokens": 99, "cost_usd": 0.30}},
        ]
        recs_dup = extract_usage_from_jsonl_events(evs_dup, role="codex", model="gpt-5")
        self.assertEqual(len(recs_dup), 3)
        self.assertEqual(sum(r.input_tokens for r in recs_dup), 300)
        self.assertEqual(sum(r.cache_read_tokens for r in recs_dup), 99)
        self.assertAlmostEqual(sum(r.cost_amount for r in recs_dup), 0.30, places=6)
        self.assertTrue(all(r.precision == "exact" for r in recs_dup))

        # (b) a, b (missing cached_input_tokens), c -> cost MUST be $0.30 (NOT $0.50!), b & c cache_read unknown!
        evs_gap = [
            {"type": "turn.completed", "call_id": "a", "turn": 1, "is_cumulative": True, "usage": {"input_tokens": 100, "cached_input_tokens": 90, "cost_usd": 0.10}},
            {"type": "turn.completed", "call_id": "b", "turn": 2, "is_cumulative": True, "usage": {"input_tokens": 200, "cost_usd": 0.20}},
            {"type": "turn.completed", "call_id": "c", "turn": 3, "is_cumulative": True, "usage": {"input_tokens": 300, "cached_input_tokens": 99, "cost_usd": 0.30}},
        ]
        recs_gap = extract_usage_from_jsonl_events(evs_gap, role="codex", model="gpt-5")
        self.assertEqual(len(recs_gap), 3)
        self.assertAlmostEqual(sum(r.cost_amount for r in recs_gap), 0.30, places=6)
        self.assertEqual(recs_gap[0].precision, "exact")
        self.assertEqual(recs_gap[1].precision, "unknown")
        self.assertEqual(recs_gap[1].unknown_reason, "cache_read_not_reported")
        self.assertEqual(recs_gap[2].precision, "unknown")
        self.assertEqual(recs_gap[2].unknown_reason, "cumulative_cache_read_gap")

        # (c) Dual details: input_tokens_details.cached_tokens=80 AND prompt_tokens_details.cached_tokens=20 -> unknown!
        evs_dual = [
            {
                "type": "response.completed",
                "response": {
                    "id": "resp-dual",
                    "usage": {
                        "input_tokens": 100,
                        "input_tokens_details": {"cached_tokens": 80},
                        "prompt_tokens_details": {"cached_tokens": 20},
                    },
                },
            }
        ]
        recs_dual = extract_usage_from_jsonl_events(evs_dual, role="codex", model="gpt-5")
        self.assertEqual(len(recs_dual), 1)
        self.assertEqual(recs_dual[0].precision, "unknown")
        self.assertEqual(recs_dual[0].unknown_reason, "contradictory_cached_token_fields")

    def test_r3_p1_7_same_dispatch_rework_dedupe_and_unreported_dispatch_blocks_unit_cost(self) -> None:
        """P1-7: Same dispatch_id/attempt implement per-call + rework session_summary both counted; unreported dispatch with session_id blocks costComplete & costPerQualifiedDelivery."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r3_p17_") as td:
            db = Path(td) / "teamup.sqlite3"
            store = TeamUpStore(db)
            store.create_project(name="Cost", workspace_path=td, project_id="proj-c")

            # (a) Same dispatch_id, same attempt: implement per-call ($0.10, 1024B) + rework standalone session_summary ($0.90, 1024B)
            r1 = store.create_run(
                project_id="proj-c", title="Same Dispatch Rework", scope="s", lead_role="codex", base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["codex"]}],
            )
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'accepted' WHERE task_ref = ?", (r1["taskRef"],))
            store.record_usage_call(
                project_id="proj-c", task_ref=r1["taskRef"], dispatch_id="disp-same", attempt=1, turn=1, call_id="c-imp",
                role="codex", model="gpt-5", purpose="implement",
                input_tokens=100, cache_read_tokens=80, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.10, cost_currency="USD", forward_bytes=1024,
            )
            store.record_usage_call(
                project_id="proj-c", task_ref=r1["taskRef"], dispatch_id="disp-same", attempt=1, turn=1, call_id="sum-rw",
                role="codex", model="gpt-5", purpose="rework",
                input_tokens=400, cache_read_tokens=300, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.90, cost_currency="USD", forward_bytes=1024,
            )
            led1 = build_usage_ledger(db, task_ref=r1["taskRef"])
            self.assertEqual(led1["collaborationCost"]["totalForwardBytes"], 2048)
            self.assertEqual(led1["collaborationCost"]["costByCurrency"], {"USD": 1.0})
            self.assertFalse(led1["collaborationCost"]["costComplete"])
            self.assertIsNone(led1["collaborationCost"]["costPerQualifiedDelivery"])

            # (b) Whole unreported dispatch (has session_id, interrupted, 0 usage rows) + second dispatch ($0.10) on accepted run
            r2 = store.create_run(
                project_id="proj-c", title="Unreported Dispatch", scope="s", lead_role="codex", base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 2}],
            )
            j_miss = store.claim_next_dispatch(available_roles=["opencode"])
            assert j_miss is not None
            store.finish_dispatch(
                j_miss["dispatchId"], passed=False, exit_code=1, reason_code="headless_runner_interrupted",
                summary="interrupted", commit_sha="", session_id="sess-interrupted-1", stats={},
            )
            j_ok = store.claim_next_dispatch(available_roles=["opencode"])
            assert j_ok is not None
            store.finish_dispatch(
                j_ok["dispatchId"], passed=True, exit_code=0, reason_code="completed",
                summary="passed", commit_sha="", session_id="sess-ok-2", stats={},
            )
            store.record_usage_call(
                project_id="proj-c", task_ref=r2["taskRef"], dispatch_id=j_ok["dispatchId"], attempt=2, turn=1, call_id="c-ok",
                role="opencode", model="ds", purpose="implement",
                input_tokens=200, cache_read_tokens=160, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.10, cost_currency="USD", forward_bytes=512,
            )
            store.record_artifact_acceptance(r2["taskRef"], project_id="proj-c", evidence={"conclusion": "accepted"})

            led2 = build_usage_ledger(db, task_ref=r2["taskRef"])
            self.assertEqual(led2["modelCache"]["unreportedDispatches"], 1)
            self.assertIn("漏报派发 1 笔", led2["modelCache"]["displayText"])
            self.assertFalse(led2["collaborationCost"]["costComplete"])
            self.assertIsNone(led2["collaborationCost"]["costPerQualifiedDelivery"])
            self.assertEqual(led2["collaborationCost"]["costPerQualifiedDeliveryReason"], "unreported_dispatch_usage")

            summary = build_telemetry_summary(db, window_hours=24)
            cl = summary["cacheLedger"]
            self.assertGreaterEqual(cl["modelCache"]["unreportedDispatches"], 1)
            self.assertFalse(cl["collaborationCost"]["costComplete"])
            self.assertIsNone(cl["collaborationCost"]["costPerQualifiedDelivery"])

    def test_r3_p1_1_p1_2_p2_1_p2_3_p2_4_frontend_vm_regressions(self) -> None:
        """Node VM regression for P1-1 (controlled_op confirmed/readback), P1-2 (cold-open non-default projectId), P2-1 (file object deliverable path), P2-3 (spectator SSE 400-char auto-hydrate), P2-4 (null cacheRead -> 读 未知 & 20/21 count)."""
        script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const jsPath = process.argv[1];
const src = fs.readFileSync(jsPath, "utf8");
const SIBLING_MODS = [
  "workbench-catalog.js",
  "workbench-sse.js",
  "workbench-blueprint.js",
  "workbench-gantt.js",
  "workbench-diff.js",
  "workbench-chat-views.js",
  "workbench-ops-quota.js",
];
function runWorkbenchWithModules(targetCtx) {
  const dir = path.dirname(jsPath);
  for (const mod of SIBLING_MODS) {
    vm.runInContext(fs.readFileSync(path.join(dir, mod), "utf8"), targetCtx, { filename: mod });
  }
  vm.runInContext(src, targetCtx, { filename: "workbench.js" });
}
const elements = new Map();
function makeEl(id = "", tag = "div") {
  const listeners = new Map();
  const children = [];
  const classSet = new Set();
  const attrs = new Map();
  let _id = id;
  let _selectedIndex = 0;
  const el = {
    get id() { return _id; },
    set id(v) { _id = String(v || ""); if (_id) elements.set(_id, this); },
    tagName: tag.toUpperCase(), hidden: false, disabled: false, value: "", checked: false,
    textContent: "", scrollTop: 0, scrollHeight: 400, clientHeight: 200, open: false,
    dataset: {}, style: { setProperty() {}, removeProperty() {} },
    options: [],
    get selectedIndex() {
      const idx = this.options.findIndex((o) => o.value === this.value);
      return idx >= 0 ? idx : _selectedIndex;
    },
    set selectedIndex(i) {
      _selectedIndex = i;
      if (this.options[i]) this.value = this.options[i].value;
    },
    classList: {
      add(...xs) { xs.forEach((x) => classSet.add(x)); },
      remove(...xs) { xs.forEach((x) => classSet.delete(x)); },
      toggle(x, f) { if (f === undefined ? !classSet.has(x) : f) classSet.add(x); else classSet.delete(x); },
      contains(x) { return classSet.has(x); },
    },
    set className(v) { classSet.clear(); String(v || "").split(/\s+/).filter(Boolean).forEach((x) => classSet.add(x)); },
    get className() { return [...classSet].join(" "); },
    get children() { return children; },
    append(...nodes) {
      for (const n of nodes) if (n) {
        children.push(n);
        if (this.tagName === "SELECT" && n.tagName === "OPTION") {
          this.options.push(n);
          if (this.options.length === 1 && !this.value) this.value = n.value;
        }
      }
    },
    replaceChildren(...nodes) { children.length = 0; this.options.length = 0; this.append(...nodes); },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) ?? null; },
    removeAttribute(k) { attrs.delete(k); },
    addEventListener(t, fn) { if (!listeners.has(t)) listeners.set(t, []); listeners.get(t).push(fn); },
    dispatch(t, ev = {}) { for (const fn of (listeners.get(t) || [])) fn({ preventDefault() {}, stopPropagation() {}, target: this, currentTarget: this, ...ev }); },
    focus() {}, blur() {}, remove() {}, contains() { return false; }, closest() { return null; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => {
        if (!n || !Array.isArray(n.children)) return;
        for (const c of n.children) {
          if (
            (sel.startsWith(".") && c.classList?.contains(sel.slice(1)))
            || (sel.startsWith("#") && c.id === sel.slice(1))
            || (sel.toUpperCase() === c.tagName)
          ) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    },
  };
  if (id) elements.set(id, el);
  return el;
}
function getEl(id) {
  if (!elements.has(id)) {
    const tag = id.includes("select") || id.includes("artifact-type") ? "select" : (id.includes("message") ? "textarea" : "div");
    makeEl(id, tag);
  }
  return elements.get(id);
}

const bodyEl = makeEl("", "body");
const historyEl = getEl("draft-history");
const analyticsContent = getEl("analytics-content");
const navAnalyticsBtn = getEl("nav-analytics-btn");
const approvalAlertBtn = getEl("approval-alert-btn");
const approvalModal = getEl("approval-modal");
const approvalModalConfirm = getEl("approval-modal-confirm");
const approvalModalArtifactForm = getEl("approval-modal-artifact-form");

const longMsg404 = "@opencode " + "B".repeat(383) + "STOP_SPEC30";
assert.strictEqual(longMsg404.length, 404);
const fetchLog = [];
let esHandlers = new Map();
let releaseProjects = null;
const projectsHold = new Promise((r) => { releaseProjects = r; });

const calls21 = [
  { role: "opencode", purpose: "implement", status: "unknown", inputTokens: 100, cacheReadTokens: null, unknownReason: "cache_read_not_reported", forwardBytes: 256 },
];
for (let i = 1; i < 21; i += 1) {
  calls21.push({ role: "codex", purpose: "implement", status: "known", inputTokens: 200, cacheReadTokens: 100, forwardBytes: 128 });
}

const win = {
  SANYUAN_SAMPLE: {
    ok: true, online: true, scenarioId: "live", projectId: "proj-nondefault-99",
    task: {
      id: "TASK-COLD99", projectId: "proj-nondefault-99", title: "Cold Open File+Research", status: "ready_to_accept",
      collectReady: true, artifactType: "file", issueVersion: 1,
      artifactSpec: { deliverables: [{ path: "out/report.json", expectedSha256: "deadbeef" }] },
      stage: { code: "collect_ready", label: "待验收" },
      dispatchPool: {
        mode: "dynamic_pool", terminal: true,
        counts: { total: 1, green: 1, red: 0, running: 0, queued: 0 },
        cards: [{ cardId: "c-f1", title: "交付卡", status: "passed", attempt: 1, latestDispatchId: "DSP-F1", assignedRole: "opencode", delivery: { deliverySummary: "out/report.json 已生成" } }],
      },
    },
    agents: [{ id: "opencode", role: "opencode", cardId: "c-f1", status: "passed", activity: { state: "returned" } }],
  },
  matchMedia: () => ({ matches: true, addEventListener() {} }),
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  navigator: { clipboard: { writeText: async () => {} } },
  location: { search: "", href: "http://127.0.0.1:8766/" },
  innerWidth: 1440,
  addEventListener() {},
  dispatchEvent() {},
  setTimeout: () => 1,
  clearTimeout() {},
  requestAnimationFrame: (fn) => { fn(); return 1; },
  EventSource: class FakeES {
    constructor() { esHandlers = new Map(); }
    addEventListener(k, fn) { esHandlers.set(k, fn); }
    close() {}
  },
  fetch: async (url, opts = {}) => {
    const u = String(url);
    fetchLog.push({ url: u, method: opts.method || "GET", body: opts.body || "" });
    const mk = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data, text: async () => JSON.stringify(data) });
    if (u.startsWith("/api/projects")) {
      await projectsHold;
      return mk({
        ok: true,
        projects: [{ project_id: "proj-nondefault-99", name: "NonDefault 99", workspace_path: "D:\\ws99" }],
        taskStates: { "TASK-COLD99": { task_id: "TASK-COLD99", project_id: "proj-nondefault-99", title: "Cold Open File+Research", start_state: "committed" } },
      });
    }
    if (u.startsWith("/api/tasks/TASK-COLD99/messages")) {
      return mk({
        ok: true,
        messages: [
          { id: 30, messageId: 30, msg_kind: "user_followup", sender_role: "user", body: longMsg404, recipientRole: "opencode", deliveryState: "queued" },
        ],
        cursor: 30,
      });
    }
    if (u.startsWith("/api/tasks/TASK-COLD99/conclusions")) {
      return mk({ ok: true, issueVersion: 1, artifactType: "file", conclusions: [], decisions: [], brief: { changed: [], pendingDecisions: [], blocked: [], nextSteps: [] } });
    }
    if (u.startsWith("/api/tasks/TASK-COLD99/artifact-accept")) {
      const b = JSON.parse(opts.body);
      if (b.projectId !== "proj-nondefault-99") return mk({ ok: false, code: "project_mismatch" }, 403);
      return mk({ ok: true, verdict: { passed: true, code: "accepted" }, run: { status: "accepted" } });
    }
    if (u.startsWith("/api/tasks/TASK-COLD99/readback")) {
      return mk({ ok: true, readbackRecorded: true, accepted: false });
    }
    if (u.startsWith("/api/telemetry/summary")) {
      return mk({
        ok: true,
        summary: {
          kpis: { verifyPassRate: 1, verifyTotalCount: 1, verifyFailedCount: 0 },
          funnel: [], breakpoints: [], hostReliability: [],
          cacheLedger: {
            scopeNote: "统计范围：仅包含 Worker 执行派发",
            modelCache: { cacheHitRate: 0.5, knownCacheReadTokens: 2000, knownInputTokens: 4000, coveredCalls: 20, unknownCalls: 1, totalCalls: 21, unreportedDispatches: 1, displayText: "可观测输入命中 50% · 覆盖 20/21 · 漏报派发 1 笔" },
            collaborationCost: { totalForwardBytes: 2816, costByCurrency: {}, costCoveredCalls: 0, costMissingCalls: 21, unreportedDispatches: 1, costComplete: false, byPurpose: [], byRole: [] },
            calls: calls21,
          },
        },
      });
    }
    if (u.startsWith("/api/ops/status")) return mk({ ok: true, statusCard: { hosts: {}, capabilities: { approvalFocus: { wired: false } } } });
    if (u.startsWith("/api/hosts/catalog")) return mk({ ok: true, hosts: [{ id: "codex", label: "Codex", enabled: true }, { id: "opencode", label: "OpenCode", enabled: true }], roles: ["codex", "opencode"] });
    return mk({ ok: true });
  },
};

const doc = {
  body: bodyEl, head: makeEl("", "head"), documentElement: makeEl("", "html"),
  getElementById(id) { return getEl(id); },
  querySelector(sel) {
    if (sel === ".workbench-v3") return bodyEl;
    if (sel === ".v4-shell") return getEl("teamup-workbench");
    if (sel === ".todos-split") return getEl("todos-split");
    return null;
  },
  querySelectorAll() { return []; },
  createElement(tag) { return makeEl("", tag); },
  createElementNS(_ns, tag) { return makeEl("", tag); },
  createTextNode(t) { return { textContent: t }; },
  addEventListener() {},
};

const ctx = vm.createContext({
  window: win, document: doc, localStorage: win.localStorage, navigator: win.navigator, location: win.location,
  fetch: win.fetch, setTimeout: win.setTimeout, clearTimeout: win.clearTimeout, requestAnimationFrame: win.requestAnimationFrame,
  Event: class Event { constructor(t) { this.type = t; } },
  AbortSignal: globalThis.AbortSignal, AbortController: globalThis.AbortController, URLSearchParams, TextEncoder,
  console, Map, Set, Date, Math, JSON, Array, Object, Number, String, Boolean, RegExp, Promise, Error,
  encodeURIComponent, decodeURIComponent,
});

(async () => {
  runWorkbenchWithModules(ctx);
  const settle = async () => { for (let i = 0; i < 8; i += 1) await new Promise((r) => setImmediate(r)); };
  await settle();

  // P1-2 + P2-1: BEFORE /api/projects even resolves, open modal on cold-boot non-default project file task!
  approvalAlertBtn.dispatch("click");
  await settle();
  const delivEl = elements.get("artifact-accept-deliverables");
  assert.ok(delivEl, "File deliverables textarea rendered");
  assert.strictEqual(delivEl.value, "out/report.json", "P2-1: Object deliverable MUST prefill path, NEVER [object Object]");
  assert.ok(!delivEl.value.includes("[object Object]"));
  approvalModalConfirm.dispatch("click");
  await settle();
  const accReq = fetchLog.find((x) => x.url.includes("/api/tasks/TASK-COLD99/artifact-accept"));
  assert.ok(accReq, "Artifact accept request fired");
  const accBody = JSON.parse(accReq.body);
  assert.strictEqual(accBody.projectId, "proj-nondefault-99", "P1-2: Cold-open acceptance MUST send authoritative projectId, NEVER proj-default!");

  // Release /api/projects so SSE connects
  releaseProjects();
  await settle();

  // P2-3: Spectator tab receives ONLY ONE 400-char truncated SSE preview with ZERO other events -> auto-fetches GET /messages & renders STOP_SPEC30!
  const ufHandler = esHandlers.get("user_followup");
  assert.ok(ufHandler, "SSE user_followup listener registered");
  const beforeMsgGets = fetchLog.filter((x) => x.url.includes("/api/tasks/TASK-COLD99/messages")).length;
  ufHandler({
    data: JSON.stringify({
      id: "ev-spec-30", seq: 30, kind: "user_followup", taskId: "TASK-COLD99", projectId: "proj-nondefault-99",
      text: longMsg404.slice(0, 400),
      meta: { messageId: 30, recipientRole: "opencode", deliveryState: "queued", truncated: true, fullLength: 404 },
    }),
  });
  await settle();
  const afterMsgGets = fetchLog.filter((x) => x.url.includes("/api/tasks/TASK-COLD99/messages")).length;
  assert.ok(afterMsgGets > beforeMsgGets, "P2-3: Truncated SSE preview MUST automatically trigger GET /messages!");
  assert.ok(JSON.stringify(historyEl).includes("STOP_SPEC30"), "P2-3: Spectator tab recovered full 404-char body ending in STOP_SPEC30!");

  // P2-4: Analytics renders null cacheReadTokens as 读 未知 + unknownReason (NEVER 读 0) and 展示前 20 / 共 21 条!
  navAnalyticsBtn.dispatch("click");
  await settle();
  const anaStr = JSON.stringify(analyticsContent);
  assert.ok(anaStr.includes("读 未知 / 入 100（cache_read_not_reported）"), "P2-4: null cacheReadTokens MUST show 读 未知 + reason");
  assert.ok(!anaStr.includes("读 0 / 入 100"), "P2-4: MUST NEVER display 读 0 for null cacheReadTokens!");
  assert.ok(anaStr.includes("展示前 20 / 共 21 条"), "P2-4: MUST display 展示前 20 / 共 21 条 when > 20 calls");
  assert.ok(anaStr.includes("漏报派发"), "P1-7: Unreported dispatches surfaced in Analytics UI");

  console.log("U1_SLICE2_R3_VM_OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        res = subprocess.run(
            ["node", "-e", script, str(VENDOR / "workbench.js")],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(res.returncode, 0, f"Node VM Slice 2 R3 test failed:\nOUT:{res.stdout}\nERR:{res.stderr}")
        self.assertIn("U1_SLICE2_R3_VM_OK", res.stdout)


class TestU1Slice2CodexR4Regressions(unittest.TestCase):
    """Exact counterexample regressions for all 8 Codex R3 findings (1 P0 + 7 P1)."""

    def test_r4_p0_1_same_attempt_out_of_order_readback_replay_two_windows_and_idempotent_resend(self) -> None:
        """P0-1: Delayed replay of confirmed_not_applied cannot overwrite newer unknown/confirmed on same attempt; identical lost-response resend is idempotent; explicit fresh rev update still succeeds."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r4_p01_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="P01", workspace_path=str(ws), project_id="proj-p01")
            runtime = LocalWorktreeRuntime()
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }
            sched = DispatchScheduler(store=store, runtime=runtime, data_root=root, quota_bridge=fast_qb, clis=clis)
            app = TeamUpApp(store=store, runtime=runtime, scheduler=sched, quota_bridge=QuotaAndModelBridge(), static_dir=VENDOR, port=0, enable_local_lead_cli=False)
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            app.port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            base_url = f"http://127.0.0.1:{app.port}"
            headers = {"Origin": base_url, "Sec-Fetch-Site": "same-origin"}
            try:
                for second_state in ("unknown", "confirmed"):
                    d = store.create_run(
                        project_id="proj-p01", title=f"P01-{second_state}", scope="s", lead_role="codex", base_commit="",
                        artifact_type="controlled_op",
                        cards=[{"cardId": "x", "title": "X", "summary": "S", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 2}],
                    )
                    ref = d["taskRef"]
                    j1 = store.claim_next_dispatch(available_roles=["opencode"])
                    assert j1 is not None
                    did1 = j1["dispatchId"]
                    store.finish_dispatch(did1, passed=False, exit_code=1, reason_code="headless_cli_failed", summary="err", commit_sha="", stats={})

                    req1 = {
                        "projectId": "proj-p01", "cardId": "x", "attempt": 1, "dispatchId": did1,
                        "readbackVerified": True, "readbackState": "confirmed_not_applied", "readbackSummary": "obs #1",
                    }
                    # 1) Initial confirmed_not_applied (rev 0 -> 1)
                    st1, b1 = _http_json(base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers, body=req1)
                    self.assertEqual(st1, 200)
                    self.assertEqual(b1["readback"]["readbackRev"], 1)
                    self.assertFalse(b1["idempotentReplay"])

                    # 1b) Lost-response exact resend of req1 -> idempotent HTTP 200, rev stays 1
                    st1b, b1b = _http_json(base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers, body=req1)
                    self.assertEqual(st1b, 200)
                    self.assertTrue(b1b["idempotentReplay"])
                    self.assertEqual(b1b["readback"]["readbackRev"], 1)

                    # 2) Stale second window without refreshed rev (expectedReadbackRev=0) -> 409 stale!
                    st_stale_w2, b_stale_w2 = _http_json(
                        base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers,
                        body={**req1, "expectedReadbackRev": 0, "readbackState": second_state, "readbackSummary": "w2 stale"},
                    )
                    self.assertEqual(st_stale_w2, 409)
                    self.assertEqual(b_stale_w2["code"], "readback_stale_version")

                    # 3) Refreshed second window submits unknown / confirmed at expectedReadbackRev=1 (rev 1 -> 2)
                    req2 = {
                        "projectId": "proj-p01", "cardId": "x", "attempt": 1, "dispatchId": did1,
                        "expectedReadbackRev": 1, "readbackVerified": True, "readbackState": second_state, "readbackSummary": f"obs #2 {second_state}",
                    }
                    st2, b2 = _http_json(base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers, body=req2)
                    self.assertEqual(st2, 200)
                    self.assertEqual(b2["readback"]["readbackRev"], 2)

                    # 4) Delayed exact replay of req1 MUST be rejected 409 and MUST NOT restore retry grant!
                    st_rep, b_rep = _http_json(base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers, body=req1)
                    self.assertEqual(st_rep, 409, f"Delayed replay of req1 MUST fail 409 after {second_state}: {b_rep}")
                    self.assertEqual(b_rep["code"], "readback_stale_version")
                    with self.assertRaises(StoreError) as cm_no:
                        store.retry_card(ref, card_id="x")
                    self.assertEqual(cm_no.exception.code, "readback_required_before_retry")
                    self.assertIsNone(store.claim_next_dispatch(available_roles=["opencode"]))

                    # 5) Explicit fresh re-read at expectedReadbackRev=2 -> succeeds (rev 2 -> 3) and unlocks retry!
                    if second_state == "unknown":
                        st3, b3 = _http_json(
                            base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers,
                            body={**req1, "expectedReadbackRev": 2, "readbackSummary": "re-verified not applied"},
                        )
                        self.assertEqual(st3, 200)
                        self.assertEqual(b3["readback"]["readbackRev"], 3)
                        store.retry_card(ref, card_id="x")
                        j2 = store.claim_next_dispatch(available_roles=["opencode"])
                        self.assertIsNotNone(j2)
                        self.assertEqual(j2["attempt"], 2)
                        store.finish_dispatch(j2["dispatchId"], passed=True, exit_code=0, reason_code="completed", summary="ok", commit_sha="", stats={})
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_r4_p1_1_positive_accept_bound_to_current_attempt_and_multicard_per_card_confirm(self) -> None:
        """P1-1: Stale attempt=1 confirmed cannot accept attempt=2; in 2-card (x, y) with y unknown, confirming x keeps run ready_to_accept until y is also confirmed."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r4_p11_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="P11", workspace_path=str(ws), project_id="proj-p11")
            runtime = LocalWorktreeRuntime()
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }
            sched = DispatchScheduler(store=store, runtime=runtime, data_root=root, quota_bridge=fast_qb, clis=clis)
            app = TeamUpApp(store=store, runtime=runtime, scheduler=sched, quota_bridge=QuotaAndModelBridge(), static_dir=VENDOR, port=0, enable_local_lead_cli=False)
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            app.port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            base_url = f"http://127.0.0.1:{app.port}"
            headers = {"Origin": base_url, "Sec-Fetch-Site": "same-origin"}
            try:
                # (a) Single-card stale positive receipt cannot accept attempt 2
                d1 = store.create_run(
                    project_id="proj-p11", title="Stale Positive Accept", scope="s", lead_role="codex", base_commit="",
                    artifact_type="controlled_op",
                    cards=[{"cardId": "x", "title": "X", "summary": "S", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 2}],
                )
                ref1 = d1["taskRef"]
                j1 = store.claim_next_dispatch(available_roles=["opencode"])
                assert j1 is not None
                store.finish_dispatch(j1["dispatchId"], passed=False, exit_code=1, reason_code="headless_cli_failed", summary="fail1", commit_sha="", stats={})
                store.record_controlled_op_readback(ref1, project_id="proj-p11", card_id="x", attempt=1, dispatch_id=j1["dispatchId"], readback_verified=True, readback_state="confirmed_not_applied", readback_summary="not applied")
                store.retry_card(ref1, card_id="x")
                j2 = store.claim_next_dispatch(available_roles=["opencode"])
                assert j2 is not None
                store.finish_dispatch(j2["dispatchId"], passed=True, exit_code=0, reason_code="completed", summary="ok2", commit_sha="", stats={})

                # Missing identity -> 400
                st_no_id, b_no_id = _http_json(
                    base_url, f"/api/tasks/{ref1}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-p11", "evidence": {"readbackVerified": True, "readbackState": "confirmed", "outcome": "applied"}},
                )
                self.assertEqual(st_no_id, 400)
                self.assertEqual(b_no_id["code"], "readback_identity_required")

                # Stale attempt=1 / dispatchId=j1 -> 409 readback_attempt_mismatch!
                st_old, b_old = _http_json(
                    base_url, f"/api/tasks/{ref1}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-p11", "evidence": {"cardId": "x", "attempt": 1, "dispatchId": j1["dispatchId"], "readbackVerified": True, "readbackState": "confirmed", "outcome": "applied"}},
                )
                self.assertEqual(st_old, 409)
                self.assertEqual(b_old["code"], "readback_attempt_mismatch")
                self.assertEqual(store.get_run_detail(ref1)["status"], "ready_to_accept")

                # Current attempt=2 -> 200 accepted=True
                st_cur, b_cur = _http_json(
                    base_url, f"/api/tasks/{ref1}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-p11", "evidence": {"cardId": "x", "attempt": 2, "dispatchId": j2["dispatchId"], "readbackVerified": True, "readbackState": "confirmed", "outcome": "applied"}},
                )
                self.assertEqual(st_cur, 200)
                self.assertTrue(b_cur.get("accepted"))
                self.assertEqual(store.get_run_detail(ref1)["status"], "accepted")

                # (b) Two-card (x, y) both passed, y marked unknown: confirming x alone MUST NOT accept whole run!
                d2 = store.create_run(
                    project_id="proj-p11", title="Two Card Confirm", scope="s", lead_role="codex", base_commit="",
                    artifact_type="controlled_op",
                    cards=[
                        {"cardId": "x", "title": "X", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]},
                        {"cardId": "y", "title": "Y", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]},
                    ],
                )
                ref2 = d2["taskRef"]
                jx = store.claim_next_dispatch(available_roles=["opencode"])
                assert jx is not None
                store.finish_dispatch(jx["dispatchId"], passed=True, exit_code=0, reason_code="completed", summary="x ok", commit_sha="", stats={})
                jy = store.claim_next_dispatch(available_roles=["opencode"])
                assert jy is not None
                store.finish_dispatch(jy["dispatchId"], passed=True, exit_code=0, reason_code="completed", summary="y ok", commit_sha="", stats={})
                store.record_controlled_op_readback(ref2, project_id="proj-p11", card_id="y", attempt=1, dispatch_id=jy["dispatchId"], readback_verified=True, readback_state="unknown", readback_summary="y unknown")

                # Confirm ONLY x -> HTTP 200 accepted=False, run stays ready_to_accept, y still in remainingCards!
                st_x, b_x = _http_json(
                    base_url, f"/api/tasks/{ref2}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-p11", "evidence": {"cardId": "x", "attempt": 1, "dispatchId": jx["dispatchId"], "expectedReadbackRev": 0, "readbackVerified": True, "readbackState": "confirmed", "outcome": "applied", "readbackSummary": "x confirmed"}},
                )
                self.assertEqual(st_x, 200)
                self.assertFalse(b_x.get("accepted"), "Confirming only x MUST NOT accept whole run while y is unknown!")
                self.assertTrue(b_x.get("readbackRecorded"))
                self.assertEqual([c["cardId"] for c in b_x.get("remainingCards", [])], ["y"])
                det_mid = store.get_run_detail(ref2)
                self.assertEqual(det_mid["status"], "ready_to_accept")
                self.assertEqual(det_mid["readbackGrants"]["x:1"]["readbackState"], "confirmed")
                self.assertEqual(det_mid["readbackGrants"]["y:1"]["readbackState"], "unknown")

                # Confirm y with stale rev=0 -> 409 readback_stale_version!
                st_y_stale, b_y_stale = _http_json(
                    base_url, f"/api/tasks/{ref2}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-p11", "evidence": {"cardId": "y", "attempt": 1, "dispatchId": jy["dispatchId"], "expectedReadbackRev": 0, "readbackVerified": True, "readbackState": "confirmed", "outcome": "applied"}},
                )
                self.assertEqual(st_y_stale, 409)
                self.assertEqual(b_y_stale["code"], "readback_stale_version")

                # Confirm y with current rev=1 -> HTTP 200 accepted=True!
                st_y, b_y = _http_json(
                    base_url, f"/api/tasks/{ref2}/artifact-accept", method="POST", headers=headers,
                    body={"projectId": "proj-p11", "evidence": {"cardId": "y", "attempt": 1, "dispatchId": jy["dispatchId"], "expectedReadbackRev": 1, "readbackVerified": True, "readbackState": "confirmed", "outcome": "applied", "readbackSummary": "y confirmed"}},
                )
                self.assertEqual(st_y, 200)
                self.assertTrue(b_y.get("accepted"))
                self.assertEqual(store.get_run_detail(ref2)["status"], "accepted")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_r4_p1_2_failed_downstream_not_reopened_preserves_unique_grant(self) -> None:
        """P1-2: In A->B where A1 passed and B1 failed (blocked_non_retryable), retry_card(A) consumes ONLY A:1 grant, leaving B:1 grant intact for later retry_card(B)."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r4_p12_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="P12", workspace_path=str(ws), project_id="proj-p12")
            d = store.create_run(
                project_id="proj-p12", title="A->B Failed Downstream", scope="s", lead_role="codex", base_commit="",
                artifact_type="controlled_op",
                cards=[
                    {"cardId": "A", "title": "Op A", "summary": "A", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 2},
                    {"cardId": "B", "title": "Op B", "summary": "B", "paths": [], "dependsOn": ["A"], "eligibleRoles": ["opencode"], "maxAttempts": 2},
                ],
            )
            ref = d["taskRef"]
            ja1 = store.claim_next_dispatch(available_roles=["opencode"])
            assert ja1 is not None and ja1["cardId"] == "A"
            store.finish_dispatch(ja1["dispatchId"], passed=True, exit_code=0, reason_code="completed", summary="A1 ok", commit_sha="", stats={})
            jb1 = store.claim_next_dispatch(available_roles=["opencode"])
            assert jb1 is not None and jb1["cardId"] == "B"
            store.finish_dispatch(jb1["dispatchId"], passed=False, exit_code=1, reason_code="headless_cli_failed", summary="B1 unknown fail", commit_sha="", stats={})

            # Register confirmed_not_applied for BOTH A:1 and B:1
            store.record_controlled_op_readback(ref, project_id="proj-p12", card_id="A", attempt=1, dispatch_id=ja1["dispatchId"], readback_verified=True, readback_state="confirmed_not_applied", readback_summary="A1 not applied")
            store.record_controlled_op_readback(ref, project_id="proj-p12", card_id="B", attempt=1, dispatch_id=jb1["dispatchId"], readback_verified=True, readback_state="confirmed_not_applied", readback_summary="B1 not applied")

            # Retry A: A reopens (A:1 consumed), B does NOT reopen so B:1 MUST remain used=False!
            ret_a, _, _ = store.retry_card(ref, card_id="A")
            self.assertTrue(ret_a["readbackGrants"]["A:1"]["used"])
            self.assertFalse(ret_a["readbackGrants"]["B:1"]["used"], "Un-reopened failed downstream B MUST NOT have its unique grant consumed!")

            ja2 = store.claim_next_dispatch(available_roles=["opencode"])
            assert ja2 is not None and ja2["cardId"] == "A"
            store.finish_dispatch(ja2["dispatchId"], passed=True, exit_code=0, reason_code="completed", summary="A2 ok", commit_sha="", stats={})
            self.assertIsNone(store.claim_next_dispatch(available_roles=["opencode"]))

            # Now explicit retry_card(B) MUST succeed using the preserved B:1 grant!
            ret_b, _, _ = store.retry_card(ref, card_id="B")
            self.assertTrue(ret_b["readbackGrants"]["B:1"]["used"])
            jb2 = store.claim_next_dispatch(available_roles=["opencode"])
            self.assertIsNotNone(jb2)
            self.assertEqual((jb2["cardId"], jb2["attempt"]), ("B", 2))

    def test_r4_p1_3_single_decision_object_rejected_400_across_cli_and_web_propose(self) -> None:
        """P1-3: Non-list decisions (single dict) rejected with HTTP 400 invalid_decisions on CLI dryRun, CLI dispatch, and Web drafts/propose."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r4_p13_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="P13", workspace_path=str(ws), project_id="proj-p13")
            runtime = LocalWorktreeRuntime()
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }
            sched = DispatchScheduler(store=store, runtime=runtime, data_root=root, quota_bridge=fast_qb, clis=clis)
            cli_tok = "c" * 64
            app = TeamUpApp(store=store, runtime=runtime, scheduler=sched, quota_bridge=QuotaAndModelBridge(), static_dir=VENDOR, port=0, cli_token=cli_tok, enable_local_lead_cli=False)
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            app.port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            base_url = f"http://127.0.0.1:{app.port}"
            single_dec = {"decisionId": "d1", "title": "Blocking", "options": ["yes", "no"], "cardIds": ["c1"], "blocking": True}
            try:
                cli_h = {"X-TeamUp-CLI-Token": cli_tok}
                web_h = {"Origin": base_url, "Sec-Fetch-Site": "same-origin"}
                for dry in (True, False):
                    st_c, res_c = _http_json(
                        base_url, "/api/cli/dispatch", method="POST", headers=cli_h,
                        body={
                            "projectId": "proj-p13", "dryRun": dry, "decisions": single_dec,
                            "spec": {"title": "BadDec", "artifactType": "consult", "cards": [{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}]},
                        },
                    )
                    self.assertEqual(st_c, 400, f"CLI dryRun={dry} must reject single dict decisions: {res_c}")
                    self.assertEqual(res_c["code"], "invalid_decisions")

                st_w, res_w = _http_json(
                    base_url, "/api/drafts/propose", method="POST", headers=web_h,
                    body={
                        "projectId": "proj-p13", "title": "WebBadDec", "scope": "s", "artifactType": "consult",
                        "decisions": single_dec,
                        "plan": {"opencode": "Do consult"},
                    },
                )
                self.assertEqual(st_w, 400, f"Web drafts/propose must reject single dict decisions: {res_w}")
                self.assertEqual(res_w["code"], "invalid_decisions")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_r4_p1_4_win32_structured_argv_multiline_notes_hard_constraints_and_atomic_mentions(self) -> None:
        """P1-4: Real subprocess argv preserves multiline decision notes, all 13 decisions, hard constraints, verify commands, and NEVER half-truncates mentions."""
        from teamupd.adapters import AdapterCapabilities, CliAdapter
        from teamupd.workers import (
            _fit_win32_cmdline_structured,
            build_non_code_prompt_sections,
            build_worker_prompt_sections,
            run_worker_cli,
        )

        with tempfile.TemporaryDirectory(prefix="teamup_s2_r4_p14_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            dump_script = root / "dump_argv.py"
            dump_out = root / "captured_argv.json"
            dump_script.write_text(
                "import json, sys\n"
                f"open(r'{dump_out}', 'w', encoding='utf-8').write(json.dumps(sys.argv[1:], ensure_ascii=False))\n"
                "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'cached_input_tokens': 5}}))\n",
                encoding="utf-8",
            )

            class _ArgvRecorderAdapter(CliAdapter):
                role = "opencode"
                label = "Recorder"
                capabilities = AdapterCapabilities(worker=True, stall_timeout_sec=30)

                def build_argv(self, cli, *, workspace, prompt, model=None, effort=None, resume_session_id="", timeout_seconds=1200):
                    return [sys.executable, str(dump_script), "--prompt", prompt]

                def parse_output(self, raw_stdout: bytes):
                    return True, "sess-rec", "rec-model", "recorded"

                def is_terminal_event(self, event: dict[str, Any]) -> bool:
                    return event.get("type") == "turn.completed"

            cli_rec = HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable)
            adapter_rec = _ArgvRecorderAdapter()

            # (a) 16,000 double-quotes summary + 13 confirmed decisions with `\n\n` inside Decision #1 note + 2020-char spec!
            decs_13 = [
                {
                    "decisionId": "d01", "title": "D01", "selectedOption": "opt01", "issueVersion": 1,
                    "note": "FIRST_PARA\n\nSECOND_PARA_MUST_SURVIVE\n\nTHIRD_PARA_MUST_SURVIVE",
                },
                *[
                    {"decisionId": f"d{i:02d}", "title": f"D{i:02d}", "selectedOption": f"opt{i:02d}", "issueVersion": i}
                    for i in range(2, 14)
                ],
            ]
            sec_nc = build_non_code_prompt_sections(
                task_ref="TASK-ML13", card_id="c1", card_title="Multiline", card_summary=('"' * 16000),
                workspace=ws, artifact_type="research",
                artifact_spec={"blob": ("S" * 2020) + "SPEC_TAIL_OK"},
                confirmed_decisions=decs_13,
            )
            out_nc = run_worker_cli(
                cli_rec, workspace=ws, prompt=sec_nc.render(), timeout_seconds=30,
                adapter=adapter_rec, prompt_sections=sec_nc,
            )
            self.assertTrue(out_nc.completed, f"Subprocess failed: {out_nc}")
            argv_recorded = json.loads(dump_out.read_text(encoding="utf-8"))
            real_prompt = argv_recorded[-1]
            self.assertIn("SECOND_PARA_MUST_SURVIVE", real_prompt)
            self.assertIn("THIRD_PARA_MUST_SURVIVE", real_prompt)
            for i in range(1, 14):
                self.assertIn(f"opt{i:02d}", real_prompt, f"Decision d{i:02d} missing from real subprocess argv!")
            self.assertIn("SPEC_TAIL_OK", real_prompt)

            # (b) Code card with 16,000 double-quotes summary: hard constraints + exclusive paths + verify commands + decision MUST ALL survive!
            sec_code = build_worker_prompt_sections(
                task_ref="TASK-CODEW", card_id="c1", card_title="CodeWin32", card_summary=('"' * 16000),
                workspace=ws, exclusive_paths=["src/only_here.py"], verify_commands=["pytest -q tests/test_ok.py"],
                confirmed_decisions=[{"decisionId": "d1", "title": "Arch", "selectedOption": "KEEP_ARCH", "issueVersion": 1, "note": "A\n\nB_NOTE"}],
            )
            _, tx_code, _, _ = _fit_win32_cmdline_structured(
                cli_rec, workspace=ws, prompt=sec_code.render(), model=None, effort=None, resume_session_id="",
                adapter=adapter_rec, prompt_sections=sec_code,
            )
            self.assertIn("禁止执行 git commit / git push", tx_code)
            self.assertIn("src/only_here.py", tx_code)
            self.assertIn("pytest -q tests/test_ok.py", tx_code)
            self.assertIn("B_NOTE", tx_code)

            # (c) 28,500 'A' summary + long mention ("TOKEN_HEAD ... END_TOKEN"): mention MUST be atomic (BOTH present or NEITHER present!)
            long_mention = "[#501] @opencode TOKEN_HEAD_" + ("M" * 1800) + "_END_TOKEN"
            sec_m = build_non_code_prompt_sections(
                task_ref="TASK-M28K", card_id="c1", card_title="AtomicMention", card_summary=("A" * 28500),
                workspace=ws, artifact_type="research",
                targeted_mention_entries=[(501, long_mention)],
            )
            _, tx_m, _, tx_mids = _fit_win32_cmdline_structured(
                cli_rec, workspace=ws, prompt=sec_m.render(), model=None, effort=None, resume_session_id="",
                adapter=adapter_rec, prompt_sections=sec_m,
            )
            has_head = "TOKEN_HEAD_" in tx_m
            has_end = "_END_TOKEN" in tx_m
            self.assertEqual(has_head, has_end, "Mention MUST NEVER be half-truncated (TOKEN_HEAD without END_TOKEN)!")
            if has_head:
                self.assertEqual(tx_mids, [501])
            else:
                self.assertEqual(tx_mids, [])

    def test_r4_p1_5_p1_6_p1_7_inner_turn_preservation_rework_round_conflict_and_mixed_cum_incr(self) -> None:
        """P1-5 (inner turn preservation in scheduler+store), P1-6 (2 rework rounds + same-round summary conflict), P1-7 (mixed cumulative + incremental)."""
        # (a) P1-7: Mixed cumulative (100/90/$0.10) + incremental (100/5/$0.10) + cumulative (300/99/$0.30) -> 99/300 = 33%, $0.30!
        evs_mix = [
            {"type": "turn.completed", "call_id": "a", "turn": 1, "is_cumulative": True, "usage": {"input_tokens": 100, "cached_input_tokens": 90, "cost_usd": 0.10}},
            {"type": "turn.completed", "call_id": "b", "turn": 2, "is_cumulative": False, "usage": {"input_tokens": 100, "cached_input_tokens": 5, "cost_usd": 0.10}},
            {"type": "turn.completed", "call_id": "c", "turn": 3, "is_cumulative": True, "usage": {"input_tokens": 300, "cached_input_tokens": 99, "cost_usd": 0.30}},
        ]
        recs_mix = extract_usage_from_jsonl_events(evs_mix, role="codex", model="gpt-5")
        self.assertEqual(len(recs_mix), 3)
        self.assertEqual(sum(r.input_tokens for r in recs_mix), 300)
        self.assertEqual(sum(r.cache_read_tokens for r in recs_mix), 99)
        self.assertAlmostEqual(sum(r.cost_amount for r in recs_mix), 0.30, places=6)
        self.assertTrue(all(r.precision == "exact" for r in recs_mix))

        # Contradictory mixed scope (cum 200 + incr 150 > cum 300) -> unknown!
        evs_bad_mix = [
            {"type": "turn.completed", "call_id": "a", "turn": 1, "is_cumulative": True, "usage": {"input_tokens": 200, "cached_input_tokens": 90, "cost_usd": 0.20}},
            {"type": "turn.completed", "call_id": "b", "turn": 2, "is_cumulative": False, "usage": {"input_tokens": 150, "cached_input_tokens": 5, "cost_usd": 0.15}},
            {"type": "turn.completed", "call_id": "c", "turn": 3, "is_cumulative": True, "usage": {"input_tokens": 300, "cached_input_tokens": 99, "cost_usd": 0.30}},
        ]
        recs_bad_mix = extract_usage_from_jsonl_events(evs_bad_mix, role="codex", model="gpt-5")
        self.assertEqual(recs_bad_mix[2].precision, "unknown")
        self.assertEqual(recs_bad_mix[2].unknown_reason, "ambiguous_cumulative_scope")

        # (b) P1-5: Real DispatchScheduler with 2 inner turns reusing call_id="a" (turn=1, turn=2) -> BOTH preserved in SQLite!
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r4_p156_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            db = root / "teamup.sqlite3"
            store = TeamUpStore(db)
            store.create_project(name="P156", workspace_path=str(ws), project_id="proj-p156")
            d5 = store.create_run(
                project_id="proj-p156", title="Inner Turn Reuse", scope="s", lead_role="codex", base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                approval_mode="auto",
            )
            u_same_cid = extract_usage_from_jsonl_events(
                [
                    {"type": "turn.completed", "call_id": "a", "turn": 1, "is_cumulative": True, "usage": {"input_tokens": 100, "cached_input_tokens": 90, "cost_usd": 0.10}},
                    {"type": "turn.completed", "call_id": "a", "turn": 2, "is_cumulative": True, "usage": {"input_tokens": 200, "cached_input_tokens": 95, "cost_usd": 0.20}},
                ],
                role="opencode", model="ds", forward_bytes=512,
            )
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }
            sched = DispatchScheduler(
                store=store, runtime=LocalWorktreeRuntime(), data_root=root, quota_bridge=fast_qb, clis=clis,
                worker_runner=lambda cli, **kw: WorkerRunOutcome(completed=True, exit_code=0, reason_code="completed", summary="ok", usage_records=u_same_cid, forward_bytes=512),
            )
            sched.start()
            try:
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    rn = store.get_run_detail(d5["taskRef"])
                    if rn and rn["status"] == "ready_to_accept":
                        break
                    time.sleep(0.05)
            finally:
                sched.stop()
            store.record_artifact_acceptance(d5["taskRef"], project_id="proj-p156", evidence={"conclusion": "done"})
            led5 = build_usage_ledger(db, task_ref=d5["taskRef"])
            self.assertEqual(led5["modelCache"]["coveredCalls"], 2)
            self.assertEqual(led5["modelCache"]["knownInputTokens"], 200)
            self.assertEqual(led5["modelCache"]["knownCacheReadTokens"], 95)
            self.assertAlmostEqual(led5["modelCache"]["cacheHitRate"], 0.475, places=4)
            self.assertEqual(led5["collaborationCost"]["costByCurrency"], {"USD": 0.2})
            self.assertTrue(led5["collaborationCost"]["costComplete"])

            # (c) P1-6: 3 rounds on same (dispatch_id, attempt): implement(turn=1) per-call $0.10 + rework(turn=2) per-call $0.20 + rework(turn=3) standalone session_summary $0.90!
            d6 = store.create_run(
                project_id="proj-p156", title="Two Rework Rounds", scope="s", lead_role="codex", base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["codex"]}],
            )
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'accepted' WHERE task_ref = ?", (d6["taskRef"],))
            store.record_usage_call(
                project_id="proj-p156", task_ref=d6["taskRef"], dispatch_id="D-RW", attempt=1, turn=1, call_id="r1:t1:a",
                role="codex", model="gpt-5", purpose="implement",
                input_tokens=100, cache_read_tokens=80, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.10, cost_currency="USD", forward_bytes=1024,
            )
            store.record_usage_call(
                project_id="proj-p156", task_ref=d6["taskRef"], dispatch_id="D-RW", attempt=1, turn=2, call_id="r2:t1:a",
                role="codex", model="gpt-5", purpose="rework",
                input_tokens=100, cache_read_tokens=80, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.20, cost_currency="USD", forward_bytes=1024,
            )
            store.record_usage_call(
                project_id="proj-p156", task_ref=d6["taskRef"], dispatch_id="D-RW", attempt=1, turn=3, call_id="r3:t1:session-summary",
                role="codex", model="gpt-5", purpose="rework",
                input_tokens=500, cache_read_tokens=400, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.90, cost_currency="USD", forward_bytes=1024,
            )
            led6 = build_usage_ledger(db, task_ref=d6["taskRef"])
            self.assertEqual(led6["collaborationCost"]["totalForwardBytes"], 3072)
            self.assertEqual(led6["collaborationCost"]["costByCurrency"], {"USD": 1.2})
            self.assertFalse(led6["collaborationCost"]["costComplete"])
            self.assertIsNone(led6["collaborationCost"]["costPerQualifiedDelivery"])

            # (d) P1-6 conflict: same round (turn=1, implement) per-call $0.10 vs result summary $0.90 -> blocks unit cost!
            d6c = store.create_run(
                project_id="proj-p156", title="Summary Conflict", scope="s", lead_role="codex", base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["codex"]}],
            )
            with store._tx() as (conn, _):
                conn.execute("UPDATE runs SET status = 'accepted' WHERE task_ref = ?", (d6c["taskRef"],))
            store.record_usage_call(
                project_id="proj-p156", task_ref=d6c["taskRef"], dispatch_id="D-CONF", attempt=1, turn=1, call_id="r1:t1:a",
                role="codex", model="gpt-5", purpose="implement",
                input_tokens=100, cache_read_tokens=80, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.10, cost_currency="USD", forward_bytes=512,
            )
            store.record_usage_call(
                project_id="proj-p156", task_ref=d6c["taskRef"], dispatch_id="D-CONF", attempt=1, turn=1, call_id="r1:t1:session-summary",
                role="codex", model="gpt-5", purpose="implement",
                input_tokens=100, cache_read_tokens=80, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.90, cost_currency="USD", forward_bytes=None,
            )
            led6c = build_usage_ledger(db, task_ref=d6c["taskRef"])
            self.assertEqual(led6c["collaborationCost"]["summaryConflicts"], 1)
            self.assertFalse(led6c["collaborationCost"]["costComplete"])
            self.assertIsNone(led6c["collaborationCost"]["costPerQualifiedDelivery"])
            self.assertEqual(led6c["collaborationCost"]["costPerQualifiedDeliveryReason"], "session_summary_mismatch")


class TestU1Slice2CodexR5Regressions(unittest.TestCase):
    """Targeted regression tests for every Codex R4 finding (0 P0, 3 P1, 3 P2)."""

    def test_r5_p1_1_frontend_two_client_rev_recovery_sse_409_and_unverified_toast_vm(self) -> None:
        """P1-1: Real Node VM tests (a) unverified confirmed_not_applied toast NEVER claims retry unlocked, (b) SSE controlled_op_readback updates modal rev1->rev2 live without reload, (c) 409 readback_stale_version purges local rev1 cache, refreshes /api/snapshot + /conclusions without auto-resend, and reopen sends rev2."""
        script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const jsPath = process.argv[1];
const src = fs.readFileSync(jsPath, "utf8");
const SIBLING_MODS = [
  "workbench-catalog.js",
  "workbench-sse.js",
  "workbench-blueprint.js",
  "workbench-gantt.js",
  "workbench-diff.js",
  "workbench-chat-views.js",
  "workbench-ops-quota.js",
];
function runWorkbenchWithModules(targetCtx) {
  const dir = path.dirname(jsPath);
  for (const mod of SIBLING_MODS) {
    vm.runInContext(fs.readFileSync(path.join(dir, mod), "utf8"), targetCtx, { filename: mod });
  }
  vm.runInContext(src, targetCtx, { filename: "workbench.js" });
}
const elements = new Map();
function makeEl(id = "", tag = "div") {
  const listeners = new Map();
  const children = [];
  const classSet = new Set();
  const attrs = new Map();
  let _id = id;
  let _selectedIndex = 0;
  const el = {
    get id() { return _id; },
    set id(v) { _id = String(v || ""); if (_id) elements.set(_id, this); },
    tagName: tag.toUpperCase(), hidden: false, disabled: false, value: "", checked: false,
    textContent: "", scrollTop: 0, scrollHeight: 400, clientHeight: 200, open: false,
    dataset: {}, style: { setProperty() {}, removeProperty() {} },
    options: [],
    get selectedIndex() {
      const idx = this.options.findIndex((o) => o.value === this.value);
      return idx >= 0 ? idx : _selectedIndex;
    },
    set selectedIndex(i) {
      _selectedIndex = i;
      if (this.options[i]) this.value = this.options[i].value;
    },
    classList: {
      add(...xs) { xs.forEach((x) => classSet.add(x)); },
      remove(...xs) { xs.forEach((x) => classSet.delete(x)); },
      toggle(x, f) { if (f === undefined ? !classSet.has(x) : f) classSet.add(x); else classSet.delete(x); },
      contains(x) { return classSet.has(x); },
    },
    set className(v) { classSet.clear(); String(v || "").split(/\s+/).filter(Boolean).forEach((x) => classSet.add(x)); },
    get className() { return [...classSet].join(" "); },
    get children() { return children; },
    append(...nodes) {
      for (const n of nodes) if (n) {
        children.push(n);
        if (this.tagName === "SELECT" && n.tagName === "OPTION") {
          this.options.push(n);
          if (this.options.length === 1 && !this.value) this.value = n.value;
        }
      }
    },
    replaceChildren(...nodes) { children.length = 0; this.options.length = 0; this.append(...nodes); },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k) ?? null; },
    removeAttribute(k) { attrs.delete(k); },
    addEventListener(t, fn) { if (!listeners.has(t)) listeners.set(t, []); listeners.get(t).push(fn); },
    dispatch(t, ev = {}) { for (const fn of (listeners.get(t) || [])) fn({ preventDefault() {}, stopPropagation() {}, target: this, currentTarget: this, ...ev }); },
    focus() {}, blur() {}, remove() {}, contains() { return false; }, closest() { return null; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      const walk = (n) => {
        if (!n || !Array.isArray(n.children)) return;
        for (const c of n.children) {
          if (
            (sel.startsWith(".") && c.classList?.contains(sel.slice(1)))
            || (sel.startsWith("#") && c.id === sel.slice(1))
            || (sel.toUpperCase() === c.tagName)
          ) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    },
  };
  if (id) elements.set(id, el);
  return el;
}
function getEl(id) {
  if (!elements.has(id)) {
    const tag = id.includes("select") || id.includes("artifact-type") ? "select" : (id.includes("message") ? "textarea" : "div");
    makeEl(id, tag);
  }
  return elements.get(id);
}

const bodyEl = makeEl("", "body");
const approvalAlertBtn = getEl("approval-alert-btn");
const approvalModal = getEl("approval-modal");
const approvalModalConfirm = getEl("approval-modal-confirm");
const approvalModalCancel = getEl("approval-modal-cancel");
const approvalModalArtifactForm = getEl("approval-modal-artifact-form");
const toastEl = getEl("v4-toast");

let serverRev = 0;
let serverGrant = null;
const readbackPosts = [];
let snapshotCalls = 0;
let esHandlers = new Map();

function buildTaskSnapshot() {
  return {
    ok: true, online: true, scenarioId: "live", projectId: "default",
    task: {
      id: "TASK-R5-RB",
      taskRef: "TASK-R5-RB",
      title: "R5 Two-Client Readback",
      projectId: "default",
      status: "failed",
      artifactType: "controlled_op",
      readbackGrants: serverGrant ? { "x:1": { ...serverGrant } } : {},
      stage: { code: "blocked_failed", label: "阻塞失败" },
      dispatchPool: {
        mode: "dynamic_pool", terminal: true,
        counts: { total: 1, green: 0, red: 1, running: 0, queued: 0 },
        cards: [{ cardId: "x", title: "Op X", status: "blocked_non_retryable", attempt: 1, latestDispatchId: "D-X1", assignedRole: "opencode" }],
      },
    },
    agents: [{ id: "opencode", role: "opencode", cardId: "x", status: "blocked_non_retryable", activity: { state: "failed" } }],
  };
}

const win = {
  SANYUAN_SAMPLE: buildTaskSnapshot(),
  innerWidth: 1440,
  location: { origin: "http://127.0.0.1:8766", href: "http://127.0.0.1:8766/", search: "" },
  addEventListener() {},
  dispatchEvent() {},
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  localStorage: { _m: new Map(), getItem(k) { return this._m.has(k) ? this._m.get(k) : null; }, setItem(k, v) { this._m.set(k, String(v)); }, removeItem(k) { this._m.delete(k); } },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  navigator: { clipboard: { writeText: async () => {} } },
  setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {},
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  EventSource: class FakeES {
    constructor(url) { this.url = url; esHandlers = new Map(); }
    addEventListener(k, fn) { if (!esHandlers.has(k)) esHandlers.set(k, []); esHandlers.get(k).push(fn); }
    close() {}
  },
  fetch: async (url, opts = {}) => {
    const u = String(url);
    const method = String(opts.method || "GET").toUpperCase();
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (u.includes("/api/projects")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, projects: [{ project_id: "default", name: "Default", workspace_path: "/ws" }], taskStates: { "TASK-R5-RB": { task_id: "TASK-R5-RB", project_id: "default", title: "R5 Two-Client Readback", start_state: "committed" } } }) };
    }
    if (u.includes("/api/roles") || u.includes("/api/providers") || u.includes("/api/models")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, roles: [], providers: [], models: {} }) };
    }
    if (u.includes("/api/snapshot")) {
      snapshotCalls += 1;
      const snap = buildTaskSnapshot();
      return { ok: true, status: 200, json: async () => snap };
    }
    if (u.includes("/api/tasks/TASK-R5-RB/conclusions")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, taskRef: "TASK-R5-RB", issueVersion: 1, artifactType: "controlled_op", brief: null, decisions: [], conclusions: [], readbackGrants: serverGrant ? { "x:1": { ...serverGrant } } : {} }) };
    }
    if (u.includes("/api/tasks/TASK-R5-RB/readback") && method === "POST") {
      readbackPosts.push(body);
      const exp = Number(body.expectedReadbackRev ?? 0);
      if (exp !== serverRev) {
        return { ok: false, status: 409, json: async () => ({ ok: false, error: "stale rev", code: "readback_stale_version", currentReadbackRev: serverRev }) };
      }
      serverRev += 1;
      serverGrant = {
        cardId: body.cardId, attempt: body.attempt, dispatchId: body.dispatchId,
        readbackVerified: Boolean(body.readbackVerified),
        readbackState: body.readbackState,
        readbackSummary: body.readbackSummary || "",
        readbackRev: serverRev,
        used: false,
      };
      return { ok: true, status: 200, json: async () => ({ ok: true, readback: { ...serverGrant } }) };
    }
    if (u.includes("/api/tasks/TASK-R5-RB/messages")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, messages: [], cursor: 0 }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  },
};

const sandbox = {
  console, URL, URLSearchParams, Set, Map, Date, Math, JSON, Array, Object, String, Number, Boolean, Promise, RegExp, Error,
  AbortSignal, AbortController,
  setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {},
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  queueMicrotask,
  localStorage: win.localStorage,
  sessionStorage: win.sessionStorage,
  navigator: win.navigator,
  EventSource: win.EventSource,
  fetch: win.fetch,
  document: {
    body: bodyEl,
    head: makeEl("", "head"),
    documentElement: { style: { setProperty() {} }, dataset: {} },
    getElementById: (id) => getEl(id),
    createElement: (tag) => makeEl("", tag),
    createElementNS: (_ns, tag) => makeEl("", tag),
    createTextNode: (t) => ({ nodeType: 3, textContent: String(t || "") }),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
  },
  window: win,
};
sandbox.globalThis = sandbox;
sandbox.self = sandbox;
vm.createContext(sandbox);
runWorkbenchWithModules(sandbox);

async function flush(n = 8) {
  for (let i = 0; i < n; i += 1) await new Promise((r) => setTimeout(r, 10));
}

(async () => {
  await flush(12);
  // Open modal for blocked_failed controlled_op TASK-R5-RB
  approvalAlertBtn.dispatch("click");
  await flush(6);

  // (a) Unverified confirmed_not_applied -> toast MUST NOT claim retry unlocked!
  const sel = elements.get("artifact-accept-readback-state");
  const chk = elements.get("artifact-accept-readback-verified");
  const sum = elements.get("artifact-accept-readback-summary");
  assert.ok(sel && chk && sum, "controlled_op form controls must be rendered");
  sel.value = "confirmed_not_applied";
  chk.checked = false;
  sum.value = "unverified check";
  approvalModalConfirm.dispatch("click");
  await flush(8);
  assert.strictEqual(readbackPosts.length, 1);
  assert.strictEqual(readbackPosts[0].readbackVerified, false);
  assert.strictEqual(readbackPosts[0].expectedReadbackRev, 0);
  assert.ok(!toastEl.textContent.includes("单次人工重试授权已就绪"), "Unverified readback MUST NOT toast retry unlocked! Got: " + toastEl.textContent);
  assert.ok(toastEl.textContent.includes("未解锁重试授权"), "Unverified readback must explicitly state retry not unlocked! Got: " + toastEl.textContent);

  // Reopen modal: badge should show 已记未生效（未核验） and rev=1
  approvalAlertBtn.dispatch("click");
  await flush(6);
  const cardSel1 = elements.get("artifact-accept-card-id");
  assert.ok(cardSel1.options[0].textContent.includes("已记未生效（未核验）"), "Expected unverified badge, got: " + cardSel1.options[0].textContent);

  // Now submit verified confirmed_not_applied at rev=1 -> serverRev becomes 2 (local cache has rev=2)
  elements.get("artifact-accept-readback-state").value = "confirmed_not_applied";
  elements.get("artifact-accept-readback-verified").checked = true;
  elements.get("artifact-accept-readback-summary").value = "client A verified";
  approvalModalConfirm.dispatch("click");
  await flush(8);
  assert.strictEqual(readbackPosts.length, 2);
  assert.strictEqual(readbackPosts[1].expectedReadbackRev, 1);
  assert.ok(toastEl.textContent.includes("单次人工重试授权已就绪"), "Verified confirmed_not_applied SHOULD toast retry unlocked");

  // (b) Client B advances server to rev=3 (unknown) out of band BEFORE Client A submits stale rev=2!
  // Reopen modal while Client A still holds rev=2 (simulate before SSE arrives)
  approvalAlertBtn.dispatch("click");
  await flush(4);
  serverRev = 3;
  serverGrant = {
    cardId: "x", attempt: 1, dispatchId: "D-X1",
    readbackVerified: true, readbackState: "unknown", readbackSummary: "client B marked unknown",
    readbackRev: 3, used: false,
  };
  const snapBefore409 = snapshotCalls;
  elements.get("artifact-accept-readback-state").value = "confirmed_not_applied";
  elements.get("artifact-accept-readback-verified").checked = true;
  elements.get("artifact-accept-readback-summary").value = "stale client A submit";
  approvalModalConfirm.dispatch("click");
  await flush(12);

  // 409 MUST NOT auto-resend! Must have refreshed /api/snapshot and updated open modal to rev=3 (已记未知)
  assert.strictEqual(readbackPosts.length, 3, "409 MUST NOT auto-resend readback POST!");
  assert.strictEqual(readbackPosts[2].expectedReadbackRev, 2);
  assert.ok(snapshotCalls > snapBefore409, "409 MUST refresh /api/snapshot without full page reload!");
  assert.ok(!approvalModal.hidden, "Modal should remain open on 409 for explicit user confirmation");
  const cardSelAfter409 = elements.get("artifact-accept-card-id");
  assert.ok(cardSelAfter409.options[0].textContent.includes("已记未知"), "Modal MUST refresh to rev=3 已记未知 after 409, got: " + cardSelAfter409.options[0].textContent);

  // Close & reopen modal -> MUST still show rev=3 (stale local rev=2 MUST NOT come back!) and submitting sends expectedReadbackRev=3!
  approvalModalCancel.dispatch("click");
  await flush(4);
  approvalAlertBtn.dispatch("click");
  await flush(6);
  const cardSelReopen = elements.get("artifact-accept-card-id");
  assert.ok(cardSelReopen.options[0].textContent.includes("已记未知"), "Reopen MUST keep server rev=3, got: " + cardSelReopen.options[0].textContent);
  elements.get("artifact-accept-readback-state").value = "confirmed_not_applied";
  elements.get("artifact-accept-readback-verified").checked = true;
  elements.get("artifact-accept-readback-summary").value = "fresh rev3 submit";
  approvalModalConfirm.dispatch("click");
  await flush(8);
  assert.strictEqual(readbackPosts.length, 4);
  assert.strictEqual(readbackPosts[3].expectedReadbackRev, 3, "After 409 recovery, next submit MUST send rev=3, not stale rev=2!");

  // (c) Verify live SSE "controlled_op_readback" event listener is registered and updates state live!
  const rbListeners = esHandlers.get("controlled_op_readback") || [];
  assert.ok(rbListeners.length >= 1, "EventSource MUST subscribe to controlled_op_readback!");
  serverRev = 5;
  serverGrant = {
    cardId: "x", attempt: 1, dispatchId: "D-X1",
    readbackVerified: true, readbackState: "unknown", readbackSummary: "client B SSE rev5",
    readbackRev: 5, used: false,
  };
  rbListeners.forEach((fn) => fn({
    data: JSON.stringify({
      id: "ev-rb-5",
      seq: 5,
      kind: "controlled_op_readback",
      taskId: "TASK-R5-RB",
      projectId: "default",
      text: "回读已登记",
      meta: { ...serverGrant },
    }),
  }));
  await flush(8);
  approvalAlertBtn.dispatch("click");
  await flush(4);
  assert.ok(elements.get("artifact-accept-card-id").options[0].textContent.includes("已记未知"), "SSE controlled_op_readback MUST update readback state live!");

  console.log("R5_P1_1_VM_PASS");
  process.exit(0);
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", script, str(VENDOR / "workbench.js")],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"Node VM failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("R5_P1_1_VM_PASS", proc.stdout)

    def test_r5_p1_2_nested_spec_decisions_conflict_and_web_propose_blocking(self) -> None:
        """P1-2: CLI dryRun/dispatch and Web drafts/propose reject conflicting or non-list spec.decisions (400), and Web drafts/propose honors valid spec.decisions to actually block claiming."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r5_p12_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="R5P12", workspace_path=str(ws), project_id="proj-r5p12")
            runtime = LocalWorktreeRuntime()
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }
            sched = DispatchScheduler(store=store, runtime=runtime, data_root=root, quota_bridge=fast_qb, clis=clis)
            cli_tok = "d" * 64
            app = TeamUpApp(store=store, runtime=runtime, scheduler=sched, quota_bridge=QuotaAndModelBridge(), static_dir=VENDOR, port=0, cli_token=cli_tok, enable_local_lead_cli=False)
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            app.port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            base_url = f"http://127.0.0.1:{app.port}"
            dec_obj = {"decisionId": "d-block", "title": "Need Approval", "options": ["yes", "no"], "cardIds": ["c1"], "blocking": True}
            try:
                cli_h = {"X-TeamUp-CLI-Token": cli_tok}
                web_h = {"Origin": base_url, "Sec-Fetch-Site": "same-origin"}
                base_card = [{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}]

                # (a) CLI dryRun & create: conflicting spec.decisions=[d] + decisions=[] -> 400 conflicting_decisions
                for dry in (True, False):
                    st_conf, b_conf = _http_json(
                        base_url, "/api/cli/dispatch", method="POST", headers=cli_h,
                        body={
                            "projectId": "proj-r5p12", "dryRun": dry, "decisions": [],
                            "spec": {"title": "Conf", "artifactType": "consult", "cards": base_card, "decisions": [dec_obj]},
                        },
                    )
                    self.assertEqual(st_conf, 400, f"CLI dryRun={dry} must reject conflicting decisions: {b_conf}")
                    self.assertEqual(b_conf["code"], "conflicting_decisions")

                    # Non-list spec.decisions={d} + top-level decisions=[] -> 400 invalid_decisions
                    st_bad, b_bad = _http_json(
                        base_url, "/api/cli/dispatch", method="POST", headers=cli_h,
                        body={
                            "projectId": "proj-r5p12", "dryRun": dry, "decisions": [],
                            "spec": {"title": "BadNested", "artifactType": "consult", "cards": base_card, "decisions": dec_obj},
                        },
                    )
                    self.assertEqual(st_bad, 400, f"CLI dryRun={dry} must reject non-list spec.decisions: {b_bad}")
                    self.assertEqual(b_bad["code"], "invalid_decisions")

                # (b) Web /api/drafts/propose: non-list spec.decisions -> 400; conflicting -> 400; valid spec.decisions=[d] -> 200 AND blocks claim!
                st_w_bad, b_w_bad = _http_json(
                    base_url, "/api/drafts/propose", method="POST", headers=web_h,
                    body={
                        "projectId": "proj-r5p12", "title": "WBad", "scope": "s", "artifactType": "consult",
                        "plan": {"opencode": "Do work"},
                        "spec": {"artifactType": "consult", "cards": base_card, "decisions": dec_obj},
                    },
                )
                self.assertEqual(st_w_bad, 400)
                self.assertEqual(b_w_bad["code"], "invalid_decisions")

                st_w_conf, b_w_conf = _http_json(
                    base_url, "/api/drafts/propose", method="POST", headers=web_h,
                    body={
                        "projectId": "proj-r5p12", "title": "WConf", "scope": "s", "artifactType": "consult",
                        "decisions": [],
                        "plan": {"opencode": "Do work"},
                        "spec": {"artifactType": "consult", "cards": base_card, "decisions": [dec_obj]},
                    },
                )
                self.assertEqual(st_w_conf, 400)
                self.assertEqual(b_w_conf["code"], "conflicting_decisions")

                web_dec_obj = {"decisionId": "d-block", "title": "Need Approval", "options": ["yes", "no"], "cardIds": ["card-opencode"], "blocking": True}
                st_w_ok, b_w_ok = _http_json(
                    base_url, "/api/drafts/propose", method="POST", headers=web_h,
                    body={
                        "projectId": "proj-r5p12", "title": "WBlock", "scope": "s", "artifactType": "consult",
                        "approvalMode": "auto",
                        "plan": {"opencode": "Do work"},
                        "spec": {"artifactType": "consult", "decisions": [web_dec_obj]},
                    },
                )
                self.assertEqual(st_w_ok, 200, f"Web propose with valid spec.decisions should succeed: {b_w_ok}")
                ref_w = b_w_ok["taskRef"]
                # Verify decision is persisted AND blocks claiming!
                st_c, b_c = _http_json(base_url, f"/api/tasks/{ref_w}/conclusions", method="GET", headers=web_h)
                self.assertEqual(st_c, 200)
                self.assertEqual([d["decisionId"] for d in b_c.get("decisions", [])], ["d-block"])
                self.assertIsNone(store.claim_next_dispatch(available_roles=["opencode"]), "Blocking spec.decisions in Web propose MUST block claim_next_dispatch!")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_r5_p1_3_and_p2_3_partial_field_summary_conflict_summary_only_cost_and_decimal_micro_cost(self) -> None:
        """P1-3 & P2-3: Per-field input conflict not masked by missing cache_read; summary-only cost preserved without false conflict; Decimal micro-cost zero drift & relative conflict tolerance."""
        # (a) P2-3a: Micro-cost sequence [cum $0.000100, 5x incr $0.0000124, cum $0.000200] -> exact final delta 0.000038, total 0.000200!
        evs_micro = [
            {"type": "turn.completed", "call_id": "m0", "turn": 1, "is_cumulative": True, "usage": {"input_tokens": 100, "cached_input_tokens": 50, "cost_usd": 0.000100}},
            *[
                {"type": "turn.completed", "call_id": f"m{i}", "turn": i + 1, "is_cumulative": False, "usage": {"input_tokens": 10, "cached_input_tokens": 5, "cost_usd": 0.0000124}}
                for i in range(1, 6)
            ],
            {"type": "turn.completed", "call_id": "m6", "turn": 7, "is_cumulative": True, "usage": {"input_tokens": 200, "cached_input_tokens": 100, "cost_usd": 0.000200}},
        ]
        recs_micro = extract_usage_from_jsonl_events(evs_micro, role="codex", model="gpt-5-mini")
        self.assertEqual(len(recs_micro), 7)
        self.assertAlmostEqual(recs_micro[-1].cost_amount, 0.000038, places=9)
        self.assertTrue(all(r.precision == "exact" for r in recs_micro))

        with tempfile.TemporaryDirectory(prefix="teamup_s2_r5_p13_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            db = root / "teamup.sqlite3"
            store = TeamUpStore(db)
            store.create_project(name="R5P13", workspace_path=str(ws), project_id="proj-r5p13")

            def _make_accepted(title: str) -> str:
                d = store.create_run(
                    project_id="proj-r5p13", title=title, scope="s", lead_role="codex", base_commit="",
                    artifact_type="consult",
                    cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["codex"]}],
                )
                with store._tx() as (conn, _):
                    conn.execute("UPDATE runs SET status = 'accepted' WHERE task_ref = ?", (d["taskRef"],))
                return d["taskRef"]

            # Verify micro-cost ledger total is exact 0.0002 (NOT 0.000202!)
            ref_m = _make_accepted("MicroCost")
            for idx, r in enumerate(recs_micro, start=1):
                store.record_usage_call(
                    project_id="proj-r5p13", task_ref=ref_m, dispatch_id="D-MICRO", attempt=1, turn=1, call_id=f"r1:t{idx}:{r.call_id}",
                    role="codex", model="gpt-5-mini", purpose="implement",
                    input_tokens=r.input_tokens, cache_read_tokens=r.cache_read_tokens, input_includes_cache=True,
                    granularity="call", source="cli_jsonl", precision=r.precision,
                    cost_amount=r.cost_amount, cost_currency="USD", forward_bytes=64,
                )
            led_m = build_usage_ledger(db, task_ref=ref_m)
            self.assertEqual(led_m["collaborationCost"]["costByCurrency"], {"USD": 0.0002})
            self.assertTrue(led_m["collaborationCost"]["costComplete"])

            # (b) P1-3a: Call A (in=100, cr=90, $0.10) + Call B (in=500, cr=None, $0.10, precision="unknown") + summary (in=100, cr=90, $0.20) -> MUST flag input conflict!
            ref_a = _make_accepted("PartialFieldConflict")
            store.record_usage_call(
                project_id="proj-r5p13", task_ref=ref_a, dispatch_id="D-PF", attempt=1, turn=1, call_id="r1:t1:a",
                role="codex", model="gpt-5", purpose="implement",
                input_tokens=100, cache_read_tokens=90, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.10, cost_currency="USD", forward_bytes=128,
            )
            store.record_usage_call(
                project_id="proj-r5p13", task_ref=ref_a, dispatch_id="D-PF", attempt=1, turn=1, call_id="r1:t2:b",
                role="codex", model="gpt-5", purpose="implement",
                input_tokens=500, cache_read_tokens=None, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="unknown", unknown_reason="cache_read_not_reported",
                cost_amount=0.10, cost_currency="USD", forward_bytes=128,
            )
            store.record_usage_call(
                project_id="proj-r5p13", task_ref=ref_a, dispatch_id="D-PF", attempt=1, turn=1, call_id="r1:t1:session-summary",
                role="codex", model="gpt-5", purpose="implement",
                input_tokens=100, cache_read_tokens=90, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.20, cost_currency="USD", forward_bytes=None,
            )
            led_a = build_usage_ledger(db, task_ref=ref_a)
            self.assertEqual(led_a["collaborationCost"]["summaryConflicts"], 1)
            self.assertFalse(led_a["collaborationCost"]["costComplete"])
            self.assertIsNone(led_a["collaborationCost"]["costPerQualifiedDelivery"])
            self.assertEqual(led_a["collaborationCost"]["costPerQualifiedDeliveryReason"], "session_summary_mismatch")

            # (c) P1-3b: Per-call rows only report tokens (cost_amount=None), session_summary reports $0.90 -> NO false conflict, $0.90 preserved ONCE, incomplete_cost_coverage!
            ref_b = _make_accepted("SummaryOnlyCost")
            store.record_usage_call(
                project_id="proj-r5p13", task_ref=ref_b, dispatch_id="D-SOC", attempt=1, turn=1, call_id="r1:t1:a",
                role="opencode", model="ds", purpose="implement",
                input_tokens=200, cache_read_tokens=100, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=None, cost_currency="", forward_bytes=256,
            )
            store.record_usage_call(
                project_id="proj-r5p13", task_ref=ref_b, dispatch_id="D-SOC", attempt=1, turn=1, call_id="r1:t1:session-summary",
                role="opencode", model="ds", purpose="implement",
                input_tokens=200, cache_read_tokens=100, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.90, cost_currency="USD", forward_bytes=None,
            )
            led_b = build_usage_ledger(db, task_ref=ref_b)
            self.assertEqual(led_b["collaborationCost"]["summaryConflicts"], 0, "Missing per-call cost MUST NOT be misclassified as summaryConflicts!")
            self.assertEqual(led_b["collaborationCost"]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(led_b["collaborationCost"]["costMissingCalls"], 1)
            self.assertFalse(led_b["collaborationCost"]["costComplete"])
            self.assertEqual(led_b["collaborationCost"]["costPerQualifiedDeliveryReason"], "incomplete_cost_coverage")

            # (d) P2-3b: Micro-cost 9x conflict ($0.000010 per-call vs $0.000090 summary) MUST be caught!
            ref_c = _make_accepted("MicroConflict")
            store.record_usage_call(
                project_id="proj-r5p13", task_ref=ref_c, dispatch_id="D-MC", attempt=1, turn=1, call_id="r1:t1:a",
                role="codex", model="gpt-5-mini", purpose="implement",
                input_tokens=50, cache_read_tokens=10, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.000010, cost_currency="USD", forward_bytes=64,
            )
            store.record_usage_call(
                project_id="proj-r5p13", task_ref=ref_c, dispatch_id="D-MC", attempt=1, turn=1, call_id="r1:t1:session-summary",
                role="codex", model="gpt-5-mini", purpose="implement",
                input_tokens=50, cache_read_tokens=10, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.000090, cost_currency="USD", forward_bytes=None,
            )
            led_c = build_usage_ledger(db, task_ref=ref_c)
            self.assertEqual(led_c["collaborationCost"]["summaryConflicts"], 1, "9x micro-cost mismatch ($0.000010 vs $0.000090) MUST be caught!")
            self.assertFalse(led_c["collaborationCost"]["costComplete"])
            self.assertIsNone(led_c["collaborationCost"]["costPerQualifiedDelivery"])
            self.assertEqual(led_c["collaborationCost"]["costPerQualifiedDeliveryReason"], "session_summary_mismatch")

    def test_r5_p2_1_first_readback_nonzero_expected_rev_rejected_409(self) -> None:
        """P2-1: On fresh x:1 (cur_rev == 0), expectedReadbackRev=99 MUST fail 409 readback_stale_version without creating a grant; omitted/0 succeeds."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r5_p21_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            store.create_project(name="R5P21", workspace_path=str(ws), project_id="proj-r5p21")
            runtime = LocalWorktreeRuntime()
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }
            sched = DispatchScheduler(store=store, runtime=runtime, data_root=root, quota_bridge=fast_qb, clis=clis)
            app = TeamUpApp(store=store, runtime=runtime, scheduler=sched, quota_bridge=QuotaAndModelBridge(), static_dir=VENDOR, port=0, enable_local_lead_cli=False)
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            app.port = httpd.server_address[1]
            th = threading.Thread(target=httpd.serve_forever, daemon=True)
            th.start()
            base_url = f"http://127.0.0.1:{app.port}"
            headers = {"Origin": base_url, "Sec-Fetch-Site": "same-origin"}
            try:
                d = store.create_run(
                    project_id="proj-r5p21", title="Fresh Rev99", scope="s", lead_role="codex", base_commit="",
                    artifact_type="controlled_op",
                    cards=[{"cardId": "x", "title": "Op X", "summary": "S", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 2}],
                )
                ref = d["taskRef"]
                j1 = store.claim_next_dispatch(available_roles=["opencode"])
                assert j1 is not None
                store.finish_dispatch(j1["dispatchId"], passed=False, exit_code=1, reason_code="headless_cli_failed", summary="fail", commit_sha="", stats={})

                st_bad, b_bad = _http_json(
                    base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers,
                    body={
                        "projectId": "proj-r5p21", "cardId": "x", "attempt": 1, "dispatchId": j1["dispatchId"],
                        "expectedReadbackRev": 99, "readbackVerified": True, "readbackState": "confirmed_not_applied", "readbackSummary": "wrong rev",
                    },
                )
                self.assertEqual(st_bad, 409)
                self.assertEqual(b_bad["code"], "readback_stale_version")
                self.assertEqual(store.get_run_detail(ref).get("readbackGrants") or {}, {})
                with self.assertRaises(StoreError) as cm:
                    store.retry_card(ref, card_id="x")
                self.assertEqual(cm.exception.code, "readback_required_before_retry")

                # Explicit expectedReadbackRev=0 succeeds!
                st_ok, b_ok = _http_json(
                    base_url, f"/api/tasks/{ref}/readback", method="POST", headers=headers,
                    body={
                        "projectId": "proj-r5p21", "cardId": "x", "attempt": 1, "dispatchId": j1["dispatchId"],
                        "expectedReadbackRev": 0, "readbackVerified": True, "readbackState": "confirmed_not_applied", "readbackSummary": "rev 0 ok",
                    },
                )
                self.assertEqual(st_ok, 200)
                self.assertEqual(b_ok["readback"]["readbackRev"], 1)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_r5_p2_2_all_12_verify_commands_delivered_in_real_subprocess_argv(self) -> None:
        """P2-2: Code card with 12 valid verify commands delivers ALL 12 commands verbatim to the worker subprocess argv (no [:6] truncation)."""
        from teamupd.adapters import AdapterCapabilities, CliAdapter
        from teamupd.workers import build_worker_prompt_sections, run_worker_cli

        with tempfile.TemporaryDirectory(prefix="teamup_s2_r5_p22_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            dump_script = root / "dump_argv_12.py"
            dump_out = root / "captured_12.json"
            dump_script.write_text(
                "import json, sys\n"
                f"open(r'{dump_out}', 'w', encoding='utf-8').write(json.dumps(sys.argv[1:], ensure_ascii=False))\n"
                "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'cached_input_tokens': 5}}))\n",
                encoding="utf-8",
            )

            class _Rec12Adapter(CliAdapter):
                role = "opencode"
                label = "Rec12"
                capabilities = AdapterCapabilities(worker=True, stall_timeout_sec=30)

                def build_argv(self, cli, *, workspace, prompt, model=None, effort=None, resume_session_id="", timeout_seconds=1200):
                    return [sys.executable, str(dump_script), "--prompt", prompt]

                def parse_output(self, raw_stdout: bytes):
                    return True, "sess-12", "m12", "ok"

                def is_terminal_event(self, event: dict[str, Any]) -> bool:
                    return event.get("type") == "turn.completed"

            cmds_12 = [f"python -m unittest tests.test_case_{i:02d}" for i in range(1, 13)]
            sec = build_worker_prompt_sections(
                task_ref="TASK-V12", card_id="c1", card_title="TwelveCmds", card_summary="Verify all 12 commands reach argv",
                workspace=ws, exclusive_paths=["src/app.py"], verify_commands=cmds_12,
            )
            cli_rec = HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable)
            out = run_worker_cli(cli_rec, workspace=ws, prompt=sec.render(), timeout_seconds=30, adapter=_Rec12Adapter(), prompt_sections=sec)
            self.assertTrue(out.completed, f"Subprocess failed: {out}")
            real_prompt = json.loads(dump_out.read_text(encoding="utf-8"))[-1]
            for cmd in cmds_12:
                self.assertIn(cmd, real_prompt, f"Verify command truncated from worker argv: {cmd}")


class TestU1Slice2CodexR6Regressions(unittest.TestCase):
    """Targeted regression tests for Codex R5 P1: partial per-call cost + same-round summary top-up matrix & dedupe."""

    def test_r6_p1_partial_call_cost_summary_matrix_dedupe_and_three_subtotals(self) -> None:
        """Codex R5 matrix: (None/None, 0.10/None, 0/None, 0.10/0.80, 1.00/None) + duplicate summary dedupe + reverse row order + worker/scheduler path; verifies costByCurrency, byRole, byPurpose consistency and no per-call fabrication."""
        with tempfile.TemporaryDirectory(prefix="teamup_s2_r6_p1_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            db = root / "teamup.sqlite3"
            store = TeamUpStore(db)
            store.create_project(name="R6P1", workspace_path=str(ws), project_id="proj-r6p1")

            def _make_accepted(title: str) -> str:
                d = store.create_run(
                    project_id="proj-r6p1", title=title, scope="s", lead_role="codex", base_commit="",
                    artifact_type="consult",
                    cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                )
                with store._tx() as (conn, _):
                    conn.execute("UPDATE runs SET status = 'accepted' WHERE task_ref = ?", (d["taskRef"],))
                return d["taskRef"]

            # Exact 5-row matrix from Codex R5 review (each call: in=100, cr=90; summary: in=200, cr=180, USD 0.90)
            matrix = [
                # (name, cost_a, cost_b, exp_usd, exp_conflicts, exp_complete, exp_unit, exp_missing)
                ("both_missing", None, None, 0.9, 0, False, None, 2),
                ("partial_010_missing", 0.10, None, 0.9, 0, False, None, 1),
                ("partial_000_missing", 0.0, None, 0.9, 0, False, None, 1),
                ("both_reported_010_080", 0.10, 0.80, 0.9, 0, True, 0.9, 0),
                ("conflict_100_missing", 1.00, None, 1.0, 1, False, None, 1),
            ]

            for name, cost_a, cost_b, exp_usd, exp_conflicts, exp_complete, exp_unit, exp_missing in matrix:
                ref = _make_accepted(f"Matrix-{name}")
                did = f"D-{name}"
                store.record_usage_call(
                    project_id="proj-r6p1", task_ref=ref, dispatch_id=did, attempt=1, turn=1, call_id="r1:t1:a",
                    role="opencode", model="ds", purpose="implement",
                    input_tokens=100, cache_read_tokens=90, input_includes_cache=True,
                    granularity="call", source="cli_jsonl", precision="exact",
                    cost_amount=cost_a, cost_currency="USD" if cost_a is not None else "", forward_bytes=128,
                )
                store.record_usage_call(
                    project_id="proj-r6p1", task_ref=ref, dispatch_id=did, attempt=1, turn=1, call_id="r1:t2:b",
                    role="opencode", model="ds", purpose="implement",
                    input_tokens=100, cache_read_tokens=90, input_includes_cache=True,
                    granularity="call", source="cli_jsonl", precision="exact",
                    cost_amount=cost_b, cost_currency="USD" if cost_b is not None else "", forward_bytes=128,
                )
                store.record_usage_call(
                    project_id="proj-r6p1", task_ref=ref, dispatch_id=did, attempt=1, turn=1, call_id="r1:t1:session-summary",
                    role="opencode", model="ds", purpose="implement",
                    input_tokens=200, cache_read_tokens=180, input_includes_cache=True,
                    granularity="session_summary", source="session_summary", precision="summary_only",
                    cost_amount=0.90, cost_currency="USD", forward_bytes=None,
                )
                led = build_usage_ledger(db, task_ref=ref)
                cc = led["collaborationCost"]
                self.assertEqual(cc["costByCurrency"], {"USD": exp_usd}, f"{name} total costByCurrency mismatch: {cc}")
                self.assertEqual(cc["byRole"][0]["costByCurrency"], {"USD": exp_usd}, f"{name} byRole mismatch: {cc['byRole']}")
                self.assertEqual(cc["byPurpose"][0]["costByCurrency"], {"USD": exp_usd}, f"{name} byPurpose mismatch: {cc['byPurpose']}")
                self.assertEqual(cc["summaryConflicts"], exp_conflicts, f"{name} summaryConflicts mismatch")
                self.assertEqual(cc["costComplete"], exp_complete, f"{name} costComplete mismatch")
                self.assertEqual(cc["costPerQualifiedDelivery"], exp_unit, f"{name} costPerQualifiedDelivery mismatch")
                self.assertEqual(cc["costMissingCalls"], exp_missing, f"{name} costMissingCalls mismatch")
                # Ensure summary cost was NEVER fabricated/allocated onto Call B when Call B had cost=None
                if cost_b is None:
                    call_b_row = next(c for c in led["calls"] if c["callId"] == "r1:t2:b")
                    self.assertIsNone(call_b_row["costAmount"], f"{name} MUST NOT allocate summary cost onto Call B!")

            # Duplicate identical summary dedupe on partial (0.10 / None) + summary-before-calls row order!
            ref_dup = _make_accepted("DupSummaryAndOrder")
            # Insert summary FIRST, then Call A (0.10), then Call B (None), then duplicate identical summary (0.90)
            store.record_usage_call(
                project_id="proj-r6p1", task_ref=ref_dup, dispatch_id="D-DUP", attempt=1, turn=1, call_id="r1:t0:sum1",
                role="opencode", model="ds", purpose="implement",
                input_tokens=200, cache_read_tokens=180, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.90, cost_currency="USD", forward_bytes=None,
            )
            store.record_usage_call(
                project_id="proj-r6p1", task_ref=ref_dup, dispatch_id="D-DUP", attempt=1, turn=1, call_id="r1:t1:a",
                role="opencode", model="ds", purpose="implement",
                input_tokens=100, cache_read_tokens=90, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.10, cost_currency="USD", forward_bytes=128,
            )
            store.record_usage_call(
                project_id="proj-r6p1", task_ref=ref_dup, dispatch_id="D-DUP", attempt=1, turn=1, call_id="r1:t2:b",
                role="opencode", model="ds", purpose="implement",
                input_tokens=100, cache_read_tokens=90, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=None, cost_currency="", forward_bytes=128,
            )
            store.record_usage_call(
                project_id="proj-r6p1", task_ref=ref_dup, dispatch_id="D-DUP", attempt=1, turn=1, call_id="r1:t3:sum2",
                role="opencode", model="ds", purpose="implement",
                input_tokens=200, cache_read_tokens=180, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.90, cost_currency="USD", forward_bytes=None,
            )
            led_dup = build_usage_ledger(db, task_ref=ref_dup)
            cc_dup = led_dup["collaborationCost"]
            self.assertEqual(cc_dup["costByCurrency"], {"USD": 0.9}, "Duplicate summary MUST NOT double-count top-up!")
            self.assertEqual(cc_dup["byRole"][0]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(cc_dup["byPurpose"][0]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(cc_dup["summaryConflicts"], 0)
            self.assertEqual(cc_dup["costMissingCalls"], 1)
            self.assertFalse(cc_dup["costComplete"])
            self.assertIsNone(cc_dup["costPerQualifiedDelivery"])
            self.assertEqual(cc_dup["costPerQualifiedDeliveryReason"], "incomplete_cost_coverage")

            # Conflicting second summary (0.90 then 0.95) on partial (0.10 / None) -> flags conflict!
            ref_dconf = _make_accepted("DupSummaryConflict")
            store.record_usage_call(
                project_id="proj-r6p1", task_ref=ref_dconf, dispatch_id="D-DCONF", attempt=1, turn=1, call_id="r1:t1:a",
                role="opencode", model="ds", purpose="implement",
                input_tokens=100, cache_read_tokens=90, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=0.10, cost_currency="USD", forward_bytes=128,
            )
            store.record_usage_call(
                project_id="proj-r6p1", task_ref=ref_dconf, dispatch_id="D-DCONF", attempt=1, turn=1, call_id="r1:t2:b",
                role="opencode", model="ds", purpose="implement",
                input_tokens=100, cache_read_tokens=90, input_includes_cache=True,
                granularity="call", source="cli_jsonl", precision="exact",
                cost_amount=None, cost_currency="", forward_bytes=128,
            )
            store.record_usage_call(
                project_id="proj-r6p1", task_ref=ref_dconf, dispatch_id="D-DCONF", attempt=1, turn=1, call_id="r1:t3:sum1",
                role="opencode", model="ds", purpose="implement",
                input_tokens=200, cache_read_tokens=180, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.90, cost_currency="USD", forward_bytes=None,
            )
            store.record_usage_call(
                project_id="proj-r6p1", task_ref=ref_dconf, dispatch_id="D-DCONF", attempt=1, turn=1, call_id="r1:t4:sum2",
                role="opencode", model="ds", purpose="implement",
                input_tokens=200, cache_read_tokens=180, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.95, cost_currency="USD", forward_bytes=None,
            )
            led_dc = build_usage_ledger(db, task_ref=ref_dconf)
            self.assertEqual(led_dc["collaborationCost"]["summaryConflicts"], 1)
            # Conflicting sibling summaries (0.90 vs 0.95) MUST veto summary top-up deterministically -> falls back to verified per-call sum (0.10)!
            self.assertEqual(led_dc["collaborationCost"]["costByCurrency"], {"USD": 0.1})
            self.assertEqual(led_dc["collaborationCost"]["byRole"][0]["costByCurrency"], {"USD": 0.1})
            self.assertEqual(led_dc["collaborationCost"]["byPurpose"][0]["costByCurrency"], {"USD": 0.1})
            self.assertFalse(led_dc["collaborationCost"]["costComplete"])
            self.assertIsNone(led_dc["collaborationCost"]["costPerQualifiedDelivery"])
            self.assertEqual(led_dc["collaborationCost"]["costPerQualifiedDeliveryReason"], "session_summary_mismatch")

            # Cross-verify via real extract_usage_from_jsonl_events + DispatchScheduler ingestion
            evs_partial = [
                {"type": "turn.completed", "call_id": "a", "turn": 1, "is_cumulative": False, "usage": {"input_tokens": 100, "cached_input_tokens": 90, "cost_usd": 0.10}},
                {"type": "turn.completed", "call_id": "b", "turn": 2, "is_cumulative": False, "usage": {"input_tokens": 100, "cached_input_tokens": 90}},
                {"type": "result", "usage": {"input_tokens": 200, "cached_input_tokens": 180}, "total_cost_usd": 0.90},
            ]
            recs_partial = extract_usage_from_jsonl_events(evs_partial, role="opencode", model="ds", forward_bytes=256)
            d_sch = store.create_run(
                project_id="proj-r6p1", title="SchedPartialCost", scope="s", lead_role="codex", base_commit="",
                artifact_type="consult",
                cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                approval_mode="auto",
            )
            fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
            clis = {
                "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                "opencode": HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable),
            }
            sched = DispatchScheduler(
                store=store, runtime=LocalWorktreeRuntime(), data_root=root, quota_bridge=fast_qb, clis=clis,
                worker_runner=lambda cli, **kw: WorkerRunOutcome(completed=True, exit_code=0, reason_code="completed", summary="ok", usage_records=recs_partial, forward_bytes=256),
            )
            sched.start()
            try:
                deadline = time.time() + 6.0
                while time.time() < deadline:
                    rn = store.get_run_detail(d_sch["taskRef"])
                    if rn and rn["status"] == "ready_to_accept":
                        break
                    time.sleep(0.05)
            finally:
                sched.stop()
            store.record_artifact_acceptance(d_sch["taskRef"], project_id="proj-r6p1", evidence={"conclusion": "done"})
            led_sch = build_usage_ledger(db, task_ref=d_sch["taskRef"])
            cc_sch = led_sch["collaborationCost"]
            self.assertEqual(cc_sch["costByCurrency"], {"USD": 0.9})
            self.assertEqual(cc_sch["byRole"][0]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(cc_sch["byPurpose"][0]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(cc_sch["summaryConflicts"], 0)
            self.assertEqual(cc_sch["costMissingCalls"], 1)
            self.assertFalse(cc_sch["costComplete"])
            self.assertIsNone(cc_sch["costPerQualifiedDelivery"])
            self.assertEqual(cc_sch["costPerQualifiedDeliveryReason"], "incomplete_cost_coverage")


class TestU1Slice2CodexR7Regressions(unittest.TestCase):
    """Targeted regression tests for Codex R6 P1: pure-summary same-round dedupe, conflict exclusion, order independence, cross-round/empty-dispatch preservation, and real subprocess OpenCodeAdapter path."""

    def test_r7_p1_pure_summary_same_round_dedupe_conflict_reverse_order_cross_round_and_subprocess(self) -> None:
        """Pure-summary rounds with dispatch identity deduplicate identical summaries (0.90+0.90->0.90), exclude conflicting rounds (0.90+0.95 & 0.95+0.90 -> {} + conflicts=1), preserve cross-round/empty-dispatch independence, and match via real OpenCodeAdapter subprocess."""
        from teamupd.adapters.opencode import OpenCodeAdapter
        from teamupd.workers import run_worker_cli

        with tempfile.TemporaryDirectory(prefix="teamup_s2_r7_p1_") as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            db = root / "teamup.sqlite3"
            store = TeamUpStore(db)
            store.create_project(name="R7P1", workspace_path=str(ws), project_id="proj-r7p1")

            def _make_accepted(title: str) -> str:
                d = store.create_run(
                    project_id="proj-r7p1", title=title, scope="s", lead_role="codex", base_commit="",
                    artifact_type="consult",
                    cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                )
                with store._tx() as (conn, _):
                    conn.execute("UPDATE runs SET status = 'accepted' WHERE task_ref = ?", (d["taskRef"],))
                return d["taskRef"]

            # 1) Single pure summary (0.90)
            ref1 = _make_accepted("PureSingle")
            store.record_usage_call(
                project_id="proj-r7p1", task_ref=ref1, dispatch_id="D-P1", attempt=1, turn=1, call_id="r1:t1:sum1",
                role="opencode", model="ds", purpose="implement",
                input_tokens=200, cache_read_tokens=180, input_includes_cache=True,
                granularity="session_summary", source="session_summary", precision="summary_only",
                cost_amount=0.90, cost_currency="USD", forward_bytes=512,
            )
            led1 = build_usage_ledger(db, task_ref=ref1)
            self.assertEqual(led1["collaborationCost"]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(led1["collaborationCost"]["byRole"][0]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(led1["collaborationCost"]["byPurpose"][0]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(led1["collaborationCost"]["totalForwardBytes"], 512)
            self.assertEqual(led1["collaborationCost"]["summaryConflicts"], 0)
            self.assertIsNone(led1["collaborationCost"]["costPerQualifiedDelivery"])

            # 2) Duplicate identical pure summaries (0.90 + 0.90) -> 0.90 (NOT 1.80), forwardBytes not doubled, both rows preserved in calls
            ref2 = _make_accepted("PureDup")
            for cid in ("r1:t1:sum1", "r1:t1:sum2"):
                store.record_usage_call(
                    project_id="proj-r7p1", task_ref=ref2, dispatch_id="D-P2", attempt=1, turn=1, call_id=cid,
                    role="opencode", model="ds", purpose="implement",
                    input_tokens=200, cache_read_tokens=180, input_includes_cache=True,
                    granularity="session_summary", source="session_summary", precision="summary_only",
                    cost_amount=0.90, cost_currency="USD", forward_bytes=512,
                )
            led2 = build_usage_ledger(db, task_ref=ref2)
            self.assertEqual(led2["collaborationCost"]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(led2["collaborationCost"]["byRole"][0]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(led2["collaborationCost"]["byPurpose"][0]["costByCurrency"], {"USD": 0.9})
            self.assertEqual(led2["collaborationCost"]["totalForwardBytes"], 512)
            self.assertEqual(led2["collaborationCost"]["summaryConflicts"], 0)
            self.assertEqual(len(led2["calls"]), 2)
            self.assertIsNone(led2["collaborationCost"]["costPerQualifiedDelivery"])

            # 3) Conflicting pure summaries in BOTH orders (0.90->0.95 AND 0.95->0.90) -> {} excluded, conflicts=1, original receipts retained
            for label, seq in (("asc", (0.90, 0.95)), ("desc", (0.95, 0.90))):
                ref_c = _make_accepted(f"PureConflict-{label}")
                for idx, amt in enumerate(seq, start=1):
                    store.record_usage_call(
                        project_id="proj-r7p1", task_ref=ref_c, dispatch_id=f"D-PC-{label}", attempt=1, turn=1, call_id=f"r1:t1:sum{idx}",
                        role="opencode", model="ds", purpose="implement",
                        input_tokens=200, cache_read_tokens=180, input_includes_cache=True,
                        granularity="session_summary", source="session_summary", precision="summary_only",
                        cost_amount=amt, cost_currency="USD", forward_bytes=512 if idx == 1 else 0,
                    )
                led_c = build_usage_ledger(db, task_ref=ref_c)
                self.assertEqual(led_c["collaborationCost"]["costByCurrency"], {}, f"{label} MUST exclude untrusted round cost")
                self.assertEqual(led_c["collaborationCost"]["byRole"][0]["costByCurrency"], {})
                self.assertEqual(led_c["collaborationCost"]["byPurpose"][0]["costByCurrency"], {})
                self.assertEqual(led_c["collaborationCost"]["summaryConflicts"], 1)
                self.assertEqual(led_c["collaborationCost"]["costPerQualifiedDeliveryReason"], "session_summary_mismatch")
                self.assertEqual(len(led_c["calls"]), 2)

            # 4) Cross-dispatch & cross-rework-round independence (D1 turn1 + D1 turn2 rework + D2 turn1 -> 1.80)
            ref_x = _make_accepted("PureCrossRound")
            for did, trn, purp, amt in (
                ("D-X1", 1, "implement", 0.90),
                ("D-X1", 2, "rework", 0.40),
                ("D-X2", 1, "implement", 0.50),
            ):
                store.record_usage_call(
                    project_id="proj-r7p1", task_ref=ref_x, dispatch_id=did, attempt=1, turn=trn, call_id=f"r{trn}:t1:sum",
                    role="opencode", model="ds", purpose=purp,
                    input_tokens=200, cache_read_tokens=180, input_includes_cache=True,
                    granularity="session_summary", source="session_summary", precision="summary_only",
                    cost_amount=amt, cost_currency="USD", forward_bytes=256,
                )
            led_x = build_usage_ledger(db, task_ref=ref_x)
            self.assertEqual(led_x["collaborationCost"]["costByCurrency"], {"USD": 1.8})
            self.assertEqual(led_x["collaborationCost"]["byRole"][0]["costByCurrency"], {"USD": 1.8})
            self.assertEqual(led_x["collaborationCost"]["totalForwardBytes"], 768)
            self.assertEqual(led_x["collaborationCost"]["summaryConflicts"], 0)

            # 5) Empty dispatch_id stays independent (NEVER merged across unrelated records)
            ref_e = _make_accepted("PureNoDispatchId")
            for cid, amt in (("anon-1", 0.30), ("anon-2", 0.40)):
                store.record_usage_call(
                    project_id="proj-r7p1", task_ref=ref_e, dispatch_id="", attempt=0, turn=1, call_id=cid,
                    role="opencode", model="ds", purpose="implement",
                    input_tokens=100, cache_read_tokens=50, input_includes_cache=True,
                    granularity="session_summary", source="session_summary", precision="summary_only",
                    cost_amount=amt, cost_currency="USD", forward_bytes=128,
                )
            led_e = build_usage_ledger(db, task_ref=ref_e)
            self.assertEqual(led_e["collaborationCost"]["costByCurrency"], {"USD": 0.7})
            self.assertEqual(led_e["collaborationCost"]["summaryConflicts"], 0)

            # 6) Exact Codex R6 subprocess reproduction: OpenCodeAdapter + run_worker_cli + DispatchScheduler
            for mode_name, cost2, exp_costs, exp_conf in (
                ("dup_090", 0.90, {"USD": 0.9}, 0),
                ("conf_095", 0.95, {}, 1),
            ):
                emit_py = root / f"emit_{mode_name}.py"
                emit_py.write_text(
                    "import json\n"
                    "lines = [\n"
                    "  {'type':'text','session_id':'single','part':{'text':'done'}},\n"
                    "  {'type':'session.summary','call_id':'sum1','session_id':'single','usage':{'input_tokens':200,'cached_input_tokens':180},'total_cost_usd':0.90},\n"
                    f"  {{'type':'result','num_turns':2,'call_id':'sum2','session_id':'single','usage':{{'input_tokens':200,'cached_input_tokens':180}},'total_cost_usd':{cost2}}},\n"
                    "  {'type':'session.idle','session_id':'single'},\n"
                    "]\n"
                    "for ln in lines:\n"
                    "    print(json.dumps(ln), flush=True)\n",
                    encoding="utf-8",
                )

                class _LocalOpenCodeAdapter(OpenCodeAdapter):
                    def build_argv(self, cli, *, workspace, prompt, model=None, effort=None, resume_session_id="", timeout_seconds=1200):
                        return [sys.executable, str(emit_py)]

                cli_oc = HostCliInfo(role="opencode", configured=True, status="ready", exe=sys.executable)
                w_out = run_worker_cli(cli_oc, workspace=ws, prompt="ping", timeout_seconds=30, adapter=_LocalOpenCodeAdapter())
                self.assertTrue(w_out.completed, f"Subprocess failed ({mode_name}): {w_out}")
                self.assertEqual(len(w_out.usage_records), 2)

                d_sub = store.create_run(
                    project_id="proj-r7p1", title=f"Subproc-{mode_name}", scope="s", lead_role="codex", base_commit="",
                    artifact_type="consult",
                    cards=[{"cardId": "c1", "title": "C1", "summary": "S", "paths": [], "eligibleRoles": ["opencode"]}],
                    approval_mode="auto",
                )
                fast_qb = type("_FastQB", (), {"role_quota_score": lambda self, _r: 50.0})()
                clis = {
                    "codex": HostCliInfo(role="codex", configured=True, status="ready", exe=sys.executable),
                    "opencode": cli_oc,
                }
                sched = DispatchScheduler(
                    store=store, runtime=LocalWorktreeRuntime(), data_root=root, quota_bridge=fast_qb, clis=clis,
                    worker_runner=lambda cli, **kw: w_out,
                )
                sched.start()
                try:
                    deadline = time.time() + 6.0
                    while time.time() < deadline:
                        rn = store.get_run_detail(d_sub["taskRef"])
                        if rn and rn["status"] == "ready_to_accept":
                            break
                        time.sleep(0.05)
                finally:
                    sched.stop()
                store.record_artifact_acceptance(d_sub["taskRef"], project_id="proj-r7p1", evidence={"conclusion": "done"})
                led_sub = build_usage_ledger(db, task_ref=d_sub["taskRef"])
                cc_sub = led_sub["collaborationCost"]
                self.assertEqual(cc_sub["costByCurrency"], exp_costs, f"{mode_name} total mismatch: {cc_sub}")
                self.assertEqual(cc_sub["byRole"][0]["costByCurrency"], exp_costs, f"{mode_name} byRole mismatch")
                self.assertEqual(cc_sub["byPurpose"][0]["costByCurrency"], exp_costs, f"{mode_name} byPurpose mismatch")
                self.assertEqual(cc_sub["summaryConflicts"], exp_conf, f"{mode_name} conflict mismatch")
                self.assertIsNone(cc_sub["costPerQualifiedDelivery"])


if __name__ == "__main__":
    unittest.main()
