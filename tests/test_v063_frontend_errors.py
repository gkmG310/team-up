"""Frontend error-clarity regression tests backed by the real workbench JavaScript."""
from __future__ import annotations

from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKBENCH = ROOT / "window" / "kimi_vendor" / "workbench.js"


class TestV063FrontendErrors(unittest.TestCase):
    def test_dynamic_timeout_error_detail_chips_and_analytics_vm(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const originalSrc = fs.readFileSync(process.argv[1], "utf8");
const closure = "\n})();";
const closureAt = originalSrc.lastIndexOf(closure);
assert.ok(closureAt > 0, "workbench IIFE closure found");
const exposeApi = `
  window.__v063 = {
    formatTimeoutLimitText,
    blockReasonText,
    blockedErrorDetail,
    blockedReasonDisplay,
    blockedChipMeta,
    syncDynamicPoolChatEvents,
    ingestChatRecord,
    renderAnalyticsSummary,
    buildKanbanCard,
    getAnalyticsContent: () => analyticsContent,
  };
`;
const src = originalSrc.slice(0, closureAt) + exposeApi + originalSrc.slice(closureAt);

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
  matchMedia() { return { matches: false, addEventListener() {} }; },
  addEventListener() {},
  dispatchEvent() {},
  setTimeout() { return 1; },
  clearTimeout() {},
  requestAnimationFrame(fn) { fn(); return 1; },
  fetch: async (url) => {
    const target = String(url || "");
    if (target.includes("/api/projects")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, projects: [], taskStates: {} }) };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({ ok: true, messages: [], events: [], hosts: [], models: {}, drafts: [] }),
    };
  },
  EventSource: undefined,
  location: { href: "http://127.0.0.1:8766/", origin: "http://127.0.0.1:8766", protocol: "http:" },
  navigator: { clipboard: { writeText: async () => {} } },
  Notification: undefined,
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
  fetch: win.fetch,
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

function textOf(item) {
  if (!item) return "";
  return String(item.textContent || "") + (item.children || []).map((child) => textOf(child)).join(" ");
}

function collectByClass(root, className) {
  const out = [];
  const walk = (item) => {
    if (!item || typeof item !== "object") return;
    if (item.classList?.contains(className)) out.push(item);
    for (const child of (item.children || [])) walk(child);
  };
  walk(root);
  return out;
}

