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

function makeSnap({ attempt = 1, pendingApprovals = null } = {}) {
  return {
    ok: true, online: true, snapshotAt: "2026-12-20T10:00:00Z",
    activeTasks: [{ taskRef: "TASK-MODAL1", projectId: "default", title: "Consult Check", phase: "collect_ready", collectReady: true, hasPendingFinal: true, counts: { total: 1, green: 1, red: 0, running: 0, queued: 0 } }],
    pendingApprovals: pendingApprovals || [{ taskRef: "TASK-MODAL1", requestId: "r-1", kind: "final_accept" }],
    task: {
      id: "TASK-MODAL1", projectId: "default", title: "Consult Check",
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
  const get = (id, tag = "div") => {
    if (!els.has(id)) els.set(id, makeEl(id, tag));
    return els.get(id);
  };
  const modal = get("approval-modal");
  modal.hidden = true;
  const laterBtn = get("approval-modal-later", "button");
  const alertBtn = get("approval-alert-btn", "button");
  class FakeES { addEventListener() {} close() {} }
  const win = {
    SANYUAN_SAMPLE: snap,
    localStorage,
    sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
    EventSource: FakeES,
    location: { origin: "http://127.0.0.1:8766", protocol: "http:", host: "127.0.0.1:8766", pathname: "/", search: "", hash: "" },
    innerWidth: 1440, innerHeight: 900,
    matchMedia: () => ({ matches: true, addEventListener() {} }),
    addEventListener() {},
    requestAnimationFrame: (fn) => { fn(); return 1; },
    setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
    navigator: { clipboard: { writeText: async () => {} } },
    fetch: async (url) => {
      const u = String(url);
      if (u.includes("/api/projects")) return { ok: true, status: 200, json: async () => ({ ok: true, projects: [{ id: "default", name: "p", workspace_path: "/ws" }], taskStates: {} }) };
      if (u.includes("/api/snapshot")) return { ok: true, status: 200, json: async () => ({ ok: true, online: true, stale: false, snapshot: snap }) };
      if (u.includes("/conclusions")) return { ok: true, status: 200, json: async () => ({ ok: true, artifactType: "consult", decisions: [], conclusions: [] }) };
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
  return { modal, laterBtn, alertBtn };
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
