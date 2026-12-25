"""Regression tests for v0.7.1 SSE watermark, overflow resync, epoch reconnect and overlap fixes."""
from __future__ import annotations

from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKBENCH = ROOT / "window" / "kimi_vendor" / "workbench.js"
SSE_GATE = ROOT / "window" / "kimi_vendor" / "workbench-sse.js"


HARNESS = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const workbenchPath = process.argv[1];
const ssePath = process.argv[2];
const vendorDir = path.dirname(workbenchPath);
const catalogSrc = fs.readFileSync(path.join(vendorDir, "workbench-catalog.js"), "utf8");
const workbenchSrcRaw = fs.readFileSync(workbenchPath, "utf8");
const sseSrc = fs.readFileSync(ssePath, "utf8");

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

function makeFakeEventSource() {
  const instances = [];
  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.listeners = new Map();
      this.onmessage = null;
      this.onerror = null;
      this.onopen = null;
      this.readyState = 0;
      this.closed = false;
      instances.push(this);
    }
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }
    emit(kind, payload) {
      const data = typeof payload === "string" ? payload : JSON.stringify(payload);
      if (kind === "message" && this.onmessage) this.onmessage({ data });
      if (kind === "open") {
        this.readyState = 1;
        if (this.onopen) this.onopen({});
      }
      for (const fn of (this.listeners.get(kind) || [])) fn({ data });
    }
    close() {
      this.closed = true;
      this.readyState = 2;
    }
  }
  FakeEventSource.instances = instances;
  return FakeEventSource;
}

function makeResp(payload, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => payload,
  };
}

function tick() { return new Promise((resolve) => setImmediate(resolve)); }
async function flushTicks(count = 30) {
  for (let i = 0; i < count; i += 1) await tick();
}

