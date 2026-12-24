"""Pure-Python unit tests for v0.8.4 Mobile Responsive PWA Workbench."""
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
MANIFEST_PATH = VENDOR / "manifest.json"
SW_PATH = VENDOR / "sw.js"
MOBILE_CSS_PATH = VENDOR / "mobile.css"
INDEX_HTML_PATH = VENDOR / "index.html"
WORKBENCH_JS_PATH = VENDOR / "workbench.js"
DOCS_PATH = REPO / "docs" / "REMOTE-MOBILE-FEISHU.md"
SKILL_PATH = REPO / "SKILL.md"
ROADMAP_PATH = REPO / "docs" / "ROADMAP.md"


def _check_balanced_js_delimiters(source: str) -> None:
    """Verify {}, (), [] balance outside strings and comments."""
    pairs = {"{": "}", "(": ")", "[": "]"}
    closers = set(pairs.values())
    stack: list[str] = []
    i = 0
    n = len(source)
    in_str: str | None = None
    in_line_comment = False
    in_block_comment = False
    escaped = False
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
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
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in closers:
            if not stack or stack.pop() != ch:
                raise AssertionError(f"Unbalanced delimiter {ch!r} at index {i}")
        i += 1
    if stack:
        raise AssertionError(f"Unclosed delimiters: {stack}")


