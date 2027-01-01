from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from teamupd.runtime import LocalWorktreeRuntime, _run_git
from trisession.readable_diff import redact, redact_document, redact_secrets_only


LLM_TOKEN_METRIC_KEYS = (
    "tokens", "input_tokens", "output_tokens", "total_tokens", "thinking_tokens",
    "reasoning_tokens", "cached_tokens", "cached_input_tokens",
    "cache_read_tokens", "cache_write_tokens", "cache_read_input_tokens",
    "cache_creation_input_tokens", "prompt_tokens", "completion_tokens",
    "inputTokens", "outputTokens", "totalTokens", "cacheReadTokens",
    "cacheWriteTokens", "cacheReadInputTokens", "cacheCreationInputTokens",
    "maxOutputTokens", "token_count", "tokenCount",
)


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True)
    _run_git(path, "init", "-b", "main")
    (path / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
    _run_git(path, "add", ".")
    _run_git(path, "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-m", "init")
    return _run_git(path, "rev-parse", "HEAD").stdout.strip()


class LlmTokenMetricRedactionTests(unittest.TestCase):
    def test_metric_fields_and_usage_objects_survive_all_redactors(self) -> None:
        opencode_tokens = {
            "total": 1250,
            "input": 200,
            "output": 150,
            "reasoning": 50,
            "cache": {"read": 800, "write": 50},
        }
        openai_tokens = {
            "prompt_tokens": 120,
            "completion_tokens": 45,
            "total_tokens": 165,
            "prompt_tokens_details": {"cached_tokens": 80},
            "completion_tokens_details": {"reasoning_tokens": 10},
        }
        event = {
            "type": "step_finish",
            "part": {
                "id": "prt-1",
                "cost": 0.0025,
                "tokens": opencode_tokens,
            },
            "usage": {
                **{key: 100 + idx for idx, key in enumerate(LLM_TOKEN_METRIC_KEYS)},
                "tokens": openai_tokens,
                "total_tokens": None,
            },
        }
        encoded = json.dumps(event)
        for fn in (redact, redact_document, redact_secrets_only):
            with self.subTest(fn=fn.__name__):
                self.assertEqual(fn(encoded), encoded)

        for key in LLM_TOKEN_METRIC_KEYS:
            for line in (f'"{key}": 1234', f"'{key}': 1234", f"{key}=1234", f"{key}: 1234", f'"{key}": null'):
                for fn in (redact, redact_document, redact_secrets_only):
                    with self.subTest(fn=fn.__name__, line=line):
                        out = fn(line)
                        self.assertEqual(out, line)
                        self.assertNotIn("[SECRET_REDACTED]", out)

        metrics = {key: 1000 + idx for idx, key in enumerate(LLM_TOKEN_METRIC_KEYS)}
        metrics_json = json.dumps(metrics)
        for fn in (redact, redact_document, redact_secrets_only):
            self.assertEqual(fn(metrics_json), metrics_json)

    def test_credential_fields_and_secret_patterns_stay_redacted(self) -> None:
        credential_keys = (
            "token", "access_token", "refresh_token", "api_token", "auth_token",
            "bearer_token", "oauth_token", "id_token", "session_token", "csrf_token",
        )
        for key in credential_keys:
            for line in (
                f'"{key}": "credential-secret-value"',
                f'"{key}": 123456789',
                f"{key}=credential-secret-value",
            ):
                for fn in (redact, redact_document, redact_secrets_only):
                    with self.subTest(fn=fn.__name__, line=line):
                        out = fn(line)
                        self.assertNotIn("credential-secret-value", out)
                        self.assertNotIn("123456789", out)
                        self.assertIn("[SECRET_REDACTED]", out)

        unsafe_metric_lines = (
            '{"input_tokens": "1234"}',
            '{"tokens": ["tok_alpha", "tok_beta"]}',
            '{"tokens": "sk-live-1234567890abcdef"}',
            '{"tokens": {"api_key": "sk-live-1234567890abcdef"}}',
            '{"tokens": {"input_tokens": 10, "access_token": "credential-secret-value"}}',
        )
        for line in unsafe_metric_lines:
            for fn in (redact, redact_document, redact_secrets_only):
                with self.subTest(fn=fn.__name__, line=line):
                    out = fn(line)
                    self.assertNotIn("1234", out)
                    self.assertNotIn("tok_alpha", out)
                    self.assertNotIn("tok_beta", out)
                    self.assertNotIn("sk-live-1234567890abcdef", out)
                    self.assertNotIn("credential-secret-value", out)
                    self.assertIn("[SECRET_REDACTED]", out)

        secret_text = (
            "sk-live-1234567890abcdef\n"
            "ghp_1234567890abcdef123456\n"
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.signature_abcdef123456\n"
            "Authorization: Bearer abcdef1234567890\n"
            "-----BEGIN PRIVATE KEY-----\n"
            "private-key-body-that-must-not-leak\n"
            "-----END PRIVATE KEY-----\n"
        )
        for fn in (redact_document, redact_secrets_only):
            out = fn(secret_text)
            for secret in (
                "sk-live-1234567890abcdef",
                "ghp_1234567890abcdef123456",
                "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.signature_abcdef123456",
                "abcdef1234567890",
                "private-key-body-that-must-not-leak",
            ):
                self.assertNotIn(secret, out)
            self.assertIn("[SECRET_REDACTED]", out)


class WorktreeParentCleanupTests(unittest.TestCase):
    def test_cleanup_removes_empty_card_and_task_parents_but_not_worktrees_root(self) -> None:
        runtime = LocalWorktreeRuntime()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_repo(repo)
            worktrees_root = root / "data" / "worktrees"
            worktree = worktrees_root / "TASK-GC" / "card1" / "a1-b34c6c"
            handle = runtime.prepare_worktree(repo, base, worktree, "teamup/task-gc/card1/a1")
            self.assertTrue(worktree.is_dir())
            self.assertTrue((worktrees_root / "TASK-GC" / "card1").is_dir())

            runtime.cleanup_worktree(handle)

            self.assertFalse(worktree.exists())
            self.assertFalse((worktrees_root / "TASK-GC" / "card1").exists())
            self.assertFalse((worktrees_root / "TASK-GC").exists())
            self.assertTrue(worktrees_root.is_dir())

    def test_cleanup_keeps_non_empty_parent_dirs_and_siblings(self) -> None:
        runtime = LocalWorktreeRuntime()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_repo(repo)
            worktrees_root = root / "data" / "worktrees"
            card_dir = worktrees_root / "TASK-MULTI" / "card1"
            wt1 = card_dir / "a1"
            wt2 = card_dir / "a2"
            handle1 = runtime.prepare_worktree(repo, base, wt1, "teamup/task-multi/card1/a1")
            handle2 = runtime.prepare_worktree(repo, base, wt2, "teamup/task-multi/card1/a2")

            runtime.cleanup_worktree(handle1)
            self.assertFalse(wt1.exists())
            self.assertTrue(card_dir.is_dir())
            self.assertTrue(wt2.is_dir())
            self.assertTrue((worktrees_root / "TASK-MULTI").is_dir())

            runtime.cleanup_worktree(handle2)
            self.assertFalse(wt2.exists())
            self.assertFalse(card_dir.exists())
            self.assertFalse((worktrees_root / "TASK-MULTI").exists())
            self.assertTrue(worktrees_root.is_dir())

            kept_root = worktrees_root / "TASK-KEEP"
            kept_wt = kept_root / "card1" / "a1"
            kept_handle = runtime.prepare_worktree(repo, base, kept_wt, "teamup/task-keep/card1/a1")
            keep_file = kept_root / "keep.txt"
            keep_file.write_text("KEEP\n", encoding="utf-8")
            runtime.cleanup_worktree(kept_handle)
            self.assertFalse(kept_wt.exists())
            self.assertFalse((kept_root / "card1").exists())
            self.assertTrue(kept_root.is_dir())
            self.assertEqual(keep_file.read_text(encoding="utf-8"), "KEEP\n")
            self.assertTrue(worktrees_root.is_dir())

    def test_cleanup_never_deletes_parents_outside_worktrees_layout(self) -> None:
        runtime = LocalWorktreeRuntime()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            base = _init_repo(repo)
            worktree = root / "scratch" / "task" / "card" / "a1"
            handle = runtime.prepare_worktree(repo, base, worktree, "teamup/scratch/a1")

            runtime.cleanup_worktree(handle)

            self.assertFalse(worktree.exists())
            self.assertTrue((root / "scratch" / "task" / "card").is_dir())
            self.assertTrue((root / "scratch" / "task").is_dir())
            self.assertTrue((root / "scratch").is_dir())

            worktrees_root = root / "worktrees"
            direct_wt = worktrees_root / "a1"
            direct_handle = runtime.prepare_worktree(repo, base, direct_wt, "teamup/direct/a1")
            runtime.cleanup_worktree(direct_handle)
            self.assertFalse(direct_wt.exists())
            self.assertTrue(worktrees_root.is_dir())

            # Configured worktrees_root must reject cleanup of any directory outside it
            cfg_runtime = LocalWorktreeRuntime(worktrees_root=root / "configured" / "worktrees")
            outside_wt = root / "other" / "worktrees" / "TASK-OUTSIDE" / "card1" / "a1"
            outside_handle = cfg_runtime.prepare_worktree(repo, base, outside_wt, "teamup/outside/a1")
            cfg_runtime.cleanup_worktree(outside_handle)
            self.assertFalse(outside_wt.exists())
            self.assertTrue((root / "other" / "worktrees" / "TASK-OUTSIDE" / "card1").is_dir())

    def test_usage_object_rejects_arbitrary_strings_and_duplicate_keys(self) -> None:
        from trisession.readable_diff import redact_secrets_only

        # Arbitrary string inside usage object must be redacted
        s_str = '{"tokens": {"note": "synthetic-secret-value-12345"}}'
        out_str = redact_secrets_only(s_str)
        self.assertNotIn("synthetic-secret-value-12345", out_str)
        self.assertIn("[SECRET_REDACTED]", out_str)

        # Duplicate key hiding sensitive subtree must be redacted
        s_dup = '{"tokens": {"details": {"access_token": "dup-secret-999"}, "details": {"input": 1}}}'
        out_dup = redact_secrets_only(s_dup)
        self.assertNotIn("dup-secret-999", out_dup)
        self.assertIn("[SECRET_REDACTED]", out_dup)

        # Multi-line JSON and YAML `tokens` blocks containing secrets must be redacted
        ml_json = '{\n  "tokens": {\n    "note": "multiline-json-secret-abc"\n  }\n}'
        out_ml_json = redact_secrets_only(ml_json)
        self.assertNotIn("multiline-json-secret-abc", out_ml_json)
        self.assertIn("[SECRET_REDACTED]", out_ml_json)

        ml_yaml = "tokens:\n  note: multiline-yaml-secret-xyz\nother: ok"
        out_ml_yaml = redact_secrets_only(ml_yaml)
        self.assertNotIn("multiline-yaml-secret-xyz", out_ml_yaml)
        self.assertIn("other: ok", out_ml_yaml)


if __name__ == "__main__":
    unittest.main()
