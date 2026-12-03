"""Murphy's Law unit tests for decoupled Role -> Binding -> QuotaPool reader."""
from __future__ import annotations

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

    (cc_dir / "agy_accounts.json").write_text(json.dumps({
        "version": 1,
        "accounts": {
            "agy-1": {
                "sub": "1001",
                "email": "gkumar@gmail.com",
                "requires_reauth": False,
                "credential": {"token": secrets_used["agy_tok_1"], "id_token_email": "gkumar@gmail.com"},
            },
            "agy-2": {
                "sub": "1002",
                "email": "anh@gmail.com",
                "requires_reauth": False,
                "credential": {"token": secrets_used["agy_tok_2"], "id_token_email": "anh@gmail.com"},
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
    def setUp(self) -> None:
        quota_pool.clear_quota_pool_cache()

    def tearDown(self) -> None:
        quota_pool.clear_quota_pool_cache()

    def test_decoupled_pools_all_accounts_and_readonly_files(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cc_dir = Path(raw) / ".cc-switch"
            secrets_used = _seed_cc_switch_dir(cc_dir, with_malicious_script=True)
            before_bytes = {p.name: p.read_bytes() for p in cc_dir.iterdir() if p.is_file()}

            def fake_fetcher(url: str, *, method: str, headers: dict, body: bytes | None, timeout: float):
                self.assertLessEqual(timeout, 5.0)
                if "chatgpt.com" in url:
                    self.assertEqual(headers.get("Authorization"), f"Bearer {secrets_used['codex_access']}")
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
                if "cloudcode-pa.googleapis.com" in url:
                    is_first = secrets_used["agy_tok_1"] in headers.get("Authorization", "")
                    gem_frac = 0.63 if is_first else 0.56
                    return 200, {}, json.dumps({
                        "models": {
                            "gemini-2.5-pro": {"quotaInfo": {"remainingFraction": gem_frac, "resetTime": "2099-01-01T00:00:00Z"}},
                            "claude-4-sonnet": {"quotaInfo": {"remainingFraction": 1.0, "resetTime": "2099-01-01T00:00:00Z"}},
                        }
                    }).encode("utf-8")
                if "opencode.ai" in url:
                    self.fail("A model credential must not be used for a balance query")
                raise AssertionError(f"unexpected url: {url}")

            with (
                patch("subprocess.run", side_effect=AssertionError("subprocess forbidden")),
                patch("subprocess.Popen", side_effect=AssertionError("Popen forbidden")),
                patch("os.system", side_effect=AssertionError("os.system forbidden")),
            ):
                res = quota_pool.read_quota_pools(cc_dir, http_fetcher=fake_fetcher, now=100.0)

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
            "https://opencode.ai/zen/go/v1/usage",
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

        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("169.254.169.254", 443))]):
            with self.assertRaises(quota_pool.SSRFBlockedError):
                quota_pool._verify_dns_public("https://chatgpt.com/backend-api/wham/usage")

        handler = quota_pool._SafeRedirectHandler()
        for target in (
            "https://evil.example/steal",
            "https://api.openai.com/cross-origin",
            "http://chatgpt.com/downgrade",
            "https://127.0.0.1/ssrf",
        ):
            req = urllib.request.Request(
                "https://chatgpt.com/backend-api/wham/usage",
                headers={"Authorization": "Bearer secret-tok", "Cookie": "sid=secret-cookie"},
            )
            req.add_unredirected_header("Authorization", "Bearer secret-tok")
            with self.assertRaises(quota_pool.SSRFBlockedError):
                handler.redirect_request(req, None, 302, "Found", {}, target)
            self.assertNotIn("Authorization", req.headers)
            self.assertNotIn("Cookie", req.headers)
            self.assertNotIn("Authorization", req.unredirected_hdrs)

        same_origin_req = urllib.request.Request(
            "https://chatgpt.com/a",
            headers={"Authorization": "Bearer ok-tok"},
        )
        redirected = handler.redirect_request(same_origin_req, None, 302, "Found", {}, "/b")
        self.assertIsNotNone(redirected)
        self.assertEqual(redirected.full_url, "https://chatgpt.com/b")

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
                "401": "auth_expired",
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

            def expired_http(url: str, *, method: str, headers: dict, body: bytes | None, timeout: float):
                if "opencode.ai" in url:
                    self.fail("Quota polling must not send Z-Code or CC-Switch keys to OpenCode Go")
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
            self.assertEqual(snap["pools"]["opencode-go-shared"]["status"], "unsupported")
            self.assertEqual(snap["pools"]["opencode-go-zcode"]["sharedByRoles"], ["zcode"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
