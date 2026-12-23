"""v0.8.5 project archive UI contracts and behavior tests.

Covers:
- index.html structure and strict CSP purity (zero inline script/style/handler, pure LF).
- Project context menu order: rename, archive, separator, delete (danger).
- Sidebar tree hides archived projects and never spills archived project tasks into
  the outer ungrouped list.
- Archived projects card renders project rows with restore/delete actions and empty state.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "window" / "kimi_vendor"


def _extract_js_function(src: str, signature: str) -> str:
    start = src.index(signature)
    brace = src.index(") {", start) + 2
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


class TestV085ProjectArchiveStructure(unittest.TestCase):
    def setUp(self) -> None:
        self.html_bytes = (VENDOR / "index.html").read_bytes()
        self.css_bytes = (VENDOR / "styles.css").read_bytes()
        self.js_bytes = (VENDOR / "workbench.js").read_bytes()
        self.html = self.html_bytes.decode("utf-8")
        self.css = self.css_bytes.decode("utf-8")
        self.js = self.js_bytes.decode("utf-8")

    def test_index_structure_csp_and_pure_lf(self) -> None:
        for raw in (self.html_bytes, self.css_bytes, self.js_bytes):
            self.assertNotIn(b"\r", raw, "archive UI files must use pure LF")

        csp = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', self.html)
        self.assertIsNotNone(csp)
        policy = csp.group(1)
        self.assertIn("script-src 'self'", policy)
        self.assertIn("style-src 'self'", policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertNotIn("unsafe-eval", policy)

        self.assertNotIn("<style", self.html.lower())
        self.assertIsNone(re.search(r"\sstyle\s*=", self.html, re.I))
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", self.html, re.I))
        for body in re.findall(r"<script\b[^>]*>(.*?)</script>", self.html, re.S | re.I):
            self.assertEqual(body.strip(), "")
        for tag in re.findall(r"<script\b[^>]*>", self.html, re.I):
            self.assertIn("src=", tag)

        self.assertNotIn("innerHTML", self.js)
        self.assertNotIn("insertAdjacentHTML", self.js)
        self.assertNotIn("document.write", self.js)

        active_pos = self.html.index('id="v5-tasks-active-card"')
        archived_pos = self.html.index('id="v5-archived-projects-card"')
        archive_slot_pos = self.html.index('id="v5-slot-archive"')
        pane_start = self.html.index('id="v5-pane-tasks"')
        pane_end = self.html.index('id="v5-pane-connect"')
        self.assertLess(pane_start, active_pos)
        self.assertLess(active_pos, archived_pos)
        self.assertLess(archived_pos, archive_slot_pos)
        self.assertLess(archive_slot_pos, pane_end)

        card = self.html[archived_pos - 60 : archive_slot_pos]
        self.assertIn('<div class="v5-card glass-sheen" id="v5-archived-projects-card">', card)
        self.assertIn('<h3 class="v5-card-title">已归档项目</h3>', card)
        self.assertIn('id="v5-archived-projects-count"', card)
        self.assertIn('<div class="v5-tasks-list" id="v5-archived-projects-list"></div>', card)
        self.assertNotIn("style=", card, "archived projects card must not use inline styles")

        self.assertIn("#v5-archived-projects-card", self.css)
        self.assertIn("#v5-tasks-active-card", self.css)
        self.assertIn(".v5-card-count", self.css)

    def test_context_menu_has_three_actions_in_order(self) -> None:
        ctx_fn = _extract_js_function(self.js, "function openProjectContextMenu(")
        for label in ("重命名文件夹", "归档文件夹", "删除文件夹"):
            self.assertIn(label, ctx_fn)
        rename_pos = ctx_fn.index("重命名文件夹")
        archive_pos = ctx_fn.index("归档文件夹")
        section_pos = ctx_fn.index("task-ctx-section")
        delete_pos = ctx_fn.index("删除文件夹")
        self.assertLess(rename_pos, archive_pos)
        self.assertLess(archive_pos, section_pos)
        self.assertLess(section_pos, delete_pos)
        self.assertIn("task-ctx-item is-danger", ctx_fn[delete_pos - 80 : delete_pos + 40])
        self.assertIn("archiveProjectFolder(proj)", ctx_fn)
        self.assertIn("deleteProjectFolder(proj)", ctx_fn)

    def test_archive_restore_delete_and_load_projects_contracts(self) -> None:
        self.assertIn("const activeProjectArchiveActions = new Set();", self.js)

        load_fn = _extract_js_function(self.js, "async function loadProjects()")
        self.assertIn('apiJson("/api/projects?include_archived=1"', load_fn)
        self.assertNotIn('apiJson("/api/projects"', load_fn)
        self.assertIn("existing.folderDeleted = Boolean(raw.deleted);", load_fn)
        self.assertIn("existing.archived = Boolean(raw.archived);", load_fn)
        self.assertIn("folderDeleted: Boolean(raw.deleted),", load_fn)
        self.assertIn("archived: Boolean(raw.archived),", load_fn)
        absent_block = load_fn[load_fn.index("if (!activeIds.has(existing.id)"):]
        self.assertIn("existing.folderDeleted = true;", absent_block[:260])
        self.assertIn("existing.archived = false;", absent_block[:260])
        self.assertIn("existing.collapsed = true;", absent_block[:260])
        self.assertIn("activeProj.archived && !activeProj.folderDeleted", load_fn)
        self.assertNotIn("activeProj.archived || activeProj.folderDeleted", load_fn)
        self.assertIn("!curTask?.archived", load_fn)
        self.assertIn("!p.folderDeleted && !p.archived", load_fn)

        archive_fn = _extract_js_function(self.js, "async function archiveProjectFolder(")
        self.assertIn('apiJson("/api/projects/archive"', archive_fn)
        self.assertIn("activeProjectArchiveActions.add(proj.id);", archive_fn)
        self.assertIn("activeProjectArchiveActions.delete(proj.id);", archive_fn)
        self.assertIn("proj.archived = true;", archive_fn)
        self.assertIn("proj.collapsed = true;", archive_fn)
        self.assertIn("activeProjectId === proj.id", archive_fn)
        self.assertIn("findNextVisibleProject()", archive_fn)
        self.assertIn("已归档文件夹，可在「任务管理」中恢复", archive_fn)
        self.assertIn("project_has_active_tasks", archive_fn)
        self.assertIn("该项目仍有进行中任务，暂不可归档", archive_fn)

        unarchive_fn = _extract_js_function(self.js, "async function unarchiveProjectFolder(")
        self.assertIn('apiJson("/api/projects/unarchive"', unarchive_fn)
        self.assertIn("activeProjectArchiveActions.add(proj.id);", unarchive_fn)
        self.assertIn("activeProjectArchiveActions.delete(proj.id);", unarchive_fn)
        self.assertIn("proj.archived = false;", unarchive_fn)
        self.assertIn("已恢复项目文件夹", unarchive_fn)

        delete_fn = _extract_js_function(self.js, "async function deleteProjectFolder(")
        self.assertIn("proj.folderDeleted = true;", delete_fn)
        self.assertIn("proj.archived = false;", delete_fn)
        self.assertIn("proj.collapsed = true;", delete_fn)
        self.assertIn("project_has_active_tasks", delete_fn)
        self.assertIn("该项目仍有进行中任务，暂不可删除", delete_fn)

        tree_fn = _extract_js_function(self.js, "function renderSidebarTree() {")
        self.assertIn(".filter((p) => !p.folderDeleted && !p.archived)", tree_fn)
        self.assertIn("if (!proj.folderDeleted || proj.archived) continue;", tree_fn)
        self.assertIn("renderV5ArchivedProjectsList();", tree_fn)

        active_list_fn = _extract_js_function(self.js, "function renderV5TasksActiveList() {")
        self.assertIn("if (proj.folderDeleted || proj.archived) continue;", active_list_fn)
        counts_fn = _extract_js_function(self.js, "function syncV5RailCounts() {")
        self.assertIn("else if (!proj.archived) activeCount += 1;", counts_fn)

        open_layer2_fn = self.js[self.js.index("function openV5Layer2("):self.js.index("\n  function closeV5Layer2")]
        tasks_branch = open_layer2_fn[open_layer2_fn.index('nextTab === "tasks"'):]
        self.assertIn("renderV5TasksActiveList();", tasks_branch[:260])
        self.assertIn("renderV5ArchivedProjectsList();", tasks_branch[:260])

    def test_render_v5_archived_projects_list_contracts(self) -> None:
        fn = _extract_js_function(self.js, "function renderV5ArchivedProjectsList() {")
        self.assertIn(".filter((proj) => proj.archived && !proj.folderDeleted)", fn)
        self.assertIn("projectActivityTs(b) - projectActivityTs(a)", fn)
        self.assertIn("v5-archived-projects-list", fn)
        self.assertIn("v5-archived-projects-count", fn)
        self.assertIn("暂无已归档项目", fn)
        self.assertIn('node("button", "恢复"', fn)
        self.assertIn('node("button", "删除"', fn)
        self.assertIn("unarchiveProjectFolder(proj)", fn)
        self.assertIn("deleteProjectFolder(proj)", fn)
        self.assertIn("个会话", fn)
        self.assertIn("workspacePath", fn)

    def test_archived_list_rendering_and_sidebar_hiding_behavior(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not available")

        funcs = {
            "renderSidebarTree": _extract_js_function(self.js, "function renderSidebarTree() {"),
            "renderV5ArchivedProjectsList": _extract_js_function(self.js, "function renderV5ArchivedProjectsList() {"),
        }
        script = r"""
