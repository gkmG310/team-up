"""v0.8.5 smooth SSE contracts: visible server keepalive, no permanent frontend lock,
backoff recovery, half-open watchdog, foreground/online catch-up and debounced sync."""
from __future__ import annotations

import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_v071_sse_watermark_and_fence import (
    _KimiRenewal,
    _Runtime,
    _completed_outcome,
    HostCliInfo,
    QuotaAndModelBridge,
    DispatchScheduler,
    TeamUpApp,
    TeamUpHTTPServer,
    TeamUpStore,
)


ROOT = Path(__file__).resolve().parents[1]
SERVER_PY = ROOT / "src" / "teamupd" / "server.py"
WORKBENCH = ROOT / "window" / "kimi_vendor" / "workbench.js"
SSE_GATE = ROOT / "window" / "kimi_vendor" / "workbench-sse.js"


NODE_HARNESS = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const workbenchPath = process.argv[1];
const catalogSrc = fs.readFileSync(path.join(path.dirname(workbenchPath), "workbench-catalog.js"), "utf8");
const workbenchSrcRaw = fs.readFileSync(workbenchPath, "utf8");
const sseSrc = fs.readFileSync(process.argv[2], "utf8");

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
    querySelector() { return null; },
    querySelectorAll() { return []; },
    closest() { return null; },
    contains(other) { return other === el; },
    append(...nodes) { for (const item of nodes) { if (item) el.children.push(item); } },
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
    emit(kind, payload = {}) {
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
    clone() { return makeResp(payload, status); },
    json: async () => payload,
  };
}

function tick() { return new Promise((resolve) => setImmediate(resolve)); }
async function flushTicks(count = 30) {
  for (let i = 0; i < count; i += 1) await tick();
}