class TestV084MobilePwa(unittest.TestCase):
    def test_manifest_json_valid_and_required_fields(self) -> None:
        raw = MANIFEST_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertEqual(data.get("name"), "Team Up")
        self.assertEqual(data.get("short_name"), "Team Up")
        self.assertEqual(data.get("start_url"), "/")
        self.assertEqual(data.get("display"), "standalone")
        self.assertTrue(str(data.get("theme_color") or "").startswith("#"))
        self.assertTrue(str(data.get("background_color") or "").startswith("#"))

    def test_service_worker_excludes_api_and_events_and_is_balanced(self) -> None:
        sw = SW_PATH.read_text(encoding="utf-8")
        _check_balanced_js_delimiters(sw)
        self.assertIn('pathname.startsWith("/api/")', sw)
        self.assertIn('pathname === "/events"', sw)
        self.assertIn("caches.delete", sw)
        self.assertIn("CACHE_NAME", sw)
        # Ensure /api/ or /events are NOT placed inside STATIC_SHELL_PATHS
        shell_match = re.search(r"STATIC_SHELL_PATHS\s*=\s*new\s+Set\(\[(.*?)\]\)", sw, re.S)
        self.assertIsNotNone(shell_match)
        shell_body = shell_match.group(1) if shell_match else ""
        self.assertNotIn("/api/", shell_body)
        self.assertNotIn("/events", shell_body)

    def test_mobile_css_responsive_rules_and_desktop_defaults(self) -> None:
        css = MOBILE_CSS_PATH.read_text(encoding="utf-8")
        self.assertIn("@media (max-width: 768px)", css)
        self.assertIn("env(safe-area-inset-bottom", css)
        self.assertIn(".sidebar-splitter", css)
        self.assertIn(".todos-splitter", css)
        self.assertIn("display: none !important", css)
        self.assertIn("min-height: 44px", css)
        self.assertIn("min-width: 44px", css)
        # Desktop hiding rule for mobile bottom nav must appear before @media
        media_idx = css.index("@media (max-width: 768px)")
        desktop_part = css[:media_idx]
        self.assertIn(".mobile-bottom-nav", desktop_part)
        self.assertIn("display: none", desktop_part)
        self.assertIn(".remote-auth-overlay[hidden]", desktop_part)

    def test_index_html_has_pwa_meta_links_and_bottom_tabs(self) -> None:
        html = INDEX_HTML_PATH.read_text(encoding="utf-8")
        self.assertIn("viewport-fit=cover", html)
        self.assertIn('rel="manifest" href="/manifest.json"', html)
        self.assertIn('name="theme-color"', html)
        self.assertIn('href="/mobile.css"', html)
        self.assertIn('id="mobile-bottom-nav"', html)
        for label in ("会话", "看板", "审批", "状态"):
            self.assertIn(label, html)
        self.assertIn('id="remote-auth-overlay"', html)
        self.assertIn('id="remote-auth-logout-btn"', html)

    def test_workbench_js_has_safe_sw_tabs_and_remote_auth_without_secrets(self) -> None:
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")
        self.assertIn("serviceWorker", js)
        self.assertIn('register("/sw.js")', js)
        self.assertIn('"https:"', js)
        self.assertIn('"127.0.0.1"', js)
        self.assertIn('"localhost"', js)
        self.assertIn("data-mobile-tab", js)
        self.assertIn("/api/auth/status", js)
        self.assertIn("/api/auth/pair", js)
        self.assertIn("/api/auth/logout", js)
        self.assertIn("remote_auth_required", js)
        # Sanity check: no hardcoded PIN or bearer secret in added helper
        idx = js.index("function initMobilePwaAndRemoteAuth()")
        helper = js[idx:]
        self.assertNotRegex(helper, r'(?i)(api_key|secret_key|bearer\s+[a-z0-9\-_]{12,})')
        helper_fn = helper[: helper.index("\n  initMobilePwaAndRemoteAuth();")]
        _check_balanced_js_delimiters(helper_fn)

    def test_v084_review_hardening_pwa_auth_sw_css_and_docs(self) -> None:
        # 1) index.html: PIN input allows 64 chars and drops numeric-only inputmode.
        html = INDEX_HTML_PATH.read_text(encoding="utf-8")
        pin_match = re.search(r'<input[^>]*id="remote-auth-pin"[^>]*>', html)
        self.assertIsNotNone(pin_match)
        pin_tag = pin_match.group(0) if pin_match else ""
        self.assertIn('maxlength="64"', pin_tag)
        self.assertNotIn('inputmode="numeric"', pin_tag)

        # 2) workbench.js: error codes, retryAfter, IPv6 loopback, race guard, post-pair hooks, logout failure branch.
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")
        helper = js[js.index("function initMobilePwaAndRemoteAuth()") :]
        self.assertIn("pin_locked_out", helper)
        self.assertIn("retryAfter", helper)
        self.assertIn("pin_not_configured", helper)
        self.assertIn('"[::1]"', helper)
        self.assertIn('"::1"', helper)
        self.assertIn("connectEventStream()", helper)
        self.assertIn("refreshQuotasApi()", helper)
        self.assertIn("loadHostsCatalog()", helper)
        self.assertIn("alreadyVisibleWithMsg", helper)
        logout_idx = helper.index("/api/auth/logout")
        logout_block = helper[logout_idx : logout_idx + 500]
        self.assertIn("!res.ok", logout_block)
        self.assertIn("showLogoutError", logout_block)

        # 3) sw.js: normalized url.pathname cache key, resilient per-item cache.add, network-only /snapshot.js.
        sw = SW_PATH.read_text(encoding="utf-8")
        self.assertIn("const cacheKey = url.pathname", sw)
        self.assertIn("cache.put(cacheKey", sw)
        self.assertIn("caches.match(cacheKey)", sw)
        self.assertIn("cache.add(path)", sw)
        self.assertNotIn("cache.addAll(", sw)
        self.assertIn('pathname === "/snapshot.js"', sw)

        # 4) mobile.css: <=768px hides legacy .mobile-pane-toggle and pads .v4-toast & .workbench-drawer.
        css = MOBILE_CSS_PATH.read_text(encoding="utf-8")
        mobile_part = css[css.index("@media (max-width: 768px)") :]
        self.assertIn(".mobile-pane-toggle", mobile_part)
        self.assertIn(".v4-toast", mobile_part)
        self.assertIn(".workbench-drawer", mobile_part)

        # 5) docs/REMOTE-MOBILE-FEISHU.md matches index.html button text.
        doc = DOCS_PATH.read_text(encoding="utf-8")
        self.assertIn("配对登录", html)
        self.assertIn("注销远端", html)
        self.assertIn("配对登录", doc)
        self.assertIn("注销远端", doc)
        self.assertNotIn("验证并进入", doc)

    def test_v084_card2_hardening_logout_sse_reorder_toast_error_sw_redirect_docs(self) -> None:
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")

        # 1) Shared teardownRemoteSessionSync() closes active SSE, clears timers, bumps epoch; called by logout and 401.
        teardown_idx = js.index("const teardownRemoteSessionSync = () => {")
        teardown_end = js.index("if (typeof window.fetch === \"function\" && !window.__teamupRemoteAuthFetchPatched)", teardown_idx)
        teardown_block = js[teardown_idx:teardown_end]
        self.assertIn("remoteAuthEpoch += 1;", teardown_block)
        self.assertIn("if (eventSource) {", teardown_block)
        self.assertIn("eventSource.close()", teardown_block)
        self.assertIn("eventSource = null", teardown_block)
        self.assertIn("stopEventTimers()", teardown_block)
        self.assertIn("quotaAutoRefreshTimer", teardown_block)
        self.assertIn("window.clearInterval(quotaAutoRefreshTimer)", teardown_block)
        logout_idx = js.index('window.fetch("/api/auth/logout"')
        overlay_idx = js.index('showAuthOverlay("已注销当前远端会话', logout_idx)
        logout_success = js[logout_idx:overlay_idx]
        self.assertIn("teardownRemoteSessionSync();", logout_success)

        # 2) Pair success rehydrates with loadProjects().finally(connectEventStream) and fills other loaders.
        pair_idx = js.index('window.fetch("/api/auth/pair"')
        pair_logout_idx = js.index('window.fetch("/api/auth/logout"', pair_idx)
        pair_block = js[pair_idx:pair_logout_idx]
        self.assertIn("const pairEpoch = ++remoteAuthEpoch;", pair_block)
        self.assertIn("if (pairEpoch === remoteAuthEpoch && (!overlay || overlay.hidden))", pair_block)
        self.assertIn("loadProjects().finally(() => {", pair_block)
        self.assertIn("connectEventStream();", pair_block)
        self.assertNotIn("\n          connectEventStream();", pair_block)
        for fn_name in ("loadModelsCatalog", "loadHostModes", "loadPendingDrafts", "refreshStageCacheMeter"):
            self.assertIn(f'typeof {fn_name} === "function"', pair_block)
            self.assertIn(f"void {fn_name}();", pair_block)

        # 3) showToast supports distinct error tone instead of falling back to neutral.
        toast_idx = js.index("function showToast(")
        toast_block = js[toast_idx : toast_idx + 600]
        self.assertIn('tone === "error"', toast_block)
        self.assertIn("is-error", toast_block)

        # 4) sw.js cache version bump and redirect guard before cache.put.
        sw = SW_PATH.read_text(encoding="utf-8")
        self.assertRegex(sw, r'const CACHE_NAME = "teamup-static-shell-v09\d+-r\d+";')
        self.assertIn("!res.redirected", sw)
        self.assertLess(sw.index("!res.redirected"), sw.index("cache.put(cacheKey"))

        # 5) docs include card.action.trigger callback subscription matching feishu_bot.py.
        doc = DOCS_PATH.read_text(encoding="utf-8")
        self.assertIn("card.action.trigger", doc)

    def test_v084_mobile_tabs_delayed_401_pin_lockout_and_boot_gate_behavior(self) -> None:
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")
        helper = js[js.index("function initMobilePwaAndRemoteAuth()") :]
        helper = helper[: helper.index("\n  initMobilePwaAndRemoteAuth();")]

        # Pure-Python structural assertions (always run, including in Python-only containers):
        # 1) P1-4 + A-P1-3: setMobileTab uses setDrawer(..., { keepOpen: true }) / setDrawer("") and exits quota view.
        tab_block = helper[helper.index("const setMobileTab =") : helper.index("if (workbenchRoot && !workbenchRoot.getAttribute")]
        self.assertIn('setDrawer("approvals", { keepOpen: true })', tab_block)
        self.assertIn('setDrawer("ops", { keepOpen: true })', tab_block)
        self.assertIn('setDrawer("")', tab_block)
        self.assertIn('activeView === "quota"', tab_block)
        self.assertIn('setActiveView("task")', tab_block)
        self.assertNotIn("approvalsBtn.click()", tab_block)
        self.assertNotIn("opsBtn.click()", tab_block)

        # 2) P1-5 + A-P1-4: fetch patch captures reqEpoch & reqWasAuthed and calls teardownRemoteSessionSync() on 401.
        fetch_block = helper[helper.index("window.__teamupRemoteAuthFetchPatched") : helper.index("if (authForm)")]
        self.assertIn("const reqEpoch = remoteAuthEpoch;", fetch_block)
        self.assertIn("const reqWasAuthed = remoteAuthenticated;", fetch_block)
        self.assertIn("reqEpoch === remoteAuthEpoch && (!remoteAuthenticated || reqWasAuthed)", fetch_block)
        self.assertIn("teardownRemoteSessionSync();", fetch_block)
        # Polling/SSE/quota/visibility guards when unauthenticated in remote session
        self.assertIn("if (remoteSessionActive && !remoteSessionAuthenticated) return;", js[js.index("function startPollingFallback()") : js.index("function startPollingFallback()") + 260])
        self.assertIn("if (remoteSessionActive && !remoteSessionAuthenticated) return;", js[js.index("function connectEventStream()") : js.index("function connectEventStream()") + 200])
        vis_idx = js.index('document.addEventListener("visibilitychange"')
        self.assertIn("if (remoteSessionActive && !remoteSessionAuthenticated) return;", js[vis_idx : vis_idx + 220])
        quota_timer_idx = js.index("quotaAutoRefreshTimer = window.setInterval(")
        self.assertIn("if (remoteSessionActive && !remoteSessionAuthenticated) return;", js[quota_timer_idx : quota_timer_idx + 220])

        # 3) P2-2(a): PIN lockout timestamp preserves lockout error message against 401/status refreshes.
        self.assertIn("let pinLockoutUntilMs = 0;", helper)
        self.assertIn("pinLockoutUntilMs = Date.now() + lockSec * 1000;", helper)
        self.assertIn("const lockoutActive = pinLockoutUntilMs > Date.now()", helper)

        # 4) P2-2(b) + P2-1: boot gates protected polling behind checkRemoteAuthStatus and restores ?task=TASK-...
        self.assertIn("void checkRemoteAuthStatus().then((authState) => {", helper)
        self.assertIn("startProtectedBootSync();", helper)
        self.assertIn("new URLSearchParams(search)", helper)
        self.assertIn("trySelectDeepLinkTask()", helper)
        boot_tail = js[js.index("\n  initMobilePwaAndRemoteAuth();") :]
        self.assertNotIn("loadProjects()", boot_tail)
        self.assertNotIn("connectEventStream()", boot_tail)

        node_bin = shutil.which("node")
        if not node_bin:
            return

        harness = r"""
const helperSrc = process.env.HELPER_SRC;
function makeEl(id, attrs = {}) {
  const listeners = new Map();
  const classes = new Set();
  const el = {
    id,
    hidden: true,
    disabled: false,
    value: "",
    textContent: "",
    attrs: { ...attrs },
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
    async dispatch(type, ev = {}) {
      const fns = listeners.get(type) || [];
      for (const fn of fns) { await fn(ev); }
    },
    closest(sel) {
      if (sel === "[data-mobile-tab]" && this.getAttribute("data-mobile-tab")) return this;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === "[data-mobile-tab]") return this.children;
      return [];
    },
    focus() {},
  };
  return el;
}

function makeResp(status, bodyObj) {
  return {
    ok: status >= 200 && status < 300,
    status,
    clone() { return makeResp(status, bodyObj); },
    async json() { return bodyObj; },
  };
}

async function runScenario() {
  const workbenchRoot = makeEl("teamup-workbench");
  const mobileNav = makeEl("mobile-bottom-nav");
  const tabBtns = {};
  for (const name of ["chat", "board", "approvals", "ops"]) {
    const b = makeEl("tab-" + name, { "data-mobile-tab": name });
    tabBtns[name] = b;
    mobileNav.children.push(b);
  }
  const overlay = makeEl("remote-auth-overlay");
  const authForm = makeEl("remote-auth-form");
  const pinInput = makeEl("remote-auth-pin");
  const authErr = makeEl("remote-auth-error");
  const authSubmit = makeEl("remote-auth-submit");
  const logoutBtn = makeEl("remote-auth-logout-btn");
  const approvalsDrawer = makeEl("approvals-drawer");
  const opsDrawer = makeEl("ops-drawer");

  const byId = new Map([
    ["teamup-workbench", workbenchRoot],
    ["mobile-bottom-nav", mobileNav],
    ["remote-auth-overlay", overlay],
    ["remote-auth-form", authForm],
    ["remote-auth-pin", pinInput],
    ["remote-auth-error", authErr],
    ["remote-auth-submit", authSubmit],
    ["remote-auth-logout-btn", logoutBtn],
    ["approvals-drawer", approvalsDrawer],
    ["ops-drawer", opsDrawer],
  ]);

  let activeDrawer = "";
  let activeView = "task";
  function setDrawer(next, opts = {}) {
    activeDrawer = next === activeDrawer && !opts.keepOpen ? "" : next;
    approvalsDrawer.hidden = activeDrawer !== "approvals";
    opsDrawer.hidden = activeDrawer !== "ops";
  }
  function setActiveView(next) {
    activeView = next;
  }

  let snapshotPollTimer = null;
  let remoteSessionActive = false;
  let remoteSessionAuthenticated = true;
  let eventSource = null;
  let activeProjectId = "proj-default";
  const projects = [
    { id: "proj-1", tasks: [{ id: "live:TASK-12345678", taskRef: "TASK-12345678", projectId: "proj-1" }] },
  ];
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
    stopEventTimers: 0,
    eventSourceClosed: 0,
    clearTimeout: [],
    clearInterval: [],
    selected: [],
  };

  function findTaskByRef(ref) {
    for (const p of projects) {
      const hit = p.tasks.find((t) => t.taskRef === ref);
      if (hit) return hit;
    }
    return null;
  }
  function selectTask(projectId, taskId) { calls.selected.push([projectId, taskId]); }
  function loadProjects() { calls.loadProjects += 1; return Promise.resolve(true); }
  function connectEventStream() { calls.connectEventStream += 1; }
  function refreshQuotasApi() { calls.refreshQuotasApi += 1; return Promise.resolve(); }
  function loadHostsCatalog() { calls.loadHostsCatalog += 1; return Promise.resolve(); }
  function loadOpsStatus() { calls.loadOpsStatus += 1; return Promise.resolve(); }
  function loadModelsCatalog() { calls.loadModelsCatalog += 1; return Promise.resolve(); }
  function loadHostModes() { calls.loadHostModes += 1; return Promise.resolve(); }
  function loadPendingDrafts() { calls.loadPendingDrafts += 1; return Promise.resolve(); }
  function refreshStageCacheMeter() { calls.refreshStageCacheMeter += 1; return Promise.resolve(); }
  function stopEventTimers() { calls.stopEventTimers += 1; }
  function poll() {}

  let resolveDelayed401 = null;
  let pairBehavior = "lockout";
  let nextOps401 = false;

  const window = {
    location: { hostname: "demo.tail000000.ts.net", protocol: "https:", search: "?task=TASK-12345678" },
    setTimeout() { return 1; },
    clearTimeout(id) { calls.clearTimeout.push(id); },
    clearInterval(id) { calls.clearInterval.push(id); },
    async fetch(url) {
      if (url === "/api/auth/status") {
        return makeResp(200, { remote: true, authenticated: false });
      }
      if (url === "/api/delayed-prepair") {
        return await new Promise((resolve) => { resolveDelayed401 = resolve; });
      }
      if (url === "/api/auth/pair") {
        if (pairBehavior === "lockout") {
          return makeResp(429, { code: "pin_locked_out", retryAfter: 300 });
        }
        if (pairBehavior === "bad_pin") {
          return makeResp(403, { code: "invalid_pin", message: "PIN 错误，请重试" });
        }
        return makeResp(200, { ok: true });
      }
      if (url === "/api/post-pair-401" && nextOps401) {
        return makeResp(401, { code: "remote_auth_required" });
      }
      if (url === "/api/bg-401") {
        return makeResp(401, { code: "remote_auth_required" });
      }
      return makeResp(200, { ok: true });
    },
  };
  const document = { getElementById(id) { return byId.get(id) || null; } };
  const navigator = {};

  const fn = new Function(
    "window", "document", "navigator", "setDrawer", "setActiveView",
    "loadProjects", "connectEventStream", "refreshQuotasApi", "loadHostsCatalog",
    "loadOpsStatus", "loadModelsCatalog", "loadHostModes", "loadPendingDrafts",
    "refreshStageCacheMeter", "stopEventTimers", "poll",
    "projects", "activeProjectId", "findTaskByRef", "selectTask",
    "getState", "getView", "calls",
    `
      let snapshotPollTimer = null;
      let remoteAuthEpoch = 0;
      let quotaAutoRefreshTimer = 99;
      let remoteSessionActive = false;
      let remoteSessionAuthenticated = true;
      let eventSource = { close() { calls.eventSourceClosed += 1; } };
      let activeView = getView();
      const origSetActiveView = setActiveView;
      setActiveView = (next) => { activeView = next; origSetActiveView(next); };
      ${helperSrc}
      initMobilePwaAndRemoteAuth();
      return {
        getDrawer: () => getState(),
        setViewLocal: (v) => { activeView = v; },
      };
    `
  );
  const ctrl = fn(
    window, document, navigator, setDrawer, setActiveView,
    loadProjects, connectEventStream, refreshQuotasApi, loadHostsCatalog,
    loadOpsStatus, loadModelsCatalog, loadHostModes, loadPendingDrafts,
    refreshStageCacheMeter, stopEventTimers, poll,
    projects, activeProjectId, findTaskByRef, selectTask,
    () => activeDrawer, () => activeView, calls
  );

  // Flush microtasks for initial checkRemoteAuthStatus()
  await new Promise((r) => setTimeout(r, 10));

  // 1) Boot auth gate: remote unauthenticated must NOT start protected polling
  if (calls.loadProjects !== 0 || calls.connectEventStream !== 0 || calls.refreshQuotasApi !== 0 || calls.loadOpsStatus !== 0) {
    throw new Error("Protected polling started while unauthenticated: " + JSON.stringify(calls));
  }
  if (overlay.hidden !== false) {
    throw new Error("Auth overlay should be visible when remote unauthenticated");
  }

  // 2) Mobile 4-Tab transitions: approvals -> chat (exits quota) -> board (exits quota) -> ops -> ops
  await mobileNav.dispatch("click", { target: tabBtns.approvals });
  if (activeDrawer !== "approvals" || approvalsDrawer.hidden !== false) throw new Error("approvals tab failed");
  ctrl.setViewLocal("quota");
  await mobileNav.dispatch("click", { target: tabBtns.chat });
  if (activeDrawer !== "" || approvalsDrawer.hidden !== true || workbenchRoot.getAttribute("data-mobile-tab") !== "chat") {
    throw new Error("chat tab did not close approvals drawer");
  }
  if (activeView !== "task") {
    throw new Error("chat tab did not exit quota view: " + activeView);
  }
  ctrl.setViewLocal("quota");
  await mobileNav.dispatch("click", { target: tabBtns.board });
  if (activeDrawer !== "" || approvalsDrawer.hidden !== true || workbenchRoot.getAttribute("data-mobile-tab") !== "board") {
    throw new Error("board tab did not keep drawers closed");
  }
  if (activeView !== "task") {
    throw new Error("board tab did not exit quota view: " + activeView);
  }
  await mobileNav.dispatch("click", { target: tabBtns.ops });
  if (activeDrawer !== "ops" || opsDrawer.hidden !== false) throw new Error("ops tab failed");
  await mobileNav.dispatch("click", { target: tabBtns.ops });
  if (activeDrawer !== "ops" || opsDrawer.hidden !== false) throw new Error("second ops tap toggled drawer closed");

  // 3) PIN lockout 429 message preserved against background 401
  pinInput.value = "000000";
  await authForm.dispatch("submit", { preventDefault() {} });
  if (!authErr.textContent.includes("300")) {
    throw new Error("Expected lockout message with 300s, got: " + authErr.textContent);
  }
  await window.fetch("/api/bg-401");
  if (!authErr.textContent.includes("300")) {
    throw new Error("Background 401 overwrote lockout message: " + authErr.textContent);
  }

  // 4) Delayed pre-pair 401 must NOT override newly paired session; post-pair 401 MUST re-lock
  const delayedPromise = window.fetch("/api/delayed-prepair");
  pairBehavior = "ok";
  pinInput.value = "123456";
  await authForm.dispatch("submit", { preventDefault() {} });
  await new Promise((r) => setTimeout(r, 10));

  if (overlay.hidden !== true || logoutBtn.hidden !== false) {
    throw new Error("Pair success should hide overlay and show logout button");
  }
  if (calls.loadProjects !== 1 || calls.connectEventStream !== 1) {
    throw new Error("Pair success should start protected sync once: " + JSON.stringify(calls));
  }
  if (calls.selected.length !== 1 || calls.selected[0][1] !== "live:TASK-12345678") {
    throw new Error("Deep link ?task=TASK-12345678 was not selected after pairing: " + JSON.stringify(calls.selected));
  }

  // Resolve delayed pre-pair 401
  resolveDelayed401(makeResp(401, { code: "remote_auth_required" }));
  await delayedPromise;
  if (overlay.hidden !== true || logoutBtn.hidden !== false) {
    throw new Error("Delayed pre-pair 401 wrongly re-opened overlay or hid logout button");
  }

  // Now a current-epoch 401 MUST re-open overlay, hide logout button, and tear down SSE/timers
  const stopTimersBeforePostPair401 = calls.stopEventTimers;
  nextOps401 = true;
  await window.fetch("/api/post-pair-401");
  if (overlay.hidden !== false || logoutBtn.hidden !== true) {
    throw new Error("Current-epoch 401 failed to re-open overlay");
  }
  if (calls.eventSourceClosed !== 1 || calls.stopEventTimers !== stopTimersBeforePostPair401 + 1) {
    throw new Error("Post-pair 401 did not tear down eventSource/stopEventTimers: " + JSON.stringify(calls));
  }
  if (!calls.clearTimeout.includes(1) || !calls.clearInterval.includes(99)) {
    throw new Error("Post-pair 401 did not clear snapshot/quota timers: " + JSON.stringify(calls));
  }

  // Subsequent wrong-PIN error message must NOT be overwritten by a background 401
  pairBehavior = "bad_pin";
  pinInput.value = "999999";
  await authForm.dispatch("submit", { preventDefault() {} });
  if (!authErr.textContent.includes("PIN 错误")) {
    throw new Error("Expected wrong-PIN message, got: " + authErr.textContent);
  }
  await window.fetch("/api/bg-401");
  if (!authErr.textContent.includes("PIN 错误")) {
    throw new Error("Background 401 overwrote wrong-PIN message: " + authErr.textContent);
  }

  console.log("ALL_BEHAVIOR_CHECKS_PASSED");
}

runScenario().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            env={**os.environ, "HELPER_SRC": helper},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node behavioral harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("ALL_BEHAVIOR_CHECKS_PASSED", proc.stdout)

    def test_remote_pair_html_js_contract_and_node_behavior(self) -> None:
        html_path = VENDOR / "remote-pair.html"
        js_path = VENDOR / "remote-pair.js"
        html_bytes = html_path.read_bytes()
        js_bytes = js_path.read_bytes()
        self.assertLess(len(html_bytes), 4096)
        self.assertLess(len(html_bytes), 2560)
        self.assertLess(len(js_bytes), 2560)
        html = html_bytes.decode("utf-8")
        js = js_bytes.decode("utf-8")

        csp = "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'"
        self.assertIn(csp, html)
        self.assertNotIn("<style", html.lower())
        self.assertNotRegex(html, r'\sstyle\s*=')
        self.assertNotRegex(html, r'\son[a-z]+\s*=')
        for body in re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I):
            self.assertEqual(body.strip(), "")
        self.assertIn('<link rel="manifest" href="/manifest.json">', html)
        self.assertIn('<link rel="stylesheet" href="/mobile.css">', html)
        self.assertIn('<script defer src="/remote-pair.js"></script>', html)
        for forbidden in ("workbench.js", "app.js", "snapshot.js"):
            self.assertNotIn(forbidden, html)

        overlay_m = re.search(r'<[^>]*id="remote-auth-overlay"[^>]*>', html)
        self.assertIsNotNone(overlay_m)
        self.assertNotIn("hidden", overlay_m.group(0))
        for el_id in (
            "remote-auth-title", "remote-auth-form", "remote-auth-pin",
            "remote-auth-error", "remote-auth-submit",
        ):
            self.assertIn(f'id="{el_id}"', html)

        _check_balanced_js_delimiters(js)
        self.assertNotIn("workbench.js", js)

        node_bin = shutil.which("node")
        if not node_bin:
            return

        harness = r"""
