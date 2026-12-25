"""v0.9.2 CI gate: 6-language structured i18n engine, standalone locale packs, SW bumps."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "window" / "kimi_vendor"
LOCALES_DIR = VENDOR / "locales"
LOCALE_CODES = ("zh-CN", "en", "ja", "ko", "es", "de")
NATIVE_NAMES = {
    "zh-CN": "简体中文",
    "en": "English",
    "ja": "日本語",
    "ko": "한국어",
    "es": "Español",
    "de": "Deutsch",
}
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
HANGUL_RE = re.compile(r"[\uac00-\ud7af]")
KANA_RE = re.compile(r"[\u3040-\u30ff]")

# v0.9.1 real-device missing-translation report (static samples).
REPORT_STATIC = [
    "当前尚无可对比代码改动",
    "代码卡片在独立 Git worktree 产生改动并交回后，将在此列出涉及成员并开放并排/统一对比。",
    "代码卡片在独立 Git worktree 完成改动并交回后，将在此列出可对比的卡片与成员。",
    "尚未有代码卡片交回改动",
    "尚未有成员交回代码改动",
    "成员在独立 Git worktree 产生改动并交回后，将在此列出并开放并排/统一对比。",
    "进展简报",
    "收起",
    "变化",
    "待拍板",
    "下一步",
    "Kimi 授权已确认，额度读取待确认。",
    "Kimi 授权已完成，额度读取待确认。",
    "授权已完成，额度读取待确认，请稍后刷新。",
    "缓存 暂无",
    "覆盖 0/0",
    "未上报",
    "可查池平均剩余",
    "活跃绑定端",
    "桌面端协作托管",
    "远程 MCP 协作托管",
    "额度由桌面端管理",
    "额度由 Gemini 官方页管理",
    "ChatGPT · 官方订阅",
    "Kimi Official · 官方订阅",
    "备用账号",
    "每周额度",
    "5 小时额度",
    "每月额度",
    "立即续期",
    "换号 / 重新登录",
    "Cockpit 近期本机样本",
    "Gemini 5 小时",
    "Gemini 每周",
    "Claude/GPT 5 小时",
    "Claude/GPT 每周",
    "正在汇总本地行为日志与断点指标…",
    "统计汇总超时，请点击刷新重试。",
    "当前模式未连接统计接口（仅在线工作台服务可用）。",
    "按用途核对",
    "按执行端核对",
    "协作漏斗",
    "产品断点识别",
    "各端宿主稳定性",
    "· 已验收",
    "手机与飞书",
    "正在读取七端只读自检状态…",
    "远端访问配对验证",
    "配对登录",
    "请输入电脑端 Team Up 显示的配对 PIN 完成连接。",
]

# Concrete dynamic samples from the same report (rendered by phrases / rules).
REPORT_DYNAMIC = [
    "v1 · 零模型调用",
    "任务 TASK-1234 验收合入完成",
    "正用于：Kimi Official · Codex",
    "正用于: Kimi Official · Codex",
    "其余 3 个备用账号 · 最高可用 72%",
    "12% · 3 天 4 小时后重置",
    "已加载近 24 小时真实使用数据（本地 SQLite）",
    "已从基线 2026-01-01 起汇总（本地 SQLite）",
    "已交回 3/8 · 进行中 4 · 受阻 1",
    "当前共有 2 张代码卡已交回改动（涉及 3 个成员）",
    "覆盖 12/20 + 汇总 4 · 漏报 2",
    "覆盖 12/20 · 漏报 2",
    "冲突 1 处 · 漏报 2 笔",
    "外部故障 1 · 内部故障 2 · 慢操作 3",
    "已同步 5/6 · 漂移 1 · 缺失 0",
    "运行正常（v0.9.2） · 回滚快照就绪",
    "服务地址：127.0.0.1:8443",
    "进行中任务：3 个",
    "已接入能力：12 项",
    "部署标识：DEPLOY-092",
]

JA_KANA_REQUIRED = [
    "当前尚无可对比代码改动",
    "进展简报",
    "收起",
    "立即续期",
    "换号 / 重新登录",
    "正在汇总本地行为日志与断点指标…",
    "按用途核对",
    "正在读取七端只读自检状态…",
    "配对登录",
    "任务 TASK-1234 验收合入完成",
]

SCANNED_FILES = (
    "index.html",
    "remote-pair.html",
    "workbench.js",
    "app.js",
    "public-projection.js",
    "workbench-catalog.js",
    "remote-pair.js",
    "window-status.js",
)


def _load_packs() -> dict[str, dict]:
    script = """