const funcs = JSON.parse(process.env.ARCHIVE_UI_FUNCS);
const assert = require("assert");

function makeEl(tag, text, className) {
  const el = {
    tag,
    textContent: text == null ? "" : String(text),
    className: className || "",
    children: [],
    listeners: {},
    attrs: {},
    type: "",
    disabled: false,
    title: "",
    style: {},
    append(...nodes) {
      for (const n of nodes) {
        if (n === null || n === undefined) continue;
        if (typeof n === "object") n.parentNode = el;
        el.children.push(n);
      }
    },
    replaceChildren(...nodes) {
      el.children = [];
      el.append(...nodes);
    },
    addEventListener(type, fn) {
      (el.listeners[type] = el.listeners[type] || []).push(fn);
    },
    setAttribute(k, v) { el.attrs[k] = String(v); },
    click() {
      for (const fn of (el.listeners.click || []).slice()) fn({ preventDefault() {}, stopPropagation() {} });
    },
  };
  return el;
}

function collectText(el) {
  if (!el) return "";
  if (typeof el === "string") return el;
  return (el.textContent || "") + " " + (el.children || []).map(collectText).join(" ");
}

function run(projectsInput) {
  const projects = projectsInput;
  const listEl = makeEl("div", "", "v5-tasks-list");
  const countEl = makeEl("span", "0", "v5-card-count");
  const treeEl = makeEl("div", "", "project-tree");
  const dom = {
    "v5-archived-projects-list": listEl,
    "v5-archived-projects-count": countEl,
    "project-tree": treeEl,
  };
  const calls = { unarchive: [], delete: [] };

  const factory = new Function(
    "document", "projects", "node", "projectTree", "activeProjectArchiveActions",
    "unarchiveProjectFolder", "deleteProjectFolder",
    `
      let pendingProject = "";
      let sidebarSearchQuery = "";
      let activeProjectId = "proj-a";
      let activeView = "task";
      let v5Layer2Open = false;
      let v5Layer2Tab = "team";
      function loadPendingDrafts() {}
      function displayTaskTitle(task) { return task.title || task.id || ""; }
      function svgIcon() { return node("svg", "", "icon"); }
      function buildTaskNavRow(proj, task) { return node("div", proj.name + "｜" + task.title, "task-nav-row"); }
      function ensureV5RailActivePill() { return null; }
      function positionV5RailActivePill() {}
      function renderArchiveDrawer() {}
      function renderV5TasksActiveList() {}
      function syncV5RailCounts() {}
      function projectActivityTs(proj) {
        return Math.max(Number(proj.createdAt || 0), ...(proj.tasks || []).map((t) => Number(t.lastActivityAt || 0)));
      }
      function taskActivityTs(task) { return Number(task.lastActivityAt || 0); }
      function selectTask() {}
      function createTaskInProject() {}
      const realRenderArchived = (function () {
        ${funcs.renderV5ArchivedProjectsList}
        return renderV5ArchivedProjectsList;
      })();
      function renderV5ArchivedProjectsList() {
        globalThis.__archivedRenderCount = (globalThis.__archivedRenderCount || 0) + 1;
        return realRenderArchived();
      }
      ${funcs.renderSidebarTree}
      return {
        renderSidebarTree,
        renderV5ArchivedProjectsList: realRenderArchived,
        setProjects(next) { projects.length = 0; projects.push(...next); },
      };
    `
  );

  const ctrl = factory(
    { getElementById(id) { return dom[id] || null; } },
    projects,
    (tag, text, cls) => makeEl(tag, text, cls),
    treeEl,
    new Set(),
    (proj) => { calls.unarchive.push(proj.id); },
    (proj) => { calls.delete.push(proj.id); },
  );
  return { ctrl, listEl, countEl, treeEl, calls };
}