async function bootWorkbench({ fetchImpl, maxBufferOverride } = {}) {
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
    EventSource: undefined,
    location: { href: "http://127.0.0.1:8766/", origin: "http://127.0.0.1:8766", protocol: "http:" },
    navigator: { clipboard: { writeText: async () => {} } },
    Notification: undefined,
    crypto: { randomUUID: () => "00000000-0000-4000-8000-000000000000" },
    __v071Events: [],
    __v071SyncWorkbenchCalls: 0,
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
  if (maxBufferOverride !== undefined) {
    const sseApi = vm.runInContext("globalThis.TeamUpSseWatermark", ctx);
    const originalFactory = sseApi.createSseWatermarkGate;
    sseApi.createSseWatermarkGate = (opts) => originalFactory({ ...(opts || {}), maxBuffer: maxBufferOverride });
  }

  const handleHook = "  function handleLiveChatEvent(ev, { advanceCursor = false, batchOpsStatus = false } = {}) {\n";
  assert.ok(workbenchSrcRaw.includes(handleHook), "handleLiveChatEvent signature present");
  let src = workbenchSrcRaw.replace(
    handleHook,
    handleHook + "    if (window.__v071Events) window.__v071Events.push(ev);\n",
  );
  const syncHook = "  async function syncWorkbench() {\n";
  assert.ok(src.includes(syncHook), "syncWorkbench signature present");
  src = src.replace(
    syncHook,
    syncHook + "    window.__v071SyncWorkbenchCalls = (window.__v071SyncWorkbenchCalls || 0) + 1;\n",
  );
  const closure = "\n})();";
  const closureAt = src.lastIndexOf(closure);
  assert.ok(closureAt > 0, "workbench IIFE closure found");
  const exposeApi = `
  window.__v071 = {
    sseGate,
    pollEventsOnce,
    connectEventStream,
    startPollingFallback,
    handleLiveChatEvent,
    syncServerEpoch,
    flushSseWatermark,
    getLastEventSeq: () => lastEventSeq,
    setLastEventSeq: (value) => { lastEventSeq = value; },
    getLastServerEpoch: () => lastServerEpoch,
    getEventsMode: () => eventsMode,
    getEventSource: () => eventSource,
    getEventStreamGen: () => eventStreamGen,
    hasSeen: (id) => seenPostEventIds.has(id),
    markSeen: (id) => seenPostEventIds.add(id),
    clearSeen: () => seenPostEventIds.clear(),
    getSseFactoryName: () => sseGateFactory === createInlineSseWatermarkGate ? "inline" : "module",
  };
`;
  src = src.slice(0, closureAt) + exposeApi + src.slice(closureAt);

  vm.runInContext(src, ctx, { filename: "workbench.js" });
  await flushTicks(20);
  assert.ok(win.__v071, "workbench exposed test hook");
  assert.strictEqual(win.__v071.getSseFactoryName(), "module");
  return { ctx, win, api: win.__v071 };
}
"""


def _run_node(test: unittest.TestCase, body: str, marker: str) -> None:
    script = HARNESS + "\n" + body
    proc = subprocess.run(
        ["node", "-e", script, str(WORKBENCH), str(SSE_GATE)],
        capture_output=True,
        text=True,
        timeout=40,
    )
    test.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
    test.assertIn(marker, proc.stdout)


class SseFrontendFixesNodeTests(unittest.TestCase):
    def test_mixed_workbench_sync_and_out_of_order_seq_no_loss(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  let resolveHistory = null;
  const historyGate = new Promise((resolve) => {
    resolveHistory = () => resolve(makeResp({
      ok: true,
      serverEpoch: "ep-a",
      events: [
        { seq: 1, id: "hist-1", kind: "worker_progress", taskId: "TASK-NOPE", text: "h1" },
        { seq: 2, id: "hist-2", kind: "worker_progress", taskId: "TASK-NOPE", text: "h2" },
      ],
      cursor: 2,
      latestSeq: 2,
      discussionStates: [],
      fellBehind: false,
    }));
  });
  const { win, api } = await bootWorkbench({
    fetchImpl: async (url) => {
      const target = String(url || "");
      if (target.startsWith("/api/events?since=")) return await historyGate;
      if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
      return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
    },
  });
  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  win.__v071Events.length = 0;
  win.__v071SyncWorkbenchCalls = 0;

  api.connectEventStream();
  assert.strictEqual(FakeEventSource.instances.length, 1, "one SSE connection");
  const es = FakeEventSource.instances[0];
  assert.strictEqual(api.sseGate.syncing, true, "history sync buffers live events");

  es.emit("worker_progress", { seq: 5, id: "sse-5", kind: "worker_progress", taskId: "TASK-NOPE", text: "live 5" });
  es.emit("workbench_sync", { id: "sync-1", kind: "workbench_sync" });
  es.emit("worker_progress", { seq: 2, id: "sse-2", kind: "worker_progress", taskId: "TASK-NOPE", text: "dup 2" });
  es.emit("worker_progress", { seq: 4, id: "sse-4", kind: "worker_progress", taskId: "TASK-NOPE", text: "live 4" });
  es.emit("worker_progress", { seq: 3, id: "sse-3", kind: "worker_progress", taskId: "TASK-NOPE", text: "live 3" });
  es.emit("workbench_sync", { id: "sync-1", kind: "workbench_sync" });
  es.emit("workbench_sync", { id: "sync-2", kind: "workbench_sync" });
  assert.strictEqual(win.__v071Events.length, 0, "mixed buffer holds all live frames");

  resolveHistory();
  await flushTicks(50);

  const seqs = win.__v071Events.filter((ev) => Number.isInteger(ev.seq)).map((ev) => ev.seq);
  assert.deepStrictEqual(seqs, [1, 2, 3, 4, 5], "sequenced frames delivered in order without loss");
  const syncIds = win.__v071Events.filter((ev) => ev.kind === "workbench_sync").map((ev) => ev.id);
  assert.deepStrictEqual(syncIds, ["sync-1", "sync-2"], "unsequenced frames deduped by id in arrival order");
  assert.strictEqual(api.getLastEventSeq(), 5);
  assert.strictEqual(api.sseGate.watermark, 5);
  assert.strictEqual(api.sseGate.syncing, false);
  console.log("V071_SSE_MIXED_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "V071_SSE_MIXED_OK",
        )

    def test_max_buffer_cap_and_overflow_triggers_bounded_resync(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  let resolveHistory = null;
  const historyGate = new Promise((resolve) => {
    resolveHistory = () => resolve(makeResp({
      ok: true,
      serverEpoch: "ep-a",
      events: [
        { seq: 1, id: "hist-1", kind: "worker_progress", taskId: "TASK-NOPE", text: "h1" },
        { seq: 2, id: "hist-2", kind: "worker_progress", taskId: "TASK-NOPE", text: "h2" },
      ],
      cursor: 2,
      latestSeq: 2,
      discussionStates: [],
      fellBehind: false,
    }));
  });
  const eventUrls = [];
  const { win, api } = await bootWorkbench({
    maxBufferOverride: 3,
    fetchImpl: async (url) => {
      const target = String(url || "");
      if (target.startsWith("/api/events?since=")) {
        eventUrls.push(target);
        if (eventUrls.length === 1) return await historyGate;
        return makeResp({
          ok: true,
          serverEpoch: "ep-a",
          events: [
            { seq: 13, id: "replay-13", kind: "worker_progress", taskId: "TASK-NOPE", text: "r13" },
            { seq: 14, id: "replay-14", kind: "worker_progress", taskId: "TASK-NOPE", text: "r14" },
          ],
          cursor: 14,
          latestSeq: 14,
          discussionStates: [],
          fellBehind: false,
        });
      }
      if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
      return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
    },
  });
  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  win.__v071Events.length = 0;
  win.__v071SyncWorkbenchCalls = 0;

  api.connectEventStream();
  const es = FakeEventSource.instances[0];
  es.emit("open", {});
  for (const seq of [10, 11, 12, 13, 14]) {
    es.emit("worker_progress", { seq, id: `sse-${seq}`, kind: "worker_progress", taskId: "TASK-NOPE", text: `live ${seq}` });
  }
  assert.strictEqual(api.sseGate.buffer.length, 3, "maxBuffer is a hard cap");
  assert.strictEqual(api.sseGate.overflow, true, "exceeding maxBuffer marks overflow");

  resolveHistory();
  await flushTicks(80);

  const seqs = win.__v071Events.filter((ev) => Number.isInteger(ev.seq)).map((ev) => ev.seq);
  assert.deepStrictEqual(seqs, [1, 2, 10, 11, 12, 13, 14], "overflow resync recovers dropped frames");
  assert.ok(win.__v071SyncWorkbenchCalls >= 1, "overflow triggers syncWorkbench");
  assert.ok(eventUrls.length >= 2, "overflow triggers fallback pollEventsOnce");
  assert.ok(eventUrls.length <= 3, `overflow resync must be bounded: ${eventUrls.join(",")}`);
  assert.strictEqual(api.sseGate.syncing, false);
  console.log("V071_SSE_OVERFLOW_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "V071_SSE_OVERFLOW_OK",
        )

    def test_http_epoch_switch_reconnects_event_source_at_zero_cursor(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  let initialHistoryServed = false;
  let switchResponseServed = false;
  const { win, api } = await bootWorkbench({
    fetchImpl: async (url) => {
      const target = String(url || "");
      if (target.startsWith("/api/events?since=")) {
        if (!initialHistoryServed) {
          initialHistoryServed = true;
          return makeResp({
            ok: true,
            serverEpoch: "ep-a",
            events: [
              { seq: 4, id: "a4", kind: "worker_progress", taskId: "TASK-NOPE", text: "a4" },
              { seq: 5, id: "a5", kind: "worker_progress", taskId: "TASK-NOPE", text: "a5" },
            ],
            cursor: 5,
            latestSeq: 5,
            discussionStates: [],
            fellBehind: false,
          });
        }
        if (!switchResponseServed && target === "/api/events?since=5") {
          switchResponseServed = true;
          return makeResp({
            ok: true,
            serverEpoch: "ep-b",
            events: [],
            cursor: 0,
            latestSeq: 0,
            discussionStates: [],
            fellBehind: false,
          });
        }
        return makeResp({
          ok: true,
          serverEpoch: "ep-b",
          events: [
            { seq: 1, id: "b1", kind: "worker_progress", taskId: "TASK-NOPE", text: "b1" },
            { seq: 2, id: "b2", kind: "worker_progress", taskId: "TASK-NOPE", text: "b2" },
          ],
          cursor: 2,
          latestSeq: 2,
          discussionStates: [],
          fellBehind: false,
        });
      }
      if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
      return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
    },
  });
  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  win.__v071Events.length = 0;

  api.connectEventStream();
  const es0 = FakeEventSource.instances[0];
  es0.emit("open", {});
  await flushTicks(20);
  assert.strictEqual(api.getLastEventSeq(), 5);
  assert.strictEqual(api.sseGate.watermark, 5);

  await api.pollEventsOnce();
  await flushTicks(60);

  assert.strictEqual(FakeEventSource.instances.length, 2, "epoch change must establish a fresh EventSource");
  const es1 = FakeEventSource.instances[1];
  assert.strictEqual(es0.closed, true, "old EventSource with stale since cursor is closed");
  assert.strictEqual(es1.url, "/api/events?stream=1", "reconnected stream resets since cursor");
  const seqs = win.__v071Events.filter((ev) => Number.isInteger(ev.seq)).map((ev) => ev.seq);
  assert.deepStrictEqual(seqs, [4, 5, 1, 2], "new epoch history is delivered after reconnect");
  assert.strictEqual(api.getLastEventSeq(), 2);
  assert.strictEqual(api.sseGate.watermark, 2);
  assert.strictEqual(api.sseGate.syncing, false);
  console.log("V071_SSE_EPOCH_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "V071_SSE_EPOCH_OK",
        )

    def test_multipage_history_delivers_201st_event_with_buffered_sse_both_server_shapes(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  const allEvents = Array.from({ length: 201 }, (_, index) => ({
    seq: index + 1,
    id: `e-${index + 1}`,
    kind: "worker_progress",
    taskId: "TASK-NOPE",
    text: `event ${index + 1}`,
  }));

  async function runScenario(name, page1Meta) {
    let resolvePage1 = null;
    let resolvePage2 = null;
    const page1Gate = new Promise((resolve) => { resolvePage1 = resolve; });
    const page2Gate = new Promise((resolve) => { resolvePage2 = resolve; });
    const eventUrls = [];
    const { win, api } = await bootWorkbench({
      fetchImpl: async (url) => {
        const target = String(url || "");
        if (target.startsWith("/api/events?since=")) {
          eventUrls.push(target);
          const query = target.slice(target.indexOf("?") + 1);
          const since = Number(new URLSearchParams(query).get("since"));
          if (since === 0) return await page1Gate;
          if (since === 200) return await page2Gate;
          return makeResp({
            ok: true,
            serverEpoch: "ep-a",
            events: [],
            cursor: since,
            latestSeq: 201,
            hasMore: false,
            discussionStates: [],
            fellBehind: false,
          });
        }
        if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
        return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
      },
    });
    const FakeEventSource = makeFakeEventSource();
    win.EventSource = FakeEventSource;
    win.__v071Events.length = 0;
    api.connectEventStream();
    assert.strictEqual(FakeEventSource.instances.length, 1, `${name}: one SSE connection`);
    const es = FakeEventSource.instances[0];
    es.emit("open", {});
    es.emit("worker_progress", allEvents[200]);
    assert.strictEqual(win.__v071Events.length, 0, `${name}: live SSE frame buffered during history sync`);
    assert.strictEqual(api.sseGate.syncing, true, `${name}: gate is syncing`);
    await flushTicks(5);
    assert.ok(eventUrls.includes("/api/events?since=0"), `${name}: initial history request`);

    resolvePage1(makeResp({
      ok: true,
      serverEpoch: "ep-a",
      events: allEvents.slice(0, 200),
      cursor: page1Meta.cursor,
      latestSeq: 201,
      ...(page1Meta.hasMore !== undefined ? { hasMore: page1Meta.hasMore } : {}),
      discussionStates: [],
      fellBehind: false,
    }));
    await flushTicks(20);
    assert.ok(
      eventUrls.includes("/api/events?since=200"),
      `${name}: pagination continues from consumed event cursor (${eventUrls.join(",")})`,
    );
    resolvePage2(makeResp({
      ok: true,
      serverEpoch: "ep-a",
      events: allEvents.slice(200),
      cursor: 201,
      latestSeq: 201,
      hasMore: false,
      discussionStates: [],
      fellBehind: false,
    }));
    await flushTicks(80);
    const seqs = win.__v071Events.filter((ev) => Number.isInteger(ev?.seq)).map((ev) => ev.seq);
    assert.deepStrictEqual(seqs, allEvents.map((ev) => ev.seq), `${name}: 201 events delivered once without loss`);
    assert.strictEqual(api.getLastEventSeq(), 201, `${name}: cursor reaches 201`);
    assert.strictEqual(api.sseGate.watermark, 201, `${name}: watermark reaches 201`);
    assert.strictEqual(api.sseGate.syncing, false, `${name}: sync settles`);
  }

  await runScenario("new-server", { cursor: 200, hasMore: true });
  await runScenario("old-server-full-page", { cursor: 201 });
  console.log("V071_SSE_MULTIPAGE_201_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "V071_SSE_MULTIPAGE_201_OK",
        )

    def test_stale_generation_poll_cannot_mutate_current_sse_state(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  const gates = [];
  function makeGate() {
    let resolve = null;
    const promise = new Promise((done) => { resolve = done; });
    return { promise, resolve };
  }
  const { win, api } = await bootWorkbench({
    fetchImpl: async (url) => {
      const target = String(url || "");
      if (target.startsWith("/api/events?since=")) {
        const gate = makeGate();
        gate.url = target;
        gates.push(gate);
        return await gate.promise;
      }
      if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
      return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
    },
  });
  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  win.__v071Events.length = 0;

  api.syncServerEpoch("ep-a");
  api.setLastEventSeq(7);
  api.markSeen("seen-keep");
  const gen1 = api.getEventStreamGen();
  const oldPoll = api.pollEventsOnce(gen1);
  await flushTicks(5);
  assert.strictEqual(gates.length, 1, "old generation poll issued its history request");
  assert.strictEqual(gates[0].url, "/api/events?since=7");

  api.connectEventStream();
  const gen2 = api.getEventStreamGen();
  assert.ok(gen2 > gen1, "connectEventStream increments event stream generation");
  await flushTicks(5);
  assert.strictEqual(gates.length, 2, "new generation poll started independently");

  gates[0].resolve(makeResp({
    ok: true,
    serverEpoch: "ep-b",
    events: [
      { seq: 1, id: "stale-1", kind: "worker_progress", taskId: "TASK-NOPE", text: "stale 1" },
      { seq: 99, id: "stale-99", kind: "worker_progress", taskId: "TASK-NOPE", text: "stale 99" },
    ],
    cursor: 99,
    latestSeq: 99,
    hasMore: true,
    discussionStates: [],
    fellBehind: false,
  }));
  await oldPoll;
  await flushTicks(10);

  assert.strictEqual(api.getLastEventSeq(), 7, "stale poll must not advance lastEventSeq");
  assert.strictEqual(api.getLastServerEpoch(), "ep-a", "stale poll must not switch server epoch");
  assert.strictEqual(api.hasSeen("seen-keep"), true, "stale epoch payload must not clear seen ids");
  assert.strictEqual(api.hasSeen("stale-99"), false, "stale payload must not mark seen ids");
  assert.strictEqual(win.__v071Events.length, 0, "stale history frames must not be delivered");
  assert.strictEqual(api.sseGate.watermark, 0, "stale poll must not commit the SSE watermark");

  gates[1].resolve(makeResp({
    ok: true,
    serverEpoch: "ep-a",
    events: [],
    cursor: 7,
    latestSeq: 7,
    discussionStates: [],
    fellBehind: false,
  }));
  await flushTicks(30);
  assert.strictEqual(api.getLastEventSeq(), 7, "current generation keeps consumed cursor");
  assert.strictEqual(api.sseGate.watermark, 7, "current generation commits only its own watermark");
  console.log("V071_SSE_STALE_GEN_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "V071_SSE_STALE_GEN_OK",
        )

    def test_overlapping_polls_do_not_lose_pending_ops_refresh(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  let opsStatusCalls = 0;
  let eventCall = 0;
  let resolveB2 = null;
  let resolveA = null;
  let b2StartedResolve = null;
  const b2Started = new Promise((resolve) => { b2StartedResolve = resolve; });
  const { api } = await bootWorkbench({
    fetchImpl: async (url) => {
      const target = String(url || "");
      if (target === "/api/ops/status") {
        opsStatusCalls += 1;
        return makeResp({ ok: true });
      }
      if (target.startsWith("/api/events?since=")) {
        eventCall += 1;
        if (eventCall === 1) {
          return makeResp({
            ok: true,
            serverEpoch: "ep-a",
            events: [
              { seq: 1, id: "approval-1", kind: "approval_decided", meta: { outcome: "approved" }, text: "approve" },
            ],
            cursor: 1,
            latestSeq: 2,
            discussionStates: [],
            fellBehind: false,
          });
        }
        if (eventCall === 2) {
          b2StartedResolve();
          return await new Promise((resolve) => { resolveB2 = resolve; });
        }
        if (eventCall === 3) {
          return await new Promise((resolve) => { resolveA = resolve; });
        }
        return makeResp({
          ok: true,
          serverEpoch: "ep-a",
          events: [],
          cursor: 1,
          latestSeq: 2,
          discussionStates: [],
          fellBehind: false,
        });
      }
      if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
      return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
    },
  });
  opsStatusCalls = 0;

  const pollB = api.pollEventsOnce();
  await b2Started;
  const pollA = api.pollEventsOnce();
  await flushTicks(5);
  resolveB2(makeResp({
    ok: true,
    serverEpoch: "ep-a",
    events: [],
    cursor: 1,
    latestSeq: 2,
    discussionStates: [],
    fellBehind: false,
  }));
  await pollB;
  await flushTicks(15);
  assert.strictEqual(opsStatusCalls, 1, "overlapping poll must not clear pending loadOpsStatus refresh");
  resolveA(makeResp({
    ok: true,
    serverEpoch: "ep-a",
    events: [],
    cursor: 1,
    latestSeq: 2,
    discussionStates: [],
    fellBehind: false,
  }));
  await pollA;
  await flushTicks(10);
  assert.strictEqual(opsStatusCalls, 1, "ops status refresh stays single-shot");
  console.log("V071_SSE_OVERLAP_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "V071_SSE_OVERLAP_OK",
        )

    def test_overflow_recovery_buffers_live_sse_and_delivers_all_706_events(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  const seenUrls = [];
  let releaseInitialHistory = null;
  const initialHistoryPromise = new Promise((resolve) => { releaseInitialHistory = resolve; });
  let releaseRecoveryPage1 = null;
  const recoveryPage1Promise = new Promise((resolve) => { releaseRecoveryPage1 = resolve; });
  let recoveryPage1StartedResolve = null;
  const recoveryPage1Started = new Promise((resolve) => { recoveryPage1StartedResolve = resolve; });
  let firstHistoryStartedResolve = null;
  const firstHistoryStarted = new Promise((resolve) => { firstHistoryStartedResolve = resolve; });

  const makeEvents = (fromSeq, toSeq) => {
    const out = [];
    for (let s = fromSeq; s <= toSeq; s += 1) {
      out.push({ seq: s, id: "ov-" + s, kind: "worker_progress", taskId: "TASK-OV", text: "e" + s });
    }
    return out;
  };

  let eventsFetchCount = 0;
  const { win, api } = await bootWorkbench({
    fetchImpl: async (url) => {
      const target = String(url || "");
      if (target.startsWith("/api/events?since=")) {
        seenUrls.push(target);
        eventsFetchCount += 1;
        if (eventsFetchCount === 1) {
          firstHistoryStartedResolve();
          return await initialHistoryPromise;
        }
        if (eventsFetchCount === 2) {
          recoveryPage1StartedResolve();
          return await recoveryPage1Promise;
        }
        if (target.includes("since=700")) {
          return makeResp({
            ok: true,
            serverEpoch: "ep-ov",
            events: makeEvents(701, 706),
            cursor: 706,
            latestSeq: 706,
            hasMore: false,
            discussionStates: [],
            fellBehind: false,
          });
        }
        return makeResp({
          ok: true,
          serverEpoch: "ep-ov",
          events: [],
          cursor: 706,
          latestSeq: 706,
          hasMore: false,
          discussionStates: [],
          fellBehind: false,
        });
      }
      if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
      return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
    },
  });

  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  win.__v071Events.length = 0;
  api.connectEventStream();
  await firstHistoryStarted;
  const es = FakeEventSource.instances[FakeEventSource.instances.length - 1];
  es.emit("open", {});

  // While initial history (1..2) is in flight, SSE delivers 1..705 -> overflows 500-event buffer.
  for (let s = 1; s <= 705; s += 1) {
    es.emit("worker_progress", { seq: s, id: "ov-" + s, kind: "worker_progress", taskId: "TASK-OV", text: "e" + s });
  }
  assert.strictEqual(api.sseGate.buffer.length, 500);
  assert.strictEqual(api.sseGate.overflow, true);

  // Initial history returns 1..2 -> commits (drains 3..500) + starts overflow recovery from since=500.
  releaseInitialHistory(makeResp({
    ok: true,
    serverEpoch: "ep-ov",
    events: makeEvents(1, 2),
    cursor: 2,
    latestSeq: 2,
    hasMore: false,
    discussionStates: [],
    fellBehind: false,
  }));
  await recoveryPage1Started;

  // Live SSE event 706 arrives BEFORE recovery page 1 resolves!
  // Gate MUST still be syncing so 706 is buffered and cannot jump lastEventSeq to 706.
  assert.strictEqual(api.sseGate.syncing, true, "sseGate must stay in syncing mode during overflow recovery");
  es.emit("worker_progress", { seq: 706, id: "ov-706", kind: "worker_progress", taskId: "TASK-OV", text: "e706" });

  // Recovery page 1 returns 501..700 (hasMore=true, latestSeq=706).
  releaseRecoveryPage1(makeResp({
    ok: true,
    serverEpoch: "ep-ov",
    events: makeEvents(501, 700),
    cursor: 700,
    latestSeq: 706,
    hasMore: true,
    discussionStates: [],
    fellBehind: false,
  }));
  await flushTicks(80);

  const deliveredSeqs = win.__v071Events
    .filter((ev) => String(ev?.id || "").startsWith("ov-"))
    .map((ev) => ev.seq);
  const missing = [];
  for (let s = 1; s <= 706; s += 1) {
    if (!deliveredSeqs.includes(s)) missing.push(s);
  }
  assert.deepStrictEqual(missing, [], "no events may be missing across overflow recovery: " + JSON.stringify({ missing, seenUrls }));
  assert.strictEqual(new Set(deliveredSeqs).size, 706);
  assert.strictEqual(deliveredSeqs.length, 706, "no duplicate deliveries across overflow recovery");
  assert.strictEqual(api.getLastEventSeq(), 706);
  assert.strictEqual(api.sseGate.watermark, 706);
  assert.strictEqual(api.sseGate.syncing, false, "sseGate exits syncing once overflow recovery finishes");
  console.log("V071_SSE_OVERFLOW_706_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "V071_SSE_OVERFLOW_706_OK",
        )

    def test_polling_epoch_reset_between_cycles_restarts_from_zero_without_missing_events(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  const seenUrls = [];
  let epoch = "ep-a";
  const epochAEvents = Array.from({ length: 5 }, (_, i) => ({
    seq: i + 1,
    id: `a-${i + 1}`,
    kind: "worker_progress",
    taskId: "TASK-A",
    text: `a-${i + 1}`,
  }));
  const epochBEvents = Array.from({ length: 10 }, (_, i) => ({
    seq: i + 1,
    id: `b-${i + 1}`,
    kind: "worker_progress",
    taskId: "TASK-B",
    text: `b-${i + 1}`,
  }));

  const timers = [];
  let nextTimerId = 9000;
  const { win, api } = await bootWorkbench({
    fetchImpl: async (url) => {
      const target = String(url || "");
      if (target.startsWith("/api/events?since=")) {
        seenUrls.push(target);
        const since = Number(new URLSearchParams(target.slice(target.indexOf("?") + 1)).get("since"));
        const src = epoch === "ep-a" ? epochAEvents : epochBEvents;
        const page = src.filter((ev) => ev.seq > since);
        return makeResp({
          ok: true,
          serverEpoch: epoch,
          events: page,
          cursor: src.length,
          latestSeq: src.length,
          hasMore: false,
          discussionStates: [],
          fellBehind: false,
        });
      }
      if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
      return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
    },
  });
  win.setTimeout = (fn, delay) => {
    const entry = { id: ++nextTimerId, fn, delay, cleared: false };
    timers.push(entry);
    return entry.id;
  };
  win.clearTimeout = (id) => {
    for (const t of timers) {
      if (t.id === id) t.cleared = true;
    }
  };

  win.__v071Events.length = 0;
  api.startPollingFallback();
  await flushTicks(30);
  assert.strictEqual(api.getLastEventSeq(), 5, "polling finishes epoch A at seq 5");

  // Capture any scheduled polling timer before epoch switches.
  const staleTimers = timers.filter((t) => !t.cleared && t.delay === 3000);
  assert.ok(staleTimers.length >= 1, "ordinary 3000ms polling timer scheduled");

  // Another HTTP response announces epoch B -> syncServerEpoch resets cursor to 0 and restarts polling from 0.
  epoch = "ep-b";
  assert.strictEqual(api.syncServerEpoch("ep-b"), true);
  assert.ok(staleTimers.every((t) => t.cleared), "epoch reset clears stale polling timer");

  // Even if an old timer callback somehow runs, stale pollGen must be ignored.
  for (const t of staleTimers) {
    try { t.fn(); } catch (_) {}
  }
  await flushTicks(40);

  const bSeqs = win.__v071Events
    .filter((ev) => String(ev?.id || "").startsWith("b-"))
    .map((ev) => ev.seq);
  assert.deepStrictEqual(
    bSeqs,
    [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
    `epoch B must deliver 1..10 without skipping 1..5 (urls=${seenUrls.join(",")})`,
  );
  assert.strictEqual(api.getLastEventSeq(), 10);
  console.log("V071_POLLING_EPOCH_RESET_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "V071_POLLING_EPOCH_RESET_OK",
        )


if __name__ == "__main__":
    unittest.main()
