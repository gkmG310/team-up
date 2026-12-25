"""Offline unit tests for Team Up Open Worker Protocol v1.0."""
from __future__ import annotations

import json
from pathlib import Path
import stat
import sys
import tempfile
import types
import unittest
from unittest import mock

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from teamupd import worker_protocol as wp
from teamupd.worker_protocol import (
    BUILTIN_PULL_WORKERS,
    CORE_PULL_TOOLS,
    RESERVED_PUSH_ROLES,
    SUPPORTED_TRANSPORTS,
    WORKER_PROTOCOL_VERSION,
    WORKSPACE_SANDBOX_TOOLS,
    export_worker_protocol_spec,
    load_custom_pull_workers,
    validate_worker_manifest,
)


class TestWorkerProtocol(unittest.TestCase):
    def test_protocol_constants(self) -> None:
        self.assertEqual(WORKER_PROTOCOL_VERSION, "1.0")
        self.assertEqual(SUPPORTED_TRANSPORTS, ("mcp_stdio", "mcp_remote"))
        self.assertEqual(BUILTIN_PULL_WORKERS, ("kimiwork", "geminiweb"))
        self.assertEqual(
            RESERVED_PUSH_ROLES,
            frozenset(("codex", "antigravity", "kimicode", "opencode", "dsh", "zcode", "gemini", "codebuddy")),
        )
        self.assertNotIn("claude", RESERVED_PUSH_ROLES)
        self.assertEqual(len(CORE_PULL_TOOLS), 5)
        self.assertEqual(len(WORKSPACE_SANDBOX_TOOLS), 5)
        self.assertIn("teamup_read_files_batch", WORKSPACE_SANDBOX_TOOLS)
        self.assertIn("teamup_edit_file", WORKSPACE_SANDBOX_TOOLS)

    def test_validate_worker_manifest_valid_cases(self) -> None:
        norm = validate_worker_manifest(
            {
                "role": "custom_agent-01",
                "transport": "mcp_remote",
                "maxConcurrency": 3,
                "displayName": "  Community Web Agent " + ("A" * 60),
                "supportsCodeWorktree": True,
                "homepageUrl": "https://agents.example.com/worker",
            }
        )
        self.assertEqual(norm["role"], "custom_agent-01")
        self.assertEqual(norm["transport"], "mcp_remote")
        self.assertEqual(norm["maxConcurrency"], 3)
        self.assertLessEqual(len(norm["displayName"]), 48)
        self.assertTrue(norm["supportsCodeWorktree"])
        self.assertEqual(norm["homepageUrl"], "https://agents.example.com/worker")

        minimal = validate_worker_manifest(
            {
                "role": "local_bot",
                "transport": "mcp_stdio",
                "maxConcurrency": 1,
                "displayName": "Local Bot",
                "supportsCodeWorktree": False,
            }
        )
        self.assertEqual(minimal["role"], "local_bot")
        self.assertFalse(minimal["supportsCodeWorktree"])
        self.assertNotIn("homepageUrl", minimal)

    def test_validate_worker_manifest_rejections(self) -> None:
        # Reserved push roles rejected
        for reserved in ("codex", "kimicode", "gemini", "codebuddy"):
            with self.assertRaises(ValueError):
                validate_worker_manifest(
                    {
                        "role": reserved,
                        "transport": "mcp_stdio",
                        "maxConcurrency": 1,
                        "displayName": reserved,
                        "supportsCodeWorktree": True,
                    }
                )

        # Bad role syntax
        for bad_role in ("", "A", "UpperRole", "1digit", "bad space", "a" * 33):
            with self.assertRaises(ValueError):
                validate_worker_manifest(
                    {
                        "role": bad_role,
                        "transport": "mcp_stdio",
                        "maxConcurrency": 1,
                        "displayName": "Bad",
                        "supportsCodeWorktree": True,
                    }
                )

        # Invalid transport
        with self.assertRaises(ValueError):
            validate_worker_manifest(
                {
                    "role": "my_worker",
                    "transport": "websocket",
                    "maxConcurrency": 1,
                    "displayName": "My Worker",
                    "supportsCodeWorktree": True,
                }
            )

        # maxConcurrency rejects bool and out-of-range
        for bad_conc in (True, False, 0, 5, -1, "2"):
            with self.assertRaises(ValueError):
                validate_worker_manifest(
                    {
                        "role": "my_worker",
                        "transport": "mcp_stdio",
                        "maxConcurrency": bad_conc,
                        "displayName": "My Worker",
                        "supportsCodeWorktree": True,
                    }
                )

        # Control chars in displayName rejected
        with self.assertRaises(ValueError):
            validate_worker_manifest(
                {
                    "role": "my_worker",
                    "transport": "mcp_stdio",
                    "maxConcurrency": 1,
                    "displayName": "My\nWorker",
                    "supportsCodeWorktree": True,
                }
            )

        # Non-bool supportsCodeWorktree rejected
        with self.assertRaises(ValueError):
            validate_worker_manifest(
                {
                    "role": "my_worker",
                    "transport": "mcp_stdio",
                    "maxConcurrency": 1,
                    "displayName": "My Worker",
                    "supportsCodeWorktree": 1,
                }
            )

        # Non-HTTPS, javascript:, and private/local homepageUrl rejected
        for bad_url in (
            "http://example.com",
            "javascript:alert(1)",
            "https://localhost/app",
            "https://127.0.0.1/app",
            "https://192.168.1.10/app",
            "https://10.0.0.1/app",
            "https://myhost.local/app",
            "https://example.com/" + ("a" * 520),
            "https://example.com:99999/app",
            "https://example.com:0/app",
            "https://example.com:abc/app",
            "https://127.1/app",
            "https://0177.0.0.1/app",
            "https://10.1/app",
            "https://169.254.43518/app",
            "https://0x7f.0.0.1/app",
            "https://2130706433.1/app",
            "https://bad_host.example.com/app",
            "https://-bad.example.com/app",
            "https://bad-.example.com/app",
            "https://user:pass@example.com/app",
        ):
            with self.assertRaises(ValueError):
                validate_worker_manifest(
                    {
                        "role": "my_worker",
                        "transport": "mcp_remote",
                        "maxConcurrency": 1,
                        "displayName": "My Worker",
                        "supportsCodeWorktree": True,
                        "homepageUrl": bad_url,
                    }
                )

    def test_load_custom_pull_workers_valid_and_fault_tolerant(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "does_not_exist.json"
            workers, warnings = load_custom_pull_workers(missing)
            self.assertEqual(workers, {})
            self.assertEqual(warnings, [])

            cfg_path = Path(tmpdir) / "hosts.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "pullWorkers": {
                            "my_desktop": {
                                "displayName": "My Desktop",
                                "transport": "mcp_stdio",
                                "maxConcurrency": 2,
                                "supportsCodeWorktree": True,
                                "homepageUrl": "https://example.com/desktop",
                            },
                            "bad_reserved": {
                                "role": "codex",
                                "displayName": "Fake Codex",
                                "transport": "mcp_stdio",
                                "maxConcurrency": 1,
                                "supportsCodeWorktree": True,
                            },
                            "geminiweb": {
                                "displayName": "Shadow Builtin",
                                "transport": "mcp_remote",
                                "maxConcurrency": 4,
                                "supportsCodeWorktree": True,
                            },
                            "bad_url_worker": {
                                "displayName": "Bad URL",
                                "transport": "mcp_remote",
                                "maxConcurrency": 1,
                                "supportsCodeWorktree": True,
                                "homepageUrl": "http://insecure.example.com",
                            },
                            "not_an_object": "invalid",
                        }
                    }
                ),
                encoding="utf-8",
            )

            workers, warnings = load_custom_pull_workers(cfg_path)
            self.assertEqual(list(workers.keys()), ["my_desktop"])
            self.assertEqual(workers["my_desktop"]["maxConcurrency"], 2)
            self.assertEqual(len(warnings), 4)

            # Oversized (> 128 KiB) rejected safely
            big_path = Path(tmpdir) / "big_hosts.json"
            big_path.write_bytes(b" " * (128 * 1024 + 10))
            big_workers, big_warnings = load_custom_pull_workers(big_path)
            self.assertEqual(big_workers, {})
            self.assertTrue(big_warnings)

    def test_load_custom_pull_workers_path_security_and_darwin_ancestors(self) -> None:
        workers, warnings = load_custom_pull_workers(Path(r"\\server\share\hosts.json"))
        self.assertEqual(workers, {})
        self.assertTrue(warnings)

        root_lnk = types.SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_uid=0, st_file_attributes=0)
        with mock.patch.object(wp.sys, "platform", "darwin"):
            with mock.patch.object(wp.os, "lstat", return_value=root_lnk):
                self.assertFalse(wp._is_symlink_or_reparse_point(Path("/var"), allow_darwin_os_ancestor=True))
                self.assertFalse(wp._is_symlink_or_reparse_point(Path("/tmp"), allow_darwin_os_ancestor=True))
                self.assertFalse(wp._is_symlink_or_reparse_point(Path("/etc"), allow_darwin_os_ancestor=True))
                self.assertTrue(wp._is_symlink_or_reparse_point(Path("/var"), allow_darwin_os_ancestor=False))

    def test_export_worker_protocol_spec_complete(self) -> None:
        spec = export_worker_protocol_spec()
        serialized = json.dumps(spec, ensure_ascii=False)
        self.assertTrue(serialized)
        self.assertEqual(spec["protocolVersion"], "1.0")
        self.assertIn("mcp_stdio", spec["transports"])
        self.assertIn("mcp_remote", spec["transports"])
        all_tools = spec["tools"]["all"]
        self.assertEqual(len(all_tools), 10)
        for tool in (*CORE_PULL_TOOLS, *WORKSPACE_SANDBOX_TOOLS):
            self.assertIn(tool, all_tools)
        self.assertIn("states", spec["leaseLifecycle"])
        self.assertIn("failureCodes", spec["leaseLifecycle"])
        self.assertGreaterEqual(len(spec["securityRedlines"]), 4)

    def test_docs_sections_and_pure_lf(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        doc_path = repo_root / "docs" / "WORKER-PROTOCOL.md"
        self.assertTrue(doc_path.is_file())
        doc_text = doc_path.read_text(encoding="utf-8")
        for needle in (
            "Team Up Open Worker Protocol v1.0",
            "mcp_stdio",
            "mcp_remote",
            "OAuth 2.0 PKCE",
            "Docker",
            "pullWorkers",
            "hosts.json",
            *CORE_PULL_TOOLS,
            *WORKSPACE_SANDBOX_TOOLS,
        ):
            self.assertIn(needle, doc_text)

        for rel in (
            "src/teamupd/worker_protocol.py",
            "docs/WORKER-PROTOCOL.md",
            "tests/test_v090_worker_protocol.py",
        ):
            raw = (repo_root / rel).read_bytes()
            self.assertNotIn(b"\r\n", raw, f"{rel} must use pure LF line endings")


if __name__ == "__main__":
    unittest.main()
