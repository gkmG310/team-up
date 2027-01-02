"""Pluggable RuntimeAdapter + LocalWorktreeRuntime (A-grade default) & MicroVM stub.

Hardened against every adversarial audit finding:
- Unidirectional `exclusive_paths` containment (never matches parent dir to child file).
- Resets worker-created git commits & pre-staged `git add -f` files back to base before scope check.
- Rejects symlinks/NTFS reparse points inside changed files; preserves dotfiles (no `.lstrip("./")`).
- Inherits upstream `dependsOn` passed commits into downstream worktrees cleanly.
- Windows `.cmd`/`.bat` tool wrapping + safe allowlist + `cwd` containment + live cancellation in `run_verification`.
- Binary-safe, lock-protected, `--check`-preflighted atomic `merge_commits` + nonce-isolated `export_bundle`.
"""
from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Protocol
import uuid

from trisession.dispatch_spec import normalize_exclusive_path
from trisession.headless_job import JobLaunchUnstarted, run_headless_process
from trisession.readable_diff import redact_secrets_only
from trisession.repo_map import build_repo_map_base, build_repo_map_base_from_paths, build_repo_map_focus

from .env_sync import strip_parent_agent_session_env, windows_no_window_kwargs

ALLOWED_VERIFY_EXECUTABLES = frozenset((
    "python", "python.exe", "python3", "pytest", "pytest.exe",
    "node", "node.exe", "npm", "npm.cmd", "pnpm", "pnpm.cmd", "yarn", "yarn.cmd",
    "npx", "npx.cmd", "tsc", "tsc.cmd", "vite", "vite.cmd",
    "vitest", "vitest.cmd", "jest", "jest.cmd",
    "ruff", "ruff.exe", "mypy", "mypy.exe", "flake8", "flake8.exe",
    "cargo", "cargo.exe", "go", "go.exe", "git", "git.exe",
))

_DISALLOWED_SHELL_TOKENS = frozenset(("&&", "||", ";", "|", ">", ">>", "<", "&"))
_EMBEDDED_SHELL_CHARS = ("&&", "||", "&", "|", ";", ">", "<", "`", "\n", "\r", "\x00")
_CMD_WRAPPER_FORBIDDEN = ("&", "|", ";", ">", "<", "%", "^", "`", "\n", "\r", "\x00")


def _count_text_file_lines_bounded(
    fp: Path,
    *,
    max_bytes: int = 16 * 1024 * 1024,
    chunk_size: int = 65536,
) -> tuple[int, bool]:
    """Stream-count lines of a text file up to max_bytes without following symlinks.

    Returns (line_count, truncated). Always inspects up to the first 8192 bytes
    (independent of chunk_size) for NUL bytes and treats binary/non-regular/symlink
    paths as (0, False).
    """
    limit = max(0, int(max_bytes))
    step = max(1, int(chunk_size))
    total_bytes = 0
    lines = 0
    last_byte = b""
    nul_check_remaining = 8192
    truncated = False
    try:
        st_path = fp.lstat()
        if stat.S_ISLNK(st_path.st_mode) or bool(getattr(st_path, "st_file_attributes", 0) & 0x400):
            return 0, False
        if not stat.S_ISREG(st_path.st_mode):
            return 0, False
        open_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(fp), open_flags)
    except OSError:
        return 0, False
    try:
        st_fd = os.fstat(fd)
        if not stat.S_ISREG(st_fd.st_mode):
            return 0, False
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            while True:
                remaining = limit - total_bytes
                if remaining <= 0:
                    if fh.read(1):
                        truncated = True
                    break
                chunk = fh.read(min(step, remaining))
                if not chunk:
                    break
                if nul_check_remaining > 0:
                    if b"\x00" in chunk[:nul_check_remaining]:
                        return 0, False
                    nul_check_remaining -= len(chunk)
                lines += chunk.count(b"\n")
                last_byte = chunk[-1:]
                total_bytes += len(chunk)
    except OSError:
        return 0, False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if total_bytes > 0 and last_byte != b"\n":
        lines += 1
    return lines, truncated


def _split_command_str(raw_cmd: str) -> list[str]:
    text = raw_cmd.strip()
    if not text or "\n" in text or "\r" in text or "\x00" in text:
        raise ValueError("verify command must be a non-empty single line")
    parts = shlex.split(text, posix=(os.name != "nt"))
    cleaned: list[str] = []
    for tok in parts:
        if os.name == "nt" and len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            tok = tok[1:-1]
        if tok in _DISALLOWED_SHELL_TOKENS or any(ch in tok for ch in _EMBEDDED_SHELL_CHARS):
            raise ValueError(f"shell operator not allowed in verifyCommands: {tok[:40]}")
        cleaned.append(tok)
    if not cleaned:
        raise ValueError("empty verify command")
    return cleaned


def parse_verify_command(raw: Any, *, idx: int = 0, timeout_default: int = 180) -> tuple[str, list[str], str, int]:
    """Parse string, argv list, or dict verify command into (name, argv, cwd_rel, timeout_s)."""
    if isinstance(raw, str):
        name = f"verify-{idx + 1}"
        argv = _split_command_str(raw)
        cwd_rel = "."
        timeout_s = timeout_default
    elif isinstance(raw, list):
        name = f"verify-{idx + 1}"
        argv = [str(x) for x in raw if str(x) != ""]
        if not argv:
            raise ValueError("empty verify command list")
        cwd_rel = "."
        timeout_s = timeout_default
    elif isinstance(raw, dict):
        name = str(raw.get("name") or f"verify-{idx + 1}").strip()[:80] or f"verify-{idx + 1}"
        raw_cmd = raw.get("command") if "command" in raw else (raw.get("argv") if "argv" in raw else raw.get("cmd"))
        if isinstance(raw_cmd, str):
            argv = _split_command_str(raw_cmd)
        elif isinstance(raw_cmd, list) and raw_cmd:
            argv = [str(x) for x in raw_cmd if str(x) != ""]
        else:
            raise ValueError("verify command dict requires non-empty command/argv")
        if not argv:
            raise ValueError("empty verify command list")
        cwd_rel = str(raw.get("cwd") or raw.get("cwdRel") or ".").strip() or "."
        raw_to = raw.get("timeoutSeconds") if "timeoutSeconds" in raw else raw.get("timeoutSec")
        try:
            timeout_s = max(10, min(600, int(raw_to if raw_to is not None else timeout_default)))
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid timeoutSeconds") from exc
    else:
        raise ValueError(f"unsupported verify command type: {type(raw).__name__}")

    # Enforce bare allowlisted command name (no path separators -> prevents arbitrary binary allowlist bypass)
    exe_raw = argv[0].strip()
    if not exe_raw or "/" in exe_raw or "\\" in exe_raw or ":" in exe_raw:
        raise ValueError(f"verify executable must be a bare allowlisted command name: {exe_raw}")
    exe_base = exe_raw.lower()
    if exe_base not in ALLOWED_VERIFY_EXECUTABLES:
        raise ValueError(f"executable not allowlisted: {exe_raw}")

    is_cmd_tool = exe_base in (
        "npm", "npm.cmd", "pnpm", "pnpm.cmd", "yarn", "yarn.cmd",
        "npx", "npx.cmd", "tsc", "tsc.cmd", "vite", "vite.cmd",
        "vitest", "vitest.cmd", "jest", "jest.cmd",
    )
    for tok in argv:
        if "\n" in tok or "\r" in tok or "\x00" in tok:
            raise ValueError("control character not allowed in verifyCommands")
        if tok in _DISALLOWED_SHELL_TOKENS or any(op in tok for op in ("&&", "||")):
            raise ValueError(f"shell operator not allowed in verifyCommands: {tok[:40]}")
        if is_cmd_tool and any(ch in tok for ch in _CMD_WRAPPER_FORBIDDEN):
            raise ValueError(f"cmd metacharacter not allowed in {exe_base} verifyCommands: {tok[:40]}")

    norm_cwd = cwd_rel.replace("\\", "/")
    if norm_cwd.startswith("/") or (len(norm_cwd) >= 2 and norm_cwd[1] == ":") or ".." in norm_cwd.split("/"):
        raise ValueError(f"cwd outside worktree: {cwd_rel}")
    return name, argv, cwd_rel, timeout_s


def validate_verify_commands(commands: Any) -> list[Any]:
    """Validate card verifyCommands upfront (used by both dispatch and --dry-run)."""
    if commands is None:
        return []
    if not isinstance(commands, list):
        raise ValueError("verifyCommands must be a list")
    if len(commands) > 12:
        raise ValueError("verifyCommands max 12 entries")
    for idx, raw in enumerate(commands):
        parse_verify_command(raw, idx=idx)
    return commands