const vm = require("vm");
const fs = require("fs");
const files = %s;
const result = {};
const sandbox = {
  window: {
    TeamUpI18n: {
      registerLocale(code, payload) { result[code] = payload; }
    }
  }
};
sandbox.window.window = sandbox.window;
for (const file of files) {
  vm.runInNewContext(fs.readFileSync(file, "utf8"), sandbox, { filename: file });
}
console.log(JSON.stringify(result));
""" % json.dumps([str(LOCALES_DIR / (c + ".js")) for c in LOCALE_CODES])
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr or proc.stdout)
    return json.loads(proc.stdout)


def _compile_pack(payload: dict):
    phrases = []
    for source, template in (payload.get("phrases") or {}).items():
        parts = re.split(r"(\{[A-Za-z0-9_]+\})", source)
        pattern = "^"
        names = []
        for part in parts:
            if not part:
                continue
            m = re.fullmatch(r"\{([A-Za-z0-9_]+)\}", part)
            if m:
                names.append(m.group(1))
                pattern += "(.+?)"
            else:
                pattern += re.escape(part)
        pattern += "$"
        phrases.append((re.compile(pattern), names, template))
    rules = []
    for source, replacement in payload.get("rules") or []:
        rules.append((re.compile(source), replacement))
    keys = payload.get("keys") or {}

    def render(text: str) -> str | None:
        if text in keys:
            return keys[text]
        for rx, names, template in phrases:
            m = rx.match(text)
            if m:
                out = template
                for idx, name in enumerate(names, 1):
                    out = out.replace("{" + name + "}", m.group(idx))
                return out
        for rx, replacement in rules:
            if rx.search(text):
                py_repl = re.sub(r"\$(\d+)", r"\\g<\1>", replacement)
                return rx.sub(py_repl, text)
        return None

    return render


class TestV092I18nContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.packs = _load_packs()
        cls.renderers = {code: _compile_pack(cls.packs[code]) for code in LOCALE_CODES}

    def test_pure_lf_all_changed_files(self) -> None:
        paths = [
            VENDOR / "index.html",
            VENDOR / "i18n.js",
            VENDOR / "sw.js",
            Path(__file__).resolve(),
            ROOT / "tests" / "test_v086_i18n.py",
            ROOT / "tests" / "test_v091_ui_polish.py",
        ]
        paths.extend(LOCALES_DIR / (c + ".js") for c in LOCALE_CODES)
        for path in paths:
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"{path.name} must be pure LF")

    def test_index_locale_select_six_native_options_and_strict_csp(self) -> None:
        html = (VENDOR / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="v5-locale-card"', html)
        self.assertIn('id="v5-locale-select"', html)
        self.assertIn('class="approval-tier-select v5-locale-select"', html)
        self.assertIn('aria-label="界面语言"', html)
        self.assertNotIn("v5-locale-seg", html)
        select_start = html.index('id="v5-locale-select"')
        select_end = html.index("</select>", select_start)
        block = html[select_start:select_end]
        for code in LOCALE_CODES:
            self.assertIn(f'<option value="{code}"', block)
            self.assertIn(NATIVE_NAMES[code], block)
        csp = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', html)
        self.assertIsNotNone(csp)
        policy = csp.group(1)
        self.assertIn("script-src 'self'", policy)
        self.assertIn("style-src 'self'", policy)
        self.assertNotIn("unsafe-inline", policy)
        self.assertNotIn("unsafe-eval", policy)
        for tag in re.findall(r"<script\b[^>]*>", html, re.I):
            self.assertIn("src=", tag)
        for body in re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I):
            self.assertEqual(body.strip(), "")

    def test_sw_caches_all_locale_packs_and_bumps_cache(self) -> None:
        sw = (VENDOR / "sw.js").read_text(encoding="utf-8")
        self.assertRegex(sw, r'const CACHE_NAME = "teamup-static-shell-v09\d+-r\d+";')
        self.assertNotIn('"teamup-static-shell-v091-r2"', sw)
        for code in LOCALE_CODES:
            self.assertIn(f'"/locales/{code}.js"', sw)

    def test_six_packs_have_identical_key_phrase_rule_sets(self) -> None:
        self.assertEqual(set(self.packs.keys()), set(LOCALE_CODES))
        for code in LOCALE_CODES:
            payload = self.packs[code]
            self.assertEqual(payload["meta"]["code"], code)
            self.assertEqual(payload["meta"]["nativeName"], NATIVE_NAMES[code])
            self.assertEqual(payload["meta"]["htmlLang"], code if code != "zh-CN" else "zh-CN")
        key_sets = [set(self.packs[c]["keys"].keys()) for c in LOCALE_CODES]
        phrase_sets = [set(self.packs[c]["phrases"].keys()) for c in LOCALE_CODES]
        rule_sets = [
            [pair[0] for pair in self.packs[c]["rules"]] for c in LOCALE_CODES
        ]
        for i in range(1, len(LOCALE_CODES)):
            self.assertEqual(key_sets[i], key_sets[0], f"keys mismatch: {LOCALE_CODES[i]}")
            self.assertEqual(phrase_sets[i], phrase_sets[0], f"phrases mismatch: {LOCALE_CODES[i]}")
            self.assertEqual(rule_sets[i], rule_sets[0], f"rules mismatch: {LOCALE_CODES[i]}")
        self.assertGreater(len(key_sets[0]), 200)
        self.assertGreater(len(phrase_sets[0]), 30)
        self.assertGreater(len(rule_sets[0]), 20)
        self.assertEqual(len(rule_sets[0]), len(set(rule_sets[0])), "duplicate rule patterns in packs")
        for code in LOCALE_CODES:
            for bucket in ("keys", "phrases"):
                for src, val in self.packs[code][bucket].items():
                    self.assertIsInstance(val, str)
                    if src == " 台" and code in ("en", "es", "de"):
                        continue
                    self.assertTrue(val.strip(), f"empty {bucket} translation in {code}: {src}")
            for pair in self.packs[code]["rules"]:
                self.assertEqual(len(pair), 2)
                self.assertTrue(pair[1].strip(), f"empty rule replacement in {code}: {pair[0]}")

    def test_packs_cover_report_samples_without_cross_language_leaks(self) -> None:
        all_samples = REPORT_STATIC + REPORT_DYNAMIC
        for sample in all_samples:
            for code in ("en", "es", "de"):
                rendered = self.renderers[code](sample)
                self.assertIsNotNone(rendered, f"{code} pack failed to translate report sample: {sample}")
                self.assertNotEqual(rendered, sample, f"{code} left source Chinese for: {sample}")
                self.assertIsNone(CJK_RE.search(rendered), f"{code} CJK leftover for {sample}: {rendered}")
            rendered_ja = self.renderers["ja"](sample)
            self.assertIsNotNone(rendered_ja, f"ja pack failed: {sample}")
            self.assertNotEqual(rendered_ja, sample, f"ja left source Chinese for: {sample}")
            rendered_ko = self.renderers["ko"](sample)
            self.assertIsNotNone(rendered_ko, f"ko pack failed: {sample}")
            self.assertNotEqual(rendered_ko, sample, f"ko left source Chinese for: {sample}")
            self.assertRegex(rendered_ko, HANGUL_RE, f"ko translation lacks Hangul for {sample}: {rendered_ko}")
        for sample in JA_KANA_REQUIRED:
            rendered_ja = self.renderers["ja"](sample)
            self.assertRegex(rendered_ja, KANA_RE, f"ja translation lacks kana for {sample}: {rendered_ja}")
        self.assertEqual(self.renderers["ja"]("当前尚无可对比代码改动"), "比較できるコード変更はまだありません")
        self.assertEqual(self.renderers["ko"]("当前尚无可对比代码改动"), "비교할 코드 변경 사항이 아직 없습니다")
        self.assertEqual(self.renderers["es"]("进展简报"), "Resumen de progreso")
        self.assertEqual(self.renderers["de"]("进展简报"), "Fortschrittsbericht")

    def test_python_scanner_confirms_source_files_and_report_samples(self) -> None:
        found = set()
        literal_re = re.compile(r'"((?:\\.|[^"\\])*)"|\'((?:\\.|[^\'\\])*)\'|`((?:\\.|[^`\\])*)`')
        for name in SCANNED_FILES:
            text = (VENDOR / name).read_text(encoding="utf-8")
            self.assertRegex(text, CJK_RE, f"scanner expected CJK copy in {name}")
            for m in literal_re.finditer(text):
                value = m.group(1) if m.group(1) is not None else (
                    m.group(2) if m.group(2) is not None else m.group(3)
                )
                if value and CJK_RE.search(value):
                    found.add(value)
            for m in re.finditer(r">([^<>]+)<", text):
                value = m.group(1).strip()
                if value and CJK_RE.search(value):
                    found.add(value)
        scanned_report = [
            s for s in REPORT_STATIC
            if any(s in literal for literal in found)
        ]
        self.assertGreaterEqual(len(scanned_report), 12)
        for sample in scanned_report:
            for code in LOCALE_CODES:
                if code == "zh-CN":
                    continue
                rendered = self.renderers[code](sample)
                self.assertIsNotNone(rendered, f"{code} pack missing scanned report sample: {sample}")
                if code in ("en", "es", "de"):
                    self.assertIsNone(CJK_RE.search(rendered), f"{code} CJK leftover: {rendered}")

    def test_i18n_api_and_dynamic_loader_contract(self) -> None:
        src = (VENDOR / "i18n.js").read_text(encoding="utf-8")
        for fn in (
            "getLocale",
            "setLocale",
            "getSupportedLocales",
            "registerLocale",
            "t: t",
            "formatNumber",
            "formatRelativeTime",
            "translateText",
            "applyDom",
            "ZH_TO_EN",
        ):
            self.assertIn(fn, src)
        self.assertIn("locales/", src)
        self.assertIn('createElement("script")', src)
        self.assertIn("applyDom(document)", src)
        self.assertIn("rec.orig", src)
        self.assertIn('zh-CN"', src)
        for forbidden in ("innerHTML", "eval", "new Function", ".style", "unsafe-inline"):
            self.assertNotIn(forbidden, src)

    def test_remote_pair_loads_i18n_and_full_pack_parity_against_zh_to_en(self) -> None:
        rp_html = (VENDOR / "remote-pair.html").read_text(encoding="utf-8")
        self.assertIn('<script defer src="/i18n.js"></script>', rp_html)
        i18n_src = (VENDOR / "i18n.js").read_text(encoding="utf-8")
        self.assertIn("var ZH_EN_PHRASES = {", i18n_src)
        zh_to_en_start = i18n_src.index("var ZH_TO_EN = {")
        zh_to_en_end = i18n_src.index("\n  };", zh_to_en_start)
        zh_keys = {
            json.loads(m.group(1))
            for m in re.finditer(r'^\s*("(?:\\.|[^"\\])*")\s*:\s*"(?:\\.|[^"\\])*"\s*,?\s*$', i18n_src[zh_to_en_start:zh_to_en_end], re.M)
        }
        self.assertGreaterEqual(len(zh_keys), 880)
        for code in LOCALE_CODES:
            pack_keys = set(self.packs[code]["keys"].keys())
            missing = zh_keys - pack_keys
            self.assertFalse(missing, f"{code}.js missing ZH_TO_EN keys: {sorted(missing)[:10]}")


@unittest.skipUnless(shutil.which("node"), "node runtime not installed")
class TestV092I18nNodeRuntime(unittest.TestCase):
    def _run_node(self, script: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

    def test_all_js_syntax_check(self) -> None:
        files = [VENDOR / "i18n.js", VENDOR / "sw.js"]
        files.extend(LOCALES_DIR / (c + ".js") for c in LOCALE_CODES)
        for path in files:
            proc = subprocess.run(
                ["node", "--check", str(path)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"{path.name}: {proc.stderr or proc.stdout}")

    def test_node_six_locale_roundtrip_t_params_and_formatting(self) -> None:
        i18n_path = str(VENDOR / "i18n.js")
        pack_paths = [str(LOCALES_DIR / (c + ".js")) for c in LOCALE_CODES]
        script = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const i18nPath = __I18N_PATH__;
const packPaths = __PACK_PATHS__;

function makeText(value, parent) {
  return { nodeType: 3, nodeValue: value, parentNode: parent || null };
}
function makeEl(tag, opts) {
  const attrs = {};
  const el = {
    nodeType: 1,
    tagName: tag.toUpperCase(),
    nodeName: tag.toUpperCase(),
    id: (opts && opts.id) || "",
    className: (opts && opts.className) || "",
    childNodes: [],
    parentNode: null,
    dataset: {},
    options: [],
    value: "",
    classList: {
      contains(c) { return el.className.split(/\s+/).indexOf(c) !== -1; },
      toggle(c, force) {
        const set = new Set(el.className.split(/\s+/).filter(Boolean));
        if (force) set.add(c); else set.delete(c);
        el.className = Array.from(set).join(" ");
      },
      add(c) { this.toggle(c, true); },
      remove(c) { this.toggle(c, false); }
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

(function run() {
  const html = makeEl("html");
  html.lang = "zh-CN";
  const body = makeEl("body");
  html.appendChild(body);
  const store = {};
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
    querySelectorAll() { return []; }
  };
  const sandbox = {
    console, Promise, WeakMap, Set, RegExp, Object, Array, String, Number, Date, Math, Intl,
    Event: FakeEvent,
    dispatchEvent(ev) { if (ev && ev.type === "resize") resizeCount += 1; },
    document,
    navigator: { language: "zh-CN" },
    MutationObserver,
    queueMicrotask: (fn) => Promise.resolve().then(fn),
    location: { search: "" },
    localStorage: {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); }
    }
  };
  sandbox.window = sandbox;
  vm.runInNewContext(fs.readFileSync(i18nPath, "utf8"), sandbox, { filename: "i18n.js" });
  for (const p of packPaths) {
    vm.runInNewContext(fs.readFileSync(p, "utf8"), sandbox, { filename: p });
  }
  const api = sandbox.TeamUpI18n;
  assert(api, "TeamUpI18n missing");
  for (const fn of ["getLocale", "setLocale", "getSupportedLocales", "registerLocale", "t", "formatNumber", "formatRelativeTime", "translateText", "applyDom", "ZH_TO_EN"]) {
    assert(fn in api, "missing API member: " + fn);
  }
  assert.deepStrictEqual(Array.from(api.getSupportedLocales()), ["zh-CN", "en", "ja", "ko", "es", "de"]);

  const wrap = makeEl("div");
  body.appendChild(wrap);
  const label = makeEl("button");
  label.setAttribute("title", "查看改动");
  label.appendChild(makeText("新建会话", label));
  wrap.appendChild(label);
  const status = makeEl("p");
  status.appendChild(makeText("当前尚无可对比代码改动", status));
  wrap.appendChild(status);

  const expected = {
    en: ["New Session", "View Changes", "No code changes to compare yet", "en"],
    ja: ["新しいセッション", "変更を表示", "比較できるコード変更はまだありません", "ja"],
    ko: ["새 세션", "변경 사항 보기", "비교할 코드 변경 사항이 아직 없습니다", "ko"],
    es: ["Nueva sesión", "Ver cambios", "Aún no hay cambios de código para comparar", "es"],
    de: ["Neue Sitzung", "Änderungen anzeigen", "Noch keine Codeänderungen zum Vergleichen", "de"]
  };
  for (const code of ["en", "ja", "ko", "es", "de", "ja", "en", "de", "es", "ko"]) {
    api.setLocale(code);
    assert.strictEqual(api.getLocale(), code);
    assert.strictEqual(label.childNodes[0].nodeValue, expected[code][0], code + " text double-translated");
    assert.strictEqual(label.getAttribute("title"), expected[code][1], code + " attr double-translated");
    assert.strictEqual(status.childNodes[0].nodeValue, expected[code][2], code + " status mismatch");
    assert.strictEqual(html.lang, expected[code][3], code + " html lang mismatch");
    assert.strictEqual(body.dataset.locale, code);
  }
  api.setLocale("zh-CN");
  assert.strictEqual(api.getLocale(), "zh-CN");
  assert.strictEqual(label.childNodes[0].nodeValue, "新建会话");
  assert.strictEqual(label.getAttribute("title"), "查看改动");
  assert.strictEqual(status.childNodes[0].nodeValue, "当前尚无可对比代码改动");
  assert.strictEqual(html.lang, "zh-CN");
  assert.strictEqual(document.title, "Team up · 工作台");
  assert(resizeCount >= 11, "setLocale must dispatch resize events");

  // t(key, params) roundtrip across all locales
  api.setLocale("en");
  assert.strictEqual(api.t("任务 {taskId} 验收合入完成", { taskId: "TASK-AB12" }), "Task TASK-AB12 accepted & merged");
  assert.strictEqual(api.t("其余 {count} 个备用账号 · 最高可用 {pct}%", { count: 3, pct: 72 }), "3 backup accounts · Best available 72%");
  assert.strictEqual(api.translateText("v1 · 零模型调用"), "v1 · Zero Model Calls");
  api.setLocale("ja");
  assert.strictEqual(api.t("其余 {count} 个备用账号 · 最高可用 {pct}%", { count: 3, pct: 72 }), "その他 3 個の予備アカウント · 最高利用可能 72%");
  assert.strictEqual(api.translateText("v1 · 零模型调用"), "v1 · モデル呼び出しゼロ");
  api.setLocale("ko");
  assert.strictEqual(api.t("已交回 {delivered}/{total} · 进行中 {active}", { delivered: 3, total: 8, active: 4 }), "반환 3/8 · 진행 중 4");
  assert.strictEqual(api.translateText("任务 TASK-1234 验收合入完成"), "작업 TASK-1234 검수 및 병합 완료");
  api.setLocale("es");
  assert(api.t("已加载近 {hours} 小时真实使用数据（本地 SQLite）", { hours: 24 }).includes("24 horas"));
  assert(api.formatNumber(1234567.89, { maximumFractionDigits: 2 }).includes("1.234.567,89"));
  assert(/hace \d+ minutos/.test(api.formatRelativeTime(-180)));
  api.setLocale("de");
  assert.strictEqual(api.t("v{version} · 零模型调用", { version: 1 }), "v1 · Keine Modellaufrufe");
  assert(api.formatNumber(1234567.89, { maximumFractionDigits: 2 }).includes("1.234.567,89"));
  assert(/vor \d+ Minuten/.test(api.formatRelativeTime(-180)));
  api.setLocale("zh-CN");
  assert.strictEqual(api.t("任务 {taskId} 验收合入完成", { taskId: "TASK-AB12" }), "任务 TASK-AB12 验收合入完成");
  console.log("V092_I18N_NODE_OK");
})();
"""
        script = script.replace("__I18N_PATH__", json.dumps(i18n_path)).replace("__PACK_PATHS__", json.dumps(pack_paths))
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("V092_I18N_NODE_OK", proc.stdout)

    def test_node_auto_detect_six_navigator_languages(self) -> None:
        i18n_path = str(VENDOR / "i18n.js")
        pack_paths = {c: str(LOCALES_DIR / (c + ".js")) for c in LOCALE_CODES}
        script = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const i18nPath = __I18N_PATH__;
