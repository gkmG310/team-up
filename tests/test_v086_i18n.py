from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "window" / "kimi_vendor"

REQUIRED_ZH = [
    "新建会话", "搜索项目或会话...", "项目", "任务管理", "工作台设置", "我的空间",
    "历史与归档", "默认项目", "新任务", "重命名文件夹", "归档文件夹", "删除文件夹",
    "已归档项目",
    "今天，想和团队做点什么？", "输入目标或 @成员，主控会按复杂度自动路由或先只读讨论",
    "@成员",
    "准备就绪", "看简报", "分工", "重命名", "代码改动", "技术会诊", "调研", "尽量自动",
    "自动", "严格", "各端模型", "待你确认", "实时流", "终止任务", "查看改动",
    "重新发起终验",
    "说下想做什么，主控会按复杂度自动规划分工（说「先讨论」可先只读探讨）...",
    "成果", "看板", "甘特图", "改动", "深色", "浅色", "全屏", "全部", "桌面", "CLI",
    "待开始", "进行中", "待确认", "暂无派工", "暂无待开始分工", "暂无进行中任务",
    "暂无待确认事项", "拍板", "执行", "复核", "验收", "缓存", "代码改动与审查",
    "独立审查", "多视角委员会", "审查通过", "发起只读审查", "绿灯通过", "看改动",
    "已完成", "执行中", "待验收", "需要你确认", "查看详情", "稍后再说", "验收并合入代码",
    "返回", "成员与额度", "用量与缓存", "任务管理", "手机与飞书", "系统", "刷新",
    "重新引导", "进行中的任务", "新建项目", "已归档项目", "暂无已归档项目", "恢复",
    "删除", "归档", "取消归档", "审批历史记录", "手机扫码访问", "飞书通知", "减弱动效",
    "界面语言", "运行信息与排障", "正在连接工作台…",
    # Wave 3 P1-6 high-visibility additions
    "暂无", "覆盖 0/0", "无可计算", "未知", "汇总", "漏报", "我",
    "后续任务的执行方式", "额度统计", "实时统计", "使用与断点分析",
    "7 天", "30 天", "重置基线", "恢复全量", "复制报告",
    "当前没有进行中的任务", "已批准（含已使用）", "已拒绝", "已过期", "已失效",
    "重载生效", "网卡地址", "复制地址", "生成新 PIN", "已连接手机", "踢掉全部手机",
    "连接状态", "已关闭", "运行状态自检", "发起受控管理变更（需桌面确认窗批准）",
    "申请切换主控", "申请会话换绑", "注销远端", "方案对比", "比稿汇总", "待系统确认",
    "对话", "返回对话", "改动对比", "并排", "统一", "分工摘要", "去系统确认窗批准",
    "工作区路径", "默认分支（可选）", "只读概览", "展开详情",
    "在线 · 最后成功", "离线 · 缓存最后成功",
]


def _extract_js_object(src: str, decl: str) -> dict[str, str]:
    start = src.index(decl)
    open_idx = src.index("{", start)
    close_idx = src.index("};", open_idx)
    body = src[open_idx + 1 : close_idx]
    pairs = re.findall(r'("(?:\\.|[^"\\])*")\s*:\s*("(?:\\.|[^"\\])*")', body)
    return {json.loads(k): json.loads(v) for k, v in pairs}


def _extract_rule_pairs(src: str, decl: str) -> list[tuple[str, str]]:
    start = src.index(decl)
    open_idx = src.index("[", start)
    close_idx = src.index("\n  ];", open_idx)
    body = src[open_idx:close_idx]
    pairs = re.findall(
        r'\[\s*("(?:\\.|[^"\\])*")\s*,\s*("(?:\\.|[^"\\])*")\s*\]', body
    )
    return [(json.loads(p), json.loads(r)) for p, r in pairs]


