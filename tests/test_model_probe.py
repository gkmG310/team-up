"""Murphy's Law unit tests for read-only host model probe & override validation."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

IMPL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(IMPL / "src"))

from trisession import model_probe  # noqa: E402
from trisession.core import digest  # noqa: E402


def _seed_host_env(home: Path) -> list[str]:
    secrets = [
        "sk-codex-secret-1111111111",
        "sk-opencode-secret-2222222222",
        "sk-kimi-secret-3333333333",
        "sk-dsh-secret-4444444444",
    ]
    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "config.toml").write_text(
        'model = "gpt-5.3-codex"\n'
        'models = ["gpt-5.3-codex", "gpt-5.2-codex", "gpt-9-experimental"]\n'
        f'api_key = "{secrets[0]}"\n',
        encoding="utf-8",
    )

    oc_dir = home / ".config" / "opencode"
    oc_dir.mkdir(parents=True, exist_ok=True)
    (oc_dir / "opencode.json").write_text(json.dumps({
        "model": "opencode-go/deepseek-v4.1-flash",
        "provider": {
            "opencode-go": {
                "options": {"apiKey": secrets[1]},
                "models": {
                    "deepseek-v4.1-flash": {},
                    "glm-4.7": {},
                },
            }
        },
    }), encoding="utf-8")

    kimi_dir = home / ".kimi"
    kimi_dir.mkdir(parents=True, exist_ok=True)
    (kimi_dir / "config.toml").write_text(
        'default_model = "kimi-k2.5"\n'
        'models = ["kimi-k2.5", "kimi-k2-thinking"]\n'
        '[providers.official]\n'
        f'token = "{secrets[2]}"\n',
        encoding="utf-8",
    )

    cc_dir = home / ".cc-switch"
    cc_dir.mkdir(parents=True, exist_ok=True)
    db_path = cc_dir / "cc-switch.db"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute(
            """
            CREATE TABLE providers (
                id TEXT NOT NULL,
                app_type TEXT NOT NULL,
                name TEXT NOT NULL,
                settings_config TEXT NOT NULL,
                sort_index INTEGER DEFAULT 0,
                is_current BOOLEAN NOT NULL DEFAULT 0,
                PRIMARY KEY (id, app_type)
            )
            """
        )
        conn.execute(
            "INSERT INTO providers (id, app_type, name, settings_config, is_current) VALUES (?, ?, ?, ?, ?)",
            ("dsh-main", "dsh", "DeepSeek", json.dumps({
                "model": "deepseek-chat",
                "models": ["deepseek-chat", "deepseek-reasoner"],
                "env": {"DEEPSEEK_API_KEY": secrets[3]},
            }), 1),
        )
        conn.execute(
            "INSERT INTO providers (id, app_type, name, settings_config, is_current) VALUES (?, ?, ?, ?, ?)",
            ("agy-main", "agy", "Antigravity", json.dumps({
                "env": {"GOOGLE_API_KEY": "AIzaSySecretDoNotLeak12345"},
            }), 1),
        )
        conn.commit()
    return secrets


class ModelProbeTest(unittest.TestCase):
    def test_opencode_reads_model_catalog_for_configured_models_without_variants(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            config = home / ".config/opencode/opencode.json"
            config.parent.mkdir(parents=True)
            models = {"custom": {"variants": {"high": {}}}, "disabled": {"variants": {}},
                      "glm-5.3": {}, "kimi-k3.1-pro": {}, "mimo-v2.6-pro": {},
                      "nonreasoning": {"reasoning": False}, "array": {"variants": [{"id": "max"}]},
                      "console-only": {}}
            config.write_text(json.dumps({
                "model": "opencode-go/glm-5.3", "providers": {
                    "opencode-go": {"models": [{"id": name, **detail} for name, detail in models.items()]},
                },
            }),encoding="utf-8")
            path = home / ".local/share/opencode/opencode.db"
            path.parent.mkdir(parents=True)
            reasoning = {"effort": ["low", "high", "max", "invalid", "low"],
                         "default": {"type": "effort", "value": "max"}}
            catalog = {"opencode": {"models": {
                name: {"capabilities":{"reasoning": reasoning}}
                for name in ("not-configured", "console-only")
            }}, "opencode-go": {"models": {
                **{name: {"capabilities": {"reasoning": reasoning}}
                   for name in ("glm-5.3", "custom", "disabled", "nonreasoning")},
                "kimi-k3.1-pro": {"capabilities":{"reasoning": reasoning}},
                "mimo-v2.6-pro": {"capabilities":{"reasoning": {"supported": True}}},
            }}}
            def probe():
                data = model_probe._probe_opencode(home, [], False)
                self.assertFalse(data["stale"])
                return {m["id"].split("/",1)[1]:m for m in data["availableModels"]}

            self.assertNotIn("supportedEfforts", probe()["glm-5.3"])
            path.write_bytes(b"corrupt fixture")
            self.assertNotIn("supportedEfforts", probe()["glm-5.3"])
            path.unlink()
            with closing(sqlite3.connect(path)) as conn:
                conn.execute("CREATE TABLE kv(key TEXT PRIMARY KEY,value TEXT)")
                conn.execute("INSERT INTO kv VALUES (?,?)",
                             ("models-dev:v4:catalog", json.dumps({"body":json.dumps(catalog)})))
                conn.commit()
            before = path.read_bytes()
            result = probe()
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(result["glm-5.3"]["supportedEfforts"], ["low","high","max"])
            self.assertEqual(result["kimi-k3.1-pro"]["defaultEffort"], "max")
            self.assertEqual(result["custom"]["supportedEfforts"], ["high"])
            self.assertEqual(result["array"]["supportedEfforts"], ["max"])
            for name in ("disabled", "mimo-v2.6-pro", "nonreasoning", "console-only"):
                self.assertNotIn("supportedEfforts", result[name])
            self.assertNotIn("not-configured", result)
            from scripts import headless_desktop as desktop
            with patch.object(desktop, "probe_host_models", return_value={
                "roles": {"opencode": model_probe._probe_opencode(home, [], False)},
            }):
                argv = desktop.command("opencode", Path("opencode.exe"), home, {
                    "requestedModel": "opencode-go/glm-5.3", "requestedEffort": "high",
                    "prompt": "fixture", "id":"fixture",
                })
                self.assertEqual(argv[argv.index("-m")+1],"opencode-go/glm-5.3#high")

    def test_approved_agy_models_retain_six_families_and_exact_effort_variant_ids(self) -> None:
        native_ids = [
            "gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-neon-medium", "gemini-4-neon-low",
            "gemini-4-carbon-medium", "gemini-4-carbon-high", "gemini-4-carbon-low",
            "gemini-4-hydrogen-high", "gemini-4-hydrogen-xhigh", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-low",
            "gemini-pro-orchestrator-neon", "gemini-pro-orchestrator", "gemini-pro-orchestrator-argon",
            "claude-opus-5-5-low", "claude-opus-5-5-medium", "claude-opus-5-5-high",
            "claude-sonnet-5-5-low", "claude-sonnet-5-5-medium", "claude-sonnet-5-5-high",
        ]
        output = "\n".join(f"{item}\tNative display" for item in [*native_ids, "-injected", "claude-opus-4-6-high",
                                                                    "gemini-pro-orchestrator-max"]).encode()
        help_text = b"  --model    Model for the session\n  --effort    Reasoning (low|medium|high|xhigh|max)"
        result = model_probe._parse_agy_catalog(output, help_text)
        models = {m["id"]: m for m in result["availableModels"]}
        self.assertEqual(set(models), set(native_ids))
        self.assertTrue(result["supportsCliOverride"])
        self.assertTrue(result["supportsEffortOverride"])
        self.assertEqual(list(dict.fromkeys(m["family"] for m in models.values())),
                         ["Gemini 4 Neon", "Gemini 4 Carbon", "Gemini 4 Hydrogen", "Orchestrator",
                          "Claude Opus 5.5", "Claude Sonnet 5.5"])
        self.assertNotIn("xhigh", models["gemini-4-carbon-high"]["effortVariants"])
        self.assertEqual(models["gemini-4-hydrogen-high"]["effortVariants"]["xhigh"], "gemini-4-hydrogen-xhigh")
        self.assertEqual(models["gemini-4-hydrogen-high"]["supportedEfforts"], ["high"])
        self.assertEqual(models["gemini-pro-orchestrator-argon"]["variantLabel"], "Argon")
        self.assertTrue(models["gemini-pro-orchestrator-argon"]["effortLocked"])
        self.assertFalse(model_probe._parse_agy_catalog(output, b"  --model    Model only")["supportsEffortOverride"])
        self.assertFalse(model_probe._parse_agy_catalog(output, b"not CLI help")["supportsCliOverride"])

        from contextlib import nullcontext

        with (patch.object(model_probe, "_AGY_CATALOG_CACHE", None),
              patch.object(model_probe, "verify_antigravity_cli_pin", side_effect=lambda *_: nullcontext({
                  "path": Path("agy.exe"), "pin_digest": "a" * 64,
              })) as verify,
              patch.object(model_probe, "_query_agy_catalog", return_value=result) as query):
            pin = {"path": "agy.exe", "sha256": "a" * 64}
            first = model_probe._probe_antigravity(Path.cwd(), pin)
            first["availableModels"].clear()
            self.assertEqual(len(model_probe._probe_antigravity(Path.cwd(), pin)["availableModels"]), len(native_ids))
            self.assertEqual(verify.call_count, 2)
            query.assert_called_once()
            self.assertFalse(model_probe._probe_antigravity(Path.cwd(), None)["supportsCliOverride"])

    def test_probe_host_models_readonly_labels_and_cli_flags(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            secrets = _seed_host_env(home)
            before = (home / ".codex" / "config.toml").read_bytes()

            probed = model_probe.probe_host_models(home_dir=home, cc_switch_dir=home / ".cc-switch")
            serialized = json.dumps(probed, ensure_ascii=False)
            for sec in secrets + ["AIzaSySecretDoNotLeak12345"]:
                self.assertNotIn(sec, serialized)

            roles = probed["roles"]
            self.assertEqual(roles["codex"]["defaultModel"], "gpt-5.3-codex")
            self.assertEqual(roles["codex"]["defaultDisplayName"], "标准精编版")
            self.assertEqual(roles["codex"]["cliFlag"], "-m")
            self.assertTrue(roles["codex"]["supportsCliOverride"])
            self.assertFalse(roles["codex"]["stale"])
            codex_map = {m["id"]: m["displayName"] for m in roles["codex"]["availableModels"]}
            self.assertEqual(codex_map["gpt-5.3-codex"], "标准精编版")
            self.assertEqual(codex_map["gpt-5.2-codex"], "稳妥兼容版")
            self.assertEqual(codex_map["gpt-9-experimental"], "未识别档位")

            self.assertEqual(roles["kimicode"]["defaultModel"], "kimi-k2.5")
            self.assertEqual(roles["kimicode"]["defaultDisplayName"], "通用标准版")
            self.assertEqual(roles["kimicode"]["cliFlag"], "--model")
            self.assertTrue(roles["kimicode"]["supportsCliOverride"])
            kimi_map = {m["id"]: m["displayName"] for m in roles["kimicode"]["availableModels"]}
            self.assertEqual(kimi_map["kimi-k2-thinking"], "深度思考版")

            self.assertEqual(roles["opencode"]["defaultModel"], "opencode-go/deepseek-v4.1-flash")
            self.assertEqual(roles["opencode"]["defaultDisplayName"], "DeepSeek V4.1 Flash")
            self.assertEqual(model_probe.display_name_for_model("deepseek-v4.1-flash"), "DeepSeek V4.1 Flash")
            self.assertEqual(roles["opencode"]["cliFlag"], "-m")
            oc_map = {m["id"]: m["displayName"] for m in roles["opencode"]["availableModels"]}
            self.assertEqual(oc_map["opencode-go/glm-4.7"], "均衡版")

            self.assertEqual(roles["dsh"]["defaultModel"], "deepseek-chat")
            self.assertEqual(roles["dsh"]["defaultDisplayName"], "快速对话版")
            self.assertEqual(roles["dsh"]["cliFlag"], "--patch")
            self.assertTrue(roles["dsh"]["supportsCliOverride"])
            dsh_map = {m["id"]: m["displayName"] for m in roles["dsh"]["availableModels"]}
            self.assertEqual(dsh_map["deepseek-reasoner"], "深度推理版")

            self.assertFalse(roles["antigravity"]["supportsCliOverride"])
            self.assertIsNone(roles["antigravity"]["cliFlag"])
            self.assertFalse(roles["kimiwork"]["supportsCliOverride"])
            self.assertIsNone(roles["kimiwork"]["cliFlag"])

            self.assertEqual((home / ".codex" / "config.toml").read_bytes(), before)

    def test_corrupt_or_missing_configs_degrade_safely(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            (home / ".codex").mkdir(parents=True, exist_ok=True)
            (home / ".codex" / "config.toml").write_text("model = [broken\n", encoding="utf-8")
            probed = model_probe.probe_host_models(home_dir=home, cc_switch_dir=home / ".cc-switch")
            self.assertTrue(probed["roles"]["codex"]["stale"])
            self.assertIsNone(probed["roles"]["codex"]["defaultModel"])
            self.assertTrue(probed["roles"]["opencode"]["stale"])

    def test_only_model_specific_reasoning_levels_are_advertised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            conf = home / ".codex"
            conf.mkdir()
            (conf / "config.toml").write_text('model="fast"\nmodel_reasoning_effort="max"\n', encoding="utf-8")
            (conf / "models_cache.json").write_text(json.dumps({"models": [
                {"slug": "fast", "default_reasoning_level": "low", "supported_reasoning_levels": [
                    {"effort": "low"}, {"effort": "max"}, {"effort": "max"}, {"effort": "high\\nkey=x"},
                ]},
                {"slug": "slow", "default_reasoning_level": "high", "supported_reasoning_levels": [{"effort": "high"}]},
            ]}), encoding="utf-8")
            spec = model_probe._probe_codex(home, [], False)
            self.assertEqual(spec["defaultEffort"], "max")
            self.assertEqual(spec["availableModels"][0]["supportedEfforts"], ["low", "max"])
            with self.assertRaisesRegex(ValueError, "bad_effort_override"):
                model_probe.validate_effort_override("max", supported_efforts=spec["availableModels"][1]["supportedEfforts"])

    def test_validate_model_override_rejects_injection_and_unlisted_models(self) -> None:
        allowed = [{"id": "gpt-5.3-codex", "displayName": "标准精编版"}, {"id": "gpt-5.2-codex"}]
        self.assertEqual(
            model_probe.validate_model_override("gpt-5.3-codex", allowed_models=allowed),
            "gpt-5.3-codex",
        )
        bad_inputs = [
            "",
            None,
            123,
            "-m",
            "--config=evil",
            "-gpt-5.3-codex",
            "gpt-5.3-codex;rm -rf",
            "gpt 5.3",
            "gpt-5.3\n--help",
            "a" * 97,
            "gpt-99-unlisted",
        ]
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as ctx:
                    model_probe.validate_model_override(bad, allowed_models=allowed)
                self.assertEqual(str(ctx.exception), "bad_model_override")

    def test_detect_model_downgrade_missing_and_cross_provider_rules(self) -> None:
        self.assertEqual(
            model_probe.detect_model_downgrade("gpt-5.3-codex", None),
            {"downgraded": False, "status": "unknown"},
        )
        self.assertEqual(
            model_probe.detect_model_downgrade("gpt-5.3-codex", ""),
            {"downgraded": False, "status": "unknown"},
        )
        self.assertEqual(
            model_probe.detect_model_downgrade("gpt-5.3-codex", "gpt-5.3-codex"),
            {"downgraded": False, "status": "matched"},
        )
        self.assertEqual(
            model_probe.detect_model_downgrade("gpt-5.3-codex", "gpt-5.2-codex"),
            {"downgraded": True, "status": "downgraded"},
        )
        # Identical bare names across different providers must NOT be treated as equivalent.
        self.assertEqual(
            model_probe.detect_model_downgrade(
                "deepseek-v4.1-flash",
                "deepseek-v4.1-flash",
                requested_provider="opencode-go",
                actual_provider="custom-proxy",
            ),
            {"downgraded": True, "status": "downgraded"},
        )
        self.assertEqual(
            model_probe.detect_model_downgrade(
                "opencode-go/deepseek-v4.1-flash",
                "other-provider/deepseek-v4.1-flash",
            ),
            {"downgraded": True, "status": "downgraded"},
        )
        self.assertEqual(
            model_probe.detect_model_downgrade(
                "opencode-go/deepseek-v4.1-flash",
                "deepseek-v4.1-flash",
            ),
            {"downgraded": True, "status": "downgraded"},
        )
        self.assertEqual(
            model_probe.detect_model_downgrade(
                "opencode-go/deepseek-v4.1-flash",
                "deepseek-v4.1-flash",
                requested_provider="opencode-go",
                actual_provider="opencode-go",
            ),
            {"downgraded": False, "status": "matched"},
        )
        self.assertEqual(
            model_probe.detect_model_downgrade(
                "deepseek-chat",
                "deepseek-chat",
                requested_provider="opencode-go",
                actual_provider=None,
            ),
            {"downgraded": False, "status": "unknown"},
        )

    def test_dsh_reads_all_registered_headless_providers_without_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            cfg = home / ".dsh" / "profiles" / "headless" / "cordis.patch.yml"
            cfg.parent.mkdir(parents=True)
            yaml = """- id: agent-default-model
  config:
    provider: kimi-for-coding
    model: k3.1-pro
