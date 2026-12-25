"""v0.9.1 UI polish: host-mode initial load, Feishu status humanization, EN translations, SW cache bump."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "window" / "kimi_vendor"
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

EXACT_ZH = [
    "核心服务在线",
    "服务异常",
    "运行正常",
    "已更新只读运行状态（敏感字段已脱敏）",
    "实测与待核验分项",
    "CLI · 已固定 SHA-256",
    "桌面协作端",
    "MCP 看门狗待连接",
    "远程 MCP 协作端",
    "只读诊断",
    "运行态接线与真实来源",
    "配置同步与升级状态",
    "宿主配置同步",
    "版本升级状态",
    "优雅换版重启",
    "CLI 插件注册表",
    "重载 CLI 注册表",
    "可读 Diff",
    "改档通道",
    "对抗评审会",
    "声明式验证钩子",
    "本地断点埋点",
    "配额来源",
    "桌面通知",
    "Worker 会话复用",
    "只读比稿汇总",
    "原生验证隔离",
    "桌面端",
    "Kimi Work 由桌面端托管",
    "正在读取执行方式…",
    "执行方式暂无法读取",
    "已开启",
    "未开启",
    "已保存，需重载生效",
    "正在开启局域网访问…",
    "正在关闭局域网访问…",
    "已开启局域网访问",
    "已关闭局域网访问",
    "更新局域网访问失败",
    "正在生成新 PIN…",
    "已生成新 PIN，仅显示一次",
    "已生成新 PIN",
    "生成新 PIN 失败",
    "正在断开全部手机…",
    "已断开全部手机连接",
    "断开手机连接失败",
    "正在发起重载…",
    "正在重载，等待新进程就绪…",
    "发起重载失败",
    "已复制访问地址",
    "复制失败，请手动复制",
    "读取局域网访问状态失败",
    "当前环境不支持局域网访问",
]

DYNAMIC_ZH = [
    "部署标识：DEPLOY-091",
    "CLI · v1.2.3 · 已固定 SHA-256",
    "远程 MCP 网关在线（监听 2 · 执行中 1）",
    "外部故障 1 · 内部故障 2 · 慢操作 3",
    "指纹 fp-abc123 · 内部 · 4 次",
    "指纹 fp-abc123 · 外部 · 1 次",
    "已同步 5/6 · 漂移 1 · 缺失 0",
    "运行正常（v0.9.0） · 回滚快照就绪",
    "运行正常（v0.9.0）",
    "覆盖 12/20 + 汇总 4 · 漏报 2",
    "覆盖 12/20 · 漏报 2",
    "覆盖 12/20 + 汇总 4",
    "覆盖 12/20",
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


def _render(zh_map: dict[str, str], compiled: list[tuple[re.Pattern[str], str]], text: str) -> str:
    if text in zh_map:
        return zh_map[text]
    for rx, repl in compiled:
        if rx.search(text):
            py_repl = re.sub(r"\$(\d+)", r"\\g<\1>", repl)
            return rx.sub(py_repl, text)
    return text


def _extract_function(src: str, start_marker: str, end_marker: str) -> str:
    start = src.index(start_marker)
    end = src.index(end_marker, start)
    return src[start:end]


class TestV091UiPolishStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.workbench_bytes = (VENDOR / "workbench.js").read_bytes()
        cls.i18n_bytes = (VENDOR / "i18n.js").read_bytes()
        cls.sw_bytes = (VENDOR / "sw.js").read_bytes()
        cls.workbench = cls.workbench_bytes.decode("utf-8")
        cls.i18n = cls.i18n_bytes.decode("utf-8")
        cls.sw = cls.sw_bytes.decode("utf-8")

    def test_pure_lf(self) -> None:
        for name, raw in (
            ("workbench.js", self.workbench_bytes),
            ("i18n.js", self.i18n_bytes),
            ("sw.js", self.sw_bytes),
            ("test_v091_ui_polish.py", Path(__file__).read_bytes()),
        ):
            self.assertNotIn(b"\r", raw, f"{name} must be pure LF")

    def test_sw_cache_name_bumped(self) -> None:
        self.assertRegex(self.sw, r'const CACHE_NAME = "teamup-static-shell-v09\d+-r\d+";')
        self.assertIn('"/locales/ja.js"', self.sw)

    def test_en_translation_coverage_no_cjk_leftover(self) -> None:
        zh_map = _extract_js_object(self.i18n, "var ZH_TO_EN =")
        rules = _extract_rule_pairs(self.i18n, "var ZH_EN_RULES =")
        compiled = [(re.compile(pat), repl) for pat, repl in rules]

        for zh in EXACT_ZH:
            self.assertIn(zh, zh_map, f"missing exact ZH_TO_EN entry: {zh}")
            en = zh_map[zh]
            self.assertTrue(en.strip(), f"empty EN translation for {zh}")
            self.assertIsNone(CJK_RE.search(en), f"CJK leftover in EN translation for {zh}: {en}")

        for sample in DYNAMIC_ZH:
            rendered = _render(zh_map, compiled, sample)
            self.assertNotEqual(rendered, sample, f"no EN translation rule matched: {sample}")
            self.assertIsNone(CJK_RE.search(rendered), f"CJK leftover for {sample}: {rendered}")

        self.assertEqual(_render(zh_map, compiled, "覆盖 12/20"), "Coverage 12/20")
        self.assertEqual(
            _render(zh_map, compiled, "覆盖 12/20 + 汇总 4 · 漏报 2"),
            "Coverage 12/20 + Summary 4 · Unreported 2",
        )
        self.assertEqual(
            _render(zh_map, compiled, "运行正常（v0.9.0） · 回滚快照就绪"),
            "Running normally (v0.9.0) · Rollback snapshot ready",
        )

    def test_feishu_status_suppresses_raw_connected_tokens(self) -> None:
        src = self.workbench
        fn = _extract_function(
            src,
            "  function renderV5FeishuStatus() {",
            "\n  function renderV5Diagnostics() {",
        )
        for token in ("started", "running", "connected", "online", "ok", "ready"):
            self.assertIn(f'{token}: "' if token in ("started", "running", "connected", "online", "ok", "ready") else token, fn)
        self.assertIn("stateLabel === \"已连接\"", fn)
        self.assertIn("Object.hasOwn(humanStateDetails, detailToken)", fn)

    def test_host_modes_loaded_guard(self) -> None:
        src = self.workbench
        self.assertIn("let hostModesLoaded = false;", src)
        self.assertIn("let hostModesLoading = false;", src)
        render_fn = _extract_function(
            src,
            "  function renderHostModeSettings() {",
            "  async function loadHostModes() {",
        )
        self.assertIn("正在读取执行方式…", render_fn)
        self.assertIn("执行方式暂无法读取", render_fn)
        self.assertIn("hostModesLoading || !hostModesLoaded", render_fn)
        self.assertIn("void loadHostModes();", render_fn)
        self.assertIn("!hostModes", render_fn)

        load_fn = _extract_function(
            src,
            "  async function loadHostModes() {",
            "  async function changeHostMode(",
        )
        loading_pos = load_fn.index("hostModesLoading = true;")
        api_pos = load_fn.index('apiJson("/api/hosts/mode")')
        finally_pos = load_fn.index("hostModesLoading = hostModesInFlight > 0;")
        done_pos = load_fn.index("hostModesLoaded = true;")
        self.assertLess(loading_pos, api_pos)
        self.assertLess(api_pos, finally_pos)
        self.assertLess(finally_pos, load_fn.index("if (revision !== hostModeRevision) return;"))
        self.assertLess(load_fn.index("if (revision !== hostModeRevision) return;"), done_pos)

        layer2_fn = _extract_function(
            src,
            "  function openV5Layer2(tab, opts = {}) {",
            "  function closeV5Layer2(opts = {}) {",
        )
        team_pos = layer2_fn.index('if (nextTab === "team") {')
        team_block = layer2_fn[team_pos : team_pos + 300]
        self.assertIn("loadHostModes()", team_block)


@unittest.skipUnless(shutil.which("node"), "node runtime not installed")
class TestV091UiPolishNode(unittest.TestCase):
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
        for name in ("workbench.js", "i18n.js", "sw.js"):
            proc = subprocess.run(
                ["node", "--check", str(VENDOR / name)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{name}: {proc.stderr or proc.stdout}")

    def test_feishu_raw_started_suppressed_runtime(self) -> None:
        fn = _extract_function(
            self.workbench,
            "  function renderV5FeishuStatus() {",
            "\n  function renderV5Diagnostics() {",
        )
        script = """