(async () => {
  vm.runInContext(src, ctx, { filename: "workbench.js" });
  for (let i = 0; i < 4; i += 1) await new Promise((resolve) => setImmediate(resolve));
  const api = win.__v063;
  assert.ok(api, "real workbench functions exposed inside VM");

  assert.strictEqual(api.formatTimeoutLimitText(600), "10 分钟 (600s)");
  assert.strictEqual(api.formatTimeoutLimitText(90), "90s");
  assert.strictEqual(api.formatTimeoutLimitText(0), "");
  assert.strictEqual(
    api.blockReasonText("headless_timed_out", { timeoutSeconds: 600 }),
    "单次执行超时（达到 10 分钟 (600s) 上限，建议拆卡或调大超时）（headless_timed_out）",
  );
  assert.strictEqual(
    api.blockReasonText("headless_timed_out"),
    "单次执行超时（建议拆分任务或调大超时）（headless_timed_out）",
  );
  assert.ok(!api.blockReasonText("headless_timed_out", { timeoutSeconds: 600 }).includes("30 分钟"));

  const expectedLabels = {
    headless_quota_exceeded: "订阅额度或速率受限 (429)（建议切换其他额度池）",
    headless_auth_failed: "宿主认证或凭据失效",
    headless_sandbox_failed: "宿主沙箱启动失败",
    headless_output_limit: "输出超过上限",
    prompt_budget_exceeded: "强制输入超出提示词预算",
    readback_required_before_retry: "受控操作重试前需先回读确认",
    orphan_process_drain_unverified: "旧进程排空未核实，已暂停续派",
    worktree_prepare_failed: "工作树创建失败",
  };
  for (const [code, label] of Object.entries(expectedLabels)) {
    assert.strictEqual(api.blockReasonText(code), `${label}（${code}）`);
  }

  const quotaChip = api.blockedChipMeta("headless_quota_exceeded", "", {});
  assert.strictEqual(quotaChip.text, "额度受限 · 429");
  assert.strictEqual(quotaChip.tone, "warn");
  assert.strictEqual(api.blockedChipMeta("headless_timed_out", "", { timeoutSeconds: 600 }).text, "执行超时 · 10分钟");
  assert.strictEqual(api.blockedChipMeta("headless_timed_out", "", { timeoutSeconds: 600 }).tone, "warn");
  assert.strictEqual(api.blockedChipMeta("headless_stalled", "", {}).text, "静默超时");
  assert.strictEqual(api.blockedChipMeta("headless_auth_failed", "", {}).text, "认证失效");
  assert.strictEqual(api.blockedChipMeta("headless_auth_failed", "", {}).tone, "danger");
  assert.strictEqual(api.blockedChipMeta("headless_cli_exit_2", "", {}).text, "CLI 异常");
  assert.strictEqual(api.blockedChipMeta("prompt_budget_exceeded", "", {}).text, "安全门禁");

  const quotaDetail = "429 rate limit; reset in 42s";
  const quotaReason = api.blockedReasonDisplay("headless_quota_exceeded", "", {
    errorDetail: quotaDetail + "\ninternal stack must stay hidden",
  });
  assert.ok(quotaReason.includes(quotaDetail));
  assert.ok(!quotaReason.includes("internal stack"));
  const cliReason = api.blockedReasonDisplay("headless_cli_exit_2", "", {
    errorDetail: "Error: CLI executable not found\nstack frame",
  });
  assert.ok(cliReason.includes("无头 CLI 执行异常退出"));
  assert.ok(cliReason.includes("Error: CLI executable not found"));
  assert.ok(!cliReason.includes("stack frame"));

  const timeoutTask = { id: "TASK-TIME", events: [] };
  const timeoutCard = {
    cardId: "C-TIME",
    title: "动态超时",
    status: "blocked_non_retryable",
    assignedRole: "codex",
    reasonCode: "headless_timed_out",
    reasonZh: "单次执行超时（达到 30 分钟上限，建议拆分任务）",
    timeoutSeconds: 600,
    errorDetail: "CLI reached the 600s deadline\nsecond line",
    runs: [],
  };
  api.syncDynamicPoolChatEvents(
    timeoutTask,
    { task: { id: "TASK-TIME" }, snapshotAt: 1 },
    { mode: "dynamic_pool", cards: [timeoutCard], counts: { total: 1, red: 1 } },
    { historicalAccepted: false },
  );
  const timeoutEvent = timeoutTask.events.find((item) => item._poolKey === "pool-card:C-TIME");
  assert.ok(timeoutEvent, "pool-card chat event rendered");
  assert.ok(timeoutEvent.summaryText.includes("达到 10 分钟 (600s) 上限"));
  assert.ok(timeoutEvent.summaryText.includes("CLI reached the 600s deadline"));
  assert.ok(!timeoutEvent.summaryText.includes("30 分钟"));
  assert.ok(!timeoutEvent.summaryText.includes("second line"));

  const retryTask = { id: "TASK-RETRY", events: [] };
  const retryCard = {
    cardId: "C-RETRY",
    title: "额度重试",
    status: "executing",
    assignedRole: "opencode",
    timeoutSeconds: 600,
    runs: [
      {
        role: "codex",
        kind: "worker",
        attempt: 1,
        status: "failed",
        reasonCode: "headless_quota_exceeded",
        errorDetail: quotaDetail + "\nhidden retry stack",
      },
      { role: "opencode", kind: "worker", attempt: 2, status: "executing" },
    ],
  };
  api.syncDynamicPoolChatEvents(
    retryTask,
    { task: { id: "TASK-RETRY" }, snapshotAt: 1 },
    { mode: "dynamic_pool", cards: [retryCard], counts: { total: 1, running: 1 } },
    { historicalAccepted: false },
  );
  const runEvent = retryTask.events.find((item) => item._poolKey === "pool-run:C-RETRY:1:worker:0");
  assert.ok(runEvent, "pool-run chat event rendered");
  assert.ok(runEvent.summaryText.includes(quotaDetail));
  assert.ok(!runEvent.summaryText.includes("hidden retry stack"));

  // Codex R1 P2-2: two refunded infra failures sharing attempt=1 with distinct dispatchIds must BOTH stay visible
  const refundTask = { id: "TASK-REFUND", events: [] };
  const refundPool = {
    mode: "dynamic_pool",
    cards: [{
      cardId: "C-REF",
      title: "双退款切池",
      status: "executing",
      assignedRole: "kimicode",
      timeoutSeconds: 600,
      runs: [
        { dispatchId: "dsp-a", role: "opencode", kind: "worker", attempt: 1, status: "failed", reasonCode: "headless_auth_failed", errorDetail: "auth failed on opencode" },
        { dispatchId: "dsp-b", role: "dsh", kind: "worker", attempt: 1, status: "failed", reasonCode: "headless_quota_exceeded", errorDetail: "429 quota on dsh" },
        { dispatchId: "dsp-c", role: "kimicode", kind: "worker", attempt: 1, status: "executing" },
      ],
    }],
    counts: { total: 1, running: 1 },
  };
  api.syncDynamicPoolChatEvents(refundTask, { task: { id: "TASK-REFUND" }, snapshotAt: 1 }, refundPool, { historicalAccepted: false });
  api.syncDynamicPoolChatEvents(refundTask, { task: { id: "TASK-REFUND" }, snapshotAt: 2 }, refundPool, { historicalAccepted: false });
  const refA = refundTask.events.filter((item) => item._poolKey === "pool-run:C-REF:dsp-a");
  const refB = refundTask.events.filter((item) => item._poolKey === "pool-run:C-REF:dsp-b");
  assert.strictEqual(refA.length, 1);
  assert.strictEqual(refB.length, 1);
  assert.ok(refA[0].summaryText.includes("auth failed on opencode"));
  assert.ok(refB[0].summaryText.includes("429 quota on dsh"));

  const workerTask = { id: "TASK-WORKER", events: [], cards: {} };
  api.ingestChatRecord(workerTask, {
    id: "worker-quota-1",
    kind: "worker_blocked",
    sender_role: "codex",
    meta: { reasonCode: "headless_quota_exceeded", errorDetail: quotaDetail + "\nworker stack" },
  });
  const workerEvent = workerTask.events.find((item) => item.kind === "worker-report");
  assert.ok(workerEvent.summaryText.includes(quotaDetail));
  assert.ok(!workerEvent.summaryText.includes("worker stack"));

  const chipCard = api.buildKanbanCard({
    cardId: "pool-quota",
    title: "额度卡",
    roleId: "codex",
    statusKey: "blocked",
    chips: [[quotaChip.text, quotaChip.tone]],
    meta: `Codex · ${quotaDetail}`,
    reasonCode: null,
    actionLabel: null,
    onAction: null,
  });
  const chipText = textOf(chipCard);
  assert.ok(chipText.includes("额度受限 · 429"));
  assert.ok(chipText.includes(quotaDetail));
  assert.strictEqual(collectByClass(chipCard, "is-warn").length, 1);
  assert.strictEqual(collectByClass(chipCard, "kanban-card-chips").length, 1);
  assert.strictEqual(collectByClass(chipCard, "kanban-card-meta").length, 1);

  api.renderAnalyticsSummary({
    kpis: {},
    funnel: [],
    breakpoints: [],
    hostReliability: [
      {
        role: "codex",
        total: 8,
        blockedCount: 2,
        timeoutCount: 3,
        execTimeoutCount: 2,
        stallCount: 1,
        reusedCount: 2,
        quotaCount: 4,
        topReason: "headless_quota_exceeded",
      },
      {
        role: "dsh",
        total: 2,
        blockedCount: 1,
        timeoutCount: 1,
        execTimeoutCount: 1,
        stallCount: 0,
        quotaCount: 0,
        topReason: "headless_timed_out",
        topReasonZh: "后端提供的中文主因",
      },
      {
        role: "zcode",
        total: 2,
        blockedCount: 2,
        timeoutCount: 0,
        execTimeoutCount: 0,
        stallCount: 0,
        quotaCount: 0,
        topReason: "headless_write_scope_mismatch",
        topReasonZh: "headless_write_scope_mismatch",
      },
    ],
  });
  const analyticsRows = collectByClass(api.getAnalyticsContent(), "analytics-host-row");
  assert.strictEqual(analyticsRows.length, 3);
  const codexAnalytics = textOf(analyticsRows[0]);
  assert.ok(codexAnalytics.includes("额度受限 4"));
  assert.ok(codexAnalytics.includes("超时 2 · 静默 1"));
  assert.ok(codexAnalytics.includes("主因 订阅额度或速率受限 (429)（建议切换其他额度池）"));
  const dshAnalytics = textOf(analyticsRows[1]);
  assert.ok(dshAnalytics.includes("主因 后端提供的中文主因"));
  assert.ok(!dshAnalytics.includes("headless_timed_out"));
  assert.ok(!dshAnalytics.includes("额度受限"));
  const zcodeAnalytics = textOf(analyticsRows[2]);
  assert.ok(zcodeAnalytics.includes("改动超出独占写域"), "untranslated topReasonZh === topReason must fall back to Chinese label");

  // Verify leading-newline errorDetail is preserved and attempt 1 never inherits card.errorDetail from attempt 2
  const leadNlTask = { id: "TASK-LEADNL", events: [], cards: {} };
  api.ingestChatRecord(leadNlTask, {
    id: "worker-nl-1",
    kind: "worker_blocked",
    sender_role: "opencode",
    meta: { reasonCode: "headless_cli_exit_1", errorDetail: "\nFirst real error line\nSecond line" },
  });
  const nlEv = leadNlTask.events.find((item) => item.kind === "worker-report");
  assert.ok(nlEv.summaryText.includes("First real error line"));
  assert.ok(!nlEv.summaryText.includes("Second line"));

  const multiRunTask = { id: "TASK-LEAK", events: [] };
  api.syncDynamicPoolChatEvents(
    multiRunTask,
    { task: { id: "TASK-LEAK" }, snapshotAt: 1 },
    {
      mode: "dynamic_pool",
      cards: [{
        cardId: "C-LEAK",
        title: "防串味",
        status: "failed_exhausted",
        assignedRole: "opencode",
        timeoutSeconds: 600,
        reasonCode: "headless_quota_exceeded",
        errorDetail: "Attempt 2 quota error only",
        runs: [
          { role: "dsh", kind: "worker", attempt: 1, status: "failed", reasonCode: "headless_cli_exit_1" },
          { role: "opencode", kind: "worker", attempt: 2, status: "failed", reasonCode: "headless_quota_exceeded", errorDetail: "Attempt 2 quota error only" },
        ],
      }],
      counts: { total: 1, red: 1 },
    },
    { historicalAccepted: false },
  );
  const run1Ev = multiRunTask.events.find((item) => item._poolKey === "pool-run:C-LEAK:1:worker:0");
  assert.ok(run1Ev, "real backend run.status === 'failed' must render retry bubble");
  assert.ok(!run1Ev.summaryText.includes("Attempt 2 quota error only"), "attempt 1 must NEVER inherit card.errorDetail");

  console.log("V063_FRONTEND_ERRORS_VM_OK");
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
"""
        result = subprocess.run(
            ["node", "-e", script, str(WORKBENCH)],
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"Node VM frontend error test failed:\nOUT:{result.stdout}\nERR:{result.stderr}",
        )
        self.assertIn("V063_FRONTEND_ERRORS_VM_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