def _git_exe() -> str:
    found = shutil.which("git")
    if found:
        return found
    for cand in (r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files (x86)\Git\cmd\git.exe"):
        if Path(cand).is_file():
            return cand
    raise RuntimeError("git_not_found")


def _git_config_args(force_lf: bool) -> list[str]:
    cfg = ["-c", f"core.hooksPath={os.devnull}"]
    if force_lf:
        cfg += ["-c", "core.autocrlf=false", "-c", "core.eol=lf"]
    return cfg


def _run_git(
    cwd: Path,
    *args: str,
    check: bool = True,
    timeout: float = 60.0,
    force_lf: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8"}
    proc = subprocess.run(
        [_git_exe(), *_git_config_args(force_lf), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        **windows_no_window_kwargs(),
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:400]}")
    return proc


def _run_git_bytes(
    cwd: Path,
    *args: str,
    check: bool = True,
    timeout: float = 60.0,
    force_lf: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C.UTF-8"}
    proc = subprocess.run(
        [_git_exe(), *_git_config_args(force_lf), *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        timeout=timeout,
        **windows_no_window_kwargs(),
    )
    if check and proc.returncode != 0:
        err = (proc.stderr or proc.stdout).decode("utf-8", errors="replace").strip()[:400]
        raise RuntimeError(f"git {' '.join(args[:2])} failed ({proc.returncode}): {err}")
    return proc


def _strip_dot_slash(rel: str) -> str:
    s = rel.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def _path_within_allowed(rel: str, allowed_patterns: list[str]) -> bool:
    """Unidirectional containment: changed file *rel* must be inside one of *allowed_patterns*."""
    clean = _strip_dot_slash(rel)
    if not clean or clean.startswith("/") or ".." in clean.split("/") or clean.casefold() == ".git" or clean.casefold().startswith(".git/"):
        return False
    low = clean.casefold()
    for pat in allowed_patterns:
        p = str(pat or "").strip().replace("\\", "/")
        if p in ("*", ".", "./", "**"):
            return True
        if p.endswith("/**"):
            p = p[:-3]
        p = p.rstrip("/")
        if not p:
            continue
        p_low = p.casefold()
        if low == p_low or low.startswith(p_low + "/"):
            return True
    return False


_VERIFY_INJECTION_ENV_VARS = frozenset((
    "NODE_OPTIONS",
    "PYTHONSTARTUP",
    "PYTHONUSERBASE",
    "PYTHONINSPECT",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH",
    "BASH_ENV",
    "ENV",
    "PROMPT_COMMAND",
    "PERL5OPT",
    "RUBYOPT",
    "JAVA_TOOL_OPTIONS",
))

_ISOLATED_HOST_SECRET_PREFIXES = (
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_",
    "GEMINI_",
    "OPENAI_",
    "ANTHROPIC_",
    "CLAUDE_",
    "DEEPSEEK_",
    "MOONSHOT_",
    "KIMI_",
    "ZHIPU_",
    "GLM_",
    "DASHSCOPE_",
    "QWEN_",
    "MISTRAL_",
    "COHERE_",
    "GROQ_",
    "PERPLEXITY_",
    "OPENROUTER_",
    "HUGGINGFACE_",
    "HF_",
    "GITHUB_",
    "GH_",
    "GITLAB_",
    "BITBUCKET_",
    "NPM_",
    "PYPI_",
    "TWINE_",
    "CARGO_REGISTRY_",
    "DOCKER_",
    "CLOUDFLARE_",
    "CF_API_",
    "SUPABASE_",
    "VERCEL_",
    "NETLIFY_",
    "RAILWAY_",
    "FLY_",
    "DIGITALOCEAN_",
    "HEROKU_",
    "TAILSCALE_",
    "TS_AUTHKEY",
    "FEISHU_",
    "LARK_",
    "SLACK_",
    "DISCORD_",
    "TELEGRAM_",
    "STRIPE_",
    "SENTRY_",
    "DATABASE_URL",
    "REDIS_URL",
    "MONGO_",
    "PGPASSWORD",
    "PGPASSFILE",
    "MYSQL_PWD",
)

_ISOLATED_HOST_SECRET_TOKENS = (
    "_TOKEN",
    "TOKEN_",
    "_SECRET",
    "SECRET_",
    "_API_KEY",
    "API_KEY",
    "_APIKEY",
    "_ACCESS_KEY",
    "_PRIVATE_KEY",
    "_PASSWORD",
    "_PASSWD",
    "_CREDENTIAL",
    "_AUTH",
    "_COOKIE",
    "_SIGNING_KEY",
    "_WEBHOOK",
)

_ISOLATED_HOST_SECRET_EXACT = frozenset((
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "APIKEY",
    "PRIVATE_KEY",
    "ACCESS_KEY",
    "CREDENTIAL",
    "CREDENTIALS",
    "KUBECONFIG",
    "NETRC",
    "SSH_AUTH_SOCK",
    "SSH_ASKPASS",
    "GIT_ASKPASS",
    "GIT_SSH_COMMAND",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_COUNT",
))


def _is_sensitive_verify_env_key(key: str, *, isolated: bool) -> bool:
    up = str(key or "").upper()
    if not up:
        return True
    if up.startswith("TEAMUP_"):
        return True
    if up in _VERIFY_INJECTION_ENV_VARS:
        return True
    if not isolated:
        return False
    if up in _ISOLATED_HOST_SECRET_EXACT:
        return True
    if up.startswith(_ISOLATED_HOST_SECRET_PREFIXES):
        return True
    return any(tok in up for tok in _ISOLATED_HOST_SECRET_TOKENS)


def _build_verify_env(*, isolated: bool) -> dict[str, str]:
    """Build a scrubbed environment for host verification subprocesses."""
    base = strip_parent_agent_session_env(os.environ)
    return {
        k: v
        for k, v in base.items()
        if not _is_sensitive_verify_env_key(k, isolated=isolated)
    }


@dataclass
class WorktreeHandle:
    repo_path: Path
    worktree_dir: Path
    branch_name: str
    base_commit: str
    effective_base: str = ""
    linked_mounts: list[str] = field(default_factory=list)
    repo_map_injected: bool = False
    # Immutable bytes as dispatched, after upstream patches but before worker access.
    checkout_pin: tuple[str, tuple[tuple[str, bytes], ...]] | None = field(default=None, repr=False)
    # Set when host/auto-fallback intentionally defers checkout_pin (e.g., host mode or huge repo without Docker).
    checkout_pin_deferred_fallback: bool = False


@dataclass
class ScopedDiffResult:
    ok: bool
    changed_paths: list[str] = field(default_factory=list)
    out_of_scope_paths: list[str] = field(default_factory=list)
    out_of_scope_details: list[dict[str, Any]] = field(default_factory=list)
    commit_sha: str = ""
    reason_code: str = ""
    diff_stats: dict[str, int] = field(default_factory=dict)


_MAX_OOS_INSPECT_BYTES = 4 * 1024 * 1024

_OOS_CHANGE_KIND_LABELS: dict[str, str] = {
    "line_ending_only": "仅行尾CRLF/LF",
    "content_changed": "正文改动",
    "untracked": "新增未追踪",
    "deleted": "已删除",
    "symlink": "符号链接",
}

_OOS_STAGE_LABELS: dict[str, str] = {
    "worker": "Worker阶段",
    "verify": "验收阶段",
}


def fingerprint_worktree_path(worktree_dir: Path, rel: str) -> str:
    """Return a lightweight content/status fingerprint for a repo-relative path without following symlinks."""
    norm_rel = _strip_dot_slash(str(rel or "").replace("\\", "/"))
    if (
        not norm_rel
        or norm_rel.startswith("/")
        or ".." in norm_rel.split("/")
        or (len(norm_rel) >= 2 and norm_rel[1] == ":")
    ):
        return "invalid"
    wt = Path(worktree_dir)
    if _has_link_or_reparse_in_tree(wt, norm_rel):
        parts = [p for p in norm_rel.split("/") if p and p != "."]
        if len(parts) > 1 and _has_link_or_reparse_in_tree(wt, "/".join(parts[:-1])):
            return "symlink:ancestor"
        fp = wt / norm_rel
        try:
            target = os.readlink(fp)
        except OSError:
            target = ""
        return f"symlink:{target}"
    fp = wt / norm_rel
    try:
        st = fp.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "error"
    if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
        try:
            target = os.readlink(fp)
        except OSError:
            target = ""
        return f"symlink:{target}"
    if stat.S_ISREG(st.st_mode):
        if st.st_size <= _MAX_OOS_INSPECT_BYTES:
            try:
                digest = hashlib.sha256(fp.read_bytes()).hexdigest()
                return f"file:{st.st_mode}:{st.st_size}:{digest}"
            except OSError:
                pass
        return f"file:{st.st_mode}:{st.st_size}:{st.st_mtime_ns}"
    return f"other:{st.st_mode}"


def update_stage_tracking_pre_verify(
    worktree_dir: Path,
    pre_set: set[str] | frozenset[str],
    first_seen_stage: dict[str, str],
    post_verify_fingerprints: dict[str, str],
) -> set[str]:
    """Update first-seen stage map before verification and return paths attributable to the worker.

    Paths first introduced during an earlier verification round keep stage ``"verify"``
    unless their content/status fingerprint changed during the subsequent self-repair turn.
    Paths reverted/cleaned since the previous round are evicted so a later verify recreation
    is attributed to ``"verify"`` rather than retaining stale ``"worker"`` history.
    """
    stale_keys = (set(first_seen_stage) | set(post_verify_fingerprints)) - set(pre_set)
    for stale in stale_keys:
        first_seen_stage.pop(stale, None)
        post_verify_fingerprints.pop(stale, None)
    worker_paths: set[str] = set()
    for rel in pre_set:
        prior_stage = first_seen_stage.get(rel)
        if prior_stage is None:
            first_seen_stage[rel] = "worker"
            worker_paths.add(rel)
        elif prior_stage == "verify":
            cur_fp = fingerprint_worktree_path(worktree_dir, rel)
            prev_fp = post_verify_fingerprints.get(rel)
            if prev_fp is not None and cur_fp != prev_fp:
                first_seen_stage[rel] = "worker"
                worker_paths.add(rel)
        else:
            worker_paths.add(rel)
    return worker_paths


def update_stage_tracking_post_verify(
    worktree_dir: Path,
    pre_set: set[str] | frozenset[str],
    post_set: set[str] | frozenset[str],
    first_seen_stage: dict[str, str],
    post_verify_fingerprints: dict[str, str],
) -> None:
    """Record verify-introduced paths and refresh fingerprints after verification completes."""
    for rel in post_set:
        if rel not in pre_set and rel not in first_seen_stage:
            first_seen_stage[rel] = "verify"
            post_verify_fingerprints[rel] = fingerprint_worktree_path(worktree_dir, rel)
        elif first_seen_stage.get(rel) == "verify":
            post_verify_fingerprints[rel] = fingerprint_worktree_path(worktree_dir, rel)


def is_line_ending_only_diff(base_bytes: bytes, cur_bytes: bytes) -> bool:
    """Return True iff base_bytes and cur_bytes differ only in CRLF/CR/LF line endings."""
    if base_bytes == cur_bytes:
        return False
    if b"\x00" in base_bytes[:4096] or b"\x00" in cur_bytes[:4096]:
        return False
    return (
        base_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        == cur_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    )


def classify_out_of_scope_path(
    worktree_dir: Path,
    eff_base: str,
    rel: str,
    *,
    is_symlink: bool = False,
    stage: str = "worker",
) -> dict[str, Any]:
    """Classify one out-of-scope changed path into structured diagnostics."""
    norm_stage = "verify" if stage == "verify" else "worker"
    norm_rel = _strip_dot_slash(str(rel or "").replace("\\", "/"))
    wt = Path(worktree_dir)
    if is_symlink or not norm_rel or ".." in norm_rel.split("/") or _has_link_or_reparse_in_tree(wt, norm_rel):
        return {"path": norm_rel, "changeKind": "symlink", "stage": norm_stage}

    fp = wt / norm_rel
    exists_on_disk = os.path.lexists(fp)
    if exists_on_disk and _is_link_or_reparse_path(fp):
        return {"path": norm_rel, "changeKind": "symlink", "stage": norm_stage}

    in_base = False
    base_bytes = b""
    if eff_base:
        try:
            cat_proc = _run_git(wt, "cat-file", "-s", f"{eff_base}:{norm_rel}", check=False, timeout=5.0)
        except Exception:
            return {
                "path": norm_rel,
                "changeKind": "content_changed" if exists_on_disk else "deleted",
                "stage": norm_stage,
            }
        if cat_proc.returncode != 0:
            err_low = f"{cat_proc.stderr or ''} {cat_proc.stdout or ''}".lower()
            missing_markers = (
                "not a valid object",
                "does not exist",
                "exists on disk, but not in",
                "path not in base",
            )
            if any(m in err_low for m in missing_markers):
                in_base = False
            else:
                return {
                    "path": norm_rel,
                    "changeKind": "content_changed" if exists_on_disk else "deleted",
                    "stage": norm_stage,
                }
        else:
            in_base = True
            if not exists_on_disk:
                return {"path": norm_rel, "changeKind": "deleted", "stage": norm_stage}
            try:
                blob_size = int((cat_proc.stdout or "").strip())
            except ValueError:
                return {"path": norm_rel, "changeKind": "content_changed", "stage": norm_stage}
            if blob_size > _MAX_OOS_INSPECT_BYTES:
                return {"path": norm_rel, "changeKind": "content_changed", "stage": norm_stage}
            try:
                proc = _run_git_bytes(wt, "show", f"{eff_base}:{norm_rel}", check=False, timeout=5.0)
                if proc.returncode != 0:
                    return {"path": norm_rel, "changeKind": "content_changed", "stage": norm_stage}
                base_bytes = proc.stdout or b""
            except Exception:
                return {"path": norm_rel, "changeKind": "content_changed", "stage": norm_stage}

    if not exists_on_disk:
        return {"path": norm_rel, "changeKind": "deleted" if in_base else "untracked", "stage": norm_stage}
    if not in_base:
        return {"path": norm_rel, "changeKind": "untracked", "stage": norm_stage}

    try:
        st = fp.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_OOS_INSPECT_BYTES or len(base_bytes) > _MAX_OOS_INSPECT_BYTES:
            return {"path": norm_rel, "changeKind": "content_changed", "stage": norm_stage}
        cur_bytes = fp.read_bytes()
    except OSError:
        return {"path": norm_rel, "changeKind": "content_changed", "stage": norm_stage}

    change_kind = "line_ending_only" if is_line_ending_only_diff(base_bytes, cur_bytes) else "content_changed"
    return {"path": norm_rel, "changeKind": change_kind, "stage": norm_stage}


def format_scope_mismatch_summary(
    out_of_scope_paths: Sequence[str],
    out_of_scope_details: Sequence[Mapping[str, Any]] | None = None,
    *,
    max_items: int = 10,
) -> str:
    """Format concise Chinese scope_mismatch diagnostics with change-kind and stage tags."""
    def _norm_lookup_key(raw_path: str) -> str:
        return _strip_dot_slash(redact_secrets_only(str(raw_path or "")).strip().replace("\\", "/"))

    paths = [redact_secrets_only(str(p)) for p in out_of_scope_paths if str(p)]
    details_by_path: dict[str, Mapping[str, Any]] = {}
    has_line_ending_or_verify = False
    for det in out_of_scope_details or ():
        if not isinstance(det, Mapping):
            continue
        dp = _norm_lookup_key(str(det.get("path") or ""))
        if dp and dp not in details_by_path:
            details_by_path[dp] = det
        if det.get("changeKind") == "line_ending_only" or det.get("stage") == "verify":
            has_line_ending_or_verify = True

    limit = max(1, int(max_items))
    formatted: list[str] = []
    for p in paths[:limit]:
        det = details_by_path.get(_norm_lookup_key(p))
        if det is not None:
            kind_zh = _OOS_CHANGE_KIND_LABELS.get(str(det.get("changeKind") or ""), str(det.get("changeKind") or "改动"))
            stage_zh = _OOS_STAGE_LABELS.get(str(det.get("stage") or ""), "Worker阶段")
            formatted.append(f"{p}[{kind_zh}·{stage_zh}]")
        else:
            formatted.append(p)
    extra = f" (+{len(paths) - limit})" if len(paths) > limit else ""
    base = f"越界文件: {', '.join(formatted)}{extra}"
    if has_line_ending_or_verify:
        base += "（检测到仅行尾变化或验收命令期间产生的越界改动，请检查测试脚本是否写盘改写源文件）"
    return redact_secrets_only(base)


@dataclass
class VerifyResult:
    ok: bool
    passed_count: int = 0
    total_count: int = 0
    reason_code: str = ""
    failure: dict[str, Any] | None = None
    pending_proc_meta: dict[str, Any] | None = None
    # Preserve the preflight reason for diagnostics without charging an unstarted job.
    prelaunch_unavailable: bool = False
    verify_mode: str = ""


class RuntimeAdapter(Protocol):
    name: str

    def resolve_head_commit(self, repo_path: Path) -> str: ...
    def prepare_worktree(
        self,
        repo_path: Path,
        base_commit: str,
        worktree_dir: Path,
        branch_name: str,
        shared_dirs: list[dict[str, str]] | None = None,
        *,
        upstream_commits: list[str] | None = None,
    ) -> WorktreeHandle: ...
    def run_verification(
        self,
        handle: WorktreeHandle,
        commands: list[Any],
        python_paths: list[str],
        *,
        timeout_default: int = 180,
        cancel_check: Callable[[], bool] | None = None,
        on_proc_meta: Callable[[dict[str, Any]], None] | None = None,
        total_timeout: float | None = None,
        isolated: bool = False,
        expected_snapshot_files: dict[str, str] | None = None,
        expected_git_base: str | None = None,
    ) -> VerifyResult: ...
    def has_worktree_changes(self, handle: WorktreeHandle) -> bool: ...
    def worktree_diff_stat(self, worktree_dir: Path | str, linked_mounts: list[str] | None = None) -> str: ...
    def commit_scoped_changes(
        self,
        handle: WorktreeHandle,
        exclusive_paths: list[str],
        message: str,
        *,
        expected_blob_hashes: dict[str, set[str]] | None = None,
        expected_modes: dict[str, str] | None = None,
        pre_verify_changed: set[str] | frozenset[str] | None = None,
    ) -> ScopedDiffResult: ...
    def check_scoped_changes(
        self,
        handle: WorktreeHandle,
        exclusive_paths: list[str],
    ) -> ScopedDiffResult: ...
    def read_diff(
        self,
        repo_path: Path,
        base_commit: str,
        commit_sha: str,
        *,
        worktree_dir: Path | None = None,
        file_filter: str = "",
    ) -> dict[str, Any]: ...
    def merge_commits(
        self,
        repo_path: Path,
        base_commit: str,
        cards: list[dict[str, Any]],
    ) -> dict[str, Any]: ...
    def export_bundle(self, repo_path: Path, base_commit: str, refs: dict[str, str]) -> dict[str, Any]: ...
    def cleanup_worktree(self, handle: WorktreeHandle) -> None: ...


def _is_link_or_reparse_path(path: Path) -> bool:
    try:
        st = path.lstat()
        return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)
    except OSError:
        return True


def _has_link_or_reparse_in_tree(worktree_dir: Path, rel: str) -> bool:
    """Reject symlinks / NTFS reparse points on every parent component and the leaf path."""
    clean = _strip_dot_slash(str(rel or ""))
    parts = [part for part in clean.split("/") if part and part != "."]
    if not parts:
        return False
    if clean.startswith("/") or ".." in parts or (len(parts[0]) >= 2 and parts[0][1] == ":"):
        return True
    current = Path(worktree_dir)
    for part in parts:
        current = current / part
        try:
            st = current.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            return True
        if stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400):
            return True
    return False


def _collect_committed_diff_paths(
    worktree_dir: Path,
    eff_base: str,
    cur_head: str,
) -> tuple[set[str], set[str]]:
    """Read-only collection of local-commit paths relative to eff_base plus symlink (120000) modes."""
    changed: set[str] = set()
    symlink_paths: set[str] = set()

    raw_proc = _run_git(worktree_dir, "diff", "--raw", "-z", eff_base, cur_head)
    tokens = (raw_proc.stdout or "").split("\0")
    idx = 0
    while idx < len(tokens):
        meta = tokens[idx]
        idx += 1
        if not meta or not meta.startswith(":"):
            continue
        fields = meta[1:].split(" ")
        old_mode = fields[0] if len(fields) > 0 else ""
        new_mode = fields[1] if len(fields) > 1 else ""
        status = fields[-1] if fields else ""
        entry_paths: list[str] = []
        if idx < len(tokens):
            p1 = _strip_dot_slash(tokens[idx])
            idx += 1
            if p1:
                entry_paths.append(p1)
        if status[:1] in ("R", "C") and idx < len(tokens):
            p2 = _strip_dot_slash(tokens[idx])
            idx += 1
            if p2:
                entry_paths.append(p2)
        for rel in entry_paths:
            changed.add(rel)
        if old_mode == "120000" or new_mode == "120000":
            for rel in entry_paths:
                symlink_paths.add(rel)

    status_proc = _run_git(worktree_dir, "diff", "--name-status", "-z", eff_base, cur_head)
    tokens = (status_proc.stdout or "").split("\0")
    idx = 0
    while idx < len(tokens):
        code = tokens[idx]
        idx += 1
        if not code:
            continue
        if idx >= len(tokens):
            break
        p1 = _strip_dot_slash(tokens[idx])
        idx += 1
        if p1:
            changed.add(p1)
        if code[:1] in ("R", "C"):
            if idx >= len(tokens):
                break
            p2 = _strip_dot_slash(tokens[idx])
            idx += 1
            if p2:
                changed.add(p2)
    return changed, symlink_paths


def safe_remove_tree_no_follow(path: Path) -> None:
    """Remove a directory tree without ever following/chmodding symlinks, NTFS junctions, or hardlinks."""
    if not os.path.lexists(path):
        return
    try:
        if _is_link_or_reparse_path(path):
            return
    except OSError:
        return
    safe_dirs: list[Path] = []
    for root, dirs, files in os.walk(path, topdown=True, followlinks=False):
        rp = Path(root)
        pruned_dirs: list[str] = []
        for dname in list(dirs):
            dp = rp / dname
            try:
                if _is_link_or_reparse_path(dp):
                    # Detach junction/symlink BEFORE descending so cleanup never crosses boundary
                    try:
                        os.rmdir(dp) if os.name == "nt" else dp.unlink(missing_ok=True)
                    except OSError:
                        try:
                            dp.unlink(missing_ok=True)
                        except OSError:
                            pass
                    continue
                pruned_dirs.append(dname)
                safe_dirs.append(dp)
            except OSError:
                continue
        dirs[:] = pruned_dirs
        for fname in files:
            fp = rp / fname
            try:
                if _is_link_or_reparse_path(fp):
                    fp.unlink(missing_ok=True)
                    continue
                st_f = fp.lstat()
                # Only chmod owned single-link files; never mutate attributes on shared hardlinks (st_nlink > 1)!
                if stat.S_ISREG(st_f.st_mode) and st_f.st_nlink == 1:
                    try:
                        os.chmod(fp, stat.S_IWRITE | stat.S_IREAD)
                    except OSError:
                        pass
                fp.unlink(missing_ok=True)
            except OSError:
                pass
    for dp in reversed(safe_dirs):
        try:
            os.chmod(dp, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        except OSError:
            pass
        try:
            dp.rmdir()
        except OSError:
            pass
    try:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    except OSError:
        pass
    try:
        path.rmdir()
    except OSError:
        pass


class LocalWorktreeRuntime:
    """A-grade local-first runtime: native Git worktrees + native verification + strict exclusive_paths gate."""

    name = "local_worktree"

    def __init__(self, *, cache_dir: Path | None = None, worktrees_root: Path | None = None) -> None:
        self._merge_lock = threading.Lock()
        self._repo_map_lock = threading.Lock()
        self._repo_map_cache: dict[tuple[str, str], str] = {}
        self._cache_dir = Path(cache_dir) if cache_dir is not None else None
        self._worktrees_root = (
            Path(worktrees_root)
            if worktrees_root is not None
            else (self._cache_dir.parent / "worktrees" if self._cache_dir is not None else None)
        )

    def _get_cached_repo_map_base(self, repo_path: Path, tree_oid: str, worktree_dir: Path) -> str:
        repo_key = hashlib.sha256(str(repo_path.resolve()).casefold().encode("utf-8")).hexdigest()[:12]
        oid_clean = "".join(ch for ch in str(tree_oid or "").lower() if ch in "0123456789abcdef")
        # Only cache when we have a real immutable 40-hex Git tree OID (never cache mutable working tree or "HEAD")
        cacheable = len(oid_clean) == 40
        mem_key = (repo_key, oid_clean[:16])
        base_txt = ""
        if cacheable:
            with self._repo_map_lock:
                cached = self._repo_map_cache.get(mem_key)
            if cached is not None:
                base_txt = cached

        disk_file: Path | None = None
        if not base_txt and cacheable and self._cache_dir is not None:
            disk_dir = self._cache_dir / "repo-maps"
            disk_file = disk_dir / f"{repo_key}-{oid_clean[:16]}.md"
            try:
                if disk_file.is_file() and not self._is_link_or_reparse(disk_file.lstat()):
                    raw = disk_file.read_text(encoding="utf-8", errors="replace")
                    if raw.strip():
                        with self._repo_map_lock:
                            if len(self._repo_map_cache) >= 64:
                                self._repo_map_cache.pop(next(iter(self._repo_map_cache)))
                            self._repo_map_cache[mem_key] = raw
                        base_txt = raw
            except OSError:
                pass

        if not base_txt:
            # Build immutable base strictly from Git tree entries (immune to post-checkout hooks & untracked files)
            built = ""
            if cacheable:
                ls_proc = _run_git(worktree_dir, "ls-tree", "-r", "--name-only", "-z", oid_clean, check=False, timeout=8.0)
                if ls_proc.returncode == 0:
                    tree_paths = [p for p in (ls_proc.stdout or "").split("\0") if p]
                    built = build_repo_map_base_from_paths(tree_paths, max_chars=3600)
            if not built:
                built = build_repo_map_base(worktree_dir, max_chars=3600)
                cacheable = False  # Never cache mutable filesystem scan under a tree OID
            if built and cacheable:
                with self._repo_map_lock:
                    if len(self._repo_map_cache) >= 64:
                        self._repo_map_cache.pop(next(iter(self._repo_map_cache)))
                    self._repo_map_cache[mem_key] = built
                if disk_file is not None:
                    tmp: Path | None = None
                    try:
                        disk_file.parent.mkdir(parents=True, exist_ok=True)
                        tmp = disk_file.with_name(f"{disk_file.name}.{uuid.uuid4().hex[:8]}.tmp")
                        tmp.write_text(built, encoding="utf-8")
                        os.replace(tmp, disk_file)
                        tmp = None
                    except OSError:
                        if tmp is not None:
                            try:
                                tmp.unlink(missing_ok=True)
                            except OSError:
                                pass
            base_txt = built

        # Append worktree-local mount hint OUTSIDE the pure tree cache so mount config never poisons tree OID
        if base_txt and os.path.lexists(worktree_dir / ".teamup-pydeps") and "pydeps:" not in base_txt:
            base_txt = f"{base_txt}\npydeps: .teamup-pydeps (for local pytest use PYTHONPATH=.teamup-pydeps)"
        return base_txt

    def build_repo_map_text(
        self,
        handle: WorktreeHandle,
        exclusive_paths: list[str] | None = None,
    ) -> str:
        """Build cached repo-map markdown text without mutating the worktree."""
        wt = Path(handle.worktree_dir)
        if not wt.is_dir():
            return ""
        tree_proc = _run_git(wt, "rev-parse", "HEAD^{tree}", check=False, timeout=5.0)
        tree_oid = tree_proc.stdout.strip() if tree_proc.returncode == 0 else ""
        commit_key = handle.effective_base or handle.base_commit or "head"
        base_map = self._get_cached_repo_map_base(handle.repo_path, tree_oid, wt)
        focus_map = build_repo_map_focus(wt, exclusive_paths or (), max_chars=4400) if exclusive_paths else ""
        sections = [s for s in (base_map.strip(), focus_map.strip()) if s]
        if not sections:
            return ""
        return (
            "# Team Up Read-Only Repo Map (auto-generated, do not edit)\n"
            f"# base_commit: {commit_key[:16]}\n\n"
            + "\n\n".join(sections)
            + "\n"
        )[:8000]

    def ensure_repo_map_file(
        self,
        handle: WorktreeHandle,
        exclusive_paths: list[str] | None = None,
    ) -> Path | None:
        """Materialize a read-only `.teamup/repo-map.md` inside the worktree using the tree-OID cache."""
        wt = Path(handle.worktree_dir)
        if not wt.is_dir():
            return None
        try:
            # Case-insensitive index check so `.Teamup/repo-map.md` on Windows is never overwritten or deleted
            tracked = _run_git(wt, "ls-files", "--error-unmatch", ":(icase).teamup/repo-map.md", check=False, timeout=5.0)
            if tracked.returncode == 0:
                return None
        except Exception:
            return None

        teamup_dir = wt / ".teamup"
        target = teamup_dir / "repo-map.md"
        # Refuse to overwrite any pre-existing untracked file, symlink, or NTFS hardlink
        if os.path.lexists(target):
            return None

        body = self.build_repo_map_text(handle, exclusive_paths)
        if not body:
            return None

        try:
            if os.path.lexists(teamup_dir):
                st_dir = teamup_dir.lstat()
                if self._is_link_or_reparse(st_dir) or not stat.S_ISDIR(st_dir.st_mode):
                    return None
            else:
                teamup_dir.mkdir(parents=True, exist_ok=True)
            if os.path.lexists(target):
                return None
            target.write_text(body, encoding="utf-8")
            # Record ownership immediately once file is materialized, even if chmod subsequently fails
            handle.repo_map_injected = True
            try:
                os.chmod(target, stat.S_IREAD)
            except OSError:
                pass
            return target
        except OSError:
            return None

    def detach_repo_map(self, handle: WorktreeHandle) -> bool:
        """Remove Team Up's injected `.teamup/repo-map.md`; retain ownership until confirmed absent."""
        if not handle.repo_map_injected:
            return True
        if self._cleanup_injected_repo_map(handle.worktree_dir):
            handle.repo_map_injected = False
            return True
        return False

    def _cleanup_injected_repo_map(self, worktree_dir: Path) -> bool:
        """Verify `.teamup` ancestor safety BEFORE touching `.teamup/repo-map.md`; return True iff confirmed absent."""
        wt_resolved = Path(worktree_dir).resolve()
        teamup_dir = wt_resolved / ".teamup"
        target = teamup_dir / "repo-map.md"
        try:
            if not os.path.lexists(teamup_dir):
                return True
            st_d = teamup_dir.lstat()
            if self._is_link_or_reparse(st_d) or not stat.S_ISDIR(st_d.st_mode):
                # Never traverse or chmod inside a junction/symlink `.teamup` directory
                return False
            if teamup_dir.resolve(strict=True).parent != wt_resolved:
                return False
            if os.path.lexists(target):
                st_f = target.lstat()
                if self._is_link_or_reparse(st_f) or not stat.S_ISREG(st_f.st_mode):
                    return False
                if st_f.st_nlink == 1:
                    try:
                        os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
                    except OSError:
                        pass
                target.unlink()
            if os.path.lexists(target):
                return False
            try:
                teamup_dir.rmdir()  # Only removes if empty
            except OSError:
                pass
            return True
        except OSError:
            return not os.path.lexists(target)

    def resolve_head_commit(self, repo_path: Path) -> str:
        return _run_git(repo_path, "rev-parse", "HEAD").stdout.strip()

    def prepare_worktree(
        self,
        repo_path: Path,
        base_commit: str,
        worktree_dir: Path,
        branch_name: str,
        shared_dirs: list[dict[str, str]] | None = None,
        *,
        upstream_commits: list[str] | None = None,
    ) -> WorktreeHandle:
        repo_path = Path(repo_path).resolve()
        worktree_dir = Path(worktree_dir).resolve()
        if worktree_dir.exists():
            self._remove_dir(worktree_dir)
        worktree_dir.parent.mkdir(parents=True, exist_ok=True)
        _run_git(repo_path, "worktree", "prune", check=False, force_lf=True)

        linked: list[str] = []
        add_attempted = False
        try:
            add_attempted = True
            _run_git(
                repo_path,
                "worktree", "add", "-f", "-B", branch_name, str(worktree_dir), base_commit,
                force_lf=True,
            )
            effective_base = base_commit
            # Inherit upstream DAG dependency commits cleanly so downstream cards see upstream changes
            if upstream_commits:
                for up_sha in upstream_commits:
                    if not up_sha:
                        continue
                    parent_chk = _run_git(repo_path, "rev-parse", "--verify", f"{up_sha}^", check=False, force_lf=True)
                    diff_from = f"{up_sha}^" if parent_chk.returncode == 0 else base_commit
                    patch_bytes = _run_git_bytes(repo_path, "diff", "--binary", diff_from, up_sha, force_lf=True).stdout
                    if not patch_bytes.strip():
                        continue
                    with tempfile.NamedTemporaryFile("wb", suffix=".patch", delete=False) as tf:
                        tf.write(patch_bytes)
                        p_file = Path(tf.name)
                    try:
                        _run_git(worktree_dir, "apply", "--3way", "--index", str(p_file), force_lf=True)
                    finally:
                        p_file.unlink(missing_ok=True)
                diff_cached = _run_git(worktree_dir, "diff", "--cached", "--quiet", check=False, force_lf=True)
                if diff_cached.returncode != 0:
                    _run_git(
                        worktree_dir,
                        "-c", "user.name=Team Up Base",
                        "-c", "user.email=teamup-base@localhost",
                        "commit", "--no-verify", "-m", "teamup: inherit upstream DAG commits",
                        force_lf=True,
                    )
                    effective_base = _run_git(worktree_dir, "rev-parse", "HEAD", force_lf=True).stdout.strip()

            for item in shared_dirs or []:
                target_rel = normalize_exclusive_path(str(item.get("target") or ""))
                src_raw = str(item.get("source") or target_rel)
                src_path = Path(src_raw) if Path(src_raw).is_absolute() else (repo_path / src_raw)
                if not src_path.exists() or not src_path.is_dir():
                    continue
                dst_path = worktree_dir / target_rel
                if dst_path.exists() or os.path.lexists(dst_path):
                    continue
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                if self._link_directory(src_path.resolve(), dst_path):
                    linked.append(target_rel)
        except Exception:
            if add_attempted:
                try:
                    resolved_repo = repo_path.resolve()
                    resolved_wt = worktree_dir.resolve()
                    safe_to_clean = resolved_wt != resolved_repo and resolved_wt not in resolved_repo.parents
                except OSError:
                    safe_to_clean = False
                if safe_to_clean:
                    partial_handle = WorktreeHandle(
                        repo_path=repo_path,
                        worktree_dir=worktree_dir,
                        branch_name=branch_name,
                        base_commit=base_commit,
                        effective_base=base_commit,
                        linked_mounts=linked,
                    )
                    try:
                        self.cleanup_worktree(partial_handle)
                    except Exception:
                        pass
            raise

        return WorktreeHandle(
            repo_path=repo_path,
            worktree_dir=worktree_dir,
            branch_name=branch_name,
            base_commit=base_commit,
            effective_base=effective_base,
            linked_mounts=linked,
        )

    @staticmethod
    def _link_directory(src: Path, dst: Path) -> bool:
        if os.name == "nt":
            proc = subprocess.run(
                ["cmd.exe", "/c", "mklink", "/J", str(dst), str(src)],
                capture_output=True, timeout=15,
                **windows_no_window_kwargs(),
            )
            return proc.returncode == 0
        try:
            os.symlink(str(src), str(dst), target_is_directory=True)
            return True
        except OSError:
            return False

    @staticmethod
    def _unlink_mount(path: Path) -> None:
        if not os.path.lexists(path):
            return
        try:
            if os.name == "nt":
                os.rmdir(path)
            else:
                os.unlink(path)
        except OSError:
            pass

    @classmethod
    def _remove_dir(cls, path: Path) -> None:
        safe_remove_tree_no_follow(path)

    def detach_mounts(self, handle: WorktreeHandle) -> None:
        for rel in handle.linked_mounts:
            self._unlink_mount(handle.worktree_dir / rel)
        self.detach_repo_map(handle)

    @staticmethod
    def _is_link_or_reparse(st: os.stat_result) -> bool:
        return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)

    def _detach_tree_links(self, root: Path) -> None:
        with os.scandir(root) as scan:
            entries = list(scan)
        for entry in entries:
            path = Path(entry.path)
            st = path.lstat()
            if self._is_link_or_reparse(st):
                if os.name == "nt" and stat.S_ISDIR(st.st_mode):
                    os.rmdir(path)
                else:
                    os.unlink(path)
            elif stat.S_ISDIR(st.st_mode):
                self._detach_tree_links(path)

    def prune_worktree(
        self,
        repo_path: Path | str,
        worktree_path: Path | str,
        branch_name: str = "",
    ) -> None:
        """Detach every linked directory before removal; retain branches so recorded commits stay readable."""
        del branch_name
        repo = Path(repo_path).resolve()
        worktree = Path(worktree_path).absolute()
        # Reject symlink/reparse ancestors inside configured worktrees_root (or TASK-* layout)
        # BEFORE invoking git worktree remove or recursive deletion.
        check_root = self._worktrees_root_for(worktree)
        if check_root is not None:
            for anc in (check_root, worktree.parent.parent, worktree.parent):
                if os.path.lexists(anc):
                    anc_st = anc.lstat()
                    if self._is_link_or_reparse(anc_st) or not stat.S_ISDIR(anc_st.st_mode):
                        raise ValueError("worktree ancestor must be a real directory")
        elif self._worktrees_root is not None:
            cfg_abs = Path(os.path.abspath(str(self._worktrees_root)))
            wt_abs = Path(os.path.abspath(str(worktree)))
            try:
                rel = wt_abs.relative_to(cfg_abs)
            except ValueError:
                rel = None
            if rel is not None:
                cur = cfg_abs
                for part in ((), *[(p,) for p in rel.parts[:-1]]):
                    cur = cur.joinpath(*part) if part else cur
                    if os.path.lexists(cur):
                        anc_st = cur.lstat()
                        if self._is_link_or_reparse(anc_st) or not stat.S_ISDIR(anc_st.st_mode):
                            raise ValueError("worktree ancestor must be a real directory")
        if os.path.lexists(worktree):
            st = worktree.lstat()
            if self._is_link_or_reparse(st) or not stat.S_ISDIR(st.st_mode):
                raise ValueError("worktree root must be a real directory")
            resolved_worktree = worktree.resolve()
            if resolved_worktree == repo or resolved_worktree in repo.parents:
                raise ValueError("refusing to prune repository root")
            self._detach_tree_links(worktree)
            # Clear read-only attribute on untracked injected `.teamup/repo-map.md` so Windows rd/rm succeeds
            try:
                tracked = _run_git(worktree, "ls-files", "--error-unmatch", ":(icase).teamup/repo-map.md", check=False, timeout=5.0)
                if tracked.returncode != 0:
                    self._cleanup_injected_repo_map(worktree)
            except Exception:
                pass

        _run_git(repo, "worktree", "remove", "--force", str(worktree), check=False)
        if os.path.lexists(worktree):
            st = worktree.lstat()
            if self._is_link_or_reparse(st):
                raise ValueError("worktree root became a link during pruning")
            self._remove_dir(worktree)
        _run_git(repo, "worktree", "prune", check=False)
        self._cleanup_empty_worktree_parents(worktree)

    def prune_terminal_worktrees(self, worktrees: Iterable[dict[str, Any]] = ()) -> None:
        for item in worktrees:
            try:
                self.prune_worktree(
                    item["repo_path"],
                    item["worktree_path"],
                    str(item.get("branch_name") or ""),
                )
            except Exception:
                pass

    def _worktrees_root_for(self, worktree_dir: Path) -> Path | None:
        try:
            path = Path(os.path.abspath(str(worktree_dir)))
            if len(path.parts) < 4:
                return None
            card_dir = path.parent
            task_dir = card_dir.parent
            root = task_dir.parent
            if root == task_dir or root == card_dir or root == path:
                return None
            if not task_dir.name.startswith("TASK-"):
                return None
            if self._worktrees_root is not None:
                configured = Path(os.path.abspath(str(self._worktrees_root)))
                if os.path.normcase(str(root)) != os.path.normcase(str(configured)):
                    return None
                return configured
            if root.name.casefold() != "worktrees":
                return None
            return root
        except (OSError, ValueError):
            return None

    def _cleanup_empty_worktree_parents(self, worktree_dir: Path) -> None:
        """Best-effort remove now-empty card/task parent dirs strictly inside worktrees_root."""
        try:
            abs_worktree = Path(os.path.abspath(str(worktree_dir)))
            root = self._worktrees_root_for(abs_worktree)
            if root is None:
                return
            root_abs = Path(os.path.abspath(str(root)))
            root_stat = root_abs.lstat()
            if self._is_link_or_reparse(root_stat) or not stat.S_ISDIR(root_stat.st_mode):
                return
            root_resolved = root_abs.resolve(strict=True)
            card_dir = abs_worktree.parent
            task_dir = card_dir.parent
            # Verify neither task_dir nor card_dir is a symlink/junction before touching either.
            for ancestor in (task_dir, card_dir):
                try:
                    anc_stat = ancestor.lstat()
                except FileNotFoundError:
                    continue
                if self._is_link_or_reparse(anc_stat) or not stat.S_ISDIR(anc_stat.st_mode):
                    return
            for expected_depth, candidate in ((2, card_dir), (1, task_dir)):
                try:
                    cand_abs = Path(os.path.abspath(str(candidate)))
                    rel = cand_abs.relative_to(root_abs)
                    if len(rel.parts) != expected_depth:
                        continue
                    cand_stat = cand_abs.lstat()
                    if self._is_link_or_reparse(cand_stat) or not stat.S_ISDIR(cand_stat.st_mode):
                        continue
                    cand_resolved = cand_abs.resolve(strict=True)
                    if cand_resolved == root_resolved or root_resolved not in cand_resolved.parents:
                        continue
                    os.rmdir(cand_abs)
                except OSError:
                    continue
        except (OSError, ValueError):
            return

    def _resolve_command(
        self,
        cmd: list[str],
        worktree_dir: Path,
        cwd: Path | None = None,
        *,
        isolated: bool = False,
        linked_mounts: Sequence[str] = (),
    ) -> list[str] | None:
        if not cmd:
            return None
        exe = cmd[0].strip()
        if not exe or "/" in exe or "\\" in exe or ":" in exe:
            return None
        base_name = exe.lower()
        if base_name not in ALLOWED_VERIFY_EXECUTABLES:
            return None

        wt_resolved = worktree_dir.resolve()
        cwd_resolved = cwd.resolve() if cwd is not None else None
        wt_raw_abs = Path(os.path.abspath(worktree_dir))
        linked_mount_entries: list[tuple[Path, Path]] = []
        if isolated:
            for raw_m in linked_mounts or ():
                m_rel = _strip_dot_slash(str(raw_m or "").replace("\\", "/")).rstrip("/")
                if not m_rel:
                    continue
                m_parts = [p for p in m_rel.split("/") if p and p != "."]
                if not m_parts or ".." in m_parts:
                    continue
                if len(m_parts) > 1 and _has_link_or_reparse_in_tree(wt_resolved, "/".join(m_parts[:-1])):
                    continue
                m_path = wt_resolved.joinpath(*m_parts)
                try:
                    st_m = m_path.lstat()
                except OSError:
                    continue
                if self._is_link_or_reparse(st_m):
                    try:
                        m_target = m_path.resolve(strict=True)
                        if m_target.is_dir():
                            linked_mount_entries.append((m_path, m_target))
                    except OSError:
                        continue

        def _is_in_trusted_mount(cand_path: Path) -> bool:
            if not linked_mount_entries:
                return False
            cand_abs_norm = os.path.normcase(os.path.abspath(cand_path))
            try:
                cand_res = cand_path.resolve(strict=True)
            except OSError:
                return False
            for m_mount, m_root in linked_mount_entries:
                m_mount_norm = os.path.normcase(os.path.abspath(m_mount))
                if not (
                    cand_abs_norm == m_mount_norm
                    or cand_abs_norm.startswith(m_mount_norm + os.sep)
                ):
                    continue
                try:
                    rel_in_m = cand_res.relative_to(m_root)
                except ValueError:
                    continue
                if not _has_link_or_reparse_in_tree(m_root, rel_in_m.as_posix()):
                    return True
            return False

        def _is_inside_writable_worktree(cand_path: Path) -> bool:
            if _is_in_trusted_mount(cand_path):
                return False
            cand_abs_norm = os.path.normcase(os.path.abspath(cand_path))
            for root_base in (wt_resolved, wt_raw_abs):
                root_norm = os.path.normcase(os.path.abspath(root_base))
                if cand_abs_norm == root_norm or cand_abs_norm.startswith(root_norm + os.sep):
                    return True
            try:
                cand_path.resolve(strict=False).relative_to(wt_resolved)
                return True
            except ValueError:
                return False

        if base_name in ("python", "python.exe", "python3"):
            for venv_py in (
                wt_resolved / ".venv" / "Scripts" / "python.exe",
                wt_resolved / "venv" / "Scripts" / "python.exe",
                wt_resolved / ".venv" / "bin" / "python",
            ):
                if venv_py.is_file():
                    if isolated and not _is_in_trusted_mount(venv_py):
                        continue
                    return [str(venv_py), *cmd[1:]]
            from . import resolve_python_executable
            return [resolve_python_executable(), *cmd[1:]]
        if base_name in ("node", "node.exe"):
            found = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
            if Path(found).is_file() and (not isolated or not _is_inside_writable_worktree(Path(found))):
                return [found, *cmd[1:]]
            return None
        resolved: str | None = None
        if base_name in ("tsc", "tsc.cmd", "vite", "vite.cmd", "vitest", "vitest.cmd", "jest", "jest.cmd"):
            stem = base_name[:-4] if base_name.endswith(".cmd") else base_name
            bin_name = f"{stem}.cmd" if os.name == "nt" else stem
            for root in (cwd_resolved, wt_resolved):
                if root is None:
                    continue
                cand = root / "node_modules" / ".bin" / bin_name
                if cand.is_file():
                    if isolated and not _is_in_trusted_mount(cand):
                        continue
                    resolved = str(cand)
                    break
        if not resolved:
            found_which = shutil.which(exe)
            if found_which and (not isolated or not _is_inside_writable_worktree(Path(found_which))):
                resolved = found_which
        if not resolved:
            return None
        if os.name == "nt" and resolved.lower().endswith((".cmd", ".bat")):
            comspec = os.environ.get("ComSpec") or r"C:\Windows\System32\cmd.exe"
            # Prefixing `call` prevents cmd.exe /c outer-quote stripping when resolved & last arg both have spaces
            return [comspec, "/d", "/c", "call", resolved, *cmd[1:]]
        return [resolved, *cmd[1:]]

    def is_isolated_verify_ready(self, commands: list[Any] | tuple[Any, ...] | None = None) -> tuple[bool, str]:
        from .docker_verify import probe_remote_verify_readiness

        probe = probe_remote_verify_readiness(commands)
        return bool(probe.get("ok")), str(probe.get("reason") or "")

    def run_verification(
        self,
        handle: WorktreeHandle,
        commands: list[Any],
        python_paths: list[str],
        *,
        timeout_default: int = 180,
        cancel_check: Callable[[], bool] | None = None,
        on_proc_meta: Callable[[dict[str, Any]], None] | None = None,
        total_timeout: float | None = None,
        isolated: bool = False,
        expected_snapshot_files: dict[str, str] | None = None,
        expected_git_base: str | None = None,
    ) -> VerifyResult:
        eff_verify_mode = "host"
        if isolated:
            from .docker_verify import (
                REMOTE_VERIFY_MODE_DOCKER,
                REMOTE_VERIFY_MODE_HOST,
                configured_remote_verify_mode,
                probe_remote_verify_readiness,
                run_isolated_docker_verification,
            )
            from .mcp_bridge import _is_sensitive_workspace_path

            remote_mode = configured_remote_verify_mode()
            if remote_mode == REMOTE_VERIFY_MODE_DOCKER:
                return run_isolated_docker_verification(
                    handle.worktree_dir,
                    commands,
                    python_paths,
                    timeout_default=timeout_default,
                    cancel_check=cancel_check,
                    on_proc_meta=on_proc_meta,
                    total_timeout=total_timeout,
                    is_sensitive_fn=_is_sensitive_workspace_path,
                    expected_snapshot_files=expected_snapshot_files,
                    expected_git_base=expected_git_base,
                    checkout_pin=getattr(handle, "checkout_pin", None) if expected_git_base else None,
                )
            if remote_mode == REMOTE_VERIFY_MODE_HOST:
                eff_verify_mode = "host"
            else:
                if cancel_check and cancel_check():
                    return VerifyResult(
                        ok=False,
                        passed_count=0,
                        total_count=len(commands),
                        reason_code="task_cancelled",
                        verify_mode="auto",
                    )
                if not commands:
                    return VerifyResult(ok=True, passed_count=0, total_count=0, verify_mode="auto")
                probe_deadline: float | None = (
                    time.monotonic() + max(0.0, float(total_timeout))
                    if total_timeout is not None
                    else None
                )
                probe_timeout = 5.0
                if probe_deadline is not None:
                    rem_probe = probe_deadline - time.monotonic()
                    if rem_probe <= 0.0:
                        return VerifyResult(
                            ok=False,
                            passed_count=0,
                            total_count=len(commands),
                            reason_code="verify_hook_timeout",
                            prelaunch_unavailable=True,
                            failure={
                                "checkName": "isolated-docker-preflight",
                                "exitCode": None,
                                "outputPreview": "verification total timeout budget exceeded",
                            },
                            verify_mode="auto",
                        )
                    probe_timeout = min(5.0, rem_probe)
                try:
                    readiness = probe_remote_verify_readiness(
                        commands,
                        timeout=probe_timeout,
                        deadline=probe_deadline,
                        timeout_default=timeout_default,
                        mode=remote_mode,
                    )
                except Exception as exc:
                    return VerifyResult(
                        ok=False,
                        passed_count=0,
                        total_count=len(commands),
                        reason_code="isolated_verify_unavailable",
                        failure={
                            "checkName": "isolated-snapshot-verify",
                            "exitCode": -1,
                            "outputPreview": f"preflight failed: {type(exc).__name__}",
                        },
                        verify_mode="auto",
                    )
                if cancel_check and cancel_check():
                    return VerifyResult(
                        ok=False,
                        passed_count=0,
                        total_count=len(commands),
                        reason_code="task_cancelled",
                        verify_mode="auto",
                    )
                if readiness.get("ok") and readiness.get("verifyMode") == REMOTE_VERIFY_MODE_DOCKER:
                    if expected_git_base and getattr(handle, "checkout_pin", None) is None:
                        return VerifyResult(
                            ok=False,
                            passed_count=0,
                            total_count=len(commands),
                            reason_code="isolated_verify_unavailable",
                            failure={
                                "checkName": "isolated-snapshot-verify",
                                "exitCode": -1,
                                "outputPreview": "缺少派发时的验测基线",
                            },
                            verify_mode=REMOTE_VERIFY_MODE_DOCKER,
                        )
                    rem_total = (
                        max(0.0, probe_deadline - time.monotonic())
                        if probe_deadline is not None
                        else None
                    )
                    preprobed = (
                        readiness.get("imageProbes")
                        if isinstance(readiness.get("imageProbes"), dict)
                        else None
                    )
                    return run_isolated_docker_verification(
                        handle.worktree_dir,
                        commands,
                        python_paths,
                        timeout_default=timeout_default,
                        cancel_check=cancel_check,
                        on_proc_meta=on_proc_meta,
                        total_timeout=rem_total,
                        is_sensitive_fn=_is_sensitive_workspace_path,
                        expected_snapshot_files=expected_snapshot_files,
                        expected_git_base=expected_git_base,
                        checkout_pin=getattr(handle, "checkout_pin", None) if expected_git_base else None,
                        preprobed_images=preprobed,
                    )
                if not readiness.get("ok"):
                    if (
                        probe_deadline is not None
                        and bool(readiness.get("timedOut"))
                        and (probe_deadline - time.monotonic()) <= 0.0
                    ):
                        return VerifyResult(
                            ok=False,
                            passed_count=0,
                            total_count=len(commands),
                            reason_code="verify_hook_timeout",
                            prelaunch_unavailable=True,
                            failure={
                                "checkName": "isolated-docker-preflight",
                                "exitCode": None,
                                "outputPreview": "verification total timeout budget exceeded during docker preflight",
                            },
                            verify_mode="auto",
                        )
                    return VerifyResult(
                        ok=False,
                        passed_count=0,
                        total_count=len(commands),
                        reason_code="isolated_verify_unavailable",
                        failure={
                            "checkName": "isolated-docker-preflight",
                            "exitCode": -1,
                            "outputPreview": redact_secrets_only(
                                f"isolated docker verify unavailable: {readiness.get('reason') or readiness.get('dockerReason') or ''}"
                            )[:1200],
                        },
                        verify_mode=REMOTE_VERIFY_MODE_DOCKER,
                    )
                eff_verify_mode = "host_fallback"
                if probe_deadline is not None:
                    total_timeout = max(0.0, probe_deadline - time.monotonic())
        if cancel_check and cancel_check():
            return VerifyResult(
                ok=False,
                passed_count=0,
                total_count=len(commands),
                reason_code="task_cancelled",
                verify_mode=eff_verify_mode,
            )
        if not commands:
            return VerifyResult(ok=True, passed_count=0, total_count=0, verify_mode=eff_verify_mode)

        env = _build_verify_env(isolated=isolated)
        if isolated and os.name == "nt":
            # Prevent Windows cmd.exe / SearchPath from executing bare binaries planted in worktree CWD.
            env["NoDefaultCurrentDirectoryInExePath"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["NO_COLOR"] = "1"
        env["FORCE_COLOR"] = "0"
        existing_opts = env.get("PYTEST_ADDOPTS", "").strip()
        extra_opts = [opt for opt in ("-p no:xonsh", "-p no:cacheprovider") if opt not in existing_opts]
        env["PYTEST_ADDOPTS"] = " ".join([x for x in (existing_opts, *extra_opts) if x]).strip()

        wt_resolved = handle.worktree_dir.resolve()
        linked_mount_set = {
            _strip_dot_slash(str(m).replace("\\", "/")).rstrip("/").casefold()
            for m in (getattr(handle, "linked_mounts", None) or [])
            if str(m).strip()
        }
        py_entries = [str(wt_resolved)]
        for rel in python_paths or []:
            raw_pp = str(rel or "").strip()
            if not raw_pp or "\x00" in raw_pp or "\n" in raw_pp or "\r" in raw_pp or os.pathsep in raw_pp:
                continue
            p = Path(raw_pp) if Path(raw_pp).is_absolute() else (wt_resolved / raw_pp)
            try:
                p_res = p.resolve(strict=False)
            except OSError:
                continue
            if isolated:
                try:
                    p_res.relative_to(wt_resolved)
                except ValueError:
                    norm_rel = _strip_dot_slash(raw_pp.replace("\\", "/")).rstrip("/").casefold()
                    if norm_rel not in linked_mount_set:
                        continue
                    rel_parts = [seg for seg in _strip_dot_slash(raw_pp.replace("\\", "/")).rstrip("/").split("/") if seg and seg != "."]
                    if not rel_parts or ".." in rel_parts:
                        continue
                    if len(rel_parts) > 1 and _has_link_or_reparse_in_tree(wt_resolved, "/".join(rel_parts[:-1])):
                        continue
            if p.exists():
                p_str = str(p_res)
                if os.pathsep in p_str or "\x00" in p_str:
                    continue
                if p_str not in py_entries:
                    py_entries.append(p_str)
        if not isolated and env.get("PYTHONPATH"):
            py_entries.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(py_entries)

        deadline: float | None = None
        if total_timeout is not None:
            deadline = time.monotonic() + max(0.0, float(total_timeout))
        passed = 0
        for idx, raw in enumerate(commands):
            if cancel_check and cancel_check():
                return VerifyResult(
                    ok=False,
                    passed_count=passed,
                    total_count=len(commands),
                    reason_code="task_cancelled",
                    verify_mode=eff_verify_mode,
                )
            try:
                name, argv, cwd_rel, timeout_s = parse_verify_command(raw, idx=idx, timeout_default=timeout_default)
            except ValueError as exc:
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_config_invalid",
                    failure={"checkName": f"verify-{idx + 1}", "exitCode": -1, "outputPreview": str(exc)},
                    verify_mode=eff_verify_mode,
                )
            effective_timeout: float = float(timeout_s)
            if deadline is not None:
                remaining_budget = deadline - time.monotonic()
                if remaining_budget <= 0.0:
                    return VerifyResult(
                        ok=False, passed_count=passed, total_count=len(commands),
                        reason_code="verify_hook_timeout",
                        failure={
                            "checkName": name,
                            "exitCode": None,
                            "outputPreview": "verification total timeout budget exceeded",
                        },
                        verify_mode=eff_verify_mode,
                    )
                effective_timeout = min(float(timeout_s), remaining_budget)

            norm_cwd_check = _strip_dot_slash(cwd_rel.replace("\\", "/")).rstrip("/")
            if norm_cwd_check and norm_cwd_check != "." and _has_link_or_reparse_in_tree(wt_resolved, norm_cwd_check):
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_config_invalid",
                    failure={"checkName": name, "exitCode": -1, "outputPreview": f"cwd is symlink or reparse point: {cwd_rel}"},
                    verify_mode=eff_verify_mode,
                )
            cwd = (wt_resolved / cwd_rel).resolve()
            try:
                cwd.relative_to(wt_resolved)
            except ValueError:
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_config_invalid",
                    failure={"checkName": name, "exitCode": -1, "outputPreview": f"cwd outside worktree: {cwd_rel}"},
                    verify_mode=eff_verify_mode,
                )
            if not cwd.is_dir():
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_config_invalid",
                    failure={"checkName": name, "exitCode": -1, "outputPreview": f"cwd not found: {cwd_rel}"},
                    verify_mode=eff_verify_mode,
                )
            resolved_argv = self._resolve_command(
                argv,
                wt_resolved,
                cwd,
                isolated=isolated,
                linked_mounts=getattr(handle, "linked_mounts", None) or (),
            )
            if not resolved_argv:
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_config_invalid",
                    failure={"checkName": name, "exitCode": -1, "outputPreview": f"disallowed or missing executable: {argv[0] if argv else ''}"},
                    verify_mode=eff_verify_mode,
                )
            run_token = uuid.uuid4().hex
            cmd_env = dict(env)
            cmd_env["TEAMUP_RUN_TOKEN"] = run_token
            verify_reported = {"done": False}
            if on_proc_meta is not None:
                last_v_err: Exception | None = None
                v_launch_saved = False
                for _attempt in range(3):
                    try:
                        on_proc_meta({
                            "state": "launching",
                            "runToken": run_token,
                            "workspace": str(wt_resolved),
                            "phase": "verify",
                            "checkName": name,
                            "verifyMode": eff_verify_mode,
                        })
                        v_launch_saved = True
                        break
                    except Exception as exc:
                        last_v_err = exc
                        if getattr(exc, "code", "") in (
                            "dispatch_already_cancelled",
                            "orphan_process_drain_unverified",
                        ):
                            break
                        time.sleep(0.05)
                if not v_launch_saved:
                    err_code = str(getattr(last_v_err, "code", "") or "")
                    if err_code == "orphan_process_drain_unverified":
                        return VerifyResult(
                            ok=False,
                            passed_count=passed,
                            total_count=len(commands),
                            reason_code="orphan_process_drain_unverified",
                            failure={
                                "checkName": name,
                                "exitCode": -1,
                                "outputPreview": redact_secrets_only(str(last_v_err))[:1200],
                            },
                            verify_mode=eff_verify_mode,
                        )
                    if err_code == "dispatch_already_cancelled":
                        return VerifyResult(
                            ok=False,
                            passed_count=passed,
                            total_count=len(commands),
                            reason_code="task_cancelled",
                            verify_mode=eff_verify_mode,
                        )
                    return VerifyResult(
                        ok=False,
                        passed_count=passed,
                        total_count=len(commands),
                        reason_code="headless_launch_failed",
                        failure={
                            "checkName": name,
                            "exitCode": -1,
                            "outputPreview": f"failed to persist pre-launch verify state: {last_v_err}",
                        },
                        verify_mode=eff_verify_mode,
                    )

            def _verify_progress(info: dict[str, Any]) -> None:
                if on_proc_meta is None or verify_reported["done"] or not info.get("pid"):
                    return
                pid_val = int(info["pid"])
                pgid_val = int(info["pgid"]) if info.get("pgid") else (pid_val if os.name != "nt" else None)
                meta_payload: dict[str, Any] = {
                    "state": "running",
                    "pid": pid_val,
                    "pgid": pgid_val,
                    "sid": pgid_val,
                    "runToken": str(info.get("runToken") or run_token),
                    "workspace": str(wt_resolved),
                    "phase": "verify",
                    "checkName": name,
                    "verifyMode": eff_verify_mode,
                }
                if info.get("startTicks") is not None:
                    meta_payload["startTicks"] = int(info["startTicks"])
                elif os.name == "nt":
                    try:
                        from .scheduler import _read_windows_start_ticks

                        win_ticks = _read_windows_start_ticks(pid_val)
                        if win_ticks is not None:
                            meta_payload["startTicks"] = int(win_ticks)
                    except Exception:
                        pass
                try:
                    on_proc_meta(meta_payload)
                    verify_reported["done"] = True
                except Exception:
                    pass

            try:
                res = run_headless_process(
                    resolved_argv,
                    cwd,
                    timeout=effective_timeout,
                    stall_timeout=effective_timeout,
                    output_limit=2 * 1024 * 1024,
                    env=cmd_env,
                    on_progress=_verify_progress if on_proc_meta is not None else None,
                    cancelled=cancel_check,
                )
            except JobLaunchUnstarted:
                if on_proc_meta is not None:
                    try:
                        on_proc_meta({
                            "state": "drained",
                            "runToken": run_token,
                            "workspace": str(wt_resolved),
                            "phase": "verify",
                            "checkName": name,
                            "verifyMode": eff_verify_mode,
                        })
                    except Exception:
                        pass
                raise
            if on_proc_meta is not None:
                try:
                    on_proc_meta({
                        "state": "drained",
                        "runToken": run_token,
                        "workspace": str(wt_resolved),
                        "phase": "verify",
                        "checkName": name,
                        "verifyMode": eff_verify_mode,
                    })
                except Exception:
                    pass
            combined = ((res.stdout or b"") + b"\n" + (res.stderr or b"")).decode("utf-8", errors="replace").strip()
            # Redact a wider 16 KiB window BEFORE taking the final 1200 chars so boundary-straddling secrets/PEMs are redacted
            preview = redact_secrets_only(combined[-16384:])[-1200:] if combined else ""
            if res.status == "cancelled":
                return VerifyResult(
                    ok=False,
                    passed_count=passed,
                    total_count=len(commands),
                    reason_code="task_cancelled",
                    verify_mode=eff_verify_mode,
                )
            if cancel_check and cancel_check():
                if getattr(cancel_check, "_state_unknown", False):
                    is_final_ok = (
                        res.status == "exited"
                        and res.exit_code == 0
                        and (passed + 1 >= len(commands))
                    )
                    is_terminal_fail = (
                        res.status in ("timeout", "timed_out")
                        or (res.status == "exited" and res.exit_code != 0)
                        or res.status not in ("exited", "cancelled")
                    )
                    if not (is_final_ok or is_terminal_fail):
                        return VerifyResult(
                            ok=False,
                            passed_count=passed,
                            total_count=len(commands),
                            reason_code="task_cancelled",
                            verify_mode=eff_verify_mode,
                        )
                else:
                    return VerifyResult(
                        ok=False,
                        passed_count=passed,
                        total_count=len(commands),
                        reason_code="task_cancelled",
                        verify_mode=eff_verify_mode,
                    )
            if res.status in ("timeout", "timed_out"):
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_timeout",
                    failure={"checkName": name, "exitCode": None, "outputPreview": preview or "verification timed out"},
                    verify_mode=eff_verify_mode,
                )
            if res.status != "exited" or res.exit_code != 0:
                return VerifyResult(
                    ok=False, passed_count=passed, total_count=len(commands),
                    reason_code="verify_hook_failed",
                    failure={"checkName": name, "exitCode": res.exit_code, "outputPreview": preview},
                    verify_mode=eff_verify_mode,
                )
            passed += 1

        return VerifyResult(ok=True, passed_count=passed, total_count=len(commands), verify_mode=eff_verify_mode)

    def _collect_worktree_changes(self, handle: WorktreeHandle) -> list[str]:
        """List all modified/added/deleted repo-relative paths excluding mounted shared dirs and temp caches."""
        proc = _run_git(handle.worktree_dir, "status", "--porcelain=v1", "-uall", "-z")
        raw = proc.stdout
        mount_prefixes = tuple(m.rstrip("/").casefold() + "/" for m in handle.linked_mounts)
        mount_exact = {m.rstrip("/").casefold() for m in handle.linked_mounts}
        ignore_prefixes = (".pytest_cache/", "__pycache__/", ".mypy_cache/", ".ruff_cache/")

        def _excluded(path_rel: str) -> bool:
            if not path_rel:
                return True
            low = path_rel.casefold()
            if low in mount_exact or low.startswith(mount_prefixes):
                return True
            if low == ".teamup" or low.startswith(".teamup/"):
                return True
            if any(low.startswith(p) or f"/{p}" in low for p in ignore_prefixes):
                return True
            if low.endswith(".pyc"):
                return True
            return False

        changed: set[str] = set()
        entries = raw.split("\0")
        i = 0
        while i < len(entries):
            item = entries[i]
            i += 1
            if not item or len(item) < 4:
                continue
            status = item[:2]
            rel = _strip_dot_slash(item[3:])
            if status[0] in ("R", "C") and i < len(entries):
                old_rel = _strip_dot_slash(entries[i])
                i += 1
                if not _excluded(old_rel):
                    changed.add(old_rel)
            if not _excluded(rel):
                changed.add(rel)
        return sorted(changed)

    def has_worktree_changes(self, handle: WorktreeHandle) -> bool:
        """Non-destructive check for whether the worker wrote any real file changes (or non-empty local commits)."""
        try:
            eff_base = handle.effective_base or handle.base_commit
            head_proc = _run_git(handle.worktree_dir, "rev-parse", "HEAD", check=False)
            if head_proc.returncode == 0 and eff_base and head_proc.stdout.strip() != eff_base:
                diff_chk = _run_git(handle.worktree_dir, "diff", "--quiet", eff_base, "HEAD", check=False)
                if diff_chk.returncode != 0:
                    return True
            return bool(self._collect_worktree_changes(handle))
        except Exception:
            return False

    LIVE_DIFF_UNTRACKED_CAP_BYTES = 64 * 1024 * 1024

    @staticmethod
    def live_diff_metrics(worktree_dir: Path | str, linked_mounts: list[str] | None = None) -> dict[str, Any]:
        """Fast read-only snapshot of live worktree code change volume: {files, insertions, deletions, changedPaths}."""
        wt = Path(worktree_dir)
        if not wt.is_dir():
            return {"files": 0, "insertions": 0, "deletions": 0, "changedPaths": [], "truncated": False}
        mount_exact = {m.rstrip("/").casefold() for m in (linked_mounts or [])}
        mount_prefixes = tuple(m.rstrip("/").casefold() + "/" for m in (linked_mounts or []))
        ignore_parts = (".pytest_cache/", "__pycache__/", ".mypy_cache/", ".ruff_cache/")

        def _excluded(rel: str) -> bool:
            low = rel.replace("\\", "/").casefold()
            if not low or low == ".teamup" or low.startswith(".teamup/"):
                return True
            if low in mount_exact or low.startswith(mount_prefixes):
                return True
            if low.endswith(".pyc") or any(low.startswith(p) or f"/{p}" in low for p in ignore_parts):
                return True
            return False

        files_seen: list[str] = []
        seen_set: set[str] = set()
        ins_total = 0
        del_total = 0
        any_truncated = False

        try:
            proc = _run_git(wt, "diff", "--numstat", "HEAD", check=False, timeout=2.5)
            for line in (proc.stdout or "").splitlines():
                parts = line.split("\t", 2)
                if len(parts) != 3:
                    continue
                add_s, rem_s, rel = parts
                rel = _strip_dot_slash(rel.strip())
                if _excluded(rel):
                    continue
                if rel.casefold() not in seen_set:
                    seen_set.add(rel.casefold())
                    files_seen.append(rel)
                if add_s.isdigit():
                    ins_total += int(add_s)
                if rem_s.isdigit():
                    del_total += int(rem_s)
        except Exception:
            pass

        try:
            untracked_budget = max(0, int(LocalWorktreeRuntime.LIVE_DIFF_UNTRACKED_CAP_BYTES))
            untracked_bytes_used = 0
            untracked = _run_git(wt, "ls-files", "--others", "--exclude-standard", check=False, timeout=2.5)
            for raw in (untracked.stdout or "").splitlines():
                rel = _strip_dot_slash(raw.strip())
                if _excluded(rel) or rel.casefold() in seen_set:
                    continue
                if _has_link_or_reparse_in_tree(wt, rel):
                    continue
                fp = wt / rel
                try:
                    st = fp.lstat()
                except OSError:
                    continue
                if LocalWorktreeRuntime._is_link_or_reparse(st) or not stat.S_ISREG(st.st_mode):
                    continue
                seen_set.add(rel.casefold())
                files_seen.append(rel)
                remaining_budget = untracked_budget - untracked_bytes_used
                if remaining_budget <= 0:
                    any_truncated = True
                    continue
                file_cap = min(16 * 1024 * 1024, remaining_budget)
                try:
                    cnt, is_trunc = _count_text_file_lines_bounded(fp, max_bytes=file_cap)
                    ins_total += cnt
                    untracked_bytes_used += min(max(0, int(st.st_size)), file_cap)
                    if is_trunc:
                        any_truncated = True
                except OSError:
                    pass
        except Exception:
            pass

        return {
            "files": len(files_seen),
            "insertions": ins_total,
            "deletions": del_total,
            "changedPaths": files_seen[:6],
            "truncated": bool(any_truncated),
        }

    @staticmethod
    def worktree_diff_stat(worktree_dir: Path | str, linked_mounts: list[str] | None = None) -> str:
        wt = Path(worktree_dir)
        if not wt.is_dir():
            return ""
        parts: list[str] = []
        try:
            proc = _run_git(wt, "diff", "--stat", "HEAD", check=False, timeout=3.0)
            stat_txt = (proc.stdout or "").strip()
            if stat_txt:
                parts.append(stat_txt)
        except Exception:
            pass
        try:
            untracked = _run_git(wt, "ls-files", "--others", "--exclude-standard", check=False, timeout=3.0)
            mount_exact = {m.rstrip("/").casefold() for m in (linked_mounts or [])}
            mount_prefixes = tuple(m.rstrip("/").casefold() + "/" for m in (linked_mounts or []))
            ignore_parts = (".pytest_cache/", "__pycache__/", ".mypy_cache/", ".ruff_cache/")
            extra: list[str] = []
            for x in (untracked.stdout or "").splitlines():
                rel = x.strip().replace("\\", "/")
                low = rel.casefold()
                if not rel or low == ".teamup" or low.startswith(".teamup/"):
                    continue
                if low in mount_exact or low.startswith(mount_prefixes):
                    continue
                if low.endswith(".pyc") or any(low.startswith(p) or f"/{p}" in low for p in ignore_parts):
                    continue
                extra.append(rel)
            if extra:
                parts.append("Untracked: " + ", ".join(extra[:10]) + (f" (+{len(extra) - 10})" if len(extra) > 10 else ""))
        except Exception:
            pass
        return "\n".join(parts)[:1500]

    @staticmethod
    def _clear_stale_worktree_index_lock(worktree_dir: Path) -> None:
        """Remove stale git index.lock inside this isolated worktree after worker termination."""
        try:
            gd = _run_git(worktree_dir, "rev-parse", "--git-dir", check=False, timeout=5.0)
            if gd.returncode == 0 and gd.stdout.strip():
                git_dir = Path(gd.stdout.strip())
                if not git_dir.is_absolute():
                    git_dir = (worktree_dir / git_dir).resolve()
                lock = git_dir / "index.lock"
                if lock.is_file():
                    lock.unlink(missing_ok=True)
        except OSError:
            pass

    def check_scoped_changes(
        self,
        handle: WorktreeHandle,
        exclusive_paths: list[str],
    ) -> ScopedDiffResult:
        """Read-only exclusive_paths gate that never detaches mounts or creates commits."""
        eff_base = handle.effective_base or handle.base_commit
        cur_head = _run_git(handle.worktree_dir, "rev-parse", "HEAD").stdout.strip()
        changed_set = set(self._collect_worktree_changes(handle))
        committed_symlinks: set[str] = set()
        if eff_base and cur_head != eff_base:
            committed_paths, committed_symlinks = _collect_committed_diff_paths(
                handle.worktree_dir, eff_base, cur_head,
            )
            changed_set.update(committed_paths)
        changed = sorted(changed_set)
        if not changed:
            return ScopedDiffResult(ok=False, reason_code="headless_no_project_changes")
        out_of_scope: list[str] = []
        out_of_scope_details: list[dict[str, Any]] = []
        for rel in changed:
            is_sym = rel in committed_symlinks or _has_link_or_reparse_in_tree(handle.worktree_dir, rel)
            if is_sym:
                out_of_scope.append(rel)
                out_of_scope_details.append(
                    classify_out_of_scope_path(handle.worktree_dir, eff_base, rel, is_symlink=True, stage="worker")
                )
                continue
            if not _path_within_allowed(rel, exclusive_paths):
                out_of_scope.append(rel)
                out_of_scope_details.append(
                    classify_out_of_scope_path(handle.worktree_dir, eff_base, rel, is_symlink=False, stage="worker")
                )
        if out_of_scope:
            return ScopedDiffResult(
                ok=False,
                changed_paths=changed,
                out_of_scope_paths=out_of_scope,
                out_of_scope_details=out_of_scope_details,
                reason_code="headless_write_scope_mismatch",
            )
        return ScopedDiffResult(ok=True, changed_paths=changed)

    def run_verify(
        self,
        handle: WorktreeHandle,
        commands: list[Any],
        *,
        extra_pythonpath: list[str] | None = None,
        isolated: bool = False,
        **kwargs: Any,
    ) -> VerifyResult:
        """Convenience alias used by MCP pull-worker submit verification."""
        return self.run_verification(
            handle,
            commands,
            list(extra_pythonpath or []),
            isolated=isolated,
            **kwargs,
        )

    def cleanup_benign_out_of_scope(
        self,
        handle: WorktreeHandle,
        exclusive_paths: list[str],
        *,
        pre_verify_changed: set[str] | frozenset[str] | None = None,
    ) -> list[str]:
        """Restore line-ending-only drift and verify-stage side effects outside exclusive_paths."""
        cleaned: list[str] = []
        self._clear_stale_worktree_index_lock(handle.worktree_dir)
        wt = Path(handle.worktree_dir)
        eff_base = handle.effective_base or handle.base_commit
        try:
            changed = self._collect_worktree_changes(handle)
        except Exception:
            return cleaned

        for raw_rel in changed:
            rel = _strip_dot_slash(str(raw_rel or "").replace("\\", "/"))
            low_rel = rel.casefold()
            if not rel or _path_within_allowed(rel, exclusive_paths):
                continue
            if low_rel == ".git" or low_rel.startswith(".git/"):
                continue
            if _has_link_or_reparse_in_tree(wt, rel):
                continue

            is_verify_side_effect = pre_verify_changed is not None and rel not in pre_verify_changed
            stage = "verify" if is_verify_side_effect else "worker"
            det = classify_out_of_scope_path(wt, eff_base, rel, is_symlink=False, stage=stage)
            change_kind = det.get("changeKind")
            if change_kind == "symlink":
                continue

            if change_kind == "line_ending_only" and eff_base:
                proc = _run_git(wt, "checkout", eff_base, "--", rel, check=False, force_lf=True)
                if proc.returncode == 0:
                    cleaned.append(rel)
                continue

            if not is_verify_side_effect or not eff_base:
                continue
            if change_kind == "untracked":
                fp = wt / rel
                try:
                    if _is_link_or_reparse_path(fp) or _has_link_or_reparse_in_tree(wt, rel):
                        continue
                    if stat.S_ISREG(fp.lstat().st_mode):
                        fp.unlink()
                        cleaned.append(rel)
                except OSError:
                    continue
            else:
                proc = _run_git(wt, "checkout", eff_base, "--", rel, check=False, force_lf=True)
                if proc.returncode == 0:
                    cleaned.append(rel)
        return cleaned

    def commit_scoped_changes(
        self,
        handle: WorktreeHandle,
        exclusive_paths: list[str],
        message: str,
        *,
        expected_blob_hashes: dict[str, set[str]] | None = None,
        expected_modes: dict[str, str] | None = None,
        pre_verify_changed: set[str] | frozenset[str] | None = None,
    ) -> ScopedDiffResult:
        # 0. Snapshot existing linked mounts before detaching so failures can restore them.
        saved_mounts: list[tuple[str, Path]] = []
        pre_mount_corrupt = False
        for raw_m in handle.linked_mounts:
            rel_m = str(raw_m or "").strip()
            if not rel_m:
                continue
            mount_path = handle.worktree_dir / rel_m
            try:
                if os.path.lexists(mount_path):
                    st_m = os.lstat(mount_path)
                    is_link_m = stat.S_ISLNK(st_m.st_mode) or bool(getattr(st_m, "st_file_attributes", 0) & 0x400)
                    if not is_link_m:
                        pre_mount_corrupt = True
                        continue
                    resolved = Path(os.path.realpath(mount_path))
                    if os.path.normcase(str(resolved)) == os.path.normcase(os.path.realpath(mount_path.parent / mount_path.name)):
                        # Guard against self-referential symlink/reparse target.
                        if os.path.normcase(str(resolved)) == os.path.normcase(os.path.abspath(mount_path)):
                            pre_mount_corrupt = True
                            continue
                    saved_mounts.append((rel_m, resolved))
            except OSError:
                continue

        def _is_expected_mount_link(path: Path, expected_target: Path) -> bool:
            try:
                st = os.lstat(path)
                is_link = stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)
                if not is_link:
                    return False
                if os.path.normcase(os.path.realpath(expected_target)) == os.path.normcase(os.path.abspath(path)):
                    return False
                return os.path.normcase(os.path.realpath(path)) == os.path.normcase(os.path.realpath(expected_target))
            except OSError:
                return False

        def _reset_and_restore_mounts(res: ScopedDiffResult) -> ScopedDiffResult:
            _run_git(handle.worktree_dir, "reset", "--quiet", check=False, force_lf=True)
            restore_failed = pre_mount_corrupt
            for rel_m, target in saved_mounts:
                dst = handle.worktree_dir / rel_m
                try:
                    if os.path.lexists(dst):
                        if not _is_expected_mount_link(dst, target):
                            restore_failed = True
                        continue
                    if os.path.normcase(os.path.realpath(target)) == os.path.normcase(os.path.abspath(dst)):
                        restore_failed = True
                        continue
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if not self._link_directory(target, dst) or not _is_expected_mount_link(dst, target):
                        restore_failed = True
                except Exception:
                    restore_failed = True
            if restore_failed:
                return ScopedDiffResult(
                    ok=False,
                    changed_paths=list(res.changed_paths),
                    out_of_scope_paths=list(res.out_of_scope_paths),
                    out_of_scope_details=list(res.out_of_scope_details),
                    reason_code="mcp_verify_mount_restore_failed",
                )
            return res

        # 1. Detach shared dependency junctions & clear any stale worktree index.lock from killed worker
        self.detach_mounts(handle)
        self._clear_stale_worktree_index_lock(handle.worktree_dir)

        # 2. Prevent worker `git commit` or `git add -f` bypass: reset HEAD & index to effective_base!
        eff_base = handle.effective_base or handle.base_commit
        cur_head = _run_git(handle.worktree_dir, "rev-parse", "HEAD").stdout.strip()
        if cur_head != eff_base:
            _run_git(handle.worktree_dir, "reset", "--mixed", eff_base, force_lf=True)
        else:
            _run_git(handle.worktree_dir, "reset", "--quiet", check=False, force_lf=True)

        changed = self._collect_worktree_changes(handle)
        if not changed:
            return _reset_and_restore_mounts(
                ScopedDiffResult(ok=False, reason_code="headless_no_project_changes")
            )

        out_of_scope: list[str] = []
        out_of_scope_details: list[dict[str, Any]] = []
        for rel in changed:
            stage = "verify" if (pre_verify_changed is not None and rel not in pre_verify_changed) else "worker"
            # Reject symlinks / NTFS reparse points on any ancestor component or the leaf itself
            if _has_link_or_reparse_in_tree(handle.worktree_dir, rel):
                out_of_scope.append(rel)
                out_of_scope_details.append(
                    classify_out_of_scope_path(handle.worktree_dir, eff_base, rel, is_symlink=True, stage=stage)
                )
                continue
            if not _path_within_allowed(rel, exclusive_paths):
                out_of_scope.append(rel)
                out_of_scope_details.append(
                    classify_out_of_scope_path(handle.worktree_dir, eff_base, rel, is_symlink=False, stage=stage)
                )

        if out_of_scope:
            return _reset_and_restore_mounts(
                ScopedDiffResult(
                    ok=False,
                    changed_paths=changed,
                    out_of_scope_paths=out_of_scope,
                    out_of_scope_details=out_of_scope_details,
                    reason_code="headless_write_scope_mismatch",
                )
            )

        # Stage ONLY the verified in-scope paths (honor repo autocrlf consistently with git hash-object)
        _run_git(handle.worktree_dir, "add", "--all", "--", *changed)
        diff_check = _run_git(handle.worktree_dir, "diff", "--cached", "--quiet", check=False)
        if diff_check.returncode == 0:
            return _reset_and_restore_mounts(
                ScopedDiffResult(ok=False, reason_code="headless_no_project_changes")
            )

        # Freeze an immutable tree object so verification and commit operate on the exact same bytes.
        tree_sha = _run_git(handle.worktree_dir, "write-tree", force_lf=True).stdout.strip()
        if expected_blob_hashes is not None or expected_modes is not None:
            raw_proc = _run_git(
                handle.worktree_dir,
                "diff-tree", "-r", "--raw", "-z", "--no-renames", "--no-abbrev",
                eff_base, tree_sha,
                force_lf=True,
            )
            staged_map: dict[str, str] = {}
            staged_modes: dict[str, str] = {}
            tokens = (raw_proc.stdout or "").split("\0")
            token_idx = 0
            while token_idx < len(tokens):
                meta = tokens[token_idx]
                token_idx += 1
                if not meta or not meta.startswith(":"):
                    continue
                fields = meta[1:].split(" ")
                new_mode = fields[1] if len(fields) > 1 else ""
                new_sha = fields[3] if len(fields) > 3 else ""
                status = fields[4] if len(fields) > 4 else ""
                path_tok = tokens[token_idx] if token_idx < len(tokens) else ""
                token_idx += 1
                rel = _strip_dot_slash(path_tok)
                if not rel:
                    continue
                if status[:1] != "D" and new_mode == "120000":
                    return _reset_and_restore_mounts(
                        ScopedDiffResult(
                            ok=False,
                            changed_paths=changed,
                            out_of_scope_paths=[rel],
                            reason_code="headless_write_scope_mismatch",
                        )
                    )
                staged_modes[rel] = new_mode
                staged_map[rel] = "<deleted>" if status[:1] == "D" else new_sha.lower()
            mismatch = False
            if expected_blob_hashes is not None:
                expected_map: dict[str, set[str]] = {}
                for exp_rel, exp_tokens in expected_blob_hashes.items():
                    if isinstance(exp_tokens, (set, frozenset, list, tuple)):
                        expected_map[_strip_dot_slash(str(exp_rel))] = {
                            str(tok).lower() for tok in exp_tokens
                        }
                    else:
                        expected_map[_strip_dot_slash(str(exp_rel))] = {str(exp_tokens).lower()}
                mismatch = set(staged_map) != set(expected_map)
                if not mismatch:
                    oid_len = len(eff_base) if len(eff_base) in (40, 64) else 40
                    for rel, staged_tok in staged_map.items():
                        allowed = expected_map[rel]
                        # Full 40/64-char object ID (or "<deleted>") exact match only — never allow prefix matches.
                        if staged_tok != "<deleted>" and (
                            len(staged_tok) != oid_len
                            or not all(ch in "0123456789abcdef" for ch in staged_tok)
                        ):
                            mismatch = True
                            break
                        if staged_tok not in allowed:
                            mismatch = True
                            break
            if not mismatch and expected_modes is not None:
                exp_modes = {
                    _strip_dot_slash(str(k)): str(v).lower() for k, v in expected_modes.items()
                }
                for rel, staged_tok in staged_map.items():
                    if staged_tok == "<deleted>":
                        continue
                    if staged_modes.get(rel, "").lower() != exp_modes.get(rel):
                        mismatch = True
                        break
            if mismatch:
                return _reset_and_restore_mounts(
                    ScopedDiffResult(
                        ok=False,
                        changed_paths=changed,
                        reason_code="mcp_verify_content_drift",
                    )
                )

        sha = _run_git(
            handle.worktree_dir,
            "-c", "user.name=Team Up Worker",
            "-c", "user.email=teamup-worker@localhost",
            "commit-tree", tree_sha, "-p", eff_base, "-m", message,
            force_lf=True,
        ).stdout.strip()
        _run_git(handle.worktree_dir, "update-ref", "HEAD", sha, eff_base, force_lf=True)
        numstat = _run_git(handle.worktree_dir, "diff", "--numstat", eff_base, sha, force_lf=True).stdout
        adds = dels = 0
        for line in numstat.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                adds += int(parts[0])
                dels += int(parts[1])
        return ScopedDiffResult(
            ok=True,
            changed_paths=changed,
            commit_sha=sha,
            diff_stats={"files": len(changed), "additions": adds, "insertions": adds, "deletions": dels},
        )

    def read_diff(
        self,
        repo_path: Path,
        base_commit: str,
        commit_sha: str,
        *,
        worktree_dir: Path | None = None,
        file_filter: str = "",
    ) -> dict[str, Any]:
        cwd = worktree_dir if (worktree_dir and worktree_dir.exists()) else repo_path
        args = ["-c", "core.quotepath=false", "diff", "--name-status", "-z", base_commit, commit_sha]
        if file_filter:
            args.extend(["--", file_filter])
        status_out = _run_git(cwd, *args, check=False).stdout
        files: list[dict[str, Any]] = []
        status_map = {"A": "added", "M": "modified", "D": "deleted", "R": "modified", "C": "added"}
        tokens = status_out.split("\x00")
        idx = 0
        while idx < len(tokens):
            raw_status = tokens[idx]
            idx += 1
            if not raw_status:
                continue
            st_code = raw_status[:1].upper()
            if st_code in ("R", "C"):
                if idx + 1 >= len(tokens):
                    break
                # Skip old path and take destination path
                idx += 1
                rel = tokens[idx]
                idx += 1
            else:
                if idx >= len(tokens):
                    break
                rel = tokens[idx]
                idx += 1
            if not rel:
                continue
            patch_proc = _run_git(
                cwd, "-c", "core.quotepath=false", "--literal-pathspecs",
                "diff", "--unified=3", base_commit, commit_sha, "--", rel, check=False,
            )
            patch = redact_secrets_only(patch_proc.stdout)
            truncated = len(patch) > 64_000
            if truncated:
                patch = patch[:64_000] + "\n... [truncated]"
            adds = sum(1 for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
            dels = sum(1 for ln in patch.splitlines() if ln.startswith("-") and not ln.startswith("---"))
            files.append({
                "path": rel,
                "status": status_map.get(st_code, "modified"),
                "additions": adds,
                "insertions": adds,
                "deletions": dels,
                "unified": patch,
                "diff": patch,
                "truncated": truncated,
            })
        return {"files": files, "truncated": any(f["truncated"] for f in files)}

    def merge_commits(
        self,
        repo_path: Path,
        base_commit: str,
        cards: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Atomically compose DAG card deltas in an isolated staging worktree, preflight, and apply once."""
        repo_path = Path(repo_path).resolve()
        with self._merge_lock:
            valid_cards = [c for c in cards if (c.get("commit_sha") or c.get("commitSha"))]
            if not valid_cards:
                return {"mergedCards": [], "appliedToWorkingTree": True}

            # Topological sort by dependsOn (preserving original order for independent cards)
            by_id = {(c.get("card_id") or c.get("cardId") or f"c-{i}"): c for i, c in enumerate(valid_cards)}
            ordered: list[tuple[str, dict[str, Any]]] = []
            visited: set[str] = set()

            def _visit(cid: str) -> None:
                if cid in visited or cid not in by_id:
                    return
                visited.add(cid)
                for dep in (by_id[cid].get("dependsOn") or []):
                    _visit(str(dep))
                ordered.append((cid, by_id[cid]))

            for cid in by_id:
                _visit(cid)

            # Compose incremental per-card commits (`sha~1..sha`) sequentially in a temp staging worktree
            # so chains, fan-outs (c1 -> c2, c3), and diamonds never duplicate upstream diffs.
            merged: list[dict[str, str]] = []
            final_patch = b""
            with tempfile.TemporaryDirectory(prefix="teamup-merge-") as tmp_dir:
                stage_wt = Path(tmp_dir) / "stage"
                _run_git(repo_path, "worktree", "add", "--detach", str(stage_wt), base_commit, force_lf=True)
                try:
                    for cid, card in ordered:
                        sha = str(card.get("commit_sha") or card.get("commitSha") or "").strip()
                        parent_chk = _run_git(repo_path, "rev-parse", "--verify", f"{sha}^", check=False)
                        diff_from = f"{sha}^" if parent_chk.returncode == 0 else base_commit
                        patch_bytes = _run_git_bytes(repo_path, "diff", "--binary", diff_from, sha).stdout
                        if not patch_bytes.strip():
                            continue
                        p_file = Path(tmp_dir) / f"{cid}.patch"
                        p_file.write_bytes(patch_bytes)
                        ap = _run_git(stage_wt, "apply", "--3way", "--index", str(p_file), check=False, force_lf=True)
                        if ap.returncode != 0:
                            raise RuntimeError(f"merge_conflict({cid}): {(ap.stderr or ap.stdout).strip()[:300]}")
                        merged.append({"cardId": cid, "commitSha": sha})
                    if merged:
                        final_patch = _run_git_bytes(stage_wt, "diff", "--binary", "--cached", base_commit, force_lf=True).stdout
                finally:
                    _run_git(repo_path, "worktree", "remove", "--force", str(stage_wt), check=False)
                    self._remove_dir(stage_wt)

            if not final_patch.strip():
                return {"mergedCards": merged, "appliedToWorkingTree": True}

            with tempfile.NamedTemporaryFile("wb", suffix=".patch", delete=False) as tf:
                tf.write(final_patch)
                combined_path = Path(tf.name)
            try:
                chk = _run_git(repo_path, "apply", "--check", "--3way", str(combined_path), check=False, force_lf=False)
                if chk.returncode != 0:
                    raise RuntimeError(f"merge_conflict: {(chk.stderr or chk.stdout).strip()[:300]}")
                apply_proc = _run_git(repo_path, "apply", "--3way", "--index", str(combined_path), check=False, force_lf=False)
                if apply_proc.returncode != 0:
                    raise RuntimeError(f"merge_conflict: {(apply_proc.stderr or apply_proc.stdout).strip()[:300]}")
            finally:
                combined_path.unlink(missing_ok=True)

            return {"mergedCards": merged, "appliedToWorkingTree": True}

    def export_bundle(self, repo_path: Path, base_commit: str, refs: dict[str, str]) -> dict[str, Any]:
        repo_path = Path(repo_path).resolve()
        if not refs:
            raise RuntimeError("no_accepted_commits_to_export")
        nonce = uuid.uuid4().hex[:10]
        temp_refs: list[str] = []
        exported_refs: dict[str, str] = {}
        try:
            rev_args: list[str] = []
            for key, sha in refs.items():
                if not sha:
                    continue
                safe_key = key.rsplit("/", 1)[-1]
                ref_name = f"refs/heads/teamup-export/{nonce}/{safe_key}"
                _run_git(repo_path, "update-ref", ref_name, sha)
                temp_refs.append(ref_name)
                exported_refs[ref_name] = sha
                rev_args.append(f"{base_commit}..{ref_name}")
            with tempfile.TemporaryDirectory() as tmp:
                bundle_path = Path(tmp) / "export.bundle"
                _run_git(repo_path, "bundle", "create", str(bundle_path), *rev_args)
                raw = bundle_path.read_bytes()
        finally:
            for ref_name in temp_refs:
                _run_git(repo_path, "update-ref", "-d", ref_name, check=False)
        return {
            "bundleBase64": base64.b64encode(raw).decode("ascii"),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "refs": exported_refs,
        }

    def cleanup_worktree(self, handle: WorktreeHandle) -> None:
        self.prune_worktree(handle.repo_path, handle.worktree_dir, handle.branch_name)
        self._cleanup_empty_worktree_parents(Path(handle.worktree_dir))


class MicroVMRuntime:
    """Future B/C tier RuntimeAdapter placeholder (Docker `sbx` / WSL2 MicroVM)."""

    name = "microvm_sbx"

    def __getattr__(self, item: str) -> Any:
        raise NotImplementedError("microvm_runtime_not_configured: install Docker sbx / WSL2 runtime to enable B/C MicroVM mode")