const initialProjects = [
  { id: "proj-a", name: "活跃项目", workspacePath: "/w/a", folderDeleted: false, archived: false, collapsed: false,
    tasks: [{ id: "t1", title: "活跃任务", archived: false, lastActivityAt: 100 }] },
  { id: "proj-b", name: "归档项目", workspacePath: "/w/b", folderDeleted: false, archived: true, collapsed: false,
    tasks: [{ id: "t2", title: "归档项目内的任务", archived: false, lastActivityAt: 300 }] },
  { id: "proj-c", name: "已删项目", workspacePath: "/w/c", folderDeleted: true, archived: false, collapsed: true,
    tasks: [{ id: "t3", title: "外层保留任务", archived: false, lastActivityAt: 200 }] },
  { id: "proj-d", name: "已删归档项目", workspacePath: "/w/d", folderDeleted: true, archived: true, collapsed: true,
    tasks: [{ id: "t4", title: "双重隐藏任务", archived: false, lastActivityAt: 400 }] },
  { id: "proj-e", name: "较旧归档", workspacePath: "/w/e", folderDeleted: false, archived: true, collapsed: true,
    tasks: [{ id: "t5", title: "旧归档任务", archived: true, lastActivityAt: 50 }] },
];

const env = run(initialProjects.map((p) => ({ ...p, tasks: p.tasks.map((t) => ({ ...t })) })));

// Sidebar tree: archived projects hidden, archived project tasks never fall to outer list.
env.ctrl.renderSidebarTree();
const treeText = collectText(env.treeEl);
assert.ok(treeText.includes("活跃项目"), "active project visible in sidebar");
assert.ok(treeText.includes("活跃任务"), "active task visible in sidebar");
assert.ok(treeText.includes("已删项目"), "deleted project visible as outer group header");
assert.ok(treeText.includes("外层保留任务"), "deleted project task preserved in outer ungrouped list");
assert.ok(!treeText.includes("归档项目"), "archived project hidden from sidebar");
assert.ok(!treeText.includes("归档项目内的任务"), "archived project task must not leak to sidebar outer list");
assert.ok(!treeText.includes("较旧归档"), "older archived project hidden from sidebar");
assert.ok(!treeText.includes("已删归档项目") && !treeText.includes("双重隐藏任务"), "deleted+archived project hidden from outer list");
assert.ok(globalThis.__archivedRenderCount >= 1, "renderSidebarTree refreshes archived projects list");