class TestV086I18nContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = (VENDOR / "index.html").read_bytes()
        cls.css_bytes = (VENDOR / "styles.css").read_bytes()
        cls.js_bytes = (VENDOR / "i18n.js").read_bytes()
        cls.sw_bytes = (VENDOR / "sw.js").read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.css = cls.css_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")
        cls.sw = cls.sw_bytes.decode("utf-8")

    def test_pure_lf(self) -> None:
        for name, raw in (
            ("index.html", self.html_bytes),
            ("styles.css", self.css_bytes),
            ("i18n.js", self.js_bytes),
            ("sw.js", self.sw_bytes),
            ("test_v086_i18n.py", Path(__file__).read_bytes()),
        ):
            self.assertNotIn(b"\r", raw, f"{name} must be pure LF")

    def test_index_loads_i18n_keeps_strict_csp_and_mention_chip(self) -> None:
        self.assertIn('<script defer src="i18n.js"></script>', self.html)
        i18n_pos = self.html.index('<script defer src="i18n.js"></script>')
        win_status_pos = self.html.index('<script defer src="window-status.js"></script>')
        self.assertLess(i18n_pos, win_status_pos)

        # Welcome subtitle uses .u1-mention-chip instead of <code> so @成员 is translatable
        self.assertIn('<span class="u1-mention-chip">@成员</span>', self.html)
        self.assertNotIn("<code>@成员</code>", self.html)

        csp = re.search(
            r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', self.html
        )
        self.assertIsNotNone(csp)
        policy = csp.group(1)
        self.assertIn("script-src 'self'", policy)
        self.assertIn("style-src 'self'", policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertNotIn("unsafe-eval", policy)

        self.assertNotIn("<style", self.html.lower())
        self.assertIsNone(re.search(r"\sstyle\s*=", self.html, re.I))
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", self.html, re.I))
        for tag in re.findall(r"<script\b[^>]*>", self.html, re.I):
            self.assertIn("src=", tag)
        for body in re.findall(r"<script\b[^>]*>(.*?)</script>", self.html, re.S | re.I):
            self.assertEqual(body.strip(), "")

    def test_locale_card_and_select_six_locales(self) -> None:
        pane_pos = self.html.index('id="v5-pane-system"')
        motion_pos = self.html.index('id="v5-motion-card"')
        card_pos = self.html.index('id="v5-locale-card"')
        pane_end = self.html.index('id="v5-diag-details"')
        self.assertLess(pane_pos, card_pos)
        self.assertLess(card_pos, pane_end)
        self.assertLess(abs(card_pos - motion_pos), 1200)

        select_pos = self.html.index('id="v5-locale-select"')
        self.assertGreater(select_pos, card_pos)
        select_tag_end = self.html.index(">", select_pos)
        select_tag = self.html[select_pos - 100 : select_tag_end + 1]
        self.assertIn('class="approval-tier-select v5-locale-select"', select_tag)
        self.assertIn('aria-label="界面语言"', select_tag)
        self.assertNotIn("v5-locale-seg", self.html)
        select_block = self.html[select_pos : self.html.index("</select>", select_pos)]
        for value, native in (
            ("zh-CN", "简体中文"),
            ("en", "English"),
            ("ja", "日本語"),
            ("ko", "한국어"),
            ("es", "Español"),
            ("de", "Deutsch"),
        ):
            self.assertIn(f'<option value="{value}"', select_block)
            self.assertIn(native, select_block)
        self.assertIn("界面语言", self.html[card_pos - 120 : card_pos + 300])

    def test_styles_cover_mention_chip_dark_contrast_reduced_motion_and_mobile(self) -> None:
        self.assertIn(".u1-mention-chip", self.css)
        self.assertIn("#v5-locale-seg", self.css)
        self.assertIn("v5-locale-btn", self.css)
        self.assertIn('[data-theme="dark"] #v5-locale-seg .v5-locale-btn.is-active', self.css)
        self.assertIn("body.v5-reduced-motion .v5-locale-btn", self.css)
        mobile_block = self.css[self.css.index("@media (max-width: 860px)") :]
        self.assertRegex(
            mobile_block,
            r"#v5-locale-seg\s+\.v5-locale-btn\s*\{[^}]*min-height:\s*(?:3[6-9]|[4-9]\d)px",
        )

    def test_sw_caches_i18n_js_and_bumps_cache_name(self) -> None:
        self.assertIn('"/i18n.js"', self.sw)
        for code in ("zh-CN", "en", "ja", "ko", "es", "de"):
            self.assertIn(f'"/locales/{code}.js"', self.sw)
        self.assertNotIn("teamup-static-shell-v084-r2", self.sw)
        self.assertRegex(self.sw, r'const CACHE_NAME\s*=\s*"teamup-static-shell-v09\d+-r\d+"')

    def test_i18n_js_source_safety_and_p0_p1_p2_structure(self) -> None:
        for forbidden in (
            "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
            "eval", "new Function", "Function(", ".style", "style.cssText",
            'setAttribute("style"', "setAttribute('style'",
        ):
            self.assertNotIn(forbidden, self.js, f"forbidden token: {forbidden}")

        self.assertIn("window.TeamUpI18n", self.js)
        for key in ("getLocale", "setLocale", "translateText", "applyDom", "ZH_TO_EN"):
            self.assertRegex(self.js, rf"\b{key}\b")
        self.assertIn("WeakMap", self.js)
        self.assertIn("data-i18n-orig-", self.js)
        self.assertIn("MutationObserver", self.js)
        self.assertIn("teamup_locale", self.js)
        self.assertIn("navigator", self.js)

        # P0-1: hasSkippedAncestor always walks up to document.body (no stopAt parameter)
        self.assertIn("function hasSkippedAncestor(node)", self.js)
        self.assertIn("while (p && p !== document.body)", self.js)
        self.assertNotIn("hasSkippedAncestor(node, root)", self.js)

        # P0-2: removeAttribute / val === null cleans cache and never writes literal "null"
        self.assertRegex(
            self.js,
            r"if\s*\(\s*val\s*===\s*null\s*\)\s*\{[^}]*removeAttr\(el,\s*cacheName\)[^}]*delete\s+store\[attr\][^}]*continue;",
        )

        # P1-3: user content skip list
        self.assertIn("TEXTAREA: true", self.js)
        self.assertIn("contenteditable", self.js)
        for token in (
            "chat-user-bubble",
            "chat-text",
            "chat-task-title",
            "task-nav-label",
            "project-group-name",
            "project-folder-name",
            "kanban-card-title",
            "diff-code",
            "diff-line",
        ):
            self.assertIn(token, self.js, f"missing skip protection for {token}")

        # P1-5: dispatch resize event on setLocale
        self.assertIn('typeof Event === "function"', self.js)
        self.assertIn('new Event("resize")', self.js)
        self.assertIn("dispatchEvent", self.js)

        # P1-6: document.title translation & restoration
        self.assertIn("document.title", self.js)
        self.assertIn("syncDocumentTitle", self.js)

        # P2-7/9: Set batching, attribute-only flush, try/finally observer safety
        self.assertIn("new Set()", self.js)
        self.assertIn("pendingAttrNodes", self.js)
        self.assertNotIn("pendingNodes.indexOf", self.js)
        self.assertGreaterEqual(self.js.count("finally {"), 2)

    def test_dictionary_coverage_and_no_duplicate_regex_rules(self) -> None:
        zh_map = _extract_js_object(self.js, "var ZH_TO_EN =")
        self.assertGreaterEqual(len(zh_map), 230)
        for zh in REQUIRED_ZH:
            self.assertIn(zh, zh_map, f"missing exact ZH_TO_EN entry: {zh}")
            self.assertIsInstance(zh_map[zh], str)
            self.assertTrue(zh_map[zh].strip(), f"empty EN translation for {zh}")

        rules = _extract_rule_pairs(self.js, "var ZH_EN_RULES =")
        self.assertGreaterEqual(len(rules), 15)

        patterns = [pat for pat, _ in rules]
        self.assertEqual(
            len(patterns),
            len(set(patterns)),
            f"duplicate regex rules found: {[p for p in patterns if patterns.count(p) > 1]}",
        )

        compiled = [(re.compile(pat), repl) for pat, repl in rules]

        def render(text: str) -> str:
            if text in zh_map:
                return zh_map[text]
            for rx, repl in compiled:
                if rx.search(text):
                    py_repl = re.sub(r"\$(\d+)", r"\\g<\1>", repl)
                    return rx.sub(py_repl, text)
            return text

        self.assertEqual(render("12 可用"), "12 ready")
        self.assertEqual(render("已交回 3/8 · 进行中 4"), "Delivered 3/8 · Active 4")
        self.assertEqual(render("已交回 3/8"), "Delivered 3/8")
        self.assertEqual(render("已交回 3/8 · 受阻 2"), "Delivered 3/8 · Blocked 2")
        self.assertEqual(render("· 受阻 2"), "· Blocked 2")
        self.assertEqual(render("覆盖 12/20"), "Coverage 12/20")
        self.assertEqual(render("缓存 gpt-5 覆盖 40/60"), "Cache gpt-5 · 40/60")
        self.assertEqual(
            render("动态任务池 · 已领 3/10 · 绿灯 2 · 进行中 1"),
            "Pool · Claimed 3/10 · Passed 2 · Active 1",
        )
        self.assertEqual(render("项目（7）"), "Projects (7)")
        self.assertEqual(render("7 端当前绑定映射"), "7-Agent Binding Map")


@unittest.skipUnless(shutil.which("node"), "node runtime not installed")
class TestV086I18nRuntime(unittest.TestCase):
    def test_node_dom_switch_roundtrip_and_observer(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeText(value) {
  return { nodeType: 3, nodeValue: value, parentNode: null };
}
function makeEl(tag, opts) {
  const attrs = {};
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    nodeName: tag.toUpperCase(),
    id: (opts && opts.id) || "",
    childNodes: [],
    parentNode: null,
    className: (opts && opts.className) || "",
    dataset: {},
    classList: {
      contains(c) { return el.className.split(/\s+/).indexOf(c) !== -1; },
      toggle(c, force) {
        const set = new Set(el.className.split(/\s+/).filter(Boolean));
        if (force) set.add(c); else set.delete(c);
        el.className = Array.from(set).join(" ");
      }
    },
    appendChild(child) {
      child.parentNode = el;
      el.childNodes.push(child);
      return child;
    },
    getAttribute(n) { return Object.prototype.hasOwnProperty.call(attrs, n) ? attrs[n] : null; },
    setAttribute(n, v) { attrs[n] = String(v); },
    removeAttribute(n) { delete attrs[n]; },
    hasAttribute(n) { return Object.prototype.hasOwnProperty.call(attrs, n); }
  };
  return el;
}

function runEnv(search, stored, navLang) {
  const html = makeEl("html");
  const body = makeEl("body");
  html.appendChild(body);
  const store = {};
  if (stored !== null) store["teamup_locale"] = stored;
  const observers = [];
  function MutationObserver(cb) {
    this.cb = cb;
    this.active = false;
    observers.push(this);
  }
  MutationObserver.prototype.observe = function () { this.active = true; };
  MutationObserver.prototype.disconnect = function () { this.active = false; };

  let resizeCount = 0;
  function FakeEvent(type) { this.type = type; }

  const docListeners = {};
  const document = {
    nodeType: 9,
    readyState: "complete",
    title: "Team up · 工作台",
    documentElement: html,
    body,
    addEventListener(type, fn) { (docListeners[type] = docListeners[type] || []).push(fn); },
    querySelectorAll(sel) {
      const out = [];
      (function walk(n) {
        if (n.nodeType === 1 && n.getAttribute("data-set-locale") !== null) out.push(n);
        (n.childNodes || []).forEach(walk);
      })(body);
      return sel.indexOf("data-set-locale") !== -1 ? out : [];
    }
  };
  const sandbox = {
    console, setTimeout, clearTimeout, Promise, WeakMap, Set, RegExp, Object, Array, String,
    Event: FakeEvent,
    dispatchEvent(ev) { if (ev && ev.type === "resize") resizeCount += 1; },
    document,
    navigator: { language: navLang },
    MutationObserver,
    queueMicrotask: (fn) => Promise.resolve().then(fn)
  };
  sandbox.window = sandbox;
  sandbox.location = { search };
  sandbox.localStorage = {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); }
  };
  vm.runInNewContext(fs.readFileSync(process.argv[1], "utf8"), sandbox, { filename: "i18n.js" });
  return { sandbox, document, html, body, store, observers, docListeners, getResizeCount: () => resizeCount };
}