const packPaths = __PACK_PATHS__;
const cases = [
  ["zh-TW", "zh-CN", "新建会话"],
  ["en-US", "en", "New Session"],
  ["ja-JP", "ja", "新しいセッション"],
  ["ko-KR", "ko", "새 세션"],
  ["es-ES", "es", "Nueva sesión"],
  ["de-DE", "de", "Neue Sitzung"]
];
function makeText(value) { return { nodeType: 3, nodeValue: value, parentNode: null }; }
function makeEl(tag) {
  const attrs = {};
  const el = {
    nodeType: 1, tagName: tag.toUpperCase(), nodeName: tag.toUpperCase(), id: "", className: "",
    childNodes: [], parentNode: null, dataset: {},
    classList: { contains() { return false; }, toggle() {} },
    appendChild(c) { c.parentNode = el; el.childNodes.push(c); return c; },
    getAttribute(n) { return Object.prototype.hasOwnProperty.call(attrs, n) ? attrs[n] : null; },
    setAttribute(n, v) { attrs[n] = String(v); },
    removeAttribute(n) { delete attrs[n]; },
    hasAttribute(n) { return Object.prototype.hasOwnProperty.call(attrs, n); }
  };
  return el;
}
for (const [navLang, wantLocale, wantText] of cases) {
  const html = makeEl("html");
  const body = makeEl("body");
  html.appendChild(body);
  const label = makeEl("button");
  label.appendChild(makeText("新建会话"));
  body.appendChild(label);
  const listeners = {};
  const document = {
    nodeType: 9, readyState: "loading", title: "Team up · 工作台",
    documentElement: html, body,
    addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn); },
    querySelectorAll() { return []; }
  };
  const store = {};
  const sandbox = {
    console, Promise, WeakMap, Set, RegExp, Object, Array, String, Number, Date, Math, Intl, JSON,
    Event: function Event(t) { this.type = t; },
    dispatchEvent() {},
    document,
    navigator: { language: navLang },
    MutationObserver: function () { this.observe = function () {}; this.disconnect = function () {}; },
    queueMicrotask: (fn) => Promise.resolve().then(fn),
    location: { search: "" },
    localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } }
  };
  sandbox.window = sandbox;
  vm.runInNewContext(fs.readFileSync(i18nPath, "utf8"), sandbox, { filename: "i18n.js" });
  if (wantLocale !== "zh-CN" && wantLocale !== "en") {
    vm.runInNewContext(fs.readFileSync(packPaths[wantLocale], "utf8"), sandbox, { filename: "pack" });
  }
  for (const fn of (listeners.DOMContentLoaded || [])) fn();
  const api = sandbox.TeamUpI18n;
  assert.strictEqual(api.getLocale(), wantLocale, navLang + " detected wrong locale");
  assert.strictEqual(label.childNodes[0].nodeValue, wantText, navLang + " first-frame text mismatch");
  assert.strictEqual(store.teamup_locale, undefined, "auto-detect should not overwrite storage before setLocale");
}
console.log("V092_I18N_AUTODETECT_OK");
"""
        script = script.replace("__I18N_PATH__", json.dumps(i18n_path)).replace("__PACK_PATHS__", json.dumps(pack_paths))
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("V092_I18N_AUTODETECT_OK", proc.stdout)

    def test_node_builtin_en_phrases_and_sentinel_six_locale_roundtrip(self) -> None:
        i18n_path = str(VENDOR / "i18n.js")
        pack_paths = {c: str(LOCALES_DIR / (c + ".js")) for c in LOCALE_CODES}
        script = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");
const i18nPath = __I18N_PATH__;
const packPaths = __PACK_PATHS__;
function makeText(v, parent) { return { nodeType: 3, nodeValue: v, parentNode: parent || null }; }
function makeEl(tag, opts) {
  const attrs = {};
  const el = {
    nodeType: 1, tagName: tag.toUpperCase(), nodeName: tag.toUpperCase(),
    id: (opts && opts.id) || "", className: (opts && opts.className) || "",
    childNodes: [], parentNode: null, dataset: {},
    get textContent() { return el.childNodes.map((c) => c.nodeType === 3 ? c.nodeValue : (c.textContent || "")).join(""); },
    appendChild(c) { c.parentNode = el; el.childNodes.push(c); return c; },
    getAttribute(n) { return Object.prototype.hasOwnProperty.call(attrs, n) ? attrs[n] : null; },
    setAttribute(n, v) { attrs[n] = String(v); },
    removeAttribute(n) { delete attrs[n]; },
    hasAttribute(n) { return Object.prototype.hasOwnProperty.call(attrs, n); }
  };
  return el;
}
const html = makeEl("html");
const body = makeEl("body");
html.appendChild(body);
const sentinel = makeEl("h2", { id: "chat-task-title" });
sentinel.appendChild(makeText("新任务"));
body.appendChild(sentinel);
const phraseEl = makeEl("div");
phraseEl.appendChild(makeText("正用于：Codex · DSH"));
body.appendChild(phraseEl);
const pinErr = makeEl("p");
pinErr.appendChild(makeText("PIN 已锁定，请 45 秒后重试。"));
body.appendChild(pinErr);
const store = {};
const sandbox = {
  console, Promise, WeakMap, Set, RegExp, Object, Array, String, Number, Date, Math, Intl, JSON,
  Event: function Event(t) { this.type = t; }, dispatchEvent() {},
  document: { nodeType: 9, readyState: "complete", title: "Team up · 工作台", documentElement: html, body, addEventListener() {}, querySelectorAll() { return []; } },
  navigator: { languages: ["fr-FR", "en-US"], language: "fr-FR" },
  MutationObserver: function () { this.observe = function () {}; this.disconnect = function () {}; },
  queueMicrotask: (fn) => Promise.resolve().then(fn),
  location: { search: "" },
  localStorage: { getItem: (k) => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } }
};
sandbox.window = sandbox;
vm.runInNewContext(fs.readFileSync(i18nPath, "utf8"), sandbox, { filename: "i18n.js" });
const api = sandbox.TeamUpI18n;
// navigator.languages fallback ["fr-FR", "en-US"] -> en
assert.strictEqual(api.getLocale(), "en");
// Built-in EN phrases work WITHOUT loading locales/en.js
assert.strictEqual(phraseEl.childNodes[0].nodeValue, "Used for: Codex · DSH");
assert.strictEqual(pinErr.childNodes[0].nodeValue, "PIN is locked; please retry in 45s.");
assert.strictEqual(sentinel.childNodes[0].nodeValue, "New Task");
// Load all 6 packs and round-trip sentinel across all 6 locales
for (const code of ["zh-CN", "en", "ja", "ko", "es", "de"]) {
  vm.runInNewContext(fs.readFileSync(packPaths[code], "utf8"), sandbox, { filename: code + ".js" });
}
api.setLocale("ja");
assert.strictEqual(sentinel.childNodes[0].nodeValue, "新しいタスク");
api.setLocale("ko");
assert.strictEqual(sentinel.childNodes[0].nodeValue, "새 작업");
api.setLocale("es");
assert.strictEqual(sentinel.childNodes[0].nodeValue, "Nueva tarea");
api.setLocale("de");
assert.strictEqual(sentinel.childNodes[0].nodeValue, "Neue Aufgabe");
api.setLocale("zh-CN");
assert.strictEqual(sentinel.childNodes[0].nodeValue, "新任务");
console.log("V092_SENTINEL_ROUNDTRIP_OK");
"""
        script = script.replace("__I18N_PATH__", json.dumps(i18n_path)).replace("__PACK_PATHS__", json.dumps(pack_paths))
        proc = self._run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("V092_SENTINEL_ROUNDTRIP_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