const assert = require("assert");
function makeNode(tag, text, cls) {
  return {
    tag: tag || "",
    text: text == null ? "" : String(text),
    cls: cls || "",
    children: [],
    dataset: {},
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    setAttribute() {},
  };
}
function node(tag, text, cls) { return makeNode(tag, text, cls); }
function textOf(el) {
  if (el == null) return "";
  if (typeof el === "string") return el;
  return (el.text || "") + (el.children || []).map(textOf).join(" ");
}
const body = makeNode("div", "", "");
const document = { getElementById(id) { return id === "v5-feishu-body" ? body : null; } };
let latestOpsCard = null;
""" + fn + """
function renderWith(fs) {
  latestOpsCard = { capabilities: { feishuBot: fs } };
  renderV5FeishuStatus();
  return textOf(body);
}
const connected = renderWith({
  enabled: true, state: "running", detail: "started",
  configured: true, whitelistConfigured: true,
});
assert(connected.includes("已连接"), "expected connected label: " + connected);
assert(!connected.toLowerCase().includes("started"), "raw started leaked: " + connected);

const mapped = renderWith({
  enabled: true, state: "stopped", detail: "started",
  configured: true, whitelistConfigured: true,
});
assert(mapped.includes("已启动"), "expected human copy for started: " + mapped);
assert(!mapped.toLowerCase().includes("started"), "raw started leaked: " + mapped);

