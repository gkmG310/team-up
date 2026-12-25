"""Unit tests for v0.8.4 LAN scan-to-connect frontend UI and boot priority."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import unittest

REPO = Path(__file__).resolve().parents[1]
VENDOR = REPO / "window" / "kimi_vendor"
QR_JS_PATH = VENDOR / "qr-svg.js"
INDEX_HTML_PATH = VENDOR / "index.html"
WORKBENCH_JS_PATH = VENDOR / "workbench.js"
MOBILE_CSS_PATH = VENDOR / "mobile.css"
REMOTE_PAIR_HTML_PATH = VENDOR / "remote-pair.html"
RELOADER_PATH = REPO / "src" / "teamupd" / "reloader.py"

FINDER_PATTERN = (
    "1111111",
    "1000001",
    "1011101",
    "1011101",
    "1011101",
    "1000001",
    "1111111",
)

LAN_TEST_URL = "http://192.168.1.23:8766/"


def _extract_js_function(source: str, signature: str) -> str:
    start = source.index(signature)
    brace = source.index("{", start)
    depth = 0
    i = brace
    length = len(source)
    in_str: str | None = None
    escaped = False
    in_line_comment = False
    in_block_comment = False
    while i < length:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < length else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
            i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[start : i + 1]
        i += 1
    raise AssertionError(f"Unclosed function starting at {signature!r}")


def _format_bch_word(data: int) -> int:
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | (rem & 0x3FF)) ^ 0x5412


def _read_format_word(matrix: list[list[int]], size: int, second_copy: bool) -> int:
    value = 0
    if not second_copy:
        for i in range(6):
            bit = matrix[i][8]
            value |= bit << i
        value |= matrix[7][8] << 6
        value |= matrix[8][8] << 7
        value |= matrix[8][7] << 8
        for i in range(9, 15):
            value |= matrix[8][14 - i] << i
    else:
        for i in range(8):
            value |= matrix[8][size - 1 - i] << i
        for i in range(8, 15):
            value |= matrix[size - 15 + i][8] << i
    return value


class TestV084LanUi(unittest.TestCase):
    def test_lan_files_exist_and_use_lf_line_endings(self) -> None:
        for path in (
            QR_JS_PATH,
            INDEX_HTML_PATH,
            WORKBENCH_JS_PATH,
            MOBILE_CSS_PATH,
            REMOTE_PAIR_HTML_PATH,
            RELOADER_PATH,
            Path(__file__).resolve(),
        ):
            self.assertTrue(path.is_file(), f"missing file: {path}")
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"{path} must use pure LF line endings")

    def test_qr_svg_encodes_url_matrix_and_svg(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not available")
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const api = require(process.env.QR_JS);
const url = process.env.QR_URL;

const qr = api.encode(url);
if (!qr || typeof qr !== "object") throw new Error("encode() did not return an object");
const svgString = api.renderSvgString(url);
if (typeof svgString !== "string" || !svgString.includes("<svg")) throw new Error("renderSvgString invalid");

let innerHtmlWrites = 0;
function makeNode(tag) {
  const node = {
    tagName: tag,
    namespace: "",
    attrs: {},
    children: [],
    setAttribute(key, value) { this.attrs[key] = String(value); },
    getAttribute(key) {
      return Object.prototype.hasOwnProperty.call(this.attrs, key) ? this.attrs[key] : null;
    },
    appendChild(child) { this.children.push(child); return child; },
  };
  Object.defineProperty(node, "innerHTML", {
    get() { return ""; },
    set() { innerHtmlWrites += 1; },
  });
  return node;
}
const fakeDocument = {
  createElementNS(namespace, tag) {
    const node = makeNode(tag);
    node.namespace = namespace;
    return node;
  },
};
const dom = api.renderSvg(url, { document: fakeDocument });
if (!dom || dom.tagName !== "svg") throw new Error("renderSvg root is not svg");
if (dom.namespace !== "http://www.w3.org/2000/svg") throw new Error("bad svg namespace");
if (innerHtmlWrites !== 0) throw new Error("renderSvg used innerHTML");
if (dom.children.length !== 2) throw new Error("unexpected svg child count");
const background = dom.children[0];
const group = dom.children[1];
if (background.tagName !== "rect" || group.tagName !== "g") throw new Error("unexpected svg structure");

const sandbox = { window: {} };
vm.runInNewContext(fs.readFileSync(process.env.QR_JS, "utf8"), sandbox);
const browserApi = sandbox.window && sandbox.window.TeamUpQrSvg;
if (!browserApi || typeof browserApi.encode !== "function" || typeof browserApi.renderSvg !== "function") {
  throw new Error("window.TeamUpQrSvg missing");
}
const browserQr = browserApi.encode(url);
if (browserQr.size !== qr.size) throw new Error("browser encode mismatch");

const longQr = api.encode("A".repeat(70));
if (!(longQr.version >= 4 && longQr.version <= 6)) throw new Error("multi-block version selection wrong: " + longQr.version);

process.stdout.write(JSON.stringify({
  version: qr.version,
  size: qr.size,
  mask: qr.mask,
  errorCorrectionLevel: qr.errorCorrectionLevel,
  matrix: qr.matrix,
  svg: svgString,
  dom: {
    viewBox: dom.attrs.viewBox,
    width: dom.attrs.width,
    height: dom.attrs.height,
    role: dom.attrs.role,
    backgroundFill: background.attrs.fill,
    backgroundWidth: background.attrs.width,
    backgroundHeight: background.attrs.height,
    groupFill: group.attrs.fill,
    darkRectCount: group.children.length,
    firstCellX: group.children.length ? group.children[0].attrs.x : null,
    firstCellY: group.children.length ? group.children[0].attrs.y : null,
  },
}));
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            env={**os.environ, "QR_JS": str(QR_JS_PATH), "QR_URL": LAN_TEST_URL},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        payload = json.loads(proc.stdout)
        version = int(payload["version"])
        size = int(payload["size"])
        matrix = payload["matrix"]
        mask = int(payload["mask"])

        self.assertGreaterEqual(version, 2)
        self.assertLessEqual(version, 6)
        self.assertEqual(payload["errorCorrectionLevel"], "M")
        self.assertEqual(size, version * 4 + 17)
        self.assertEqual(len(matrix), size)
        for row in matrix:
            self.assertEqual(len(row), size)
            for cell in row:
                self.assertIn(cell, (0, 1))

        # 3 finder patterns at exact 7x7 corners.
        def cell(x: int, y: int) -> int:
            return int(matrix[y][x])

        corners = ((0, 0), (size - 7, 0), (0, size - 7))
        for ox, oy in corners:
            for dy, pattern_row in enumerate(FINDER_PATTERN):
                for dx, expected in enumerate(pattern_row):
                    self.assertEqual(
                        cell(ox + dx, oy + dy),
                        int(expected),
                        f"finder mismatch at ({ox + dx},{oy + dy})",
                    )

        # Separator rings around the three finder patterns are light.
        for x in range(8):
            self.assertEqual(cell(x, 7), 0)
            self.assertEqual(cell(x, size - 8), 0)
        for y in range(8):
            self.assertEqual(cell(7, y), 0)
            self.assertEqual(cell(size - 8, y), 0)
        for x in range(size - 8, size):
            self.assertEqual(cell(x, 7), 0)
            self.assertEqual(cell(7, 7), 0)
        for y in range(size - 8, size):
            self.assertEqual(cell(7, y), 0)

        # Timing patterns alternate across row 6 and column 6.
        for x in range(8, size - 8):
            self.assertEqual(cell(x, 6), 1 if x % 2 == 0 else 0, f"timing row mismatch at x={x}")
        for y in range(8, size - 8):
            self.assertEqual(cell(6, y), 1 if y % 2 == 0 else 0, f"timing column mismatch at y={y}")

        # Alignment pattern centered at (size-7, size-7) for version >= 2.
        cx = cy = size - 7
        self.assertEqual(cell(cx, cy), 1)
        self.assertEqual(cell(cx - 1, cy), 0)
        self.assertEqual(cell(cx + 1, cy), 0)
        self.assertEqual(cell(cx, cy - 1), 0)
        self.assertEqual(cell(cx, cy + 1), 0)
        self.assertEqual(cell(cx - 2, cy - 2), 1)
        self.assertEqual(cell(cx + 2, cy + 2), 1)

        # Format information BCH for EC level M (format bits 0) and chosen mask.
        expected_format = _format_bch_word((0 << 3) | mask)
        self.assertEqual(_read_format_word(matrix, size, False), expected_format)
        self.assertEqual(_read_format_word(matrix, size, True), expected_format)

        # SVG string: white background, black blocks, 4-module quiet zone, exact matrix.
        total = size + 8
        svg = payload["svg"]
        self.assertIn(f'viewBox="0 0 {total} {total}"', svg)
        self.assertIn(f'<rect width="{total}" height="{total}" fill="#ffffff"/>', svg)
        self.assertIn('<g fill="#000000">', svg)
        self.assertIn("shape-rendering=\"crispEdges\"", svg)
        rect_pattern = r'<rect x="(\d+)" y="(\d+)" width="1" height="1"/>'
        dark_coords = [(int(x), int(y)) for x, y in re.findall(rect_pattern, svg)]
        dark_count = sum(sum(row) for row in matrix)
        self.assertEqual(len(dark_coords), dark_count)
        for x, y in dark_coords:
            self.assertGreaterEqual(x, 4)
            self.assertGreaterEqual(y, 4)
            self.assertLessEqual(x, size + 3)
            self.assertLessEqual(y, size + 3)
            self.assertEqual(cell(x - 4, y - 4), 1)
        self.assertEqual(set(dark_coords), {
            (x + 4, y + 4)
            for y in range(size)
            for x in range(size)
            if matrix[y][x] == 1
        })

        # DOM SVG attributes and counts.
        dom_info = payload["dom"]
        self.assertEqual(dom_info["viewBox"], f"0 0 {total} {total}")
        self.assertEqual(dom_info["backgroundFill"], "#ffffff")
        self.assertEqual(dom_info["backgroundWidth"], str(total))
        self.assertEqual(dom_info["backgroundHeight"], str(total))
        self.assertEqual(dom_info["groupFill"], "#000000")
        self.assertEqual(dom_info["darkRectCount"], dark_count)
        self.assertEqual(dom_info["role"], "img")

    def test_load_projects_retries_with_backoff_then_succeeds(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not available")
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")
        func_src = _extract_js_function(js, "async function loadProjects()")
        self.assertIn("timeoutMs: 20000", func_src)
        self.assertIn("showToast(\"拉取项目与会话超时，请稍后刷新重试\", \"error\")", func_src)
        self.assertIn("remoteSessionActive && !remoteSessionAuthenticated", func_src)
        self.assertIn("[1000, 2000, 4000]", func_src)
        api_idx = js.index("async function apiJson(url, options = {})")
        api_block = js[api_idx : api_idx + 900]
        self.assertIn('credentials: "same-origin"', api_block)

        harness = r"""