async function bootWorkbench({ fetchImpl } = {}) {
  let nowMs = 1700000000000;
  let nextTimerId = 1;
  const timeouts = new Map();
  const intervals = new Map();
  const fakeSetTimeout = (fn, delay = 0) => {
    const id = nextTimerId++;
    timeouts.set(id, { id, fn, delay: Number(delay) || 0, due: nowMs + (Number(delay) || 0) });
    return id;
  };
  const fakeClearTimeout = (id) => { timeouts.delete(id); };
  const fakeSetInterval = (fn, delay = 0) => {
    const id = nextTimerId++;
    intervals.set(id, { id, fn, delay: Number(delay) || 0 });
    return id;
  };
  const fakeClearInterval = (id) => { intervals.delete(id); };

  const docListeners = new Map();
  const winListeners = new Map();
  const addListener = (map, type, fn) => {
    if (!map.has(type)) map.set(type, []);
    map.get(type).push(fn);
  };

  class FakeDate extends Date {
    constructor(...args) { super(...(args.length ? args : [nowMs])); }
    static now() { return nowMs; }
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
    sessionStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    matchMedia() { return { matches: false, addEventListener() {} }; },
    addEventListener(type, fn) { addListener(winListeners, type, fn); },
    removeEventListener() {},
    dispatchEvent() {},
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
    setInterval: fakeSetInterval,
    clearInterval: fakeClearInterval,
    requestAnimationFrame(fn) { fn(); return 1; },
    EventSource: undefined,
    location: { href: "http://127.0.0.1:8766/", origin: "http://127.0.0.1:8766", protocol: "http:", search: "", hostname: "127.0.0.1" },
    navigator: { clipboard: { writeText: async () => {} } },
    Notification: undefined,
    crypto: { randomUUID: () => "00000000-0000-4000-8000-000000000000" },
    fetch: (...args) => fetchImpl(...args),
    __v085SyncCalls: 0,
    __v085Events: [],
  };
  win.window = win;
  const doc = {
    body,
    hidden: false,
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
    addEventListener(type, fn) { addListener(docListeners, type, fn); },
    removeEventListener() {},
  };

  const ctx = vm.createContext({
    window: win,
    document: doc,
    localStorage: win.localStorage,
    sessionStorage: win.sessionStorage,
    navigator: win.navigator,
    location: win.location,
    fetch: (...args) => fetchImpl(...args),
    setTimeout: fakeSetTimeout,
    clearTimeout: fakeClearTimeout,
    setInterval: fakeSetInterval,
    clearInterval: fakeClearInterval,
    requestAnimationFrame: win.requestAnimationFrame,
    Date: FakeDate,
    Event: class Event { constructor(type) { this.type = type; } },
    AbortSignal: globalThis.AbortSignal,
    AbortController: globalThis.AbortController,
    URLSearchParams,
    console, Map, Set, Math, JSON, Array, Object, Number, String, Boolean, RegExp, Promise, Error,
    encodeURIComponent, decodeURIComponent,
  });

  vm.runInContext(catalogSrc, ctx, { filename: "workbench-catalog.js" });
  vm.runInContext(sseSrc, ctx, { filename: "workbench-sse.js" });

  const syncHook = "  async function syncWorkbench() {\n";
  assert.ok(workbenchSrcRaw.includes(syncHook), "syncWorkbench signature present");
  const eventHook = "  function handleLiveChatEvent(ev, { advanceCursor = false, batchOpsStatus = false } = {}) {\n";
  assert.ok(workbenchSrcRaw.includes(eventHook), "handleLiveChatEvent signature present");
  const srcWithSync = workbenchSrcRaw
    .replace(
      syncHook,
      syncHook + "    window.__v085SyncCalls = (window.__v085SyncCalls || 0) + 1;\n",
    )
    .replace(
      eventHook,
      eventHook + "    if (window.__v085Events) window.__v085Events.push(ev);\n",
    );
  const closure = "\n})();";
  const closureAt = srcWithSync.lastIndexOf(closure);
  assert.ok(closureAt > 0, "workbench IIFE closure found");
  const exposeApi = `
  window.__v085 = {
    pollEventsOnce,
    connectEventStream,
    startPollingFallback,
    scheduleSyncWorkbench,
    getEventsMode: () => eventsMode,
    setEventsMode: (m) => { eventsMode = m; },
    getLastSseActivityAt: () => lastSseActivityAt,
    getLastEventSeq: () => lastEventSeq,
    getEventSource: () => eventSource,
    setRemoteUnauth: () => { remoteSessionActive = true; remoteSessionAuthenticated = false; },
    getBootAuthVerified: () => bootAuthVerified,
    stopEventTimers,
    sseGate,
  };
`;
  const src = srcWithSync.slice(0, closureAt) + exposeApi + srcWithSync.slice(closureAt);
  vm.runInContext(src, ctx, { filename: "workbench.js" });
  await flushTicks(20);

  async function runDueTimeouts() {
    for (let round = 0; round < 60; round += 1) {
      const due = [...timeouts.values()].filter((t) => t.due <= nowMs).sort((a, b) => a.due - b.due);
      if (!due.length) { await flushTicks(5); break; }
      for (const t of due) {
        if (!timeouts.has(t.id)) continue;
        timeouts.delete(t.id);
        t.fn();
      }
      await flushTicks(5);
    }
  }

  return {
    win,
    doc,
    api: win.__v085,
    timers: { timeouts, intervals },
    async advance(ms) { nowMs += ms; await runDueTimeouts(); },
    advanceClock(ms) { nowMs += ms; },
    runDueTimeouts,
    runIntervals() { for (const iv of [...intervals.values()]) iv.fn(); },
    fireDoc(type, ev = {}) {
      for (const fn of (docListeners.get(type) || []).slice()) fn({ type, ...ev });
    },
    fireWin(type, ev = {}) {
      for (const fn of (winListeners.get(type) || []).slice()) fn({ type, ...ev });
    },
  };
}
"""


def _run_node(test: unittest.TestCase, body: str, marker: str) -> None:
    script = NODE_HARNESS + "\n" + body
    proc = subprocess.run(
        ["node", "-e", script, str(WORKBENCH), str(SSE_GATE)],
        capture_output=True,
        text=True,
        timeout=45,
    )
    test.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
    test.assertIn(marker, proc.stdout)


class ServerVisibleKeepaliveTests(unittest.TestCase):
    def test_sse_stream_emits_named_keepalive_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = TeamUpStore(root / "data" / "teamup.sqlite3")
            runtime = _Runtime()
            scheduler = DispatchScheduler(
                store=store,
                runtime=runtime,
                data_root=root / "data",
                quota_bridge=QuotaAndModelBridge(),
                clis={"codex": HostCliInfo(role="codex", configured=True, exe="fake", status="ready")},
                worker_runner=lambda cli, **kwargs: _completed_outcome(),
                max_concurrency=1,
            )
            app = TeamUpApp(
                store=store,
                runtime=runtime,
                scheduler=scheduler,
                quota_bridge=QuotaAndModelBridge(),
                static_dir=WORKBENCH.parent,
                port=0,
                enable_local_lead_cli=False,
                kimi_renewal_manager=_KimiRenewal(),
                data_root=root / "data",
                repo_root=root,
            )
            httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
            port = int(httpd.server_address[1])
            app.port = port
            server_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            server_thread.start()
            stop_wait = threading.Event()
            baseline_threads = set(threading.enumerate())
            try:
                live_tick = app.broadcaster._live_tick

                def fast_idle_wait(_cursor, _tick, timeout=None):
                    stop_wait.wait(timeout=0.03)
                    return (int(_cursor), live_tick)

                with patch.object(app.broadcaster, "wait_after", side_effect=fast_idle_wait):
                    sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
                    try:
                        sock.sendall(
                            (
                                "GET /api/events?stream=1 HTTP/1.1\r\n"
                                f"Host: 127.0.0.1:{port}\r\n"
                                "Accept: text/event-stream\r\n"
                                "Connection: close\r\n\r\n"
                            ).encode("utf-8")
                        )
                        buf = b""
                        deadline = time.monotonic() + 4.5
                        while time.monotonic() < deadline and b"event: keepalive\ndata: {}\n\n" not in buf:
                            chunk = sock.recv(4096)
                            if not chunk:
                                break
                            buf += chunk
                    finally:
                        stop_wait.set()
                        sock.close()
                        for t in threading.enumerate():
                            if t not in baseline_threads and t is not threading.current_thread() and t is not server_thread:
                                t.join(timeout=3.0)
                self.assertIn(b"200", buf.split(b"\r\n", 1)[0])
                self.assertIn(b"event: server_epoch", buf)
                self.assertIn(b"event: keepalive\ndata: {}\n\n", buf)
                self.assertNotIn(b": keepalive\n\n", buf)
            finally:
                httpd.shutdown()
                httpd.server_close()
                server_thread.join(timeout=3.0)
                scheduler.stop()
                app.kimi_renewal.stop()

    def test_source_contracts_and_pure_lf(self) -> None:
        server_raw = SERVER_PY.read_bytes()
        js_raw = WORKBENCH.read_bytes()
        test_raw = Path(__file__).read_bytes()
        self.assertNotIn(b"\r", server_raw)
        self.assertNotIn(b"\r", js_raw)
        self.assertNotIn(b"\r", test_raw)

        js = js_raw.decode("utf-8")
        py = server_raw.decode("utf-8")
        sse_start = py.index("    def _handle_sse(")
        sse_end = py.index("    def do_GET(", sse_start)
        self.assertIn('write_chunk("event: keepalive\\ndata: {}\\n\\n")', py[sse_start:sse_end])

        self.assertIn('es.addEventListener("keepalive"', js)
        self.assertIn('document.addEventListener("visibilitychange"', js)
        self.assertIn('window.addEventListener("online"', js)
        self.assertIn("function scheduleSyncWorkbench()", js)
        self.assertIn("let lastSseActivityAt =", js)

        poll_start = js.index("  async function pollEventsOnce(")
        poll_end = js.index("  function startPollingFallback()", poll_start)
        poll_block = js[poll_start:poll_end]
        self.assertNotIn('eventsMode = "disabled"', poll_block)
        self.assertIn("nextSseRecoveryBackoffMs()", poll_block)
        self.assertIn("SSE_RECOVERY_BACKOFF_MS = [3000, 6000, 12000, 20000]", js)
        self.assertIn("Date.now() - lastSseActivityAt > 45000", js)
        self.assertIn("Date.now() - lastSseActivityAt > 35000", js)
        self.assertIn("Date.now() - connectedSince > 240000", js)


class SmoothSseNodeBehaviorTests(unittest.TestCase):
    def test_keepalive_updates_activity_and_watchdog_rebuilds_stale_stream(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  const fetchImpl = async (url) => {
    const target = String(url || "");
    if (target.startsWith("/api/events?since=")) {
      const since = Number(new URLSearchParams(target.slice(target.indexOf("?") + 1)).get("since") || "0");
      return makeResp({ ok: true, serverEpoch: "ep-a", events: [], cursor: since, latestSeq: since, hasMore: false, discussionStates: [], fellBehind: false });
    }
    if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
    return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
  };
  const { win, doc, api, advanceClock, runIntervals, timers } = await bootWorkbench({ fetchImpl });
  assert.ok(timers.intervals.size >= 1, "watchdog interval registered");
  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  api.connectEventStream();
  const es0 = FakeEventSource.instances[0];
  es0.emit("open");
  await flushTicks(20);
  assert.strictEqual(api.getEventsMode(), "sse");
  const tOpen = api.getLastSseActivityAt();

  advanceClock(20000);
  es0.emit("keepalive", {});
  assert.strictEqual(api.getLastSseActivityAt(), tOpen + 20000, "named keepalive event refreshes lastSseActivityAt");
  assert.strictEqual(FakeEventSource.instances.length, 1, "fresh keepalive keeps existing stream");

  advanceClock(46000);
  runIntervals();
  await flushTicks(30);
  assert.strictEqual(FakeEventSource.instances.length, 2, "watchdog silently rebuilds after 45s without events/keepalive");
  assert.strictEqual(es0.closed, true, "stale half-open EventSource closed on watchdog rebuild");

  doc.hidden = true;
  advanceClock(60000);
  runIntervals();
  await flushTicks(10);
  assert.strictEqual(FakeEventSource.instances.length, 2, "watchdog skips rebuild while document is hidden");
  console.log("KEEPALIVE_WATCHDOG_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "KEEPALIVE_WATCHDOG_OK",
        )

    def test_transient_503_backoff_recovers_to_sse_and_catches_up_missed_events(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  let phase = "init";
  const fetchImpl = async (url) => {
    const target = String(url || "");
    if (target.startsWith("/api/events?since=")) {
      if (phase === "fail") return makeResp({ ok: false, error: "bad gateway" }, 503);
      const since = Number(new URLSearchParams(target.slice(target.indexOf("?") + 1)).get("since") || "0");
      const events = phase === "init"
        ? (since < 5 ? [{ seq: 5, id: "e5", kind: "worker_progress", taskId: "TASK-NOPE", text: "e5" }] : [])
        : (since < 6
          ? [
              { seq: 6, id: "m6", kind: "worker_progress", taskId: "TASK-NOPE", text: "m6" },
              { seq: 7, id: "m7", kind: "worker_progress", taskId: "TASK-NOPE", text: "m7" },
            ]
          : []);
      return makeResp({ ok: true, serverEpoch: "ep-a", events, cursor: events.length ? events[events.length - 1].seq : since, latestSeq: 7, hasMore: false, discussionStates: [], fellBehind: false });
    }
    if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
    return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
  };
  const { win, api, timers } = await bootWorkbench({ fetchImpl });
  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  api.connectEventStream();
  const es0 = FakeEventSource.instances[0];
  es0.emit("open");
  await flushTicks(30);
  assert.strictEqual(api.getLastEventSeq(), 5, "baseline cursor at 5");
  assert.strictEqual(api.getEventsMode(), "sse");

  win.__v085Events.length = 0;
  phase = "fail";
  es0.onerror();
  await flushTicks(30);
  assert.strictEqual(api.getEventsMode(), "polling", "SSE drop switches to polling without disabling");

  const expectedDelays = [3000, 6000, 12000, 20000, 20000];
  for (let i = 0; i < expectedDelays.length; i += 1) {
    const expected = expectedDelays[i];
    const pending = [...timers.timeouts.values()].filter((t) => t.delay === expected);
    assert.ok(pending.length >= 1, `expected backoff timer ${expected}ms at step ${i}; pending=${[...timers.timeouts.values()].map((t) => t.delay).join(",")}`);
    timers.timeouts.delete(pending[0].id);
    pending[0].fn();
    await flushTicks(30);
    assert.notStrictEqual(api.getEventsMode(), "disabled", "eventsMode never locks to disabled during 503");
  }
  assert.ok([...timers.timeouts.values()].some((t) => t.delay === 20000), "backoff stays capped at 20000ms");
  assert.strictEqual(api.getLastEventSeq(), 5, "cursor does not advance on failed fetches");

  phase = "recover";
  const capTimers = [...timers.timeouts.values()].filter((t) => t.delay === 20000);
  timers.timeouts.delete(capTimers[0].id);
  capTimers[0].fn();
  await flushTicks(40);
  const seqs = win.__v085Events.filter((ev) => Number.isInteger(ev?.seq)).map((ev) => ev.seq);
  assert.deepStrictEqual(seqs, [6, 7], "missed events delivered once after recovery");
  assert.strictEqual(api.getLastEventSeq(), 7);
  assert.strictEqual(api.sseGate.watermark, 7);

  const reconnectTimers = [...timers.timeouts.values()].filter((t) => t.delay === 15000);
  assert.ok(reconnectTimers.length >= 1, "SSE reconnect probe still scheduled");
  timers.timeouts.delete(reconnectTimers[0].id);
  reconnectTimers[0].fn();
  await flushTicks(20);
  const esLive = FakeEventSource.instances[FakeEventSource.instances.length - 1];
  esLive.emit("open");
  await flushTicks(20);
  assert.strictEqual(api.getEventsMode(), "sse", "automatically restores SSE once server recovers");
  console.log("SSE_503_BACKOFF_RECOVERY_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "SSE_503_BACKOFF_RECOVERY_OK",
        )

    def test_transient_unavailable_response_does_not_lock_disabled(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  let unavailable = true;
  const fetchImpl = async (url) => {
    const target = String(url || "");
    if (target.startsWith("/api/events?since=")) {
      if (unavailable) return makeResp({ ok: false, error: "not found during hot reload" }, 501);
      return makeResp({ ok: true, serverEpoch: "ep-a", events: [], cursor: 0, latestSeq: 0, hasMore: false, discussionStates: [], fellBehind: false });
    }
    if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
    return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
  };
  const { api, timers } = await bootWorkbench({ fetchImpl });
  api.startPollingFallback();
  await flushTicks(30);
  assert.notStrictEqual(api.getEventsMode(), "disabled", "unavailable response must not lock eventsMode=disabled");
  const backoffTimer = [...timers.timeouts.values()].find((t) => t.delay === 3000);
  assert.ok(backoffTimer, "unavailable response schedules 3s backoff retry");
  unavailable = false;
  timers.timeouts.delete(backoffTimer.id);
  backoffTimer.fn();
  await flushTicks(30);
  assert.notStrictEqual(api.getEventsMode(), "disabled");
  assert.ok([...timers.timeouts.values()].some((t) => t.delay === 3000), "clean poll resumes ordinary 3s cadence");
  console.log("UNAVAILABLE_NO_LOCK_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "UNAVAILABLE_NO_LOCK_OK",
        )

    def test_300s_rotation_fast_reconnect_once_then_fallback(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  const fetchImpl = async (url) => {
    const target = String(url || "");
    if (target.startsWith("/api/events?since=")) {
      const since = Number(new URLSearchParams(target.slice(target.indexOf("?") + 1)).get("since") || "0");
      return makeResp({ ok: true, serverEpoch: "ep-a", events: [], cursor: since, latestSeq: since, hasMore: false, discussionStates: [], fellBehind: false });
    }
    if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
    return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
  };
  const { win, api, timers, advanceClock } = await bootWorkbench({ fetchImpl });
  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  api.connectEventStream();
  const es0 = FakeEventSource.instances[0];
  es0.emit("open");
  await flushTicks(20);
  assert.strictEqual(api.getEventsMode(), "sse");

  advanceClock(250000);
  es0.onerror();
  assert.strictEqual(es0.closed, true);
  assert.strictEqual(api.getEventsMode(), "sse", "healthy >240s stream close does not immediately drop to polling banner");
  const fastTimers = [...timers.timeouts.values()].filter((t) => t.delay === 500);
  assert.strictEqual(fastTimers.length, 1, "exactly one 500ms silent fast reconnect scheduled");
  timers.timeouts.delete(fastTimers[0].id);
  fastTimers[0].fn();
  await flushTicks(20);
  assert.strictEqual(FakeEventSource.instances.length, 2, "fast reconnect opened a new EventSource");

  const es1 = FakeEventSource.instances[1];
  es1.onerror();
  await flushTicks(20);
  assert.strictEqual(api.getEventsMode(), "polling", "consecutive rapid failure after fast reconnect falls back to polling");
  console.log("ROTATION_FAST_RECONNECT_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "ROTATION_FAST_RECONNECT_OK",
        )

    def test_visibility_online_catchup_debounced_sync_and_remote_guard(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  const fetchImpl = async (url) => {
    const target = String(url || "");
    if (target.startsWith("/api/events?since=")) {
      const since = Number(new URLSearchParams(target.slice(target.indexOf("?") + 1)).get("since") || "0");
      return makeResp({ ok: true, serverEpoch: "ep-a", events: [], cursor: since, latestSeq: since, hasMore: false, discussionStates: [], fellBehind: false });
    }
    if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
    return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
  };
  const { win, doc, api, advance, advanceClock, fireDoc, fireWin } = await bootWorkbench({ fetchImpl });
  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  api.connectEventStream();
  const es0 = FakeEventSource.instances[0];
  es0.emit("open");
  await flushTicks(30);
  assert.strictEqual(api.getEventsMode(), "sse");

  win.__v085SyncCalls = 0;
  for (let i = 1; i <= 5; i += 1) {
    es0.emit("workbench_sync", { kind: "workbench_sync", id: "sync-" + i });
  }
  await flushTicks(20);
  assert.strictEqual(win.__v085SyncCalls, 0, "burst workbench_sync does not run syncWorkbench immediately");
  await advance(250);
  assert.strictEqual(win.__v085SyncCalls, 1, "burst workbench_sync coalesces into one sync after 250ms");

  const draftEl = doc.getElementById("draft-message");
  draftEl.value = "未发送草稿";
  win.__v085SyncCalls = 0;
  const beforeHealthy = FakeEventSource.instances.length;
  doc.hidden = false;
  fireDoc("visibilitychange");
  await advance(300);
  assert.strictEqual(FakeEventSource.instances.length, beforeHealthy, "healthy recent SSE stream not rebuilt on visibilitychange");
  assert.strictEqual(win.__v085SyncCalls, 0, "healthy recent SSE stream not force-synced on visibilitychange");

  advanceClock(36000);
  fireDoc("visibilitychange");
  await advance(300);
  assert.strictEqual(FakeEventSource.instances.length, beforeHealthy + 1, "idle >35s stream rebuilt on visibilitychange");
  assert.strictEqual(win.__v085SyncCalls, 1, "foreground resume triggers one debounced syncWorkbench");
  assert.strictEqual(draftEl.value, "未发送草稿", "draft input value preserved across resume catch-up");
  const es1 = FakeEventSource.instances[FakeEventSource.instances.length - 1];
  es1.emit("open");
  await flushTicks(20);

  win.__v085SyncCalls = 0;
  api.setEventsMode("polling");
  const beforeOnline = FakeEventSource.instances.length;
  fireWin("online");
  await advance(300);
  assert.strictEqual(FakeEventSource.instances.length, beforeOnline + 1, "online event reconnects stream when not in healthy SSE");
  assert.strictEqual(win.__v085SyncCalls, 1, "online event triggers debounced syncWorkbench");

  win.__v085SyncCalls = 0;
  const beforeRemote = FakeEventSource.instances.length;
  api.setRemoteUnauth();
  fireDoc("visibilitychange");
  fireWin("online");
  api.connectEventStream();
  api.startPollingFallback();
  await advance(500);
  assert.strictEqual(FakeEventSource.instances.length, beforeRemote, "unauthenticated remote session never opens EventSource on resume/online");
  assert.strictEqual(win.__v085SyncCalls, 0, "unauthenticated remote session never runs catch-up sync");
  console.log("VISIBILITY_ONLINE_DEBOUNCE_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "VISIBILITY_ONLINE_DEBOUNCE_OK",
        )


    def test_cold_start_auth_gate_and_stop_timers_clear_debounce(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  let resolveAuth;
  const authPending = new Promise((resolve) => { resolveAuth = resolve; });
  const fetchImpl = async (url) => {
    const target = String(url || "");
    if (target.includes("/api/auth/status")) return authPending;
    if (target.startsWith("/api/events?since=")) {
      const since = Number(new URLSearchParams(target.slice(target.indexOf("?") + 1)).get("since") || "0");
      return makeResp({ ok: true, serverEpoch: "ep-a", events: [], cursor: since, latestSeq: since, hasMore: false, discussionStates: [], fellBehind: false });
    }
    if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
    return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
  };
  const { win, doc, api, timers, advance, runIntervals, fireDoc, fireWin } = await bootWorkbench({ fetchImpl });
  assert.strictEqual(api.getBootAuthVerified(), false, "cold start is not auth-verified before /api/auth/status");
  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  win.__v085SyncCalls = 0;
  fireDoc("visibilitychange");
  fireWin("online");
  runIntervals();
  await advance(500);
  assert.strictEqual(FakeEventSource.instances.length, 0, "no EventSource opened before auth verified");
  assert.strictEqual(win.__v085SyncCalls, 0, "no foreground catch-up sync before auth verified");

  resolveAuth(makeResp({ remote: false, authenticated: true }));
  await flushTicks(40);
  assert.strictEqual(api.getBootAuthVerified(), true, "boot auth marked verified after auth status resolves");
  assert.strictEqual(FakeEventSource.instances.length, 1, "EventSource opens after auth verified");
  const es0 = FakeEventSource.instances[0];
  es0.emit("open");
  await flushTicks(20);
  assert.strictEqual(api.getEventsMode(), "sse");

  win.__v085SyncCalls = 0;
  es0.emit("workbench_sync", { kind: "workbench_sync", id: "sync-stop-timer" });
  assert.ok([...timers.timeouts.values()].some((t) => t.delay === 250), "debounced workbench sync scheduled");
  api.stopEventTimers();
  await advance(300);
  assert.strictEqual(win.__v085SyncCalls, 0, "stopEventTimers clears pending workbenchSyncDebounceTimer");

  const countBeforeDisabled = FakeEventSource.instances.length;
  api.setEventsMode("disabled");
  win.__v085SyncCalls = 0;
  fireDoc("visibilitychange");
  fireWin("online");
  runIntervals();
  await advance(500);
  assert.strictEqual(FakeEventSource.instances.length, countBeforeDisabled, "eventsMode disabled never reconnects EventSource");
  assert.strictEqual(win.__v085SyncCalls, 0, "eventsMode disabled never schedules catch-up sync");
  console.log("AUTH_GATE_AND_STOP_TIMERS_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "AUTH_GATE_AND_STOP_TIMERS_OK",
        )

    def test_start_polling_fallback_reconnect_delay_grows_with_backoff(self) -> None:
        _run_node(
            self,
            r"""