// Archived projects card: sorted by recent activity, count badge, meta and actions.
assert.strictEqual(env.countEl.textContent, "2", "archived count badge matches listed projects");
assert.strictEqual(env.listEl.children.length, 2, "only archived non-deleted projects rendered");
const firstRow = env.listEl.children[0];
const secondRow = env.listEl.children[1];
assert.ok(collectText(firstRow).includes("归档项目"), "most recently active archived project first");
assert.ok(collectText(secondRow).includes("较旧归档"), "older archived project second");
const meta = collectText(firstRow);
assert.ok(meta.includes("/w/b"), "archived row shows workspace path");
assert.ok(meta.includes("1 个会话"), "archived row shows session count");
const actions = firstRow.children[1];
assert.strictEqual(actions.children.length, 2, "each archived row has two actions");
assert.strictEqual(actions.children[0].textContent, "恢复", "restore button label");
assert.strictEqual(actions.children[1].textContent, "删除", "delete button label");
actions.children[0].click();
actions.children[1].click();
assert.deepStrictEqual(env.calls.unarchive, ["proj-b"], "restore button invokes unarchiveProjectFolder");
assert.deepStrictEqual(env.calls.delete, ["proj-b"], "delete button invokes deleteProjectFolder");

// Empty state.
env.ctrl.setProjects([{ id: "proj-a", name: "活跃项目", workspacePath: "/w/a", folderDeleted: false, archived: false, collapsed: false, tasks: [] }]);
env.ctrl.renderV5ArchivedProjectsList();
assert.strictEqual(env.countEl.textContent, "0", "empty archived count is zero");
assert.strictEqual(env.listEl.children.length, 1);
assert.strictEqual(env.listEl.children[0].textContent, "暂无已归档项目");

console.log("ARCHIVE_UI_VM_OK");
"""
        proc = subprocess.run(
            [node_bin, "-e", script],
            env={**os.environ, "ARCHIVE_UI_FUNCS": json.dumps(funcs)},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("ARCHIVE_UI_VM_OK", proc.stdout)

    def test_archive_fix_contracts(self) -> None:
        task_ctx = _extract_js_function(self.js, "function openTaskContextMenu(")
        self.assertIn("!p.folderDeleted && !p.archived && p.id !== proj.id", task_ctx)

        proj_ctx = _extract_js_function(self.js, "function openProjectContextMenu(")
        self.assertIn('if (proj.id !== "proj-default") {', proj_ctx)
        self.assertIn("menu.offsetHeight || 136", proj_ctx)

        find_proj = _extract_js_function(self.js, "function findActiveProject()")
        self.assertIn("projects.find((p) => !p.folderDeleted && !p.archived)", find_proj)
        read_only = _extract_js_function(self.js, "function isReadOnlyTask(")
        self.assertIn("proj?.archived === true", read_only)

        create_fn = _extract_js_function(self.js, "function createTaskInProject(")
        self.assertIn("proj?.archived", create_fn)
        self.assertIn("findNextVisibleProject()", create_fn)
        self.assertIn("当前项目已归档，请先恢复或新建项目", create_fn)
        self.assertIn("return null;", create_fn)

        self.assertIn("let projectManageSeq = 0;", self.js)
        for sig, endpoint in (
            ("async function archiveProjectFolder(", "/api/projects/archive"),
            ("async function unarchiveProjectFolder(", "/api/projects/unarchive"),
            ("async function deleteProjectFolder(", "/api/projects/delete"),
        ):
            fn = _extract_js_function(self.js, sig)
            self.assertIn("projectManageSeq += 1;", fn)
            self.assertLess(fn.index("projectManageSeq += 1;"), fn.index(endpoint))

        load_fn = _extract_js_function(self.js, "async function loadProjects()")
        self.assertIn("const projSeqBefore = projectManageSeq;", load_fn)
        self.assertLess(load_fn.index("const projSeqBefore = projectManageSeq;"), load_fn.index("apiJson("))
        self.assertIn("projSeqBefore === projectManageSeq && !activeProjectArchiveActions.has(existing.id)", load_fn)
        self.assertIn("!activeProj.folderDeleted", load_fn)
        self.assertIn('activeView === "task"', load_fn)

        reset_fn = _extract_js_function(self.js, "function resetToEmptyProjectState(")
        for needle in (
            "saveActiveTaskEphemeralState();",
            'activeTaskId = "";',
            'focusedRole = "";',
            "clearDiff();",
            'restoreActiveTaskEphemeralState("");',
            "syncComposerModeForTask(null);",
            "renderReviewResults();",
        ):
            self.assertIn(needle, reset_fn)
        self.assertIn("resetToEmptyProjectState(", load_fn)

        drawer_fn = _extract_js_function(self.js, "function renderArchiveDrawer()")
        self.assertIn("!project.folderDeleted", drawer_fn)
        self.assertIn('action === "unarchive"', drawer_fn)
        self.assertIn("所属项目已归档，请先恢复该项目", drawer_fn)
        self.assertIn("（项目已归档）", drawer_fn)
        counts_fn = _extract_js_function(self.js, "function syncV5RailCounts() {")
        self.assertIn("if (proj.folderDeleted) continue;", counts_fn)

    def test_menus_create_task_and_archive_drawer_behavior(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not available")

        funcs = {
            "openTaskContextMenu": _extract_js_function(self.js, "function openTaskContextMenu("),
            "openProjectContextMenu": _extract_js_function(self.js, "function openProjectContextMenu("),
            "createTaskInProject": _extract_js_function(self.js, "function createTaskInProject("),
            "buildDraftTask": _extract_js_function(self.js, "function buildDraftTask("),
            "findNextVisibleProject": _extract_js_function(self.js, "function findNextVisibleProject("),
            "findActiveProject": _extract_js_function(self.js, "function findActiveProject("),
            "isReadOnlyTask": _extract_js_function(self.js, "function isReadOnlyTask("),
            "renderArchiveDrawer": _extract_js_function(self.js, "function renderArchiveDrawer("),
            "syncV5RailCounts": _extract_js_function(self.js, "function syncV5RailCounts() {"),
        }
        script = r"""