const src = process.env.LOAD_PROJECTS_SRC;

function makeHarness(handler) {
  const calls = { api: [], toasts: [], timeouts: [] };
  async function apiJson(url, options) {
    calls.api.push({ url, options: options || null });
    return handler(calls.api.length, url, options);
  }
  function showToast(text, tone) {
    calls.toasts.push({ text, tone });
  }
  const window = {
    setTimeout(cb, ms) { calls.timeouts.push(ms); cb(); return 1; },
    clearTimeout() {},
  };
  const factory = new Function(
    "window", "apiJson", "showToast",
    `
      let remoteSessionActive = false;
      let remoteSessionAuthenticated = true;
      let taskManageSeq = 0;
      let projectManageSeq = 0;
      const activeProjectArchiveActions = new Set();
      let activeTaskId = "";
      let activeProjectId = "proj-default";
      let activeView = "task";
      const projects = [];
      const deletedDraftDiscussionIds = new Set();
      const serverTaskStates = new Map();
      const archivedLiveTasks = new Set();
      function findTaskByRef() { return null; }
      function applyLiveTerminal() {}
      function cliDraftStatus() { return "draft"; }
      function isProtectedActiveLiveTask() { return false; }
      function parseActivityTs() { return 0; }
      function persistLocalTaskStates() {}
      function renderSidebarTree() {}
      function renderActiveWorkspace() {}
      function findActiveTask() { return null; }
      function isPrimaryLiveSnapshotTask() { return false; }
      function readHistoricalTaskStatus() {}
      ${src}
      return {
        loadProjects,
        setSession(active, authed) { remoteSessionActive = active; remoteSessionAuthenticated = authed; },
        getProjects() { return projects; },
      };
    `
  );
  const ctrl = factory(window, apiJson, showToast);
  return { ctrl, calls };
}

