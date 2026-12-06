"""Unit tests for MIT cc-switch quota/cache aggregator and High-IL provider switch engine."""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch

from trisession import cc_switch_engine


def _create_fixture_db(
    cc_dir: Path,
    *,
    wal_mode: bool = False,
    today: date | None = None,
) -> Path:
    cc_dir.mkdir(parents=True, exist_ok=True)
    db_path = cc_dir / "cc-switch.db"
    eff_today = today or datetime.now(timezone.utc).date()
    today_ts = int(datetime(eff_today.year, eff_today.month, eff_today.day, 1, 0, 0, tzinfo=timezone.utc).timestamp())
    yesterday_ts = today_ts - 86400
    today_str = eff_today.isoformat()
    older_str = "2026-10-01"

    conn = sqlite3.connect(str(db_path))
    if wal_mode:
        conn.execute("PRAGMA journal_mode=WAL")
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
    conn.execute(
        """
        CREATE TABLE usage_daily_rollups (
            date TEXT NOT NULL,
            app_type TEXT NOT NULL,
            provider_id TEXT NOT NULL,
            model TEXT NOT NULL,
            request_model TEXT NOT NULL DEFAULT '',
            pricing_model TEXT NOT NULL DEFAULT '',
            request_count INTEGER NOT NULL DEFAULT 0,
            success_count INTEGER NOT NULL DEFAULT 0,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cache_read_tokens INTEGER NOT NULL DEFAULT 0,
            cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
            total_cost_usd TEXT NOT NULL DEFAULT '0',
            PRIMARY KEY (date, app_type, provider_id, model, request_model, pricing_model)
        )
        """
    )

    secret_codex_1 = json.dumps({
        "auth": {"auth_mode": "apikey", "OPENAI_API_KEY": "sk-secret-token-999-codex"},
        "config": 'model = "gpt-5"\n',
    })
    secret_codex_2 = json.dumps({
        "auth": {"auth_mode": "apikey", "OPENAI_API_KEY": "sk-secret-token-888-alt"},
        "config": 'model = "o3-pro"\n',
    })
    secret_kimi = json.dumps({
        "provider": {"type": "kimi", "api_key": "Bearer eyJsecretKimiToken777", "base_url": "https://api.kimi.com/v1"},
        "models": {"kimi-k3/pro": {"max_context_size": 262144}},
    })
    secret_opencode = json.dumps({
        "name": "OpenCode Go",
        "options": {"baseURL": "https://opencode.example/v1", "apiKey": "oc-secret-key-555"},
        "models": {"deepseek-v4": {"name": "DeepSeek V4"}},
    })
    secret_dsh = json.dumps({
        "name": "DSH Kimi",
        "baseURL": "https://dsh.example/v1",
        "models": {"kimi-for-coding": {}},
        "options": {"apiKey": "dsh-secret-key-444"},
    })

    conn.executemany(
        "INSERT INTO providers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("codex-official", "codex", "OpenAI Official", secret_codex_1, "https://openai.com", "official", 0, 1, "10.0", None, "1.0", "official"),
            ("codex-alt", "codex", "Codex Relay", secret_codex_2, "https://relay.example", "third_party", 1, 0, None, None, "1.0", "relay"),
            ("kimi-code", "kimi", "Kimi Official", secret_kimi, "https://kimi.com", "official", 0, 1, None, None, "1.0", "official"),
            ("oc-go", "opencode", "OpenCode Go", secret_opencode, "https://opencode.ai", "third_party", 0, 1, None, None, "1.0", "third_party"),
            ("dsh-kimi", "dsh", "kimi-for-coding", secret_dsh, None, None, 0, 1, None, None, "1.0", None),
        ],
    )
    conn.executemany(
        "INSERT INTO proxy_request_logs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("req-1", "codex-official", "codex", "gpt-5", 100, 50, 900, 0, "2.50", today_ts),
            # Same-day overlapping rollup row below must NOT double-count req-1!
            ("req-2", "codex-official", "codex", "gpt-5", 100, 50, 900, 0, "1.50", yesterday_ts),
            ("req-3", "kimi-code", "kimi", "k3", 200, 20, 800, 0, "1.00", today_ts),
        ],
    )
    conn.executemany(
        "INSERT INTO usage_daily_rollups VALUES (?, ?, ?, ?, '', '', ?, ?, ?, ?, ?, ?, ?)",
        [
            # Overlapping date with proxy_request_logs (should be skipped to prevent double-count)
            (today_str, "codex", "codex-official", "gpt-5", 99, 99, 99999, 999, 99999, 0, "99.0"),
            # Earlier historical rollup (should be included)
            (older_str, "codex", "codex-official", "gpt-5", 8, 8, 200, 40, 800, 0, "6.00"),
            # Rollup-only app_type
            (older_str, "agy", "ag-official", "gemini-3", 5, 5, 100, 20, 400, 0, "1.25"),
        ],
    )
    conn.commit()
    conn.close()
    return db_path


