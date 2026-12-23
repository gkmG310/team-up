"""v0.8.5 workbench shell contracts and real Node.js VM behavioral tests.

Covers:
- CSP zero inline script/style/handler, pure LF, zero innerHTML writes.
- All 302 pre-existing DOM IDs and buttons/drawers/API hooks preserved.
- Default approval tier turbo (with user manual choice memory preserved).
- Clean left rail: no inline archived fold rows, .proj-nav-more, .rail-active-pill,
  bottom 任务管理 / 工作台设置 entries and hidden .v5-legacy-nav-proxies IDs.
- Layer 2 spatial sheet #v5-layer2-sheet with exact 5 segments and real panel hosting,
  缓存 button keeping its exact name and opening 用量与缓存.
- Layer 0 onboarding #v5-onboard-modal (auto when zero ready hosts + manual 重新引导).
- GPU thumb .u1-seg-thumb, directional fade, #v5-pulse-wrap live pulse, .glass-sheen,
  IME isComposing / keyCode===229 protection and 减弱动效 switch.
"""
from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "window" / "kimi_vendor"

ORIGINAL_DOM_IDS = (
    "icon-circle-dot", "icon-play", "icon-clock", "icon-shield-alert", "icon-send", "icon-badge-check",
    "icon-octagon-pause", "icon-scan-search", "icon-chevron-down", "icon-chevron-right", "icon-file-text", "icon-message-square-text",
    "icon-receipt-text", "icon-arrow-right", "icon-lock-keyhole", "icon-users-round", "icon-check", "icon-alert-triangle",
    "icon-hash", "icon-monitor", "icon-terminal", "icon-x", "icon-kanban", "icon-gantt",
    "icon-sliders", "icon-maximize-2", "icon-sun", "icon-moon", "icon-inbox", "icon-sparkles",
    "icon-panel-left", "icon-git-compare", "icon-plus", "icon-search", "icon-folder", "icon-bar-chart",
    "icon-activity", "icon-refresh-cw", "icon-shield-check", "icon-key-round", "bg-teamup-orbit", "gl-teamup-orbit",
    "rg1-teamup-orbit", "rg2-teamup-orbit", "icon-teamup-logo", "toggle-details", "main", "teamup-workbench",
    "project-sidebar", "sidebar-collapse-btn", "new-task-btn", "sidebar-search-input", "sidebar-search-clear", "sidebar-pending-wrap",
    "nav-pending-drafts-btn", "sidebar-drafts-pill", "new-project-btn", "project-tree", "nav-archived-btn", "sidebar-archive-count",
    "rail-sessions", "rail-sessions-badge", "nav-analytics-btn", "nav-quota-btn", "sidebar-quota-pill", "nav-ops-btn",
    "sidebar-ops-pill", "nav-approvals-btn", "rail-review", "rail-theme", "rail-theme-icon", "rail-theme-label",
    "mobile-sidebar-backdrop", "sidebar-splitter", "todos-split", "todos-chat-pane", "sidebar-expand-btn", "chat-project-tag",
    "remote-auth-logout-btn", "mobile-pane-toggle", "sse-status-pill", "chat-reaccept-btn", "chat-cancel-btn", "chat-compare-btn",
    "chat-bakeoff-btn", "chat-diff-btn", "chat-topic-header", "chat-task-title", "chat-rename-btn", "chat-archived-badge",
    "chat-status-dot", "chat-status-text", "chat-brief-btn", "chat-roster-btn", "chat-roster-avatars", "v4-pause-banner",
    "v4-conn-banner", "chat-brief-panel", "workbench-stream", "task-empty-halo", "u1-ribbon-a", "u1-ribbon-b",
    "draft-history", "chat-decision-strip", "teamup-draft", "draft-message", "draft-status", "draft-mode-help",
    "composer-mode", "composer-mention-btn", "lead-select", "composer-artifact-type", "approval-tier", "composer-model-wrap",
    "composer-model-btn", "composer-model-btn-label", "composer-model-quota-tag", "composer-model-popover", "composer-model-roles", "composer-model-quota-link",
    "composer-model-flyout", "policy-pending-badge", "approval-alert-btn", "approval-alert-label", "draft-new-copy", "composer-send",
    "todos-splitter", "todos-board-pane", "mobile-back-chat-btn", "board-unfold-chat", "board-view-switch", "board-theme-btn",
    "board-theme-icon", "board-theme-label", "board-fullscreen-btn", "board-stage-frame", "board-subtools", "board-progress-summary",
    "workbench-filter-bar", "todos-result-view", "todos-columns", "kanban-count-backlog", "kanban-col-backlog", "kanban-count-executing",
    "kanban-col-executing", "kanban-dot-review", "kanban-title-review", "kanban-count-review", "kanban-col-review", "todos-gantt",
    "todos-diff-view", "gantt-tooltip", "board-stage-foot", "stage-stepper", "stage-cache-meter", "stage-cache-ring",
    "stage-cache-rate", "stage-cache-cover", "workbench-sessions-drawer", "teamup-sessions-title", "sessions-drawer-close", "teamup-notification",
    "sessions-host-modes-title", "sessions-host-modes", "teamup-sessions", "workbench-review", "workbench-review-title", "workbench-review-close",
    "diff-role", "diff-load", "diff-split", "diff-unified", "diff-status", "diff-results",
    "review-runner-panel", "review-mode-select", "review-run-btn", "review-status", "review-blocker-banner", "review-results",
    "draft-preview", "notify-toggle-btn", "workbench-notice-audit", "workbench-ops-drawer", "ops-drawer-title", "ops-refresh-btn",
    "ops-drawer-close", "ops-lan-access-box", "ops-lan-toggle-btn", "ops-lan-reload-btn", "ops-lan-address-wrap", "ops-lan-address-select",
    "ops-lan-qr-box", "ops-lan-url-text", "ops-lan-copy-btn", "ops-lan-pin", "ops-lan-gen-pin-btn", "ops-lan-session-count",
    "ops-lan-revoke-btn", "ops-lan-status-msg", "ops-status-msg", "ops-status-card", "ops-host-modes-title", "ops-host-modes",
    "ops-admin-enqueue-box", "ops-lead-target-select", "ops-lead-switch-btn", "ops-rebind-role-select", "ops-rebind-target-input", "ops-rebind-request-btn",
    "ops-admin-feedback", "workbench-blueprint-drawer", "blueprint-drawer-title", "blueprint-drawer-close", "blueprint-drawer-body", "blueprint-drawer-foot",
    "workbench-drafts-drawer", "drafts-drawer-title", "drafts-refresh-btn", "drafts-drawer-close", "drafts-drawer-body", "drafts-drawer-foot",
    "workbench-analytics-drawer", "analytics-drawer-title", "analytics-window-select", "analytics-refresh-btn", "analytics-baseline-reset-btn", "analytics-baseline-clear-btn",
    "analytics-copy-btn", "analytics-drawer-close", "analytics-status-msg", "analytics-content", "workbench-approvals-drawer", "approvals-drawer-title",
    "approvals-filter-select", "approvals-refresh-btn", "approvals-drawer-close", "approvals-status-msg", "approvals-history-list", "workbench-archive-drawer",
    "archive-drawer-title", "archive-drawer-close", "archive-drawer-body", "task-rename-dialog", "task-rename-form", "task-rename-label",
    "task-rename-input", "task-rename-status", "task-rename-cancel", "task-rename-save", "project-modal", "project-modal-title",
    "project-modal-close", "project-create-form", "project-name-input", "project-workspace-input", "project-branch-input", "project-modal-feedback",
    "project-modal-cancel", "project-modal-submit", "approval-modal", "approval-modal-title", "approval-modal-badge", "approval-modal-close",
    "approval-modal-summary", "approval-modal-plan", "approval-modal-artifact-form", "approval-modal-boundary", "approval-modal-feedback", "approval-modal-diff",
    "approval-modal-later", "approval-modal-confirm", "quota-view", "quota-sidebar-expand", "quota-sync-note", "quota-refresh-btn",
    "quota-refresh-icon", "quota-back-btn", "quota-summary-grid", "quota-bindings-card", "quota-binding-title", "quota-bindings-list",
    "quota-cards-grid", "teamup-task-view", "snapshot-bar", "current-task", "user-actions", "agent-progress",
    "extension-scenario", "handoffs", "contract-cases", "exceptions", "status-legend", "mobile-bottom-nav",
    "remote-auth-overlay", "remote-auth-title", "remote-auth-form", "remote-auth-pin", "remote-auth-error", "remote-auth-submit",
    "v4-toast", "announcer",
)