const funcs = JSON.parse(process.env.ARCHIVE_FIX_FUNCS);
const assert = require("assert");

function makeEl(tag, text, className) {
  return {
    tag,
    textContent: text == null ? "" : String(text),
    className: className || "",
    children: [],
    listeners: {},
    attrs: {},
    type: "",
    disabled: false,
    title: "",
    style: {},
    offsetHeight: 0,
    append(...nodes) { for (const n of nodes) { if (n != null) this.children.push(n); } },
    replaceChildren(...nodes) { this.children = []; this.append(...nodes); },
    addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    focus() { this.focused = (this.focused || 0) + 1; },
    click() { for (const fn of (this.listeners.click || []).slice()) fn({ preventDefault() {}, stopPropagation() {} }); },
  };
}

// 1. Context menus: move targets exclude archived; default project only offers rename.
{
  const appended = [];
  const host = { append(n) { appended.push(n); } };
  const documentMock = { querySelector() { return host; }, body: host, addEventListener() {} };
  const windowMock = { innerWidth: 1280, innerHeight: 800, addEventListener() {} };
  const menuProjects = [
    { id: "proj-default", name: "默认项目", archived: false, folderDeleted: false, tasks: [] },
    { id: "proj-a", name: "项目A", archived: false, folderDeleted: false, tasks: [] },
    { id: "proj-arch", name: "已归档B", archived: true, folderDeleted: false, tasks: [] },
    { id: "proj-del", name: "已删C", archived: false, folderDeleted: true, tasks: [] },
    { id: "proj-d", name: "项目D", archived: false, folderDeleted: false, tasks: [] },
  ];
  const menuFactory = new Function("document", "window", "projects", "node", `
    let taskContextMenuEl = null;
    function closeTaskContextMenu() { taskContextMenuEl = null; }
    function isProtectedActiveLiveTask() { return false; }
    function isPrimaryLiveSnapshotTask() { return false; }
    function manageTaskSession() {}
    function openTaskRename() {}
    function openProjectRename() {}
    function archiveProjectFolder() {}
    function deleteProjectFolder() {}
    function readHistoricalTaskStatus() { return Promise.resolve(false); }
  ` + funcs.openTaskContextMenu + "\n" + funcs.openProjectContextMenu + `
    return { openTaskContextMenu, openProjectContextMenu };
  `);
  const m = menuFactory(documentMock, windowMock, menuProjects, makeEl);
  m.openTaskContextMenu(menuProjects[4], { id: "t-d", archived: false }, 20, 30);
  const taskMenu = appended.pop();
  const taskLabels = taskMenu.children.map((c) => c.textContent);
  assert.ok(taskLabels.includes("项目A") && taskLabels.includes("移动到项目"), "active sibling offered as move target");
  assert.ok(!taskLabels.includes("已归档B"), "archived project must not be a move target");
  assert.ok(!taskLabels.includes("已删C"), "deleted folder must not be a move target");

  m.openProjectContextMenu(menuProjects[0], 20, 799);
  const defMenu = appended.pop();
  assert.deepStrictEqual(defMenu.children.map((c) => c.textContent), ["重命名文件夹"]);
  assert.strictEqual(defMenu.style.top, "656px", "default menu fallback estH uses 136");

  m.openProjectContextMenu(menuProjects[1], 20, 20);
  const normalMenu = appended.pop();
  assert.deepStrictEqual(normalMenu.children.map((c) => c.textContent), ["重命名文件夹", "归档文件夹", "", "删除文件夹"]);
}