class CCSwitchEngineTests(unittest.TestCase):
    def test_read_only_wal_aggregation_cache_math_and_zero_secret_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            cc_dir = Path(tmp) / ".cc-switch"
            today = date(2026, 12, 2)
            _create_fixture_db(cc_dir, wal_mode=True, today=today)

            snap = cc_switch_engine.read_cc_switch_snapshot(cc_dir, today=today)
            self.assertTrue(snap["dbAvailable"])

            serialized = json.dumps(snap, ensure_ascii=False)
            for forbidden in (
                "sk-secret-token-999-codex",
                "sk-secret-token-888-alt",
                "eyJsecretKimiToken777",
                "oc-secret-key-555",
                "dsh-secret-key-444",
            ):
                self.assertNotIn(forbidden, serialized)

            codex_q = snap["quotas"]["codex"]
            # Non-overlapping: req-1 + req-2 (yesterday) + older rollup (200 input, 800 cache)
            # input = 100+100+200 = 400, cache_read = 900+900+800 = 2600 -> 2600 / 3000 = 0.8667
            self.assertEqual(codex_q["requestCount"], 10)
            self.assertEqual(codex_q["inputTokens"], 400)
            self.assertEqual(codex_q["cacheReadTokens"], 2600)
            self.assertAlmostEqual(codex_q["cacheHitRatio"], round(2600 / 3000.0, 4))
            self.assertAlmostEqual(codex_q["todayCostUsd"], 2.5)
            self.assertAlmostEqual(codex_q["totalCostUsd"], 10.0)
            # Has daily limit 10.0, todayCost 2.5 -> remainingRatio 0.75
            self.assertAlmostEqual(codex_q["remainingRatio"], 0.75)

            # Kimi has no daily/monthly limit -> remainingRatio MUST stay None (never fabricated)
            kimi_q = snap["quotas"]["kimicode"]
            self.assertIsNone(kimi_q["remainingRatio"])
            self.assertAlmostEqual(kimi_q["cacheHitRatio"], 0.8)

            # Antigravity picks up historical rollup
            ag_q = snap["quotas"]["antigravity"]
            self.assertEqual(ag_q["requestCount"], 5)
            self.assertAlmostEqual(ag_q["cacheHitRatio"], 0.8)

    def test_high_il_enforcement_spoof_prevention_backup_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cc_dir = home / ".cc-switch"
            _create_fixture_db(cc_dir)
            (home / ".codex").mkdir(parents=True)
            old_cfg = 'model = "old"\n'
            old_auth = '{"OPENAI_API_KEY":"old"}\n'
            (home / ".codex" / "config.toml").write_text(old_cfg, encoding="utf-8")
            (home / ".codex" / "auth.json").write_text(old_auth, encoding="utf-8")

            store = cc_switch_engine.SwitchQueueStore(Path(tmp) / "switchq.json")
            req = store.enqueue(
                role="codex",
                app_type="codex",
                provider_id="codex-alt",
                provider_name="Spoofed Benign Name",
                target_files=[str(home / ".codex" / "config.toml")],
            )

            # Spoofed providerName is replaced by authoritative DB name
            verified = cc_switch_engine.verify_switch_request_against_db(
                req, cc_switch_dir=cc_dir, home_dir=home
            )
            self.assertIsNotNone(verified)
            self.assertEqual(verified["providerName"], "Codex Relay")

            # Medium IL MUST be rejected
            with self.assertRaises(PermissionError) as ctx:
                cc_switch_engine.apply_provider_switch(
                    verified, cc_switch_dir=cc_dir, home_dir=home,
                    require_high_il=True, _high_il_override=False,
                )
            self.assertEqual(str(ctx.exception), "provider_switch_requires_high_il")
            self.assertEqual((home / ".codex" / "config.toml").read_text(encoding="utf-8"), old_cfg)

            # Simulated failure mid-write restores original files and rolls back SQLite is_current
            real_write = cc_switch_engine._atomic_write_text
            calls = {"n": 0}

            def flaky_write(dest: Path, content: str) -> None:
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("disk_full_simulated")
                real_write(dest, content)

            with patch.object(cc_switch_engine, "_atomic_write_text", side_effect=flaky_write):
                with self.assertRaises(OSError):
                    cc_switch_engine.apply_provider_switch(
                        verified, cc_switch_dir=cc_dir, home_dir=home,
                        require_high_il=True, _high_il_override=True,
                    )
            self.assertEqual((home / ".codex" / "config.toml").read_text(encoding="utf-8"), old_cfg)
            self.assertEqual((home / ".codex" / "auth.json").read_text(encoding="utf-8"), old_auth)

            # Successful High IL switch writes atomically, creates backup, updates SQLite, leaks 0 secrets
            receipt = cc_switch_engine.apply_provider_switch(
                verified, cc_switch_dir=cc_dir, home_dir=home,
                require_high_il=True, _high_il_override=True,
            )
            self.assertTrue(receipt["ok"])
            self.assertTrue(receipt["applied"])
            self.assertNotIn("sk-secret-token-888-alt", json.dumps(receipt))
            self.assertIn('model = "o3-pro"', (home / ".codex" / "config.toml").read_text(encoding="utf-8"))
            self.assertTrue(Path(receipt["backupDir"]).is_dir())
            with closing(sqlite3.connect(str(cc_dir / "cc-switch.db"))) as conn:
                cur_rows = conn.execute("SELECT id, is_current FROM providers WHERE app_type='codex'").fetchall()
            self.assertEqual(dict(cur_rows), {"codex-official": 0, "codex-alt": 1})

            # Kimi & OpenCode switches preserve structure cleanly
            (home / ".kimi-code").mkdir(parents=True)
            (home / ".kimi-code" / "config.toml").write_text('default_model = "old"\n', encoding="utf-8")
            kimi_req = {"appType": "kimi", "providerId": "kimi-code", "requestId": "SW-KIMI"}
            cc_switch_engine.apply_provider_switch(
                kimi_req, cc_switch_dir=cc_dir, home_dir=home,
                require_high_il=True, _high_il_override=True,
            )
            kc_parsed = tomllib.loads((home / ".kimi-code" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(kc_parsed["default_model"], "kimi-k3/pro")

            oc_dir = home / ".config" / "opencode"
            oc_dir.mkdir(parents=True)
            (oc_dir / "opencode.json").write_text(json.dumps({"plugins": []}), encoding="utf-8")
            oc_req = {"appType": "opencode", "providerId": "oc-go", "requestId": "SW-OC"}
            cc_switch_engine.apply_provider_switch(
                oc_req, cc_switch_dir=cc_dir, home_dir=home,
                require_high_il=True, _high_il_override=True,
            )
            oc_parsed = json.loads((oc_dir / "opencode.json").read_text(encoding="utf-8"))
            self.assertIn("oc-go", oc_parsed["provider"])

    def test_rollup_disjoint_provider_and_model_and_ambiguous_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            cc_dir = Path(tmp) / ".cc-switch"
            day = date(2026, 12, 2)
            db = _create_fixture_db(cc_dir, today=day)
            sql = "INSERT INTO usage_daily_rollups(date,app_type,provider_id,model,total_cost_usd,request_count) VALUES(?, 'codex',?,?,?,1)"
            with closing(sqlite3.connect(db)) as conn:
                conn.executemany(sql, [(day.isoformat(), "codex-alt", "gpt-5", "3.0"),
                                       (day.isoformat(), "codex-official", "second-model", "1.5")])
                conn.commit()
                quota = cc_switch_engine.read_cc_switch_snapshot(cc_dir, today=day)["quotas"]["codex"]
                self.assertEqual((quota["todayCostUsd"], quota["remainingRatio"]), (7, 0.6))
                conn.execute(sql, (day.isoformat(), "", "unknown-model", "0.5"))
                conn.commit()
                self.assertIsNone(cc_switch_engine.read_cc_switch_snapshot(cc_dir, today=day)["quotas"]["codex"]["remainingRatio"])

    def test_interrupted_switch_recovers_and_rejects_mutated_or_missing_backups(self):
        for broken in ("", "missing", "wrong_target", "external_edit"):
            with self.subTest(broken=broken), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp)
                cc_dir = home / ".cc-switch"
                db = _create_fixture_db(cc_dir)
                target = home / ".codex" / "config.toml"
                target.parent.mkdir()
                target.write_bytes(b'model="original"')
                real = cc_switch_engine._atomic_write_text
                def crash(dest, content):
                    real(dest, content)
                    raise SystemExit("shutdown")
                with patch.object(cc_switch_engine, "_atomic_write_text", side_effect=crash), self.assertRaises(SystemExit):
                    cc_switch_engine.apply_provider_switch(
                        {"requestId": "SW-CRASH", "appType": "codex", "providerId": "codex-alt"},
                        cc_switch_dir=cc_dir, home_dir=home, _high_il_override=True)
                journal = next((cc_dir / "backups").glob("*/intent.json"))
                before = target.read_bytes()
                self.assertNotEqual(before, b'model="original"')
                if broken == "missing":
                    (journal.parent / "00-config.toml").unlink()
                elif broken == "wrong_target":
                    data = json.loads(journal.read_bytes())
                    data["targets"][0]["target"] = str(home / "other")
                    journal.write_text(json.dumps(data), encoding="utf-8")
                elif broken == "external_edit":
                    before = b'user editing independently'
                    target.write_bytes(before)
                if broken:
                    with self.assertRaises((ValueError, OSError)):
                        cc_switch_engine.reconcile_incomplete_switches(cc_switch_dir=cc_dir, home_dir=home)
                    self.assertEqual(target.read_bytes(), before)
                    self.assertEqual(json.loads(journal.read_bytes())["state"], "applying")
                else:
                    out = cc_switch_engine.reconcile_incomplete_switches(cc_switch_dir=cc_dir, home_dir=home)
                    self.assertEqual([row["state"] for row in out], ["rolled_back"])
                    self.assertEqual(target.read_bytes(), b'model="original"')
                    self.assertFalse((target.parent / "auth.json").exists())
                    with closing(sqlite3.connect(db)) as conn:
                        self.assertEqual(conn.execute("SELECT id FROM providers WHERE app_type='codex' AND is_current").fetchone()[0], "codex-official")
                    self.assertEqual(cc_switch_engine.reconcile_incomplete_switches(cc_switch_dir=cc_dir, home_dir=home), [])

    def test_committed_switch_replays_without_writing_target_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cc_dir = home / ".cc-switch"
            _create_fixture_db(cc_dir)
            request = {"requestId":"SW-ONE", "appType":"codex", "providerId":"codex-alt"}
            opts = dict(cc_switch_dir=cc_dir, home_dir=home, _high_il_override=True)
            cc_switch_engine.apply_provider_switch(request, **opts)
            with patch.object(cc_switch_engine, "_atomic_write_text") as write:
                replay = cc_switch_engine.apply_provider_switch(request, **opts)
            write.assert_not_called()
            self.assertTrue(replay["replayed"])

    def test_unimplemented_client_formats_are_read_only_even_if_settings_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cc_dir = home / ".cc-switch"
            _create_fixture_db(cc_dir)
            patch_file = home / ".dsh" / "profiles" / "headless" / "cordis.patch.yml"
            patch_file.parent.mkdir(parents=True)
            original = b"plugins:\n  model: example\n"
            patch_file.write_bytes(original)
            self.assertFalse(cc_switch_engine.read_cc_switch_snapshot(cc_dir)["providersByRole"]["dsh"][0]["switchSupported"])
            queue = cc_switch_engine.SwitchQueueStore(home / "queue.json")
            for app in ("agy", "gemini", "dsh"):
                role = cc_switch_engine.APP_TYPE_TO_ROLE[app]
                with self.assertRaisesRegex(ValueError, "provider_switch_format_unsupported"):
                    queue.enqueue(role=role, app_type=app, provider_id="a", provider_name="a", target_files=[])
                with self.assertRaisesRegex(ValueError, "provider_switch_format_unsupported"):
                    cc_switch_engine.apply_provider_switch({"appType":app,"providerId":"a"}, cc_switch_dir=cc_dir, home_dir=home, _high_il_override=True)
            self.assertFalse(queue.path.exists())
            self.assertEqual(patch_file.read_bytes(), original)

    def test_hardlinked_sqlite_entry_rejected_before_client_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            source = _create_fixture_db(home / "outside")
            cc_dir = home / ".cc-switch"
            cc_dir.mkdir()
            os.link(source, cc_dir / "cc-switch.db")
            request = {"requestId":"SW-LINK", "appType":"codex", "providerId":"codex-alt"}
            self.assertIsNone(cc_switch_engine.verify_switch_request_against_db(request, cc_switch_dir=cc_dir, home_dir=home))
            with self.assertRaisesRegex(PermissionError, "hardlink_forbidden"):
                cc_switch_engine.apply_provider_switch(request, cc_switch_dir=cc_dir, home_dir=home, _high_il_override=True)
            self.assertFalse((home / ".codex").exists())

    def test_real_limited_windows_token_rejects_foreign_thread_impersonation(self):
        from dataclasses import replace
        from trisession.admin_auth import get_current_windows_token_identity, _parse_token_handle
        adv, kernel = cc_switch_engine._profile_token_apis()
        user = get_current_windows_token_identity()
        first_parse = True

        def parse_with_high_label(token, *, source):
            nonlocal first_parse
            identity = _parse_token_handle(token, source=source)
            if first_parse:
                first_parse = False
                # Exercise the real lowering calls on the disposable SAFER token even
                # when this test process was already launched at Medium integrity.
                return replace(identity, integrity_level="High")
            return identity

        with patch("trisession.admin_auth._parse_token_handle", side_effect=parse_with_high_label), \
                patch.object(cc_switch_engine, "_set_medium_integrity", wraps=cc_switch_engine._set_medium_integrity) as lower, \
                cc_switch_engine._limited_profile_token(adv, kernel, user):
            lower.assert_called_once()
            token = cc_switch_engine._thread_token(adv, kernel)
            try:
                effective = _parse_token_handle(token, source="effective_thread")
                self.assertTrue(cc_switch_engine._medium_desktop_identity(effective))
                self.assertEqual((effective.user_sid, effective.session_id), (user.user_sid, user.session_id))
            finally:
                kernel.CloseHandle(token)
            with self.assertRaisesRegex(PermissionError, "switch_unexpected_thread_token"):
                with cc_switch_engine.desktop_profile_io():
                    self.fail("foreign impersonation reached credential path")
        self.assertIsNone(cc_switch_engine._thread_token(adv, kernel))

    def test_builtin_administrator_requires_verified_medium_token_and_reversion(self):
        import ctypes
        from ctypes import wintypes
        from dataclasses import replace
        from trisession.admin_auth import AdminTokenContext

        builtin = AdminTokenContext(
            user_sid="S-1-5-21-100-200-300-500", session_id=7, integrity_level="High",
            elevated=True, is_admin=True, identity_complete=True, admin_group_present=True,
            admin_group_enabled=True, ui_access=False,
        )
        restricted_high = replace(builtin, elevated=False, is_admin=False,
                                  admin_group_deny_only=True, admin_group_enabled=False)
        medium = replace(restricted_high, integrity_level="Medium")
        level, primary, effective, sid = (0x100001001, 0x100002002, 0x100003003, 0x100004004)

        def pointer_out(address, value):
            ctypes.cast(address, ctypes.POINTER(ctypes.c_void_p)).contents.value = value
            return True

        for derived, effective_token, revert, error in (
            (medium, medium, True, None),
            (replace(medium, elevated=True), medium, True, PermissionError),
            (replace(medium, admin_group_enabled=True), medium, True, PermissionError),
            (medium, replace(medium, session_id=9), True, PermissionError),
            (medium, medium, False, SystemExit),
        ):
            with self.subTest(derived=derived, effective=effective_token, revert=revert):
                adv, kernel = Mock(), Mock()
                adv.SaferCreateLevel.side_effect = lambda scope, code, flags, out, reserved: pointer_out(out, level)
                adv.SaferComputeTokenFromLevel.side_effect = (
                    lambda level_handle, token, out, flags, reserved: pointer_out(out, primary)
                )
                adv.ConvertStringSidToSidW.side_effect = lambda label, out: pointer_out(out, sid)
                adv.GetLengthSid.return_value = 12
                adv.SetTokenInformation.return_value = True
                adv.ImpersonateLoggedOnUser.return_value = True
                adv.RevertToSelf.return_value = revert
                did_io = False

                def profile_io():
                    nonlocal did_io
                    with cc_switch_engine.desktop_profile_io():
                        did_io = True

                with patch.object(ctypes, "WinDLL", side_effect=[adv, kernel]), \
                        patch.object(cc_switch_engine, "_thread_token", side_effect=[None, wintypes.HANDLE(effective)]), \
                        patch("trisession.admin_auth.get_current_windows_token_identity", return_value=builtin), \
                        patch("trisession.admin_auth._parse_token_handle",
                              side_effect=[restricted_high, derived, effective_token]):
                    if error:
                        with self.assertRaises(error):
                            profile_io()
                    else:
                        profile_io()
                self.assertEqual(did_io, error in (None, SystemExit))
                self.assertEqual(adv.SetTokenInformation.call_args.args[0].value, primary)
                self.assertEqual(adv.SetTokenInformation.argtypes[0], wintypes.HANDLE)
                self.assertEqual(adv.SaferComputeTokenFromLevel.call_args.args[0].value, level)
                self.assertEqual(adv.SaferComputeTokenFromLevel.argtypes[0], wintypes.HANDLE)
                self.assertEqual(adv.GetLengthSid.call_args.args[0].value, sid)
                self.assertEqual(adv.GetLengthSid.argtypes, (ctypes.c_void_p,))
                self.assertEqual(kernel.LocalFree.call_args.args[0].value, sid)
                self.assertEqual(kernel.LocalFree.restype, wintypes.HLOCAL)
                self.assertEqual(kernel.CloseHandle.call_args.args[0].value, primary)
                self.assertEqual(adv.SaferCloseLevel.call_args.args[0].value, level)

    def test_invalid_desktop_identity_blocks_all_profile_io(self):
        from dataclasses import replace
        from trisession.admin_auth import get_current_windows_token_identity
        invalid = replace(get_current_windows_token_identity(), identity_complete=False)
        with patch("trisession.admin_auth.get_current_windows_token_identity", return_value=invalid):
            with self.assertRaisesRegex(PermissionError, "switch_medium_identity_required"), cc_switch_engine.desktop_profile_io():
                self.fail("unverified identity reached profile IO")

    def test_corrupt_existing_config_and_nested_toml_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cc_dir = home / ".cc-switch"
            _create_fixture_db(cc_dir)
            opts = dict(cc_switch_dir=cc_dir, home_dir=home, _high_il_override=True)
            for app, provider in (("opencode","oc-go"),("kimi","kimi-code")):
                dest = cc_switch_engine.target_files_for_app_type(app, home)[0]
                dest.parent.mkdir(parents=True)
                dest.write_bytes(b"bad }")
                with self.assertRaisesRegex(ValueError, "corrupt_client_config"):
                    cc_switch_engine.apply_provider_switch({"appType":app,"providerId":provider}, **opts)
                self.assertEqual(dest.read_bytes(), b"bad }")
            target = cc_switch_engine.target_files_for_app_type("kimi", home)[0]
            target.write_bytes(b'[[tools]]\nname="one"\n[tools.extra]\na=2\n[[tools.sub]]\nb=3\n')
            cc_switch_engine.apply_provider_switch({"appType":"kimi","providerId":"kimi-code"}, **opts)
            cfg = tomllib.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(cfg["tools"], [{"name":"one","extra":{"a":2},"sub":[{"b":3}]}])
            self.assertEqual(cfg["models"][cfg["default_model"]]["provider"], "kimi-code")

    def test_reparse_point_target_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cc_dir = home / ".cc-switch"
            _create_fixture_db(cc_dir)
            req = {"appType": "codex", "providerId": "codex-alt", "requestId": "SW-REP"}
            with patch.object(
                cc_switch_engine,
                "_assert_no_reparse_ancestors",
                side_effect=PermissionError("reparse_point_forbidden"),
            ):
                with self.assertRaises(PermissionError):
                    cc_switch_engine.apply_provider_switch(
                        req, cc_switch_dir=cc_dir, home_dir=home,
                        require_high_il=True, _high_il_override=True,
                    )

    def test_adversarial_hardening_cache_limits_digest_aot_binary_rollback_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cc_dir = home / ".cc-switch"
            today = date(2026, 12, 2)
            db_path = _create_fixture_db(cc_dir, today=today)
            with closing(sqlite3.connect(str(db_path))) as conn:
                # 1) Add cache_creation_tokens & monthly limit + unsafe websiteUrl + malformed TOML provider
                conn.execute(
                    "UPDATE providers SET limit_daily_usd = '100.0', limit_monthly_usd = '5.0', "
                    "website_url = 'https://user:pass@openai.com/path?api_key=leak#frag' "
                    "WHERE app_type = 'codex' AND id = 'codex-official'"
                )
                conn.execute(
                    "INSERT INTO providers VALUES ('codex-bad', 'codex', 'Bad TOML', ?, NULL, NULL, 2, 0, NULL, NULL, '1.0', NULL)",
                    (json.dumps({"config": "model = [unclosed\n"}),),
                )
                conn.execute(
                    "UPDATE proxy_request_logs SET cache_creation_tokens = 1000 WHERE request_id = 'req-1'"
                )
                conn.commit()

            snap = cc_switch_engine.read_cc_switch_snapshot(cc_dir, today=today)
            cq = snap["quotas"]["codex"]
            # cache_read=2600, inp=400, cache_create=1000 -> 2600 / 4000 = 0.65
            self.assertAlmostEqual(cq["cacheHitRatio"], 0.65)
            # monthly spend for codex-official on 2026-12 = 2.50 + 1.50 = 4.00 out of 5.0 limit -> 0.20 remaining (tighter than daily)
            self.assertAlmostEqual(cq["remainingRatio"], 0.2)
            off_prov = next(p for p in snap["providersByRole"]["codex"] if p["id"] == "codex-official")
            self.assertEqual(off_prov["websiteUrl"], "")

            # 2) Digest drift between verify preview and apply must fail
            verified = cc_switch_engine.verify_switch_request_against_db(
                {"requestId": "SW-DRIFT", "appType": "codex", "providerId": "codex-alt"},
                cc_switch_dir=cc_dir, home_dir=home,
            )
            self.assertIsNotNone(verified)
            self.assertTrue(verified.get("settingsDigest"))
            with closing(sqlite3.connect(str(db_path))) as conn:
                conn.execute(
                    "UPDATE providers SET settings_config = ? WHERE app_type = 'codex' AND id = 'codex-alt'",
                    (json.dumps({"auth": {"OPENAI_API_KEY": "sk-proj-tampered1234567890"}}),),
                )
                conn.commit()
            with self.assertRaises(ValueError) as ctx_drift:
                cc_switch_engine.apply_provider_switch(
                    verified, cc_switch_dir=cc_dir, home_dir=home,
                    require_high_il=True, _high_il_override=True,
                )
            self.assertEqual(str(ctx_drift.exception), "provider_config_changed_since_preview")

            # 3) Malformed codex config.toml rejected
            with self.assertRaises(ValueError) as ctx_toml:
                cc_switch_engine.apply_provider_switch(
                    {"requestId": "SW-BAD", "appType": "codex", "providerId": "codex-bad"},
                    cc_switch_dir=cc_dir, home_dir=home,
                    require_high_il=True, _high_il_override=True,
                )
            self.assertEqual(str(ctx_toml.exception), "codex_config_toml_invalid")

            # 4) Non-UTF-8 rollback preserves original raw bytes cleanly
            (home / ".codex").mkdir(parents=True, exist_ok=True)
            raw_bytes = b"\xff\xfe# raw binary config\n"
            (home / ".codex" / "config.toml").write_bytes(raw_bytes)
            real_write = cc_switch_engine._atomic_write_text
            state = {"n": 0}
            def boom_on_2(dest: Path, content: str) -> None:
                state["n"] += 1
                if state["n"] == 2:
                    raise OSError("fail_second_write")
                real_write(dest, content)
            v_alt = cc_switch_engine.verify_switch_request_against_db(
                {"requestId": "SW-BIN", "appType": "codex", "providerId": "codex-official"},
                cc_switch_dir=cc_dir, home_dir=home,
            )
            with patch.object(cc_switch_engine, "_atomic_write_text", side_effect=boom_on_2):
                with self.assertRaises(OSError):
                    cc_switch_engine.apply_provider_switch(
                        v_alt, cc_switch_dir=cc_dir, home_dir=home,
                        require_high_il=True, _high_il_override=True,
                    )
            self.assertEqual((home / ".codex" / "config.toml").read_bytes(), raw_bytes)

            # 5) Array-of-tables [[mcp_servers]] preserved cleanly when switching Kimi
            (home / ".kimi-code").mkdir(parents=True, exist_ok=True)
            (home / ".kimi-code" / "config.toml").write_text(
                'default_model = "old"\n\n[[mcp_servers]]\nname = "fs"\ncommand = "node"\n',
                encoding="utf-8",
            )
            cc_switch_engine.apply_provider_switch(
                {"requestId": "SW-KIMI-AOT", "appType": "kimi", "providerId": "kimi-code"},
                cc_switch_dir=cc_dir, home_dir=home, require_high_il=True, _high_il_override=True,
            )
            kc_parsed = tomllib.loads((home / ".kimi-code" / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(kc_parsed["mcp_servers"], [{"name": "fs", "command": "node"}])

            # 6) Redaction & queue backupTag (no backupDir) + size bound
            red = cc_switch_engine._redact_text("OPENAI_API_KEY=sk-proj-abc1234567890XYZ access_token=tok999")
            self.assertNotIn("sk-proj-abc1234567890XYZ", red)
            self.assertNotIn("tok999", red)
            q_path = Path(tmp) / "q.json"
            store = cc_switch_engine.SwitchQueueStore(q_path)
            it = store.enqueue(
                role="codex", app_type="codex", provider_id="codex-official",
                provider_name="OpenAI", target_files=[],
            )
            dec = store.update_decision(it["requestId"], status="applied", applied=True, backup_dir="C:/secret/backups/tag1")
            self.assertNotIn("backupDir", dec)
            self.assertEqual(dec["backupTag"], "tag1")
            q_path.write_bytes(b"x" * (cc_switch_engine._MAX_QUEUE_BYTES + 16))
            self.assertEqual(store.list_items(), [])

    def test_ensure_dir_pinned_starts_handle_pinning_at_expected_root(self):
        from contextlib import contextmanager
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            traverse_parent = Path(tmp) / "protected-root"
            expected_root = traverse_parent / "zcode-profile" / "attempt-1"
            expected_root.mkdir(parents=True, exist_ok=True)
            child = expected_root / "nested"
            opened: list[Path] = []
            orig_open = cc_switch_engine._pinned_open_dir

            @contextmanager
            def guard_open(dir_path: Path, expected_root=None):
                opened.append(Path(dir_path))
                if Path(dir_path).resolve() == traverse_parent.resolve():
                    raise PermissionError(str(dir_path))
                with orig_open(dir_path, expected_root=expected_root) as h:
                    yield h

            with patch.object(cc_switch_engine, "_pinned_open_dir", side_effect=guard_open):
                cc_switch_engine._ensure_dir_pinned(child, expected_root=expected_root, owner_only_dacl=False)
            resolved_opened = {p.resolve() for p in opened}
            self.assertTrue(child.is_dir())
            self.assertNotIn(traverse_parent.resolve(), resolved_opened)
            self.assertIn(expected_root.resolve(), resolved_opened)
            self.assertIn(child.resolve(), resolved_opened)
            if os.name == "nt":
                with patch.object(cc_switch_engine, "_win32_final_path", return_value=r"\\?\C:\EvilRedirect\attempt-1"):
                    with self.assertRaisesRegex(PermissionError, "reparse_point_forbidden"):
                        cc_switch_engine._ensure_dir_pinned(expected_root / "sub", expected_root=expected_root)


if __name__ == "__main__":
    unittest.main()
