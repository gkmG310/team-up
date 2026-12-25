"""E3 regression tests: SSE zero-loss watermark seam, dispatchId cancel fence,
write idempotency fingerprints, and KeepAwake wiring."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd import daemon as daemon_module
from teamupd.quota_bridge import QuotaAndModelBridge
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import StoreError, TeamUpStore
from teamupd.workers import HostCliInfo, WorkerRunOutcome


VENDOR = ROOT / "window" / "kimi_vendor"
WORKBENCH = VENDOR / "workbench.js"
SSE_GATE = VENDOR / "workbench-sse.js"


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def _completed_outcome() -> WorkerRunOutcome:
    return WorkerRunOutcome(
        completed=True,
        reason_code="completed",
        parsed_completed=True,
        exit_code=0,
        elapsed_sec=0.01,
        fs_changes=0,
        summary="done",
    )


def _consult_cards(*card_ids: str) -> list[dict[str, object]]:
    return [
        {
            "cardId": card_id,
            "title": card_id,
            "summary": f"run {card_id}",
            "paths": [],
            "eligibleRoles": ["codex"],
        }
        for card_id in card_ids
    ]


class _Runtime:
    name = "local_worktree"

    def prune_terminal_worktrees(self, candidates) -> None:
        return None

    def prune_worktree(self, **_kwargs) -> None:
        return None

    def worktree_diff_stat(self, worktree_path: str, mount_targets: list[str]) -> str:
        return ""


class _KimiRenewal:
    def capability_status(self) -> dict[str, object]:
        return {"wired": False, "supported": False}

    def peek_status(self):
        return None

    def stop(self, timeout: float = 5.0) -> None:
        return None


class _FakeKeepAwake:
    def __init__(self) -> None:
        self.calls: list[bool] = []
        self.active = False
        self.closed = False

    def set_active(self, active: bool) -> None:
        self.active = bool(active)
        self.calls.append(bool(active))

    def status(self) -> dict[str, object]:
        return {
            "wired": True,
            "enabled": True,
            "active": self.active,
            "supported": True,
            "mode": "fake_keep_awake",
        }

    def close(self) -> None:
        self.active = False
        self.closed = True


def _http_json(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=8.0)
    headers = {
        "Content-Type": "application/json",
        "Origin": f"http://127.0.0.1:{port}",
    }
    try:
        connection.request(
            method,
            path,
            body=json.dumps(body).encode("utf-8") if body is not None else None,
            headers=headers,
        )
        response = connection.getresponse()
        raw = response.read()
        return int(response.status), json.loads(raw.decode("utf-8")) if raw else {}
    finally:
        connection.close()


class SseWatermarkNodeTests(unittest.TestCase):
    def test_workbench_sse_gate_watermark_zero_loss_overflow_and_epoch_reset(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const ctx = vm.createContext({ console, assert });
vm.runInContext(src, ctx, { filename: "workbench-sse.js" });
const api = vm.runInContext("globalThis.TeamUpSseWatermark", ctx);
assert.ok(api && typeof api.createSseWatermarkGate === "function", "globalThis.TeamUpSseWatermark exported");

const gate = api.createSseWatermarkGate({ maxBuffer: 5 });
const delivered = [];
gate.beginSync();
assert.strictEqual(gate.syncing, true, "beginSync enters syncing state");

// Live events arrive while history is in flight; one is a duplicate of history H=101.
gate.onSseEvent({ seq: 105, id: "e105" }, (ev) => delivered.push(ev));
gate.onSseEvent({ seq: 101, id: "e101" }, (ev) => delivered.push(ev));
gate.onSseEvent({ seq: 103, id: "e103" }, (ev) => delivered.push(ev));
gate.onSseEvent({ seq: 102, id: "e102" }, (ev) => delivered.push(ev));
gate.onSseEvent({ seq: 104, id: "e104" }, (ev) => delivered.push(ev));
assert.strictEqual(delivered.length, 0, "nothing may be delivered while syncing");
assert.strictEqual(gate.overflow, false, "within maxBuffer does not mark overflow");

const res = gate.commitHistoryWatermark(101, (ev) => delivered.push(ev));
assert.strictEqual(res.watermark, 105);
assert.strictEqual(res.drainedCount, 4);
assert.strictEqual(res.droppedCount, 1);
assert.strictEqual(res.overflow, false);
assert.strictEqual(gate.syncing, false);
assert.deepStrictEqual(delivered.map((ev) => ev.seq), [102, 103, 104, 105], "ordered zero-loss drain");

// Hard cap overflow: exceeding maxBuffer stops buffering and signals overflow for resync.
const capGate = api.createSseWatermarkGate({ maxBuffer: 2 });
const capDelivered = [];
capGate.beginSync();
capGate.onSseEvent({ seq: 201, id: "c201" }, (ev) => capDelivered.push(ev));
capGate.onSseEvent({ seq: 202, id: "c202" }, (ev) => capDelivered.push(ev));
capGate.onSseEvent({ seq: 203, id: "c203" }, (ev) => capDelivered.push(ev));
assert.strictEqual(capGate.buffer.length, 2, "maxBuffer is enforced as a hard cap");
assert.strictEqual(capGate.overflow, true, "exceeding maxBuffer marks overflow");
const capRes = capGate.commitHistoryWatermark(200, (ev) => capDelivered.push(ev));
assert.strictEqual(capRes.overflow, true);
assert.strictEqual(capRes.drainedCount, 2);
assert.deepStrictEqual(capDelivered.map((ev) => ev.seq), [201, 202]);

// Direct live path: monotonic watermark drops stale/duplicate seq and advances.
gate.onSseEvent({ seq: 105, id: "dup105" }, (ev) => delivered.push(ev));
gate.onSseEvent({ seq: 106, id: "e106" }, (ev) => delivered.push(ev));
assert.strictEqual(delivered.length, 5);
assert.strictEqual(delivered[4].seq, 106);
assert.strictEqual(gate.watermark, 106);

// Non-integer seq events are deduped by id.
const auxiliary = [];
gate.onSseEvent({ id: "aux-1", kind: "workbench_sync" }, (ev) => auxiliary.push(ev));
gate.onSseEvent({ id: "aux-1", kind: "workbench_sync" }, (ev) => auxiliary.push(ev));
gate.onSseEvent({ id: "aux-2", kind: "workbench_sync" }, (ev) => auxiliary.push(ev));
assert.deepStrictEqual(auxiliary.map((ev) => ev.id), ["aux-1", "aux-2"]);

// Epoch change resets watermark, buffer and seenIds.
gate.beginSync();
gate.onSseEvent({ seq: 900, id: "old-epoch" }, (ev) => delivered.push(ev));
gate.resetForEpochChange();
assert.strictEqual(gate.watermark, 0);
assert.strictEqual(gate.buffer.length, 0);
assert.strictEqual(gate.seenIds.size, 0);
assert.strictEqual(gate.syncing, false);

const afterReset = [];
gate.beginSync();
gate.onSseEvent({ seq: 2, id: "new-2" }, (ev) => afterReset.push(ev));
const res2 = gate.commitHistoryWatermark(1, (ev) => afterReset.push(ev));
assert.strictEqual(res2.watermark, 2);
assert.deepStrictEqual(afterReset.map((ev) => ev.seq), [2]);
console.log("SSE_GATE_VM_OK");
"""
        proc = subprocess.run(
            ["node", "-e", script, str(SSE_GATE)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("SSE_GATE_VM_OK", proc.stdout)

    def test_workbench_subscribe_buffer_history_watermark_epoch_and_batched_ops_refresh(self) -> None:
        script = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const workbenchPath = process.argv[1];
const ssePath = process.argv[2];
const catalogSrc = fs.readFileSync(path.join(path.dirname(workbenchPath), "workbench-catalog.js"), "utf8");
const originalSrc = fs.readFileSync(workbenchPath, "utf8");
const sseSrc = fs.readFileSync(ssePath, "utf8");

const originalHook = "  function handleLiveChatEvent(ev, { advanceCursor = false, batchOpsStatus = false } = {}) {\n";
assert.ok(originalSrc.includes(originalHook), "handleLiveChatEvent signature present");
const injectedHook = originalHook
  + "    if (typeof window !== \"undefined\" && typeof window.__v071OnEvent === \"function\") window.__v071OnEvent(ev);\n";
let src = originalSrc.replace(originalHook, injectedHook);
const closure = "\n})();";
const closureAt = src.lastIndexOf(closure);
assert.ok(closureAt > 0, "workbench IIFE closure found");
const exposeApi = `
  window.__v071 = {
    sseGate,
    pollEventsOnce,
    connectEventStream,
    handleLiveChatEvent,
    syncServerEpoch,
    getLastEventSeq: () => lastEventSeq,
    getEventsMode: () => eventsMode,
    setLastEventSeq: (value) => { lastEventSeq = value; },
    clearSeen: () => seenPostEventIds.clear(),
    getSseFactoryName: () => sseGateFactory === createInlineSseWatermarkGate ? "inline" : "module",
  };
`;
src = src.slice(0, closureAt) + exposeApi + src.slice(closureAt);

function makeClassList() {
  const values = new Set();
  return {
    add(...items) { items.forEach((item) => values.add(item)); },
    remove(...items) { items.forEach((item) => values.delete(item)); },
    contains(item) { return values.has(item); },
    toggle(item, force) {
      if (force === undefined) force = !values.has(item);
      if (force) values.add(item); else values.delete(item);
      return Boolean(force);
    },
    _values: values,
  };
}

function makeEl(id = "", tag = "div") {
  const attrs = new Map();
  const listeners = new Map();
  const styleProps = new Map();
  const classList = makeClassList();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    classList,
    get className() { return [...classList._values].join(" "); },
    set className(value) {
      classList._values.clear();
      String(value || "").split(/\s+/).filter(Boolean).forEach((item) => classList.add(item));
    },
    dataset: {},
    style: {
      setProperty(key, value) { styleProps.set(key, String(value)); },
      getPropertyValue(key) { return styleProps.get(key) || ""; },
      removeProperty(key) { styleProps.delete(key); },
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
    setAttribute(key, value) { attrs.set(key, String(value)); },
    getAttribute(key) { return attrs.has(key) ? attrs.get(key) : null; },
    removeAttribute(key) { attrs.delete(key); },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener() {},
    dispatch(type, event = {}) {
      for (const fn of (listeners.get(type) || [])) {
        fn({ type, target: el, currentTarget: el, preventDefault() {}, stopPropagation() {}, ...event });
      }
    },
    querySelector(selector) { return el.querySelectorAll(selector)[0] || null; },
    querySelectorAll(selector) {
      const out = [];
      const walk = (item) => {
        if (!item || typeof item !== "object") return;
        if (selector.startsWith(".") && item.classList?.contains(selector.slice(1))) out.push(item);
        else if (!selector.startsWith(".") && String(item.tagName || "").toLowerCase() === selector.toLowerCase()) out.push(item);
        for (const child of (item.children || [])) walk(child);
      };
      for (const child of el.children) walk(child);
      return out;
    },
    closest() { return null; },
    contains(other) { return other === el; },
    append(...nodes) {
      for (const item of nodes) {
        if (!item) continue;
        el.children.push(item);
        if (tag === "select" && item.tagName === "OPTION") el.options.push(item);
      }
    },
    appendChild(item) { el.append(item); return item; },
    replaceChildren(...nodes) { el.children = []; el.options = []; el.append(...nodes); },
    remove() {},
    focus() {},
    blur() {},
    getBoundingClientRect() { return { left: 0, top: 0, width: 1200, height: 800, right: 1200, bottom: 800 }; },
    setPointerCapture() {},
    releasePointerCapture() {},
  };
  return el;
}

const elements = new Map();
function getEl(id, tag = "div") {
  if (!elements.has(id)) elements.set(id, makeEl(id, tag));
  return elements.get(id);
}
const body = makeEl("body", "body");
const storage = new Map();
const win = {
  innerWidth: 1440,
  innerHeight: 900,
  localStorage: {
    getItem(key) { return storage.has(key) ? storage.get(key) : null; },
    setItem(key, value) { storage.set(key, String(value)); },
    removeItem(key) { storage.delete(key); },
  },
  sessionStorage: {
    getItem() { return null; },
    setItem() {},
    removeItem() {},
  },
  matchMedia() { return { matches: false, addEventListener() {} }; },
  addEventListener() {},
  dispatchEvent() {},
  setTimeout() { return 1; },
  clearTimeout() {},
  requestAnimationFrame(fn) { fn(); return 1; },
  fetch: async () => ({ ok: true, status: 200, json: async () => ({ ok: true }) }),
  EventSource: undefined,
  location: { href: "http://127.0.0.1:8766/", origin: "http://127.0.0.1:8766", protocol: "http:" },
  navigator: { clipboard: { writeText: async () => {} } },
  Notification: undefined,
  crypto: { randomUUID: () => "00000000-0000-4000-8000-000000000000" },
};
win.window = win;
const doc = {
  body,
  documentElement: makeEl("html", "html"),
  head: makeEl("head", "head"),
  activeElement: null,
  getElementById(id) { return getEl(id); },
  querySelector(selector) {
    if (selector === ".workbench-v3") return body;
    if (selector === ".v4-shell") return getEl("teamup-workbench");
    if (selector === ".todos-split") return getEl("todos-split");
    return null;
  },
  querySelectorAll() { return []; },
  createElement(tag) { return makeEl("", tag); },
  createElementNS(_namespace, tag) { return makeEl("", tag); },
  createTextNode(text) { return { textContent: String(text) }; },
  addEventListener() {},
};

let opsStatusCalls = 0;
let eventCalls = [];
let historyGate = null;
function makeResp(payload, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  };
}
let fetchImpl = async (url) => {
  const target = String(url || "");
  if (target === "/api/ops/status") {
    opsStatusCalls += 1;
    return makeResp({ ok: true });
  }
  if (target.startsWith("/api/events?since=")) {
    eventCalls.push(target);
    if (historyGate) return await historyGate;
    return makeResp({
      ok: true, events: [], cursor: 0, latestSeq: 0,
      discussionStates: [], serverEpoch: "ep-a", fellBehind: false,
    });
  }
  if (target.includes("/api/projects")) {
    return makeResp({ ok: true, projects: [], taskStates: {} });
  }
  return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
};

const ctx = vm.createContext({
  window: win,
  document: doc,
  localStorage: win.localStorage,
  navigator: win.navigator,
  location: win.location,
  fetch: (...args) => fetchImpl(...args),
  setTimeout: win.setTimeout,
  clearTimeout: win.clearTimeout,
  requestAnimationFrame: win.requestAnimationFrame,
  Event: class Event { constructor(type) { this.type = type; } },
  AbortSignal: globalThis.AbortSignal,
  AbortController: globalThis.AbortController,
  URLSearchParams,
  console, Map, Set, Date, Math, JSON, Array, Object, Number, String, Boolean, RegExp, Promise, Error,
  encodeURIComponent, decodeURIComponent,
});

vm.runInContext(catalogSrc, ctx, { filename: "workbench-catalog.js" });
vm.runInContext(sseSrc, ctx, { filename: "workbench-sse.js" });

(async () => {
  vm.runInContext(src, ctx, { filename: "workbench.js" });
  for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setImmediate(resolve));
  const api = win.__v071;
  assert.ok(api, "workbench exposed test hook");
  assert.strictEqual(api.getSseFactoryName(), "module", "workbench must use globalThis.TeamUpSseWatermark when loaded");

  opsStatusCalls = 0;
  eventCalls = [];
  const delivered = [];
  win.__v071OnEvent = (ev) => delivered.push(ev);
  api.setLastEventSeq(0);
  api.clearSeen();

  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.listeners = new Map();
      this.onmessage = null;
      this.onerror = null;
      this.onopen = null;
      this.closed = false;
      FakeEventSource.instances.push(this);
    }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }
    emit(kind, payload) {
      const data = typeof payload === "string" ? payload : JSON.stringify(payload);
      if (kind === "message" && this.onmessage) this.onmessage({ data });
      if (kind === "open" && this.onopen) this.onopen({});
      for (const fn of (this.listeners.get(kind) || [])) fn({ data });
    }
    close() { this.closed = true; }
  }
  FakeEventSource.instances = [];
  win.EventSource = FakeEventSource;

  let resolveHistory = null;
  historyGate = new Promise((resolve) => {
    resolveHistory = () => resolve(makeResp({
      ok: true,
      serverEpoch: "ep-a",
      events: [
        { seq: 1, id: "hist-1", kind: "approval_decided", meta: { outcome: "approved" }, text: "approve 1" },
        { seq: 2, id: "hist-2", kind: "approval_decided", meta: { outcome: "approved" }, text: "approve 2" },
        { seq: 3, id: "hist-3", kind: "approval_decided", meta: { outcome: "approved" }, text: "approve 3" },
      ],
      cursor: 3,
      latestSeq: 3,
      discussionStates: [],
      fellBehind: false,
    }));
  });

  api.connectEventStream();
  assert.strictEqual(FakeEventSource.instances.length, 1);
  const es = FakeEventSource.instances[0];
  assert.strictEqual(api.sseGate.syncing, true, "SSE connect must begin buffering before history poll");
  assert.strictEqual(eventCalls.length, 1, "history poll starts after subscribe buffering");

  // Live deltas arrive during history fetch (out of order, including a duplicate seq <= H).
  es.emit("worker_progress", { seq: 5, id: "sse-5", kind: "worker_progress", taskId: "TASK-NOPE", text: "live 5" });
  es.emit("worker_progress", { seq: 3, id: "sse-3", kind: "worker_progress", taskId: "TASK-NOPE", text: "dup 3" });
  es.emit("worker_progress", { seq: 4, id: "sse-4", kind: "worker_progress", taskId: "TASK-NOPE", text: "live 4" });
  assert.strictEqual(delivered.length, 0, "buffered SSE deltas must wait for history watermark");

  resolveHistory();
  for (let i = 0; i < 40; i += 1) await new Promise((resolve) => setImmediate(resolve));

  assert.deepStrictEqual(
    delivered.map((ev) => ev.seq),
    [1, 2, 3, 4, 5],
    "history then buffered seq > H delivered in order without loss",
  );
  assert.strictEqual(api.getLastEventSeq(), 5);
  assert.strictEqual(api.sseGate.watermark, 5);
  assert.strictEqual(api.sseGate.syncing, false);
  assert.strictEqual(
    opsStatusCalls,
    1,
    `3 historical approval_decided events must merge into one loadOpsStatus call (got ${opsStatusCalls})`,
  );

  // Epoch switch resets gate state.
  assert.strictEqual(api.syncServerEpoch("ep-b"), true);
  assert.strictEqual(api.sseGate.watermark, 0);
  assert.strictEqual(api.sseGate.buffer.length, 0);
  assert.strictEqual(api.sseGate.seenIds.size, 0);
  assert.strictEqual(api.sseGate.syncing, false);
  console.log("WORKBENCH_SSE_WATERMARK_VM_OK");
})().then(
  () => console.log("WORKBENCH_SSE_WATERMARK_DONE"),
  (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); },
);
"""
        proc = subprocess.run(
            ["node", "-e", script, str(WORKBENCH), str(SSE_GATE)],
            capture_output=True,
            text=True,
            timeout=25,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("WORKBENCH_SSE_WATERMARK_VM_OK", proc.stdout)


class EventsPaginationHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data_root = self.root / "data"
        self.store = TeamUpStore(self.data_root / "teamup.sqlite3")
        self.runtime = _Runtime()
        self.scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.data_root,
            quota_bridge=QuotaAndModelBridge(),
            clis={"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready")},
            worker_runner=lambda cli, **kwargs: _completed_outcome(),
            max_concurrency=1,
        )
        self.addCleanup(self.scheduler.stop)
        self.app = TeamUpApp(
            store=self.store,
            runtime=self.runtime,
            scheduler=self.scheduler,
            quota_bridge=QuotaAndModelBridge(),
            static_dir=VENDOR,
            port=0,
            enable_local_lead_cli=False,
            kimi_renewal_manager=_KimiRenewal(),
            data_root=self.data_root,
            repo_root=self.root,
        )
        self.addCleanup(self.app.kimi_renewal.stop)
        self.httpd = TeamUpHTTPServer(("127.0.0.1", 0), self.app)
        self.port = int(self.httpd.server_address[1])
        self.app.port = self.port
        self.server_thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.server_thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(timeout=3.0)

    def test_events_page_cursor_does_not_skip_to_global_latest(self) -> None:
        for index in range(201):
            self.store.emit_event(kind="workbench_sync", text=f"event-{index + 1}")

        status_one, page_one = _http_json(self.port, "GET", "/api/events?since=0")
        self.assertEqual(status_one, 200, page_one)
        self.assertEqual(len(page_one["events"]), 200)
        self.assertEqual([page_one["events"][0]["seq"], page_one["events"][-1]["seq"]], [1, 200])
        self.assertEqual(page_one["cursor"], 200)
        self.assertEqual(page_one["latestSeq"], 201)
        self.assertIs(page_one["hasMore"], True)

        status_two, page_two = _http_json(self.port, "GET", "/api/events?since=200")
        self.assertEqual(status_two, 200, page_two)
        self.assertEqual([event["seq"] for event in page_two["events"]], [201])
        self.assertEqual(page_two["cursor"], 201)
        self.assertEqual(page_two["latestSeq"], 201)
        self.assertIs(page_two["hasMore"], False)

        legacy_events, legacy_latest = self.store.list_events(since=200)
        self.assertEqual([event["seq"] for event in legacy_events], [201])
        self.assertEqual(legacy_latest, 201)


class SchedulerCancelFenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.store = TeamUpStore(self.root / "data" / "teamup.sqlite3")
        self.runtime = _Runtime()
        self.project = self.store.create_project(name="fence", workspace_path=str(self.root))
        self.clis = {
            "codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready"),
        }

    def _make_scheduler(self, *, worker_runner=None, keep_awake=None) -> DispatchScheduler:
        scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.root / "data",
            quota_bridge=QuotaAndModelBridge(),
            clis=dict(self.clis),
            worker_runner=worker_runner or (lambda cli, **kwargs: _completed_outcome()),
            max_concurrency=1,
            keep_awake=keep_awake,
        )
        self.addCleanup(scheduler.stop)
        return scheduler

    def test_dual_fact_fence_blocks_late_progress_and_settlement_side_effects(self) -> None:
        scheduler = self._make_scheduler()
        run_one = self.store.create_run(
            project_id=self.project["project_id"],
            title="dual fact",
            cards=_consult_cards("c1"),
            artifact_type="consult",
        )
        job_one = self.store.claim_next_dispatch(available_roles={"codex"})
        assert job_one is not None
        did_one = job_one["dispatchId"]
        cancel_ev = threading.Event()
        self.assertFalse(scheduler._is_dispatch_fenced(did_one, cancel_ev))

        # In-memory cancel_ev alone fences the dispatch.
        mem_only = threading.Event()
        mem_only.set()
        self.assertTrue(scheduler._is_dispatch_fenced(did_one, mem_only))

        # Store cancel alone fences AND mirrors the fact into the in-memory event.
        detail_one, _pids, cancelled_ids = self.store.cancel_run(
            run_one["taskRef"], runtime=self.runtime, prune=False
        )
        scheduler.mark_cancelled(cancelled_ids)
        self.assertIn(did_one, cancelled_ids)
        store_fact_ev = threading.Event()
        self.assertTrue(scheduler._is_dispatch_fenced(did_one, store_fact_ev))
        self.assertTrue(store_fact_ev.is_set())
        self.assertEqual(detail_one["status"], "cancelled")

        # Old attempt callback after cancellation/redispatch must not write live progress or settle passed.
        worker_entered = threading.Event()
        worker_release = threading.Event()
        captured: dict[str, object] = {}

        def worker(cli, **kwargs):
            captured["on_progress"] = kwargs["on_progress"]
            captured["cancel_check"] = kwargs["cancel_check"]
            worker_entered.set()
            worker_release.wait(timeout=4.0)
            return _completed_outcome()

        scheduler_two = self._make_scheduler(worker_runner=worker)
        run_two = self.store.create_run(
            project_id=self.project["project_id"],
            title="late events",
            cards=_consult_cards("c2"),
            artifact_type="consult",
        )
        job_two = self.store.claim_next_dispatch(available_roles={"codex"})
        assert job_two is not None
        did_two = job_two["dispatchId"]
        cancel_ev_two = threading.Event()
        worker_thread = threading.Thread(
            target=scheduler_two._execute_job,
            args=(job_two, cancel_ev_two, self.clis["codex"], None),
            daemon=True,
        )
        worker_thread.start()
        self.assertTrue(worker_entered.wait(timeout=2.0))

        detail_two, _pids2, cancelled_two = self.store.cancel_run(
            run_two["taskRef"], runtime=self.runtime, prune=False
        )
        scheduler_two.mark_cancelled(cancelled_two)
        self.assertIn(did_two, cancelled_two)
        on_progress = captured["on_progress"]
        assert callable(on_progress)
        on_progress({"phase": "thinking", "currentAction": "late-old-round", "fsChanges": 1})
        self.assertIsNone(
            self.store.get_live_progress(did_two),
            "cancelled old dispatch must not publish late live progress",
        )
        cancel_check = captured["cancel_check"]
        assert callable(cancel_check)
        self.assertTrue(cancel_check())

        worker_release.set()
        worker_thread.join(timeout=3.0)
        self.assertFalse(worker_thread.is_alive())
        final_detail = self.store.get_run_detail(run_two["taskRef"])
        self.assertEqual(final_detail["status"], "cancelled")
        # The UI projection maps a cancelled card to blocked_non_retryable with reasonCode task_cancelled.
        self.assertEqual(final_detail["cards"][0]["status"], "blocked_non_retryable")
        self.assertEqual(final_detail["cards"][0]["reasonCode"], "task_cancelled")
        with self.store._read() as conn:
            task_row = conn.execute(
                "SELECT status FROM tasks WHERE run_id = ? AND card_id = ?",
                (job_two["runId"], job_two["cardId"]),
            ).fetchone()
            row = conn.execute(
                "SELECT status FROM dispatches WHERE dispatch_id = ?", (did_two,)
            ).fetchone()
        self.assertEqual(task_row["status"], "cancelled")
        self.assertEqual(row["status"], "cancelled")

    def test_cancelled_code_worker_skips_fast_crash_verify_and_commit(self) -> None:
        cancel_ev = threading.Event()

        def worker(cli, **kwargs):
            cancel_ev.set()
            self.store.cancel_run(run["taskRef"], runtime=self.runtime, prune=False)
            return WorkerRunOutcome(
                completed=False,
                reason_code="headless_cli_exit_1",
                exit_code=1,
                elapsed_sec=0.01,
                fs_changes=0,
                summary="fast crash after cancellation",
            )

        scheduler = self._make_scheduler(worker_runner=worker)

        class Handle:
            def __init__(self, worktree_dir: Path) -> None:
                self.worktree_dir = worktree_dir
                self.linked_mounts: list[object] = []

        handle = Handle(self.root / "cancelled-worktree")
        verify_calls: list[object] = []
        commit_calls: list[object] = []
        self.runtime.prepare_worktree = lambda **kwargs: handle  # type: ignore[method-assign]
        self.runtime.run_verification = lambda *args, **kwargs: verify_calls.append((args, kwargs))  # type: ignore[method-assign]
        self.runtime.commit_scoped_changes = lambda *args, **kwargs: commit_calls.append((args, kwargs))  # type: ignore[method-assign]
        self.runtime.detach_mounts = lambda *args, **kwargs: None  # type: ignore[method-assign]
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="cancel before outcome",
            base_commit="a" * 40,
            cards=[
                {
                    "cardId": "c-code",
                    "title": "c-code",
                    "summary": "code",
                    "paths": ["a.py"],
                    "eligibleRoles": ["codex"],
                }
            ],
        )
        job = self.store.claim_next_dispatch(available_roles={"codex"})
        assert job is not None
        with patch.object(scheduler, "_record_role_outcome", wraps=scheduler._record_role_outcome) as record:
            scheduler._execute_job(job, cancel_ev, self.clis["codex"], None)
        self.assertEqual(record.call_count, 0)
        self.assertEqual(scheduler._role_fast_crashes.get("codex", []), [])
        self.assertNotIn("codex", scheduler._role_cooldown_until)
        self.assertEqual(verify_calls, [])
        self.assertEqual(commit_calls, [])
        detail = self.store.get_run_detail(run["taskRef"])
        self.assertEqual(detail["status"], "cancelled")

    def test_cancel_during_usage_never_records_fast_crash_or_worker_blocked(self) -> None:
        cancel_ev = threading.Event()
        crash = WorkerRunOutcome(
            completed=False,
            reason_code="headless_cli_exit_1",
            exit_code=1,
            elapsed_sec=0.01,
            fs_changes=0,
            summary="crash while usage is recorded",
        )
        scheduler = self._make_scheduler(worker_runner=lambda cli, **kwargs: crash)
        scheduler._fast_crash_threshold = 1

        class Handle:
            def __init__(self, worktree_dir: Path) -> None:
                self.worktree_dir = worktree_dir
                self.linked_mounts: list[object] = []

        handle = Handle(self.root / "usage-cancel-worktree")
        self.runtime.prepare_worktree = lambda **kwargs: handle  # type: ignore[method-assign]
        self.runtime.detach_mounts = lambda *args, **kwargs: None  # type: ignore[method-assign]
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="cancel during usage",
            base_commit="a" * 40,
            cards=[
                {
                    "cardId": "c-usage",
                    "title": "c-usage",
                    "summary": "code",
                    "paths": ["usage.py"],
                    "eligibleRoles": ["codex"],
                }
            ],
        )
        job = self.store.claim_next_dispatch(available_roles={"codex"})
        assert job is not None
        with scheduler._lock:
            scheduler._handoff_context[(job["runId"], job["cardId"])] = {"taskRef": run["taskRef"]}

        def cancel_during_usage(*args, **kwargs):
            cancel_ev.set()

        with (
            patch.object(self.store, "record_usage_call", side_effect=cancel_during_usage),
            patch.object(scheduler, "_record_role_outcome", wraps=scheduler._record_role_outcome) as record,
        ):
            scheduler._execute_job(job, cancel_ev, self.clis["codex"], None)
        self.assertEqual(record.call_count, 0)
        self.assertEqual(scheduler._role_fast_crashes.get("codex", []), [])
        self.assertNotIn("codex", scheduler._role_cooldown_until)
        self.assertNotIn((job["runId"], job["cardId"]), scheduler._handoff_context)
        events, _ = self.store.list_events(since=0, limit=500)
        self.assertEqual([event for event in events if event["kind"] == "worker_blocked"], [])

        with patch.object(scheduler, "_is_dispatch_fenced", side_effect=[False, True]):
            fenced = scheduler._record_role_outcome(
                "codex",
                crash,
                dispatch_id=job["dispatchId"],
                cancel_ev=threading.Event(),
            )
        self.assertFalse(fenced)
        self.assertEqual(scheduler._role_fast_crashes.get("codex", []), [])
        self.assertNotIn("codex", scheduler._role_cooldown_until)

    def test_turbo_auto_merge_fence_blocks_cancelled_or_missing_dispatch(self) -> None:
        scheduler = self._make_scheduler()
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="turbo fence",
            base_commit="a" * 40,
            approval_mode="turbo",
            cards=[
                {
                    "cardId": "c1",
                    "title": "c1",
                    "summary": "s",
                    "paths": ["a.py"],
                    "eligibleRoles": ["codex"],
                }
            ],
        )
        job = self.store.claim_next_dispatch(available_roles={"codex"})
        assert job is not None
        self.store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="b" * 40)
        detail = self.store.get_run_detail(run["taskRef"])
        assert detail is not None
        self.assertEqual(detail["status"], "ready_to_accept")
        accept_calls: list[tuple] = []
        original_accept = self.store.accept_run_safely
        self.store.accept_run_safely = lambda *a, **kw: accept_calls.append((a, kw)) or {}  # type: ignore[method-assign]
        try:
            cancel_ev = threading.Event()
            cancel_ev.set()
            scheduler._maybe_auto_accept_turbo(
                detail, dispatch_id=job["dispatchId"], cancel_ev=cancel_ev
            )
            self.assertEqual(accept_calls, [], "cancelled dispatch must block turbo auto-merge")
            scheduler._maybe_auto_accept_turbo(
                detail, dispatch_id="dsp-missing-old-round", cancel_ev=threading.Event()
            )
            self.assertEqual(accept_calls, [], "missing/re-dispatched old id must fail-closed")
        finally:
            self.store.accept_run_safely = original_accept  # type: ignore[method-assign]

    def test_turbo_cancelled_review_error_does_not_emit_review_blocked(self) -> None:
        scheduler = self._make_scheduler()
        scheduler._custom_review_runner = lambda *args, **kwargs: {}
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="turbo cancelled review",
            base_commit="a" * 40,
            approval_mode="turbo",
            cards=[
                {**card, "paths": [f"{card['cardId']}.py"]}
                for card in _consult_cards("c1", "c2")
            ],
        )
        jobs = []
        for _ in range(2):
            job = self.store.claim_next_dispatch(available_roles={"codex"})
            assert job is not None
            jobs.append(job)
            self.store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="b" * 40)
        detail = self.store.get_run_detail(run["taskRef"])
        cancel_ev = threading.Event()

        def fail_review(*args, **kwargs):
            cancel_ev.set()
            raise StoreError("review_failed", "review failed after cancellation", status=409)

        with (
            patch.object(scheduler, "run_review_for_task", side_effect=fail_review),
            patch.object(self.store, "emit_event", wraps=self.store.emit_event) as emit,
        ):
            scheduler._maybe_auto_accept_turbo(
                detail, dispatch_id=jobs[0]["dispatchId"], cancel_ev=cancel_ev
            )
        self.assertEqual(emit.call_count, 0)

    def test_turbo_cancelled_accept_error_does_not_emit_auto_accept_error(self) -> None:
        scheduler = self._make_scheduler()
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="turbo cancelled accept",
            base_commit="a" * 40,
            approval_mode="turbo",
            cards=[{**_consult_cards("c1")[0], "paths": ["c1.py"]}],
        )
        job = self.store.claim_next_dispatch(available_roles={"codex"})
        assert job is not None
        self.store.finish_dispatch(
            job["dispatchId"],
            passed=True,
            commit_sha="b" * 40,
            delivery={
                "changedPaths": ["c1.py"],
                "diffStats": {"files": 1, "insertions": 1, "deletions": 0, "changedPaths": ["c1.py"]},
            },
        )
        detail = self.store.get_run_detail(run["taskRef"])
        cancel_ev = threading.Event()

        def fail_accept(*args, **kwargs):
            cancel_ev.set()
            raise RuntimeError("accept failed after cancellation")

        with (
            patch.object(self.store, "accept_run_safely", side_effect=fail_accept),
            patch.object(self.store, "emit_event", wraps=self.store.emit_event) as emit,
        ):
            scheduler._maybe_auto_accept_turbo(
                detail, dispatch_id=job["dispatchId"], cancel_ev=cancel_ev
            )
        self.assertEqual(emit.call_count, 0)


class WriteIdempotencyHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data_root = self.root / "data"
        self.store = TeamUpStore(self.data_root / "teamup.sqlite3")
        self.runtime = _Runtime()
        self.scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.data_root,
            quota_bridge=QuotaAndModelBridge(),
            clis={"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready")},
            worker_runner=lambda cli, **kwargs: _completed_outcome(),
            max_concurrency=1,
        )
        self.addCleanup(self.scheduler.stop)
        self.app = TeamUpApp(
            store=self.store,
            runtime=self.runtime,
            scheduler=self.scheduler,
            quota_bridge=QuotaAndModelBridge(),
            static_dir=VENDOR,
            port=0,
            enable_local_lead_cli=False,
            kimi_renewal_manager=_KimiRenewal(),
            data_root=self.data_root,
            repo_root=self.root,
        )
        self.addCleanup(self.app.kimi_renewal.stop)
        self.httpd = TeamUpHTTPServer(("127.0.0.1", 0), self.app)
        self.port = int(self.httpd.server_address[1])
        self.app.port = self.port
        self.server_thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.server_thread.start()
        self.addCleanup(self._stop_server)
        self.project = self.store.create_project(name="idempotency", workspace_path=str(self.root))

    def _stop_server(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(timeout=3.0)

    def test_retry_without_token_reexecutes_within_sixty_seconds(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="retry without token",
            cards=_consult_cards("c1"),
            artifact_type="consult",
        )
        job = self.store.claim_next_dispatch(available_roles={"codex"})
        assert job is not None
        self.store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="c" * 40)
        original_retry = self.store.retry_card
        retry_calls: list[int] = []

        def counting_retry(*args, **kwargs):
            retry_calls.append(1)
            return original_retry(*args, **kwargs)

        self.store.retry_card = counting_retry  # type: ignore[method-assign]
        body = {
            "action": "retry_card",
            "cardId": "c1",
            "projectId": self.project["project_id"],
        }
        status_one, payload_one = _http_json(
            self.port, "POST", f"/api/tasks/{run['taskRef']}/manage", body
        )
        status_two, payload_two = _http_json(
            self.port, "POST", f"/api/tasks/{run['taskRef']}/manage", body
        )
        self.assertEqual((status_one, status_two), (200, 200), (payload_one, payload_two))
        self.assertEqual(len(retry_calls), 2, "completed untokenized retries must read authoritative state again")

    def test_cancel_duplicate_fingerprint_reuses_first_result(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="cancel idem",
            cards=_consult_cards("c1", "c2"),
            artifact_type="consult",
        )
        original_cancel = self.store.cancel_run
        cancel_calls: list[int] = []

        def counting_cancel(*args, **kwargs):
            cancel_calls.append(1)
            return original_cancel(*args, **kwargs)

        self.store.cancel_run = counting_cancel  # type: ignore[method-assign]
        body = {
            "action": "cancel",
            "clientRequestId": "cancel-req-001",
            "expected_dispatch_id": "dsp-expected",
        }
        status_one, payload_one = _http_json(
            self.port, "POST", f"/api/tasks/{run['taskRef']}/manage", body
        )
        status_two, payload_two = _http_json(
            self.port, "POST", f"/api/tasks/{run['taskRef']}/manage", body
        )
        self.assertEqual(status_one, 200, payload_one)
        self.assertEqual(status_two, 200, payload_two)
        self.assertEqual(payload_one.get("state"), "cancelled")
        self.assertEqual(payload_two.get("state"), "cancelled")
        self.assertEqual(payload_one.get("taskRef"), run["taskRef"])
        self.assertEqual(payload_two.get("taskRef"), run["taskRef"])
        self.assertEqual(len(cancel_calls), 1, "duplicate cancel must reuse first result")

    def test_retry_with_client_token_dedupes_and_project_id_separates_fingerprints(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="retry idem",
            cards=_consult_cards("c1"),
            artifact_type="consult",
        )
        job = self.store.claim_next_dispatch(available_roles={"codex"})
        assert job is not None
        self.store.finish_dispatch(job["dispatchId"], passed=True, commit_sha="c" * 40)
        original_retry = self.store.retry_card
        entered = threading.Event()
        release = threading.Event()
        retry_calls: list[int] = []

        def gated_retry(*args, **kwargs):
            retry_calls.append(1)
            entered.set()
            release.wait(timeout=3.0)
            return original_retry(*args, **kwargs)

        self.store.retry_card = gated_retry  # type: ignore[method-assign]
        body = {
            "action": "retry_card",
            "cardId": "c1",
            "projectId": self.project["project_id"],
            "expected_dispatch_id": job["dispatchId"],
            "clientRequestId": "retry-req-001",
        }
        results: list[tuple[int, dict]] = []

        def send_duplicate() -> None:
            results.append(
                _http_json(self.port, "POST", f"/api/tasks/{run['taskRef']}/manage", body)
            )

        first = threading.Thread(target=send_duplicate, daemon=True)
        second = threading.Thread(target=send_duplicate, daemon=True)
        try:
            first.start()
            self.assertTrue(entered.wait(timeout=2.0))
            second.start()
            time.sleep(0.1)
            release.set()
            first.join(timeout=4.0)
            second.join(timeout=4.0)
        finally:
            release.set()
            first.join(timeout=1.0)
            second.join(timeout=1.0)
        self.assertEqual(len(results), 2)
        for status, payload in results:
            self.assertEqual(status, 200, payload)
            self.assertTrue(payload.get("ok"))
            self.assertEqual(payload.get("state"), "queued")
            self.assertEqual(payload.get("cardId"), "c1")
        self.assertEqual(len(retry_calls), 1, "concurrent duplicate retry must run once")

        status_three, payload_three = _http_json(
            self.port, "POST", f"/api/tasks/{run['taskRef']}/manage", body
        )
        self.assertEqual(status_three, 200, payload_three)
        self.assertEqual(payload_three.get("state"), "queued")
        self.assertEqual(len(retry_calls), 1, "short-window duplicate retry must reuse cached result")

        other_project = dict(body, projectId="proj-other")
        status_four, payload_four = _http_json(
            self.port, "POST", f"/api/tasks/{run['taskRef']}/manage", other_project
        )
        self.assertEqual(status_four, 200, payload_four)
        self.assertEqual(len(retry_calls), 2, "project_id must participate in the idempotency fingerprint")

    def test_stale_retry_dispatch_id_returns_409_without_cancelling_current_dispatch(self) -> None:
        run = self.store.create_run(
            project_id=self.project["project_id"],
            title="stale retry batch",
            cards=_consult_cards("c1"),
            artifact_type="consult",
        )
        first = self.store.claim_next_dispatch(available_roles={"codex"})
        assert first is not None
        first_dispatch_id = first["dispatchId"]
        self.store.retry_card(
            run["taskRef"],
            card_id="c1",
            expected_dispatch_id=first_dispatch_id,
            drain_orphan=lambda _item: (True, []),
        )
        second = self.store.claim_next_dispatch(available_roles={"codex"})
        assert second is not None
        second_dispatch_id = second["dispatchId"]
        self.assertNotEqual(second_dispatch_id, first_dispatch_id)

        status, payload = _http_json(
            self.port,
            "POST",
            f"/api/tasks/{run['taskRef']}/manage",
            {
                "action": "retry_card",
                "cardId": "c1",
                "projectId": self.project["project_id"],
                "expected_dispatch_id": first_dispatch_id,
                "clientRequestId": "stale-retry-req-001",
            },
        )
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["code"], "dispatch_mismatch")
        self.assertEqual(payload["cardId"], "c1")
        self.assertEqual(payload["expectedDispatchId"], first_dispatch_id)
        self.assertEqual(payload["currentDispatchId"], second_dispatch_id)
        with self.store._read() as conn:
            current_dispatch = conn.execute(
                "SELECT status FROM dispatches WHERE dispatch_id = ?", (second_dispatch_id,)
            ).fetchone()
            current_task = conn.execute(
                "SELECT status, active_dispatch_id FROM tasks WHERE run_id = ? AND card_id = 'c1'",
                (second["runId"],),
            ).fetchone()
        self.assertEqual(current_dispatch["status"], "running")
        self.assertEqual(current_task["status"], "running")
        self.assertEqual(current_task["active_dispatch_id"], second_dispatch_id)

    def test_inflight_idempotency_survives_ttl_and_duplicate_never_reexecutes(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        calls: list[int] = []
        owner_results: list[tuple[int, dict, bool]] = []

        def operation():
            calls.append(1)
            entered.set()
            release.wait(timeout=3.0)
            return 200, {"ok": True}

        owner = threading.Thread(
            target=lambda: owner_results.append(self.app.execute_idempotent_write("ttl-inflight", operation)),
            daemon=True,
        )
        owner.start()
        self.assertTrue(entered.wait(timeout=2.0))
        try:
            with self.app._idempotency_lock:
                entry = self.app._idempotency_entries["ttl-inflight"]
                entry["created"] = time.monotonic() - 120.0
                entry["createdWall"] = time.time() - 120.0
            with patch("teamupd.server._IDEMPOTENCY_WAIT_TIMEOUT_SEC", 0.05):
                with self.assertRaises(StoreError) as raised:
                    self.app.execute_idempotent_write("ttl-inflight", operation)
            self.assertEqual(raised.exception.code, "write_in_progress")
            self.assertEqual(raised.exception.status, 409)
            self.assertEqual(len(calls), 1)
            with self.app._idempotency_lock:
                self.assertIs(self.app._idempotency_entries.get("ttl-inflight"), entry)
                self.assertIs(entry["done"], False)
        finally:
            release.set()
            owner.join(timeout=3.0)
        self.assertFalse(owner.is_alive())
        self.assertEqual(len(owner_results), 1)
        self.assertEqual(owner_results[0][0], 200)

        status, payload, reused = self.app.execute_idempotent_write("ttl-inflight", operation)
        self.assertEqual((status, payload, reused), (200, {"ok": True}, True))
        self.assertEqual(len(calls), 1, "TTL must start at completedAt, not the stale creation time")

    def test_all_inflight_capacity_returns_503_without_eviction_or_second_owner(self) -> None:
        now = time.monotonic()
        with self.app._idempotency_lock:
            for index in range(256):
                self.app._idempotency_entries[f"full-inflight-{index}"] = {
                    "created": now - 120.0,
                    "createdWall": time.time() - 120.0,
                    "ownerThread": -1,
                    "done": False,
                    "event": threading.Event(),
                    "status": 0,
                    "payload": None,
                    "error": None,
                }
            original_keys = set(self.app._idempotency_entries)
        calls: list[int] = []

        def operation():
            calls.append(1)
            return 200, {"ok": True}

        with patch("teamupd.server._IDEMPOTENCY_WAIT_TIMEOUT_SEC", 0.05):
            with self.assertRaises(StoreError) as duplicate:
                self.app.execute_idempotent_write("full-inflight-17", operation)
        self.assertEqual(duplicate.exception.code, "write_in_progress")
        with self.assertRaises(StoreError) as full:
            self.app.execute_idempotent_write("full-inflight-new", operation)
        self.assertEqual(full.exception.code, "write_busy")
        self.assertEqual(full.exception.status, 503)
        self.assertEqual(calls, [])
        with self.app._idempotency_lock:
            self.assertEqual(set(self.app._idempotency_entries), original_keys)
            self.assertTrue(all(entry["done"] is False for entry in self.app._idempotency_entries.values()))

    def test_concurrent_slow_write_coalesces_and_wait_timeout_returns_409(self) -> None:
        entered = threading.Event()
        release = threading.Event()
        calls: list[int] = []

        def slow_operation():
            calls.append(1)
            entered.set()
            release.wait(timeout=6.0)
            return 200, {"ok": True}

        results: list[tuple[int, dict, bool]] = []

        def run_slow():
            results.append(self.app.execute_idempotent_write("slow-write", slow_operation))

        first = threading.Thread(target=run_slow, daemon=True)
        second = threading.Thread(target=run_slow, daemon=True)
        first.start()
        self.assertTrue(entered.wait(timeout=2.0))
        second.start()
        time.sleep(2.6)
        self.assertTrue(second.is_alive(), "waiter must still coalesce after the old two-second timeout")
        self.assertEqual(len(calls), 1)
        release.set()
        first.join(timeout=3.0)
        second.join(timeout=3.0)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(len(results), 2)
        self.assertEqual(len(calls), 1)
        self.assertEqual([result[2] for result in results].count(True), 1)

        timeout_entered = threading.Event()
        timeout_release = threading.Event()
        timeout_calls: list[int] = []

        def blocked_operation():
            timeout_calls.append(1)
            timeout_entered.set()
            timeout_release.wait(timeout=2.0)
            return 200, {"ok": True}

        owner = threading.Thread(
            target=lambda: self.app.execute_idempotent_write("timeout-write", blocked_operation),
            daemon=True,
        )
        owner.start()
        self.assertTrue(timeout_entered.wait(timeout=2.0))
        try:
            with patch("teamupd.server._IDEMPOTENCY_WAIT_TIMEOUT_SEC", 0.05):
                with self.assertRaises(StoreError) as raised:
                    self.app.execute_idempotent_write("timeout-write", blocked_operation)
        finally:
            timeout_release.set()
            owner.join(timeout=3.0)
        self.assertEqual(raised.exception.code, "write_in_progress")
        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(len(timeout_calls), 1, "timed-out waiter must never execute the write again")


class KeepAwakeWiringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.data_root = self.root / "data"
        self.store = TeamUpStore(self.data_root / "teamup.sqlite3")
        self.runtime = _Runtime()
        self.keep_awake = _FakeKeepAwake()
        self.worker_entered = threading.Event()
        self.worker_release = threading.Event()

        def worker(cli, **kwargs):
            self.worker_entered.set()
            self.worker_release.wait(timeout=5.0)
            return _completed_outcome()

        self.scheduler = DispatchScheduler(
            store=self.store,
            runtime=self.runtime,
            data_root=self.data_root,
            quota_bridge=QuotaAndModelBridge(),
            clis={"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready")},
            worker_runner=worker,
            max_concurrency=1,
            keep_awake=self.keep_awake,
        )
        self.addCleanup(self.scheduler.stop)
        self.app = TeamUpApp(
            store=self.store,
            runtime=self.runtime,
            scheduler=self.scheduler,
            quota_bridge=QuotaAndModelBridge(),
            static_dir=VENDOR,
            port=0,
            enable_local_lead_cli=False,
            kimi_renewal_manager=_KimiRenewal(),
            keep_awake=self.keep_awake,
            data_root=self.data_root,
            repo_root=self.root,
        )
        self.addCleanup(self.app.kimi_renewal.stop)
        self.httpd = TeamUpHTTPServer(("127.0.0.1", 0), self.app)
        self.port = int(self.httpd.server_address[1])
        self.app.port = self.port
        self.server_thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self.server_thread.start()
        self.addCleanup(self._stop_server)
        self.project = self.store.create_project(name="keep-awake", workspace_path=str(self.root))

    def _stop_server(self) -> None:
        self.worker_release.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(timeout=3.0)

    def test_keep_awake_follows_active_cards_and_ops_status_exposes_state(self) -> None:
        status, payload = _http_json(self.port, "GET", "/api/ops/status")
        self.assertEqual(status, 200)
        cap = payload["statusCard"]["capabilities"]["keepAwake"]
        self.assertTrue(cap["wired"])
        self.assertFalse(cap["active"])
        self.assertIn("mode", cap)

        self.store.create_run(
            project_id=self.project["project_id"],
            title="active card",
            cards=_consult_cards("c1", "c2"),
            artifact_type="consult",
        )
        self.scheduler._dispatch_available()
        self.assertTrue(self.worker_entered.wait(timeout=2.0))
        self.assertTrue(_wait_for(lambda: self.keep_awake.active))
        self.assertTrue(self.keep_awake.calls and self.keep_awake.calls[0] is True)

        status, payload = _http_json(self.port, "GET", "/api/ops/status")
        self.assertEqual(status, 200)
        self.assertTrue(payload["statusCard"]["capabilities"]["keepAwake"]["active"])

        self.worker_release.set()
        self.assertTrue(
            _wait_for(lambda: self.scheduler.active_work_counts()["total"] == 0, timeout=3.0)
        )
        self.assertTrue(_wait_for(lambda: not self.keep_awake.active))
        self.assertEqual(self.keep_awake.calls, [True, False])

        status, payload = _http_json(self.port, "GET", "/api/ops/status")
        self.assertEqual(status, 200)
        self.assertFalse(payload["statusCard"]["capabilities"]["keepAwake"]["active"])

    def test_active_work_counts_does_not_revive_closed_keep_awake(self) -> None:
        self.keep_awake.set_active(True)
        self.keep_awake.close()
        calls_before = list(self.keep_awake.calls)
        with patch.object(
            self.scheduler,
            "_active_work_counts_locked",
            return_value={"workers": 1, "reviews": 0, "turboMerges": 0, "total": 1},
        ):
            counts = self.scheduler.active_work_counts()
        self.assertEqual(counts["total"], 1)
        self.assertTrue(self.keep_awake.closed)
        self.assertFalse(self.keep_awake.active)
        self.assertEqual(self.keep_awake.calls, calls_before)

    def test_run_daemon_sanitizes_env_wires_keep_awake_and_closes_it(self) -> None:
        captured: dict[str, object] = {}
        sanitizer_calls: list[int] = []
        instances: list[_FakeKeepAwake] = []

        class FakeController:
            @classmethod
            def from_env(cls):
                instance = _FakeKeepAwake()
                instances.append(instance)
                return instance

        class FakeScheduler:
            def __init__(self, **kwargs):
                captured["scheduler_kwargs"] = kwargs

            def start(self) -> None:
                return None

            def stop(self, timeout: float = 5.0) -> None:
                return None

            def wake(self) -> None:
                return None

        class FakeKimi:
            def stop(self, timeout: float = 5.0) -> None:
                return None

        class FakeApp:
            def __init__(self, **kwargs):
                captured["app_kwargs"] = kwargs
                self.kimi_renewal = FakeKimi()

            def set_snapshot_error(self, err: str) -> None:
                return None

        class FakeServer:
            def __init__(self, addr, app):
                self.app = app

            def serve_forever(self, *args, **kwargs) -> None:
                return None

            def shutdown(self) -> None:
                return None

            def server_close(self) -> None:
                return None

        class FakeSoundNotifier:
            @classmethod
            def from_env(cls):
                return None

        with (
            patch.dict(
                os.environ,
                {
                    "TEAMUP_SUPERVISED_BOOT": "",
                    "TEAMUP_ROLLBACK_ACTIVE": "",
                    "TEAMUP_ORIGINAL_REPO_ROOT": "",
                },
            ),
            patch.object(daemon_module, "sanitize_process_env_inplace", side_effect=lambda: sanitizer_calls.append(1)),
            patch.object(daemon_module, "KeepAwakeController", FakeController),
            patch.object(daemon_module, "DispatchScheduler", FakeScheduler),
            patch.object(daemon_module, "TeamUpApp", FakeApp),
            patch.object(daemon_module, "TeamUpHTTPServer", FakeServer),
            patch.object(daemon_module, "_find_latest_legacy_workbench_db", return_value=None),
            patch.object(daemon_module, "sync_login_path", return_value={}),
            patch.object(daemon_module, "SystemSoundNotifier", FakeSoundNotifier),
            patch.object(daemon_module.signal, "signal", return_value=None),
        ):
            rc = daemon_module.run_daemon(
                data_root=self.root / "daemon-data",
                port=0,
                skip_mutex=True,
                skip_session_publish=True,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(sanitizer_calls, [1])
        self.assertEqual(len(instances), 1)
        instance = instances[0]
        self.assertTrue(instance.closed)
        self.assertIs(captured["scheduler_kwargs"]["keep_awake"], instance)
        self.assertIs(captured["app_kwargs"]["keep_awake"], instance)


if __name__ == "__main__":
    unittest.main()
