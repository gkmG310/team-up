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
        absent_block = load_fn[load_fn.index("if (!activeIds.has(existing.id))"):]
        self.assertIn("existing.folderDeleted = true;", absent_block[:220])
        self.assertIn("existing.archived = false;", absent_block[:220])
        self.assertIn("existing.collapsed = true;", absent_block[:220])
        self.assertIn("activeProj.archived || activeProj.folderDeleted", load_fn)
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


if __name__ == "__main__":
    unittest.main()