const vm = require("vm");
const src = process.env.PAIR_SRC;

function makeEl(id) {
  const listeners = {};
  return {
    id, value: "", textContent: "", disabled: false, hidden: false,
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    async dispatch(type, ev = {}) {
      for (const fn of (listeners[type] || [])) await fn(ev);
    },
  };
}

function makeResp(status, bodyObj) {
  return { ok: status >= 200 && status < 300, status, async json() { return bodyObj; } };
}

async function flush() {
  for (let i = 0; i < 5; i++) await new Promise((r) => setTimeout(r, 10));
}

async function runEnv(statusResp, pairImpl) {
  const els = {};
  for (const id of ["remote-auth-form", "remote-auth-pin", "remote-auth-error", "remote-auth-submit"]) {
    els[id] = makeEl(id);
  }
  let reloads = 0;
  const calls = [];
  let disabledAtPair = null;
  const mockFetch = async (url, opts = {}) => {
    calls.push({ url, opts });
    if (url === "/api/auth/status") return makeResp(statusResp.status || 200, statusResp.body);
    if (url === "/api/auth/pair") {
      disabledAtPair = els["remote-auth-submit"].disabled;
      return pairImpl(url, opts);
    }
    throw new Error("unexpected url " + url);
  };
  const windowObj = {
    fetch: mockFetch,
    location: { reload() { reloads += 1; } },
  };
  const sandbox = {
    window: windowObj,
    document: { getElementById(id) { return els[id] || null; } },
    fetch: mockFetch,
  };
  vm.runInNewContext(src, sandbox);
  await flush();
  return { els, calls, pairResult: () => reloads, getReloads: () => reloads, getDisabledAtPair: () => disabledAtPair };
}

