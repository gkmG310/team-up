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
        cls.html = cls.html_bytes.decode("utf-8")
        cls.css = cls.css_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")

    def test_pure_lf(self) -> None:
        for raw in (self.html_bytes, self.css_bytes, self.js_bytes):
            self.assertNotIn(b"\r", raw, "workbench i18n files must be pure LF")

    def test_index_loads_i18n_and_keeps_strict_csp(self) -> None:
        self.assertIn('<script defer src="i18n.js"></script>', self.html)
        i18n_pos = self.html.index('<script defer src="i18n.js"></script>')
        win_status_pos = self.html.index('<script defer src="window-status.js"></script>')
        self.assertLess(i18n_pos, win_status_pos)
        live_html = self.html.replace(
            '<script defer src="window-status.js"></script>',
            '<script defer src="workbench.js"></script>',
        )
        self.assertLess(
            live_html.index('<script defer src="i18n.js"></script>'),
            live_html.index('<script defer src="workbench.js"></script>'),
        )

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

    def test_locale_card_and_switch_buttons(self) -> None:
        pane_pos = self.html.index('id="v5-pane-system"')
        motion_pos = self.html.index('id="v5-motion-card"')
        card_pos = self.html.index('id="v5-locale-card"')
        pane_end = self.html.index('id="v5-diag-details"')
        self.assertLess(pane_pos, card_pos)
        self.assertLess(card_pos, pane_end)
        self.assertLess(abs(card_pos - motion_pos), 1200)

        seg_pos = self.html.index('id="v5-locale-seg"')
        self.assertGreater(seg_pos, card_pos)
        seg_block = self.html[seg_pos : seg_pos + 700]
        self.assertIn('data-set-locale="zh"', seg_block)
        self.assertIn('data-set-locale="en"', seg_block)
        self.assertIn("界面语言", self.html[card_pos - 120 : card_pos + 300])
        self.assertIn("中文", seg_block)
        self.assertIn("English", seg_block)

    def test_styles_cover_locale_seg(self) -> None:
        self.assertIn("#v5-locale-seg", self.css)
        self.assertIn("v5-locale-btn", self.css)
        self.assertIn("is-active", self.css)

    def test_i18n_js_source_safety(self) -> None:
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

    def test_dictionary_coverage_and_regex_templates(self) -> None:
        zh_map = _extract_js_object(self.js, "var ZH_TO_EN =")
        self.assertGreaterEqual(len(zh_map), 180)
        for zh in REQUIRED_ZH:
            self.assertIn(zh, zh_map, f"missing exact ZH_TO_EN entry: {zh}")
            self.assertIsInstance(zh_map[zh], str)
            self.assertTrue(zh_map[zh].strip(), f"empty EN translation for {zh}")

        rules = _extract_rule_pairs(self.js, "var ZH_EN_RULES =")
        self.assertGreaterEqual(len(rules), 10)
        compiled = []
        for pat, repl in rules:
            compiled.append((re.compile(pat), repl))

        def render(text: str) -> str:
            for rx, repl in compiled:
                if rx.search(text):
                    py_repl = re.sub(r"\$(\d+)", r"\\g<\1>", repl)
                    return rx.sub(py_repl, text)
            return zh_map.get(text, text)

        self.assertEqual(render("12 可用"), "12 ready")
        self.assertEqual(render("已交回 3/8 · 进行中 4"), "Delivered 3/8 · Active 4")
        self.assertEqual(render("缓存 gpt-5 覆盖 40/60"), "Cache gpt-5 · 40/60")
        self.assertEqual(
            render("动态任务池 · 已领 3/10 · 绿灯 2 · 进行中 1"),
            "Pool · Claimed 3/10 · Passed 2 · Active 1",
        )
        self.assertEqual(render("项目（7）"), "Projects (7)")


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
function makeEl(tag) {
  const attrs = {};
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    nodeName: tag.toUpperCase(),
    childNodes: [],
    parentNode: null,
    className: "",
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

  const docListeners = {};
  const document = {
    nodeType: 9,
    readyState: "complete",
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
    console, setTimeout, clearTimeout, Promise, WeakMap, RegExp, Object, Array, String,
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
  return { sandbox, document, html, body, store, observers, docListeners };
}

(async () => {
  // Default Chinese environment keeps zh.
  {
    const env = runEnv("", null, "zh-CN");
    assert.strictEqual(env.sandbox.TeamUpI18n.getLocale(), "zh");
    assert.strictEqual(env.html.lang, "zh-CN");
    assert.strictEqual(env.body.dataset.locale, "zh");
  }
  // navigator en* detection and URL priority.
  assert.strictEqual(runEnv("", null, "en-US").sandbox.TeamUpI18n.getLocale(), "en");
  assert.strictEqual(runEnv("", "zh", "en-US").sandbox.TeamUpI18n.getLocale(), "zh");
  assert.strictEqual(runEnv("?lang=en", "zh", "zh-CN").sandbox.TeamUpI18n.getLocale(), "en");
  assert.strictEqual(runEnv("?lang=zh", "en", "en-US").sandbox.TeamUpI18n.getLocale(), "zh");

  const env = runEnv("", null, "zh-CN");
  const api = env.sandbox.TeamUpI18n;
  assert.ok(Object.keys(api.ZH_TO_EN).length >= 180);
  assert.strictEqual(api.translateText("新建会话"), "New Session");
  assert.strictEqual(api.translateText("已交回 3/8 · 进行中 4"), "Delivered 3/8 · Active 4");

  const btn = makeEl("button");
  btn.setAttribute("data-set-locale", "en");
  btn.setAttribute("data-i18n-skip", "");
  env.body.appendChild(btn);

  const wrap = makeEl("div");
  env.body.appendChild(wrap);
  const label = makeEl("button");
  label.setAttribute("title", "查看改动");
  label.setAttribute("aria-label", "代码改动与审查");
  label.setAttribute("placeholder", "搜索项目或会话...");
  const t1 = makeText("新建会话");
  label.appendChild(t1);
  wrap.appendChild(label);

  const code = makeEl("code");
  code.appendChild(makeText("新建会话"));
  wrap.appendChild(code);
  const diff = makeEl("div");
  diff.className = "diff-code";
  diff.appendChild(makeText("新建会话"));
  wrap.appendChild(diff);
  const skipped = makeEl("span");
  skipped.setAttribute("data-i18n-skip", "");
  skipped.appendChild(makeText("新建会话"));
  wrap.appendChild(skipped);

  api.setLocale("en");
  assert.strictEqual(env.store["teamup_locale"], "en");
  assert.strictEqual(env.html.lang, "en");
  assert.strictEqual(env.body.dataset.locale, "en");
  assert.strictEqual(t1.nodeValue, "New Session");
  assert.strictEqual(label.getAttribute("title"), "View Changes");
  assert.strictEqual(label.getAttribute("aria-label"), "Code Changes & Review");
  assert.strictEqual(label.getAttribute("placeholder"), "Search projects or sessions...");
  assert.strictEqual(label.getAttribute("data-i18n-orig-title"), "查看改动");
  assert.strictEqual(code.childNodes[0].nodeValue, "新建会话");
  assert.strictEqual(diff.childNodes[0].nodeValue, "新建会话");
  assert.strictEqual(skipped.childNodes[0].nodeValue, "新建会话");
  assert.strictEqual(btn.classList.contains("is-active"), true);

  // Dynamic DOM node picked up by MutationObserver in microtask batch.
  const dyn = makeEl("span");
  dyn.appendChild(makeText("准备就绪"));
  wrap.appendChild(dyn);
  const obs = env.observers[0];
  assert.strictEqual(obs.active, true);
  obs.cb([{ type: "childList", target: wrap, addedNodes: [dyn] }]);
  assert.strictEqual(dyn.childNodes[0].nodeValue, "准备就绪");
  await new Promise((r) => setTimeout(r, 20));
  assert.strictEqual(dyn.childNodes[0].nodeValue, "Ready");

  api.setLocale("zh");
  assert.strictEqual(env.store["teamup_locale"], "zh");
  assert.strictEqual(env.html.lang, "zh-CN");
  assert.strictEqual(env.body.dataset.locale, "zh");
  assert.strictEqual(t1.nodeValue, "新建会话");
  assert.strictEqual(label.getAttribute("title"), "查看改动");
  assert.strictEqual(label.getAttribute("aria-label"), "代码改动与审查");
  assert.strictEqual(label.getAttribute("placeholder"), "搜索项目或会话...");
  assert.strictEqual(label.getAttribute("data-i18n-orig-title"), null);
  assert.strictEqual(dyn.childNodes[0].nodeValue, "准备就绪");
  assert.strictEqual(obs.active, false);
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