- id: llm-pi-ai
  config:
    providers:
      kimi-for-coding:
        models:
        - id: k3.1-pro
        - id: k3.1-pro-highspeed
        - id: sk-proj-fixture-secret-never-serve
      opencode-go:
        baseURL: https://opencode.ai/zen/go/v1
        apiKeyEnv: OPENCODE_GO_API_KEY
        models:
        - id: deepseek-v4.1-flash
"""
            cfg.write_text(yaml, encoding="utf-8")
            spec = model_probe._probe_dsh_headless(home)
            self.assertEqual(spec["defaultModel"], "kimi-for-coding/k3.1-pro")
            self.assertEqual(spec["quotaService"], "kimi_for_coding")
            self.assertEqual([r["id"] for r in spec["availableModels"]], [
                "kimi-for-coding/k3.1-pro", "kimi-for-coding/k3.1-pro-highspeed", "opencode-go/deepseek-v4.1-flash",
            ])
            desktop = home / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml"
            desktop.parent.mkdir()
            desktop.write_text(yaml.replace(
                "provider: kimi-for-coding\n    model: k3.1-pro",
                "provider: opencode-go\n    model: deepseek-v4.1-flash\n    reasoningEffort: max",
            ), encoding="utf-8")
            aligned = model_probe._probe_dsh_headless(home)
            self.assertEqual((aligned["defaultModel"], aligned["defaultEffort"]), ("opencode-go/deepseek-v4.1-flash", "max"))
            self.assertEqual(aligned["availableModels"][0]["supportedEfforts"], ["high", "max"])
            cfg.write_text(yaml.replace(
                "- id: deepseek-v4.1-flash",
                "- id: deepseek-v4.1-flash\n          reasoningEfforts:\n            - id: low\n            - id: high",
            ), encoding="utf-8")
            incompatible = model_probe._probe_dsh_headless(home)
            self.assertEqual(incompatible["defaultModel"], "kimi-for-coding/k3.1-pro")
            catalog = {m["id"]: m["supportedEfforts"] for m in incompatible["availableModels"]}
            self.assertEqual(catalog["opencode-go/deepseek-v4.1-flash"], ["low", "high"])
            self.assertNotIn("opencode-go/low", catalog)
            cfg.write_text(yaml.replace("model: k3.1-pro", 'model: "k3.1-pro\''), encoding="utf-8")
            self.assertIsNone(model_probe._probe_dsh_headless(home))
            cfg.write_text(yaml + "#" * (256 * 1024), encoding="utf-8")
            self.assertIsNone(model_probe._probe_dsh_headless(home))

    def test_cockpit_kimi_space_aliases_opencode_alias_dsh_noncurrent_and_zcode_profile(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            cc_dir = home / ".cc-switch"
            cc_dir.mkdir()
            cockpit = home / ".cockpit_tools"
            cockpit.mkdir()
            (cockpit / "codex-client-models.cache.json").write_text(json.dumps({
                "models": [{"slug": "gpt-6.2-sol"}, {"slug": "bad slug"}, {"slug": "-injected"}],
            }), encoding="utf-8")
            with closing(sqlite3.connect(str(cockpit / "platform-quota-history-v1.sqlite"))) as conn:
                conn.execute("CREATE TABLE quota_observations (platform TEXT, metric TEXT)")
                conn.executemany(
                    "INSERT INTO quota_observations VALUES ('antigravity', ?)",
                    [("gemini-5h",), ("claude-opus-5-5-high",), ("gemini-4-neon-high",)],
                )
                conn.commit()

            # Kimi Code space-containing TOML table key resolves cleanly without weakening MODEL_ID_RE
            (home / ".kimi-code").mkdir()
            (home / ".kimi-code" / "config.toml").write_text(
                'default_model = "OpenCode Go/kimi-k3.1-pro"\n'
                '[models."OpenCode Go/kimi-k3.1-pro"]\n'
                'provider = "OpenCode Go"\n'
                'model = "kimi-k3.1-pro"\n'
                'capabilities = ["always_thinking"]\n'
                '[models."OpenCode Go/deepseek-v4.1-flash"]\n'
                'provider = "OpenCode Go"\n'
                'model = "deepseek-v4.1-flash"\n'
                'capabilities = {always_thinking = false, thinking = true}\n',
                encoding="utf-8",
            )

            # OpenCode model prefix "opencode-go/*" with provider key "opencode"
            (home / ".config" / "opencode").mkdir(parents=True)
            (home / ".config" / "opencode" / "opencode.json").write_text(json.dumps({
                "model": "opencode-go/glm-5.3-flash",
                "provider": {"opencode": {"models": {"glm-5.3-flash": {}, "kimi-k3.1-pro": {}}}},
            }), encoding="utf-8")

            # A historical provider does not authorize new model overrides.
            with closing(sqlite3.connect(str(cc_dir / "cc-switch.db"))) as conn:
                conn.execute(
                    "CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, settings_config TEXT, sort_index INTEGER DEFAULT 0, is_current BOOLEAN DEFAULT 0)"
                )
                conn.execute(
                    "INSERT INTO providers VALUES ('ds-go', 'dsh', 'OpenCode Go', ?, 0, 0)",
                    (json.dumps({"models": ["glm-5.3-flash", "kimi-k3.1-pro"]}),),
                )
                conn.commit()

            # Z-Code isolated profile
            zprof = home / "zcode-profile"
            (zprof / ".zcode" / "v2").mkdir(parents=True)
            (zprof / ".zcode" / "v2" / "provider_config.json").write_text(json.dumps({
                "schemaVersion": 1,
                "config": {
                    "defaultModelSelection": {"providerId": "opencode-go-chat", "modelId": "glm-5.3-flash",
                                              "options": {"reasoningLevel": "high"}},
                    "providerConfigRules": {"providerRules": [{
                        "providerId": "opencode-go-chat",
                        "enabled": True,
                        "config": {
                            "personalModelIds": ["glm-5.3-flash"],
                            "api": {"baseUrl": "https://opencode.ai/zen/go/v1"},
                        },
                    }, {
                        "providerId": "other-provider",
                        "enabled": True,
                        "config": {"personalModelIds": ["other-model"]},
                    }]},
                    "modelConfigRules": {
                        "manualProviderModelRules": [
                            {"providerId": "opencode-go-chat", "modelId": "glm-5.3-flash",
                             "config": {"optionSpecs": {"reasoningLevel": {"values": ["low", "high", "max", "-cli-flag"]}}}},
                            {"providerId": "other-provider", "modelId": "glm-5.3-flash",
                             "config": {"optionSpecs": {"reasoningLevel": {"values": ["ultra"]}}}},
                        ],
                    },
                },
            }), encoding="utf-8")

            unverified = model_probe._probe_zcode(zprof)
            self.assertTrue(unverified["stale"])
            self.assertIsNone(unverified["defaultModel"])
            (zprof / "host-credentials-status.json").write_text(json.dumps({
                "role": "zcode", "configured": True, "verified": True,
                "providerId": "opencode-go-chat", "modelId": "glm-5.3-flash",
                "baseUrl": "https://opencode.ai/zen/go/v1",
                "profileDigest": digest(json.loads(
                    (zprof / ".zcode" / "v2" / "provider_config.json").read_bytes())),
            }), encoding="utf-8")
            probed = model_probe.probe_host_models(
                home_dir=home, cc_switch_dir=cc_dir, cockpit_dir=cockpit, zcode_profile_dir=zprof
            )["roles"]

            self.assertEqual([m["id"] for m in probed["codex"]["availableModels"]], ["gpt-6.2-sol"])
            self.assertEqual(probed["kimicode"]["defaultModel"], "kimi-k3.1-pro")
            self.assertEqual([m["id"] for m in probed["kimicode"]["availableModels"]], ["kimi-k3.1-pro", "deepseek-v4.1-flash"])
            self.assertEqual([m["id"] for m in probed["opencode"]["availableModels"]], ["opencode-go/glm-5.3-flash", "opencode-go/kimi-k3.1-pro"])
            self.assertEqual(probed["dsh"]["availableModels"], [])
            self.assertEqual(probed["antigravity"]["availableModels"], [])
            self.assertTrue(probed["antigravity"]["stale"])
            self.assertFalse(probed["kimicode"]["supportsEffortOverride"])
            self.assertTrue(probed["kimicode"]["availableModels"][0]["alwaysThinking"])
            self.assertEqual(probed["kimicode"]["availableModels"][0]["supportedEfforts"], ["on"])
            self.assertEqual(probed["kimicode"]["availableModels"][1]["supportedEfforts"], ["off", "on"])
            self.assertTrue(probed["kimicode"]["availableModels"][1]["effortLocked"])
            self.assertNotIn("alwaysThinking", probed["kimicode"]["availableModels"][1])
            self.assertEqual(probed["zcode"]["defaultModel"], "glm-5.3-flash")
            self.assertEqual([m["id"] for m in probed["zcode"]["availableModels"]], ["glm-5.3-flash"])
            self.assertEqual(probed["zcode"]["defaultEffort"], "high")
            self.assertEqual(probed["zcode"]["availableModels"][0]["supportedEfforts"], ["low", "high", "max"])
            self.assertFalse(probed["zcode"]["availableModels"][0]["effortLocked"])
            self.assertTrue(probed["zcode"]["supportsEffortOverride"])
            self.assertFalse(probed["zcode"]["supportsCliOverride"])
            config_path = zprof / ".zcode" / "v2" / "provider_config.json"
            changed = json.loads(config_path.read_bytes())
            changed["config"]["providerConfigRules"]["providerRules"][0]["config"]["api"]["type"] = "responses"
            config_path.write_text(json.dumps(changed), encoding="utf-8")
            stale_profile = model_probe._probe_zcode(zprof)
            self.assertEqual(stale_profile["defaultModel"], "glm-5.3-flash")
            self.assertFalse(stale_profile["supportsEffortOverride"])

    def test_kimi_declared_efforts_validate_and_preserve_native_order(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            path = home / ".kimi-code" / "config.toml"
            path.parent.mkdir()
            path.write_text(
                'default_model="primary"\n'
                '[thinking]\neffort="max"\n'
                '[models.primary]\nprovider="test"\nmodel="primary"\n'
                'capabilities=["always_thinking"]\nsupport_efforts=["high","low","high","max","--bad"]\n'
                'default_effort="low"\n'
                '[models.secondary]\nprovider="test"\nmodel="secondary"\n'
                'support_efforts=["low","max"]\ndefault_effort="invalid"\n'
                '[models.locked]\nprovider="test"\nmodel="locked"\n'
                'capabilities=["always_thinking"]\nsupport_efforts=["max","max","--bad"]\n',
                encoding="utf-8",
            )
            original = path.read_bytes()
            role = model_probe._probe_kimicode(home, [], False)
            models = {item["id"]: item for item in role["availableModels"]}
            self.assertTrue(role["supportsEffortOverride"])
            self.assertEqual(models["primary"]["supportedEfforts"], ["high", "low", "max"])
            self.assertEqual(models["primary"]["defaultEffort"], "low")
            self.assertTrue(models["primary"]["alwaysThinking"])
            self.assertFalse(models["primary"]["effortLocked"])
            self.assertEqual(models["secondary"]["defaultEffort"], "max")
            self.assertTrue(models["locked"]["effortLocked"])
            self.assertEqual(path.read_bytes(), original)

    def test_zcode_builtin_reasoning_uses_model_specific_vendor_rule_without_inventing_default(self) -> None:
        model = "deepseek-v4.1-flash"
        builtin = {"modelRules": [
            {"modelMatch": ".*", "config": {"optionSpecs": {"reasoningLevel": {"values": ["disabled", "enabled"]}}}},
            {"modelMatch": r".*deepseek-v4[.-]1-flash.*",
             "config": {"optionSpecs": {"reasoningLevel": {"values": ["disabled", "low", "high", "max"]}}}},
        ]}
        config = {"defaultModelSelection": {"providerId": "opencode-go-chat", "modelId": model},
                  "modelConfigRules": {"manualProviderModelRules": [], "providerModelRules": []}}
        self.assertEqual(model_probe._zcode_reasoning_metadata(config, "opencode-go-chat", model, builtin), {
            "supportedEfforts": ["disabled", "low", "high", "max"],
            "defaultEffort": None, "effortLocked": False,
        })


if __name__ == "__main__":
    unittest.main(verbosity=2)