// 2. createTaskInProject archived redirect/block, findActiveProject fallback, isReadOnlyTask.
{
  const projects = [
    { id: "p-arch", name: "归档项目", archived: true, folderDeleted: false, collapsed: false, createdAt: 30, tasks: [{ id: "ta", title: "A", archived: false, events: [] }] },
    { id: "p-del", name: "已删项目", archived: false, folderDeleted: true, collapsed: true, createdAt: 40, tasks: [] },
    { id: "p-live", name: "活跃项目", archived: false, folderDeleted: false, collapsed: false, createdAt: 10, tasks: [] },
    { id: "p-live2", name: "活跃项目2", archived: false, folderDeleted: false, collapsed: false, createdAt: 20, tasks: [] },
  ];
  const toasts = [];
  const message = makeEl("textarea");
  const createFactory = new Function("projects", "message", "toasts", "initialActiveId", `
    let activeProjectId = initialActiveId;
    let activeTaskId = "ta";
    let sidebarSearchQuery = "";
    let taskCounter = 0;
    function getV5PreferredRoles() { return []; }
    function projectActivityTs(p) { return Number(p.createdAt) || 0; }
    function selectTask(pid, tid) { activeProjectId = pid; activeTaskId = tid; }
    function showToast(msg, kind) { toasts.push({ msg, kind }); }
    function findActiveTask() { const p = findActiveProject(); return p?.tasks[0] || null; }
  ` + funcs.findNextVisibleProject + "\n" + funcs.findActiveProject + "\n" + funcs.isReadOnlyTask + "\n"
    + funcs.buildDraftTask + "\n" + funcs.createTaskInProject + `
    return {
      createTaskInProject, findActiveProject, isReadOnlyTask,
      state() { return { activeProjectId, activeTaskId }; },
    };
  `);
  const c = createFactory(projects, message, toasts, "p-arch");
  const archTask = projects[0].tasks[0];
  assert.strictEqual(c.isReadOnlyTask(archTask), true, "task inside archived project is read-only");
  assert.strictEqual(c.isReadOnlyTask(projects[2].tasks[0] || { projectId: "p-live" }), false, "active project normal task is writable");
  const created = c.createTaskInProject("p-arch");
  assert.ok(created && created.projectId === "p-live2", "creating in archived project redirects to next visible project");
  assert.strictEqual(projects[0].tasks.length, 1, "no draft secretly created in archived project");
  assert.strictEqual(c.state().activeProjectId, "p-live2");

  const missingProj = createFactory(projects, message, toasts, "missing-id");
  assert.strictEqual(missingProj.findActiveProject().id, "p-live", "fallback prefers first non-deleted non-archived project, not projects[0]");

  for (const p of projects) p.archived = true;
  const beforeCount = projects[0].tasks.length;
  const blocked = c.createTaskInProject("p-arch");
  assert.strictEqual(blocked, null, "no visible project returns null");
  assert.strictEqual(projects[0].tasks.length, beforeCount);
  assert.strictEqual(toasts[toasts.length - 1].msg, "当前项目已归档，请先恢复或新建项目");
}

// 3. Archive drawer disables unarchive for archived project and matches rail count filter.
{
  const projects = [
    { id: "pa", name: "活跃项目", archived: false, folderDeleted: false, tasks: [{ id: "t1", title: "任务1", archived: true }] },
    { id: "pb", name: "归档项目", archived: true, folderDeleted: false, tasks: [{ id: "t2", title: "任务2", archived: true }] },
    { id: "pd", name: "已删项目", archived: false, folderDeleted: true, tasks: [{ id: "t3", title: "任务3", archived: true }, { id: "t4", title: "任务4", archived: true }] },
  ];
  const sidebarArchiveCount = makeEl("span", "0");
  const archiveDrawerBody = makeEl("div");
  const countEl = makeEl("span", "0");
  const documentMock = { getElementById() { return countEl; } };
  const drawerCalls = [];
  const drawerFactory = new Function("projects", "document", "sidebarArchiveCount", "archiveDrawerBody", "node", "drawerCalls", `
    let activeDrawer = "archive";
    let v5Layer2Open = false;
    let v5Layer2Tab = "tasks";
    const activeArchiveActions = new Set();
    function displayTaskTitle(t) { return t.title || t.id; }
    function setDrawer() {}
    function selectTask() {}
    function isProtectedActiveLiveTask() { return false; }
    async function manageTaskSession(...args) { drawerCalls.push(args); }
    function syncV5HubStatus() {}
  ` + funcs.renderArchiveDrawer + "\n" + funcs.syncV5RailCounts + `
    return { renderArchiveDrawer, syncV5RailCounts };
  `);
  const d = drawerFactory(projects, documentMock, sidebarArchiveCount, archiveDrawerBody, makeEl, drawerCalls);
  d.renderArchiveDrawer();
  assert.strictEqual(sidebarArchiveCount.textContent, "2", "drawer count skips folderDeleted projects");
  assert.strictEqual(archiveDrawerBody.children.length, 2);
  d.syncV5RailCounts();
  assert.strictEqual(sidebarArchiveCount.textContent, "2", "rail count matches drawer count");

  const cardActive = archiveDrawerBody.children[0];
  const cardArchived = archiveDrawerBody.children[1];
  assert.strictEqual(cardActive.children[1].textContent, "活跃项目");
  assert.strictEqual(cardActive.children[2].children[0].disabled, false, "active project archived task can unarchive");
  assert.strictEqual(cardArchived.children[1].textContent, "归档项目（项目已归档）");
  const unarchBtn = cardArchived.children[2].children[0];
  const delBtn = cardArchived.children[2].children[1];
  assert.strictEqual(unarchBtn.disabled, true);
  assert.strictEqual(unarchBtn.title, "所属项目已归档，请先恢复该项目");
  assert.strictEqual(delBtn.disabled, false);
  unarchBtn.click();
  assert.strictEqual(drawerCalls.length, 0, "disabled unarchive button does not trigger request");
}

console.log("ARCHIVE_FIX_UI_OK");
"""
        proc = subprocess.run(
            [node_bin, "-e", script],
            env={**os.environ, "ARCHIVE_FIX_FUNCS": json.dumps(funcs)},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("ARCHIVE_FIX_UI_OK", proc.stdout)

    def test_load_projects_race_and_switching_behavior(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not available")

        funcs = {
            "loadProjects": _extract_js_function(self.js, "async function loadProjects()"),
            "archiveProjectFolder": _extract_js_function(self.js, "async function archiveProjectFolder("),
            "unarchiveProjectFolder": _extract_js_function(self.js, "async function unarchiveProjectFolder("),
            "findNextVisibleProject": _extract_js_function(self.js, "function findNextVisibleProject("),
            "resetToEmptyProjectState": _extract_js_function(self.js, "function resetToEmptyProjectState("),
        }
        script = r"""
