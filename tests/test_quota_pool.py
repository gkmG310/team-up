"""Murphy's Law unit tests for decoupled Role -> Binding -> QuotaPool reader."""
from __future__ import annotations

import base64
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))

from trisession import quota_pool  # noqa: E402


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _write_zcode_go(profile: Path, key: str, *, verified: bool) -> None:
    url = "https://opencode.ai/zen/go/v1"
    _write_json(profile / ".zcode" / "v2" / "provider_config.json", {
        "schemaVersion": 1,
        "config": {
            "defaultModelSelection": {"providerId": "opencode-go-chat", "modelId": "deepseek-flash"},
            "providerConfigRules": {"providerRules": [{
                "providerId": "opencode-go-chat",
                "enabled": True,
                "config": {"api": {"baseUrl": url}, "access": {"type": "api-key", "apiKey": key},
                           "personalModelIds": ["deepseek-flash"]},
            }]},
        },
    })
    _write_json(profile / "host-credentials-status.json", {
        "role": "zcode", "configured": True, "verified": verified, "providerId": "opencode-go-chat",
        "modelId": "deepseek-flash", "baseUrl": url,
    })


def _seed_cc_switch_dir(cc_dir: Path, *, with_malicious_script: bool = False) -> dict[str, str]:
    cc_dir.mkdir(parents=True, exist_ok=True)
    secrets_used = {
        "codex_refresh": "rt_codex_super_secret_token_12345",
        "codex_access": "test_codex_access_only_token_12345",
        "codex_id": "eyJhbGciOiJSUzI1NiJ9.eyJlbWFpbCI6ImdrdW1hckBnbWFpbC5jb20ifQ.sig_codex_999",
        "kimi_tok": "eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOiIxMjMifQ.sig_kimi_888",
        "agy_tok_1": "ya29.a0AfH6SM_agy_secret_token_one_777",
        "agy_tok_2": "ya29.a0AfH6SM_agy_secret_token_two_666",
        "opencode_key": "sk-proj-opencode-go-secret-key-555555",
    }

    (cc_dir / "codex_oauth_auth.json").write_text(json.dumps({
        "version": 1,
        "default_account_id": "acc-codex-1",
        "accounts": {
            "acc-codex-1": {
                "account_id": "acc-codex-1",
                "chatgpt_account_id": "acct_cgpt_1",
                "email": "gkumar@gmail.com",
                "refresh_token": secrets_used["codex_refresh"],
                "access_token": secrets_used["codex_access"],
                "id_token": secrets_used["codex_id"],
            }
        },
    }), encoding="utf-8")

    (cc_dir / "kimi_accounts.json").write_text(json.dumps({
        "version": 1,
        "accounts": {
            "managed:kimi-code": {
                "user_id": "u-kimi-1",
                "nickname": "登月者landing",
                "token": secrets_used["kimi_tok"],
            }
        },
    }), encoding="utf-8")

    def observed_agy(pct):
        return {
            "success": True,
            "queriedAt": int((time.time() - 60) * 1000),
            "tiers": [
                {"name": "agy_gemini_five_hour", "utilization": pct},
                {"name": "agy_gemini_weekly", "utilization": pct + 10},
                {"name": "agy_third_party_five_hour", "utilization": 0},
                {"name": "agy_third_party_weekly", "utilization": 12},
            ],
        }

    (cc_dir / "agy_accounts.json").write_text(json.dumps({
        "version": 1,
        "accounts": {
            "agy-1": {
                "sub": "1001",
                "email": "gkumar@gmail.com",
                "requires_reauth": False,
                "credential": {"token": secrets_used["agy_tok_1"], "id_token_email": "gkumar@gmail.com"},
                "last_quota": observed_agy(37),
            },
            "agy-2": {
                "sub": "1002",
                "email": "anh@gmail.com",
                "requires_reauth": False,
                "credential": {"token": secrets_used["agy_tok_2"], "id_token_email": "anh@gmail.com"},
                "last_quota": observed_agy(44),
            },
            "agy-3": {
                "sub": "1003",
                "email": "expired@gmail.com",
                "requires_reauth": True,
                "credential": {"token": ""},
            },
        },
    }), encoding="utf-8")

    db_path = cc_dir / "cc-switch.db"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute(
            """
            CREATE TABLE providers (
                id TEXT NOT NULL,
                app_type TEXT NOT NULL,
                name TEXT NOT NULL,
                settings_config TEXT NOT NULL,
                website_url TEXT,
                category TEXT,
                sort_index INTEGER DEFAULT 0,
                meta TEXT NOT NULL DEFAULT '{}',
                is_current BOOLEAN NOT NULL DEFAULT 0,
                limit_daily_usd TEXT,
                limit_monthly_usd TEXT,
                cost_multiplier TEXT NOT NULL DEFAULT '1.0',
                provider_type TEXT,
                PRIMARY KEY (id, app_type)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE proxy_request_logs (
                request_id TEXT PRIMARY KEY,
                provider_id TEXT NOT NULL,
                app_type TEXT NOT NULL,
                model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
                total_cost_usd TEXT NOT NULL DEFAULT '0',
                created_at INTEGER NOT NULL
            )
            """
        )
        script_code = (
            "require('child_process').execSync('echo PWNED'); process.exit(1);"
            if with_malicious_script
            else "return {};"
        )
        oc_meta = json.dumps({
            "usage_script": {
                "enabled": True,
                "language": "javascript",
                "code": script_code,
                "templateType": "token_plan",
                "codingPlanProvider": "opencode_go",
            }
        })
        oc_cfg = json.dumps({
            "name": "OpenCode Go",
            "options": {"apiKey": secrets_used["opencode_key"]},
            "models": {"deepseek-v4.1-flash": {}},
        })
        for app in ("opencode", "codex", "kimi"):
            conn.execute(
                "INSERT INTO providers (id, app_type, name, settings_config, meta, is_current) VALUES (?, ?, ?, ?, ?, ?)",
                ("opencode-go", app, "OpenCode Go", oc_cfg, oc_meta, 1 if app == "opencode" else 0),
            )
        conn.execute(
            "INSERT INTO providers (id, app_type, name, settings_config, meta, is_current) VALUES (?, ?, ?, ?, ?, ?)",
            ("deepseek-dsh", "dsh", "DeepSeek", json.dumps({"models": ["deepseek-chat"]}), "{}", 1),
        )
        now_ts = int(time.time())
        conn.execute(
            """
            INSERT INTO proxy_request_logs (
                request_id, provider_id, app_type, model,
                input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                total_cost_usd, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ("req-dsh-1", "deepseek-dsh", "dsh", "deepseek-chat", 200, 100, 800, 0, "0.42", now_ts),
        )
        conn.commit()
    return secrets_used


def _assert_no_secrets(testcase: unittest.TestCase, obj: object, secret_values: list[str]) -> None:
    forbidden_keys = {
        "access_token", "refresh_token", "id_token", "token", "tokens",
        "cookie", "cookies", "authorization", "api_key", "apikey", "secret",
    }
    if isinstance(obj, dict):
        for k, v in obj.items():
            testcase.assertNotIn(str(k).lower(), forbidden_keys, f"forbidden key leaked: {k}")
            _assert_no_secrets(testcase, v, secret_values)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_secrets(testcase, item, secret_values)
    elif isinstance(obj, str):
        for sec in secret_values:
            testcase.assertNotIn(sec, obj)
        for prefix in ("sk-proj-", "eyJ", "ya29.", "Bearer "):
            testcase.assertNotIn(prefix, obj)


class QuotaPoolTest(unittest.TestCase):
    def test_cache_only_skips_connector_and_inflight_wait(self):
        with tempfile.TemporaryDirectory() as folder:
            def network(*_args, **_kwargs):
                self.fail("dry-run quota lookup must not start a connector")
            self.assertEqual(quota_pool.read_quota_pools(folder, http_fetcher=network, cache_only=True), {})
    def setUp(self) -> None:
        quota_pool.clear_quota_pool_cache()

    def tearDown(self) -> None:
        quota_pool.clear_quota_pool_cache()

    def test_one_go_request_for_same_key_and_distinct_key_never_merges(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cc_dir, zprofile = home / ".cc-switch", home / "zcode-profile"
            cc_dir.mkdir()
            key, other = "fixture-go-shared-credential", "fixture-go-other-credential"
            _write_json(home / ".config" / "opencode" / "opencode.json", {
                "model": "opencode-go/deepseek-flash",
                "provider": {"opencode": {"options": {"baseURL": "https://opencode.ai/zen/go/v1", "apiKey": key}}},
            })
            kimi = home / ".kimi-code" / "config.toml"
            kimi.parent.mkdir()
            kimi.write_text(
                'default_model = "go/flash"\n[models."go/flash"]\nprovider = "OpenCode Go"\nmodel = "flash"\n'
                f'[providers."OpenCode Go"]\nbase_url = "https://opencode.ai/zen/go/v1"\napi_key = "{key}"\n',
                encoding="utf-8",
            )
            dsh = home / ".dsh" / ".credentials.yaml"
            dsh.parent.mkdir()
            dsh.write_text(f'version: 1\nrefs:\n  OPENCODE_GO_API_KEY: "{key}"\n', encoding="utf-8")
            _write_zcode_go(zprofile, key, verified=True)
            calls = []

            def fetch(url, **options):
                calls.append((url, options["method"], options["headers"]))
                if options["headers"].get("Authorization") == "Bearer " + other:
                    raise urllib.error.HTTPError(url, 403, "no plan", {}, None)
                return 200, {}, {"usage": {
                    "rolling": {"percent": 0, "resetsAt": "2099-01-01T00:00:00Z"},
                    "weekly": {"percent": 32, "resetsAt": "2099-01-01T00:00:00Z"},
                    "monthly": {"percent": 102},
                }}

            with (patch.object(quota_pool, "_is_default_cc_switch_dir", return_value=True),
                  patch.object(Path, "home", return_value=home),
                  patch("trisession.model_probe._probe_dsh_headless", return_value={
                      "source": "dsh_headless_profile", "quotaService": "opencode_go", "quotaKeyRef": "OPENCODE_GO_API_KEY",
                  })):
                result = quota_pool.read_quota_pools(cc_dir, zcode_profile_dir=zprofile, http_fetcher=fetch)
                go = result["pools"]["opencode-go-shared"]
                self.assertEqual(set(go["sharedByRoles"]), {"dsh", "opencode", "kimicode", "zcode"})
                self.assertEqual([window["pct"] for window in go["subPools"]], [100, 68, 0])
                self.assertEqual(go["subPools"][0]["reset"], "")
                self.assertTrue(go["subPools"][1]["reset"])
                self.assertEqual(calls, [(quota_pool._ENDPOINT_OPENCODE_GO_USAGE, "GET", {
                    "Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": "teamup/2.0",
                })])
                calls.clear()
                _write_zcode_go(zprofile, other, verified=True)
                result = quota_pool.read_quota_pools(cc_dir, zcode_profile_dir=zprofile, http_fetcher=fetch, force_refresh=True)
                self.assertEqual(len(calls), 2)
                self.assertEqual(result["pools"][result["bindings"]["zcode"]]["status"], "subscription_unavailable")
                self.assertNotIn("zcode", result["pools"]["opencode-go-shared"]["sharedByRoles"])
                _assert_no_secrets(self, result, [key, other])
                calls.clear()
                _write_zcode_go(zprofile, other, verified=False)
                result = quota_pool.read_quota_pools(cc_dir, zcode_profile_dir=zprofile, http_fetcher=fetch, force_refresh=True)
                self.assertIsNone(result["bindings"]["zcode"])
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][2]["Authorization"], "Bearer " + key)

    def test_native_codex_merges_managed_and_cockpit_and_never_refreshes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cc_dir, cockpit = home / ".cc-switch", home / ".cockpit_tools"
            cc_dir.mkdir()
            cockpit.mkdir()
            email, access, refresh = "codex-user@example.com", "fixture-access-live", "fixture-rotate-never"
            _write_json(cc_dir / "codex_oauth_auth.json", {
                "default_account_id": "other-managed",
                "accounts": {
                    "local-managed": {"chatgpt_account_id": "workspace-1", "email": email, "refresh_token": refresh},
                    "other-managed": {"chatgpt_account_id": "workspace-2", "email": "other@example.com",
                                      "refresh_token": "fixture-other-refresh"},
                },
            })
            claims = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
            auth = home / ".codex" / "auth.json"
            _write_json(auth, {"auth_mode": "chatgpt", "tokens": {
                "account_id": "workspace-1", "access_token": access, "refresh_token": refresh,
                "id_token": "header." + claims + ".signature",
            }})
            before = auth.read_bytes()
            with closing(sqlite3.connect(cockpit / "codex_accounts.sqlite")) as conn:
                conn.execute("CREATE TABLE summaries (position INTEGER, account_id TEXT, email TEXT)")
                conn.execute("INSERT INTO summaries VALUES (0, 'cockpit-local-id', ?)", (email,))
                conn.commit()
            with closing(sqlite3.connect(cockpit / "codex-quota-history-v1.sqlite")) as conn:
                conn.execute("CREATE TABLE quota_samples (account_id TEXT, observed_at INTEGER, short_remaining INTEGER, weekly_remaining INTEGER)")
                conn.execute("INSERT INTO quota_samples VALUES ('cockpit-local-id', ?, 70, 90)", (int(time.time() * 1000 - 30_000),))
                conn.commit()
            requests = []

            def fetch(url, **options):
                requests.append((url, options))
                return 401, {}, {}

            with (patch.object(quota_pool, "_is_default_cc_switch_dir", return_value=True),
                  patch.object(Path, "home", return_value=home)):
                snap = quota_pool.read_quota_pools(cc_dir, cockpit_dir=cockpit, http_fetcher=fetch)
            codex = [p for p in snap["pools"].values() if p["provider"] == "chatgpt_pro"]
            self.assertEqual(len(codex), 2)
            current = snap["pools"][snap["bindings"]["codex"]]
            self.assertEqual(current["account"], "cod***@example.com")
            self.assertEqual(current["refreshStatus"], "refresh_pending")
            self.assertEqual(current["source"], "cockpit_tools_sqlite")
            self.assertFalse(current["stale"])
            self.assertEqual([w["pct"] for w in current["subPools"]], [70, 90])
            self.assertEqual(len(requests), 1)
            endpoint, request = requests[0]
            self.assertEqual(endpoint, quota_pool._ENDPOINT_CHATGPT_USAGE)
            self.assertEqual(request["method"], "GET")
            self.assertEqual(request["headers"], {
                "Authorization": "Bearer " + access, "ChatGPT-Account-Id": "workspace-1",
                "Accept": "application/json", "User-Agent": "codex-cli",
            })
            self.assertEqual(auth.read_bytes(), before)
            _assert_no_secrets(self, snap, [access, refresh, email])

    def test_agy_threshold_and_newer_cockpit_matches_unique_email(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cc_dir, cockpit = Path(td) / "cc", Path(td) / "cockpit"
            cc_dir.mkdir()
            cockpit.mkdir()
            now, email = 1_800_000_000, "agy-user@example.com"
            _write_json(cc_dir / "agy_accounts.json", {"accounts": {"live": {
                "email": email, "credential": {"token": "fixture-unused-agy-token"},
                "last_quota": {"queriedAt": (now - 1800) * 1000,
                               "tiers": [{"name": "agy_gemini_five_hour", "utilization": 22}]},
            }}})
            with closing(sqlite3.connect(cockpit / "antigravity_accounts.sqlite")) as conn:
                conn.execute("CREATE TABLE summaries (position INTEGER, account_id TEXT, email TEXT)")
                conn.execute("INSERT INTO summaries VALUES (0, 'cockpit-id', ?)", (email,))
                conn.execute("INSERT INTO summaries VALUES (1, 'reserve-id', 'backup@example.com')")
                conn.execute("CREATE TABLE account_index_state (singleton INTEGER PRIMARY KEY, state TEXT)")
                conn.commit()
            with closing(sqlite3.connect(cockpit / "platform-quota-history-v1.sqlite")) as conn:
                conn.execute("CREATE TABLE quota_observations (platform TEXT, account_id TEXT, metric TEXT, label TEXT, remaining INTEGER, reset_at INTEGER, observed_at INTEGER)")
                conn.execute("INSERT INTO quota_observations VALUES ('antigravity', 'cockpit-id', 'gemini-5h', 'Gemini', 51, 0, ?)", ((now - 1799) * 1000,))
                conn.execute("INSERT INTO quota_observations VALUES ('antigravity', 'reserve-id', 'gemini-5h', 'Gemini', 99, 0, ?)", ((now - 10) * 1000,))
                conn.commit()
            requests = []

            def fetch(url, **options):
                requests.append(url)
                return 401, {}, {}

            with patch.object(quota_pool.time, "time", return_value=now):
                self.assertFalse(quota_pool._recent_cockpit_sample((now - 1800) * 1000))
                self.assertTrue(quota_pool._recent_cockpit_sample((now - 1799) * 1000))
                snap = quota_pool.read_quota_pools(cc_dir, cockpit_dir=cockpit, http_fetcher=fetch)
                self.assertIsNone(snap["bindings"]["antigravity"])
                with closing(sqlite3.connect(cockpit / "antigravity_accounts.sqlite")) as conn:
                    conn.execute("INSERT INTO account_index_state VALUES (1, ?)", (json.dumps({
                        "complete": True, "current_id": "cockpit-id", "saw_current_id": False,
                    }),))
                    conn.commit()
                snap = quota_pool.read_quota_pools(cc_dir, cockpit_dir=cockpit, http_fetcher=fetch, force_refresh=True)
            current = snap["pools"][snap["bindings"]["antigravity"]]
            self.assertEqual(current["source"], "cockpit_tools_sqlite")
            self.assertFalse(current["stale"])
            self.assertEqual(current["subPools"][0]["pct"], 51)
            self.assertEqual(sum(p["provider"] == "antigravity" for p in snap["pools"].values()), 2)
            self.assertEqual(requests, [])

    def test_codex_windows_use_authoritative_duration_and_reset_when_available(self) -> None:
        now = 1_800_000_000
        with patch.object(quota_pool.time, "time", return_value=now):
            windows = quota_pool._parse_chatgpt_usage({"rate_limit": {
                "primary_window": {
                    "used_percent": 45, "limit_window_seconds": 604800, "reset_at": now + 7200,
                    "reset_after_seconds": 3,
                },
                "secondary_window": {"used_percent": 6, "reset_after_seconds": 3600},
            }})
        self.assertEqual(windows, [
            {"name": "每周额度", "pct": 55.0, "remainingRatio": 0.55, "reset": "2 小时 0 分钟后重置"},
            {"name": "每周额度", "pct": 94.0, "remainingRatio": 0.94, "reset": "1 小时 0 分钟后重置"},
        ])

    def test_go_switch_targets_require_supported_schema_exact_url_and_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cc_dir = Path(td) / ".cc-switch"
            cc_dir.mkdir()
            key, other = "fixture-eligible-shared-key", "fixture-different-account-key"
            good_url = "https://opencode.ai/zen/go/v1"
            opencode = {"options": {"baseURL": good_url, "apiKey": key}, "models": {"flash": {}}}
            kimi = {"provider": {"base_url": good_url, "api_key": key}, "models": {"alt/flash": {"provider": "kimi-backup"}}}
            with closing(sqlite3.connect(cc_dir / "cc-switch.db")) as conn:
                conn.execute("CREATE TABLE providers (id TEXT, app_type TEXT, settings_config TEXT, is_current INTEGER)")
                conn.executemany("INSERT INTO providers VALUES (?, ?, ?, ?)", [
                    (pid, app, json.dumps(cfg), active) for pid, app, cfg, active in [
                        ("go-backup", "opencode", opencode, 0),
                        ("kimi-backup", "kimi", kimi, 0),
                        ("opencode-bad-url", "opencode", {"options": {"baseURL": good_url + "/elsewhere", "apiKey": key}, "models": {"flash": {}}}, 0),
                        ("opencode-bad-key", "opencode", {"options": {"baseURL": good_url, "apiKey": other}, "models": {"flash": {}}}, 0),
                        ("opencode-current", "opencode", opencode, 1),
                        ("no-supported-schema", "opencode", {"options": opencode["options"]}, 0),
                        ("dsh-backup", "dsh", opencode, 0),
                    ]
                ])
                conn.commit()
            targets = quota_pool._go_switch_targets(cc_dir, {"dsh": key}, lambda url: url == good_url)
            self.assertEqual(targets, {key: [
                {"role": "kimicode", "providerId": "kimi-backup"},
                {"role": "opencode", "providerId": "go-backup"},
            ]})

    def test_kimi_expired_oauth_stays_pending_and_global_usage_is_fixed(self) -> None:
        from trisession.kimi_renewal import credential_name

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cc_dir = home / ".cc-switch"
            cc_dir.mkdir()
            selection = home / ".kimi-code" / "config.toml"
            selection.parent.mkdir()
            selection.write_text(
                'default_model = "official"\n[models.official]\nprovider = "managed:kimi-code"\nmodel = "kimi-k2"\n'
                '[providers."managed:kimi-code"]\nbase_url = "https://api.kimi.ai/coding/v1"\n'
                '[providers."managed:kimi-code".oauth]\n'
                f'key = "oauth/{Path(credential_name("global")).stem}"\n',
                encoding="utf-8",
            )
            credentials = home / ".kimi-code" / "credentials" / credential_name("global")
            key, refresh = "fixture-eligible-kimi-access", "fixture-never-refresh"
            document = {"access_token": key, "refresh_token": refresh, "expires_at": time.time() - 600}
            _write_json(credentials, document)
            old = credentials.read_bytes()
            calls = []

            def fetch(url, **options):
                calls.append((url, options["method"], options["headers"].get("Authorization")))
                return 403, {}, {}

            with (patch.object(quota_pool, "_is_default_cc_switch_dir", return_value=True),
                  patch.object(Path, "home", return_value=home)):
                snap = quota_pool.read_quota_pools(cc_dir, http_fetcher=fetch)
                pool = snap["pools"][snap["bindings"]["kimicode"]]
                self.assertEqual(pool["status"], "refresh_pending")
                self.assertEqual(calls, [])
                self.assertEqual(credentials.read_bytes(), old)
                _write_json(credentials, {**document, "expires_at": time.time() + 600})
                changed = credentials.read_bytes()
                snap = quota_pool.read_quota_pools(cc_dir, http_fetcher=fetch, force_refresh=True)
            self.assertEqual(calls, [(quota_pool._ENDPOINT_KIMI_GLOBAL_USAGE, "GET", "Bearer " + key)])
            self.assertEqual(snap["pools"][snap["bindings"]["kimicode"]]["status"], "refresh_pending")
            self.assertEqual(credentials.read_bytes(), changed)
            _assert_no_secrets(self, snap, [key, refresh])

    def test_kimi_native_official_backup_does_not_follow_go_model_selection(self) -> None:
        from trisession import model_probe

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cc = home / ".cc-switch"
            cc.mkdir()
            managed = "managed:kimi-code"
            native_path = home / ".kimi-code/credentials/kimi-code.json"
            native_key, old_key = "fixture-native-kimi-access", "fixture-expired-kimi-access"
            cached = {"accounts": {managed: {"token": old_key, "expires_at": 1}}}
            _write_json(cc / "kimi_accounts.json", cached)
            native = {"access_token": native_key, "refresh_token": "fixture-no-rotation", "expires_at": time.time() + 900}
            _write_json(native_path, native)
            original = native_path.read_bytes()
            observed = []

            def fetch(url, **options):
                observed.append((url, options["method"], options["headers"].get("Authorization")))
                if url == quota_pool._ENDPOINT_OPENCODE_GO_USAGE:
                    return 200, {}, {"weekly": {"usage": 1, "limit": 10}}
                return 200, {}, {
                    "usage": {"limit": "100", "remaining": "96"},
                    "limits": [{"detail": {"limit": "200", "remaining": "100"}, "window": {"duration": 300}}],
                }

            with (patch.object(Path, "home", return_value=home),
                  patch.object(quota_pool, "_is_default_cc_switch_dir", return_value=True),
                  patch.object(quota_pool, "_kimi_config", return_value=("https://opencode.ai/zen/go/v1", "fixture-go-key")),
                  patch.object(model_probe, "_probe_kimicode", return_value={"quotaService": "opencode_go"})):
                data = quota_pool.read_quota_pools(cc, http_fetcher=fetch, force_refresh=True)
                pool = next(p for p in data["pools"].values() if p["provider"] == "kimi_official")
                self.assertEqual(pool["status"], "ok")
                self.assertEqual([window["pct"] for window in pool["subPools"]], [50.0, 96.0])
                self.assertEqual(pool["reauthRole"], "kimicode")
                self.assertEqual(data["pools"][data["bindings"]["kimicode"]]["provider"], "opencode_go")
                self.assertIn((quota_pool._ENDPOINT_KIMI_USAGE, "GET", f"Bearer {native_key}"), observed)
                self.assertFalse(any(old_key in str(item) for item in observed))
                self.assertEqual(native_path.read_bytes(), original)
                _assert_no_secrets(self, data, [native_key, old_key, native["refresh_token"]])

                _write_json(native_path, {**native, "expires_at": 1})
                data = quota_pool.read_quota_pools(cc, http_fetcher=fetch, force_refresh=True)
                pool = next(p for p in data["pools"].values() if p["provider"] == "kimi_official")
                self.assertEqual((pool["status"], pool["reauthRole"]), ("refresh_pending", "kimicode"))
                _write_json(cc / "kimi_accounts.json", {**cached, "dismissed": [managed]})
                observed.clear()
                quota_pool.read_quota_pools(cc, http_fetcher=fetch, force_refresh=True)
                self.assertFalse(any(native_key in str(item) for item in observed))

    def test_kimi_pending_reads_never_extend_the_last_good_sample(self) -> None:
        from trisession.kimi_renewal import POOL_ID

        with tempfile.TemporaryDirectory() as td:
            cc = Path(td)
            def data(status, bars):
                return {"pools": {POOL_ID: {"status": status, "subPools": bars}}}

            resolved = [{"remainingRatio": 0.5}]
            with patch.object(quota_pool, "_collect_all_pools", side_effect=[
                data("ok", resolved), data("refresh_pending", []), data("refresh_pending", []),
            ]):
                quota_pool.read_quota_pools(cc, force_refresh=True, now=0)
                recent = quota_pool.read_quota_pools(cc, force_refresh=True, now=quota_pool.STALE_TTL_SECONDS - 1)
                expired = quota_pool.read_quota_pools(cc, force_refresh=True, now=quota_pool.STALE_TTL_SECONDS + 1)
            self.assertEqual(recent["pools"][POOL_ID]["subPools"], resolved)
            self.assertTrue(recent["pools"][POOL_ID]["stale"])
            self.assertEqual(expired["pools"][POOL_ID]["subPools"], [])

    def test_kimi_usage_ratios_keep_two_decimals_and_replace_matching_windows(self):
        reset = "2099-12-01T00:00:00Z"
        payload = {
            "limits": [
                {"window": {"duration": 300}, "detail": {"limit": 4, "remaining": 1, "resetTime": reset}},
                {"window": {"duration": 300}, "detail": {"limit": 4, "remaining": 2}},
            ],
            "usage": {"limit":10,"remaining":1},
            "usages": {"limit_5h":{"used_ratio":0},"limit_7d":{"used_ratio":"0.0507"}},
        }
        windows = quota_pool._parse_kimi_usage(payload)
        self.assertEqual([(x["name"],x["pct"]) for x in windows], [("5 小时额度",100.0),("每周额度",94.93)])
        self.assertEqual(windows[1]["remainingRatio"], 0.9493)
        self.assertTrue(windows[0]["reset"])
        for invalid in (True, -0.1, 1.1, float("nan"), {"value":0}):
            payload["usages"]["limit_5h"]["used_ratio"] = invalid
            self.assertEqual(quota_pool._parse_kimi_usage(payload)[0]["pct"],25.0)
        del payload["limits"]
        payload["usages"]["limit_5h"]["used_ratio"] = 1
        self.assertEqual(quota_pool._parse_kimi_usage(payload)[0]["pct"],0.0)

    def test_kimi_quota_counts_reject_invalid_limits_and_allow_numeric_strings(self) -> None:
        parse = quota_pool._parse_kimi_usage
        self.assertEqual(parse({"usage": {"limit": "4", "used": "1"}})[0]["pct"], 75.0)
        self.assertEqual(parse({"usage": {"limit": "4", "remaining": "-1"}})[0]["pct"], 0.0)
        for invalid in ("NaN", "1e999", "9" * 100, "0", True, None):
            self.assertEqual(parse({"usage": {"limit": invalid, "remaining": "1"}}), [])

    def test_dsh_uses_only_the_active_service_and_exact_issuer(self) -> None:
        key, official = "fixture-deepseek-api-key", "fixture-deepseek-platform-token"
        credentials = (
            "version: 1\nrecords:\n  deepseek-account-platform/default:\n    kind: grant\n    payload:\n"
            f"      token: {official}\n      issuer: https://platform.deepseek.com\n"
            f"refs:\n  DEEPSEEK_API_KEY: {key}\n"
        )
        calls = []

        def fetch(url, **options):
            calls.append((url, options["method"], options["headers"]))
            if url == quota_pool._ENDPOINT_DSH_ACCOUNT:
                return 200, {}, {"code": 0, "data": {"biz_data": {"normal_wallets": [{"currency": "CNY", "balance": "4.50"}]}}}
            return 200, {}, {"balance_infos": [{"currency": "USD", "total_balance": "2.50"}]}

        secrets = set()
        platform = quota_pool._dsh_pool("deepseek_official", {}, credentials, secrets, fetch, 5)
        balance = quota_pool._dsh_pool("deepseek_api", {"quotaKeyRef": "DEEPSEEK_API_KEY"}, credentials, secrets, fetch, 5)
        blocked = quota_pool._dsh_pool("deepseek_official", {},
                                       credentials.replace("platform.deepseek.com", "example.com"), secrets, fetch, 5)
        self.assertEqual(calls, [
            (quota_pool._ENDPOINT_DSH_ACCOUNT, "GET", {"Accept": "application/json", "x-dsh-auth-token": official}),
            (quota_pool._ENDPOINT_DEEPSEEK_BALANCE, "GET", {"Accept": "application/json", "Authorization": "Bearer " + key}),
        ])
        self.assertEqual(platform["wallets"], [{"currency": "CNY", "amount": "4.50", "kind": "充值"}])
        self.assertEqual(balance["wallets"], [{"currency": "USD", "amount": "2.50", "kind": "余额"}])
        self.assertEqual(blocked["status"], "no_samples")
        _assert_no_secrets(self, [platform, balance, blocked], [key, official])

    def test_decoupled_pools_all_accounts_and_readonly_files(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cc_dir = Path(raw) / ".cc-switch"
            secrets_used = _seed_cc_switch_dir(cc_dir, with_malicious_script=True)
            before_bytes = {p.name: p.read_bytes() for p in cc_dir.iterdir() if p.is_file()}
            urls_called = []

            def fake_fetcher(url: str, *, method: str, headers: dict, body: bytes | None, timeout: float):
                urls_called.append(url)
                self.assertLessEqual(timeout, 5.0)
                if "chatgpt.com" in url:
                    self.assertEqual(headers.get("Authorization"), f"Bearer {secrets_used['codex_access']}")
                    self.assertEqual(headers.get("User-Agent"), "codex-cli")
                    self.assertEqual(headers.get("ChatGPT-Account-Id"), "acct_cgpt_1")
                    return 200, {}, json.dumps({
                        "rate_limit": {
                            "primary_window": {"used_percent": 10, "reset_after_seconds": 7200},
                            "secondary_window": {"used_percent": 36, "reset_after_seconds": 565200},
                        }
                    }).encode("utf-8")
                if "api.kimi.com" in url:
                    return 200, {}, json.dumps({
                        "usage": {"limit": 100, "remaining": 96, "resetTime": "2099-01-01T00:00:00Z"},
                        "limits": [{
                            "window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                            "detail": {"limit": 100, "remaining": 99, "resetTime": "2099-01-01T00:00:00Z"},
                        }],
                    }).encode("utf-8")
                raise AssertionError(f"unexpected url: {url}")

            with (
                patch("subprocess.run", side_effect=AssertionError("subprocess forbidden")),
                patch("subprocess.Popen", side_effect=AssertionError("Popen forbidden")),
                patch("os.system", side_effect=AssertionError("os.system forbidden")),
            ):
                res = quota_pool.read_quota_pools(cc_dir, http_fetcher=fake_fetcher, now=100.0)

            self.assertEqual(urls_called, [quota_pool._ENDPOINT_CHATGPT_USAGE, quota_pool._ENDPOINT_KIMI_USAGE])
            self.assertEqual(res["schema"], "teamup.quota_pools.v1")
            bindings = res["bindings"]
            pools = res["pools"]

            self.assertTrue(bindings["codex"].startswith("chatgpt-pro-"))
            self.assertEqual(pools[bindings["codex"]]["account"], "gku***@gmail.com")
            self.assertEqual(pools[bindings["codex"]]["status"], "ok")

            self.assertTrue(bindings["kimicode"].startswith("kimi-official-"))
            self.assertEqual(pools[bindings["kimicode"]]["account"], "登月者landing")

            agy_pools = [p for p in pools.values() if p["provider"] == "antigravity"]
            self.assertEqual(len(agy_pools), 3)
            ok_agy = [p for p in agy_pools if p["status"] == "ok"]
            expired_agy = [p for p in agy_pools if p["status"] == "auth_expired"]
            self.assertEqual(len(ok_agy), 2)
            self.assertEqual(len(expired_agy), 1)
            for p in ok_agy:
                self.assertFalse(p["stale"])
                self.assertEqual(p["source"], "cc_switch_agy_cache")
                self.assertEqual(
                    [s["name"] for s in p["subPools"]],
                    ["Gemini 5 小时", "Gemini 每周", "Claude/GPT 5 小时", "Claude/GPT 每周"],
                )

            oc_pool = pools[bindings["opencode"]]
            self.assertEqual(oc_pool["status"], "unsupported")
            self.assertEqual(oc_pool["sharedByRoles"], ["opencode"])

            dsh_pool = pools[bindings["dsh"]]
            self.assertEqual(dsh_pool["status"], "unsupported")
            self.assertFalse(dsh_pool["ok"])
            self.assertEqual(dsh_pool["statusText"], "官方未开放查询")
            self.assertAlmostEqual(dsh_pool["todayCostUsd"], 0.42, places=2)
            self.assertAlmostEqual(dsh_pool["cacheHitRatio"], 0.8, places=2)

            _assert_no_secrets(self, res, list(secrets_used.values()) + ["gkumar@gmail.com", "anh@gmail.com", "execSync"])
            after_bytes = {p.name: p.read_bytes() for p in cc_dir.iterdir() if p.is_file()}
            self.assertEqual(before_bytes, after_bytes)

    def test_ssrf_url_validation_and_redirect_header_stripping(self) -> None:
        bad_urls = [
            "https://opencode.ai:444/zen/go/v1/usage",
            "https://opencode.ai/zen/go/v1/usage?key=untrusted",
            "http://chatgpt.com/backend-api/wham/usage",
            "https://127.0.0.1/backend-api/wham/usage",
            "https://10.0.0.1/usage",
            "https://169.254.169.254/latest/meta-data",
            "https://[::1]/usage",
            "https://8.8.8.8/usage",
            "https://evil.example.com/usage",
            "https://chatgpt.com.evil.com/usage",
            "https://user:pass@chatgpt.com/usage",
            "file:///C:/Windows/win.ini",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(quota_pool.SSRFBlockedError):
                    quota_pool.validate_quota_url(url)
        self.assertEqual(
            quota_pool.validate_quota_url("https://opencode.ai/zen/go/v1/usage"),
            "https://opencode.ai/zen/go/v1/usage",
        )

        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("169.254.169.254", 443))]):
            with self.assertRaises(quota_pool.SSRFBlockedError):
                quota_pool._verify_dns_public("https://chatgpt.com/backend-api/wham/usage")

        addresses = [(2, 1, 6, "", ("8.8.8.8", 443))]
        tls = quota_pool._PinnedHTTPSHandler(addresses)
        request = urllib.request.Request("https://opencode.ai/zen/go/v1/usage")
        with patch.object(tls, "do_open") as opener, patch.object(quota_pool.socket, "socket") as transport:
            tls.https_open(request)
            connect = opener.call_args.args[0]
            conn = connect("opencode.ai", timeout=1)
            sock = conn._create_connection(("opencode.ai", 443), 1, None)
            self.assertEqual(conn.host, "opencode.ai")
            self.assertIs(sock, transport.return_value)
            sock.connect.assert_called_once_with(("8.8.8.8", 443))

        handler = quota_pool._SafeRedirectHandler()
        for target in (
            "https://evil.example/steal",
            "https://api.openai.com/cross-origin",
            "http://chatgpt.com/downgrade",
            "https://127.0.0.1/ssrf",
            "/same-origin",
        ):
            req = urllib.request.Request(
                "https://chatgpt.com/backend-api/wham/usage",
                headers={"Authorization": "Bearer secret-tok", "Cookie": "sid=secret-cookie",
                         "X-Dsh-Auth-Token": "other-secret"},
            )
            req.add_unredirected_header("Authorization", "Bearer secret-tok")
            with self.assertRaises(quota_pool.SSRFBlockedError):
                handler.redirect_request(req, None, 302, "Found", {}, target)
            self.assertNotIn("Authorization", req.headers)
            self.assertNotIn("Cookie", req.headers)
            self.assertNotIn("X-dsh-auth-token", req.headers)
            self.assertNotIn("Authorization", req.unredirected_hdrs)

    def test_fetcher_sets_default_user_agent_without_overriding_caller(self) -> None:
        with (patch.object(quota_pool, "_verify_dns_public", return_value=[]),
              patch.object(quota_pool.urllib.request, "build_opener") as build):
            opener = build.return_value
            opener.open.return_value.read.return_value = b"{}"
            opener.open.return_value.status = 200
            opener.open.return_value.headers = {}
            url = quota_pool._ENDPOINT_OPENCODE_GO_USAGE
            for headers, expected in (({}, "teamup/2.0"), ({"user-agent": "codex-cli"}, "codex-cli")):
                quota_pool._default_http_fetcher(url, headers=headers)
                request = opener.open.call_args.args[0]
                self.assertEqual(request.get_header("User-agent"), expected)
                self.assertEqual(sum(name.casefold() == "user-agent" for name in request.headers), 1)

    def test_fresh_cockpit_fallback_suppresses_only_missing_local_samples(self) -> None:
        for live_status, stale, show_note in (
            ("no_samples", False, False),
            ("no_samples", True, True),
            ("refresh_pending", False, True),
        ):
            with self.subTest(live_status=live_status, stale=stale):
                pools = {"local": {"ok": False, "status": live_status, "statusText": "local-status"}}
                history = {"known": {"ok": True, "stale": stale, "subPools": [{"pct": 51}]}}
                quota_pool._merge_cockpit_accounts(pools, history, {"id:1": "local"}, {"id:1": "known"}, "local")
                self.assertEqual(pools["local"]["subPools"], [{"pct": 51}])
                self.assertEqual("refreshStatusText" in pools["local"], show_note)
                self.assertEqual("refreshStatus" in pools["local"], show_note)

    def test_status_matrix_auth_rate_timeout_empty_and_ssrf(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cc_dir = Path(raw) / ".cc-switch"
            _seed_cc_switch_dir(cc_dir)

            def status_fetcher(mode: str):
                def _fn(url: str, *, method: str, headers: dict, body: bytes | None, timeout: float):
                    if mode == "401":
                        return 401, {}, b'{"error":"expired"}'
                    if mode == "429":
                        raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
                    if mode == "timeout":
                        raise TimeoutError("timed out")
                    if mode == "empty":
                        return 200, {}, b"{}"
                    if mode == "ssrf":
                        raise quota_pool.SSRFBlockedError("ssrf_blocked")
                    raise AssertionError(mode)
                return _fn

            expected = {
                "401": "refresh_pending",
                "429": "rate_limited",
                "timeout": "network_error",
                "empty": "no_samples",
                "ssrf": "ssrf_blocked",
            }
            for mode, exp_status in expected.items():
                with self.subTest(mode=mode):
                    res = quota_pool.read_quota_pools(
                        cc_dir, force_refresh=True, http_fetcher=status_fetcher(mode), now=200.0
                    )
                    cgpt = res["pools"][res["bindings"]["codex"]]
                    self.assertEqual(cgpt["status"], exp_status)
                    self.assertFalse(cgpt["ok"])

    def test_error_note_scrubs_accidental_secret_strings(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cc_dir = Path(raw) / ".cc-switch"
            secrets_used = _seed_cc_switch_dir(cc_dir)

            def leaky_fetcher(url: str, *, method: str, headers: dict, body: bytes | None, timeout: float):
                raise RuntimeError(f"boom Bearer {secrets_used['codex_refresh']} {secrets_used['opencode_key']}")

            res = quota_pool.read_quota_pools(cc_dir, force_refresh=True, http_fetcher=leaky_fetcher, now=300.0)
            _assert_no_secrets(self, res, list(secrets_used.values()))

    def test_ttl_cache_single_flight_and_stale_while_revalidate(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cc_dir = Path(raw) / ".cc-switch"
            _seed_cc_switch_dir(cc_dir)

            calls = 0
            calls_lock = threading.Lock()
            entered = threading.Event()
            release = threading.Event()

            def counting_fetcher(url: str, *, method: str, headers: dict, body: bytes | None, timeout: float):
                nonlocal calls
                if "chatgpt.com" in url:
                    with calls_lock:
                        calls += 1
                return 200, {}, json.dumps({
                    "rate_limit": {"secondary_window": {"used_percent": 25, "reset_after_seconds": 3600}}
                }).encode("utf-8")

            r1 = quota_pool.read_quota_pools(cc_dir, http_fetcher=counting_fetcher, now=100.0)
            self.assertFalse(r1["cache"]["hit"])
            self.assertEqual(calls, 1)

            r2 = quota_pool.read_quota_pools(cc_dir, http_fetcher=counting_fetcher, now=140.0)
            self.assertTrue(r2["cache"]["hit"])
            self.assertFalse(r2["cache"]["stale"])
            self.assertEqual(calls, 1)

            r3 = quota_pool.read_quota_pools(cc_dir, force_refresh=True, http_fetcher=counting_fetcher, now=145.0)
            self.assertFalse(r3["cache"]["hit"])
            self.assertEqual(calls, 2)

            # Stale-while-revalidate when leader is actively refreshing expired entry
            def blocking_fetcher(url: str, *, method: str, headers: dict, body: bytes | None, timeout: float):
                if "chatgpt.com" in url:
                    entered.set()
                    release.wait(timeout=2.0)
                return counting_fetcher(url, method=method, headers=headers, body=body, timeout=timeout)

            leader_out: list[dict] = []
            t_leader = threading.Thread(
                target=lambda: leader_out.append(
                    quota_pool.read_quota_pools(cc_dir, http_fetcher=blocking_fetcher, now=220.0)
                )
            )
            t_leader.start()
            self.assertTrue(entered.wait(timeout=2.0))
            stale_res = quota_pool.read_quota_pools(cc_dir, http_fetcher=blocking_fetcher, now=220.0)
            self.assertTrue(stale_res["cache"]["hit"])
            self.assertTrue(stale_res["cache"]["stale"])
            release.set()
            t_leader.join(timeout=2.0)
            self.assertEqual(len(leader_out), 1)
            self.assertEqual(calls, 3)

            # Cold-cache concurrent single-flight: 8 threads -> 1 upstream fetch for chatgpt.com
            quota_pool.clear_quota_pool_cache()
            calls = 0
            entered.clear()
            release.clear()
            barrier = threading.Barrier(8)
            results: list[dict] = []
            res_lock = threading.Lock()

            def slow_cold_fetcher(url: str, *, method: str, headers: dict, body: bytes | None, timeout: float):
                if "chatgpt.com" in url:
                    time.sleep(0.05)
                return counting_fetcher(url, method=method, headers=headers, body=body, timeout=timeout)

            def worker():
                barrier.wait(timeout=2.0)
                out = quota_pool.read_quota_pools(cc_dir, http_fetcher=slow_cold_fetcher, now=500.0)
                with res_lock:
                    results.append(out)

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            self.assertEqual(len(results), 8)
            self.assertEqual(calls, 1)

    def test_cockpit_sqlite_fallback_zcode_binding_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cc_dir = root / "cc-switch"
            _seed_cc_switch_dir(cc_dir)
            cockpit = root / "cockpit_tools"
            cockpit.mkdir()
            secret_email = "real.secret.user@example.com"

            # Seed Antigravity Cockpit SQLite
            with closing(sqlite3.connect(str(cockpit / "antigravity_accounts.sqlite"))) as conn:
                conn.execute(
                    "CREATE TABLE summaries (source INTEGER, position INTEGER, account_id TEXT, email TEXT, name TEXT, plan_type TEXT)"
                )
                conn.execute("INSERT INTO summaries VALUES (0, 0, 'agy_uid_1', ?, 'Owner', 'pro')", (secret_email,))
                conn.commit()
            with closing(sqlite3.connect(str(cockpit / "platform-quota-history-v1.sqlite"))) as conn:
                conn.execute(
                    "CREATE TABLE quota_observations (platform TEXT, account_id TEXT, account_created_at INTEGER, metric TEXT, label TEXT, observed_at INTEGER, remaining INTEGER, reset_at INTEGER)"
                )
                future_ms = int((time.time() + 7200) * 1000)
                conn.executemany(
                    "INSERT INTO quota_observations VALUES (?, ?, 1, ?, ?, ?, ?, ?)",
                    [
                        ("antigravity", "agy_uid_1", "gemini-5h", "Gemini 5h", 1000, 82, future_ms),
                        ("antigravity", "agy_uid_1", "gemini-weekly", "Gemini Weekly", 1000, 44, future_ms),
                        ("antigravity", "agy_uid_1", "3p-5h", "3P 5h", 1000, 95, future_ms),
                    ],
                )
                conn.commit()

            # Seed Codex Cockpit SQLite
            with closing(sqlite3.connect(str(cockpit / "codex_accounts.sqlite"))) as conn:
                conn.execute(
                    "CREATE TABLE summaries (source INTEGER, position INTEGER, account_id TEXT, email TEXT, name TEXT, plan_type TEXT)"
                )
                conn.execute("INSERT INTO summaries VALUES (0, 0, 'codex_uid_1', ?, NULL, 'prolite')", (secret_email,))
                conn.commit()
            with closing(sqlite3.connect(str(cockpit / "codex-quota-history-v1.sqlite"))) as conn:
                conn.execute(
                    "CREATE TABLE quota_samples (account_id TEXT, identity TEXT, minute INTEGER, observed_at INTEGER, short_remaining INTEGER, weekly_remaining INTEGER)"
                )
                conn.execute("INSERT INTO quota_samples VALUES ('codex_uid_1', 'id1', 10, 2000, 77, 33)")
                conn.execute("INSERT INTO quota_samples VALUES ('unrelated', 'id2', 10, 2000, 99, 99)")
                conn.commit()

            # Seed isolated zcode-profile pointing to OpenCode Go
            zprof = root / "zcode-profile"
            (zprof / ".zcode" / "v2").mkdir(parents=True)
            (zprof / ".zcode" / "v2" / "provider_config.json").write_text(json.dumps({
                "schemaVersion": 1,
                "config": {
                    "defaultModelSelection": {"providerId": "opencode-go-chat", "modelId": "glm-5.3-flash"},
                    "providerConfigRules": {"providerRules": [{
                        "providerId": "opencode-go-chat",
                        "enabled": True,
                        "config": {
                            "api": {"type": "anthropic-messages", "baseUrl": "https://opencode.ai/zen/go"},
                            "personalModelIds": ["glm-5.3-flash"],
                            "access": {"type": "api-key", "apiKey": "sk-fixture-unrelated-go-key"},
                        },
                    }]},
                },
            }), encoding="utf-8")
            (zprof / "host-credentials-status.json").write_text(json.dumps({
                "role": "zcode", "providerId": "opencode-go-chat", "modelId": "glm-5.3-flash",
                "baseUrl": "https://opencode.ai/zen/go", "configured": True, "verified": True,
            }), encoding="utf-8")

            zcode_probes = []

            def expired_http(url: str, *, method: str, headers: dict, body: bytes | None, timeout: float):
                if "opencode.ai" in url:
                    zcode_probes.append((url, method, headers.get("Authorization")))
                return 401, {}, b"{}"

            quota_pool.clear_quota_pool_cache()
            # Without cockpit_dir on a temp cc_dir, isolation must NOT read cockpit_dir or host ~/.cockpit_tools
            isolated = quota_pool.read_quota_pools(cc_dir, http_fetcher=expired_http, now=900.0)
            self.assertFalse(any(p.get("source") == "cockpit_tools_sqlite" for p in isolated["pools"].values()))

            snap = quota_pool.read_quota_pools(
                cc_dir, cockpit_dir=cockpit, zcode_profile_dir=zprof, http_fetcher=expired_http, force_refresh=True, now=901.0
            )
            serialized = json.dumps(snap, ensure_ascii=False)
            self.assertNotIn(secret_email, serialized)
            cached = [p for p in snap["pools"].values() if p["source"] == "cockpit_tools_sqlite"]
            self.assertEqual(len(cached), 3)
            self.assertTrue(all(p["stale"] for p in cached))
            self.assertIn([77.0, 33.0], [[s["pct"] for s in p["subPools"]] for p in cached])
            self.assertIn([82.0, 44.0, 95.0], [[s["pct"] for s in p["subPools"]] for p in cached])
            self.assertNotEqual(snap["pools"][snap["bindings"]["codex"]]["source"], "cockpit_tools_sqlite")
            self.assertNotIn("sk-fixture-unrelated-go-key", serialized)
            self.assertEqual(snap["bindings"].get("zcode"), "opencode-go-zcode")
            self.assertEqual(snap["pools"][snap["bindings"]["opencode"]]["status"], "unsupported")
            self.assertEqual(zcode_probes, [(quota_pool._ENDPOINT_OPENCODE_GO_USAGE, "GET", "Bearer sk-fixture-unrelated-go-key")])
            self.assertEqual(snap["pools"]["opencode-go-zcode"]["sharedByRoles"], ["zcode"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
