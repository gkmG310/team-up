"""Unit tests for dynamic model discovery across opencode-go (models-dev vN), codex, and codebuddy."""
from __future__ import annotations

import base64
import gzip
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from trisession import model_probe
from trisession.model_probe import (
    UNKNOWN_DISPLAY_NAME,
    _clean_catalog_display_name,
    _opencode_catalog_reasoning,
    _probe_codex,
    _probe_opencode,
    display_name_for_model,
    probe_host_models,
)


def _encode_v9_catalog(payload: object) -> str:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    gz = gzip.compress(raw)
    b64 = base64.b64encode(gz).decode("ascii")
    return json.dumps({"base": b64})


def _write_opencode_db(home: Path, rows: list[tuple[str, str]]) -> Path:
    db_path = home / ".local" / "share" / "opencode" / "opencode.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", rows)
        conn.commit()
    finally:
        conn.close()
    return db_path


def _write_opencode_config(home: Path, cfg: dict[str, object]) -> Path:
    cfg_path = home / ".config" / "opencode" / "opencode.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return cfg_path


class DynamicModelsTests(unittest.TestCase):
    def test_opencode_v9_catalog_discovers_active_chat_tools_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            _write_opencode_config(home, {
                "model": "opencode-go/glm-5.3",
                "provider": {
                    "opencode-go": {
                        "options": {"baseURL": "https://opencode.ai/zen/go/v1"},
                    }
                },
            })
            v9_payload = [
                {
                    "info": {"id": "opencode-go"},
                    "models": [
                        {
                            "id": "glm-5.4",
                            "name": "GLM 5.4",
                            "type": "chat",
                            "status": "active",
                            "time": {"released": 1760000000},
                            "capabilities": {"tools": True},
                            "variants": [
                                {"id": "low"},
                                {"id": "medium", "default": True},
                                {"id": "high"},
                                {"id": "xhigh", "disabled": True},
                            ],
                        },
                        {
                            "id": "minimax-m4",
                            "name": "MiniMax M4",
                            "type": "chat",
                            "time": {"released": 1770000000},
                            "capabilities": {"tools": True},
                            "variants": {
                                "low": {},
                                "high": {"default": True},
                                "max": {"disabled": True},
                            },
                        },
                        {
                            "id": "old-deprecated",
                            "name": "Old Deprecated",
                            "type": "chat",
                            "status": "deprecated",
                            "time": {"released": 1780000000},
                            "capabilities": {"tools": True},
                        },
                        {
                            "id": "text-embed-3",
                            "name": "Text Embed 3",
                            "type": "embedding",
                            "time": {"released": 1780000000},
                            "capabilities": {"tools": True},
                        },
                        {
                            "id": "no-tools-chat",
                            "name": "No Tools Chat",
                            "type": "chat",
                            "time": {"released": 1780000000},
                            "capabilities": {"tools": False},
                        },
                    ],
                }
            ]
            _write_opencode_db(home, [("models-dev:v9:catalog", _encode_v9_catalog(v9_payload))])

            res = _probe_opencode(home, [], False)
            ids = [m["id"] for m in res["availableModels"]]
            self.assertEqual(ids, [
                "opencode-go/glm-5.3",
                "opencode-go/minimax-m4",
                "opencode-go/glm-5.4",
            ])
            self.assertIn("opencode_catalog", res["source"])
            by_id = {m["id"]: m for m in res["availableModels"]}

            self.assertEqual(by_id["opencode-go/minimax-m4"]["displayName"], "MiniMax M4")
            self.assertEqual(by_id["opencode-go/minimax-m4"]["supportedEfforts"], ["low", "high"])
            self.assertEqual(by_id["opencode-go/minimax-m4"]["defaultEffort"], "high")

            self.assertEqual(by_id["opencode-go/glm-5.4"]["displayName"], "GLM 5.4")
            self.assertEqual(by_id["opencode-go/glm-5.4"]["supportedEfforts"], ["low", "medium", "high"])
            self.assertEqual(by_id["opencode-go/glm-5.4"]["defaultEffort"], "medium")

            self.assertNotIn("opencode-go/old-deprecated", by_id)
            self.assertNotIn("opencode-go/text-embed-3", by_id)
            self.assertNotIn("opencode-go/no-tools-chat", by_id)

    def test_opencode_highest_vn_selection_and_v4_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            v4_body = json.dumps({
                "opencode-go": {
                    "models": {
                        "v4-model": {
                            "id": "v4-model",
                            "name": "V4 Model",
                            "capabilities": {
                                "reasoning": {
                                    "supported": True,
                                    "effort": ["low", "high"],
                                    "default": {"type": "effort", "value": "high"},
                                }
                            },
                        }
                    }
                }
            })
            v9_payload = {"opencode-go": {"models": {"v9-model": {"id": "v9-model", "name": "V9 Model"}}}}
            v12_payload = {"opencode-go": {"models": {"v12-model": {"id": "v12-model", "name": "V12 Model"}}}}
            _write_opencode_db(home, [
                ("models-dev:v4:catalog", json.dumps({"body": v4_body})),
                ("models-dev:v9:catalog", _encode_v9_catalog(v9_payload)),
                ("models-dev:v12:catalog", _encode_v9_catalog(v12_payload)),
                ("models-dev:v999:catalog-extra", _encode_v9_catalog({"opencode-go": {"models": {"bad": {"id": "bad"}}}})),
            ])
            cat = _opencode_catalog_reasoning(home, {"opencode-go"})
            self.assertEqual(list(cat.get("opencode-go", {}).keys()), ["v12-model"])

        # Standalone v4 plain-JSON body backward compatibility
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            _write_opencode_config(home, {"model": "opencode-go/v4-model"})
            v4_body = json.dumps({
                "opencode-go": {
                    "models": {
                        "v4-model": {
                            "id": "v4-model",
                            "name": "V4 Model",
                            "capabilities": {
                                "reasoning": {
                                    "supported": True,
                                    "effort": ["low", "medium", "high"],
                                    "default": {"type": "effort", "value": "medium"},
                                }
                            },
                        }
                    }
                }
            })
            _write_opencode_db(home, [("models-dev:v4:catalog", json.dumps({"body": v4_body}))])
            res = _probe_opencode(home, [], False)
            self.assertEqual(res["defaultDisplayName"], "V4 Model")
            self.assertEqual(res["availableModels"][0]["supportedEfforts"], ["low", "medium", "high"])
            self.assertEqual(res["availableModels"][0]["defaultEffort"], "medium")
            self.assertIn("opencode_catalog", res["source"])

    def test_opencode_corrupt_invalid_and_oversized_gzip_fail_closed(self) -> None:
        # Invalid base64
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            _write_opencode_db(home, [("models-dev:v9:catalog", json.dumps({"base": "!!!not-valid-base64!!!"}))])
            self.assertEqual(_opencode_catalog_reasoning(home, {"opencode-go"}), {})

        # Valid base64 but corrupt gzip bytes
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            bad_b64 = base64.b64encode(b"not a gzip stream at all").decode("ascii")
            _write_opencode_db(home, [("models-dev:v9:catalog", json.dumps({"base": bad_b64}))])
            self.assertEqual(_opencode_catalog_reasoning(home, {"opencode-go"}), {})

        # Oversized decompressed gzip payload (zip-bomb guard)
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            big_payload = {"opencode-go": {"models": {"m1": {"id": "m1", "pad": "A" * 4096}}}}
            _write_opencode_db(home, [("models-dev:v9:catalog", _encode_v9_catalog(big_payload))])
            with mock.patch.object(model_probe, "_OPENCODE_CATALOG_MAX_UNCOMPRESSED", 1024):
                self.assertEqual(_opencode_catalog_reasoning(home, {"opencode-go"}), {})

    def test_opencode_provider_fence_blocks_catalog_expansion(self) -> None:
        v9_payload = [
            {
                "info": {"id": "opencode-go"},
                "models": [
                    {"id": "glm-5.4", "name": "GLM 5.4", "type": "chat", "capabilities": {"tools": True}},
                ],
            }
        ]
        # disabled_providers blocks opencode-go
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            _write_opencode_config(home, {
                "model": "opencode-go/glm-5.3",
                "disabled_providers": ["opencode-go"],
            })
            _write_opencode_db(home, [("models-dev:v9:catalog", _encode_v9_catalog(v9_payload))])
            res = _probe_opencode(home, [], False)
            self.assertIsNone(res["defaultModel"])
            self.assertEqual(res["availableModels"], [])
            self.assertNotIn("opencode_catalog", res["source"])

        # enabled_providers excludes opencode-go
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            _write_opencode_config(home, {
                "model": "opencode-go/glm-5.3",
                "enabled_providers": ["openai"],
            })
            _write_opencode_db(home, [("models-dev:v9:catalog", _encode_v9_catalog(v9_payload))])
            res = _probe_opencode(home, [], False)
            self.assertIsNone(res["defaultModel"])
            self.assertEqual(res["availableModels"], [])
            self.assertNotIn("opencode_catalog", res["source"])

    def test_codex_auto_fills_sanitized_display_names_and_preserves_unknown(self) -> None:
        self.assertEqual(display_name_for_model("totally-unknown-model"), UNKNOWN_DISPLAY_NAME)
        self.assertEqual(_clean_catalog_display_name("  GPT-6.5 Turbo  "), "GPT-6.5 Turbo")
        self.assertEqual(_clean_catalog_display_name("\x1b[32mGreen\x1b[0m"), "")
        self.assertEqual(_clean_catalog_display_name("Bad\x07Control"), "")
        self.assertEqual(_clean_catalog_display_name("sk-proj-abcdefghijkl1234567890"), "")
        self.assertEqual(_clean_catalog_display_name("Model " * 20), ("Model " * 20)[:80].strip())

        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            codex_dir = home / ".codex"
            codex_dir.mkdir(parents=True, exist_ok=True)
            (codex_dir / "config.toml").write_text('model = "gpt-6.5-codex"\n', encoding="utf-8")
            (codex_dir / "models_cache.json").write_text(
                json.dumps({
                    "models": [
                        {
                            "slug": "gpt-6.5-codex",
                            "display_name": "GPT-6.5 Codex",
                            "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}],
                            "default_reasoning_level": "high",
                        },
                        {
                            "slug": "bad-secret-model",
                            "display_name": "Bearer sk-proj-abcdefghijkl1234567890",
                        },
                        {
                            "slug": "bad-ctrl-model",
                            "display_name": "Evil\x1b[31mRed\x1b[0m",
                        },
                    ]
                }),
                encoding="utf-8",
            )
            res = _probe_codex(home, [], False)
            self.assertEqual(res["defaultModel"], "gpt-6.5-codex")
            self.assertEqual(res["defaultDisplayName"], "GPT-6.5 Codex")
            by_id = {m["id"]: m for m in res["availableModels"]}
            self.assertEqual(by_id["gpt-6.5-codex"]["displayName"], "GPT-6.5 Codex")
            self.assertEqual(by_id["bad-secret-model"]["displayName"], UNKNOWN_DISPLAY_NAME)
            self.assertEqual(by_id["bad-ctrl-model"]["displayName"], UNKNOWN_DISPLAY_NAME)
            self.assertEqual(display_name_for_model("totally-unknown-model"), UNKNOWN_DISPLAY_NAME)

    def test_probe_host_models_with_temp_home_never_spawns_codebuddy_help(self) -> None:
        fake_agy = {
            "defaultModel": None,
            "defaultDisplayName": None,
            "availableModels": [],
            "supportsCliOverride": False,
            "supportsEffortOverride": False,
            "cliFlag": None,
            "source": "unavailable",
            "stale": True,
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            with (
                mock.patch("trisession.model_probe._probe_antigravity", return_value=fake_agy),
                mock.patch("trisession.model_probe._query_codebuddy_help") as mock_cb_help,
                mock.patch("trisession.model_probe._probe_codebuddy_host_fallback") as mock_cb_fallback,
            ):
                res = probe_host_models(home_dir=home, cc_switch_dir=home / ".cc-switch")
            self.assertIn("codebuddy", res["roles"])
            mock_cb_help.assert_not_called()
            mock_cb_fallback.assert_not_called()

    def test_clean_codebuddy_meta_str_rejects_ansi_and_bidi(self) -> None:
        self.assertEqual(model_probe._clean_codebuddy_meta_str("\x1b[31mEvil\x1b[0m"), "")
        self.assertEqual(model_probe._clean_codebuddy_meta_str("Evil\u202eName"), "")
        self.assertEqual(model_probe._clean_codebuddy_meta_str("GLM 5.3 Flash"), "GLM 5.3 Flash")

    def test_opencode_corrupt_higher_vn_falls_back_to_valid_lower_vn(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            v9_payload = [
                {
                    "info": {"id": "opencode-go"},
                    "models": [
                        {
                            "id": "glm-5.4",
                            "name": "GLM 5.4",
                            "type": "chat",
                            "status": "active",
                            "capabilities": {"tools": True},
                        }
                    ],
                }
            ]
            _write_opencode_db(home, [
                ("models-dev:v9:catalog", _encode_v9_catalog(v9_payload)),
                ("models-dev:v10:catalog", "{corrupt"),
            ])
            cat = _opencode_catalog_reasoning(home, {"opencode-go"})
            self.assertIn("opencode-go", cat)
            self.assertIn("glm-5.4", cat["opencode-go"])

    def test_codebuddy_host_fallback_uses_short_stale_ttl_and_generation_guard(self) -> None:
        stale_res = {
            "defaultModel": None,
            "defaultDisplayName": None,
            "availableModels": [],
            "supportsCliOverride": True,
            "cliFlag": "--model",
            "source": "unavailable",
            "stale": True,
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            fake_exe = home / "codebuddy.exe"
            fake_exe.write_bytes(b"fake")
            orig_cache = model_probe._CODEBUDDY_HELP_CACHE
            orig_gen = model_probe._CODEBUDDY_HELP_CACHE_GEN
            try:
                model_probe._CODEBUDDY_HELP_CACHE = None
                model_probe._CODEBUDDY_HELP_CACHE_GEN = 0

                def _stale_probe(_home: Path, **_kw: object) -> dict[str, object]:
                    return dict(stale_res)

                with (
                    mock.patch("trisession.model_probe.shutil.which", return_value=str(fake_exe)),
                    mock.patch("trisession.model_probe._probe_codebuddy", side_effect=_stale_probe),
                    mock.patch("trisession.model_probe.time.monotonic", return_value=100.0),
                ):
                    model_probe._probe_codebuddy_host_fallback(home)
                self.assertIsNotNone(model_probe._CODEBUDDY_HELP_CACHE)
                assert model_probe._CODEBUDDY_HELP_CACHE is not None
                self.assertAlmostEqual(model_probe._CODEBUDDY_HELP_CACHE[1], 115.0, places=3)

                # Simulate generation advancing while probe is in flight: stale result must not overwrite cache.
                model_probe._CODEBUDDY_HELP_CACHE = None
                fresh_entry = (("newer",), 999.0, {"availableModels": [{"id": "new-model"}], "stale": False})

                def _raced_probe(_home: Path, **_kw: object) -> dict[str, object]:
                    model_probe._CODEBUDDY_HELP_CACHE_GEN += 1
                    model_probe._CODEBUDDY_HELP_CACHE = fresh_entry
                    return dict(stale_res)

                with (
                    mock.patch("trisession.model_probe.shutil.which", return_value=str(fake_exe)),
                    mock.patch("trisession.model_probe._probe_codebuddy", side_effect=_raced_probe),
                    mock.patch("trisession.model_probe.time.monotonic", return_value=200.0),
                ):
                    model_probe._probe_codebuddy_host_fallback(home)
                self.assertEqual(model_probe._CODEBUDDY_HELP_CACHE, fresh_entry)
            finally:
                model_probe._CODEBUDDY_HELP_CACHE = orig_cache
                model_probe._CODEBUDDY_HELP_CACHE_GEN = orig_gen

    def test_opencode_malformed_v10_body_falls_back_to_v4_and_huge_released_safe(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            _write_opencode_config(home, {"model": "opencode-go/m-base"})
            v4_body = json.dumps({
                "opencode-go": {
                    "models": {
                        "m-huge": {
                            "id": "m-huge",
                            "name": "Huge Timestamp",
                            "type": "chat",
                            "capabilities": {"tools": True},
                            "time": {"released": 10**400},
                        },
                        "m-normal": {
                            "id": "m-normal",
                            "name": "Normal Timestamp",
                            "type": "chat",
                            "capabilities": {"tools": True},
                            "time": {"released": 1770000000},
                        },
                        "m-bool": {
                            "id": "m-bool",
                            "name": "Bool Timestamp",
                            "type": "chat",
                            "capabilities": {"tools": True},
                            "time": {"released": True},
                        },
                    }
                }
            })
            _write_opencode_db(home, [
                ("models-dev:v4:catalog", json.dumps({"body": v4_body})),
                ("models-dev:v10:catalog", json.dumps({"body": [1234]})),
            ])
            cat = _opencode_catalog_reasoning(home, {"opencode-go"})
            self.assertIn("opencode-go", cat)
            self.assertIn("m-huge", cat["opencode-go"])
            self.assertIn("m-normal", cat["opencode-go"])

            res = _probe_opencode(home, [], False)
            ids = [m["id"] for m in res["availableModels"]]
            self.assertEqual(ids, [
                "opencode-go/m-base",
                "opencode-go/m-normal",
                "opencode-go/m-bool",
                "opencode-go/m-huge",
            ])
            self.assertIn("opencode_catalog", res["source"])

    def test_opencode_provider_whitelist_and_blacklist_filter_dynamic_catalog(self) -> None:
        v9_payload = [
            {
                "info": {"id": "opencode-go"},
                "models": [
                    {"id": "m1", "name": "Model 1", "type": "chat", "capabilities": {"tools": True}},
                    {"id": "m2", "name": "Model 2", "type": "chat", "capabilities": {"tools": True}},
                    {"id": "m3", "name": "Model 3", "type": "chat", "capabilities": {"tools": True}},
                ],
            }
        ]
        # Whitelist ["m1"] + blacklist ["m2"] keeps m1 and excludes m2, m3
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            _write_opencode_config(home, {
                "model": "opencode-go/m0",
                "provider": {
                    "opencode-go": {
                        "whitelist": ["m1"],
                        "blacklist": ["m2"],
                    }
                },
            })
            _write_opencode_db(home, [("models-dev:v9:catalog", _encode_v9_catalog(v9_payload))])
            res = _probe_opencode(home, [], False)
            ids = [m["id"] for m in res["availableModels"]]
            self.assertEqual(ids, ["opencode-go/m0", "opencode-go/m1"])
            self.assertNotIn("opencode-go/m2", ids)
            self.assertNotIn("opencode-go/m3", ids)

        # Qualified IDs in whitelist/blacklist also match
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            _write_opencode_config(home, {
                "model": "opencode-go/m0",
                "provider": {
                    "opencode-go": {
                        "whitelist": ["opencode-go/m1", "opencode-go/m2"],
                        "blacklist": ["opencode-go/m2"],
                    }
                },
            })
            _write_opencode_db(home, [("models-dev:v9:catalog", _encode_v9_catalog(v9_payload))])
            res = _probe_opencode(home, [], False)
            ids = [m["id"] for m in res["availableModels"]]
            self.assertEqual(ids, ["opencode-go/m0", "opencode-go/m1"])
            self.assertNotIn("opencode-go/m2", ids)

        # Neutral control: no whitelist/blacklist includes all dynamic catalog models
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            _write_opencode_config(home, {
                "model": "opencode-go/m0",
                "provider": {"opencode-go": {}},
            })
            _write_opencode_db(home, [("models-dev:v9:catalog", _encode_v9_catalog(v9_payload))])
            res = _probe_opencode(home, [], False)
            ids = [m["id"] for m in res["availableModels"]]
            self.assertEqual(ids, ["opencode-go/m0", "opencode-go/m1", "opencode-go/m2", "opencode-go/m3"])

    def test_opencode_provider_filter_preserves_internal_slashes_in_model_ids(self) -> None:
        v9_payload = [
            {
                "info": {"id": "p"},
                "models": [
                    {"id": "org/m", "name": "Org M", "type": "chat", "capabilities": {"tools": True}},
                    {"id": "other", "name": "Other", "type": "chat", "capabilities": {"tools": True}},
                ],
            }
        ]
        cases = (
            ({"whitelist": ["org/m"]}, ["p/org/m"], ["p/other"]),
            ({"whitelist": ["p/org/m"]}, ["p/org/m"], ["p/other"]),
            ({"blacklist": ["org/m"]}, ["p/other"], ["p/org/m"]),
            ({"blacklist": ["p/org/m"]}, ["p/other"], ["p/org/m"]),
        )
        for filter_cfg, expected_in, expected_out in cases:
            with self.subTest(filter_cfg=filter_cfg):
                with tempfile.TemporaryDirectory() as tmpdir:
                    home = Path(tmpdir)
                    _write_opencode_config(home, {
                        "model": "p/base",
                        "provider": {"p": dict(filter_cfg)},
                    })
                    _write_opencode_db(home, [("models-dev:v9:catalog", _encode_v9_catalog(v9_payload))])
                    res = _probe_opencode(home, [], False)
                    ids = [m["id"] for m in res["availableModels"]]
                    for mid in expected_in:
                        self.assertIn(mid, ids)
                    for mid in expected_out:
                        self.assertNotIn(mid, ids)


if __name__ == "__main__":
    unittest.main()
