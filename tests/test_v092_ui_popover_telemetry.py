"""v0.9.2 desktop UI fixes: telemetry timeout wording, popover clipping, toast/Esc/i18n overflow."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "window" / "kimi_vendor"


def _extract_js_function(source: str, signature: str) -> str:
    start = source.index(signature)
    body_search = start
    paren = source.find("(", start)
    if paren != -1:
        depth = 0
        j = paren
        while j < len(source):
            if source[j] == "(":
                depth += 1
            elif source[j] == ")":
                depth -= 1
                if depth == 0:
                    body_search = j + 1
                    break
            j += 1
    brace = source.index("{", body_search)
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


def _css_rule(css: str, marker: str) -> str:
    idx = css.index(marker)
    start = css.index("{", idx)
    end = css.index("}", start)
    return css[start + 1 : end]


class TestV092UiPopoverTelemetryStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workbench_bytes = (VENDOR / "workbench.js").read_bytes()
        cls.css_bytes = (VENDOR / "styles.css").read_bytes()
        cls.workbench = cls.workbench_bytes.decode("utf-8")
        cls.css = cls.css_bytes.decode("utf-8")

    def test_pure_lf(self) -> None:
        for name, raw in (
            ("workbench.js", self.workbench_bytes),
            ("styles.css", self.css_bytes),
            ("test_v092_ui_popover_telemetry.py", Path(__file__).read_bytes()),
        ):
            self.assertNotIn(b"\r", raw, f"{name} must be pure LF")

    def test_api_json_timeout_semantics_source(self) -> None:
        api = _extract_js_function(self.workbench, "async function apiJson(url, options = {}) {")
        self.assertIn('err.name === "TimeoutError"', api)
        self.assertIn('err.name === "AbortError"', api)
        self.assertIn("timedOut", api)
        self.assertIn("networkError: true", api)
        self.assertIn("unavailable: !timedOut", api)
        self.assertIn("timedOut: false", api)

    def test_telemetry_calls_use_explicit_20s_timeout_and_copy(self) -> None:
        summary_fn = _extract_js_function(self.workbench, "async function loadAnalyticsSummary() {")
        meter_fn = _extract_js_function(self.workbench, "async function refreshStageCacheMeter() {")
        expected_call = "apiJson(`/api/telemetry/summary?window_hours=${windowHours}`, { timeoutMs: 20000 })"
        self.assertIn(expected_call, summary_fn)
        self.assertIn(expected_call, meter_fn)

        timeout_pos = summary_fn.index("if (res.timedOut)")
        unavailable_pos = summary_fn.index("if (res.unavailable)")
        self.assertLess(timeout_pos, unavailable_pos)
        self.assertIn('"统计汇总超时，请点击刷新重试。"', summary_fn)
        self.assertIn('"当前模式未连接统计接口（仅在线工作台服务可用）。"', summary_fn)
        timeout_branch = summary_fn[timeout_pos:unavailable_pos]
        self.assertNotIn("当前模式未连接统计接口", timeout_branch)

    def test_popover_pane_stacking_source(self) -> None:
        css = self.css
        self.assertIn(".workbench-v3 .todos-chat-pane.has-open-popover", css)
        self.assertIn(".workbench-v3 .todos-chat-pane:has(.composer-model-popover:not([hidden]))", css)
        rule = _css_rule(css, ".workbench-v3 .todos-chat-pane.has-open-popover")
        self.assertIn("position: relative;", rule)
        self.assertIn("z-index: 15;", rule)
        # Existing popover rule contract must remain untouched.
        self.assertIn(".composer-model-popover {\n  position: absolute; bottom: calc(100% + 8px); left: 0; z-index: 22;", css)

        set_fn = _extract_js_function(self.workbench, "function setComposerModelPopoverOpen(open) {")
        fit_fn = _extract_js_function(self.workbench, "function fitComposerModelPopover() {")
        sync_fn = _extract_js_function(self.workbench, "function syncComposerModelPopoverPane() {")
        self.assertIn("syncComposerModelPopoverPane()", set_fn)
        self.assertIn("has-open-popover", sync_fn)
        self.assertIn('closest?.(".todos-chat-pane")', sync_fn)
        self.assertIn("getBoundingClientRect().right > window.innerWidth - 12", fit_fn)
        self.assertIn('classList.add("is-align-right")', fit_fn)
        self.assertIn('classList.remove("is-align-right")', fit_fn)

    def test_p2_toast_escape_and_overflow_css(self) -> None:
        toast_rule = _css_rule(self.css, ".v4-toast")
        self.assertIn("bottom: 72px;", toast_rule)

        escape_fn = _extract_js_function(
            self.workbench,
            '(event) => {\n    if (event.isComposing || event.keyCode === 229) return;\n    if (event.key === "Escape") {',
        )
        self.assertIn("taskRenameDialog?.open", escape_fn)
        self.assertIn("closeTaskBriefPanel()", escape_fn)
        self.assertLess(escape_fn.index("closeTaskBriefPanel()"), escape_fn.index("if (activeDrawer)"))
        close_fn = _extract_js_function(
            self.workbench,
            "function closeTaskBriefPanel({ restoreFocus = true } = {}) {",
        )
        self.assertIn("briefOpenByTask.delete(task.id)", close_fn)
        self.assertIn("renderTaskBriefPanel(task)", close_fn)

        nav_rule = _css_rule(self.css, ".sidebar-nav-btn {")
        for token in ("min-width: 0;", "white-space: nowrap;", "overflow: hidden;", "text-overflow: ellipsis;"):
            self.assertIn(token, nav_rule)
        tab_rule = _css_rule(self.css, ".workbench-v3 .u1-tab-bar .board-view-pill {")
        for token in ("min-width: 0;", "white-space: nowrap;", "overflow: hidden;", "text-overflow: ellipsis;"):
            self.assertIn(token, tab_rule)
        hub_rule = _css_rule(self.css, ".workbench-v3 .v5-hub-btn {")
        self.assertIn("min-width: 0;", nav_rule)
        self.assertIn(".workbench-v3 .v5-hub-btn > span:first-of-type", self.css)
        self.assertIn("text-overflow: ellipsis;", hub_rule + _css_rule(self.css, ".workbench-v3 .v5-hub-btn > span:first-of-type"))

    def test_locale_select_styles_added_without_removing_seg(self) -> None:
        css = self.css
        for marker in (
            "#v5-locale-seg",
            ".v5-locale-btn",
            '[data-theme="dark"] #v5-locale-seg .v5-locale-btn.is-active',
            "body.v5-reduced-motion .v5-locale-btn",
        ):
            self.assertIn(marker, css)
        select_rule = _css_rule(css, "#v5-locale-select,")
        self.assertIn("appearance: none;", select_rule)
        self.assertIn("border-radius: 10px;", select_rule)
        self.assertIn("min-height: 32px;", select_rule)
        self.assertIn('.workbench-v3[data-theme="dark"] #v5-locale-select', css)
        self.assertIn(".v5-locale-select", css)
        self.assertIn("body.v5-reduced-motion .v5-locale-select", css)
        mobile = css[css.index("@media (max-width: 860px)") :]
        self.assertRegex(
            mobile,
            r"#v5-locale-seg\s+\.v5-locale-btn\s*\{[^}]*min-height:\s*(?:3[6-9]|[4-9]\d)px",
        )
        self.assertRegex(
            mobile,
            r"#v5-locale-select[^{]*\{[^}]*min-height:\s*(?:3[6-9]|[4-9]\d)px",
        )


@unittest.skipUnless(shutil.which("node"), "node runtime not installed")
class TestV092UiPopoverTelemetryNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workbench = (VENDOR / "workbench.js").read_text(encoding="utf-8")

    def _run_node(self, script: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["node", "-"],
            input=script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

    def test_node_syntax_check(self) -> None:
        proc = subprocess.run(
            ["node", "--check", str(VENDOR / "workbench.js")],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_api_json_timeout_abort_and_unavailable_runtime(self) -> None:
        api_src = _extract_js_function(self.workbench, "async function apiJson(url, options = {}) {")
        script = """
