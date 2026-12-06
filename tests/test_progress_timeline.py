"""Murphy's-law unit tests for zero-intrusion progress & delivery timeline."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import headless_desktop
from trisession import dispatch_pool, headless_coordinator, snapshot


class ProgressTimelineBackendTests(unittest.TestCase):
    def test_extract_natural_summary_all_six_clis_and_redaction(self):
        # 1. Antigravity stream-json result
        ag_out = json.dumps({
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "conversation_id": "conv-1",
                "response": "## 完成摘要\n- 已新增 ASR 兜底适配器，336/336 单测全绿。\n```python\nsecret = 1\n```\n路径 D:\\demoapp-060\\src\\asr.py",
            },
        }).encode("utf-8")
        s_ag = headless_desktop._extract_natural_summary("antigravity", ag_out)
        self.assertIn("已新增 ASR 兜底适配器", s_ag)
        self.assertNotIn("```", s_ag)
        self.assertNotIn("D:\\demoapp-060", s_ag)
        self.assertIn("[本机路径]", s_ag)

        # 2. Codex JSONL agent_message + secret near truncation boundary
        pad = "说明" * 105
        secret = "sk-proj-ABCDEF1234567890SECRETTOKENXYZ99999"
        codex_out = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th-1"}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"{pad} {secret}"}}),
        ]).encode("utf-8")
        s_codex = headless_desktop._extract_natural_summary("codex", codex_out)
        self.assertLessEqual(len(s_codex), 220)
        self.assertNotIn("ABCDEF123456", s_codex)
        self.assertNotIn("sk-proj-", s_codex)

        # 3. DSH final event
        dsh_out = "\n".join([
            json.dumps({"type": "final", "sessionId": "s1", "reason": {"kind": "completed"}, "text": "完成 Electron 打包脚本并通过 smoke 验收。"}),
        ]).encode("utf-8")
        self.assertEqual(headless_desktop._extract_natural_summary("dsh", dsh_out), "完成 Electron 打包脚本并通过 smoke 验收。")

        # 4. OpenCode text parts
        oc_out = "\n".join([
            json.dumps({"type": "text", "part": {"text": "升级 Sourcing1688Adapter 支持双协议并补全单测。"}}),
        ]).encode("utf-8")
        self.assertIn("Sourcing1688Adapter", headless_desktop._extract_natural_summary("opencode", oc_out))

        # 5. Z-Code result response
        zc_out = json.dumps({"type": "result", "response": "补全前端路由测试，全部通过。"}).encode("utf-8")
        self.assertEqual(headless_desktop._extract_natural_summary("zcode", zc_out), "补全前端路由测试，全部通过。")

        # 6. Kimi Code assistant content blocks
        kc_out = "\n".join([
            json.dumps({"role": "assistant", "content": [{"type": "text", "text": "已完成 1688 公开商详只读解析。"}]}),
            json.dumps({"type": "session.resume_hint", "session_id": "k1"}),
        ]).encode("utf-8")
        self.assertEqual(headless_desktop._extract_natural_summary("kimicode", kc_out), "已完成 1688 公开商详只读解析。")

        # 7. Empty / garbage stdout never raises
        self.assertEqual(headless_desktop._extract_natural_summary("codex", b""), "")
        self.assertEqual(headless_desktop._extract_natural_summary("codex", b"\xff\xfenot-json"), "")

        # 8. Adversarial P0/P1 regressions:
        # (a) Secret-word KV near char 208 must NEVER produce a non-idempotent truncated [SECRET_REDACTED]
        kv_edge = json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": ("a" * 208) + " token: expired"},
        }).encode("utf-8")
        s_kv = headless_desktop._extract_natural_summary("codex", kv_edge)
        self.assertLessEqual(len(s_kv), 220)
        from trisession.readable_diff import redact_secrets_only
        self.assertEqual(redact_secrets_only(s_kv), s_kv)
        # (b) Markdown-split secret and path with spaces must be fully redacted/scrubbed
        md_secret = json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "完成 sk-**proj**-ABCDEF1234567890SECRET 和 `C`:\\Users\\John Doe\\Documents\\private.txt 测试"},
        }).encode("utf-8")
        s_md = headless_desktop._extract_natural_summary("codex", md_secret)
        self.assertNotIn("ABCDEF123456", s_md)
        self.assertNotIn("sk-proj-", s_md)
        self.assertNotIn("John Doe", s_md)
        self.assertNotIn("private.txt", s_md)
        self.assertIn("测试", s_md)
        # (c) Dict result field in dsh/zcode must fall through to text field
        dsh_dict_res = json.dumps({
            "type": "final", "sessionId": "s2", "reason": {"kind": "completed"},
            "result": {"ok": True}, "text": "实跑验证全部通过。",
        }).encode("utf-8")
        self.assertEqual(headless_desktop._extract_natural_summary("dsh", dsh_dict_res), "实跑验证全部通过。")

    def test_result_valid_final_summary_guards(self):
        base_ok = {
            "outcome": "completed",
            "exitCode": 0,
            "outputSha256": "a" * 64,
            "sessionSha256": "b" * 64,
        }
        self.assertTrue(headless_coordinator._result_valid({**base_ok, "finalSummary": "完成 1688 桥接与 12 项离线单测"}))
        # Reject empty, whitespace-only, oversized, control/format chars, raw secret, and non-completed outcome
        self.assertFalse(headless_coordinator._result_valid({**base_ok, "finalSummary": ""}))
        self.assertFalse(headless_coordinator._result_valid({**base_ok, "finalSummary": "   "}))
        self.assertFalse(headless_coordinator._result_valid({**base_ok, "finalSummary": "x" * 241}))
        self.assertFalse(headless_coordinator._result_valid({**base_ok, "finalSummary": "line1\nline2"}))
        self.assertFalse(headless_coordinator._result_valid({**base_ok, "finalSummary": "rtl\u202eoverride"}))
        self.assertFalse(headless_coordinator._result_valid({**base_ok, "finalSummary": "zw\u200bsp"}))
        self.assertFalse(headless_coordinator._result_valid({**base_ok, "finalSummary": "token sk-proj-ABCDEF1234567890SECRETTOKENXYZ99999"}))
        failed = {
            "outcome": "cli_failed",
            "reasonCode": "cli_exit",
            "exitCode": 1,
            "outputSha256": "a" * 64,
            "sessionSha256": "",
            "finalSummary": "should not be accepted on failure",
        }
        self.assertFalse(headless_coordinator._result_valid(failed))

    def test_compute_sealed_diff_stats_tracked_untracked_binary_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "new_text.py").write_bytes(b"a = 1\nb = 2\nc = 3")
            (root / "new_bin.bin").write_bytes(b"\x00\x01\x02\x03")
            (root / "huge.txt").write_bytes(b"x\n" * 600_000)

            def fake_git(*_args, **_kwargs):
                return b"12\t4\tsrc/app.py\x00-\t-\tassets/logo.png\x00"

            stats = headless_coordinator._compute_sealed_diff_stats(
                fake_git,
                root,
                root,
                "0" * 40,
                root,
                ["src/app.py", "assets/logo.png", "new_text.py", "new_bin.bin", "huge.txt"],
                [b"new_text.py", b"new_bin.bin", b"huge.txt", b"missing.py"],
            )
            self.assertEqual(stats, {"files": 5, "insertions": 15, "deletions": 4})

            def boom_git(*_args, **_kwargs):
                raise RuntimeError("git boom")

            fallback = headless_coordinator._compute_sealed_diff_stats(
                boom_git, root, root, "0" * 40, root, ["a.py", "b.py"], []
            )
            self.assertEqual(fallback, {"files": 2, "insertions": 0, "deletions": 0})

    def test_public_timeline_projects_sanitized_delivery_facts_only_for_passing_cards(self):
        from trisession.dispatch_spec import normalize_dispatch_pool

        conn = sqlite3.connect(":memory:", isolation_level=None)
        conn.executescript(
            """
            CREATE TABLE tasks(task_id TEXT PRIMARY KEY, created_at TEXT, status TEXT, updated_at TEXT);
            CREATE TABLE attempts(task_id TEXT, role TEXT, attempt_no TEXT, state TEXT, native_delivery_json TEXT);
            CREATE TABLE receipts(task_id TEXT, role TEXT, attempt_no TEXT, kind TEXT, state TEXT, created_at TEXT);
            """
        )
        conn.execute(
            "INSERT INTO tasks VALUES('t-1', '2026-12-07T01:00:00Z', 'active', '2026-12-07T01:05:00Z')"
        )
        approved = normalize_dispatch_pool({
            "cards": [
                {"cardId": "card-green", "title": "ASR 兜底适配器", "paths": ["src/asr.py"], "eligibleRoles": ["kimicode"], "summary": "Implement ASR fallback"},
                {"cardId": "card-run", "title": "Electron 打包", "paths": ["desktop/main.js"], "eligibleRoles": ["dsh"], "summary": "Implement packaging"},
            ]
        }) | {"baseCommit": "c" * 40, "projectWorkspace": r"D:\fixture"}
        conn.execute("BEGIN IMMEDIATE")
        dispatch_pool.initialize(conn, "t-1", approved)
        conn.commit()
        conn.execute(
            "UPDATE dispatch_pool_cards SET state='passed', role='kimicode', attempt=1, run_key='rk-1' WHERE task_id='t-1' AND card_id='card-green'"
        )
        conn.execute(
            "INSERT INTO dispatch_pool_runs(task_id,card_id,run_key,role,attempt,rescue,execution_task_id,reason,commit_sha,receipt_id,outcome_state,started_at,ended_at) "
            "VALUES('t-1','card-green','rk-1','kimicode',1,0,'exec-1',NULL,?,'rcp-1','passed','2026-12-07T01:01:00Z','2026-12-07T01:03:00Z')",
            ("a" * 40,),
        )
        conn.execute(
            "INSERT INTO attempts VALUES('exec-1','kimicode','1','handed_back',?)",
            (
                json.dumps({
                    "run": "run-1",
                    "changedPaths": ["src/asr.py", "../escape.txt", "C:\\bad\\path.py", "tests/test_asr.py"],
                    "changedCount": 2,
                    "diffStats": {"files": 2, "insertions": 120, "deletions": 8},
                    "result": {
                        "actualModel": "kimi-k2",
                        "verifyPassedCount": 2,
                        "verifyRequiredPassed": 2,
                        "finalSummary": "新增 ASR 兜底并通过全部离线单测，详见 D:\\demoapp-060\\src\\asr.py",
                    },
                }),
            ),
        )
        conn.execute(
            "UPDATE dispatch_pool_cards SET state='executing', role='dsh', attempt=1, run_key='rk-2' WHERE task_id='t-1' AND card_id='card-run'"
        )
        conn.execute(
            "INSERT INTO dispatch_pool_runs(task_id,card_id,run_key,role,attempt,rescue,execution_task_id,reason,commit_sha,receipt_id,outcome_state,started_at,ended_at) "
            "VALUES('t-1','card-run','rk-2','dsh',1,0,'exec-2',NULL,NULL,NULL,NULL,'2026-12-07T01:02:00Z',NULL)",
        )
        conn.execute(
            "INSERT INTO attempts VALUES('exec-2','dsh','1','claimed',?)",
            (json.dumps({"run": "run-2"}),),
        )
        tl = dispatch_pool.public_timeline(
            conn,
            "t-1",
            "TASK-11223344",
            approved,
            live_progress={"run-2": {"elapsedSec": 45.0, "fsChanges": 3, "lastTool": "run_command: npm run build"}},
        )
        by_id = {c["cardId"]: c for c in tl["cards"]}
        green = by_id["card-green"]
        self.assertIn("delivery", green)
        self.assertEqual(green["delivery"]["changedFiles"], ["src/asr.py", "tests/test_asr.py"])
        self.assertEqual(green["delivery"]["changedFileCount"], 2)
        self.assertEqual(green["delivery"]["diffStats"], {"files": 2, "insertions": 120, "deletions": 8})
        self.assertEqual(green["delivery"]["actualModel"], "kimi-k2")
        self.assertEqual(green["delivery"]["verifyPassedCount"], 2)
        self.assertIn("新增 ASR 兜底", green["delivery"]["deliverySummary"])
        self.assertNotIn("D:\\demoapp-060", green["delivery"]["deliverySummary"])
        # Verify snapshot public key allowlist covers all projected delivery keys
        for key in ("delivery", *green["delivery"].keys(), *green["delivery"]["diffStats"].keys()):
            self.assertIn(key, snapshot._PUBLIC_KEYS)

        running = by_id["card-run"]
        self.assertNotIn("delivery", running)
        self.assertEqual(running["liveProgress"]["lastTool"], "run_command: npm run build")

    def test_workbench_js_syntax_and_dynamic_pool_chat_contracts(self):
        wb = ROOT / "window" / "kimi_vendor" / "workbench.js"
        res = subprocess.run(["node", "--check", str(wb)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        src = wb.read_text(encoding="utf-8")
        # Must dynamically read leadRole instead of hardcoding roleId === "codex" in humanDeliverable
        hd_start = src.index("function humanDeliverable(")
        hd_body = src[hd_start:src.index("function formatShortTime(", hd_start)]
        self.assertIn("const leadRole = getSnapshotLeadRole(snapshot);", hd_body)
        self.assertNotIn('roleId === "codex"', hd_body)
        # Dynamic pool chat sync consumes liveProgress, deliverySummary, diffStats, changedFiles
        for token in (
            "function syncDynamicPoolChatEvents(",
            "function formatLiveProgressLine(",
            "function formatDeliveryDiffStats(",
            "card.liveProgress",
            "delivery.deliverySummary",
            "delivery.changedFiles",
            "chat-live-strip",
            "conc-title",
            "QUOTA_AUTO_REFRESH_INTERVAL_MS = 60000",
            "function maybeAutoRenewKimiPool(",
            "function triggerAutoQuotaRefresh(",
            "function syncQuotaAutoRefreshTimer(",
            "void triggerAutoQuotaRefresh({ minIntervalMs: 3000 });",
        ):
            self.assertIn(token, src)

    def test_workbench_quota_auto_refresh_and_kimi_auto_renew_behavior_in_node_vm(self):
        wb = ROOT / "window" / "kimi_vendor" / "workbench.js"
        js = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const sliceStart = src.indexOf("  const QUOTA_AUTO_REFRESH_INTERVAL_MS = 60000;");
const sliceEnd = src.indexOf("  const switchableApps = new Set(", sliceStart);
const code = src.slice(sliceStart, sliceEnd);

let now = 500000;
let intervalCb = null;
let intervalMs = 0;
let cleared = 0;
const calls = [];
const toasts = [];
let observedRenewals = 0;
const replies = [];
const poolLoginActivity = new Map();

const ctx = vm.createContext({
  Date: { now: () => now },
  document: { hidden: false, addEventListener: () => {} },
  window: {
    setInterval: (fn, ms) => { intervalCb = fn; intervalMs = ms; return 42; },
    clearInterval: () => { cleared += 1; intervalCb = null; },
  },
  activeView: "task",
  quotaManualRefreshActive: false,
  quotaReadRevision: 0,
  kimiLoginRevision: 0,
  liveQuotaPoolsData: null,
  liveQuotasOverride: null,
  ccSwitchAvailable: false,
  quotaSourceLabel: "",
  liveProvidersByRole: {},
  pendingProviderSwitches: [],
  poolLoginActivity,
  normalizeQuotaPoolsArray: (v) => (Array.isArray(v) ? v : []),
  observeKimiRenewal: (data) => {
    if (data?.kimiRenewal?.state === "active") { observedRenewals += 1; return true; }
    return false;
  },
  showToast: (m, t) => toasts.push([m, t]),
  updateComposerModelUi: () => {},
  renderQuotaDashboard: () => {},
  findActiveTask: () => null,
  renderTaskChatHistory: () => {},
  apiJson: async (url, opts) => {
    calls.push([url, opts?.method || "GET"]);
    if (url === "/api/quota-pools" || url === "/api/quota-pools/refresh") {
      return replies.shift() || { ok: true, data: { pools: [] } };
    }
    return { ok: true, data: {} };
  },
});

vm.runInContext(code, ctx);

async function main() {
  // 1. Passive GET sees Kimi refresh_pending -> automatically triggers silent POST /api/quota-pools/refresh
  replies.push(
    { ok: true, data: { pools: [{ id: "kimi-1", provider: "kimi_official", reauthRole: "kimicode", status: "refresh_pending" }] } },
    { ok: true, data: { pools: [{ id: "kimi-1", provider: "kimi_official", reauthRole: "kimicode", status: "refresh_pending" }], kimiRenewal: { mode: "renew", state: "active", poolId: "kimi-1" } } },
  );
  await ctx.refreshQuotasApi(false);
  await new Promise((r) => setImmediate(r));
  assert.equal(calls.filter(([u, m]) => u === "/api/quota-pools/refresh" && m === "POST").length, 1);
  assert.equal(observedRenewals, 1);
  assert.equal(toasts.length, 0);

  // 2. Cooldown blocks immediate duplicate Kimi auto-renew
  replies.push(
    { ok: true, data: { pools: [{ id: "kimi-1", provider: "kimi_official", reauthRole: "kimicode", status: "refresh_pending" }] } },
  );
  await ctx.refreshQuotasApi(false);
  await new Promise((r) => setImmediate(r));
  assert.equal(calls.filter(([u, m]) => u === "/api/quota-pools/refresh" && m === "POST").length, 1);

  // 3. Entering quota view starts 60s timer and silently refreshes without toast;
  // when Kimi failed earlier, periodic refresh excludes kimicode to prevent infinite retry/toast loop
  poolLoginActivity.set("kimi-1", { error: true, receipt: "login-aaa" });
  ctx.activeView = "quota";
  ctx.syncQuotaAutoRefreshTimer();
  assert.equal(intervalMs, 60000);
  now += 61000;
  replies.push({ ok: true, data: { pools: [{ id: "kimi-1", provider: "kimi_official", reauthRole: "kimicode", status: "ok" }] } });
  intervalCb();
  await new Promise((r) => setImmediate(r));
  const postCalls = calls.filter(([u, m]) => u === "/api/quota-pools/refresh" && m === "POST");
  assert.equal(postCalls.length, 2);
  assert.equal(toasts.length, 0);

  // 4. Leaving quota view clears the 60s timer cleanly
  ctx.activeView = "task";
  ctx.syncQuotaAutoRefreshTimer();
  assert.equal(cleared, 1);
}
main().catch((err) => { console.error(err); process.exitCode = 1; });
"""
        res = subprocess.run(["node", "-e", js, str(wb)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_workbench_dynamic_pool_rescued_passed_and_order_in_node_vm(self):
        wb = ROOT / "window" / "kimi_vendor" / "workbench.js"
        js = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("  function formatShortTime(");
const end = src.indexOf("  function findActiveProject(", start);
const code = src.slice(start, end);

const ctx = vm.createContext({
  Date,
  getSnapshotLeadRole: (snap) => snap?.controlRole || "antigravity",
  humanRoleName: (r) => ({ antigravity: "Antigravity", codex: "Codex", dsh: "DSH", kimicode: "Kimi Code" }[r] || r),
  classifyLiveAgentState: () => ({ planState: "executing" }),
  blockReasonText: (c) => c || "",
});
vm.runInContext(code, ctx);

const liveTask = { events: [] };
const snap1 = {
  controlRole: "antigravity",
  snapshotAt: "2026-12-07T02:00:00Z",
  task: { id: "TASK-11112222", stage: { label: "执行中" } },
};
// Step 1: card executing
ctx.syncDynamicPoolChatEvents(liveTask, snap1, {
  mode: "dynamic_pool",
  counts: { total: 1, green: 0, running: 1, unclaimed: 0, red: 0 },
  cards: [{
    cardId: "c1", title: "ASR 兜底", status: "executing", assignedRole: "dsh",
    liveProgress: { elapsedSec: 120, fsChanges: 3, lastTool: "pytest" },
    runs: [{ attempt: 1, kind: "worker", role: "dsh", status: "executing" }],
  }],
}, null);
assert.equal(liveTask.events.length, 2);
assert.equal(liveTask.events[0]._poolKey, "pool-card:c1");
assert.equal(liveTask.events[1]._poolKey, "pool-lead:TASK-11112222");

// Step 2: card fails exhausted -> lead rescues -> rescued_passed!
ctx.syncDynamicPoolChatEvents(liveTask, snap1, {
  mode: "dynamic_pool",
  terminal: true,
  counts: { total: 1, green: 1, running: 0, unclaimed: 0, red: 0 },
  cards: [{
    cardId: "c1", title: "ASR 兜底", status: "rescued_passed", assignedRole: "antigravity",
    commitSha: "abcdef1234567890",
    delivery: { deliverySummary: "已由主控兜底修复并通过单测", changedFiles: ["src/asr.py"], diffStats: { files: 1, insertions: 20, deletions: 5 } },
    runs: [
      { attempt: 1, kind: "worker", role: "dsh", status: "failed_exhausted", reasonZh: "沙箱 ACL 失败" },
      { attempt: 1, kind: "rescue", role: "antigravity", status: "rescued_passed" },
    ],
  }],
}, null);
assert.deepEqual(
  liveTask.events.map((e) => [e._poolKey, e.kind]),
  [
    ["pool-run:c1:1:worker", "worker-report"],
    ["pool-card:c1", "conclusion"],
    ["pool-lead:TASK-11112222", "worker-report"],
  ],
);
assert.ok(liveTask.events[0].summaryText.includes("已转交 Antigravity 兜底接手"));
assert.equal(liveTask.events[1].badgeText, "兜底交付 · c1");
assert.equal(liveTask.events[1].canDiff, false);
assert.equal(liveTask.events[1].summaryText, "已由主控兜底修复并通过单测");

// Step 3: card back to queued removes stale executing bubble
const liveTask2 = { events: [] };
ctx.syncDynamicPoolChatEvents(liveTask2, snap1, {
  mode: "dynamic_pool",
  counts: { total: 1, green: 0, running: 1, unclaimed: 0, red: 0 },
  cards: [{ cardId: "c2", title: "测试卡", status: "executing", assignedRole: "codex", runs: [] }],
}, null);
ctx.syncDynamicPoolChatEvents(liveTask2, snap1, {
  mode: "dynamic_pool",
  counts: { total: 1, green: 0, running: 0, unclaimed: 1, red: 0 },
  cards: [{ cardId: "c2", title: "测试卡", status: "queued", assignedRole: null, runs: [] }],
}, null);
assert.deepEqual(liveTask2.events.map((e) => e._poolKey), ["pool-lead:TASK-11112222"]);
"""
        res = subprocess.run(["node", "-e", js, str(wb)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, msg=res.stderr)


if __name__ == "__main__":
    unittest.main()