(async () => {
  const env = runEnv("", null, "zh-CN");
  const api = env.sandbox.TeamUpI18n;

  const wrap = makeEl("div");
  env.body.appendChild(wrap);
  const label = makeEl("button");
  label.setAttribute("title", "查看改动");
  label.appendChild(makeText("新建会话"));
  wrap.appendChild(label);

  // User content containers must stay untouched
  const userBubble = makeEl("div", { className: "chat-user-bubble" });
  userBubble.appendChild(makeText("新建会话"));
  wrap.appendChild(userBubble);

  const taskTitle = makeEl("h2", { id: "chat-task-title" });
  taskTitle.appendChild(makeText("新任务"));
  wrap.appendChild(taskTitle);

  const code = makeEl("code");
  wrap.appendChild(code);

  api.setLocale("en");
  assert.strictEqual(env.document.title, "Team Up · Workbench");
  assert.strictEqual(env.getResizeCount(), 1);
  assert.strictEqual(label.childNodes[0].nodeValue, "New Session");
  assert.strictEqual(label.getAttribute("title"), "View Changes");
  assert.strictEqual(userBubble.childNodes[0].nodeValue, "新建会话");
  assert.strictEqual(taskTitle.childNodes[0].nodeValue, "新任务");

  // P0-1: dynamic node inserted inside <code> must NOT be translated
  const dynInsideCode = makeEl("span");
  dynInsideCode.appendChild(makeText("准备就绪"));
  code.appendChild(dynInsideCode);
  const obs = env.observers[0];
  obs.cb([{ type: "childList", target: code, addedNodes: [dynInsideCode] }]);
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(dynInsideCode.childNodes[0].nodeValue, "准备就绪");

  // P0-2: removeAttribute must clear data-i18n-orig-* and never write literal "null"
  label.removeAttribute("title");
  obs.cb([{ type: "attributes", target: label, attributeName: "title" }]);
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(label.getAttribute("title"), null);
  assert.strictEqual(label.getAttribute("data-i18n-orig-title"), null);

  api.setLocale("zh");
  assert.strictEqual(env.document.title, "Team up · 工作台");
  assert.strictEqual(env.getResizeCount(), 2);
  console.log("I18N_NODE_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
        proc = subprocess.run(
            ["node", "-e", script, str(VENDOR / "i18n.js")],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("I18N_NODE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