const assert = require("assert");
let fetchImpl = null;
let timeoutSeen = null;
let anyArg = null;
const fetchStub = (...args) => fetchImpl(...args);
const abortSignalStub = {
  timeout(ms) { timeoutSeen = ms; return { ms }; },
  any(list) { anyArg = list; return { any: true }; },
};
const apiJson = new Function("fetch", "AbortSignal", "return (" + API_SRC + ");")(fetchStub, abortSignalStub);

(async () => {
  const okBody = { ok: true, hello: "world" };
  fetchImpl = async () => ({ ok: true, status: 200, json: async () => okBody });
  const ok = await apiJson("/api/ok", { timeoutMs: 20000 });
  assert.strictEqual(ok.ok, true);
  assert.strictEqual(ok.status, 200);
  assert.strictEqual(ok.unavailable, false);
  assert.strictEqual(ok.timedOut, false);
  assert.strictEqual(ok.networkError, false);
  assert.deepStrictEqual(ok.data, okBody);
  assert.strictEqual(timeoutSeen, 20000);

  fetchImpl = async () => {
    const err = new Error("timed out");
    err.name = "TimeoutError";
    throw err;
  };
  const timeout = await apiJson("/api/telemetry/summary?window_hours=168", { timeoutMs: 20000 });
  assert.strictEqual(timeout.ok, false);
  assert.strictEqual(timeout.status, 0);
  assert.strictEqual(timeout.timedOut, true);
  assert.strictEqual(timeout.networkError, true);
  assert.strictEqual(timeout.unavailable, false, "timeout must not be reported as 404/501 unavailable");
  assert.strictEqual(timeout.data, null);

  fetchImpl = async () => {
    const err = new Error("aborted");
    err.name = "AbortError";
    throw err;
  };
  const aborted = await apiJson("/api/telemetry/summary", { timeoutMs: 20000 });
  assert.strictEqual(aborted.timedOut, true);
  assert.strictEqual(aborted.networkError, true);
  assert.strictEqual(aborted.unavailable, false);

  fetchImpl = async () => { throw new TypeError("Failed to fetch"); };
  const offline = await apiJson("/api/telemetry/summary");
  assert.strictEqual(offline.timedOut, false);
  assert.strictEqual(offline.networkError, true);
  assert.strictEqual(offline.unavailable, true);
  assert.strictEqual(timeoutSeen, 8000);

  for (const status of [404, 501]) {
    fetchImpl = async () => ({ ok: false, status, json: async () => ({ ok: false }) });
    const res = await apiJson("/api/telemetry/summary", { timeoutMs: 20000 });
    assert.strictEqual(res.ok, false);
    assert.strictEqual(res.status, status);
    assert.strictEqual(res.unavailable, true);
    assert.strictEqual(res.timedOut, false);
    assert.strictEqual(res.networkError, false);
  }

  fetchImpl = async () => ({ ok: false, status: 500, json: async () => ({ ok: false }) });
  const serverErr = await apiJson("/api/telemetry/summary", { timeoutMs: 20000 });
  assert.strictEqual(serverErr.status, 500);
  assert.strictEqual(serverErr.unavailable, false);
  assert.strictEqual(serverErr.timedOut, false);
  console.log("API_JSON_TIMEOUT_OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        script = "const API_SRC = " + json.dumps(api_src) + ";\n" + script
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("API_JSON_TIMEOUT_OK", proc.stdout)

    def test_load_analytics_summary_timeout_copy_and_meter_timeout_runtime(self) -> None:
        summary_src = _extract_js_function(self.workbench, "async function loadAnalyticsSummary() {")
        meter_src = _extract_js_function(self.workbench, "async function refreshStageCacheMeter() {")
        script = """
const assert = require("assert");
let analyticsRequestSeq = 0;
let cacheMeterSeq = 0;
const analyticsWindowSelect = { value: "168" };
const analyticsStatusMsg = { textContent: "" };
const analyticsRefreshBtn = { disabled: false };
const analyticsBaselineClearBtn = { hidden: true };
let latestAnalyticsSummary = null;
let latestAnalyticsUnitCost = null;
let apiResponse = null;
const apiCalls = [];
async function apiJson(url, options = {}) {
  apiCalls.push({ url, options });
  return apiResponse;
}
let rendered = 0;
function renderAnalyticsSummary() { rendered += 1; }
let meterUpdates = 0;
function updateStageCacheMeter() { meterUpdates += 1; }
const loadAnalyticsSummary = eval("(" + SUMMARY_SRC + ")");

(async () => {
  // 1) Timeout: exact timeout copy, never the "not connected" 404/501 copy.
  apiResponse = { ok: false, status: 0, unavailable: false, timedOut: true, networkError: true, data: null };
  await loadAnalyticsSummary();
  assert.strictEqual(analyticsStatusMsg.textContent, "统计汇总超时，请点击刷新重试。");
  assert.strictEqual(analyticsRefreshBtn.disabled, false);
  assert.ok(apiCalls[apiCalls.length - 1].url.includes("/api/telemetry/summary?window_hours=168"));
  assert.deepStrictEqual(apiCalls[apiCalls.length - 1].options, { timeoutMs: 20000 });

  // 2) Defensive: even if a caller marks both, timedOut takes priority over unavailable.
  apiResponse = { ok: false, status: 0, unavailable: true, timedOut: true, networkError: true, data: null };
  await loadAnalyticsSummary();
  assert.strictEqual(analyticsStatusMsg.textContent, "统计汇总超时，请点击刷新重试。");

  // 3) True 404/501 and non-timeout disconnect use the not-connected copy.
  for (const res of [
    { ok: false, status: 404, unavailable: true, timedOut: false, networkError: false, data: null },
    { ok: false, status: 501, unavailable: true, timedOut: false, networkError: false, data: null },
    { ok: false, status: 0, unavailable: true, timedOut: false, networkError: true, data: null },
  ]) {
    apiResponse = res;
    await loadAnalyticsSummary();
    assert.strictEqual(
      analyticsStatusMsg.textContent,
      "当前模式未连接统计接口（仅在线工作台服务可用）。",
      "expected 404/501/disconnect copy, got: " + analyticsStatusMsg.textContent,
    );
  }

  // 4) Other server errors keep the generic failure copy.
  apiResponse = { ok: false, status: 500, unavailable: false, timedOut: false, networkError: false, data: null };
  await loadAnalyticsSummary();
  assert.strictEqual(analyticsStatusMsg.textContent, "暂无法读取使用洞察数据。");

  // 5) Success still renders and updates the cache meter.
  apiResponse = {
    ok: true, status: 200, unavailable: false, timedOut: false, networkError: false,
    data: { summary: { baselineApplied: false, cacheLedger: { hitRate: 0.5 } } },
  };
  await loadAnalyticsSummary();
  assert.strictEqual(rendered, 1);
  assert.strictEqual(meterUpdates, 1);
  assert.ok(analyticsStatusMsg.textContent.includes("已加载近 168 小时真实使用数据"));
  assert.deepStrictEqual(apiCalls[apiCalls.length - 1].options, { timeoutMs: 20000 });
  console.log("ANALYTICS_SUMMARY_TIMEOUT_OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        script = (
            "const SUMMARY_SRC = " + json.dumps(summary_src) + ";\n"
            + "const METER_SRC = " + json.dumps(meter_src) + ";\n"
            + script
        )
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("ANALYTICS_SUMMARY_TIMEOUT_OK", proc.stdout)

        meter_script = """
const assert = require("assert");
let stageCacheMeter = { title: "" };
let cacheMeterSeq = 0;
const analyticsWindowSelect = { value: "24" };
const apiCalls = [];
let apiResponse = { ok: true, data: { summary: { cacheLedger: { hitRate: 0.75 } } } };
async function apiJson(url, options = {}) {
  apiCalls.push({ url, options });
  return apiResponse;
}
let updated = 0;
function updateStageCacheMeter(ledger) { updated += 1; }
const refreshStageCacheMeter = eval("(" + METER_SRC + ")");
(async () => {
  await refreshStageCacheMeter();
  assert.strictEqual(apiCalls.length, 1);
  assert.ok(apiCalls[0].url.includes("/api/telemetry/summary?window_hours=24"));
  assert.deepStrictEqual(apiCalls[0].options, { timeoutMs: 20000 });
  assert.strictEqual(updated, 1);
  console.log("STAGE_CACHE_METER_TIMEOUT_OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        meter_script = "const METER_SRC = " + json.dumps(meter_src) + ";\n" + meter_script
        proc = self._run_node(meter_script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("STAGE_CACHE_METER_TIMEOUT_OK", proc.stdout)

    def test_popover_pane_class_and_right_overflow_at_1360x880_runtime(self) -> None:
        set_src = _extract_js_function(self.workbench, "function setComposerModelPopoverOpen(open) {")
        fit_src = _extract_js_function(self.workbench, "function fitComposerModelPopover() {")
        sync_src = _extract_js_function(self.workbench, "function syncComposerModelPopoverPane() {")
        script = """
const assert = require("assert");
function makeClassList() {
  const set = new Set();
  return {
    add(...xs) { xs.forEach((x) => set.add(x)); },
    remove(...xs) { xs.forEach((x) => set.delete(x)); },
    contains(x) { return set.has(x); },
    toggle(x, force) {
      if (force === undefined) {
        if (set.has(x)) { set.delete(x); return false; }
        set.add(x); return true;
      }
      if (force) set.add(x); else set.delete(x);
      return Boolean(force);
    },
  };
}
const wrapRect = { left: 860, right: 900, top: 700, bottom: 740, width: 40, height: 40 };
const paneRect = { top: 80, bottom: 880, left: 250, right: 716, width: 466, height: 800 };
const pane = { classList: makeClassList(), getBoundingClientRect() { return paneRect; } };
const composerModelWrap = {
  getBoundingClientRect() { return wrapRect; },
  closest(sel) { return sel === ".todos-chat-pane" ? pane : null; },
};
const styleProps = {};
const composerModelPopover = {
  hidden: true,
  classList: makeClassList(),
  style: { setProperty(k, v) { styleProps[k] = v; } },
  getBoundingClientRect() {
    const aligned = this.classList.contains("is-align-right");
    const left = aligned ? wrapRect.right - 520 : wrapRect.left;
    return { left, right: left + 520 };
  },
};
const btnAttrs = {};
const composerModelBtn = { setAttribute(k, v) { btnAttrs[k] = v; } };
let hoverRoleSwitchTimer = null;
let modelsCatalog = {};
let renders = 0;
function renderComposerModelPopover() { renders += 1; }
async function loadModelsCatalog() {}
const window = { innerWidth: 1360, innerHeight: 880, clearTimeout() {}, addEventListener() {} };
const syncComposerModelPopoverPane = eval("(" + SYNC_SRC + ")");
const fitComposerModelPopover = eval("(" + FIT_SRC + ")");
const setComposerModelPopoverOpen = eval("(" + SET_SRC + ")");

// 1360x880 default window: unaligned popover would reach x=1380 (>1348), so switch to right alignment.
setComposerModelPopoverOpen(true);
assert.strictEqual(composerModelPopover.hidden, false);
assert.strictEqual(btnAttrs["aria-expanded"], "true");
assert.strictEqual(pane.classList.contains("has-open-popover"), true);
assert.strictEqual(composerModelPopover.classList.contains("is-align-right"), true);
assert.strictEqual(styleProps["--model-popover-room"], "604px");
const rect = composerModelPopover.getBoundingClientRect();
assert.ok(rect.right <= window.innerWidth - 12, "aligned popover must stay within 1360px window: " + rect.right);

// Wide window: no right overflow, unaligned left anchor stays within bounds.
setComposerModelPopoverOpen(false);
assert.strictEqual(pane.classList.contains("has-open-popover"), false);
assert.strictEqual(btnAttrs["aria-expanded"], "false");
window.innerWidth = 1600;
composerModelPopover.classList.remove("is-align-right");
setComposerModelPopoverOpen(true);
assert.strictEqual(composerModelPopover.classList.contains("is-align-right"), false);
assert.ok(composerModelPopover.getBoundingClientRect().right <= 1600 - 12);

// Closing removes the pane stacking class.
setComposerModelPopoverOpen(false);
assert.strictEqual(composerModelPopover.hidden, true);
assert.strictEqual(pane.classList.contains("has-open-popover"), false);
console.log("MODEL_POPOVER_PANE_OK");
"""
        script = (
            "const SET_SRC = " + json.dumps(set_src) + ";\n"
            + "const FIT_SRC = " + json.dumps(fit_src) + ";\n"
            + "const SYNC_SRC = " + json.dumps(sync_src) + ";\n"
            + script
        )
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("MODEL_POPOVER_PANE_OK", proc.stdout)

    def test_brief_panel_escape_closes_without_model_calls_runtime(self) -> None:
        close_src = _extract_js_function(
            self.workbench,
            "function closeTaskBriefPanel({ restoreFocus = true } = {}) {",
        )
        listener_src = _extract_js_function(
            self.workbench,
            '(event) => {\n    if (event.isComposing || event.keyCode === 229) return;\n    if (event.key === "Escape") {',
        )
        script = """
const assert = require("assert");
const briefOpenByTask = new Map([["task-1", true]]);
const chatBriefPanel = { hidden: false };
let focusCalls = 0;
const chatBriefBtn = { focus() { focusCalls += 1; } };
const activeTask = { id: "task-1" };
const renderedTasks = [];
function findActiveTask() { return activeTask; }
function renderTaskBriefPanel(task) {
  renderedTasks.push(task.id);
  chatBriefPanel.hidden = !briefOpenByTask.get(task.id);
}
const closeTaskBriefPanelImpl = eval("(" + CLOSE_SRC + ")");

assert.strictEqual(closeTaskBriefPanelImpl(), true);
assert.strictEqual(briefOpenByTask.has("task-1"), false);
assert.strictEqual(chatBriefPanel.hidden, true);
assert.strictEqual(focusCalls, 1);
assert.deepStrictEqual(renderedTasks, ["task-1"]);
assert.strictEqual(closeTaskBriefPanelImpl(), false, "already hidden brief must be a no-op");

const v5OnboardOpen = false;
const v5Layer2Open = false;
const taskRenameDialog = { open: false };
const projectModal = { hidden: true };
const approvalModal = { hidden: true };
let activeDrawer = "";
const shell = { classList: { contains() { return false; } } };
function closeV5Onboarding() {}
function closeV5Layer2() {}
function closeProjectModal() {}
function closeApprovalModal() {}
function setDrawer() {}
function setMobileSidebarOpen() {}
let closeCalls = 0;
function closeTaskBriefPanel() { closeCalls += 1; return true; }
const keydownHandler = eval("(" + LISTENER_SRC + ")");
chatBriefPanel.hidden = false;
// IME composition and open <dialog> must not close the brief panel behind them.
let prevented = false;
keydownHandler({ key: "Escape", isComposing: true, preventDefault() { prevented = true; } });
assert.strictEqual(closeCalls, 0);
taskRenameDialog.open = true;
keydownHandler({ key: "Escape", preventDefault() { prevented = true; } });
assert.strictEqual(closeCalls, 0);
taskRenameDialog.open = false;
keydownHandler({ key: "Escape", preventDefault() { prevented = true; } });
assert.strictEqual(prevented, true);
assert.strictEqual(closeCalls, 1);
console.log("BRIEF_ESCAPE_OK");
"""
        script = (
            "const CLOSE_SRC = " + json.dumps(close_src) + ";\n"
            + "const LISTENER_SRC = " + json.dumps(listener_src) + ";\n"
            + script
        )
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("BRIEF_ESCAPE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