(async () => {
  let failPolls = false;
  const fetchImpl = async (url) => {
    const target = String(url || "");
    if (target.startsWith("/api/events?since=")) {
      if (failPolls) return makeResp({ ok: false, error: "bad gateway" }, 503);
      const since = Number(new URLSearchParams(target.slice(target.indexOf("?") + 1)).get("since") || "0");
      return makeResp({ ok: true, serverEpoch: "ep-a", events: [], cursor: since, latestSeq: since, hasMore: false, discussionStates: [], fellBehind: false });
    }
    if (target.includes("/api/projects")) return makeResp({ ok: true, projects: [], taskStates: {} });
    return makeResp({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] });
  };
  const { win, api, timers } = await bootWorkbench({ fetchImpl });
  const FakeEventSource = makeFakeEventSource();
  win.EventSource = FakeEventSource;
  api.connectEventStream();
  const es0 = FakeEventSource.instances[0];
  es0.emit("open");
  await flushTicks(20);
  assert.strictEqual(api.getEventsMode(), "sse");

  failPolls = true;
  es0.onerror();
  await flushTicks(20);
  assert.ok([...timers.timeouts.values()].some((t) => t.delay === 15000), "initial polling reconnect probe is 15000ms");

  for (const expected of [3000, 6000, 12000]) {
    const pending = [...timers.timeouts.values()].find((t) => t.delay === expected);
    assert.ok(pending, `expected backoff timer ${expected}ms`);
    timers.timeouts.delete(pending.id);
    pending.fn();
    await flushTicks(20);
  }
  api.startPollingFallback();
  assert.ok([...timers.timeouts.values()].some((t) => t.delay === 45000), "reconnect probe scales to 45000ms after backoff ladder climbs");
  assert.ok(![...timers.timeouts.values()].some((t) => t.delay === 15000), "stale 15000ms reconnect probe cleared by stopEventTimers");
  console.log("RECONNECT_BACKOFF_SCALE_OK");
})().then(() => console.log("DONE"), (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
""",
            "RECONNECT_BACKOFF_SCALE_OK",
        )


if __name__ == "__main__":
    unittest.main()