const custom = renderWith({
  enabled: true, state: "running", detail: "custom diagnostic",
  configured: true, whitelistConfigured: true,
});
assert(custom.includes("custom diagnostic"), "custom detail should stay visible: " + custom);
console.log("FEISHU_STATUS_OK");
"""
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("FEISHU_STATUS_OK", proc.stdout)

    def test_host_mode_initial_load_runtime(self) -> None:
        render_fn = _extract_function(
            self.workbench,
            "  function renderHostModeSettings() {",
            "  async function loadHostModes() {",
        )
        load_fn = _extract_function(
            self.workbench,
            "  async function loadHostModes() {",
            "  async function changeHostMode(",
        )
        script = """
const assert = require("assert");
let hostModes = null;
let hostModesLoaded = false;
let hostModesLoading = false;
let hostModesInFlight = 0;
let hostModeRevision = 0;
let changingHostMode = "";
let activeView = "task";
const calls = [];
let resolveFetch = null;
function apiJson(url) {
  calls.push(url);
  return new Promise((resolve) => { resolveFetch = resolve; });
}
function dynamicModeRoles() { return ["codex", "antigravity"]; }
function hostModeFor(role) { return hostModes && hostModes[role] && hostModes[role].mode === "desktop" ? "desktop" : "cli"; }
function humanRoleName(role) { return role; }
function refreshHostOriginBadges() {}
function updateComposerModelUi() {}
function renderKanban() {}
function makeNode(tag, text, cls) {
  return {
    tag: tag || "",
    text: text == null ? "" : String(text),
    cls: cls || "",
    children: [],
    dataset: {},
    append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = items; },
    setAttribute() {},
    addEventListener() {},
  };
}
function node(tag, text, cls) { return makeNode(tag, text, cls); }
const sessionsHostModes = makeNode("div");
const opsHostModes = makeNode("div");
function textOf(el) {
  if (el == null) return "";
  if (typeof el === "string") return el;
  return (el.text || "") + (el.children || []).map(textOf).join(" ");
}
""" + render_fn + "\n" + load_fn + """
(async () => {
  renderHostModeSettings();
  assert.strictEqual(calls.length, 1, "initial render should trigger one host-mode load");
  const pendingText = textOf(sessionsHostModes);
  assert(pendingText.includes("正在读取执行方式…"), "expected loading copy: " + pendingText);
  assert(!pendingText.includes("执行方式暂无法读取"), "unexpected unavailable copy: " + pendingText);

  renderHostModeSettings();
  assert.strictEqual(calls.length, 1, "loading guard must avoid duplicate loads");
  assert.strictEqual(hostModesLoading, true);

  resolveFetch({ ok: true, data: { roles: {
    codex: { mode: "cli", cliReady: true },
    antigravity: { mode: "cli", cliReady: true },
  } } });
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.strictEqual(hostModesLoading, false);
  assert.strictEqual(hostModesLoaded, true);
  const readyText = textOf(sessionsHostModes);
  assert(!readyText.includes("正在读取执行方式…"), "loading copy should clear: " + readyText);
  assert(!readyText.includes("执行方式暂无法读取"), "unavailable copy should clear: " + readyText);

  // Race regression: revision bumped while loadHostModes is in flight must still clear hostModesLoading.
  const loadPromise = loadHostModes();
  assert.strictEqual(hostModesLoading, true);
  hostModeRevision += 1;
  resolveFetch({ ok: true, data: { roles: {} } });
  await loadPromise;
  assert.strictEqual(hostModesLoading, false, "revision bump must not deadlock hostModesLoading");

  // Error regression: HTTP 500 should set hostModesLoaded=true, show unavailable, and not loop.
  hostModes = null;
  const errPromise = loadHostModes();
  resolveFetch({ ok: false, status: 500, data: null });
  await errPromise;
  assert.strictEqual(hostModesLoading, false);
  assert.strictEqual(hostModesLoaded, true);
  const callsAfterErr = calls.length;
  renderHostModeSettings();
  assert.strictEqual(calls.length, callsAfterErr, "500 error must not cause infinite retry loop");
  const errText = textOf(sessionsHostModes);
  assert(errText.includes("执行方式暂无法读取"), "expected unavailable copy after 500: " + errText);
  console.log("HOST_MODE_LOAD_OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("HOST_MODE_LOAD_OK", proc.stdout)

    def test_lan_connected_phones_counter_i18n_roundtrip(self) -> None:
        i18n_src = (VENDOR / "i18n.js").read_text(encoding="utf-8")
        script = f"""
const assert = require("assert");
const vm = require("vm");
function makeText(v, parent) {{
  return {{ nodeType: 3, nodeValue: v, parentNode: parent }};
}}
const countEl = {{ nodeType: 1, tagName: "STRONG", id: "ops-lan-session-count", childNodes: [], getAttribute() {{ return null; }}, setAttribute() {{}}, removeAttribute() {{}} }};
countEl.childNodes.push(makeText("6", countEl));
const spanEl = {{ nodeType: 1, tagName: "SPAN", childNodes: [], getAttribute() {{ return null; }}, setAttribute() {{}}, removeAttribute() {{}} }};
const tPrefix = makeText("已连接手机 ", spanEl);
const tSuffix = makeText(" 台", spanEl);
countEl.parentNode = spanEl;
spanEl.childNodes.push(tPrefix, countEl, tSuffix);
const statusEl = {{ nodeType: 1, tagName: "P", id: "ops-lan-status-msg", childNodes: [], getAttribute() {{ return null; }}, setAttribute() {{}}, removeAttribute() {{}} }};
const tStatus = makeText("已开启", statusEl);
statusEl.childNodes.push(tStatus);
const body = {{ nodeType: 1, tagName: "BODY", dataset: {{}}, childNodes: [spanEl, statusEl], getAttribute() {{ return null; }}, setAttribute() {{}}, removeAttribute() {{}} }};
spanEl.parentNode = body;
statusEl.parentNode = body;
const doc = {{
  readyState: "complete",
  title: "Team up · 工作台",
  body,
  documentElement: {{ lang: "zh-CN", getAttribute() {{ return null; }}, setAttribute() {{}}, removeAttribute() {{}} }},
  querySelectorAll() {{ return []; }},
  addEventListener() {{}},
}};
const sandbox = {{
  window: {{ location: {{ search: "" }}, localStorage: {{ getItem() {{ return "zh"; }}, setItem() {{}} }} }},
  document: doc,
  navigator: {{ language: "zh-CN" }},
  Set, WeakMap, Promise, Event: function Event() {{}},
}};
sandbox.window.window = sandbox.window;
vm.runInNewContext({json.dumps(i18n_src)}, sandbox);
sandbox.window.TeamUpI18n.setLocale("en");
assert.strictEqual(tPrefix.nodeValue + countEl.childNodes[0].nodeValue + tSuffix.nodeValue, "Connected Phones 6");
assert.strictEqual(tStatus.nodeValue, "Enabled");
sandbox.window.TeamUpI18n.setLocale("zh");
assert.strictEqual(tPrefix.nodeValue + countEl.childNodes[0].nodeValue + tSuffix.nodeValue, "已连接手机 6 台");
assert.strictEqual(tStatus.nodeValue, "已开启");
console.log("LAN_I18N_OK");
"""
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("LAN_I18N_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
