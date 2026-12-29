"""Pure-stdlib unit & Node VM tests for v0.9.4 S1 (Needs You), S2 (Low Quota Hint), and S3a (Diff File Index)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from teamupd.review_committee import aggregate_committee_verdict, compute_diff_fingerprint  # noqa: E402
from teamupd.store import TeamUpStore, utcnow  # noqa: E402


_PATH_SEQ = 0


def _make_card(card_id: str = "card-1", title: str = "Card 1", paths: list[str] | None = None) -> dict:
    global _PATH_SEQ
    if paths is None:
        _PATH_SEQ += 1
        paths = [f"src/app_{_PATH_SEQ}.py"]
    return {
        "cardId": card_id,
        "title": title,
        "summary": "implement change",
        "paths": paths,
        "dependsOn": [],
        "eligibleRoles": ["codex"],
        "verifyCommands": [],
        "timeoutSeconds": 300,
        "maxAttempts": 2,
    }


def _create_run(
    store: TeamUpStore,
    project_id: str,
    title: str,
    *,
    status: str = "running",
    archived: int = 0,
    cards: list[dict] | None = None,
    decisions: list[dict] | None = None,
    base_commit: str = "a" * 40,
) -> dict:
    card_list = cards or [_make_card()]
    spec: dict = {
        "title": title,
        "scope": "test scope",
        "cards": card_list,
    }
    if decisions is not None:
        spec["decisions"] = decisions
    created = store.create_run(
        project_id=project_id,
        title=title,
        scope="test scope",
        lead_role="codex",
        base_commit=base_commit,
        cards=card_list,
        approval_mode="auto",
        spec=spec,
    )
    ref = created["taskRef"]
    with store._tx() as (conn, _pending):
        conn.execute(
            "UPDATE runs SET status = ?, archived = ? WHERE task_ref = ?",
            (status, archived, ref),
        )
    return created


class TestV094NeedsYouBackend(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="teamup-v094-s1-")
        self.root = Path(self._tmp.name)
        self.store = TeamUpStore(self.root / "teamup.sqlite3")
        self.p1 = self.store.create_project(name="Alpha", workspace_path=str((self.root / "ws-a").resolve()))
        self.p2 = self.store.create_project(name="Beta", workspace_path=str((self.root / "ws-b").resolve()))
        self.p3 = self.store.create_project(name="Gamma", workspace_path=str((self.root / "ws-c").resolve()))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cross_project_over_60_runs_dedup_groups_and_exclusions(self) -> None:
        # 55 accepted/cancelled/archived runs across 3 projects -> must NOT count
        for i in range(25):
            _create_run(self.store, self.p1["id"], f"Done {i}", status="accepted")
        for i in range(15):
            _create_run(self.store, self.p2["id"], f"Cancel {i}", status="cancelled")
        for i in range(15):
            _create_run(self.store, self.p3["id"], f"Arch {i}", status="ready_to_accept", archived=1)

        # Archived project with failed run -> must NOT count
        p_arch = self.store.create_project(name="ArchivedProj", workspace_path=str((self.root / "ws-arch").resolve()))
        r_arch_proj = _create_run(self.store, p_arch["id"], "In Archived Project", status="failed")
        self.store.archive_project(p_arch["id"])

        # Active running with auto-retrying card (1 failed_exhausted + 1 queued) -> must NOT count
        r_retrying = _create_run(
            self.store,
            self.p1["id"],
            "Auto Retrying",
            status="running",
            cards=[_make_card("c1", "C1", ["a1.py"]), _make_card("c2", "C2", ["b1.py"])],
        )
        with self.store._tx() as (conn, _):
            conn.execute(
                "UPDATE tasks SET status = 'failed_exhausted' WHERE run_id = ? AND card_id = 'c1'",
                (r_retrying["runId"],),
            )
            conn.execute(
                "UPDATE tasks SET status = 'queued' WHERE run_id = ? AND card_id = 'c2'",
                (r_retrying["runId"],),
            )

        # Running with failed card and NO active cards -> card_failed (failed group)
        r_card_fail = _create_run(
            self.store,
            self.p1["id"],
            "Card Failed Stalled",
            status="running",
            cards=[_make_card("c1", "C1", ["a2.py"]), _make_card("c2", "C2", ["b2.py"])],
        )
        with self.store._tx() as (conn, _):
            conn.execute(
                "UPDATE tasks SET status = 'failed_exhausted' WHERE run_id = ? AND card_id = 'c1'",
                (r_card_fail["runId"],),
            )
            conn.execute(
                "UPDATE tasks SET status = 'passed' WHERE run_id = ? AND card_id = 'c2'",
                (r_card_fail["runId"],),
            )

        # Pending approval, ready_to_accept, failed
        r_pending = _create_run(self.store, self.p1["id"], "Need Start OK", status="pending_approval")
        r_ready = _create_run(self.store, self.p2["id"], "Ready Merge", status="ready_to_accept")
        r_failed = _create_run(self.store, self.p3["id"], "Run Failed", status="failed")

        # 6 more ordinary running tasks -> total > 65 runs
        for i in range(6):
            _create_run(self.store, self.p2["id"], f"Running {i}", status="running")

        snap = self.store.get_projects_snapshot(include_archived=True)
        self.assertIn("snapshotAt", snap)
        ts = snap["taskStates"]
        self.assertGreaterEqual(len(ts), 66)

        needs_refs = {k for k, v in ts.items() if v.get("needs_human")}
        self.assertEqual(
            needs_refs,
            {r_pending["taskRef"], r_ready["taskRef"], r_failed["taskRef"], r_card_fail["taskRef"]},
        )
        self.assertFalse(ts[r_arch_proj["taskRef"]]["needs_human"])
        self.assertFalse(ts[r_retrying["taskRef"]]["needs_human"])
        self.assertEqual(ts[r_pending["taskRef"]]["needs_human_group"], "approval")
        self.assertEqual(ts[r_pending["taskRef"]]["needs_human_reasons"], ["pending_approval"])
        self.assertEqual(ts[r_ready["taskRef"]]["needs_human_group"], "ready_to_accept")
        self.assertEqual(ts[r_failed["taskRef"]]["needs_human_group"], "failed")
        self.assertEqual(ts[r_failed["taskRef"]]["needs_human_reasons"], ["run_failed"])
        self.assertEqual(ts[r_card_fail["taskRef"]]["needs_human_group"], "failed")
        self.assertEqual(ts[r_card_fail["taskRef"]]["needs_human_reasons"], ["card_failed"])

    def test_multi_reason_review_freshness_unavailable_and_decision_confirmation(self) -> None:
        base_sha = "1" * 40
        card_sha = "2" * 40
        r = _create_run(
            self.store,
            self.p1["id"],
            "Multi Reason Task",
            status="ready_to_accept",
            base_commit=base_sha,
            cards=[_make_card("c1", "Core", ["src/core.py"])],
            decisions=[{
                "decisionId": "dec-1",
                "title": "Pick strategy",
                "blocking": True,
                "options": [{"id": "A", "label": "Option A"}, {"id": "B", "label": "Option B"}],
            }],
        )
        with self.store._tx() as (conn, _):
            conn.execute(
                "UPDATE tasks SET status = 'passed', commit_sha = ? WHERE run_id = ? AND card_id = 'c1'",
                (card_sha, r["runId"]),
            )

        fp = compute_diff_fingerprint({
            "projectId": self.p1["id"],
            "baseCommit": base_sha,
            "cards": [{"cardId": "c1", "commitSha": card_sha, "paths": ["src/core.py"]}],
        })
        fresh_blocker = {
            "reviewId": "rev-1",
            "diffFingerprint": fp,
            "verdict": "blocker",
            "blocksRelease": True,
            "findings": [{"severity": "blocker", "file": "src/core.py", "line": 12}],
            "reviewers": [{"role": "codex", "status": "completed"}],
        }
        with self.store._tx() as (conn, _):
            conn.execute(
                "UPDATE runs SET review_result_json = ? WHERE run_id = ?",
                (json.dumps(fresh_blocker), r["runId"]),
            )

        st1 = self.store.task_states_map()[r["taskRef"]]
        self.assertTrue(st1["needs_human"])
        self.assertEqual(st1["needs_human_group"], "approval")
        self.assertEqual(st1["needs_human_reasons"], ["pending_decision", "review_blocked", "ready_to_accept"])

        # Confirm decision -> pending_decision clears, review_blocked becomes highest priority
        with self.store._tx() as (conn, pending):
            self.store._append_event(
                conn,
                pending,
                kind="decision_confirmed",
                project_id=self.p1["id"],
                task_ref=r["taskRef"],
                text="confirmed dec-1",
                meta={"decisionId": "dec-1", "selectedOption": "A"},
            )
        st2 = self.store.task_states_map()[r["taskRef"]]
        self.assertEqual(st2["needs_human_group"], "review_blocked")
        self.assertEqual(st2["needs_human_reasons"], ["review_blocked", "ready_to_accept"])

        # Reviewer unavailable must be distinct from explicit review_blocked
        unavail_rev = {
            "reviewId": "rev-2",
            "diffFingerprint": fp,
            "verdict": "blocker",
            "blocksRelease": True,
            "findings": [],
            "reviewers": [{"role": "codex", "status": "timeout"}, {"role": "antigravity", "status": "unavailable"}],
        }
        with self.store._tx() as (conn, _):
            conn.execute(
                "UPDATE runs SET review_result_json = ? WHERE run_id = ?",
                (json.dumps(unavail_rev), r["runId"]),
            )
        st3 = self.store.task_states_map()[r["taskRef"]]
        self.assertEqual(st3["needs_human_group"], "review_blocked")
        self.assertEqual(st3["needs_human_reasons"], ["review_unavailable", "ready_to_accept"])

        # Stale review (mismatched fingerprint) must NOT show review_blocked
        stale_rev = {**fresh_blocker, "diffFingerprint": "0" * 64}
        with self.store._tx() as (conn, _):
            conn.execute(
                "UPDATE runs SET review_result_json = ? WHERE run_id = ?",
                (json.dumps(stale_rev), r["runId"]),
            )
        st4 = self.store.task_states_map()[r["taskRef"]]
        self.assertEqual(st4["needs_human_group"], "ready_to_accept")
        self.assertEqual(st4["needs_human_reasons"], ["ready_to_accept"])

    def test_real_committee_verdicts_update_run_meta_orphan_partial_and_auto_review_err(self) -> None:
        # Verify idx_events_kind_task index exists in SQLite
        with self.store._read() as conn:
            idx_names = {r[1] for r in conn.execute("PRAGMA index_list(events)").fetchall()}
        self.assertIn("idx_events_kind_task", idx_names)

        base_sha = "3" * 40
        card_sha = "4" * 40
        r = _create_run(
            self.store,
            self.p1["id"],
            "Committee Edge Cases",
            status="ready_to_accept",
            base_commit=base_sha,
            cards=[_make_card("c1", "Core", ["src/c1.py"]), _make_card("c2", "Aux", ["src/c2.py"])],
            decisions=[{
                "decisionId": "dec-none-blocking",
                "title": "Fail closed when blocking is None",
                "blocking": True,
                "options": [{"id": "A", "label": "A"}],
            }],
        )
        # Simulate legacy/corrupted spec_json where blocking is None (must stay fail-closed blocking)
        with self.store._tx() as (conn, _):
            cur_spec = json.loads(conn.execute("SELECT spec_json FROM runs WHERE run_id = ?", (r["runId"],)).fetchone()[0])
            cur_spec["decisions"][0]["blocking"] = None
            conn.execute("UPDATE runs SET spec_json = ? WHERE run_id = ?", (json.dumps(cur_spec), r["runId"]))
        with self.store._tx() as (conn, _):
            conn.execute(
                "UPDATE tasks SET status = 'passed', commit_sha = ? WHERE run_id = ? AND card_id = 'c1'",
                (card_sha, r["runId"]),
            )
            conn.execute(
                "UPDATE tasks SET status = 'failed_exhausted', commit_sha = '' WHERE run_id = ? AND card_id = 'c2'",
                (r["runId"],),
            )
        fp = compute_diff_fingerprint({
            "projectId": self.p1["id"],
            "baseCommit": base_sha,
            "cards": [
                {"cardId": "c1", "commitSha": card_sha, "paths": ["src/c1.py"]},
                {"cardId": "c2", "commitSha": "", "paths": ["src/c2.py"]},
            ],
        })

        # 1. blocking: None stays blocking + partial-success ready_to_accept also surfaces card_failed
        st0 = self.store.task_states_map()[r["taskRef"]]
        self.assertTrue(st0["needs_human"])
        self.assertEqual(st0["needs_human_group"], "approval")
        self.assertEqual(st0["needs_human_reasons"], ["pending_decision", "ready_to_accept", "card_failed"])

        # Confirm decision so review states take center stage
        with self.store._tx() as (conn, pending):
            self.store._append_event(
                conn, pending,
                kind="decision_confirmed",
                project_id=self.p1["id"],
                task_ref=r["taskRef"],
                text="ok",
                meta={"decisionId": "dec-none-blocking", "selectedOption": "A"},
            )

        # 2. Real aggregate_committee_verdict: all timed_out -> review_unavailable
        agg_to = aggregate_committee_verdict(
            [{"role": "codex", "status": "timed_out", "verdict": "blocker", "findings": []}],
            task_ref=r["taskRef"], mode="committee", diff_fingerprint=fp,
            triggered_by="user", expected_reviewers=1,
        )
        with self.store._tx() as (conn, _):
            conn.execute("UPDATE runs SET review_result_json = ? WHERE run_id = ?", (json.dumps(agg_to), r["runId"]))
        self.assertIn("review_unavailable", self.store.task_states_map()[r["taskRef"]]["needs_human_reasons"])
        self.assertNotIn("review_blocked", self.store.task_states_map()[r["taskRef"]]["needs_human_reasons"])

        # 3. Real aggregate_committee_verdict: partial committee invalid_output -> incomplete concern blocksRelease -> review_unavailable
        agg_partial = aggregate_committee_verdict(
            [
                {"role": "codex", "status": "completed", "verdict": "pass", "findings": []},
                {"role": "antigravity", "status": "invalid_output", "verdict": "blocker", "findings": []},
            ],
            task_ref=r["taskRef"], mode="committee", diff_fingerprint=fp,
            triggered_by="user", expected_reviewers=2,
        )
        with self.store._tx() as (conn, _):
            conn.execute("UPDATE runs SET review_result_json = ? WHERE run_id = ?", (json.dumps(agg_partial), r["runId"]))
        st_partial = self.store.task_states_map()[r["taskRef"]]
        self.assertIn("review_unavailable", st_partial["needs_human_reasons"])
        self.assertNotIn("review_blocked", st_partial["needs_human_reasons"])

        # 4. Real aggregate_committee_verdict: completed reviewer blocker with 0 findings -> MUST stay review_blocked
        agg_blk = aggregate_committee_verdict(
            [{"role": "codex", "status": "completed", "verdict": "blocker", "findings": []}],
            task_ref=r["taskRef"], mode="committee", diff_fingerprint=fp,
            triggered_by="user", expected_reviewers=1,
        )
        with self.store._tx() as (conn, _):
            conn.execute("UPDATE runs SET review_result_json = ? WHERE run_id = ?", (json.dumps(agg_blk), r["runId"]))
        st_blk = self.store.task_states_map()[r["taskRef"]]
        self.assertIn("review_blocked", st_blk["needs_human_reasons"])
        self.assertNotIn("review_unavailable", st_blk["needs_human_reasons"])

        # 5. update_run_meta (rename / archive / unarchive) must return accurate needs_human
        renamed = self.store.update_run_meta(r["taskRef"], action="rename", title="Renamed Ready Task")
        self.assertTrue(renamed["needs_human"])
        self.assertEqual(renamed["needs_human_group"], "review_blocked")
        self.assertIn("review_blocked", renamed["needs_human_reasons"])
        archived = self.store.update_run_meta(r["taskRef"], action="archive")
        self.assertFalse(archived["needs_human"])
        unarchived = self.store.update_run_meta(r["taskRef"], action="unarchive")
        self.assertTrue(unarchived["needs_human"])
        self.assertIn("review_blocked", unarchived["needs_human_reasons"])

        # 6. Explicit blocksRelease=False even with verdict="blocker" must not block
        with self.store._tx() as (conn, _):
            conn.execute(
                "UPDATE runs SET review_result_json = ? WHERE run_id = ?",
                (json.dumps({"diffFingerprint": fp, "verdict": "blocker", "blocksRelease": False, "findings": [], "reviewers": []}), r["runId"]),
            )
        st_noblock = self.store.task_states_map()[r["taskRef"]]
        self.assertNotIn("review_blocked", st_noblock["needs_human_reasons"])
        self.assertNotIn("review_unavailable", st_noblock["needs_human_reasons"])

        # 7. Turbo auto-review failure event (review_result_json is NULL) surfaces review_unavailable until fresh pass
        with self.store._tx() as (conn, _):
            conn.execute("UPDATE runs SET review_result_json = NULL WHERE run_id = ?", (r["runId"],))
        self.store.emit_event(
            kind="review_blocked",
            project_id=self.p1["id"],
            task_ref=r["taskRef"],
            text="no reviewer",
            meta={"autoReviewError": "review_no_configured_reviewer", "diffFingerprint": fp},
            only_if_status="ready_to_accept",
            require_active=True,
        )
        st_auto = self.store.task_states_map()[r["taskRef"]]
        self.assertEqual(st_auto["needs_human_group"], "review_blocked")
        self.assertIn("review_unavailable", st_auto["needs_human_reasons"])
        # Once a fresh passing review lands for the same fingerprint, review_unavailable clears
        agg_pass = aggregate_committee_verdict(
            [{"role": "codex", "status": "completed", "verdict": "pass", "findings": []}],
            task_ref=r["taskRef"], mode="committee", diff_fingerprint=fp,
            triggered_by="user", expected_reviewers=1,
        )
        with self.store._tx() as (conn, _):
            conn.execute("UPDATE runs SET review_result_json = ? WHERE run_id = ?", (json.dumps(agg_pass), r["runId"]))
        st_pass = self.store.task_states_map()[r["taskRef"]]
        self.assertNotIn("review_unavailable", st_pass["needs_human_reasons"])
        self.assertEqual(st_pass["needs_human_group"], "ready_to_accept")

        # 8. Orphaned project_id (e.g. legacy DB with FK off) must be treated as hidden -> needs_human=False
        import sqlite3
        raw_conn = sqlite3.connect(str(self.root / "teamup.sqlite3"))
        try:
            raw_conn.execute("PRAGMA foreign_keys = OFF")
            raw_conn.execute("UPDATE runs SET project_id = 'proj-ghost-missing' WHERE run_id = ?", (r["runId"],))
            raw_conn.commit()
        finally:
            raw_conn.close()
        self.assertFalse(self.store.task_states_map()[r["taskRef"]]["needs_human"])


class TestV094FrontendContracts(unittest.TestCase):
    def test_pure_lf_and_html_anchors(self) -> None:
        files = [
            REPO_ROOT / "src/teamupd/store.py",
            REPO_ROOT / "src/teamupd/scheduler.py",
            REPO_ROOT / "src/teamupd/server_ops_routes.py",
            REPO_ROOT / "window/kimi_vendor/index.html",
            REPO_ROOT / "window/kimi_vendor/styles.css",
            REPO_ROOT / "window/kimi_vendor/workbench.js",
            REPO_ROOT / "window/kimi_vendor/workbench-diff.js",
            REPO_ROOT / "window/kimi_vendor/workbench-gantt.js",
            REPO_ROOT / "window/kimi_vendor/sw.js",
            REPO_ROOT / "window/kimi_vendor/i18n.js",
            REPO_ROOT / "window/kimi_vendor/locales/zh-CN.js",
            REPO_ROOT / "window/kimi_vendor/locales/en.js",
            REPO_ROOT / "window/kimi_vendor/locales/ja.js",
            REPO_ROOT / "window/kimi_vendor/locales/ko.js",
            REPO_ROOT / "window/kimi_vendor/locales/es.js",
            REPO_ROOT / "window/kimi_vendor/locales/de.js",
        ]
        for f in files:
            self.assertNotIn(b"\r", f.read_bytes(), f"CR found in {f}")
        html = (REPO_ROOT / "window/kimi_vendor/index.html").read_text(encoding="utf-8")
        for marker in (
            'id="sidebar-needs-you-btn"',
            'id="sidebar-needs-you-count"',
            'id="v5-quota-low-hint"',
            'id="diff-file-index"',
        ):
            self.assertIn(marker, html)
        sw = (REPO_ROOT / "window/kimi_vendor/sw.js").read_text(encoding="utf-8")
        self.assertIn("teamup-static-shell-v094-r1", sw)
        i18n_src = (REPO_ROOT / "window/kimi_vendor/i18n.js").read_text(encoding="utf-8")
        for cls in ("needs-you-item-title", "needs-you-proj-tag", "diff-file-index-path", "u1-card-file-chip"):
            self.assertIn(f'"{cls}"', i18n_src)
        wb_src = (REPO_ROOT / "window/kimi_vendor/workbench.js").read_text(encoding="utf-8")
        self.assertNotIn("let projectsLoadSeq =", wb_src)
        self.assertIn("replayedEventCount", wb_src)
        gantt_src = (REPO_ROOT / "window/kimi_vendor/workbench-gantt.js").read_text(encoding="utf-8")
        self.assertIn("还有 ${reportedFiles.length - 40} 个文件", gantt_src)

    def test_s2_shared_pool_dedup_and_stale_unknown_vm(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        wb_text = (REPO_ROOT / "window/kimi_vendor/workbench.js").read_text(encoding="utf-8")
        js_harness = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
function extractFn(name) {
  const idx = src.indexOf(`function ${name}(`);
  if (idx < 0) throw new Error("Missing " + name);
  let depth = 0, start = src.indexOf("{", idx), end = -1;
  for (let i = start; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}") { depth--; if (depth === 0) { end = i + 1; break; } }
  }
  return src.slice(idx, end);
}
const code = `(() => {
  let liveQuotaPoolsData = null;
  let modelsCatalog = {};
  const dynamicModeRoles = () => ["codex", "antigravity", "opencode"];
  const normalizeQuotaPoolsArray = (p) => Array.isArray(p) ? p : (p && typeof p === "object" ? Object.values(p) : []);
  ${extractFn("validPoolSubPools")}
  ${extractFn("selectPoolSubPoolsForModel")}
  ${extractFn("minPoolPct")}
  ${extractFn("computeTrustedLowQuotaPools")}
  return { computeTrustedLowQuotaPools };
})()`;
const { computeTrustedLowQuotaPools } = eval(code);

// Shared pool bound to 2 roles must be counted ONCE, healthy pool excluded
const res1 = computeTrustedLowQuotaPools({
  cache: { stale: false },
  bindings: { codex: "pool-shared", antigravity: "pool-shared", opencode: "pool-ok" },
  pools: [
    { id: "pool-shared", ok: true, supported: true, stale: false, subPools: [{ name: "5h", pct: 12 }] },
    { id: "pool-ok", ok: true, supported: true, stale: false, subPools: [{ name: "5h", pct: 80 }] },
    { id: "pool-unavail", ok: true, supported: false, stale: false, subPools: [{ name: "5h", pct: 0 }] },
  ],
});
if (!res1.known || res1.lowCount !== 1) {
  throw new Error("Expected known=true, lowCount=1, got " + JSON.stringify(res1));
}

// Stale cache must return known=false, lowCount=0
const res2 = computeTrustedLowQuotaPools({
  cache: { stale: true },
  bindings: { codex: "pool-shared" },
  pools: [{ id: "pool-shared", ok: true, supported: true, stale: false, subPools: [{ name: "5h", pct: 5 }] }],
});
if (res2.known || res2.lowCount !== 0) {
  throw new Error("Stale cache must not trigger alert: " + JSON.stringify(res2));
}

// Unsupported / empty pools must return known=false
const res3 = computeTrustedLowQuotaPools({ cache: { stale: false }, bindings: {}, pools: [] });
if (res3.known || res3.lowCount !== 0) {
  throw new Error("Empty pools must be unknown: " + JSON.stringify(res3));
}

// Unbound backup pool with low pct must NOT trigger when bindings is empty
const res4 = computeTrustedLowQuotaPools({
  cache: { stale: false },
  bindings: {},
  pools: [{ id: "backup-low", ok: true, status: "ok", supported: true, stale: false, subPools: [{ name: "5h", pct: 3 }] }],
});
if (res4.known || res4.lowCount !== 0) {
  throw new Error("Unbound pools must not trigger alert: " + JSON.stringify(res4));
}

// Bound pool with non-ok status must NOT trigger
const res5 = computeTrustedLowQuotaPools({
  cache: { stale: false },
  bindings: { codex: "pool-err" },
  pools: [{ id: "pool-err", ok: true, status: "auth_expired", supported: true, stale: false, subPools: [{ name: "5h", pct: 1 }] }],
});
if (res5.known || res5.lowCount !== 0) {
  throw new Error("Non-ok status pool must not trigger alert: " + JSON.stringify(res5));
}
console.log("S2_VM_OK");
"""
        proc = subprocess.run(
            [node, "-e", js_harness, str(REPO_ROOT / "window/kimi_vendor/workbench.js")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("S2_VM_OK", proc.stdout)

    def test_s3a_diff_file_index_filter_flags_and_jump_vm(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        js_harness = r"""
const fs = require("fs");
const diffModPath = process.argv[1];
class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.className = "";
    this.dataset = {};
    this.attrs = {};
    this.listeners = {};
    this.style = {};
    this.textContent = "";
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.value = "";
    this.scrolled = 0;
    this.focused = 0;
    this.classList = {
      toggle: (cls, force) => {
        const set = new Set(this.className.split(/\s+/).filter(Boolean));
        const add = force === undefined ? !set.has(cls) : Boolean(force);
        if (add) set.add(cls); else set.delete(cls);
        this.className = [...set].join(" ");
      },
      contains: (cls) => this.className.split(/\s+/).includes(cls),
    };
  }
  append(...items) {
    for (const it of items) {
      if (typeof it === "string") this.children.push({ tagName: "#TEXT", textContent: it, children: [], dataset: {}, attrs: {}, className: "" });
      else if (it) this.children.push(it);
    }
  }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }
  click() { for (const fn of (this.listeners.click || [])) fn({ preventDefault(){}, stopPropagation(){} }); }
  scrollIntoView() { this.scrolled += 1; }
  focus() { this.focused += 1; }
  contains() { return false; }
  _walk(out = []) {
    for (const c of this.children) {
      out.push(c);
      if (typeof c._walk === "function") c._walk(out);
    }
    return out;
  }
  _matches(sel) {
    const parts = sel.split(",").map((s) => s.trim());
    return parts.some((p) => {
      if (p.includes(":not(")) p = p.split(":not(")[0];
      if (p === "details[open]") return this.tagName === "DETAILS" && this.open;
      if (p === "summary") return this.tagName === "SUMMARY";
      if (p.startsWith("details.")) return this.tagName === "DETAILS" && this.classList.contains(p.slice(8));
      if (p.startsWith("input.")) return this.tagName === "INPUT" && this.classList.contains(p.slice(6));
      if (p.startsWith(".")) return p.slice(1).split(".").every((c) => this.classList.contains(c));
      return false;
    });
  }
  querySelectorAll(sel) { return this._walk().filter((el) => typeof el._matches === "function" && el._matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
global.document = {
  activeElement: null,
  createElement: (t) => new El(t),
  createTextNode: (t) => ({ tagName: "#TEXT", textContent: String(t), children: [], dataset: {}, attrs: {}, className: "" }),
  getElementById: () => null,
};
global.window = { SANYUAN_SAMPLE: {} };
const mod = require(diffModPath);
const diffResults = new El("div");
const diffFileIndex = new El("div");
const diffRole = new El("select");
const diffStatus = new El("p");
const diffLoad = new El("button");
const split = new El("button");
const unified = new El("button");
const node = (tag, text, cls) => { const e = new El(tag); if (text) e.textContent = text; if (cls) e.className = cls; return e; };
const ctx = {
  diffRole, diffStatus, diffResults, diffFileIndex, diffLoad, split, unified,
  diffMessage: "", activeDiffCardId: "c1", diffSequence: 1, diffTruncated: false,
  diffPendingFilePath: "", diffMode: "unified", shownTask: "", shownRoles: "", shownAttempts: new Map(),
  diffFiles: [
    { path: "src/a.py", status: "modified", additions: 2, deletions: 1, unified: "@@ -1,2 +1,3 @@\n+x = '[SECRET_REDACTED]'\n-y = 1\n" },
    { path: "assets/logo.png", status: "added", content: "omitted", omittedReason: "binary file", additions: 0, deletions: 0 },
    { path: "src/big.py", status: "modified", truncated: true, unified: "@@ -10,2 +10,2 @@\n+pass\n", additions: 100, deletions: 5 },
  ],
  node, svgIcon: () => new El("svg"), humanRoleName: (r) => r, hostOrigin: () => ["CLI", "", "cli"],
  trackUiEvent: () => {}, apiJson: async () => ({ ok: true }), findActiveTask: () => null, resolveTaskRef: () => "",
  taskOwnerProjectId: () => "", isCurrentlyViewing: () => true, isActiveLiveSnapshotTask: () => false,
  isTerminalTaskStatus: () => false, canLoadTaskDiff: () => false, getEffectiveSnapshot: () => ({ snapshot: {} }),
  getSnapshotLeadRole: () => "codex", activeDisplayRoles: () => [], isSnapshotStale: () => false,
  branchBlockReason: () => null, snapshotBlockRecords: () => [], publicBlockReason: () => null,
  blockReasonText: () => "", blockedReasonDisplay: () => "", classifyPoolGroup: () => "green",
  setDrawer: () => {}, clearDiff: () => {}, loadTaskConclusions: async () => {},
};
const diff = mod.createWorkbenchDiff(ctx);
diff.renderDiff();
if (diffFileIndex.hidden) throw new Error("diffFileIndex must be visible");
const items = diffFileIndex.querySelectorAll(".diff-file-index-item");
if (items.length !== 3) throw new Error("Expected 3 index items, got " + items.length);
const dumpText = (el) => (el.textContent || "") + el.children.map(dumpText).join(" ");
const txtAll = dumpText(diffFileIndex);
for (const expected of ["文件 3", "基于任务基线至当前卡片提交", "已脱敏", "二进制", "截断"]) {
  if (!txtAll.includes(expected)) throw new Error("Missing token in index: " + expected);
}
// Click item 3 (src/big.py) -> opens details & scrolls first hunk
items[2].click();
const detailsList = diffResults.querySelectorAll(".workbench-diff-file");
if (!detailsList[2].open) throw new Error("Target file details did not open");
const firstHunk = detailsList[2].querySelector(".diff-row.is-hunk");
if (!firstHunk || firstHunk.scrolled < 1) throw new Error("First hunk was not scrolled into view");
// Filter input narrows list AND preserves exact DOM input element (CJK IME safe)
const filterInput = diffFileIndex.querySelector("input.diff-file-filter-input");
filterInput.value = "logo";
for (const fn of (filterInput.listeners.input || [])) fn();
const filterInputAfter = diffFileIndex.querySelector("input.diff-file-filter-input");
if (filterInputAfter !== filterInput) {
  throw new Error("Filter input was recreated on input event (breaks IME)");
}
const filteredItems = diffFileIndex.querySelectorAll(".diff-file-index-item");
if (filteredItems.length !== 1 || filteredItems[0].dataset.path !== "assets/logo.png") {
  throw new Error("Filter failed: " + filteredItems.length);
}
// Unmatched diffPendingFilePath must be cleared after renderDiff
ctx.diffPendingFilePath = "does/not/exist.py";
diff.renderDiff();
if (ctx.diffPendingFilePath !== "") {
  throw new Error("Unmatched diffPendingFilePath was not cleared: " + ctx.diffPendingFilePath);
}
diff.resetDiffFileIndex();
if (!diffFileIndex.hidden) throw new Error("resetDiffFileIndex did not hide index");
console.log("S3A_VM_OK");
"""
        proc = subprocess.run(
            [node, "-e", js_harness, str(REPO_ROOT / "window/kimi_vendor/workbench-diff.js")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("S3A_VM_OK", proc.stdout)

    def test_v094_i18n_6lang_translations_have_zero_cjk_leaks(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        js_harness = r"""
const fs = require("fs");
const path = require("path");
const dir = process.argv[1];
const packs = {};
global.window = {
  TeamUpI18n: { registerLocale: (code, pack) => { packs[code] = pack; } },
};
for (const code of ["zh-CN", "en", "ja", "ko", "es", "de"]) {
  eval(fs.readFileSync(path.join(dir, code + ".js"), "utf8"));
}
const samples = [
  "待我处理", "待拍板 / 待批准", "审查阻断", "评审端暂不可用", "需介入失败",
  "待批准", "任务失败", "卡片失败", "当前没有待你处理的任务", "显示全部项目",
  "状态未知", "基于任务基线至当前卡片提交", "筛选文件路径…", "无匹配文件",
  "二进制", "已省略", "截断", "已脱敏", "新增", "修改", "删除",
];
const dynSamples = [
  "1 个额度池偏低", "2 个额度池偏低", "文件 5", "本卡上报文件 3",
  "还有 12 个文件", "上次同步 14:20", "未找到匹配「abc」的项目或会话",
];
const cjkRe = /[\u4e00-\u9fff]/;
function translate(pack, text) {
  if (pack.keys && Object.prototype.hasOwnProperty.call(pack.keys, text)) return pack.keys[text];
  for (const [pat, rep] of (pack.rules || [])) {
    const re = new RegExp(pat);
    if (re.test(text)) return text.replace(re, rep);
  }
  return text;
}
for (const code of ["en", "ko", "es", "de"]) {
  for (const s of [...samples, ...dynSamples]) {
    const out = translate(packs[code], s);
    if (!out || out === s || cjkRe.test(out)) {
      throw new Error(`Untranslated or CJK leak for ${code}: ${s} -> ${out}`);
    }
  }
}
for (const s of [...samples, ...dynSamples]) {
  const out = translate(packs["ja"], s);
  if (!out || out === s) throw new Error(`Untranslated ja: ${s}`);
}
console.log("I18N_V094_OK");
"""
        proc = subprocess.run(
            [node, "-e", js_harness, str(REPO_ROOT / "window/kimi_vendor/locales")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("I18N_V094_OK", proc.stdout)

    def test_s1_load_projects_prunes_deleted_server_task_states_vm(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        js_harness = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
function extractFn(sig) {
  const idx = src.indexOf(sig);
  if (idx < 0) throw new Error("Missing " + sig);
  let depth = 0, start = src.indexOf("{", idx), end = -1;
  for (let i = start; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}") { depth--; if (depth === 0) { end = i + 1; break; } }
  }
  return src.slice(idx, end);
}
const code = `(() => {
  let taskManageSeq = 0;
  let projectManageSeq = 0;
  let projectsSyncError = false;
  let projectsLastSyncedAt = "";
  let activeProjectId = "p1";
  let activeTaskId = "live:TASK-KEEP";
  let activeView = "task";
  let v5Layer2Open = false;
  let v5Layer2Tab = "team";
  const renderActiveWorkspace = () => {};
  const renderQuotaDashboard = () => {};
  const findActiveTask = () => projects[0].tasks[0] || null;
  const loadTaskMessages = () => {};
  const render = () => {};
  const renderSidebarHeader = () => {};
  const renderV5TasksList = () => {};
  const isPrimaryLiveSnapshotTask = () => false;
  const loadTaskConclusions = () => {};
  const renderArchiveDrawer = () => {};
  const syncWorkbench = () => {};
  const loadPendingDrafts = () => {};
  const readHistoricalTaskStatus = () => {};
  const resetToEmptyProjectState = () => {};
  const activeProjectArchiveActions = new Set();
  const deletedDraftDiscussionIds = new Set();
  const archivedLiveTasks = new Set();
  const serverTaskStates = new Map([
    ["TASK-DELETED", { task_id: "TASK-DELETED", project_id: "p1", status: "failed", needs_human: true, needs_human_group: "failed", needs_human_reasons: ["run_failed"] }],
    ["TASK-KEEP", { task_id: "TASK-KEEP", project_id: "p1", status: "ready_to_accept", needs_human: true, needs_human_group: "ready_to_accept", needs_human_reasons: ["ready_to_accept"] }],
  ]);
  const projects = [{
    id: "p1", name: "Alpha", workspacePath: "/a", repoBranch: "main", createdAt: "", collapsed: false, folderDeleted: false, archived: false, showAllTasks: false,
    tasks: [
      { id: "live:TASK-DELETED", projectId: "p1", kind: "live", taskRef: "TASK-DELETED", liveTaskId: "TASK-DELETED", title: "Deleted", archived: false, needsHuman: true, needsHumanGroup: "failed", needsHumanReasons: ["run_failed"], events: [] },
      { id: "live:TASK-KEEP", projectId: "p1", kind: "live", taskRef: "TASK-KEEP", liveTaskId: "TASK-KEEP", title: "Keep", archived: false, needsHuman: true, needsHumanGroup: "ready_to_accept", needsHumanReasons: ["ready_to_accept"], events: [] },
      { id: "draft-local-1", projectId: "p1", kind: "draft", taskRef: "", title: "Local Draft", archived: false, events: [] },
    ],
  }];
  const resolveTaskRef = (t) => t?.taskRef || t?.liveTaskId || "";
  const findTaskByRef = (ref) => projects.flatMap((p) => p.tasks).find((t) => resolveTaskRef(t) === ref) || null;
  const applyLiveTerminal = () => {};
  const parseActivityTs = () => 0;
  const isProtectedActiveLiveTask = () => false;
  const persistLocalTaskStates = () => {};
  const renderSidebarTree = () => {};
  const renderV5TasksActiveList = () => {};
  const renderV5ArchivedProjectsList = () => {};
  const syncV5RailCounts = () => {};
  const selectTask = () => {};
  const projectActivityTs = () => 0;
  const taskActivityTs = () => 0;
  const apiJson = async () => ({
    ok: true,
    data: {
      projects: [{ id: "p1", name: "Alpha", workspacePath: "/a", repoBranch: "main", archived: false, deleted: false }],
      taskStates: {
        "TASK-KEEP": { task_id: "TASK-KEEP", project_id: "p1", status: "ready_to_accept", archived: false, deleted: false, needs_human: true, needs_human_group: "ready_to_accept", needs_human_reasons: ["ready_to_accept"] },
      },
      deletedDraftDiscussions: [],
      snapshotAt: "2026-12-30T00:00:00Z",
    },
  });
  ${extractFn("async function loadProjects()")}
  return { loadProjects, serverTaskStates, projects };
})()`;
(async () => {
  const env = eval(code);
  await env.loadProjects();
  if (env.serverTaskStates.has("TASK-DELETED")) {
    throw new Error("Stale TASK-DELETED was not pruned from serverTaskStates");
  }
  if (!env.serverTaskStates.has("TASK-KEEP")) {
    throw new Error("Active TASK-KEEP was erroneously pruned");
  }
  const ids = env.projects[0].tasks.map((t) => t.id);
  if (ids.includes("live:TASK-DELETED")) {
    throw new Error("Deleted live task was not removed from project tasks: " + JSON.stringify(ids));
  }
  if (!ids.includes("live:TASK-KEEP") || !ids.includes("draft-local-1")) {
    throw new Error("Expected TASK-KEEP and local draft to remain: " + JSON.stringify(ids));
  }
  console.log("S1_PRUNE_VM_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            [node, "-e", js_harness, str(REPO_ROOT / "window/kimi_vendor/workbench.js")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("S1_PRUNE_VM_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
