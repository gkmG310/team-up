from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from trisession import readable_diff


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


class ReadableDiffTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        _git(self.repo, "init")
        _git(self.repo, "config", "user.name", "Test")
        _git(self.repo, "config", "user.email", "test@example.com")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _commit(self, msg: str) -> str:
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", msg)
        return _git(self.repo, "rev-parse", "HEAD")

    def test_redacts_filename_pem_multiline_escaped_quotes_and_dsn(self) -> None:
        secret_file = self.repo / "src" / "sk-live-secret999999999999.py"
        secret_file.parent.mkdir(parents=True, exist_ok=True)
        (self.repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        base = self._commit("base")

        secret_file.write_text(
            'KEY_ESCAPED = "abc\\"sk-1234567890abcdef\\""\n'
            'DSN = """\n'
            "postgres://admin:supersecret@db.internal:5432/app\n"
            '"""\n'
            "PEM = '''\n"
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEowIBAAKCAQEA1234567890abcdef1234567890abcdef\n"
            "line2_body_secret_payload_here\n"
            "-----END RSA PRIVATE KEY-----\n"
            "'''\n",
            encoding="utf-8",
        )
        (self.repo / "src" / "config.json").write_text(
            '{"api_key": "ghp_1234567890abcdef123456", "pass\\u0077ord": "hunter2_secret", "ok": 1}\n',
            encoding="utf-8",
        )
        (self.repo / "src" / "secrets.yml").write_text(
            "service: app\n"
            "api_key: |\n"
            "  yaml_block_secret_line_1\n"
            "  yaml_block_secret_line_2\n"
            "password: >-\n"
            "  yaml_folded_secret_line_3\n"
            "replicas: 2\n",
            encoding="utf-8",
        )
        commit = self._commit("add secrets")

        files, truncated = readable_diff.project_readable_diff(self.repo, base, commit)
        self.assertFalse(truncated)
        dumped = json.dumps(files, ensure_ascii=False)
        for leak in (
            "sk-live-secret999999999999",
            "sk-1234567890abcdef",
            "supersecret",
            "MIIEowIBAAKCAQEA",
            "line2_body_secret_payload_here",
            "ghp_1234567890abcdef123456",
            "hunter2_secret",
            "yaml_block_secret_line_1",
            "yaml_block_secret_line_2",
            "yaml_folded_secret_line_3",
            "BEGIN RSA PRIVATE KEY",
        ):
            self.assertNotIn(leak, dumped)
        self.assertIn("[SECRET_REDACTED]", dumped)
        self.assertEqual(
            [f["path"] for f in files],
            ["src/config.json", "src/secrets.yml", "src/[SECRET_REDACTED].py"],
        )

    def test_unclosed_multiline_and_ambiguous_inputs_fail_closed_to_metadata_only(self) -> None:
        (self.repo / "clean.py").write_text("x = 1\n", encoding="utf-8")
        base = self._commit("base")

        (self.repo / "unclosed_multiline.py").write_text(
            'SECRET = """\n'
            "raw_unclosed_secret_line_1\n"
            "raw_unclosed_secret_line_2\n",
            encoding="utf-8",
        )
        (self.repo / "unclosed_pem.py").write_text(
            "-----BEGIN PRIVATE KEY-----\n"
            "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC12345\n"
            "tail_line_must_also_redact\n",
            encoding="utf-8",
        )
        commit = self._commit("ambiguous secrets")

        files, truncated = readable_diff.project_readable_diff(self.repo, base, commit)
        self.assertTrue(truncated)
        by_path = {f["path"]: f for f in files}
        for name in ("unclosed_multiline.py", "unclosed_pem.py"):
            self.assertTrue(by_path[name]["truncated"])
            self.assertEqual(by_path[name]["unified"], "")
            self.assertEqual(by_path[name]["rows"], [])

        dumped = json.dumps(files, ensure_ascii=False)
        self.assertNotIn("raw_unclosed_secret_line_1", dumped)
        self.assertNotIn("tail_line_must_also_redact", dumped)

        doc_masked = readable_diff.redact_document(
            'SECRET = """\nraw_unclosed_secret_line_1\nraw_unclosed_secret_line_2\n'
        )
        self.assertNotIn("raw_unclosed_secret_line_1", doc_masked)
        self.assertNotIn("raw_unclosed_secret_line_2", doc_masked)

    def test_line_numbers_preserve_on_pem_crop_and_plus_minus_lines(self) -> None:
        lines = [f"line_{i} = {i}" for i in range(1, 20)]
        lines[2] = "-----BEGIN PRIVATE KEY-----"
        lines[3] = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC9999"
        lines[4] = "body_fragment_only"
        lines[5] = "-----END PRIVATE KEY-----"
        target = self.repo / "main.py"
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        base = self._commit("base")

        lines[14] = "++counter_var"
        lines[15] = "--decrement_var"
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        commit = self._commit("modify far below pem")

        files, truncated = readable_diff.project_readable_diff(self.repo, base, commit)
        self.assertFalse(truncated)
        self.assertEqual(len(files), 1)
        rows = files[0]["rows"]
        new_nums = [r["newNumber"] for r in rows if r["newText"] == "++counter_var"]
        self.assertEqual(new_nums, [15])
        old_nums = [r["oldNumber"] for r in rows if r["oldText"] == "line_16 = 16"]
        self.assertEqual(old_nums, [16])

    def test_safe_path_rejects_traversal_and_git_dir(self) -> None:
        for bad in ("", "../x.py", "a/../b.py", ".git/config", "a\\b.py", "C:a.py", "a/\x00b"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    readable_diff.safe_path(bad)

    def test_symlink_and_oversized_payload_degrade_within_budget(self) -> None:
        (self.repo / "ok.py").write_text("a = 1\n", encoding="utf-8")
        base = self._commit("base")

        # Simulate a git tree symlink entry (mode 120000) directly in git index.
        blob_oid = _git(self.repo, "hash-object", "-w", "--stdin") if False else subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=self.repo,
            input="/etc/passwd",
            text=True,
            check=True,
            capture_output=True,
        ).stdout.strip()
        _git(self.repo, "update-index", "--add", "--cacheinfo", f"120000,{blob_oid},link.py")
        (self.repo / "big.py").write_text(("x = 'y'\n" * 600), encoding="utf-8")
        _git(self.repo, "add", "big.py")
        _git(self.repo, "commit", "-m", "symlink and big")
        commit = _git(self.repo, "rev-parse", "HEAD")

        files, truncated = readable_diff.project_readable_diff(self.repo, base, commit)
        self.assertTrue(truncated)
        by_path = {f["path"]: f for f in files}
        self.assertTrue(by_path["link.py"]["truncated"])
        self.assertEqual(by_path["link.py"]["rows"], [])
        self.assertTrue(by_path["big.py"]["truncated"])

    def test_total_json_envelope_stays_under_max_diff_bytes(self) -> None:
        (self.repo / "init.py").write_text("x = 0\n", encoding="utf-8")
        base = self._commit("base")
        for idx in range(12):
            body = "\n".join(f"var_{idx}_{j} = '{'z' * 80}'" for j in range(130)) + "\n"
            (self.repo / f"f{idx:02d}.py").write_text(body, encoding="utf-8")
        commit = self._commit("many big files")

        files, truncated = readable_diff.project_readable_diff(self.repo, base, commit)
        self.assertTrue(truncated)
        total_bytes = len(
            json.dumps({"files": files, "truncated": truncated}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        self.assertLessEqual(total_bytes, readable_diff.MAX_DIFF_BYTES)

        # Verify exact budget when truncated=False ({"truncated":false} is 1 byte longer than true).
        (self.repo / "small.py").write_text("x = 1\n", encoding="utf-8")
        b2 = self._commit("small base")
        (self.repo / "small.py").write_text("x = 2\n", encoding="utf-8")
        c2 = self._commit("small change")
        files2, trunc2 = readable_diff.project_readable_diff(self.repo, b2, c2)
        self.assertFalse(trunc2)
        self.assertLessEqual(
            len(json.dumps({"files": files2, "truncated": trunc2}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")),
            readable_diff.MAX_DIFF_BYTES,
        )


if __name__ == "__main__":
    unittest.main()