const funcs = JSON.parse(process.env.ARCHIVE_LOAD_FUNCS);
const assert = require("assert");

const prelude = `
  let activeProjectId = "p1";
  let activeTaskId = "t1";
  let activeView = "task";
  let focusedRole = "worker";
  let taskManageSeq = 0;
  let projectManageSeq = 0;
  let apiHandler = null;
  const activeProjectArchiveActions = new Set();
  const remoteAuthEpoch = 0;
  const remoteSessionActive = false;
  const remoteSessionAuthenticated = false;
  const deletedDraftDiscussionIds = new Set();
  const serverTaskStates = new Map();
  const selectCalls = [];
  const viewCalls = [];
  const resetLog = { save: 0, clearDiff: 0, restore: [], composer: [], review: 0 };
  const toasts = [];
  function apiJson(...args) { return apiHandler(...args); }
  function findTaskByRef() { return null; }
  function isProtectedActiveLiveTask() { return false; }
  function applyLiveTerminal() {}
  function cliDraftStatus(s) { return s || "draft"; }
  function parseActivityTs(v) { const n = Number(v); return Number.isFinite(n) ? n : 0; }
  function persistLocalTaskStates() {}
  function projectActivityTs(p) { return Number(p.createdAt) || 0; }
  function taskActivityTs(t) { return Number(t.lastActivityAt) || 0; }
  function setActiveView(v) { viewCalls.push(v); activeView = v; }
  function selectTask(pid, tid) {
    selectCalls.push([pid, tid]);
    activeProjectId = pid;
    activeTaskId = tid;
    if (activeView !== "task") setActiveView("task");
  }
  function saveActiveTaskEphemeralState() { resetLog.save += 1; }
  function clearDiff() { resetLog.clearDiff += 1; }
  function restoreActiveTaskEphemeralState(id) { resetLog.restore.push(id); }
  function syncComposerModeForTask(t) { resetLog.composer.push(t); }
  function renderReviewResults() { resetLog.review += 1; }
  function renderSidebarTree() {}
  function renderActiveWorkspace() {}
  function renderV5ArchivedProjectsList() {}
  function renderV5TasksActiveList() {}
  function syncV5RailCounts() {}
  function showToast(m, k) { toasts.push([m, k]); }
  function findActiveTask() {
    const p = projects.find((item) => item.id === activeProjectId);
    return p?.tasks.find((t) => t.id === activeTaskId) || null;
  }
  function isPrimaryLiveSnapshotTask() { return false; }
  function readHistoricalTaskStatus() { return Promise.resolve(false); }
`;

const suffix = `
  return {
    loadProjects, archiveProjectFolder, unarchiveProjectFolder,
    setApi(fn) { apiHandler = fn; },
    setActive(pid, tid, view) {
      activeProjectId = pid; activeTaskId = tid; activeView = view || "task";
      selectCalls.length = 0; viewCalls.length = 0;
    },
    clearResetLog() {
      resetLog.save = 0; resetLog.clearDiff = 0; resetLog.restore.length = 0;
      resetLog.composer.length = 0; resetLog.review = 0;
    },
    guardProject(id, on) { if (on) activeProjectArchiveActions.add(id); else activeProjectArchiveActions.delete(id); },
    state() {
      return { activeProjectId, activeTaskId, activeView, focusedRole, selectCalls, viewCalls, resetLog, toasts };
    },
  };
`;

function makeCtrl(projects) {
  const factory = new Function("projects", "window", prelude
    + funcs.findNextVisibleProject + "\n"
    + funcs.resetToEmptyProjectState + "\n"
    + funcs.archiveProjectFolder + "\n"
    + funcs.unarchiveProjectFolder + "\n"
    + funcs.loadProjects + "\n" + suffix);
  return factory(projects, { confirm: () => true, setTimeout: (fn) => setTimeout(fn, 0) });
}