const success = {
  ok: true,
  status: 200,
  networkError: false,
  unavailable: false,
  data: { projects: [{ project_id: "proj-lan", name: "LAN" }], taskStates: {} },
};
const networkFail = {
  ok: false,
  status: 0,
  networkError: true,
  unavailable: true,
  data: null,
};

async function main() {
  // 1) Two network failures, third request succeeds: backoff 1000 -> 2000.
  let h = makeHarness((n) => (n <= 2 ? networkFail : success));
  const ok1 = await h.ctrl.loadProjects();
  if (ok1 !== true) throw new Error("expected retry success");
  if (h.calls.api.length !== 3) throw new Error("expected 3 api calls, got " + h.calls.api.length);
  for (const call of h.calls.api) {
    if (call.url !== "/api/projects?include_archived=1") throw new Error("unexpected url " + call.url);
    if (!call.options || call.options.timeoutMs !== 20000) throw new Error("missing timeoutMs 20000");
  }
  if (JSON.stringify(h.calls.timeouts) !== JSON.stringify([1000, 2000])) {
    throw new Error("bad retry delays: " + JSON.stringify(h.calls.timeouts));
  }
  if (h.calls.toasts.length !== 0) throw new Error("unexpected toast on success");
  const loaded = h.ctrl.getProjects();
  if (loaded.length !== 1 || loaded[0].id !== "proj-lan") throw new Error("project was not loaded");

  // 2) First attempt succeeds: no retry delay.
  h = makeHarness(() => success);
  if ((await h.ctrl.loadProjects()) !== true) throw new Error("expected first-attempt success");
  if (h.calls.api.length !== 1 || h.calls.timeouts.length !== 0) throw new Error("unexpected retry on success");

  // 3) All 4 attempts fail: delays 1000 -> 2000 -> 4000 and error toast.
  h = makeHarness(() => networkFail);
  const ok3 = await h.ctrl.loadProjects();
  if (ok3 !== false) throw new Error("expected failure result");
  if (h.calls.api.length !== 4) throw new Error("expected initial + 3 retries, got " + h.calls.api.length);
  if (JSON.stringify(h.calls.timeouts) !== JSON.stringify([1000, 2000, 4000])) {
    throw new Error("bad full backoff delays: " + JSON.stringify(h.calls.timeouts));
  }
  if (h.calls.toasts.length !== 1
      || h.calls.toasts[0].text !== "拉取项目与会话超时，请稍后刷新重试"
      || h.calls.toasts[0].tone !== "error") {
    throw new Error("missing timeout error toast: " + JSON.stringify(h.calls.toasts));
  }

  // 4) Remote session unauthenticated: do not burn retries.
  h = makeHarness(() => networkFail);
  h.ctrl.setSession(true, false);
  if ((await h.ctrl.loadProjects()) !== false) throw new Error("expected false when unauthenticated");
  if (h.calls.api.length !== 1 || h.calls.timeouts.length !== 0 || h.calls.toasts.length !== 0) {
    throw new Error("unauthenticated session retried: " + JSON.stringify(h.calls));
  }

  console.log("LOAD_PROJECTS_RETRY_PASSED");
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            env={**os.environ, "LOAD_PROJECTS_SRC": func_src},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("LOAD_PROJECTS_RETRY_PASSED", proc.stdout)

    def test_start_protected_boot_defers_secondary_requests_and_sw_after_projects(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not available")
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")
        helper_start = js.index("function initMobilePwaAndRemoteAuth()")
        helper_end = js.index("\n  initMobilePwaAndRemoteAuth();", helper_start)
        helper = js[helper_start:helper_end]
        start_idx = helper.index("const startProtectedBootSync = () => {")
        pair_idx = helper.index('window.fetch("/api/auth/pair"')
        boot_block = helper[start_idx:pair_idx]
        self.assertIn("void loadProjects().finally(() => {", boot_block)
        self.assertLess(boot_block.index("loadProjects().finally"), boot_block.index("connectEventStream();"))
        self.assertLess(boot_block.index("loadProjects().finally"), boot_block.index("registerServiceWorkerSafely();"))
        self.assertLess(boot_block.index("loadProjects().finally"), boot_block.index("void loadOpsStatus();"))
        pair_block = helper[pair_idx:]
        self.assertIn("void loadProjects().finally(() => {", pair_block)
        self.assertLess(pair_block.index("loadProjects().finally"), pair_block.index("registerServiceWorkerSafely();"))
        self.assertLess(pair_block.index("loadProjects().finally"), pair_block.index("connectEventStream();"))
        for fn_name in ("loadModelsCatalog", "loadHostModes", "loadPendingDrafts", "refreshStageCacheMeter"):
            self.assertIn(f'typeof {fn_name} === "function"', pair_block)
            self.assertIn(f"void {fn_name}();", pair_block)

        harness = r"""
const helperSrc = process.env.HELPER_SRC;

function makeEl(id) {
  const listeners = new Map();
  const classes = new Set();
  return {
    id,
    hidden: true,
    disabled: false,
    value: "",
    textContent: "",
    attrs: {},
    children: [],
    classList: {
      toggle(cls, force) {
        const next = force === undefined ? !classes.has(cls) : Boolean(force);
        if (next) classes.add(cls); else classes.delete(cls);
        return next;
      },
      contains(cls) { return classes.has(cls); },
    },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    querySelectorAll() { return []; },
    focus() {},
  };
}

function makeResp(status, bodyObj) {
  return {
    ok: status >= 200 && status < 300,
    status,
    clone() { return makeResp(status, bodyObj); },
    async json() { return bodyObj; },
  };
}

async function flush() {
  for (let i = 0; i < 5; i++) await new Promise((resolve) => setTimeout(resolve, 5));
}

async function main() {
  const byId = new Map([
    ["teamup-workbench", makeEl("teamup-workbench")],
    ["mobile-bottom-nav", makeEl("mobile-bottom-nav")],
  ]);
  const calls = {
    loadProjects: 0,
    connectEventStream: 0,
    refreshQuotasApi: 0,
    loadHostsCatalog: 0,
    loadOpsStatus: 0,
    loadModelsCatalog: 0,
    loadHostModes: 0,
    loadPendingDrafts: 0,
    refreshStageCacheMeter: 0,
    swRegister: 0,
    timers: [],
  };
  const events = [];
  let resolveLoadProjects = null;
  function loadProjects() {
    calls.loadProjects += 1;
    events.push("loadProjects:start");
    return new Promise((resolve) => {
      resolveLoadProjects = (value) => {
        events.push("loadProjects:resolve");
        resolve(value);
      };
    });
  }
  function connectEventStream() { calls.connectEventStream += 1; events.push("connectEventStream"); }
  function refreshQuotasApi() { calls.refreshQuotasApi += 1; events.push("refreshQuotasApi"); return Promise.resolve(); }
  function loadHostsCatalog() { calls.loadHostsCatalog += 1; events.push("loadHostsCatalog"); return Promise.resolve(); }
  function loadOpsStatus() { calls.loadOpsStatus += 1; events.push("loadOpsStatus"); return Promise.resolve(); }
  function loadModelsCatalog() { calls.loadModelsCatalog += 1; events.push("loadModelsCatalog"); return Promise.resolve(); }
  function loadHostModes() { calls.loadHostModes += 1; events.push("loadHostModes"); return Promise.resolve(); }
  function loadPendingDrafts() { calls.loadPendingDrafts += 1; events.push("loadPendingDrafts"); return Promise.resolve(); }
  function refreshStageCacheMeter() { calls.refreshStageCacheMeter += 1; events.push("refreshStageCacheMeter"); return Promise.resolve(); }
  function stopEventTimers() {}
  function poll() { events.push("poll"); }
  function setDrawer() {}
  function setActiveView() {}
  function swRegister(url) {
    calls.swRegister += 1;
    events.push("swRegister:" + url);
    return Promise.resolve();
  }
  const window = {
    location: { hostname: "127.0.0.1", protocol: "http:", search: "" },
    setTimeout(cb, delay) { calls.timers.push(delay); return 1; },
    clearTimeout() {},
    clearInterval() {},
    setInterval() { return 99; },
    async fetch(url) {
      if (url === "/api/auth/status") {
        return makeResp(200, { remote: false, authenticated: true });
      }
      return makeResp(200, { ok: true });
    },
  };
  const document = {
    head: { append() {} },
    getElementById(id) { return byId.get(id) || null; },
    querySelectorAll() { return []; },
    addEventListener() {},
  };
  const navigator = { serviceWorker: { register: swRegister } };
  const projects = [];
  const activeProjectId = "proj-default";
  function findTaskByRef() { return null; }
  function selectTask() {}

  const fn = new Function(
    "window", "document", "navigator", "setDrawer", "setActiveView",
    "loadProjects", "connectEventStream", "refreshQuotasApi", "loadHostsCatalog",
    "loadOpsStatus", "loadModelsCatalog", "loadHostModes", "loadPendingDrafts",
    "refreshStageCacheMeter", "stopEventTimers", "poll",
    "projects", "activeProjectId", "findTaskByRef", "selectTask",
    `
      let snapshotPollTimer = null;
      let remoteAuthEpoch = 0;
      let quotaAutoRefreshTimer = 99;
      let remoteSessionActive = false;
      let remoteSessionAuthenticated = true;
      let eventSource = null;
      let activeView = "task";
      ${helperSrc}
      initMobilePwaAndRemoteAuth();
    `
  );
  fn(
    window, document, navigator, setDrawer, setActiveView,
    loadProjects, connectEventStream, refreshQuotasApi, loadHostsCatalog,
    loadOpsStatus, loadModelsCatalog, loadHostModes, loadPendingDrafts,
    refreshStageCacheMeter, stopEventTimers, poll,
    projects, activeProjectId, findTaskByRef, selectTask
  );
  await flush();

  if (calls.loadProjects !== 1) throw new Error("startProtectedBootSync did not call loadProjects: " + JSON.stringify(calls));
  const secondary = [
    "connectEventStream", "refreshQuotasApi", "loadHostsCatalog", "loadOpsStatus",
    "loadModelsCatalog", "loadHostModes", "loadPendingDrafts", "refreshStageCacheMeter",
  ];
  for (const name of secondary) {
    if (calls[name] !== 0) throw new Error("secondary call ran before loadProjects finished: " + name + " " + JSON.stringify(calls));
  }
  if (calls.swRegister !== 0) throw new Error("service worker registered before loadProjects finished");
  if (typeof resolveLoadProjects !== "function") throw new Error("loadProjects promise was not pending");

  resolveLoadProjects(true);
  await flush();

  for (const name of secondary) {
    if (calls[name] !== 1) throw new Error("secondary call did not run once after loadProjects: " + name + " " + JSON.stringify(calls));
  }
  if (calls.swRegister !== 1) throw new Error("service worker not registered after loadProjects");
  if (!events.includes("swRegister:/sw.js")) throw new Error("unexpected sw url: " + JSON.stringify(events));
  const resolveIdx = events.indexOf("loadProjects:resolve");
  if (resolveIdx !== 1) throw new Error("unexpected event order: " + JSON.stringify(events));
  for (const name of secondary.concat(["swRegister:/sw.js"])) {
    if (events.indexOf(name) < resolveIdx) throw new Error("event ran before loadProjects resolved: " + name);
  }
  if (calls.timers.filter((delay) => delay === 8000).length !== 1) {
    throw new Error("snapshot poll timer not scheduled exactly once after boot: " + JSON.stringify(calls.timers));
  }

  console.log("BOOT_DEFER_PASSED");
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            env={**os.environ, "HELPER_SRC": helper},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("BOOT_DEFER_PASSED", proc.stdout)

    def test_index_and_reloader_include_lan_assets_and_controls(self) -> None:
        html = INDEX_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn('<script defer src="/qr-svg.js"></script>', html)
        for element_id in (
            "ops-lan-access-box",
            "ops-lan-toggle-btn",
            "ops-lan-reload-btn",
            "ops-lan-address-select",
            "ops-lan-qr-box",
            "ops-lan-url-text",
            "ops-lan-copy-btn",
            "ops-lan-pin",
            "ops-lan-gen-pin-btn",
            "ops-lan-session-count",
            "ops-lan-revoke-btn",
            "ops-lan-status-msg",
        ):
            self.assertIn(f'id="{element_id}"', html)
        box_idx = html.index('id="ops-lan-access-box"')
        drawer_idx = html.index('id="workbench-ops-drawer"')
        drawer_close_idx = html.index('id="ops-drawer-close"')
        self.assertLess(drawer_idx, box_idx)
        self.assertGreater(box_idx, drawer_close_idx)
        reload_tag = html[html.index('id="ops-lan-reload-btn"') - 120 : html.index('id="ops-lan-reload-btn"') + 120]
        self.assertIn("hidden", reload_tag)
        self.assertIn("重载生效", reload_tag)
        self.assertIn("生成新 PIN", html)
        self.assertIn("踢掉全部手机", html)
        for old_id in ("remote-auth-overlay", "remote-auth-pin", "mobile-bottom-nav", "remote-auth-logout-btn"):
            self.assertIn(f'id="{old_id}"', html)
        self.assertIn('maxlength="64"', html)

        reloader = RELOADER_PATH.read_text(encoding="utf-8")
        self.assertIn('Path("window/kimi_vendor/qr-svg.js")', reloader)
        self.assertTrue(QR_JS_PATH.is_file())
        qr_js = QR_JS_PATH.read_text(encoding="utf-8")
        self.assertNotIn("innerHTML", qr_js)
        self.assertIn("http://www.w3.org/2000/svg", qr_js)
        for forbidden in ("fetch(", "XMLHttpRequest", "https://"):
            self.assertNotIn(forbidden, qr_js)

    def test_remote_pair_copy_css_and_workbench_lan_controls(self) -> None:
        pair_html_bytes = REMOTE_PAIR_HTML_PATH.read_bytes()
        self.assertLess(len(pair_html_bytes), 2048)
        pair_html = pair_html_bytes.decode("utf-8")
        self.assertIn("请输入电脑端 Team Up 显示的配对 PIN 完成连接。", pair_html)
        for forbidden in ("workbench.js", "app.js", "snapshot.js"):
            self.assertNotIn(forbidden, pair_html)
        self.assertNotIn("<style", pair_html.lower())
        self.assertNotRegex(pair_html, r"\sstyle\s*=")
        for body in re.findall(r"<script\b[^>]*>(.*?)</script>", pair_html, re.S | re.I):
            self.assertEqual(body.strip(), "")

        css = MOBILE_CSS_PATH.read_text(encoding="utf-8")
        for selector in ("#ops-lan-access-box", "#ops-lan-qr-box", "#ops-lan-pin", "#ops-lan-status-msg"):
            self.assertIn(selector, css)
        self.assertIn("#ops-lan-access-box[hidden]", css)
        self.assertIn("var(--accent-soft", css)
        self.assertIn("var(--surface", css)
        self.assertIn("var(--ink", css)

        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")
        for token in (
            "/api/ops/lan-access",
            "/api/ops/remote-access",
            'action: "configure"',
            "lanEnabled",
            "needsReload",
            'action: "generate_pin"',
            'action: "revoke_all"',
            "/api/ops/drain",
            'reason: "lan_bind_change"',
            "window.TeamUpQrSvg",
            "renderSvg(",
            "remoteSessionActive",
        ):
            self.assertIn(token, js)
        helper = js[js.index("function initMobilePwaAndRemoteAuth()") :]
        helper = helper[: helper.index("\n  initMobilePwaAndRemoteAuth();")]
        self.assertIn("registerServiceWorkerSafely", helper)
        self.assertIn('register("/sw.js")', helper)
        self.assertIn("syncLanAccessVisibility", helper)
        for legacy in ("remote_auth_required", "pin_locked_out", "retryAfter"):
            self.assertIn(legacy, helper)


if __name__ == "__main__":
    unittest.main()