def _extract_js_function(src: str, signature: str) -> str:
    start = src.index(signature)
    brace = src.index("{", start)
    depth = 0
    for idx in range(brace, len(src)):
        ch = src[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return src[start : idx + 1]
    raise AssertionError(f"Unbalanced braces for {signature}")


class TestV085WorkbenchStructure(unittest.TestCase):
    def setUp(self) -> None:
        self.html_bytes = (VENDOR / "index.html").read_bytes()
        self.js_bytes = (VENDOR / "workbench.js").read_bytes()
        self.html = self.html_bytes.decode("utf-8")
        self.js = self.js_bytes.decode("utf-8")

    def test_pure_lf_syntax_and_strict_csp_no_inline(self) -> None:
        self.assertNotIn(b"\r", self.html_bytes, "index.html must use pure LF")
        self.assertNotIn(b"\r", self.js_bytes, "workbench.js must use pure LF")
        csp = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', self.html)
        self.assertIsNotNone(csp)
        policy = csp.group(1)
        self.assertIn("script-src 'self'", policy)
        self.assertIn("style-src 'self'", policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertNotIn("unsafe-eval", policy)

        self.assertNotIn("<style", self.html.lower(), "CSP forbids inline <style> blocks")
        self.assertIsNone(re.search(r"\sstyle\s*=", self.html, re.I), "No inline style= attributes allowed")
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", self.html, re.I), "No inline event handler attributes allowed")
        for body in re.findall(r"<script\b[^>]*>(.*?)</script>", self.html, re.S | re.I):
            self.assertEqual(body.strip(), "", "All <script> tags must be external with empty body")
        for tag in re.findall(r"<script\b[^>]*>", self.html, re.I):
            self.assertIn("src=", tag, "Every script tag must have external src")

        # workbench.js historically has zero innerHTML usage; keep zero for XSS safety
        self.assertNotIn("innerHTML", self.js)
        self.assertNotIn("insertAdjacentHTML", self.js)
        self.assertNotIn("document.write", self.js)
        self.assertIn("styles.css", self.js)  # CSSOM injection target
        self.assertIn("insertRule", self.js)

        proc = subprocess.run(
            ["node", "--check", str(VENDOR / "workbench.js")],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_all_302_original_dom_ids_preserved(self) -> None:
        self.assertEqual(len(ORIGINAL_DOM_IDS), 302)
        html_ids = re.findall(r'\bid="([^"]+)"', self.html)
        self.assertEqual(len(html_ids), len(set(html_ids)), "Duplicate DOM ids found in index.html")
        html_id_set = set(html_ids)
        missing = [i for i in ORIGINAL_DOM_IDS if i not in html_id_set]
        self.assertEqual(missing, [], f"Original DOM IDs missing: {missing}")

    def test_default_turbo_html_and_js_with_manual_memory(self) -> None:
        tier_block = re.search(r'<select id="approval-tier".*?</select>', self.html, re.S)
        self.assertIsNotNone(tier_block)
        block = tier_block.group(0)
        self.assertIn('<option value="turbo" selected>尽量自动</option>', block)
        self.assertIn('<option value="auto">关键确认</option>', block)
        self.assertIn('<option value="strict">每步都问我</option>', block)
        self.assertEqual(block.count("selected"), 1)

        self.assertIn('let approvalTier = normalizePolicyKey(storedTier) || "turbo";', self.js)
        self.assertIn('approvalTier = snapPolicy || "turbo";', self.js)
        self.assertIn("approvalTierTouched", self.js)
        self.assertIn('localStorage.setItem("teamup_v4_tier", approvalTier)', self.js)
        self.assertIn('wireDraft.approvalMode = normalizePolicyKey(approvalTier) || "turbo";', self.js)
        # Blueprint explicit-confirm security contract untouched
        self.assertIn('const needsPlanReview = activeTier === "strict" || Boolean(composed.blueprintId);', self.js)

    def test_left_rail_clean_tree_proj_more_pill_and_legacy_proxies(self) -> None:
        tree_fn = _extract_js_function(self.js, "function renderSidebarTree() {")
        self.assertNotIn("task-archive-toggle", tree_fn)
        self.assertNotIn("▸ 已归档", tree_fn)
        self.assertNotIn("已归档 (${", tree_fn)
        self.assertIn("ensureV5RailActivePill()", tree_fn)
        self.assertIn("positionV5RailActivePill()", tree_fn)

        # Project folder ⋯ button + context menu + right-click kept
        self.assertIn('node("button", "⋯", "proj-nav-more")', self.js)
        self.assertIn("openProjectContextMenu(proj, rect.right, rect.bottom)", self.js)
        self.assertIn('openProjectContextMenu(proj, ev.clientX, ev.clientY)', self.js)
        ctx_fn = _extract_js_function(self.js, "function openTaskContextMenu(")
        for label in ("重命名任务", "移动到项目", "删除会话"):
            self.assertIn(label, ctx_fn)
        self.assertIn("isProtectedActiveLiveTask", ctx_fn)

        # rail-active-pill static + JS hook
        self.assertIn('class="rail-active-pill" id="rail-active-pill"', self.html)
        self.assertIn("railActivePillEl", self.js)

        # Bottom two clean entries + hidden legacy proxies keeping all 6 IDs
        self.assertIn('id="v5-tasks-entry"', self.html)
        self.assertIn('data-v5-open-tab="tasks"', self.html)
        self.assertIn('id="v5-settings-entry"', self.html)
        self.assertIn('data-v5-open-tab="team"', self.html)
        self.assertIn('<span>任务管理</span>', self.html)
        self.assertIn('<span>工作台设置</span>', self.html)
        self.assertIn('class="v5-legacy-nav-proxies"', self.html)
        for legacy_id in ("rail-sessions", "nav-analytics-btn", "nav-quota-btn", "nav-ops-btn", "nav-approvals-btn", "nav-archived-btn"):
            self.assertIn(f'id="{legacy_id}"', self.html)
        # Existing visual ordering contract from U1 Slice 1 untouched
        pos_tree = self.html.index('id="project-tree"')
        pos_archive = self.html.index('id="nav-archived-btn"')
        pos_workbench = self.html.index('<div class="sidebar-section-label">工作台</div>')
        pos_sessions = self.html.index('id="rail-sessions"')
        pos_foot = self.html.index('class="sidebar-foot"')
        self.assertTrue(pos_tree < pos_archive < pos_workbench < pos_sessions < pos_foot)

    def test_layer2_sheet_five_segments_real_panels_and_cache_name(self) -> None:
        self.assertIn('id="v5-layer2-sheet"', self.html)
        self.assertIn('id="v5-layer2-backdrop"', self.html)
        self.assertIn('id="v5-layer2-tabs"', self.html)
        tabs = re.findall(r'data-v5-tab="([^"]+)"[^>]*>([^<]+)<', self.html)
        self.assertEqual(
            tabs,
            [
                ("team", "成员与额度"),
                ("cache", "用量与缓存"),
                ("tasks", "任务管理"),
                ("connect", "手机与飞书"),
                ("system", "系统"),
            ],
        )
        for pane in ("team", "cache", "tasks", "connect", "system"):
            self.assertIn(f'id="v5-pane-{pane}"', self.html)

        # Real panel mount mapping in JS (no fake duplicate panels)
        mount_fn = _extract_js_function(self.js, "function mountV5RealPanels() {")
        for real_ref in ("sessionsDrawer", "quotaView", "analyticsDrawer", "archiveDrawer", "approvalsDrawer", "opsDrawer", "opsLanAccessBox"):
            self.assertIn(real_ref, mount_fn)
        self.assertIn("capabilities?.feishuBot", self.js)
        self.assertIn('id="v5-slot-lan"', self.html)
        self.assertIn('id="v5-feishu-body"', self.html)

        # Cache button keeps exact original label and opens layer2 cache segment directly
        cache_btn = re.search(r'<button class="u1-cache-meter-btn" id="stage-cache-meter".*?</button>', self.html, re.S)
        self.assertIsNotNone(cache_btn)
        self.assertIn('<span class="u1-cache-label">缓存</span>', cache_btn.group(0))
        self.assertIn('stageCacheMeter?.addEventListener("click", () => {\n    openV5Layer2("cache");', self.js)

        # Existing drawers all still in DOM, none deleted
        for drawer_id in (
            "workbench-sessions-drawer",
            "workbench-ops-drawer",
            "workbench-analytics-drawer",
            "workbench-approvals-drawer",
            "workbench-archive-drawer",
            "workbench-review",
            "workbench-blueprint-drawer",
            "workbench-drafts-drawer",
        ):
            self.assertIn(f'id="{drawer_id}"', self.html)

    def test_onboard_modal_pulse_thumb_glass_sheen_reduced_motion_and_ime(self) -> None:
        self.assertIn('id="v5-onboard-modal"', self.html)
        self.assertIn('id="v5-onboard-list"', self.html)
        self.assertIn('id="v5-reopen-onboard-btn"', self.html)
        self.assertIn(">重新引导</button>", self.html)
        self.assertIn("teamup_v5_onboard_seen", self.js)
        self.assertIn("if (!r.known || r.readyCount > 0) return;", self.js)

        board_switch = re.search(r'<div class="board-view-switch[^"]*" id="board-view-switch".*?</div>', self.html, re.S)
        self.assertIsNotNone(board_switch)
        self.assertIn('class="u1-seg-thumb" id="board-seg-thumb"', board_switch.group(0))
        self.assertIn("scaleX(", self.js)
        self.assertIn("translate3d(", self.js)
        self.assertIn("animateV5Directional", self.js)

        self.assertIn('id="v5-pulse-wrap"', self.html)
        self.assertIn('id="v5-pulse-file"', self.html)
        self.assertIn('id="v5-pulse-diff"', self.html)
        self.assertIn("updateV5Pulse(task, effSnap, effHasSnapshot)", self.js)

        self.assertIn(".glass-sheen", self.js)
        self.assertIn('"pointermove"', self.js)
        self.assertIn('"--mx"', self.js)
        self.assertIn('"--my"', self.js)

        self.assertIn('id="v5-reduced-motion-toggle"', self.html)
        self.assertIn('role="switch"', self.html)
        self.assertIn("teamup_v5_reduced_motion", self.js)

        self.assertIn("if (event.isComposing || event.keyCode === 229) return;", self.js)
        self.assertIn('!event.isComposing && event.keyCode !== 229', self.js)


class TestV085WorkbenchVM(unittest.TestCase):
    def test_vm_turbo_layer2_onboard_pulse_thumb_sheen_and_ime(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[2], "utf8");

function makeClassList(el) {
  const set = new Set();
  return {
    add(...xs) { xs.filter(Boolean).forEach((x) => set.add(String(x))); },
    remove(...xs) { xs.forEach((x) => set.delete(String(x))); },
    contains(x) { return set.has(String(x)); },
    toggle(x, force) {
      const key = String(x);
      const want = force === undefined ? !set.has(key) : Boolean(force);
      if (want) set.add(key); else set.delete(key);
      return want;
    },
    _set: set,
  };
}

function matchesCompound(el, part) {
  if (!el || el.nodeType === 3) return false;
  if (!part || part === "*") return true;
  let rest = part;
  const idMatch = rest.match(/#([A-Za-z0-9_-]+)/);
  if (idMatch && el.id !== idMatch[1]) return false;
  const clsRe = /\.([A-Za-z0-9_-]+)/g;
  let cm;
  while ((cm = clsRe.exec(rest))) {
    if (!el.classList || !el.classList.contains(cm[1])) return false;
  }
  const attrRe = /\[([A-Za-z0-9_-]+)(?:([~|^$*]?=)"?([^"\]]*)"?)?\]/g;
  let am;
  while ((am = attrRe.exec(rest))) {
    const val = el.getAttribute(am[1]);
    if (val === null || val === undefined) return false;
    if (am[3] !== undefined && am[3] !== "" && val !== am[3]) return false;
  }
  const tag = rest.replace(/[#\.\[].*$/, "");
  if (tag && tag !== "*" && String(el.tagName || "").toLowerCase() !== tag.toLowerCase()) return false;
  return true;
}

function matchesSelector(el, selector) {
  return String(selector || "").split(",").some((groupRaw) => {
    const parts = groupRaw.trim().split(/\s+/).filter(Boolean);
    if (!parts.length || !matchesCompound(el, parts[parts.length - 1])) return false;
    let cur = el.parentNode;
    let i = parts.length - 2;
    while (i >= 0) {
      if (!cur) return false;
      if (matchesCompound(cur, parts[i])) i -= 1;
      cur = cur.parentNode;
    }
    return true;
  });
}

function boot(config) {
  const byId = new Map();
  const allEls = [];
  const docListeners = {};
  const winListeners = {};
  const insertedRules = [];
  const animLog = [];
  const fetchUrls = [];
  let styleTagCount = 0;

  function makeEl(id = "", tag = "div") {
    let _id = id || "";
    let _text = "";
    const attrs = new Map();
    const listeners = new Map();
    const styleProps = new Map();
    const el = {
      nodeType: 1,
      tagName: String(tag || "div").toUpperCase(),
      type: "",
      value: "",
      checked: false,
      disabled: false,
      hidden: false,
      open: false,
      title: "",
      tabIndex: 0,
      scrollTop: 0,
      scrollHeight: 400,
      clientHeight: 200,
      dataset: {},
      options: [],
      children: [],
      parentNode: null,
      classList: null,
      style: {
        setProperty(k, v) { styleProps.set(String(k), String(v)); },
        getPropertyValue(k) { return styleProps.get(String(k)) || ""; },
        removeProperty(k) { styleProps.delete(String(k)); },
      },
      get id() { return _id; },
      set id(v) {
        _id = String(v || "");
        if (_id) byId.set(_id, el);
      },
      get className() { return [...el.classList._set].join(" "); },
      set className(v) {
        el.classList._set.clear();
        String(v || "").split(/\s+/).filter(Boolean).forEach((x) => el.classList._set.add(x));
      },
      get textContent() { return _text; },
      set textContent(v) {
        _text = String(v ?? "");
        for (const c of el.children) if (c && typeof c === "object") c.parentNode = null;
        el.children.length = 0;
      },
      setAttribute(k, v) { attrs.set(String(k), String(v)); },
      getAttribute(k) { return attrs.has(String(k)) ? attrs.get(String(k)) : null; },
      removeAttribute(k) { attrs.delete(String(k)); },
      hasAttribute(k) { return attrs.has(String(k)); },
      append(...nodes) {
        for (const n of nodes) {
          if (n === null || n === undefined) continue;
          if (typeof n === "object" && n.parentNode && Array.isArray(n.parentNode.children)) {
            const idx = n.parentNode.children.indexOf(n);
            if (idx >= 0) n.parentNode.children.splice(idx, 1);
          }
          if (typeof n === "object") n.parentNode = el;
          else n = { nodeType: 3, textContent: String(n) };
          el.children.push(n);
          if (el.tagName === "SELECT" && n.tagName === "OPTION") el.options.push(n);
        }
      },
      appendChild(n) { el.append(n); return n; },
      prepend(...nodes) {
        const copy = nodes.slice();
        for (let i = copy.length - 1; i >= 0; i -= 1) {
          el.append(copy[i]);
          const last = el.children.pop();
          el.children.unshift(last);
        }
      },
      insertBefore(n, ref) {
        el.append(n);
        const idx = el.children.indexOf(n);
        el.children.splice(idx, 1);
        const rIdx = ref ? el.children.indexOf(ref) : -1;
        if (rIdx >= 0) el.children.splice(rIdx, 0, n); else el.children.push(n);
        return n;
      },
      replaceChildren(...nodes) {
        for (const c of el.children) if (c && typeof c === "object") c.parentNode = null;
        el.children = [];
        el.options = [];
        el.append(...nodes);
      },
      removeChild(n) {
        const idx = el.children.indexOf(n);
        if (idx >= 0) el.children.splice(idx, 1);
        if (n) n.parentNode = null;
        return n;
      },
      remove() {
        if (el.parentNode && Array.isArray(el.parentNode.children)) {
          const idx = el.parentNode.children.indexOf(el);
          if (idx >= 0) el.parentNode.children.splice(idx, 1);
        }
        el.parentNode = null;
      },
      contains(other) {
        let cur = other;
        while (cur) { if (cur === el) return true; cur = cur.parentNode; }
        return false;
      },
      matches(sel) { return matchesSelector(el, sel); },
      closest(sel) {
        let cur = el;
        while (cur) { if (matchesSelector(cur, sel)) return cur; cur = cur.parentNode; }
        return null;
      },
      querySelector(sel) { return el.querySelectorAll(sel)[0] || null; },
      querySelectorAll(sel) {
        const out = [];
        const walk = (n) => {
          for (const c of n.children || []) {
            if (!c || c.nodeType === 3) continue;
            if (matchesSelector(c, sel)) out.push(c);
            walk(c);
          }
        };
        walk(el);
        return out;
      },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      removeEventListener(type, fn) {
        if (!listeners.has(type)) return;
        listeners.set(type, listeners.get(type).filter((f) => f !== fn));
      },
      dispatchEvent(ev) {
        const e = Object.assign({
          type: ev.type || "click",
          target: el,
          currentTarget: el,
          preventDefault() { this.defaultPrevented = true; },
          stopPropagation() { this._stopped = true; },
          stopImmediatePropagation() { this._stopped = true; this._imm = true; },
        }, ev);
        for (const fn of (listeners.get(e.type) || []).slice()) {
          fn(e);
          if (e._imm) break;
        }
        return e;
      },
      dispatch(type, ev = {}) { return el.dispatchEvent(Object.assign({ type }, ev)); },
      click() { return el.dispatchEvent({ type: "click" }); },
      focus() { documentObj.activeElement = el; },
      blur() { if (documentObj.activeElement === el) documentObj.activeElement = null; },
      scrollIntoView() {},
      setPointerCapture() {},
      releasePointerCapture() {},
      showModal() { el.open = true; el.hidden = false; },
      close() { el.open = false; el.hidden = true; },
      animate(frames, opts) { animLog.push({ id: el.id, cls: el.className, frames, opts }); return { cancel() {}, finished: Promise.resolve() }; },
      getBoundingClientRect() {
        let left = 20;
        if (el.dataset && el.dataset.boardView) {
          left = 10 + ["result", "kanban", "gantt", "diff"].indexOf(el.dataset.boardView) * 104;
        }
        const h = el.tagName === "DIV" && !el.className ? 36 : 32;
        return { left, top: 40, width: 96, height: h, right: left + 96, bottom: 40 + h };
      },
    };
    el.classList = makeClassList(el);
    Object.defineProperty(el, "offsetWidth", { get() { return el.getBoundingClientRect().width; } });
    Object.defineProperty(el, "offsetHeight", { get() { return el.getBoundingClientRect().height; } });
    Object.defineProperty(el, "offsetLeft", { get() { return el.getBoundingClientRect().left; } });
    allEls.push(el);
    if (_id) byId.set(_id, el);
    return el;
  }

  function getEl(id, tag = "div") {
    if (!byId.has(id)) makeEl(id, tag);
    return byId.get(id);
  }

  const bodyEl = makeEl("body", "body");
  const headEl = makeEl("head", "head");
  const htmlEl = makeEl("html", "html");
  const projectTree = getEl("project-tree");
  const sidebarBody = makeEl("", "div");
  sidebarBody.className = "sidebar-body";
  sidebarBody.append(projectTree);
  bodyEl.append(sidebarBody);
  const shell = getEl("teamup-workbench");
  const splitPane = getEl("todos-split");
  bodyEl.append(shell, splitPane);

  const pill = getEl("rail-active-pill");
  pill.className = "rail-active-pill";
  projectTree.append(pill);

  const boardSwitch = getEl("board-view-switch");
  const boardBtns = ["result", "kanban", "gantt", "diff"].map((v, i) => {
    const b = makeEl("", "button");
    b.className = "board-view-pill" + (v === "kanban" ? " is-active" : "");
    b.dataset.boardView = v;
    b.setAttribute("aria-pressed", String(v === "kanban"));
    boardSwitch.append(b);
    return b;
  });
  bodyEl.append(boardSwitch);

  const stepper = getEl("stage-stepper");
  for (const s of ["decide", "execute", "review", "accept"]) {
    const sp = makeEl("", "span");
    sp.className = "u1-step";
    sp.dataset.step = s;
    stepper.append(sp);
  }
  bodyEl.append(stepper);

  const tierSelect = getEl("approval-tier", "select");
  for (const v of ["auto", "strict", "turbo"]) {
    const opt = makeEl("", "option");
    opt.value = v;
    opt.textContent = v;
    tierSelect.append(opt);
  }
  tierSelect.value = "turbo";

  const formEl = getEl("teamup-draft", "form");
  let submitRequests = 0;
  formEl.requestSubmit = () => { submitRequests += 1; };

  for (const id of [
    "approval-modal", "project-modal", "remote-auth-overlay", "v5-layer2-sheet", "v5-layer2-backdrop",
    "v5-onboard-modal", "v5-pulse-wrap", "chat-decision-strip", "task-empty-halo", "v4-pause-banner",
    "v4-conn-banner", "chat-brief-panel", "todos-result-view", "todos-gantt", "todos-diff-view",
    "workbench-sessions-drawer", "workbench-ops-drawer", "workbench-analytics-drawer", "workbench-approvals-drawer",
    "workbench-archive-drawer", "workbench-review", "workbench-blueprint-drawer", "workbench-drafts-drawer",
    "quota-view", "ops-lan-access-box",
  ]) {
    getEl(id).hidden = true;
  }
  getEl("ops-lan-access-box").hidden = false;
  const pulseStrip = makeEl("v5-pulse-strip", "div");
  pulseStrip.append(getEl("v5-pulse-dot"), getEl("v5-pulse-file"), getEl("v5-pulse-diff"), getEl("v5-pulse-meta"));
  getEl("v5-pulse-wrap").append(pulseStrip);
  const cacheLabel = makeEl("", "span");
  cacheLabel.className = "u1-cache-label";
  cacheLabel.textContent = "缓存";
  getEl("stage-cache-meter").append(cacheLabel);

  // Real DOM panels are pre-created so JS moves these exact nodes into Layer 2 slots.
  const realPanels = [
    "workbench-sessions-drawer", "workbench-ops-drawer", "workbench-analytics-drawer",
    "workbench-approvals-drawer", "workbench-archive-drawer", "workbench-review",
    "workbench-blueprint-drawer", "workbench-drafts-drawer", "quota-view",
  ];
  for (const id of realPanels) {
    getEl(id).classList.add("workbench-drawer");
    bodyEl.append(getEl(id));
  }
  getEl("quota-view").className = "quota-workspace";
  getEl("ops-lan-access-box").classList.add("ops-lan-access-box");
  getEl("ops-lan-access-box").parentNode = null;

  const sheenCard = getEl("v5-tasks-active-card");
  sheenCard.className = "v5-card glass-sheen";
  sheenCard.hidden = false;
  bodyEl.append(sheenCard);

  const fakeSheet = {
    href: "http://127.0.0.1:8766/styles.css",
    cssRules: { length: 0 },
    insertRule(rule, idx) { insertedRules.push(rule); return idx || 0; },
  };

  const documentObj = {
    body: bodyEl,
    head: headEl,
    documentElement: htmlEl,
    styleSheets: [fakeSheet],
    activeElement: null,
    getElementById(id) { return getEl(id); },
    createElement(tag) {
      if (String(tag).toLowerCase() === "style") styleTagCount += 1;
      return makeEl("", tag);
    },
    createElementNS(_ns, tag) { return makeEl("", tag); },
    createTextNode(t) { return { nodeType: 3, textContent: String(t ?? "") }; },
    querySelector(sel) {
      if (sel === ".workbench-v3") return bodyEl;
      if (sel === ".v4-shell") return shell;
      if (sel === ".todos-split") return splitPane;
      if (sel === ".sidebar-body") return sidebarBody;
      return bodyEl.querySelector(sel);
    },
    querySelectorAll(sel) {
      if (sel === "#board-view-switch .board-view-pill") return boardBtns;
      return bodyEl.querySelectorAll(sel);
    },
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    removeEventListener(type, fn) {
      if (!docListeners[type]) return;
      docListeners[type] = docListeners[type].filter((f) => f !== fn);
    },
  };

  const lsData = new Map(Object.entries(config.storage || {}));
  const rafQueue = [];
  const snapshot = config.snapshot;
  const win = {
    innerWidth: 1440,
    innerHeight: 900,
    SANYUAN_SAMPLE: snapshot,
    SANYUAN_WINDOW_META: { online: true, stale: false },
    localStorage: {
      getItem(k) { return lsData.has(k) ? lsData.get(k) : null; },
      setItem(k, v) { lsData.set(String(k), String(v)); },
      removeItem(k) { lsData.delete(k); },
    },
    sessionStorage: {
      getItem() { return null; }, setItem() {}, removeItem() {},
    },
    matchMedia(q) { return { matches: Boolean(config.finePointer) && String(q).includes("pointer: fine"), media: q, addEventListener() {} }; },
    addEventListener(type, fn) { (winListeners[type] = winListeners[type] || []).push(fn); },
    removeEventListener() {},
    dispatchEvent() {},
    setTimeout() { return 1; },
    clearTimeout() {},
    setInterval() { return 1; },
    clearInterval() {},
    requestAnimationFrame(fn) { rafQueue.push(fn); return rafQueue.length; },
    cancelAnimationFrame() {},
    confirm() { return true; },
    fetch: async (url, opts = {}) => {
      const u = String(url || "");
      fetchUrls.push(u);
      const wrap = (data, status = 200) => ({ ok: status >= 200 && status < 300, status, json: async () => data });
      if (u.includes("/api/projects")) {
        return wrap({
          ok: true,
          projects: [{ project_id: "proj-ui", id: "proj-ui", name: "UI", workspace_path: "/tmp/ui", archived: false }],
          taskStates: {
            "TASK-UI1": { task_ref: "TASK-UI1", task_id: "TASK-UI1", project_id: "proj-ui", title: "界面重构", status: "running", archived: false },
            "TASK-ARC1": { task_ref: "TASK-ARC1", task_id: "TASK-ARC1", project_id: "proj-ui", title: "旧版归档任务", status: "done", archived: true },
          },
        });
      }
      if (u.includes("/api/hosts") && !u.includes("reload")) {
        return wrap({ ok: true, hosts: config.catalogHosts, roles: ["codex", "kimicode"], leadRoles: ["codex", "antigravity"] });
      }
      if (u.includes("/api/ops/status")) {
        return wrap({
          ok: true,
          statusCard: {
            hosts: config.opsHosts,
            overall: "healthy",
            deploymentId: "dep-v085-test",
            activeTasks: [],
            capabilities: {
              approvalFocus: { wired: false },
              providerSwitch: { wired: true },
              feishuBot: { enabled: true, state: "running", configured: true, whitelistConfigured: true },
            },
          },
        });
      }
      if (u.includes("/api/telemetry/summary")) {
        return wrap({
          ok: true,
          summary: {
            kpis: {}, funnel: [], breakpoints: [], hostReliability: [],
            cacheLedger: { modelCache: { cacheHitRate: 0.75, knownInputTokens: 400, knownCacheReadTokens: 300, coveredCalls: 3, totalCalls: 4, unknownCalls: 1 }, collaborationCost: { totalForwardBytes: 1024 } },
          },
        });
      }
      if (u.includes("/api/approvals/history")) {
        return wrap({ ok: true, items: [{ title: "测试审批记录", outcome: "approved", outcome_label: "已批准", decided_at: 1700000000, kind_label: "执行批准", summary: "允许改动 index.html" }], total: 1 });
      }
      if (u.includes("/conclusions")) {
        return wrap({ ok: true, issueVersion: 1, decisions: [], conclusions: [], artifactType: "code" });
      }
      if (u.includes("/messages")) {
        return wrap({ ok: true, messages: [], cursor: 0 });
      }
      return wrap({ ok: true });
    },
    EventSource: undefined,
    location: { href: "http://127.0.0.1:8766/", origin: "http://127.0.0.1:8766", host: "127.0.0.1:8766", protocol: "http:", search: "" },
    navigator: { clipboard: { writeText: async () => {} } },
    Notification: undefined,
  };
  win.window = win;

  const ctx = vm.createContext({
    window: win,
    document: documentObj,
    localStorage: win.localStorage,
    sessionStorage: win.sessionStorage,
    navigator: win.navigator,
    location: win.location,
    fetch: win.fetch,
    setTimeout: win.setTimeout,
    clearTimeout: win.clearTimeout,
    setInterval: win.setInterval,
    clearInterval: win.clearInterval,
    requestAnimationFrame: win.requestAnimationFrame,
    cancelAnimationFrame: win.cancelAnimationFrame,
    Event: class Event { constructor(t) { this.type = t; } },
    CustomEvent: class CustomEvent { constructor(t, init = {}) { this.type = t; this.detail = init.detail; } },
    AbortSignal: globalThis.AbortSignal,
    AbortController: globalThis.AbortController,
    URLSearchParams,
    TextEncoder,
    crypto: globalThis.crypto || { randomUUID: () => "12345678-1234-1234-1234-123456789012" },
    console, Map, Set, Date, Math, JSON, Array, Object, Number, String, Boolean, RegExp, Promise, Error, TypeError,
    encodeURIComponent, decodeURIComponent, parseInt, parseFloat, isFinite, isNaN, Object,
  });
  ctx.window.localStorage = win.localStorage;

  const settle = async (n = 10) => {
    for (let i = 0; i < n; i += 1) {
      await new Promise((r) => setImmediate(r));
      const batch = rafQueue.splice(0, rafQueue.length);
      for (const fn of batch) fn();
    }
  };

  function collectText(el) {
    if (!el) return "";
    if (el.nodeType === 3) return el.textContent || "";
    return (el.textContent || "") + " " + (el.children || []).map(collectText).join(" ");
  }

  function fireDoc(type, ev = {}) {
    for (const fn of (docListeners[type] || []).slice()) {
      fn(Object.assign({ type, target: bodyEl, currentTarget: documentObj, preventDefault() {}, stopPropagation() {}, stopImmediatePropagation() {} }, ev));
    }
  }

  return {
    byId, getEl, projectTree, boardBtns, formEl, bodyEl, lsData, insertedRules, animLog, fetchUrls,
    get styleTagCount() { return styleTagCount; },
    get submitRequests() { return submitRequests; },
    ctx, src, settle, collectText, fireDoc, snapshot,
  };
}

async function run() {
  // Scenario 1: default turbo, zero ready hosts -> auto Layer 0, clean rail, Layer 2 routing & micro-interactions
  const s1 = boot({
    finePointer: true,
    snapshot: {
      ok: true, online: true, snapshotAt: new Date().toISOString(),
      approvalPolicy: "auto",
      task: {
        id: "TASK-UI1", projectId: "proj-ui", title: "界面重构", status: "running", artifactType: "code",
        stage: { label: "执行中", phase: "running" },
        dispatchPool: {
          mode: "dynamic_pool", terminal: false,
          counts: { total: 2, claimed: 2, running: 1, green: 0, red: 0 },
          cards: [{
            cardId: "c1", title: "前端壳层", status: "executing", assignedRole: "codex",
            liveProgress: {
              phase: "editing", currentAction: "修改壳层样式", elapsedSec: 65,
              changedPaths: ["window/kimi_vendor/index.html"],
              diffStats: { files: 1, insertions: 42, deletions: 3 },
            },
          }],
        },
      },
      agents: [{ id: "codex", status: "executing" }],
    },
    opsHosts: { codex: { status: "missing" }, kimicode: { status: "missing" } },
    catalogHosts: [
      { id: "codex", label: "Codex", status: "missing", enabled: true, configured: false },
      { id: "kimicode", label: "Kimi Code", status: "missing", enabled: true, configured: false },
    ],
  });
  vm.runInContext(s1.src, s1.ctx, { filename: "workbench.js" });
  await s1.settle(14);

  const get = (id) => s1.getEl(id);
  // 1. Default turbo despite snapshot approvalPolicy="auto"
  assert.strictEqual(get("approval-tier").value, "turbo", "Default approval tier must be turbo and not clobbered by snapshot auto");
  assert.ok(s1.insertedRules.length > 30, "CSSOM rules should be injected into same-origin stylesheet");
  assert.strictEqual(s1.styleTagCount, 0, "Must never create <style> elements under strict CSP");

  // 2. Left rail: no inline archived rows, proj-nav-more present, rail pill visible & sliding
  assert.strictEqual(s1.projectTree.querySelectorAll(".task-archive-toggle").length, 0, "Sidebar tree must not render inline archive toggle");
  assert.ok(!s1.collectText(s1.projectTree).includes("旧版归档任务"), "Archived task must not render in left task tree");
  assert.ok(s1.collectText(s1.projectTree).includes("界面重构"), "Active task rendered in left tree");
  const moreBtns = s1.projectTree.querySelectorAll(".proj-nav-more");
  assert.ok(moreBtns.length >= 1, "Project header hover ⋯ button rendered");
  moreBtns[0].click();
  assert.ok(s1.bodyEl.querySelectorAll("#project-context-menu").length >= 1, "Clicking proj-nav-more opens project context menu");
  assert.ok(s1.collectText(s1.bodyEl.querySelectorAll("#project-context-menu")[0]).includes("重命名文件夹"), "Project menu offers rename");
  s1.fireDoc("pointerdown", { target: get("outside-click-anchor") });

  const pill = get("rail-active-pill");
  assert.ok(s1.projectTree.children.includes(pill), "rail-active-pill is hosted inside project-tree");
  if (s1.projectTree.querySelector(".project-group.is-collapsed")) {
    s1.projectTree.querySelector(".project-group-head").click();
  }
  const activeNav = s1.projectTree.querySelectorAll(".task-nav-item").find((el) => el.classList.contains("is-active"));
  assert.ok(activeNav, "Active task nav item marked is-active");
  assert.ok(pill.classList.contains("is-visible"), "rail-active-pill visible for active task in expanded project");
  assert.ok(pill.style.getPropertyValue("transform").includes("translate3d(0,"), "rail-active-pill uses GPU translate3d");
  s1.projectTree.querySelector(".project-group-head").click();
  assert.ok(!pill.classList.contains("is-visible"), "rail-active-pill hides when active project group is collapsed");
  s1.projectTree.querySelector(".project-group-head").click();
  assert.ok(pill.classList.contains("is-visible"), "rail-active-pill reappears when project re-expanded");

  // 3. Pulse strip shows real executing file and line deltas
  const pulse = get("v5-pulse-wrap");
  assert.strictEqual(pulse.hidden, false, "Pulse strip visible while task is running");
  assert.ok(s1.collectText(pulse).includes("window/kimi_vendor/index.html"), "Pulse shows executing file path");
  assert.ok(s1.collectText(pulse).includes("+42") && s1.collectText(pulse).includes("3"), "Pulse shows line insertions/deletions");

  // 4. GPU board thumb + direction-aware WAAPI fade on view switch
  const diffTab = s1.boardBtns.find((b) => b.dataset.boardView === "diff");
  const animsBefore = s1.animLog.length;
  diffTab.click();
  assert.strictEqual(get("todos-diff-view").hidden, false, "Diff view shown after clicking 改动 tab");
  assert.strictEqual(get("todos-columns").hidden, true, "Kanban columns hidden after switching to 改动");
  assert.ok(get("board-seg-thumb").classList.contains("is-ready"), "Board seg thumb positioned and visible");
  assert.ok(get("board-seg-thumb").style.getPropertyValue("transform").includes("scaleX("), "Board seg thumb uses GPU transform");
  assert.ok(s1.animLog.length > animsBefore, "Directional WAAPI fade played on board view switch");

  // 5. Layer 2 tasks segment via bottom entry
  get("v5-tasks-entry").click();
  assert.strictEqual(get("v5-layer2-sheet").hidden, false, "Layer 2 sheet opens");
  assert.strictEqual(get("v5-tab-tasks").getAttribute("aria-selected"), "true", "任务管理 tab selected");
  for (const p of ["team", "cache", "connect", "system"]) assert.strictEqual(get("v5-pane-" + p).hidden, true, p + " pane hidden");
  assert.strictEqual(get("v5-pane-tasks").hidden, false, "tasks pane visible");
  assert.strictEqual(get("workbench-archive-drawer").hidden, false, "Real archive drawer hosted & visible in tasks pane");
  assert.strictEqual(get("workbench-approvals-drawer").hidden, false, "Real approvals drawer visible in tasks pane");
  assert.ok(s1.collectText(get("archive-drawer-body")).includes("旧版归档任务"), "Archived tasks collected into 历史与归档 panel");
  assert.ok(s1.collectText(get("v5-tasks-active-list")).includes("界面重构"), "Active tasks list shows active task");
  assert.ok(!s1.collectText(get("v5-tasks-active-list")).includes("旧版归档任务"), "Active tasks list excludes archived tasks");
  assert.ok(s1.collectText(get("approvals-history-list")).includes("测试审批记录") || s1.fetchUrls.some((u) => u.includes("/api/approvals/history")), "Real approval history loader called");

  // 6. Layer 0 onboarding: auto-opened on first entry with zero ready hosts -> select & confirm
  assert.strictEqual(get("v5-onboard-modal").hidden, false, "Onboarding auto-opens when zero hosts are ready");
  const firstSwitches = get("v5-onboard-list").querySelectorAll(".v5-switch");
  assert.ok(firstSwitches.length >= 2, "Onboarding renders real host list rows");
  firstSwitches[0].click();
  assert.strictEqual(get("v5-onboard-confirm").disabled, false, "Confirm enabled once a host is selected");
  get("v5-onboard-confirm").click();
  assert.strictEqual(get("v5-onboard-modal").hidden, true, "Onboarding confirm closes modal");
  assert.ok((s1.lsData.get("teamup_v5_pinned_roles") || "").length > 2, "Onboarding selection persisted");
  assert.strictEqual(s1.lsData.get("teamup_v5_onboard_seen"), "1", "Onboarding seen flag persisted");

  // 7. 缓存 button keeps name and opens Layer 2 用量与缓存 directly
  get("stage-cache-meter").click();
  assert.strictEqual(get("v5-layer2-sheet").hidden, false, "缓存 click opens Layer 2 sheet");
  assert.strictEqual(get("v5-tab-cache").getAttribute("aria-selected"), "true", "用量与缓存 segment selected");
  assert.strictEqual(get("v5-pane-cache").hidden, false, "cache pane visible");
  assert.strictEqual(get("workbench-analytics-drawer").hidden, false, "Real analytics drawer visible in cache segment");
  assert.strictEqual(s1.collectText(get("stage-cache-meter")).includes("缓存"), true, "缓存 label preserved verbatim");
  assert.ok(s1.fetchUrls.some((u) => u.includes("/api/telemetry/summary")), "Analytics summary fetched for cache ledger");

  // 8. Switch to team segment -> sessions + quota + manual onboarding
  get("v5-settings-entry").click();
  assert.strictEqual(get("v5-tab-team").getAttribute("aria-selected"), "true", "team segment selected");
  assert.strictEqual(get("workbench-sessions-drawer").hidden, false, "Members panel visible in team segment");
  assert.strictEqual(get("quota-view").hidden, false, "Real quota stats panel visible in team segment");

  get("v5-reopen-onboard-btn").click();
  assert.strictEqual(get("v5-onboard-modal").hidden, false, "重新引导 manually reopens Layer 0 onboarding");
  const onboardSwitches = get("v5-onboard-list").querySelectorAll(".v5-switch");
  assert.ok(onboardSwitches.length >= 2, "Onboarding list stays populated on re-open");
  get("v5-onboard-later").click();
  assert.strictEqual(get("v5-onboard-modal").hidden, true, "稍后设置 closes manually opened onboarding");

  // 9. Reduced motion switch toggles aria-checked and body class
  const rmBtn = get("v5-reduced-motion-toggle");
  rmBtn.click();
  assert.strictEqual(rmBtn.getAttribute("aria-checked"), "true", "减弱动效 switch turns on");
  assert.ok(s1.bodyEl.classList.contains("v5-reduced-motion"), "Body reduced-motion class applied");
  rmBtn.click();
  assert.strictEqual(rmBtn.getAttribute("aria-checked"), "false", "减弱动效 switch turns back off");
  assert.ok(!s1.bodyEl.classList.contains("v5-reduced-motion"), "Body reduced-motion class removed");

  // 10. IME isComposing / keyCode===229 protection
  const draftMsg = get("draft-message");
  draftMsg.value = "中文输入法正在组词";
  draftMsg.dispatch("keydown", { key: "Enter", isComposing: true, keyCode: 229 });
  assert.strictEqual(s1.submitRequests, 0, "Composing Enter must NOT submit");
  draftMsg.dispatch("keydown", { key: "Enter", isComposing: false, keyCode: 229 });
  assert.strictEqual(s1.submitRequests, 0, "keyCode 229 Enter must NOT submit");
  draftMsg.dispatch("keydown", { key: "Enter", isComposing: false, keyCode: 13 });
  assert.strictEqual(s1.submitRequests, 1, "Normal Enter submits form");

  // 11. Legacy sidebar buttons route through Layer 2; glass-sheen pointermove micro-glow
  get("v5-layer2-close").click();
  assert.strictEqual(get("v5-layer2-sheet").hidden, true, "Close button closes Layer 2");
  get("rail-sessions").click();
  assert.strictEqual(get("v5-layer2-sheet").hidden, false, "Legacy rail-sessions opens Layer 2");
  assert.strictEqual(get("v5-tab-team").getAttribute("aria-selected"), "true", "Legacy rail-sessions proxies to team tab");
  get("v5-layer2-close").click();

  s1.fireDoc("pointermove", { target: s1.byId.get("v5-tasks-active-card") || get("v5-tasks-active-card"), clientX: 50, clientY: 45 });
  const sheen = get("v5-tasks-active-card");
  assert.ok(sheen.style.getPropertyValue("--mx").endsWith("px"), "glass-sheen pointermove sets --mx");

  // connect segment: real LAN box hosted in connect slot + real feishu status from ops capabilities
  get("v5-tab-connect").click();
  assert.strictEqual(get("v5-tab-connect").getAttribute("aria-selected"), "true", "手机与飞书 tab selected");
  assert.strictEqual(get("v5-pane-connect").hidden, false, "connect pane visible");
  assert.ok(get("v5-slot-lan").children.includes(get("ops-lan-access-box")), "Real LAN QR/PIN box mounted inside connect slot");
  assert.ok(s1.collectText(get("v5-feishu-body")).includes("已连接"), "Feishu card renders real connected status from ops payload");

  // system segment: ops self-check + rebind drawer, LAN box not duplicated, diag rendered
  get("v5-tab-system").click();
  assert.strictEqual(get("v5-tab-system").getAttribute("aria-selected"), "true", "系统 tab selected");
  assert.strictEqual(get("workbench-ops-drawer").hidden, false, "Real ops drawer (自检与受控换绑) visible in system segment");
  assert.ok(!get("workbench-ops-drawer").querySelector("#ops-lan-access-box") || !get("workbench-ops-drawer").children.includes(get("ops-lan-access-box")), "LAN box not duplicated inside system pane");
  assert.ok(s1.collectText(get("v5-diag-body")).includes("dep-v085-test"), "Layer 3 diagnostics populated from real deployment data");
  get("v5-layer2-close").click();

  // Legacy quota button opens Layer 2 team segment and keeps splitPane hidden while active
  get("nav-quota-btn").click();
  assert.strictEqual(get("v5-layer2-sheet").hidden, false, "Legacy nav-quota-btn routes into Layer 2");
  assert.strictEqual(get("v5-tab-team").getAttribute("aria-selected"), "true", "Legacy quota routes to team tab with 额度统计");
  assert.strictEqual(get("quota-view").hidden, false, "quota-view visible in team segment");
  get("quota-back-btn").click();
  assert.strictEqual(get("v5-layer2-sheet").hidden, true, "quota-back-btn returns from Layer 2 to task workspace");
  assert.strictEqual(get("todos-split").hidden, false, "Main split workspace restored after leaving quota view");

  // 12. Scenario 2: manual choice memory preserved + ready hosts skip auto onboarding
  const s2 = boot({
    storage: { teamup_v4_tier: "auto" },
    snapshot: { ok: true, online: true, approvalPolicy: "auto", task: null, agents: [] },
    opsHosts: { codex: { status: "ready" }, kimicode: { status: "missing" } },
    catalogHosts: [
      { id: "codex", label: "Codex", status: "ready", enabled: true, configured: true },
      { id: "kimicode", label: "Kimi Code", status: "missing", enabled: true, configured: false },
    ],
  });
  vm.runInContext(s2.src, s2.ctx, { filename: "workbench.js" });
  await s2.settle(12);
  assert.strictEqual(s2.getEl("approval-tier").value, "auto", "User manual auto tier memory preserved over default turbo");
  assert.strictEqual(s2.getEl("v5-onboard-modal").hidden, true, "Onboarding must NOT auto-open when at least one host is ready");
  assert.strictEqual(s2.getEl("v5-hub-status").hidden, false, "Hub readiness status visible when known");
  assert.strictEqual(s2.getEl("v5-hub-status").textContent, "1 可用", "Hub readiness count computed dynamically from real hosts");

  console.log("V085_VM_ALL_OK");
}

run().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-", str(VENDOR / "workbench.js")],
            input=script,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"VM test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("V085_VM_ALL_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
