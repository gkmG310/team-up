"""v0.6.6 managed Kimi Code credential renewal backend tests.

Covers anti-phishing device-flow capture, POST/GET credential-dialog state
machine, renew idempotency / 401 fencing, two-step switch confirmation, pure
read-only quota peeks, refresh auto-renew filtering, status capabilities, and
the Windows transactional CAS regression for trisession.kimi_renewal.run_login.
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from teamupd.kimi_auth import (
    KimiRenewalManager,
    LoginCapture,
    kimi_device_challenge,
)
from teamupd.quota_bridge import QuotaAndModelBridge
from teamupd.scheduler import DispatchScheduler
from teamupd.server import TeamUpApp, TeamUpHTTPServer
from teamupd.store import TeamUpStore
from teamupd.workers import HostCliInfo
from trisession import kimi_renewal
from trisession.headless_job import HeadlessProcessResult, run_headless_process


def _write_credential(home: Path, *, region: str = "mainland-cn", expires_at: float | None = None,
                      access: str = "fixture-access", refresh: str = "fixture-refresh") -> Path:
    root = home / ".kimi-code"
    root.mkdir(parents=True, exist_ok=True)
    if region == "global" and not (root / "region").exists():
        (root / "region").write_text("global", encoding="ascii")
    profile = kimi_renewal.managed_profile(home)
    profile.credential.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": time.time() - 600 if expires_at is None else expires_at,
    }
    profile.credential.write_text(json.dumps(payload), encoding="utf-8")
    return profile.credential


def _wait_for(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


class LoginCaptureTests(unittest.TestCase):
    def test_exact_labels_whitelisted_urls_and_anti_phishing(self) -> None:
        capture = LoginCapture()
        capture._parse(b"Opening browser for Kimi device login: https://kimi.com/device")
        capture._parse(b"If the browser did not open, paste the URL above and enter code: AB12-CD34")
        self.assertEqual(capture.snapshot(), ("AB12-CD34", "https://kimi.com/device", False))
        self.assertTrue(capture.saw_challenge())
        for url in (
            "http://kimi.com/device",
            "https://kimi.com.evil.test/device",
            "https://evil@kimi.com/device",
            "https://kimi.com:443/device",
            "https://kimi.com/device?redirect=https://evil.test",
            "https://kimi.com/device#fragment",
            "https://kimi.com/%2fsecret",
            "https://kimi.com/redirect/evil",
            "https://www.evil.kimi.com/code?user_code=AB12-CD34",
            "https://kimi.com/device?user_code=AB12-CD34&redirect=https://evil.test",
            "https://kimi.com/device?user_code=AB12-CD34&user_code=AB12-CD34",
            "https://kimi.com/device?token=secret",
            "https://kimi.com/device?user_code=AB12-CD34#x",
        ):
            with self.subTest(url=url):
                self.assertIsNone(capture._safe_url(url))
                self.assertIsNone(LoginCapture._parse_url(url)[0])
        self.assertEqual(capture._safe_url("https://kimi.ai/device"), "https://kimi.ai/device")
        self.assertEqual(capture._safe_url("https://www.kimi.com/code"), "https://www.kimi.com/code")
        self.assertEqual(capture._safe_url("https://www.kimi.ai/code"), "https://www.kimi.ai/code")
        self.assertEqual(capture._safe_url("https://www.kimi.com/code/authorize_device"),
                         "https://www.kimi.com/code/authorize_device")

    def test_url_user_code_match_is_required_and_query_is_stripped(self) -> None:
        capture = LoginCapture()
        capture._parse(
            b"Opening browser for Kimi device login: "
            b"https://www.kimi.com/code/authorize_device?user_code=AB12-CD34"
        )
        self.assertEqual(capture.snapshot()[:2], (None, None))
        capture._parse(b"If the browser did not open, paste the URL above and enter code: AB12-CD34")
        self.assertEqual(
            capture.snapshot()[:2],
            ("AB12-CD34", "https://www.kimi.com/code/authorize_device"),
        )
        for bad in (
            "https://www.kimi.com/code/authorize_device?user_code=ZZZZ",
            "https://www.kimi.com/code/authorize_device?user_code=AB12-CD34&redirect=https://evil.test",
            "https://www.kimi.com/code/authorize_device?user_code=AB12-CD34#x",
        ):
            with self.subTest(bad=bad):
                challenge = LoginCapture()
                challenge._parse(("Opening browser for Kimi device login: " + bad).encode())
                challenge._parse(b"If the browser did not open, paste the URL above and enter code: AB12-CD34")
                self.assertEqual(challenge.snapshot()[0], "AB12-CD34")
                self.assertIsNone(challenge.snapshot()[1])

        # Code arriving before the URL must still match and validate consistently.
        reversed_ok = LoginCapture()
        reversed_ok._parse(b"enter code: AB12-CD34")
        reversed_ok._parse(
            b"Opening browser for Kimi device login: "
            b"https://www.kimi.com/code/authorize_device?user_code=AB12-CD34"
        )
        self.assertEqual(
            reversed_ok.snapshot()[:2],
            ("AB12-CD34", "https://www.kimi.com/code/authorize_device"),
        )
        reversed_mismatch = LoginCapture()
        reversed_mismatch._parse(b"enter code: AB12-CD34")
        reversed_mismatch._parse(
            b"Opening browser for Kimi device login: "
            b"https://www.kimi.com/code/authorize_device?user_code=ZZZZ"
        )
        self.assertEqual(reversed_mismatch.snapshot()[:2], ("AB12-CD34", None))

    def test_secrets_not_retained_and_config_error_detected(self) -> None:
        capture = LoginCapture()
        capture._parse(b"token=SECRET email=user@example.com enter code: SECRET")
        capture._parse(b"Invalid configuration: config.toml token=SECRET user@example.com")
        code, url, config_error = capture.snapshot()
        self.assertIsNone(code)
        self.assertIsNone(url)
        self.assertTrue(config_error)
        for value in (
            b"enter code: abcdef",
            b"enter code: SECRETSECRETSECRETSECRETSECRET",
            b"noise enter code: AB12-CD34",
            b"enter code: AB12-CD34 token",
        ):
            capture._parse(value)
        self.assertIsNone(capture.snapshot()[0])

    def test_feed_bounds_lines_and_device_challenge_enforces_region(self) -> None:
        capture = LoginCapture()
        capture.feed("stdout", b"x" * (LoginCapture._LINE_LIMIT + 10) + b"\n")
        capture.feed(
            "stderr",
            b"Opening browser for Kimi device login: https://kimi.com/device\n"
            b"If the browser did not open, paste the URL above and enter code: AB12-CD34\n",
        )
        self.assertEqual(capture.snapshot(), ("AB12-CD34", "https://kimi.com/device", False))
        self.assertEqual(kimi_device_challenge(capture, "mainland-cn"),
                         ("AB12-CD34", "https://kimi.com/device"))
        self.assertEqual(kimi_device_challenge(capture, "global"), (None, None))
        self.assertEqual(kimi_device_challenge(capture, "mars"), (None, None))

        global_capture = LoginCapture()
        global_capture.feed(
            "stderr",
            b"Opening browser for Kimi device login: https://www.kimi.ai/code\n"
            b"If the browser did not open, paste the URL above and enter code: GLOB-1234\n",
        )
        self.assertEqual(kimi_device_challenge(global_capture, "global"),
                         ("GLOB-1234", "https://www.kimi.ai/code"))
        self.assertEqual(kimi_device_challenge(global_capture, "mainland-cn"), (None, None))


class KimiRenewalManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        _write_credential(self.home)
        self.pool_id = kimi_renewal.POOL_ID
        self._doctor_patch = patch(
            "teamupd.kimi_auth.run_headless_process",
            return_value=HeadlessProcessResult("exited", 0, b"", b""),
        )
        self._doctor_patch.start()
        self.addCleanup(self._doctor_patch.stop)

    def _manager(self, **kwargs) -> KimiRenewalManager:
        kwargs.setdefault("home_dir", self.home)
        kwargs.setdefault("platform_supported", True)
        return KimiRenewalManager(**kwargs)

    def test_capability_status_and_default_cli_resolver(self) -> None:
        manager = self._manager(platform_supported=True)
        self.assertEqual(manager.capability_status(), {
            "wired": True,
            "supported": True,
            "modes": ["renew", "switch"],
            "source": "local_kimi_cli",
        })
        disabled = self._manager(platform_supported=False)
        self.assertFalse(disabled.capability_status()["supported"])

        fake_exe = self.home / "kimi.exe"
        fake_exe.write_bytes(b"")
        fake_adapter = Mock()
        fake_adapter.discover_exe.return_value = (str(fake_exe), {}, "")
        fake_registry = Mock()
        fake_registry.get.return_value = fake_adapter
        with patch("teamupd.kimi_auth.get_registry", return_value=fake_registry):
            resolved = self._manager(cli_resolver=None)
            self.assertEqual(resolved._resolve_cli_exe(), str(fake_exe))
        fake_registry.get.assert_called_once_with("kimicode")
        fake_adapter.discover_exe.assert_called_once_with()

    def test_post_validation_unavailable_dismissed_and_region_mismatch(self) -> None:
        manager = self._manager()
        body = {"role": "kimicode", "poolId": self.pool_id}
        cases = [
            ({}, 400, "bad_credential_dialog_request"),
            ({"poolId": self.pool_id}, 400, "bad_credential_dialog_request"),
            ({"role": "zcode", "poolId": self.pool_id}, 400, "unsupported_credential_role"),
            ({**body, "extra": 1}, 400, "bad_credential_dialog_request"),
            ({**body, "mode": "manual"}, 400, "bad_credential_dialog_request"),
            ({**body, "confirmation": "confirm-" + "a" * 32}, 400, "bad_credential_dialog_request"),
            ({**body, "region": "mars"}, 400, "bad_credential_dialog_request"),
            ({**body, "poolId": "other-pool"}, 409, "credential_dialog_unavailable"),
        ]
        for data, status, code in cases:
            with self.subTest(data=data):
                got_status, payload = manager.handle_post(data)
                self.assertEqual((got_status, payload.get("code")), (status, code))
        disabled = self._manager(platform_supported=False)
        status, payload = disabled.handle_post(body)
        self.assertEqual((status, payload["code"]), (409, "credential_dialog_unavailable"))
        global_manager = self._manager()
        _write_credential(self.home, region="global")
        status, payload = global_manager.handle_post({**body, "region": "mainland-cn"})
        self.assertEqual((status, payload["code"]), (409, "kimi_region_mismatch"))

        # Dismissed managed account is disabled even without cc-switch existing earlier.
        cc_dir = self.root / "cc-switch"
        cc_dir.mkdir()
        (cc_dir / "kimi_accounts.json").write_text(
            json.dumps({"dismissed": [kimi_renewal.MANAGED_ACCOUNT]}), encoding="utf-8"
        )
        dismissed = self._manager(cc_switch_dir=cc_dir)
        status, payload = dismissed.handle_post(body)
        self.assertEqual((status, payload["code"]), (409, "credential_dialog_unavailable"))
        # Missing cc-switch directory is allowed.
        missing = self._manager(cc_switch_dir=self.root / "missing-cc")
        status, payload = missing.handle_post({"role": "kimicode", "poolId": self.pool_id, "mode": "switch"})
        self.assertEqual((status, payload["state"]), (200, "confirmation_required"))

        bad_home = self.root / "bad-home"
        (bad_home / ".kimi-code").mkdir(parents=True)
        (bad_home / ".kimi-code" / "config.toml").write_text("broken = [", encoding="utf-8")
        bad = self._manager(home_dir=bad_home)
        status, payload = bad.handle_post(body)
        self.assertEqual((status, payload["code"]), (409, "kimi_config_invalid"))

    def test_renew_idempotent_401_force_on_401_and_completion_projection(self) -> None:
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)
        calls: list[dict] = []

        def run_login(home, *, region, mode, launch, cancelled, saw_challenge,
                      force_on_401=False, expected_digest=None):
            calls.append({
                "home": home, "region": region, "mode": mode, "cancelled": cancelled,
                "saw_challenge": saw_challenge, "force_on_401": force_on_401,
                "expected_digest": expected_digest,
            })
            started.set()
            finish.wait(timeout=4)
            return True

        refresh_calls: list[int] = []

        def refresh():
            refresh_calls.append(1)
            return {"cache": {"stale": False}, "pools": {
                self.pool_id: {"status": "ok", "subPools": [{"name": "5 小时额度", "pct": 80}]},
            }}

        manager = self._manager(run_login_fn=run_login, refresh_quota_fn=refresh)
        profile = kimi_renewal.managed_profile(self.home)
        expected_digest = kimi_renewal.credential_digest(profile)
        body = {"role": "kimicode", "poolId": self.pool_id, "region": "mainland-cn"}

        status, payload = manager.handle_post(
            body,
            current_pool={"errorNote": "credential_rejected_401"},
            rejected_401_digest=expected_digest,
        )
        self.assertEqual((status, payload["state"]), (202, "active"))
        receipt = payload["loginReceipt"]
        self.assertRegex(receipt, r"^login-[a-f0-9]{24}$")
        self.assertTrue(started.wait(timeout=2))
        self.assertEqual(calls[0]["force_on_401"], True)
        self.assertEqual(calls[0]["expected_digest"], expected_digest)
        self.assertEqual(calls[0]["mode"], "renew")
        self.assertEqual(calls[0]["region"], "mainland-cn")

        # Same (region, mode) returns active receipt idempotently without relaunching.
        status, same = manager.handle_post(body)
        self.assertEqual((status, same["state"], same["loginReceipt"]), (202, "active", receipt))
        self.assertEqual(len(calls), 1)

        # Conflicting mode while renew is active is busy.
        status, busy = manager.handle_post({**body, "mode": "switch"})
        self.assertEqual((status, busy["code"]), (409, "credential_dialog_busy"))

        get_status, active = manager.handle_get(receipt)
        self.assertEqual((get_status, active["state"]), (200, "active"))
        self.assertNotIn("capture", active)
        self.assertNotIn("ended", active)
        self.assertNotIn("finished", active)

        finish.set()
        self.assertTrue(_wait_for(lambda: manager.handle_get(receipt)[1]["state"] == "completed"))
        _, completed = manager.handle_get(receipt)
        self.assertEqual((completed["renewed"], completed["quotaRefreshed"]), (True, True))
        self.assertEqual(len(refresh_calls), 1)
        self.assertNotIn("capture", completed)
        self.assertNotIn("ended", completed)
        self.assertNotIn("userCode", completed)

    def test_refreshing_projects_active_and_empty_or_stale_quota_not_refreshed(self) -> None:
        refresh_started, release_refresh = threading.Event(), threading.Event()
        self.addCleanup(release_refresh.set)

        def run_login(home, *, region, mode, launch, cancelled, saw_challenge,
                      force_on_401=False, expected_digest=None):
            return False

        def refresh():
            refresh_started.set()
            release_refresh.wait(timeout=4)
            return {"cache": {"stale": False}, "pools": {self.pool_id: {"status": "ok", "subPools": []}}}

        manager = self._manager(run_login_fn=run_login, refresh_quota_fn=refresh)
        status, payload = manager.handle_post({"role": "kimicode", "poolId": self.pool_id})
        self.assertEqual(status, 202)
        receipt = payload["loginReceipt"]
        self.assertTrue(refresh_started.wait(timeout=2))
        self.assertTrue(_wait_for(lambda: manager._login.get("state") == "refreshing"))
        _, projected = manager.handle_get(receipt)
        self.assertEqual(projected["state"], "active")
        release_refresh.set()
        self.assertTrue(_wait_for(lambda: manager.handle_get(receipt)[1]["state"] == "completed"))
        _, completed = manager.handle_get(receipt)
        self.assertEqual((completed["renewed"], completed["quotaRefreshed"]), (False, False))

        stale_manager = self._manager(
            run_login_fn=run_login,
            refresh_quota_fn=lambda: {"cache": {"stale": True}, "pools": {
                self.pool_id: {"status": "ok", "subPools": [{"pct": 90}]},
            }},
        )
        _, stale_payload = stale_manager.handle_post({"role": "kimicode", "poolId": self.pool_id})
        stale_receipt = stale_payload["loginReceipt"]
        self.assertTrue(_wait_for(lambda: stale_manager.handle_get(stale_receipt)[1]["state"] == "completed"))
        self.assertFalse(stale_manager.handle_get(stale_receipt)[1]["quotaRefreshed"])

    def test_failure_mapping_for_kimi_auth_errors(self) -> None:
        for code, expected in (
            ("kimi_credential_changed", "kimi_credential_changed"),
            ("kimi_config_invalid", "kimi_config_invalid"),
            ("weird_error", "login_process_failed"),
        ):
            with self.subTest(code=code):
                def run_login(home, *, region, mode, launch, cancelled, saw_challenge,
                              force_on_401=False, expected_digest=None, _code=code):
                    raise kimi_renewal.KimiAuthError(_code)

                manager = self._manager(run_login_fn=run_login, refresh_quota_fn=lambda: {})
                status, payload = manager.handle_post({"role": "kimicode", "poolId": self.pool_id})
                self.assertEqual(status, 202)
                receipt = payload["loginReceipt"]
                self.assertTrue(_wait_for(
                    lambda m=manager, r=receipt: m.handle_get(r)[1].get("state") == "failed"
                ))
                _, failed = manager.handle_get(receipt)
                self.assertEqual(failed["errorCode"], expected)
                self.assertTrue(failed["errorMessage"])
                self.assertNotIn("capture", failed)
                self.assertNotIn("ended", failed)

    def test_switch_confirmation_expiry_scope_and_single_use(self) -> None:
        calls: list[dict] = []

        started = threading.Event()

        def run_login(home, *, region, mode, launch, cancelled, saw_challenge,
                      force_on_401=False, expected_digest=None):
            calls.append({"region": region, "mode": mode})
            started.set()
            return True

        manager = self._manager(run_login_fn=run_login, refresh_quota_fn=lambda: {
            "cache": {"stale": False},
            "pools": {self.pool_id: {"status": "ok", "subPools": [{"pct": 90}]}},
        })
        body = {"role": "kimicode", "poolId": self.pool_id, "mode": "switch"}

        # Cross-pool request is unavailable before nonce handling.
        status, payload = manager.handle_post({**body, "poolId": "other"})
        self.assertEqual((status, payload["code"]), (409, "credential_dialog_unavailable"))

        with patch("teamupd.kimi_auth.time.monotonic", return_value=1000.0):
            status, challenge = manager.handle_post(body)
        self.assertEqual((status, challenge["state"]), (200, "confirmation_required"))
        nonce = challenge["confirmation"]
        self.assertRegex(nonce, r"^confirm-[0-9a-f]{32}$")
        self.assertEqual(calls, [])

        # Wrong nonce is rejected.
        status, payload = manager.handle_post({**body, "confirmation": "confirm-" + "0" * 32})
        self.assertEqual((status, payload["code"]), (409, "credential_confirmation_invalid"))

        # Expired after 60 seconds.
        with patch("teamupd.kimi_auth.time.monotonic", return_value=1061.0):
            status, payload = manager.handle_post({**body, "confirmation": nonce})
        self.assertEqual((status, payload["code"]), (409, "credential_confirmation_invalid"))

        # Region change invalidates the bound scope.
        with patch("teamupd.kimi_auth.time.monotonic", return_value=1000.0):
            status, challenge2 = manager.handle_post(body)
        nonce2 = challenge2["confirmation"]
        (self.home / ".kimi-code" / "region").write_text("global", encoding="ascii")
        with patch("teamupd.kimi_auth.time.monotonic", return_value=1001.0):
            status, payload = manager.handle_post({**body, "confirmation": nonce2})
        self.assertEqual((status, payload["code"]), (409, "credential_confirmation_invalid"))
        (self.home / ".kimi-code" / "region").write_text("mainland-cn", encoding="ascii")

        # Valid proof starts exactly once; nonce is cleared after use.
        with patch("teamupd.kimi_auth.time.monotonic", return_value=1000.0):
            status, challenge3 = manager.handle_post(body)
        nonce3 = challenge3["confirmation"]
        with patch("teamupd.kimi_auth.time.monotonic", return_value=1002.0):
            status, started_payload = manager.handle_post({**body, "confirmation": nonce3})
        self.assertEqual((status, started_payload["state"]), (202, "active"))
        self.assertTrue(started.wait(timeout=2))
        self.assertEqual(len(calls), 1)
        receipt = started_payload["loginReceipt"]
        self.assertTrue(_wait_for(lambda: manager.handle_get(receipt)[1]["state"] == "completed"))
        status, payload = manager.handle_post({**body, "confirmation": nonce3})
        self.assertEqual((status, payload["code"]), (409, "credential_confirmation_invalid"))
        self.assertEqual(len(calls), 1)

    def test_switch_challenge_exposed_while_active_and_browser_opened_once(self) -> None:
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)
        opened: list[str] = []
        process_calls: list[dict] = []

        def fake_process(argv, cwd, *, timeout, output_limit=8 * 1024 * 1024, cancelled=None,
                         env=None, on_output=None, **kwargs):
            process_calls.append({
                "argv": list(argv), "cwd": cwd, "timeout": timeout,
                "output_limit": output_limit, "env": dict(env or {}),
            })
            if "doctor" in argv:
                return HeadlessProcessResult("exited", 0, b"", b"")
            if on_output is not None:
                on_output(
                    "stderr",
                    b"Opening browser for Kimi device login: "
                    b"https://www.kimi.com/code/authorize_device?user_code=AB12-CD34\n"
                    b"If the browser did not open, paste the URL above and enter code: AB12-CD34\n",
                )
                on_output(
                    "stderr",
                    b"Opening browser for Kimi device login: "
                    b"https://www.kimi.com/code/authorize_device?user_code=AB12-CD34\n"
                    b"If the browser did not open, paste the URL above and enter code: AB12-CD34\n",
                )
            started.set()
            finish.wait(timeout=4)
            return HeadlessProcessResult("exited", 0, b"", b"")

        def run_login(home, *, region, mode, launch, cancelled, saw_challenge,
                      force_on_401=False, expected_digest=None):
            result = launch(home, region, 300)
            return result.status == "exited" and result.exit_code == 0

        manager = self._manager(
            cli_resolver=lambda: str(self.root / "kimi.exe"),
            run_login_fn=run_login,
            open_browser=opened.append,
            refresh_quota_fn=lambda: {
                "cache": {"stale": False},
                "pools": {self.pool_id: {"status": "ok", "subPools": [{"pct": 90}]}},
            },
        )
        body = {"role": "kimicode", "poolId": self.pool_id, "mode": "switch"}
        status, challenge = manager.handle_post(body)
        self.assertEqual(status, 200)
        with patch("teamupd.kimi_auth.run_headless_process", side_effect=fake_process):
            status, started_payload = manager.handle_post(
                {**body, "confirmation": challenge["confirmation"]}
            )
            self.assertEqual((status, started_payload["state"]), (202, "active"))
            self.assertTrue(started.wait(timeout=2))
            receipt = started_payload["loginReceipt"]
            _, active = manager.handle_get(receipt)
            self.assertEqual(active["state"], "active")
            self.assertEqual(active["userCode"], "AB12-CD34")
            self.assertEqual(active["verificationUrl"], "https://www.kimi.com/code/authorize_device")
            self.assertEqual(opened, ["https://www.kimi.com/code/authorize_device?user_code=AB12-CD34"])
            finish.set()
            self.assertTrue(_wait_for(lambda: manager.handle_get(receipt)[1]["state"] == "completed"))
            _, completed = manager.handle_get(receipt)
            self.assertNotIn("userCode", completed)
            self.assertNotIn("verificationUrl", completed)
        self.assertEqual(len(opened), 1)
        login_call = next(call for call in process_calls if "login" in call["argv"])
        self.assertEqual(login_call["argv"][-3:], ["login", "--region", "mainland-cn"])
        self.assertEqual(login_call["cwd"], self.home)
        self.assertEqual(login_call["env"]["PATH"], "")
        self.assertIn("KIMI_CODE_HOME", login_call["env"])

    def test_doctor_failure_safe_env_and_login_launch_contract(self) -> None:
        calls: list[dict] = []
        stage_holder: list[Path] = []

        def fake_process(argv, cwd, *, timeout, output_limit=8 * 1024 * 1024, cancelled=None,
                         env=None, on_output=None, **kwargs):
            calls.append({
                "argv": list(argv), "cwd": cwd, "timeout": timeout,
                "output_limit": output_limit, "env": dict(env or {}),
            })
            if "doctor" in argv:
                return HeadlessProcessResult("exited", 1, b"", b"")
            return HeadlessProcessResult("exited", 0, b"", b"")

        manager = self._manager(cli_resolver=lambda: str(self.root / "kimi.exe"))
        with patch.dict(os.environ, {
            "NODE_OPTIONS": "--inspect=evil",
            "TEAMUP_CLI_TOKEN": "daemon-secret-token",
            "KIMI_CODE_HOME": "C:/evil-home",
            "HTTP_PROXY": "http://127.0.0.1:9999",
        }, clear=False):
            with patch("teamupd.kimi_auth.run_headless_process", side_effect=fake_process):
                with self.assertRaisesRegex(kimi_renewal.KimiAuthError, "^kimi_config_invalid$"):
                    manager._run_managed_kimi_login(
                        "mainland-cn", "renew", LoginCapture(), lambda: False
                    )
        doctor = calls[0]
        self.assertEqual(doctor["argv"], [str(self.root / "kimi.exe"), "doctor", "config"])
        self.assertEqual((doctor["timeout"], doctor["output_limit"]), (15, 64 * 1024))
        self.assertEqual(doctor["cwd"], self.home)
        self.assertNotIn("NODE_OPTIONS", doctor["env"])
        self.assertNotIn("TEAMUP_CLI_TOKEN", doctor["env"])
        self.assertNotIn("KIMI_CODE_HOME", doctor["env"])
        self.assertEqual(doctor["env"].get("HTTP_PROXY"), "http://127.0.0.1:9999")

        launch_calls: list[dict] = []

        def fake_process_ok(argv, cwd, *, timeout, output_limit=8 * 1024 * 1024, cancelled=None,
                            env=None, on_output=None, **kwargs):
            launch_calls.append({
                "argv": list(argv), "cwd": cwd, "timeout": timeout,
                "output_limit": output_limit, "env": dict(env or {}),
            })
            return HeadlessProcessResult("exited", 0, b"", b"")

        def fake_run_login(home, *, region, mode, launch, cancelled, saw_challenge,
                           force_on_401=False, expected_digest=None):
            stage = self.root / "stage-fixture"
            stage.mkdir(exist_ok=True)
            stage_holder.append(stage)
            launch(stage, region, 60)
            return {"force_on_401": force_on_401, "expected_digest": expected_digest}

        manager.run_login_fn = fake_run_login
        with patch.dict(os.environ, {"NODE_OPTIONS": "--inspect=evil", "TEAMUP_SECRET": "nope"}, clear=False):
            with patch("teamupd.kimi_auth.run_headless_process", side_effect=fake_process_ok):
                result = manager._run_managed_kimi_login(
                    "mainland-cn", "switch", LoginCapture(), lambda: False,
                    force_on_401=True, expected_digest="abc",
                )
        self.assertEqual(result, {"force_on_401": True, "expected_digest": "abc"})
        login_call = next(call for call in launch_calls if "login" in call["argv"])
        self.assertEqual(login_call["argv"], [
            str(self.root / "kimi.exe"), "login", "--region", "mainland-cn",
        ])
        self.assertEqual(login_call["cwd"], self.home)
        self.assertEqual(login_call["timeout"], 60)
        self.assertEqual(login_call["output_limit"], 64 * 1024)
        self.assertEqual(login_call["env"]["PATH"], "")
        self.assertEqual(login_call["env"]["KIMI_CODE_HOME"], str(self.root / "stage-fixture"))
        self.assertNotIn("NODE_OPTIONS", login_call["env"])
        self.assertNotIn("TEAMUP_SECRET", login_call["env"])

    def test_peek_status_is_read_only_and_reports_active_then_failed_60s(self) -> None:
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)

        def run_login(home, *, region, mode, launch, cancelled, saw_challenge,
                      force_on_401=False, expected_digest=None):
            started.set()
            finish.wait(timeout=4)
            raise kimi_renewal.KimiAuthError("kimi_renewal_timeout")

        manager = self._manager(run_login_fn=run_login, refresh_quota_fn=lambda: {})
        with patch("teamupd.kimi_auth.run_headless_process", side_effect=AssertionError("no spawn")):
            self.assertIsNone(manager.peek_status())
        status, payload = manager.handle_post({"role": "kimicode", "poolId": self.pool_id})
        self.assertEqual(status, 202)
        receipt = payload["loginReceipt"]
        self.assertTrue(started.wait(timeout=2))
        with patch("teamupd.kimi_auth.run_headless_process", side_effect=AssertionError("no spawn")):
            peek = manager.peek_status()
            self.assertIsNotNone(peek)
            self.assertEqual((peek["mode"], peek["poolId"], peek["state"], peek["loginReceipt"]),
                             ("renew", self.pool_id, "active", receipt))
        finish.set()
        self.assertTrue(_wait_for(lambda: manager.handle_get(receipt)[1]["state"] == "failed"))
        peek_failed = manager.peek_status()
        self.assertEqual(peek_failed, {
            "mode": "renew",
            "poolId": self.pool_id,
            "state": "failed",
            "errorCode": "kimi_renewal_timeout",
            "loginReceipt": receipt,
        })
        manager._login["ended"] = time.monotonic() - 61
        self.assertIsNone(manager.peek_status())

    def test_maybe_auto_renew_guards_cooldown_confirmation_and_401_digest(self) -> None:
        _write_credential(self.home, expires_at=time.time() - 300)
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)
        calls: list[dict] = []

        def run_login(home, *, region, mode, launch, cancelled, saw_challenge,
                      force_on_401=False, expected_digest=None):
            calls.append({"force_on_401": force_on_401, "expected_digest": expected_digest})
            started.set()
            finish.wait(timeout=4)
            return True

        manager = self._manager(run_login_fn=run_login, refresh_quota_fn=lambda: {})
        profile = kimi_renewal.managed_profile(self.home)
        digest = kimi_renewal.credential_digest(profile)
        snap = {"pools": {self.pool_id: {
            "status": "refresh_pending", "reauthRole": "kimicode",
            "errorNote": "credential_rejected_401",
        }}}
        self.assertIsNone(self._manager(platform_supported=False).maybe_auto_renew(snap))
        self.assertIsNone(manager.maybe_auto_renew({"pools": {self.pool_id: {
            "status": "ok", "reauthRole": "kimicode",
        }}}))
        self.assertIsNone(manager.maybe_auto_renew({"pools": {self.pool_id: {
            "status": "refresh_pending", "reauthRole": "codex",
        }}}))

        # Unexpired switch confirmation blocks automatic renew.
        status, challenge = manager.handle_post({
            "role": "kimicode", "poolId": self.pool_id, "mode": "switch",
        })
        self.assertEqual(status, 200)
        self.assertIsNone(manager.maybe_auto_renew(snap))
        self.assertEqual(calls, [])
        manager._confirmation["expires"] = 0.0

        with patch.object(kimi_renewal, "due_for_renewal", return_value=False) as due:
            failed = manager.maybe_auto_renew(snap, rejected_401_digest=digest)
            self.assertEqual((failed["mode"], failed["poolId"], failed["state"], failed["errorCode"]),
                             ("renew", self.pool_id, "failed", "kimi_renewal_required"))
            due.assert_called_once()
            due.assert_called_with(profile, force_on_401=True)
        self.assertEqual(calls, [])

        active = manager.maybe_auto_renew(snap, rejected_401_digest=digest)
        self.assertTrue(started.wait(timeout=2))
        self.assertEqual(active["state"], "active")
        self.assertEqual(active["mode"], "renew")
        self.assertEqual(calls[0]["force_on_401"], True)
        self.assertEqual(calls[0]["expected_digest"], digest)
        # Active renew is reused idempotently.
        again = manager.maybe_auto_renew(snap, rejected_401_digest=digest)
        self.assertEqual(again["loginReceipt"], active["loginReceipt"])
        self.assertEqual(len(calls), 1)
        finish.set()
        receipt = active["loginReceipt"]
        self.assertTrue(_wait_for(lambda: manager.handle_get(receipt)[1]["state"] == "completed"))
        # Cooldown suppresses immediate re-launch even after completion.
        self.assertIsNone(manager.maybe_auto_renew(snap, rejected_401_digest=digest))
        self.assertEqual(len(calls), 1)

    def test_stop_sets_event_used_as_cancelled(self) -> None:
        manager = self._manager()
        self.assertFalse(manager._stop_event.is_set())
        manager.stop()
        self.assertTrue(manager._stop_event.is_set())


class _StubRuntime:
    name = "local_worktree"


class _FakeQuotaBridge:
    def __init__(self, snapshot: dict | None = None) -> None:
        self.snapshot = snapshot or {
            "ok": True, "provider": "fake", "bindings": {}, "pools": {},
            "cache": {"stale": False},
        }
        self.calls: list[tuple] = []

    def provider_status(self) -> dict:
        return {"name": "fake", "available": True, "degraded": False}

    def role_quota_score(self, role: str) -> float:
        return 80.0

    def invalidate_cache(self) -> None:
        self.calls.append(("invalidate_cache",))

    def get_quota_pools(self, *, force_refresh: bool = False, roles=None) -> dict:
        self.calls.append(("get_quota_pools", bool(force_refresh), roles))
        return dict(self.snapshot)

    def get_cached_quota_pools(self) -> dict:
        self.calls.append(("get_cached_quota_pools",))
        return dict(self.snapshot)

    def get_models(self, *, force_refresh: bool = False, defaults=None) -> dict:
        return {"ok": True, "roles": {}}


class KimiRenewalServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        _write_credential(self.home)
        self.pool_id = kimi_renewal.POOL_ID
        self._doctor_patch = patch(
            "teamupd.kimi_auth.run_headless_process",
            return_value=HeadlessProcessResult("exited", 0, b"", b""),
        )
        self._doctor_patch.start()
        self.addCleanup(self._doctor_patch.stop)

    def _app(self, *, manager: KimiRenewalManager | None = None,
             snapshot: dict | None = None) -> tuple[TeamUpApp, _FakeQuotaBridge]:
        data_dir = self.root / "data"
        store = TeamUpStore(data_dir / "teamup.sqlite3")
        runtime = _StubRuntime()
        bridge = _FakeQuotaBridge(snapshot)
        clis = {
            role: HostCliInfo(role=role, configured=True, exe=f"{role}.exe", status="ready", version="local")
            for role in ("codex", "opencode", "kimicode", "antigravity", "zcode", "dsh")
        }
        scheduler = DispatchScheduler(
            store=store, runtime=runtime, data_root=data_dir,
            quota_bridge=bridge, clis=clis,
        )
        app = TeamUpApp(
            store=store, runtime=runtime, scheduler=scheduler,
            quota_bridge=bridge, static_dir=ROOT / "window" / "kimi_vendor",
            port=0, kimi_renewal_manager=manager,
        )
        return app, bridge

    def _serve(self, app: TeamUpApp):
        httpd = TeamUpHTTPServer(("127.0.0.1", 0), app)
        port = int(httpd.server_address[1])
        app.port = port
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def cleanup():
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=5)
            if getattr(app, "kimi_renewal", None) is not None:
                app.kimi_renewal.stop()

        self.addCleanup(cleanup)
        return port

    def _request(self, port: int, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            headers = {"Origin": f"http://127.0.0.1:{port}"}
            body = None
            if payload is not None:
                body = json.dumps(payload).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return int(resp.status), json.loads(raw.decode("utf-8")) if raw else {}
        finally:
            conn.close()

    def test_status_capabilities_and_default_refresh_quota_fn(self) -> None:
        manager = KimiRenewalManager(home_dir=self.home, platform_supported=True,
                                     run_login_fn=lambda *a, **k: False)
        app, bridge = self._app(manager=manager)
        port = self._serve(app)
        status, body = self._request(port, "GET", "/api/ops/status")
        self.assertEqual(status, 200)
        caps = body["capabilities"]
        self.assertEqual(caps["providerSwitch"], {"wired": False})
        self.assertEqual(caps["kimiRenewal"], {
            "wired": True,
            "supported": True,
            "modes": ["renew", "switch"],
            "source": "local_kimi_cli",
        })

        # Default TeamUpApp manager's refresh hook invalidates cache before forcing refresh.
        default_app, default_bridge = self._app(manager=None)
        self.assertIsInstance(default_app.kimi_renewal, KimiRenewalManager)
        self.assertEqual(default_app.kimi_renewal.capability_status()["wired"], True)
        default_app.kimi_renewal.refresh_quota_fn()
        self.assertEqual(default_bridge.calls[:2], [
            ("invalidate_cache",),
            ("get_quota_pools", True, None),
        ])

    def test_credential_dialog_http_validation_and_receipt_lifecycle(self) -> None:
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)

        def run_login(home, *, region, mode, launch, cancelled, saw_challenge,
                      force_on_401=False, expected_digest=None):
            started.set()
            finish.wait(timeout=4)
            return True

        manager = KimiRenewalManager(
            home_dir=self.home, platform_supported=True, run_login_fn=run_login,
            refresh_quota_fn=lambda: {
                "cache": {"stale": False},
                "pools": {self.pool_id: {"status": "ok", "subPools": [{"pct": 90}]}},
            },
        )
        app, _ = self._app(manager=manager)
        port = self._serve(app)

        for path in (
            "/api/ops/credential-dialog",
            "/api/ops/credential-dialog?foo=bar",
            "/api/ops/credential-dialog?receipt=login-" + "a" * 24 + "&extra=1",
            "/api/ops/credential-dialog?receipt=login-" + "a" * 24 + "&receipt=login-" + "b" * 24,
            "/api/ops/credential-dialog?receipt=not-a-receipt",
        ):
            with self.subTest(path=path):
                status, body = self._request(port, "GET", path)
                self.assertEqual((status, body["code"]), (400, "bad_credential_dialog_request"))
        status, body = self._request(
            port, "GET", "/api/ops/credential-dialog?receipt=login-" + "a" * 24
        )
        self.assertEqual((status, body["code"]), (404, "login_receipt_not_found"))

        for payload, expected in (
            ({}, "bad_credential_dialog_request"),
            ({"role": "zcode", "poolId": self.pool_id}, "unsupported_credential_role"),
            ({"role": "kimicode", "poolId": "nope"}, "credential_dialog_unavailable"),
        ):
            status, body = self._request(port, "POST", "/api/ops/credential-dialog", payload)
            self.assertEqual(status, 400 if expected != "credential_dialog_unavailable" else 409)
            self.assertEqual(body["code"], expected)

        status, body = self._request(
            port, "POST", "/api/ops/credential-dialog",
            {"role": "kimicode", "poolId": self.pool_id, "region": "mainland-cn"},
        )
        self.assertEqual((status, body["state"]), (202, "active"))
        receipt = body["loginReceipt"]
        self.assertTrue(started.wait(timeout=2))
        status, active = self._request(
            port, "GET", "/api/ops/credential-dialog?receipt=" + receipt
        )
        self.assertEqual((status, active["state"]), (200, "active"))
        self.assertNotIn("capture", active)
        self.assertNotIn("ended", active)
        finish.set()
        self.assertTrue(_wait_for(
            lambda: self._request(port, "GET", "/api/ops/credential-dialog?receipt=" + receipt)[1].get("state") == "completed"
        ))
        _, completed = self._request(port, "GET", "/api/ops/credential-dialog?receipt=" + receipt)
        self.assertEqual((completed["renewed"], completed["quotaRefreshed"]), (True, True))

    def test_quota_pools_get_is_readonly_and_refresh_filters_kimicode(self) -> None:
        pool_id = kimi_renewal.POOL_ID
        started, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)
        calls: list[dict] = []

        def run_login(home, *, region, mode, launch, cancelled, saw_challenge,
                      force_on_401=False, expected_digest=None):
            calls.append({"mode": mode, "region": region})
            started.set()
            finish.wait(timeout=4)
            return True

        manager = KimiRenewalManager(
            home_dir=self.home, platform_supported=True, run_login_fn=run_login,
            refresh_quota_fn=lambda: {"cache": {"stale": False}, "pools": {}},
        )
        snapshot = {
            "ok": True, "provider": "fake", "bindings": {"kimicode": pool_id},
            "pools": {pool_id: {
                "id": pool_id, "provider": "kimi_official", "status": "refresh_pending",
                "reauthRole": "kimicode", "reauthRegion": "mainland-cn", "subPools": [],
            }},
            "cache": {"stale": False},
        }
        app, bridge = self._app(manager=manager, snapshot=snapshot)
        port = self._serve(app)

        with patch("teamupd.kimi_auth.run_headless_process", side_effect=AssertionError("spawn")):
            for _ in range(2):
                status, body = self._request(port, "GET", "/api/quota-pools")
                self.assertEqual(status, 200)
                self.assertNotIn("kimiRenewal", body)
            self.assertEqual(calls, [])
            status, body = self._request(
                port, "POST", "/api/quota-pools/refresh", {"roles": ["codex"]}
            )
            self.assertEqual(status, 200)
            self.assertNotIn("kimiRenewal", body)
            self.assertEqual(calls, [])

        status, body = self._request(port, "POST", "/api/quota-pools/refresh", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["kimiRenewal"]["state"], "active")
        self.assertEqual(body["kimiRenewal"]["mode"], "renew")
        self.assertEqual(body["kimiRenewal"]["poolId"], pool_id)
        receipt = body["kimiRenewal"]["loginReceipt"]
        self.assertTrue(started.wait(timeout=2))
        self.assertEqual(calls, [{"mode": "renew", "region": "mainland-cn"}])
        # GET is still read-only and peeks the active receipt without spawning anything.
        with patch("teamupd.kimi_auth.run_headless_process", side_effect=AssertionError("spawn")):
            status, peeked = self._request(port, "GET", "/api/quota-pools")
            self.assertEqual(status, 200)
            self.assertEqual(peeked["kimiRenewal"]["loginReceipt"], receipt)
            self.assertEqual(len(calls), 1)
        finish.set()
        self.assertTrue(_wait_for(lambda: manager.handle_get(receipt)[1]["state"] == "completed"))
        status, after = self._request(port, "GET", "/api/quota-pools")
        self.assertEqual(status, 200)
        self.assertNotIn("kimiRenewal", after)
        status, body = self._request(
            port, "POST", "/api/quota-pools/refresh", {"roles": ["kimicode"]}
        )
        self.assertEqual(status, 200)
        # Completed renew is not active and cooldown suppresses an immediate retry.
        self.assertNotIn("kimiRenewal", body)


@unittest.skipUnless(os.name == "nt", "requires Windows Job Object and transactional NTFS")
class KimiRenewalTransactionalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.home = Path(self.folder.name)
        self.profile = kimi_renewal.managed_profile(self.home)
        self.profile.credential.parent.mkdir(parents=True)
        self.profile.root.joinpath("device_id").write_bytes(b"fixture-local-device")
        self.config = self.profile.root / "config.toml"
        self.config.write_bytes(b"telemetry = false\n")
        self.previous = self.token("fixture-before")
        self.updated = self.token("fixture-after", ttl=900)
        self.profile.credential.write_bytes(self.previous)

    def token(self, label: str, *, ttl: int = 300) -> bytes:
        return json.dumps({
            "access_token": label + "-access",
            "refresh_token": label + "-refresh",
            "expires_at": int(time.time()) + ttl,
        }).encode()

    def run_login(self, mode, launch, *, cancelled=lambda: False, saw_challenge=lambda: False,
                  force_on_401=False, expected_digest=None):
        return kimi_renewal.run_login(
            self.home, region="mainland-cn", mode=mode, launch=launch,
            cancelled=cancelled, saw_challenge=saw_challenge,
            force_on_401=force_on_401, expected_digest=expected_digest,
        )

    def test_renew_serializes_native_write_and_does_not_import_staged_config(self) -> None:
        seen = []

        def launch(stage, region, timeout):
            self.assertEqual((region, timeout), ("mainland-cn", 60))
            staged = stage / "credentials" / "kimi-code.json"
            self.assertEqual(staged.read_bytes(), self.previous)
            self.assertEqual((stage / "device_id").read_bytes(), b"fixture-local-device")
            with self.assertRaises(OSError):
                self.profile.credential.write_bytes(b"unrelated concurrent writer")
            staged.write_bytes(self.updated)
            (stage / "config.toml").write_bytes(b"new cli config")
            seen.append(stage)
            return HeadlessProcessResult("exited", 0, b"", b"")

        self.assertTrue(self.run_login("renew", launch))
        self.assertEqual(self.profile.credential.read_bytes(), self.updated)
        self.assertEqual(self.config.read_bytes(), b"telemetry = false\n")
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0].exists())

    def test_renew_fresh_noop_challenge_rollback_and_401_digest_fence(self) -> None:
        self.assertFalse(self.run_login(
            "renew", lambda *_: HeadlessProcessResult("exited", 0, b"", b"")
        ))
        with self.assertRaisesRegex(kimi_renewal.KimiAuthError, "^kimi_renewal_required$"):
            self.run_login(
                "renew", lambda *_: HeadlessProcessResult("cancelled", 1, b"", b""),
                saw_challenge=lambda: True,
            )
        self.assertEqual(self.profile.credential.read_bytes(), self.previous)

        expected_digest = kimi_renewal.credential_digest(self.profile)
        self.profile.credential.write_bytes(self.token("fixture-changed", ttl=900))
        changed = self.profile.credential.read_bytes()
        with self.assertRaisesRegex(kimi_renewal.KimiAuthError, "^kimi_credential_changed$"):
            self.run_login(
                "renew", lambda *_: HeadlessProcessResult("exited", 0, b"", b""),
                force_on_401=True, expected_digest=expected_digest,
            )
        self.assertEqual(self.profile.credential.read_bytes(), changed)

    def test_switch_rejects_native_change_and_expired_or_unverified_results(self) -> None:
        def launch_change(stage, *_):
            staged = stage / "credentials" / "kimi-code.json"
            self.assertFalse(staged.exists())
            staged.parent.mkdir()
            staged.write_bytes(self.updated)
            self.profile.credential.write_bytes(b"separate official command changed credentials")
            return HeadlessProcessResult("exited", 0, b"", b"")

        with self.assertRaisesRegex(kimi_renewal.KimiAuthError, "^kimi_switch_conflict$"):
            self.run_login("switch", launch_change)
        self.assertEqual(self.profile.credential.read_bytes(), b"separate official command changed credentials")

        self.profile.credential.unlink()

        def launch_with(candidate):
            def launch(stage, *_):
                staged = stage / "credentials" / "kimi-code.json"
                staged.parent.mkdir()
                staged.write_bytes(candidate)
                return HeadlessProcessResult("exited", 0, b"", b"")
            return launch

        with self.assertRaisesRegex(kimi_renewal.KimiAuthError, "^kimi_credential_unverified$"):
            self.run_login("switch", launch_with(self.token("fixture-expired", ttl=-5)))
        self.assertFalse(self.profile.credential.exists())
        self.assertTrue(self.run_login("switch", launch_with(self.updated)))
        self.assertEqual(self.profile.credential.read_bytes(), self.updated)


class KimiRenewalAdversarialRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir()
        _write_credential(self.home)
        self.pool_id = kimi_renewal.POOL_ID

    def test_v066_version_anchors(self) -> None:
        from teamupd import DEPLOYMENT_ID, VERSION

        self.assertEqual(VERSION, "0.7.0")
        self.assertEqual(DEPLOYMENT_ID, "TEAMUP-V070-LOCAL")

    def test_safe_url_rejects_control_prefix(self) -> None:
        self.assertIsNone(LoginCapture._safe_url("\x00https://kimi.com/device"))
        self.assertIsNone(LoginCapture._safe_url(" https://kimi.com/device"))

    def test_stop_joins_active_worker_and_rejects_post_stop_launches(self) -> None:
        entered = threading.Event()
        cleaned = threading.Event()

        def blocking_run(*_args, cancelled=None, **_kwargs):
            entered.set()
            try:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if callable(cancelled) and cancelled():
                        raise kimi_renewal.KimiAuthError("kimi_renewal_timeout")
                    time.sleep(0.01)
                return False
            finally:
                cleaned.set()

        mgr = KimiRenewalManager(
            home_dir=self.home,
            cli_resolver=lambda: str(self.home / "kimi.exe"),
            run_login_fn=blocking_run,
            platform_supported=True,
        )
        with patch(
            "teamupd.kimi_auth.run_headless_process",
            return_value=HeadlessProcessResult("exited", 0, b"", b""),
        ):
            status, body = mgr.handle_post({"role": "kimicode", "poolId": self.pool_id, "mode": "renew"})
            self.assertEqual(status, 202)
            self.assertTrue(entered.wait(2.0))
            mgr.stop(timeout=3.0)
            self.assertTrue(cleaned.is_set())
            self.assertIsNone(mgr._worker_thread)

            status2, body2 = mgr.handle_post({"role": "kimicode", "poolId": self.pool_id, "mode": "renew"})
            self.assertEqual(status2, 409)
            self.assertEqual(body2["code"], "credential_dialog_unavailable")

    def test_doctor_timeout_job_launch_unstarted_and_unsafe_cli_paths(self) -> None:
        from trisession.headless_job import JobLaunchUnstarted

        # Relative and UNC paths must be rejected cleanly.
        for bad_exe in ("kimi.exe", r".\kimi.exe", r"\\evil\share\kimi.exe", "//evil/share/kimi"):
            mgr = KimiRenewalManager(
                home_dir=self.home,
                cli_resolver=lambda p=bad_exe: p,
                platform_supported=True,
            )
            with self.assertRaisesRegex(kimi_renewal.KimiAuthError, "^credential_dialog_unavailable$"):
                mgr._resolve_cli_exe()

        # JobLaunchUnstarted on doctor maps to credential_dialog_unavailable (not login_process_failed).
        mgr_missing = KimiRenewalManager(
            home_dir=self.home,
            cli_resolver=lambda: str(self.home / "missing-kimi.exe"),
            platform_supported=True,
        )
        with patch(
            "teamupd.kimi_auth.run_headless_process",
            side_effect=JobLaunchUnstarted(FileNotFoundError("no such file")),
        ):
            status, body = mgr_missing.handle_post({"role": "kimicode", "poolId": self.pool_id, "mode": "renew"})
            self.assertEqual(status, 202)
            receipt = body["loginReceipt"]
            self.assertTrue(_wait_for(lambda: mgr_missing.handle_get(receipt)[1].get("state") == "failed"))
            _, polled = mgr_missing.handle_get(receipt)
            self.assertEqual(polled["errorCode"], "credential_dialog_unavailable")
            peeked = mgr_missing.peek_status()
            self.assertIsNotNone(peeked)
            self.assertEqual(peeked.get("loginReceipt"), receipt)

        # Doctor timeout maps to kimi_renewal_timeout (not kimi_config_invalid).
        mgr_timeout = KimiRenewalManager(
            home_dir=self.home,
            cli_resolver=lambda: str(self.home / "kimi.exe"),
            platform_supported=True,
        )
        with patch(
            "teamupd.kimi_auth.run_headless_process",
            return_value=HeadlessProcessResult("timeout", -1, b"", b""),
        ):
            status, body = mgr_timeout.handle_post({"role": "kimicode", "poolId": self.pool_id, "mode": "renew"})
            self.assertEqual(status, 202)
            receipt = body["loginReceipt"]
            self.assertTrue(_wait_for(lambda: mgr_timeout.handle_get(receipt)[1].get("state") == "failed"))
            _, polled = mgr_timeout.handle_get(receipt)
            self.assertEqual(polled["errorCode"], "kimi_renewal_timeout")

    def test_auto_renew_suppresses_busy_without_burning_cooldown(self) -> None:
        mgr = KimiRenewalManager(
            home_dir=self.home,
            cli_resolver=lambda: str(self.home / "kimi.exe"),
            platform_supported=True,
        )
        snap = {
            "pools": {
                self.pool_id: {
                    "id": self.pool_id,
                    "provider": "kimi_official",
                    "reauthRole": "kimicode",
                    "reauthRegion": "mainland-cn",
                    "status": "refresh_pending",
                }
            }
        }
        with patch.object(
            mgr,
            "_start_managed_kimi_login",
            return_value={"state": "failed", "errorCode": "credential_dialog_busy"},
        ):
            self.assertIsNone(mgr.maybe_auto_renew(snap))
            self.assertEqual(mgr._auto_last_attempt, -float("inf"))

    def test_quota_bridge_peek_and_invalidate_cache_propagation(self) -> None:
        from trisession import quota_pool

        calls = {"read": 0, "invalidate": 0}

        class _Prov:
            name = "fake_cc"

            def is_available(self) -> bool:
                return True

            def read_quota_pools(self, *, force_refresh: bool = False) -> dict:
                calls["read"] += 1
                return {
                    "ok": True,
                    "bindings": {"kimicode": self.pool_id, "codex": "pool-codex"},
                    "pools": {
                        self.pool_id: {
                            "id": self.pool_id,
                            "provider": "kimi_official",
                            "reauthRole": "kimicode",
                            "reauthRegion": "mainland-cn",
                            "status": "refresh_pending",
                        },
                        "pool-codex": {"id": "pool-codex", "provider": "codex", "status": "ok"},
                    },
                }

            def probe_models(self) -> dict:
                return {"ok": True, "roles": {}}

            def invalidate_cache(self) -> None:
                calls["invalidate"] += 1
                quota_pool.clear_quota_pool_cache()

        prov = _Prov()
        prov.pool_id = self.pool_id
        bridge = QuotaAndModelBridge(provider=prov)
        # Cold peek must NOT spawn background refresh or invoke provider.
        self.assertEqual(bridge.peek_cached_quota_pools(), {})
        self.assertEqual(calls["read"], 0)
        # Populate then expire TTL and verify peek marks stale without reading.
        bridge.get_quota_pools(force_refresh=False)
        self.assertEqual(calls["read"], 1)
        bridge._quota_ts = time.monotonic() - 120.0
        stale_peek = bridge.peek_cached_quota_pools()
        self.assertTrue((stale_peek.get("cache") or {}).get("stale"))
        self.assertEqual(calls["read"], 1)
        # invalidate_cache propagates into provider.
        bridge.invalidate_cache()
        self.assertEqual(calls["invalidate"], 1)

    def test_http_refresh_preserves_full_pools_and_enforces_csrf_origin(self) -> None:
        store = TeamUpStore(self.home.parent / "teamup.db")
        runtime = Mock()
        runtime.name = "local_worktree"
        scheduler = DispatchScheduler(store=store, runtime=runtime, data_root=self.home.parent / "data")
        self.addCleanup(scheduler.stop)

        class _RealPoolProv:
            name = "fake_real"

            def is_available(self) -> bool:
                return True

            def read_quota_pools(self, *, force_refresh: bool = False) -> dict:
                return {
                    "ok": True,
                    "bindings": {"kimicode": self.pool_id, "codex": "pool-codex"},
                    "pools": {
                        self.pool_id: {
                            "id": self.pool_id,
                            "provider": "kimi_official",
                            "reauthRole": "kimicode",
                            "reauthRegion": "mainland-cn",
                            "status": "refresh_pending",
                        },
                        "pool-codex": {"id": "pool-codex", "provider": "codex", "status": "ok"},
                    },
                    "cache": {"stale": False},
                }

            def probe_models(self) -> dict:
                return {"ok": True, "roles": {}}

        prov = _RealPoolProv()
        prov.pool_id = self.pool_id
        bridge = QuotaAndModelBridge(provider=prov)
        auto_calls: list[str] = []

        def fake_login(*_args, **_kwargs):
            auto_calls.append("run")
            return True

        mgr = KimiRenewalManager(
            home_dir=self.home,
            cli_resolver=lambda: str(self.home / "kimi.exe"),
            run_login_fn=fake_login,
            platform_supported=True,
        )
        self.addCleanup(mgr.stop)
        app = TeamUpApp(
            store=store,
            runtime=runtime,
            scheduler=scheduler,
            quota_bridge=bridge,
            static_dir=ROOT / "window" / "kimi_vendor",
            port=0,
            enable_local_lead_cli=False,
            kimi_renewal_manager=mgr,
        )
        server = TeamUpHTTPServer(("127.0.0.1", 0), app)
        port = server.server_address[1]
        app.port = port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))

        def send(method: str, path: str, body=None, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                hdrs = {"Host": f"127.0.0.1:{port}"}
                if headers:
                    hdrs.update(headers)
                payload = None
                if body is not None:
                    payload = json.dumps(body).encode("utf-8")
                    hdrs["Content-Type"] = "application/json"
                    hdrs["Content-Length"] = str(len(payload))
                conn.request(method, path, body=payload, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read()
                return resp.status, json.loads(raw.decode("utf-8"))
            finally:
                conn.close()

        # Cross-site POST must be rejected with 403.
        st_csrf, _ = send(
            "POST",
            "/api/ops/credential-dialog",
            {"role": "kimicode", "poolId": self.pool_id, "mode": "renew"},
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(st_csrf, 403)

        # Missing Origin without CLI token must be rejected with 403.
        st_no_origin, _ = send(
            "POST",
            "/api/ops/credential-dialog",
            {"role": "kimicode", "poolId": self.pool_id, "mode": "renew"},
            headers={},
        )
        self.assertEqual(st_no_origin, 403)

        # CLI token with cross-site Origin header must be rejected with 403.
        st_cli_origin, _ = send(
            "POST",
            "/api/ops/credential-dialog",
            {"role": "kimicode", "poolId": self.pool_id, "mode": "renew"},
            headers={"X-TeamUp-CLI-Token": app.cli_token, "Origin": "https://evil.example"},
        )
        self.assertEqual(st_cli_origin, 403)

        # Refresh with non-Kimi roles MUST keep full pools (including Kimi Official!) and skip auto-renew.
        same_origin = {"Origin": f"http://127.0.0.1:{port}", "Sec-Fetch-Site": "same-origin"}
        with patch(
            "teamupd.kimi_auth.run_headless_process",
            return_value=HeadlessProcessResult("exited", 0, b"", b""),
        ):
            st_non_kimi, data_non_kimi = send(
                "POST",
                "/api/quota-pools/refresh",
                {"roles": ["codex"]},
                headers=same_origin,
            )
            self.assertEqual(st_non_kimi, 200)
            self.assertIn(self.pool_id, data_non_kimi["pools"])
            self.assertIn("pool-codex", data_non_kimi["pools"])
            self.assertNotIn("kimiRenewal", data_non_kimi)
            self.assertEqual(auto_calls, [])

            # Explicit empty roles=[] also preserves full pools without triggering Kimi auto-renew.
            st_empty, data_empty = send(
                "POST",
                "/api/quota-pools/refresh",
                {"roles": []},
                headers=same_origin,
            )
            self.assertEqual(st_empty, 200)
            self.assertIn(self.pool_id, data_empty["pools"])
            self.assertNotIn("kimiRenewal", data_empty)
            self.assertEqual(auto_calls, [])

            # Whitespace/case-insensitive KimiCode triggers auto-renew cleanly.
            st_kimi, data_kimi = send(
                "POST",
                "/api/quota-pools/refresh",
                {"roles": [" KimiCode "]},
                headers=same_origin,
            )
            self.assertEqual(st_kimi, 200)
            self.assertEqual(data_kimi.get("kimiRenewal", {}).get("state"), "active")
            self.assertTrue(_wait_for(lambda: len(auto_calls) == 1))

    def test_codex_r1_p1_stale_401_never_force_renews_replacement_credential_b(self) -> None:
        from trisession import quota_pool

        # Credential A has a future expiry, but the usage API rejects it with 401.
        _write_credential(
            self.home,
            expires_at=time.time() + 3600,
            access="cred-a-access",
            refresh="cred-a-refresh",
        )
        profile = kimi_renewal.managed_profile(self.home)
        digest_a = kimi_renewal.credential_digest(profile)
        cc_dir = self.home / ".cc-switch"
        cc_dir.mkdir(parents=True, exist_ok=True)

        def fake_401_fetcher(url: str, *, method="GET", headers=None, body=None, timeout=5.0):
            if "kimi.com" in url or "kimi.ai" in url:
                return 401, {}, b'{"error":"unauthorized"}'
            return 200, {}, b"{}"

        quota_pool.clear_quota_pool_cache()
        self.addCleanup(quota_pool.clear_quota_pool_cache)
        internal_meta: dict[str, object] = {}
        with (
            patch.object(Path, "home", return_value=self.home),
            patch("trisession.quota_pool.cc_switch_engine.default_cc_switch_dir", return_value=cc_dir),
        ):
            snap_a = quota_pool.read_quota_pools(
                cc_dir,
                force_refresh=True,
                http_fetcher=fake_401_fetcher,
                internal_meta=internal_meta,
            )

        pool_a = snap_a["pools"][self.pool_id]
        self.assertEqual(pool_a["status"], "refresh_pending")
        self.assertEqual(pool_a["errorNote"], "credential_rejected_401")
        # Fingerprint stays strictly internal and never leaks into the public snapshot.
        self.assertEqual(internal_meta.get("kimi_401_digest"), digest_a)
        self.assertNotIn(digest_a, json.dumps(snap_a, ensure_ascii=False))

        # Another process replaces Credential A with fresh Credential B before renewal starts.
        _write_credential(
            self.home,
            expires_at=time.time() + 3600,
            access="cred-b-access",
            refresh="cred-b-refresh",
        )
        digest_b = kimi_renewal.credential_digest(profile)
        self.assertNotEqual(digest_a, digest_b)

        login_calls: list[dict] = []

        def forbid_login(*_args, **kwargs):
            login_calls.append(kwargs)
            return True

        mgr = KimiRenewalManager(
            home_dir=self.home,
            cc_switch_dir=cc_dir,
            cli_resolver=lambda: str(self.home / "kimi.exe"),
            run_login_fn=forbid_login,
            platform_supported=True,
        )
        self.addCleanup(mgr.stop)

        # Manual renewal bound to A's 401 digest must reject rather than force-renewing B.
        status_manual, body_manual = mgr.handle_post(
            {"role": "kimicode", "poolId": self.pool_id, "mode": "renew"},
            current_pool=pool_a,
            rejected_401_digest=digest_a,
        )
        self.assertEqual(status_manual, 409)
        self.assertEqual(body_manual["code"], "kimi_credential_changed")
        self.assertEqual(login_calls, [])

        # Missing 401 digest also fails closed and never force-renews B.
        status_missing, body_missing = mgr.handle_post(
            {"role": "kimicode", "poolId": self.pool_id, "mode": "renew"},
            current_pool=pool_a,
            rejected_401_digest=None,
        )
        self.assertEqual(status_missing, 409)
        self.assertEqual(body_missing["code"], "kimi_credential_changed")
        self.assertEqual(login_calls, [])

        # Automatic renewal bound to A's 401 digest must ignore B without burning cooldown.
        self.assertIsNone(mgr.maybe_auto_renew(snap_a, rejected_401_digest=digest_a))
        self.assertEqual(login_calls, [])
        self.assertEqual(mgr._auto_last_attempt, -float("inf"))

        # End-to-end HTTP POST /api/ops/credential-dialog through QuotaAndModelBridge also blocks B.
        class _Static401Prov:
            name = "static_401"

            def is_available(self) -> bool:
                return True

            def read_quota_pools_with_meta(self, *, force_refresh: bool = False):
                return snap_a, {"kimi_401_digest": digest_a}

            def read_quota_pools(self, *, force_refresh: bool = False):
                return snap_a

            def probe_models(self):
                return {"ok": True, "roles": {}}

        bridge = QuotaAndModelBridge(provider=_Static401Prov())
        bridge.get_quota_pools_with_meta(force_refresh=True)
        store = TeamUpStore(self.home.parent / "p1_teamup.db")
        runtime = Mock()
        runtime.name = "local_worktree"
        scheduler = DispatchScheduler(store=store, runtime=runtime, data_root=self.home.parent / "p1_data")
        self.addCleanup(scheduler.stop)
        app = TeamUpApp(
            store=store,
            runtime=runtime,
            scheduler=scheduler,
            quota_bridge=bridge,
            static_dir=ROOT / "window" / "kimi_vendor",
            port=0,
            enable_local_lead_cli=False,
            kimi_renewal_manager=mgr,
        )
        server = TeamUpHTTPServer(("127.0.0.1", 0), app)
        port = server.server_address[1]
        app.port = port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(timeout=2)))

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            payload = json.dumps({"role": "kimicode", "poolId": self.pool_id, "mode": "renew"}).encode("utf-8")
            conn.request(
                "POST",
                "/api/ops/credential-dialog",
                body=payload,
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": f"http://127.0.0.1:{port}",
                    "Sec-Fetch-Site": "same-origin",
                    "Content-Type": "application/json",
                    "Content-Length": str(len(payload)),
                },
            )
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()
        self.assertEqual(resp.status, 409)
        self.assertEqual(body["code"], "kimi_credential_changed")
        self.assertEqual(login_calls, [])

    def test_codex_r1_p2_concurrent_forced_refreshes_keep_newer_result_and_suppress_superseded_auto_renew(self) -> None:
        profile = kimi_renewal.managed_profile(self.home)
        digest_a = kimi_renewal.credential_digest(profile)
        stale_401_snap = {
            "ok": True,
            "bindings": {"kimicode": self.pool_id},
            "pools": {
                self.pool_id: {
                    "id": self.pool_id,
                    "provider": "kimi_official",
                    "reauthRole": "kimicode",
                    "reauthRegion": "mainland-cn",
                    "status": "refresh_pending",
                    "errorNote": "credential_rejected_401",
                    "subPools": [],
                }
            },
            "cache": {"stale": False},
        }
        newer_ok_snap = {
            "ok": True,
            "bindings": {"kimicode": self.pool_id},
            "pools": {
                self.pool_id: {
                    "id": self.pool_id,
                    "provider": "kimi_official",
                    "reauthRole": "kimicode",
                    "reauthRegion": "mainland-cn",
                    "status": "ok",
                    "errorNote": "",
                    "subPools": [{"name": "5 小时额度", "pct": 88.0}],
                }
            },
            "cache": {"stale": False},
        }

        # Case 1: Older forced refresh finishes with stale 401 AFTER newer forced refresh succeeded ->
        # newer snapshot stays authoritative and superseded older refresh cannot trigger auto-renew.
        first_entered = threading.Event()
        release_first = threading.Event()
        self.addCleanup(release_first.set)
        seq_lock = threading.Lock()
        call_num = {"n": 0}

        class _RacingProv:
            name = "racing"

            def __init__(self, first_raises: bool = False) -> None:
                self.first_raises = first_raises

            def is_available(self) -> bool:
                return True

            def read_quota_pools_with_meta(self, *, force_refresh: bool = False):
                with seq_lock:
                    call_num["n"] += 1
                    mine = call_num["n"]
                if mine == 1:
                    first_entered.set()
                    release_first.wait(timeout=5.0)
                    if self.first_raises:
                        raise RuntimeError("stale_network_error")
                    return stale_401_snap, {"kimi_401_digest": digest_a}
                return newer_ok_snap, {"kimi_401_digest": None}

            def read_quota_pools(self, *, force_refresh: bool = False):
                return self.read_quota_pools_with_meta(force_refresh=force_refresh)[0]

            def probe_models(self):
                return {"ok": True, "roles": {}}

        bridge = QuotaAndModelBridge(provider=_RacingProv(first_raises=False))
        auto_calls: list[str] = []
        mgr = KimiRenewalManager(
            home_dir=self.home,
            cli_resolver=lambda: str(self.home / "kimi.exe"),
            run_login_fn=lambda *a, **kw: (auto_calls.append("run"), True)[1],
            platform_supported=True,
        )
        self.addCleanup(mgr.stop)
        store = TeamUpStore(self.home.parent / "p2_teamup.db")
        runtime = Mock()
        runtime.name = "local_worktree"
        scheduler = DispatchScheduler(store=store, runtime=runtime, data_root=self.home.parent / "p2_data")
        self.addCleanup(scheduler.stop)
        app = TeamUpApp(
            store=store,
            runtime=runtime,
            scheduler=scheduler,
            quota_bridge=bridge,
            static_dir=ROOT / "window" / "kimi_vendor",
            port=0,
            enable_local_lead_cli=False,
            kimi_renewal_manager=mgr,
        )
        server = TeamUpHTTPServer(("127.0.0.1", 0), app)
        port = server.server_address[1]
        app.port = port
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), srv_thread.join(timeout=2)))

        def post_refresh():
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
            try:
                payload = b"{}"
                conn.request(
                    "POST",
                    "/api/quota-pools/refresh",
                    body=payload,
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Sec-Fetch-Site": "same-origin",
                        "Content-Type": "application/json",
                        "Content-Length": str(len(payload)),
                    },
                )
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()

        older_res: list[tuple[int, dict]] = []
        t_old = threading.Thread(target=lambda: older_res.append(post_refresh()), daemon=True)
        t_old.start()
        self.assertTrue(first_entered.wait(timeout=2.0))

        # Newer refresh completes first with status="ok".
        st_new, data_new = post_refresh()
        self.assertEqual(st_new, 200)
        self.assertEqual(data_new["pools"][self.pool_id]["status"], "ok")
        self.assertNotIn("kimiRenewal", data_new)

        # Now release older refresh (which returns a stale 401).
        release_first.set()
        t_old.join(timeout=4.0)
        self.assertEqual(len(older_res), 1)
        st_old, data_old = older_res[0]
        self.assertEqual(st_old, 200)
        self.assertEqual(data_old["pools"][self.pool_id]["status"], "ok")
        self.assertNotIn("kimiRenewal", data_old)
        self.assertEqual(auto_calls, [])

        # Bridge cache still holds the newer "ok" snapshot with no stale 401 digest.
        cached_snap, cached_meta = bridge.peek_cached_quota_snapshot()
        self.assertEqual(cached_snap["pools"][self.pool_id]["status"], "ok")
        self.assertIsNone(cached_meta.get("kimi_401_digest"))

        # Case 2: Older forced refresh raises an exception after newer forced refresh succeeded ->
        # newer snapshot must NOT be overwritten with a degraded error payload.
        first_entered.clear()
        release_first.clear()
        call_num["n"] = 0
        bridge_err = QuotaAndModelBridge(provider=_RacingProv(first_raises=True))
        err_holder: list[tuple[dict, dict]] = []
        t_err = threading.Thread(
            target=lambda: err_holder.append(bridge_err.get_quota_pools_with_meta(force_refresh=True)),
            daemon=True,
        )
        t_err.start()
        self.assertTrue(first_entered.wait(timeout=2.0))
        ok_data, ok_meta = bridge_err.get_quota_pools_with_meta(force_refresh=True)
        self.assertEqual(ok_data["pools"][self.pool_id]["status"], "ok")
        self.assertFalse(ok_meta["superseded"])
        release_first.set()
        t_err.join(timeout=4.0)
        self.assertEqual(len(err_holder), 1)
        old_err_data, old_err_meta = err_holder[0]
        self.assertTrue(old_err_meta["superseded"])
        self.assertEqual(old_err_data["pools"][self.pool_id]["status"], "ok")
        final_snap, _ = bridge_err.peek_cached_quota_snapshot()
        self.assertEqual(final_snap["pools"][self.pool_id]["status"], "ok")
        self.assertFalse(final_snap.get("degraded", False))

    def test_codex_r2_post_publication_superseded_refresh_cannot_initiate_renewal(self) -> None:
        from types import SimpleNamespace
        from teamupd.server import TeamUpRequestHandler

        profile = kimi_renewal.managed_profile(self.home)
        digest_a = kimi_renewal.credential_digest(profile)

        class _TwoStepProv:
            name = "two_step"
            n = 0

            def is_available(self) -> bool:
                return True

            def read_quota_pools_with_meta(self, *, force_refresh: bool = False):
                self.n += 1
                if self.n == 1:
                    return (
                        {
                            "ok": True,
                            "bindings": {"kimicode": self.pool_id},
                            "pools": {
                                self.pool_id: {
                                    "id": self.pool_id,
                                    "provider": "kimi_official",
                                    "reauthRole": "kimicode",
                                    "reauthRegion": "mainland-cn",
                                    "status": "refresh_pending",
                                    "errorNote": "credential_rejected_401",
                                    "subPools": [],
                                }
                            },
                            "cache": {"stale": False},
                        },
                        {"kimi_401_digest": digest_a},
                    )
                return (
                    {
                        "ok": True,
                        "bindings": {"kimicode": self.pool_id},
                        "pools": {
                            self.pool_id: {
                                "id": self.pool_id,
                                "provider": "kimi_official",
                                "reauthRole": "kimicode",
                                "reauthRegion": "mainland-cn",
                                "status": "ok",
                                "errorNote": "",
                                "subPools": [{"name": "5 小时额度", "pct": 91.0}],
                            }
                        },
                        "cache": {"stale": False},
                    },
                    {"kimi_401_digest": None},
                )

            def read_quota_pools(self, *, force_refresh: bool = False):
                return self.read_quota_pools_with_meta(force_refresh=force_refresh)[0]

            def probe_models(self):
                return {"ok": True, "roles": {}}

        prov = _TwoStepProv()
        prov.pool_id = self.pool_id
        bridge = QuotaAndModelBridge(provider=prov)
        mgr = KimiRenewalManager(
            home_dir=self.home,
            cli_resolver=lambda: str(self.home / "kimi.exe"),
            platform_supported=True,
        )
        self.addCleanup(mgr.stop)
        mgr._start_managed_kimi_login = Mock(return_value={"state": "active"})

        sent: list[dict] = []
        handler = SimpleNamespace(
            app=SimpleNamespace(quota_bridge=bridge, kimi_renewal=mgr, server_epoch="ep-test"),
            _send_json=lambda payload, **_kw: sent.append(dict(payload)),
        )

        published_first = threading.Event()
        resume_first = threading.Event()
        self.addCleanup(resume_first.set)
        orig_read = bridge.get_quota_pools_with_meta

        def pause_after_first_publication(**kwargs):
            result = orig_read(**kwargs)
            if result[1].get("kimi_401_digest"):
                published_first.set()
                resume_first.wait(timeout=4.0)
            return result

        bridge.get_quota_pools_with_meta = pause_after_first_publication  # type: ignore[method-assign]

        def post_refresh() -> None:
            TeamUpRequestHandler._dispatch_post(handler, "/api/quota-pools/refresh", {}, is_cli=False)

        t_old = threading.Thread(target=post_refresh, daemon=True)
        t_old.start()
        self.assertTrue(published_first.wait(timeout=3.0))

        # Newer refresh succeeds while older handler is paused post-publication.
        post_refresh()
        resume_first.set()
        t_old.join(timeout=4.0)

        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]["pools"][self.pool_id]["status"], "ok")
        self.assertEqual(sent[1]["pools"][self.pool_id]["status"], "ok")
        self.assertNotIn("kimiRenewal", sent[0])
        self.assertNotIn("kimiRenewal", sent[1])
        self.assertEqual(bridge.peek_cached_quota_pools()["pools"][self.pool_id]["status"], "ok")
        mgr._start_managed_kimi_login.assert_not_called()
        self.assertEqual(mgr._auto_last_attempt, -float("inf"))

    def test_codex_r3_supersession_inside_start_managed_login_blocks_worker_and_cooldown(self) -> None:
        profile = kimi_renewal.managed_profile(self.home)
        digest_a = kimi_renewal.credential_digest(profile)

        def snap(status: str) -> dict:
            return {
                "ok": True,
                "bindings": {"kimicode": self.pool_id},
                "pools": {
                    self.pool_id: {
                        "id": self.pool_id,
                        "provider": "kimi_official",
                        "reauthRole": "kimicode",
                        "reauthRegion": "mainland-cn",
                        "status": status,
                        "errorNote": "credential_rejected_401" if status != "ok" else "",
                        "subPools": [] if status != "ok" else [{"name": "5 小时额度", "pct": 95.0}],
                    }
                },
                "cache": {"stale": False},
            }

        prov = Mock()
        prov.name = "race_r3"
        prov.is_available.return_value = True
        prov.read_quota_pools_with_meta.side_effect = [
            (snap("refresh_pending"), {"kimi_401_digest": digest_a}),
            (snap("ok"), {"kimi_401_digest": None}),
        ]
        bridge = QuotaAndModelBridge(provider=prov)
        first_snap, first_meta = bridge.get_quota_pools_with_meta(force_refresh=True)
        obs_gen = first_meta["cache_gen"]
        obs_seq = first_meta["published_seq"]
        obs_check = lambda: bridge.is_quota_observation_current(obs_gen, obs_seq)
        obs_guard = lambda: bridge.quota_observation_guard(obs_gen, obs_seq)

        mgr = KimiRenewalManager(
            home_dir=self.home,
            cli_resolver=lambda: str(self.home / "kimi.exe"),
            platform_supported=True,
        )
        self.addCleanup(mgr.stop)

        # Inject a newer successful quota publication on the 2nd _managed_available() call
        # (inside _start_managed_kimi_login(), right before the guarded worker startup).
        call_count = {"n": 0}

        def publish_newer_inside_start() -> bool:
            call_count["n"] += 1
            if call_count["n"] == 2:
                newer_snap, _ = bridge.get_quota_pools_with_meta(force_refresh=True)
                self.assertEqual(newer_snap["pools"][self.pool_id]["status"], "ok")
                self.assertFalse(obs_check())
            return True

        mgr._managed_available = publish_newer_inside_start  # type: ignore[method-assign]
        with patch("threading.Thread.start") as mock_start:
            result = mgr.maybe_auto_renew(
                first_snap,
                rejected_401_digest=digest_a,
                observation_current=obs_check,
                observation_guard=obs_guard,
            )
            self.assertIsNone(result)
            mock_start.assert_not_called()
        self.assertEqual(mgr._auto_last_attempt, -float("inf"))
        self.assertEqual(mgr._login, {})

        # Verify mutual exclusion: while observation_guard holds bridge._lock, a concurrent
        # quota publication blocks until the guard exits rather than interleaving before worker.start().
        prov2 = Mock()
        prov2.name = "race_r3_mutex"
        prov2.is_available.return_value = True
        prov2.read_quota_pools_with_meta.side_effect = [
            (snap("refresh_pending"), {"kimi_401_digest": digest_a}),
            (snap("ok"), {"kimi_401_digest": None}),
        ]
        bridge2 = QuotaAndModelBridge(provider=prov2)
        s1, m1 = bridge2.get_quota_pools_with_meta(force_refresh=True)
        in_start = threading.Event()
        pub_done = threading.Event()

        def pub_newer() -> None:
            bridge2.get_quota_pools_with_meta(force_refresh=True)
            pub_done.set()

        t_pub: list[threading.Thread] = []
        orig_thread_start = threading.Thread.start

        def fake_thread_start(self_thread) -> None:
            in_start.set()
            t = threading.Thread(target=pub_newer, daemon=True)
            t_pub.append(t)
            orig_thread_start(t)
            # Give pub_newer time to reach bridge2._lock; it MUST NOT complete while guard is held.
            self.assertFalse(pub_done.wait(timeout=0.15))

        mgr2 = KimiRenewalManager(
            home_dir=self.home,
            cli_resolver=lambda: str(self.home / "kimi.exe"),
            platform_supported=True,
        )
        self.addCleanup(mgr2.stop)
        with patch("threading.Thread.start", autospec=True, side_effect=fake_thread_start):
            res2 = mgr2.maybe_auto_renew(
                s1,
                rejected_401_digest=digest_a,
                observation_guard=lambda: bridge2.quota_observation_guard(m1["cache_gen"], m1["published_seq"]),
            )
        self.assertIsNotNone(res2)
        self.assertEqual(res2["state"], "active")
        self.assertTrue(in_start.is_set())
        self.assertTrue(pub_done.wait(timeout=2.0))
        if t_pub:
            t_pub[0].join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