(async () => {
  // A. Slow loadProjects must not roll back a project archived after request started.
  const projectsA = [
    { id: "p1", name: "P1", createdAt: 1, archived: false, folderDeleted: false, collapsed: false, tasks: [{ id: "t1", archived: false, lastActivityAt: 10 }] },
    { id: "p2", name: "P2", createdAt: 2, archived: false, folderDeleted: false, collapsed: false, tasks: [{ id: "t2", archived: false, lastActivityAt: 20 }] },
  ];
  const a = makeCtrl(projectsA);
  let resolveGet;
  const slowGet = new Promise((r) => { resolveGet = r; });
  a.setApi(async (url) => {
    if (url.startsWith("/api/projects?")) return slowGet;
    if (url === "/api/projects/archive") return { ok: true, data: { ok: true } };
    throw new Error("unexpected api " + url);
  });
  const pendingLoad = a.loadProjects();
  await a.archiveProjectFolder(projectsA[0]);
  assert.strictEqual(projectsA[0].archived, true);
  assert.strictEqual(a.state().activeProjectId, "p2");
  resolveGet({ ok: true, data: { projects: [
    { project_id: "p1", name: "P1", archived: false, deleted: false },
    { project_id: "p2", name: "P2", archived: false, deleted: false },
  ] } });
  await pendingLoad;
  assert.strictEqual(projectsA[0].archived, true, "projectManageSeq mismatch blocks stale archived rollback");

  // B. activeProjectArchiveActions guard blocks overwrite even without seq change; idle sync resumes after.
  projectsA[1].archived = true;
  a.guardProject("p2", true);
  a.setApi(async () => ({ ok: true, data: { projects: [
    { project_id: "p1", name: "P1", archived: false, deleted: false },
    { project_id: "p2", name: "P2", archived: false, deleted: false },
  ] } }));
  await a.loadProjects();
  assert.strictEqual(projectsA[1].archived, true, "in-flight project action protects flag even at equal seq");
  a.guardProject("p2", false);
  await a.loadProjects();
  assert.strictEqual(projectsA[1].archived, false, "server archived flag syncs once no action is pending");

  // C. folderDeleted outer session is not kicked out.
  projectsA.push({ id: "p-del", name: "已删", createdAt: 0, archived: false, folderDeleted: true, collapsed: true, tasks: [{ id: "t-outer", archived: false }] });
  a.setActive("p-del", "t-outer", "task");
  a.setApi(async () => ({ ok: true, data: { projects: [
    { project_id: "p1", name: "P1", archived: false, deleted: false },
    { project_id: "p2", name: "P2", archived: false, deleted: false },
    { project_id: "p-del", name: "已删", archived: false, deleted: true },
  ] } }));
  await a.loadProjects();
  assert.strictEqual(a.state().activeProjectId, "p-del");
  assert.strictEqual(a.state().activeTaskId, "t-outer");
  assert.strictEqual(a.state().selectCalls.length, 0);
  assert.strictEqual(a.state().viewCalls.length, 0);

  // D. User-opened archived task inside an archived project stays open.
  projectsA[0].archived = true;
  projectsA[0].tasks = [{ id: "t-arch", archived: true, lastActivityAt: 50 }];
  a.setActive("p1", "t-arch", "task");
  a.setApi(async () => ({ ok: true, data: { projects: [
    { project_id: "p1", name: "P1", archived: true, deleted: false },
    { project_id: "p2", name: "P2", archived: false, deleted: false },
    { project_id: "p-del", name: "已删", archived: false, deleted: true },
  ] } }));
  await a.loadProjects();
  assert.strictEqual(a.state().activeProjectId, "p1");
  assert.strictEqual(a.state().activeTaskId, "t-arch");
  assert.strictEqual(a.state().selectCalls.length, 0);

  // E. Switching away in quota view only updates ids, never forces task view.
  projectsA[0].tasks = [{ id: "t-unarch", archived: false, lastActivityAt: 60 }];
  a.setActive("p1", "t-unarch", "quota");
  await a.loadProjects();
  assert.strictEqual(a.state().activeProjectId, "p2");
  assert.strictEqual(a.state().activeTaskId, "t2");
  assert.strictEqual(a.state().activeView, "quota");
  assert.strictEqual(a.state().viewCalls.length, 0, "setActiveView('task') not called in quota view");
  assert.strictEqual(a.state().selectCalls.length, 0, "selectTask not used to force view switch");

  // F. Archive active project -> switch to 0-task project or 0 active projects clears state via helper.
  const projectsF = [
    { id: "pf", name: "F", createdAt: 10, archived: false, folderDeleted: false, collapsed: false, tasks: [{ id: "tf", archived: false, lastActivityAt: 10 }] },
    { id: "p-empty", name: "Empty", createdAt: 99, archived: false, folderDeleted: false, collapsed: false, tasks: [] },
  ];
  const f = makeCtrl(projectsF);
  f.setActive("pf", "tf", "task");
  f.clearResetLog();
  f.setApi(async () => ({ ok: true, data: { ok: true } }));
  await f.archiveProjectFolder(projectsF[0]);
  let st = f.state();
  assert.strictEqual(st.activeProjectId, "p-empty");
  assert.strictEqual(st.activeTaskId, "");
  assert.strictEqual(st.focusedRole, "");
  assert.ok(st.resetLog.save >= 1 && st.resetLog.clearDiff >= 1 && st.resetLog.review >= 1);
  assert.deepStrictEqual(st.resetLog.restore, [""]);
  assert.deepStrictEqual(st.resetLog.composer, [null]);

  const projectsG = [
    { id: "pg", name: "G", createdAt: 10, archived: false, folderDeleted: false, collapsed: false, tasks: [{ id: "tg", archived: false, lastActivityAt: 10 }] },
    { id: "pg2", name: "G2", createdAt: 20, archived: true, folderDeleted: false, collapsed: true, tasks: [{ id: "tg2", archived: false, lastActivityAt: 20 }] },
  ];
  const g = makeCtrl(projectsG);
  g.setActive("pg", "tg", "task");
  g.clearResetLog();
  g.setApi(async () => ({ ok: true, data: { ok: true } }));
  await g.archiveProjectFolder(projectsG[0]);
  st = g.state();
  assert.strictEqual(st.activeProjectId, "");
  assert.strictEqual(st.activeTaskId, "");
  assert.strictEqual(st.focusedRole, "");
  assert.ok(st.resetLog.save >= 1 && st.resetLog.clearDiff >= 1 && st.resetLog.review >= 1);
  assert.deepStrictEqual(st.resetLog.restore, [""]);
  assert.deepStrictEqual(st.resetLog.composer, [null]);

  console.log("ARCHIVE_LOAD_OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(
            [node_bin, "-e", script],
            env={**os.environ, "ARCHIVE_LOAD_FUNCS": json.dumps(funcs)},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("ARCHIVE_LOAD_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
