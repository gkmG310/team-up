"""Tests for Medium-IL host credential onboarding & safe single-provider Z-Code import."""
from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from scripts import host_credential_dialog as hcd
from tests.test_teamup20_workbench_api import TeamUp20WorkbenchApiTests


class HostCredentialDialogUnitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.profile = self.tmp / "zcode-profile"
        self.home.mkdir()
        self.profile.mkdir()

    def _write_desktop_config(self, rules: list[dict], order: list[str] | None = None) -> Path:
        v2 = self.home / ".zcode" / "v2"
        v2.mkdir(parents=True, exist_ok=True)
        cfg_path = v2 / "provider_config.json"
        cfg_path.write_text(
            json.dumps({
                "schemaVersion": 1,
                "config": {
                    "providerOrder": order or [r["providerId"] for r in rules],
                    "providerConfigRules": {"providerRules": rules},
                    "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
                    "defaultModelSelection": None,
                },
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        return cfg_path

    def test_inspect_never_exposes_api_key_and_detects_site_rule(self):
        secret_a = "sk-fixture-secret-moonshot-9999"
        secret_b = "sk-fixture-secret-opencode-8888"
        self._write_desktop_config([
            {
                "providerId": "moonshot-kimi",
                "providerName": "Kimi",
                "enabled": True,
                "config": {
                    "group": "standard-personal",
                    "access": {"type": "api-key", "apiKey": secret_a},
                    "api": {"type": "anthropic-messages", "baseUrl": "https://api.moonshot.cn/anthropic"},
                    "personalModelIds": ["kimi-k2.6"],
                },
            },
            {
                "providerId": "opencode-go-chat",
                "providerName": "OpenCode Go (Chat)",
                "enabled": True,
                "config": {
                    "group": "standard-personal",
                    "access": {"type": "api-key", "apiKey": secret_b},
                    "api": {"type": "openai-chat-completions", "baseUrl": "https://opencode.ai/zen/go/v1"},
                    "builtinModelIds": ["deepseek-v4.1-flash", "glm-5.3"],
                },
            },
        ])
        found = hcd.inspect_desktop_zcode_providers(self.home)
        serialized = json.dumps(found, ensure_ascii=False)
        self.assertEqual(len(found), 2)
        self.assertEqual(found[0]["providerId"], "opencode-go-chat")
        self.assertTrue(found[0]["recommended"])
        self.assertTrue(found[0]["matchesBuiltinSiteRule"])
        self.assertNotIn(secret_a, serialized)
        self.assertNotIn(secret_b, serialized)
        self.assertNotIn("apiKey", serialized)

    def test_single_provider_import_strips_other_providers_and_matches_strict_schema(self):
        secret_other = "sk-fixture-other-1111"
        secret_go = "sk-fixture-go-2222"
        self._write_desktop_config([
            {
                "providerId": "deepseek",
                "providerName": "DeepSeek",
                "enabled": True,
                "config": {
                    "group": "standard-personal",
                    "access": {"type": "api-key", "apiKey": secret_other},
                    "api": {"type": "anthropic-messages", "baseUrl": "https://api.deepseek.com/anthropic"},
                    "builtinModelIds": ["deepseek-flash"],
                },
            },
            {
                "providerId": "opencode-go-chat",
                "providerName": "OpenCode Go (Chat)",
                "enabled": True,
                "config": {
                    "group": "standard-personal",
                    "access": {"type": "api-key", "apiKey": secret_go},
                    "api": {"type": "openai-chat-completions", "baseUrl": "https://opencode.ai/zen/go/v1/"},
                    "builtinModelIds": ["glm-5.3-flash", "deepseek-v4.1-flash"],
                },
            },
        ])
        with patch.object(hcd, "_apply_private_user_acl"):
            meta = hcd.import_single_zcode_provider(
                self.home, self.profile, provider_id="opencode-go-chat", model_id="deepseek-v4.1-flash",
            )
            with self.assertRaisesRegex(ValueError, "desktop_provider_model_unavailable"):
                hcd.import_single_zcode_provider(
                    self.home, self.profile, provider_id="opencode-go-chat", model_id="deepseek-flash",
                )
        meta_json = json.dumps(meta, ensure_ascii=False)
        self.assertNotIn(secret_go, meta_json)
        self.assertNotIn(secret_other, meta_json)
        self.assertEqual(meta["sourceMode"], "desktop_single_import")
        self.assertTrue(meta["matchesBuiltinSiteRule"])

        written = json.loads((self.profile / ".zcode" / "v2" / "provider_config.json").read_text(encoding="utf-8"))
        self.assertEqual(written["schemaVersion"], 1)
        cfg = written["config"]
        self.assertEqual(cfg["providerOrder"], ["opencode-go-chat"])
        self.assertEqual(cfg["defaultModelSelection"], {
            "providerId": "opencode-go-chat",
            "modelId": "deepseek-v4.1-flash",
        })
        self.assertEqual(cfg["modelConfigRules"], {"providerModelRules": [], "manualProviderModelRules": []})
        rules = cfg["providerConfigRules"]["providerRules"]
        self.assertEqual(len(rules), 1)
        rule_cfg = rules[0]["config"]
        self.assertNotIn("builtinModelIds", rule_cfg)
        self.assertEqual(rule_cfg["personalModelIds"], ["deepseek-v4.1-flash"])
        self.assertEqual(rule_cfg["group"], "standard-personal")
        self.assertEqual(rule_cfg["visibility"], "visible")
        self.assertEqual(rule_cfg["access"], {"type": "api-key", "apiKey": secret_go})
        self.assertEqual(rule_cfg["api"], {"type": "openai-chat-completions", "baseUrl": "https://opencode.ai/zen/go/v1"})
        self.assertNotIn(secret_other, json.dumps(written))

    def test_manual_write_trims_whitespace_and_rejects_bad_inputs(self):
        with patch.object(hcd, "_apply_private_user_acl"):
            meta = hcd.write_manual_zcode_provider(
                self.profile,
                api_key="  sk-fixture-trimmed-123  \r\n",
                model_id="deepseek-v4.1-flash",
                base_url="https://opencode.ai/zen/go/v1/",
            )
        self.assertEqual(meta["sourceMode"], "manual_key")
        written = json.loads((self.profile / ".zcode" / "v2" / "provider_config.json").read_text(encoding="utf-8"))
        self.assertEqual(
            written["config"]["providerConfigRules"]["providerRules"][0]["config"]["access"]["apiKey"],
            "sk-fixture-trimmed-123",
        )
        for bad_kwargs in (
            {"api_key": "   "},
            {"api_key": "abc\nxyz"},
            {"api_key": "ok-key", "base_url": "http://opencode.ai/zen/go/v1"},
            {"api_key": "ok-key", "api_type": "legacy-unknown"},
        ):
            with self.assertRaises(ValueError):
                hcd.write_manual_zcode_provider(self.profile, **bad_kwargs)

    def test_private_acl_fails_closed_when_icacls_errors(self):
        if os.name != "nt":
            return
        with patch.object(hcd.subprocess, "run", return_value=type("R", (), {"returncode": 5})()):
            with self.assertRaises(PermissionError):
                hcd.write_manual_zcode_provider(self.profile, api_key="sk-fixture-acl-check-123")
            self.assertFalse((self.profile / ".zcode" / "v2" / "provider_config.json").exists())

    def test_status_sanitization_blocks_secret_keys_and_error_classifier(self):
        status_path = self.tmp / "host-credentials-status.json"
        with self.assertRaises(ValueError):
            hcd.write_sanitized_host_status(status_path, {"role": "zcode", "apiKey": "leaked"})
        with self.assertRaises(ValueError):
            hcd.write_sanitized_host_status(status_path, {"role": "zcode", "authToken": "leaked"})
        saved = hcd.write_sanitized_host_status(status_path, {
            "role": "zcode", "configured": True, "verified": False,
            "errorCategory": "auth_invalid", "errorMessageZh": "密钥无效或已过期",
        })
        self.assertEqual(saved["role"], "zcode")
        reloaded = hcd.read_sanitized_host_status(status_path)
        self.assertTrue(reloaded["configured"])
        self.assertEqual(reloaded["errorCategory"], "auth_invalid")

        for kwargs, expected_cat in (
            ({"exit_code": 1, "http_status": 401}, "auth_invalid"),
            ({"exit_code": 1, "http_status": 403}, "permission_denied"),
            ({"exit_code": 1, "http_status": 404}, "endpoint_not_found"),
            ({"exit_code": 1, "http_status": 429}, "rate_limited"),
            ({"exit_code": 1, "reason": "deadline_expired"}, "timeout"),
            ({"exit_code": 1, "reason": "cancelled"}, "cancelled"),
            ({"exit_code": 1, "reason": "unknown_err"}, "probe_failed"),
            ({"exit_code": 0}, "ok"),
        ):
            out = hcd.classify_probe_error(**kwargs)
            self.assertEqual(out["category"], expected_cat)
            self.assertTrue(out["title"] and out["message"])

    def test_probe_requires_registered_pins_and_native_result(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        import scripts.headless_desktop as desktop
        from trisession import cli_trust, headless_job

        exe = self.tmp / "ZCode.exe"
        exe.touch()
        assistant = b'{"type":"assistant","response":"OK"}'
        terminal = (
            b'{"type":"result","response":"OK","sessionId":"test-session",'
            b'"projection":{"status":"completed"}}'
        )
        with patch.object(hcd, "DEFAULT_ZCODE_EXE", exe), patch.object(
            hcd, "_registered_zcode_pin", return_value={"fixture": True}
        ), patch.object(desktop, "_child_env", return_value={}):
            with patch.object(cli_trust, "verified_cli", side_effect=PermissionError), patch.object(
                headless_job, "run_headless_process"
            ) as spawn:
                self.assertEqual(hcd.run_default_zcode_probe({}, self.profile)["reason"], "zcode_pin_unverified")
                spawn.assert_not_called()
            with patch.object(cli_trust, "verified_cli", return_value=nullcontext({
                "path": exe, "version": "0.18.3", "trust_mode": "pinned_sha256",
            })), patch.object(
                headless_job, "run_headless_process"
            ) as spawn:
                for stdout, stderr, expected in (
                    (assistant, b"", False), (terminal, b"HTTP 401", False), (terminal, b"", True),
                ):
                    spawn.return_value = SimpleNamespace(
                        stdout=stdout, stderr=stderr, status="exited", exit_code=0
                    )
                    self.assertEqual(hcd.run_default_zcode_probe({}, self.profile)["verified"], expected)

    def test_interrupted_replacement_invalidates_previous_verification(self):
        status_path = self.profile / "host-credentials-status.json"
        hcd.write_sanitized_host_status(status_path, {
            "role": "zcode", "configured": True, "verified": True, "modelId": "glm-5",
        })

        def interrupted_probe(_meta, _profile_dir):
            self.assertFalse(hcd.read_sanitized_host_status(status_path)["verified"])
            raise OSError("probe_interrupted")

        with self.assertRaisesRegex(OSError, "probe_interrupted"):
            hcd.execute_credential_submission(
                mode="manual", home_dir=self.home, profile_dir=self.profile, status_path=status_path,
                providers=[], selected_index=0, model_id="glm-5", raw_key="sk-fixture-replacement",
                verifier=interrupted_probe,
            )
        self.assertFalse(hcd.read_sanitized_host_status(status_path)["verified"])

    def test_fail_closed_security_and_template_checks(self):
        # 1. verifier=None must fail closed (verified=False, probe_unavailable)
        status_path = self.profile / "host-credentials-status.json"
        ok, res = hcd.execute_credential_submission(
            mode="manual",
            home_dir=self.home,
            profile_dir=self.profile,
            status_path=status_path,
            providers=[],
            selected_index=0,
            model_id="glm-5",
            raw_key="sk-fixture-no-verifier-1234",
            verifier=None,
        )
        self.assertFalse(ok)
        self.assertEqual(res["category"], "probe_unavailable")
        reloaded = hcd.read_sanitized_host_status(status_path)
        self.assertTrue(reloaded["configured"])
        self.assertFalse(reloaded["verified"])

        # 2. run_default_zcode_probe fails closed when Z-Code binary is absent
        with patch.object(hcd, "DEFAULT_ZCODE_EXE", self.tmp / "missing-zcode.exe"):
            missing_probe = hcd.run_default_zcode_probe(
                {"modelId": "glm-5", "baseUrl": hcd.DEFAULT_BASE_URL},
                self.profile,
            )
        self.assertFalse(missing_probe["ok"])
        self.assertEqual(missing_probe["reason"], "zcode_executable_missing")

        # 3. builtin templateId overlay + incomplete API rejection (never silently fallback)
        builtin_path = self.tmp / "zcode-builtin.json"
        builtin_path.write_text(
            json.dumps({
                "schemaVersion": 1,
                "config": {
                    "providerConfigRules": {
                        "templateRules": [
                            {
                                "templateId": "opencode_go",
                                "config": {
                                    "api": {"type": "anthropic-messages", "baseUrl": "https://opencode.ai/zen/go/v1"},
                                    "builtinModelIds": ["glm-5", "kimi-k2.5"],
                                },
                            }
                        ]
                    }
                },
            }),
            encoding="utf-8",
        )
        self._write_desktop_config([
            {
                "providerId": "custom_tpl",
                "providerName": "Template Rule",
                "templateId": "opencode_go",
                "enabled": True,
                "config": {"access": {"type": "api-key", "apiKey": "sk-fixture-tpl-999"}},
            },
            {
                "providerId": "incomplete_provider",
                "providerName": "Missing API",
                "enabled": True,
                "config": {"access": {"type": "api-key", "apiKey": "sk-fixture-inc-999"}},
            },
            {
                "providerId": "account:bad_id",
                "providerName": "BlockedColonId",
                "enabled": True,
                "config": {
                    "api": {"type": "openai-chat-completions", "baseUrl": "https://example.invalid/v1"},
                    "access": {"type": "api-key", "apiKey": "sk-fixture-bad-999"},
                },
            },
        ])
        res_tpl = hcd.import_single_zcode_provider(
            self.home, self.profile, provider_id="custom_tpl", builtin_config_path=builtin_path
        )
        self.assertEqual(res_tpl["apiType"], "anthropic-messages")
        self.assertEqual(res_tpl["baseUrl"], "https://opencode.ai/zen/go/v1")
        with self.assertRaises(ValueError):
            hcd.import_single_zcode_provider(
                self.home, self.profile, provider_id="incomplete_provider", builtin_config_path=builtin_path
            )
        with self.assertRaises(ValueError):
            hcd.import_single_zcode_provider(
                self.home, self.profile, provider_id="account:bad_id", builtin_config_path=builtin_path
            )

        # 4. Reject query / fragment in HTTPS URL and reparse chains before mkdir
        with self.assertRaises(ValueError):
            hcd.write_manual_zcode_provider(
                self.profile, api_key="sk-fixture-url-123", base_url="https://opencode.ai/zen/go/v1?x=1"
            )
        with self.assertRaises(ValueError):
            hcd.write_manual_zcode_provider(
                self.profile, api_key="sk-fixture-url-456", base_url="https://opencode.ai/zen/go/v1#frag"
            )
        reparse_parent = self.tmp / "reparse_parent"
        reparse_parent.mkdir()
        with patch.object(hcd, "_is_reparse_point", side_effect=lambda p: p.name == "reparse_parent"):
            blocked_target = reparse_parent / "new_profile"
            with self.assertRaises(PermissionError):
                hcd.write_manual_zcode_provider(blocked_target, api_key="sk-fixture-reparse-1")
            self.assertFalse(blocked_target.exists())

    def test_workbench_js_no_double_stringify_and_unverified_copy(self):
        root = Path(__file__).resolve().parent.parent
        wb = (root / "window" / "kimi_vendor" / "workbench.js").read_text(encoding="utf-8")
        self.assertIn("body: { role:", wb)
        idx = wb.index('"/api/ops/credential-dialog"')
        self.assertNotIn("JSON.stringify", wb[idx:idx + 120])
        self.assertIn("待验证", wb)


class WorkbenchCredentialApiTests(TeamUp20WorkbenchApiTests):
    def test_quota_login_accepts_only_same_origin_eligible_pool_and_role(self):
        launched = []
        server, origin, _, _ = self._start_server(
            quota_pools_provider=lambda **_: {"pools": {"kimi-allowed": {"reauthRole": "kimicode"}}},
            credential_dialog_launcher=lambda role, pub_dir: launched.append(role) or {"ok": True},
        )
        port = server.server_port
        path = "/api/ops/credential-dialog"
        headers = {"Origin": origin, "Content-Type": "application/json"}
        body = {"role": "kimicode", "poolId": "kimi-allowed"}
        self.assertEqual(self._req(port, "POST", path, body=body, headers={**headers, "Origin": "https://unknown.test"})[0], 403)
        self.assertEqual(self._req(port, "POST", path, body={**body, "role": "codex"}, headers=headers)[0], 409)
        self.assertEqual(self._req(port, "POST", path, body={**body, "poolId": "kimi-no-login"}, headers=headers)[0], 409)
        self.assertEqual(self._req(port, "POST", path, body={**body, "argv": ["--other"]}, headers=headers)[0], 400)
        self.assertEqual(launched, [])
        self.assertEqual(self._req(port, "POST", path, body=body, headers=headers)[0], 202)
        self.assertEqual(launched, ["kimicode"])

    def test_ops_status_exposes_sanitized_credentials_and_launches_dialog(self):
        launched = []
        server, origin, _, _ = self._start_server(
            credential_dialog_launcher=lambda role, pub_dir: launched.append((role, pub_dir)) or {"ok": True}
        )
        port = server.server_port
        headers = {"Host": f"127.0.0.1:{port}", "Origin": origin, "Sec-Fetch-Site": "same-origin"}

        st, raw, _ = self._req(port, "GET", "/api/ops/status", headers=headers)
        self.assertEqual(st, 200)
        body = json.loads(raw)
        self.assertIn("credentialHosts", body)
        self.assertEqual(body["credentialHosts"][0]["role"], "zcode")
        self.assertNotIn(b"apiKey", raw)

        # Reject invalid roles or unexpected extra fields
        bad_st, _, _ = self._req(
            port, "POST", "/api/ops/credential-dialog",
            body={"role": "zcode", "apiKey": "must-reject"},
            headers={**headers, "Content-Type": "application/json"},
        )
        self.assertEqual(bad_st, 400)

        bad_role, _, _ = self._req(
            port, "POST", "/api/ops/credential-dialog",
            body={"role": "codex"},
            headers={**headers, "Content-Type": "application/json"},
        )
        self.assertEqual(bad_role, 400)

        ok_st, ok_raw, _ = self._req(
            port, "POST", "/api/ops/credential-dialog",
            body={"role": "zcode"},
            headers={**headers, "Content-Type": "application/json"},
        )
        self.assertEqual(ok_st, 202)
        self.assertTrue(json.loads(ok_raw)["launched"])
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0][0], "zcode")

    def test_shared_config_dir_fails_closed_without_zcode_profile_and_reads_status_from_profile(self):
        with tempfile.TemporaryDirectory() as td:
            shared_dir = Path(td) / "public"
            shared_dir.mkdir(parents=True)
            server, origin, _, _ = self._start_server(shared_config_dir=shared_dir)
            port = server.server_port
            headers = {"Host": f"127.0.0.1:{port}", "Origin": origin, "Sec-Fetch-Site": "same-origin"}

            # zcode-profile does not exist yet -> fail closed with 409 zcode_profile_not_provisioned
            st, raw, _ = self._req(
                port, "POST", "/api/ops/credential-dialog",
                body={"role": "zcode"},
                headers={**headers, "Content-Type": "application/json"},
            )
            self.assertEqual(st, 409)
            self.assertEqual(json.loads(raw)["code"], "zcode_profile_not_provisioned")

            # Once provisioned, host-credentials-status.json lives under writable zcode-profile/
            zprof = Path(td) / "zcode-profile"
            zprof.mkdir()
            (zprof / "host-credentials-status.json").write_text(
                json.dumps({
                    "role": "zcode",
                    "configured": True,
                    "verified": False,
                    "providerName": "OpenCode Go",
                    "errorCategory": "auth_invalid",
                }),
                encoding="utf-8",
            )
            st2, raw2, _ = self._req(port, "GET", "/api/ops/status", headers=headers)
            self.assertEqual(st2, 200)
            ch = json.loads(raw2)["credentialHosts"][0]
            self.assertTrue(ch["configured"])
            self.assertFalse(ch["verified"])
            self.assertEqual(ch["errorCategory"], "auth_invalid")

            # Tampered status file with secret-like keys must fail closed and never leak secrets
            (zprof / "host-credentials-status.json").write_text(
                json.dumps({
                    "role": "zcode",
                    "configured": True,
                    "apiKey": "must-strip-if-ever-present",
                }),
                encoding="utf-8",
            )
            st3, raw3, _ = self._req(port, "GET", "/api/ops/status", headers=headers)
            self.assertEqual(st3, 200)
            self.assertNotIn(b"must-strip-if-ever-present", raw3)
            self.assertFalse(json.loads(raw3)["credentialHosts"][0]["configured"])

    def test_model_preferences_do_not_modify_zcode_credentials_and_quotas_merge_pools(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shared_dir = root / "public"
            shared_dir.mkdir(parents=True)
            zprof = root / "zcode-profile"
            (zprof / ".zcode" / "v2").mkdir(parents=True)
            hcd.write_manual_zcode_provider(
                zprof, api_key="sk-fixture-preserve-key-999", model_id="glm-5.3-flash"
            )
            hcd.write_sanitized_host_status(
                zprof / "host-credentials-status.json",
                {"role": "zcode", "configured": True, "verified": True, "modelId": "glm-5.3-flash"},
            )

            sample_models = {
                "schema": "teamup.model_probe.v1",
                "probedAt": "2026-12-04T00:00:00Z",
                "roles": {
                    "codex": {
                        "defaultModel": "gpt-6.2-sol",
                        "availableModels": [{"id": "gpt-6.2-sol"}, {"id": "gpt-6-astra"}],
                        "supportsCliOverride": True,
                    },
                    "zcode": {
                        "defaultModel": "glm-5.3-flash",
                        "availableModels": [{"id": "glm-5.3-flash"}, {"id": "kimi-k3.1-pro"}],
                        "supportsCliOverride": False,
                    },
                },
            }
            sample_pools = {
                "schema": "teamup.quota_pools.v1",
                "syncedAt": "2026-12-04T00:00:00Z",
                "bindings": {"codex": "chatgpt-pro-native"},
                "pools": {
                    "chatgpt-pro-native": {
                        "id": "chatgpt-pro-native",
                        "status": "ok",
                        "ok": True,
                        "source": "chatgpt_wham_usage",
                        "subPools": [{"name": "5h", "pct": 91.0, "remainingRatio": 0.91}],
                    }
                },
            }
            server, origin, _, _ = self._start_server(
                shared_config_dir=shared_dir,
                snapshot={
                    "contractVersion": "2.2.0",
                    "projectId": "proj-default",
                    "stardust": {"quota": {"codex": {"remainingRatio": None}}},
                    "bindingSessions": [{"id": "codex", "state": "verified"}],
                    "agents": [{"id": "codex", "activity": {"state": "idle"}}],
                },
                models_provider=lambda **_kw: sample_models,
                quota_pools_provider=lambda **_kw: sample_pools,
            )
            port = server.server_port
            headers = {"Host": f"127.0.0.1:{port}", "Origin": origin, "Sec-Fetch-Site": "same-origin"}

            # Unlisted model fails closed with 400
            bad_st, bad_raw, _ = self._req(
                port, "POST", "/api/models/default",
                body={"role": "codex", "modelId": "not-in-catalog"},
                headers={**headers, "Content-Type": "application/json"},
            )
            self.assertEqual(bad_st, 400)
            self.assertEqual(json.loads(bad_raw)["code"], "bad_model_override")

            # A model preference cannot rewrite the isolated verified provider.
            ok_st, ok_raw, _ = self._req(
                port, "POST", "/api/models/default",
                body={"role": "zcode", "modelId": "kimi-k3.1-pro"},
                headers={**headers, "Content-Type": "application/json"},
            )
            self.assertEqual(ok_st, 409)
            self.assertEqual(json.loads(ok_raw)["code"], "model_override_not_supported")
            zcfg = json.loads((zprof / ".zcode" / "v2" / "provider_config.json").read_text(encoding="utf-8"))
            self.assertEqual(zcfg["config"]["defaultModelSelection"]["modelId"], "glm-5.3-flash")
            self.assertEqual(
                zcfg["config"]["providerConfigRules"]["providerRules"][0]["config"]["access"]["apiKey"],
                "sk-fixture-preserve-key-999",
            )
            self.assertEqual(
                hcd.read_sanitized_host_status(zprof / "host-credentials-status.json")["modelId"],
                "glm-5.3-flash",
            )
            saved_st, saved_raw, _ = self._req(
                port, "POST", "/api/models/default",
                body={"role": "codex", "modelId": "gpt-6-astra"},
                headers={**headers, "Content-Type": "application/json"},
            )
            self.assertEqual(saved_st, 200)
            self.assertEqual(json.loads(saved_raw)["roles"]["codex"]["selectedModel"], "gpt-6-astra")

            # /api/quotas merges pool remainingRatio when snapshot ratio is None
            q_st, q_raw, _ = self._req(port, "GET", "/api/quotas", headers=headers)
            self.assertEqual(q_st, 200)
            self.assertAlmostEqual(json.loads(q_raw)["quotas"]["codex"]["remainingRatio"], 0.91)


if __name__ == "__main__":
    unittest.main()
