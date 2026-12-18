"""Kimi Official credential-renewal state machine tests backed by the real workbench JavaScript."""
from __future__ import annotations

from pathlib import Path
import subprocess
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKBENCH = ROOT / "window" / "kimi_vendor" / "workbench.js"


class TestKimiLoginWorkbenchUi(unittest.TestCase):
    def test_renewal_state_machine_and_render_gates(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const workbench = fs.readFileSync(process.argv[1], "utf8");
function sourceBetween(start, end) {
  const from = workbench.indexOf(start);
  assert.ok(from >= 0, `missing source start: ${start}`);
  const to = workbench.indexOf(end, from);
  assert.ok(to > from, `missing source end: ${end}`);
  return workbench.slice(from, to);
}

const functions = [
  sourceBetween("  function canUseKimiRenewal()", "  function maybeAutoRenewKimiPool"),
  sourceBetween("  function maybeAutoRenewKimiPool", "  async function triggerAutoQuotaRefresh"),
  sourceBetween("  function setPoolLoginStatus", "  function trustedKimiVerificationUrl"),
  sourceBetween("  function trustedKimiVerificationUrl", "  const loginErrors"),
  sourceBetween("  const loginErrors", "  function showPoolLoginFailure"),
  sourceBetween("  function showPoolLoginFailure", "  function kimiRenewalPending"),
  sourceBetween("  function kimiRenewalPending", "  function observeKimiRenewal"),
  sourceBetween("  function observeKimiRenewal", "  async function requestPoolLogin"),
  sourceBetween("  async function requestPoolLogin", "  async function watchPoolLogin"),
  sourceBetween("  async function watchPoolLogin", "  function renderQuotaPoolView"),
  sourceBetween("  function renderQuotaPoolView", "  function renderQuotaDashboard"),
].join("\n");

let clockNow = 100000;
const NativeDate = Date;
class FakeDate extends NativeDate {
  static now() { return clockNow; }
}
const win = {
  setTimeout(fn, delay) {
    clockNow += delay;
    fn();
    return 1;
  },
};
const ctx = vm.createContext({
  window: win,
  assert,
  workbench,
  getClockNow: () => clockNow,
  URL,
  Date: FakeDate,
  console,
  Map,
  Set,
  JSON,
  Object,
  Array,
  String,
  Number,
  Boolean,
  RegExp,
  Promise,
  Error,
  encodeURIComponent,
});

const testSource = `
let latestOpsCard;
let activeView = "";
let quotaManualRefreshActive = false;
let quotaAutoRefreshInFlight = false;
let lastQuotaForceRefreshAt = 0;
let lastKimiAutoRenewAt = 0;
let liveQuotaPoolsData = null;
let kimiLoginRevision = 0;
const poolLoginActivity = new Map();
const lastKimiSamples = new Map();
const reauthRoles = new Set(["kimicode", "kimiwork", "codex", "zcode"]);
const kimiLoginRegions = new Set(["mainland-cn", "global"]);
const calls = [];
const toasts = [];
let postHandler = async () => ({ ok: false, data: {} });
let pollHandler = async () => ({ ok: false, data: {} });
let refreshReply = null;
let autoRefreshCalls = 0;

function normalizeQuotaPoolsArray(value) { return Array.isArray(value) ? value : []; }
function validPoolSubPools(pool) { return Array.isArray(pool?.subPools) ? pool.subPools : []; }
function renderQuotaDashboard() {}
function showToast(label, tone) { toasts.push({ label, tone }); }
async function triggerAutoQuotaRefresh() { autoRefreshCalls += 1; }
async function refreshQuotasApi() { return refreshReply; }
async function apiJson(url, options = {}) {
  calls.push({ url, options });
  if (url === "/api/ops/credential-dialog") return postHandler(options.body);
  if (url.startsWith("/api/ops/credential-dialog?receipt=")) return pollHandler(url);
  throw new Error("unexpected API URL: " + url);
}

${functions}

const kimiPool = {
  id: "pool-kimi",
  provider: "kimi_official",
  reauthRole: "kimicode",
  reauthRegion: "mainland-cn",
  account: "kimi@example.test",
  status: "refresh_pending",
};
const region = kimiPool.reauthRegion;
const receipt = "login-abcdef0123456789abcdef01";
const confirmation = "confirm-abcdef0123456789abcdef0123456789";
function capabilities(renewalSupported = true, legacyWired = false) {
  return {
    capabilities: {
      providerSwitch: { wired: legacyWired },
      kimiRenewal: { wired: true, supported: renewalSupported },
    },
  };
}
function freshPools() {
  return {
    pools: [{
      ...kimiPool,
      status: "ok",
      stale: false,
      subPools: [{ name: "余量", pct: 80 }],
    }],
  };
}
function resetState() {
  poolLoginActivity.clear();
  calls.length = 0;
  toasts.length = 0;
  liveQuotaPoolsData = { pools: [kimiPool] };
  refreshReply = freshPools();
  postHandler = async () => ({ ok: false, data: {} });
  pollHandler = async () => ({ ok: false, data: {} });
}
function activity(pool = kimiPool) { return poolLoginActivity.get(pool.id); }
function serializedFeedback() { return JSON.stringify({ activity: activity(), toasts }); }
async function drain() {
  for (let i = 0; i < 30; i += 1) await Promise.resolve();
}

function makeClassList() {
  const values = new Set();
  return {
    add(...items) { items.forEach((item) => values.add(item)); },
    contains(item) { return values.has(item); },
  };
}
function makeElement(tag = "div", text = "", className = "") {
  const classes = makeClassList();
  String(className).split(/\\s+/).filter(Boolean).forEach((item) => classes.add(item));
  const attributes = new Map();
  return {
    tagName: tag.toUpperCase(),
    textContent: String(text),
    classList: classes,
    children: [],
    dataset: {},
    disabled: false,
    hidden: false,
    open: false,
    setAttribute(key, value) { attributes.set(key, String(value)); },
    getAttribute(key) { return attributes.has(key) ? attributes.get(key) : null; },
    addEventListener() {},
    append(...items) { this.children.push(...items.filter(Boolean)); },
    prepend(...items) { this.children.unshift(...items.filter(Boolean)); },
    replaceChildren(...items) { this.children = items.filter(Boolean); },
    querySelectorAll() { return []; },
  };
}
function node(tag, text = "", className = "") { return makeElement(tag, text, className); }
function walk(item, out = []) {
  if (!item || typeof item !== "object") return out;
  out.push(item);
  for (const child of item.children || []) walk(child, out);
  return out;
}
function textOf(item) {
  return String(item?.textContent || "") + (item?.children || []).map(textOf).join(" ");
}
function buttonTexts(card) {
  return walk(card).filter((item) => item.tagName === "BUTTON").map((item) => textOf(item));
}

const openQuotaProviders = new Set();
const quotaCardsGrid = makeElement();
const quotaSyncNote = null;
const sidebarQuotaPill = null;
const quotaSummaryGrid = null;
const quotaBindingsCard = null;
const quotaBindingsList = null;
const modelsCatalog = {};
const liveProvidersByRole = {};
const pendingProviderSwitches = [];
function dynamicModeRoles() { return ["kimicode", "kimiwork", "codex"]; }
function humanRoleName(role) { return role; }
function minPoolPct() { return null; }
function formatShortTime() { return ""; }
function agentAvatar() { return makeElement("span"); }
function quotaTrack() { return makeElement("progress"); }
function validQuotaRatio() { return null; }
function shortModelLabel() { return "默认"; }
function quotaSwitchButton() { return makeElement("button"); }

const renderPools = [
  { ...kimiPool, title: "Kimi Official", account: "KIMI_ACCOUNT", status: "auth_expired" },
  { id: "pool-kimiwork", provider: "kimiwork", reauthRole: "kimiwork", account: "KIMIWORK_ACCOUNT", status: "ok" },
  { id: "pool-codex", provider: "codex", reauthRole: "codex", account: "CODEX_ACCOUNT", status: "auth_expired" },
];
function renderPoolCards() {
  renderQuotaPoolView({
    pools: renderPools,
    bindings: { kimicode: "pool-kimi", kimiwork: "pool-kimiwork", codex: "pool-codex" },
  });
  const articles = walk(quotaCardsGrid).filter((item) => item.tagName === "ARTICLE");
  return {
    kimi: articles.find((item) => textOf(item).includes("KIMI_ACCOUNT")),
    kimiwork: articles.find((item) => textOf(item).includes("KIMIWORK_ACCOUNT")),
    codex: articles.find((item) => textOf(item).includes("CODEX_ACCOUNT")),
  };
}

(async () => {
  latestOpsCard = capabilities(true);
  assert.strictEqual(canUseKimiRenewal(), true);
  latestOpsCard = capabilities(false);
  assert.strictEqual(canUseKimiRenewal(), false);
  latestOpsCard = capabilities(true);

  resetState();
  postHandler = async (body) => {
    assert.deepStrictEqual(body, { role: "kimicode", poolId: kimiPool.id, mode: "renew", region });
    return { ok: true, data: { ok: true, state: "active", loginReceipt: receipt } };
  };
  pollHandler = async () => ({
    ok: true,
    data: { ok: true, state: "completed", quotaRefreshed: true, renewed: true },
  });
  await requestPoolLogin(kimiPool, region, "renew");
  assert.strictEqual(activity().label, "凭据已续期，额度已刷新");
  assert.strictEqual(activity().busy, undefined);
  assert.strictEqual(activity().error, undefined);
  assert.strictEqual(calls.filter((call) => call.url === "/api/ops/credential-dialog").length, 1);
  assert.strictEqual(calls.filter((call) => call.url.includes("receipt=")).length, 1);

  resetState();
  const rawError = "RAW provider errorMessage must stay hidden";
  const previousSample = { account: kimiPool.account, region, subs: [{ name: "余量", pct: 65 }] };
  lastKimiSamples.set(kimiPool.id, previousSample);
  postHandler = async () => ({
    ok: false,
    data: { code: "credential_dialog_busy", errorMessage: rawError },
  });
  await requestPoolLogin(kimiPool, region, "renew");
  assert.strictEqual(activity().error, true);
  assert.strictEqual(activity().busy, undefined);
  assert.strictEqual(activity().label, "该宿主已有授权正在进行，请先完成当前授权。");
  assert.strictEqual(lastKimiSamples.get(kimiPool.id), previousSample);
  assert.ok(!serializedFeedback().includes(rawError));
  showPoolLoginFailure(kimiPool, region, { code: "kimi_credential_changed", errorMessage: rawError });
  assert.strictEqual(activity().label, "Kimi 凭据已被其他操作更新，请刷新额度查看。");
  assert.ok(!serializedFeedback().includes(rawError));

  resetState();
  setPoolLoginStatus(kimiPool, region, "正在通过 Kimi CLI 续期凭据…", { busy: true, mode: "renew" });
  const busyCalls = calls.length;
  await requestPoolLogin(kimiPool, region, "renew");
  assert.strictEqual(calls.length, busyCalls);
  assert.strictEqual(activity().busy, true);
  assert.ok(!serializedFeedback().includes(rawError));

  resetState();
  await requestPoolLogin(kimiPool, "global", "renew");
  assert.strictEqual(calls.length, 0);
  assert.strictEqual(activity().errorCode, "kimi_region_mismatch");
  assert.strictEqual(activity().label, "Kimi 当前登录地区已变化，请刷新额度页后重试。");

  resetState();
  let switchPosts = 0;
  postHandler = async (body) => {
    switchPosts += 1;
    if (switchPosts === 1) {
      assert.strictEqual(body.mode, "switch");
      assert.strictEqual(body.confirmation, undefined);
      return { ok: true, data: { ok: true, state: "confirmation_required", confirmation } };
    }
    assert.strictEqual(body.confirmation, confirmation);
    return { ok: true, data: { ok: true, state: "active", loginReceipt: receipt } };
  };
  pollHandler = async () => ({
    ok: true,
    data: { ok: true, state: "completed", quotaRefreshed: true },
  });
  await requestPoolLogin(kimiPool, region, "switch");
  assert.strictEqual(activity().confirmation, confirmation);
  assert.strictEqual(switchPosts, 1);
  await requestPoolLogin(kimiPool, region, "switch", "confirm-stale");
  assert.strictEqual(switchPosts, 1);
  assert.strictEqual(activity().label, "换号确认已变化，请重新确认。");
  poolLoginActivity.set(kimiPool.id, { label: "授权成功后将更换当前 Kimi Official 登录。", region, mode: "switch", confirmation });
  await requestPoolLogin(kimiPool, region, "switch", confirmation);
  assert.strictEqual(switchPosts, 2);
  assert.strictEqual(activity().label, "Kimi 授权已完成，额度已刷新");

  assert.strictEqual(trustedKimiVerificationUrl("https://kimi.com.evil.test/code/device", "ABCD-1234"), "");
  assert.strictEqual(trustedKimiVerificationUrl("https://kimi.com@evil.test/code/device", "ABCD-1234"), "");
  assert.strictEqual(trustedKimiVerificationUrl("https://evil.test/code/device", "ABCD-1234"), "");
  assert.strictEqual(
    trustedKimiVerificationUrl("https://www.kimi.com/code/authorize_device", "ABCD-1234", "mainland-cn"),
    "https://www.kimi.com/code/authorize_device?user_code=ABCD-1234",
  );
  assert.strictEqual(trustedKimiVerificationUrl("https://www.kimi.ai/code/authorize_device", "ABCD-1234", "mainland-cn"), "");
  assert.strictEqual(trustedKimiVerificationUrl("https://www.kimi.com/code/authorize_device", "ABCD-1234", "global"), "");
  assert.strictEqual(
    trustedKimiVerificationUrl("https://www.kimi.ai/device", "ABCD-1234", "global"),
    "https://www.kimi.ai/device",
  );

  resetState();
  postHandler = async () => ({ ok: true, data: { ok: true, state: "active", loginReceipt: receipt } });
  let devicePolls = 0;
  let deviceState = null;
  pollHandler = async () => {
    devicePolls += 1;
    if (devicePolls === 1) {
      return {
        ok: true,
        data: {
          ok: true,
          state: "active",
          verificationUrl: "https://www.kimi.com/code/authorize_device",
          userCode: "ABCD-1234",
        },
      };
    }
    deviceState = { ...activity() };
    return { ok: true, data: { ok: true, state: "completed", quotaRefreshed: true, renewed: true } };
  };
  await requestPoolLogin(kimiPool, region, "renew");
  assert.strictEqual(deviceState.userCode, "ABCD-1234");
  assert.strictEqual(deviceState.url, "https://www.kimi.com/code/authorize_device?user_code=ABCD-1234");
  assert.strictEqual(deviceState.label, "设备码已就绪，请打开 Kimi 授权页。");
  assert.strictEqual(activity().label, "凭据已续期，额度已刷新");

  resetState();
  pollHandler = async () => ({
    ok: true,
    data: { ok: true, state: "completed", quotaRefreshed: true, renewed: true },
  });
  assert.strictEqual(observeKimiRenewal({
    pools: [kimiPool],
    kimiRenewal: {
      mode: "renew",
      poolId: kimiPool.id,
      state: "active",
      loginReceipt: receipt,
      pollExpiresAt: getClockNow() + 10000,
    },
  }, true), true);
  await drain();
  assert.strictEqual(calls.filter((call) => call.url.includes("receipt=")).length, 1);
  assert.strictEqual(activity().label, "凭据已续期，额度已刷新");

  resetState();
  postHandler = async () => ({
    ok: true,
    data: { ok: true, state: "active", loginReceipt: receipt, pollExpiresAt: getClockNow() },
  });
  await requestPoolLogin(kimiPool, region, "renew");
  assert.strictEqual(activity().error, true);
  assert.strictEqual(activity().label, "等待授权结果超时，请检查宿主或稍后刷新。");
  assert.strictEqual(calls.filter((call) => call.url.includes("receipt=")).length, 0);

  for (const role of ["codex", "zcode"]) {
    resetState();
    latestOpsCard = capabilities(true);
    await requestPoolLogin({ id: "pool-" + role, provider: role, reauthRole: role }, undefined);
    assert.strictEqual(calls.length, 0, role + " remains gated by providerSwitch");
    assert.strictEqual(activity({ id: "pool-" + role }), undefined);
  }

  resetState();
  latestOpsCard = capabilities(false);
  await requestPoolLogin(kimiPool, region, "renew");
  assert.strictEqual(calls.length, 0);
  assert.strictEqual(activity(), undefined);
  lastKimiAutoRenewAt = 0;
  autoRefreshCalls = 0;
  assert.strictEqual(maybeAutoRenewKimiPool({ pools: [kimiPool] }), false);
  assert.strictEqual(autoRefreshCalls, 0);

  latestOpsCard = capabilities(true);
  lastKimiAutoRenewAt = 0;
  assert.strictEqual(maybeAutoRenewKimiPool({ pools: [kimiPool] }), true);
  assert.strictEqual(autoRefreshCalls, 1);

  resetState();
  latestOpsCard = undefined;
  postHandler = async () => ({ ok: true, data: { ok: true, state: "manual" } });
  const legacyPool = { id: "pool-codex", provider: "codex", reauthRole: "codex" };
  await requestPoolLogin(legacyPool, undefined);
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(activity(legacyPool).label, "请在宿主窗口完成授权，再手动刷新额度。");

  latestOpsCard = capabilities(true);
  poolLoginActivity.clear();
  let cards = renderPoolCards();
  assert.deepStrictEqual(buttonTexts(cards.kimi).sort(), ["立即续期", "换号 / 重新登录"].sort());
  assert.deepStrictEqual(buttonTexts(cards.kimiwork), []);
  assert.deepStrictEqual(buttonTexts(cards.codex), []);
  const unwiredKimiworkSubscription = walk(cards.kimiwork).find((item) => item.tagName === "A" && textOf(item) === "查看官方订阅页");
  assert.ok(unwiredKimiworkSubscription, "kimiwork subscription link must render even when providerSwitch is not wired");
  assert.strictEqual(unwiredKimiworkSubscription.href, "https://www.kimi.com/settings/subscription");
  assert.strictEqual(unwiredKimiworkSubscription.target, "_blank");
  assert.strictEqual(unwiredKimiworkSubscription.rel, "noopener noreferrer");
  assert.ok(!textOf(cards.codex).includes("重新登录授权"));

  poolLoginActivity.set(kimiPool.id, { label: "授权成功后将更换当前 Kimi Official 登录。", region, mode: "switch", confirmation });
  cards = renderPoolCards();
  assert.ok(buttonTexts(cards.kimi).includes("继续换号"));
  assert.ok(buttonTexts(cards.kimi).includes("取消"));
  assert.ok(!buttonTexts(cards.kimi).includes("换号 / 重新登录"));
  const renewButton = walk(cards.kimi).find((item) => item.tagName === "BUTTON" && textOf(item) === "立即续期");
  assert.strictEqual(renewButton.disabled, true);

  poolLoginActivity.set(kimiPool.id, {
    label: "设备码已就绪，请打开 Kimi 授权页。",
    region,
    mode: "renew",
    receipt,
    busy: true,
    userCode: "ABCD-1234",
    url: "https://www.kimi.com/code/authorize_device?user_code=ABCD-1234",
  });
  cards = renderPoolCards();
  const feedback = walk(cards.kimi).find((item) => item.classList.contains("quota-login-status"));
  assert.ok(feedback);
  assert.strictEqual(feedback.getAttribute("role"), "status");
  assert.ok(textOf(feedback).includes("ABCD-1234"));
  const link = walk(feedback).find((item) => item.tagName === "A");
  assert.strictEqual(link.href, "https://www.kimi.com/code/authorize_device?user_code=ABCD-1234");
  assert.strictEqual(link.rel, "noopener noreferrer");

  latestOpsCard = capabilities(false);
  poolLoginActivity.clear();
  cards = renderPoolCards();
  assert.deepStrictEqual(buttonTexts(cards.kimi), []);

  // Failed kimiRenewal deduplicates by loginReceipt so manual refresh keeps showing success toast.
  resetState();
  const failedReceipt = "login-111111111111111111111111";
  const failedPayload = {
    pools: [kimiPool],
    kimiRenewal: {
      mode: "renew",
      poolId: kimiPool.id,
      state: "failed",
      errorCode: "kimi_renewal_required",
      loginReceipt: failedReceipt,
    },
  };
  assert.strictEqual(observeKimiRenewal(failedPayload, true), true);
  assert.strictEqual(activity().error, true);
  assert.strictEqual(activity().errorCode, "kimi_renewal_required");
  assert.strictEqual(activity().receipt, failedReceipt);
  const toastCountAfterFirstFailure = toasts.length;
  assert.strictEqual(observeKimiRenewal(failedPayload, true), false);
  assert.strictEqual(toasts.length, toastCountAfterFirstFailure);

  // Verify loadOpsStatus re-renders quota view and GET /api/quota-pools observes kimiRenewal.
  assert.ok(workbench.includes('if (activeView === "quota") renderQuotaDashboard();'));
  assert.ok(workbench.includes("const renewalObserved = loginRevision === kimiLoginRevision ? observeKimiRenewal(qpRes.data, hasPools) : false;"));

  latestOpsCard = capabilities(false, true);
  cards = renderPoolCards();
  assert.ok(buttonTexts(cards.kimi).includes("立即续期"));
  const wiredKimiworkSubscription = walk(cards.kimiwork).find((item) => item.tagName === "A" && textOf(item) === "查看官方订阅页");
  assert.ok(wiredKimiworkSubscription, "kimiwork subscription link must render when providerSwitch is wired");
  assert.strictEqual(wiredKimiworkSubscription.href, "https://www.kimi.com/settings/subscription");
  assert.strictEqual(wiredKimiworkSubscription.target, "_blank");
  assert.strictEqual(wiredKimiworkSubscription.rel, "noopener noreferrer");
  assert.ok(!buttonTexts(cards.kimiwork).includes("查看官方订阅页"));
  assert.ok(buttonTexts(cards.codex).includes("重新登录授权"));
})();
`;

vm.runInContext(testSource, ctx, { filename: "workbench-kimi-renewal-vm.js" })
  .then(() => console.log("KIMI_LOGIN_WORKBENCH_UI_VM_OK"))
  .catch((error) => {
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
            f"Node VM Kimi renewal test failed:\nOUT:{result.stdout}\nERR:{result.stderr}",
        )
        self.assertIn("KIMI_LOGIN_WORKBENCH_UI_VM_OK", result.stdout)


if __name__ == "__main__":
    unittest.main()