async function main() {
  // 1) Successful pairing triggers reload and keeps credentials/body intact
  let env = await runEnv({ body: { authenticated: false, isRemote: true } }, async () => makeResp(200, { ok: true, authenticated: true }));
  env.els["remote-auth-pin"].value = "123456";
  await env.els["remote-auth-form"].dispatch("submit", { preventDefault() {} });
  await flush();
  if (env.getReloads() !== 1) throw new Error("expected reload on pair success, got " + env.getReloads());
  if (env.getDisabledAtPair() !== true) throw new Error("submit button not disabled during pair");
  if (env.els["remote-auth-submit"].disabled) throw new Error("submit button not re-enabled after pair");
  const pairCall = env.calls.find((c) => c.url === "/api/auth/pair");
  if (!pairCall || pairCall.opts.credentials !== "same-origin" || pairCall.opts.method !== "POST") {
    throw new Error("bad pair fetch options: " + JSON.stringify(pairCall));
  }
  if (JSON.parse(pairCall.opts.body).pin !== "123456") throw new Error("bad pair body");
  const statusCall = env.calls.find((c) => c.url === "/api/auth/status");
  if (!statusCall || statusCall.opts.credentials !== "same-origin") throw new Error("bad status fetch options");

  // 2) 429 pin_locked_out shows retryAfter seconds and does not reload
  env = await runEnv({ body: { authenticated: false, isRemote: true } }, async () => makeResp(429, { ok: false, code: "pin_locked_out", retryAfter: 137 }));
  env.els["remote-auth-pin"].value = "000000";
  await env.els["remote-auth-form"].dispatch("submit", { preventDefault() {} });
  await flush();
  const lockMsg = env.els["remote-auth-error"].textContent;
  if (!lockMsg.includes("137") || !lockMsg.includes("锁")) throw new Error("bad lockout message: " + lockMsg);
  if (env.getReloads() !== 0) throw new Error("lockout must not reload");
  if (env.els["remote-auth-submit"].disabled) throw new Error("button stuck disabled after lockout");

  // 3) Wrong PIN shows error and does not reload
  env = await runEnv({ body: { authenticated: false, isRemote: true } }, async () => makeResp(401, { ok: false, code: "invalid_pin" }));
  env.els["remote-auth-pin"].value = "999999";
  await env.els["remote-auth-form"].dispatch("submit", { preventDefault() {} });
  await flush();
  if (!env.els["remote-auth-error"].textContent.trim()) throw new Error("wrong PIN must set error text");
  if (env.getReloads() !== 0) throw new Error("wrong PIN must not reload");

  // 4) Already authenticated status triggers reload
  env = await runEnv({ body: { authenticated: true, isRemote: true } }, async () => makeResp(200, {}));
  if (env.getReloads() !== 1) throw new Error("expected reload when already authenticated");

  // 5) Non-remote status triggers reload
  env = await runEnv({ body: { authenticated: true, isRemote: false } }, async () => makeResp(200, {}));
  if (env.getReloads() !== 1) throw new Error("expected reload for non-remote status");

  console.log("REMOTE_PAIR_BEHAVIOR_PASSED");
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            env={**os.environ, "PAIR_SRC": js},
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("REMOTE_PAIR_BEHAVIOR_PASSED", proc.stdout)

    def test_v084_docs_align_with_8443_and_notify_wait_cli(self) -> None:
        doc = DOCS_PATH.read_text(encoding="utf-8")
        self.assertIn("tailscale serve status", doc)
        self.assertIn("--https=8443", doc)
        self.assertIn("tailscale serve --https=8443 off", doc)
        self.assertIn("127.0.0.1:8767", doc)
        self.assertIn(".ts.net:8443", doc)

        skill = SKILL_PATH.read_text(encoding="utf-8")
        self.assertNotIn("TEAMUP_NOTIFY_", skill)
        self.assertIn("--wait-until terminal", skill)
        self.assertIn("--notify-url", skill)
        self.assertIn("--notify-bridge-alias", skill)

        roadmap = ROADMAP_PATH.read_text(encoding="utf-8")
        self.assertNotIn("TEAMUP_NOTIFY_", roadmap)
        self.assertIn("--wait-until terminal", roadmap)
        self.assertIn("--notify-url", roadmap)

    def test_v084_r2_revoke_in_flight_poll_events_never_resurrects(self) -> None:
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")

        # Pure-Python structural assertions for P2-4 guards
        teardown_idx = js.index("const teardownRemoteSessionSync = () => {")
        teardown_end = js.index("if (typeof window.fetch === \"function\" && !window.__teamupRemoteAuthFetchPatched)", teardown_idx)
        teardown_block = js[teardown_idx:teardown_end]
        self.assertIn("eventStreamGen += 1;", teardown_block)
        self.assertIn('eventsMode = "idle";', teardown_block)

        poll_events_idx = js.index("async function pollEventsOnce(")
        poll_events_end = js.index("function startPollingFallback()", poll_events_idx)
        poll_events_block = js[poll_events_idx:poll_events_end]
        self.assertGreaterEqual(
            poll_events_block.count("(remoteSessionActive && !remoteSessionAuthenticated) || pollGen !== eventStreamGen"),
            3,
        )

        poll_idx = js.index("function poll() {")
        poll_end = js.index("function initMobilePwaAndRemoteAuth()", poll_idx)
        poll_block = js[poll_idx:poll_end]
        self.assertGreaterEqual(
            poll_block.count("if (remoteSessionActive && !remoteSessionAuthenticated)"),
            2,
        )

        node_bin = shutil.which("node")
        if not node_bin:
            return

        # Extract the exact contiguous runtime block from workbench.js covering
        # stopEventTimers -> pollEventsOnce -> startPollingFallback -> connectEventStream -> poll -> initMobilePwaAndRemoteAuth
        runtime_slice = js[js.index("function stopEventTimers()") : js.index("\n  initMobilePwaAndRemoteAuth();")]

        harness = r"""
const runtimeSrc = process.env.RUNTIME_SRC;

function makeEl(id) {
  return {
    id,
    hidden: true,
    disabled: false,
    value: "",
    textContent: "",
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    addEventListener() {},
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

async function runScenario() {
  const overlay = makeEl("remote-auth-overlay");
  const authForm = makeEl("remote-auth-form");
  const pinInput = makeEl("remote-auth-pin");
  const authErr = makeEl("remote-auth-error");
  const authSubmit = makeEl("remote-auth-submit");
  const logoutBtn = makeEl("remote-auth-logout-btn");
  const byId = new Map([
    ["remote-auth-overlay", overlay],
    ["remote-auth-form", authForm],
    ["remote-auth-pin", pinInput],
    ["remote-auth-error", authErr],
    ["remote-auth-submit", authSubmit],
    ["remote-auth-logout-btn", logoutBtn],
  ]);

  let nextTimerId = 100;
  const scheduledTimers = [];
  const clearedTimers = new Set();
  const createdEventSources = [];
  let resolveInFlightEventsFetch = null;
  let eventsFetchCount = 0;

  class FakeEventSource {
    constructor(url) {
      this.url = url;
      this.closed = false;
      this.readyState = 0;
      this.listeners = {};
      createdEventSources.push(this);
    }
    addEventListener(type, fn) {
      this.listeners[type] = fn;
    }
    close() {
      this.closed = true;
      this.readyState = 2;
    }
  }

  let lastScript = null;
  const window = {
    EventSource: FakeEventSource,
    location: { hostname: "demo.tail000000.ts.net", protocol: "https:", search: "" },
    setTimeout(cb, delay) {
      const id = ++nextTimerId;
      scheduledTimers.push({ id, cb, delay });
      return id;
    },
    clearTimeout(id) { clearedTimers.add(id); },
    clearInterval(id) { clearedTimers.add(id); },
    dispatchEvent() {},
    async fetch(url) {
      if (url === "/api/auth/status") {
        return makeResp(200, { remote: true, authenticated: true });
      }
      if (String(url).startsWith("/api/events?")) {
        eventsFetchCount += 1;
        if (eventsFetchCount === 1) {
          // Initial SSE sync fetch succeeds cleanly
          return makeResp(200, { events: [], latestSeq: 1, cursor: 1, hasMore: false });
        }
        // Polling fallback in-flight fetch: hold until we simulate 401 revocation
        return await new Promise((resolve) => { resolveInFlightEventsFetch = resolve; });
      }
      return makeResp(200, { ok: true });
    },
  };

  const document = {
    head: {
      append(el) { lastScript = el; },
    },
    createElement() {
      return { remove() {}, onload: null, onerror: null, src: "" };
    },
    getElementById(id) { return byId.get(id) || null; },
  };
  const navigator = {};
  const EventCtor = function(name) { this.type = name; };

  const fn = new Function(
    "window", "document", "navigator", "Event",
    `
      let eventSource = null;
      let eventPollTimer = null;
      let eventReconnectTimer = null;
      let quotaAutoRefreshTimer = 55;
      let eventStreamGen = 0;
      let eventsMode = "idle";
      let lastEventSeq = 0;
      let sseOverflowResyncInFlight = false;
      let pendingOpsStatusRefresh = false;
      let snapshotFetchFailed = false;
      let activeView = "task";
      let activeProjectId = "proj-1";
      const projects = [];
      const sseEventKinds = [];
      const seenPostEventIds = new Set();
      const sseGate = {
        syncing: false,
        beginSync() { this.syncing = true; },
        commitHistoryWatermark(seq) { this.syncing = false; return { watermark: seq, overflow: false }; },
        onSseEvent(ev, deliver) { deliver(ev); },
        resetForEpochChange() {},
      };
      function handleLiveChatEvent() {}
      function renderConnectionBanner() {}
      function syncWorkbench() { return Promise.resolve(); }
      function syncServerEpoch() { return false; }
      function isEventStreamAlive() { return Boolean(eventSource && eventSource.readyState === 1); }
      function findTaskByRef() { return null; }
      function findActiveTask() { return null; }
      function applyDiscussionStateToTask() {}
      function renderActiveWorkspace() {}
      function loadTaskMessages() { return Promise.resolve(); }
      function loadOpsStatus() { return Promise.resolve(); }
      function loadProjects() { return Promise.resolve(true); }
      function refreshQuotasApi() { return Promise.resolve(); }
      function loadHostsCatalog() { return Promise.resolve(); }
      function loadModelsCatalog() { return Promise.resolve(); }
      function loadHostModes() { return Promise.resolve(); }
      function loadPendingDrafts() { return Promise.resolve(); }
      function refreshStageCacheMeter() { return Promise.resolve(); }
      function updateSessions() {}
      function applyFilter() {}
      function readDraftStatus() { return Promise.resolve(); }
      function setDrawer() {}
      function setActiveView(v) { activeView = v; }
      async function apiJson(url) {
        const res = await window.fetch(url);
        const data = await res.json().catch(() => null);
        return { ok: res.ok, status: res.status, data, unavailable: false, networkError: false };
      }
      ${runtimeSrc}
      initMobilePwaAndRemoteAuth();
      return {
        getState: () => ({
          eventStreamGen,
          eventsMode,
          eventPollTimer,
          eventReconnectTimer,
          snapshotPollTimer,
          remoteSessionActive,
          remoteSessionAuthenticated,
        }),
        triggerPoll: () => poll(),
        triggerPollEvents: (gen) => pollEventsOnce(gen),
      };
    `
  );

  const ctrl = fn(window, document, navigator, EventCtor);
  await new Promise((r) => setTimeout(r, 15));

  if (createdEventSources.length !== 1) {
    throw new Error("Expected 1 SSE connection after authenticated boot, got " + createdEventSources.length);
  }

  // Step 1: Simulate SSE 503 error -> triggers startPollingFallback() and starts in-flight pollEventsOnce(pollGen)
  createdEventSources[0].onerror();
  await new Promise((r) => setTimeout(r, 10));

  const stateDuringFallback = ctrl.getState();
  if (stateDuringFallback.eventsMode !== "polling") {
    throw new Error("Expected eventsMode=polling after SSE error, got " + stateDuringFallback.eventsMode);
  }
  if (typeof resolveInFlightEventsFetch !== "function") {
    throw new Error("Expected in-flight /api/events polling fetch");
  }
  const genBeforeRevoke = stateDuringFallback.eventStreamGen;
  const timersBeforeRevoke = scheduledTimers.length;

  // Step 2: Resolve in-flight /api/events fetch with 401 remote_auth_required (session revoked)
  resolveInFlightEventsFetch(makeResp(401, { code: "remote_auth_required" }));
  await new Promise((r) => setTimeout(r, 15));

  const stateAfterRevoke = ctrl.getState();
  if (stateAfterRevoke.remoteSessionAuthenticated !== false) {
    throw new Error("Expected remoteSessionAuthenticated=false after 401 revoke");
  }
  if (stateAfterRevoke.eventStreamGen <= genBeforeRevoke) {
    throw new Error(
      "Expected eventStreamGen to increment on teardown (" +
      stateAfterRevoke.eventStreamGen + " <= " + genBeforeRevoke + ")"
    );
  }
  if (stateAfterRevoke.eventsMode !== "idle") {
    throw new Error("Expected eventsMode=idle after teardown, got " + stateAfterRevoke.eventsMode);
  }
  if (stateAfterRevoke.eventPollTimer !== null) {
    throw new Error("Expected eventPollTimer=null after revoke, got " + stateAfterRevoke.eventPollTimer);
  }
  const newTimersAfterRevoke = scheduledTimers.slice(timersBeforeRevoke);
  if (newTimersAfterRevoke.length !== 0) {
    throw new Error("Polling resurrected! Scheduled " + newTimersAfterRevoke.length + " timer(s) after 401 revoke");
  }

  // Step 3: Calling pollEventsOnce with stale or current gen while unauthenticated must also schedule 0 timers
  const staleRes = await ctrl.triggerPollEvents(genBeforeRevoke);
  const currRes = await ctrl.triggerPollEvents(stateAfterRevoke.eventStreamGen);
  if (staleRes.ok !== false || currRes.ok !== false) {
    throw new Error("pollEventsOnce should abort when unauthenticated");
  }
  if (scheduledTimers.length !== timersBeforeRevoke) {
    throw new Error("pollEventsOnce scheduled a timer while unauthenticated");
  }

  // Step 4: Calling poll() while unauthenticated must not schedule snapshotPollTimer
  ctrl.triggerPoll();
  if (ctrl.getState().snapshotPollTimer !== null || scheduledTimers.length !== timersBeforeRevoke) {
    throw new Error("poll() rescheduled snapshotPollTimer while unauthenticated");
  }
  if (overlay.hidden !== false) {
    throw new Error("Auth overlay should be visible after 401 revoke");
  }

  console.log("POLLING_NO_RESURRECTION_PASSED");
}

runScenario().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            env={**os.environ, "RUNTIME_SRC": runtime_slice},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node polling-no-resurrection harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("POLLING_NO_RESURRECTION_PASSED", proc.stdout)

    def test_v084_p2_3_repair_stale_snapshot_onload_no_second_poll_timer(self) -> None:
        js = WORKBENCH_JS_PATH.read_text(encoding="utf-8")

        poll_idx = js.index("function poll() {")
        poll_end = js.index("function initMobilePwaAndRemoteAuth()", poll_idx)
        poll_block = js[poll_idx:poll_end]
        self.assertIn("const pollEpoch = remoteAuthEpoch;", poll_block)
        self.assertIn("if (pollEpoch !== remoteAuthEpoch || (remoteSessionActive && !remoteSessionAuthenticated)) return;", poll_block)
        self.assertIn("window.clearTimeout(snapshotPollTimer)", poll_block)

        node_bin = shutil.which("node")
        if not node_bin:
            return

        runtime_slice = js[js.index("function stopEventTimers()") : js.index("\n  initMobilePwaAndRemoteAuth();")]
        harness = r"""
const runtimeSrc = process.env.RUNTIME_SRC;

function makeEl(id) {
  const listeners = new Map();
  return {
    id,
    hidden: true,
    disabled: false,
    value: "",
    textContent: "",
    attrs: {},
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    async dispatch(type, ev = {}) {
      for (const fn of (listeners.get(type) || [])) { await fn(ev); }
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

async function runScenario() {
  const overlay = makeEl("remote-auth-overlay");
  const authForm = makeEl("remote-auth-form");
  const pinInput = makeEl("remote-auth-pin");
  const authErr = makeEl("remote-auth-error");
  const authSubmit = makeEl("remote-auth-submit");
  const logoutBtn = makeEl("remote-auth-logout-btn");
  const byId = new Map([
    ["remote-auth-overlay", overlay],
    ["remote-auth-form", authForm],
    ["remote-auth-pin", pinInput],
    ["remote-auth-error", authErr],
    ["remote-auth-submit", authSubmit],
    ["remote-auth-logout-btn", logoutBtn],
  ]);

  let nextTimerId = 100;
  const timers = new Map();
  const scripts = [];
  const window = {
    location: { hostname: "demo.tail000000.ts.net", protocol: "https:", search: "" },
    setTimeout(cb, delay) {
      const id = ++nextTimerId;
      timers.set(id, { id, cb, delay, cleared: false, fired: false });
      return id;
    },
    clearTimeout(id) {
      const t = timers.get(id);
      if (t) t.cleared = true;
    },
    setInterval() { return 999; },
    clearInterval() {},
    dispatchEvent() {},
    async fetch(url) {
      if (url === "/api/auth/status") {
        return makeResp(200, { remote: true, authenticated: true });
      }
      if (url === "/api/auth/pair") {
        return makeResp(200, { ok: true });
      }
      if (url === "/api/protected-revoked") {
        return makeResp(401, { code: "remote_auth_required" });
      }
      return makeResp(200, { ok: true });
    },
  };

  const document = {
    head: { append(el) { scripts.push(el); } },
    createElement() {
      return { removed: false, remove() { this.removed = true; }, onload: null, onerror: null, src: "" };
    },
    getElementById(id) { return byId.get(id) || null; },
  };
  const navigator = {};
  const EventCtor = function(name) { this.type = name; };

  const fn = new Function(
    "window", "document", "navigator", "Event",
    `
      let eventSource = null;
      let eventPollTimer = null;
      let eventReconnectTimer = null;
      let quotaAutoRefreshTimer = 55;
      let eventStreamGen = 0;
      let eventsMode = "idle";
      let lastEventSeq = 0;
      let sseOverflowResyncInFlight = false;
      let pendingOpsStatusRefresh = false;
      let snapshotFetchFailed = false;
      let activeView = "task";
      let activeProjectId = "proj-1";
      const projects = [];
      const sseEventKinds = [];
      const seenPostEventIds = new Set();
      const sseGate = {
        syncing: false,
        beginSync() { this.syncing = true; },
        commitHistoryWatermark(seq) { this.syncing = false; return { watermark: seq, overflow: false }; },
        onSseEvent(ev, deliver) { deliver(ev); },
        resetForEpochChange() {},
      };
      let updateSessionsCalls = 0;
      let applyFilterCalls = 0;
      function handleLiveChatEvent() {}
      function renderConnectionBanner() {}
      function syncWorkbench() { return Promise.resolve(); }
      function syncServerEpoch() { return false; }
      function isEventStreamAlive() { return false; }
      function findTaskByRef() { return null; }
      function findActiveTask() { return null; }
      function applyDiscussionStateToTask() {}
      function renderActiveWorkspace() {}
      function loadTaskMessages() { return Promise.resolve(); }
      function loadOpsStatus() { return Promise.resolve(); }
      function loadProjects() { return Promise.resolve(true); }
      function refreshQuotasApi() { return Promise.resolve(); }
      function loadHostsCatalog() { return Promise.resolve(); }
      function loadModelsCatalog() { return Promise.resolve(); }
      function loadHostModes() { return Promise.resolve(); }
      function loadPendingDrafts() { return Promise.resolve(); }
      function refreshStageCacheMeter() { return Promise.resolve(); }
      function updateSessions() { updateSessionsCalls += 1; }
      function applyFilter() { applyFilterCalls += 1; }
      function readDraftStatus() { return Promise.resolve(); }
      function setDrawer() {}
      function setActiveView(v) { activeView = v; }
      async function apiJson(url) {
        const res = await window.fetch(url);
        const data = await res.json().catch(() => null);
        return { ok: res.ok, status: res.status, data, unavailable: false, networkError: false };
      }
      ${runtimeSrc}
      initMobilePwaAndRemoteAuth();
      return {
        getState: () => ({
          snapshotPollTimer,
          remoteAuthEpoch,
          remoteSessionActive,
          remoteSessionAuthenticated,
          updateSessionsCalls,
          applyFilterCalls,
        }),
      };
    `
  );

  function pending8000() {
    return [...timers.values()].filter((t) => t.delay === 8000 && !t.cleared && !t.fired);
  }
  function fireTimer(id) {
    const t = timers.get(id);
    if (!t || t.cleared || t.fired) throw new Error("Timer is not pending: " + id);
    t.fired = true;
    t.cb();
  }

  const ctrl = fn(window, document, navigator, EventCtor);
  await new Promise((r) => setTimeout(r, 20));

  // 1) Authenticated boot starts exactly one snapshot timer; fire it to start a hung snapshot.js load.
  if (pending8000().length !== 1) {
    throw new Error("Expected 1 snapshot timer after boot, got " + pending8000().length);
  }
  fireTimer(pending8000()[0].id);
  if (scripts.length !== 1) {
    throw new Error("Expected hung snapshot script");
  }
  const oldScript = scripts[0];

  // 2) 401 revoke tears down session; user re-pairs successfully.
  await window.fetch("/api/protected-revoked");
  await new Promise((r) => setTimeout(r, 10));
  if (ctrl.getState().remoteSessionAuthenticated !== false || overlay.hidden !== false) {
    throw new Error("401 did not lock remote session");
  }
  pinInput.value = "123456";
  await authForm.dispatch("submit", { preventDefault() {} });
  await new Promise((r) => setTimeout(r, 10));
  if (overlay.hidden !== true || ctrl.getState().remoteSessionAuthenticated !== true) {
    throw new Error("Re-pair did not restore authenticated state");
  }
  const pendingAfterPair = pending8000();
  if (pendingAfterPair.length !== 1) {
    throw new Error("Expected 1 snapshot timer after re-pair, got " + pendingAfterPair.length);
  }
  const pairTimerId = pendingAfterPair[0].id;
  const stateBeforeOldOnload = ctrl.getState();

  // 3) Old hung snapshot.js finally loads: must neither update old UI nor create a 2nd poll timer.
  oldScript.onload();
  await new Promise((r) => setTimeout(r, 10));
  const afterOld = ctrl.getState();
  if (afterOld.updateSessionsCalls !== stateBeforeOldOnload.updateSessionsCalls ||
      afterOld.applyFilterCalls !== stateBeforeOldOnload.applyFilterCalls) {
    throw new Error("Stale snapshot onload updated UI after re-pair");
  }
  const pendingAfterOld = pending8000();
  if (pendingAfterOld.length !== 1 || pendingAfterOld[0].id !== pairTimerId) {
    throw new Error("Expected exactly the re-pair 8000ms timer to remain active, got " + JSON.stringify(pendingAfterOld));
  }
  if (afterOld.snapshotPollTimer !== pairTimerId) {
    throw new Error("snapshotPollTimer handle overwritten by stale onload");
  }

  // 4) Positive control: the surviving timer polls normally and reschedules exactly one timer.
  fireTimer(pairTimerId);
  if (scripts.length !== 2) throw new Error("Expected new poll() to load a fresh snapshot script");
  scripts[1].onload();
  if (ctrl.getState().updateSessionsCalls <= stateBeforeOldOnload.updateSessionsCalls) {
    throw new Error("Current-epoch snapshot onload failed to update UI");
  }
  if (pending8000().length !== 1) {
    throw new Error("Expected 1 snapshot timer after current poll finish, got " + pending8000().length);
  }

  console.log("SNAPSHOT_EPOCH_NO_DOUBLE_POLL_PASSED");
}

runScenario().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            env={**os.environ, "RUNTIME_SRC": runtime_slice},
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node snapshot epoch harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("SNAPSHOT_EPOCH_NO_DOUBLE_POLL_PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
