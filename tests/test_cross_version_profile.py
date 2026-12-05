import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from trisession import cc_switch_engine, project_store, user_profile, zcode_profile_upgrade
from trisession.core import digest


class CrossVersionProfileTests(unittest.TestCase):
    def setUp(self):
        parent = os.environ.get("LOCALAPPDATA") if os.name == "nt" else None
        temp = self.enterContext(tempfile.TemporaryDirectory(prefix="teamup-v221-profile-", dir=parent))
        self.root = Path(temp)
        if os.name == "nt":
            prefs = self.enterContext(tempfile.TemporaryDirectory(prefix="teamup-v221-prefs-",
                                                                 dir=os.environ["LOCALAPPDATA"]))
            cc_switch_engine._set_owner_only_dacl(Path(prefs), is_dir=True)
        else:
            prefs = temp
        self.settings = Path(prefs) / "prefs/user-profile.json"

    def open_db(self, name, *, old_model_schema=False):
        db = self.enterContext(closing(sqlite3.connect(self.root / name)))
        project_store.ensure_schema(db)
        db.execute("CREATE TABLE workbench_role_models(role TEXT PRIMARY KEY, model_id TEXT NOT NULL, "
                   + ("" if old_model_schema else "effort TEXT, ") + "updated_at INTEGER NOT NULL)")
        db.execute("CREATE TABLE workbench_host_modes(role TEXT PRIMARY KEY, mode TEXT NOT NULL)")
        db.commit()
        return db

    @unittest.skipUnless(os.name == "nt", "requires NTFS ACLs")
    def test_first_migration_keeps_project_id_and_persists_explicit_resets(self):
        legacy = self.open_db("DEP-SIX-PROD-aa000001.sqlite3", old_model_schema=True)
        legacy.execute("INSERT INTO workbench_role_models VALUES ('codex','gpt-6.2-sol',1)")
        legacy.execute("INSERT INTO workbench_host_modes VALUES ('dsh','desktop')")
        project_store.create_project(legacy, "Fixture", r"D:\fixture", project_id="proj-frozen", repo_branch="main")
        legacy.execute("UPDATE projects SET archived=1 WHERE project_id='proj-frozen'")
        legacy.commit()
        new_path = self.root / "DEP-SIX-PROD-aa000002.sqlite3"
        db = self.open_db(new_path.name)
        user_profile.seed(db, new_path, self.settings)
        self.assertEqual(project_store.get_project(db, "proj-frozen")["archived"], True)
        self.assertEqual(db.execute("SELECT model_id,effort FROM workbench_role_models").fetchall(),
                         [("gpt-6.2-sol", None)])
        self.assertEqual(user_profile.read(self.settings)["hostModes"], {"dsh": "desktop"})
        db.execute("DELETE FROM workbench_role_models")
        db.commit()
        user_profile.synchronize(db, self.settings)
        user_profile.seed(db, new_path, self.settings)
        self.assertEqual(user_profile.read(self.settings)["roleModels"], {})
        last_path = self.root / "DEP-SIX-PROD-aa000003.sqlite3"
        last = self.open_db(last_path.name)
        user_profile.seed(last, last_path, self.settings)
        self.assertIsNotNone(project_store.get_project(last, "proj-frozen"))
        self.assertEqual(last.execute("SELECT * FROM workbench_role_models").fetchall(), [])

    @unittest.skipUnless(os.name == "nt", "requires NTFS ACLs")
    def test_insecure_legacy_source_cannot_poison_future_preferences(self):
        path = self.root / "DEP-SIX-PROD-bb000002.sqlite3"
        db = self.open_db(path.name)
        with patch.object(user_profile, "_legacy_path_protected", return_value=False):
            self.assertEqual(user_profile.seed(db, path, self.settings), "legacy_untrusted")
        self.assertFalse(self.settings.exists())
        self.assertIsNone(db.execute("SELECT value FROM workbench_meta WHERE key='profile_seeded'").fetchone())
        project_store.create_project(db, "New", r"D:\fixture", project_id="proj-new")
        user_profile.synchronize(db, self.settings)
        self.assertEqual(user_profile.read(self.settings)["projects"][0]["projectId"], "proj-new")

    @unittest.skipUnless(os.name == "nt", "requires NTFS ACLs")
    def test_legacy_cli_preview_pin_and_apply_are_isolated(self):
        from test_workbench_p2_api import WorkbenchP2ApiTests

        legacy = self.open_db("DEP-SIX-PROD-bb000001.sqlite3")
        legacy.execute("INSERT INTO workbench_role_models VALUES ('antigravity','claude-sonnet-5-5-high','high',1)")
        legacy.execute("INSERT INTO workbench_host_modes VALUES ('dsh','desktop')")
        project_store.create_project(legacy, "legacy", r"D:\fixture", project_id="proj-legacy")
        legacy.commit()
        source = self.root / "DEP-SIX-PROD-bb000001.sqlite3"
        legacy.close()
        auto_source = self.root / "legacy-auto"
        auto_source.mkdir()
        fixture = WorkbenchP2ApiTests()
        self.addCleanup(fixture.doCleanups)
        token = "b" * 64
        server, origin, _, database = fixture._start_server(
            cli_token=token, user_profile_path=self.settings, legacy_workbench_root=auto_source,
        )
        headers = {"X-TeamUp-CLI-Token": token, "Content-Type": "application/json"}

        def post(payload, **extra):
            status, body, _ = fixture._req(server.server_port, "POST", "/api/cli/profile/import-legacy",
                                           body=payload, headers={**headers, **extra})
            return status, json.loads(body)

        self.assertEqual(post({"source": str(source)}, Origin=origin)[0], 403)
        with closing(sqlite3.connect(source)) as source_conn, \
                closing(sqlite3.connect(auto_source / source.name)) as default_conn:
            source_conn.backup(default_conn)
        default_status, default_preview = post({})
        self.assertEqual(default_status, 200, default_preview)
        self.assertFalse(default_preview["applied"])
        rejected_status, rejected = post({"source": "", "confirmation": default_preview["sha256"]})
        self.assertEqual((rejected_status, rejected["code"]), (409, "bad_profile_import"))
        status, preview = post({"source": str(source)})
        self.assertEqual(status, 200, preview)
        self.assertFalse(preview["applied"])
        self.assertEqual(preview["projects"][0]["projectId"], "proj-legacy")
        self.assertEqual(preview["roleModels"]["antigravity"]["effort"], "high")
        with closing(sqlite3.connect(database)) as conn:
            self.assertIsNone(project_store.get_project(conn, "proj-legacy"))
        with closing(sqlite3.connect(source)) as source_conn:
            source_conn.execute("UPDATE workbench_host_modes SET mode='cli'")
            source_conn.commit()
        self.assertEqual(post({"source": str(source), "confirmation": preview["sha256"]})[0], 409)
        self.assertEqual(post({"source": str(source), "confirmation": "\u2603"})[0], 409)
        _, changed = post({"source": str(source)})
        status, result = post({"source": str(source), "confirmation": changed["sha256"]})
        self.assertEqual(status, 200, result)
        self.assertTrue(result["applied"])
        with closing(sqlite3.connect(database)) as conn:
            self.assertEqual(project_store.get_project(conn, "proj-legacy")["name"], "legacy")
        self.assertEqual(user_profile.read(self.settings)["hostModes"]["dsh"], "cli")

    def test_invalid_profile_does_not_seed_or_overwrite(self):
        path = self.root / "DEP-SIX-PROD-bb000000.sqlite3"
        db = self.open_db(path.name)
        with patch.object(user_profile, "read", side_effect=PermissionError), patch.object(user_profile, "_write") as write:
            with self.assertRaises(PermissionError):
                user_profile.seed(db, path, self.settings)
            write.assert_not_called()
        self.assertIsNone(db.execute("SELECT value FROM workbench_meta WHERE key='profile_seeded'").fetchone())

    def source(self, tag, *, sid="S-1-5-21-1-2-3-500", match_digest=True):
        root = self.root / ("TeamUpR9SixProd-" + tag + "-retired")
        (root / "public").mkdir(parents=True)
        (root / "public/headless-runner.json").write_text(json.dumps({"desktopSid": sid}), encoding="utf-8")
        profile = root / "zcode-profile"
        config = profile / ".zcode/v2/provider_config.json"
        config.parent.mkdir(parents=True)
        url = "https://example.invalid/v1"
        body = {"config": {"defaultModelSelection": {"providerId": "fixture", "modelId": "model"},
                           "providerConfigRules": {"providerRules": [{"providerId": "fixture", "config": {
                               "api": {"baseUrl": url}, "personalModelIds": ["model"],
                               "access": {"apiKey": "SYNTHETIC-FIXTURE-KEY"},
                           }}]}}}
        config.write_text(json.dumps(body), encoding="utf-8")
        state = profile / "host-credentials-status.json"
        state.write_text(json.dumps({"schema": "teamup.host_credential_status.v1", "role": "zcode",
                                     "configured": True, "verified": True, "providerId": "fixture",
                                     "modelId": "model", "baseUrl": url,
                                     "profileDigest": digest(body) if match_digest else "bad"}), encoding="utf-8")
        return config, state

    @unittest.skipUnless(os.name == "nt", "requires real Windows NTFS ACLs")
    def test_inherited_zcode_private_acl_allows_desktop_credential_replacement(self):
        from scripts.host_credential_dialog import _apply_private_user_acl
        from trisession import cli_session, worktree_acl

        target = self.settings.parent.parent / "zcode-profile"
        target.mkdir()
        # This fixture owns the destination with the Medium IL SID; production verifies the BA owner before inheritance.
        with patch.object(zcode_profile_upgrade, "verify_protected_path", return_value=True), \
                patch.object(zcode_profile_upgrade, "newest_verified_pair", return_value=(b"{}", b"{}")), \
                patch.object(zcode_profile_upgrade, "_owner_is_system_or_admin", return_value=True):
            self.assertTrue(zcode_profile_upgrade.inherit(self.root, target.parent, cli_session.paths._current_user_sid()))
        script_path = Path(__file__).resolve().parents[1] / "scripts/Start-SixHostSharedPilot.ps1"
        power_shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        code = """
$ErrorActionPreference='Stop'
$env:PSModulePath=Join-Path $PSHOME 'Modules'
$tokens=$null
$errors=$null
$ast=[System.Management.Automation.Language.Parser]::ParseFile(
    $env:TEAMUP_FIXTURE_LAUNCHER,[ref]$tokens,[ref]$errors)
if ($errors) { throw 'Launcher was not valid PowerShell 5.1' }
$functionCode=$ast.Find({param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
    $node.Name -eq 'Set-InheritedZCodeCredentialAcl'
}, $false)
. ([scriptblock]::Create($functionCode.Extent.Text))
$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
Set-InheritedZCodeCredentialAcl $env:TEAMUP_FIXTURE_ZCODE $sid 'S-1-5-32-544' 'S-1-5-18'
"""
        result = subprocess.run([str(power_shell), "-NoProfile", "-NonInteractive", "-Command", code],
                                env=dict(os.environ, TEAMUP_FIXTURE_LAUNCHER=str(script_path),
                                         TEAMUP_FIXTURE_ZCODE=str(target)), capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        sid = cli_session.paths._current_user_sid()
        for relative, flags in ((".zcode", 3), (".zcode/v2", 3), (".zcode/v2/provider_config.json", 0)):
            part = target / relative
            cli_session.check_acl(part, sid, flags=flags)
            _apply_private_user_acl(part)
        cfg = target / ".zcode/v2/provider_config.json"
        cfg.write_bytes(b'{"updated":true}')
        self.assertEqual(json.loads(cfg.read_bytes()), {"updated": True})
        with worktree_acl._open(target / "host-credentials-status.json", access=0x20000) as (handle, _):
            owner, protected, entries = worktree_acl._read_acl(handle)
        self.assertEqual(owner, sid)
        self.assertTrue(protected)
        self.assertEqual({entry[0] for entry in entries}, {sid, "S-1-5-18", "S-1-5-32-544"})

    def test_same_desktop_verified_credential_pair_skips_bad_newer_sources(self):
        self.assertIsNone(zcode_profile_upgrade.newest_verified_pair(self.root, "S-1-5-21-1-2-3-500"))
        valid = self.source("aaa00001")
        drifted = self.source("aaa00002", match_digest=False)
        different = self.source("aaa00003", sid="S-1-5-21-1-2-3-501")
        os.utime(valid[1], (1, 1))
        os.utime(drifted[1], (2, 2))
        os.utime(different[1], (3, 3))
        with patch.object(zcode_profile_upgrade, "_owner_is_system_or_admin", return_value=True), \
                patch.object(zcode_profile_upgrade, "verify_protected_path", return_value=True):
            result = zcode_profile_upgrade.newest_verified_pair(self.root, "S-1-5-21-1-2-3-500")
        self.assertEqual(result, tuple(file.read_bytes() for file in valid))

