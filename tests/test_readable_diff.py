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
        (self.repo / "big.py").write_text(("x = 'y'\n" * (readable_diff.MAX_BLOB_LINES + 1)), encoding="utf-8")
        _git(self.repo, "add", "big.py")
        _git(self.repo, "commit", "-m", "symlink and big")
        commit = _git(self.repo, "rev-parse", "HEAD")

        files, truncated = readable_diff.project_readable_diff(self.repo, base, commit)
        self.assertTrue(truncated)
        by_path = {f["path"]: f for f in files}
        self.assertTrue(by_path["link.py"]["truncated"])
        self.assertEqual(by_path["link.py"]["rows"], [])
        self.assertTrue(by_path["big.py"]["truncated"])
        self.assertEqual(by_path["big.py"]["additions"], readable_diff.MAX_BLOB_LINES + 1)
        self.assertTrue(by_path["big.py"]["unified"].endswith(readable_diff.TRUNCATED_LINE))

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

    def test_redacts_inline_json_object_and_array_secrets_without_leaking(self) -> None:
        line_plain = '{"credentials": {"user": "alice", "pass": "secret_obj_pass"}, "tokens": ["tok_alpha", "tok_beta"], "ok": 1}'
        line_escaped = '{"\\u0063redentials": {"nested": {"deep": "escaped_obj_val", "note": "a } b"}}, "auth_\\u0074oken": ["escaped_arr_val", "arr_2"], "public": "visible"}'
        line_nested_outer = '{"outer": {"api_key": "k_inner_secret", "tokens": ["t_inner_1", "t_inner_2"]}, "safe": "ok"}'

        for fn in (readable_diff.redact, readable_diff.redact_document):
            out_plain = fn(line_plain)
            for leak in ("alice", "secret_obj_pass", "tok_alpha", "tok_beta"):
                self.assertNotIn(leak, out_plain)
            self.assertIn("[SECRET_REDACTED]", out_plain)
            self.assertIn('"ok": 1', out_plain)

            out_escaped = fn(line_escaped)
            for leak in ("escaped_obj_val", "escaped_arr_val", "arr_2"):
                self.assertNotIn(leak, out_escaped)
            self.assertIn("[SECRET_REDACTED]", out_escaped)
            self.assertIn('"public": "visible"', out_escaped)

            out_nested = fn(line_nested_outer)
            for leak in ("k_inner_secret", "t_inner_1", "t_inner_2"):
                self.assertNotIn(leak, out_nested)
            self.assertIn('"safe": "ok"', out_nested)

        multiline_doc = '{"ok": 1, "credentials": {\n  "user": "a",\n  "pass": "multiline_inline_secret"\n}}\n'
        self.assertNotIn("multiline_inline_secret", readable_diff.redact_document(multiline_doc))

        (self.repo / "base.txt").write_text("init\n", encoding="utf-8")
        base = self._commit("base")
        (self.repo / "inline.json").write_text(line_plain + "\n" + line_escaped + "\n", encoding="utf-8")
        (self.repo / "mixed.py").write_text(f"CFG = '{line_plain}'\n", encoding="utf-8")
        (self.repo / "unclosed.json").write_text(
            '{"credentials": {"user": "a", "pass": "unclosed_secret_val"\n',
            encoding="utf-8",
        )
        commit = self._commit("inline json secrets")

        files, truncated = readable_diff.project_readable_diff(self.repo, base, commit)
        self.assertTrue(truncated)
        dumped = json.dumps(files, ensure_ascii=False)
        for leak in (
            "alice",
            "secret_obj_pass",
            "tok_alpha",
            "tok_beta",
            "escaped_obj_val",
            "escaped_arr_val",
            "arr_2",
            "unclosed_secret_val",
        ):
            self.assertNotIn(leak, dumped)
        self.assertIn("[SECRET_REDACTED]", dumped)
        by_path = {f["path"]: f for f in files}
        self.assertTrue(by_path["unclosed.json"]["truncated"])
        self.assertEqual(by_path["unclosed.json"]["unified"], "")
        self.assertEqual(by_path["unclosed.json"]["rows"], [])

    def test_redacts_yaml_same_indent_sequences_and_plain_multiline_scalars(self) -> None:
        same_indent_yaml = (
            "service: web\n"
            "tokens:\n"
            "- yaml_seq_secret_1\n"
            "- yaml_seq_secret_2\n"
            "credentials:\n"
            "- user: alice\n"
            "  pass: nested_seq_secret_3\n"
            "replicas: 3\n"
        )
        doc_seq = readable_diff.redact_document(same_indent_yaml)
        for leak in ("yaml_seq_secret_1", "yaml_seq_secret_2", "alice", "nested_seq_secret_3"):
            self.assertNotIn(leak, doc_seq)
        self.assertIn("service: web", doc_seq)
        self.assertIn("replicas: 3", doc_seq)

        plain_multiline_yaml = (
            "name: app\n"
            "password: first_line_secret\n"
            "  second_line_secret\n"
            "  third_line_secret\n"
            "token: \"quoted_line_1\n"
            "  quoted_line_2\"\n"
            "public: safe_val\n"
        )
        doc_plain = readable_diff.redact_document(plain_multiline_yaml)
        for leak in ("first_line_secret", "second_line_secret", "third_line_secret", "quoted_line_1", "quoted_line_2"):
            self.assertNotIn(leak, doc_plain)
        self.assertIn("name: app", doc_plain)
        self.assertIn("public: safe_val", doc_plain)

        (self.repo / "base.yml").write_text("service: web\n", encoding="utf-8")
        base = self._commit("base")
        (self.repo / "seq.yml").write_text(same_indent_yaml, encoding="utf-8")
        (self.repo / "plain.yml").write_text(plain_multiline_yaml, encoding="utf-8")
        commit = self._commit("yaml sequences and plain multiline")

        files, _ = readable_diff.project_readable_diff(self.repo, base, commit)
        dumped = json.dumps(files, ensure_ascii=False)
        for leak in (
            "yaml_seq_secret_1",
            "yaml_seq_secret_2",
            "nested_seq_secret_3",
            "first_line_secret",
            "second_line_secret",
            "third_line_secret",
            "quoted_line_1",
            "quoted_line_2",
        ):
            self.assertNotIn(leak, dumped)
        by_path = {f["path"]: f for f in files}
        self.assertFalse(by_path["seq.yml"]["truncated"])
        self.assertIn("replicas: 3", by_path["seq.yml"]["unified"])
        self.assertTrue(by_path["plain.yml"]["truncated"])

    def test_redacts_single_quoted_keys_with_hex_unicode_escapes(self) -> None:
        single_quoted = (
            "{'api_key': 'sq_secret_1', 'pass\\u0077ord': 'sq_secret_2', "
            "'sec\\x72et': 'sq_secret_3', 'it\\'s_token': 'sq_secret_4', 'public': 'visible'}\n"
        )
        for fn in (readable_diff.redact, readable_diff.redact_document):
            out = fn(single_quoted)
            for leak in ("sq_secret_1", "sq_secret_2", "sq_secret_3", "sq_secret_4"):
                self.assertNotIn(leak, out)
            self.assertIn("'public': 'visible'", out)

        _, ambig = readable_diff._decode_key_token("'pass\\u0077ord'")
        self.assertTrue(ambig)
        _, ambig_x = readable_diff._decode_key_token("'sec\\x72et'")
        self.assertTrue(ambig_x)

        (self.repo / "base.txt").write_text("init\n", encoding="utf-8")
        base = self._commit("base")
        (self.repo / "single_plain.py").write_text("CFG = {'api_key': 'sq_only', 'public': 'ok'}\n", encoding="utf-8")
        (self.repo / "single_esc.js").write_text(
            "const c = {'pass\\u0077ord': 'sq_u_leak', 'sec\\x72et': 'sq_x_leak', 'ok': 1};\n",
            encoding="utf-8",
        )
        (self.repo / "single_yaml.yml").write_text("'pass\\u0077ord': yml_u_leak\npublic: ok\n", encoding="utf-8")
        commit = self._commit("single quoted maps")

        files, truncated = readable_diff.project_readable_diff(self.repo, base, commit)
        self.assertTrue(truncated)
        dumped = json.dumps(files, ensure_ascii=False)
        for leak in ("sq_only", "sq_u_leak", "sq_x_leak", "yml_u_leak"):
            self.assertNotIn(leak, dumped)
        by_path = {f["path"]: f for f in files}
        self.assertFalse(by_path["single_plain.py"]["truncated"])
        self.assertTrue(by_path["single_esc.js"]["truncated"])
        self.assertTrue(by_path["single_yaml.yml"]["truncated"])

    def test_redacts_prefixed_triple_quotes_backtick_templates_and_js_keywords(self) -> None:
        py_prefixed = (
            'RAW_SECRET = r"""\n'
            'raw_triple_secret_1\n'
            'raw_triple_secret_2\n'
            '"""\n'
            "F_TOKEN = f'''fstring_secret_{1}'''\n"
            'RB_KEY = RB"""\n'
            'rb_secret_3\n'
            '"""\n'
            'FR_CREDENTIAL = fr"""fr_unclosed_secret\n'
        )
        doc_py = readable_diff.redact_document(py_prefixed)
        for leak in ("raw_triple_secret_1", "raw_triple_secret_2", "fstring_secret_", "rb_secret_3", "fr_unclosed_secret"):
            self.assertNotIn(leak, doc_py)

        js_templates = (
            "export const API_KEY = `single_backtick_secret with spaces`;\n"
            "let auth_token = `multi_backtick_line_1\n"
            "multi_backtick_line_2`;\n"
            "var password = 'var_secret';\n"
            "readonly client_secret = \"readonly_secret\";\n"
            "const public_name = 'safe_value';\n"
        )
        doc_js = readable_diff.redact_document(js_templates)
        for leak in (
            "single_backtick_secret",
            "multi_backtick_line_1",
            "multi_backtick_line_2",
            "var_secret",
            "readonly_secret",
        ):
            self.assertNotIn(leak, doc_js)
        self.assertIn("const public_name = 'safe_value';", doc_js)

        (self.repo / "base.ts").write_text("export const x = 1;\n", encoding="utf-8")
        base = self._commit("base")
        (self.repo / "closed_templates.ts").write_text(js_templates, encoding="utf-8")
        (self.repo / "closed_py.py").write_text(
            'RAW_SECRET = r"""\nraw_closed_1\n"""\nF_TOKEN = f\'\'\'f_closed_2\'\'\'\nPUBLIC = 1\n',
            encoding="utf-8",
        )
        (self.repo / "unclosed_backtick.ts").write_text(
            "export const SECRET_KEY = `unclosed_tpl_1\nunclosed_tpl_2\n",
            encoding="utf-8",
        )
        commit = self._commit("prefixed triple and backticks")

        files, truncated = readable_diff.project_readable_diff(self.repo, base, commit)
        self.assertTrue(truncated)
        dumped = json.dumps(files, ensure_ascii=False)
        for leak in (
            "single_backtick_secret",
            "multi_backtick_line_1",
            "multi_backtick_line_2",
            "var_secret",
            "readonly_secret",
            "raw_closed_1",
            "f_closed_2",
            "unclosed_tpl_1",
            "unclosed_tpl_2",
        ):
            self.assertNotIn(leak, dumped)
        by_path = {f["path"]: f for f in files}
        self.assertFalse(by_path["closed_templates.ts"]["truncated"])
        self.assertFalse(by_path["closed_py.py"]["truncated"])
        self.assertTrue(by_path["unclosed_backtick.ts"]["truncated"])

    def test_r3_p1_3_patch_url_userinfo_redaction_and_linear_perf(self) -> None:
        import time

        prefixes = ("", "+", "-", "+ ", "- ")
        fake_val = "FAKE_PASS_PLACEHOLDER_99"
        lines = [f"{p}https://fakeuser:{fake_val}@example.invalid/repo.git" for p in prefixes]
        lines.append(f"+postgres+asyncpg://fakeuser:{fake_val}@example.invalid:5432/appdb")
        patch_text = "\n".join(lines) + "\n"

        doc_out, ambig = readable_diff._redact_document_checked(patch_text, suffix=".patch")
        self.assertFalse(ambig)
        self.assertNotIn(fake_val, doc_out)
        self.assertEqual(doc_out.count("[SECRET_REDACTED]"), len(lines))

        seg_out = readable_diff.redact_secrets_only(patch_text)
        self.assertNotIn(fake_val, seg_out)
        self.assertEqual(seg_out.count("[SECRET_REDACTED]"), len(lines))

        # 200 KiB single line with URL-like characters must remain linear-time.
        long_line = "+https://fakeuser:" + fake_val + "@example.invalid/" + ("a" * 200_000)
        t0 = time.monotonic()
        long_out, long_ambig = readable_diff._redact_document_checked(long_line, suffix=".patch")
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertFalse(long_ambig)
        self.assertNotIn(fake_val, long_out)
        self.assertIn("[SECRET_REDACTED]", long_out)

        # Non-matching adversarial patterns must stay linear-time.
        for adv_pat in (
            "a://" * 40_000,
            ("a+b://" * 30_000) + "@",
            ("a+a+" * 20_000) + "://@",
            "a://u:p" * 30_000,
        ):
            t1 = time.monotonic()
            readable_diff._redact_document_checked(adv_pat, suffix=".patch")
            self.assertLess(time.monotonic() - t1, 2.0)

    def test_v083_python_control_flow_and_lowercase_key_not_ambiguous(self) -> None:
        py_sample = "\n".join([
            'if path == "/api/ops/credential-dialog":',
            '    pass',
            'elif reason == "missing_credentials":',
            '    pass',
            'if grant_type == "refresh_token":',
            '    pass',
            'if bare != b"core.bare\\ntrue\\0":',
            '    pass',
            'dedup_key = (',
            '    "a",',
            '    "b",',
            ')',
            'is_quoted_key = (',
            '    True',
            ')',
        ]) + "\n"
        out, ambig = readable_diff._redact_document_checked(py_sample, suffix=".py")
        self.assertFalse(ambig)
        self.assertNotIn("[SECRET_REDACTED]", out)

        # Uppercase *_KEY secrets and multiline assignments MUST still redact / fail-closed.
        upper_out, upper_ambig = readable_diff._redact_document_checked(
            'STRIPE_KEY = "sk_live_1234567890abcdef"\n', suffix=".py"
        )
        self.assertFalse(upper_ambig)
        self.assertNotIn("sk_live_1234567890abcdef", upper_out)
        self.assertIn("[SECRET_REDACTED]", upper_out)

        _, ml_ambig = readable_diff._redact_document_checked('API_KEY="part1\npart2"\n', suffix=".env")
        self.assertTrue(ml_ambig)

        # Real JSON / dict secrets MUST still redact or flag ambiguous.
        json_out, _ = readable_diff._redact_document_checked('{"credential": "my-secret-val"}', suffix=".py")
        self.assertNotIn("my-secret-val", json_out)
        self.assertIn("[SECRET_REDACTED]", json_out)

        _, dict_ambig = readable_diff._redact_document_checked('{\n    "api_key":\n        "my-secret-val"\n}', suffix=".py")
        self.assertNotIn("my-secret-val", _)
        self.assertIn("[SECRET_REDACTED]", _)
        self.assertFalse(dict_ambig)

        # Adversarial regression: .patch added lines, YAML explicit key, JS semicolon,
        # and non-uppercase / prefixed *_KEY secrets MUST still redact or flag ambiguous.
        leak_cases = (
            (".patch", '+"password": "my_super_secret_value"\n', "my_super_secret_value", False),
            (".patch", '+    "\\u0070assword": "my_super_secret_value"\n', "my_super_secret_value", False),
            (".patch", '+"api_key": "part1\n+part2"\n', "part1", True),
            (".yaml", '? "\\u0074oken": "my_super_secret_value"\n', "my_super_secret_value", False),
            (".js", 'const a = 1; "password": "part1\npart2"\n', "part1", True),
            (".env", "encryption_key=my_super_secret_value\n", "my_super_secret_value", False),
            (".env", "2FA_KEY=JBSWY3DPEHPK3PXP\n", "JBSWY3DPEHPK3PXP", False),
            (".py", 'signing_key = "my_super_secret_value"\n', "my_super_secret_value", False),
            (".py", 'Stripe_Key = "my_super_secret_value"\n', "my_super_secret_value", False),
            (".py", '_SIGNING_KEY = "my_super_secret_value"\n', "my_super_secret_value", False),
            (".js", 'const webhook_key = "wh_custom_secret_123";\n', "wh_custom_secret_123", False),
        )
        for sfx, sample, needle, want_amb in leak_cases:
            red, amb = readable_diff._redact_document_checked(sample, suffix=sfx)
            self.assertNotIn(needle, red, f"leaked in {sfx}: {sample!r}")
            if want_amb:
                self.assertTrue(amb, f"expected ambiguous in {sfx}: {sample!r}")

        # P1-1 config assignments MUST stay redacted (only Python lowercase *_key = ( tuple exempt).
        for sfx, sample in (
            (".ini", "GROUP_KEY=review_canary_123"),
            (".sh", "export PRIMARY_KEY=review_canary_123"),
            (".toml", 'CACHE_KEY = "review_canary_123"'),
            (".py", 'GROUP_KEY = "review_canary_123"'),
            (".py", 'dedup_key = "review_canary_123"'),
        ):
            red, _ = readable_diff._redact_document_checked(sample, suffix=sfx)
            self.assertNotIn("review_canary_123", red, f"leaked in {sfx}: {sample!r}")
            self.assertIn("[SECRET_REDACTED]", red, f"missing redaction in {sfx}: {sample!r}")

        # P2-1 single-line JSON scanning must stay linear (O(N)).
        import time

        big_json = "{" + ",".join(f'"k{i}":0' for i in range(2000)) + "}"
        t_json = time.monotonic()
        _, big_amb = readable_diff._redact_document_checked(big_json, suffix=".json")
        self.assertLess(time.monotonic() - t_json, 0.5)
        self.assertFalse(big_amb)

        # P1-3 comparison expression for non-secret tuple keys stays readable,
        # while password comparisons and spaced `= =secret` assignments stay redacted.
        cmp_out, cmp_amb = readable_diff._redact_document_checked("if dedup_key == (a, b):\n    pass", suffix=".py")
        self.assertEqual(cmp_out, "if dedup_key == (a, b):\n    pass")
        self.assertFalse(cmp_amb)

        cmp_tight, _ = readable_diff._redact_document_checked("if dedup_key==(a, b):\n    pass", suffix=".py")
        self.assertEqual(cmp_tight, "if dedup_key==(a, b):\n    pass")

        pw_cmp, _ = readable_diff._redact_document_checked("if password == 'supersecret':\n    pass", suffix=".py")
        self.assertNotIn("supersecret", pw_cmp)
        self.assertIn("[SECRET_REDACTED]", pw_cmp)

        spaced_eq, _ = readable_diff._redact_document_checked("dedup_key = =supersecret", suffix=".py")
        self.assertNotIn("supersecret", spaced_eq)
        self.assertIn("[SECRET_REDACTED]", spaced_eq)

        # Codex R2 P1-1: multiline paren wrapping a string / concatenated string / 1-elem string tuple
        # MUST redact & flag ambiguous; .ini `group_key==secret` MUST NOT hit Python `==` exemption.
        for bad_py in (
            'group_key = (\n    "review_canary_123"\n)\n',
            'group_key = (\n    "review_canary_123"\n    "part2"\n)\n',
            'group_key = (\n    "review_canary_123",\n)\n',
        ):
            b_out, b_amb = readable_diff._redact_document_checked(bad_py, suffix=".py")
            self.assertNotIn("review_canary_123", b_out, f"leaked in .py: {bad_py!r}")
            self.assertTrue(b_amb, f"expected ambiguous in .py: {bad_py!r}")

        ini_eq_out, _ = readable_diff._redact_document_checked("group_key==review_canary_123", suffix=".ini")
        self.assertNotIn("review_canary_123", ini_eq_out)
        self.assertIn("[SECRET_REDACTED]", ini_eq_out)

        # Positive controls: numeric 1-elem tuple, multi-elem tuple, and Python bool/compare stay readable.
        for good_py in (
            "dedup_key = (\n    1,\n)\n",
            'dedup_key = (\n    "a",\n    "b",\n)\n',
            "is_quoted_key = (\n    True\n)\n",
        ):
            g_out, g_amb = readable_diff._redact_document_checked(good_py, suffix=".py")
            self.assertFalse(g_amb, f"unexpected ambiguous: {good_py!r}")
            self.assertNotIn("[SECRET_REDACTED]", g_out, f"unexpected redaction: {good_py!r}")

        # R3 adversarial: nested containers, calls, f-strings, binops, unary not, compare, if-expr
        # inside Python multiline paren assignments MUST fail-closed (redacted + ambiguous).
        for nested_bad in (
            'group_key = (\n    ("review_canary_123",),\n)\n',
            'group_key = (\n    ["review_canary_123"],\n)\n',
            'group_key = (\n    {"review_canary_123"},\n)\n',
            'group_key = (\n    {"k": "review_canary_123"},\n)\n',
            'group_key = (\n    str("review_canary_123"),\n)\n',
            'group_key = (\n    "review_canary_123" if True else "x",\n)\n',
            'group_key = (\n    not "review_canary_123"\n)\n',
            'group_key = (\n    a == "review_canary_123"\n)\n',
            'group_key = (\n    f"review_canary_123",\n    "b",\n)\n',
            'group_key = (\n    "review_canary_123" + "x",\n    "b",\n)\n',
        ):
            n_out, n_amb = readable_diff._redact_document_checked(nested_bad, suffix=".py")
            self.assertNotIn("review_canary_123", n_out, f"leaked in nested .py: {nested_bad!r}")
            self.assertTrue(n_amb, f"expected ambiguous in nested .py: {nested_bad!r}")

        # TS/JS switch-case labels MUST NOT trigger ambiguous_redaction_denied or YAML block mode.
        ts_case1 = "case 'token_delta': {\n  x = 1;\n}\n"
        c1_out, c1_amb = readable_diff._redact_document_checked(ts_case1, suffix=".ts")
        self.assertFalse(c1_amb)
        self.assertEqual(c1_out, ts_case1)

        ts_case2 = "case 'invalid_credentials':\n  return null;\n"
        c2_out, c2_amb = readable_diff._redact_document_checked(ts_case2, suffix=".ts")
        self.assertFalse(c2_amb)
        self.assertEqual(c2_out, ts_case2)

        ts_case_secret = "case 'token_delta': { const api_key = \"REAL_SECRET_123\"; }\n"
        cs_out, cs_amb = readable_diff._redact_document_checked(ts_case_secret, suffix=".ts")
        self.assertFalse(cs_amb)
        self.assertNotIn("REAL_SECRET_123", cs_out)
        self.assertIn("[SECRET_REDACTED]", cs_out)

        # JSON / YAML MUST still redact sensitive values.
        j_out, _ = readable_diff._redact_document_checked('{"case": "ok", "token_delta": "REAL_SECRET_123"}', suffix=".json")
        self.assertNotIn("REAL_SECRET_123", j_out)
        self.assertIn("[SECRET_REDACTED]", j_out)
        y_out, _ = readable_diff._redact_document_checked("case_token: REAL_SECRET_123\n", suffix=".yaml")
        self.assertNotIn("REAL_SECRET_123", y_out)
        self.assertIn("[SECRET_REDACTED]", y_out)


if __name__ == "__main__":
    unittest.main()
