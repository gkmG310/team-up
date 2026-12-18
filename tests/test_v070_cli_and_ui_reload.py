"""E1 graceful reload CLI subcommand and workbench Ops UI tests."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _load_teamup_cli():
    spec = importlib.util.spec_from_file_location("teamup_cli_v070_reload", ROOT / "scripts" / "teamup_cli.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeWorkbench:
    def __init__(self, pid=1001, port=8766):
        self.session = {"pid": pid, "port": port, "token": "a" * 64}
        self.calls = []
        self.drain_response = {"ok": True, "state": "draining"}
        self.upgrade_status = {
            "ok": True, "state": "idle", "version": "0.7.0", "deploymentId": "TEAMUP-V070-LOCAL",
        }
        self.reload_steps = []
        self.reload_error = None
        self.reload_count = 0

    def call(self, path, *, data=None, query=None, timeout=None, idempotency_key=None, _retried_stale=False):
        self.calls.append({
            "path": path, "data": data, "pid": self.session.get("pid"), "port": self.session.get("port"),
        })
        if path == "/api/ops/upgrade-status":
            return dict(self.upgrade_status)
        return dict(self.drain_response)

    def _reload_session(self):
        self.reload_count += 1
        if self.reload_error is not None:
            raise self.reload_error
        if self.reload_steps:
            step = self.reload_steps.pop(0)
            if isinstance(step, Exception):
                raise step
            if callable(step):
                step = step(self)
            self.session = step


class TestCliReload(unittest.TestCase):
    def setUp(self):
        self.mod = _load_teamup_cli()

    def parse(self, argv):
        return self.mod.parser().parse_args(argv)

    def assert_cli_error(self, argv, code="invalid_arguments"):
        with self.assertRaises(self.mod.CliError) as ctx:
            self.mod.run(self.parse(argv), FakeWorkbench())
        self.assertEqual(ctx.exception.code, code)

    def test_parser_defaults_and_status(self):
        args = self.parse(["reload"])
        self.assertEqual(args.command, "reload")
        self.assertFalse(args.status)
        self.assertFalse(args.drain_only)
        self.assertFalse(args.cancel)
        self.assertFalse(args.wait)
        self.assertEqual(args.timeout, 1800)
        self.assertEqual(args.reason, "")

        args = self.parse(["reload", "--status", "--timeout", "5", "--reason", "check"])
        self.assertTrue(args.status)
        self.assertEqual(args.timeout, 5)
        self.assertEqual(args.reason, "check")

    def test_status_read_only(self):
        wb = FakeWorkbench()
        result = self.mod.run(self.parse(["reload", "--status"]), wb)
        self.assertEqual(result, wb.upgrade_status)
        self.assertEqual(wb.calls, [{"path": "/api/ops/upgrade-status", "data": None, "pid": 1001, "port": 8766}])

    def test_cancel_drain(self):
        wb = FakeWorkbench()
        result = self.mod.run(self.parse(["reload", "--cancel"]), wb)
        self.assertEqual(result, wb.drain_response)
        self.assertEqual(len(wb.calls), 1)
        self.assertEqual(wb.calls[0]["path"], "/api/ops/drain")
        self.assertEqual(wb.calls[0]["data"], {"action": "cancel"})

    def test_drain_only_truncates_reason(self):
        wb = FakeWorkbench()
        long_reason = "  " + ("r" * 200) + "  "
        result = self.mod.run(self.parse(["reload", "--drain-only", "--reason", long_reason]), wb)
        self.assertEqual(result, wb.drain_response)
        self.assertEqual(len(wb.calls), 1)
        self.assertEqual(wb.calls[0]["path"], "/api/ops/drain")
        self.assertEqual(wb.calls[0]["data"], {"action": "start", "reload": False, "reason": "r" * 160})

    def test_default_reload_without_wait_returns_drain_response(self):
        wb = FakeWorkbench()
        result = self.mod.run(self.parse(["reload", "--reason", "manual"]), wb)
        self.assertEqual(result, wb.drain_response)
        self.assertEqual(wb.reload_count, 0)
        self.assertEqual(wb.calls, [{
            "path": "/api/ops/drain",
            "data": {"action": "start", "reload": True, "reason": "manual"},
            "pid": 1001, "port": 8766,
        }])

    def test_mutually_exclusive_flags(self):
        for argv in (
            ["reload", "--status", "--cancel"],
            ["reload", "--status", "--drain-only"],
            ["reload", "--cancel", "--drain-only"],
            ["reload", "--status", "--cancel", "--drain-only"],
        ):
            with self.subTest(argv=argv):
                self.assert_cli_error(argv)

    def test_timeout_range_validation(self):
        for value in ("4", "7201", "not-an-int"):
            with self.subTest(value=value):
                with self.assertRaises(self.mod.CliError) as ctx:
                    args = self.parse(["reload", "--wait", "--timeout", value])
                    self.mod.run(args, FakeWorkbench())
                self.assertEqual(ctx.exception.code, "invalid_arguments")
        # Boundaries parse and dispatch cleanly.
        for value in ("5", "7200"):
            args = self.parse(["reload", "--wait", "--timeout", value, "--status"])
            self.assertEqual(args.timeout, int(value))

    def test_wait_success_tracks_new_pid_and_session_rotation(self):
        wb = FakeWorkbench(pid=1001, port=8766)
        old_session = dict(wb.session)
        new_session = {"pid": 2042, "port": 8767, "token": "b" * 64}
        wb.reload_steps = [
            lambda _wb: dict(old_session),
            lambda _wb: dict(new_session),
            lambda _wb: dict(new_session),
        ]
        clock = [100.0]
        probe_calls = []

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds

        def fake_probe(pid, port, timeout_sec):
            probe_calls.append((pid, port, timeout_sec))
            return "recovering" if len(probe_calls) == 1 else "ready"

        with (
            patch.object(self.mod.time, "monotonic", side_effect=fake_monotonic),
            patch.object(self.mod.time, "sleep", side_effect=fake_sleep),
            patch.object(self.mod, "probe_cli_ready", side_effect=fake_probe),
        ):
            result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5", "--reason", "upgrade"]), wb)

        self.assertEqual(result, {
            "ok": True,
            "reloaded": True,
            "oldPid": 1001,
            "pid": 2042,
            "version": "0.7.0",
            "deploymentId": "TEAMUP-V070-LOCAL",
            "upgradeStatus": wb.upgrade_status,
        })
        self.assertEqual(probe_calls, [(2042, 8767, 1.0), (2042, 8767, 1.0)])
        self.assertEqual(wb.reload_count, 3)
        self.assertEqual(wb.calls, [
            {"path": "/api/ops/drain", "data": {"action": "start", "reload": True, "reason": "upgrade"},
             "pid": 1001, "port": 8766},
            {"path": "/api/ops/upgrade-status", "data": None, "pid": 2042, "port": 8767},
        ])

    def test_wait_timeout_returns_reload_wait_timeout(self):
        wb = FakeWorkbench(pid=1001, port=8766)
        clock = [50.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds

        with (
            patch.object(self.mod.time, "monotonic", side_effect=fake_monotonic),
            patch.object(self.mod.time, "sleep", side_effect=fake_sleep),
            patch.object(self.mod, "probe_cli_ready") as probe,
        ):
            result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)

        self.assertEqual(result, {"ok": False, "code": "reload_wait_timeout", "oldPid": 1001})
        probe.assert_not_called()
        self.assertGreater(wb.reload_count, 0)
        self.assertEqual([call["path"] for call in wb.calls], ["/api/ops/drain"])
        self.assertGreaterEqual(clock[0], 55.0)
        self.assertLess(clock[0], 55.5)

    def test_wait_retries_transient_session_read_error_then_times_out(self):
        wb = FakeWorkbench(pid=1001, port=8766)
        wb.reload_error = self.mod.CliError("cli_session_unavailable")
        clock = [10.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(seconds):
            clock[0] += seconds

        with (
            patch.object(self.mod.time, "monotonic", side_effect=fake_monotonic),
            patch.object(self.mod.time, "sleep", side_effect=fake_sleep),
            patch.object(self.mod, "probe_cli_ready") as probe,
        ):
            result = self.mod.run(self.parse(["reload", "--wait", "--timeout", "5"]), wb)

        self.assertEqual(result, {"ok": False, "code": "reload_wait_timeout", "oldPid": 1001})
        probe.assert_not_called()
        self.assertGreater(wb.reload_count, 0)


class TestWorkbenchOpsReloadUi(unittest.TestCase):
    def test_render_ops_card_upgrade_status_and_buttons(self):
        node_script = textwrap.dedent(r"""
            const fs = require("fs");
            const vm = require("vm");
            const assert = require("assert");
            const workbench = fs.readFileSync(process.argv[1], "utf8");
            function sourceBetween(start, end) {
              const from = workbench.indexOf(start);
              assert.ok(from >= 0, "missing source start: " + start);
              const to = workbench.indexOf(end, from);
              assert.ok(to > from, "missing source end: " + end);
              return workbench.slice(from, to);
            }
            const renderSrc = sourceBetween("  function renderOpsCard(card) {", "  let latestRewireStatus = null;");
            const testSource = `
              function makeEl(tag, text, className) {
                const el = {
                  tag,
                  textContent: text == null ? "" : String(text),
                  className: className || "",
                  children: [],
                  listeners: {},
                  disabled: false,
                  type: "",
                  append(...kids) {
                    for (const kid of kids) {
                      if (kid != null) el.children.push(kid);
                    }
                  },
                  replaceChildren(...kids) {
                    el.children = kids.filter((kid) => kid != null);
                  },
                  addEventListener(type, fn) {
                    (el.listeners[type] || (el.listeners[type] = [])).push(fn);
                  },
                  click() {
                    const fns = el.listeners.click || [];
                    return Promise.all(fns.map((fn) => fn({ target: el })));
                  },
                };
                return el;
              }
              const node = (tag, text, className) => makeEl(tag, text, className);
              let opsStatusCard = makeEl("div", "", "ops-status-card");
              let opsRebindRequestBtn = null;
              let sidebarOpsPill = null;
              const opsOverallLabels = {};
              const opsHostLabels = {};
              const cliRepinSending = new Map();
              let hostsCatalog = null;
              let reloadingHostsCatalog = false;
              let activeView = "quota";
              const apiCalls = [];
              const toastCalls = [];
              let opsLoadCalls = 0;
              let apiReply = { ok: true, data: { ok: true } };
              async function apiJson(url, options = {}) {
                apiCalls.push({ url, options });
                return apiReply;
              }
              function showToast(text, tone) { toastCalls.push({ text, tone }); }
              async function loadOpsStatus() { opsLoadCalls += 1; }
              function syncReviewRunButtonState() {}
              function syncOpsRebindZcodeOption() {}
              function activeDisplayRoles() { return []; }
              function svgIcon() { return makeEl("svg"); }
              function cliHealthLine() { return ""; }
              function requestCliRepin() {}
              async function loadHostsCatalog() { return null; }
              async function loadHostModes() {}
              async function loadModelsCatalog() {}
              function renderQuotaDashboard() {}
              function renderActiveWorkspace() {}

              ${renderSrc}

              function walk(el, out = []) {
                if (!el || typeof el !== "object") return out;
                out.push(el);
                for (const child of el.children || []) walk(child, out);
                return out;
              }
              function renderUpgrade(us, capabilities = { gracefulReload: { wired: true } }, extra = {}) {
                opsStatusCard.replaceChildren();
                apiCalls.length = 0;
                toastCalls.length = 0;
                opsLoadCalls = 0;
                apiReply = { ok: true, data: { ok: true } };
                renderOpsCard({
                  overallStatus: "healthy",
                  servicesOk: true,
                  deploymentId: "TEAMUP-V070-LOCAL",
                  hosts: {},
                  capabilities,
                  upgradeStatus: us,
                  ...extra,
                });
                const all = walk(opsStatusCard);
                const item = all.find((el) => el.className === "ops-lock-item"
                  && walk(el).some((child) => child.tag === "strong" && child.textContent === "版本升级状态"));
                assert.ok(item, "upgrade status item not rendered");
                const nodes = walk(item);
                const status = nodes.find((el) => el.tag === "span" && el.className === "ops-host-reason");
                const button = nodes.find((el) => el.tag === "button");
                return { item, statusText: status ? status.textContent : null, button };
              }

              (async () => {
                let ui = renderUpgrade({ state: "idle", version: "0.7.0", lastGood: { snapshotReady: true } });
                assert.strictEqual(ui.statusText, "运行正常（v0.7.0） · 回滚快照就绪");
                assert.strictEqual(ui.button && ui.button.textContent, "优雅换版重启");
                await ui.button.click();
                assert.strictEqual(apiCalls.length, 1);
                assert.strictEqual(apiCalls[0].url, "/api/ops/drain");
                assert.strictEqual(apiCalls[0].options.method, "POST");
                assert.strictEqual(JSON.stringify(apiCalls[0].options.body),
                  JSON.stringify({ action: "start", reload: true, reason: "workbench_ops" }));
                assert.strictEqual(toastCalls.length, 1);
                assert.strictEqual(toastCalls[0].tone, "ok");
                assert.strictEqual(opsLoadCalls, 1);

                ui = renderUpgrade({ state: "idle", version: "0.7.0", lastGood: { snapshotReady: false } });
                assert.strictEqual(ui.statusText, "运行正常（v0.7.0）");
                assert.strictEqual(ui.button && ui.button.textContent, "优雅换版重启");

                ui = renderUpgrade({ state: "draining", active: { total: 3 } });
                assert.strictEqual(ui.statusText, "排空中（等待 3 项在跑任务落盘）");
                assert.strictEqual(ui.button && ui.button.textContent, "取消排空");
                await ui.button.click();
                assert.strictEqual(apiCalls.length, 1);
                assert.strictEqual(apiCalls[0].url, "/api/ops/drain");
                assert.strictEqual(apiCalls[0].options.method, "POST");
                assert.strictEqual(JSON.stringify(apiCalls[0].options.body), JSON.stringify({ action: "cancel" }));
                assert.strictEqual(toastCalls.length, 1);
                assert.strictEqual(toastCalls[0].tone, "ok");
                assert.strictEqual(opsLoadCalls, 1);

                ui = renderUpgrade({ state: "draining" });
                assert.strictEqual(ui.statusText, "排空中（等待 0 项在跑任务落盘）");

                ui = renderUpgrade({ state: "reloading" });
                assert.strictEqual(ui.statusText, "正在原地换版重启…");
                assert.strictEqual(ui.button, undefined);

                ui = renderUpgrade({ state: "rolled_back", rolledBackToVersion: "0.6.9", reason: "health_probe_failed" });
                assert.strictEqual(ui.statusText, "已自动回滚至稳定版 0.6.9（health_probe_failed）");
                assert.strictEqual(ui.button && ui.button.textContent, "优雅换版重启");
                ui = renderUpgrade({ state: "rolled_back", lastGood: { version: "0.6.8" }, reason: "" });
                assert.strictEqual(ui.statusText, "已自动回滚至稳定版 0.6.8");

                ui = renderUpgrade({ state: "failed", reason: "new_version_crash" });
                assert.strictEqual(ui.statusText, "换版失败：new_version_crash");
                assert.strictEqual(ui.button && ui.button.textContent, "优雅换版重启");
                ui = renderUpgrade({ state: "failed" });
                assert.strictEqual(ui.statusText, "换版失败：请检查日志");

                for (const us of [{ state: "idle", version: "0.7.0" }, { state: "draining", active: { total: 1 } }]) {
                  ui = renderUpgrade(us, { gracefulReload: { wired: false } });
                  assert.strictEqual(ui.button, undefined);
                }
                ui = renderUpgrade({ state: "idle", version: "0.7.0" }, {});
                assert.strictEqual(ui.button, undefined);

                ui = renderUpgrade({ state: "failed", reason: "crash" });
                apiReply = { ok: false, data: { error: "busy" } };
                await ui.button.click();
                assert.strictEqual(toastCalls.length, 1);
                assert.strictEqual(toastCalls[0].tone, "warn");
                assert.strictEqual(opsLoadCalls, 0);
                assert.strictEqual(ui.button.disabled, false);
              })();
            `;
            const ctx = vm.createContext({ console, assert });
            const result = vm.runInContext(testSource, ctx, { filename: "workbench-reload-ui-vm.js" });
            Promise.resolve(result).then(
              () => console.log("WORKBENCH_RELOAD_UI_OK"),
              (err) => { console.error(err && err.stack ? err.stack : err); process.exit(1); },
            );
        """)
        proc = subprocess.run(
            ["node", "-e", node_script, str(ROOT / "window" / "kimi_vendor" / "workbench.js")],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        self.assertIn("WORKBENCH_RELOAD_UI_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
