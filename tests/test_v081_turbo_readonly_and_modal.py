"""Murphy's-law regression tests for Team Up v0.8.1 (readonly turbo auto-accept & persisted modal dismissal)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import MagicMock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from teamupd import DEPLOYMENT_ID, VERSION
from teamupd.scheduler import DispatchScheduler
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome


class TurboReadonlyAutoAcceptTests(unittest.TestCase):
    def test_version_bumped_to_081(self) -> None:
        self.assertEqual(VERSION, "0.8.1")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V081-LOCAL")

    def _run_cards(
        self,
        *,
        artifact_type: str,
        approval_mode: str,
        cards: list[dict],
        outcomes_by_card: dict[str, WorkerRunOutcome],
        spec: dict | None = None,
        artifact_spec: dict | None = None,
    ) -> tuple[dict, list[dict]]:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            proj = store.create_project(name="v081", workspace_path=str(ws), project_id="proj-v081")
            pid = proj.get("projectId") or "proj-v081"
            run = store.create_run(
                project_id=pid,
                title="v081 readonly test",
                scope="",
                lead_role="codex",
                base_commit="",
                artifact_type=artifact_type,
                approval_mode=approval_mode,
                spec=spec or {},
                artifact_spec=artifact_spec or {},
                cards=cards,
            )
            cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
            sched = DispatchScheduler(
                store=store,
                runtime=MagicMock(),
                data_root=root,
                clis={"opencode": cli},
                worker_runner=lambda *_a, **_kw: WorkerRunOutcome(completed=True, summary="default"),
            )
            while True:
                job = store.claim_next_dispatch(available_roles={"opencode"})
                if job is None:
                    break
                cid = job["cardId"]
                outcome = outcomes_by_card[cid]
                sched._worker_runner = lambda *_a, _o=outcome, **_kw: _o
                sched._execute_job(job, threading.Event(), cli_snap=cli)
            detail = store.get_run_detail(run["taskRef"])
            conn = store._connect()
            try:
                evs = [
                    dict(r) for r in conn.execute(
                        "SELECT kind, text, meta_json FROM events WHERE task_ref = ? ORDER BY seq ASC",
                        (run["taskRef"],),
                    ).fetchall()
                ]
            finally:
                conn.close()
            return detail, evs

    def test_consult_turbo_single_and_multi_card_auto_accept(self) -> None:
        detail1, evs1 = self._run_cards(
            artifact_type="consult",
            approval_mode="turbo",
            cards=[{"cardId": "c1", "title": "审查", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
            outcomes_by_card={
                "c1": WorkerRunOutcome(completed=True, exit_code=0, summary="结论：无阻塞问题。", elapsed_sec=5.0),
            },
        )
        self.assertEqual(detail1["status"], "accepted")
        self.assertTrue(any(e["kind"] == "artifact_accepted" for e in evs1))
        self.assertEqual(detail1["artifactAcceptance"]["preview"]["conclusion"], "结论：无阻塞问题。")

        detail2, evs2 = self._run_cards(
            artifact_type="consult",
            approval_mode="turbo",
            cards=[
                {"cardId": "c1", "title": "审查A", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]},
                {"cardId": "c2", "title": "审查B", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]},
            ],
            outcomes_by_card={
                "c1": WorkerRunOutcome(completed=True, exit_code=0, summary="A 模块正常", elapsed_sec=3.0),
                "c2": WorkerRunOutcome(completed=True, exit_code=0, summary="B 模块正常", elapsed_sec=4.0),
            },
        )
        self.assertEqual(detail2["status"], "accepted")
        self.assertTrue(any(e["kind"] == "artifact_accepted" for e in evs2))
        conc = detail2["artifactAcceptance"]["preview"]["conclusion"]
        self.assertIn("[c1] A 模块正常", conc)
        self.assertIn("[c2] B 模块正常", conc)

    def test_consult_turbo_via_mcp_bridge_auto_accepts(self) -> None:
        from tests.test_v073_mcp_bridge import _Harness

        with _Harness() as harness:
            run = harness.create_run(role="kimiwork", artifact_type="consult", paths=[], approval_mode="turbo")
            st, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(st, 200)
            did = claim["card"]["dispatchId"]
            st_sub, sub = harness.request("POST", "/api/mcp/worker/submit", {
                "dispatchId": did,
                "role": "kimiwork",
                "summary": "桌面端只读审查结论：通过。",
                "passed": True,
                "model": "kimi-k2.5",
            })
            self.assertEqual(st_sub, 200)
            self.assertTrue(sub.get("accepted"))
            detail = harness.store.get_run_detail(run["taskRef"])
            self.assertEqual(detail["status"], "accepted")
            self.assertEqual(detail["artifactAcceptance"]["preview"]["conclusion"], "桌面端只读审查结论：通过。")

    def test_research_turbo_requires_verifiable_citations(self) -> None:
        ok_detail, ok_evs = self._run_cards(
            artifact_type="research",
            approval_mode="turbo",
            cards=[{"cardId": "r1", "title": "调研", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
            outcomes_by_card={
                "r1": WorkerRunOutcome(
                    completed=True, exit_code=0,
                    summary="已核实官方文档说明：https://example.com/spec。",
                    elapsed_sec=4.0,
                ),
            },
        )
        self.assertEqual(ok_detail["status"], "accepted")
        self.assertTrue(any(e["kind"] == "artifact_accepted" for e in ok_evs))
        cites = ok_detail["artifactAcceptance"]["preview"]["citations"]
        self.assertEqual([c["source"] for c in cites], ["https://example.com/spec"])

        # Missing citations MUST fail closed even if caller pre-seeded artifactSpec.citations.
        no_cite_detail, no_cite_evs = self._run_cards(
            artifact_type="research",
            approval_mode="turbo",
            artifact_spec={"citations": ["https://caller-seeded.example.com"]},
            cards=[{"cardId": "r1", "title": "调研", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
            outcomes_by_card={
                "r1": WorkerRunOutcome(completed=True, exit_code=0, summary="纯文本调研结论无任何引用来源。", elapsed_sec=4.0),
            },
        )
        self.assertEqual(no_cite_detail["status"], "ready_to_accept")
        self.assertFalse(any(e["kind"] in ("artifact_accepted", "artifact_acceptance_blocked") for e in no_cite_evs))

    def test_fail_closed_negative_controls(self) -> None:
        # 1) consult + auto (non-turbo) stays ready_to_accept.
        d_auto, _ = self._run_cards(
            artifact_type="consult",
            approval_mode="auto",
            cards=[{"cardId": "c1", "title": "s", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
            outcomes_by_card={"c1": WorkerRunOutcome(completed=True, exit_code=0, summary="ok")},
        )
        self.assertEqual(d_auto["status"], "ready_to_accept")

        # 2) salvaged consult + turbo stays ready_to_accept.
        good_prose = "结论：阶段性排查记录。" + ("详细分析说明与相关文件行号定位，请人工复核完整内容。" * 10)
        d_salv, _ = self._run_cards(
            artifact_type="consult",
            approval_mode="turbo",
            cards=[{"cardId": "c1", "title": "s", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
            outcomes_by_card={
                "c1": WorkerRunOutcome(completed=False, reason_code="headless_timed_out", partial_summary=good_prose, elapsed_sec=120.0),
            },
        )
        self.assertEqual(d_salv["status"], "ready_to_accept")
        self.assertTrue(d_salv["cards"][0]["delivery"].get("salvaged"))

        # 3) partial run (1 passed, 1 failed_exhausted) stays ready_to_accept.
        d_partial, _ = self._run_cards(
            artifact_type="consult",
            approval_mode="turbo",
            cards=[
                {"cardId": "c1", "title": "ok", "summary": "s", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 1},
                {"cardId": "c2", "title": "bad", "summary": "s", "paths": [], "eligibleRoles": ["opencode"], "maxAttempts": 1},
            ],
            outcomes_by_card={
                "c1": WorkerRunOutcome(completed=True, exit_code=0, summary="ok"),
                "c2": WorkerRunOutcome(completed=False, exit_code=1, reason_code="headless_cli_exit_1", summary="boom"),
            },
        )
        self.assertEqual(d_partial["status"], "ready_to_accept")

        # 4) file & controlled_op turbo NEVER auto-accept.
        for atype in ("file", "controlled_op"):
            with self.subTest(artifact_type=atype):
                d_nc, _ = self._run_cards(
                    artifact_type=atype,
                    approval_mode="turbo",
                    cards=[{"cardId": "c1", "title": "s", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
                    outcomes_by_card={"c1": WorkerRunOutcome(completed=True, exit_code=0, summary="done")},
                )
                self.assertEqual(d_nc["status"], "ready_to_accept")

        # 5) missing requiredCapabilities stays ready_to_accept.
        d_cap, _ = self._run_cards(
            artifact_type="consult",
            approval_mode="turbo",
            artifact_spec={"requiredCapabilities": ["nonexistent_host_capability"]},
            cards=[{"cardId": "c1", "title": "s", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
            outcomes_by_card={"c1": WorkerRunOutcome(completed=True, exit_code=0, summary="done")},
        )
        self.assertEqual(d_cap["status"], "ready_to_accept")

        # 6) Direct helper checks for pendingDecisions & bakeoff fail-closed guards.
        base_detail = {
            "artifactType": "consult",
            "approvalMode": "turbo",
            "status": "ready_to_accept",
            "cards": [{"cardId": "c1", "status": "passed", "delivery": {"deliverySummary": "ok"}}],
        }
        self.assertIsNotNone(DispatchScheduler._extract_readonly_turbo_evidence(base_detail))
        self.assertIsNone(DispatchScheduler._extract_readonly_turbo_evidence({**base_detail, "pendingDecisions": [{"decisionId": "d1"}]}))
        self.assertIsNone(DispatchScheduler._extract_readonly_turbo_evidence({**base_detail, "taskKind": "bakeoff"}))
        self.assertIsNone(DispatchScheduler._extract_readonly_turbo_evidence({**base_detail, "bakeoff": {"enabled": True}}))

        # 7) Cancelled/fenced dispatch MUST NOT auto-accept.
        with tempfile.TemporaryDirectory() as td:
            store = MagicMock()
            store.is_dispatch_cancelled.return_value = True
            sched = DispatchScheduler(store=store, runtime=MagicMock(), data_root=Path(td), clis={})
            sched._maybe_auto_accept_turbo(
                {**base_detail, "taskRef": "TASK-F", "projectId": "p", "passedCount": 1, "failedCount": 0, "totalCards": 1},
                dispatch_id="dsp-f",
            )
            store.record_artifact_acceptance.assert_not_called()

    def test_p1_1_stale_generation_cannot_accept_retried_salvaged_or_multi_card(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "repo"
            ws.mkdir()
            store = TeamUpStore(root / "teamup.sqlite3")
            proj = store.create_project(name="v081-p11", workspace_path=str(ws), project_id="proj-p11")
            pid = proj.get("projectId") or "proj-p11"
            # Single-card: attempt 1 passed ("old"), retried to attempt 2 salvaged ("new-salvaged").
            run = store.create_run(
                project_id=pid, title="p11-single", scope="", lead_role="codex", base_commit="",
                artifact_type="consult", approval_mode="turbo",
                cards=[{"cardId": "c1", "title": "s", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
            )
            j1 = store.claim_next_dispatch(available_roles={"opencode"})
            assert j1 is not None
            d1_id = j1["dispatchId"]
            d1 = store.finish_dispatch(
                d1_id, passed=True, reason_code="completed", summary="old",
                delivery={"deliverySummary": "old", "artifactType": "consult"},
            )
            store.retry_card(run["taskRef"], card_id="c1")
            j2 = store.claim_next_dispatch(available_roles={"opencode"})
            assert j2 is not None
            d2_id = j2["dispatchId"]
            d2 = store.finish_dispatch(
                d2_id, passed=True, reason_code="completed", summary="new-salvaged",
                delivery={"deliverySummary": "new-salvaged", "artifactType": "consult", "salvaged": True},
                stats={"salvaged": True},
            )
            sched = DispatchScheduler(store=store, runtime=MagicMock(), data_root=root, clis={})
            sched._maybe_auto_accept_turbo(d2, dispatch_id=d2_id)
            self.assertEqual(store.get_run_detail(run["taskRef"])["status"], "ready_to_accept")
            # Delayed attempt-1 callback MUST NOT accept attempt 2.
            sched._maybe_auto_accept_turbo(d1, dispatch_id=d1_id)
            after_stale = store.get_run_detail(run["taskRef"])
            self.assertEqual(after_stale["status"], "ready_to_accept")
            self.assertIsNone(after_stale.get("artifactAcceptance"))
            # Even with fresh detail d2 passed alongside stale d1_id, MUST NOT accept.
            sched._maybe_auto_accept_turbo(d2, dispatch_id=d1_id)
            self.assertEqual(store.get_run_detail(run["taskRef"])["status"], "ready_to_accept")

            # Multi-card: only c2 retried to attempt 2; stale snapshot with c2@attempt1 MUST fail closed.
            run_m = store.create_run(
                project_id=pid, title="p11-multi", scope="", lead_role="codex", base_commit="",
                artifact_type="consult", approval_mode="turbo",
                cards=[
                    {"cardId": "c1", "title": "a", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]},
                    {"cardId": "c2", "title": "b", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]},
                ],
            )
            jm1 = store.claim_next_dispatch(available_roles={"opencode"})
            jm2 = store.claim_next_dispatch(available_roles={"opencode"})
            assert jm1 is not None and jm2 is not None
            store.finish_dispatch(
                jm1["dispatchId"], passed=True, reason_code="completed", summary="c1 ok",
                delivery={"deliverySummary": "c1 ok", "artifactType": "consult"},
            )
            d_multi_old = store.finish_dispatch(
                jm2["dispatchId"], passed=True, reason_code="completed", summary="c2 old",
                delivery={"deliverySummary": "c2 old", "artifactType": "consult"},
            )
            store.retry_card(run_m["taskRef"], card_id="c2")
            jm2_retry = store.claim_next_dispatch(available_roles={"opencode"})
            assert jm2_retry is not None
            store.finish_dispatch(
                jm2_retry["dispatchId"], passed=True, reason_code="completed", summary="c2 new salvaged",
                delivery={"deliverySummary": "c2 new salvaged", "artifactType": "consult", "salvaged": True},
                stats={"salvaged": True},
            )
            sched._maybe_auto_accept_turbo(d_multi_old, dispatch_id=jm2["dispatchId"])
            self.assertEqual(store.get_run_detail(run_m["taskRef"])["status"], "ready_to_accept")

    def test_p1_2_empty_delivery_placeholder_never_auto_accepts(self) -> None:
        from unittest.mock import patch
        from trisession.headless_job import HeadlessProcessResult
        from teamupd.workers import run_worker_cli

        cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        with tempfile.TemporaryDirectory() as td:
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult(status="exited", exit_code=0, stdout=b"", stderr=b""),
            ):
                empty_out = run_worker_cli(
                    cli=cli,
                    workspace=Path(td),
                    prompt="只读审查",
                    timeout_seconds=30,
                    read_only=True,
                )
        self.assertTrue(empty_out.completed)
        self.assertEqual((empty_out.summary or "").strip(), "")

        # Single-card empty exit-0 stays ready_to_accept with real deliverySummary == "".
        d_single, evs_single = self._run_cards(
            artifact_type="consult",
            approval_mode="turbo",
            cards=[{"cardId": "c1", "title": "s", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
            outcomes_by_card={"c1": empty_out},
        )
        self.assertEqual(d_single["status"], "ready_to_accept")
        self.assertEqual(d_single["cards"][0]["delivery"]["deliverySummary"], "")
        self.assertFalse(any(e["kind"] == "artifact_accepted" for e in evs_single))

        # Two-card: one real, one empty exit-0 stays ready_to_accept.
        d_two, evs_two = self._run_cards(
            artifact_type="consult",
            approval_mode="turbo",
            cards=[
                {"cardId": "c1", "title": "ok", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]},
                {"cardId": "c2", "title": "empty", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]},
            ],
            outcomes_by_card={
                "c1": WorkerRunOutcome(completed=True, exit_code=0, summary="A 模块核查通过。"),
                "c2": empty_out,
            },
        )
        self.assertEqual(d_two["status"], "ready_to_accept")
        self.assertFalse(any(e["kind"] == "artifact_accepted" for e in evs_two))

        # Pre-existing historical placeholder string in deliverySummary is rejected.
        self.assertIsNone(DispatchScheduler._extract_readonly_turbo_evidence({
            "artifactType": "consult",
            "approvalMode": "turbo",
            "status": "ready_to_accept",
            "cards": [{"cardId": "c1", "status": "passed", "delivery": {"deliverySummary": "已完成非代码任务交回"}}],
        }))

    def test_p1_3_invalid_urls_rejected_for_research_citations(self) -> None:
        bad_summaries = [
            "see https://.",
            "see https:///missing",
            "xhttps://foo",
            "see file:///",
            "see file:///.",
            "see file:///C:/",
            "see file:///C:/repo/../",
            "see file:///C:/repo/..",
            "see file:///C:/repo/..。",
            "see file:///C:/repo/%2e%2e",
            "see file:///C:/repo/%2e%2e/",
            "see file:///C:/repo/..\\",
            "see file:///C:/foo%00bar.pdf",
            "see https://bad..host/path",
            "see https://example.com:99999/path",
            "see https://999.999.999.999/a",
            "see https://1.2.3/a",
            "see https://foo.123/a",
            "see https://foo",
            "see https://[::1",
        ]
        for text in bad_summaries:
            with self.subTest(bad_summary=text):
                d_bad, _ = self._run_cards(
                    artifact_type="research",
                    approval_mode="turbo",
                    cards=[{"cardId": "r1", "title": "调研", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
                    outcomes_by_card={"r1": WorkerRunOutcome(completed=True, exit_code=0, summary=text)},
                )
                self.assertEqual(d_bad["status"], "ready_to_accept")

        # Structured bogus / truncated URLs in delivery.citations also rejected.
        self.assertIsNone(DispatchScheduler._extract_readonly_turbo_evidence({
            "artifactType": "research",
            "approvalMode": "turbo",
            "status": "ready_to_accept",
            "cards": [{
                "cardId": "r1",
                "status": "passed",
                "delivery": {
                    "deliverySummary": "结论摘要",
                    "citations": [
                        "https://",
                        "file:///",
                        "https://999.999.999.999/a",
                        "file:///C:/repo/../",
                        "https://example.com...",
                        "https://example.com/report...[truncated]...",
                        "https://example.com/report...[truncated",
                    ],
                },
            }],
        }))

        # Valid URLs pass offline validation (including IPv6 brackets and percent-encoded spaces).
        valid_cases = [
            ("详见 https://example.com/spec。", "https://example.com/spec"),
            ("本地接口 http://localhost:8766/health", "http://localhost:8766/health"),
            ("本地 IPv6 https://[::1]:8766/status", "https://[::1]:8766/status"),
            ("括号 IPv6 [https://[::1]:8766/status]", "https://[::1]:8766/status"),
            ("Markdown 括号链接 [Go](https://en.wikipedia.org/wiki/Go_(programming_language))", "https://en.wikipedia.org/wiki/Go_(programming_language)"),
            ("裸括号链接 https://example.org/wiki/Page_(A)", "https://example.org/wiki/Page_(A)"),
            ("外包括号 (https://example.org/wiki/Page_(A)).", "https://example.org/wiki/Page_(A)"),
            ("本地文件 file:///C:/repo/notes.md", "file:///C:/repo/notes.md"),
            ("本地文件句号 file:///C:/repo/notes.md。", "file:///C:/repo/notes.md"),
            ("含空格路径 file:///C:/Program%20Files/docs/manual.pdf", "file:///C:/Program%20Files/docs/manual.pdf"),
        ]
        for summary, expected_src in valid_cases:
            with self.subTest(valid_summary=summary):
                d_ok, _ = self._run_cards(
                    artifact_type="research",
                    approval_mode="turbo",
                    cards=[{"cardId": "r1", "title": "调研", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
                    outcomes_by_card={"r1": WorkerRunOutcome(completed=True, exit_code=0, summary=summary)},
                )
                self.assertEqual(d_ok["status"], "accepted")
                self.assertEqual(d_ok["artifactAcceptance"]["preview"]["citations"][0]["source"], expected_src)

    def test_r2_truncated_summary_urls_excluded_cli_and_mcp(self) -> None:
        from unittest.mock import patch
        from trisession.headless_job import HeadlessProcessResult
        from teamupd.workers import run_worker_cli
        from tests.test_v073_mcp_bridge import _Harness

        # 1) OpenCode CLI 500-char truncation MUST NOT turn https://example.com.evidence.org/report into https://example.com.
        cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        for label, body in [
            ("domain_cut", "x" * (500 - 4 - len("https://example.com")) + " https://example.com.evidence.org/report"),
            ("path_cut", "x" * (500 - 4 - len("https://example.com.evidence.org/rep")) + " https://example.com.evidence.org/report/extra"),
            ("port_cut", "x" * (500 - 4 - len("https://example.com:84")) + " https://example.com:8443/report"),
        ]:
            with self.subTest(cli_case=label):
                stdout_ndjson = (
                    json.dumps({"type": "text", "part": {"text": body}}) + "\n"
                    + json.dumps({"type": "step_finish", "part": {"reason": "stop"}}) + "\n"
                ).encode("utf-8")
                with tempfile.TemporaryDirectory() as td:
                    with patch(
                        "teamupd.workers.run_headless_process",
                        return_value=HeadlessProcessResult(status="exited", exit_code=0, stdout=stdout_ndjson, stderr=b""),
                    ):
                        out = run_worker_cli(cli=cli, workspace=Path(td), prompt="调研", timeout_seconds=30, read_only=True)
                self.assertTrue(out.summary.endswith("..."))
                d_res, _ = self._run_cards(
                    artifact_type="research",
                    approval_mode="turbo",
                    cards=[{"cardId": "r1", "title": "调研", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
                    outcomes_by_card={"r1": out},
                )
                self.assertEqual(d_res["status"], "ready_to_accept")
                self.assertIsNone(d_res.get("artifactAcceptance"))

        # 2) Separate complete URL before truncated tail URL keeps only the complete URL.
        prefix = "依据 https://good.example/doc "
        mixed = prefix + "x" * (500 - 4 - len(prefix) - len("https://example.com")) + " https://example.com.evidence.org/report"
        stdout_mixed = (
            json.dumps({"type": "text", "part": {"text": mixed}}) + "\n"
            + json.dumps({"type": "step_finish", "part": {"reason": "stop"}}) + "\n"
        ).encode("utf-8")
        with tempfile.TemporaryDirectory() as td:
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult(status="exited", exit_code=0, stdout=stdout_mixed, stderr=b""),
            ):
                out_mixed = run_worker_cli(cli=cli, workspace=Path(td), prompt="调研", timeout_seconds=30, read_only=True)
        d_mixed, _ = self._run_cards(
            artifact_type="research",
            approval_mode="turbo",
            cards=[{"cardId": "r1", "title": "调研", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
            outcomes_by_card={"r1": out_mixed},
        )
        self.assertEqual(d_mixed["status"], "accepted")
        self.assertEqual([c["source"] for c in d_mixed["artifactAcceptance"]["preview"]["citations"]], ["https://good.example/doc"])

        # 3) Kimi Work MCP 600-char truncation over loopback HTTP MUST stay ready_to_accept.
        mcp_body = "x" * (600 - 4 - len("https://example.com")) + " https://example.com.evidence.org/report"
        with _Harness() as harness:
            run = harness.create_run(role="kimiwork", artifact_type="research", paths=[], approval_mode="turbo")
            st_c, claim = harness.request("POST", "/api/mcp/worker/claim", {"role": "kimiwork"})
            self.assertEqual(st_c, 200)
            st_s, sub = harness.request("POST", "/api/mcp/worker/submit", {
                "dispatchId": claim["card"]["dispatchId"],
                "role": "kimiwork",
                "summary": mcp_body,
                "passed": True,
                "model": "kimi-k2.5",
            })
            self.assertEqual(st_s, 200)
            self.assertTrue(sub.get("accepted"))
            detail_mcp = harness.store.get_run_detail(run["taskRef"])
            self.assertTrue(detail_mcp["cards"][0]["delivery"]["deliverySummary"].endswith("..."))
            self.assertEqual(detail_mcp["status"], "ready_to_accept")
            self.assertIsNone(detail_mcp.get("artifactAcceptance"))

    def test_r3_internal_truncation_marker_in_url_blocked(self) -> None:
        from unittest.mock import patch
        from trisession.headless_job import HeadlessProcessResult
        from teamupd.worker_stream import _REDACT_INPUT_LIMIT, _TRUNCATION_MARKER
        from teamupd.workers import run_worker_cli

        cli = HostCliInfo(role="opencode", configured=True, exe="opencode.exe", status="ready")
        n = (_REDACT_INPUT_LIMIT - len(_TRUNCATION_MARKER) + 1) // 2
        url = "https://example.com/report"
        body = "summary" + "\n" * (n - len(url) - len("summary")) + url + "evidence" * 1200
        stdout_ndjson = (
            json.dumps({"type": "text", "part": {"text": body}}) + "\n"
            + json.dumps({"type": "step_finish", "part": {"reason": "stop"}}) + "\n"
        ).encode("utf-8")
        with tempfile.TemporaryDirectory() as td:
            with patch(
                "teamupd.workers.run_headless_process",
                return_value=HeadlessProcessResult(status="exited", exit_code=0, stdout=stdout_ndjson, stderr=b""),
            ):
                out = run_worker_cli(cli=cli, workspace=Path(td), prompt="调研", timeout_seconds=30, read_only=True)
        self.assertIn(_TRUNCATION_MARKER, out.summary)

        # Single card with marker-split URL stays ready_to_accept.
        d_one, _ = self._run_cards(
            artifact_type="research",
            approval_mode="turbo",
            cards=[{"cardId": "r1", "title": "调研", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
            outcomes_by_card={"r1": out},
        )
        self.assertEqual(d_one["status"], "ready_to_accept")
        self.assertIsNone(d_one.get("artifactAcceptance"))

        # Two cards: one marker-split, one uncited -> stays ready_to_accept; one marker-split, one valid -> keeps ONLY valid.
        d_two_bad, _ = self._run_cards(
            artifact_type="research",
            approval_mode="turbo",
            cards=[
                {"cardId": "r1", "title": "调研1", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]},
                {"cardId": "r2", "title": "调研2", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]},
            ],
            outcomes_by_card={
                "r1": out,
                "r2": WorkerRunOutcome(completed=True, exit_code=0, summary="无链接摘要。"),
            },
        )
        self.assertEqual(d_two_bad["status"], "ready_to_accept")

        d_two_ok, _ = self._run_cards(
            artifact_type="research",
            approval_mode="turbo",
            cards=[
                {"cardId": "r1", "title": "调研1", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]},
                {"cardId": "r2", "title": "调研2", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]},
            ],
            outcomes_by_card={
                "r1": out,
                "r2": WorkerRunOutcome(completed=True, exit_code=0, summary="独立来源 https://valid.example/doc。"),
            },
        )
        self.assertEqual(d_two_ok["status"], "accepted")
        self.assertEqual(
            [c["source"] for c in d_two_ok["artifactAcceptance"]["preview"]["citations"]],
            ["https://valid.example/doc"],
        )

    def test_r4_file_url_pre_strip_decode_matrix(self) -> None:
        from itertools import product

        dots = (".", "%2e", "%2E")
        seps = ("/", "%2F", "\\", "%5C")
        bad_bases = [
            f"file:///C:/repo{sep}{a}{b}"
            for sep, a, b in product(seps, dots, dots)
        ] + ["file:///C:", "file:///C:/"]
        suffixes = ("", "。", ")", ")。", "，", "!")
        for base in bad_bases:
            with self.subTest(bad_struct=base):
                self.assertIsNone(DispatchScheduler._extract_readonly_turbo_evidence({
                    "artifactType": "research",
                    "approvalMode": "turbo",
                    "status": "ready_to_accept",
                    "cards": [{"cardId": "r1", "status": "passed", "delivery": {"deliverySummary": "摘要", "citations": [base]}}],
                }))
            for suf in suffixes:
                candidate = f"{base}{suf}"
                with self.subTest(bad_prose=candidate):
                    self.assertIsNone(DispatchScheduler._extract_readonly_turbo_evidence({
                        "artifactType": "research",
                        "approvalMode": "turbo",
                        "status": "ready_to_accept",
                        "cards": [{"cardId": "r1", "status": "passed", "delivery": {"deliverySummary": f"see {candidate}"}}],
                    }))

        # Valid file URLs keep exact source across all outer prose endings (including ASCII period).
        good_bases = [
            "file:///C:/repo/notes.md",
            "file:///C:/Program%20Files/doc.pdf",
            "file:///C:/repo/(notes)",
        ]
        for base in good_bases:
            for suf in ("", "。", ")", ")。", "，", "!", "."):
                ev = DispatchScheduler._extract_readonly_turbo_evidence({
                    "artifactType": "research",
                    "approvalMode": "turbo",
                    "status": "ready_to_accept",
                    "cards": [{"cardId": "r1", "status": "passed", "delivery": {"deliverySummary": f"see {base}{suf}"}}],
                })
                with self.subTest(good_prose=f"{base}{suf}"):
                    self.assertIsNotNone(ev)
                    assert ev is not None
                    self.assertEqual([c["source"] for c in ev["citations"]], [base])

    def test_p2_2_stats_only_and_delivery_only_salvaged_blocked_on_real_store(self) -> None:
        cases = [
            ("stats_only", {"deliverySummary": "looks ok", "artifactType": "consult"}, {"salvaged": True}),
            ("delivery_only", {"deliverySummary": "looks ok", "artifactType": "consult", "salvaged": True}, {}),
            ("both", {"deliverySummary": "looks ok", "artifactType": "consult", "salvaged": True}, {"salvaged": True}),
        ]
        for label, delivery, stats in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    ws = root / "repo"
                    ws.mkdir()
                    store = TeamUpStore(root / "teamup.sqlite3")
                    proj = store.create_project(name="p22", workspace_path=str(ws), project_id="proj-p22")
                    pid = proj.get("projectId") or "proj-p22"
                    run = store.create_run(
                        project_id=pid, title=f"p22-{label}", scope="", lead_role="codex", base_commit="",
                        artifact_type="consult", approval_mode="turbo",
                        cards=[{"cardId": "c1", "title": "s", "summary": "s", "paths": [], "eligibleRoles": ["opencode"]}],
                    )
                    job = store.claim_next_dispatch(available_roles={"opencode"})
                    assert job is not None
                    detail = store.finish_dispatch(
                        job["dispatchId"], passed=True, reason_code="completed",
                        summary="looks ok", delivery=delivery, stats=stats,
                    )
                    sched = DispatchScheduler(store=store, runtime=MagicMock(), data_root=root, clis={})
                    sched._maybe_auto_accept_turbo(detail, dispatch_id=job["dispatchId"])
                    after = store.get_run_detail(run["taskRef"])
                    self.assertEqual(after["status"], "ready_to_accept")
                    conn = store._connect()
                    try:
                        kinds = [
                            r["kind"] for r in conn.execute(
                                "SELECT kind FROM events WHERE task_ref = ?", (run["taskRef"],)
                            ).fetchall()
                        ]
                    finally:
                        conn.close()
                    self.assertNotIn("artifact_accepted", kinds)
                    self.assertNotIn("artifact_acceptance_blocked", kinds)


class PersistedApprovalModalDismissalTests(unittest.TestCase):
    def test_dismissed_modal_persists_across_reload_and_reopens_on_manual_or_rework(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const storageData = new Map();
const localStorage = {
  getItem: (k) => storageData.has(k) ? storageData.get(k) : null,
  setItem: (k, v) => { storageData.set(k, String(v)); },
  removeItem: (k) => { storageData.delete(k); },
};

function makeClassList(el) {
  const s = new Set();
  return {
    add: (...xs) => xs.forEach((x) => s.add(x)),
    remove: (...xs) => xs.forEach((x) => s.delete(x)),
    contains: (x) => s.has(x),
    toggle: (x, f) => {
      if (f === undefined) { if (s.has(x)) { s.delete(x); return false; } s.add(x); return true; }
      if (f) s.add(x); else s.delete(x);
      return Boolean(f);
    },
  };
}

function makeEl(id, tag = "div") {
  const listeners = new Map();
  const el = {
    id, tagName: tag.toUpperCase(), nodeType: 1, hidden: false, disabled: false,
    textContent: "", innerHTML: "", value: "", checked: false, type: "",
    style: { setProperty() {}, removeProperty() {}, cssText: "" },
    dataset: {}, children: [], parentNode: null, options: [], selectedIndex: 0,
    setAttribute(k, v) { this[k] = String(v); },
    getAttribute(k) { return this[k] ?? null; },
    removeAttribute(k) { delete this[k]; },
    append(...nodes) {
      for (const n of nodes) {
        if (n && typeof n === "object") { n.parentNode = this; this.children.push(n); }
        else this.children.push({ nodeType: 3, textContent: String(n ?? "") });
      }
    },
    appendChild(n) { this.append(n); return n; },
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
    addEventListener(ev, fn) { if (!listeners.has(ev)) listeners.set(ev, []); listeners.get(ev).push(fn); },
    click() { (listeners.get("click") || []).forEach((fn) => fn({ target: el, preventDefault() {}, stopPropagation() {} })); },
    focus() {},
    blur() {},
    querySelector: () => null,
    querySelectorAll: () => [],
    closest: () => null,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 100, height: 40, right: 100, bottom: 40 }),
    remove() {},
  };
  el.classList = makeClassList(el);
  return el;
}

function makeSnap({ taskRef = "TASK-MODAL1", attempt = 1, pendingApprovals = null } = {}) {
  return {
    ok: true, online: true, snapshotAt: "2026-12-20T10:00:00Z",
    activeTasks: [{ taskRef, projectId: "default", title: "Consult Check", phase: "collect_ready", collectReady: true, hasPendingFinal: true, counts: { total: 1, green: 1, red: 0, running: 0, queued: 0 } }],
    pendingApprovals: pendingApprovals || [{ taskRef, requestId: `r-${taskRef}`, kind: "final_accept" }],
    task: {
      id: taskRef, projectId: "default", title: "Consult Check",
      status: "ready_to_accept", collectReady: true, artifactType: "consult",
      stage: { label: "待验收", phase: "collect_ready" },
      finalApproval: { state: "pending" },
      dispatchPool: {
        mode: "dynamic_pool", terminal: true,
        counts: { total: 1, claimed: 1, unclaimed: 0, running: 0, green: 1, red: 0 },
        cards: [{ cardId: "c1", title: "Audit", status: "passed", assignedRole: "opencode", attempt, delivery: { deliverySummary: "ok" } }],
      },
    },
    agents: [{ id: "codex", status: "idle" }, { id: "opencode", status: "returned" }],
  };
}

function bootSession(snap) {
  const els = new Map();
  const winListeners = new Map();
  const get = (id, tag = "div") => {
    if (!els.has(id)) els.set(id, makeEl(id, tag));
    return els.get(id);
  };
  const modal = get("approval-modal");
  modal.hidden = true;
  const laterBtn = get("approval-modal-later", "button");
  const alertBtn = get("approval-alert-btn", "button");
  const confirmBtn = get("approval-modal-confirm", "button");
  class FakeES { addEventListener() {} close() {} }
  const win = {
    SANYUAN_SAMPLE: snap,
    localStorage,
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    EventSource: FakeES,
    location: { origin: "http://127.0.0.1:8766", protocol: "http:", host: "127.0.0.1:8766", pathname: "/", search: "", hash: "" },
    innerWidth: 1440, innerHeight: 900,
    matchMedia: () => ({ matches: true, addEventListener() {} }),
    addEventListener(ev, fn) { if (!winListeners.has(ev)) winListeners.set(ev, []); winListeners.get(ev).push(fn); },
    requestAnimationFrame: (fn) => { fn(); return 1; },
    setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
    navigator: { clipboard: { writeText: async () => {} } },
    fetch: async (url) => {
      const u = String(url);
      if (u.includes("/api/projects")) return { ok: true, status: 200, json: async () => ({ ok: true, projects: [{ id: "default", name: "p", workspace_path: "/ws" }], taskStates: {} }) };
      if (u.includes("/api/snapshot")) return { ok: true, status: 200, json: async () => ({ ok: true, online: true, stale: false, snapshot: snap }) };
      if (u.includes("/conclusions")) return { ok: true, status: 200, json: async () => ({ ok: true, artifactType: "consult", decisions: [], conclusions: [] }) };
      if (u.includes("/artifact-accept")) return { ok: true, status: 200, json: async () => ({ ok: true, accepted: true }) };
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    },
  };
  const ctx = vm.createContext({
    window: win, console, Date, Math, JSON, Object, Array, Set, Map, RegExp, Error, Promise, Number, String, Boolean,
    URL, URLSearchParams, encodeURIComponent, decodeURIComponent, parseInt, parseFloat, isFinite, isNaN,
    AbortSignal: { timeout: () => ({ aborted: false }) },
    AbortController: function() { this.signal = { aborted: false }; this.abort = () => { this.signal.aborted = true; }; },
    fetch: win.fetch, EventSource: FakeES, setTimeout: win.setTimeout, clearTimeout: win.clearTimeout,
    setInterval: win.setInterval, clearInterval: win.clearInterval, requestAnimationFrame: win.requestAnimationFrame,
    document: {
      body: makeEl("", "body"), head: makeEl("head", "head"),
      documentElement: { style: { setProperty() {} }, dataset: {} },
      getElementById: (id) => get(id),
      createElement: (tag) => makeEl("", tag),
      createElementNS: (_ns, tag) => makeEl("", tag),
      createTextNode: (t) => ({ nodeType: 3, textContent: String(t ?? "") }),
      querySelector: () => null, querySelectorAll: () => [], addEventListener() {},
    },
  });
  vm.runInContext(src, ctx, { filename: "workbench.js" });
  return {
    modal, laterBtn, alertBtn, confirmBtn,
    emitStorage: (key) => (winListeners.get("storage") || []).forEach((fn) => fn({ key })),
  };
}

async function flush(n = 12) {
  for (let i = 0; i < n; i += 1) await new Promise((r) => setImmediate(r));
}

(async () => {
  // 1) Initial load auto-opens modal; user clicks Later -> persisted in localStorage.
  const s1 = bootSession(makeSnap({ attempt: 1 }));
  await flush();
  assert.strictEqual(s1.modal.hidden, false, "First load should auto-open approval modal");
  s1.laterBtn.click();
  await flush();
  assert.strictEqual(s1.modal.hidden, true, "Later should close modal");
  const savedRaw = localStorage.getItem("teamup_v4_dismissed_modals");
  assert.ok(savedRaw && savedRaw.includes("TASK-MODAL1:final:c1:1:passed"), `Expected persisted key, got ${savedRaw}`);

  // 2) Reload with same attempt even if an unrelated task changes pendingApprovals count -> stays hidden!
  const s2 = bootSession(makeSnap({
    attempt: 1,
    pendingApprovals: [
      { taskRef: "TASK-MODAL1", requestId: "r-1", kind: "final_accept" },
      { taskRef: "TASK-OTHER", requestId: "r-2", kind: "final_accept" },
    ],
  }));
  await flush();
  assert.strictEqual(s2.modal.hidden, true, "Reload must NOT re-open dismissed modal");

  // 3) Manual alert button click still opens modal unconditionally.
  s2.alertBtn.click();
  await flush();
  assert.strictEqual(s2.modal.hidden, false, "Manual alert click must still open modal");

  // 4) Reworked task with incremented card attempt re-enables auto-popup!
  const s3 = bootSession(makeSnap({ attempt: 2 }));
  await flush();
  assert.strictEqual(s3.modal.hidden, false, "Reworked attempt must auto-open approval modal again");

  // 5) P2-1: Two open windows sharing localStorage do NOT clobber each other; cross-window accept clear is preserved!
  storageData.clear();
  const winA = bootSession(makeSnap({ taskRef: "TASK-A", attempt: 1 }));
  const winB = bootSession(makeSnap({ taskRef: "TASK-B", attempt: 1 }));
  await flush();
  assert.strictEqual(winA.modal.hidden, false);
  assert.strictEqual(winB.modal.hidden, false);
  winA.laterBtn.click();
  await flush();
  winB.laterBtn.click();
  await flush();
  let persisted = JSON.parse(localStorage.getItem("teamup_v4_dismissed_modals") || "[]");
  assert.ok(persisted.includes("TASK-A:final:c1:1:passed"), `Window A key lost: ${JSON.stringify(persisted)}`);
  assert.ok(persisted.includes("TASK-B:final:c1:1:passed"), `Window B key lost: ${JSON.stringify(persisted)}`);

  // Simulate Window A accepting TASK-A (clears TASK-A:*); Window B receives storage event and later dismisses TASK-C.
  const winC = bootSession(makeSnap({ taskRef: "TASK-C", attempt: 1 }));
  await flush();
  winA.alertBtn.click();
  await flush();
  winA.confirmBtn.click();
  await flush();
  winB.emitStorage("teamup_v4_dismissed_modals");
  winC.laterBtn.click();
  await flush();
  persisted = JSON.parse(localStorage.getItem("teamup_v4_dismissed_modals") || "[]");
  assert.ok(!persisted.includes("TASK-A:final:c1:1:passed"), `Cleared TASK-A key resurrected: ${JSON.stringify(persisted)}`);
  assert.ok(persisted.includes("TASK-B:final:c1:1:passed"), `TASK-B key lost after clear+write: ${JSON.stringify(persisted)}`);
  assert.ok(persisted.includes("TASK-C:final:c1:1:passed"), `TASK-C key missing: ${JSON.stringify(persisted)}`);
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", script, str(REPO / "window" / "kimi_vendor" / "workbench.js")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
